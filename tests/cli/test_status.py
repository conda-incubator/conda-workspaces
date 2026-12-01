"""Tests for conda_workspaces.cli.status."""

from __future__ import annotations

from io import StringIO

import pytest
from conda.exceptions import CondaError, CondaMultiError, PackagesNotFoundError
from rich.console import Console

from conda_workspaces.cli import status
from conda_workspaces.cli.status import (
    _class_name_to_label,
    _format,
    print_error,
)
from conda_workspaces.exceptions import (
    CondaWorkspacesError,
    EnvironmentNotFoundError,
    SolveError,
)


@pytest.mark.parametrize(
    "class_name, expected",
    [
        ("ArgumentError", "argument"),
        ("AuthenticationError", "authentication"),
        ("BasicClobberError", "basic clobber"),
        ("BinaryPrefixReplacementError", "binary prefix replacement"),
        ("ChannelError", "channel"),
        ("ChecksumMismatchError", "checksum mismatch"),
        ("ClobberError", "clobber"),
        ("CommandNotFoundError", "command not found"),
        ("CondaDependencyError", "conda dependency"),
        ("CondaEnvironmentError", "conda environment"),
        ("CondaError", "conda"),
        ("CondaFileIOError", "conda file IO"),
        ("CondaHTTPError", "conda HTTP"),
        ("CondaHistoryError", "conda history"),
        ("CondaIOError", "conda IO"),
        ("CondaImportError", "conda import"),
        ("CondaIndexError", "conda index"),
        ("CondaKeyError", "conda key"),
        ("CondaMemoryError", "conda memory"),
        ("CondaMultiError", "conda multi"),
        ("CondaOSError", "conda OS"),
        ("CondaSSLError", "conda SSL"),
        ("CondaUpdatePackageError", "conda update package"),
        ("CondaUpgradeError", "conda upgrade"),
        ("CondaValueError", "conda value"),
        ("CondaVerificationError", "conda verification"),
        ("CorruptedEnvironmentError", "corrupted environment"),
        ("CouldntParseError", "couldnt parse"),
        ("CyclicalDependencyError", "cyclical dependency"),
        ("DeprecatedError", "deprecated"),
        ("DirectoryNotACondaEnvironmentError", "directory not a conda environment"),
        ("DirectoryNotFoundError", "directory not found"),
        ("DisallowedPackageError", "disallowed package"),
        ("EncodingError", "encoding"),
        ("EnvironmentFileTypeMismatchError", "environment file type mismatch"),
        ("EnvironmentIsFrozenError", "environment is frozen"),
        ("EnvironmentNotWritableError", "environment not writable"),
        ("JSONDecodeError", "JSON decode"),
        ("KnownPackageClobberError", "known package clobber"),
        ("LinkError", "link"),
        ("LockError", "lock"),
        ("NoBaseEnvironmentError", "no base environment"),
        ("NoChannelsConfiguredError", "no channels configured"),
        ("NoPackagesFoundError", "no packages found"),
        ("NoSpaceLeftError", "no space left"),
        ("NoWritableEnvsDirError", "no writable envs dir"),
        ("NoWritablePkgsDirError", "no writable pkgs dir"),
        ("NotWritableError", "not writable"),
        ("OfflineError", "offline"),
        ("PackageNotInstalledError", "package not installed"),
        ("PackagesNotFoundError", "packages not found"),
        ("PaddingError", "padding"),
        ("ParseError", "parse"),
        ("PathNotFoundError", "path not found"),
        ("PluginError", "plugin"),
        ("ProxyError", "proxy"),
        ("RemoveError", "remove"),
        ("SafetyError", "safety"),
        ("SharedLinkPathClobberError", "shared link path clobber"),
        ("SpecsConfigurationConflictError", "specs configuration conflict"),
        ("TooManyArgumentsError", "too many arguments"),
        ("UnknownPackageClobberError", "unknown package clobber"),
        ("UnsatisfiableError", "unsatisfiable"),
    ],
)
def test_class_name_to_label(class_name, expected):
    assert _class_name_to_label(class_name) == expected


@pytest.mark.parametrize(
    "exc, expected_error, expected_hint",
    [
        (
            EnvironmentNotFoundError("dev", ["default", "test"]),
            "dev",
            "default",
        ),
        (
            SolveError("test", "conflict"),
            "conflict",
            "dependency specifications",
        ),
    ],
    ids=["env-not-found", "solve-error"],
)
def test_print_error_with_hints(capsys, exc, expected_error, expected_hint):
    console = Console(stderr=True, highlight=False, force_terminal=False)
    print_error(console, exc)
    captured = capsys.readouterr()
    assert "Error:" in captured.err
    assert expected_error in captured.err
    assert "Hint:" in captured.err
    assert expected_hint in captured.err


@pytest.mark.parametrize("multi", [False, True], ids=["single-error", "multi-error"])
def test_print_error_preserves_recovery_command(multi: bool) -> None:
    command = "cd '/tmp/workspaces/an example workspace with a long directory name'"
    error: Exception = CondaWorkspacesError("Install failed.", hints=[command])
    if multi:
        error = CondaMultiError([error])
    output = StringIO()
    console = Console(file=output, width=40, highlight=False, force_terminal=False)

    print_error(console, error)

    assert f"Hint: {command}\n" in output.getvalue()


