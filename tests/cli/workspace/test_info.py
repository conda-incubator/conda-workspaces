"""Tests for conda_workspaces.cli.workspace.info."""

from __future__ import annotations

import json
from io import StringIO
from typing import TYPE_CHECKING

import pytest
from conda.exceptions import ArgumentError, CondaValueError
from rich.console import Console

from conda_workspaces.cli.workspace.info import execute_info
from conda_workspaces.exceptions import WorkspaceParseError
from conda_workspaces.models import LockfileStatus

from ..conftest import make_args

if TYPE_CHECKING:
    from pathlib import Path

    from tests.conftest import CreateWorkspaceEnv

_DEFAULTS = {
    "manifest_file": None,
    "environment": None,
    "json": False,
    "packages": False,
}


@pytest.fixture
def pyproject_info_details(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    rich_console: Console,
):
    def load(tool: str, manifest: str) -> dict[str, dict[str, object]]:
        (tmp_path / "pyproject.toml").write_text(
            manifest.replace("{tool}", tool), encoding="utf-8"
        )
        monkeypatch.chdir(tmp_path)
        execute_info(make_args(_DEFAULTS, json=True), console=rich_console)
        data = json.loads(rich_console.file.getvalue())
        return {detail["name"]: detail for detail in data["environment_details"]}

    return load


def test_info_workspace_overview(
    pixi_workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
    rich_console: Console,
) -> None:
    monkeypatch.chdir(pixi_workspace)
    args = make_args(_DEFAULTS)
    result = execute_info(args, console=rich_console)
    assert result == 0
    out = rich_console.file.getvalue()
    assert "Manifest" in out
    assert "Environments" in out
    assert "default" in out
    assert "test" in out
    assert "conda-forge" in out


def test_info_explicit_manifest_allows_symlinked_parent(
    pixi_workspace: Path,
    tmp_path: Path,
    rich_console: Console,
) -> None:
    linked_workspace = tmp_path / "linked-workspace"
    linked_workspace.symlink_to(pixi_workspace, target_is_directory=True)

    result = execute_info(
        make_args(
            _DEFAULTS,
            manifest_file=linked_workspace / "pixi.toml",
        ),
        console=rich_console,
    )

    assert result == 0
    assert "default" in rich_console.file.getvalue()


