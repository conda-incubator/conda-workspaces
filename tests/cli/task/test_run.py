"""Tests for ``conda task run``."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from conda.base.context import Context
from conda.utils import quote_for_shell

import conda_workspaces.cli.task.run as run_mod
from conda_workspaces.cli.main import execute_task, generate_task_parser
from conda_workspaces.cli.task.run import execute_run
from conda_workspaces.context import WorkspaceContext
from conda_workspaces.exceptions import (
    CondaWorkspacesError,
    EnvironmentNotFoundError,
    EnvironmentNotInstalledError,
    TaskExecutionError,
    WorkspaceParseError,
)


def _run_args(
    task_file: Path, task_name: str = "greet", **overrides
) -> argparse.Namespace:
    """Build an argparse.Namespace suitable for execute_run."""
    defaults = dict(
        file=task_file,
        task_name=task_name,
        task_args=[],
        skip_deps=False,
        dry_run=False,
        quiet=False,
        verbosity=0,
        clean_env=False,
        cwd=None,
        environment=None,
        templated=False,
        json=False,
    )
    defaults.update(overrides)
    return argparse.Namespace(**defaults)


class FakeShell:
    """Test double for SubprocessShell that records calls."""

    def __init__(self, return_code: int = 0):
        self.calls: list[tuple] = []
        self.return_code = return_code

    def run(self, cmd, env, cwd, conda_prefix=None, clean_env=False):
        self.calls.append((cmd, env, cwd, conda_prefix, clean_env))
        return self.return_code


@pytest.fixture
def fake_shell(monkeypatch):
    """Patch SubprocessShell and return the FakeShell instance."""
    shell = FakeShell()
    monkeypatch.setattr(run_mod, "SubprocessShell", lambda: shell)
    return shell


@pytest.fixture
def workspace_task_file(tmp_path):
    """A conda.toml with both a workspace definition and a simple task."""
    task_file = tmp_path / "conda.toml"
    task_file.write_text(
        '[workspace]\nname = "test"\nchannels = ["conda-forge"]\n'
        'platforms = ["linux-64", "osx-arm64"]\n\n'
        '[tasks]\ngreet = "echo hello"\n'
    )
    return task_file


@pytest.fixture
def env_prefix_stub(monkeypatch):
    """Patch _env_prefix_or_none to return deterministic prefixes.

    Returns a dict mapping env names to prefix paths; add entries
    before calling execute_run.
    """
    prefixes: dict[str, Path] = {}

    def _stub(args, env_name=None, *, required=False):
        if env_name is None:
            env_name = getattr(args, "environment", None)
        if env_name is not None and env_name in prefixes:
            return prefixes[env_name]
        if env_name is not None and required:
            raise EnvironmentNotInstalledError(env_name)
        return None

    monkeypatch.setattr(run_mod, "_env_prefix_or_none", _stub)
    return prefixes


@pytest.fixture
def linux_host(monkeypatch):
    """Run as if on linux-64, whatever machine runs the tests."""
    monkeypatch.setattr(Context, "subdir", "linux-64")


@pytest.fixture
def dry_run_tree(tmp_path):
    """Return a function that dry-runs a task and gives its node in the tree."""

    def run(manifest, task_name, **overrides):
        task_file = tmp_path / "conda.toml"
        task_file.write_text(manifest)
        printed = []
        console = SimpleNamespace(print=printed.append)
        args = _run_args(task_file, task_name=task_name, dry_run=True, **overrides)
        assert execute_run(args, console=console) == 0
        return printed[0].children[0]

    return run


def test_execute_run_dry_run_single(tmp_path, capsys):
    """Dry-run of a single task shows 'Would run' with command."""
    task_file = tmp_path / "conda.toml"
    task_file.write_text('[tasks]\ngreet = "echo hello"\n')

    result = execute_run(_run_args(task_file, dry_run=True))
    assert result == 0
    output = capsys.readouterr().out
    assert "Would run" in output
    assert "greet" in output
    assert "echo hello" in output


def test_execute_run_dry_run_with_deps(tmp_path, capsys):
    """Dry-run with deps shows a tree with 'Would run' labels."""
    task_file = tmp_path / "conda.toml"
    task_file.write_text(
        '[tasks]\nsetup = "echo setup"\n\n'
        '[tasks.build]\ncmd = "echo build"\ndepends-on = ["setup"]\n'
    )
    result = execute_run(_run_args(task_file, task_name="build", dry_run=True))
    assert result == 0
    output = capsys.readouterr().out
    assert "Would run" in output
    assert "build" in output
    assert "setup" in output


@pytest.mark.parametrize("shape", ["shared-descendants", "deep-chain"])
def test_dry_run_tree_bounds_dependency_expansion(dry_run_tree, shape):
    count, width = (16, 2) if shape == "shared-descendants" else (1200, 1)
    manifest = "".join(
        f"[tasks.t{index}]\ncmd = 'echo safe'\n"
        f"depends-on = {[f't{i}' for i in range(max(0, index - width), index)]}\n"
        for index in range(count)
    )

    nodes = [dry_run_tree(manifest, f"t{count - 1}")]
    expanded = []
    for node in nodes:
        nodes.extend(node.children)
        if node.children:
            expanded.append(node.label)
    assert len(nodes) <= 2 * count
    assert len(expanded) == count - 1
    assert len(set(expanded)) == len(expanded)
    if shape == "shared-descendants":
        assert any("already shown" in node.label for node in nodes)


def test_dry_run_tree_keeps_dependency_order(dry_run_tree):
    manifest = "[tasks]\nfirst = 'a'\nsecond = 'b'\nall = ['first', 'second']\n"

    first, second = dry_run_tree(manifest, "all").children

    assert "first" in first.label
    assert "second" in second.label


def test_dry_run_tree_shows_shared_command_detail_once(dry_run_tree):
    command = "echo " + "large-command-" * 4096
    root = dry_run_tree(
        f"[tasks]\nleaf = '{command}'\nroot = {['leaf'] * 32}\n", "root"
    )

    assert len(root.children) == 32
    assert all("leaf" in child.label for child in root.children)
    assert sum(command in child.label for child in root.children) == 1


@pytest.mark.parametrize(
    ("skip_deps", "expected"), [(False, 1), (True, 0)], ids=["with-deps", "skip-deps"]
)
def test_dry_run_tree_shows_only_tasks_that_run(dry_run_tree, skip_deps, expected):
    manifest = "[tasks]\nlint = 'ruff check'\ncheck = ['lint']\n"
    root = dry_run_tree(manifest, "check", skip_deps=skip_deps)
    assert len(root.children) == expected


def test_execute_run_dry_run_alias(tmp_path, capsys):
    """Alias tasks appear as root of the dry-run tree."""
    task_file = tmp_path / "conda.toml"
    task_file.write_text(
        '[tasks]\nlint = "ruff check ."\ntest = "pytest"\n\n'
        '[tasks.check]\ndepends-on = ["lint", "test"]\n'
    )

    result = execute_run(_run_args(task_file, task_name="check", dry_run=True))
    assert result == 0
    output = capsys.readouterr().out
    assert "Would run" in output
    assert "check" in output
    assert "lint" in output
    assert "test" in output


def test_execute_run_alias_done(tmp_path, capsys, fake_shell):
    """Alias tasks show Finished after dependencies finish executing."""
    task_file = tmp_path / "conda.toml"
    task_file.write_text(
        '[tasks]\nlint = "ruff check ."\ntest = "pytest"\n\n'
        '[tasks.check]\ndepends-on = ["lint", "test"]\n'
    )

    result = execute_run(_run_args(task_file, task_name="check"))

    assert result == 0
    output = capsys.readouterr().out
    assert "Running" in output
    assert "Finished" in output
    assert "check" in output


def test_execute_run_alias_quiet(tmp_path, capsys, fake_shell):
    """Quiet mode suppresses all output for alias tasks."""
    task_file = tmp_path / "conda.toml"
    task_file.write_text(
        '[tasks]\nlint = "ruff check ."\n\n[tasks.check]\ndepends-on = ["lint"]\n'
    )

    result = execute_run(_run_args(task_file, task_name="check", quiet=True))

    assert result == 0
    assert capsys.readouterr().out == ""


@pytest.mark.parametrize(
    ("target", "environment", "expected"),
    [
        ("unix", None, "override"),
        ("linux-*", None, "override"),
        ("win", None, "base"),
        ("gpu", None, "base"),
        ("gpu", "cuda", "override"),
        ("g*", "cuda", "override"),
    ],
)
def test_execute_run_applies_targets_for_environment_platform(
    workspace_task_file,
    fake_shell,
    env_prefix_stub,
    linux_host,
    tmp_path,
    target,
    environment,
    expected,
):
    """Targets are matched with the platform that the environment uses here."""
    env_prefix_stub["cuda"] = tmp_path
    workspace_task_file.write_text(
        '[workspace]\nname = "test"\nchannels = ["conda-forge"]\n'
        'platforms = ["linux-64", { name = "gpu", platform = "linux-64" }]\n\n'
        '[feature.cuda]\nplatforms = ["gpu"]\n\n[environments]\ncuda = ["cuda"]\n\n'
        f'[tasks]\ngreet = "base"\n\n[target."{target}".tasks]\ngreet = "override"\n'
    )

    assert execute_run(_run_args(workspace_task_file, environment=environment)) == 0
    assert [call[0] for call in fake_shell.calls] == [expected]


@pytest.mark.parametrize("task_name", ["setup", "build"], ids=["named", "dependency"])
def test_execute_run_rejects_task_for_other_platforms(
    tmp_path, fake_shell, linux_host, task_name
):
    task_file = tmp_path / "conda.toml"
    task_file.write_text(
        '[tasks]\nbuild = { cmd = "make", depends-on = ["setup"] }\n\n'
        '[target.osx.tasks]\nsetup = "brew bundle"\n\n'
        '[target.win-64.tasks]\nsetup = "nmake setup"\n'
    )

    with pytest.raises(
        CondaWorkspacesError, match="'setup' is not available on linux-64"
    ) as exc_info:
        execute_run(_run_args(task_file, task_name=task_name))

    assert exc_info.value.hints == ["It is only defined for: osx, win-64"]
    assert fake_shell.calls == []


def test_execute_run_target_alias_default_env(
    workspace_task_file,
    fake_shell,
    env_prefix_stub,
    tmp_path,
):
    """A target alias provides the fallback environment for its commands."""
    workspace_task_file.write_text(
        '[workspace]\nname = "test"\nchannels = ["conda-forge"]\n'
        'platforms = ["linux-64"]\n\n'
        '[tasks]\nsetup = "echo setup"\nlint = "echo lint"\n\n'
        '[tasks.check]\ndepends-on = ["setup", "lint"]\n'
        'default-environment = "myenv"\n'
    )
    selected_prefix = tmp_path / ".conda" / "envs" / "myenv"
    env_prefix_stub["myenv"] = selected_prefix

    assert execute_run(_run_args(workspace_task_file, task_name="check")) == 0
    assert [(call[0], call[3]) for call in fake_shell.calls] == [
        ("echo setup", selected_prefix),
        ("echo lint", selected_prefix),
    ]


@pytest.mark.parametrize(
    ("task_body", "expected"),
    [
        ('[tasks]\nbuild = "cmake --build ."\n', "cmake --build ."),
        ('[tasks.build]\ncmd = ["cmake", "--build", "."]\n', "cmake --build ."),
    ],
    ids=["shell-string", "argv-list"],
)
def test_execute_run_dry_run_command_display(tmp_path, capsys, task_body, expected):
    """Dry-run shows shell strings and list-form argv commands readably."""
    task_file = tmp_path / "conda.toml"
    task_file.write_text(task_body)

    result = execute_run(_run_args(task_file, task_name="build", dry_run=True))
    assert result == 0
    output = capsys.readouterr().out
    assert expected in output


@pytest.mark.parametrize(
    ("task_body", "task_name", "task_args", "expected_cmd"),
    [
        (
            (
                '[tasks.test]\ncmd = ["python", "-m", "pytest", "{{ target }}"]\n'
                'args = [{ arg = "target" }]\n'
            ),
            "test",
            ["tests/unit; echo ARG_PWN"],
            ["python", "-m", "pytest", "tests/unit; echo ARG_PWN"],
        ),
        (
            '[tasks.build]\ncmd = ["python", "-c", "print(1); echo ARRAY_PWN"]\n',
            "build",
            [],
            ["python", "-c", "print(1); echo ARRAY_PWN"],
        ),
    ],
    ids=["argv-template-arg", "argv-list-preserved"],
)
def test_execute_run_command_arguments(
    tmp_path,
    fake_shell,
    task_body,
    task_name,
    task_args,
    expected_cmd,
):
    """Task run preserves argument values in argv-list commands."""
    task_file = tmp_path / "conda.toml"
    task_file.write_text(task_body)

    result = execute_run(_run_args(task_file, task_name=task_name, task_args=task_args))

    assert result == 0
    assert fake_shell.calls[0][0] == expected_cmd


@pytest.mark.parametrize(
    "command_form",
    ["argv-template-arg", "argv-list"],
    ids=["argv-template-arg", "argv-list"],
)
@pytest.mark.parametrize(
    "payload",
    [
        "$(printf injected)",
        "`printf injected`",
        "single' and double\" quotes",
        "safe & python -c \"from pathlib import Path; Path('pwned.txt').touch()\"",
        "two words",
        "",
        "ordinary",
    ],
    ids=[
        "substitution",
        "backticks",
        "quotes",
        "operator",
        "spaces",
        "empty",
        "ordinary",
    ],
)
def test_execute_run_treats_task_values_as_data(tmp_path, command_form, payload):
    """Task values with shell metacharacters are passed as data."""
    recorder = (
        "from pathlib import Path; import sys; Path('seen.txt').write_text(sys.argv[1])"
    )
    task_file = tmp_path / "conda.toml"
    if command_form == "argv-template-arg":
        command = ["python", "-c", recorder, "{{ value }}"]
        task_file.write_text(
            "[tasks.probe]\n"
            f"cmd = {json.dumps(command)}\n"
            'args = [{ arg = "value" }]\n'
        )
        task_args = [payload]
    else:
        task_file.write_text(
            f"[tasks.probe]\ncmd = {json.dumps(['python', '-c', recorder, payload])}\n"
        )
        task_args = []

    result = execute_run(
        _run_args(task_file, task_name="probe", task_args=task_args, cwd=tmp_path)
    )

    assert result == 0
    assert (tmp_path / "seen.txt").read_text() == payload
    assert not (tmp_path / "pwned.txt").exists()


@pytest.mark.parametrize("dry_run", [False, True], ids=["execute", "dry-run"])
@pytest.mark.parametrize(
    "argument_source", ["cli", "default", "dependency-positional", "dependency-named"]
)
@pytest.mark.parametrize(
    "command",
    ['echo "{{ value }}"', "echo '{{ value }}'", "echo {{ value | upper }}"],
    ids=["double-quoted", "single-quoted", "filtered"],
)
def test_execute_run_rejects_shell_argument_interpolation(
    tmp_path, fake_shell, command, argument_source, dry_run
):
    payload = "$(printf injected)"
    task_file = tmp_path / "conda.toml"
    task_body = f"[tasks.probe]\ncmd = {json.dumps(command)}\n"
    task_name = "probe"
    task_args = []
    if argument_source == "default":
        task_body += f'args = [{{ arg = "value", default = {json.dumps(payload)} }}]\n'
    else:
        task_body += 'args = [{ arg = "value" }]\n'
        if argument_source == "cli":
            task_args = [payload]
        else:
            forwarded = json.dumps(payload)
            if argument_source == "dependency-named":
                forwarded = "{ value = " + forwarded + " }"
            task_body += (
                "[tasks.parent]\n"
                'depends-on = [{ task = "probe", args = [' + forwarded + "] }]\n"
            )
            task_name = "parent"
    task_file.write_text(task_body)

    with pytest.raises(CondaWorkspacesError, match="array of strings"):
        execute_run(
            _run_args(
                task_file, task_name=task_name, task_args=task_args, dry_run=dry_run
            )
        )
    assert not fake_shell.calls


@pytest.mark.parametrize("dry_run", [False, True], ids=["execute", "dry-run"])
def test_execute_run_shell_task_keeps_arguments_in_environment(
    tmp_path, fake_shell, dry_run
):
    task_file = tmp_path / "conda.toml"
    task_file.write_text(
        '[tasks.probe]\ncmd = "python read_value.py"\n'
        'args = [{ arg = "value" }]\nenv = { VALUE = "{{ value }}" }\n'
    )
    payload = "$(printf injected)"

    assert (
        execute_run(
            _run_args(
                task_file, task_name="probe", task_args=[payload], dry_run=dry_run
            )
        )
        == 0
    )
    if dry_run:
        assert not fake_shell.calls
    else:
        assert fake_shell.calls[0][:2] == ("python read_value.py", {"VALUE": payload})


@pytest.mark.parametrize("dry_run", [False, True], ids=["execute", "dry-run"])
@pytest.mark.parametrize(
    ("middle", "outer", "expected"),
    [
        ("", '"greet"', "world"),
        ('{ task = "greet", args = ["there"] }', '"middle"', "there"),
        (
            '{ task = "greet", args = ["{{ who }}"] }',
            '{ task = "middle", args = ["you"] }',
            "you",
        ),
        ('{ task = "greet", args = ["there"] }', '"greet", "middle"', "there"),
        ('"greet"', '{ task = "greet", args = ["there"] }, "middle"', "there"),
    ],
    ids=["default", "transitive", "forwarded", "only-middle", "only-target"],
)
def test_execute_run_resolves_dependency_arguments(
    tmp_path, fake_shell, rich_console, middle, outer, expected, dry_run
):
    """A dependency gets the arguments any dependent passes, else its defaults."""
    task_file = tmp_path / "conda.toml"
    task_file.write_text(
        '[tasks.greet]\ncmd = ["echo", "hello", "{{ name }}"]\n'
        'args = [{ arg = "name", default = "world" }]\n\n'
        f"[tasks.middle]\ndepends-on = [{middle}]\n"
        'args = [{ arg = "who", default = "nobody" }]\n\n'
        f"[tasks.outer]\ndepends-on = [{outer}]\n"
    )

    result = execute_run(
        _run_args(task_file, task_name="outer", dry_run=dry_run), console=rich_console
    )

    assert result == 0
    if dry_run:
        assert f"echo hello {expected}" in rich_console.file.getvalue()
    else:
        assert [call[0] for call in fake_shell.calls] == [["echo", "hello", expected]]


@pytest.mark.parametrize("dry_run", [False, True], ids=["execute", "dry-run"])
@pytest.mark.parametrize(
    ("argument", "dependencies", "message"),
    [
        ('"name"', '"greet"', "Missing required argument 'name' for task 'greet'"),
        (
            '{ arg = "name", choices = ["you"] }',
            '{ task = "greet", args = ["there"] }',
            "Invalid value 'there' for argument 'name' in task 'greet'",
        ),
        (
            '"name"',
            '{ task = "greet", args = ["there"] }, { task = "greet", args = ["you"] }',
            "Task 'greet' is selected with conflicting arguments",
        ),
    ],
    ids=["missing", "invalid-choice", "conflicting"],
)
def test_execute_run_rejects_dependency_arguments(
    tmp_path, fake_shell, argument, dependencies, message, dry_run
):
    """Bad dependency arguments are reported before any task runs."""
    task_file = tmp_path / "conda.toml"
    task_file.write_text(
        '[tasks]\nfirst = "echo first"\n\n'
        '[tasks.greet]\ncmd = ["echo", "hello", "{{ name }}"]\n'
        f"args = [{argument}]\n\n"
        f'[tasks.outer]\ndepends-on = ["first", {dependencies}]\n'
    )

    with pytest.raises(CondaWorkspacesError, match=message):
        execute_run(_run_args(task_file, task_name="outer", dry_run=dry_run))

    assert fake_shell.calls == []


def test_execute_run_skip_deps_ignores_dependency_arguments(tmp_path, fake_shell):
    """Arguments passed to a skipped dependency are not checked."""
    task_file = tmp_path / "conda.toml"
    task_file.write_text(
        '[tasks.setup]\ncmd = ["echo", "{{ a }}", "{{ b }}"]\nargs = ["a", "b"]\n\n'
        '[tasks.greet]\ncmd = "echo hello"\n'
        'depends-on = [{ task = "setup", args = ["only a"] }]\n'
    )

    assert execute_run(_run_args(task_file, skip_deps=True)) == 0
    assert [call[0] for call in fake_shell.calls] == ["echo hello"]


def test_execute_run_single_zero_chrome(tmp_path, capsys, fake_shell):
    """Single task execution produces no status output (zero chrome)."""
    task_file = tmp_path / "conda.toml"
    task_file.write_text('[tasks]\ngreet = "echo hello"\n')

    result = execute_run(_run_args(task_file))

    assert result == 0
    assert capsys.readouterr().out == ""
    assert len(fake_shell.calls) == 1


@pytest.mark.parametrize("dry_run", [False, True], ids=["run", "dry-run"])
def test_execute_run_quiet(tmp_path, capsys, fake_shell, dry_run):
    """Quiet mode suppresses output."""
    task_file = tmp_path / "conda.toml"
    task_file.write_text('[tasks]\ngreet = "echo hello"\n')

    result = execute_run(_run_args(task_file, quiet=True, dry_run=dry_run))

    assert result == 0
    assert capsys.readouterr().out == ""


def test_execute_run_failure(tmp_path, fake_shell):
    """Non-zero exit raises TaskExecutionError."""
    task_file = tmp_path / "conda.toml"
    task_file.write_text('[tasks]\nfail = "exit 1"\n')

    fake_shell.return_code = 1
    with pytest.raises(TaskExecutionError, match="fail"):
        execute_run(_run_args(task_file, task_name="fail"))


@pytest.mark.parametrize("command", ["fail", "ad-hoc"])
@pytest.mark.parametrize(
    ("task_code", "expected"),
    [(3, 3), (-15, 143), (-2, 130)],
    ids=["failure", "terminated", "interrupted"],
)
def test_execute_task_returns_exit_code_of_task(
    tmp_path, capsys, fake_shell, command, task_code, expected
):
    task_file = tmp_path / "conda.toml"
    task_file.write_text('[tasks]\nfail = "exit 3"\n')
    fake_shell.return_code = task_code
    args = generate_task_parser().parse_args(["--file", str(task_file), "run", command])

    assert execute_task(args) == expected
    assert f"failed with exit code {expected}." in capsys.readouterr().err


@pytest.mark.parametrize(
    ("failing", "expected"),
    [("setup", ["echo setup"]), ("build", ["echo setup", "echo other", "make"])],
    ids=["dependency", "task"],
)
def test_execute_run_failure_with_deps(tmp_path, capsys, fake_shell, failing, expected):
    """Tasks after the failed one don't run."""
    task_file = tmp_path / "conda.toml"
    task_file.write_text(
        '[tasks]\nsetup = "echo setup"\nother = "echo other"\n\n'
        '[tasks.build]\ncmd = "make"\ndepends-on = ["setup", "other"]\n'
    )

    def selective_fail(cmd, env, cwd, conda_prefix=None, clean_env=False):
        fake_shell.calls.append((cmd, env, cwd, conda_prefix, clean_env))
        return 37 if cmd == expected[-1] else 0

    fake_shell.run = selective_fail
    with pytest.raises(TaskExecutionError, match=failing) as exc_info:
        execute_run(_run_args(task_file, task_name="build"))

    assert exc_info.value.return_code == 37
    assert [call[0] for call in fake_shell.calls] == expected
    assert f"Failed {failing} task" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("task", "error"),
    [
        ('cmd = ["./missing-program"]', "missing-program"),
        ('cmd = "true"\ncwd = "missing-directory"', "missing-directory"),
    ],
    ids=["program", "directory"],
)
@pytest.mark.parametrize("windows", [False, True], ids=["native", "windows"])
def test_execute_run_names_what_it_cannot_start(
    tmp_path, monkeypatch, task, error, windows
):
    task_file = tmp_path / "conda.toml"
    task_file.write_text(f"[tasks.check]\n{task}\n")

    def fail_without_file_name(*args, **kwargs):
        raise FileNotFoundError(2, "The system cannot find the file specified")

    if windows:
        monkeypatch.setattr(run_mod.SubprocessShell, "run", fail_without_file_name)

    with pytest.raises(CondaWorkspacesError, match=f"'check': .*{error}"):
        execute_run(_run_args(task_file, task_name="check"))


