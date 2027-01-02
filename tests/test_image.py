"""Behavioral tests for workspace image preparation and Buildx execution."""

from __future__ import annotations

import json
import subprocess
import tarfile
from contextlib import nullcontext
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from conda.base.context import context as conda_context

from conda_workspaces.context import WorkspaceContext
from conda_workspaces.exceptions import (
    ArchiveError,
    CondaWorkspacesError,
    EnvironmentNotFoundError,
    LockfileNotFoundError,
    LockfileStaleError,
    PlatformError,
)
from conda_workspaces.image import WorkspaceImage
from conda_workspaces.manifests import detect_and_parse

if TYPE_CHECKING:
    from collections.abc import Callable

    from conda_workspaces.models import WorkspaceConfig

    from .conftest import SnapshotTree


@pytest.mark.parametrize(
    "name",
    ["image-test", "image test"],
    ids=["plain", "spaces"],
)
def test_image_preview_preserves_workspace_and_command_argv(
    image_workspace: Callable[..., tuple[WorkspaceConfig, WorkspaceContext]],
    monkeypatch: pytest.MonkeyPatch,
    snapshot_tree: SnapshotTree,
    tmp_path: Path,
    name: str,
) -> None:
    config, ctx = image_workspace()
    config.name = name
    output = tmp_path / "result.oci.tar"
    command = ("python", "-c", 'print("hello")\nRUN touch unwanted', "--json")
    before = snapshot_tree(tmp_path)

    def no_docker(command: str) -> None:
        raise AssertionError(f"Preview must not look up {command}")

    monkeypatch.setattr("conda_workspaces.image.shutil.which", no_docker)
    image = WorkspaceImage.prepare(
        config,
        ctx,
        environment="default",
        platform="linux-64",
        command=command,
        output=output,
    )
    preview = image.preview()

    recipe = str(preview["recipe"])
    cmd_line = next(line for line in recipe.splitlines() if line.startswith("CMD "))
    assert json.loads(cmd_line[4:]) == list(command)
    assert "\nRUN touch unwanted" not in recipe
    assert preview["oci_platform"] == "linux/amd64"
    assert preview["workspace"] == f"/workspaces/{name}"
    assert preview["prefix"] == f"/workspaces/{name}/.conda/envs/default"
    assert preview["files"] == ["app.py", "conda.lock", "conda.toml"]
    assert preview["build_packages"] == ["conda_workspaces"]
    assert snapshot_tree(tmp_path) == before
    assert not output.exists()


@pytest.mark.parametrize(
    "name",
    [
        None,
        "",
        "../escape",
        "project\nRUN true",
        "image${PATH}",
        "image's workspace",
    ],
    ids=[
        "missing",
        "empty",
        "traversal",
        "newline",
        "dollar",
        "apostrophe",
    ],
)
def test_image_rejects_missing_or_unsafe_workspace_name(
    image_workspace: Callable[..., tuple[WorkspaceConfig, WorkspaceContext]],
    tmp_path: Path,
    name: str | None,
) -> None:
    config, ctx = image_workspace()
    config.name = name

    with pytest.raises(CondaWorkspacesError, match="workspace name"):
        WorkspaceImage.prepare(
            config,
            ctx,
            environment="default",
            platform="linux-64",
            command=("python", "app.py"),
            output=tmp_path / "result.oci.tar",
        )


@pytest.mark.skipif(not Path("/bin/bash").is_file(), reason="requires /bin/bash")
@pytest.mark.parametrize(
    "existing", ["absent", "directory", "file", "symlink"], ids=str
)
def test_image_rejects_occupied_workspace_in_base(
    image_workspace: Callable[..., tuple[WorkspaceConfig, WorkspaceContext]],
    tmp_path: Path,
    existing: str,
) -> None:
    config, ctx = image_workspace()
    image = WorkspaceImage.prepare(
        config,
        ctx,
        environment="default",
        platform="linux-64",
        command=("python", "app.py"),
        output=tmp_path / "result.oci.tar",
    )
    sources = image.recipe().split(" AS sources\n", 1)[1]
    command = json.loads(
        next(
            line for line in sources.splitlines() if line.startswith("RUN ")
        ).removeprefix("RUN ")
    )
    assert command[-1] == "/workspaces/image-test"
    root = tmp_path / "workspaces" / "image-test"
    sibling = root.parent / "other-project"
    sibling.mkdir(parents=True)
    (sibling / "application").write_text("preserve other workspace")
    command[-1] = str(root)
    if existing == "directory":
        root.mkdir()
        (root / "old-package").write_text("preserve")
    elif existing == "file":
        root.write_text("preserve")
    elif existing == "symlink":
        root.symlink_to(tmp_path / "missing-workspace", target_is_directory=True)

    result = subprocess.run(command, capture_output=True, text=True, check=False)

    assert result.returncode == (0 if existing == "absent" else 1)
    assert (sibling / "application").read_text() == "preserve other workspace"
    if existing != "absent":
        assert "Base image already contains" in result.stderr
    if existing == "directory":
        assert (root / "old-package").read_text() == "preserve"
    elif existing == "file":
        assert root.read_text() == "preserve"
    elif existing == "symlink":
        assert root.is_symlink()


@pytest.mark.parametrize(
    "overrides, message",
    [
        ({"command": ()}, "Provide an application command"),
        ({"command": ("python", "\0")}, "Provide an application command"),
        ({"output": None}, "Choose exactly one"),
        ({"load": True}, "Choose exactly one"),
        ({"output": None, "load": True}, "require at least one"),
        ({"output": None, "push": True}, "require at least one"),
        ({"base_image": "debian\nRUN touch unwanted"}, "Invalid container image"),
        ({"tags": ("--output=type=local,dest=unwanted",)}, "Invalid container image"),
        ({"builder": "--help"}, "Invalid Buildx builder"),
    ],
    ids=[
        "missing-command",
        "nul-command",
        "missing-destination",
        "multiple-destinations",
        "load-without-tag",
        "push-without-tag",
        "dockerfile-injection",
        "tag-option-injection",
        "builder-option-injection",
    ],
)
def test_image_rejects_invalid_build_arguments(
    image_workspace: Callable[..., tuple[WorkspaceConfig, WorkspaceContext]],
    tmp_path: Path,
    overrides: dict[str, object],
    message: str,
) -> None:
    config, ctx = image_workspace()
    options = {
        "environment": "default",
        "platform": "linux-64",
        "command": ("python", "app.py"),
        "output": tmp_path / "result.oci.tar",
        **overrides,
    }
    with pytest.raises(CondaWorkspacesError, match=message):
        WorkspaceImage.prepare(config, ctx, **options)


