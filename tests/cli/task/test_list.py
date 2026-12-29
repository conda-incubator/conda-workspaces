"""Tests for ``conda task list``."""

from __future__ import annotations

import argparse
import io
import json
from typing import TYPE_CHECKING

import pytest
from conda.base.context import Context
from rich.console import Console

if TYPE_CHECKING:
    from pathlib import Path

import conda_workspaces.manifests as manifests_mod
from conda_workspaces.cli.task.list import execute_list


def _make_console() -> tuple[Console, io.StringIO]:
    """Create a console that writes to a string buffer."""
    buf = io.StringIO()
    return Console(file=buf, force_terminal=True), buf


def _list_args(file: Path, *, use_json: bool = False) -> argparse.Namespace:
    return argparse.Namespace(
        file=file, json=use_json, quiet=False, verbosity=0, dry_run=False
    )


def test_list_tasks(sample_yaml):
    console, buf = _make_console()
    result = execute_list(_list_args(sample_yaml), console=console)
    assert result == 0
    output = buf.getvalue()
    assert "build" in output
    assert "configure" in output
    assert "test" in output
    assert "_setup" not in output


def test_list_no_tasks(tmp_path):
    path = tmp_path / "conda.toml"
    path.write_text("[tasks]\n")

    console, buf = _make_console()
    result = execute_list(_list_args(path), console=console)
    assert result == 0
    assert "No tasks" in buf.getvalue()


def test_list_json(sample_yaml):
    console, buf = _make_console()
    result = execute_list(_list_args(sample_yaml, use_json=True), console=console)
    assert result == 0
    data = json.loads(buf.getvalue())
    assert "tasks" in data
    assert "build" in data["tasks"]
    assert "file" in data
    assert "_setup" not in data["tasks"]


def test_list_shows_tasks_for_this_platform(tmp_path, monkeypatch):
    monkeypatch.setattr(Context, "subdir", "linux-64")
    path = tmp_path / "conda.toml"
    path.write_text(
        '[tasks]\nbuild = "make"\nclean = "rm -rf build"\n\n'
        '[target.unix.tasks]\nbuild = "make -j4"\n\n'
        '[target.win.tasks]\nsetup = "nmake setup"\n'
    )

    console, buf = _make_console()
    execute_list(_list_args(path, use_json=True), console=console)

    assert json.loads(buf.getvalue())["tasks"] == {
        "build": {"name": "build", "cmd": "make -j4"},
        "clean": {"name": "clean", "cmd": "rm -rf build"},
    }


def test_list_uses_platform_name_of_default_environment(tmp_path, monkeypatch):
    """The workspace names this platform, and the tasks are listed by name."""
    monkeypatch.setattr(Context, "subdir", "linux-64")
    path = tmp_path / "conda.toml"
    path.write_text(
        '[workspace]\nname = "test"\nchannels = []\n'
        'platforms = [{ name = "gpu", platform = "linux-64" }]\n\n'
        '[tasks]\ntrain = "python train.py"\nbuild = "make"\n\n'
        '[target.gpu.tasks]\ntrain = "python train.py --gpu"\n'
    )

    console, buf = _make_console()
    execute_list(_list_args(path, use_json=True), console=console)

    tasks = json.loads(buf.getvalue())["tasks"]
    assert [(name, task["cmd"]) for name, task in tasks.items()] == [
        ("build", "make"),
        ("train", "python train.py --gpu"),
    ]


@pytest.mark.parametrize(
    ("target", "reads"),
    [("", 0), ('\n[target.unix.tasks]\nbuild = "make -j4"\n', 1)],
    ids=["no-targets", "targets"],
)
def test_list_reads_workspace_only_for_targets(tmp_path, monkeypatch, target, reads):
    """Loading the workspace is slow, and only target tables need it."""
    path = tmp_path / "conda.toml"
    path.write_text('[tasks]\nbuild = "make"\n' + target)
    parse = manifests_mod.detect_and_parse
    calls = []

    def recording_parse(*args):
        calls.append(args)
        return parse(*args)

    monkeypatch.setattr(manifests_mod, "detect_and_parse", recording_parse)

    console, _ = _make_console()
    execute_list(_list_args(path), console=console)

    assert len(calls) == reads


def test_list_shows_task_name(tmp_path):
    path = tmp_path / "conda.toml"
    path.write_text('[tasks]\nbuild = "cmake --build ."\n')

    console, buf = _make_console()
    execute_list(_list_args(path), console=console)
    output = buf.getvalue()
    assert "build" in output
    assert "Description" not in output


def test_list_shows_description_when_present(tmp_path):
    path = tmp_path / "conda.toml"
    path.write_text(
        '[tasks]\nbuild = "make"\n\n[tasks.test]\n'
        'cmd = "pytest"\ndescription = "Run tests"\n'
    )

    console, buf = _make_console()
    execute_list(_list_args(path), console=console)
    output = buf.getvalue()
    assert "Run tests" in output


def test_list_json_alias(tmp_path):
    path = tmp_path / "conda.toml"
    path.write_text(
        '[tasks]\nlint = "ruff check ."\ntest = "pytest"\n\n'
        '[tasks.check]\ndepends-on = ["lint", "test"]\ndescription = "Run all"\n'
    )

    console, buf = _make_console()
    execute_list(_list_args(path, use_json=True), console=console)

    data = json.loads(buf.getvalue())
    assert data["tasks"]["check"].get("alias") is True
    assert "depends_on" in data["tasks"]["check"]


def test_list_does_not_emit_manifest_terminal_controls(tmp_path):
    path = tmp_path / "conda.toml"
    path.write_text(
        '[tasks."erase\\u001b[2J"]\n'
        'cmd = "echo\\u001b[31m"\n'
        'description = "link\\u001b]8;;https://example.invalid\\u001b\\\\"\n'
    )

    console, buf = _make_console()
    result = execute_list(_list_args(path), console=console)

    assert result == 0
    output = buf.getvalue()
    assert "\x1b[2J" not in output
    assert "\x1b]8;;https://example.invalid" not in output
    assert r"\x1b[2J" in output


def test_list_json_preserves_rich_markup_as_data(tmp_path):
    path = tmp_path / "conda.toml"
    path.write_text('[tasks]\n"[bold]build[/bold]" = "echo ok"\n')

    console, buf = _make_console()
    result = execute_list(_list_args(path, use_json=True), console=console)

    assert result == 0
    data = json.loads(buf.getvalue())
    assert "[bold]build[/bold]" in data["tasks"]
