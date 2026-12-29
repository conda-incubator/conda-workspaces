"""Tests for conda_workspaces.resolver."""

from __future__ import annotations

import sys
import types
from typing import TYPE_CHECKING

import pytest
from conda.models.records import PackageRecord

import conda_workspaces.resolver as resolver_module
from conda_workspaces.exceptions import (
    CondaWorkspacesError,
    EnvironmentNotFoundError,
    PlatformError,
    SolveError,
)
from conda_workspaces.manifests.pyproject_toml import PyprojectTomlParser
from conda_workspaces.models import (
    Channel,
    Environment,
    Feature,
    MatchSpec,
    PyPIDependency,
    WorkspaceConfig,
)
from conda_workspaces.resolver import (
    ResolvedEnvironment,
    known_platforms,
    resolve_all_environments,
    resolve_environment,
)

if TYPE_CHECKING:
    from pathlib import Path


def test_requested_packages_for_export_does_not_require_virtual_lock_records() -> None:
    resolved = ResolvedEnvironment(
        name="default",
        conda_dependencies={
            "python": MatchSpec("python >=3.10"),
            "__osx": MatchSpec("__osx >=13"),
        },
    )
    records = [
        PackageRecord(
            name="python",
            version="3.12.0",
            build="0",
            build_number=0,
            channel="conda-forge",
            subdir="osx-arm64",
        )
    ]

    requested = resolved.requested_packages_for_export(records)

    assert [package.name for package in requested] == ["python", "__osx"]


def test_export_dependencies_split_merged_pypi_extras() -> None:
    resolved = ResolvedEnvironment(
        name="default",
        conda_dependencies={
            "numpy": MatchSpec(
                "numpy >=1,<3",
                channel="conda-forge",
                build="py312_0",
                extras=("extra-one",),
            )
        },
        pypi_dependencies={"requests": PyPIDependency(name="requests", spec=">=2")},
        merged_pypi_extras={
            "numpy": PyPIDependency(name="numpy", spec=">=2", extras=("extra-one",))
        },
    )

    requested = resolved.requested_packages_for_export()
    exported_pypi = resolved.pypi_dependencies_for_export()

    spec = requested[0]
    assert spec.name == "numpy"
    assert str(spec.version) == ">=1,<3"
    assert spec.get_raw_value("build") == "py312_0"
    assert spec.get_raw_value("extras") is None
    assert resolved.conda_dependencies["numpy"].get_raw_value("extras") == (
        "extra-one",
    )
    assert set(exported_pypi) == {"numpy", "requests"}
    assert exported_pypi["numpy"].spec == ">=2"
    assert exported_pypi["numpy"].extras == ("extra-one",)


@pytest.mark.parametrize(
    "env_name, expected_deps",
    [
        ("default", ["python", "numpy"]),
        ("test", ["python", "numpy", "pytest"]),
        ("docs", ["python", "numpy", "sphinx"]),
    ],
    ids=["default", "test-inherits-default", "docs-inherits-default"],
)
def test_resolve_dependencies(sample_config, env_name, expected_deps):
    resolved = resolve_environment(sample_config, env_name)
    assert resolved.name == env_name
    for dep in expected_deps:
        assert dep in resolved.conda_dependencies


def test_resolve_not_found(sample_config):
    with pytest.raises(EnvironmentNotFoundError):
        resolve_environment(sample_config, "nonexistent")


@pytest.mark.parametrize(
    "platform, should_raise",
    [
        ("linux-64", False),
        ("osx-arm64", False),
        ("win-64", False),
        ("linux-aarch64", True),
    ],
    ids=["linux-valid", "osx-valid", "win-valid", "aarch64-invalid"],
)
def test_resolve_platform_validation(sample_config, platform, should_raise):
    if should_raise:
        with pytest.raises(PlatformError):
            resolve_environment(sample_config, "default", platform=platform)
    else:
        resolved = resolve_environment(sample_config, "default", platform=platform)
        assert resolved.name == "default"


def test_resolve_channels(sample_config):
    resolved = resolve_environment(sample_config, "default")
    assert len(resolved.channels) >= 1
    assert resolved.channels[0].canonical_name == "conda-forge"


