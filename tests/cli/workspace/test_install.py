"""Tests for conda_workspaces.cli.workspace.install."""

from __future__ import annotations

import json
import time
from typing import TYPE_CHECKING

import pytest
from conda.base.context import context as conda_context
from conda.base.context import determine_target_prefix, reset_context
from conda.misc import get_package_records_from_explicit

from conda_workspaces.cli.main import execute_workspace, generate_workspace_parser
from conda_workspaces.cli.workspace import workspace_context_from_args
from conda_workspaces.cli.workspace.install import (
    execute_install,
    install_from_lockfile_all,
)
from conda_workspaces.exceptions import (
    CondaWorkspacesError,
    LockfileNotFoundError,
    LockfileStaleError,
)
from conda_workspaces.lockfile import CondaLockLoader, LockfileInstallPlan
from conda_workspaces.models import LockfileStatus

from ..conftest import make_args

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable
    from os import PathLike
    from pathlib import Path
    from typing import Any

    from conda.models.records import PackageCacheRecord
    from rich.console import Console

    from conda_workspaces.context import WorkspaceContext
    from conda_workspaces.resolver import ResolvedEnvironment
    from tests.conftest import SnapshotTree

_DEFAULTS = {
    "manifest_file": None,
    "environment": None,
    "force_reinstall": False,
    "dry_run": False,
    "locked": False,
    "frozen": False,
    "no_lock": False,
    "platform": None,
    "download_only": False,
}
_RENDERED_LOCK = """\
version: 1
environments: {}
packages: []
"""


def _stub_lockfile(monkeypatch: pytest.MonkeyPatch) -> None:
    """Stub lock rendering and writing for tests that don't inspect them."""
    monkeypatch.setattr(
        "conda_workspaces.cli.workspace.sync.render_lockfile",
        lambda ctx, resolved_envs, **kwargs: _RENDERED_LOCK,
    )
    monkeypatch.setattr(
        "conda_workspaces.cli.workspace.sync.write_lockfile",
        lambda ctx, content: None,
    )
    monkeypatch.setattr(
        "conda_workspaces.publication.atomic_write_text_at",
        lambda directory_descriptor, name, content, **kwargs: None,
    )
    monkeypatch.setattr(
        "conda_workspaces.publication.atomic_write_text",
        lambda path, content, **kwargs: None,
    )


@pytest.fixture
def write_stub_lockfile() -> Callable[[Path], None]:
    """Return a writer for minimal lockfiles used with replaced installers."""

    def write(workspace: Path) -> None:
        config, ctx = workspace_context_from_args(
            make_args(_DEFAULTS, manifest_file=workspace / "pixi.toml")
        )
        (workspace / "conda.lock").write_text(
            json.dumps(
                {
                    "version": 1,
                    "environments": {
                        name: {
                            "channels": [],
                            "packages": {
                                platform: []
                                for platform in config.platforms or (ctx.platform,)
                            },
                        }
                        for name in config.environments
                    },
                    "packages": [],
                }
            ),
            encoding="utf-8",
        )

    return write


@pytest.mark.parametrize("platform", ["linux-aarch64", "win-arm64"])
@pytest.mark.parametrize(
    "mode, json_output",
    [
        ("solve", False),
        ("current", False),
        ("locked", False),
        ("frozen", False),
        ("ci", False),
        ("frozen", True),
    ],
    ids=["solve", "current", "locked", "frozen", "ci", "json"],
)
def test_install_skips_environments_for_other_platforms(
    install_platform_workspace: Callable[..., WorkspaceContext],
    replace_lockfile_install_plan: Callable[..., None],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    platform: str,
    mode: str,
    json_output: bool,
) -> None:
    ctx = install_platform_workspace(platform)
    events: list[tuple[str, str]] = []
    locked_environments: list[dict[str, ResolvedEnvironment]] = []

    def record_install(
        phase: str, ctx: WorkspaceContext, name: str, kwargs: dict[str, object]
    ) -> None:
        events.append((phase, name))

    if mode == "frozen":
        original_prepare = LockfileInstallPlan.prepare

        def prepare(
            cls: type[LockfileInstallPlan],
            ctx: WorkspaceContext,
            name: str,
            **kwargs: Any,
        ) -> LockfileInstallPlan:
            plan = original_prepare(ctx, name, **kwargs)
            events.append(("prepare", name))
            return plan

        def execute(plan: LockfileInstallPlan) -> None:
            events.append(("execute", plan.prefix.name))

        monkeypatch.setattr(LockfileInstallPlan, "prepare", classmethod(prepare))
        monkeypatch.setattr(LockfileInstallPlan, "execute", execute)
    else:
        for module in ("install", "sync"):
            replace_lockfile_install_plan(
                f"conda_workspaces.cli.workspace.{module}", record_install
            )

    def render_lockfile(
        ctx: WorkspaceContext,
        resolved_envs: dict[str, ResolvedEnvironment],
        **kwargs: object,
    ) -> str:
        locked_environments.append(resolved_envs)
        return (ctx.root / "conda.lock").read_text(encoding="utf-8")

    monkeypatch.setattr(
        "conda_workspaces.cli.workspace.sync.render_lockfile", render_lockfile
    )
    if mode == "ci":
        monkeypatch.setenv("CI", "true")
    args = make_args(
        _DEFAULTS,
        subcmd="install",
        no_lock=mode == "solve",
        locked=mode == "locked",
        frozen=mode == "frozen",
        json=json_output,
    )
    reset_context(argparse_args=args)
    try:
        assert execute_workspace(args) == 0
    finally:
        reset_context()

    assert events == [("prepare", "default"), ("execute", "default")]
    lockfile = json.loads((ctx.root / "conda.lock").read_text(encoding="utf-8"))
    assert set(lockfile["environments"]) == {"default", "restricted"}
    if mode == "solve":
        assert len(locked_environments) == 1
        assert set(locked_environments[0]) == {"default", "restricted"}
        assert locked_environments[0]["restricted"].platforms == ["linux-64"]
    else:
        assert locked_environments == []
    output = capsys.readouterr()
    if json_output:
        assert json.loads(output.out) == {"success": True}
    else:
        assert "Skipping restricted environment" in output.out
        assert platform in output.out
        assert "Installed default environment" in output.out
    assert output.err == ""