def test_execute_run_dep_chain_markers(tmp_path, capsys, fake_shell):
    """Dep chain shows Running and Finished for each task."""
    task_file = tmp_path / "conda.toml"
    task_file.write_text(
        '[tasks]\nsetup = "echo setup"\n\n'
        '[tasks.build]\ncmd = "echo build"\ndepends-on = ["setup"]\n'
    )

    result = execute_run(_run_args(task_file, task_name="build"))

    assert result == 0
    output = capsys.readouterr().out
    assert "Running" in output
    assert "Finished" in output
    assert "setup" in output
    assert "build" in output


def test_execute_run_dep_chain_verbose(tmp_path, capsys, fake_shell):
    """Verbose mode adds command text to Running status."""
    task_file = tmp_path / "conda.toml"
    task_file.write_text(
        '[tasks]\nsetup = "echo setup"\n\n'
        '[tasks.build]\ncmd = "echo build"\ndepends-on = ["setup"]\n'
    )

    result = execute_run(_run_args(task_file, task_name="build", verbosity=1))

    assert result == 0
    output = capsys.readouterr().out
    assert "echo setup" in output
    assert "echo build" in output


def test_execute_run_verbose_with_io(tmp_path, capsys, fake_shell, monkeypatch):
    """Verbose mode prints inputs/outputs for tasks in a dep chain."""
    task_file = tmp_path / "conda.toml"
    task_file.write_text(
        '[tasks]\nsetup = "echo ready"\n\n'
        '[tasks.build]\ncmd = "make"\ninputs = ["src/*.py"]\n'
        'outputs = ["dist/"]\ndepends-on = ["setup"]\n'
    )

    monkeypatch.setattr(run_mod, "is_cached", lambda *a, **kw: False)
    result = execute_run(_run_args(task_file, task_name="build", verbosity=1))

    assert result == 0
    output = capsys.readouterr().out
    assert "inputs:" in output
    assert "outputs:" in output


