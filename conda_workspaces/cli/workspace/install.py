"""``conda workspace install`` — create or update workspace environments."""

from __future__ import annotations

from contextlib import nullcontext
from pathlib import Path
from typing import TYPE_CHECKING

from rich.console import Console

from ...context import isolated_package_cache
from ...exceptions import (
    CondaWorkspacesError,
    LockfileNotFoundError,
    LockfileStaleError,
    PlatformError,
)
from ...lockfile import (
    MAX_LOCKFILE_BYTES,
    CondaLockLoader,
    LockfileInstallPlan,
    check_lockfile_satisfiability,
    load_lockfile_data,
    lockfile_path,
    lockfile_status,
)
from ...models import LockfileStatus
from ...paths import read_regular_file_bytes
from ...publication import WorkspacePublication
from ...resolver import resolve_all_environments, resolve_environment
from .. import status
from . import workspace_context_from_args
from .sync import sync_environments

if TYPE_CHECKING:
    import argparse
    from collections.abc import Callable

    from ...context import WorkspaceContext
    from ...models import WorkspaceConfig


def execute_install(args: argparse.Namespace, *, console: Console | None = None) -> int:
    """Install (create/update) workspace environments."""
    if console is None:
        console = Console(highlight=False)
    requested_manifest_path = getattr(args, "manifest_file", None)
    if requested_manifest_path is not None:
        WorkspacePublication.validate_manifest_path(Path(requested_manifest_path))
    config, ctx = workspace_context_from_args(args, for_mutation=True)

    env_name = getattr(args, "environment", None)
    force = getattr(args, "force_reinstall", False)
    dry_run = getattr(args, "dry_run", False)
    locked = getattr(args, "locked", False)
    frozen = getattr(args, "frozen", False)
    no_lock = getattr(args, "no_lock", False)
    platform = getattr(args, "platform", None)
    download_only = getattr(args, "download_only", False)
    prefix_arg = getattr(args, "prefix", None)
    prefix = Path(prefix_arg) if prefix_arg is not None else None
    selected_lock = platform is not None or download_only or prefix is not None
    if selected_lock and not (locked or frozen):
        raise CondaWorkspacesError(
            "--platform, --prefix, and --download-only require --locked or --frozen."
        )
    if no_lock and selected_lock:
        raise CondaWorkspacesError(
            "--platform, --prefix, and --download-only "
            "cannot be combined with --no-lock."
        )
    target_prefix_override = getattr(args, "target_prefix_override", None)
    if (prefix is not None or target_prefix_override is not None) and not env_name:
        raise CondaWorkspacesError(
            "Explicit prefix installation requires an environment name.",
            hints=["Pass -e/--environment with --prefix."],
        )
    env_names = [env_name] if env_name else list(config.environments)
    if not frozen:
        target_platform = platform or ctx.platform
        resolved_envs = (
            {env_name: resolve_environment(config, env_name)}
            if env_name
            else resolve_all_environments(config)
        )
        env_names = []
        for name, resolved in resolved_envs.items():
            try:
                resolved.target_platforms(
                    requested=(target_platform,), fallback=target_platform
                )
            except PlatformError as exc:
                if env_name or platform is not None:
                    raise CondaWorkspacesError(
                        f"Environment '{name}' is not available on platform "
                        f"'{target_platform}'.",
                        hints=exc.hints,
                    ) from exc
                status.message(
                    console,
                    "Skipping",
                    "environment",
                    name,
                    style="bold yellow",
                    detail=f"not available on {target_platform}",
                )
            else:
                env_names.append(name)
        if not env_names:
            platform_error = PlatformError(
                target_platform,
                sorted(
                    {
                        target
                        for env in resolved_envs.values()
                        for target in env.platforms
                    }
                ),
            )
            raise CondaWorkspacesError(
                f"No workspace environments support platform '{target_platform}'.",
                hints=platform_error.hints,
            )
    WorkspacePublication.validate_manifest_path(Path(config.manifest_path))
    publication = (
        None
        if dry_run or download_only
        else WorkspacePublication.from_current_manifest(ctx, "install")
    )
    validate_workspace = (
        publication.validate_manifest_generation if publication is not None else None
    )
    read_lockfile = publication.read_lockfile_bytes if publication is not None else None

    use_lockfile = frozen
    if not frozen:
        strict = locked or (ctx.is_ci and not no_lock)
        if strict or not no_lock:
            lock = lockfile_status(ctx, config, platform=platform)
            if strict:
                if lock.status == LockfileStatus.MISSING:
                    raise LockfileNotFoundError("(all)", lockfile_path(ctx))
                if lock.status == LockfileStatus.OUT_OF_DATE:
                    raise LockfileStaleError(
                        Path(config.manifest_path),
                        lockfile_path(ctx),
                        reason=lock.reason,
                        frozen_hint=True,
                    )
                use_lockfile = True
            elif lock.status == LockfileStatus.UP_TO_DATE:
                use_lockfile = True
            elif lock.status == LockfileStatus.OUT_OF_DATE:
                console.print(
                    f"[bold yellow]Lockfile out of date[/bold yellow]:"
                    f" {status.escape_for_console(lock.reason)}."
                    " Re-solving environments."
                )

    publication_guard = (
        publication.guard() if publication is not None else nullcontext()
    )
    with publication_guard:
        if use_lockfile:
            return install_from_lockfile_all(
                ctx,
                config,
                env_names,
                console=console,
                prefix=prefix,
                target_prefix_override=target_prefix_override,
                dry_run=dry_run,
                platform=platform,
                download_only=download_only,
                force_reinstall=force,
                validate_current=not frozen,
                use_locked_platform=frozen and platform is None,
                skip_unavailable=frozen and env_name is None and platform is None,
                validate_workspace=validate_workspace,
                read_lockfile=read_lockfile,
            )

        sync_environments(
            config,
            ctx,
            env_names,
            force_reinstall=force,
            dry_run=dry_run,
            publish_lockfile=(
                publication.publish_lockfile if publication is not None else None
            ),
            validate_workspace=validate_workspace,
            console=console,
        )
    return 0