@pytest.mark.parametrize(
    "source",
    ["manifest", "lock-comment"],
    ids=str,
)
def test_image_rejects_credentials_in_raw_workspace_inputs(
    image_workspace: Callable[..., tuple[WorkspaceConfig, WorkspaceContext]],
    tmp_path: Path,
    source: str,
) -> None:
    manifest_extra = (
        '[tasks]\nleak = "curl https://user:secret@repo.example/private"\n'
        if source == "manifest"
        else ""
    )
    config, ctx = image_workspace(
        manifest_extra=manifest_extra,
    )
    if source == "lock-comment":
        lock = ctx.root / "conda.lock"
        lock.write_text(
            lock.read_text(encoding="utf-8")
            + "\n# https://user:secret@repo.example/private\n",
            encoding="utf-8",
        )

    with pytest.raises(ArchiveError, match="credentials embedded"):
        WorkspaceImage.prepare(
            config,
            ctx,
            environment="default",
            platform="linux-64",
            command=("python", "app.py"),
            output=tmp_path / "result.oci.tar",
        )


def test_image_build_stages_use_root_from_neutral_directory(
    image_workspace: Callable[..., tuple[WorkspaceConfig, WorkspaceContext]],
    tmp_path: Path,
) -> None:
    config, ctx = image_workspace(
        files={
            "conda.py": "raise AssertionError('workspace conda imported')\n",
            "conda_workspaces/__init__.py": (
                "raise AssertionError('workspace conda_workspaces imported')\n"
            ),
        }
    )
    base_image = "example.invalid/nonroot:latest"
    image = WorkspaceImage.prepare(
        config,
        ctx,
        environment="default",
        platform="linux-64",
        command=("python", "app.py"),
        output=tmp_path / "result.oci.tar",
        base_image=base_image,
    )
    recipe = image.recipe()
    assert ctx.root / "conda.py" in image.files
    assert ctx.root / "conda_workspaces" / "__init__.py" in image.files
    sources, remainder = recipe.split(f"FROM {base_image} AS sources\n", 1)[1].split(
        f"FROM {base_image} AS build\n", 1
    )
    build, final = remainder.split(f"FROM {base_image}\n", 1)

    assert sources.startswith("USER 0\n")
    assert build.startswith("USER 0\n")
    assert 'WORKDIR "/build"\nRUN ' in build
    assert f'WORKDIR "{image.workspace}"' not in build
    assert not final.startswith("USER 0\n")


@pytest.mark.parametrize(
    "case, error",
    [
        ("missing", LockfileNotFoundError),
        ("malformed", CondaWorkspacesError),
        ("wrong-version", LockfileStaleError),
        ("missing-environment", LockfileStaleError),
        ("missing-platform", LockfileStaleError),
        ("missing-dependency", LockfileStaleError),
        ("external-package", LockfileStaleError),
    ],
    ids=[
        "missing",
        "malformed",
        "wrong-version",
        "missing-environment",
        "missing-platform",
        "missing-dependency",
        "external-package",
    ],
)
def test_image_requires_a_complete_current_lock(
    image_workspace: Callable[..., tuple[WorkspaceConfig, WorkspaceContext]],
    tmp_path: Path,
    case: str,
    error: type[Exception],
) -> None:
    extra = '[dependencies]\npython = "*"\n' if case == "missing-dependency" else ""
    config, ctx = image_workspace(manifest_extra=extra)
    lock = ctx.root / "conda.lock"
    data = json.loads(lock.read_text(encoding="utf-8"))
    if case == "missing":
        lock.unlink()
    elif case == "malformed":
        lock.write_text("[", encoding="utf-8")
    else:
        if case == "wrong-version":
            data["version"] = 2
        elif case == "missing-environment":
            data["environments"] = {}
        elif case == "missing-platform":
            data["environments"]["default"]["packages"] = {}
        elif case == "external-package":
            data["environments"]["default"]["packages"]["linux-64"] = [
                {"pypi": "https://example.invalid/app.whl"}
            ]
        lock.write_text(json.dumps(data), encoding="utf-8")
    before = lock.read_bytes() if lock.exists() else None

    with pytest.raises(error) as caught:
        WorkspaceImage.prepare(
            config,
            ctx,
            environment="default",
            platform="linux-64",
            command=("python", "app.py"),
            output=tmp_path / "result.oci.tar",
        )

    assert "--frozen" not in str(caught.value)
    assert (lock.read_bytes() if lock.exists() else None) == before


@pytest.mark.parametrize(
    "environment, platform, error",
    [
        ("missing", "linux-64", EnvironmentNotFoundError),
        ("default", "linux-aarch64", PlatformError),
        ("default", "win-64", PlatformError),
    ],
    ids=["undefined-environment", "undeclared-linux-platform", "undeclared-windows"],
)
def test_image_rejects_undefined_environment_or_platform(
    image_workspace: Callable[..., tuple[WorkspaceConfig, WorkspaceContext]],
    tmp_path: Path,
    environment: str,
    platform: str,
    error: type[Exception],
) -> None:
    config, ctx = image_workspace()
    with pytest.raises(error):
        WorkspaceImage.prepare(
            config,
            ctx,
            environment=environment,
            platform=platform,
            command=("python", "app.py"),
            output=tmp_path / "result.oci.tar",
        )


@pytest.mark.parametrize(
    "platform, oci_platform",
    [
        ("linux-64", "linux/amd64"),
        ("linux-aarch64", "linux/arm64"),
        ("osx-arm64", None),
        ("win-64", None),
    ],
    ids=["amd64", "arm64", "macos", "windows"],
)
def test_image_only_builds_supported_linux_targets(
    image_workspace: Callable[..., tuple[WorkspaceConfig, WorkspaceContext]],
    tmp_path: Path,
    platform: str,
    oci_platform: str | None,
) -> None:
    config, ctx = image_workspace(platforms=(platform,))
    options = {
        "environment": "default",
        "platform": platform,
        "command": ("python", "app.py"),
        "output": tmp_path / "result.oci.tar",
    }
    if oci_platform is None:
        with pytest.raises(CondaWorkspacesError, match="currently support linux"):
            WorkspaceImage.prepare(config, ctx, **options)
    else:
        assert (
            WorkspaceImage.prepare(config, ctx, **options).oci_platform == oci_platform
        )


