"""CLI for ``conda workspace`` and ``conda task``.

Argparse configuration and dispatch for both subcommands.
"""

from __future__ import annotations

import argparse
import sys
from argparse import SUPPRESS
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path

from conda.base.constants import DEFAULT_JSON_REPORTER_BACKEND
from conda.base.context import context as conda_context
from conda.cli.helpers import (
    LazyChoicesAction,
    add_output_and_prompt_options,
    add_parser_help,
)
from conda.common.constants import NULL
from conda.exceptions import CondaError, CondaSystemExit, DryRunExit
from conda.reporters import render

from .. import __version__


def _accept_json_silently(parser: argparse.ArgumentParser) -> None:
    """Accept ``--json`` on a side-effect subcommand without advertising it.

    Mirrors conda's own pre-parser trick (``conda/cli/conda_argparse.py``
    registers ``--json`` with ``help=SUPPRESS`` on the pre-parser, so
    every top-level conda command tolerates the flag). Our subcommands
    that do not have structured output to emit — ``init``, ``activate``,
    ``run``, ``shell`` — still get piped by scripts and CI wrappers that
    set ``--json`` globally; crashing with ``unrecognized arguments:
    --json`` is the wrong UX. This helper lets those commands silently
    accept the flag, produce no output on ``--json`` (so the caller's
    JSON parser still sees a clean stream on stdout), and rely on the
    exit code for status.

    Only register ``--json`` via this helper on commands that do **not**
    call :func:`add_output_and_prompt_options`; otherwise argparse
    raises ``ArgumentError: conflicting option string``.
    """
    parser.add_argument(
        "--json",
        action="store_true",
        default=NULL,
        help=SUPPRESS,
    )


def _add_workspace_channel_options(parser: argparse.ArgumentParser) -> None:
    """Add conda-native channel options for workspace initialization."""
    parser.add_argument(
        "--channel",
        "-c",
        action="append",
        default=None,
        dest="channel",
        help=(
            "Prepend a channel to configured conda channels."
            " Repeatable. Use --override-channels to exclude configured channels."
        ),
    )
    parser.add_argument(
        "--override-channels",
        "-O",
        action="store_true",
        default=False,
        help="Use only channels supplied with -c/--channel. Requires a channel.",
    )


def _handle_error(exc: CondaError) -> int:
    """Render a CondaError with Rich and return its exit code.

    In debug mode, re-raises the original error for its traceback. JSON
    output uses conda's renderer after redacting credentials.
    """
    if conda_context.debug:
        raise exc
    if conda_context.json or conda_context.console == DEFAULT_JSON_REPORTER_BACKEND:
        from ..models import redact_url_text

        def redact_value(value: object) -> object:
            if isinstance(value, str):
                return redact_url_text(value)
            if isinstance(value, Path):
                return redact_url_text(str(value))
            if isinstance(value, dict):
                return {
                    redact_value(key): redact_value(item) for key, item in value.items()
                }
            if isinstance(value, list):
                return [redact_value(item) for item in value]
            if isinstance(value, tuple):
                return tuple(redact_value(item) for item in value)
            if isinstance(value, set):
                return {redact_value(item) for item in value}
            if value is None or isinstance(value, int | float | bool):
                return value
            return redact_url_text(str(value))

        message = redact_url_text(str(exc))
        for name, value in vars(exc).items():
            setattr(exc, name, redact_value(value))
        exc.message = message
        exc._kwargs = {}
        exc._caused_by = None
        exc.args = (message,)
        if not conda_context.json:
            render(exc.dump_map())
            return getattr(exc, "return_code", 1)
        raise exc from None

    from rich.console import Console

    from . import status

    console = Console(stderr=True, highlight=False)
    status.print_error(console, exc)
    return getattr(exc, "return_code", 1)


def generate_workspace_parser() -> argparse.ArgumentParser:
    """Build and return the workspace parser — used by sphinxarg.ext for docs."""
    parser = argparse.ArgumentParser(
        prog="conda workspace",
        description="Manage multi-environment conda workspaces.",
        add_help=False,
    )
    configure_workspace_parser(parser)
    return parser


