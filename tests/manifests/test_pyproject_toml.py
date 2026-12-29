"""Tests for conda_workspaces.manifests.pyproject_toml."""

from __future__ import annotations

from pathlib import Path

import pytest
from conda.models.match_spec import MatchSpec

from conda_workspaces.exceptions import CondaWorkspacesError, WorkspaceParseError
from conda_workspaces.manifests.base import ProjectDependencyOrigin
from conda_workspaces.manifests.pyproject_toml import PyprojectTomlParser


@pytest.fixture
def parser():
    return PyprojectTomlParser()


@pytest.fixture
def project_origin(parser, tmp_path):
    def origin(
        manifest,
        environment="default",
        dependency_key="pypi-dependencies",
        name="",
        platform="linux-64",
    ):
        path = tmp_path / "pyproject.toml"
        path.write_text(manifest, encoding="utf-8")
        config = parser.parse(path)
        data = parser.load_toml(path).unwrap()
        return parser.project_dependency_origin(
            config,
            data,
            config.environments[environment],
            dependency_key,
            name,
            platform,
        )

    return origin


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


@pytest.mark.parametrize("tool", ["conda", "pixi"])
@pytest.mark.parametrize(
    "requires_python, tables, environment, expected",
    [
        (">= 3.11, < 4", "", "default", "python >=3.11,<4"),
        ("==3.11.*", "", "default", "python 3.11.*"),
        ("", "", "default", None),
        (
            ">=3.11",
            '[tool.TOOL.dependencies]\npython = "3.12.*"',
            "default",
            "python 3.12.*",
        ),
        (
            ">=3.11",
            '[tool.TOOL.target.linux-64.dependencies]\npython = "3.12.*"',
            "default",
            "python 3.12.*",
        ),
        (
            ">=3.11",
            (
                '[tool.TOOL.feature.old.dependencies]\npython = "3.10.*"\n'
                '[tool.TOOL.environments]\nold = ["old"]'
            ),
            "old",
            "python 3.10.*",
        ),
        (
            ">=3.11",
            "[tool.TOOL.environments]\nbare = { no-default-feature = true }",
            "bare",
            None,
        ),
    ],
    ids=[
        "range",
        "wildcard",
        "empty",
        "explicit-dependency",
        "explicit-target",
        "explicit-feature",
        "no-default-feature",
    ],
)
def test_parse_requires_python(
    parser, tmp_path, tool, requires_python, tables, environment, expected
):
    """``requires-python`` applies unless the workspace sets its own ``python``."""
    path = tmp_path / "pyproject.toml"
    path.write_text(
        f"""\
[project]
name = "requires-python"
requires-python = "{requires_python}"

[tool.{tool}.workspace]
channels = ["conda-forge"]
platforms = ["linux-64"]

{tables.replace("TOOL", tool)}
""",
        encoding="utf-8",
    )

    config = parser.parse(path)
    dependencies = config.merged_conda_dependencies(
        config.environments[environment], "linux-64"
    )
    assert dependencies.get("python") == (MatchSpec(expected) if expected else None)


@pytest.mark.parametrize(
    "requires_python, installs_tomli", [(">=3.10", True), (">=3.11", False)]
)
def test_requires_python_decides_markers(
    parser, tmp_path, requires_python, installs_tomli
):
    path = tmp_path / "pyproject.toml"
    path.write_text(
        f"""\
[project]
requires-python = "{requires_python}"
dependencies = ["tomli; python_version < '3.11'"]

[tool.conda.workspace]
channels = ["conda-forge"]
platforms = ["linux-64"]
""",
        encoding="utf-8",
    )
    config = parser.parse(path)
    merged = config.merged_pypi_dependencies(config.environments["default"], "linux-64")
    assert bool(merged) is installs_tomli


@pytest.mark.parametrize("value", ['"not valid"', '"^3.11"', "3"])
def test_parse_rejects_invalid_requires_python(parser, tmp_path, value):
    path = tmp_path / "pyproject.toml"
    path.write_text(
        f"[project]\nrequires-python = {value}\n"
        "[tool.conda.workspace]\nchannels = []\n",
        encoding="utf-8",
    )
    with pytest.raises(WorkspaceParseError, match="Invalid specifier"):
        parser.parse(path)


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


