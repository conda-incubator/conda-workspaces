"""Execution order for tasks and their dependencies."""

from __future__ import annotations

from typing import TYPE_CHECKING

from .exceptions import CyclicDependencyError, TaskNotFoundError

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
