"""Tests for conda_workspaces.cli.workspace.lock."""

from __future__ import annotations

import hashlib
import json
from contextlib import contextmanager
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING

import pytest
from conda.base.context import reset_context
from conda.exceptions import CondaValueError
from rich.console import Console

from conda_workspaces.cli.main import execute_workspace
from conda_workspaces.cli.workspace.lock import execute_lock
from conda_workspaces.exceptions import (
    CondaWorkspacesError,
    EnvironmentNotFoundError,
    PlatformError,
)
from conda_workspaces.publication import WorkspacePublication

from ..conftest import make_args

if TYPE_CHECKING:
    from collections.abc import Callable, Generator

    from tests.conftest import SnapshotTree

EMPTY_LOCK = "version: 1\nenvironments: {}\npackages: []\n"

_DEFAULTS = {
    "manifest_file": None,
    "environment": None,
    "platform": None,
    "skip_unsolvable": False,
    "merge": None,
    "expect_manifest": None,
    "expect_lock": None,
    "output": None,
    "dry_run": False,
}


@pytest.fixture
def capture_generate_lockfile(monkeypatch: pytest.MonkeyPatch):
    """Patch ``generate_lockfile`` and return a list of captured kwargs.

    Each call is recorded as a dict with ``resolved_envs`` (dict of
    ``ResolvedEnvironment``), ``platforms``, ``progress``,
    ``skip_unsolvable``, and ``on_skip`` so tests can assert the CLI
    forwards ``--platform`` / ``--skip-unsolvable`` correctly.
    """
    calls: list[dict] = []

    def fake_generate(
        ctx,
        resolved_envs,
        *,
        config=None,
        platforms=None,
        progress=None,
        skip_unsolvable=False,
        on_skip=None,
        output_path=None,
        dry_run=False,
        publish_lockfile=None,
    ):
        calls.append(
            {
                "resolved_envs": resolved_envs,
                "config": config,
                "platforms": platforms,
                "progress": progress,
                "skip_unsolvable": skip_unsolvable,
                "on_skip": on_skip,
                "output_path": output_path,
                "dry_run": dry_run,
                "publish_lockfile": publish_lockfile,
            }
        )
        if dry_run:
            publish_lockfile(EMPTY_LOCK)

    monkeypatch.setattr(
        "conda_workspaces.cli.workspace.lock.generate_lockfile", fake_generate
    )
    return calls


@pytest.mark.parametrize(
    ("env_arg", "expected_keys", "output_name"),
    [
        ("default", {"default"}, "conda.lock"),
        (None, {"default", "test"}, None),
    ],
    ids=["single-env", "all-envs"],
)
@pytest.mark.parametrize(
    ("dry_run", "output_fragment"),
    [(False, "Updated"), (True, "Would update")],
    ids=["write", "dry-run"],
)
def test_lock_envs(
    pixi_workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    capture_generate_lockfile: list[dict],
    env_arg: str | None,
    expected_keys: set[str],
    output_name: str | None,
    dry_run: bool,
    output_fragment: str,
) -> None:
    monkeypatch.chdir(pixi_workspace)
    output_path = pixi_workspace / output_name if output_name else None

    result = execute_lock(
        make_args(
            _DEFAULTS,
            environment=env_arg,
            output=output_path,
            dry_run=dry_run,
        )
    )
    assert result == 0
    assert len(capture_generate_lockfile) == 1
    assert set(capture_generate_lockfile[0]["resolved_envs"].keys()) == expected_keys
    assert capture_generate_lockfile[0]["config"] is not None
    assert capture_generate_lockfile[0]["platforms"] is None
    assert capture_generate_lockfile[0]["output_path"] == output_path
    assert capture_generate_lockfile[0]["dry_run"] is dry_run
    assert output_fragment in capsys.readouterr().out