@pytest.fixture
def dependency_group_manifest(tmp_path):
    """Return a writer for a manifest whose ``dev`` environment selects ``dev``."""

    def write(groups: str, tables: str = "") -> Path:
        path = tmp_path / "pyproject.toml"
        path.write_text(
            f"[dependency-groups]\n{groups}\n"
            '[project]\nname = "My_App"\n'
            "[tool.conda.workspace]\n"
            'channels = ["conda-forge"]\nplatforms = ["linux-64"]\n'
            f"{tables}\n[tool.conda.environments]\nplain = []\n"
            'dev = ["dev"]\nboth = ["dev", "test"]\n',
            encoding="utf-8",
        )
        return path

    return write


@pytest.mark.parametrize(
    "groups, tables, expected",
    [
        ('dev = ["ruff>=0.9", "coverage[toml]"]', "", ["coverage[toml]", "ruff>=0.9"]),
        (
            'Dev = ["pytest<9", {include-group = "T_d"}]\nt-d = ["PyTest[x]>=8"]',
            "",
            ["pytest[x]<9,>=8"],
        ),
        (
            'dev = ["my.py<1", "ruff"]',
            '[tool.conda.feature.dev.pypi-dependencies]\nmy_py = ">=0.5"',
            ["my_py<1,>=0.5", "ruff"],
        ),
        (
            'dev = ["foo[a]>=2", "bar[x]>=1", "baz @ ./baz", "qux[x]>=1", "ruff"]',
            (
                '[tool.conda.pypi-dependencies]\nfoo = "*"\nbaz = ">=3"\n'
                'bar = { path = "./bar" }\nqux = { git = "https://example.com/qux" }'
            ),
            [
                "bar @ ./bar",
                "baz>=3",
                "foo[a]>=2",
                "qux @ git+https://example.com/qux",
                "ruff",
            ],
        ),
        (
            """dev = [
                "a @ ./a", "a>=1", "a @ ./a",
                "b>=1", "b @ ./b",
                "c @ https://example.com/c.whl", "c>=1",
                "d>=1", "d @ https://example.com/d.whl",
            ]""",
            "",
            [
                "a @ ./a",
                "b @ ./b",
                "c @ https://example.com/c.whl",
                "d @ https://example.com/d.whl",
            ],
        ),
        (
            """dev = [
                "foo @ ./linux ; sys_platform == 'linux'",
                "foo @ ./win ; sys_platform == 'win32'",
            ]""",
            "",
            ["foo @ ./linux"],
        ),
        (
            'dev = ["pytest>=7", "torch @ https://example.com/torch.whl", "ruff"]',
            '[tool.conda.dependencies]\npytest = "7.4.*"\npytorch = "*"',
            ["pytest>=7", "ruff"],
        ),
        (
            'dev = ["ruff"]',
            (
                '[tool.conda.dependencies]\npytest = "7.4.*"\n'
                '[tool.conda.pypi-dependencies]\npytest = ">=7"'
            ),
            ["pytest>=7", "ruff"],
        ),
        ('dev = ["ruff"]\nold = ["my-app[nope]"]', "", ["ruff"]),
        (
            "dev = ['tomli; python_version < \"3.11\"', 'ruff; os_name == \"nt\"']",
            "",
            ['tomli; python_version < "3.11"'],
        ),
        (
            """dev = [
                "numpy<2; python_version < '3.12'",
                "numpy>=2; python_version >= '3.12'",
            ]""",
            '[tool.conda.dependencies]\npython = "3.13.*"',
            ["numpy>=2"],
        ),
        (
            """dev = [
                "foo>=2; python_version < '3.11'",
                "bar>=2; python_version < '3.11'",
            ]""",
            (
                '[tool.conda.dependencies]\nbar = "*"\n'
                '[tool.conda.pypi-dependencies]\nFoo = ">=1"'
            ),
            ["Foo>=1", 'Foo>=2; python_version < "3.11"'],
        ),
        (
            'dev = ["Back__ports.zstd>=1", "back-ports-zstd<2", "jaraco.classes<4"]',
            '[tool.conda.pypi-dependencies]\n"Jaraco.Classes" = ">=3"',
            ["Jaraco.Classes<4,>=3", "back-ports.zstd<2,>=1"],
        ),
    ],
    ids=[
        "simple",
        "include-merges-repeats",
        "adds-to-pypi-table",
        "pypi-table-source-wins",
        "repeats-keep-source",
        "source-per-platform",
        "conda-dependency-replaces-source",
        "conda-keeps-explicit-pypi-table",
        "unselected-group-ignored",
        "markers",
        "marker-settled-by-python",
        "marker-adds-to-pypi-table-but-not-to-conda",
        "dotted-names",
    ],
)
def test_selected_dependency_group(
    parser, dependency_group_manifest, groups, tables, expected
):
    config = parser.parse(dependency_group_manifest(groups, tables))

    dev = config.merged_pypi_dependencies(config.environments["dev"], "linux-64")
    plain = config.merged_pypi_dependencies(config.environments["plain"], "linux-64")

    assert sorted(map(str, dev.values())) == expected
    assert "ruff" not in plain