@pytest.mark.parametrize(
    "assignment",
    [
        "s3cret",
        "=s3cret",
        "1A=s3cret",
        "A-B=s3cret",
        "A=s3cret\nRUN true",
        "A=s3cret\0",
        "PATH=s3cret",
        "CONDA_PREFIX=s3cret",
        "CONDARC=s3cret",
        "_CONDA_ROOT=s3cret",
        "BASH_ENV=s3cret",
        "PS2=s3cret",
        "PPID=s3cret",
        "UID=s3cret",
        "PS1=s3cret",
    ],
    ids=[
        "no-value",
        "no-name",
        "digit",
        "hyphen",
        "newline",
        "null",
        "path",
        "conda",
        "conda-config",
        "conda-internal",
        "sourced-by-bash",
        "changed-by-bash",
        "read-only-in-bash",
        "read-only-unless-inherited",
        "removed-by-bash",
    ],
)
def test_image_rejects_unusable_env_vars_without_showing_values(
    image_workspace: Callable[..., tuple[WorkspaceConfig, WorkspaceContext]],
    tmp_path: Path,
    assignment: str,
) -> None:
    config, ctx = image_workspace()

    with pytest.raises(CondaWorkspacesError, match="--env-var") as error:
        WorkspaceImage.prepare(
            config,
            ctx,
            environment="default",
            platform="linux-64",
            command=("python", "app.py"),
            output=tmp_path / "result.oci.tar",
            env_vars=(assignment,),
        )

    assert "s3cret" not in str(error.value)


@pytest.mark.parametrize(
    ("assignments", "expected_lines", "expected_values"),
    [
        (("A=b=c",), ['ENV A="b=c"'], {"A": "b=c"}),
        (("A=",), ['ENV A=""'], {"A": ""}),
        (
            ("A=$HOME ${X} \"q\" 's' \\",),
            ['ENV A="\\$HOME \\${X} \\"q\\" \'s\' \\\\"'],
            {"A": "$HOME ${X} \"q\" 's' \\"},
        ),
        (("A=1", "B=2", "A=3"), ['ENV A="3"', 'ENV B="2"'], {"A": "3", "B": "2"}),
    ],
    ids=["equals", "empty", "special-characters", "repeated"],
)
def test_image_env_vars_are_literal_runtime_defaults(
    image_workspace: Callable[..., tuple[WorkspaceConfig, WorkspaceContext]],
    tmp_path: Path,
    assignments: tuple[str, ...],
    expected_lines: list[str],
    expected_values: dict[str, str],
) -> None:
    config, ctx = image_workspace()
    image = WorkspaceImage.prepare(
        config,
        ctx,
        environment="default",
        platform="linux-64",
        command=("python", "app.py"),
        output=tmp_path / "result.oci.tar",
        env_vars=assignments,
    )
    build, final = image.recipe().split(" AS build\n", 1)[1].split("\nFROM ", 1)

    assert [
        line
        for line in final.splitlines()
        if line.startswith("ENV ") and not line.startswith("ENV PATH=")
    ] == expected_lines
    assert not [name for name in expected_values if f"ENV {name}=" in build]
    entrypoint_arguments = json.loads(build.splitlines()[-1].split(" ", 2)[2])
    assert entrypoint_arguments[-len(expected_values) :] == list(expected_values)
    assert image.preview()["env_vars"] == expected_values


@pytest.mark.parametrize(
    ("manifest_extra", "env_vars", "cuda", "build_lines", "final_lines"),
    [
        ("", (), None, [], []),
        (
            '[system-requirements]\ncuda = "12.4"\n',
            ("NVIDIA_REQUIRE_CUDA=cuda>=12.6",),
            "12.4",
            ['ENV CONDA_OVERRIDE_CUDA="12.4"'],
            [
                'ENV NVIDIA_REQUIRE_CUDA="cuda>=12.4"',
                'ENV NVIDIA_REQUIRE_CUDA="cuda>=12.6"',
            ],
        ),
    ],
    ids=["no-cuda", "cuda"],
)
def test_image_builds_for_declared_cuda(
    image_workspace: Callable[..., tuple[WorkspaceConfig, WorkspaceContext]],
    tmp_path: Path,
    manifest_extra: str,
    env_vars: tuple[str, ...],
    cuda: str | None,
    build_lines: list[str],
    final_lines: list[str],
) -> None:
    config, ctx = image_workspace(manifest_extra=manifest_extra)
    image = WorkspaceImage.prepare(
        config,
        ctx,
        environment="default",
        platform="linux-64",
        command=("python", "app.py"),
        output=tmp_path / "result.oci.tar",
        env_vars=env_vars,
    )
    build, final = image.recipe().split(" AS build\n", 1)[1].split("\nFROM ", 1)

    before_install = build.split("\nRUN ", 1)[0].splitlines()
    assert [line for line in before_install if "CUDA" in line] == build_lines
    assert [line for line in final.splitlines() if "CUDA" in line] == final_lines
    assert image.preview()["cuda"] == cuda


@pytest.mark.parametrize("host_cuda", [None, "12.2"], ids=["no-gpu", "older-gpu"])
@pytest.mark.parametrize(
    ("package", "declared", "error"),
    [
        ({"depends": ["__cuda >=12"]}, "", "exact CUDA"),
        ({"constrains": ["__cuda >=12"]}, "", None),
        ({"depends": ["__glibc >=2.17"]}, "", None),
        ({"depends": ["__cuda >=12.4"]}, 'cuda = "12.4"', None),
        ({"depends": ["__cuda >=13"]}, 'cuda = "12.4"', "declared CUDA 12.4"),
        ({"constrains": ["__cuda >=13"]}, 'cuda = "12.4"', "declared CUDA 12.4"),
        (
            {"depends": ["__cuda >=>=12"]},
            'cuda = "12.4"',
            "Cannot build from conda.lock",
        ),
        ({"depends": ["__glibc >=>=2"]}, "", "Cannot build from conda.lock"),
        ({"constrains": ["__glibc >=>=2"]}, "", "Cannot build from conda.lock"),
        ({}, 'cuda = "12.*"', "exact CUDA"),
        ({}, 'cuda = ">=12.4"', "^Invalid version '>=12.4'"),
        ({}, '[dependencies]\n__cuda = ">=12"', "exact CUDA"),
        (
            {},
            (
                'cuda = "12.4"\n[dependencies]\n'
                '__cuda = { version = ">=12", subdir = "linux-64" }'
            ),
            None,
        ),
        ({}, 'cuda = "12.4 @\\nRUN id"', "exact CUDA"),
        ({}, 'cuda = "::__x @\\nRUN id"', "exact CUDA"),
    ],
    ids=[
        "undeclared",
        "undeclared-optional",
        "no-cuda",
        "declared",
        "declared-too-old",
        "declared-too-old-optional",
        "broken-cuda",
        "broken-glibc",
        "broken-glibc-optional",
        "range",
        "operator",
        "direct-dependency",
        "direct-dependency-platform",
        "extra-line",
        "other-name",
    ],
)
def test_image_checks_packages_against_declared_cuda(
    image_workspace: Callable[..., tuple[WorkspaceConfig, WorkspaceContext]],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    package: dict[str, list[str]],
    declared: str,
    error: str | None,
    host_cuda: str | None,
) -> None:
    """The system that builds the image doesn't count."""
    monkeypatch.setattr(conda_context, "_subdir", "osx-arm64")
    monkeypatch.delenv("CONDA_OVERRIDE_CUDA", raising=False)
    if host_cuda:
        monkeypatch.setenv("CONDA_OVERRIDE_CUDA", host_cuda)
    config, _ = image_workspace(manifest_extra=f"[system-requirements]\n{declared}\n")
    manifest = Path(config.manifest_path)
    channel = "https://conda.anaconda.org/conda-forge"
    manifest.write_text(
        manifest.read_text(encoding="utf-8").replace(
            "channels = []", f'channels = ["{channel}"]'
        ),
        encoding="utf-8",
    )
    url = f"{channel}/linux-64/gpu-tool-1.0-0.conda"
    lock = manifest.with_name("conda.lock")
    data = json.loads(lock.read_text(encoding="utf-8"))
    data["environments"]["default"] = {
        "channels": [{"url": channel}],
        "packages": {"linux-64": [{"conda": url}]},
    }
    data["packages"] = [{"conda": url, "sha256": "a" * 64, **package}]
    lock.write_text(json.dumps(data), encoding="utf-8")
    _, config = detect_and_parse(manifest)

    with (
        nullcontext()
        if error is None
        else pytest.raises(CondaWorkspacesError, match=error)
    ):
        WorkspaceImage.prepare(
            config,
            WorkspaceContext(config),
            environment="default",
            platform="linux-64",
            command=("python", "app.py"),
            output=tmp_path / "result.oci.tar",
        )