def test_resolve_all(sample_config):
    all_resolved = resolve_all_environments(sample_config)
    assert set(all_resolved) == {"default", "test", "docs"}


@pytest.mark.parametrize(
    ("feature_count", "environment_count", "limit"),
    [(0, 3, 12), (3, 2, 20)],
    ids=["shared-default-feature", "overlapping-named-features"],
)
def test_resolve_all_bounds_feature_merge_work(
    monkeypatch: pytest.MonkeyPatch,
    feature_count: int,
    environment_count: int,
    limit: int,
) -> None:
    dependency_names = ("python", "numpy", "scipy", "pandas")
    features = {
        "default": Feature(
            name="default",
            conda_dependencies=(
                {dep: MatchSpec(dep) for dep in dependency_names}
                if feature_count == 0
                else {}
            ),
        )
    }
    feature_names = ("one", "two", "three")[:feature_count]
    for name in feature_names:
        features[name] = Feature(
            name=name,
            conda_dependencies={dep: MatchSpec(dep) for dep in dependency_names},
        )
    environment_names = ("default", "dev", "test")[:environment_count]
    config = WorkspaceConfig(
        channels=[Channel("conda-forge")],
        platforms=["linux-64"],
        features=features,
        environments={
            name: Environment(name=name, features=list(feature_names))
            for name in environment_names
        },
    )
    monkeypatch.setattr(resolver_module, "MAX_RESOLUTION_WORK_ITEMS", limit)
    original_resolve = resolver_module.resolve_environment
    resolved_names: list[str] = []

    def record_resolve(config, name, platform=None, **kwargs):
        resolved_names.append(name)
        return original_resolve(config, name, platform, **kwargs)

    monkeypatch.setattr(resolver_module, "resolve_environment", record_resolve)

    with pytest.raises(CondaWorkspacesError, match="resolution work exceeds"):
        resolve_all_environments(config)

    assert resolved_names == ["default", "dev"]


@pytest.mark.parametrize(
    "feature_platforms, expected_platforms",
    [
        (
            {"default": ["linux-64", "osx-arm64"], "narrow": ["linux-64"]},
            ["linux-64"],
        ),
        (
            {"default": None},
            ["linux-64", "win-64"],
        ),
    ],
    ids=["intersection-narrows", "no-feature-platforms-uses-workspace"],
)
def test_resolve_platforms(feature_platforms, expected_platforms):
    """Feature platforms are intersected; fallback to workspace platforms."""
    features = {}
    for name, plats in feature_platforms.items():
        kwargs = {"name": name}
        if name == "default":
            kwargs["conda_dependencies"] = {"python": MatchSpec("python")}
        if plats is not None:
            kwargs["platforms"] = plats
        features[name] = Feature(**kwargs)

    env_name = list(feature_platforms.keys())[-1]
    extra_features = [k for k in feature_platforms if k != "default"]
    environments = {
        "default": Environment(name="default"),
    }
    if env_name != "default":
        environments[env_name] = Environment(name=env_name, features=extra_features)

    config = WorkspaceConfig(
        channels=[Channel("conda-forge")],
        platforms=["linux-64", "osx-arm64", "win-64"]
        if "narrow" in feature_platforms
        else ["linux-64", "win-64"],
        features=features,
        environments=environments,
    )
    resolved = resolve_environment(config, env_name)
    assert resolved.platforms == expected_platforms