@pytest.mark.parametrize(
    "groups, message",
    [
        ('dev = [{include-group = "dev"}]', "cycle: dev -> dev"),
        ('dev = [{include-group = "nope"}]', "'nope' not found"),
        ('dev = ["not a requirement!"]', "Expected"),
        ('dev = ["my-app[test]"]', "not found"),
        ("dev = ['my-app[test]; os_name == \"nt\"']", "can only name extras"),
        ('dev = ["my-app[test]>=1"]', "can only name extras"),
        ('dev = ["my-app @ https://u:hunter2@a.com/b"]', "'my-app @ https://a.com/b'"),
        ('dev = ["foo @ ./a", "foo @ ./b"]', "'foo' .* sources, ./a and ./b"),
        ('dev = ["foo @ ./a", "foo @ https://a.com/b"]', "./a and https://a.com/b"),
    ],
    ids=[
        "cycle",
        "missing-include",
        "invalid-requirement",
        "missing-extra",
        "self-reference-marker",
        "self-reference-version",
        "self-reference-url",
        "different-paths",
        "path-and-url",
    ],
)
def test_selected_dependency_group_error(
    parser, dependency_group_manifest, groups, message
):
    with pytest.raises(WorkspaceParseError, match=message):
        parser.parse(dependency_group_manifest(groups))


def test_dependency_group_joins_feature_with_other_spelling(parser, tmp_path):
    path = tmp_path / "pyproject.toml"
    manifest = (
        '[dependency-groups]\ndev-tools = ["ruff"]\ndefault = ["pytest"]\n'
        "[tool.conda.workspace]\nchannels = []\nplatforms = ['linux-64']\n"
        '[tool.conda.feature.dev_tools.dependencies]\nmake = "*"\n'
        '[tool.conda.environments]\ndev = ["Dev.Tools"]\n'
    )
    path.write_text(manifest, encoding="utf-8")
    config = parser.parse(path)
    dev = config.environments["dev"]

    assert dev.features == ["dev_tools"]
    assert list(config.merged_conda_dependencies(dev)) == ["make"]
    assert list(config.merged_pypi_dependencies(dev)) == ["pytest", "ruff"]

    path.write_text(
        manifest + '[tool.conda.feature.dev-tools.dependencies]\ncmake = "*"\n',
        encoding="utf-8",
    )
    with pytest.raises(WorkspaceParseError, match="matches several features"):
        parser.parse(path)

    path.write_text(
        path.read_text(encoding="utf-8").replace("Dev.Tools", "dev-tools"),
        encoding="utf-8",
    )
    config = parser.parse(path)
    assert config.environments["dev"].features == ["dev-tools"]


def test_dependency_groups_in_one_environment_all_apply(
    parser, dependency_group_manifest
):
    path = dependency_group_manifest(
        'dev = ["pytest>=8", "foo", "bar"]\ntest = ["pytest[x]<9", "foo>=2"]',
        '[tool.conda.pypi-dependencies]\nbar = { path = "./bar" }',
    )
    config = parser.parse(path)
    both = config.environments["both"]

    merged = config.merged_pypi_dependencies(both, "linux-64")

    assert sorted(map(str, merged.values())) == [
        "bar @ ./bar",
        "foo>=2",
        "pytest[x]<9,>=8",
    ]
    assert config.resolution_work_items(both) == (
        config.resolution_work_items(config.environments["plain"]) + 2 + 3 + 2
    )


