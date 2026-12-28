"""Tests for conda_workspaces.manifests.pyproject_toml."""

from __future__ import annotations

from pathlib import Path

import pytest
from packaging.specifiers import SpecifierSet

from conda_workspaces.exceptions import WorkspaceParseError
from conda_workspaces.manifests.pyproject_toml import PyprojectTomlParser


@pytest.fixture
def parser():
    return PyprojectTomlParser()


@pytest.mark.parametrize(
    "filename, expected",
    [
        ("pyproject.toml", True),
        ("pixi.toml", False),
        ("conda.toml", False),
    ],
    ids=["pyproject-toml", "pixi-toml", "conda-toml"],
)
def test_can_handle(parser, filename, expected):
    assert parser.can_handle(Path(filename)) is expected


def test_has_workspace(parser, sample_pyproject_toml):
    assert parser.has_workspace(sample_pyproject_toml)


def test_has_workspace_false(parser, tmp_path):
    path = tmp_path / "pyproject.toml"
    path.write_text('[project]\nname = "foo"\n', encoding="utf-8")
    assert not parser.has_workspace(path)


def test_parse_basic(parser, sample_pyproject_toml):
    config = parser.parse(sample_pyproject_toml)
    assert config.name == "my-project"
    assert len(config.channels) == 1
    assert "linux-64" in config.platforms


def test_parse_dependencies(parser, sample_pyproject_toml):
    config = parser.parse(sample_pyproject_toml)
    default = config.features["default"]
    assert "python" in default.conda_dependencies
    assert str(default.conda_dependencies["python"].version) == ">=3.11"


def test_parse_workspace_dependency_inheritance(parser, tmp_path: Path):
    content = """\
[project]
name = "workspace-deps"

[tool.conda.workspace]
channels = ["conda-forge"]
platforms = ["linux-64"]

[tool.conda.workspace.dependencies]
numpy = "1.*"

[tool.conda.dependencies]
numpy = { workspace = true }
"""
    path = tmp_path / "pyproject.toml"
    path.write_text(content, encoding="utf-8")

    config = parser.parse(path)
    assert str(config.workspace_dependencies["numpy"].version) == "1.*"
    assert str(config.features["default"].conda_dependencies["numpy"].version) == "1.*"


def test_parse_features(parser, sample_pyproject_toml):
    config = parser.parse(sample_pyproject_toml)
    assert "test" in config.features
    test_feat = config.features["test"]
    assert "pytest" in test_feat.conda_dependencies
    assert "pytest-cov" in test_feat.conda_dependencies


def test_parse_environments(parser, sample_pyproject_toml):
    config = parser.parse(sample_pyproject_toml)
    assert "test" in config.environments
    test_env = config.environments["test"]
    assert test_env.features == ["test"]


@pytest.mark.parametrize(
    "table_key, dep_key",
    [
        ("tool.conda", "tool.conda"),
    ],
    ids=["conda-table"],
)
def test_alternative_tables(parser, tmp_path, table_key, dep_key):
    content = f"""\
[project]
name = "alt-table-project"

[{table_key}.workspace]
channels = ["conda-forge"]
platforms = ["linux-64"]

[{dep_key}.dependencies]
python = ">=3.12"
"""
    path = tmp_path / "pyproject.toml"
    path.write_text(content, encoding="utf-8")

    assert parser.has_workspace(path)
    config = parser.parse(path)
    assert config.name == "alt-table-project"
    default = config.features["default"]
    assert "python" in default.conda_dependencies


@pytest.mark.parametrize(
    "content",
    [
        pytest.param('[project]\nname = "foo"\n', id="no-workspace-table"),
        pytest.param("{{invalid toml", id="bad-toml"),
    ],
)
def test_parse_error(parser, tmp_path, content):
    """Missing workspace or malformed TOML raises WorkspaceParseError."""
    path = tmp_path / "pyproject.toml"
    path.write_text(content, encoding="utf-8")
    with pytest.raises(WorkspaceParseError):
        parser.parse(path)


