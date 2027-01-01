"""Tests for conda_workspaces.manifests.pixi_toml (pixi.toml parser)."""

from __future__ import annotations

from pathlib import Path

import pytest

from conda_workspaces.exceptions import WorkspaceParseError
from conda_workspaces.manifests.pixi_toml import PixiTomlParser


@pytest.fixture
def parser():
    return PixiTomlParser()


@pytest.mark.parametrize(
    "filename, expected",
    [
        ("pixi.toml", True),
        ("pyproject.toml", False),
        ("conda.toml", False),
    ],
    ids=["pixi-toml", "pyproject-toml", "conda-toml"],
)
def test_can_handle(parser, filename, expected):
    assert parser.can_handle(Path(filename)) is expected


def test_has_workspace(parser, sample_pixi_toml):
    assert parser.has_workspace(sample_pixi_toml)


def test_has_workspace_false(parser, tmp_path):
    path = tmp_path / "pixi.toml"
    path.write_text('[dependencies]\npython = ">=3.10"\n', encoding="utf-8")
    assert not parser.has_workspace(path)


def test_parse_basic(parser, sample_pixi_toml):
    config = parser.parse(sample_pixi_toml)
    assert config.name == "test-project"
    assert config.version == "0.1.0"
    assert len(config.channels) == 1
    assert config.channels[0].canonical_name == "conda-forge"
    assert "linux-64" in config.platforms
    assert "osx-arm64" in config.platforms


def test_parse_default_dependencies(parser, sample_pixi_toml):
    config = parser.parse(sample_pixi_toml)
    default = config.features["default"]
    assert "python" in default.conda_dependencies
    assert str(default.conda_dependencies["python"].version) == ">=3.10"
    assert "numpy" in default.conda_dependencies


def test_parse_workspace_dependency_inheritance(tmp_path: Path):
    content = """\
[workspace]
name = "workspace-deps"
channels = ["conda-forge"]
platforms = ["linux-64"]

[workspace.dependencies]
numpy = "1.*"
cmake = { version = ">=3.28", channel = "conda-forge" }

[dependencies]
python = ">=3.12"
numpy = { workspace = true }

[feature.build.dependencies]
cmake = { workspace = true, build = "h*" }
"""
    path = tmp_path / "pixi.toml"
    path.write_text(content, encoding="utf-8")

    config = PixiTomlParser().parse(path)
    assert str(config.workspace_dependencies["numpy"].version) == "1.*"

    default = config.features["default"]
    assert str(default.conda_dependencies["numpy"].version) == "1.*"

    build = config.features["build"]
    cmake = build.conda_dependencies["cmake"]
    assert str(cmake.version) == ">=3.28"
    assert cmake.get_raw_value("channel") == "https://conda.anaconda.org/conda-forge"
    assert cmake.get_raw_value("build") == "h*"


def test_parse_features(parser, sample_pixi_toml):
    config = parser.parse(sample_pixi_toml)
    assert "test" in config.features
    assert "docs" in config.features
    test_feat = config.features["test"]
    assert "pytest" in test_feat.conda_dependencies


def test_parse_environments(parser, sample_pixi_toml):
    config = parser.parse(sample_pixi_toml)
    assert "default" in config.environments
    assert "test" in config.environments
    assert "docs" in config.environments
    test_env = config.environments["test"]
    assert test_env.features == ["test"]


def test_parse_with_targets(tmp_path):
    content = """\
[workspace]
name = "target-test"
channels = ["conda-forge"]
platforms = ["linux-64", "osx-arm64", "win-64"]

[dependencies]
python = ">=3.10"

[target.linux-64.dependencies]
gcc = ">=12"
"""
    path = tmp_path / "pixi.toml"
    path.write_text(content, encoding="utf-8")

    parser = PixiTomlParser()
    config = parser.parse(path)
    default = config.features["default"]
    assert "linux-64" in default.target_conda_dependencies
    assert "gcc" in default.target_conda_dependencies["linux-64"]