def test_dependency_groups_in_one_environment_reject_different_sources(
    parser, dependency_group_manifest
):
    groups = 'dev = ["foo @ ./a"]\ntest = ["foo @ https://u:hunter2@a.com/b"]'
    config = parser.parse(dependency_group_manifest(groups))

    dev = config.merged_pypi_dependencies(config.environments["dev"], "linux-64")
    assert list(map(str, dev.values())) == ["foo @ ./a"]
    with pytest.raises(CondaWorkspacesError, match="./a and https://a.com/b"):
        config.merged_pypi_dependencies(config.environments["both"], "linux-64")

    table = '[tool.conda.pypi-dependencies]\nfoo = { path = "./c" }'
    config = parser.parse(dependency_group_manifest(groups, table))
    both = config.merged_pypi_dependencies(config.environments["both"], "linux-64")
    assert list(map(str, both.values())) == ["foo @ ./c"]


def test_nested_dependency_group_includes_expand_once(
    parser, dependency_group_manifest
):
    include = "{include-group = 'g%d'}"
    levels = [f"g{i} = [{include % (i + 1)}, {include % (i + 1)}]" for i in range(40)]
    path = dependency_group_manifest(
        "\n".join([f"dev = [{include % 0}]", *levels, "g40 = ['pytest']"])
    )
    config = parser.parse(path)
    dev = config.merged_pypi_dependencies(config.environments["dev"], "linux-64")
    assert list(map(str, dev.values())) == ["pytest"]


PROJECT = """
[project]
name = "My_App"
dependencies = ["requests>=2", "pywin32; sys_platform == 'win32'"]

[project.optional-dependencies]
Test = ["pytest>=8", "coverage"]
all = ["my.app[test,docs]", "requests<3"]
docs = ["sphinx"]
lint = ["flake8"]

[dependency-groups]
dev = ["my-app[all]", "pytest<9"]
lint = ["ruff"]

[tool.pixi.workspace]
channels = ["conda-forge"]
platforms = ["linux-64", "win-64"]

[tool.pixi.environments]
default = []
test = ["test"]
dev = ["dev"]
lint = { features = ["lint"], no-default-feature = true }
"""


@pytest.mark.parametrize(
    "environment, platform, expected",
    [
        ("default", "linux-64", ["requests>=2"]),
        ("default", "win-64", ["pywin32", "requests>=2"]),
        ("test", "linux-64", ["coverage", "pytest>=8", "requests>=2"]),
        (
            "dev",
            "linux-64",
            ["coverage", "pytest<9,>=8", "requests<3,>=2", "sphinx"],
        ),
        ("lint", "linux-64", ["ruff"]),
    ],
    ids=["default", "platform-marker", "extra", "self-reference", "group-over-extra"],
)
def test_project_requirements(parser, tmp_path, environment, platform, expected):
    path = tmp_path / "pyproject.toml"
    path.write_text(
        PROJECT,
        encoding="utf-8",
    )
    config = parser.parse(path)

    merged = config.merged_pypi_dependencies(config.environments[environment], platform)

    assert sorted(map(str, merged.values())) == expected


@pytest.mark.parametrize(
    "tables, message",
    [
        ('dependency-groups = ["pytest"]', "dependency-groups. must be a table"),
        ("project.optional-dependencies = []", "dependencies. must be a table"),
        ('project.dependencies = "requests"', "string rather than a list"),
        ('project.dependencies = ["not a requirement!"]', "Expected"),
        (
            """[project]
            name = "a"
            dependencies = ["a[x]"]
            optional-dependencies = { x = ["a[y]"], y = ["a[x]"] }""",
            r"cycle: default -> a\[x\] -> a\[y\] -> a\[x\]",
        ),
    ],
    ids=["groups", "extras", "string", "invalid-requirement", "extras-cycle"],
)
def test_python_requirements_reject_invalid_tables(parser, tmp_path, tables, message):
    path = tmp_path / "pyproject.toml"
    path.write_text(
        f'{tables}\n[tool.conda.workspace]\nchannels = []\nplatforms = ["linux-64"]\n',
        encoding="utf-8",
    )
    with pytest.raises(WorkspaceParseError, match=message):
        parser.parse(path)