def test_execute_run_cached_in_dep_chain(tmp_path, capsys, fake_shell, monkeypatch):
    """Cached tasks in a dep chain show Skipped status."""
    task_file = tmp_path / "conda.toml"
    task_file.write_text(
        '[tasks.lint]\ncmd = "ruff"\ninputs = ["src/*.py"]\noutputs = [".lint"]\n\n'
        '[tasks.build]\ncmd = "make"\ndepends-on = ["lint"]\n'
    )

    monkeypatch.setattr(run_mod, "is_cached", lambda *a, **kw: True)
    result = execute_run(_run_args(task_file, task_name="build"))

    assert result == 0
    output = capsys.readouterr().out
    assert "Skipped" in output
    assert "cached" in output


def test_execute_run_cached_single_shows_marker(
    tmp_path, capsys, fake_shell, monkeypatch
):
    """Cached single task (no deps) shows Skipped status."""
    task_file = tmp_path / "conda.toml"
    task_file.write_text(
        '[tasks.build]\ncmd = "make"\ninputs = ["src/*.py"]\noutputs = ["dist/"]\n'
    )

    monkeypatch.setattr(run_mod, "is_cached", lambda *a, **kw: True)
    result = execute_run(_run_args(task_file, task_name="build"))

    assert result == 0
    output = capsys.readouterr().out
    assert "Skipped" in output
    assert "cached" in output


