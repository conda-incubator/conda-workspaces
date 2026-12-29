"""Feature-to-environment resolver.

Takes a ``WorkspaceConfig`` and resolves which conda/PyPI packages
need to be installed for a given environment by composing its
constituent features.
"""

from __future__ import annotations

import logging
import os
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING, ClassVar

from conda.exceptions import CondaValueError
from conda.models.version import InvalidVersionSpec, VersionSpec
from packaging.specifiers import InvalidSpecifier, SpecifierSet

from .exceptions import (
    CondaWorkspacesError,
    PlatformError,
    SolveError,
)
from .models import (
    MatchSpec,
    has_match_spec_url_credentials,
    has_url_credentials,
    normalize_package_name,
    redact_url_text,
)
from .terminal import escape_for_console

if TYPE_CHECKING:
    from collections.abc import Generator, Iterable
    from typing import Any, Final

    from conda.models.records import PackageRecord

    from .models import Channel, PyPIDependency, WorkspaceConfig

log = logging.getLogger(__name__)
MAX_RESOLUTION_WORK_ITEMS: Final = 100_000


@dataclass
class ResolvedEnvironment:
    """The fully resolved dependency set for a single environment.

    This is what the environment manager uses to install or update
    a workspace-local conda environment.
    """

    _SYSTEM_REQUIREMENT_NAMES: ClassVar[dict[str, str]] = {
        "libc": "glibc",
        "macos": "osx",
        "windows": "win",
    }

    name: str
    conda_dependencies: dict[str, MatchSpec] = field(default_factory=dict)
    pypi_dependencies: dict[str, PyPIDependency] = field(default_factory=dict)
    merged_pypi_extras: dict[str, PyPIDependency] = field(default_factory=dict)
    channels: list[Channel] = field(default_factory=list)
    platforms: list[str] = field(default_factory=list)
    platform_subdirs: dict[str, str] = field(default_factory=dict)
    activation_scripts: list[str] = field(default_factory=list)
    activation_env: dict[str, str] = field(default_factory=dict)
    system_requirements: dict[str, str] = field(default_factory=dict)
    channel_priority: str | None = None

    def with_absolute_paths(self, root: Path) -> ResolvedEnvironment:
        """Resolve installation inputs against *root*, preserving manifest values.

        Keep symlinks intact so installation can reject them. URL-shaped or
        credential-bearing values remain intact for input validation.
        """
        root = root.expanduser().absolute()
        return replace(
            self,
            activation_scripts=[
                str(root / Path(script).expanduser())
                for script in self.activation_scripts
            ],
            pypi_dependencies={
                name: replace(
                    dependency,
                    path=str(root / Path(dependency.path).expanduser()),
                )
                if dependency.path
                and "://" not in dependency.path
                and not has_url_credentials(dependency.path)
                else dependency
                for name, dependency in self.pypi_dependencies.items()
            },
        )

    def platform_subdir(self, platform: str) -> str:
        """Return the concrete conda subdir for a declared platform name."""
        return self.platform_subdirs.get(platform, platform)

    def apply_conda_overrides(self) -> None:
        """Merge matching PyPI constraints and extras into conda dependencies.

        PyPI dependencies are translated with conda-pypi's name mapping and
        compared exactly with declared conda package names.  Matching PyPI
        requirements contribute their version constraint and extras to the
        conda ``MatchSpec`` and are then removed.  Requirements that contributed
        extras are retained in :attr:`merged_pypi_extras` for manifest export.
        Direct path/git/url sources cannot be merged and raise ``SolveError``.
        Leaves both dependency sets unchanged when ``conda-pypi`` is unavailable.
        """
        if not self.conda_dependencies or not self.pypi_dependencies:
            return
        try:
            from conda_pypi.translate import (  # type: ignore[import-untyped]
                pypi_to_conda_name,
            )
        except ImportError:
            return

        conda_keys_by_name = {
            spec.name: key
            for key, spec in self.conda_dependencies.items()
            if spec.name is not None
        }
        remaining: dict[str, PyPIDependency] = {}
        merged_extras = dict(self.merged_pypi_extras)
        for key, dependency in self.pypi_dependencies.items():
            conda_name = pypi_to_conda_name(dependency.name)
            conda_key = conda_keys_by_name.get(conda_name)
            if conda_key is None:
                remaining[key] = dependency
                continue
            if dependency.path or dependency.git or dependency.url:
                raise SolveError(
                    self.name,
                    f"PyPI dependency '{dependency.redacted()}' has a direct source"
                    f" that conflicts with conda dependency '{conda_name}'.",
                )
            if dependency.extras:
                merged_extras[key] = dependency
            self.conda_dependencies[conda_key] = self._merge_pypi_constraint(
                self.conda_dependencies[conda_key],
                dependency,
            )
        self.pypi_dependencies = remaining
        self.merged_pypi_extras = merged_extras

    def _conda_version_spec(self, spec: str) -> VersionSpec:
        redacted = redact_url_text(spec)
        try:
            specifiers = SpecifierSet(spec)
        except InvalidSpecifier:
            conda_spec = spec
        else:
            parts: list[str] = []
            for specifier in specifiers:
                if specifier.operator == "===":
                    raise SolveError(
                        self.name,
                        f"PyPI version constraint '{redacted}' uses unsupported"
                        " arbitrary-equality operator '==='.",
                    )
                if specifier.operator == "==" and specifier.version.endswith(".*"):
                    parts.append(specifier.version)
                else:
                    parts.append(f"{specifier.operator}{specifier.version}")
            conda_spec = ",".join(parts)
        try:
            return VersionSpec(conda_spec)
        except InvalidVersionSpec as exc:
            raise SolveError(
                self.name,
                f"Invalid PyPI version constraint '{redacted}'.",
            ) from exc

    def _merge_pypi_constraint(
        self,
        spec: MatchSpec,
        dependency: PyPIDependency,
    ) -> MatchSpec:
        fields = {
            name: raw
            for name in MatchSpec.FIELD_NAMES
            if (raw := spec.get_raw_value(name)) is not None
        }
        existing_version = spec.version
        if dependency.spec:
            pypi_version = self._conda_version_spec(dependency.spec)
            merged_version = (
                pypi_version
                if existing_version is None
                else VersionSpec.merge(existing_version, pypi_version)
            )
            fields["version"] = str(merged_version)
        existing_extras = tuple(
            normalize_package_name(extra)
            for extra in spec.get_raw_value("extras") or ()
        )
        extras = tuple(sorted({*existing_extras, *dependency.extras}))
        if extras:
            fields["extras"] = extras
        else:
            fields.pop("extras", None)
        return MatchSpec(**fields)

    def pypi_dependencies_for_export(self) -> dict[str, PyPIDependency]:
        """Return PyPI dependencies to serialize with exported conda specs."""
        exported = dict(self.pypi_dependencies)
        exported.update(self.merged_pypi_extras)
        return exported

    def requested_packages_for_export(
        self,
        exact_packages: Iterable[PackageRecord] | None = None,
    ) -> list[MatchSpec]:
        """Return credential-safe direct conda requirements for an export.

        Conda ``extras`` are stripped because workspace manifests cannot
        represent them; :meth:`pypi_dependencies_for_export` supplies the
        contributing PyPI requirements instead.
        """
        requested_packages: list[MatchSpec] = []
        for dependency in self.conda_dependencies.values():
            if has_match_spec_url_credentials(dependency):
                raise CondaValueError(
                    f"Conda dependency '{dependency.name or 'package'}' cannot be"
                    " exported safely. Configure authentication outside the"
                    " manifest and remove credentials from the package source."
                )
            if dependency.get_raw_value("extras") is None:
                requested_packages.append(dependency)
                continue
            fields = {
                name: raw
                for name in MatchSpec.FIELD_NAMES
                if name != "extras"
                and (raw := dependency.get_raw_value(name)) is not None
            }
            requested_packages.append(MatchSpec(**fields))
        if exact_packages is not None:
            records = tuple(exact_packages)
            unsatisfied = [
                dependency
                for dependency in requested_packages
                if not (dependency.name or "").startswith("__")
                and not any(dependency.match(record) for record in records)
            ]
            if unsatisfied:
                requirements = ", ".join(
                    redact_url_text(str(dependency)) for dependency in unsatisfied
                )
                raise CondaValueError(
                    "Lockfile package records do not satisfy the manifest "
                    f"requirements: {requirements}. Run 'conda workspace lock' "
                    "before exporting."
                )
        return requested_packages

    def resolve_platform_name(
        self,
        requested: str,
        platforms: Iterable[str] | None = None,
    ) -> str:
        """Resolve a requested platform name or subdir to a declared name."""
        candidates = list(platforms or self.platforms)
        if requested in candidates:
            return requested
        matches = [
            platform
            for platform in candidates
            if self.platform_subdir(platform) == requested
        ]
        if matches:
            return matches[0]
        raise PlatformError(
            requested,
            sorted(candidates),
            known_platforms=(*self.platforms, *self.platform_subdirs),
        )

    def system_requirement_version(self, name: str) -> str | None:
        """Look up a system requirement by conda or Pixi-facing virtual name."""
        name = name.removeprefix("__")
        name = self._SYSTEM_REQUIREMENT_NAMES.get(name, name)
        candidates = (
            name,
            *(
                alias
                for alias, canonical in self._SYSTEM_REQUIREMENT_NAMES.items()
                if canonical == name
            ),
        )
        for candidate in candidates:
            version = self.system_requirements.get(
                candidate
            ) or self.system_requirements.get(f"__{candidate}")
            if version:
                return version
        return None

    def system_requirement_specs(self) -> list[MatchSpec]:
        """Return minimum virtual-package versions with conda package names."""
        specs = []
        for name, version in self.system_requirements.items():
            name = name.removeprefix("__")
            name = self._SYSTEM_REQUIREMENT_NAMES.get(name, name)
            specs.append(MatchSpec(f"__{name} >={version}"))
        return specs

    def virtual_package_overrides(self, platform: str) -> dict[str, str]:
        """Return ``CONDA_OVERRIDE_*`` env vars that enable a cross-platform solve.

        Mirrors ``rattler_virtual_packages::VirtualPackages::detect_for_platform``
        from ``rattler``: when we solve for a target that the *host* cannot
        detect a virtual package for (e.g. ``linux-64`` from macOS emits
        no ``__glibc`` record), inject conservative defaults so packages
        gated on those virtuals remain resolvable out of the box.

        Precedence (highest to lowest):

        1. ``CONDA_OVERRIDE_*`` already present in :data:`os.environ` — the
           user is explicitly in charge and this helper returns no entry
           for that key, leaving the existing value untouched.
        2. ``[system-requirements]`` declared in the manifest for the same
           virtual package (e.g. ``glibc = "2.28"``) — used as the override
           so the virtual package record lines up with the spec returned by
           :meth:`system_requirement_specs`.
        3. A conservative built-in baseline (``__linux == 4.18`` and
           ``__glibc == 2.17`` for any non-native linux target,
           ``__osx >= 10.15`` / ``>= 11.0`` for ``osx-64`` / ``osx-arm64``
           cross-compiles, presence-only ``__win`` for win targets).

        ``__cuda`` and ``__archspec`` are *not* seeded — the caller must
        opt in via ``[system-requirements]`` or ``CONDA_OVERRIDE_*`` if
        they want those available.  Native solves (target family matches
        host family) return an empty mapping so byte-for-byte output stays
        unchanged.
        """
        from conda.base.context import context as conda_context

        def family(subdir: str) -> str:
            for fam in ("linux", "osx", "win"):
                if subdir.startswith(f"{fam}-"):
                    return fam
            return ""

        target_family = family(platform)
        if not target_family or family(conda_context.subdir) == target_family:
            return {}

        baseline: dict[str, str] = {}
        if target_family == "linux":
            baseline["CONDA_OVERRIDE_LINUX"] = (
                self.system_requirement_version("linux") or "4.18"
            )
            baseline["CONDA_OVERRIDE_GLIBC"] = (
                self.system_requirement_version("glibc") or "2.17"
            )
        elif target_family == "osx":
            default = "11.0" if platform == "osx-arm64" else "10.15"
            baseline["CONDA_OVERRIDE_OSX"] = (
                self.system_requirement_version("osx") or default
            )
        elif target_family == "win":
            baseline["CONDA_OVERRIDE_WIN"] = (
                self.system_requirement_version("win") or "0"
            )

        return {k: v for k, v in baseline.items() if k not in os.environ}

    @contextmanager
    def scoped_virtual_packages(self, platform: str) -> Generator[None]:
        """Scope :meth:`virtual_package_overrides` around a solver call.

        Conda deprecated :func:`conda.common.io.env_vars` and its siblings
        in 26.9 (removal targeted for 27.3) and recommends
        ``monkeypatch.setenv`` / ``monkeypatch.delenv`` as replacements —
        but those are test-only.  This production path needs to scope
        ``CONDA_OVERRIDE_*`` overrides around a solver call, for which
        upstream does not ship a drop-in replacement, so we keep a small
        local context manager until conda exposes one (tracked in
        ``conda/conda#14095`` / PR ``conda/conda#15728``).
        """
        overrides = self.virtual_package_overrides(platform)
        if not overrides:
            yield
            return
        saved: dict[str, str | None] = {
            name: os.environ.get(name) for name in overrides
        }
        os.environ.update(overrides)
        try:
            yield
        finally:
            for name, previous in saved.items():
                if previous is None:
                    os.environ.pop(name, None)
                else:
                    os.environ[name] = previous

    def solve_for_platform(
        self,
        platform: str,
        *,
        prefix: str | Path,
        update_names: set[str] | None = None,
    ) -> list[PackageRecord]:
        """Solve this environment for *platform* and return package records.

        Uses conda's solver API to resolve dependencies without
        installing, producing the list of exact packages that would be
        installed.  Applies the same transformations as
        :func:`conda_workspaces.envs.install_environment`: PyPI deps
        are translated and merged, system requirements are added as
        virtual package constraints, and channel priority is honoured.
        Full solves require an empty *prefix* so installed packages and
        history cannot affect the result. When *update_names* is supplied,
        *prefix* must contain that platform's locked baseline and only those
        direct roots are made eligible for an update.

        The solver is targeted at *platform* by (a) constructing it
        with ``subdirs=(platform, "noarch")`` and (b) overriding
        ``context._subdir`` for the duration of the solve.  Conda's
        virtual package plugins (``__linux``, ``__osx``, ``__win``)
        gate on ``context.subdir``, so this single override also
        yields the correct cross-platform virtual package set.

        On cross-compiled targets the host cannot detect
        libc/kernel/macOS versions, so
        :meth:`scoped_virtual_packages` seeds conservative
        ``CONDA_OVERRIDE_*`` defaults for the duration of the solve.
        User knobs stay authoritative: explicit ``CONDA_OVERRIDE_*``
        env vars are left untouched, and ``[system-requirements]``
        versions are lifted into the override so ``__glibc >=2.28``
        in the manifest and the baseline record agree.

        Raises :class:`~conda_workspaces.exceptions.SolveError` when
        the solver cannot satisfy the specs or no backend is
        registered.
        """
        from conda.base.constants import UpdateModifier
        from conda.base.context import context as conda_context
        from conda.common.io import captured
        from conda.exceptions import UnsatisfiableError

        from .envs import (
            _build_pypi_specs,
            _channel_priority_override,
        )

        if update_names is None:
            specs = list(self.conda_dependencies.values())
            specs.extend(_build_pypi_specs(self))
        else:
            missing = update_names - self.conda_dependencies.keys()
            if missing:
                names = ", ".join(sorted(missing))
                raise ValueError(
                    f"Cannot update undeclared conda dependencies: {names}"
                )
            specs = [self.conda_dependencies[name] for name in sorted(update_names)]
        specs.extend(self.system_requirement_specs())

        if not specs:
            return []

        solver_backend = (
            conda_context.plugin_manager.get_cached_solver_backend()  # ty: ignore[missing-argument]
        )
        if solver_backend is None:
            raise SolveError(self.name, "No solver backend found", platform=platform)

        subdirs = (platform, "noarch")

        # The solver unconditionally prints ``Collecting package
        # metadata`` and ``Solving environment`` status lines through
        # conda's reporter plugin (even when ``context.quiet`` is set
        # — ``QuietSpinner`` still writes to stdout).  Route stdout
        # and stderr through ``conda.common.io.captured`` so the Rich
        # progress rendered by the caller is the only thing the user
        # sees.  Any captured output is discarded; diagnostics survive
        # via ``SolveError(str(exc))``.
        with (
            self.scoped_virtual_packages(platform),
            _channel_priority_override(self.channel_priority),
            conda_context._override("_subdir", platform),
            conda_context._override("quiet", True),
            captured(),
        ):
            solver_kwargs: dict[str, Any] = (
                {"command": "update"} if update_names is not None else {}
            )
            solver = solver_backend(
                str(prefix),
                list(self.channels),
                subdirs,
                specs_to_add=specs,
                **solver_kwargs,
            )

            try:
                if update_names is not None:
                    return list(
                        solver.solve_final_state(
                            update_modifier=UpdateModifier.FREEZE_INSTALLED,
                            prune=False,
                        )
                    )
                return list(solver.solve_final_state(prune=True))
            except (UnsatisfiableError, SystemExit) as exc:
                raise SolveError(
                    self.name,
                    redact_url_text(str(exc)),
                    platform=platform,
                ) from exc

    def target_platforms(
        self,
        *,
        requested: tuple[str, ...] = (),
        fallback: str,
    ) -> tuple[str, ...]:
        """Return the platforms this environment should emit for.

        :attr:`platforms` is the declared set (feature ∩ workspace,
        already merged by :func:`resolve_environment`); if empty,
        *fallback* (typically the host subdir) is used instead.  When
        *requested* is supplied, the result is the intersection with
        that set, preserving caller-supplied order; any value not in
        the declared set raises :class:`PlatformError`.

        Used by :meth:`WorkspaceContext.envs_from_manifest` to decide
        which platforms a manifest-only export emits, and safe to use
        by any caller that needs the same policy.
        """
        declared_set = set(self.platforms) or {fallback}
        declared = sorted(declared_set)
        if not requested:
            return tuple(declared)
        targets: list[str] = []
        for platform in requested:
            target = self.resolve_platform_name(platform, declared)
            if target not in targets:
                targets.append(target)
        return tuple(targets)