@pytest.mark.parametrize(
    ("environment", "dependency_key", "name", "platform", "expected"),
    [
        (
            "default",
            "pypi-dependencies",
            "requests",
            "linux-64",
            ProjectDependencyOrigin("[project] dependencies", None),
        ),
        (
            "default",
            "pypi-dependencies",
            "pywin32",
            "win-64",
            ProjectDependencyOrigin("[project] dependencies", None),
        ),
        ("default", "pypi-dependencies", "pywin32", "linux-64", None),
        (
            "test",
            "pypi-dependencies",
            "pytest",
            "linux-64",
            ProjectDependencyOrigin("[project.optional-dependencies] Test", "test"),
        ),
        (
            "dev",
            "pypi-dependencies",
            "coverage",
            "linux-64",
            ProjectDependencyOrigin("[project.optional-dependencies] Test", "dev"),
        ),
        (
            "dev",
            "pypi-dependencies",
            "sphinx",
            "linux-64",
            ProjectDependencyOrigin("[project.optional-dependencies] docs", "dev"),
        ),
        (
            "dev",
            "pypi-dependencies",
            "pytest",
            "linux-64",
            ProjectDependencyOrigin("[dependency-groups] dev", "dev"),
        ),
        ("test", "pypi-dependencies", "missing", "linux-64", None),
        ("default", "dependencies", "requests", "linux-64", None),
        ("default", "other", "requests", "linux-64", None),
    ],
    ids=[
        "project-dependencies",
        "platform-marker-applies",
        "platform-marker-filtered",
        "optional-extra",
        "self-referenced-extra",
        "self-referenced-docs",
        "group-wins-over-extra",
        "unknown-dependency",
        "non-python-conda-dependency",
        "non-dependency-key",
    ],
)
def test_project_dependency_origin(
    project_origin,
    environment,
    dependency_key,
    name,
    platform,
    expected,
):
    assert (
        project_origin(
            PROJECT,
            environment=environment,
            dependency_key=dependency_key,
            name=name,
            platform=platform,
        )
        == expected
    )


@pytest.mark.parametrize("tool", ["conda", "pixi"])
def test_project_dependency_origin_requires_python(project_origin, tool):
    manifest = (
        '[project]\nname = "pkg"\nrequires-python = ">=3.11"\n\n'
        f'[tool.{tool}.workspace]\nchannels = []\nplatforms = ["linux-64"]\n\n'
        f"[tool.{tool}.environments]\nisolated = {{ no-default-feature = true }}\n"
    )

    assert project_origin(
        manifest,
        dependency_key="dependencies",
        name="python",
    ) == ProjectDependencyOrigin("[project] requires-python", None)
    assert (
        project_origin(
            manifest,
            environment="isolated",
            dependency_key="dependencies",
            name="python",
        )
        is None
    )


def test_project_dependency_origin_skips_conda_overridden_requirement(
    project_origin,
):
    manifest = """\
[project]
name = "pkg"
requires-python = ">=3.10"
dependencies = [
  "numpy>=1; python_version < '3.12'",
  "scipy>=1; python_version < '3.12'",
]

[tool.conda.workspace]
channels = []
platforms = ["linux-64"]

[tool.conda.dependencies]
numpy = "*"
"""

    assert project_origin(manifest, name="numpy") is None
    assert project_origin(
        manifest, name='scipy; python_version < "3.12"'
    ) == ProjectDependencyOrigin("[project] dependencies", None)


def test_project_dependency_origin_feature_without_standard_group(project_origin):
    manifest = """\
[project]
name = "pkg"
dependencies = ["requests>=2"]

[tool.conda.workspace]
channels = []
platforms = ["linux-64"]

[tool.conda.feature.custom.pypi-dependencies]
requests = ">=1"

[tool.conda.environments]
custom = ["custom"]
"""

    assert project_origin(
        manifest,
        environment="custom",
        name="requests",
    ) == ProjectDependencyOrigin("[project] dependencies", None)