@pytest.mark.parametrize(
    ("workspace_platforms", "feature_platforms", "env_features", "expected"),
    [
        pytest.param(
            ["linux-64", "osx-arm64"],
            {"default": None},
            {"default": []},
            {"linux-64", "osx-arm64"},
            id="no-feature-platforms-returns-workspace-set",
        ),
        pytest.param(
            ["linux-64", "osx-arm64"],
            {"default": None, "gpu": ["linux-64"]},
            {"default": [], "gpu": ["gpu"]},
            {"linux-64", "osx-arm64"},
            id="narrowing-feature-does-not-shrink-known-set",
        ),
        pytest.param(
            ["linux-64", "osx-arm64"],
            {"default": None, "windows": ["win-64"]},
            {"default": [], "windows": ["windows"]},
            {"linux-64", "osx-arm64", "win-64"},
            id="broadening-feature-adds-to-known-set",
        ),
        pytest.param(
            [],
            {"default": ["linux-64", "win-64"]},
            {"default": []},
            {"linux-64", "win-64"},
            id="features-supply-platforms-when-workspace-has-none",
        ),
    ],
)
def test_known_platforms(
    workspace_platforms: list[str],
    feature_platforms: dict[str, list[str] | None],
    env_features: dict[str, list[str]],
    expected: set[str],
) -> None:
    """``known_platforms`` unions workspace + reachable feature platforms."""
    features: dict[str, Feature] = {}
    for name, plats in feature_platforms.items():
        kwargs: dict[str, object] = {"name": name}
        if name == "default":
            kwargs["conda_dependencies"] = {"python": MatchSpec("python")}
        if plats is not None:
            kwargs["platforms"] = plats
        features[name] = Feature(**kwargs)

    environments = {
        env_name: Environment(
            name=env_name,
            features=[f for f in feats if f != "default"],
        )
        for env_name, feats in env_features.items()
    }

    config = WorkspaceConfig(
        channels=[Channel("conda-forge")],
        platforms=workspace_platforms,
        features=features,
        environments=environments,
    )
    resolved_envs = resolve_all_environments(config)
    assert known_platforms(config, resolved_envs.values()) == expected


def test_known_platforms_without_resolved_envs() -> None:
    """Degrades to workspace-only when ``resolved_envs`` is empty."""
    config = WorkspaceConfig(
        channels=[Channel("conda-forge")],
        platforms=["linux-64", "osx-arm64"],
        features={"default": Feature(name="default")},
    )
    assert known_platforms(config) == {"linux-64", "osx-arm64"}


