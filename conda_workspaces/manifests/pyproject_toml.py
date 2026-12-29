"""Parser for pyproject.toml workspace manifests.

Reads workspace configuration from ``pyproject.toml``, trying these
tables in order:

1. ``[tool.conda.workspace]``  – conda-native table
2. ``[tool.pixi.workspace]``   – pixi compatibility
"""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from dataclasses import replace
from typing import TYPE_CHECKING
from urllib.parse import urlsplit
from urllib.request import url2pathname

import tomlkit
from packaging.requirements import InvalidRequirement, Requirement
from packaging.specifiers import InvalidSpecifier, SpecifierSet

from ..exceptions import (
    ManifestExistsError,
    TaskNotFoundError,
    WorkspaceParseError,
)
from ..models import (
    Feature,
    PyPIDependency,
    WorkspaceConfig,
    normalize_package_name,
    redact_url_text,
)
from ..paths import atomic_write_text
from .base import ManifestParser
from .normalize import parse_feature_tasks, parse_tasks_and_targets
from .toml import (
    parse_archive_config,
    parse_channels,
    parse_features_and_envs,
    parse_pypi_dependencies,
)

if TYPE_CHECKING:
    from collections.abc import Iterable
    from pathlib import Path
    from typing import Any, ClassVar

    from conda.models.environment import Environment
    from tomlkit.items import Table

    from ..models import Task