def test_parse_rich_platform_system_requirements(tmp_path):
    content = """\
[workspace]
name = "rich-platform-sysreq-test"
channels = ["conda-forge"]
platforms = [
  "osx-arm64",
  { platform = "linux-64", libc = "2.28" },
  { platform = "linux-aarch64", libc = "2.28" },
]
"""
    path = tmp_path / "pixi.toml"
    path.write_text(content, encoding="utf-8")

    parser = PixiTomlParser()
    config = parser.parse(path)
    assert config.platforms == ["osx-arm64", "linux-64", "linux-aarch64"]
    assert config.platform_system_requirements == {
        "linux-64": {"glibc": "2.28"},
        "linux-aarch64": {"glibc": "2.28"},
    }


@pytest.mark.parametrize("key", ["subdir", "platform"])
def test_parse_named_rich_platforms(tmp_path: Path, key: str) -> None:
    content = f"""\
[workspace]
name = "rich-platform-name-test"
channels = ["conda-forge"]
platforms = [
  {{ {key} = "linux-64", cuda = "12.0", glibc = "2.28" }},
  {{name="jetson-nano", {key}="linux-aarch64", cuda="12.8", archspec="armv8-a"}},
  {{ name = "osx-arm64" }},
]

[feature.gpu]
platforms = ["linux-64-cuda-12-0", "jetson-nano"]
"""
    path = tmp_path / "pixi.toml"
    path.write_text(content, encoding="utf-8")

    config = PixiTomlParser().parse(path)

    assert config.platforms == [
        "linux-64-cuda-12-0",
        "jetson-nano",
        "osx-arm64",
    ]
    assert config.platform_subdirs == {
        "linux-64-cuda-12-0": "linux-64",
        "jetson-nano": "linux-aarch64",
        "osx-arm64": "osx-arm64",
    }
    assert config.platform_system_requirements == {
        "linux-64-cuda-12-0": {"cuda": "12.0", "glibc": "2.28"},
        "jetson-nano": {"cuda": "12.8", "archspec": "armv8-a"},
    }
    assert config.features["gpu"].platforms == [
        "linux-64-cuda-12-0",
        "jetson-nano",
    ]


@pytest.mark.parametrize(
    ("requirement", "name", "requirements"),
    [
        (
            'cuda = { driver = "12.0", arch = "8.6" }',
            "linux-64-cuda-12-0-cuda-arch-8-6",
            {"cuda": "12.0", "__cuda_arch": "8.6"},
        ),
        ('cuda = { driver = "12.0" }', "linux-64-cuda-12-0", {"cuda": "12.0"}),
        ("amdgpu = true", "linux-64-amdgpu-0", {"__amdgpu": "0"}),
        (
            'amdgpu = "gfx90a"',
            "linux-64-amdgpu-0-amdgpu-arch-9-0-10",
            {"__amdgpu": "0", "__amdgpu_arch": "9.0.10"},
        ),
        (
            'archspec = "x86_64_v3", amdgpu = "gfx1100"',
            "linux-64-amdgpu-0-archspec-x86-64-v3-amdgpu-arch-11-0-0",
            {"archspec": "x86_64_v3", "__amdgpu": "0", "__amdgpu_arch": "11.0.0"},
        ),
        (
            'libc = { family = "musl", version = "1.2" }',
            "linux-64-musl-1-2",
            {"__musl": "1.2"},
        ),
    ],
    ids=[
        "cuda-driver-and-arch",
        "cuda-driver",
        "amdgpu-true",
        "amdgpu-target",
        "amdgpu-name-order",
        "libc-musl",
    ],
)
def test_parse_rich_platform_requirement_forms(
    tmp_path: Path, requirement: str, name: str, requirements: dict[str, str]
) -> None:
    path = tmp_path / "pixi.toml"
    path.write_text(
        f"""\
[workspace]
name = "requirement-form-test"
channels = ["conda-forge"]
platforms = [{{ subdir = "linux-64", {requirement} }}]
""",
        encoding="utf-8",
    )
    parser = PixiTomlParser()

    config = parser.parse(path)

    assert config.platform_system_requirements == {name: requirements}
    assert parser.parse_workspace_platforms(config.platforms_for_toml(), path) == (
        [name],
        {name: "linux-64"},
        {name: requirements},
    )