def resolve_environment(
    config: WorkspaceConfig,
    env_name: str,
    platform: str | None = None,
    *,
    _work_budget: list[int] | None = None,
) -> ResolvedEnvironment:
    """Resolve an environment by composing its features.

    Merges conda deps, PyPI deps, channels, activation scripts/env,
    and system requirements across all features in the environment.

    If *platform* is given, target-specific overrides are included
    and platform support is validated.

    A shared *_work_budget* bounds repeated feature merging when callers
    resolve every environment in one workspace.
    """
    env = config.get_environment(env_name)
    features = config.resolve_features(env)

    # Merge platforms: intersect feature-declared platform sets, falling back
    # to workspace-level platforms when no feature narrows or broadens support.
    feature_platforms: set[str] = set()
    for feat in features:
        if feat.platforms:
            if not feature_platforms:
                feature_platforms = set(feat.platforms)
            else:
                feature_platforms &= set(feat.platforms)

    resolved_platforms: list[str]
    if feature_platforms:
        resolved_platforms = sorted(feature_platforms)
    else:
        if any(f.platforms for f in features):
            log.warning(
                "Feature platform intersection for environment '%s' is empty; "
                "falling back to workspace platforms",
                escape_for_console(env_name),
            )
        resolved_platforms = list(config.platforms)

    selected_platform = platform
    if platform and resolved_platforms:
        selected_platform = config.resolve_platform_name(platform, resolved_platforms)

    if _work_budget is not None:
        _work_budget[0] -= config.resolution_work_items(env, selected_platform)
        if _work_budget[0] < 0:
            raise CondaWorkspacesError(
                "Workspace environment resolution work exceeds the allowed limit"
            )

    resolved = ResolvedEnvironment(
        name=env_name,
        channel_priority=config.channel_priority,
        platforms=resolved_platforms,
        platform_subdirs={
            platform: config.platform_subdir(platform)
            for platform in resolved_platforms
        },
    )

    # Merge dependencies
    resolved.conda_dependencies = config.merged_conda_dependencies(
        env,
        selected_platform,
    )
    resolved.pypi_dependencies = config.merged_pypi_dependencies(
        env,
        selected_platform,
    )
    resolved.apply_conda_overrides()
    resolved.channels = config.merged_channels(env)
    resolved.system_requirements = config.merged_system_requirements(
        env,
        selected_platform,
    )

    # Merge activation settings
    for feat in features:
        resolved.activation_scripts.extend(feat.activation_scripts)
        resolved.activation_env.update(feat.activation_env)

    return resolved


