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


def test_parse_dependency_groups_default_optional_arguments(parser, tmp_path):
    features = parser.parse_dependency_groups(
        {"dev": ["pytest>=8"]},
        tmp_path / "pyproject.toml",
    )

    assert features["dev"].pypi_dependencies["pytest"].spec == ">=8"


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
    assert {
        str(specifier)
        for specifier in SpecifierSet(dev.pypi_dependencies["pytest"].spec)
    } == {">=8", ">=9"}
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
dev = [{}]
""",
            "must contain 'include-group'",
            None,
            id="missing-include-group-key",
        ),
        pytest.param(
            """\
[tool.conda.workspace]
channels = ["conda-forge"]
platforms = ["linux-64"]

[dependency-groups]
dev = [{ include-group = 5 }]
""",
            "include-group value must be a string",
            None,
            id="non-string-include-group",
        ),
        pytest.param(
            """\
[tool.conda.workspace]
channels = ["conda-forge"]
platforms = ["linux-64"]

[dependency-groups]
dev = [1]
""",
            "requirement strings or {include-group",
            None,
            id="non-string-entry",
        ),
        pytest.param(
            """\
[tool.conda.workspace]
channels = ["conda-forge"]
platforms = ["linux-64"]

[tool.conda.feature.dev.pypi-dependencies]
pytest = "6.*"

[dependency-groups]
dev = ["pytest>=8"]
""",
            "dependency group 'dev' cannot merge version specifiers"
            " '6.*' and '>=8' for 'pytest'",
            None,
            id="legacy-feature-version-specifier",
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

[tool.conda.environments]
tools = { features = ["dev-tools"] }
"""
    path = tmp_path / "pyproject.toml"
    path.write_text(content, encoding="utf-8")

    config = parser.parse(path)

    feature = config.features["dev_tools"]
    assert "ruff" in feature.conda_dependencies
    assert "coverage" in feature.pypi_dependencies
    assert "dev-tools" not in config.features
    assert [
        resolved.name
        for resolved in config.resolve_features(config.environments["tools"])
    ] == ["default", "dev_tools"]


def test_parse_rejects_ambiguous_normalized_feature_names(parser, tmp_path):
    content = """\
[tool.conda.workspace]
channels = ["conda-forge"]
platforms = ["linux-64"]

[tool.conda.feature.dev-tools.dependencies]
ruff = "*"

[tool.conda.feature.dev_tools.dependencies]
black = "*"

[dependency-groups]
"dev.tools" = ["pytest"]
"""
    path = tmp_path / "pyproject.toml"
    path.write_text(content, encoding="utf-8")

    with pytest.raises(WorkspaceParseError, match="multiple workspace features"):
        parser.parse(path)


@pytest.mark.parametrize(
    "source",
    [
        pytest.param("project", id="project-dependencies"),
        pytest.param("optional", id="optional-dependencies"),
        pytest.param("dependency-group", id="dependency-groups"),
    ],
)
@pytest.mark.parametrize(
    ("existing_key", "requirement_name"),
    [
        pytest.param("Requests", "requests", id="mixed-case"),
        pytest.param("PyYAML", "pyyaml", id="capitalized"),
        pytest.param("My-Pkg", "my_pkg", id="hyphen-underscore"),
    ],
)
def test_parse_merges_pypi_dependency_by_normalized_name(
    parser, tmp_path, source, existing_key, requirement_name
):
    if source == "project":
        dependency_declaration = (
            f'[project]\nname = "proj"\ndependencies = ["{requirement_name}<2"]'
        )
        feature_name = "default"
        feature_table = "tool.conda.pypi-dependencies"
    elif source == "optional":
        dependency_declaration = (
            f'[project]\nname = "proj"\n\n'
            f'[project.optional-dependencies]\ndev = ["{requirement_name}<2"]'
        )
        feature_name = "dev"
        feature_table = "tool.conda.feature.dev.pypi-dependencies"
    else:
        dependency_declaration = f'[dependency-groups]\ndev = ["{requirement_name}<2"]'
        feature_name = "dev"
        feature_table = "tool.conda.feature.dev.pypi-dependencies"
    content = f"""\
{dependency_declaration}

[tool.conda.workspace]
channels = ["conda-forge"]
platforms = ["linux-64"]

[{feature_table}]
{existing_key} = ">=1"
"""
    path = tmp_path / "pyproject.toml"
    path.write_text(content, encoding="utf-8")

    feature = parser.parse(path).features[feature_name]

    dependencies = feature.pypi_dependencies
    assert list(dependencies) == [existing_key]
    assert {
        str(specifier) for specifier in SpecifierSet(dependencies[existing_key].spec)
    } == {">=1", "<2"}