def test_resolve_activation_merged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Activation scripts and env vars are merged across features."""
    root = tmp_path / "workspace"
    root.mkdir()
    monkeypatch.chdir(tmp_path)
    absolute_script = str(tmp_path / "dev.sh")
    default_feat = Feature(
        name="default",
        activation_scripts=["base.sh"],
        activation_env={"BASE": "1"},
    )
    dev_feat = Feature(
        name="dev",
        activation_scripts=[absolute_script],
        activation_env={"DEV": "1"},
    )
    config = WorkspaceConfig(
        root=str(root),
        channels=[Channel("conda-forge")],
        platforms=["linux-64"],
        features={"default": default_feat, "dev": dev_feat},
        environments={
            "default": Environment(name="default"),
            "dev": Environment(name="dev", features=["dev"]),
        },
    )
    resolved = resolve_environment(config, "dev")
    installation = resolved.with_absolute_paths(root)

    assert installation.activation_scripts == [
        str(root / "base.sh"),
        absolute_script,
    ]
    assert installation.activation_env == {"BASE": "1", "DEV": "1"}
    assert resolved.activation_scripts == ["base.sh", absolute_script]
    assert default_feat.activation_scripts == ["base.sh"]


@pytest.mark.parametrize("source", ["relative", "absolute", "url-shaped", "token-path"])
def test_with_absolute_paths_preserves_target_sources(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source: str
) -> None:
    root = tmp_path / "workspace"
    root.mkdir()
    monkeypatch.chdir(tmp_path)
    path = {
        "relative": "packages/local",
        "absolute": str(tmp_path / "local"),
        "url-shaped": "https://user:secret@example.invalid/local",
        "token-path": "t/synthetic-token/private",
    }[source]
    dependency = PyPIDependency(name="local", path=path, editable=True)
    registry_dependency = PyPIDependency(name="requests", spec=">=2")
    config = WorkspaceConfig(
        root=str(root),
        platforms=["linux-cuda"],
        platform_subdirs={"linux-cuda": "linux-64"},
        features={
            "default": Feature(
                name="default",
                pypi_dependencies={
                    "local": PyPIDependency(name="local", path="base"),
                    "requests": registry_dependency,
                },
                target_pypi_dependencies={
                    "linux-64": {"local": PyPIDependency(name="local", path="linux")},
                },
            ),
        },
        environments={
            "default": Environment(
                name="default",
                target_pypi_dependencies={"linux-cuda": {"local": dependency}},
            ),
        },
    )
    resolved = resolve_environment(config, "default", "linux-64")

    installation = resolved.with_absolute_paths(root)

    expected_path = str(root / path) if source == "relative" else path
    assert installation.pypi_dependencies["local"].path == expected_path
    assert installation.pypi_dependencies["local"].editable
    assert installation.pypi_dependencies["requests"] == registry_dependency
    assert resolved.pypi_dependencies["local"].path == path
    assert dependency.to_toml() == {"path": path, "editable": True}


@pytest.mark.parametrize(
    ("name", "canonical"),
    [
        ("glibc", "glibc"),
        ("libc", "glibc"),
        ("osx", "osx"),
        ("macos", "osx"),
        ("win", "win"),
        ("windows", "win"),
        ("linux", "linux"),
        ("cuda", "cuda"),
    ],
    ids=["glibc", "libc", "osx", "macos", "win", "windows", "linux", "cuda"],
)
@pytest.mark.parametrize("prefix", ["", "__"], ids=["manifest", "virtual"])
def test_system_requirement_specs(name: str, canonical: str, prefix: str) -> None:
    resolved = ResolvedEnvironment(
        name="default", system_requirements={f"{prefix}{name}": "2.17"}
    )

    specs = resolved.system_requirement_specs()

    assert specs == [MatchSpec(f"__{canonical} >=2.17")]
    assert resolved.system_requirement_version(canonical) == "2.17"
    assert resolved.system_requirement_version(f"{prefix}{name}") == "2.17"


def test_resolve_system_requirements_merged():
    """System requirements are merged across features."""
    default_feat = Feature(
        name="default",
        system_requirements={"glibc": "2.17"},
    )
    gpu_feat = Feature(
        name="gpu",
        system_requirements={"cuda": "12.0"},
    )
    config = WorkspaceConfig(
        channels=[Channel("conda-forge")],
        platforms=["linux-64"],
        features={"default": default_feat, "gpu": gpu_feat},
        environments={
            "default": Environment(name="default"),
            "gpu": Environment(name="gpu", features=["gpu"]),
        },
    )
    resolved = resolve_environment(config, "gpu")
    assert resolved.system_requirements == {"glibc": "2.17", "cuda": "12.0"}


@pytest.mark.parametrize(
    ("platform", "expected"),
    [
        pytest.param("linux-64", {"cuda": "12.0", "glibc": "2.28"}, id="linux"),
        pytest.param("osx-arm64", {"cuda": "12.0", "osx": "13.0"}, id="osx"),
        pytest.param("win-64", {"cuda": "12.0"}, id="win"),
    ],
)
def test_resolve_system_requirements_with_rich_platform(
    platform: str,
    expected: dict[str, str],
) -> None:
    """Rich-platform requirements are merged only for their platform."""
    default_feat = Feature(
        name="default",
        system_requirements={"cuda": "12.0"},
    )
    config = WorkspaceConfig(
        channels=[Channel("conda-forge")],
        platforms=["linux-64", "osx-arm64", "win-64"],
        platform_system_requirements={
            "linux-64": {"glibc": "2.28"},
            "osx-arm64": {"osx": "13.0"},
        },
        features={"default": default_feat},
        environments={
            "default": Environment(name="default"),
        },
    )

    resolved = resolve_environment(config, "default", platform=platform)
    assert resolved.system_requirements == expected


def test_resolve_named_rich_platform_from_subdir() -> None:
    """A host subdir can select a Pixi-named rich platform."""
    default_feat = Feature(
        name="default",
        conda_dependencies={"python": MatchSpec("python")},
        target_conda_dependencies={"linux-64": {"gcc": MatchSpec("gcc")}},
    )
    gpu_feat = Feature(
        name="gpu",
        platforms=["linux-64-cuda"],
        target_conda_dependencies={
            "linux-64-cuda": {"cuda-version": MatchSpec("cuda-version=12")}
        },
    )
    config = WorkspaceConfig(
        channels=[Channel("conda-forge")],
        platforms=["linux-64-cuda"],
        platform_subdirs={"linux-64-cuda": "linux-64"},
        platform_system_requirements={"linux-64-cuda": {"cuda": "12.0"}},
        features={"default": default_feat, "gpu": gpu_feat},
        environments={
            "default": Environment(name="default"),
            "gpu": Environment(name="gpu", features=["gpu"]),
        },
    )

    resolved = resolve_environment(config, "gpu", platform="linux-64")

    assert resolved.platforms == ["linux-64-cuda"]
    assert resolved.platform_subdir("linux-64-cuda") == "linux-64"
    assert set(resolved.conda_dependencies) == {"python", "gcc", "cuda-version"}
    assert resolved.system_requirements == {"cuda": "12.0"}


@pytest.mark.parametrize(
    "priority, expected",
    [
        ("strict", "strict"),
        (None, None),
    ],
    ids=["explicit-strict", "default-none"],
)
def test_resolve_channel_priority(priority, expected):
    """channel_priority is propagated (or defaults to None)."""
    kwargs = {
        "channels": [Channel("conda-forge")],
        "platforms": ["linux-64"],
        "features": {"default": Feature(name="default")},
        "environments": {"default": Environment(name="default")},
    }
    if priority is not None:
        kwargs["channel_priority"] = priority
    config = WorkspaceConfig(**kwargs)
    resolved = resolve_environment(config, "default")
    assert resolved.channel_priority == expected


@pytest.mark.parametrize(
    ("requested", "suggestion"),
    [("gpu-linux", None), ("gpu-linx", "gpu-linux")],
    ids=["known-custom", "custom-typo"],
)
def test_resolve_platform_error_recognizes_excluded_custom_name(
    requested: str, suggestion: str | None
) -> None:
    config = ResolvedEnvironment(
        name="gpu",
        platforms=["gpu-linux", "osx-arm64"],
        platform_subdirs={"gpu-linux": "linux-64"},
    )

    with pytest.raises(PlatformError) as caught:
        config.resolve_platform_name(requested, ["osx-arm64"])

    error = caught.value
    assert ("Unknown platform" in error.error_message) is (suggestion is not None)
    suggestions = [hint for hint in error.hints if hint.startswith("Did you mean")]
    assert suggestions == ([f"Did you mean '{suggestion}'?"] if suggestion else [])


@pytest.mark.parametrize(
    ("feature_conda", "target_conda", "platform", "conda_name", "overridden"),
    [
        pytest.param(
            {"my-pkg": MatchSpec("my-pkg >=1")},
            {},
            "linux-64",
            "my-pkg",
            True,
            id="same-feature-name-normalization",
        ),
        pytest.param(
            {"numpy": MatchSpec("numpy >=1")},
            {"osx-arm64": {"My-Pkg": MatchSpec("my-pkg >=2")}},
            "osx-arm64",
            "My-Pkg",
            True,
            id="target-platform-override",
        ),
        pytest.param(
            {"numpy": MatchSpec("numpy >=1")},
            {"osx-arm64": {"My-Pkg": MatchSpec("my-pkg >=2")}},
            "linux-64",
            "numpy",
            False,
            id="target-platform-other-platform",
        ),
    ],
)
def test_conda_dependency_overrides_matching_pypi_dependency(
    feature_conda: dict[str, MatchSpec],
    target_conda: dict[str, dict[str, MatchSpec]],
    platform: str,
    conda_name: str,
    overridden: bool,
) -> None:
    default_feature = Feature(
        name="default",
        conda_dependencies=feature_conda,
        pypi_dependencies={
            "My-Pkg": PyPIDependency(name="My-Pkg", spec=">=1"),
            "requests": PyPIDependency(name="requests", spec=">=2"),
        },
        target_conda_dependencies=target_conda,
    )
    config = WorkspaceConfig(
        channels=[Channel("conda-forge")],
        platforms=["linux-64", "osx-arm64"],
        features={"default": default_feature},
        environments={"default": Environment(name="default")},
    )

    resolved = resolve_environment(config, "default", platform=platform)

    assert conda_name in resolved.conda_dependencies
    assert "requests" in resolved.pypi_dependencies
    if overridden:
        assert "My-Pkg" not in resolved.pypi_dependencies
        assert resolved.conda_dependencies[conda_name].version is not None
    else:
        assert "My-Pkg" in resolved.pypi_dependencies
    assert "My-Pkg" in default_feature.pypi_dependencies


def test_dependency_group_conda_override_across_features(tmp_path) -> None:
    manifest = tmp_path / "pyproject.toml"
    manifest.write_text(
        """\