@pytest.mark.parametrize(
    ("environment", "platform", "cuda"),
    [
        ("next", "linux-64", "13.0"),
        ("next", "new-gpu", "13.2"),
        ("default", "linux-64", None),
    ],
    ids=["environment", "platform", "outdated"],
)
def test_image_only_checks_selected_environment_and_platform(
    image_workspace: Callable[..., tuple[WorkspaceConfig, WorkspaceContext]],
    tmp_path: Path,
    environment: str,
    platform: str,
    cuda: str | None,
) -> None:
    """The lock of the default environment lacks a package from the manifest."""
    config, _ = image_workspace(
        manifest_extra=(
            '[system-requirements]\ncuda = "12.4"\n[dependencies]\npython = "*"\n'
            '[feature.next.system-requirements]\ncuda = "13.0"\n[environments]\n'
            'next = { features = ["next"], no-default-feature = true }\n'
        )
    )
    manifest = Path(config.manifest_path)
    manifest.write_text(
        manifest.read_text(encoding="utf-8").replace(
            'platforms = ["linux-64"]',
            'platforms = ["linux-64", '
            '{ name = "new-gpu", platform = "linux-64", cuda = "13.2" }]',
        ),
        encoding="utf-8",
    )
    lock = manifest.with_name("conda.lock")
    data = json.loads(lock.read_text(encoding="utf-8"))
    data["environments"] = dict.fromkeys(
        ("default", "next"),
        {"channels": [], "packages": {"linux-64": [], "new-gpu": []}},
    )
    lock.write_text(json.dumps(data), encoding="utf-8")
    _, config = detect_and_parse(manifest)

    with (
        pytest.raises(LockfileStaleError, match="python")
        if cuda is None
        else nullcontext()
    ):
        image = WorkspaceImage.prepare(
            config,
            WorkspaceContext(config),
            environment=environment,
            platform=platform,
            command=("python", "app.py"),
            output=tmp_path / "result.oci.tar",
        )
        assert image.cuda == cuda


def test_image_install_does_not_depend_on_other_project_files(
    image_workspace: Callable[..., tuple[WorkspaceConfig, WorkspaceContext]],
    tmp_path: Path,
) -> None:
    config, ctx = image_workspace(
        manifest_extra='[activation]\nscripts = ["scripts/activate $[1].sh"]\n',
        files={"scripts/activate $[1].sh": "export APP_READY=yes\n"},
    )
    image = WorkspaceImage.prepare(
        config,
        ctx,
        environment="default",
        platform="linux-64",
        command=("python", "app.py"),
        output=tmp_path / "result.oci.tar",
    )
    build, final = image.recipe().split(" AS build\n", 1)[1].split("\nFROM ", 1)

    def copied_sources(stage: str) -> list[list[str]]:
        prefix = "COPY --from=sources "
        return [
            json.loads(line.removeprefix(prefix))
            for line in stage.splitlines()
            if line.startswith(prefix)
        ]

    root = "/workspaces/image-test"
    before_install, _ = build.split("\nRUN ", 1)
    assert "workspace.tar.gz" not in build
    assert copied_sources(before_install) == [
        [f"{root}/conda.lock", f"{root}/conda.lock"],
        [f"{root}/conda.toml", f"{root}/conda.toml"],
        [
            f"{root}/scripts/activate \\$[[]1].sh",
            f"{root}/scripts/activate \\$[1].sh",
        ],
    ]
    assert copied_sources(final) == [[root, root]]


def test_image_copies_environment_paths_literally(
    image_workspace: Callable[..., tuple[WorkspaceConfig, WorkspaceContext]],
    tmp_path: Path,
) -> None:
    config, ctx = image_workspace(manifest_extra='envs-dir = "envs[1]"\n')
    image = WorkspaceImage.prepare(
        config,
        ctx,
        environment="default",
        platform="linux-64",
        command=("python", "app.py"),
        output=tmp_path / "result.oci.tar",
    )
    root = "/workspaces/image-test"

    assert (
        f'COPY --from=build ["{root}/envs[[]1]/default", "{root}/envs[1]/default"]'
        in image.recipe().splitlines()
    )


def test_image_copies_activation_and_application_sources_from_manifest_directory(
    image_workspace: Callable[..., tuple[WorkspaceConfig, WorkspaceContext]],
    tmp_path: Path,
) -> None:
    config, ctx = image_workspace(
        manifest_extra='[activation]\nscripts = ["activate.sh"]\n',
        files={
            "activate.sh": "export APP_READY=yes\n",
            "pkg/app.py": 'print("app")\n',
        },
    )
    image = WorkspaceImage.prepare(
        config,
        ctx,
        environment="default",
        platform="linux-64",
        command=("python", "app.py"),
        output=tmp_path / "result.oci.tar",
    )
    assert ctx.root / "activate.sh" in image.files
    assert ctx.root / "pkg" / "app.py" in image.files