@pytest.mark.parametrize(
    "source",
    [
        pytest.param("project", id="project-dependencies"),
        pytest.param("dependency-group", id="dependency-groups"),
    ],
)
def test_parse_merges_direct_source_after_normalized_name(parser, tmp_path, source):
    if source == "project":
        dependency_declaration = (
            '[project]\nname = "proj"\ndependencies = ["my_pkg>=1"]'
        )
        feature_table = "tool.conda.pypi-dependencies"
    else:
        dependency_declaration = '[dependency-groups]\ndev = ["my_pkg>=1"]'
        feature_table = "tool.conda.feature.dev.pypi-dependencies"
    content = f"""\
{dependency_declaration}

[tool.conda.workspace]
channels = ["conda-forge"]
platforms = ["linux-64"]

[{feature_table}]
My-Pkg = {{ path = "./a" }}
"""
    path = tmp_path / "pyproject.toml"
    path.write_text(content, encoding="utf-8")

    with pytest.raises(WorkspaceParseError) as exc_info:
        parser.parse(path)

    assert "direct source and version constraints" in str(exc_info.value)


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


def test_parse_project_dependencies_into_default_feature(parser, tmp_path):
    content = """\
[project]
name = "proj"
dependencies = ["requests>=2", "coverage[toml]", "requests<3"]

[tool.conda.workspace]
channels = ["conda-forge"]
platforms = ["linux-64"]
"""
    path = tmp_path / "pyproject.toml"
    path.write_text(content, encoding="utf-8")

    config = parser.parse(path)

    dependencies = config.features["default"].pypi_dependencies
    assert {
        str(specifier) for specifier in SpecifierSet(dependencies["requests"].spec)
    } == {">=2", "<3"}
    assert dependencies["coverage"].extras == ("toml",)


def test_parse_optional_dependencies_into_features(parser, tmp_path):
    content = """\
[project]
name = "proj"

[project.optional-dependencies]
test = ["pytest>=8", "coverage[toml]"]
all = ["requests[socks]", "proj[test]", "requests[security]"]

[tool.conda.workspace]
channels = ["conda-forge"]
platforms = ["linux-64"]
"""
    path = tmp_path / "pyproject.toml"
    path.write_text(content, encoding="utf-8")

    config = parser.parse(path)

    test = config.features["test"].pypi_dependencies
    assert test["pytest"].spec == ">=8"
    assert test["coverage"].extras == ("toml",)
    all_deps = config.features["all"].pypi_dependencies
    assert set(all_deps) == {"pytest", "coverage", "requests"}
    assert all_deps["requests"].extras == ("security", "socks")
    assert config.environments["default"].features == []


def test_parse_optional_dependencies_merges_existing_feature(parser, tmp_path):
    content = """\
[project]
name = "proj"

[project.optional-dependencies]
dev-tools = ["pytest>=8"]

[tool.conda.feature.dev_tools.pypi-dependencies]
pytest = ">=9"
coverage = ">=7"

[tool.conda.workspace]
channels = ["conda-forge"]
platforms = ["linux-64"]
"""
    path = tmp_path / "pyproject.toml"
    path.write_text(content, encoding="utf-8")

    config = parser.parse(path)

    feature = config.features["dev_tools"]
    assert {
        str(specifier)
        for specifier in SpecifierSet(feature.pypi_dependencies["pytest"].spec)
    } == {">=8", ">=9"}
    assert feature.pypi_dependencies["coverage"].spec == ">=7"
    assert "dev-tools" not in config.features


