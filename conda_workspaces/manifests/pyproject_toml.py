"""Parser for pyproject.toml workspace manifests.

Reads workspace configuration from ``pyproject.toml``, trying these
tables in order:

1. ``[tool.conda.workspace]``  – conda-native table
2. ``[tool.pixi.workspace]``   – pixi compatibility
"""

from __future__ import annotations

import re
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING

import tomlkit
from packaging.dependency_groups import (
    DependencyGroupInclude,
    DependencyGroupResolver,
)
from packaging.specifiers import SpecifierSet
from packaging.utils import canonicalize_name

from ..exceptions import (
    ManifestExistsError,
    TaskNotFoundError,
    WorkspaceParseError,
)
from ..models import (
    Feature,
    MatchSpec,
    PyPIDependency,
    WorkspaceConfig,
    redact_url_text,
)
from ..paths import atomic_write_text
from .base import ManifestParser, ProjectDependencyOrigin
from .normalize import parse_feature_tasks, parse_tasks_and_targets
from .toml import (
    parse_archive_config,
    parse_channels,
    parse_features_and_envs,
)

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator, Mapping
    from typing import Any

    from conda.models.environment import Environment
    from packaging.requirements import Requirement
    from tomlkit.items import Table

    from ..models import Environment as WorkspaceEnvironment
    from ..models import Task


@dataclass(frozen=True)
class _PythonRequirementGroup:
    """Standard dependency group table with the label of each group."""

    resolver: DependencyGroupResolver
    labels: Mapping[str, str]

    def label(self, name: str) -> str:
        return self.labels[canonicalize_name(name)]


