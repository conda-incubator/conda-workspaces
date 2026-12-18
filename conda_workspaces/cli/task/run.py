"""Handler for ``conda task run``."""

from __future__ import annotations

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


def _resolve_task_args(task: Task, cli_args: list[str]) -> dict[str, str]:
    """Map positional CLI arguments to named task arguments."""
    result: dict[str, str] = {}
    for i, task_arg in enumerate(task.args):
        if i < len(cli_args):
            value = cli_args[i]
            if task_arg.choices and value not in task_arg.choices:
                raise CondaWorkspacesError(
                    f"Invalid value '{value}' for argument '{task_arg.name}' "
                    f"in task '{task.name}'. "
                    f"Choices: {', '.join(task_arg.choices)}"
                )
            result[task_arg.name] = value
        elif task_arg.default is not None:
            result[task_arg.name] = task_arg.default
        else:
            raise CondaWorkspacesError(
                f"Missing required argument '{task_arg.name}' for task '{task.name}'"
            )
    return result


def _build_dry_run_tree(
    target_name: str,
    tasks: dict[str, Task],
    rendered_cmds: dict[str, str],
) -> Tree:
    """Build a Rich Tree, expanding each task's dependencies once."""

    def _label(name: str, *, include_command: bool = True) -> str:
        return status.message_label(
            "Would run",
            "task",
            name,
            detail=rendered_cmds.get(name) if include_command else None,
        )

    tree = Tree(_label(target_name))
    expanded = {target_name}
    pending = [(tree, iter(tasks[target_name].depends_on))]
    while pending:
        parent, dependencies = pending[-1]
        dependency = next(dependencies, None)
        if dependency is None:
            pending.pop()
            continue
        name = dependency.task
        if name in expanded:
            label = _label(name, include_command=False)
            parent.add(f"{label} [dim](already shown)[/dim]")
            continue
        child = parent.add(_label(name))
        expanded.add(name)
        pending.append((child, iter(tasks[name].depends_on)))
    return tree


def execute_run(args: argparse.Namespace, *, console: Console | None = None) -> int:
    """Execute the ``conda task run`` subcommand."""
    if console is None:
        console = Console(highlight=False)

    task_file, tasks, user_only_names = detect_and_parse_tasks(
        file_path=getattr(args, "file", None)
    )
    is_user_only = user_only_names == set(tasks)
    task_base_dir = Path.cwd() if is_user_only else task_file.parent

    subdir = context.subdir
    tasks = {name: t.resolve_for_platform(subdir) for name, t in tasks.items()}

    target_name = args.task_name
    skip_deps = getattr(args, "skip_deps", False)

    if target_name not in tasks:
        return _run_adhoc(args, target_name, task_file, console=console)

    order = resolve_execution_order(
        target_name,
        tasks,
        skip_deps=skip_deps,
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

    task_args = _resolve_task_args(tasks[target_name], args.task_args)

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

    has_deps = len(order) > 1 or tasks[target_name].is_alias
    shell = SubprocessShell()
    task_count = 0

    for name in order:
        task = tasks[name]

        if task.is_alias:
            continue

        task_prefix = task_prefixes.get(name, conda_prefix)

        if name == target_name:
            current_args = task_args
        else:
            dep_info = next(
                (d for d in tasks[target_name].depends_on if d.task == name),
                None,
            )
            current_args = {}
            if dep_info and dep_info.args:
                for i, da in enumerate(dep_info.args):
                    if isinstance(da, dict):
                        current_args.update(
                            {
                                key: render(
                                    value,
                                    manifest_path=task_file,
                                    task_args=task_args,
                                    target_prefix=task_prefix,
                                )
                                for key, value in da.items()
                            }
                        )
                    elif i < len(task.args):
                        current_args[task.args[i].name] = render(
                            da,
                            manifest_path=task_file,
                            task_args=task_args,
                            target_prefix=task_prefix,
                        )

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

        exit_code = shell.run(
            cmd,
            task_env,
            cwd,
            conda_prefix=task_prefix,
            clean_env=clean_env,
        )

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
    task_args: dict[str, str],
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

        if name == target_name:
            current_args = task_args
        else:
            dep_info = next(
                (d for d in tasks[target_name].depends_on if d.task == name),
                None,
            )
            current_args = {}
            if dep_info and dep_info.args:
                for i, da in enumerate(dep_info.args):
                    if isinstance(da, dict):
                        current_args.update(
                            {
                                key: render(
                                    value,
                                    manifest_path=task_file,
                                    task_args=task_args,
                                    target_prefix=task_prefix,
                                )
                                for key, value in da.items()
                            }
                        )
                    elif i < len(task.args):
                        current_args[task.args[i].name] = render(
                            da,
                            manifest_path=task_file,
                            task_args=task_args,
                            target_prefix=task_prefix,
                        )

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

    if not quiet:
        tree = _build_dry_run_tree(target_name, tasks, rendered_cmds)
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