@pytest.mark.parametrize(
    ("task_cwd", "cli_cwd", "expected"),
    [
        (None, None, "project"),
        ("sub", None, "project/sub"),
        ("{tmp}/absolute", None, "absolute"),
        ("sub", "{tmp}/override", "override"),
    ],
    ids=["task-file-directory", "relative-to-task-file", "absolute", "cli-override"],
)
def test_execute_run_working_directory(
    tmp_path, monkeypatch, fake_shell, task_cwd, cli_cwd, expected
):
    """A task's relative cwd resolves against its task file, not the caller."""
    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.chdir(tmp_path)
    tmp = tmp_path.as_posix()
    cwd_entry = f", cwd = '{task_cwd.format(tmp=tmp)}'" if task_cwd else ""
    task_file = project / "conda.toml"
    task_file.write_text(f'[tasks]\ngreet = {{ cmd = "echo hello"{cwd_entry} }}\n')
    cli_cwd = Path(cli_cwd.format(tmp=tmp)) if cli_cwd else None

    result = execute_run(_run_args(task_file, cwd=cli_cwd))

    assert result == 0
    assert len(fake_shell.calls) == 1
    assert Path(fake_shell.calls[0][2]) == tmp_path / expected


@pytest.mark.parametrize(
    "environment_source",
    ["selected", "current"],
    ids=["selected", "current"],
)
def test_execute_run_saves_cache_for_effective_environment(
    workspace_task_file,
    fake_shell,
    env_prefix_stub,
    tmp_path,
    monkeypatch,
    environment_source,
):
    """Successful run caches against the environment that executes it."""
    effective_prefix = tmp_path / ".conda" / "envs" / environment_source
    if environment_source == "selected":
        workspace_task_file.write_text(
            '[workspace]\nname = "test"\nchannels = ["conda-forge"]\n'
            'platforms = ["linux-64"]\n\n[environments]\nmyenv = []\n\n'
            '[tasks.build]\ncmd = "make"\ndefault-environment = "myenv"\n'
            'inputs = ["src/*.py"]\noutputs = ["dist/"]\n'
        )
        env_prefix_stub["myenv"] = effective_prefix
        shell_prefix = effective_prefix
    else:
        workspace_task_file.write_text(
            '[tasks.build]\ncmd = "make"\ninputs = ["src/*.py"]\noutputs = ["dist/"]\n'
        )
        monkeypatch.setattr(
            Context,
            "target_prefix",
            property(lambda self: str(effective_prefix)),
        )
        shell_prefix = None

    cache_calls: list[tuple[str, dict]] = []

    def is_cached(*args, **kwargs):
        cache_calls.append(("load", kwargs))
        return False

    def save_cache(*args, **kwargs):
        cache_calls.append(("save", kwargs))

    monkeypatch.setattr(run_mod, "is_cached", is_cached)
    monkeypatch.setattr(run_mod, "save_cache", save_cache)
    result = execute_run(_run_args(workspace_task_file, task_name="build", quiet=True))

    assert result == 0
    assert cache_calls == [
        ("load", {"conda_prefix": effective_prefix}),
        ("save", {"conda_prefix": effective_prefix}),
    ]
    assert fake_shell.calls[0][3] == shell_prefix


