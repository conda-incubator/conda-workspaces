"""``conda workspace lock`` — solve and generate lockfiles."""

from __future__ import annotations

import hashlib
from contextlib import nullcontext
from pathlib import Path
from typing import TYPE_CHECKING

from conda.exceptions import CondaValueError
from rich.console import Console

from ...exceptions import CondaWorkspacesError, EnvironmentNotFoundError
from ...lockfile import (
    MAX_LOCKFILE_BYTES,
    generate_lockfile,
    lockfile_changes,
    lockfile_path,
    merge_lockfiles,
)
from ...manifests.base import MAX_MANIFEST_BYTES
from ...models import LockfileStatus
from ...paths import output_paths_collide, read_regular_file_bytes
from ...publication import WorkspacePublication
from ...resolver import known_platforms, resolve_all_environments, resolve_environment
from .. import status
from . import workspace_context_from_args

if TYPE_CHECKING:
    import argparse

    from ...exceptions import SolveError


def execute_lock(args: argparse.Namespace, *, console: Console | None = None) -> int:
    """Solve workspace environments and write ``conda.lock``."""
    if console is None:
        console = Console(highlight=False)
    requested_manifest_path = getattr(args, "manifest_file", None)
    if requested_manifest_path is not None:
        WorkspacePublication.validate_manifest_path(Path(requested_manifest_path))
    config, ctx = workspace_context_from_args(args, for_mutation=True)

    env_name = getattr(args, "environment", None)
    requested_platforms: list[str] | None = getattr(args, "platform", None) or None
    skip_unsolvable: bool = bool(getattr(args, "skip_unsolvable", False))
    merge_patterns: list[str] | None = getattr(args, "merge", None) or None
    expect_manifest: str | None = getattr(args, "expect_manifest", None)
    expect_lock: str | None = getattr(args, "expect_lock", None)
    output_path: Path | None = getattr(args, "output", None)
    dry_run: bool = bool(getattr(args, "dry_run", False))
    WorkspacePublication.validate_manifest_path(Path(config.manifest_path))
    publication = (
        None if dry_run else WorkspacePublication.from_current_manifest(ctx, "lock")
    )

    rendered: list[str] = []

    def finish(path: Path) -> int:
        label = f"[bold]{status.escape_for_console(path.name)}[/bold]"
        if not dry_run:
            console.print(f"[bold cyan]Updated[/bold cyan] {label}")
            return 0
        changes = lockfile_changes(path, rendered[0])
        args.json_result = {"up_to_date": changes is None, "changes": changes or []}
        if changes is None:
            console.print(f"{label} is up to date")
            return 0
        console.print(f"[bold cyan]Would update[/bold cyan] {label}")
        for change in changes:
            old, new = change["old"], change["new"]
            sign = "+" if old is None else "-" if new is None else "~"
            packages = " -> ".join(
                f"{package['version']} {package['build']} ({package['channel']})"
                for package in (old, new)
                if package is not None
            )
            line = (
                f"{change['environment']} on {change['platform']}:"
                f" {sign} {change['name']} {packages}"
            )
            console.print(f"  {status.escape_for_console(line)}", soft_wrap=True)
        return 0

    if merge_patterns:
        if env_name or requested_platforms or skip_unsolvable or output_path:
            raise CondaValueError(
                "--merge cannot be combined with --environment, --platform,"
                " --skip-unsolvable, or --output."
            )
        # Expand --merge values (plain paths or glob patterns) relative
        # to the current working directory, deduplicating while
        # preserving first-seen order so the merged output stays stable
        # when a user passes overlapping globs.
        cwd = Path.cwd()
        fragments: list[Path] = []
        seen: set[Path] = set()
        for pattern in merge_patterns:
            raw = Path(pattern)
            if any(ch in pattern for ch in "*?["):
                if raw.is_absolute():
                    anchor = Path(raw.anchor)
                    matches = sorted(anchor.glob(str(raw.relative_to(raw.anchor))))
                else:
                    matches = sorted(cwd.glob(pattern))
            else:
                matches = [raw if raw.is_absolute() else cwd / raw]
            for match in matches:
                resolved = match.resolve()
                if resolved not in seen:
                    seen.add(resolved)
                    fragments.append(match)
        if not fragments:
            raise CondaValueError(
                "--merge matched no files; check the pattern and try again."
            )
        console.print(
            "[bold blue]Merging[/bold blue]"
            f" [bold]{len(fragments)}[/bold] lockfile fragment"
            f"{'s' if len(fragments) != 1 else ''}"
            "[dim]...[/dim]"
        )
        for fragment in fragments:
            console.print(f"  [dim]<-[/dim] {status.escape_for_console(fragment)}")
        publication_guard = (
            publication.guard() if publication is not None else nullcontext()
        )
        with publication_guard:
            for path, maximum_bytes, expected in (
                (Path(config.manifest_path), MAX_MANIFEST_BYTES, expect_manifest),
                (lockfile_path(ctx), MAX_LOCKFILE_BYTES, expect_lock),
            ):
                if expected is None:
                    continue
                actual = (
                    hashlib.sha256(
                        read_regular_file_bytes(
                            path, maximum_bytes=maximum_bytes, label=path.name
                        )
                    ).hexdigest()
                    if path.exists()
                    else LockfileStatus.MISSING
                )
                if actual != expected.lower():
                    raise CondaWorkspacesError(
                        f"{path.name} changed since the review."
                        f" Expected {expected}, found {actual}.",
                        hints=["Review the new state, then run the merge again."],
                    )
            merge_lockfiles(
                fragments,
                ctx,
                dry_run=dry_run,
                publish_lockfile=(
                    publication.publish_lockfile
                    if publication is not None
                    else rendered.append
                ),
            )
        return finish(lockfile_path(ctx))

    if expect_manifest is not None or expect_lock is not None:
        raise CondaValueError("--expect-manifest and --expect-lock require --merge.")

    if output_path is None and (env_name or requested_platforms or skip_unsolvable):
        raise CondaValueError(
            "--output is required with --environment, --platform, or --skip-unsolvable."
        )

    if env_name:
        if env_name not in config.environments:
            raise EnvironmentNotFoundError(
                env_name,
                list(config.environments.keys()),
            )
        resolved = resolve_environment(config, env_name)
        resolved_envs = {env_name: resolved}
    else:
        resolved_envs = resolve_all_environments(config)

    platforms: tuple[str, ...] | None = None
    if requested_platforms:
        # Catch --platform typos (e.g. "lixux-64") before the solver
        # burns any time. An environment filter narrows validation to
        # that environment. Otherwise use the full workspace + feature
        # set surfaced via resolved_envs.
        known = (
            set(resolved_envs[env_name].platforms)
            if env_name
            else known_platforms(config, resolved_envs.values())
        )
        resolved_platforms: list[str] = []
        for platform in requested_platforms:
            resolved_platform = config.resolve_platform_name(platform, sorted(known))
            if resolved_platform not in resolved_platforms:
                resolved_platforms.append(resolved_platform)
        platforms = tuple(resolved_platforms)

    def _progress(env: str, platform: str) -> None:
        console.print(
            "[bold blue]Locking[/bold blue] "
            f"[bold]{status.escape_for_console(env)}[/bold] for "
            f"[bold]{status.escape_for_console(platform)}[/bold][dim]...[/dim]"
        )

    def _on_skip(env: str, platform: str, exc: SolveError) -> None:
        reason = status.escape_for_console(exc.reason.rstrip(), preserve_newlines=True)
        console.print(
            "[bold yellow]Skipping[/bold yellow] "
            f"[bold]{status.escape_for_console(env)}[/bold] on "
            f"[bold]{status.escape_for_console(platform)}[/bold][dim]:[/dim] "
            + reason.replace("\n", "\n  ")
        )

    updating_label = output_path.name if output_path is not None else "conda.lock"
    console.print(
        "[bold blue]Updating[/bold blue] "
        f"[bold]{status.escape_for_console(updating_label)}[/bold][dim]...[/dim]"
    )
    canonical_path = lockfile_path(ctx)
    path_equal = output_path is None or output_path.resolve(
        strict=False
    ) == canonical_path.resolve(strict=False)
    if (
        output_path is not None
        and not path_equal
        and output_paths_collide(output_path, canonical_path)
    ):
        raise CondaValueError(
            "--output cannot be a hardlink alias of the workspace conda.lock."
        )
    canonical_output = path_equal
    publication_guard = (
        publication.guard()
        if publication is not None and canonical_output
        else nullcontext()
    )
    with publication_guard:
        generate_lockfile(
            ctx,
            resolved_envs,
            config=config,
            platforms=platforms,
            progress=_progress,
            skip_unsolvable=skip_unsolvable,
            on_skip=_on_skip if skip_unsolvable else None,
            output_path=output_path,
            dry_run=dry_run,
            publish_lockfile=(
                rendered.append
                if publication is None
                else publication.publish_lockfile
                if canonical_output
                else None
            ),
        )
    return finish(output_path if output_path is not None else canonical_path)