@pytest.mark.parametrize(
    "envs_dir",
    ["runtime-envs", "runtime envs"],
    ids=["plain", "spaces"],
)
@pytest.mark.parametrize(
    "name",
    ["image-test", "image test"],
    ids=["plain", "spaces"],
)
def test_image_uses_custom_environment_path_without_archiving_host_environment(
    image_workspace: Callable[..., tuple[WorkspaceConfig, WorkspaceContext]],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    envs_dir: str,
    name: str,
) -> None:
    config, ctx = image_workspace(
        files={
            f"{envs_dir}/default/package-{index}.txt": "installed package"
            for index in range(20)
        },
    )
    config.envs_dir = envs_dir
    config.name = name
    monkeypatch.setattr("conda_workspaces.archive.MAX_ARCHIVE_CANDIDATES", 10)

    image = WorkspaceImage.prepare(
        config,
        ctx,
        environment="default",
        platform="linux-64",
        command=("python", "app.py"),
        output=tmp_path / "result.oci.tar",
    )

    assert image.workspace == f"/workspaces/{name}"
    assert image.prefix == f"/workspaces/{name}/{envs_dir}/default"
    assert image.preview()["prefix"] == image.prefix
    assert all(not file.is_relative_to(ctx.envs_dir) for file in image.files)
    copy = next(
        line
        for line in image.recipe().splitlines()
        if line.startswith("COPY --from=build [")
    )
    assert json.loads(copy.removeprefix("COPY --from=build ")) == [
        image.prefix,
        image.prefix,
    ]
    install_commands = [
        json.loads(line[line.index("[") :])
        for line in image.recipe().splitlines()
        if line.startswith("RUN ") and '"install"' in line and '"workspace"' in line
    ]
    assert len(install_commands) == 2
    for command in install_commands:
        assert command[command.index("--prefix") + 1] == image.prefix
        assert f"{image.workspace}/conda.toml" in command
        assert command[:5] == [
            "/opt/conda/bin/python",
            "-m",
            "conda",
            "workspace",
            "--file",
        ]
        assert "--frozen" in command
    assert install_commands[0][-1] == "--download-only"
    assert "--download-only" not in install_commands[1]
    assert "RUN --network=none " + json.dumps(install_commands[1]) in image.recipe()

    entrypoint = next(
        line.removeprefix("ENTRYPOINT ")
        for line in image.recipe().splitlines()
        if line.startswith("ENTRYPOINT ")
    )
    assert json.loads(entrypoint)[-1] == (
        f"{image.workspace}/.conda/bin/workspace-entrypoint"
    )

    if Path("/bin/bash").is_file():
        path_assignment = next(
            line.removeprefix("ENV ")
            for line in image.recipe().splitlines()
            if line.startswith("ENV PATH=")
        )
        result = subprocess.run(
            ["/bin/bash", "-ec", path_assignment + '\nprintf "%s" "$PATH"'],
            env={"PATH": "/usr/bin:/bin"},
            capture_output=True,
            text=True,
            check=True,
        )
        assert result.stdout == (
            f"{image.prefix}/bin:{image.workspace}/.conda/bin:/usr/bin:/bin"
        )


@pytest.mark.parametrize(
    "component", ["envs-dir", "environment-name"], ids=["envs-dir", "environment"]
)
@pytest.mark.parametrize(
    "name",
    ["runtime${PATH}", "runtime's envs", "runtime\nRUN id\n#", "runtime:envs"],
    ids=["dollar", "apostrophe", "line-break", "colon"],
)
def test_image_rejects_unsupported_characters_in_environment_prefix(
    image_workspace: Callable[..., tuple[WorkspaceConfig, WorkspaceContext]],
    tmp_path: Path,
    component: str,
    name: str,
) -> None:
    environment = name if component == "environment-name" else "default"
    config, ctx = image_workspace(
        manifest_extra=f"[environments]\n{json.dumps(environment)} = []\n"
    )
    if component == "envs-dir":
        config.envs_dir = name
    else:
        lock = ctx.root / "conda.lock"
        data = json.loads(lock.read_text(encoding="utf-8"))
        data["environments"][environment] = data["environments"]["default"]
        lock.write_text(json.dumps(data), encoding="utf-8")

    with pytest.raises(
        CondaWorkspacesError, match="paths cannot contain|Environment name"
    ):
        WorkspaceImage.prepare(
            config,
            ctx,
            environment=environment,
            platform="linux-64",
            command=("python", "app.py"),
            output=tmp_path / "result.oci.tar",
        )


@pytest.mark.parametrize(
    "extra, files, message",
    [
        (
            (
                '[activation]\nscripts = ["activate.sh"]\n'
                '[workspace.archive]\nexclude = ["activate.sh"]\n'
            ),
            {"activate.sh": "export APP_READY=yes\n"},
            "Archive filters exclude",
        ),
        (
            '[activation]\nscripts = ["missing.sh"]\n',
            {},
            "activation scripts must be regular files",
        ),
        (
            '[activation]\nscripts = ["/outside/activate.sh"]\n',
            {},
            "activation scripts must use workspace-relative paths",
        ),
        (
            '[activation]\nscripts = ["first/activate.sh", "second/activate.sh"]\n',
            {"first/activate.sh": "", "second/activate.sh": ""},
            "activation scripts must have distinct filenames",
        ),
        (
            '[pypi-dependencies]\napp = {path = "pkg", editable = true}\n',
            {"pkg/pyproject.toml": ""},
            "local Python package build",
        ),
        (
            '[pypi-dependencies]\napp = {path = "pkg"}\n',
            {"pkg/pyproject.toml": "", "pkg/app.py": ""},
            "local Python package build",
        ),
        (
            '[target.linux-64.pypi-dependencies]\napp = {path = "pkg"}\n',
            {"pkg/pyproject.toml": "", "pkg/app.py": ""},
            "local Python package build",
        ),
        (
            '[pypi-dependencies]\napp = {git = "https://example.invalid/app.git"}\n',
            {},
            "unsupported Git or URL source",
        ),
        (
            '[pypi-dependencies]\napp = {url = "https://example.invalid/app.whl"}\n',
            {},
            "unsupported Git or URL source",
        ),
        (
            '[workspace.archive]\nexclude = ["conda.lock"]\n',
            {},
            "Archive filters exclude",
        ),
    ],
    ids=[
        "excluded-activation",
        "missing-activation",
        "absolute-activation",
        "duplicate-activation-filenames",
        "editable-package",
        "local-package",
        "target-local-package",
        "git-source",
        "url-source",
        "excluded-lock",
    ],
)
def test_image_rejects_missing_or_unsupported_sources(
    image_workspace: Callable[..., tuple[WorkspaceConfig, WorkspaceContext]],
    tmp_path: Path,
    extra: str,
    files: dict[str, str],
    message: str,
) -> None:
    config, ctx = image_workspace(manifest_extra=extra, files=files)
    with pytest.raises(CondaWorkspacesError, match=message):
        WorkspaceImage.prepare(
            config,
            ctx,
            environment="default",
            platform="linux-64",
            command=("python", "app.py"),
            output=tmp_path / "result.oci.tar",
        )