@pytest.mark.parametrize("installed", [True, False], ids=["installed", "uninstalled"])
def test_execute_run_defaults_to_installed_workspace_env(
    workspace_task_file, fake_shell, env_prefix_stub, tmp_path, installed
):
    """The default workspace environment is used only when installed."""
    default_prefix = tmp_path / ".conda" / "envs" / "default"
    if installed:
        env_prefix_stub["default"] = default_prefix

    result = execute_run(_run_args(workspace_task_file, environment=None))
    assert result == 0
    assert fake_shell.calls[0][3] == (default_prefix if installed else None)


def test_execute_run_explicit_env_overrides_default(
    workspace_task_file, fake_shell, env_prefix_stub, tmp_path
):
    """The -e flag overrides the workspace default env."""
    env_prefix_stub["default"] = tmp_path / ".conda" / "envs" / "default"
    test_prefix = tmp_path / ".conda" / "envs" / "myenv"
    env_prefix_stub["myenv"] = test_prefix

    result = execute_run(_run_args(workspace_task_file, environment="myenv"))
    assert result == 0
    assert fake_shell.calls[0][3] == test_prefix


@pytest.mark.parametrize("dry_run", [False, True], ids=["execute", "dry-run"])
@pytest.mark.parametrize(
    "selector",
    ["cli", "task-default", "dependency", "adhoc"],
    ids=["cli", "task-default", "dependency", "adhoc"],
)
def test_execute_run_templates_use_selected_environment(
    workspace_task_file,
    fake_shell,
    env_prefix_stub,
    tmp_path,
    rich_console,
    selector,
    dry_run,
):
    template = (
        "echo {{ conda.prefix }} {{ conda.environment_name }} "
        "{{ conda.environment.name }}"
    )
    workspace = (
        '[workspace]\nname = "test"\nchannels = ["conda-forge"]\n'
        'platforms = ["linux-64"]\n\n[environments]\nmyenv = []\n\n'
    )
    if selector == "cli":
        task_body = f'[tasks]\ngreet = "{template}"\n'
        overrides = {"environment": "myenv"}
    elif selector == "task-default":
        task_body = (
            f'[tasks.greet]\ncmd = "{template}"\ndefault-environment = "myenv"\n'
        )
        overrides = {}
    elif selector == "dependency":
        task_body = (
            "[tasks.setup]\n"
            'cmd = ["echo", "{{ prefix }}", "{{ name }}", "{{ nested }}"]\n'
            'args = [{ arg = "prefix" }, { arg = "name" }, '
            '{ arg = "nested" }]\n\n'
            '[tasks.greet]\ncmd = "echo hello"\n'
            'depends-on = [{ task = "setup", environment = "myenv", '
            'args = [{ prefix = "{{ conda.prefix }}", '
            'name = "{{ conda.environment_name }}", '
            'nested = "{{ conda.environment.name }}" }] }]\n'
        )
        overrides = {}
    else:
        task_body = '[tasks]\ngreet = "echo hello"\n'
        overrides = {
            "environment": "myenv",
            "task_name": template,
            "templated": True,
        }
    workspace_task_file.write_text(f"{workspace}{task_body}")
    selected_prefix = tmp_path / ".conda" / "envs" / "myenv"
    env_prefix_stub["myenv"] = selected_prefix
    expected_argv = ["echo", str(selected_prefix), "myenv", "myenv"]
    expected_command = quote_for_shell(*expected_argv)

    result = execute_run(
        _run_args(workspace_task_file, dry_run=dry_run, **overrides),
        console=rich_console,
    )

    assert result == 0
    if dry_run:
        assert expected_command in rich_console.file.getvalue()
        assert fake_shell.calls == []
    else:
        expected = expected_argv if selector == "dependency" else expected_command
        assert (expected, selected_prefix) in [
            (call[0], call[3]) for call in fake_shell.calls
        ]