@pytest.mark.parametrize(
    ("platform_entries", "match"),
    [
        pytest.param(
            '  "linux-64",\n  { name = "linux-64", platform = "linux-64" },',
            "Duplicate workspace platform name",
            id="duplicate-name",
        ),
        pytest.param(
            "  42,",
            "strings or inline tables",
            id="non-table-entry",
        ),
        pytest.param(
            '  { cuda = "12.0" },',
            "must set `subdir` or `name`",
            id="missing-name-and-subdir",
        ),
        pytest.param(
            '  { name = "linux-64-cuda", cuda = "12.0" },',
            "must also set `subdir`",
            id="custom-name-without-subdir",
        ),
        pytest.param(
            '  { name = "osx-arm64", platform = "linux-64" },',
            "must use the same `subdir` value",
            id="subdir-name-mismatch",
        ),
        pytest.param(
            '  { subdir = "linux-64", platform = "linux-64" },',
            "cannot set both `subdir` and `platform`",
            id="subdir-and-platform",
        ),
        pytest.param(
            '  { subdir = "linux-64", cuda = { arch = "8.6" } },',
            "`cuda` table must set `driver`",
            id="cuda-arch-only",
        ),
        pytest.param(
            '  { subdir = "linux-64", cuda = {} },',
            "`cuda` table must set `driver`",
            id="cuda-empty",
        ),
        pytest.param(
            '  { subdir = "linux-64", cuda = { driver = "12.0", drivers = "x" } },',
            "`cuda` table must set `driver`",
            id="cuda-unknown-key",
        ),
        pytest.param(
            '  { subdir = "linux-64", cuda = { driver = 12.0 } },',
            "`cuda` table must set `driver`",
            id="cuda-number",
        ),
        pytest.param(
            '  { subdir = "linux-64", amdgpu = false },',
            "`amdgpu` must be `true` or an AMDGPU target name",
            id="amdgpu-false",
        ),
        pytest.param(
            '  { subdir = "linux-64", amdgpu = "9.0.10" },',
            "`amdgpu` must be `true` or an AMDGPU target name",
            id="amdgpu-version",
        ),
        pytest.param(
            '  { subdir = "linux-64", amdgpu = "gfx90a:xnack-" },',
            "`amdgpu` must be `true` or an AMDGPU target name",
            id="amdgpu-target-feature",
        ),
        pytest.param(
            '  { subdir = "linux-64", amdgpu = { arch = "gfx90a" } },',
            "`amdgpu` must be `true` or an AMDGPU target name",
            id="amdgpu-table",
        ),
        pytest.param(
            '  { subdir = "linux-64", cdua = "12.0" },',
            "Unknown key `cdua`",
            id="unknown-key",
        ),
        pytest.param(
            '  { subdir = "linux-64", cuda = "12.0", __cuda = "13.0" },',
            "declares `__cuda` more than once",
            id="duplicate-raw-key",
        ),
        pytest.param(
            '  { subdir = "linux-64", glibc = "2.28", libc = "2.34" },',
            "declares `__glibc` more than once",
            id="duplicate-alias",
        ),
        pytest.param(
            '  { subdir = "linux-64", __cuda_arch = "9.0", '
            'cuda = { driver = "12.0", arch = "8.6" } },',
            "declares `__cuda_arch` more than once",
            id="duplicate-cuda-arch",
        ),
        pytest.param(
            '  { subdir = "linux-64", amdgpu = true, __amdgpu = "0" },',
            "declares `__amdgpu` more than once",
            id="duplicate-amdgpu",
        ),
    ],
)
def test_parse_invalid_rich_platform_entries(
    tmp_path,
    platform_entries: str,
    match: str,
) -> None:
    content = f"""\
[workspace]
name = "rich-platform-name-test"
channels = ["conda-forge"]
platforms = [
{platform_entries}
]
"""
    path = tmp_path / "pixi.toml"
    path.write_text(content, encoding="utf-8")

    with pytest.raises(WorkspaceParseError, match=match):
        PixiTomlParser().parse(path)