def configure_workspace_parser(parser: argparse.ArgumentParser) -> None:
    """Set up ``conda workspace`` CLI with subcommands."""
    add_parser_help(parser)
    parser.add_argument(
        "--version", action="version", version=f"conda-workspaces {__version__}"
    )

    parser.add_argument(
        "--file",
        "-f",
        type=Path,
        default=None,
        dest="manifest_file",
        help="Path to a specific workspace manifest instead of auto-detection.",
    )

    sub = parser.add_subparsers(dest="subcmd")

    init_parser = sub.add_parser(
        "init",
        help="Initialize a new workspace manifest.",
        add_help=False,
    )
    add_parser_help(init_parser)
    _accept_json_silently(init_parser)
    init_parser.add_argument(
        "--format",
        choices=["pixi", "conda", "pyproject"],
        default="conda",
        dest="manifest_format",
        help="Manifest format to generate (default: conda).",
    )
    init_parser.add_argument(
        "--name",
        default=None,
        help="Workspace name (defaults to directory name).",
    )
    _add_workspace_channel_options(init_parser)
    init_parser.add_argument(
        "--platform",
        action="append",
        default=None,
        dest="platforms",
        help="Platforms to support (repeatable, auto-detected if omitted).",
    )

    install_parser = sub.add_parser(
        "install",
        help="Install (create/update) workspace environments.",
        add_help=False,
    )
    add_parser_help(install_parser)
    add_output_and_prompt_options(install_parser)
    install_parser.add_argument(
        "-e",
        "--environment",
        default=None,
        help=(
            "Install only this environment. Canonical lock refreshes"
            " still cover the whole workspace."
        ),
    )
    install_parser.add_argument(
        "-p",
        "--prefix",
        default=None,
        help="Install at this prefix. Requires -e and --locked or --frozen.",
    )
    install_parser.add_argument(
        "--platform",
        default=None,
        help=(
            "Select a declared platform variant for this machine. "
            "Requires --locked or --frozen."
        ),
    )
    install_parser.add_argument(
        "--download-only",
        action="store_true",
        default=False,
        help=(
            "Fetch locked packages without installing environments or building "
            "local packages. Requires --locked or --frozen."
        ),
    )
    install_parser.add_argument(
        "--force-reinstall",
        action="store_true",
        default=False,
        help="Remove and recreate environments from scratch.",
    )
    install_parser.add_argument(
        "--locked",
        action="store_true",
        default=False,
        help="Install from lockfiles, verifying they are up-to-date.",
    )
    install_parser.add_argument(
        "--frozen",
        action="store_true",
        default=False,
        help="Install from existing lockfiles without checking freshness.",
    )
    install_parser.add_argument(
        "--no-lock",
        action="store_true",
        default=False,
        help=(
            "Force a full solve even when the lockfile is up-to-date."
            " By default, install uses the lockfile when it satisfies"
            " the manifest."
        ),
    )

    lock_parser = sub.add_parser(
        "lock",
        help="Solve and generate lockfiles for workspace environments.",
        add_help=False,
    )
    add_parser_help(lock_parser)
    add_output_and_prompt_options(lock_parser)
    lock_parser.add_argument(
        "-e",
        "--environment",
        default=None,
        help="Lock this environment only. Requires --output.",
    )
    lock_parser.add_argument(
        "--platform",
        action="append",
        default=None,
        help=(
            "Lock only for this platform (e.g. linux-64). May be passed"
            " multiple times. Defaults to all platforms declared in the"
            " workspace. Requires --output."
        ),
    )
    lock_parser.add_argument(
        "--skip-unsolvable",
        action="store_true",
        default=False,
        help=(
            "Continue locking when the solver fails for an (environment,"
            " platform) pair instead of aborting. Other errors (missing"
            " channel, invalid manifest, etc.) still abort. Fails if no"
            " pair can be solved. Requires --output."
        ),
    )
    lock_parser.add_argument(
        "--output",
        type=Path,
        default=None,
        help=(
            "Write the lockfile to this path instead of the default"
            " <workspace>/conda.lock. Required with --environment,"
            " --platform, or --skip-unsolvable. Useful in CI matrices"
            " that emit per-platform fragments (e.g. --platform linux-64"
            " --output conda.lock.linux-64) to be stitched back with"
            " --merge."
        ),
    )
    lock_parser.add_argument(
        "--merge",
        action="append",
        default=None,
        metavar="PATH",
        help=(
            "Merge pre-existing conda.lock fragments into"
            " <workspace>/conda.lock without solving. Environments and"
            " platforms that no fragment covers are kept. May be passed"
            " multiple times; each value is treated as a glob"
            " (e.g. --merge 'conda.lock.*'). Cannot be combined with"
            " --environment, --platform, --skip-unsolvable, or --output."
        ),
    )
    lock_parser.add_argument(
        "--expect-manifest",
        default=None,
        metavar="SHA256",
        help=(
            "Merge only if the workspace manifest still has this SHA-256"
            " checksum. Requires --merge."
        ),
    )
    lock_parser.add_argument(
        "--expect-lock",
        default=None,
        metavar="SHA256",
        help=(
            "Merge only if conda.lock still has this SHA-256 checksum. Use"
            " 'missing' if there was no conda.lock. Requires --merge."
        ),
    )

    export_parser = sub.add_parser(
        "export",
        help="Export a workspace environment to environment.yml / conda.lock / ...",
        add_help=False,
    )
    add_parser_help(export_parser)
    add_output_and_prompt_options(export_parser)

    export_parser.add_argument(
        "-e",
        "--environment",
        default="default",
        help="Environment to export (default: default).",
    )

    # Format choices are resolved lazily via
    # context.plugin_manager.get_exporter_format_mapping() so any
    # exporter plugin (conda-workspaces' own conda.lock, conda's
    # built-in environment-yaml / environment-json, third-party
    # rattler-lock, ...) appears the moment it is installed.
    def _format_choices() -> list[str]:
        return sorted(conda_context.plugin_manager.get_exporter_format_mapping().keys())

    export_parser.add_argument(
        "--format",
        default=None,
        action=LazyChoicesAction,
        choices_func=_format_choices,
        help=(
            "Export format name or alias (e.g. environment-yaml, json, "
            "conda-workspaces-lock-v1). Defaults to environment-yaml when "
            "--file is omitted, or detected from the output filename."
        ),
    )
    export_parser.add_argument(
        "-f",
        "--file",
        type=Path,
        default=None,
        dest="output",
        help="Write output to this file (default: stdout).",
    )
    export_parser.add_argument(
        "--platform",
        action="append",
        default=None,
        dest="export_platforms",
        help=(
            "Restrict export to this platform (e.g. linux-64). Repeatable."
            " When multiple platforms are given, the chosen format must"
            " support multi-platform export (e.g. conda-workspaces-lock-v1)."
        ),
    )

    source_group = export_parser.add_mutually_exclusive_group()
    source_group.add_argument(
        "--from-lockfile",
        action="store_true",
        default=False,
        help=(
            "Build the export from an existing conda.lock via the"
            " CondaLockLoader, instead of the declared manifest."
        ),
    )
    source_group.add_argument(
        "--from-prefix",
        action="store_true",
        default=False,
        help=(
            "Build the export from the installed prefix, matching"
            " `conda export` semantics (enables --no-builds,"
            " --ignore-channels, --from-history)."
        ),
    )

    export_parser.add_argument(
        "--no-builds",
        action="store_true",
        default=False,
        help="Omit build strings from the exported specs (requires --from-prefix).",
    )
    export_parser.add_argument(
        "--ignore-channels",
        action="store_true",
        default=False,
        help="Do not include channel metadata (requires --from-prefix).",
    )
    export_parser.add_argument(
        "--from-history",
        action="store_true",
        default=False,
        help=(
            "Export only explicit specs from the prefix's history"
            " (requires --from-prefix)."
        ),
    )

    sbom_parser = sub.add_parser(
        "sbom",
        help="Export a CycloneDX SBOM for a workspace environment.",
        add_help=False,
    )
    add_parser_help(sbom_parser)
    add_output_and_prompt_options(sbom_parser)
    sbom_parser.add_argument(
        "-e",
        "--environment",
        default="default",
        help="Environment to export (default: default).",
    )
    sbom_parser.add_argument(
        "--platform",
        default=None,
        help="Platform to export (default: current conda platform).",
    )
    sbom_parser.add_argument(
        "-f",
        "--file",
        type=Path,
        default=None,
        dest="output",
        help="Write output to this file (default: stdout).",
    )
    sbom_parser.add_argument(
        "--from-prefix",
        action="store_true",
        default=False,
        help="Build the SBOM from the installed workspace environment.",
    )
    sbom_parser.add_argument(
        "--reproducible",
        action="store_true",
        default=False,
        help="Omit the SBOM timestamp for reproducible output.",
    )
    sbom_parser.add_argument(
        "--product-name",
        default=None,
        help="Product name for the SBOM root component.",
    )
    sbom_parser.add_argument(
        "--product-version",
        default=None,
        help="Product version for the SBOM root component.",
    )
    sbom_parser.add_argument(
        "--product-manufacturer",
        default=None,
        help="Organization that manufactured the product.",
    )
    sbom_parser.add_argument(
        "--product-manufacturer-url",
        default=None,
        help="URL for the product manufacturer.",
    )
    sbom_parser.add_argument(
        "--author-name",
        default=None,
        help="Person who authored the SBOM.",
    )
    sbom_parser.add_argument(
        "--author-email",
        default=None,
        help="Email address for the SBOM author.",
    )
    sbom_parser.add_argument(
        "--author-organization",
        default=None,
        help="Organization that authored the SBOM.",
    )
    sbom_parser.add_argument(
        "--author-organization-url",
        default=None,
        help="URL for the SBOM author organization.",
    )

    list_parser = sub.add_parser(
        "list",
        help="List packages in a workspace environment.",
        add_help=False,
    )
    add_parser_help(list_parser)
    add_output_and_prompt_options(list_parser)
    list_parser.add_argument(
        "-e",
        "--environment",
        default="default",
        help="Environment to list packages for (default: default).",
    )

    envs_parser = sub.add_parser(
        "envs",
        help="List environments defined in the workspace.",
        add_help=False,
    )
    add_parser_help(envs_parser)
    add_output_and_prompt_options(envs_parser)
    envs_filter = envs_parser.add_mutually_exclusive_group()
    envs_filter.add_argument(
        "--installed",
        action="store_true",
        default=False,
        help="Only show installed environments.",
    )
    envs_filter.add_argument(
        "--orphans",
        action="store_true",
        default=False,
        help="Only show installed environments not declared in the manifest.",
    )

    info_parser = sub.add_parser(
        "info",
        help="Show workspace overview or environment details.",
        add_help=False,
    )
    add_parser_help(info_parser)
    add_output_and_prompt_options(info_parser)
    info_parser.add_argument(
        "-e",
        "--environment",
        default=None,
        help="Show details for this environment (default: workspace overview).",
    )
    info_parser.add_argument(
        "--packages",
        action="store_true",
        default=False,
        help="Include installed package records in the workspace snapshot.",
    )

    dependency_location_parser = argparse.ArgumentParser(add_help=False)
    dependency_location = dependency_location_parser.add_mutually_exclusive_group()
    dependency_location.add_argument(
        "-e",
        "--environment",
        default=None,
        help="Target dependencies declared directly on an environment.",
    )
    dependency_location.add_argument(
        "--feature",
        default=None,
        help="Target a shared feature.",
    )
    dependency_location_parser.add_argument(
        "--platform",
        default=None,
        help="Target a platform table below the selected dependency location.",
    )

    add_parser_cmd = sub.add_parser(
        "add",
        help="Add a dependency or environment to the workspace.",
        add_help=False,
        parents=[dependency_location_parser],
    )
    add_parser_help(add_parser_cmd)
    add_output_and_prompt_options(add_parser_cmd)
    add_parser_cmd.add_argument(
        "specs",
        nargs="*",
        help=(
            "Package specs to add (e.g. 'numpy>=1.24'). Omit specs with"
            " --environment to declare a new environment."
        ),
    )
    add_parser_cmd.add_argument(
        "--with-feature",
        action="append",
        default=[],
        metavar="NAME",
        help=(
            "Compose a feature into a newly declared environment. May be passed"
            " more than once."
        ),
    )
    add_parser_cmd.add_argument(
        "--no-default-feature",
        action="store_true",
        default=False,
        help="Exclude the default feature from a newly declared environment.",
    )
    add_parser_cmd.add_argument(
        "--pypi",
        action="store_true",
        default=False,
        help="Add as a PyPI dependency instead of conda.",
    )
    add_parser_cmd.add_argument(
        "--no-install",
        action="store_true",
        default=False,
        help=(
            "Update the manifest and complete lockfile but skip installing"
            " affected environments."
        ),
    )
    add_parser_cmd.add_argument(
        "--no-lockfile-update",
        action="store_true",
        default=False,
        help="Only update the manifest; skip solving, lockfile, and install.",
    )
    add_parser_cmd.add_argument(
        "--force-reinstall",
        action="store_true",
        default=False,
        help="Remove and recreate the affected environment(s) from scratch.",
    )

    update_parser = sub.add_parser(
        "update",
        help="Update selected conda dependencies without widening constraints.",
        add_help=False,
        parents=[dependency_location_parser],
    )
    add_parser_help(update_parser)
    add_output_and_prompt_options(update_parser)
    update_parser.add_argument(
        "specs",
        nargs="+",
        help=(
            "Declared conda roots to update. Bare names preserve existing"
            " constraints, while explicit specs replace them."
        ),
    )
    update_parser.add_argument(
        "--no-install",
        action="store_true",
        default=False,
        help="Update the complete lockfile without changing installed prefixes.",
    )

    rm_parser = sub.add_parser(
        "remove",
        help="Remove a dependency or environment from the workspace.",
        add_help=False,
        parents=[dependency_location_parser],
    )
    add_parser_help(rm_parser)
    add_output_and_prompt_options(rm_parser)
    rm_parser.add_argument(
        "specs",
        nargs="*",
        help="Package names to remove, omitted with --all.",
    )
    rm_parser.add_argument(
        "--all",
        action="store_true",
        default=False,
        help="Remove the complete environment selected with -e/--environment.",
    )
    rm_parser.add_argument(
        "--pypi",
        action="store_true",
        default=False,
        help="Remove a PyPI dependency.",
    )
    rm_parser.add_argument(
        "--no-install",
        action="store_true",
        default=False,
        help=(
            "Update the manifest and complete lockfile but skip installing"
            " affected environments."
        ),
    )
    rm_parser.add_argument(
        "--no-lockfile-update",
        action="store_true",
        default=False,
        help="Only update the manifest; skip solving, lockfile, and reinstall.",
    )
    rm_parser.add_argument(
        "--force-reinstall",
        action="store_true",
        default=False,
        help="Remove and recreate the affected environment(s) from scratch.",
    )

    platform_parser = sub.add_parser(
        "platform",
        help="Edit workspace or named-feature platforms.",
        add_help=False,
    )
    add_parser_help(platform_parser)
    platform_commands = platform_parser.add_subparsers(
        dest="platform_action", required=True
    )
    for action in ("add", "remove"):
        command = platform_commands.add_parser(
            action,
            help=f"{action.capitalize()} workspace or named-feature platforms.",
            add_help=False,
        )
        add_parser_help(command)
        add_output_and_prompt_options(command)
        command.add_argument(
            "--feature", help="Existing named feature to modify (default: workspace)."
        )
        command.add_argument(
            "platforms", nargs="+", metavar="PLATFORM", help="Platform names to edit."
        )
        command.add_argument(
            "--no-lockfile-update",
            action="store_true",
            default=False,
            help="Only update the manifest. Skip solving and lockfile updates.",
        )

    clean_parser = sub.add_parser(
        "clean",
        help="Remove installed workspace environments.",
        add_help=False,
    )
    add_parser_help(clean_parser)
    add_output_and_prompt_options(clean_parser)
    clean_parser.add_argument(
        "-e",
        "--environment",
        default=None,
        help="Remove only this environment (default: all).",
    )

    activate_parser = sub.add_parser(
        "activate",
        help="Print activation instructions for an environment.",
        add_help=False,
    )
    add_parser_help(activate_parser)
    _accept_json_silently(activate_parser)
    activate_parser.add_argument(
        "-e",
        "--environment",
        default="default",
        help="Environment name (default: default).",
    )

    run_parser = sub.add_parser(
        "run",
        help="Run a command in a workspace environment.",
        add_help=False,
    )
    add_parser_help(run_parser)
    _accept_json_silently(run_parser)
    run_parser.add_argument(
        "-e",
        "--environment",
        default="default",
        help="Environment name (default: default).",
    )
    run_parser.add_argument(
        "cmd",
        nargs=argparse.REMAINDER,
        help="Command to run (use -- to separate from options).",
    )

    shell_parser = sub.add_parser(
        "shell",
        help="Spawn a new shell with an environment activated.",
        add_help=False,
    )
    add_parser_help(shell_parser)
    _accept_json_silently(shell_parser)
    shell_parser.add_argument(
        "-e",
        "--environment",
        default="default",
        help="Environment name (default: default).",
    )
    shell_parser.add_argument(
        "cmd",
        nargs=argparse.REMAINDER,
        help="Optional command to run in the spawned shell.",
    )

    image_parser = sub.add_parser(
        "image",
        help="Build a runnable image from a locked workspace environment.",
        add_help=False,
    )
    add_parser_help(image_parser)
    add_output_and_prompt_options(image_parser)
    image_parser.add_argument(
        "-e",
        "--environment",
        "--env",  # An abbreviation that --env-var would make ambiguous
        default=None,
        help=(
            "Workspace environment for the command or task."
            " Required for commands. Tasks use their own by default."
        ),
    )
    image_parser.add_argument(
        "--task",
        default=None,
        help="Start the image with this task from the manifest instead of a command.",
    )
    image_parser.add_argument(
        "--platform",
        required=True,
        help="Linux platform from conda.lock, such as linux-64 or linux-aarch64.",
    )
    image_parser.add_argument(
        "-t",
        "--tag",
        action="append",
        default=None,
        help="Image tag (repeatable). Required for --load and --push.",
    )
    image_output = image_parser.add_mutually_exclusive_group(required=True)
    image_output.add_argument(
        "--load",
        action="store_true",
        help="Load the image into the local Docker image store.",
    )
    image_output.add_argument(
        "-o",
        "--output",
        type=Path,
        help="Write an OCI image archive to this path.",
    )
    image_output.add_argument(
        "--push",
        action="store_true",
        help="Push the image to the registry named by its tags.",
    )
    image_parser.add_argument(
        "--base-image",
        default="debian:bookworm-slim",
        help="Linux base image (default: debian:bookworm-slim).",
    )
    image_parser.add_argument(
        "--builder",
        default=None,
        help="Existing Docker Buildx builder to use.",
    )
    image_parser.add_argument(
        "--env-var",
        action="append",
        default=None,
        metavar="NAME=VALUE",
        help=(
            "Default environment variable for running containers (repeatable)."
            " Stored in the image, so don't use it for secrets."
        ),
    )
    image_parser.add_argument(
        "cmd",
        nargs=argparse.REMAINDER,
        help="Default image command (use -- to separate from options).",
    )

    ship_parser = sub.add_parser(
        "ship",
        help="Build a native launcher from a locked workspace environment.",
        add_help=False,
    )
    add_parser_help(ship_parser)
    add_output_and_prompt_options(ship_parser)
    ship_parser.add_argument(
        "-e",
        "--environment",
        required=True,
        help="Workspace environment to package with conda-ship.",
    )
    ship_parser.add_argument(
        "--platform",
        required=True,
        help="Conda platform from conda.lock, such as linux-64 or osx-arm64.",
    )
    ship_parser.add_argument(
        "-o",
        "--output",
        type=Path,
        required=True,
        help="Directory for the launcher and conda-ship build outputs.",
    )
    ship_parser.add_argument(
        "--delegate-executable",
        help="Executable supplied by the locked packages (default: conda-ship config).",
    )
    ship_parser.add_argument(
        "--artifact-layout",
        choices=("online", "external", "embedded"),
        help="Package layout (default: conda-ship config, otherwise online).",
    )

    archive_parser = sub.add_parser(
        "archive",
        help="Create a workspace archive.",
        add_help=False,
    )
    add_parser_help(archive_parser)
    add_output_and_prompt_options(archive_parser)
    archive_parser.add_argument(
        "-o",
        "--output",
        type=Path,
        default=None,
        help=(
            "Output archive path (default: <workspace-name>.tar.zst)."
            " Supports .tar.zst, .tar.gz, and .tar.bz2 extensions."
        ),
    )
    archive_parser.add_argument(
        "--bundle",
        action="store_true",
        default=False,
        help=(
            "Bundle resolved package archives from the local cache into"
            " the archive for offline/air-gapped deployment."
        ),
    )
    archive_parser.add_argument(
        "--lock",
        action="store_true",
        default=False,
        help="Run 'conda workspace lock' before creating the archive.",
    )
    archive_parser.add_argument(
        "--exclude",
        action="append",
        default=None,
        help="Additional exclude patterns (repeatable)."
        " Added to [workspace.archive] exclude.",
    )
    archive_parser.add_argument(
        "--receipt",
        nargs="?",
        const=True,
        default=None,
        type=Path,
        metavar="PATH",
        help=(
            "Write an external in-toto receipt JSON file."
            " Defaults to <archive>.receipt.json when PATH is omitted."
        ),
    )

    unarchive_parser = sub.add_parser(
        "unarchive",
        help="Extract a workspace archive.",
        add_help=False,
    )
    add_parser_help(unarchive_parser)
    add_output_and_prompt_options(unarchive_parser)
    unarchive_parser.add_argument(
        "archive_path",
        help="Local path or HTTP(S) URL of the workspace archive.",
    )
    unarchive_parser.add_argument(
        "--target",
        type=Path,
        default=None,
        help="Target directory (default: directory named after the archive).",
    )
    unarchive_parser.add_argument(
        "--install",
        action="store_true",
        default=False,
        help="Install environments from the lockfile after extraction.",
    )
    unarchive_parser.add_argument(
        "-e",
        "--environment",
        default=None,
        help="Install only this environment when used with --install.",
    )
    unarchive_parser.add_argument(
        "--prefix",
        default=None,
        help=(
            "Final runtime prefix for the selected environment."
            " Requires --install and -e/--environment."
        ),
    )
    unarchive_parser.add_argument(
        "--dest",
        type=Path,
        default=None,
        help=(
            "Optional staging root. With --prefix, files are written below"
            " DEST + PREFIX while preserving PREFIX as the runtime prefix."
        ),
    )
    unarchive_parser.add_argument(
        "--no-install",
        action="store_true",
        default=False,
        help="With --install, do not use bundled packages for offline installation.",
    )
    unarchive_parser.add_argument(
        "--receipt",
        nargs="?",
        const=True,
        default=None,
        metavar="PATH_OR_URL",
        help=(
            "Verify an external in-toto receipt JSON file from a local path"
            " or HTTP(S) URL. Defaults to <archive>.receipt.json when omitted."
        ),
    )
    unarchive_parser.add_argument(
        "--require-sha256",
        action="store_true",
        default=False,
        help="Require package records verified by --receipt to include SHA-256.",
    )
    unarchive_parser.add_argument(
        "--allow-large-archive",
        action="store_true",
        default=False,
        help="Allow a trusted archive to exceed the default expanded-size limit.",
    )

    quickstart_parser = sub.add_parser(
        "quickstart",
        help=(
            "Bootstrap a workspace in one command: init (or copy an existing"
            " manifest or restore an archive URL), install the environment,"
            " and drop into a shell."
        ),
        add_help=False,
    )
    add_parser_help(quickstart_parser)
    add_output_and_prompt_options(quickstart_parser)
    quickstart_parser.add_argument(
        "specs",
        nargs="*",
        default=[],
        help=(
            "A workspace archive URL, or package specs to add (same grammar as"
            " `conda workspace add`, e.g. 'python=3.14' 'numpy>=2.4')."
        ),
    )
    quickstart_parser.add_argument(
        "--archive",
        action="store_true",
        help="Treat the positional URL as a workspace archive, including .tar.bz2.",
    )
    quickstart_parser.add_argument(
        "--target",
        type=Path,
        help="New directory for an archive workspace (default: archive filename stem).",
    )
    quickstart_parser.add_argument(
        "--receipt",
        nargs="?",
        const=True,
        help="Verify an archive with its sibling receipt, or a receipt PATH or URL.",
    )
    quickstart_parser.add_argument(
        "--require-sha256",
        action="store_true",
        help="Require SHA-256 for receipt package records (requires --receipt).",
    )
    quickstart_parser.add_argument(
        "--allow-large-archive",
        action="store_true",
        help="Allow archives larger than the default 4 GiB limit.",
    )
    quickstart_parser.add_argument(
        "--format",
        choices=["pixi", "conda", "pyproject"],
        default=None,
        dest="manifest_format",
        help=(
            "Manifest format for the generated workspace (default: conda)."
            " Ignored with a warning when --copy/--clone is used."
        ),
    )
    quickstart_parser.add_argument(
        "--name",
        default=None,
        help="Workspace name (defaults to directory name).",
    )
    _add_workspace_channel_options(quickstart_parser)
    quickstart_parser.add_argument(
        "--platform",
        action="append",
        default=None,
        dest="platforms",
        help="Platforms to support (repeatable, auto-detected if omitted).",
    )
    quickstart_parser.add_argument(
        "-e",
        "--environment",
        default="default",
        help="Environment to install and spawn a shell in (default: default).",
    )
    quickstart_parser.add_argument(
        "--force-reinstall",
        action="store_true",
        default=False,
        help="Re-run install from scratch even if the environment exists.",
    )
    quickstart_parser.add_argument(
        "--locked",
        action="store_true",
        default=False,
        help=(
            "Install from existing lockfiles, verifying they are up-to-date."
            " Cannot be combined with positional package specs."
        ),
    )
    quickstart_parser.add_argument(
        "--frozen",
        action="store_true",
        default=False,
        help=(
            "Install from existing lockfiles without checking freshness."
            " Cannot be combined with positional package specs."
        ),
    )
    quickstart_parser.add_argument(
        "--copy",
        "--clone",
        dest="copy_from",
        type=Path,
        default=None,
        help=(
            "Copy a source workspace's manifest (conda.toml / pixi.toml /"
            " pyproject.toml) into the current directory instead of"
            " running `init`. Accepts a directory or a manifest file."
        ),
    )
    quickstart_parser.add_argument(
        "--no-shell",
        action="store_true",
        default=False,
        help="Skip the final `conda workspace shell` step (useful for CI).",
    )

    import_parser = sub.add_parser(
        "import",
        help="Convert a manifest or import environment.yml into a workspace.",
        add_help=False,
    )
    add_parser_help(import_parser)
    add_output_and_prompt_options(import_parser)
    import_parser.add_argument(
        "file",
        type=Path,
        help=(
            "Source manifest. Named environment import accepts only "
            "environment.yml or environment.yaml."
        ),
    )
    import_destination = import_parser.add_mutually_exclusive_group()
    import_destination.add_argument(
        "-e",
        "--environment",
        default=None,
        help=("Import environment.yml as this new non-default workspace environment."),
    )
    import_destination.add_argument(
        "-o",
        "--output",
        type=Path,
        default=None,
        help="Output path (default: conda.toml in the current directory).",
    )
    import_parser.add_argument(
        "--no-install",
        action="store_true",
        default=False,
        help=(
            "Update the manifest and complete lockfile but skip installing"
            " the imported environment. Requires --environment."
        ),
    )
    import_parser.add_argument(
        "--no-lockfile-update",
        action="store_true",
        default=False,
        help=(
            "Only update the manifest. Skip solving, lockfile, and install."
            " Requires --environment."
        ),
    )
    import_parser.add_argument(
        "--force-reinstall",
        action="store_true",
        default=False,
        help=(
            "Remove and recreate an existing inactive target prefix. Requires"
            " --environment and cannot be combined with --no-install or"
            " --no-lockfile-update."
        ),
    )