@pytest.mark.parametrize(
    ("workspace", "env_name", "error", "message"),
    [
        (True, "missing", EnvironmentNotFoundError, "Environment 'missing'"),
        (True, "myenv", EnvironmentNotInstalledError, "Environment 'myenv'"),
        (False, "myenv", WorkspaceParseError, r"No \[workspace\] table found"),
    ],
    ids=["undefined", "uninstalled", "tasks-only"],
)
@pytest.mark.parametrize(
    "selector",
    [
        "cli-task",
        "cli-adhoc",
        "task-default",
        "dependency",
        "transitive-dependency",
        "transitive-task-default",
    ],
    ids=[
        "cli-task",
        "cli-adhoc",
        "task-default",
        "dependency",
        "transitive-dependency",
        "transitive-task-default",
    ],
)
def test_execute_run_rejects_unavailable_selected_env(
    tmp_path,
    fake_shell,
    monkeypatch,
    selector,
    workspace,
    env_name,
    error,
    message,
):
    """Explicit environment selectors never fall back to the current shell."""
    if selector == "transitive-task-default":
        task_body = (
            f'[tasks.setup]\ncmd = "echo setup"\ndefault-environment = "{env_name}"\n\n'
            '[tasks.build]\ncmd = "echo build"\ndepends-on = ["setup"]\n\n'
            '[tasks.greet]\ncmd = "echo hello"\ndepends-on = ["build"]\n'
        )
        overrides = {}
    elif selector == "transitive-dependency":
        task_body = (
            '[tasks]\nsetup = "echo setup"\n\n'
            '[tasks.build]\ncmd = "echo build"\n'
            f'depends-on = [{{ task = "setup", environment = "{env_name}" }}]\n\n'
            '[tasks.greet]\ncmd = "echo hello"\ndepends-on = ["build"]\n'
        )
        overrides = {}
    elif selector == "dependency":
        task_body = (
            '[tasks]\nsetup = "echo setup"\n\n'
            '[tasks.greet]\ncmd = "echo hello"\n'
            f'depends-on = [{{ task = "setup", environment = "{env_name}" }}]\n'
        )
        overrides = {}
    elif selector == "task-default":
        task_body = (
            f'[tasks.greet]\ncmd = "echo hello"\ndefault-environment = "{env_name}"\n'
        )
        overrides = {}
    elif selector == "cli-task":
        task_body = '[tasks]\ngreet = "echo hello"\n'
        overrides = {"environment": env_name}
    else:
        task_body = '[tasks]\ngreet = "echo hello"\n'
        overrides = {"environment": env_name, "task_name": "echo goodbye"}

    task_file = tmp_path / "conda.toml"
    workspace_body = (
        '[workspace]\nname = "test"\nchannels = ["conda-forge"]\n'
        'platforms = ["linux-64"]\n\n[environments]\nmyenv = []\n\n'
        if workspace
        else ""
    )
    task_file.write_text(f"{workspace_body}{task_body}")
    monkeypatch.setattr(WorkspaceContext, "env_exists", lambda self, name: False)

    with pytest.raises(error, match=message):
        execute_run(_run_args(task_file, **overrides))

    assert fake_shell.calls == []


