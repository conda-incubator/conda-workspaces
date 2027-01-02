"""Handler for ``conda task run``."""

from __future__ import annotations

from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING

from conda.base.context import context
from conda.utils import quote_for_shell
from rich.console import Console
from rich.tree import Tree

from ...cache import is_cached, save_cache
from ...exceptions import (
    CondaWorkspacesError,
    EnvironmentNotFoundError,
    EnvironmentNotInstalledError,
    TaskExecutionError,
)
from ...graph import resolve_execution_order
from ...manifests import detect_and_parse_tasks
from ...models import Environment
from ...runner import SubprocessShell
from ...template import render, render_command, render_list
from .. import status

if TYPE_CHECKING:
    import argparse

    from ...models import Task


def _env_prefix_or_none(
    args: argparse.Namespace,
    env_name: str | None = None,
    *,
    required: bool = False,
) -> Path | None:
    """Resolve a workspace environment name to its installed prefix.

    When *required* is false, an absent workspace or prefix returns ``None``
    so the implicit default environment can fall back to the current shell.
    """
    if env_name is None:
        env_name = getattr(args, "environment", None)
    if env_name is None:
        return None
    try:
        from ...context import WorkspaceContext
        from ...manifests import detect_and_parse

        manifest_path = getattr(args, "file", None)
        _, config = detect_and_parse(manifest_path)
    except CondaWorkspacesError:
        if required:
            raise
        return None

    if env_name not in config.environments:
        if required:
            raise EnvironmentNotFoundError(env_name, list(config.environments))
        return None

    ctx = WorkspaceContext(config)
    if not ctx.env_exists(env_name):
        if required:
            raise EnvironmentNotInstalledError(env_name)
        return None

    return ctx.env_prefix(env_name)


def resolve_tasks_for_host(
    args: argparse.Namespace, tasks: dict[str, Task]
) -> dict[str, Task]:
    """Resolve *tasks* for the platform the selected environment uses here.

    Shared by ``conda task run`` and ``conda task list``. A workspace can give
    this machine's subdir another name, which target tables can refer to.
    Loading it is slow, so it is skipped when no task has a target table.
    """
    if not any(task.platforms for task in tasks.values()):
        return tasks
    platform = subdir = context.subdir
    try:
        from ...manifests import detect_and_parse
        from ...resolver import resolve_environment

        _, config = detect_and_parse(getattr(args, "file", None))
        environment = getattr(args, "environment", None) or Environment.DEFAULT_NAME
        platform = resolve_environment(config, environment).resolve_platform_name(
            subdir
        )
    except CondaWorkspacesError:
        pass  # No workspace, or one without this platform: tasks still run.
    return {
        name: task.resolve_for_platform(subdir, platform)
        for name, task in tasks.items()
    }