def execute_workspace(args: argparse.Namespace) -> int:
    """Main entry point for ``conda workspace``."""
    subcmd = args.subcmd

    if subcmd is None:
        generate_workspace_parser().print_help()
        return 0

    json_result = (
        bool(getattr(args, "json", False))
        or conda_context.console == DEFAULT_JSON_REPORTER_BACKEND
    ) and subcmd in {
        "add",
        "platform",
        "update",
        "remove",
        "install",
        "lock",
        "clean",
        "import",
        "archive",
    }
    if json_result:
        captured = StringIO()
        try:
            with redirect_stdout(captured):
                result = _dispatch_workspace(args, subcmd)
        except DryRunExit:
            result = 0
        except CondaError as exc:
            return _handle_error(exc)
        if result != 0:
            sys.stderr.write(captured.getvalue())
            return result

        render({"success": True, **getattr(args, "json_result", {})})
        return 0

    try:
        return _dispatch_workspace(args, subcmd)
    except (CondaSystemExit, DryRunExit):
        raise
    except CondaError as exc:
        return _handle_error(exc)


def _dispatch_workspace(args: argparse.Namespace, subcmd: str) -> int:
    if subcmd == "init":
        from .workspace.init import execute_init

        return execute_init(args)
    elif subcmd == "install":
        from .workspace.install import execute_install

        return execute_install(args)
    elif subcmd == "lock":
        from .workspace.lock import execute_lock

        return execute_lock(args)
    elif subcmd == "export":
        from .workspace.export import execute_export

        return execute_export(args)
    elif subcmd == "sbom":
        from .workspace.sbom import execute_sbom

        return execute_sbom(args)
    elif subcmd == "list":
        from .workspace.list import execute_list

        return execute_list(args)
    elif subcmd == "envs":
        from .workspace.list import execute_list

        args.envs = True
        return execute_list(args)
    elif subcmd == "info":
        from .workspace.info import execute_info

        return execute_info(args)
    elif subcmd == "add":
        from .workspace.add import execute_add

        return execute_add(args)
    elif subcmd == "update":
        from .workspace.update import execute_update

        return execute_update(args)
    elif subcmd == "remove":
        from .workspace.remove import execute_remove

        return execute_remove(args)
    elif subcmd == "platform":
        from .workspace.platform import execute_platform

        return execute_platform(args)
    elif subcmd == "clean":
        from .workspace.clean import execute_clean

        return execute_clean(args)
    elif subcmd == "activate":
        from .workspace.activate import execute_activate

        return execute_activate(args)
    elif subcmd == "run":
        from .workspace.run import execute_run

        return execute_run(args)
    elif subcmd == "shell":
        from .workspace.shell import execute_shell

        return execute_shell(args)
    elif subcmd == "import":
        from .workspace.import_manifest import execute_import

        return execute_import(args)
    elif subcmd == "archive":
        from .workspace.archive import execute_archive

        return execute_archive(args)
    elif subcmd == "image":
        from .workspace.image import execute_image

        return execute_image(args)
    elif subcmd == "ship":
        from .workspace.ship import execute_ship

        return execute_ship(args)
    elif subcmd == "unarchive":
        from .workspace.archive import execute_unarchive

        return execute_unarchive(args)
    elif subcmd == "quickstart":
        from .workspace.quickstart import execute_quickstart

        return execute_quickstart(args)
    else:
        generate_workspace_parser().print_help()
        return 0