@pytest.mark.parametrize(
    ("platform", "requested_platform"),
    [
        ("linux-aarch64", None),
        ("win-arm64", None),
        ("linux-aarch64", "linux-aarch4"),
    ],
    ids=["linux-aarch64", "win-arm64", "misspelled-platform"],
)
@pytest.mark.parametrize(
    "environment", ["restricted", None], ids=["explicit", "none-compatible"]
)
@pytest.mark.parametrize("frozen", [False, True], ids=["manifest", "frozen"])
def test_install_rejects_unavailable_environments(
    install_platform_workspace: Callable[..., WorkspaceContext],
    snapshot_tree: SnapshotTree,
    platform: str,
    requested_platform: str | None,
    environment: str | None,
    frozen: bool,
) -> None:
    ctx = install_platform_workspace(platform, platforms=("linux-64",))
    before = snapshot_tree(ctx.root)

    with pytest.raises(
        CondaWorkspacesError, match=requested_platform or platform
    ) as caught:
        execute_install(
            make_args(
                _DEFAULTS,
                frozen=frozen,
                locked=not frozen and requested_platform is not None,
                environment=environment,
                platform=requested_platform,
            )
        )

    if environment is not None or requested_platform is not None:
        assert (environment or "default") in caught.value.error_message
    else:
        assert "no workspace environments" in caught.value.error_message.lower()
    assert any("linux-64" in hint for hint in caught.value.hints)
    if requested_platform is not None:
        assert "Did you mean 'linux-aarch64'?" in caught.value.hints
    after = snapshot_tree(ctx.root)
    assert all(after.get(path) == content for path, content in before.items())
    assert not ctx.envs_dir.exists()


@pytest.mark.parametrize("environment", [None, "restricted"], ids=["all", "explicit"])
def test_install_frozen_uses_lock_targets_after_manifest_restricts_platforms(
    install_platform_workspace: Callable[..., WorkspaceContext],
    installed_lockfile_environments: list[str],
    environment: str | None,
) -> None:
    native = conda_context._native_subdir()
    other = "win-64" if native == "linux-64" else "linux-64"
    install_platform_workspace(
        native,
        platforms=(other,),
        manifest_extra="[environments]\ndefault = []\nrestricted = []\n",
        locked_targets={"default": (native,), "restricted": (native,)},
    )

    assert (
        execute_install(make_args(_DEFAULTS, frozen=True, environment=environment)) == 0
    )

    assert installed_lockfile_environments == (
        ["restricted"] if environment else ["default", "restricted"]
    )


def test_install_frozen_skips_unsupported_lock_targets_after_manifest_broadens(
    install_platform_workspace: Callable[..., WorkspaceContext],
    installed_lockfile_environments: list[str],
    capsys: pytest.CaptureFixture[str],
) -> None:
    native = conda_context._native_subdir()
    other = "win-64" if native == "linux-64" else "linux-64"
    install_platform_workspace(
        native,
        platforms=(native, other),
        manifest_extra="[environments]\ndefault = []\nrestricted = []\n",
        locked_targets={"default": (native,), "restricted": (other,)},
    )

    assert execute_install(make_args(_DEFAULTS, frozen=True)) == 0

    assert installed_lockfile_environments == ["default"]
    output = capsys.readouterr().out
    assert "Skipping restricted environment" in output
    assert native in output


@pytest.mark.parametrize("environment", [None, "restricted"], ids=["all", "explicit"])
def test_install_frozen_rejects_unavailable_lock_targets(
    install_platform_workspace: Callable[..., WorkspaceContext],
    installed_lockfile_environments: list[str],
    environment: str | None,
) -> None:
    native = conda_context._native_subdir()
    other = "win-64" if native == "linux-64" else "linux-64"
    install_platform_workspace(
        native,
        platforms=(native, other),
        manifest_extra="[environments]\ndefault = []\nrestricted = []\n",
        locked_targets={"default": (other,), "restricted": (other,)},
    )

    with pytest.raises(CondaWorkspacesError, match=native) as caught:
        execute_install(make_args(_DEFAULTS, frozen=True, environment=environment))

    assert installed_lockfile_environments == []
    if environment:
        assert environment in caught.value.error_message
    else:
        assert "no workspace environments" in caught.value.error_message.lower()