def test_info_does_not_emit_manifest_terminal_controls(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    payload = "spoof\x1b[2J\x1b]8;;https://example.invalid\x1b\\"
    manifest = tmp_path / "conda.toml"
    manifest.write_text(
        "[workspace]\n"
        f"name = {json.dumps(payload)}\n"
        f"description = {json.dumps(payload)}\n"
        'channels = ["conda-forge"]\n'
        'platforms = ["linux-64"]\n',
        encoding="utf-8",
    )
    console = Console(file=StringIO(), force_terminal=True)
    monkeypatch.chdir(tmp_path)

    result = execute_info(make_args(_DEFAULTS), console=console)

    assert result == 0
    output = console.file.getvalue()
    assert "\x1b[2J" not in output
    assert "\x1b]8;;https://example.invalid" not in output
    assert r"\x1b[2J" in output


@pytest.mark.parametrize(
    ("filename", "table_prefix"),
    [
        ("conda.toml", ""),
        ("pixi.toml", ""),
        ("pyproject.toml", "tool.conda."),
        ("pyproject.toml", "tool.pixi."),
    ],
    ids=["conda", "pixi", "pyproject-conda", "pyproject-pixi"],
)
@pytest.mark.parametrize(
    ("env_name", "display_name"),
    [
        ("ordinary", "ordinary"),
        ("erase\x1b[2J", r"erase\x1b[2J"),
        ("line\rnext\nlast\ttab", r"line\x0dnext\x0alast\x09tab"),
        ("c1\x9b2J", r"c1\x9b2J"),
    ],
    ids=["ordinary", "escape", "line-controls", "c1"],
)
def test_info_escapes_environment_name_in_platform_warning(
    tmp_path: Path,
    rich_console: Console,
    caplog: pytest.LogCaptureFixture,
    filename: str,
    table_prefix: str,
    env_name: str,
    display_name: str,
) -> None:
    manifest = tmp_path / filename
    manifest.write_text(
        f"[{table_prefix}workspace]\n"
        'name = "warning-test"\n'
        'channels = ["conda-forge"]\n'
        'platforms = ["linux-64", "win-64"]\n'
        f"[{table_prefix}feature.linux]\n"
        'platforms = ["linux-64"]\n'
        f"[{table_prefix}feature.windows]\n"
        'platforms = ["win-64"]\n'
        f"[{table_prefix}environments]\n"
        f'{json.dumps(env_name)} = ["linux", "windows"]\n',
        encoding="utf-8",
    )

    result = execute_info(
        make_args(_DEFAULTS, manifest_file=manifest),
        console=rich_console,
    )

    assert result == 0
    message = "".join(
        record.getMessage()
        for record in caplog.records
        if record.name == "conda_workspaces.resolver"
    )
    assert "Feature platform intersection" in message
    assert "falling back to workspace platforms" in message
    assert f"environment '{display_name}'" in message
    assert not any(ord(char) < 32 or 0x7F <= ord(char) <= 0x9F for char in message)


@pytest.mark.parametrize(
    "selector",
    ["directory", "missing"],
    ids=["directory", "missing"],
)
def test_info_rejects_non_file_manifest_selector(
    tmp_path: Path,
    selector: str,
) -> None:
    manifest_file = tmp_path if selector == "directory" else tmp_path / "missing.toml"

    with pytest.raises(CondaValueError, match="must name an existing"):
        execute_info(make_args(_DEFAULTS, manifest_file=manifest_file))


@pytest.mark.parametrize(
    "env_name, expected_fragments",
    [
        (
            "default",
            ["Environment", "default", "Installed", "no", "conda-forge", "python"],
        ),
        (
            "test",
            ["Environment", "test", "python", "pytest"],
        ),
    ],
    ids=["default-text", "named-env"],
)
def test_info_env_details(
    pixi_workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
    rich_console: Console,
    env_name: str,
    expected_fragments: list[str],
) -> None:
    monkeypatch.chdir(pixi_workspace)
    args = make_args(_DEFAULTS, environment=env_name)
    result = execute_info(args, console=rich_console)
    assert result == 0
    out = rich_console.file.getvalue()
    for fragment in expected_fragments:
        assert fragment in out


def test_info_installed_env(
    pixi_workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
    rich_console: Console,
    tmp_workspace_env: CreateWorkspaceEnv,
) -> None:
    monkeypatch.chdir(pixi_workspace)
    tmp_workspace_env(pixi_workspace, "default", pkg_count=3)

    args = make_args(_DEFAULTS, environment="default")
    execute_info(args, console=rich_console)
    out = rich_console.file.getvalue()
    assert "Installed" in out and "yes" in out
    assert "Packages" in out and "3" in out


def test_info_json_workspace(
    pixi_workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
    rich_console: Console,
) -> None:
    monkeypatch.chdir(pixi_workspace)
    args = make_args(_DEFAULTS, json=True)
    execute_info(args, console=rich_console)
    out = rich_console.file.getvalue()
    data = json.loads(out)
    assert data["name"] == "cli-test"
    assert "environments" in data
    assert "channels" in data
    assert [detail["name"] for detail in data["environment_details"]] == [
        "default",
        "test",
    ]
    assert all("packages" not in detail for detail in data["environment_details"])


def test_info_json_env(
    pixi_workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
    rich_console: Console,
) -> None:
    monkeypatch.chdir(pixi_workspace)
    args = make_args(_DEFAULTS, environment="default", json=True)
    execute_info(args, console=rich_console)
    out = rich_console.file.getvalue()
    data = json.loads(out)
    assert data["name"] == "default"
    assert data["features"] == []
    assert data["no_default_feature"] is False
    assert "conda_dependencies" in data
    assert "channels" in data


@pytest.mark.parametrize(
    ("filename", "namespace"),
    [
        pytest.param("conda.toml", "", id="conda-toml"),
        pytest.param("pixi.toml", "", id="pixi-toml"),
        pytest.param("pyproject.toml", "tool.conda", id="pyproject-conda"),
        pytest.param("pyproject.toml", "tool.pixi", id="pyproject-pixi"),
    ],
)
def test_info_json_environment_details_include_dependency_provenance(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    rich_console: Console,
    filename: str,
    namespace: str,
) -> None:
    prefix = f"{namespace}." if namespace else ""
    content = f"""\
[{prefix}workspace]
name = "snapshot"
channels = ["conda-forge"]
platforms = [{{ name = "linux-64-cuda", platform = "linux-64" }}]

[{prefix}workspace.dependencies]
python = ">=3.12"

[{prefix}dependencies]
python = {{ workspace = true, build = "py*" }}
shared = ">=1"

[{prefix}target.linux-64.dependencies]
shared = ">=2"

[{prefix}feature.test.dependencies]
pytest = ">=8"

[{prefix}feature.test.pypi-dependencies]
requests = ">=2"
vcs = {{ git = "https://example.com/repo.git", branch = "main" }}

[{prefix}feature.test.target.linux-64-cuda.dependencies]
shared = ">=3"

[{prefix}feature.test.target.linux-64-cuda.pypi-dependencies]
flask = ">=3"

[{prefix}environments.test]
features = ["test"]

[{prefix}environments.test.dependencies]
private = ">=1"

[{prefix}environments.test.target.linux-64-cuda.dependencies]
shared = ">=4"

[{prefix}environments.isolated]
no-default-feature = true

[{prefix}environments.isolated.dependencies]
standalone = ">=1"
"""
    (tmp_path / filename).write_text(content, encoding="utf-8")
    monkeypatch.chdir(tmp_path)

    execute_info(make_args(_DEFAULTS, json=True), console=rich_console)

    data = json.loads(rich_console.file.getvalue())
    details = {detail["name"]: detail for detail in data["environment_details"]}
    test = details["test"]
    assert test["features"] == ["test"]
    assert test["no_default_feature"] is False
    assert test["installed"] is False
    assert test["channels"] == ["conda-forge"]
    assert test["platforms"] == ["linux-64-cuda"]

    resolution = test["resolutions"][0]
    assert resolution["platform"] == "linux-64-cuda"
    assert resolution["subdir"] == "linux-64"
    conda = resolution["conda_dependencies"]
    pypi = resolution["pypi_dependencies"]
    assert conda["python"]["provenance"] == {
        "source": "workspace",
        "table": f"[{prefix}dependencies]",
        "location": {
            "environment": None,
            "feature": None,
            "platform": None,
        },
        "inherited_from": f"[{prefix}workspace.dependencies]",
    }
    assert conda["shared"]["spec"].endswith(">=4")
    assert conda["shared"]["provenance"]["source"] == "workspace"
    assert conda["shared"]["provenance"]["table"] == (
        f"[{prefix}environments.test.target.linux-64-cuda.dependencies]"
    )
    assert conda["shared"]["provenance"]["location"] == {
        "environment": "test",
        "feature": None,
        "platform": "linux-64-cuda",
    }
    assert conda["pytest"]["provenance"]["table"] == (
        f"[{prefix}feature.test.dependencies]"
    )
    assert conda["private"]["provenance"]["table"] == (
        f"[{prefix}environments.test.dependencies]"
    )
    assert pypi["requests"]["provenance"]["source"] == "workspace"
    assert pypi["requests"]["provenance"]["table"] == (
        f"[{prefix}feature.test.pypi-dependencies]"
    )
    assert pypi["requests"]["provenance"]["location"] == {
        "environment": None,
        "feature": "test",
        "platform": None,
    }
    assert pypi["requests"]["spec"] == {"version": ">=2"}
    assert pypi["vcs"]["spec"] == {
        "git": "https://example.com/repo.git",
        "branch": "main",
    }
    assert pypi["flask"]["provenance"] == {
        "source": "workspace",
        "table": (f"[{prefix}feature.test.target.linux-64-cuda.pypi-dependencies]"),
        "location": {
            "environment": None,
            "feature": "test",
            "platform": "linux-64-cuda",
        },
    }

    isolated = details["isolated"]
    assert isolated["features"] == []
    assert isolated["no_default_feature"] is True
    isolated_conda = isolated["resolutions"][0]["conda_dependencies"]
    assert set(isolated_conda) == {"standalone"}


@pytest.mark.parametrize("tool", ["conda", "pixi"], ids=["conda", "pixi"])
def test_info_json_filtered_workspace_pypi_declaration_uses_project_origin(
    pyproject_info_details,
    tool: str,
) -> None:
    details = pyproject_info_details(
        tool,
        """\
[project]
name = "pkg"
dependencies = ["requests>=2"]

[tool.{tool}.pypi-dependencies]
requests = { version = ">=1", env-markers = "sys_platform == 'win32'" }

[tool.{tool}.workspace]
channels = ["conda-forge"]
platforms = ["linux-64", "win-64"]
""",
    )

    resolutions = {
        resolution["platform"]: resolution
        for resolution in details["default"]["resolutions"]
    }
    linux = resolutions["linux-64"]["pypi_dependencies"]["requests"]
    assert linux["provenance"] == {
        "source": "project",
        "table": "[project] dependencies",
        "location": {"environment": None, "feature": None, "platform": None},
    }
    win = resolutions["win-64"]["pypi_dependencies"]["requests"]
    assert win["provenance"] == {
        "source": "workspace",
        "table": f"[tool.{tool}.pypi-dependencies]",
        "location": {"environment": None, "feature": None, "platform": None},
    }


@pytest.mark.parametrize("tool", ["conda", "pixi"], ids=["conda", "pixi"])
def test_info_json_project_dependency_provenance(
    pyproject_info_details,
    tool: str,
) -> None:
    details = pyproject_info_details(
        tool,
        """\
[project]
name = "My_App"
requires-python = ">=3.11"
dependencies = ["requests>=2"]

[project.optional-dependencies]
test = ["coverage[toml]", "pytest>=8", "requests<3"]
all = ["my.app[test,docs]", "urllib3<3"]
Docs = ["sphinx"]
overlap = ["extra-only", "shared>=1"]

[dependency-groups]
dev = ["my-app[all]", "pytest<9", {include-group = "tools"}]
tools = ["ruff"]
overlap = ["group-only", "shared>=2"]

[tool.{tool}.workspace]
channels = ["conda-forge"]
platforms = ["linux-64"]

[tool.{tool}.environments]
plain = []
test = ["test"]
dev = ["dev"]
overlap = ["overlap"]
""",
    )

    plain_resolution = details["plain"]["resolutions"][0]
    assert plain_resolution["conda_dependencies"]["python"]["provenance"] == {
        "source": "project",
        "table": "[project] requires-python",
        "location": {"environment": None, "feature": None, "platform": None},
    }
    assert plain_resolution["pypi_dependencies"]["requests"]["provenance"] == {
        "source": "project",
        "table": "[project] dependencies",
        "location": {"environment": None, "feature": None, "platform": None},
    }

    test_pypi = details["test"]["resolutions"][0]["pypi_dependencies"]
    assert test_pypi["coverage"]["provenance"] == {
        "source": "project",
        "table": "[project.optional-dependencies] test",
        "location": {"environment": None, "feature": "test", "platform": None},
    }
    assert test_pypi["pytest"]["provenance"]["table"] == (
        "[project.optional-dependencies] test"
    )
    assert test_pypi["requests"]["provenance"]["table"] == (
        "[project.optional-dependencies] test"
    )

    dev_pypi = details["dev"]["resolutions"][0]["pypi_dependencies"]
    assert dev_pypi["coverage"]["provenance"]["table"] == (
        "[project.optional-dependencies] test"
    )
    assert dev_pypi["requests"]["provenance"]["table"] == (
        "[project.optional-dependencies] test"
    )
    assert dev_pypi["sphinx"]["provenance"]["table"] == (
        "[project.optional-dependencies] Docs"
    )
    assert dev_pypi["urllib3"]["provenance"]["table"] == (
        "[project.optional-dependencies] all"
    )
    assert dev_pypi["pytest"]["provenance"]["table"] == "[dependency-groups] dev"
    assert dev_pypi["ruff"]["provenance"]["table"] == "[dependency-groups] tools"
    assert {dependency["provenance"]["source"] for dependency in dev_pypi.values()} == {
        "project"
    }
    assert {
        dependency["provenance"]["location"]["feature"]
        for dependency in dev_pypi.values()
    } == {"dev"}

    overlap_pypi = details["overlap"]["resolutions"][0]["pypi_dependencies"]
    assert set(overlap_pypi) == {"group-only", "requests", "shared"}
    assert overlap_pypi["group-only"]["provenance"] == {
        "source": "project",
        "table": "[dependency-groups] overlap",
        "location": {"environment": None, "feature": "overlap", "platform": None},
    }
    assert overlap_pypi["shared"]["provenance"]["table"] == (
        "[dependency-groups] overlap"
    )


@pytest.mark.parametrize("tool", ["conda", "pixi"], ids=["conda", "pixi"])
@pytest.mark.parametrize(
    ("metadata", "expected_table", "other_dependency"),
    [
        (
            '[project.optional-dependencies]\ndefault = ["opt-only", "shared<3"]',
            "[project.optional-dependencies] default",
            "opt-only",
        ),
        (
            '[dependency-groups]\ndefault = ["grp-only", "shared>=2"]',
            "[dependency-groups] default",
            "grp-only",
        ),
    ],
    ids=["optional-default", "group-default"],
)
def test_info_json_project_default_metadata(
    pyproject_info_details,
    tool: str,
    metadata: str,
    expected_table: str,
    other_dependency: str,
) -> None:
    details = pyproject_info_details(
        tool,
        (
            '[project]\nname = "pkg"\ndependencies = ["shared>=1"]\n\n'
            f"{metadata}\n\n"
            "[tool.{tool}.workspace]\n"
            'channels = ["conda-forge"]\n'
            'platforms = ["linux-64"]\n'
        ),
    )

    pypi = details["default"]["resolutions"][0]["pypi_dependencies"]
    assert set(pypi) == {"shared", other_dependency}
    for name in pypi:
        assert pypi[name]["provenance"] == {
            "source": "project",
            "table": expected_table,
            "location": {"environment": None, "feature": None, "platform": None},
        }


@pytest.mark.parametrize("tool", ["conda", "pixi"], ids=["conda", "pixi"])
@pytest.mark.parametrize(
    ("python_table", "expected_table", "expected_platform"),
    [
        (
            "dependencies",
            "[tool.{tool}.dependencies]",
            None,
        ),
        (
            "target.linux-64.dependencies",
            "[tool.{tool}.target.linux-64.dependencies]",
            "linux-64",
        ),
    ],
    ids=["top-level", "platform-target"],
)
def test_info_json_workspace_declaration_wins_over_project_metadata(
    pyproject_info_details,
    tool: str,
    python_table: str,
    expected_table: str,
    expected_platform: str | None,
) -> None:
    details = pyproject_info_details(
        tool,
        (
            '[project]\nname = "pkg"\nrequires-python = ">=3.11"\n'
            'dependencies = ["requests>=2"]\n\n'
            f"[tool.{{tool}}.{python_table}]\n"
            'python = "3.12.*"\n\n'
            '[tool.{tool}.pypi-dependencies]\nrequests = ">=1"\n\n'
            '[tool.{tool}.workspace]\nchannels = ["conda-forge"]\n'
            'platforms = ["linux-64"]\n'
        ),
    )

    resolution = details["default"]["resolutions"][0]
    assert resolution["conda_dependencies"]["python"]["provenance"] == {
        "source": "workspace",
        "table": expected_table.replace("{tool}", tool),
        "location": {
            "environment": None,
            "feature": None,
            "platform": expected_platform,
        },
    }
    assert resolution["pypi_dependencies"]["requests"]["provenance"] == {
        "source": "workspace",
        "table": f"[tool.{tool}.pypi-dependencies]",
        "location": {"environment": None, "feature": None, "platform": None},
    }


@pytest.mark.parametrize(
    ("tables", "expected"),
    [
        (
            """\
dependencies = ["requests>=2"]
[tool.conda.pypi-dependencies]
requests = { version = ">=1", env-markers = "python_version < '3.12'" }
""",
            {"[tool.conda.pypi-dependencies]", "[project] dependencies"},
        ),
        (
            """\
dependencies = ["pyyaml>=5; python_version < '3.12'"]
[tool.conda.pypi-dependencies]
PyYAML = ">=6"
""",
            {"[tool.conda.pypi-dependencies]", "[project] dependencies"},
        ),
        (
            """\
dependencies = ["ruamel.yaml>=0.17; python_version < '3.12'"]
[tool.conda.pypi-dependencies]
"ruamel.yaml" = ">=0.18"
""",
            {"[tool.conda.pypi-dependencies]", "[project] dependencies"},
        ),
        (
            """\
dependencies = ["requests>=2"]
[tool.conda.pypi-dependencies]
requests = ">=1"
[tool.conda.feature.windows.pypi-dependencies]
requests = { version = ">=5", env-markers = "sys_platform == 'win32'" }
[tool.conda.environments]
default = ["windows"]
""",
            {"[project] dependencies"},
        ),
    ],
    ids=["workspace-marker", "spelling", "dotted-name", "inapplicable-override"],
)
def test_info_json_mixed_pypi_declarations_name_their_tables(
    pyproject_info_details,
    tables: str,
    expected: set[str],
) -> None:
    details = pyproject_info_details(
        "conda",
        f"""\
[project]
name = "pkg"
requires-python = ">=3.10"
{tables}
[tool.conda.workspace]
channels = ["conda-forge"]
platforms = ["linux-64"]
""",
    )

    pypi = details["default"]["resolutions"][0]["pypi_dependencies"]
    assert {entry["provenance"]["table"] for entry in pypi.values()} == expected


def test_info_json_does_not_credit_unused_requires_python(
    pyproject_info_details,
) -> None:
    with pytest.raises(
        WorkspaceParseError, match="declaration for dependency 'python'"
    ):
        pyproject_info_details(
            "conda",
            """\
[project]
name = "pkg"
requires-python = ">=3.10"
[tool.conda.feature.default.dependencies]
python = "3.12.*"
[tool.conda.workspace]
channels = ["conda-forge"]
platforms = ["linux-64"]
""",
        )


def test_info_json_packages_are_opt_in(
    pixi_workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
    rich_console: Console,
    tmp_workspace_env: CreateWorkspaceEnv,
) -> None:
    monkeypatch.chdir(pixi_workspace)
    tmp_workspace_env(pixi_workspace, "default")
    packages = [
        {"name": "numpy", "version": "2.0.0", "build": "py312_0"},
        {"name": "python", "version": "3.12.0", "build": "h123_0"},
    ]
    monkeypatch.setattr(
        "conda_workspaces.cli.workspace.info.list_installed_packages",
        lambda ctx, env_name: packages,
    )

    execute_info(
        make_args(_DEFAULTS, json=True, packages=True),
        console=rich_console,
    )

    data = json.loads(rich_console.file.getvalue())
    details = {detail["name"]: detail for detail in data["environment_details"]}
    assert details["default"]["packages"] == packages
    assert details["test"]["packages"] == []


def test_info_text_packages_reports_uninstalled_environments(
    pixi_workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
    rich_console: Console,
) -> None:
    monkeypatch.chdir(pixi_workspace)

    execute_info(make_args(_DEFAULTS, packages=True), console=rich_console)

    out = rich_console.file.getvalue()
    assert "Packages in default" in out
    assert "Packages in test" in out
    assert out.count("(not installed)") == 2


def test_info_rejects_packages_for_one_environment(
    pixi_workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(pixi_workspace)

    with pytest.raises(
        ArgumentError,
        match="--packages is only available for the workspace overview",
    ):
        execute_info(
            make_args(
                _DEFAULTS,
                environment="default",
                packages=True,
            )
        )


@pytest.mark.parametrize(
    ("json_output", "assertions"),
    [
        pytest.param(
            False,
            lambda out: "Known Platforms" in out and "win-64" in out,
            id="text-row",
        ),
        pytest.param(
            True,
            lambda out: (
                json.loads(out)["platforms"] == ["linux-64", "osx-arm64"]
                and set(json.loads(out)["known_platforms"])
                == {"linux-64", "osx-arm64", "win-64"}
            ),
            id="json-key",
        ),
    ],
)
def test_info_workspace_known_platforms_when_broadened(
    broadened_platform_workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
    rich_console: Console,
    json_output: bool,
    assertions,
) -> None:
    """A feature-declared platform surfaces in both text and JSON workspace info.

    ``conda workspace lock --platform <p> --output <fragment>`` can
    solve for platforms no workspace-level ``platforms`` entry names
    as long as a feature declares them, so the reachable set must be
    visible alongside the workspace set.
    """
    monkeypatch.chdir(broadened_platform_workspace)

    args = make_args(_DEFAULTS, json=json_output)
    execute_info(args, console=rich_console)
    assert assertions(rich_console.file.getvalue())


def test_info_workspace_hides_known_platforms_when_equal(
    pixi_workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
    rich_console: Console,
) -> None:
    """``Known Platforms`` row is omitted when equal to ``Platforms`` (no noise)."""
    monkeypatch.chdir(pixi_workspace)
    args = make_args(_DEFAULTS)
    execute_info(args, console=rich_console)
    out = rich_console.file.getvalue()
    assert "Known Platforms" not in out


def test_info_shows_pypi_dependencies(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    rich_console: Console,
) -> None:
    """PyPI dependencies appear in text output."""
    content = """\
[workspace]
name = "pypi-info"
channels = ["conda-forge"]
platforms = ["linux-64", "osx-arm64", "win-64"]

[dependencies]
python = ">=3.10"

[pypi-dependencies]
requests = ">=2.28"
"""
    (tmp_path / "pixi.toml").write_text(content, encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    args = make_args(_DEFAULTS, environment="default")
    execute_info(args, console=rich_console)
    out = rich_console.file.getvalue()
    assert "PyPI dependencies" in out
    assert "requests" in out


def test_info_json_redacts_pypi_dependency_credentials(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manifest = tmp_path / "conda.toml"
    manifest.write_text(
        """\
[workspace]
name = "private-pypi"
channels = ["conda-forge"]
platforms = ["linux-64", "osx-arm64", "win-64"]

[pypi-dependencies]
vcs = { git = "HTTPS://user:password@example.test/team/repo.git?token=secret#main" }
artifact = { url = "https://p.example/t%252Fsecret/pkg.whl?x=secret#hash" }
""",
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)

    env_console = Console(file=StringIO(), width=200, highlight=False)
    execute_info(
        make_args(_DEFAULTS, environment="default", json=True),
        console=env_console,
    )
    env_data = json.loads(env_console.file.getvalue())
    assert env_data["pypi_dependencies"] == {
        "artifact": "artifact @ https://p.example/pkg.whl",
        "vcs": "vcs @ git+HTTPS://example.test/team/repo.git",
    }

    workspace_console = Console(file=StringIO(), width=200, highlight=False)
    execute_info(
        make_args(_DEFAULTS, json=True),
        console=workspace_console,
    )
    resolution = workspace_console.file.getvalue()
    workspace_data = json.loads(resolution)
    pypi = workspace_data["environment_details"][0]["resolutions"][0][
        "pypi_dependencies"
    ]
    assert pypi["artifact"]["spec"] == {"url": "https://p.example/pkg.whl"}
    assert pypi["vcs"]["spec"] == {"git": "HTTPS://example.test/team/repo.git"}
    assert "password" in manifest.read_text(encoding="utf-8")


@pytest.mark.parametrize("environment", [None, "default"], ids=["workspace", "env"])
def test_info_json_redacts_credentials_in_arbitrary_match_spec_fields(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    environment: str | None,
) -> None:
    manifest = tmp_path / "conda.toml"
    manifest.write_text(
        """\
[workspace]
channels = ["conda-forge"]
platforms = ["linux-64", "osx-arm64", "win-64"]

[dependencies]
python = { build = "https://user:LEAKME@example.test/build" }
""",
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)
    console = Console(file=StringIO(), width=200, highlight=False)

    execute_info(
        make_args(_DEFAULTS, environment=environment, json=True),
        console=console,
    )

    output = console.file.getvalue()
    assert "LEAKME" not in output
    assert "user" not in output


def test_info_json_redacts_relative_channel_token(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manifest = tmp_path / "conda.toml"
    manifest.write_text(
        """\
[workspace]
channels = ["t/SENSITIVE-VALUE/private"]
platforms = ["linux-64", "osx-arm64", "win-64"]
""",
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)

    for environment in (None, "default"):
        console = Console(file=StringIO(), width=200, highlight=False)
        execute_info(
            make_args(_DEFAULTS, environment=environment, json=True),
            console=console,
        )
        output = console.file.getvalue()
        data = json.loads(output)

        assert "SENSITIVE-VALUE" not in output
        assert data["channels"] == ["https://conda.anaconda.org/private"]


@pytest.mark.parametrize(
    ("lockfile_status_value", "expected_text"),
    [
        pytest.param(
            LockfileStatus(status=LockfileStatus.UP_TO_DATE),
            "up-to-date",
            id="up-to-date",
        ),
        pytest.param(
            LockfileStatus(status=LockfileStatus.OUT_OF_DATE, reason="dep missing"),
            "out-of-date",
            id="out-of-date",
        ),
        pytest.param(
            LockfileStatus(status=LockfileStatus.MISSING),
            "missing",
            id="missing",
        ),
    ],
)
def test_info_shows_lockfile_status(
    pixi_workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
    lockfile_status_value: LockfileStatus,
    expected_text: str,
) -> None:
    monkeypatch.chdir(pixi_workspace)
    monkeypatch.setattr(
        "conda_workspaces.cli.workspace.info.lockfile_status",
        lambda ctx, config: lockfile_status_value,
    )
    console = Console(file=StringIO(), width=200, highlight=False)
    args = make_args(_DEFAULTS)
    execute_info(args, console=console)
    out = console.file.getvalue()
    assert expected_text in out
    if lockfile_status_value.status == LockfileStatus.OUT_OF_DATE:
        assert "dep missing" in out


@pytest.mark.parametrize(
    ("lockfile_status_value", "expected_status", "expect_reason"),
    [
        pytest.param(
            LockfileStatus(status=LockfileStatus.UP_TO_DATE),
            "up-to-date",
            False,
            id="up-to-date",
        ),
        pytest.param(
            LockfileStatus(status=LockfileStatus.OUT_OF_DATE, reason="dep missing"),
            "out-of-date",
            True,
            id="out-of-date",
        ),
    ],
)
def test_info_json_includes_lockfile_status(
    pixi_workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
    lockfile_status_value: LockfileStatus,
    expected_status: str,
    expect_reason: bool,
) -> None:
    monkeypatch.chdir(pixi_workspace)
    monkeypatch.setattr(
        "conda_workspaces.cli.workspace.info.lockfile_status",
        lambda ctx, config: lockfile_status_value,
    )
    console = Console(file=StringIO(), width=200, highlight=False)
    args = make_args(_DEFAULTS, json=True)
    execute_info(args, console=console)
    out = console.file.getvalue()
    data = json.loads(out)
    assert data["lockfile_status"] == expected_status
    if expect_reason:
        assert data["lockfile_reason"] == "dep missing"
    else:
        assert "lockfile_reason" not in data