def test_parse_self_reference_in_dependency_group(parser, tmp_path):
    content = """\
[project]
name = "My-Proj"

[project.optional-dependencies]
test = ["pytest>=8"]
docs = ["sphinx"]

[dependency-groups]
dev = ["my_proj[test,docs]", "ruff"]

[tool.conda.workspace]
channels = ["conda-forge"]
platforms = ["linux-64"]
"""
    path = tmp_path / "pyproject.toml"
    path.write_text(content, encoding="utf-8")

    config = parser.parse(path)

    assert set(config.features["dev"].pypi_dependencies) == {
        "pytest",
        "sphinx",
        "ruff",
    }


def test_parse_default_dependency_group_merges_default_feature(parser, tmp_path):
    content = """\
[project]
dependencies = ["coverage>=7"]

[tool.conda.workspace]
channels = ["conda-forge"]
platforms = ["linux-64"]

[tool.conda.pypi-dependencies]
pytest = ">=8"

[dependency-groups]
default = ["pytest>=9"]
"""
    path = tmp_path / "pyproject.toml"
    path.write_text(content, encoding="utf-8")

    config = parser.parse(path)

    default = config.features["default"]
    assert {
        str(specifier)
        for specifier in SpecifierSet(default.pypi_dependencies["pytest"].spec)
    } == {">=8", ">=9"}
    assert default.pypi_dependencies["coverage"].spec == ">=7"


@pytest.mark.parametrize(
    "requirement, expected_path, expected_url",
    [
        ("local-rel @ ./local", "./local", None),
        ("local-t @ ./t/local", "./t/local", None),
        ("remote @ https://example.com/pkg.whl", None, "https://example.com/pkg.whl"),
        (
            "vcs @ git+https://example.com/repo.git",
            None,
            "git+https://example.com/repo.git",
        ),
    ],
    ids=["relative-path", "token-like-path", "remote-url", "git-url"],
)
def test_parse_direct_reference_sources(
    parser, tmp_path, requirement, expected_path, expected_url
):
    content = f"""\
[project]
name = "proj"
dependencies = ["{requirement}"]

[tool.conda.workspace]
channels = ["conda-forge"]
platforms = ["linux-64"]
"""
    path = tmp_path / "pyproject.toml"
    path.write_text(content, encoding="utf-8")

    dependency = next(
        iter(parser.parse(path).features["default"].pypi_dependencies.values())
    )
    assert dependency.path == expected_path
    assert dependency.url == expected_url


def test_parse_file_url_direct_reference(parser, tmp_path):
    local_file = tmp_path / "local-file"
    content = f"""\
[project]
name = "proj"
dependencies = ["local-file @ {local_file.as_uri()}"]

[tool.conda.workspace]
channels = ["conda-forge"]
platforms = ["linux-64"]
"""
    path = tmp_path / "pyproject.toml"
    path.write_text(content, encoding="utf-8")

    dependency = next(
        iter(parser.parse(path).features["default"].pypi_dependencies.values())
    )
    assert dependency.path == str(local_file)
    assert dependency.url is None


def test_parse_dependency_group_self_reference_resolves_optional_extras(
    parser, tmp_path
):
    content = """\
[project]
name = "proj"

[project.optional-dependencies]
np = ["numpy"]
all = ["proj[np]", "requests[security]"]

[dependency-groups]
dev = ["proj[np]", "pytest"]

[tool.conda.workspace]
channels = ["conda-forge"]
platforms = ["linux-64"]
"""
    path = tmp_path / "pyproject.toml"
    path.write_text(content, encoding="utf-8")

    config = parser.parse(path)

    assert set(config.features["all"].pypi_dependencies) == {"numpy", "requests"}
    assert set(config.features["dev"].pypi_dependencies) == {"numpy", "pytest"}