@pytest.mark.parametrize(
    "invalid_lock", ["missing", "missing-environment", "corrupt-environment"]
)
def test_install_frozen_does_not_skip_missing_or_corrupt_locks(
    install_platform_workspace: Callable[..., WorkspaceContext],
    installed_lockfile_environments: list[str],
    invalid_lock: str,
) -> None:
    native = conda_context._native_subdir()
    other = "win-64" if native == "linux-64" else "linux-64"
    ctx = install_platform_workspace(
        native,
        platforms=(other,) if invalid_lock == "missing" else (native, other),
        manifest_extra=(
            f'[feature.restricted]\nplatforms = ["{other}"]\n'
            '[environments]\ndefault = []\nrestricted = ["restricted"]\n'
        ),
        locked_targets={"default": (native,), "restricted": (other,)},
    )
    path = ctx.root / "conda.lock"
    if invalid_lock == "missing":
        path.unlink()
    else:
        data = json.loads(path.read_text(encoding="utf-8"))
        if invalid_lock == "missing-environment":
            del data["environments"]["restricted"]
        else:
            data["environments"]["restricted"]["packages"] = []
        path.write_text(json.dumps(data), encoding="utf-8")

    with pytest.raises(LockfileNotFoundError):
        execute_install(make_args(_DEFAULTS, frozen=True))

    assert installed_lockfile_environments == []


@pytest.mark.parametrize("mode", ["frozen", "locked"], ids=["frozen", "locked"])
def test_install_explicit_platform_does_not_skip_other_environments(
    install_platform_workspace: Callable[..., WorkspaceContext],
    installed_lockfile_environments: list[str],
    capsys: pytest.CaptureFixture[str],
    mode: str,
) -> None:
    native = conda_context._native_subdir()
    other = "win-64" if native == "linux-64" else "linux-64"
    install_platform_workspace(
        native,
        platforms=(native, other),
        manifest_extra=(
            f'[feature.restricted]\nplatforms = ["{other}"]\n'
            '[environments]\ndefault = []\nrestricted = ["restricted"]\n'
        ),
    )

    with pytest.raises(CondaWorkspacesError, match=native):
        execute_install(make_args(_DEFAULTS, platform=native, **{mode: True}))

    assert installed_lockfile_environments == []
    assert "Skipping" not in capsys.readouterr().out


@pytest.mark.parametrize(
    "platforms",
    [
        ({"name": "linux-aarch64-minimal", "platform": "linux-aarch64"},),
        (),
    ],
    ids=["named-platform", "undeclared-platforms"],
)
def test_install_accepts_named_and_undeclared_platforms(
    install_platform_workspace: Callable[..., WorkspaceContext],
    replace_lockfile_install_plan: Callable[..., None],
    platforms: tuple[str | dict[str, str], ...],
) -> None:
    install_platform_workspace("linux-aarch64", platforms=platforms, manifest_extra="")
    events: list[tuple[str, str]] = []
    replace_lockfile_install_plan(
        "conda_workspaces.cli.workspace.install",
        lambda phase, ctx, name, kwargs: events.append((phase, name)),
    )

    assert execute_install(make_args(_DEFAULTS, frozen=True)) == 0

    assert events == [("prepare", "default"), ("execute", "default")]


def test_install_explicit_prefix_requires_environment_after_platform_filtering(
    install_platform_workspace: Callable[..., WorkspaceContext],
    snapshot_tree: SnapshotTree,
) -> None:
    ctx = install_platform_workspace("linux-aarch64")
    before = snapshot_tree(ctx.root)

    with pytest.raises(CondaWorkspacesError, match="requires an environment name"):
        execute_install(
            make_args(_DEFAULTS, frozen=True, prefix=str(ctx.root / "output"))
        )

    assert snapshot_tree(ctx.root) == before


@pytest.mark.parametrize("mode", ["--locked", "--frozen"], ids=["locked", "frozen"])
@pytest.mark.parametrize("dry_run", [False, True], ids=["download", "preview"])
def test_install_download_only_preserves_workspace(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    snapshot_tree: SnapshotTree,
    mode: str,
    dry_run: bool,
) -> None:
    native = conda_context._native_subdir()
    selected = f"{native}-selected"
    manifest = tmp_path / "conda.toml"
    manifest.write_text(
        '[workspace]\nname = "download-test"\nchannels = []\n'
        f'platforms = [{{name = "{selected}", platform = "{native}"}}]\n',
        encoding="utf-8",
    )
    (tmp_path / "conda.lock").write_text(
        json.dumps(
            {
                "version": 1,
                "environments": {
                    "default": {"channels": [], "packages": {selected: []}}
                },
                "packages": [],
            }
        ),
        encoding="utf-8",
    )
    fetched: list[tuple[list[str], tuple[str | PathLike[str], ...]]] = []

    def fetch(urls: list[str]) -> Iterable[PackageCacheRecord]:
        fetched.append((list(urls), conda_context.pkgs_dirs))
        return get_package_records_from_explicit(urls)

    monkeypatch.setattr(
        "conda.misc.get_package_records_from_explicit",
        fetch,
    )
    monkeypatch.setattr(
        "conda.misc.install_explicit_packages",
        lambda **kwargs: pytest.fail("download-only installed an environment"),
    )
    before = snapshot_tree(tmp_path)
    args = generate_workspace_parser().parse_args(
        [
            "--file",
            str(manifest),
            "install",
            "-e",
            "default",
            mode,
            "--platform",
            selected,
            "--download-only",
            "-p" if mode == "--locked" else "--prefix",
            str(tmp_path / "output" / "runtime"),
            *(["--dry-run"] if dry_run else []),
        ]
    )

    reset_context(argparse_args=args)
    try:
        configured_caches = conda_context.pkgs_dirs
        assert determine_target_prefix(conda_context, args) == str(
            tmp_path / "output" / "runtime"
        )
        assert conda_context.dry_run is dry_run
        assert execute_install(args) == 0
        assert conda_context.dry_run is dry_run
        assert conda_context.pkgs_dirs == configured_caches
    finally:
        reset_context()

    assert len(fetched) == 1
    urls, used_caches = fetched[0]
    assert urls == []
    assert (used_caches != configured_caches) is dry_run
    assert snapshot_tree(tmp_path) == before
    expected = "Would download packages for" if dry_run else "Downloaded packages for"
    assert expected in capsys.readouterr().out