@pytest.mark.parametrize(
    "environment_declaration",
    [
        'depends-on = [{ task = "setup", environment = "myenv" }]',
        'depends-on = ["setup"]',
    ],
    ids=["dependency-edge", "task-default"],
)
def test_execute_run_uses_transitive_dependency_selected_env(
    workspace_task_file,
    fake_shell,
    env_prefix_stub,
    tmp_path,
    environment_declaration,
):
    """A transitive dependency uses its explicitly selected environment."""
    task_default = (
        '\ndefault-environment = "myenv"'
        if environment_declaration == 'depends-on = ["setup"]'
        else ""
    )
    workspace_task_file.write_text(
        '[workspace]\nname = "test"\nchannels = ["conda-forge"]\n'
        'platforms = ["linux-64"]\n\n'
        f'[tasks.setup]\ncmd = "echo setup"{task_default}\n\n'
        '[tasks.build]\ncmd = "echo build"\n'
        f"{environment_declaration}\n\n"
        '[tasks.greet]\ncmd = "echo hello"\ndepends-on = ["build"]\n'
    )
    selected_prefix = tmp_path / ".conda" / "envs" / "myenv"
    env_prefix_stub["myenv"] = selected_prefix

    result = execute_run(_run_args(workspace_task_file))

    assert result == 0
    assert [(call[0], call[3]) for call in fake_shell.calls] == [
        ("echo setup", selected_prefix),
        ("echo build", None),
        ("echo hello", None),
    ]


