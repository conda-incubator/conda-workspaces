"""Execution order for tasks and their dependencies."""

from __future__ import annotations

from typing import TYPE_CHECKING

from .exceptions import (
    CondaWorkspacesError,
    CyclicDependencyError,
    TaskNotFoundError,
)

if TYPE_CHECKING:
    from .models import Task


def resolve_execution_order(
    target: str,
    tasks: dict[str, Task],
    *,
    skip_deps: bool = False,
) -> list[str]:
    """Return task names in the order they should execute to run *target*.

    Dependencies run in the order they are listed, each one right after
    its own dependencies. Only the transitive closure of *target*'s
    dependencies is included -- unrelated tasks are omitted.

    Raises ``TaskNotFoundError`` if *target* or any dependency is missing.
    Raises ``CyclicDependencyError`` if the dependency graph has a cycle.
    """
    if target not in tasks:
        raise TaskNotFoundError(target, list(tasks.keys()))

    if skip_deps:
        return [target]

    order: list[str] = []
    pending = {target: iter(tasks[target].depends_on)}
    while pending:
        name = next(reversed(pending))
        dependency = next(pending[name], None)
        if dependency is None:
            del pending[name]
            order.append(name)
        elif dependency.task in pending:
            path = [*pending, dependency.task]
            raise CyclicDependencyError(path[path.index(dependency.task) :])
        elif dependency.task not in tasks:
            raise TaskNotFoundError(dependency.task, list(tasks.keys()))
        elif dependency.task not in order:
            pending[dependency.task] = iter(tasks[dependency.task].depends_on)
    return order


def check_tasks_available(
    order: list[str], tasks: dict[str, Task], subdir: str
) -> None:
    """Raise if a task in *order* is only defined for platforms other than *subdir*."""
    for name in order:
        if tasks[name].target_only:
            targets = ", ".join(tasks[name].platforms or {})
            raise CondaWorkspacesError(
                f"Task '{name}' is not available on {subdir}.",
                hints=[f"It is only defined for: {targets}"],
            )


def select_task_environments(
    target: str,
    tasks: dict[str, Task],
    order: list[str],
    *,
    override: str | None = None,
) -> dict[str, str]:
    """Return the environments that *target*'s dependencies select for themselves.

    All other tasks in *order* run in the environment *target* starts in. An
    *override* from the command line replaces the tasks' default environments.
    """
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
        if name == target:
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
            override is None
            and name not in task_environments
            and default_environment is not None
        ):
            task_environments[name] = default_environment
    return task_environments