@pytest.mark.parametrize(
    "options",
    [
        ["--download-only"],
        ["--platform", "linux-64"],
        ["--prefix", "runtime"],
        ["--download-only", "--frozen", "--no-lock"],
    ],
    ids=[
        "download-without-lock",
        "platform-without-lock",
        "prefix-without-lock",
        "download-with-no-lock",
    ],
)
def test_install_target_options_require_locked_install(
    pixi_workspace: Path,
    options: list[str],
) -> None:
    args = generate_workspace_parser().parse_args(
        [
            "--file",
            str(pixi_workspace / "pixi.toml"),
            "install",
            *options,
        ]
    )
    with pytest.raises(CondaWorkspacesError, match="--locked|--no-lock"):
        execute_install(args)


@pytest.mark.parametrize("dry_run", [False, True], ids=["write", "dry-run"])
@pytest.mark.parametrize("boundary", ["leaf", "parent"], ids=["leaf", "parent"])
def test_install_rejects_symlinked_manifest(
    pixi_workspace: Path,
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
        execute_install(
            make_args(
                _DEFAULTS,
                manifest_file=linked_manifest,
                dry_run=dry_run,
            )
        )

    assert linked_boundary.is_symlink()


@pytest.mark.parametrize(
    ("dry_run", "expected_error"),
    [
        pytest.param(False, CondaWorkspacesError, id="install"),
        pytest.param(True, LockfileNotFoundError, id="dry-run"),
    ],
)
def test_install_frozen_rejects_symlinked_lockfile(
    pixi_workspace: Path,
    tmp_path: Path,
    dry_run: bool,
    expected_error: type[Exception],
) -> None:
    lockfile = pixi_workspace / "conda.lock"
    lockfile.unlink(missing_ok=True)
    outside = tmp_path / "outside.lock"
    outside.write_text(_RENDERED_LOCK, encoding="utf-8")
    lockfile.symlink_to(outside)

    with pytest.raises(expected_error):
        execute_install(
            make_args(
                _DEFAULTS,
                manifest_file=pixi_workspace / "pixi.toml",
                frozen=True,
                dry_run=dry_run,
            )
        )

    assert lockfile.is_symlink()
    assert outside.read_text(encoding="utf-8") == _RENDERED_LOCK


@pytest.mark.parametrize(
    ("env_arg", "expected_installed", "output_fragment"),
    [
        ("default", {"default"}, "Installed"),
        (None, {"default", "test"}, "Installed"),
    ],
    ids=["single-env", "all-envs"],
)
def test_install_envs(
    pixi_workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    env_arg: str | None,
    expected_installed: set[str],
    output_fragment: str,
    replace_lockfile_install_plan,
    replace_publication_writer,
) -> None:
    monkeypatch.chdir(pixi_workspace)
    monkeypatch.delenv("CI", raising=False)

    calls: list[str] = []
    events: list[str] = []

    def fake_install(phase, ctx, name, kwargs):
        calls.append(name)
        action = "preflight" if phase == "prepare" else "install"
        events.append(f"{action}-{name}")

    replace_lockfile_install_plan(
        "conda_workspaces.cli.workspace.sync",
        fake_install,
    )

    lock_calls: list[dict] = []
    write_calls: list[str] = []
    monkeypatch.setattr(
        "conda_workspaces.cli.workspace.sync.render_lockfile",
        lambda ctx, resolved_envs, **kwargs: (
            lock_calls.append(resolved_envs),
            events.append("render"),
            _RENDERED_LOCK,
        )[-1],
    )
    replace_publication_writer(
        lambda path, content, write: (
            write_calls.append(content),
            events.append("write"),
        ),
    )

    args = make_args(_DEFAULTS, environment=env_arg)
    result = execute_install(args)
    assert result == 0
    assert set(calls) == expected_installed
    assert output_fragment in capsys.readouterr().out
    assert len(lock_calls) == 1
    assert set(lock_calls[0]) == {"default", "test"}
    assert write_calls == [_RENDERED_LOCK]
    assert events[0] == "render"
    expected_order = [env_arg] if env_arg else ["default", "test"]
    preflights = [f"preflight-{name}" for name in expected_order]
    installs = [f"install-{name}" for name in expected_order]
    assert events == ["render", *preflights, "write", *installs]


@pytest.mark.parametrize(
    "force, dry_run",
    [
        (True, False),
        (False, True),
        (True, True),
    ],
    ids=["force", "dry-run", "force-dry-run"],
)
def test_install_flags_forwarded(
    pixi_workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
    force: bool,
    dry_run: bool,
    replace_lockfile_install_plan,
) -> None:
    monkeypatch.chdir(pixi_workspace)
    monkeypatch.delenv("CI", raising=False)
    _stub_lockfile(monkeypatch)

    installed: list[tuple[str, bool]] = []

    replace_lockfile_install_plan(
        "conda_workspaces.cli.workspace.sync",
        lambda phase, ctx, name, kwargs: installed.append((name, phase == "prepare")),
    )

    args = make_args(
        _DEFAULTS,
        environment="default",
        force_reinstall=force,
        dry_run=dry_run,
    )
    execute_install(args)
    if dry_run:
        assert installed == [("default", True)]
    else:
        assert installed == [("default", True), ("default", False)]


def test_install_dry_run_previews_lockfile(
    pixi_workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
    replace_lockfile_install_plan,
) -> None:
    monkeypatch.chdir(pixi_workspace)
    monkeypatch.delenv("CI", raising=False)

    lock_calls: list[tuple[dict, bool]] = []
    monkeypatch.setattr(
        "conda_workspaces.cli.workspace.sync.render_lockfile",
        lambda ctx, resolved_envs, **kwargs: (
            lock_calls.append((resolved_envs, kwargs["dry_run"])),
            _RENDERED_LOCK,
        )[-1],
    )
    replace_lockfile_install_plan(
        "conda_workspaces.cli.workspace.sync",
        lambda *_args: None,
    )

    args = make_args(_DEFAULTS, environment="default", dry_run=True)
    execute_install(args)
    assert len(lock_calls) == 1
    assert set(lock_calls[0][0]) == {"default", "test"}
    assert lock_calls[0][1] is True


@pytest.mark.parametrize(
    "env_arg, expected_names, output_fragment",
    [
        ("default", {"default"}, "Installed"),
        (None, {"default", "test"}, "Installed"),
    ],
    ids=["single-env", "all-envs"],
)
def test_install_frozen(
    pixi_workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    write_stub_lockfile: Callable[[Path], None],
    env_arg: str | None,
    expected_names: set[str],
    output_fragment: str,
    replace_lockfile_install_plan,
) -> None:
    monkeypatch.chdir(pixi_workspace)
    write_stub_lockfile(pixi_workspace)

    locked_calls: list[str] = []
    replace_lockfile_install_plan(
        "conda_workspaces.cli.workspace.install",
        lambda phase, ctx, name, kwargs: locked_calls.append(name),
    )

    args = make_args(_DEFAULTS, environment=env_arg, frozen=True)
    result = execute_install(args)
    assert result == 0
    assert set(locked_calls) == expected_names
    assert output_fragment in capsys.readouterr().out


def test_install_frozen_uses_one_lock_snapshot_for_all_environments(
    pixi_workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
    write_stub_lockfile: Callable[[Path], None],
    replace_lockfile_install_plan,
) -> None:
    monkeypatch.chdir(pixi_workspace)
    write_stub_lockfile(pixi_workspace)
    lockfile = pixi_workspace / "conda.lock"
    snapshots: list[tuple[str, bool, CondaLockLoader]] = []

    def record_install(phase, ctx, name, kwargs) -> None:
        snapshots.append((name, phase == "prepare", kwargs["lockfile_loader"]))
        if len(snapshots) == 1:
            lockfile.write_text(
                "version: 1\nenvironments:\n  changed: {}\npackages: []\n",
                encoding="utf-8",
            )

    replace_lockfile_install_plan(
        "conda_workspaces.cli.workspace.install",
        record_install,
    )

    assert execute_install(make_args(_DEFAULTS, frozen=True)) == 0
    assert [(name, dry_run) for name, dry_run, _ in snapshots] == [
        ("default", True),
        ("test", True),
        ("default", False),
        ("test", False),
    ]
    assert all(data is snapshots[0][2] for _, _, data in snapshots)
    assert set(snapshots[0][2]._data["environments"]) == {"default", "test"}


def test_install_prevalidates_all_environments_before_mutation(
    pixi_workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
    write_stub_lockfile: Callable[[Path], None],
    replace_lockfile_install_plan,
) -> None:
    monkeypatch.chdir(pixi_workspace)
    write_stub_lockfile(pixi_workspace)
    calls: list[tuple[str, str]] = []

    def reject_second_preview(phase, ctx, name, kwargs) -> None:
        calls.append((name, phase))
        if name == "test" and phase == "prepare":
            raise CondaWorkspacesError("invalid test environment")

    replace_lockfile_install_plan(
        "conda_workspaces.cli.workspace.install",
        reject_second_preview,
        preflight_prefix_identity=(7, 11),
    )

    with pytest.raises(CondaWorkspacesError, match="invalid test environment"):
        execute_install(make_args(_DEFAULTS, frozen=True, force_reinstall=True))

    assert calls == [("default", "prepare"), ("test", "prepare")]


@pytest.mark.parametrize(
    "env_names", [[], ["default", "test"]], ids=["empty", "multiple"]
)
@pytest.mark.parametrize("prefix_option", ["prefix", "target_prefix_override"])
def test_install_from_lockfile_explicit_prefix_requires_one_environment(
    pixi_workspace: Path,
    rich_console: Console,
    env_names: list[str],
    prefix_option: str,
) -> None:
    config, ctx = workspace_context_from_args(
        make_args(_DEFAULTS, manifest_file=pixi_workspace / "pixi.toml")
    )

    with pytest.raises(CondaWorkspacesError, match="requires exactly one environment"):
        install_from_lockfile_all(
            ctx,
            config,
            env_names,
            console=rich_console,
            **{prefix_option: pixi_workspace / "custom-prefix"},
        )


def test_install_force_reinstall_rejects_explicit_prefix(
    pixi_workspace: Path,
    rich_console: Console,
) -> None:
    config, ctx = workspace_context_from_args(
        make_args(_DEFAULTS, manifest_file=pixi_workspace / "pixi.toml")
    )

    with pytest.raises(CondaWorkspacesError, match="explicit prefix"):
        install_from_lockfile_all(
            ctx,
            config,
            ["default"],
            console=rich_console,
            prefix=pixi_workspace / "custom-prefix",
            force_reinstall=True,
        )


def test_install_fetches_every_environment_before_mutation(
    pixi_workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(pixi_workspace)
    platforms = ("linux-64", "osx-arm64", "win-64")
    package_tables = "".join(f"      {platform}: []\n" for platform in platforms)
    (pixi_workspace / "conda.lock").write_text(
        "version: 1\n"
        "environments:\n"
        "  default:\n"
        "    channels: []\n"
        "    packages:\n"
        f"{package_tables}"
        "  test:\n"
        "    channels: []\n"
        "    packages:\n"
        f"{package_tables}"
        "packages: []\n",
        encoding="utf-8",
    )
    fetches: list[int] = []
    redactions: list[int] = []
    indexes: list[int] = []
    original_redact = CondaLockLoader.redact_data_urls
    original_index = CondaLockLoader.package_records_by_url_from_data

    def record_redaction(value: dict) -> dict:
        redactions.append(len(value["packages"]))
        return original_redact(value)

    def record_index(value: dict) -> dict:
        indexes.append(len(value["packages"]))
        return original_index(value)

    monkeypatch.setattr(
        CondaLockLoader, "redact_data_urls", staticmethod(record_redaction)
    )
    monkeypatch.setattr(
        CondaLockLoader, "package_records_by_url_from_data", staticmethod(record_index)
    )

    def fetch_records(urls):
        fetches.append(len(list(urls)))
        if len(fetches) == 2:
            raise RuntimeError("test package fetch failed")
        return []

    mutations: list[str] = []
    monkeypatch.setattr(
        "conda.misc.get_package_records_from_explicit",
        fetch_records,
    )
    monkeypatch.setattr(
        "conda.misc.install_explicit_packages",
        lambda **kwargs: mutations.append(kwargs["prefix"]),
    )

    with pytest.raises(RuntimeError, match="test package fetch failed"):
        execute_install(make_args(_DEFAULTS, frozen=True))

    assert fetches == [0, 0]
    assert redactions == [0]
    assert indexes == [0]
    assert mutations == []
    assert not (pixi_workspace / ".pixi" / "envs" / "default").exists()


def test_install_revalidates_guard_after_lock_snapshot(
    pixi_workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
    rich_console: Console,
    write_stub_lockfile: Callable[[Path], None],
    replace_lockfile_install_plan,
) -> None:
    monkeypatch.chdir(pixi_workspace)
    write_stub_lockfile(pixi_workspace)

    config, ctx = workspace_context_from_args(make_args(_DEFAULTS))
    changed = [False]
    original_read = (pixi_workspace / "conda.lock").read_bytes()

    def read_and_replace_generation(*args, **kwargs):
        changed[0] = True
        return original_read

    def validate_workspace() -> None:
        if changed[0]:
            raise CondaWorkspacesError("workspace root changed")

    monkeypatch.setattr(
        "conda_workspaces.cli.workspace.install.read_regular_file_bytes",
        read_and_replace_generation,
    )
    replace_lockfile_install_plan(
        "conda_workspaces.cli.workspace.install",
        lambda *args, **kwargs: pytest.fail("used an unguarded lock snapshot"),
    )

    with pytest.raises(CondaWorkspacesError, match="workspace root changed"):
        install_from_lockfile_all(
            ctx,
            config,
            list(config.environments),
            console=rich_console,
            validate_workspace=validate_workspace,
        )


@pytest.mark.parametrize(
    "mode",
    ["frozen", "locked", "current", "ci"],
    ids=["frozen", "locked", "up-to-date", "ci"],
)
@pytest.mark.parametrize(
    "force_reinstall",
    [False, True],
    ids=["ordinary", "force"],
)
def test_install_lockfile_paths_forward_dry_run(
    pixi_workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    write_stub_lockfile: Callable[[Path], None],
    mode: str,
    force_reinstall: bool,
    replace_lockfile_install_plan,
) -> None:
    monkeypatch.chdir(pixi_workspace)
    if mode == "ci":
        monkeypatch.setenv("CI", "true")
    else:
        monkeypatch.delenv("CI", raising=False)
    write_stub_lockfile(pixi_workspace)
    monkeypatch.setattr(
        "conda_workspaces.cli.workspace.install.lockfile_status",
        lambda ctx, config, *, platform=None: LockfileStatus(
            status=LockfileStatus.UP_TO_DATE
        ),
    )
    monkeypatch.setattr(
        "conda_workspaces.cli.workspace.install.check_lockfile_satisfiability",
        lambda config, data, platform: LockfileStatus(status=LockfileStatus.UP_TO_DATE),
    )
    calls: list[tuple[str, bool, bool]] = []

    def record_install(phase, ctx, name, kwargs) -> None:
        calls.append((name, phase == "prepare", kwargs["replace_existing"]))

    replace_lockfile_install_plan(
        "conda_workspaces.cli.workspace.install",
        record_install,
    )
    monkeypatch.setattr(
        "conda_workspaces.cli.workspace.install.sync_environments",
        lambda *args, **kwargs: pytest.fail("used the solver instead of the lockfile"),
    )
    kwargs = {mode: True} if mode in {"frozen", "locked"} else {}

    result = execute_install(
        make_args(
            _DEFAULTS,
            environment="default",
            dry_run=True,
            force_reinstall=force_reinstall,
            **kwargs,
        )
    )

    assert result == 0
    assert calls == [("default", True, force_reinstall)]
    assert "Would install" in capsys.readouterr().out


@pytest.mark.parametrize(
    "prefix_identity",
    [(7, 11), None],
    ids=["existing-prefix", "absent-prefix"],
)
def test_install_from_lockfile_all_force_reinstall(
    pixi_workspace: Path,
    rich_console: Console,
    write_stub_lockfile: Callable[[Path], None],
    prefix_identity: tuple[int, int] | None,
    replace_lockfile_install_plan,
) -> None:
    write_stub_lockfile(pixi_workspace)
    config, ctx = workspace_context_from_args(
        make_args(_DEFAULTS, manifest_file=pixi_workspace / "pixi.toml")
    )
    events: list[tuple[str, object]] = []

    def record_install(phase, ctx, name, kwargs) -> None:
        if phase == "prepare":
            events.append(("prepare", kwargs["replace_existing"]))
        elif phase == "remove":
            events.append(("remove", kwargs["expected_prefix_identity"]))
        else:
            events.append(("execute", None))

    replace_lockfile_install_plan(
        "conda_workspaces.cli.workspace.install",
        record_install,
        preflight_prefix_identity=prefix_identity,
    )

    assert (
        install_from_lockfile_all(
            ctx,
            config,
            ["default"],
            console=rich_console,
            force_reinstall=True,
        )
        == 0
    )

    expected = [("prepare", True)]
    if prefix_identity is not None:
        expected.append(("remove", prefix_identity))
    expected.append(("execute", None))
    assert events == expected


def test_install_locked_validates_freshness(
    pixi_workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """--locked fails when lockfile is older than the manifest."""
    monkeypatch.chdir(pixi_workspace)

    lock_file = pixi_workspace / "conda.lock"
    lock_file.write_text("version: 1\n", encoding="utf-8")
    time.sleep(0.05)

    manifest = pixi_workspace / "pixi.toml"
    manifest.write_text(manifest.read_text(encoding="utf-8"), encoding="utf-8")

    args = make_args(_DEFAULTS, locked=True)
    with pytest.raises(LockfileStaleError, match="use --frozen"):
        execute_install(args)


def test_install_default_uses_lockfile_when_satisfiable(
    pixi_workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
    write_stub_lockfile: Callable[[Path], None],
    replace_lockfile_install_plan,
) -> None:
    """Default install uses lockfile when it satisfies the manifest."""
    monkeypatch.chdir(pixi_workspace)
    write_stub_lockfile(pixi_workspace)

    monkeypatch.setattr(
        "conda_workspaces.cli.workspace.install.lockfile_status",
        lambda ctx, config, *, platform=None: LockfileStatus(
            status=LockfileStatus.UP_TO_DATE
        ),
    )
    monkeypatch.setattr(
        "conda_workspaces.cli.workspace.install.check_lockfile_satisfiability",
        lambda config, data, platform: LockfileStatus(status=LockfileStatus.UP_TO_DATE),
    )

    locked_calls: list[str] = []
    replace_lockfile_install_plan(
        "conda_workspaces.cli.workspace.install",
        lambda phase, ctx, name, kwargs: locked_calls.append(name),
    )

    sync_calls: list[str] = []
    replace_lockfile_install_plan(
        "conda_workspaces.cli.workspace.sync",
        lambda phase, ctx, name, kwargs: sync_calls.append(name),
    )
    monkeypatch.setattr(
        "conda_workspaces.cli.workspace.sync.render_lockfile",
        lambda ctx, resolved_envs, **kwargs: _RENDERED_LOCK,
    )
    monkeypatch.setattr(
        "conda_workspaces.cli.workspace.sync.write_lockfile",
        lambda ctx, content: None,
    )

    args = make_args(_DEFAULTS)
    result = execute_install(args)
    assert result == 0
    assert len(locked_calls) > 0
    assert len(sync_calls) == 0


def test_install_default_solves_when_not_satisfiable(
    pixi_workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
    replace_lockfile_install_plan,
) -> None:
    """Default install falls back to solve when lockfile is not satisfiable."""
    monkeypatch.chdir(pixi_workspace)
    monkeypatch.delenv("CI", raising=False)

    monkeypatch.setattr(
        "conda_workspaces.cli.workspace.install.lockfile_status",
        lambda ctx, config, *, platform=None: LockfileStatus(
            status=LockfileStatus.OUT_OF_DATE, reason="dep missing"
        ),
    )

    locked_calls: list[str] = []
    replace_lockfile_install_plan(
        "conda_workspaces.cli.workspace.install",
        lambda phase, ctx, name, kwargs: locked_calls.append(name),
    )

    sync_calls: list[str] = []
    replace_lockfile_install_plan(
        "conda_workspaces.cli.workspace.sync",
        lambda phase, ctx, name, kwargs: sync_calls.append(name),
    )
    monkeypatch.setattr(
        "conda_workspaces.cli.workspace.sync.render_lockfile",
        lambda ctx, resolved_envs, **kwargs: _RENDERED_LOCK,
    )
    monkeypatch.setattr(
        "conda_workspaces.cli.workspace.sync.write_lockfile",
        lambda ctx, content: None,
    )

    args = make_args(_DEFAULTS)
    result = execute_install(args)
    assert result == 0
    assert len(locked_calls) == 0
    assert len(sync_calls) > 0


def test_install_lockfile_reason_does_not_emit_terminal_controls(
    pixi_workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
    rich_console: Console,
    replace_lockfile_install_plan,
) -> None:
    monkeypatch.chdir(pixi_workspace)
    monkeypatch.delenv("CI", raising=False)
    reason = "[bold]\x1b]52;c;QUJD\x07\x9b31m"
    monkeypatch.setattr(
        "conda_workspaces.cli.workspace.install.lockfile_status",
        lambda ctx, config, *, platform=None: LockfileStatus(
            status=LockfileStatus.OUT_OF_DATE,
            reason=reason,
        ),
    )
    replace_lockfile_install_plan(
        "conda_workspaces.cli.workspace.sync",
        lambda phase, ctx, name, kwargs: None,
    )
    monkeypatch.setattr(
        "conda_workspaces.cli.workspace.sync.render_lockfile",
        lambda ctx, resolved_envs, **kwargs: _RENDERED_LOCK,
    )

    result = execute_install(
        make_args(_DEFAULTS, dry_run=True),
        console=rich_console,
    )

    assert result == 0
    output = rich_console.file.getvalue()
    assert "\x1b" not in output
    assert "\x07" not in output
    assert "\x9b" not in output
    assert r"\x1b" in output
    assert r"\x07" in output
    assert r"\x9b" in output
    assert "[bold]" in output


def test_install_no_lock_forces_solve(
    pixi_workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
    replace_lockfile_install_plan,
    replace_publication_writer,
) -> None:
    """--no-lock forces a full solve even when lockfile is satisfiable."""
    monkeypatch.chdir(pixi_workspace)

    sync_calls: list[str] = []
    events: list[str] = []
    replace_lockfile_install_plan(
        "conda_workspaces.cli.workspace.sync",
        lambda phase, ctx, name, kwargs: (
            sync_calls.append(name),
            events.append(f"{'preflight' if phase == 'prepare' else 'install'}-{name}"),
        ),
    )
    lock_calls: list[dict] = []
    write_calls: list[str] = []
    monkeypatch.setattr(
        "conda_workspaces.cli.workspace.sync.render_lockfile",
        lambda ctx, resolved_envs, **kwargs: (
            lock_calls.append(resolved_envs),
            events.append("render"),
            _RENDERED_LOCK,
        )[-1],
    )
    replace_publication_writer(
        lambda path, content, write: (
            write_calls.append(content),
            events.append("write"),
        ),
    )

    args = make_args(_DEFAULTS, environment="test", no_lock=True)
    result = execute_install(args)
    assert result == 0
    assert sync_calls == ["test", "test"]
    assert set(lock_calls[0]) == {"default", "test"}
    assert write_calls == [_RENDERED_LOCK]
    assert events == ["render", "preflight-test", "write", "install-test"]


def test_install_rejects_manifest_changed_during_lock_render(
    pixi_workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
    replace_lockfile_install_plan,
) -> None:
    monkeypatch.chdir(pixi_workspace)
    monkeypatch.delenv("CI", raising=False)
    manifest = pixi_workspace / "pixi.toml"
    lockfile = pixi_workspace / "conda.lock"
    installs: list[tuple[str, bool]] = []

    def render_and_change_manifest(*args: object, **kwargs: object) -> str:
        manifest.write_text(
            manifest.read_text(encoding="utf-8") + "\n# concurrent change\n",
            encoding="utf-8",
        )
        return _RENDERED_LOCK

    monkeypatch.setattr(
        "conda_workspaces.cli.workspace.sync.render_lockfile",
        render_and_change_manifest,
    )
    replace_lockfile_install_plan(
        "conda_workspaces.cli.workspace.sync",
        lambda phase, ctx, name, kwargs: installs.append((name, phase == "prepare")),
    )

    with pytest.raises(CondaWorkspacesError, match="manifest changed"):
        execute_install(make_args(_DEFAULTS, environment="default"))

    assert not lockfile.exists()
    assert installs == [("default", True)]


@pytest.mark.parametrize(
    ("has_lockfile", "satisfiable", "expected_error", "expected_locked"),
    [
        pytest.param(True, False, LockfileStaleError, False, id="unsatisfiable"),
        pytest.param(False, None, LockfileNotFoundError, False, id="missing"),
        pytest.param(True, True, None, True, id="satisfiable"),
    ],
)
def test_install_ci_mode(
    pixi_workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
    has_lockfile: bool,
    satisfiable: bool | None,
    expected_error: type[Exception] | None,
    expected_locked: bool,
    replace_lockfile_install_plan,
) -> None:
    monkeypatch.chdir(pixi_workspace)
    monkeypatch.setenv("CI", "true")

    if has_lockfile:
        (pixi_workspace / "conda.lock").write_text("version: 1\n", encoding="utf-8")

    def fake_lockfile_status(ctx, config, *, platform=None):
        if not has_lockfile:
            return LockfileStatus(status=LockfileStatus.MISSING)
        if satisfiable:
            return LockfileStatus(status=LockfileStatus.UP_TO_DATE)
        return LockfileStatus(status=LockfileStatus.OUT_OF_DATE, reason="dep missing")

    monkeypatch.setattr(
        "conda_workspaces.cli.workspace.install.lockfile_status",
        fake_lockfile_status,
    )
    monkeypatch.setattr(
        "conda_workspaces.cli.workspace.install.check_lockfile_satisfiability",
        lambda config, data, platform: LockfileStatus(
            status=(
                LockfileStatus.UP_TO_DATE if satisfiable else LockfileStatus.OUT_OF_DATE
            ),
            reason=None if satisfiable else "dep missing",
        ),
    )

    locked_calls: list[str] = []
    replace_lockfile_install_plan(
        "conda_workspaces.cli.workspace.install",
        lambda phase, ctx, name, kwargs: locked_calls.append(name),
    )

    args = make_args(_DEFAULTS)
    if expected_error is not None:
        with pytest.raises(expected_error):
            execute_install(args)
    else:
        result = execute_install(args)
        assert result == 0
        assert expected_locked == (len(locked_calls) > 0)