[tool.conda.workspace]
channels = ["conda-forge"]
platforms = ["linux-64"]

[tool.conda.dependencies]
My-Pkg = ">=1"

[dependency-groups]
test = ["my-pkg>=2", "requests>=2"]

[tool.conda.environments]
test = { features = ["test"] }
""",
        encoding="utf-8",
    )
    config = PyprojectTomlParser().parse(manifest)

    default = resolve_environment(config, "default")
    assert "my-pkg" not in default.pypi_dependencies
    test = resolve_environment(config, "test")
    assert "My-Pkg" in test.conda_dependencies
    assert set(str(test.conda_dependencies["My-Pkg"].version).split(",")) == {
        ">=1",
        ">=2",
    }
    assert "my-pkg" not in test.pypi_dependencies
    assert "requests" in test.pypi_dependencies


@pytest.mark.parametrize(
    ("feature_key", "expected_key"),
    [
        pytest.param("My_Pkg", "My_Pkg", id="mixed-case"),
        pytest.param("my_pkg", "my_pkg", id="underscore"),
    ],
)
def test_resolve_overrides_pypi_dependency_by_normalized_name(
    tmp_path: Path,
    feature_key: str,
    expected_key: str,
) -> None:
    manifest = tmp_path / "pyproject.toml"
    manifest.write_text(
        f"""\
