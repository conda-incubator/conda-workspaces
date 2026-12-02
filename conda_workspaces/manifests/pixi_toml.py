"""Parser for pixi.toml workspace manifests.

Reads ``[workspace]`` (or ``[project]`` for legacy manifests),
``[dependencies]``, ``[pypi-dependencies]``, ``[feature.*]``,
``[environments]``, and ``[target.*]`` tables from pixi.toml.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from ..exceptions import WorkspaceParseError
from ..models import WorkspaceConfig
from .base import ManifestParser
from .normalize import parse_feature_tasks, parse_tasks_and_targets
from .toml import (
    parse_archive_config,
    parse_channels,
    parse_features_and_envs,
)

if TYPE_CHECKING:
    from pathlib import Path
    from typing import Any

    from ..models import Task


class PixiTomlParser(ManifestParser):
    """Parse ``pixi.toml`` manifests (workspace and tasks)."""

    format_alias = "pixi"
    filenames = ("pixi.toml",)
    exporter_format = "pixi-toml"

    def can_handle(self, path: Path) -> bool:
        return path.name in self.filenames

    def has_workspace(self, path: Path, *, reject_symlinks: bool = False) -> bool:
        data = self.load_toml(path, reject_symlinks=reject_symlinks)
        return "workspace" in data or "project" in data

    def parse_data(self, data: dict[str, Any], path: Path) -> WorkspaceConfig:
        """Parse already-loaded pixi-style manifest data."""
        root = str(path.parent)

        # workspace table (pixi v0.23+) or legacy project table
        ws = data.get("workspace", data.get("project", {}))
        if not ws:
            raise WorkspaceParseError(path, "No [workspace] or [project] table found")

        (
            platforms,
            platform_subdirs,
            platform_system_requirements,
        ) = self.parse_workspace_platforms(
            ws.get("platforms", []),
            path,
        )

        config = WorkspaceConfig(
            name=ws.get("name"),
            version=ws.get("version"),
            description=ws.get("description"),
            channels=parse_channels(ws.get("channels", [])),
            platforms=platforms,
            platform_subdirs=platform_subdirs,
            platform_system_requirements=platform_system_requirements,
            root=root,
            manifest_path=str(path),
            envs_dir=ws.get("envs-dir", WorkspaceConfig.envs_dir),
            channel_priority=ws.get("channel-priority"),
            archive=parse_archive_config(ws),
        )

        parse_features_and_envs(data, config, path, self)
        return config

    def has_tasks(self, path: Path, *, reject_symlinks: bool = False) -> bool:
        data = self.load_toml(path, reject_symlinks=reject_symlinks)
        return bool(data.get("tasks"))

    def parse_tasks_data(self, data: dict[str, Any]) -> dict[str, Task]:
        """Parse pixi tasks from an already loaded manifest mapping."""
        tasks = parse_tasks_and_targets(data)
        parse_feature_tasks(data, tasks)
        return tasks