def execute_run(args: argparse.Namespace, *, console: Console | None = None) -> int:
    """Execute the ``conda task run`` subcommand."""
    if console is None:
        console = Console(highlight=False)

    task_file, tasks, user_only_names = detect_and_parse_tasks(
        file_path=getattr(args, "file", None)
    )
    is_user_only = user_only_names == set(tasks)
    task_base_dir = Path.cwd() if is_user_only else task_file.parent

    tasks = resolve_tasks_for_host(args, tasks)

    target_name = args.task_name
    skip_deps = getattr(args, "skip_deps", False)

    if target_name not in tasks:
        return _run_adhoc(args, target_name, task_file, console=console)

    order = resolve_execution_order(
        target_name,
        tasks,
        skip_deps=skip_deps,
    )
    for name in order:
        if tasks[name].target_only:
            targets = ", ".join(tasks[name].platforms or {})
            raise CondaWorkspacesError(
                f"Task '{name}' is not available on {context.subdir}.",
                hints=[f"It is only defined for: {targets}"],
            )

    dry_run = getattr(args, "dry_run", False)
    quiet = getattr(args, "quiet", False)
    verbose = getattr(args, "verbosity", 0) or 0
    user_env = getattr(args, "environment", None)
    conda_prefix = _env_prefix_or_none(args, required=user_env is not None)

    default_env_name = tasks[target_name].default_environment
    if default_env_name and user_env is None:
        conda_prefix = _env_prefix_or_none(args, default_env_name, required=True)
    elif user_env is None and conda_prefix is None:
        conda_prefix = _env_prefix_or_none(args, "default")

    task_environments: dict[str, str] = {}
    for owner_name in order:
        for dependency in tasks[owner_name].depends_on:
            if dependency.task not in order or dependency.environment is None:
                continue
            if tasks[dependency.task].is_alias:
                raise CondaWorkspacesError(
                    f"Task '{owner_name}' cannot select environment "
                    f"'{dependency.environment}' for alias task "
                    f"'{dependency.task}' because aliases have no command.",
                    hints=[
                        (
                            "Set the environment on each executable dependency of "
                            f"'{dependency.task}' instead."
                        )
                    ],
                )
            selected = task_environments.get(dependency.task)
            if selected is not None and selected != dependency.environment:
                raise CondaWorkspacesError(
                    f"Task '{dependency.task}' is selected with conflicting "
                    f"environments '{selected}' and '{dependency.environment}'."
                )
            task_environments[dependency.task] = dependency.environment

    for name in order:
        if name == target_name:
            continue
        default_environment = tasks[name].default_environment
        if tasks[name].is_alias and default_environment is not None:
            raise CondaWorkspacesError(
                f"Alias task '{name}' cannot use default-environment when "
                "it is another task's dependency because aliases have no "
                "command.",
                hints=[
                    (
                        "Set default-environment on each executable dependency "
                        f"of '{name}' instead."
                    )
                ],
            )
        if (
            user_env is None
            and name not in task_environments
            and default_environment is not None
        ):
            task_environments[name] = default_environment

    task_prefixes = {
        name: _env_prefix_or_none(args, env_name, required=True)
        for name, env_name in task_environments.items()
    }

    task_args = {target_name: tasks[target_name].resolve_args(args.task_args)}
    # Dependents come first, so a task's arguments are final before it passes any on.
    for name in reversed(order):
        if name not in task_args:
            task_args[name] = tasks[name].resolve_args([])
        for dependency in tasks[name].depends_on:
            if dependency.task not in order or not dependency.args:
                continue
            render_value = partial(
                render,
                manifest_path=task_file,
                task_args=task_args[name],
                target_prefix=task_prefixes.get(dependency.task, conda_prefix),
            )
            passed = tasks[dependency.task].resolve_args(
                [
                    {key: render_value(value) for key, value in item.items()}
                    if isinstance(item, dict)
                    else render_value(item)
                    for item in dependency.args
                ]
            )
            selected = task_args.setdefault(dependency.task, passed)
            if selected != passed:
                raise CondaWorkspacesError(
                    f"Task '{dependency.task}' is selected with conflicting "
                    f"arguments {selected} and {passed}."
                )

    if dry_run:
        return _execute_dry_run(
            order,
            tasks,
            target_name,
            task_args,
            task_file,
            conda_prefix,
            task_prefixes,
            quiet=quiet,
            console=console,
        )

    # Conda prints errors as JSON, so there can't be anything else on stdout.
    quiet = quiet or context.json
    has_deps = len(order) > 1 or tasks[target_name].is_alias
    shell = SubprocessShell()
    task_count = 0

    for name in order:
        task = tasks[name]

        if task.is_alias:
            continue

        task_prefix = task_prefixes.get(name, conda_prefix)
        current_args = task_args[name]

        cmd = task.cmd
        if cmd is None:
            continue

        if isinstance(cmd, list):
            cmd = [
                render(
                    item,
                    manifest_path=task_file,
                    task_args=current_args,
                    target_prefix=task_prefix,
                )
                for item in cmd
            ]
            display_cmd = quote_for_shell(*cmd)
        else:
            cmd = render_command(
                cmd,
                manifest_path=task_file,
                task_args=current_args,
                target_prefix=task_prefix,
            )
            display_cmd = cmd

        task_env = {
            k: render(
                v,
                manifest_path=task_file,
                task_args=current_args,
                target_prefix=task_prefix,
            )
            for k, v in task.env.items()
        }

        # --cwd is relative to the caller, a task's own cwd to its task file (as pixi).
        cwd = Path(getattr(args, "cwd", None) or task_base_dir / (task.cwd or "."))
        clean_env = getattr(args, "clean_env", False) or task.clean_env

        rendered_inputs = render_list(
            task.inputs,
            manifest_path=task_file,
            task_args=current_args,
            target_prefix=task_prefix,
        )
        rendered_outputs = render_list(
            task.outputs,
            manifest_path=task_file,
            task_args=current_args,
            target_prefix=task_prefix,
        )
        cache_prefix = task_prefix
        if cache_prefix is None and (rendered_inputs or rendered_outputs):
            cache_prefix = Path(context.target_prefix)

        if rendered_inputs or rendered_outputs:
            if is_cached(
                task_base_dir,
                name,
                cmd,
                task_env,
                rendered_inputs,
                rendered_outputs,
                cwd,
                conda_prefix=cache_prefix,
            ):
                if not quiet:
                    status.message(
                        console,
                        "Skipped",
                        "task",
                        name,
                        style="bold yellow",
                        suffix="cached",
                    )
                continue

        if has_deps and not quiet:
            if task_count > 0:
                console.print()
            status.message(
                console,
                "Running",
                "task",
                name,
                style="bold blue",
                ellipsis=True,
                detail=display_cmd if verbose else None,
            )
        task_count += 1

        if has_deps and verbose and (rendered_inputs or rendered_outputs):
            if rendered_inputs:
                console.print(
                    f"  [dim]inputs: {status.escape_for_console(rendered_inputs)}[/dim]"
                )
            if rendered_outputs:
                console.print(
                    "  [dim]outputs: "
                    f"{status.escape_for_console(rendered_outputs)}[/dim]"
                )

        try:
            exit_code = shell.run(
                cmd,
                task_env,
                cwd,
                conda_prefix=task_prefix,
                clean_env=clean_env,
            )
        except OSError as exc:
            message = f"Cannot start task '{name}': {exc}"
            if not exc.filename:  # Windows doesn't say which one is missing.
                program = isinstance(cmd, list) and cwd.is_dir()
                message += f": '{cmd[0] if program else cwd}'"
            raise CondaWorkspacesError(message) from exc

        if exit_code != 0:
            if has_deps and not quiet:
                status.message(
                    console,
                    "Failed",
                    "task",
                    name,
                    style="bold yellow",
                )
            raise TaskExecutionError(name, exit_code)

        if has_deps and not quiet:
            status.message(console, "Finished", "task", name)

        if rendered_inputs or rendered_outputs:
            save_cache(
                task_base_dir,
                name,
                cmd,
                task_env,
                rendered_inputs,
                rendered_outputs,
                cwd,
                conda_prefix=cache_prefix,
            )

    if has_deps and not quiet and tasks[target_name].is_alias:
        status.message(console, "Finished", "task", target_name)

    return 0


