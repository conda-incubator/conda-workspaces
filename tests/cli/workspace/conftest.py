"""Fixtures for workspace CLI tests."""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from importlib import metadata as importlib_metadata
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
import tomlkit
from conda.base.context import context as conda_context
from conda.base.context import reset_context
from conda.models.dist import Dist
from conda.models.records import PackageRecord

from conda_workspaces.cli.main import generate_workspace_parser
from conda_workspaces.cli.workspace import ship
from conda_workspaces.context import WorkspaceContext
from conda_workspaces.lockfile import LockfileInstallPlan
from conda_workspaces.manifests import detect_and_parse
from conda_workspaces.resolver import resolve_all_environments

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from conda_workspaces.models import WorkspaceConfig


_PLATFORM_FEATURES = """\
[feature.portable]
platforms = ["linux-aarch64", "win-arm64", "linux-64"]

[feature.desktop]
platforms = ["linux-64", "win-64"]

[environments]
default = []
restricted = ["portable", "desktop"]
"""


@pytest.fixture
def install_platform_workspace(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> Callable[..., WorkspaceContext]:
    """Create a parsed manifest and complete empty lock for platform selection."""

    def create(
        platform: str,
        *,
        platforms: tuple[str | dict[str, str], ...] = (
            "linux-aarch64",
            "win-arm64",
            "linux-64",
            "win-64",
        ),
        manifest_extra: str = _PLATFORM_FEATURES,
        locked_targets: dict[str, tuple[str, ...]] | None = None,
    ) -> WorkspaceContext:
        manifest = tmp_path / "conda.toml"
        manifest.write_text(
            tomlkit.dumps(
                {
                    "workspace": {
                        "name": "platform-test",
                        "channels": [],
                        "platforms": list(platforms),
                    }
                }
            )
            + manifest_extra,
            encoding="utf-8",
        )
        _, config = detect_and_parse(manifest)
        ctx = WorkspaceContext(config)
        ctx._cache["platform"] = platform

        def workspace_context(
            args: argparse.Namespace, *, for_mutation: bool = False
        ) -> tuple[WorkspaceConfig, WorkspaceContext]:
            return config, ctx

        monkeypatch.setattr(
            "conda_workspaces.cli.workspace.install.workspace_context_from_args",
            workspace_context,
        )
        monkeypatch.delenv("CI", raising=False)
        if locked_targets is None:
            locked_targets = {
                name: tuple(resolved.target_platforms(fallback=platform))
                for name, resolved in resolve_all_environments(config).items()
            }
        (ctx.root / "conda.lock").write_text(
            json.dumps(
                {
                    "version": 1,
                    "environments": {
                        name: {
                            "channels": [],
                            "packages": {target: [] for target in targets},
                        }
                        for name, targets in locked_targets.items()
                    },
                    "packages": [],
                }
            ),
            encoding="utf-8",
        )
        return ctx

    return create


@pytest.fixture
def installed_lockfile_environments(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Record execution while retaining real empty-lock preparation."""
    installed: list[str] = []

    def execute(plan: LockfileInstallPlan) -> None:
        installed.append(plan.prefix.name)

    monkeypatch.setattr(LockfileInstallPlan, "execute", execute)
    return installed


@pytest.fixture
def ship_args() -> Callable[..., argparse.Namespace]:
    """Parse the common locked workspace selection for ship failure tests."""

    def parse(config: WorkspaceConfig, *options: str) -> argparse.Namespace:
        return generate_workspace_parser().parse_args(
            [
                "--file",
                config.manifest_path,
                "ship",
                "-e",
                "default",
                "--platform",
                "linux-64",
                "-o",
                str(Path(config.root) / "dist"),
                *options,
            ]
        )

    return parse


@pytest.fixture
def yaml_import_source(tmp_path: Path) -> Callable[[str, str], Path]:
    """Write YAML metadata in the source consumed by each import format."""

    def create(filename: str, content: str) -> Path:
        source = tmp_path / filename
        if filename == "conda-project.yml":
            source.write_text(
                "name: bounded\nenvironments:\n  default: [environment.yml]\n",
                encoding="utf-8",
            )
            (tmp_path / "environment.yml").write_text(content, encoding="utf-8")
        else:
            source.write_text(content, encoding="utf-8")
        return source

    return create


@pytest.fixture
def record_ship_builder(
    monkeypatch: pytest.MonkeyPatch,
) -> Callable[..., list[list[str]]]:
    """Record the external builder and simulate its output and failures."""

    def record(
        *,
        available: bool = True,
        installed_version: str = "0.11.1",
        exit_code: int = 0,
        execution_error: OSError | None = None,
    ) -> list[list[str]]:
        calls: list[list[str]] = []
        original_version = importlib_metadata.version

        def version(distribution: str) -> str:
            if distribution != "conda-ship":
                return original_version(distribution)
            if not available:
                raise importlib_metadata.PackageNotFoundError(distribution)
            return installed_version

        monkeypatch.setattr(importlib_metadata, "version", version)

        def run(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            calls.append(list(args))
            assert args[:5] == [sys.executable, "-I", "-m", "conda_ship.cli", "build"]
            assert not kwargs.get("shell")
            if execution_error is not None:
                raise execution_error
            assert kwargs["stdout"] is sys.stderr
            assert kwargs["stderr"] is sys.stderr
            print("conda-ship build output", file=sys.stderr)
            if exit_code:
                print("conda-ship: unsupported dependency", file=sys.stderr)
            return subprocess.CompletedProcess(args, exit_code)

        monkeypatch.setattr(ship.subprocess, "run", run)
        return calls

    return record


@pytest.fixture
def native_ship_workspace(
    image_workspace: Callable[..., tuple[WorkspaceConfig, WorkspaceContext]],
) -> Path:
    """Create complete package metadata for a native build without downloads."""
    platform = conda_context.subdir
    config, ctx = image_workspace(
        platforms=(platform,),
        manifest_extra=(
            '\n[dependencies]\npython = "3.12.*"\n'
            '\n[tool.conda-ship]\nruntime-name = "ship-smoke"\n'
            'runtime-version = "0.1.0"\ndelegate-executable = "python"\n'
        ),
    )
    manifest = Path(config.manifest_path)
    manifest.write_text(
        manifest.read_text().replace("channels = []", 'channels = ["conda-forge"]'),
        encoding="utf-8",
    )
    url = (
        f"https://conda.anaconda.org/conda-forge/{platform}/python-3.12.0-h123_0.conda"
    )
    lock = ctx.root / "conda.lock"
    data = json.loads(lock.read_text())
    data["environments"]["default"]["channels"] = [
        {"url": "https://conda.anaconda.org/conda-forge"}
    ]
    data["environments"]["default"]["packages"][platform] = [{"conda": url}]
    data["packages"] = [
        {
            "conda": url,
            "name": "python",
            "version": "3.12.0",
            "build": "h123_0",
            "build_number": 0,
            "subdir": platform,
            "sha256": "a" * 64,
            "depends": [],
        }
    ]
    lock.write_text(json.dumps(data), encoding="utf-8")
    return ctx.root


@pytest.fixture
def exact_lockfile_export(
    pixi_workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[Path, str, str, list[dict[str, object]]]:
    """Create a lockfile whose exact package record needs no archive fetch."""
    monkeypatch.chdir(pixi_workspace)
    url = "https://conda.anaconda.org/conda-forge/linux-64/python-3.12.0-h123_0.conda"
    digest = "a" * 64
    pytest_url = (
        "https://conda.anaconda.org/conda-forge/noarch/pytest-8.3.0-pyhd8ed1ab_0.conda"
    )
    pytest_digest = "b" * 64
    (pixi_workspace / "conda.lock").write_text(
        "version: 1\n"
        "environments:\n"
        "  default:\n"
        "    channels:\n"
        "    - url: https://conda.anaconda.org/conda-forge\n"
        "    packages:\n"
        "      linux-64:\n"
        f"      - conda: {url}\n"
        "  test:\n"
        "    channels:\n"
        "    - url: https://conda.anaconda.org/conda-forge\n"
        "    packages:\n"
        "      linux-64:\n"
        f"      - conda: {url}\n"
        f"      - conda: {pytest_url}\n"
        "packages:\n"
        f"- conda: {url}\n"
        f"  sha256: {digest}\n"
        "  license: BSD-3-Clause\n"
        f"- conda: {pytest_url}\n"
        f"  sha256: {pytest_digest}\n"
        "  license: MIT\n",
        encoding="utf-8",
    )

    conversion_calls: list[dict[str, object]] = []

    def records_from_conda_urls(
        metadata_by_url: dict[str, object],
        **kwargs: object,
    ) -> tuple[PackageRecord, ...]:
        del kwargs
        conversion_calls.append(dict(metadata_by_url))
        records = []
        for package_url, metadata in metadata_by_url.items():
            dist = Dist(package_url)
            records.append(
                PackageRecord.from_objects(
                    metadata,
                    name=dist.name,
                    version=dist.version,
                    build=dist.build_string,
                    build_number=dist.build_number,
                    channel=dist.channel,
                    subdir=dist.subdir,
                    fn=dist.to_filename(),
                    url=package_url,
                )
            )
        return tuple(records)

    monkeypatch.setattr(
        "conda_lockfiles.rattler_lock.v6.records_from_conda_urls",
        records_from_conda_urls,
    )
    return pixi_workspace, url, digest, conversion_calls


@pytest.fixture
def rich_platform_lockfile(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> Callable[[dict[str, str], tuple[str, ...]], Path]:
    """Create a workspace and lockfile with named Linux platform variants."""

    def create(
        declared_platforms: dict[str, str],
        locked_platforms: tuple[str, ...],
    ) -> Path:
        platform_rows = "\n".join(
            f'  {{ name = "{name}", platform = "linux-64", cuda = "{cuda}" }},'
            for name, cuda in declared_platforms.items()
        )
        package_rows = "\n".join(
            f"      {platform}: []" for platform in locked_platforms
        )
        (tmp_path / "pixi.toml").write_text(
            f"""\
[workspace]
name = "rich-platform-export"
channels = []
platforms = [
{platform_rows}
]
""",
            encoding="utf-8",
        )
        (tmp_path / "conda.lock").write_text(
            "version: 1\n"
            "environments:\n"
            "  default:\n"
            "    channels: []\n"
            "    packages:\n"
            f"{package_rows}\n"
            "packages: []\n",
            encoding="utf-8",
        )
        monkeypatch.chdir(tmp_path)
        return tmp_path

    return create


@pytest.fixture
def broadened_platform_workspace(tmp_path: Path) -> Path:
    """Create a workspace with a feature-only platform."""
    (tmp_path / "pixi.toml").write_text(
        """\
[workspace]
name = "broadened"
channels = ["conda-forge"]
platforms = ["linux-64", "osx-arm64"]

[dependencies]
python = ">=3.10"

[feature.windows]
platforms = ["win-64"]

[environments]
windows = ["windows"]
""",
        encoding="utf-8",
    )
    return tmp_path


@pytest.fixture
def configure_conda_channels(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[Callable[..., None]]:
    """Configure isolated conda channels and matching CLI arguments."""
    condarc = tmp_path / "condarc"

    def configure(
        channels: list[str],
        *,
        channel: list[str] | None = None,
        override_channels: bool = False,
    ) -> None:
        condarc.write_text(f"channels: {json.dumps(channels)}\n", encoding="utf-8")
        reset_context(
            search_path=(condarc,),
            argparse_args=argparse.Namespace(
                channel=channel,
                override_channels=override_channels,
            ),
        )

    with monkeypatch.context() as environment:
        environment.delenv("CONDA_CHANNELS", raising=False)
        configure(["conda-forge"])
        yield configure

    reset_context()