def test_conda_table_priority_over_pixi(parser, tmp_path):
    """[tool.conda] should win over [tool.pixi]."""
    content = """\
[project]
name = "priority-test"

[tool.conda.workspace]
channels = ["conda-forge"]
platforms = ["linux-64"]

[tool.conda.dependencies]
python = ">=3.12"

[tool.pixi.workspace]
channels = ["defaults"]
platforms = ["win-64"]

[tool.pixi.dependencies]
python = ">=3.10"
"""
    path = tmp_path / "pyproject.toml"
    path.write_text(content, encoding="utf-8")

    config = parser.parse(path)
    # Should use conda table (>=3.12), not pixi (>=3.10)
    default = config.features["default"]
    assert str(default.conda_dependencies["python"].version) == ">=3.12"


def test_parse_activation(parser, tmp_path):
    """Activation scripts and env vars are parsed."""
    content = """\
[project]
name = "act-test"

[tool.pixi.workspace]
channels = ["conda-forge"]
platforms = ["linux-64"]

[tool.pixi.dependencies]
python = ">=3.10"

[tool.pixi.activation]
scripts = ["setup.sh"]

[tool.pixi.activation.env]
MY_VAR = "hello"
"""
    path = tmp_path / "pyproject.toml"
    path.write_text(content, encoding="utf-8")
    config = parser.parse(path)
    default = config.features["default"]
    assert default.activation_scripts == ["setup.sh"]
    assert default.activation_env == {"MY_VAR": "hello"}


def test_parse_system_requirements(parser, tmp_path):
    """System requirements are parsed."""
    content = """\
[project]
name = "sysreq-test"

[tool.pixi.workspace]
channels = ["conda-forge"]
platforms = ["linux-64"]

[tool.pixi.system-requirements]
linux = "5.10"
"""
    path = tmp_path / "pyproject.toml"
    path.write_text(content, encoding="utf-8")
    config = parser.parse(path)
    default = config.features["default"]
    assert default.system_requirements == {"linux": "5.10"}


def test_parse_feature_activation(parser, tmp_path):
    """Feature-level activation in pyproject.toml."""
    content = """\
[project]
name = "feat-act"

[tool.pixi.workspace]
channels = ["conda-forge"]
platforms = ["linux-64"]

[tool.pixi.feature.dev.dependencies]
python = ">=3.10"

[tool.pixi.feature.dev.activation]
scripts = ["dev.sh"]

[tool.pixi.feature.dev.activation.env]
DEV = "1"
"""
    path = tmp_path / "pyproject.toml"
    path.write_text(content, encoding="utf-8")
    config = parser.parse(path)
    dev = config.features["dev"]
    assert dev.activation_scripts == ["dev.sh"]
    assert dev.activation_env == {"DEV": "1"}


def test_parse_feature_system_requirements(parser, tmp_path):
    """Feature-level system-requirements in pyproject.toml."""
    content = """\
[project]
name = "feat-sysreq"

[tool.pixi.workspace]
channels = ["conda-forge"]
platforms = ["linux-64"]

[tool.pixi.feature.gpu.dependencies]
cudatoolkit = "*"

[tool.pixi.feature.gpu.system-requirements]
cuda = "11.8"
"""
    path = tmp_path / "pyproject.toml"
    path.write_text(content, encoding="utf-8")
    config = parser.parse(path)
    assert config.features["gpu"].system_requirements == {"cuda": "11.8"}


@pytest.mark.parametrize(
    "tool_table",
    [
        pytest.param("tool.conda", id="tool-conda"),
        pytest.param("tool.pixi", id="tool-pixi"),
    ],
)
def test_parse_rich_platform_system_requirements(parser, tmp_path, tool_table):
    """Pixi-style rich platform system requirements in pyproject.toml."""
    content = f"""\
[project]
name = "rich-platform-sysreq"

[{tool_table}.workspace]
channels = ["conda-forge"]
platforms = [
  "osx-arm64",
  {{ platform = "linux-64", libc = "2.28" }},
]
"""
    path = tmp_path / "pyproject.toml"
    path.write_text(content, encoding="utf-8")
    config = parser.parse(path)
    assert config.platforms == ["osx-arm64", "linux-64"]
    assert config.platform_system_requirements == {"linux-64": {"glibc": "2.28"}}