def _execute_dry_run(
    order: list[str],
    tasks: dict[str, Task],
    target_name: str,
    task_args: dict[str, dict[str, str]],
    task_file: Path,
    conda_prefix: Path | None,
    task_prefixes: dict[str, Path | None],
    *,
    quiet: bool,
    console: Console,
) -> int:
    """Render commands and display a static Rich Tree for dry-run."""
    rendered_cmds: dict[str, str] = {}
    for name in order:
        task = tasks[name]
        if task.is_alias:
            continue

        task_prefix = task_prefixes.get(name, conda_prefix)
        current_args = task_args[name]

        cmd = task.cmd
        if cmd is None:
            continue
        if isinstance(cmd, list):
            rendered_cmds[name] = quote_for_shell(
                *(
                    render(
                        item,
                        manifest_path=task_file,
                        task_args=current_args,
                        target_prefix=task_prefix,
                    )
                    for item in cmd
                )
            )
        else:
            rendered_cmds[name] = render_command(
                cmd,
                manifest_path=task_file,
                task_args=current_args,
                target_prefix=task_prefix,
            )

    if quiet:
        return 0

    tree = Tree("", hide_root=True)
    shown: set[str] = set()
    pending = [(tree, target_name)]
    while pending:
        parent, name = pending.pop()
        if name in shown:
            label = status.message_label("Would run", "task", name)
            parent.add(f"{label} [dim](already shown)[/dim]")
            continue
        shown.add(name)
        node = parent.add(
            status.message_label(
                "Would run", "task", name, detail=rendered_cmds.get(name)
            )
        )
        pending.extend(
            (node, d.task) for d in reversed(tasks[name].depends_on) if d.task in order
        )
    console.print(tree)
    return 0


def _run_adhoc(
    args: argparse.Namespace,
    cmd_name: str,
    task_file: Path,
    *,
    console: Console,
) -> int:
    """Run an ad-hoc shell command (not a named task)."""
    task_args = list(getattr(args, "task_args", []))
    full_cmd = " ".join([cmd_name, *task_args])

    user_env = getattr(args, "environment", None)
    conda_prefix = _env_prefix_or_none(args, required=user_env is not None)
    if conda_prefix is None and user_env is None:
        conda_prefix = _env_prefix_or_none(args, "default")

    templated = getattr(args, "templated", False)
    if templated:
        full_cmd = render(
            full_cmd,
            manifest_path=task_file,
            target_prefix=conda_prefix,
        )

    dry_run = getattr(args, "dry_run", False)

    if dry_run:
        if not getattr(args, "quiet", False):
            console.print(
                "[bold yellow]Would run[/bold yellow] "
                f"[dim]{status.escape_for_console(full_cmd)}[/dim]"
            )
        return 0

    shell = SubprocessShell()
    cwd = Path(getattr(args, "cwd", None) or Path.cwd())
    exit_code = shell.run(
        full_cmd,
        {},
        cwd,
        conda_prefix=conda_prefix,
    )

    if exit_code != 0:
        raise TaskExecutionError(cmd_name, exit_code)

    return 0