def test_parse_target_system_requirements_rejected(tmp_path):
    content = """\
[workspace]
name = "target-sysreq-test"
channels = ["conda-forge"]
platforms = ["linux-64", "linux-aarch64", "osx-arm64", "win-64"]

[target.linux-64.system-requirements]
libc = "2.28"
"""
    path = tmp_path / "pixi.toml"
    path.write_text(content, encoding="utf-8")

    parser = PixiTomlParser()
    with pytest.raises(WorkspaceParseError, match="not supported"):
        parser.parse(path)


def test_parse_with_pypi_deps(tmp_path):
    content = """\
[workspace]
name = "pypi-test"
channels = ["conda-forge"]
platforms = ["linux-64"]

[dependencies]
python = ">=3.10"

[pypi-dependencies]
requests = ">=2.28"
"""
    path = tmp_path / "pixi.toml"
    path.write_text(content, encoding="utf-8")

    parser = PixiTomlParser()
    config = parser.parse(path)
    default = config.features["default"]
    assert "requests" in default.pypi_dependencies


def test_parse_activation(tmp_path):
    content = """\
[workspace]
name = "activation-test"
channels = ["conda-forge"]
platforms = ["linux-64"]

[activation]
scripts = ["setup.sh"]

[activation.env]
MY_VAR = "hello"
"""
    path = tmp_path / "pixi.toml"
    path.write_text(content, encoding="utf-8")

    parser = PixiTomlParser()
    config = parser.parse(path)
    default = config.features["default"]
    assert default.activation_scripts == ["setup.sh"]
    assert default.activation_env == {"MY_VAR": "hello"}


def test_parse_environment_as_list(tmp_path):
    content = """\
[workspace]
name = "list-env-test"
channels = ["conda-forge"]
platforms = ["linux-64"]

[environments]
dev = ["test", "lint"]
"""
    path = tmp_path / "pixi.toml"
    path.write_text(content, encoding="utf-8")

    parser = PixiTomlParser()
    config = parser.parse(path)
    env = config.environments["dev"]
    assert env.features == ["test", "lint"]


@pytest.mark.parametrize(
    "content",
    [
        pytest.param("{{invalid toml", id="bad-toml"),
        pytest.param('[dependencies]\npython = ">=3.10"\n', id="no-workspace-table"),
    ],
)
def test_parse_error(parser, tmp_path, content):
    """Malformed TOML or missing [workspace] raises WorkspaceParseError."""
    path = tmp_path / "pixi.toml"
    path.write_text(content, encoding="utf-8")
    with pytest.raises(WorkspaceParseError):
        parser.parse(path)


def test_parse_system_requirements(tmp_path):
    """Top-level system-requirements are parsed into the default feature."""
    content = """\
[workspace]
name = "sysreq-test"
channels = ["conda-forge"]
platforms = ["linux-64"]

[system-requirements]
linux = "5.10"
cuda = "12.0"
libc = { family = "glibc", version = "2.28" }
macos = "13.0"
windows = "0"
"""
    path = tmp_path / "pixi.toml"
    path.write_text(content, encoding="utf-8")
    config = PixiTomlParser().parse(path)
    default = config.features["default"]
    assert default.system_requirements == {
        "linux": "5.10",
        "cuda": "12.0",
        "glibc": "2.28",
        "osx": "13.0",
        "win": "0",
    }


def test_parse_feature_system_requirements(tmp_path):
    """Feature-level system-requirements are parsed."""
    content = """\
[workspace]
name = "feat-sysreq"
channels = ["conda-forge"]
platforms = ["linux-64"]

[feature.gpu.dependencies]
cudatoolkit = "*"

[feature.gpu.system-requirements]
cuda = "11.8"
"""
    path = tmp_path / "pixi.toml"
    path.write_text(content, encoding="utf-8")
    config = PixiTomlParser().parse(path)
    assert config.features["gpu"].system_requirements == {"cuda": "11.8"}