def generate_task_parser() -> argparse.ArgumentParser:
    """Build and return the task parser — used by sphinxarg.ext for docs."""
    parser = argparse.ArgumentParser(
        prog="conda task",
        description="Run, list, and manage tasks.",
        add_help=False,
    )
    configure_task_parser(parser)
    return parser


def configure_task_parser(parser: argparse.ArgumentParser) -> None:
    """Set up ``conda task`` CLI with subcommands."""
    add_parser_help(parser)
    parser.add_argument(
        "--version", action="version", version=f"conda-workspaces {__version__}"
    )

    parser.add_argument(
        "--file",
        "-f",
        type=Path,
        default=None,
        help="Path to a specific task file instead of auto-detection.",
    )

    sub = parser.add_subparsers(dest="subcmd")

    run_parser = sub.add_parser("run", help="Run a task.", add_help=False)
    add_parser_help(run_parser)
    add_output_and_prompt_options(run_parser)
    run_parser.add_argument(
        "-e",
        "--environment",
        default=None,
        help="Workspace environment to run in.",
    )
    run_parser.add_argument("task_name", help="Name of the task to run.")
    run_parser.add_argument(
        "task_args",
        nargs="*",
        default=[],
        help="Arguments to pass to the task.",
    )
    run_parser.add_argument(
        "--clean-env",
        action="store_true",
        default=False,
        help="Run in a clean environment (minimal env vars).",
    )
    run_parser.add_argument(
        "--skip-deps",
        action="store_true",
        default=False,
        help="Skip dependency tasks, run only the named task.",
    )
    run_parser.add_argument(
        "--cwd",
        type=Path,
        default=None,
        help="Override the working directory for the task.",
    )
    run_parser.add_argument(
        "--templated",
        action="store_true",
        default=False,
        help="Treat the command as a Jinja2 template (for ad-hoc commands).",
    )

    list_parser = sub.add_parser("list", help="List available tasks.", add_help=False)
    add_parser_help(list_parser)
    add_output_and_prompt_options(list_parser)

    add_task_parser = sub.add_parser(
        "add", help="Add a task to the manifest.", add_help=False
    )
    add_parser_help(add_task_parser)
    add_output_and_prompt_options(add_task_parser)
    add_task_parser.add_argument("task_name", help="Name for the new task.")
    add_task_parser.add_argument("cmd", help="Command string for the task.")
    add_task_parser.add_argument(
        "--depends-on",
        nargs="*",
        default=[],
        help="Tasks this task depends on.",
    )
    add_task_parser.add_argument(
        "--description",
        default=None,
        help="Human-readable description.",
    )

    rm_parser = sub.add_parser(
        "remove", help="Remove a task from the manifest.", add_help=False
    )
    add_parser_help(rm_parser)
    add_output_and_prompt_options(rm_parser)
    rm_parser.add_argument("task_name", help="Name of the task to remove.")

    export_parser = sub.add_parser(
        "export",
        help="Export tasks to conda.toml format.",
        add_help=False,
    )
    add_parser_help(export_parser)
    add_output_and_prompt_options(export_parser)
    export_parser.add_argument(
        "-o",
        "--output",
        type=Path,
        default=None,
        help="Write to a file instead of stdout.",
    )


def execute_task(args: argparse.Namespace) -> int:
    """Main entry point for ``conda task``."""
    subcmd = args.subcmd

    if subcmd is None:
        if hasattr(args, "task_name") and args.task_name:
            subcmd = "run"
        else:
            generate_task_parser().print_help()
            return 0

    try:
        return _dispatch_task(args, subcmd)
    except (CondaSystemExit, DryRunExit):
        raise
    except CondaError as exc:
        return _handle_error(exc)


def _dispatch_task(args: argparse.Namespace, subcmd: str) -> int:
    if subcmd == "run":
        from .task.run import execute_run

        return execute_run(args)
    elif subcmd == "list":
        from .task.list import execute_list

        return execute_list(args)
    elif subcmd == "add":
        from .task.add import execute_add

        return execute_add(args)
    elif subcmd == "remove":
        from .task.remove import execute_remove

        return execute_remove(args)
    elif subcmd == "export":
        from .task.export import execute_export

        return execute_export(args)
    else:
        generate_task_parser().print_help()
        return 0