[tool.conda.workspace]
channels = ["conda-forge"]
platforms = ["linux-64"]

[project]
name = "proj"
dependencies = ["my-pkg>=1"]

[tool.conda.feature.dev.pypi-dependencies]
{feature_key} = ">=2"

[tool.conda.environments]
dev = {{ features = ["dev"] }}
""",
        encoding="utf-8",
    )
    config = PyprojectTomlParser().parse(manifest)

    resolved = resolve_environment(config, "dev")

    assert list(resolved.pypi_dependencies) == [expected_key]
    assert resolved.pypi_dependencies[expected_key].spec == ">=2"


@pytest.fixture
def fake_pypi_translate(monkeypatch: pytest.MonkeyPatch):
    def install(names: dict[str, str] | None = None) -> None:
        conda_pypi = types.ModuleType("conda_pypi")
        translate = types.ModuleType("conda_pypi.translate")
        mapping = names or {}

        def pypi_to_conda_name(name: str) -> str:
            canonical = name.lower().replace("_", "-")
            return mapping.get(canonical, canonical)

        translate.pypi_to_conda_name = pypi_to_conda_name
        monkeypatch.setitem(sys.modules, "conda_pypi", conda_pypi)
        monkeypatch.setitem(sys.modules, "conda_pypi.translate", translate)

    return install


def test_resolve_environment_filters_conda_pypi_aliases(
    fake_pypi_translate,
) -> None:
    fake_pypi_translate({"torch": "pytorch"})
    default_feature = Feature(
        name="default",
        conda_dependencies={"pytorch": MatchSpec("pytorch >=2")},
        pypi_dependencies={
            "torch": PyPIDependency(name="torch", spec=">=2", extras=("cpu",)),
            "requests": PyPIDependency(name="requests", spec=">=2"),
        },
    )
    config = WorkspaceConfig(
        channels=[Channel("conda-forge")],
        platforms=["linux-64"],
        features={"default": default_feature},
        environments={"default": Environment(name="default")},
    )

    resolved = resolve_environment(config, "default")

    spec = resolved.conda_dependencies["pytorch"]
    assert spec.version is not None
    assert str(spec.version) == ">=2"
    assert spec.get_raw_value("extras") == ("cpu",)
    assert set(resolved.pypi_dependencies) == {"requests"}
    assert set(resolved.merged_pypi_extras) == {"torch"}
    assert resolved.merged_pypi_extras["torch"].extras == ("cpu",)


def test_apply_conda_overrides_merges_versions_and_extras(
    fake_pypi_translate,
) -> None:
    fake_pypi_translate()
    resolved = ResolvedEnvironment(
        name="default",
        conda_dependencies={
            "numpy": MatchSpec(
                "numpy >=1,<3",
                channel="conda-forge",
                build="py312_0",
                extras=("extra_one",),
            )
        },
        pypi_dependencies={
            "numpy": PyPIDependency(name="numpy", spec=">=2", extras=("extra-one",)),
        },
    )

    resolved.apply_conda_overrides()

    assert resolved.pypi_dependencies == {}
    assert set(resolved.merged_pypi_extras) == {"numpy"}
    assert resolved.merged_pypi_extras["numpy"].extras == ("extra-one",)
    spec = resolved.conda_dependencies["numpy"]
    assert set(str(spec.version).split(",")) == {">=1", "<3", ">=2"}
    assert spec.get_raw_value("extras") == ("extra-one",)
    assert spec.get_raw_value("build") == "py312_0"
    assert spec.get_raw_value("channel").canonical_name == "conda-forge"


def test_apply_conda_overrides_preserves_conda_version_without_pypi_spec(
    fake_pypi_translate,
) -> None:
    fake_pypi_translate()
    resolved = ResolvedEnvironment(
        name="default",
        conda_dependencies={"numpy": MatchSpec("numpy >=1")},
        pypi_dependencies={"numpy": PyPIDependency(name="numpy")},
    )

    resolved.apply_conda_overrides()

    assert resolved.pypi_dependencies == {}
    assert resolved.merged_pypi_extras == {}
    assert str(resolved.conda_dependencies["numpy"].version) == ">=1"


def test_apply_conda_overrides_uses_pypi_version_without_conda_version(
    fake_pypi_translate,
) -> None:
    fake_pypi_translate()
    resolved = ResolvedEnvironment(
        name="default",
        conda_dependencies={"numpy": MatchSpec("numpy")},
        pypi_dependencies={"numpy": PyPIDependency(name="numpy", spec=">=2")},
    )

    resolved.apply_conda_overrides()

    assert resolved.pypi_dependencies == {}
    assert str(resolved.conda_dependencies["numpy"].version) == ">=2"


@pytest.mark.parametrize(
    ("pypi_spec", "matching", "non_matching"),
    [
        pytest.param("==1.*", "1.5", "2.0", id="compatible-wildcard"),
        pytest.param("!=1.*", "2.0", "1.5", id="excluded-wildcard"),
    ],
)
def test_apply_conda_overrides_translates_pypi_specifiers(
    fake_pypi_translate,
    pypi_spec: str,
    matching: str,
    non_matching: str,
) -> None:
    fake_pypi_translate()
    resolved = ResolvedEnvironment(
        name="default",
        conda_dependencies={"numpy": MatchSpec("numpy >=1")},
        pypi_dependencies={
            "numpy": PyPIDependency(name="numpy", spec=pypi_spec),
        },
    )

    resolved.apply_conda_overrides()

    assert resolved.pypi_dependencies == {}
    version = resolved.conda_dependencies["numpy"].version
    assert version is not None
    assert version.match(matching)
    assert not version.match(non_matching)


def test_apply_conda_overrides_accepts_legacy_wildcard_pypi_spec(
    fake_pypi_translate,
) -> None:
    fake_pypi_translate()
    resolved = ResolvedEnvironment(
        name="default",
        conda_dependencies={"numpy": MatchSpec("numpy >=1")},
        pypi_dependencies={
            "numpy": PyPIDependency(name="numpy", spec="*"),
        },
    )

    resolved.apply_conda_overrides()

    assert resolved.pypi_dependencies == {}
    version = resolved.conda_dependencies["numpy"].version
    assert version is not None
    assert version.match("2.0")


@pytest.mark.parametrize(
    ("pypi_spec", "expected"),
    [
        pytest.param("===1.0", "arbitrary-equality", id="arbitrary-equality"),
        pytest.param(
            ">=1; python_version < '3'",
            "invalid pypi version constraint",
            id="invalid-legacy-specifier",
        ),
    ],
)
def test_apply_conda_overrides_rejects_unsupported_pypi_specifiers(
    fake_pypi_translate,
    pypi_spec: str,
    expected: str,
) -> None:
    fake_pypi_translate()
    resolved = ResolvedEnvironment(
        name="default",
        conda_dependencies={"numpy": MatchSpec("numpy >=1")},
        pypi_dependencies={
            "numpy": PyPIDependency(name="numpy", spec=pypi_spec),
        },
    )

    with pytest.raises(SolveError) as exc_info:
        resolved.apply_conda_overrides()

    assert expected in str(exc_info.value).lower()


@pytest.mark.parametrize(
    "conda_name, pypi_name, mapping",
    [
        pytest.param(
            "generic",
            "generic-pypi",
            {"generic-pypi": "python-generic"},
            id="translated-alias-does-not-match-other-conda-name",
        ),
        pytest.param(
            "my.pkg",
            "my-pkg",
            {},
            id="dots-preserved-in-conda-name-space",
        ),
    ],
)
def test_apply_conda_overrides_requires_exact_conda_name(
    fake_pypi_translate,
    conda_name: str,
    pypi_name: str,
    mapping: dict[str, str],
) -> None:
    fake_pypi_translate(mapping)
    conda_spec = MatchSpec(f"{conda_name} >=1")
    pypi_dependency = PyPIDependency(name=pypi_name, spec=">=2")
    resolved = ResolvedEnvironment(
        name="default",
        conda_dependencies={conda_name: conda_spec},
        pypi_dependencies={pypi_name: pypi_dependency},
    )

    resolved.apply_conda_overrides()

    assert resolved.conda_dependencies[conda_name] == conda_spec
    assert resolved.pypi_dependencies[pypi_name] == pypi_dependency


@pytest.mark.parametrize(
    "dependency, secret",
    [
        pytest.param(
            PyPIDependency(name="pkg", path="./pkg"),
            None,
            id="path",
        ),
        pytest.param(
            PyPIDependency(
                name="pkg",
                git="https://user:secret@example.com/repo.git",
            ),
            "secret",
            id="git",
        ),
        pytest.param(
            PyPIDependency(
                name="pkg",
                url="https://user:secret@example.com/pkg.whl",
            ),
            "secret",
            id="url",
        ),
    ],
)
def test_apply_conda_overrides_rejects_shadowed_direct_sources(
    fake_pypi_translate,
    dependency: PyPIDependency,
    secret: str | None,
) -> None:
    fake_pypi_translate()
    resolved = ResolvedEnvironment(
        name="default",
        conda_dependencies={"pkg": MatchSpec("pkg >=1")},
        pypi_dependencies={"pkg": dependency},
    )

    with pytest.raises(SolveError) as exc_info:
        resolved.apply_conda_overrides()

    message = str(exc_info.value)
    assert "direct source" in message
    assert "pkg" in message
    if secret is not None:
        assert secret not in message


def test_apply_conda_overrides_without_conda_pypi(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setitem(sys.modules, "conda_pypi", None)
    monkeypatch.setitem(sys.modules, "conda_pypi.translate", None)
    conda_spec = MatchSpec("numpy >=1")
    pypi_dependency = PyPIDependency(name="numpy", spec=">=2")
    resolved = ResolvedEnvironment(
        name="default",
        conda_dependencies={"numpy": conda_spec},
        pypi_dependencies={"numpy": pypi_dependency},
    )

    resolved.apply_conda_overrides()

    assert resolved.conda_dependencies == {"numpy": conda_spec}
    assert resolved.pypi_dependencies == {"numpy": pypi_dependency}