@pytest.mark.parametrize(
    "member", ["conda.toml", "conda.lock"], ids=["manifest", "lock"]
)
def test_image_rejects_changed_inputs_before_docker(
    image_workspace: Callable[..., tuple[WorkspaceConfig, WorkspaceContext]],
    record_image_builder: Callable[..., list[list[str]]],
    tmp_path: Path,
    member: str,
) -> None:
    config, ctx = image_workspace()
    output = tmp_path / "result.oci.tar"
    image = WorkspaceImage.prepare(
        config,
        ctx,
        environment="default",
        platform="linux-64",
        command=("python", "app.py"),
        output=output,
    )
    path = ctx.root / member
    path.write_bytes(path.read_bytes() + b"\n")
    calls = record_image_builder()

    with pytest.raises(ArchiveError):
        image.build()

    assert calls == []
    assert not output.exists()


@pytest.mark.parametrize("builder", [None, "existing"], ids=["temporary", "existing"])
@pytest.mark.parametrize(
    "destination", ["output", "load", "push"], ids=["oci", "load", "push"]
)
def test_image_build_publishes_after_success_and_only_cleans_its_own_builder(
    image_workspace: Callable[..., tuple[WorkspaceConfig, WorkspaceContext]],
    record_image_builder: Callable[..., list[list[str]]],
    tmp_path: Path,
    builder: str | None,
    destination: str,
) -> None:
    config, ctx = image_workspace(
        manifest_extra=(
            '[workspace.archive]\ncompression = "zst"\ncompression-level = 15\n'
        )
    )
    output = tmp_path / "result.oci.tar"
    image = WorkspaceImage.prepare(
        config,
        ctx,
        environment="default",
        platform="linux-64",
        command=("python", "app.py"),
        tags=("example:v1", "example:latest"),
        output=output if destination == "output" else None,
        load=destination == "load",
        push=destination == "push",
        builder=builder,
    )

    def inspect_build(args: list[str]) -> None:
        assert not output.exists()
        context = Path(args[-1])
        with tarfile.open(context / "workspace.tar.gz") as archive:
            assert set(archive.getnames()) == {"app.py", "conda.lock", "conda.toml"}
        assert (context / "Dockerfile").read_text(encoding="utf-8") == image.recipe()
        assert (context / "tools/conda_workspaces/cli/workspace/install.py").is_file()
        assert not list((context / "tools").rglob("*.pyc"))

    calls = record_image_builder(on_build=inspect_build)
    result = image.build()

    assert result["digest"] == "sha256:" + "a" * 64
    assert [call[2] for call in calls] == (
        ["build"] if builder else ["create", "build", "rm"]
    )
    build = next(call for call in calls if call[2] == "build")
    assert build[build.index("--platform") + 1] == "linux/amd64"
    assert [
        build[index + 1] for index, value in enumerate(build) if value == "--tag"
    ] == ["example:v1", "example:latest"]
    if builder is not None:
        assert build[build.index("--builder") + 1] == builder
    if destination == "output":
        assert output.read_bytes() == b"OCI image archive"
    else:
        assert f"--{destination}" in build
        assert not output.exists()
    assert not Path(build[-1]).exists()


@pytest.mark.parametrize(
    "operation, expected_calls",
    [
        ("create", ["create"]),
        ("build", ["create", "build", "rm"]),
    ],
    ids=["create-failed", "build-failed"],
)
def test_image_build_failure_does_not_publish_partial_oci_archive(
    image_workspace: Callable[..., tuple[WorkspaceConfig, WorkspaceContext]],
    record_image_builder: Callable[..., list[list[str]]],
    tmp_path: Path,
    operation: str,
    expected_calls: list[str],
) -> None:
    config, ctx = image_workspace()
    output = tmp_path / "result.oci.tar"
    image = WorkspaceImage.prepare(
        config,
        ctx,
        environment="default",
        platform="linux-64",
        command=("python", "app.py"),
        output=output,
    )
    calls = record_image_builder(fail_operation=operation)

    with pytest.raises(CondaWorkspacesError, match="Docker Buildx failed"):
        image.build()

    assert [call[2] for call in calls] == expected_calls
    assert not output.exists()


def test_image_cleanup_failure_keeps_successful_artifact(
    image_workspace: Callable[..., tuple[WorkspaceConfig, WorkspaceContext]],
    record_image_builder: Callable[..., list[list[str]]],
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    config, ctx = image_workspace()
    output = tmp_path / "result.oci.tar"
    image = WorkspaceImage.prepare(
        config,
        ctx,
        environment="default",
        platform="linux-64",
        command=("python", "app.py"),
        output=output,
    )
    record_image_builder(fail_operation="rm")

    assert image.build()["success"] is True
    assert output.read_bytes() == b"OCI image archive"
    captured = capsys.readouterr()
    assert "Could not remove temporary Buildx builder" in captured.err
    assert captured.out == ""


@pytest.mark.parametrize(
    "created_during_build", [False, True], ids=["existing", "concurrent"]
)
def test_image_never_overwrites_an_existing_output(
    image_workspace: Callable[..., tuple[WorkspaceConfig, WorkspaceContext]],
    record_image_builder: Callable[..., list[list[str]]],
    tmp_path: Path,
    created_during_build: bool,
) -> None:
    config, ctx = image_workspace()
    output = tmp_path / "result.oci.tar"
    if not created_during_build:
        output.write_bytes(b"existing image")

    def create_output(args: list[str]) -> None:
        output.write_bytes(b"existing image")

    calls = record_image_builder(on_build=create_output)
    with pytest.raises(
        CondaWorkspacesError,
        match="already exists|changed before writing",
    ):
        image = WorkspaceImage.prepare(
            config,
            ctx,
            environment="default",
            platform="linux-64",
            command=("python", "app.py"),
            output=output,
        )
        image.build()

    assert output.read_bytes() == b"existing image"
    assert [call[2] for call in calls] == (
        ["create", "build", "rm"] if created_during_build else []
    )


@pytest.fixture
def task_image(
    image_workspace: Callable[..., tuple[WorkspaceConfig, WorkspaceContext]],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> Callable[..., WorkspaceImage]:
    """Prepare an image for a task, with a user task file and a macOS host."""
    monkeypatch.setattr(conda_context, "_subdir", "osx-arm64")
    user_tasks = tmp_path / "config" / "conda" / "tasks.toml"
    user_tasks.parent.mkdir(parents=True)
    user_tasks.write_text('[tasks]\npersonal = "true"\n', encoding="utf-8")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))

    def prepare(
        tasks: str,
        *,
        task: str = "check",
        environment: str | None = None,
        command: tuple[str, ...] = (),
    ) -> WorkspaceImage:
        config, ctx = image_workspace(
            manifest_extra=(
                "[feature.old.system-requirements]\ncuda = '12.9'\n"
                "[feature.new.system-requirements]\ncuda = '12.10'\n"
                "[environments]\none = []\ntwo = []\n"
                f"old = ['old']\nnew = ['new']\n{tasks}"
            )
        )
        lock = ctx.root / "conda.lock"
        data = json.loads(lock.read_text(encoding="utf-8"))
        for name in config.environments:
            data["environments"][name] = data["environments"]["default"]
        lock.write_text(json.dumps(data), encoding="utf-8")
        return WorkspaceImage.prepare(
            config,
            ctx,
            environment=environment,
            platform="linux-64",
            command=command,
            task=task,
            output=tmp_path / "result.oci.tar",
        )

    return prepare