def test_parse_dependency_groups(parser, tmp_path):
    content = """\
[tool.conda.workspace]
channels = ["conda-forge"]
platforms = ["linux-64"]

[dependency-groups]
test = ["pytest>=8", "coverage[toml]"]
docs = [{ include-group = "test" }, "sphinx"]
"""
    path = tmp_path / "pyproject.toml"
    path.write_text(content, encoding="utf-8")

    config = parser.parse(path)

    test_deps = config.features["test"].pypi_dependencies
    assert test_deps["pytest"].spec == ">=8"
    assert test_deps["coverage"].extras == ("toml",)
    docs_deps = config.features["docs"].pypi_dependencies
    assert set(docs_deps) == {"pytest", "coverage", "sphinx"}
    assert docs_deps["pytest"].spec == ">=8"
    assert config.environments["default"].features == []


def test_parse_dependency_groups_combines_repeated_requirements(parser, tmp_path):
    content = """\
[tool.conda.workspace]
channels = ["conda-forge"]
platforms = ["linux-64"]

[dependency-groups]
all = ["foo>=1", { include-group = "older" }]
older = ["foo<2", "foo[extra]"]
"""
    path = tmp_path / "pyproject.toml"
    path.write_text(content, encoding="utf-8")

    config = parser.parse(path)

    deps = config.features["all"].pypi_dependencies
    assert set(deps) == {"foo"}
    foo = deps["foo"]
    assert {str(specifier) for specifier in SpecifierSet(foo.spec)} == {">=1", "<2"}
    assert foo.extras == ("extra",)


def test_parse_dependency_groups_merges_existing_feature(parser, tmp_path):
    content = """\
[tool.conda.workspace]
channels = ["conda-forge"]
platforms = ["linux-64"]

[tool.conda.feature.dev.dependencies]
ruff = "*"

[tool.conda.feature.dev.pypi-dependencies]
pytest = ">=9"

[dependency-groups]
dev = ["pytest>=8", "coverage"]
"""
    path = tmp_path / "pyproject.toml"
    path.write_text(content, encoding="utf-8")

    config = parser.parse(path)

    dev = config.features["dev"]
    assert "ruff" in dev.conda_dependencies
    assert dev.pypi_dependencies["pytest"].spec == ">=9"
    assert "coverage" in dev.pypi_dependencies


@pytest.mark.parametrize(
    ("content", "expected", "secret"),
    [
        pytest.param(
            """\
[tool.conda.workspace]
channels = ["conda-forge"]
platforms = ["linux-64"]

[dependency-groups]
dev-tools = ["pytest"]
dev_tools = ["coverage"]
""",
            "dev_tools",
            None,
            id="duplicate-normalized-names",
        ),
        pytest.param(
            """\
[tool.conda.workspace]
channels = ["conda-forge"]
platforms = ["linux-64"]

[dependency-groups]
"-bad" = ["pytest"]
""",
            "invalid group name",
            None,
            id="invalid-group-name",
        ),
        pytest.param(
            """\
[tool.conda.workspace]
channels = ["conda-forge"]
platforms = ["linux-64"]

[dependency-groups]
default = ["pytest"]
""",
            "reserved",
            None,
            id="reserved-default-group",
        ),
        pytest.param(
            """\
[tool.conda.workspace]
channels = ["conda-forge"]
platforms = ["linux-64"]

[dependency-groups]
bad = "pytest"
""",
            "must be a list",
            None,
            id="non-list-group",
        ),
        pytest.param(
            """\
dependency-groups = ["pytest"]

[tool.conda.workspace]
channels = ["conda-forge"]
platforms = ["linux-64"]
""",
            "must be a table",
            None,
            id="non-table-dependency-groups",
        ),
        pytest.param(
            """\
[tool.conda.workspace]
channels = ["conda-forge"]
platforms = ["linux-64"]

[dependency-groups]
bad = [{ include-group = "missing" }]
""",
            "unknown group 'missing'",
            None,
            id="unknown-include-group",
        ),
        pytest.param(
            """\
[tool.conda.workspace]
channels = ["conda-forge"]
platforms = ["linux-64"]

[dependency-groups]
a = [{ include-group = "b" }]
b = [{ include-group = "a" }]
""",
            "cycle",
            None,
            id="include-cycle",
        ),
        pytest.param(
            """\
[tool.conda.workspace]
channels = ["conda-forge"]
platforms = ["linux-64"]

[dependency-groups]
bad = ["pytest >>> 8"]
""",
            "invalid requirement",
            None,
            id="invalid-pep508-requirement",
        ),
        pytest.param(
            """\
[tool.conda.workspace]
channels = ["conda-forge"]
platforms = ["linux-64"]

[dependency-groups]
dev = ["pytest; python_version >= '3.11'"]
""",
            "marker",
            None,
            id="marker-requirement",
        ),
        pytest.param(
            """\
[tool.conda.workspace]
channels = ["conda-forge"]
platforms = ["linux-64"]

[dependency-groups]
dev = [{ foo = "bar" }]
""",
            "unsupported key 'foo'",
            None,
            id="unknown-object-key",
        ),
        pytest.param(
            """\
[tool.conda.workspace]
channels = ["conda-forge"]
platforms = ["linux-64"]

[dependency-groups]
dev = ["pkg @ https://user:secret@example.com/pkg.whl"]
""",
            "credential",
            "secret",
            id="credential-bearing-url",
        ),
    ],
)
def test_parse_dependency_groups_error(parser, tmp_path, content, expected, secret):
    path = tmp_path / "pyproject.toml"
    path.write_text(content, encoding="utf-8")

    with pytest.raises(WorkspaceParseError) as exc_info:
        parser.parse(path)

    message = str(exc_info.value)
    assert expected in message.lower()
    if secret is not None:
        assert secret not in message