@pytest.mark.parametrize(
    "content, expected",
    [
        pytest.param(
            """\
[project]
name = "proj"

[project.optional-dependencies]
test = ["pytest"]

[dependency-groups]
dev = ["proj[missing]"]
""",
            "missing extra 'missing'",
            id="missing-extra",
        ),
        pytest.param(
            """\
[project]
name = "proj"

[project.optional-dependencies]
test = ["pytest"]

[dependency-groups]
dev = ["proj"]
""",
            "at least one extra",
            id="self-reference-without-extras",
        ),
        pytest.param(
            """\
[project]
name = "proj"

[project.optional-dependencies]
test = ["pytest"]

[dependency-groups]
dev = ["proj[test]>=1"]
""",
            "version constraints or direct urls",
            id="self-reference-with-version-spec",
        ),
        pytest.param(
            """\
[project]
name = "proj"

[project.optional-dependencies]
test = ["pytest"]

[dependency-groups]
dev = ["proj[test] @ https://example.com/proj.whl"]
""",
            "version constraints or direct urls",
            id="self-reference-with-direct-url",
        ),
        pytest.param(
            """\
[project]
name = "proj"

[project.optional-dependencies]
a = ["proj[b]"]
b = ["proj[a]"]
""",
            "cycle",
            id="optional-group-cycle",
        ),
        pytest.param(
            """\
[project]
name = "proj"

[project.optional-dependencies]
a = ["proj[a]"]
""",
            "cycle",
            id="optional-group-self-cycle",
        ),
    ],
)
def test_parse_self_reference_errors(parser, tmp_path, content, expected):
    content += """\

[tool.conda.workspace]
channels = ["conda-forge"]
platforms = ["linux-64"]
"""
    path = tmp_path / "pyproject.toml"
    path.write_text(content, encoding="utf-8")

    with pytest.raises(WorkspaceParseError) as exc_info:
        parser.parse(path)

    assert expected in str(exc_info.value).lower()


@pytest.mark.parametrize(
    "content, expected, secret",
    [
        pytest.param(
            """\
[project]
dependencies = "pytest"
""",
            "list of requirements",
            None,
            id="non-list-project-dependencies",
        ),
        pytest.param(
            """\
[project]
dependencies = [1]
""",
            "requirement strings",
            None,
            id="non-string-project-dependency",
        ),
        pytest.param(
            """\
[project]
dependencies = ["pkg @ https://user:secret@example.com/pkg.whl"]
""",
            "credential",
            "secret",
            id="project-credential-url",
        ),
        pytest.param(
            """\
[project.optional-dependencies]
dev = "pytest"
""",
            "list of requirements",
            None,
            id="non-list-optional-group",
        ),
        pytest.param(
            """\
[project.optional-dependencies]
dev = [1]
""",
            "entries must be requirement strings",
            None,
            id="non-string-optional-group-entry",
        ),
        pytest.param(
            """\
[project.optional-dependencies]
"-bad" = ["pytest"]
""",
            "invalid group name",
            None,
            id="invalid-optional-group-name",
        ),
        pytest.param(
            """\
[project.optional-dependencies]
dev-tools = ["pytest"]
dev_tools = ["coverage"]
""",
            "dev_tools",
            None,
            id="duplicate-normalized-optional-groups",
        ),
        pytest.param(
            """\
[project]
name = "proj"

[project.optional-dependencies]
dev = ["pytest >>> 8"]
""",
            "invalid requirement",
            None,
            id="optional-invalid-requirement",
        ),
    ],
)
def test_parse_project_dependency_errors(parser, tmp_path, content, expected, secret):
    content += """\

[tool.conda.workspace]
channels = ["conda-forge"]
platforms = ["linux-64"]
"""
    path = tmp_path / "pyproject.toml"
    path.write_text(content, encoding="utf-8")

    with pytest.raises(WorkspaceParseError) as exc_info:
        parser.parse(path)

    message = str(exc_info.value)
    assert expected in message.lower()
    if secret is not None:
        assert secret not in message