class PyprojectTomlParser(ManifestParser):
    """Parse workspace and task config from ``pyproject.toml``.

    Tries these tool tables in priority order:

    1. ``[tool.conda.*]`` – conda-native tables
    2. ``[tool.pixi.*]`` – pixi compatibility
    """

    format_alias = "pyproject"
    filenames = ("pyproject.toml",)
    exporter_format = "pyproject-toml"
    _DEPENDENCY_GROUP_NAME_RE: ClassVar[re.Pattern[str]] = re.compile(
        r"^[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?$"
    )

    def can_handle(self, path: Path) -> bool:
        return path.name in self.filenames

    def write_workspace_stub(
        self,
        base_dir: Path,
        name: str,
        channels: list[str],
        platforms: list[str],
    ) -> tuple[Path, str]:
        """Add ``[tool.conda.workspace]`` to *base_dir*/``pyproject.toml``.

        Unlike the default :meth:`ManifestParser.write_workspace_stub`
        (which refuses to touch an existing file),
        ``pyproject.toml`` is a shared packaging manifest owned by the
        Python ecosystem — PEP 621 ``[project]``, ``[build-system]``,
        and other tooling tables routinely coexist with ours.  We read
        the existing document if any, add our configuration under the
        nested ``[tool.conda]`` table, and report ``"Updated"`` so the
        CLI can distinguish an append from a create.  An existing
        ``[tool.conda]`` or ``[tool.pixi]`` raises
        :class:`ManifestExistsError`.
        """
        path = self.manifest_path(base_dir)
        if path.is_symlink():
            raise ManifestExistsError(path)
        existed = path.exists()
        if existed:
            doc, generation = self.load_toml_with_generation(path)
        else:
            doc = tomlkit.document()
            generation = None

        tool = doc.setdefault("tool", tomlkit.table())
        if "conda" in tool:
            raise ManifestExistsError("[tool.conda] in pyproject.toml")
        if "pixi" in tool:
            raise ManifestExistsError("[tool.pixi] in pyproject.toml")

        conda = tomlkit.table()
        ws = tomlkit.table()
        ws.add("name", name)
        ws.add("channels", channels)
        ws.add("platforms", platforms)
        conda.add("workspace", ws)
        conda.add("dependencies", tomlkit.table())
        tool.add("conda", conda)

        atomic_write_text(
            path,
            tomlkit.dumps(doc),
            expected_generation=generation,
        )
        return path, "Updated" if existed else "Created"

    def export(self, envs: Iterable[Environment]) -> str:
        """Serialize *envs* as a ``pyproject.toml`` with ``[tool.conda.*]``.

        Same content as :meth:`ManifestParser.export` — workspace
        table, dependencies, optional pypi-dependencies, optional
        per-platform overrides — but wrapped under ``[tool.conda]``
        so the output drops straight into PEP 621 / ``pyproject.toml``
        alongside ``[project]``, ``[build-system]``, and peer tables.
        """
        doc = tomlkit.document()
        tool = tomlkit.table(is_super_table=True)
        conda = tomlkit.table()
        self._emit_manifest(conda, self.manifest_data(envs))
        tool.add("conda", conda)
        doc.add("tool", tool)
        return tomlkit.dumps(doc)

    def merge_export(self, existing_path: Path, exported: str) -> str:
        """Splice *exported*'s ``[tool.conda]`` into *existing_path*.

        ``pyproject.toml`` is a shared packaging manifest owned by
        the Python ecosystem; the default "overwrite the file
        wholesale" behaviour of :meth:`ManifestParser.merge_export`
        would silently destroy ``[project]`` / ``[build-system]`` /
        ``[tool.ruff]`` / etc.  Instead we parse the existing
        document, replace its ``[tool.conda]`` subtree with the one
        :meth:`export` just produced, and serialise the result.

        This is the export-side companion to
        :meth:`write_workspace_stub`, which does the same kind of
        nested-table merge for ``conda workspace init``.  Existing
        ``[tool.pixi]`` content is preserved untouched — users who
        mix both tools stay functional.
        """
        return self.merge_export_text(self.read_manifest_text(existing_path), exported)

    def merge_export_text(self, existing: str, exported: str) -> str:
        """Splice an export into one already captured pyproject generation."""
        exported_doc = tomlkit.loads(exported)
        exported_conda = exported_doc.get("tool", {}).get("conda")
        if exported_conda is None:
            return exported

        doc = self.parse_toml_text(existing)
        project = doc.get("project", {})
        raw_dependencies = (
            project.get("dependencies") if isinstance(project, Mapping) else None
        )
        if isinstance(raw_dependencies, list):
            project_dependencies: set[tuple[object, ...]] = set()
            for raw in raw_dependencies:
                if not isinstance(raw, str):
                    continue
                try:
                    requirement = Requirement(raw)
                except InvalidRequirement:
                    continue
                project_dependencies.add(
                    self._dependency_key(
                        PyPIDependency(
                            name=normalize_package_name(requirement.name),
                            spec=str(requirement.specifier) or "*",
                            extras=tuple(requirement.extras),
                            url=requirement.url,
                            marker=(
                                str(requirement.marker)
                                if requirement.marker is not None
                                else None
                            ),
                        )
                    )
                )
            containers: list[Any] = [exported_conda]
            target = exported_conda.get("target")
            if isinstance(target, Mapping):
                containers.extend(
                    entry for entry in target.values() if isinstance(entry, Mapping)
                )
            for container in containers:
                table = container.get("pypi-dependencies")
                if not isinstance(table, dict):
                    continue
                for name in list(table):
                    normalized = normalize_package_name(str(name))
                    dependency = parse_pypi_dependencies({normalized: table[name]})[
                        normalized
                    ]
                    if self._dependency_key(dependency) in project_dependencies:
                        del table[name]
                if not table:
                    del container["pypi-dependencies"]
            if isinstance(target, Mapping):
                for platform, entry in list(target.items()):
                    if isinstance(entry, Mapping) and not entry:
                        del target[platform]
                if not target:
                    del exported_conda["target"]
        tool = doc.setdefault("tool", tomlkit.table())
        if "conda" in tool:
            del tool["conda"]
        tool["conda"] = exported_conda
        return tomlkit.dumps(doc)

    def has_workspace(self, path: Path, *, reject_symlinks: bool = False) -> bool:
        data = self.load_toml(path, reject_symlinks=reject_symlinks)
        tool = data.get("tool", {})
        return bool(
            tool.get("conda", {}).get("workspace")
            or tool.get("pixi", {}).get("workspace")
        )

    def parse_data(self, data: dict[str, Any], path: Path) -> WorkspaceConfig:
        """Parse already-loaded pyproject manifest data."""
        tool = data.get("tool", {})
        root = str(path.parent)

        conda = tool.get("conda", {})
        pixi = tool.get("pixi", {})

        if conda.get("workspace"):
            source = conda
        elif pixi.get("workspace"):
            source = pixi
        else:
            raise WorkspaceParseError(
                path,
                "No [tool.conda.workspace] or [tool.pixi.workspace] table found",
            )

        ws = source.get("workspace", {})

        (
            platforms,
            platform_subdirs,
            platform_system_requirements,
        ) = self.parse_workspace_platforms(
            ws.get("platforms", []),
            path,
        )

        config = WorkspaceConfig(
            name=ws.get("name") or data.get("project", {}).get("name"),
            version=ws.get("version") or data.get("project", {}).get("version"),
            description=data.get("project", {}).get("description"),
            channels=parse_channels(ws.get("channels", [])),
            platforms=platforms,
            platform_subdirs=platform_subdirs,
            platform_system_requirements=platform_system_requirements,
            root=root,
            manifest_path=str(path),
            envs_dir=ws.get("envs-dir", WorkspaceConfig.envs_dir),
            channel_priority=ws.get("channel-priority"),
            archive=parse_archive_config(ws),
        )

        parse_features_and_envs(source, config, path, self)

        project = data.get("project", {})
        project_name = project.get("name")
        project_dependencies = self._parse_project_dependencies(
            project.get("dependencies"),
            path,
        )
        default_feature = config.features[Feature.DEFAULT_NAME]
        for dependency in project_dependencies.values():
            self._merge_group_dependency(
                default_feature.pypi_dependencies,
                dependency,
                "project.dependencies",
                path,
            )

        optional_groups = self._parse_optional_dependency_groups(
            project.get("optional-dependencies"),
            path,
        )
        optional_cache: dict[str, dict[str, PyPIDependency]] = {}
        if optional_groups:
            for name, dependencies in self._expand_optional_dependency_groups(
                optional_groups,
                path,
                project_name=project_name,
                cache=optional_cache,
            ).items():
                self._merge_feature_dependencies(
                    config,
                    name,
                    dependencies,
                    path,
                    kind="Optional dependency group",
                )

        dependency_groups = data.get("dependency-groups")
        if dependency_groups is not None:
            for name, group_feature in self.parse_dependency_groups(
                dependency_groups,
                path,
                project_name=project_name,
                optional_groups=optional_groups,
                optional_cache=optional_cache,
            ).items():
                self._merge_feature_dependencies(
                    config,
                    name,
                    group_feature.pypi_dependencies,
                    path,
                    kind="Dependency group",
                )
        return config

    def _parse_project_dependencies(
        self,
        raw: Any,
        path: Path,
    ) -> dict[str, PyPIDependency]:
        if raw is None:
            return {}
        if not isinstance(raw, list):
            raise WorkspaceParseError(
                path, "project.dependencies must be a list of requirements."
            )
        dependencies: dict[str, PyPIDependency] = {}
        for item in raw:
            if not isinstance(item, str):
                raise WorkspaceParseError(
                    path,
                    "project.dependencies entries must be requirement strings.",
                )
            dependency = self._parse_pep508_requirement(
                item, "project.dependencies", path
            )
            self._merge_group_dependency(
                dependencies,
                dependency,
                "project.dependencies",
                path,
            )
        return dependencies

    def _parse_optional_dependency_groups(
        self,
        raw: Any,
        path: Path,
    ) -> dict[str, tuple[str, list[Any]]]:
        if raw is None:
            return {}
        if not isinstance(raw, Mapping):
            raise WorkspaceParseError(
                path, "[project.optional-dependencies] must be a table."
            )
        groups: dict[str, tuple[str, list[Any]]] = {}
        for name, items in raw.items():
            if not isinstance(
                name, str
            ) or not self._DEPENDENCY_GROUP_NAME_RE.fullmatch(name):
                raise WorkspaceParseError(
                    path,
                    f"Invalid group name {name!r}: optional dependency group names"
                    " must start and end with a letter or digit and contain only"
                    " letters, digits, '.', '_', and '-'.",
                )
            normalized = normalize_package_name(name)
            if normalized in groups:
                raise WorkspaceParseError(
                    path,
                    f"Optional dependency group '{name}' conflicts with optional"
                    f" dependency group '{groups[normalized][0]}' after name"
                    " normalization.",
                )
            if not isinstance(items, list):
                raise WorkspaceParseError(
                    path,
                    f"Optional dependency group '{name}' must be a list of"
                    " requirements.",
                )
            groups[normalized] = (name, items)
        return groups

    def _expand_optional_dependency_groups(
        self,
        groups: dict[str, tuple[str, list[Any]]],
        path: Path,
        *,
        project_name: str | None,
        cache: dict[str, dict[str, PyPIDependency]],
    ) -> dict[str, dict[str, PyPIDependency]]:
        return {
            name: self._expand_optional_dependency_group(
                normalized,
                groups,
                path,
                project_name=project_name,
                stack=[],
                cache=cache,
            )
            for normalized, (name, _) in groups.items()
        }

    def _expand_optional_dependency_group(
        self,
        normalized: str,
        groups: Mapping[str, tuple[str, list[Any]]],
        path: Path,
        *,
        project_name: str | None,
        stack: list[tuple[str, str]],
        cache: dict[str, dict[str, PyPIDependency]],
    ) -> dict[str, PyPIDependency]:
        key = ("optional-dependencies", normalized)
        if key in stack:
            chain = " -> ".join([*(name for _, name in stack), normalized])
            raise WorkspaceParseError(
                path,
                f"Optional dependency group cycle detected: {chain}.",
            )
        cached = cache.get(normalized)
        if cached is not None:
            return cached
        name, items = groups[normalized]
        dependencies: dict[str, PyPIDependency] = {}
        next_stack = [*stack, key]
        context = f"Optional dependency group '{name}'"
        for item in items:
            if not isinstance(item, str):
                raise WorkspaceParseError(
                    path,
                    f"{context} entries must be requirement strings.",
                )
            if self._expand_self_reference(
                item,
                context=context,
                path=path,
                project_name=project_name,
                optional_groups=groups,
                optional_cache=cache,
                stack=next_stack,
                dependencies=dependencies,
            ):
                continue
            dependency = self._parse_pep508_requirement(item, context, path)
            self._merge_group_dependency(dependencies, dependency, context, path)
        cache[normalized] = dependencies
        return dependencies

    def _merge_feature_dependencies(
        self,
        config: WorkspaceConfig,
        name: str,
        dependencies: dict[str, PyPIDependency],
        path: Path,
        *,
        kind: str,
    ) -> None:
        normalized_group = normalize_package_name(name)
        matching = [
            feature
            for feature_name, feature in config.features.items()
            if normalize_package_name(feature_name) == normalized_group
        ]
        if not matching:
            feature = Feature(name=name)
            config.features[name] = feature
        elif len(matching) > 1:
            raise WorkspaceParseError(
                path,
                f"{kind} '{name}' matches multiple workspace features after name"
                " normalization.",
            )
        else:
            feature = matching[0]
        context = f"{kind} '{name}'"
        for dependency in dependencies.values():
            self._merge_group_dependency(
                feature.pypi_dependencies,
                dependency,
                context,
                path,
            )

    def parse_dependency_groups(
        self,
        raw: Any,
        path: Path,
        *,
        project_name: str | None = None,
        optional_groups: Mapping[str, tuple[str, list[Any]]] | None = None,
        optional_cache: dict[str, dict[str, PyPIDependency]] | None = None,
    ) -> dict[str, Feature]:
        """Expand a PEP 735 ``[dependency-groups]`` table into features.

        Each group becomes a feature of the same name with its requirements
        converted to PyPI dependencies. ``include-group`` entries are expanded
        inline, preserving repeated requirements by combining their version
        specifiers and extras.
        """
        if not isinstance(raw, Mapping):
            raise WorkspaceParseError(path, "[dependency-groups] must be a table.")

        groups: dict[str, tuple[str, list[Any]]] = {}
        for name, items in raw.items():
            if not isinstance(
                name, str
            ) or not self._DEPENDENCY_GROUP_NAME_RE.fullmatch(name):
                raise WorkspaceParseError(
                    path,
                    f"Invalid group name {name!r}: dependency group names must start"
                    " and end with a letter or digit and contain only letters,"
                    " digits, '.', '_', and '-'.",
                )
            normalized = normalize_package_name(name)
            if normalized in groups:
                raise WorkspaceParseError(
                    path,
                    f"Dependency group '{name}' conflicts with dependency group"
                    f" '{groups[normalized][0]}' after name normalization.",
                )
            if not isinstance(items, list):
                raise WorkspaceParseError(
                    path,
                    f"Dependency group '{name}' must be a list of requirements.",
                )
            groups[normalized] = (name, items)

        features: dict[str, Feature] = {}
        expanded: dict[str, dict[str, PyPIDependency]] = {}
        resolved_optional_groups = optional_groups or {}
        resolved_optional_cache = optional_cache if optional_cache is not None else {}
        for normalized, (name, _) in groups.items():
            dependencies = self._expand_dependency_group(
                normalized,
                groups,
                path,
                stack=[],
                cache=expanded,
                project_name=project_name,
                optional_groups=resolved_optional_groups,
                optional_cache=resolved_optional_cache,
            )
            features[name] = Feature(name=name, pypi_dependencies=dependencies)
        return features

    def _expand_dependency_group(
        self,
        normalized: str,
        groups: dict[str, tuple[str, list[Any]]],
        path: Path,
        *,
        stack: list[tuple[str, str]],
        cache: dict[str, dict[str, PyPIDependency]],
        project_name: str | None = None,
        optional_groups: Mapping[str, tuple[str, list[Any]]] | None = None,
        optional_cache: dict[str, dict[str, PyPIDependency]] | None = None,
    ) -> dict[str, PyPIDependency]:
        key = ("dependency-groups", normalized)
        if key in stack:
            chain = " -> ".join([*(name for _, name in stack), normalized])
            raise WorkspaceParseError(
                path,
                f"Dependency group include cycle detected: {chain}.",
            )
        cached = cache.get(normalized)
        if cached is not None:
            return cached
        name, items = groups[normalized]
        dependencies: dict[str, PyPIDependency] = {}
        next_stack = [*stack, key]
        context = f"Dependency group '{name}'"
        resolved_optional_groups = optional_groups or {}
        resolved_optional_cache = optional_cache if optional_cache is not None else {}
        for item in items:
            if isinstance(item, str):
                if self._expand_self_reference(
                    item,
                    context=context,
                    path=path,
                    project_name=project_name,
                    optional_groups=resolved_optional_groups,
                    optional_cache=resolved_optional_cache,
                    stack=next_stack,
                    dependencies=dependencies,
                ):
                    continue
                self._add_dependency_group_requirement(
                    item,
                    name,
                    dependencies,
                    path,
                )
                continue
            if isinstance(item, Mapping):
                for item_key in item:
                    if item_key != "include-group":
                        raise WorkspaceParseError(
                            path,
                            f"Dependency group '{name}' has an unsupported key"
                            f" '{item_key}'; only 'include-group' is supported.",
                        )
                if "include-group" not in item:
                    raise WorkspaceParseError(
                        path,
                        f"Dependency group '{name}' table entries must contain"
                        " 'include-group'.",
                    )
                included = item["include-group"]
                if not isinstance(included, str):
                    raise WorkspaceParseError(
                        path,
                        f"Dependency group '{name}' include-group value must be a"
                        " string.",
                    )
                included_normalized = normalize_package_name(included)
                if included_normalized not in groups:
                    raise WorkspaceParseError(
                        path,
                        f"Dependency group '{name}' includes unknown group"
                        f" '{included}'.",
                    )
                included_dependencies = self._expand_dependency_group(
                    included_normalized,
                    groups,
                    path,
                    stack=next_stack,
                    cache=cache,
                    project_name=project_name,
                    optional_groups=resolved_optional_groups,
                    optional_cache=resolved_optional_cache,
                )
                for dependency in included_dependencies.values():
                    self._merge_group_dependency(
                        dependencies,
                        dependency,
                        context,
                        path,
                    )
                continue
            raise WorkspaceParseError(
                path,
                f"Dependency group '{name}' entries must be requirement strings or"
                " {include-group = ...} tables.",
            )
        cache[normalized] = dependencies
        return dependencies

    def _expand_self_reference(
        self,
        raw_requirement: str,
        *,
        context: str,
        path: Path,
        project_name: str | None,
        optional_groups: Mapping[str, tuple[str, list[Any]]],
        optional_cache: dict[str, dict[str, PyPIDependency]],
        stack: list[tuple[str, str]],
        dependencies: dict[str, PyPIDependency],
    ) -> bool:
        if not project_name or not isinstance(project_name, str):
            return False
        try:
            requirement = Requirement(raw_requirement)
        except InvalidRequirement:
            return False
        if requirement.marker is not None:
            return False
        if normalize_package_name(requirement.name) != normalize_package_name(
            project_name
        ):
            return False
        if requirement.url is not None or str(requirement.specifier):
            raise WorkspaceParseError(
                path,
                f"{context} self-reference '{requirement.name}' cannot include"
                " version constraints or direct URLs.",
            )
        if not requirement.extras:
            raise WorkspaceParseError(
                path,
                f"{context} self-reference '{requirement.name}' must specify at"
                " least one extra from [project.optional-dependencies].",
            )
        for extra in sorted(requirement.extras):
            normalized = normalize_package_name(extra)
            if normalized not in optional_groups:
                raise WorkspaceParseError(
                    path,
                    f"{context} self-reference '{requirement.name}' requests missing"
                    f" extra '{extra}' from [project.optional-dependencies].",
                )
            expanded = self._expand_optional_dependency_group(
                normalized,
                optional_groups,
                path,
                project_name=project_name,
                stack=stack,
                cache=optional_cache,
            )
            for dependency in expanded.values():
                self._merge_group_dependency(
                    dependencies,
                    dependency,
                    context,
                    path,
                )
        return True

    def _parse_pep508_requirement(
        self,
        raw_requirement: str,
        context: str,
        path: Path,
    ) -> PyPIDependency:
        try:
            requirement = Requirement(raw_requirement)
        except InvalidRequirement:
            raise WorkspaceParseError(
                path,
                f"{context} contains an invalid requirement:"
                f" {redact_url_text(raw_requirement)}.",
            ) from None
        path_value: str | None = None
        url_value: str | None = None
        if requirement.url is not None:
            split = urlsplit(requirement.url)
            if not split.scheme:
                path_value = requirement.url
            elif split.scheme == "file" and split.netloc in ("", "localhost"):
                path_value = url2pathname(split.path)
            else:
                url_value = requirement.url
        dependency = PyPIDependency(
            name=requirement.name,
            spec=str(requirement.specifier),
            extras=tuple(sorted(requirement.extras)),
            path=path_value,
            url=url_value,
            marker=str(requirement.marker) if requirement.marker is not None else None,
        )
        if url_value is not None and dependency.redacted() != dependency:
            raise WorkspaceParseError(
                path,
                f"{context} requirement '{dependency.name}' has a"
                " credential-bearing direct URL.",
            )
        return dependency

    def _add_dependency_group_requirement(
        self,
        raw_requirement: str,
        group_name: str,
        dependencies: dict[str, PyPIDependency],
        path: Path,
    ) -> None:
        context = f"Dependency group '{group_name}'"
        dependency = self._parse_pep508_requirement(raw_requirement, context, path)
        self._merge_group_dependency(dependencies, dependency, context, path)

    @staticmethod
    def _direct_source(dependency: PyPIDependency) -> tuple[object, ...] | None:
        if dependency.path is not None:
            return ("path", os.path.normcase(os.path.normpath(dependency.path)))
        if dependency.git is not None:
            return (
                "git",
                dependency.git.removeprefix("git+"),
                dependency.branch,
                dependency.tag,
                dependency.rev,
            )
        if dependency.url is not None:
            if dependency.url.startswith("git+"):
                return ("git", dependency.url.removeprefix("git+"), None, None, None)
            return ("url", dependency.url)
        return None

    @staticmethod
    def _dependency_key(dependency: PyPIDependency) -> tuple[object, ...]:
        if dependency.spec and dependency.spec != "*":
            try:
                spec = str(SpecifierSet(dependency.spec))
            except InvalidSpecifier:
                spec = dependency.spec
        else:
            spec = ""
        source = PyprojectTomlParser._direct_source(dependency)
        if source is not None and source[0] == "url":
            url = str(source[1])
            split = urlsplit(url)
            if not split.scheme:
                source = ("path", os.path.normcase(os.path.normpath(url)))
            elif split.scheme == "file" and split.netloc in ("", "localhost"):
                source = (
                    "path",
                    os.path.normcase(os.path.normpath(url2pathname(split.path))),
                )
        return (
            normalize_package_name(dependency.name),
            spec,
            tuple(sorted(dependency.extras)),
            source,
            dependency.marker,
        )

    @staticmethod
    def _specifier_set(spec: str) -> SpecifierSet:
        if not spec or spec == "*":
            return SpecifierSet()
        return SpecifierSet(spec)

    def _merge_group_dependency(
        self,
        dependencies: dict[str, PyPIDependency],
        dependency: PyPIDependency,
        context: str,
        path: Path,
    ) -> None:
        normalized = normalize_package_name(dependency.name)
        existing_key = next(
            (key for key in dependencies if normalize_package_name(key) == normalized),
            None,
        )
        if existing_key is None:
            dependencies[normalized] = dependency
            return
        existing = dependencies[existing_key]
        extras = tuple(sorted({*existing.extras, *dependency.extras}))
        marker = existing.marker
        if dependency.marker is not None:
            if marker is None:
                marker = dependency.marker
            elif dependency.marker != marker:
                marker = f"({marker}) or ({dependency.marker})"
        existing_source = self._direct_source(existing)
        dependency_source = self._direct_source(dependency)
        if existing_source is not None or dependency_source is not None:
            if existing_source is not None and dependency_source is not None:
                if existing_source != dependency_source:
                    raise WorkspaceParseError(
                        path,
                        f"{context} repeats '{existing.name}' with conflicting"
                        " direct sources.",
                    )
                source_dependency = existing
            else:
                source_dependency = (
                    existing if existing_source is not None else dependency
                )
                other = dependency if source_dependency is existing else existing
                if other.spec and other.spec != "*":
                    raise WorkspaceParseError(
                        path,
                        f"{context} repeats '{existing.name}' with a direct source"
                        " and version constraints.",
                    )
            direct_source = existing_source or dependency_source
            if direct_source is not None and direct_source[0] == "git":
                if source_dependency.git is not None:
                    source_dependency = replace(
                        source_dependency,
                        git=source_dependency.git.removeprefix("git+"),
                    )
                elif source_dependency.url is not None:
                    source_dependency = replace(
                        source_dependency,
                        git=source_dependency.url.removeprefix("git+"),
                        url=None,
                    )
            dependencies[existing_key] = replace(
                source_dependency, extras=extras, marker=marker
            )
            return
        try:
            combined = self._specifier_set(existing.spec) & self._specifier_set(
                dependency.spec
            )
        except InvalidSpecifier:
            existing_spec = redact_url_text(existing.spec)
            dependency_spec = redact_url_text(dependency.spec)
            raise WorkspaceParseError(
                path,
                f"{context} cannot merge version specifiers '{existing_spec}' and"
                f" '{dependency_spec}' for '{existing.name}': expected PEP 440"
                " specifiers.",
            ) from None
        dependencies[existing_key] = PyPIDependency(
            name=existing.name,
            spec=str(combined),
            extras=extras,
            marker=marker,
        )

    def has_tasks(self, path: Path, *, reject_symlinks: bool = False) -> bool:
        data = self.load_toml(path, reject_symlinks=reject_symlinks)
        tool = data.get("tool", {})
        return bool(
            tool.get("conda", {}).get("tasks") or tool.get("pixi", {}).get("tasks")
        )

    def parse_tasks_data(self, data: dict[str, Any]) -> dict[str, Task]:
        """Parse embedded tasks from an already loaded manifest mapping."""
        tool = data.get("tool", {})
        source = tool.get("conda", {}) or tool.get("pixi", {})

        tasks = parse_tasks_and_targets(source)
        parse_feature_tasks(source, tasks)
        return tasks

    def tool_section_for_tasks(self, doc: tomlkit.TOMLDocument) -> Table:
        """Return the ``tool`` sub-table that owns tasks.

        Uses the same precedence as ``parse_tasks``: non-empty
        ``tool.conda`` wins, then non-empty ``tool.pixi``, then
        falls back to ``tool.conda`` for new manifests.
        """
        tool = doc.setdefault("tool", tomlkit.table())
        conda = tool.get("conda")
        pixi = tool.get("pixi")
        if conda is not None and len(conda) > 0:
            return tool.setdefault("conda", tomlkit.table())
        if pixi is not None and len(pixi) > 0:
            return tool.setdefault("pixi", tomlkit.table())
        return tool.setdefault("conda", tomlkit.table())

    def add_task(self, path: Path, name: str, task: Task) -> None:
        if path.exists():
            doc, generation = self.load_toml_with_generation(path)
        else:
            doc = tomlkit.document()
            generation = None

        parent = self.tool_section_for_tasks(doc)
        tasks_section = parent.setdefault("tasks", tomlkit.table())
        tasks_section[name] = self.task_to_toml_inline(task)
        atomic_write_text(
            path,
            tomlkit.dumps(doc),
            expected_generation=generation,
        )

    def remove_task(self, path: Path, name: str) -> None:
        doc, generation = self.load_toml_with_generation(path)
        tool = doc.get("tool", {})
        available: list[str] = []
        for sec_name in ("conda", "pixi"):
            sec = tool.get(sec_name)
            if sec is None:
                continue
            tasks_tbl = sec.get("tasks")
            if tasks_tbl is None:
                continue
            available.extend(tasks_tbl.keys())
            if name in tasks_tbl:
                del tasks_tbl[name]
                self.remove_target_overrides(sec, name)
                atomic_write_text(
                    path,
                    tomlkit.dumps(doc),
                    expected_generation=generation,
                )
                return
        raise TaskNotFoundError(name, sorted(set(available)))