def resolve_all_environments(
    config: WorkspaceConfig,
    platform: str | None = None,
) -> dict[str, ResolvedEnvironment]:
    """Resolve all environments in the workspace.

    Returns a dict mapping environment name to its resolved deps. Feature
    inputs are counted before each merge to limit work and retained copies.
    """
    resolved_environments: dict[str, ResolvedEnvironment] = {}
    work_budget = [MAX_RESOLUTION_WORK_ITEMS]
    for name in config.environments:
        resolved = resolve_environment(config, name, platform, _work_budget=work_budget)
        resolved_environments[name] = resolved
    return resolved_environments


def known_platforms(
    config: WorkspaceConfig,
    resolved_envs: Iterable[ResolvedEnvironment] = (),
) -> set[str]:
    """All platforms this workspace could legitimately be solved for.

    Returns the union of workspace-level ``config.platforms`` and any
    feature-declared platforms surfaced through *resolved_envs* (i.e.
    the intersection of feature platforms per environment, falling
    back to ``config.platforms`` when no feature declares any).

    A naive ``config.platforms`` check is not sufficient because
    features may declare platforms beyond the workspace level, and
    those reach the solver through :attr:`ResolvedEnvironment.platforms`
    without being clipped against the workspace set.

    Intended for pre-solve CLI validation of ``--platform`` values
    (so typos like ``lixux-64`` fail before any solver work runs) and
    for surfacing the reachable platform set in
    ``conda workspace info``.  Passing an empty *resolved_envs*
    degrades to "workspace platforms only".
    """
    known: set[str] = set(config.platforms)
    for resolved in resolved_envs:
        known.update(resolved.platforms or ())
    return known