@pytest.mark.parametrize(
    ("content", "environment"),
    [
        pytest.param(
            """\
[project]
dependencies = ["pytest; python_version >= '3.11'"]
""",
            "default",
            id="project-marker",
        ),
        pytest.param(
            """\
[project.optional-dependencies]
dev = ["pytest; python_version >= '3.11'"]

[tool.conda.environments]
dev = { features = ["dev"] }
""",
            "dev",
            id="optional-group-marker",
        ),
        pytest.param(
            """\
[dependency-groups]
dev = ["pytest; python_version >= '3.11'"]

[tool.conda.environments]
dev = { features = ["dev"] }
""",
            "dev",
            id="dependency-group-marker",
        ),
        pytest.param(
            """\
[project]
name = "proj"

[dependency-groups]
dev = ["pytest; python_version >= '3.11'"]

[tool.conda.environments]
dev = { features = ["dev"] }
""",
            "dev",
            id="dependency-group-marker-with-project-name",
        ),
        pytest.param(
            """\
[dependency-groups]
dev = ["pytest; python_version >= '3.11'"]
all = [{ include-group = "dev" }]

[tool.conda.environments]
all = { features = ["all"] }
""",
            "all",
            id="included-group-marker",
        ),
    ],
)
def test_marker_requirements_are_rejected_when_feature_is_resolved(
    parser,
    tmp_path,
    content,
    environment,
):
    content = (
        """\
[tool.conda.workspace]
channels = ["conda-forge"]
platforms = ["linux-64"]

"""
        + content
    )
    path = tmp_path / "pyproject.toml"
    path.write_text(content, encoding="utf-8")

    config = parser.parse(path)

    with pytest.raises(WorkspaceParseError, match="marker"):
        config.resolve_features(config.environments[environment])


@pytest.mark.parametrize(
    ("content", "feature_name", "environment"),
    [
        pytest.param(
            """\
[project]
dependencies = [
    "pytest; python_version >= '3.11'",
    "pytest; sys_platform == 'win32'",
]
""",
            "default",
            "default",
            id="project-dependencies",
        ),
        pytest.param(
            """\
[project.optional-dependencies]
dev = ["pytest; python_version >= '3.11'"]

[dependency-groups]
dev = ["pytest; sys_platform == 'win32'"]

[tool.conda.environments]
dev = { features = ["dev"] }
""",
            "dev",
            "dev",
            id="optional-and-dependency-group",
        ),
    ],
)
def test_duplicate_requirements_preserve_distinct_markers(
    parser,
    tmp_path,
    content,
    feature_name,
    environment,
):
    content = (
        """\
[tool.conda.workspace]
channels = ["conda-forge"]
platforms = ["linux-64"]

"""
        + content
    )
    path = tmp_path / "pyproject.toml"
    path.write_text(content, encoding="utf-8")

    config = parser.parse(path)

    marker = config.features[feature_name].pypi_dependencies["pytest"].marker
    assert marker is not None
    assert "python_version" in marker
    assert "sys_platform" in marker
    assert " or " in marker

    with pytest.raises(WorkspaceParseError, match="marker"):
        config.resolve_features(config.environments[environment])


@pytest.mark.parametrize(
    ("optional_marker", "dependency_marker"),
    [
        pytest.param(None, "python_version >= '3.11'", id="add-marker"),
        pytest.param(
            "python_version >= '3.11'",
            "python_version >= '3.11'",
            id="identical-markers",
        ),
        pytest.param("python_version >= '3.11'", None, id="preserve-marker"),
    ],
)
def test_parse_merges_markers_across_group_sources(
    parser,
    tmp_path,
    optional_marker: str | None,
    dependency_marker: str | None,
):
    optional_suffix = f"; {optional_marker}" if optional_marker else ""
    dependency_suffix = f"; {dependency_marker}" if dependency_marker else ""
    content = f"""\
[project]
name = "proj"

[project.optional-dependencies]
dev = ["pytest>=8{optional_suffix}"]

[dependency-groups]
dev = ["pytest>=9{dependency_suffix}"]

[tool.conda.workspace]
channels = ["conda-forge"]
platforms = ["linux-64"]
"""
    path = tmp_path / "pyproject.toml"
    path.write_text(content, encoding="utf-8")

    dependency = parser.parse(path).features["dev"].pypi_dependencies["pytest"]

    assert dependency.marker is not None
    assert "python_version" in dependency.marker
    assert " or " not in dependency.marker
    assert {str(specifier) for specifier in SpecifierSet(dependency.spec)} == {
        ">=8",
        ">=9",
    }


