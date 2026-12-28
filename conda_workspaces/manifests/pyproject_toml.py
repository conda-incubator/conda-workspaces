"""Parser for pyproject.toml workspace manifests.

Reads workspace configuration from ``pyproject.toml``, trying these
tables in order:

1. ``[tool.conda.workspace]``  – conda-native table
2. ``[tool.pixi.workspace]``   – pixi compatibility
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import TYPE_CHECKING

import tomlkit
from packaging.requirements import InvalidRequirement, Requirement
from packaging.specifiers import SpecifierSet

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

        dependency_groups = data.get("dependency-groups")
        if dependency_groups is not None:
            for name, group_feature in self.parse_dependency_groups(
                dependency_groups, path
            ).items():
                normalized_group = normalize_package_name(name)
                matching = [
                    feature
                    for feature_name, feature in config.features.items()
                    if normalize_package_name(feature_name) == normalized_group
                ]
                if not matching:
                    config.features[name] = group_feature
                    continue
                if len(matching) > 1:
                    raise WorkspaceParseError(
                        path,
                        f"Dependency group '{name}' matches multiple workspace"
                        " features after name normalization.",
                    )
                feature = matching[0]
                present = {
                    normalize_package_name(dependency.name)
                    for dependency in feature.pypi_dependencies.values()
                }
                for dep_name, dependency in group_feature.pypi_dependencies.items():
                    normalized = normalize_package_name(dependency.name)
                    if normalized in present:
                        continue
                    feature.pypi_dependencies[dep_name] = dependency
                    present.add(normalized)
        return config

    def parse_dependency_groups(
        self,
        raw: Any,
        path: Path,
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
            if normalized == Feature.DEFAULT_NAME:
                raise WorkspaceParseError(
                    path,
                    f"Dependency group '{name}' is not allowed because the name is"
                    " reserved for the workspace default feature.",
                )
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
        for normalized, (name, _) in groups.items():
            dependencies = self._expand_dependency_group(
                normalized,
                groups,
                path,
                stack=[],
                cache=expanded,
            )
            features[name] = Feature(name=name, pypi_dependencies=dependencies)
        return features

    def _expand_dependency_group(
        self,
        normalized: str,
        groups: dict[str, tuple[str, list[Any]]],
        path: Path,
        *,
        stack: list[str],
        cache: dict[str, dict[str, PyPIDependency]],
    ) -> dict[str, PyPIDependency]:
        if normalized in stack:
            chain = " -> ".join([*stack, normalized])
            raise WorkspaceParseError(
                path,
                f"Dependency group include cycle detected: {chain}.",
            )
        cached = cache.get(normalized)
        if cached is not None:
            return cached
        name, items = groups[normalized]
        dependencies: dict[str, PyPIDependency] = {}
        next_stack = [*stack, normalized]
        for item in items:
            if isinstance(item, str):
                self._add_dependency_group_requirement(
                    item,
                    name,
                    dependencies,
                    path,
                )
                continue
            if isinstance(item, Mapping):
                for key in item:
                    if key != "include-group":
                        raise WorkspaceParseError(
                            path,
                            f"Dependency group '{name}' has an unsupported key"
                            f" '{key}'; only 'include-group' is supported.",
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
                )
                for dependency in included_dependencies.values():
                    self._merge_group_dependency(
                        dependencies,
                        dependency,
                        name,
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

    def _add_dependency_group_requirement(
        self,
        raw_requirement: str,
        group_name: str,
        dependencies: dict[str, PyPIDependency],
        path: Path,
    ) -> None:
        try:
            requirement = Requirement(raw_requirement)
        except InvalidRequirement:
            raise WorkspaceParseError(
                path,
                f"Dependency group '{group_name}' contains an invalid requirement:"
                f" {redact_url_text(raw_requirement)}.",
            ) from None
        if requirement.marker is not None:
            raise WorkspaceParseError(
                path,
                f"Dependency group '{group_name}' requirement"
                f" '{requirement.name}' uses an environment marker, which"
                " workspace features cannot represent.",
            )
        dependency = PyPIDependency(
            name=requirement.name,
            spec=str(requirement.specifier),
            extras=tuple(sorted(requirement.extras)),
            url=requirement.url,
        )
        if dependency.redacted() != dependency:
            raise WorkspaceParseError(
                path,
                f"Dependency group '{group_name}' requirement '{dependency.name}'"
                " has a credential-bearing direct URL.",
            )
        self._merge_group_dependency(dependencies, dependency, group_name, path)

    def _merge_group_dependency(
        self,
        dependencies: dict[str, PyPIDependency],
        dependency: PyPIDependency,
        group_name: str,
        path: Path,
    ) -> None:
        normalized = normalize_package_name(dependency.name)
        existing = dependencies.get(normalized)
        if existing is None:
            dependencies[normalized] = dependency
            return
        extras = tuple(sorted({*existing.extras, *dependency.extras}))
        if existing.url is not None or dependency.url is not None:
            if (
                existing.url is not None
                and dependency.url is not None
                and existing.url != dependency.url
            ):
                raise WorkspaceParseError(
                    path,
                    f"Dependency group '{group_name}' repeats '{existing.name}'"
                    " with conflicting direct URLs.",
                )
            url_dependency = existing if existing.url is not None else dependency
            other = dependency if url_dependency is existing else existing
            if other.spec:
                raise WorkspaceParseError(
                    path,
                    f"Dependency group '{group_name}' repeats '{existing.name}'"
                    " with a direct URL and version constraints.",
                )
            dependencies[normalized] = PyPIDependency(
                name=existing.name,
                spec=url_dependency.spec,
                extras=extras,
                url=url_dependency.url,
            )
            return
        combined = SpecifierSet(existing.spec) & SpecifierSet(dependency.spec)
        dependencies[normalized] = PyPIDependency(
            name=existing.name,
            spec=str(combined),
            extras=extras,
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