@pytest.mark.parametrize(
    "tool_table",
    [
        pytest.param("tool.conda", id="tool-conda"),
        pytest.param("tool.pixi", id="tool-pixi"),
    ],
)
def test_parse_dependency_groups_with_pixi_workspace(parser, tmp_path, tool_table):
    content = f"""\
[{tool_table}.workspace]
channels = ["conda-forge"]
platforms = ["linux-64"]

[dependency-groups]
dev = ["pytest>=8"]
"""
    path = tmp_path / "pyproject.toml"
    path.write_text(content, encoding="utf-8")

    config = parser.parse(path)

    assert config.features["dev"].pypi_dependencies["pytest"].spec == ">=8"


def test_parse_dependency_groups_merges_existing_feature_by_normalized_name(
    parser, tmp_path
):
    content = """\
[tool.conda.workspace]
channels = ["conda-forge"]
platforms = ["linux-64"]

[tool.conda.feature.dev_tools.dependencies]
ruff = "*"

[dependency-groups]
dev-tools = ["coverage"]
"""
    path = tmp_path / "pyproject.toml"
    path.write_text(content, encoding="utf-8")

    config = parser.parse(path)

    feature = config.features["dev_tools"]
    assert "ruff" in feature.conda_dependencies
    assert "coverage" in feature.pypi_dependencies
    assert "dev-tools" not in config.features


def test_parse_dependency_groups_memoizes_include_expansion(
    parser, tmp_path, monkeypatch
):
    content = """\
[tool.conda.workspace]
channels = ["conda-forge"]
platforms = ["linux-64"]

[dependency-groups]
leaf = ["foo>=1"]
middle = [{ include-group = "leaf" }, { include-group = "leaf" }]
top = [{ include-group = "middle" }, { include-group = "middle" }]
"""
    path = tmp_path / "pyproject.toml"
    path.write_text(content, encoding="utf-8")
    calls: list[str] = []
    original = parser._add_dependency_group_requirement

    def record(raw_requirement, group_name, dependencies, manifest_path):
        calls.append(raw_requirement)
        return original(raw_requirement, group_name, dependencies, manifest_path)

    monkeypatch.setattr(parser, "_add_dependency_group_requirement", record)

    config = parser.parse(path)

    assert calls == ["foo>=1"]
    for name in ("leaf", "middle", "top"):
        assert config.features[name].pypi_dependencies["foo"].spec == ">=1"