def test_unselected_dependency_group_marker_does_not_block_default_environment(
    parser,
    tmp_path,
):
    content = """\
[tool.conda.workspace]
channels = ["conda-forge"]
platforms = ["linux-64"]

[dependency-groups]
dev = ["pytest; python_version >= '3.11'"]
"""
    path = tmp_path / "pyproject.toml"
    path.write_text(content, encoding="utf-8")

    config = parser.parse(path)

    assert config.resolve_features(config.environments["default"]) == [
        config.features["default"]
    ]


def test_parse_non_table_optional_dependencies(parser, tmp_path):
    content = """\
[project]
optional-dependencies = ["pytest"]

[tool.conda.workspace]
channels = ["conda-forge"]
platforms = ["linux-64"]
"""
    path = tmp_path / "pyproject.toml"
    path.write_text(content, encoding="utf-8")

    with pytest.raises(WorkspaceParseError, match="must be a table"):
        parser.parse(path)


@pytest.mark.parametrize(
    "feature_value, requirement, expected",
    [
        pytest.param(
            '{ path = "./a" }',
            "pkg @ ./b",
            "conflicting direct sources",
            id="path-conflict",
        ),
        pytest.param(
            '{ git = "https://example.com/a.git" }',
            "pkg @ git+https://example.com/b.git",
            "conflicting direct sources",
            id="git-conflict",
        ),
        pytest.param(
            '{ url = "https://example.com/a.whl" }',
            "pkg @ https://example.com/b.whl",
            "conflicting direct sources",
            id="url-conflict",
        ),
        pytest.param(
            '{ path = "./a" }',
            "pkg>=1",
            "direct source and version constraints",
            id="path-with-version",
        ),
        pytest.param(
            '{ git = "https://example.com/a.git" }',
            "pkg>=1",
            "direct source and version constraints",
            id="git-with-version",
        ),
        pytest.param(
            '{ url = "https://example.com/a.whl" }',
            "pkg>=1",
            "direct source and version constraints",
            id="url-with-version",
        ),
    ],
)
def test_parse_merges_feature_direct_source_conflicts(
    parser, tmp_path, feature_value, requirement, expected
):
    content = f"""\
[tool.conda.workspace]
channels = ["conda-forge"]
platforms = ["linux-64"]

[tool.conda.feature.dev.pypi-dependencies]
pkg = {feature_value}

[dependency-groups]
dev = ["{requirement}"]
"""
    path = tmp_path / "pyproject.toml"
    path.write_text(content, encoding="utf-8")

    with pytest.raises(WorkspaceParseError) as exc_info:
        parser.parse(path)

    assert expected in str(exc_info.value)


def test_parse_merges_feature_direct_source_extras(parser, tmp_path):
    content = """\
[tool.conda.workspace]
channels = ["conda-forge"]
platforms = ["linux-64"]

[tool.conda.feature.dev.pypi-dependencies]
pkg = { path = "./a", extras = ["existing"] }

[dependency-groups]
dev = ["pkg[grouped] @ ./a", "pkg @ ./a"]
"""
    path = tmp_path / "pyproject.toml"
    path.write_text(content, encoding="utf-8")

    dependency = parser.parse(path).features["dev"].pypi_dependencies["pkg"]
    assert dependency.path == "./a"
    assert dependency.extras == ("existing", "grouped")


def test_parse_normalizes_extras_across_dependency_sources(parser, tmp_path):
    content = """\
[tool.conda.workspace]
channels = ["conda-forge"]
platforms = ["linux-64"]

[tool.conda.feature.dev.pypi-dependencies]
pkg = { extras = ["TOML", "Http2"] }

[dependency-groups]
dev = ["pkg[toml,http2]>=1"]
"""
    path = tmp_path / "pyproject.toml"
    path.write_text(content, encoding="utf-8")

    dependency = parser.parse(path).features["dev"].pypi_dependencies["pkg"]
    assert dependency.extras == ("http2", "toml")
    assert dependency.spec == ">=1"