def test_execute_run_rejects_conflicting_shared_dependency_envs(
    workspace_task_file,
    fake_shell,
):
    """A shared task cannot execute once in two selected environments."""
    workspace_task_file.write_text(
        '[workspace]\nname = "test"\nchannels = ["conda-forge"]\n'
        'platforms = ["linux-64"]\n\n'
        "[environments]\npy310 = []\npy311 = []\n\n"
        '[tasks]\nsetup = "echo setup"\n\n'
        '[tasks.build]\ncmd = "echo build"\n'
        'depends-on = [{ task = "setup", environment = "py310" }]\n\n'
        '[tasks.lint]\ncmd = "echo lint"\n'
        'depends-on = [{ task = "setup", environment = "py311" }]\n\n'
        '[tasks.greet]\ncmd = "echo hello"\ndepends-on = ["build", "lint"]\n'
    )

    with pytest.raises(
        CondaWorkspacesError,
        match="conflicting environments 'py310' and 'py311'",
    ):
        execute_run(_run_args(workspace_task_file))

    assert fake_shell.calls == []


@pytest.mark.parametrize(
    ("alias_definition", "dependency", "message"),
    [
        (
            'depends-on = ["setup"]',
            '{ task = "check", environment = "myenv" }',
            "cannot select environment 'myenv' for alias task 'check'",
        ),
        (
            'depends-on = ["setup"]\ndefault-environment = "myenv"',
            '"check"',
            "Alias task 'check' cannot use default-environment",
        ),
    ],
    ids=["dependency-edge", "nested-default"],
)
@pytest.mark.parametrize("environment", [None, "myenv"], ids=["implicit", "cli"])
def test_execute_run_rejects_environment_selector_on_dependency_alias(
    tmp_path,
    fake_shell,
    env_prefix_stub,
    alias_definition,
    dependency,
    message,
    environment,
):
    """An alias selector cannot silently choose a shell for its commands."""
    task_file = tmp_path / "conda.toml"
    task_file.write_text(
        '[workspace]\nname = "test"\nchannels = ["conda-forge"]\n'
        'platforms = ["linux-64"]\n\n[environments]\nmyenv = []\n\n'
        '[tasks]\nsetup = "echo setup"\n\n'
        f"[tasks.check]\n{alias_definition}\n\n"
        f'[tasks.greet]\ncmd = "echo hello"\ndepends-on = [{dependency}]\n'
    )
    env_prefix_stub["myenv"] = tmp_path / ".conda" / "envs" / "myenv"

    with pytest.raises(CondaWorkspacesError, match=message):
        execute_run(_run_args(task_file, environment=environment))

    assert fake_shell.calls == []