class PyprojectTomlParser(ManifestParser):
    """Parse workspace and task config from ``pyproject.toml``.

    Tries these tool tables in priority order:

    1. ``[tool.conda.*]`` – conda-native tables
    2. ``[tool.pixi.*]`` – pixi compatibility
    """

    format_alias = "pyproject"
    filenames = ("pyproject.toml",)
    exporter_format = "pyproject-toml"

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
        self.drop_provided(exported_conda, doc)
        tool["conda"] = exported_conda
        return tomlkit.dumps(doc)

    def drop_provided(self, conda: Table, doc: tomlkit.TOMLDocument) -> None:
        """Remove entries from *conda* that the Python tables in *doc* provide.

        A copy would keep the old limits after someone edits ``[project]``. An
        entry stays if any platform would get something else without it.
        """

        def parse(tables: dict[str, Any]) -> WorkspaceConfig:
            data = doc.unwrap()
            data["tool"]["conda"] = tables
            return self.parse_data_with_redacted_errors(data, Path(self.filenames[0]))

        def requirements(config: WorkspaceConfig, platform: str) -> set[PyPIDependency]:
            environment = config.environments[Feature.DEFAULT_NAME]
            merged = config.merged_pypi_dependencies(environment, platform)
            return {
                replace(dependency, name=canonicalize_name(dependency.name))
                for dependency in merged.values()
            }

        exported = parse(conda.unwrap())
        tables = conda.unwrap()
        tables["dependencies"].pop("python", None)
        for table in (tables, *tables.get("target", {}).values()):
            table.pop("pypi-dependencies", None)
        provided = parse(tables)

        ours, theirs = (
            config.features[Feature.DEFAULT_NAME].conda_dependencies
            for config in (exported, provided)
        )
        if ours.get("python") == theirs.get("python"):
            conda["dependencies"].pop("python", None)
        # Markers have to be checked against the Python version that applies.
        theirs.update(ours)

        changed = {
            platform: {
                dependency.name
                for dependency in requirements(exported, platform)
                ^ requirements(provided, platform)
            }
            for platform in exported.platforms
        }
        for table, platforms in (
            (conda, exported.platforms),
            *((table, [name]) for name, table in conda.get("target", {}).items()),
        ):
            entries = table.get("pypi-dependencies", {})
            for name in list(entries):
                if not any(canonicalize_name(name) in changed[p] for p in platforms):
                    del entries[name]
            if not entries:
                table.pop("pypi-dependencies", None)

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
        self.add_python_requirements(config, data, path)
        return config

    def add_python_requirements(
        self,
        config: WorkspaceConfig,
        data: dict[str, Any],
        path: Path,
    ) -> None:
        """Add requirements from the standard Python tables to features.

        ``project.requires-python`` is the default feature's ``python``
        dependency unless that feature has its own.

        ``project.dependencies`` and a group or extra named ``default`` join the
        default feature. Other extras and PEP 735 groups become features of the
        same name when an environment lists them, and a group wins over an extra,
        as in pixi. The rest are not read, so one that only works with other
        tools cannot break the workspace.
        """
        project = data.get("project", {})
        groups, extras = self.python_requirement_tables(data, path)
        default = Feature.DEFAULT_NAME
        conda_dependencies = config.features[default].conda_dependencies
        version = data.get("project", {}).get("requires-python")
        if version and "python" not in conda_dependencies:
            # conda reads some invalid values, such as "3", as a version to match.
            SpecifierSet(str(version))
            # MatchSpec(version=...) misreads "==3.11.*" and rejects spaces.
            conda_dependencies["python"] = MatchSpec(f"python {version}")
        try:
            extra_source, readers = self.python_requirement_sources(groups, extras)
            selected = {default} & readers.keys()
            for environment in config.environments.values():
                for index, name in enumerate(environment.features):
                    if canonicalize_name(name) in readers:
                        feature_name = self.feature_name(config, name, path)
                        environment.features[index] = feature_name
                        selected.add(feature_name)
            dependencies = {default: project.get("dependencies", [])}
            project_source = _PythonRequirementGroup(
                DependencyGroupResolver(dependencies),
                {default: "[project] dependencies"},
            )
            for name, source in (
                (default, project_source),
                *(
                    (name, readers[canonicalize_name(name)])
                    for name in sorted(selected)
                ),
            ):
                feature = config.features.setdefault(name, Feature(name=name))
                for requirement, _table in self.expand_requirements(
                    source,
                    name,
                    path,
                    project=canonicalize_name(project.get("name", "")),
                    extras=extra_source,
                ):
                    # conda-pypi needs the dots of names that it has no mapping for.
                    dependency = replace(
                        PyPIDependency.from_requirement(requirement),
                        name=re.sub("[-_]+", "-", requirement.name).lower(),
                    )
                    seen = feature.requirements.get(dependency.key)
                    feature.requirements[dependency.key] = (
                        seen.combined(dependency) if seen else dependency
                    )
        except ExceptionGroup as exc:
            reasons = "; ".join(str(error) for error in exc.exceptions)
            raise WorkspaceParseError(path, redact_url_text(reasons)) from None

    def python_requirement_tables(
        self,
        data: Mapping[str, Any],
        path: Path,
    ) -> tuple[Mapping[str, Any], Mapping[str, Any]]:
        """Return the validated dependency-group and optional-dependency tables."""
        project = data.get("project", {})
        tables = {
            "dependency-groups": data.get("dependency-groups", {}),
            "project.optional-dependencies": project.get("optional-dependencies", {}),
        }
        for table, value in tables.items():
            if not isinstance(value, dict):
                raise WorkspaceParseError(path, f"[{table}] must be a table.")
        groups, extras = tables.values()
        return groups, extras

    def python_requirement_sources(
        self,
        groups: Mapping[str, Any],
        extras: Mapping[str, Any],
    ) -> tuple[_PythonRequirementGroup, dict[str, _PythonRequirementGroup]]:
        """Return extras and the resolver for each selectable group or extra."""
        # Extras have the same shape as groups, so one resolver reads both.
        group_source = _PythonRequirementGroup(
            DependencyGroupResolver(groups),
            {canonicalize_name(name): f"[dependency-groups] {name}" for name in groups},
        )
        extra_source = _PythonRequirementGroup(
            DependencyGroupResolver(extras),
            {
                canonicalize_name(name): f"[project.optional-dependencies] {name}"
                for name in extras
            },
        )
        readers = {
            name: source
            for source in (extra_source, group_source)
            for name in source.resolver.dependency_groups
        }
        return extra_source, readers

    def feature_name(self, config: WorkspaceConfig, name: str, path: Path) -> str:
        """Return how *config* spells the feature that a group *name* belongs to."""
        if name in config.features:
            return name
        same = [
            feature
            for feature in config.features
            if canonicalize_name(feature) == canonicalize_name(name)
        ]
        if len(same) > 1:
            raise WorkspaceParseError(
                path, f"'{name}' matches several features: {', '.join(same)}."
            )
        return same[0] if same else name

    def expand_requirements(
        self,
        group: _PythonRequirementGroup,
        name: str,
        path: Path,
        *,
        project: str,
        extras: _PythonRequirementGroup,
        parents: tuple[str, ...] = (),
        expanded: set[str] | None = None,
    ) -> Iterator[tuple[Requirement, str]]:
        """Yield requirements of a group or extra with their declaring table.

        A requirement on the project itself stands for the extras it names.

        Each group is expanded once. ``DependencyGroupResolver.resolve`` repeats
        a group for every include, which lets a few nested groups use up memory.
        """
        name = canonicalize_name(name)
        label = f"{project}[{name}]" if group is extras else name
        expanded = set() if expanded is None else expanded
        if label in parents:
            chain = " -> ".join([*parents, label])
            raise WorkspaceParseError(path, f"Dependency group cycle: {chain}")
        if label in expanded:
            return
        expanded.add(label)
        items = group.resolver.lookup(name)
        table_label = group.label(name)
        for item in items:
            if isinstance(item, DependencyGroupInclude):
                references = [(group, item.include_group)]
            elif canonicalize_name(item.name) != project:
                yield item, table_label
                continue
            elif item.specifier or item.url or item.marker:
                raise WorkspaceParseError(
                    path,
                    f"'{item}' refers to the project itself and can only name"
                    " extras, without a version, URL or environment marker.",
                )
            else:
                references = [(extras, extra) for extra in sorted(item.extras)]
            for source, reference in references:
                yield from self.expand_requirements(
                    source,
                    reference,
                    path,
                    project=project,
                    extras=extras,
                    parents=(*parents, label),
                    expanded=expanded,
                )

    def project_dependency_origins(
        self,
        config: WorkspaceConfig,
        data: Mapping[str, Any],
        environment: WorkspaceEnvironment,
        platform: str,
    ) -> Mapping[tuple[str, str], ProjectDependencyOrigin]:
        """Return the standard Python table that declared each dependency."""
        project = data.get("project", {})
        origins: dict[tuple[str, str], ProjectDependencyOrigin] = {}
        if project.get("requires-python") and any(
            feature.is_default for feature in config.resolve_features(environment)
        ):
            origins[("dependencies", "python")] = ProjectDependencyOrigin(
                table="[project] requires-python",
                feature=None,
            )

        path = Path(config.manifest_path)
        groups, extras = self.python_requirement_tables(data, path)
        extra_source, readers = self.python_requirement_sources(groups, extras)
        default = Feature.DEFAULT_NAME
        project_source = _PythonRequirementGroup(
            DependencyGroupResolver({default: project.get("dependencies", [])}),
            {default: "[project] dependencies"},
        )
        sources: list[tuple[str, _PythonRequirementGroup, str]] = []
        for feature in config.resolve_features(environment):
            if feature.is_default:
                sources.append((feature.name, project_source, default))
                default_source = readers.get(default)
                if default_source is not None:
                    sources.append((feature.name, default_source, default))
            else:
                source = readers.get(canonicalize_name(feature.name))
                if source is not None:
                    sources.append((feature.name, source, feature.name))

        conda_dependencies = config.merged_conda_dependencies(environment, platform)
        conda_names = {spec.name for spec in conda_dependencies.values()}
        python = conda_dependencies.get("python")
        subdir = config.platform_subdir(platform)
        project_name = canonicalize_name(project.get("name", ""))
        for feature_name, source, lookup_name in sources:
            for requirement, table in self.expand_requirements(
                source,
                lookup_name,
                path,
                project=project_name,
                extras=extra_source,
            ):
                dependency = replace(
                    PyPIDependency.from_requirement(requirement),
                    name=re.sub("[-_]+", "-", requirement.name).lower(),
                )
                applied = dependency.for_platform(subdir, python)
                if applied is None:
                    continue
                if applied.has_source or applied.when:
                    from conda_pypi.translate import (  # type: ignore[import-untyped]
                        pypi_to_conda_name,
                    )

                    if pypi_to_conda_name(applied.name) in conda_names:
                        continue
                origins[("pypi-dependencies", applied.key)] = ProjectDependencyOrigin(
                    table=table,
                    feature=None if feature_name == default else feature_name,
                )
        return origins

    def project_dependency_origin(
        self,
        config: WorkspaceConfig,
        data: Mapping[str, Any],
        environment: WorkspaceEnvironment,
        dependency_key: str,
        name: str,
        platform: str,
    ) -> ProjectDependencyOrigin | None:
        """Return the standard Python table that declared a resolved dependency."""
        return self.project_dependency_origins(config, data, environment, platform).get(
            (dependency_key, name)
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