@pytest.mark.parametrize(
    ("tasks", "environment", "expected"),
    [
        ('[tasks]\ncheck = "true"', None, ["default"]),
        ('[tasks.check]\ncmd = "true"\ndefault-environment = "one"', None, ["one"]),
        ('[tasks.check]\ncmd = "true"\ndefault-environment = "one"', "two", ["two"]),
        (
            (
                '[tasks]\nprepare = "true"\n[tasks.check]\ncmd = "true"\n'
                'depends-on = [{ task = "prepare", environment = "one" }]'
            ),
            "two",
            ["two", "one"],
        ),
        (
            (
                '[tasks.prepare]\ncmd = "true"\ndefault-environment = "two"\n'
                '[tasks.check]\ncmd = "true"\ndepends-on = ["prepare"]'
            ),
            None,
            ["default", "two"],
        ),
        (
            (
                '[tasks.prepare]\ncmd = "true"\ndefault-environment = "two"\n'
                '[tasks.check]\ncmd = "true"\ndepends-on = ["prepare"]'
            ),
            "one",
            ["one"],
        ),
        (
            (
                '[tasks]\ncheck = "true"\n[target.linux-64.tasks.check]\ncmd = "true"\n'
                'default-environment = "one"\n[target.osx-arm64.tasks.check]\n'
                'cmd = "true"\ndefault-environment = "two"'
            ),
            None,
            ["one"],
        ),
        (
            (
                '[tasks.prepare]\ncmd = "true"\ndefault-environment = "two"\n'
                '[tasks.check]\ndepends-on = ["prepare"]'
            ),
            None,
            ["two"],
        ),
        (
            (
                '[tasks]\nprepare = "true"\n[tasks.check]\ndepends-on = ["prepare"]\n'
                'default-environment = "two"'
            ),
            None,
            ["two"],
        ),
    ],
    ids=[
        "default",
        "task-default",
        "override",
        "dependency",
        "dependency-default",
        "override-dependency-default",
        "image-platform",
        "alias",
        "alias-default",
    ],
)
def test_image_installs_the_environments_a_task_needs(
    task_image: Callable[..., WorkspaceImage],
    tasks: str,
    environment: str | None,
    expected: list[str],
) -> None:
    image = task_image(tasks, environment=environment)
    installs = [
        json.loads(line.split(" ", 2 if "--network" in line else 1)[-1])
        for line in image.recipe().splitlines()
        if line.startswith("RUN ") and '"install", "--frozen"' in line
    ]
    prefixes = {name: f"/workspaces/image-test/.conda/envs/{name}" for name in expected}

    assert [
        (command[command.index("--environment") + 1], command[-2 if last else -1])
        for command in installs
        for last in [command[-1] == "--download-only"]
    ] == [item for item in prefixes.items() for _ in range(2)]
    for prefix in prefixes.values():
        assert f'COPY --from=build ["{prefix}", "{prefix}"]' in image.recipe()
        assert f'RUN ["chmod", "-R", "a+rX", "{prefix}"]' in image.recipe()
    preview = image.preview()
    assert preview["task"] == "check"
    assert preview["environment"] == expected[0]
    assert preview["environments"] == prefixes


@pytest.mark.parametrize("environment", [None, "one"], ids=["default", "override"])
def test_image_starts_with_a_task(
    task_image: Callable[..., WorkspaceImage], environment: str | None
) -> None:
    image = task_image(
        '[tasks]\nprepare = "true"\n[tasks.check]\ncmd = "true"\n'
        'depends-on = [{ task = "prepare", environment = "two" }]',
        environment=environment,
    )
    final = image.recipe().rsplit("\nFROM ", 1)[1].splitlines()
    override = ["-e", environment] if environment else []

    assert (
        "ENTRYPOINT "
        + json.dumps(
            [
                "/opt/conda/bin/conda",
                "task",
                "--file",
                "/workspaces/image-test/conda.toml",
                "run",
                *override,
                "--",
                "check",
            ]
        )
        in final
    )
    assert "CMD []" in final
    assert 'COPY --from=build ["/opt/conda", "/opt/conda"]' in final
    sources = image.recipe().split(" AS sources\n", 1)[1].split("\nFROM ", 1)[0]
    # Commands such as "conda workspace init" create private manifests.
    assert 'RUN ["chmod", "a+r", "/workspaces/image-test/conda.toml"]' in sources
    assert '"/workspaces/image-test", "/opt/conda"]' in sources
    # Another environment's programs must not stand in for missing ones.
    assert not [line for line in final if line.startswith("ENV PATH")]