@pytest.mark.parametrize(
    ("partial", "dry_run"),
    [
        ({"environment": "default"}, False),
        ({"platform": ["linux-64"]}, False),
        ({"skip_unsolvable": True}, False),
        ({"environment": "default"}, True),
    ],
    ids=["environment", "platform", "skip-unsolvable", "dry-run"],
)
def test_lock_partial_operations_require_output(
    pixi_workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
    snapshot_tree: SnapshotTree,
    capture_generate_lockfile: list[dict],
    partial: dict,
    dry_run: bool,
) -> None:
    monkeypatch.chdir(pixi_workspace)
    before = snapshot_tree(pixi_workspace)

    with pytest.raises(CondaValueError, match="--output is required"):
        execute_lock(make_args(_DEFAULTS, dry_run=dry_run, **partial))

    assert capture_generate_lockfile == []
    assert snapshot_tree(pixi_workspace) == before


def test_lock_unknown_env(
    pixi_workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(pixi_workspace)

    with pytest.raises(EnvironmentNotFoundError):
        execute_lock(
            make_args(
                _DEFAULTS,
                environment="nonexistent",
                output=pixi_workspace / "conda.lock.nonexistent",
            )
        )


def test_lock_forwards_platform_flag(
    pixi_workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
    capture_generate_lockfile: list[dict],
) -> None:
    """Repeated ``--platform`` values reach ``generate_lockfile`` as a tuple."""
    monkeypatch.chdir(pixi_workspace)

    result = execute_lock(
        make_args(
            _DEFAULTS,
            platform=["linux-64", "osx-arm64"],
            output=pixi_workspace / "conda.lock.selected-platforms",
        )
    )
    assert result == 0
    assert capture_generate_lockfile[0]["platforms"] == ("linux-64", "osx-arm64")


def test_lock_accepts_feature_only_platform(
    broadened_platform_workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
    capture_generate_lockfile: list[dict],
) -> None:
    monkeypatch.chdir(broadened_platform_workspace)

    result = execute_lock(
        make_args(
            _DEFAULTS,
            platform=["win-64"],
            output=broadened_platform_workspace / "conda.lock.win-64",
        )
    )

    assert result == 0
    assert set(capture_generate_lockfile[0]["resolved_envs"]) == {"default", "windows"}
    assert capture_generate_lockfile[0]["platforms"] == ("win-64",)


def test_lock_rejects_platform_unsupported_by_selected_environment(
    broadened_platform_workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
    capture_generate_lockfile: list[dict],
) -> None:
    monkeypatch.chdir(broadened_platform_workspace)

    with pytest.raises(PlatformError, match="linux-64"):
        execute_lock(
            make_args(
                _DEFAULTS,
                environment="windows",
                platform=["linux-64"],
                output=broadened_platform_workspace / "conda.lock.linux-64",
            )
        )

    assert capture_generate_lockfile == []


def test_lock_rejects_undeclared_platform(
    pixi_workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A ``--platform`` value absent from the manifest raises ``PlatformError``."""
    monkeypatch.chdir(pixi_workspace)

    with pytest.raises(PlatformError, match="freebsd-64"):
        execute_lock(
            make_args(
                _DEFAULTS,
                platform=["freebsd-64"],
                output=pixi_workspace / "conda.lock.freebsd-64",
            )
        )


@pytest.mark.parametrize(
    ("flag_value", "expects_on_skip"),
    [
        (False, False),
        (True, True),
    ],
    ids=["default-off-fail-fast", "flag-on-skip-mode"],
)
def test_lock_forwards_skip_unsolvable(
    pixi_workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
    capture_generate_lockfile: list[dict],
    flag_value: bool,
    expects_on_skip: bool,
) -> None:
    """``--skip-unsolvable`` wires ``skip_unsolvable`` and an on_skip callback.

    With the flag off (the default), the CLI must leave ``on_skip`` as
    ``None`` so ``generate_lockfile`` falls back to fail-fast.
    """
    monkeypatch.chdir(pixi_workspace)
    output_path = pixi_workspace / "conda.lock.solvable" if flag_value else None

    result = execute_lock(
        make_args(
            _DEFAULTS,
            skip_unsolvable=flag_value,
            output=output_path,
        )
    )
    assert result == 0
    assert capture_generate_lockfile[0]["skip_unsolvable"] is flag_value
    if expects_on_skip:
        assert callable(capture_generate_lockfile[0]["on_skip"])
    else:
        assert capture_generate_lockfile[0]["on_skip"] is None


def test_lock_forwards_output_path(
    pixi_workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
    capture_generate_lockfile: list[dict],
) -> None:
    """``--output`` threads through to ``generate_lockfile(output_path=...)``."""
    monkeypatch.chdir(pixi_workspace)
    target = pixi_workspace / "conda.lock.linux-64"

    result = execute_lock(make_args(_DEFAULTS, output=target))
    assert result == 0
    assert capture_generate_lockfile[0]["output_path"] == target


def test_lock_rejects_manifest_changed_during_render(
    pixi_workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(pixi_workspace)
    manifest = pixi_workspace / "pixi.toml"
    lockfile = pixi_workspace / "conda.lock"

    def render_and_change_manifest(*args: object, **kwargs: object) -> str:
        manifest.write_text(
            manifest.read_text(encoding="utf-8") + "\n# concurrent change\n",
            encoding="utf-8",
        )
        return "version: 1\nenvironments: {}\npackages: []\n"

    monkeypatch.setattr(
        "conda_workspaces.lockfile.render_lockfile",
        render_and_change_manifest,
    )

    with pytest.raises(CondaWorkspacesError, match="manifest changed"):
        execute_lock(make_args(_DEFAULTS))

    assert not lockfile.exists()


@pytest.mark.parametrize("dry_run", [False, True], ids=["write", "dry-run"])
def test_lock_rejects_manifest_as_output(
    pixi_workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
    snapshot_tree: SnapshotTree,
    dry_run: bool,
) -> None:
    monkeypatch.chdir(pixi_workspace)
    manifest = pixi_workspace / "pixi.toml"
    before = snapshot_tree(pixi_workspace)

    with pytest.raises(ValueError, match="cannot overwrite"):
        execute_lock(
            make_args(
                _DEFAULTS,
                output=manifest,
                dry_run=dry_run,
            )
        )

    assert snapshot_tree(pixi_workspace) == before


@pytest.mark.parametrize(
    ("dry_run", "output_fragment"),
    [(False, "Updated"), (True, "Would update")],
    ids=["write", "dry-run"],
)
def test_lock_merge_dispatches_to_merge_lockfiles(
    pixi_workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    capture_generate_lockfile: list[dict],
    dry_run: bool,
    output_fragment: str,
) -> None:
    """``--merge`` bypasses the solver and calls ``merge_lockfiles``."""
    monkeypatch.chdir(pixi_workspace)
    frag1 = pixi_workspace / "conda.lock.linux-64"
    frag2 = pixi_workspace / "conda.lock.osx-arm64"
    frag1.write_text("placeholder", encoding="utf-8")
    frag2.write_text("placeholder", encoding="utf-8")

    seen_paths: list[list] = []

    def fake_merge(paths, ctx, *, dry_run=False, publish_lockfile=None):
        seen_paths.append(list(paths))
        assert dry_run is expected_dry_run
        publish_lockfile(EMPTY_LOCK)
        return pixi_workspace / "conda.lock"

    expected_dry_run = dry_run
    monkeypatch.setattr(
        "conda_workspaces.cli.workspace.lock.merge_lockfiles", fake_merge
    )

    result = execute_lock(
        make_args(
            _DEFAULTS,
            merge=[str(frag1), str(frag2)],
            dry_run=dry_run,
        ),
    )
    assert result == 0
    assert capture_generate_lockfile == []
    assert len(seen_paths) == 1
    resolved = {p.resolve() for p in seen_paths[0]}
    assert resolved == {frag1.resolve(), frag2.resolve()}
    assert output_fragment in capsys.readouterr().out


def test_lock_merge_glob_expansion(
    pixi_workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``--merge 'conda.lock.*'`` globs fragments relative to cwd."""
    monkeypatch.chdir(pixi_workspace)
    (pixi_workspace / "conda.lock.linux-64").write_text("x", encoding="utf-8")
    (pixi_workspace / "conda.lock.osx-arm64").write_text("x", encoding="utf-8")

    seen_paths: list[list] = []

    def fake_merge(paths, ctx, *, dry_run=False, publish_lockfile=None):
        seen_paths.append(list(paths))
        assert dry_run is False
        assert callable(publish_lockfile)
        return pixi_workspace / "conda.lock"

    monkeypatch.setattr(
        "conda_workspaces.cli.workspace.lock.merge_lockfiles", fake_merge
    )

    assert execute_lock(make_args(_DEFAULTS, merge=["conda.lock.*"])) == 0
    assert len(seen_paths) == 1
    names = sorted(p.name for p in seen_paths[0])
    assert names == ["conda.lock.linux-64", "conda.lock.osx-arm64"]


@pytest.mark.parametrize(
    "incompatible",
    [
        {"environment": "default"},
        {"platform": ["linux-64"]},
        {"skip_unsolvable": True},
        {"output": "conda.lock.linux-64"},
    ],
    ids=["with-environment", "with-platform", "with-skip-unsolvable", "with-output"],
)
def test_lock_merge_rejects_incompatible_flags(
    pixi_workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
    incompatible: dict,
) -> None:
    """``--merge`` is mutually exclusive with solver-side flags."""
    monkeypatch.chdir(pixi_workspace)
    frag = pixi_workspace / "conda.lock.linux-64"
    frag.write_text("placeholder", encoding="utf-8")
    if "output" in incompatible:
        incompatible = {"output": Path(str(incompatible["output"]))}

    with pytest.raises(CondaValueError, match="--merge"):
        execute_lock(
            make_args(_DEFAULTS, merge=[str(frag)], **incompatible),
        )


@pytest.fixture
def reviewed_merge(
    pixi_workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> Callable[..., int]:
    """Return a ``--merge`` call that expects the files as they are right now."""
    monkeypatch.chdir(pixi_workspace)
    lock = pixi_workspace / "conda.lock"
    lock.write_text("reviewed", encoding="utf-8")
    (pixi_workspace / "proposal.lock").write_text("proposal", encoding="utf-8")
    monkeypatch.setattr(
        "conda_workspaces.cli.workspace.lock.merge_lockfiles",
        lambda paths, ctx, *, dry_run, publish_lockfile: publish_lockfile(EMPTY_LOCK),
    )
    expected = {
        "expect_manifest": hashlib.sha256(
            (pixi_workspace / "pixi.toml").read_bytes()
        ).hexdigest(),
        "expect_lock": hashlib.sha256(lock.read_bytes()).hexdigest().upper(),
    }

    def merge(**overrides: object) -> int:
        return execute_lock(
            make_args(_DEFAULTS, merge=["proposal.lock"], **{**expected, **overrides})
        )

    return merge


@pytest.mark.parametrize("dry_run", [False, True], ids=["write", "dry-run"])
@pytest.mark.parametrize("locked", [True, False], ids=["locked", "missing"])
def test_lock_merge_accepts_expected_state(
    pixi_workspace: Path,
    reviewed_merge: Callable[..., int],
    dry_run: bool,
    locked: bool,
) -> None:
    lock = pixi_workspace / "conda.lock"
    overrides = {}
    if not locked:
        lock.unlink()
        overrides["expect_lock"] = "missing"

    assert reviewed_merge(dry_run=dry_run, **overrides) == 0

    if not dry_run:
        assert lock.read_text(encoding="utf-8") == EMPTY_LOCK


@pytest.mark.parametrize("dry_run", [False, True], ids=["write", "dry-run"])
@pytest.mark.parametrize(
    ("changed", "content", "overrides"),
    [
        pytest.param("pixi.toml", "\n# changed\n", {}, id="manifest"),
        pytest.param("conda.lock", "changed", {}, id="lock"),
        pytest.param("conda.lock", None, {}, id="lock-removed"),
        pytest.param("conda.lock", "", {"expect_lock": "missing"}, id="lock-created"),
    ],
)
def test_lock_merge_rejects_unexpected_state(
    pixi_workspace: Path,
    reviewed_merge: Callable[..., int],
    snapshot_tree: SnapshotTree,
    changed: str,
    content: str | None,
    overrides: dict[str, str],
    dry_run: bool,
) -> None:
    path = pixi_workspace / changed
    if content is None:
        path.unlink()
    else:
        path.write_text(path.read_text(encoding="utf-8") + content, encoding="utf-8")
    (pixi_workspace / ".conda").mkdir(exist_ok=True)
    (pixi_workspace / ".conda" / "workspace.lock").write_bytes(b"\0" * 4096)
    before = snapshot_tree(pixi_workspace)

    with pytest.raises(CondaWorkspacesError, match=f"{changed} changed since"):
        reviewed_merge(dry_run=dry_run, **overrides)

    assert snapshot_tree(pixi_workspace) == before


def test_lock_merge_checks_expected_state_under_workspace_lock(
    pixi_workspace: Path,
    reviewed_merge: Callable[..., int],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Another process may publish while the merge waits for the workspace lock."""
    lock = pixi_workspace / "conda.lock"
    guard = WorkspacePublication.guard

    @contextmanager
    def wait_for_other_process(self: WorkspacePublication) -> Generator[None]:
        lock.write_text("newer", encoding="utf-8")
        with guard(self):
            yield

    monkeypatch.setattr(WorkspacePublication, "guard", wait_for_other_process)

    with pytest.raises(CondaWorkspacesError, match="conda.lock changed since"):
        reviewed_merge()

    assert lock.read_text(encoding="utf-8") == "newer"


@pytest.mark.parametrize("option", ["expect_manifest", "expect_lock"])
def test_lock_expected_state_requires_merge(
    pixi_workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
    capture_generate_lockfile: list[dict],
    option: str,
) -> None:
    monkeypatch.chdir(pixi_workspace)

    with pytest.raises(CondaValueError, match="require --merge"):
        execute_lock(make_args(_DEFAULTS, **{option: "a" * 64}))

    assert capture_generate_lockfile == []


def test_lock_merge_no_matches_raises(
    pixi_workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An empty glob match is a user error, not a silent no-op."""
    monkeypatch.chdir(pixi_workspace)

    with pytest.raises(CondaValueError, match="matched no files"):
        execute_lock(make_args(_DEFAULTS, merge=["conda.lock.missing.*"]))


def test_lock_rejects_hardlink_output_alias(
    pixi_workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
    capture_generate_lockfile: list[dict],
) -> None:
    monkeypatch.chdir(pixi_workspace)
    canonical = pixi_workspace / "conda.lock"
    canonical.write_text("original", encoding="utf-8")
    alias = pixi_workspace / "lock-alias"
    alias.hardlink_to(canonical)

    with pytest.raises(CondaValueError, match="hardlink alias"):
        execute_lock(make_args(_DEFAULTS, output=alias))

    assert canonical.read_text(encoding="utf-8") == "original"
    assert alias.read_text(encoding="utf-8") == "original"
    assert capture_generate_lockfile == []


@pytest.mark.parametrize("dry_run", [False, True], ids=["write", "dry-run"])
@pytest.mark.parametrize("boundary", ["leaf", "parent"], ids=["leaf", "parent"])
def test_lock_rejects_symlinked_manifest(
    pixi_workspace: Path,
    capture_generate_lockfile: list[dict],
    dry_run: bool,
    boundary: str,
) -> None:
    if boundary == "leaf":
        linked_boundary = pixi_workspace / "linked.toml"
        linked_boundary.symlink_to(pixi_workspace / "pixi.toml")
        linked_manifest = linked_boundary
    else:
        linked_boundary = pixi_workspace / "linked-parent"
        linked_boundary.symlink_to(pixi_workspace, target_is_directory=True)
        linked_manifest = linked_boundary / "pixi.toml"

    with pytest.raises(
        (CondaWorkspacesError, NotADirectoryError),
        match="symlink|symbolic link",
    ):
        execute_lock(
            make_args(
                _DEFAULTS,
                manifest_file=linked_manifest,
                dry_run=dry_run,
            )
        )

    assert linked_boundary.is_symlink()
    assert capture_generate_lockfile == []


@pytest.fixture
def lock_content() -> Callable[..., str]:
    """Render a ``linux-64`` lock from ``name=(version, channel)`` arguments."""

    def render(**packages: tuple[str, str]) -> str:
        urls = [
            f"https://conda.anaconda.org/{channel}/noarch/{name}-{version}-0.conda"
            for name, (version, channel) in packages.items()
        ]
        return json.dumps(
            {
                "version": 1,
                "environments": {
                    "default": {
                        "channels": [
                            {"url": f"https://conda.anaconda.org/{channel}"}
                            for channel in ("conda-forge", "bioconda")
                        ],
                        "packages": {"linux-64": [{"conda": url} for url in urls]},
                    }
                },
                "packages": [{"conda": url, "sha256": "a" * 64} for url in urls],
            }
        )

    return render


@pytest.mark.usefixtures("reset_conda_context")
@pytest.mark.parametrize("merge", [False, True], ids=["solve", "merge"])
@pytest.mark.parametrize(
    ("old", "expected", "text"),
    [
        pytest.param(
            {"keep": ("1", "conda-forge"), "new": ("2", "conda-forge")},
            [],
            ["conda.lock is up to date"],
            id="up-to-date",
        ),
        pytest.param(
            {
                "keep": ("1", "conda-forge"),
                "new": ("1", "bioconda"),
                "old": ("1", "conda-forge"),
            },
            [
                ("new", ("1", "bioconda"), ("2", "conda-forge")),
                ("old", ("1", "conda-forge"), None),
            ],
            [
                "Would update conda.lock",
                "default on linux-64: ~ new 1 0 (bioconda) -> 2 0 (conda-forge)",
                "default on linux-64: - old 1 0 (conda-forge)",
            ],
            id="changed-removed",
        ),
        pytest.param(
            None,
            [
                ("keep", None, ("1", "conda-forge")),
                ("new", None, ("2", "conda-forge")),
            ],
            [
                "Would update conda.lock",
                "default on linux-64: + keep 1 0 (conda-forge)",
                "default on linux-64: + new 2 0 (conda-forge)",
            ],
            id="missing",
        ),
    ],
)
def test_lock_dry_run_reports_changes(
    pixi_workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    snapshot_tree: SnapshotTree,
    lock_content: Callable[..., str],
    merge: bool,
    old: dict[str, tuple[str, str]] | None,
    expected: list[tuple],
    text: list[str],
) -> None:
    monkeypatch.chdir(pixi_workspace)
    content = lock_content(keep=("1", "conda-forge"), new=("2", "conda-forge"))
    if old is not None:
        (pixi_workspace / "conda.lock").write_text(
            lock_content(**old), encoding="utf-8"
        )
    (pixi_workspace / "part.lock").write_text(content, encoding="utf-8")
    monkeypatch.setattr(
        "conda_workspaces.lockfile.render_lockfile", lambda *args, **kwargs: content
    )
    monkeypatch.setattr(
        "conda_workspaces.cli.workspace.lock.merge_lockfiles",
        lambda paths, ctx, *, dry_run, publish_lockfile: publish_lockfile(content),
    )
    before = snapshot_tree(pixi_workspace)
    options = {"merge": ["part.lock"] if merge else None, "dry_run": True}

    assert execute_lock(make_args(_DEFAULTS, **options)) == 0
    output = capsys.readouterr().out.splitlines()
    assert [line.strip() for line in output[-len(text) :]] == text

    args = make_args(_DEFAULTS, subcmd="lock", json=True, **options)
    reset_context(argparse_args=args)
    assert execute_workspace(args) == 0
    assert json.loads(capsys.readouterr().out) == {
        "success": True,
        "up_to_date": not expected,
        "changes": [
            {
                "environment": "default",
                "platform": "linux-64",
                "name": name,
                **{
                    side: package
                    and {"version": package[0], "build": "0", "channel": package[1]}
                    for side, package in (("old", before_), ("new", after))
                },
            }
            for name, before_, after in expected
        ],
    }
    assert snapshot_tree(pixi_workspace) == before


@pytest.mark.parametrize(
    ("existing", "added"),
    [("invalid", ["keep"]), ("unreadable", ["keep"]), ("other-hash", [])],
)
def test_lock_dry_run_replaces_unusable_or_different_lock(
    pixi_workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    lock_content: Callable[..., str],
    existing: str,
    added: list[str],
) -> None:
    """A lock that would be rewritten is never called up to date."""
    monkeypatch.chdir(pixi_workspace)
    content = lock_content(keep=("1", "conda-forge"))
    (pixi_workspace / "conda.lock").write_text(
        "not a lockfile"
        if existing == "invalid"
        else content.replace("a" * 64, "b" * 64),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        "conda_workspaces.lockfile.render_lockfile", lambda *args, **kwargs: content
    )
    if existing == "unreadable":

        def deny(path: Path) -> None:
            raise PermissionError(f"Permission denied: {path}")

        monkeypatch.setattr("conda_workspaces.lockfile.load_lockfile_path", deny)

    args = make_args(_DEFAULTS, dry_run=True)
    assert execute_lock(args) == 0

    assert "Would update conda.lock" in capsys.readouterr().out
    assert args.json_result["up_to_date"] is False
    assert [change["name"] for change in args.json_result["changes"]] == added


def test_lock_dry_run_compares_with_output_path(
    pixi_workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    lock_content: Callable[..., str],
) -> None:
    monkeypatch.chdir(pixi_workspace)
    content = lock_content(keep=("2", "conda-forge"))
    (pixi_workspace / "conda.lock").write_text(content, encoding="utf-8")
    output = pixi_workspace / "other.lock"
    output.write_text(lock_content(keep=("1", "conda-forge")), encoding="utf-8")
    monkeypatch.setattr(
        "conda_workspaces.lockfile.render_lockfile", lambda *args, **kwargs: content
    )

    assert execute_lock(make_args(_DEFAULTS, dry_run=True, output=output)) == 0

    assert capsys.readouterr().out.splitlines()[-2:] == [
        "Would update other.lock",
        "  default on linux-64: ~ keep 1 0 (conda-forge) -> 2 0 (conda-forge)",
    ]


@pytest.mark.usefixtures("capture_generate_lockfile")
def test_lock_changes_do_not_emit_terminal_controls(
    pixi_workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    payload = "spoof\x1b[2J"
    package = {"version": payload, "build": payload, "channel": payload}
    change = {"environment": payload, "platform": payload, "name": payload}
    monkeypatch.setattr(
        "conda_workspaces.cli.workspace.lock.lockfile_changes",
        lambda *args: [{**change, "old": package, "new": package}],
    )
    console = Console(file=StringIO(), force_terminal=True, color_system=None)
    monkeypatch.chdir(pixi_workspace)

    assert execute_lock(make_args(_DEFAULTS, dry_run=True), console=console) == 0

    output = console.file.getvalue()
    assert "\x1b[2J" not in output
    assert output.count(r"\x1b[2J") == 9


def test_lock_progress_does_not_emit_terminal_controls(
    pixi_workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
    capture_generate_lockfile: list[dict],
) -> None:
    payload = "spoof\x1b[2J\x1b]8;;https://example.invalid\x1b\\"
    output_path = pixi_workspace / payload
    console = Console(file=StringIO(), force_terminal=True, color_system=None)
    monkeypatch.chdir(pixi_workspace)

    result = execute_lock(
        make_args(
            _DEFAULTS,
            output=output_path,
            skip_unsolvable=True,
        ),
        console=console,
    )
    capture_generate_lockfile[0]["progress"](payload, payload)
    capture_generate_lockfile[0]["on_skip"](
        payload,
        payload,
        SimpleNamespace(reason=f"{payload}\nnext line"),
    )

    assert result == 0
    output = console.file.getvalue()
    assert "\x1b[2J" not in output
    assert "\x1b]8;;https://example.invalid" not in output
    assert r"\x1b[2J" in output
    assert "\n  next line" in output