def install_from_lockfile_all(
    ctx: WorkspaceContext,
    config: WorkspaceConfig,
    env_names: list[str],
    *,
    console: Console,
    prefix: Path | None = None,
    target_prefix_override: str | Path | None = None,
    dry_run: bool = False,
    platform: str | None = None,
    download_only: bool = False,
    force_reinstall: bool = False,
    validate_current: bool = False,
    use_locked_platform: bool = False,
    skip_unavailable: bool = False,
    validate_workspace: Callable[[], None] | None = None,
    read_lockfile: Callable[[], bytes] | None = None,
) -> int:
    """Install environments from existing lockfiles (no solving)."""
    if (prefix is not None or target_prefix_override is not None) and len(
        env_names
    ) != 1:
        raise CondaWorkspacesError(
            "An explicit prefix requires exactly one environment."
        )
    if force_reinstall and prefix is not None:
        raise CondaWorkspacesError(
            "Force reinstall cannot be combined with an explicit prefix."
        )

    path = lockfile_path(ctx)
    try:
        if validate_workspace is not None:
            validate_workspace()
        lockfile_data = load_lockfile_data(
            read_lockfile()
            if read_lockfile is not None
            else read_regular_file_bytes(
                path,
                maximum_bytes=MAX_LOCKFILE_BYTES,
                label="workspace lockfile",
            )
        )
        if validate_workspace is not None:
            validate_workspace()
    except (OSError, ValueError) as exc:
        raise LockfileNotFoundError("(all)", path) from exc
    if validate_current:
        current = check_lockfile_satisfiability(
            config, lockfile_data, platform or ctx.platform
        )
        if current.status != LockfileStatus.UP_TO_DATE:
            raise LockfileStaleError(
                Path(config.manifest_path),
                path,
                reason=current.reason,
                frozen_hint=True,
            )
    lockfile_loader = CondaLockLoader(path, data=lockfile_data)
    with isolated_package_cache(dry_run):
        plans = []
        available_platforms: set[str] = set()
        for name in env_names:
            try:
                plan = LockfileInstallPlan.prepare(
                    ctx,
                    name,
                    prefix=prefix,
                    platform=platform,
                    target_prefix_override=target_prefix_override,
                    lockfile_loader=lockfile_loader,
                    replace_existing=force_reinstall,
                    use_locked_platform=use_locked_platform,
                    validate_workspace=validate_workspace,
                )
            except PlatformError as exc:
                if not skip_unavailable or platform is not None:
                    raise CondaWorkspacesError(
                        f"Environment '{name}' is not available on platform "
                        f"'{platform or ctx.platform}'.",
                        hints=exc.hints,
                    ) from exc
                available_platforms.update(exc.available)
                status.message(
                    console,
                    "Skipping",
                    "environment",
                    name,
                    style="bold yellow",
                    detail=f"not available on {ctx.platform}",
                )
            else:
                plans.append((name, plan))
        if not plans:
            platform_error = PlatformError(ctx.platform, sorted(available_platforms))
            raise CondaWorkspacesError(
                f"No workspace environments support platform '{ctx.platform}'.",
                hints=platform_error.hints,
            )
        for index, (name, plan) in enumerate(plans):
            if index > 0:
                console.print()
            status.message(
                console,
                "Downloading packages for" if download_only else "Installing",
                "environment",
                name,
                style="bold blue",
                ellipsis=True,
            )
            if not dry_run and not download_only:
                if force_reinstall:
                    plan.remove_preflight_prefix(ctx)
                plan.execute()
            if download_only:
                verb = (
                    "Would download packages for"
                    if dry_run
                    else "Downloaded packages for"
                )
            else:
                verb = "Would install" if dry_run else "Installed"
            status.message(
                console,
                verb,
                "environment",
                name,
            )

    return 0