@pytest.mark.parametrize(
    ("tasks", "options", "error"),
    [
        ('[tasks]\nother = "true"', {}, "'check'"),
        ("", {"task": "personal"}, "'personal' not found"),
        (
            '[tasks.check]\ncmd = "true"\ndepends-on = ["personal"]',
            {},
            "'personal' not found",
        ),
        (
            '[target.osx-arm64.tasks]\ncheck = "true"',
            {},
            "not available on linux-64",
        ),
        ('[tasks.check]\ncmd = "true"\ncwd = "../other"', {}, "outside the workspace"),
        ('[tasks.check]\ncmd = "true"\ncwd = "/tmp"', {}, "outside the workspace"),
        (
            '[tasks.check]\ncmd = "true"\ncwd = "../workspace"',
            {},
            "outside the workspace",
        ),
        ('[tasks]\ncheck = "true"', {"command": ("app",)}, "either --task or"),
        ('[tasks]\ncheck = "true"', {"environment": "missing"}, "'missing'"),
        (
            (
                '[tasks]\nprepare = "true"\n[tasks.check]\ncmd = "true"\n'
                'depends-on = [{ task = "prepare", environment = "new" }]\n'
                '[feature.new.dependencies]\npython = "*"'
            ),
            {},
            "does not satisfy manifest",
        ),
        (
            (
                '[tasks]\nprepare = "true"\n[tasks.check]\ncmd = "true"\n'
                'depends-on = [{ task = "prepare", environment = "new" }]\n'
                '[feature.new.activation]\nscripts = ["missing.sh"]'
            ),
            {},
            "activation scripts must be regular files",
        ),
    ],
    ids=[
        "unknown",
        "user-task",
        "user-dependency",
        "other-platform",
        "parent-directory",
        "absolute-directory",
        "checkout-directory",
        "command",
        "unknown-environment",
        "dependency-not-locked",
        "dependency-script-missing",
    ],
)
def test_image_rejects_tasks_that_cannot_run_in_it(
    task_image: Callable[..., WorkspaceImage],
    tasks: str,
    options: dict[str, object],
    error: str,
) -> None:
    with pytest.raises(CondaWorkspacesError, match=error):
        task_image(tasks, **options)


def test_image_builds_each_environment_for_its_own_cuda(
    task_image: Callable[..., WorkspaceImage],
) -> None:
    image = task_image(
        '[tasks]\nprepare = "true"\ntrain = "true"\n'
        '[tasks.check]\ncmd = "true"\ndepends-on = ['
        '{ task = "prepare", environment = "new" },'
        '{ task = "train", environment = "old" }]'
    )
    build, final = image.recipe().split(" AS build\n", 1)[1].split("\nFROM ", 1)
    steps = [
        line if line.startswith("ENV") else json.loads(line.split(" ", 1)[1])[10]
        for line in build.splitlines()
        if "CUDA" in line or "--download-only" in line
    ]

    assert steps == [
        'ENV CONDA_OVERRIDE_CUDA=""',
        "default",
        'ENV CONDA_OVERRIDE_CUDA="12.10"',
        "new",
        'ENV CONDA_OVERRIDE_CUDA="12.9"',
        "old",
    ]
    assert 'ENV NVIDIA_REQUIRE_CUDA="cuda>=12.10"' in final
    assert image.preview()["cuda"] == "12.10"


def test_image_build_sends_only_python_files_of_the_plugin(
    task_image: Callable[..., WorkspaceImage],
    record_image_builder: Callable[..., list[list[str]]],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    plugin = tmp_path / "plugin"
    (plugin / "cli").mkdir(parents=True)
    for name in ("image.py", ".env", "notes.txt", "cli/main.py", "cli/main.pyc"):
        (plugin / name).touch()
    monkeypatch.setattr(WorkspaceImage, "build_packages", lambda _: {"plugin": plugin})
    sent: list[str] = []

    def inspect_build(args: list[str]) -> None:
        tools = Path(args[-1]) / "tools"
        sent.extend(
            path.relative_to(tools).as_posix()
            for path in sorted(tools.rglob("*"))
            if path.is_file()
        )

    record_image_builder(on_build=inspect_build)
    task_image('[tasks]\ncheck = "true"').build()

    assert sent == ["plugin/cli/main.py", "plugin/image.py"]


def test_image_installs_activation_scripts_of_every_environment(
    task_image: Callable[..., WorkspaceImage],
) -> None:
    image = task_image(
        '[tasks]\nprepare = "true"\n[tasks.check]\ncmd = "true"\n'
        'depends-on = [{ task = "prepare", environment = "new" }]\n'
        '[feature.new.activation]\nscripts = ["app.py"]'
    )

    assert image.install_inputs == ["app.py", "conda.lock", "conda.toml"]


@pytest.mark.parametrize(
    ("workspace", "options", "expected"),
    [
        (
            (
                'platforms = ["linux-64", "osx-arm64"]\n'
                '[feature.mac]\nplatforms = ["osx-arm64"]\n'
                '[environments]\ndefault = ["mac"]\nworker = []\n'
                '[tasks.check]\ncmd = "true"\ndefault-environment = "worker"'
            ),
            {},
            "worker",
        ),
        (
            (
                'platforms = ["osx-arm64"]\n[feature.linux]\nplatforms = ["linux-64"]\n'
                "[environments]\n"
                'worker = { features = ["linux"], no-default-feature = true }\n'
                '[tasks]\ncheck = "true"'
            ),
            {"environment": "worker"},
            "worker",
        ),
        (
            (
                'platforms = ["linux-64", { name = "gpu", platform = "linux-64" }]\n'
                '[environments]\nworker = []\n[tasks]\ncheck = "true"'
            ),
            {"platform": "gpu"},
            "default",
        ),
        (
            (
                'platforms = [{ name = "gpu", platform = "linux-64" }]\n'
                '[environments]\nworker = []\n[tasks]\ncheck = "true"\n'
                '[target.gpu.tasks.check]\ncmd = "true"\n'
                'default-environment = "worker"'
            ),
            {},
            "worker",
        ),
    ],
    ids=["default-not-on-linux", "workspace-not-on-linux", "named", "only-named"],
)
def test_image_selects_the_environment_for_its_platform(
    tmp_path: Path, workspace: str, options: dict[str, str], expected: str
) -> None:
    config = image_config(tmp_path, workspace)

    assert WorkspaceImage.select_environments(
        config, "check", **{"environment": None, "platform": "linux-64", **options}
    ) == [expected]


def test_image_rejects_a_platform_that_the_task_cannot_be_run_for(
    tmp_path: Path,
) -> None:
    config = image_config(
        tmp_path,
        'platforms = ["linux-64", { name = "gpu", platform = "linux-64" }]\n'
        '[tasks]\ncheck = "cpu"\n[target.gpu.tasks]\ncheck = "gpu"',
    )

    with pytest.raises(CondaWorkspacesError, match="'gpu' and 'linux-64'"):
        WorkspaceImage.select_environments(config, "check", None, "gpu")


def image_config(root: Path, workspace: str) -> WorkspaceConfig:
    manifest = root / "conda.toml"
    manifest.write_text(
        f'[workspace]\nname = "image-test"\nchannels = []\n{workspace}',
        encoding="utf-8",
    )
    return detect_and_parse(manifest)[1]