@pytest.mark.parametrize(
    "feature_value",
    [
        pytest.param(
            '{ git = "https://example.com/a.git", extras = ["existing"] }',
            id="plain-git-url",
        ),
        pytest.param(
            '{ git = "git+https://example.com/a.git", extras = ["existing"] }',
            id="git-prefixed-url",
        ),
    ],
)
def test_parse_merges_equivalent_git_sources(parser, tmp_path, feature_value):
    content = f"""\
[tool.conda.workspace]
channels = ["conda-forge"]
platforms = ["linux-64"]

[tool.conda.feature.dev.pypi-dependencies]
pkg = {feature_value}

[dependency-groups]
dev = ["pkg[grouped] @ git+https://example.com/a.git"]
"""
    path = tmp_path / "pyproject.toml"
    path.write_text(content, encoding="utf-8")

    dependency = parser.parse(path).features["dev"].pypi_dependencies["pkg"]
    assert dependency.git == "https://example.com/a.git"
    assert dependency.url is None
    assert dependency.extras == ("existing", "grouped")


def test_parse_merges_direct_source_with_unconstrained_requirement(parser, tmp_path):
    content = """\
[tool.conda.workspace]
channels = ["conda-forge"]
platforms = ["linux-64"]

[tool.conda.feature.dev.pypi-dependencies]
pkg = { path = "./a" }

[dependency-groups]
dev = ["pkg"]
"""
    path = tmp_path / "pyproject.toml"
    path.write_text(content, encoding="utf-8")

    dependency = parser.parse(path).features["dev"].pypi_dependencies["pkg"]
    assert dependency.path == "./a"
    assert dependency.git is None
    assert dependency.url is None


def test_parse_merges_plain_requirement_with_git_url_dependency(parser, tmp_path):
    content = """\
[tool.conda.workspace]
channels = ["conda-forge"]
platforms = ["linux-64"]

[tool.conda.feature.dev.pypi-dependencies]
pkg = "*"

[dependency-groups]
dev = ["pkg @ git+https://example.com/a.git"]
"""
    path = tmp_path / "pyproject.toml"
    path.write_text(content, encoding="utf-8")

    dependency = parser.parse(path).features["dev"].pypi_dependencies["pkg"]
    assert dependency.git == "https://example.com/a.git"
    assert dependency.url is None


def test_parse_merges_equivalent_path_sources(parser, tmp_path):
    content = """\
[tool.conda.workspace]
channels = ["conda-forge"]
platforms = ["linux-64"]

[tool.conda.feature.dev.pypi-dependencies]
pkg = { path = "./a" }

[dependency-groups]
dev = ["pkg @ a"]
"""
    path = tmp_path / "pyproject.toml"
    path.write_text(content, encoding="utf-8")

    dependency = parser.parse(path).features["dev"].pypi_dependencies["pkg"]
    assert dependency.path == "./a"


@pytest.mark.parametrize("scheme", ["relative", "file"])
def test_parse_merges_equivalent_url_and_path_sources(parser, tmp_path, scheme):
    if scheme == "relative":
        feature_value = '{ url = "./a" }'
        requirement = "pkg @ a"
        expected_url = "./a"
    else:
        local_path = tmp_path / "a"
        feature_value = f'{{ url = "{local_path.as_uri()}" }}'
        requirement = f"pkg @ {local_path.as_uri()}"
        expected_url = local_path.as_uri()
    content = f"""\
[tool.conda.workspace]
channels = ["conda-forge"]
platforms = ["linux-64"]

[tool.conda.feature.dev.pypi-dependencies]
pkg = {feature_value}

[dependency-groups]
dev = ["{requirement}"]
"""
    path = tmp_path / "pyproject.toml"
    path.write_text(content, encoding="utf-8")

    dependency = parser.parse(path).features["dev"].pypi_dependencies["pkg"]
    assert dependency.url == expected_url
    assert dependency.path is None