@pytest.mark.parametrize(
    ("exc", "label", "detail"),
    [
        (CondaError("something went wrong"), "conda:", "something went wrong"),
        (
            PackagesNotFoundError(
                ["missing-package=1"], ["https://example.test/channel"]
            ),
            "packages not found:",
            "\n\n  - missing-package=1\n\n",
        ),
    ],
    ids=["generic", "packages-not-found"],
)
def test_print_error_conda_exception(
    capsys: pytest.CaptureFixture[str], exc: Exception, label: str, detail: str
) -> None:
    console = Console(stderr=True, highlight=False, force_terminal=False)
    print_error(console, exc)
    captured = capsys.readouterr()
    assert "Error:" in captured.err
    assert label in captured.err
    assert detail in captured.err
    assert r"\x0a" not in captured.err
    assert "Hint:" not in captured.err


@pytest.mark.parametrize("structured", [False, True], ids=["conda", "workspace"])
@pytest.mark.parametrize("multi", [False, True], ids=["single", "multi"])
@pytest.mark.parametrize(
    "markup",
    [
        "[red]example[/red]",
        "[bold\n]example[/bold\n]",
        "[link=https://example.invalid\n]example[/link\n]",
    ],
    ids=["single-line-tag", "multiline-tag", "multiline-link"],
)
def test_print_error_preserves_newlines_and_escapes_other_controls(
    structured: bool, multi: bool, markup: str
) -> None:
    message = f"Missing packages:\n\n  - {markup}\n"
    message += r"literal \x0a" + "\r\t\x1b[2J\x00\x85"
    error: Exception = (
        CondaWorkspacesError(message) if structured else CondaError(message)
    )
    if multi:
        error = CondaMultiError([error])
    output = StringIO()

    print_error(
        Console(
            file=output,
            width=120,
            highlight=False,
            force_terminal=True,
            color_system="truecolor",
            no_color=False,
        ),
        error,
    )

    rendered = output.getvalue()
    assert f"Missing packages:\n\n  - {markup}\n" in rendered
    assert r"literal \x0a\x0d\x09\x1b[2J\x00\x85" in rendered
    assert rendered.count(r"\x0a") == 1
    assert not any(char in rendered for char in "\r\t\x00\x85")
    assert "\x1b[2J" not in rendered
    assert "\x1b]8" not in rendered


def test_print_error_multi_error_dedup(capsys):
    class FakeMulti(Exception):
        pass

    inner = CondaError("broken")
    multi = FakeMulti()
    multi.errors = [inner, inner]

    console = Console(stderr=True, highlight=False, force_terminal=False)
    print_error(console, multi)
    captured = capsys.readouterr()
    assert captured.err.count("Error:") == 1


@pytest.mark.parametrize(
    "verb, noun, name, kwargs, expected",
    [
        ("Running", "task", "lint", {}, ["Running", "lint", "task"]),
        (
            "Installing",
            "environment",
            "default",
            {"style": "bold blue"},
            ["[bold blue]Installing[/bold blue]", "default", "environment"],
        ),
        ("Running", "task", "lint", {"ellipsis": True}, ["..."]),
        (
            "Running",
            "task",
            "lint",
            {"detail": "echo hello"},
            ["echo hello"],
        ),
        (
            "Skipped",
            "task",
            "lint",
            {"suffix": "cached"},
            ["(cached)"],
        ),
    ],
    ids=["basic", "style", "ellipsis", "detail", "suffix"],
)
def test_format(verb, noun, name, kwargs, expected):
    result = _format(verb, noun, name, **kwargs)
    for substring in expected:
        assert substring in result


def test_format_verb_name_noun_order():
    result = _format("Installed", "environment", "default")
    idx_verb = result.find("Installed")
    idx_name = result.find("default")
    idx_noun = result.find("environment")
    assert idx_verb < idx_name < idx_noun


def test_message_prints_to_console():
    buf = StringIO()
    console = Console(file=buf, highlight=False, force_terminal=False)
    status.message(console, "Installed", "environment", "default")
    output = buf.getvalue()
    assert "Installed" in output
    assert "default" in output
    assert "environment" in output


def test_message_default_style_applied():
    buf = StringIO()
    console = Console(
        file=buf,
        highlight=False,
        force_terminal=True,
        color_system="truecolor",
    )
    status.message(console, "Installed", "environment", "default")
    output = buf.getvalue()
    assert "\x1b[" in output
    assert "Installed" in output


def test_status_output_does_not_emit_untrusted_terminal_controls():
    payload = "task\x1b[2J\x1b]8;;https://example.invalid\x1b\\"
    buf = StringIO()
    console = Console(
        file=buf,
        highlight=False,
        force_terminal=True,
        color_system="truecolor",
    )

    status.message(console, "Running", "task", payload, detail=payload)
    print_error(console, CondaError(payload))

    output = buf.getvalue()
    assert "\x1b[2J" not in output
    assert "\x1b]8;;https://example.invalid" not in output
    assert r"\x1b[2J" in output


@pytest.mark.parametrize("structured", [False, True], ids=["generic", "structured"])
def test_print_error_redacts_url_credentials(structured: bool) -> None:
    secret = "https://user:LEAKME@packages.example.test/private"
    if structured:

        class StructuredError(Exception):
            error_message = f"failed to load {secret}"
            hints = [f"retry with {secret}"]

        error: Exception = StructuredError()
    else:
        error = ValueError(f"failed to load {secret}")
    buffer = StringIO()

    print_error(
        Console(file=buffer, highlight=False, force_terminal=False),
        error,
    )

    output = buffer.getvalue()
    assert "LEAKME" not in output
    assert "user" not in output