def test_parse_feature_activation(tmp_path):
    """Feature-level activation scripts and env vars are parsed."""
    content = """\
[workspace]
name = "feat-act"
channels = ["conda-forge"]
platforms = ["linux-64"]

[feature.dev.activation]
scripts = ["dev-setup.sh"]

[feature.dev.activation.env]
DEBUG = "1"
"""
    path = tmp_path / "pixi.toml"
    path.write_text(content, encoding="utf-8")
    config = PixiTomlParser().parse(path)
    dev = config.features["dev"]
    assert dev.activation_scripts == ["dev-setup.sh"]
    assert dev.activation_env == {"DEBUG": "1"}


def test_parse_returns_plain_str_values(tmp_path):
    """Names/platforms/feature names are plain ``str``, not tomlkit subclasses.

    Regression guard for a lockfile-write failure: ``tomlkit.loads``
    returns ``tomlkit.items.String`` instances (a ``str`` subclass).
    YAML serialisation uses exact-type dispatch on dict keys, so any
    ``tomlkit`` string that reaches ``export`` as a key (platform
    or environment name) raises ``TypeError: Object of type String is
    not YAML serializable``.  Normalising at the parser keeps
    everything downstream oblivious to the TOML backend.
    """
    content = """\
[workspace]
name = "tomlkit-bleed"
channels = ["conda-forge"]
platforms = ["linux-64", "osx-arm64"]

[dependencies]
python = ">=3.10"

[feature.gpu]
platforms = ["linux-64"]

[environments]
cuda = ["gpu"]
"""
    path = tmp_path / "pixi.toml"
    path.write_text(content, encoding="utf-8")
    config = PixiTomlParser().parse(path)

    for platform in config.platforms:
        assert type(platform) is str, type(platform).__name__
    for env_name in config.environments:
        assert type(env_name) is str, type(env_name).__name__
    for feat_name, feature in config.features.items():
        assert type(feat_name) is str, type(feat_name).__name__
        for platform in feature.platforms:
            assert type(platform) is str, type(platform).__name__


def test_parse_workspace_archive_exclude(tmp_path: Path, monkeypatch) -> None:
    (tmp_path / "pixi.toml").write_text(
        '[workspace]\nname = "test"\nchannels = ["conda-forge"]\n'
        'platforms = ["linux-64"]\n\n'
        '[workspace.archive]\nexclude = ["data/**", "*.bin"]\n',
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)
    from conda_workspaces.manifests import detect_and_parse

    _, config = detect_and_parse()
    assert config.archive.exclude == ("data/**", "*.bin")


def test_parse_workspace_archive_defaults(tmp_path: Path, monkeypatch) -> None:
    (tmp_path / "pixi.toml").write_text(
        '[workspace]\nname = "test"\nchannels = ["conda-forge"]\n'
        'platforms = ["linux-64"]\n',
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)
    from conda_workspaces.manifests import detect_and_parse

    _, config = detect_and_parse()
    assert config.archive.include == ()
    assert config.archive.exclude == ()
    assert config.archive.compression == "zst"
    assert config.archive.compression_level is None


def test_parse_workspace_archive_all_fields(tmp_path: Path, monkeypatch) -> None:
    (tmp_path / "pixi.toml").write_text(
        '[workspace]\nname = "test"\nchannels = ["conda-forge"]\n'
        'platforms = ["linux-64"]\n\n'
        "[workspace.archive]\n"
        'include = ["src/**", "conda.toml"]\n'
        'exclude = ["data/**"]\n'
        'compression = "gz"\n'
        "compression-level = 6\n",
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)
    from conda_workspaces.manifests import detect_and_parse

    _, config = detect_and_parse()
    assert config.archive.include == ("src/**", "conda.toml")
    assert config.archive.exclude == ("data/**",)
    assert config.archive.compression == "gz"
    assert config.archive.compression_level == 6


def test_parse_conda_toml_archive_exclude(tmp_path: Path, monkeypatch) -> None:
    (tmp_path / "conda.toml").write_text(
        '[workspace]\nname = "test"\nchannels = ["conda-forge"]\n'
        'platforms = ["linux-64"]\n\n'
        '[workspace.archive]\nexclude = ["data/**"]\n',
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)
    from conda_workspaces.manifests import detect_and_parse

    _, config = detect_and_parse()
    assert config.archive.exclude == ("data/**",)
