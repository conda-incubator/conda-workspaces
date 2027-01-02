"""Build selected workspace environments with Docker Buildx."""

from __future__ import annotations

import hashlib
import json
import posixpath
import re
import shutil
import subprocess
import sys
import tempfile
import uuid
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

from conda.base.context import context as conda_context
from conda.models.match_spec import MatchSpec
from conda.models.records import PackageRecord
from conda.models.version import VersionOrder

from .archive import (
    WorkspaceArchive,
    collect_archive_files,
    create_archive,
    validate_archive_members_for_create,
)
from .exceptions import (
    CondaWorkspacesError,
    LockfileNotFoundError,
    LockfileStaleError,
)
from .graph import (
    check_tasks_available,
    resolve_execution_order,
    select_task_environments,
)
from .lockfile import (
    MAX_LOCKFILE_BYTES,
    CondaLockLoader,
    load_lockfile_data,
    lockfile_path,
)
from .manifests import find_parser
from .models import ArchiveConfig, Environment, LockfileStatus
from .paths import (
    atomic_binary_writer,
    has_absolute_path_syntax,
    is_path_segment,
    read_regular_file_bytes,
    validate_file_output,
)
from .resolver import resolve_environment

if TYPE_CHECKING:
    from typing import Final

    from .context import WorkspaceContext
    from .models import WorkspaceConfig
    from .resolver import ResolvedEnvironment

DEFAULT_BASE_IMAGE: Final = "debian:bookworm-slim"
BOOTSTRAP_IMAGE: Final = "quay.io/condaforge/miniforge3:26.7.2-0"
BUILD_TOOLS: Final = ("conda>=26.10", "conda-workspaces")
OCI_PLATFORMS: Final = {"linux-64": "linux/amd64", "linux-aarch64": "linux/arm64"}
# The entrypoint runs in bash, which changes most of these. Conda reads the others.
RESERVED_VARIABLES: Final = frozenset(
    """
    _ BASH BASHOPTS BASHPID COMP_WORDBREAKS CONDARC EPOCHREALTIME EPOCHSECONDS EUID
    HISTCMD IFS LINENO OLDPWD OPTERR OPTIND PATH PPID PS1 PS2 PS4 PWD RANDOM SECONDS
    SHELLOPTS SHLVL SRANDOM UID
    """.split()
)
RESERVED_PREFIXES: Final = ("BASH_", "CONDA_", "_CONDA_", "_CE_")


@dataclass
class ImageEnvironment:
    """A workspace environment that an image installs."""

    config: WorkspaceConfig
    resolved: ResolvedEnvironment
    platform: str
    prefix: str

    @classmethod
    def resolve(
        cls, config: WorkspaceConfig, ctx: WorkspaceContext, name: str, platform: str
    ) -> ImageEnvironment:
        """Validate the environment's platform, dependencies and installed path."""
        resolved = resolve_environment(config, name, platform)
        platform = config.resolve_platform_name(
            platform, resolved.platforms or [platform]
        )
        subdir = config.platform_subdir(platform)
        if subdir not in OCI_PLATFORMS:
            raise CondaWorkspacesError(
                "Images currently support linux-64 and linux-aarch64."
            )
        for package, dependency in resolved.pypi_dependencies.items():
            if dependency.path is not None:
                raise CondaWorkspacesError(
                    f"Image dependency '{package}' requires a local Python package "
                    "build, which workspace images do not support yet.",
                    hints=[
                        (
                            "Run the copied application source directly, or lock a "
                            "prebuilt conda package instead."
                        )
                    ],
                )
            if dependency.git or dependency.url:
                raise CondaWorkspacesError(
                    f"Image dependency '{package}' uses an unsupported "
                    "Git or URL source."
                )
        prefix = str(
            PurePosixPath("/workspaces")
            / str(config.name)
            / ctx.env_prefix(name).relative_to(ctx.root).as_posix()
        )
        if any(char in prefix for char in "$':\r\n"):
            raise CondaWorkspacesError(
                "Image environment paths cannot contain dollar signs, apostrophes, "
                "colons or line breaks. They have a special meaning in PATH, conda "
                "activation or Dockerfiles."
            )
        return cls(config, resolved, platform, prefix)

    @property
    def name(self) -> str:
        return self.resolved.name

    @property
    def cuda(self) -> str | None:
        """The CUDA version to build for. ``check_lock`` makes sure it is a number."""
        return self.resolved.system_requirement_version("cuda")

    def check_lock(self, loader: CondaLockLoader) -> None:
        """Raise if this needs local packages or another CUDA version."""
        subdir = self.config.platform_subdir(self.platform)
        specs = loader.explicit_package_specs_for(
            self.platform, self.name, package_platform=subdir
        )
        records = loader.package_records_for(
            self.name, self.platform, package_platform=subdir
        )
        if any(urlsplit(spec).scheme not in {"https", "http"} for spec in specs):
            raise CondaWorkspacesError(
                "Image lockfiles require HTTP or HTTPS package sources. "
                "Local package channels are not available inside the builder."
            )

        cuda = self.cuda
        requirements = [
            *(MatchSpec(spec) for record in records for spec in record.depends),
            *self.resolved.conda_dependencies.values(),
            *self.resolved.system_requirement_specs(),
        ]
        optional = [MatchSpec(spec) for record in records for spec in record.constrains]
        # Conda accepts more than numbers, even text that adds Dockerfile lines.
        if not re.fullmatch(r"[0-9]+(\.[0-9]+)*", cuda or "") and (
            cuda or any(spec.name == "__cuda" for spec in requirements)
        ):
            raise CondaWorkspacesError(
                f"Environment '{self.name}' needs CUDA, but the manifest does "
                "not declare an exact CUDA version to build the image for.",
                hints=[
                    (
                        'Set a version such as cuda = "12.4" on the platform\'s '
                        "entry or in [system-requirements]. If the environment "
                        "doesn't use the default feature, set it in "
                        "[feature.<name>.system-requirements]."
                    )
                ],
            )
        if cuda:
            with conda_context._override("_subdir", subdir):
                declared = PackageRecord.virtual_package("__cuda", cuda)
            for spec in (*requirements, *optional):
                if spec.name == "__cuda" and not spec.match(declared):
                    raise LockfileStaleError(
                        self.config.manifest_path,
                        loader.path,
                        reason=f"{spec} does not match declared CUDA {cuda}",
                    )

    def activation_scripts(self, root: Path) -> set[Path]:
        """Return the activation scripts, which the image has to contain."""
        required = set()
        script_names = set()
        for script in self.resolved.activation_scripts:
            if has_absolute_path_syntax(script) or script.startswith("~"):
                raise CondaWorkspacesError(
                    "Image activation scripts must use workspace-relative paths."
                )
            path = root / script
            if (
                not path.resolve().is_relative_to(root.resolve())
                or path.is_symlink()
                or not path.is_file()
            ):
                raise CondaWorkspacesError(
                    "Image activation scripts must be regular files "
                    "inside the workspace."
                )
            if path.name in script_names:
                raise CondaWorkspacesError(
                    "Image activation scripts must have distinct filenames."
                )
            script_names.add(path.name)
            required.add(path)
        return required


@dataclass
class WorkspaceImage:
    """A validated image recipe and its selected source files.

    Preparation never invokes Docker or changes the workspace. Builds use an
    isolated archive context and publish an OCI archive only after success.
    """

    config: WorkspaceConfig
    environments: list[ImageEnvironment]
    oci_platform: str
    command: tuple[str, ...]
    tags: tuple[str, ...]
    output: Path | None
    load: bool
    push: bool
    base_image: str
    builder: str | None
    files: list[Path]
    input_hashes: dict[str, str]
    workspace: str
    install_inputs: list[str]
    env_vars: dict[str, str]
    task: str | None
    task_environment: str | None

    @classmethod
    def prepare(
        cls,
        config: WorkspaceConfig,
        ctx: WorkspaceContext,
        *,
        environment: str | None,
        platform: str,
        command: tuple[str, ...] = (),
        task: str | None = None,
        tags: tuple[str, ...] = (),
        output: Path | None = None,
        load: bool = False,
        push: bool = False,
        base_image: str = DEFAULT_BASE_IMAGE,
        builder: str | None = None,
        env_vars: tuple[str, ...] = (),
    ) -> WorkspaceImage:
        """Validate the lock, source selection, target, and output without building."""
        if task and command:
            raise CondaWorkspacesError("Provide either --task or a command, not both.")
        if not task and (not command or any("\0" in arg for arg in command)):
            raise CondaWorkspacesError("Provide an application command after --.")
        if sum((output is not None, load, push)) != 1:
            raise CondaWorkspacesError(
                "Choose exactly one of --load, --output, or --push."
            )
        if (load or push) and not tags:
            raise CondaWorkspacesError(
                "--load and --push require at least one -t/--tag."
            )
        for value in (base_image, *tags):
            if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_./:@-]*", value):
                raise CondaWorkspacesError("Invalid container image reference.")
        if builder is not None and not re.fullmatch(
            r"[A-Za-z0-9][A-Za-z0-9_.-]*", builder
        ):
            raise CondaWorkspacesError("Invalid Buildx builder name.")
        defaults = cls.parse_env_vars(env_vars)
        if (
            not config.name
            or not is_path_segment(config.name)
            or any(char in config.name for char in "$'")
        ):
            raise CondaWorkspacesError(
                "Images require a workspace name that is a portable directory name "
                "without dollar signs or apostrophes. "
                "Set the workspace name in the manifest."
            )
        workspace = str(PurePosixPath("/workspaces") / config.name)

        names = (
            cls.select_environments(config, task, environment, platform)
            if task
            else [environment or Environment.DEFAULT_NAME]
        )
        environments = [
            ImageEnvironment.resolve(config, ctx, name, platform) for name in names
        ]
        root = ctx.root
        envs_directory = ctx.envs_dir
        manifest = Path(config.manifest_path)
        lock = lockfile_path(ctx)
        if not lock.exists():
            raise LockfileNotFoundError(names[0], lock)
        try:
            lock_bytes = read_regular_file_bytes(
                lock, maximum_bytes=MAX_LOCKFILE_BYTES, label="workspace lockfile"
            )
            data = load_lockfile_data(lock_bytes)
            WorkspaceArchive.validate_lockfile_credentials(
                data,
                lock_bytes.decode("utf-8"),
            )
            loader = CondaLockLoader(lock, data=data)
            # The build checks system versions inside the image, not on this machine.
            current = loader.check_targets(
                config,
                [(target.name, target.platform) for target in environments],
                match_budget_scope="target",
                virtual_packages=False,
            )
            if current.status != LockfileStatus.UP_TO_DATE:
                raise LockfileStaleError(manifest, lock, reason=current.reason)
            for target in environments:
                target.check_lock(loader)
        except (ValueError, OSError) as exc:
            raise CondaWorkspacesError(f"Cannot build from conda.lock: {exc}") from exc

        files = collect_archive_files(
            root,
            config.archive,
            extra_files=(manifest, lock),
            envs_dir=envs_directory,
        )
        selected = set(files)
        required = {manifest, lock}.union(
            *(target.activation_scripts(root) for target in environments)
        )
        if not required.issubset(selected):
            raise CondaWorkspacesError(
                "Archive filters exclude the manifest, lockfile, "
                "or activation scripts.",
                hints=[
                    (
                        "Adjust [workspace.archive] include/exclude rules "
                        "and track required source files."
                    )
                ],
            )
        if output is not None:
            output = output.expanduser().absolute()
            validate_file_output(output)
            if output.exists():
                raise CondaWorkspacesError(
                    "Image output already exists. Choose a new output path."
                )
            files = [path for path in files if path != output]
        validate_archive_members_for_create(root=root, files=files)
        manifest_bytes = read_regular_file_bytes(
            manifest, maximum_bytes=MAX_LOCKFILE_BYTES, label="workspace manifest"
        )
        manifest_text = manifest_bytes.decode("utf-8")
        WorkspaceArchive.validate_manifest_credentials(manifest_text)
        if config._manifest_text is not None and manifest_text != config._manifest_text:
            raise CondaWorkspacesError(
                "Workspace manifest changed during image preparation. "
                "Retry the command."
            )
        hashes = {
            manifest.relative_to(root).as_posix(): hashlib.sha256(
                manifest_bytes
            ).hexdigest(),
            lock.relative_to(root).as_posix(): hashlib.sha256(lock_bytes).hexdigest(),
        }
        return cls(
            config,
            environments,
            OCI_PLATFORMS[config.platform_subdir(environments[0].platform)],
            command,
            tags,
            output,
            load,
            push,
            base_image,
            builder,
            files,
            hashes,
            workspace,
            sorted(path.relative_to(root).as_posix() for path in required),
            defaults,
            task,
            environment if task else None,
        )

    @staticmethod
    def select_environments(
        config: WorkspaceConfig, task: str, environment: str | None, platform: str
    ) -> list[str]:
        """Return the environments that *task* and its dependencies run in.

        If *task* runs in one itself, that is the first. ``conda task run`` has to
        come to the same result in the image, so this uses the same rules.
        """
        manifest = Path(config.manifest_path)
        declared = find_parser(manifest).parse_tasks(manifest)
        subdir = config.platform_subdir(platform)
        try:
            runtime_platform = resolve_environment(
                config, environment or Environment.DEFAULT_NAME
            ).resolve_platform_name(subdir)
        except CondaWorkspacesError:
            runtime_platform = subdir
        tasks = {
            name: candidate.resolve_for_platform(subdir, runtime_platform)
            for name, candidate in declared.items()
        }
        order = resolve_execution_order(task, tasks)
        check_tasks_available(order, tasks, subdir)
        workspace = f"/workspaces/{config.name}"
        for name in order:
            if platform != subdir and tasks[name] != declared[
                name
            ].resolve_for_platform(subdir, platform):
                raise CondaWorkspacesError(
                    f"Task '{name}' differs between '{platform}' and "
                    f"'{runtime_platform}'. Both are {subdir}, so the image would "
                    f"run the one for '{runtime_platform}'."
                )
            cwd = posixpath.normpath(posixpath.join(workspace, tasks[name].cwd or "."))
            if not PurePosixPath(cwd).is_relative_to(workspace):
                raise CondaWorkspacesError(
                    f"Task '{name}' runs in a directory outside the workspace, "
                    "which the image doesn't contain."
                )
        selected = select_task_environments(task, tasks, order, override=environment)
        start = environment or tasks[task].default_environment
        if not start and any(
            name not in selected and not tasks[name].is_alias for name in order
        ):
            start = Environment.DEFAULT_NAME
        names = [start, *selected.values()] if start else selected.values()
        return list(dict.fromkeys(names))

    @staticmethod
    def parse_env_vars(assignments: tuple[str, ...]) -> dict[str, str]:
        """Parse ``NAME=VALUE`` runtime defaults, keeping the last value of a name.

        Errors leave out values, which could be secrets passed by mistake.
        """
        env_vars = {}
        for assignment in assignments:
            name, separator, value = assignment.partition("=")
            if not separator or not re.fullmatch("[A-Za-z_][A-Za-z0-9_]*", name):
                raise CondaWorkspacesError("--env-var requires NAME=VALUE.")
            if any(char in value for char in "\0\r\n"):
                raise CondaWorkspacesError(
                    f"The --env-var value of {name} cannot contain line breaks "
                    "or null characters."
                )
            if name in RESERVED_VARIABLES or name.startswith(RESERVED_PREFIXES):
                raise CondaWorkspacesError(
                    f"--env-var cannot set {name}. Conda or bash controls it."
                )
            env_vars[name] = value
        return env_vars

    @property
    def prefix(self) -> str:
        """The environment in which the command or task starts."""
        return self.environments[0].prefix

    @property
    def cuda(self) -> str | None:
        """The CUDA version that the host needs to support every environment."""
        versions = [target.cuda for target in self.environments if target.cuda]
        return max(versions, key=VersionOrder, default=None)

    @property
    def entrypoint(self) -> str:
        """Keep activation alongside its workspace when images are combined."""
        return str(PurePosixPath(self.workspace) / ".conda/bin/workspace-entrypoint")

    @staticmethod
    def copy(stage: str, path: PurePosixPath | str) -> str:
        """Return the instruction that copies *path* from another build stage.

        Docker expands variables, quotes, and wildcards even in JSON arguments.
        """
        target = re.sub(r"""([\\$'"])""", r"\\\1", str(path))
        source = re.sub(r"([*?\[])", r"[\1]", target)
        return f"COPY --from={stage} " + json.dumps([source, target])

    def recipe(self) -> str:
        """Return the BuildKit recipe with argv encoded as Dockerfile JSON arrays."""
        manifest = (
            Path(self.config.manifest_path).relative_to(self.config.root).as_posix()
        )
        manifest = str(PurePosixPath(self.workspace) / manifest)
        installs = []
        for target in self.environments:
            install = [
                "/opt/conda/bin/python",
                "-m",
                "conda",
                "workspace",
                "--file",
                manifest,
                "install",
                # --locked would check every environment against one CUDA version.
                "--frozen",
                "--yes",
                "--environment",
                target.name,
                "--platform",
                target.platform,
                "--prefix",
                target.prefix,
            ]
            if self.cuda:
                # The builder may have no GPU. Conda still checks everything else.
                installs.append(f'ENV CONDA_OVERRIDE_CUDA="{target.cuda or ""}"')
            installs += [
                "RUN " + json.dumps([*install, "--download-only"]),
                "RUN --network=none " + json.dumps(install),
            ]
            if self.task:
                # Activation runs as the user of the container, who can be anyone.
                installs.append(
                    "RUN " + json.dumps(["chmod", "-R", "a+rX", target.prefix])
                )
        bootstrap = [
            "/opt/conda/bin/conda",
            "install",
            "--yes",
            "--override-channels",
            "--channel",
            "conda-forge",
            *BUILD_TOOLS,
        ]
        if self.task:
            # Released builds of conda-workspaces can be older than this one.
            prepare = [
                "/opt/conda/bin/python",
                "-c",
                (
                    "import shutil, sysconfig; "
                    "target = sysconfig.get_path('purelib') + '/conda_workspaces'; "
                    "shutil.rmtree(target); "
                    "shutil.copytree('/build/conda_workspaces', target)"
                ),
            ]
            runtime = [
                'COPY --from=build ["/opt/conda", "/opt/conda"]',
                # The user of the container may have no writable home directory.
                "ENV XDG_CACHE_HOME=/tmp/.cache",
            ]
            entrypoint = [
                "/opt/conda/bin/conda",
                "task",
                "--file",
                manifest,
                "run",
                *(["-e", self.task_environment] if self.task_environment else []),
                # Arguments of the container go to the task, even with a dash.
                "--",
                self.task,
            ]
        else:
            prepare = [
                "/opt/conda/bin/python",
                "-m",
                "conda_workspaces.image_entrypoint",
                self.prefix,
                "/build/entrypoint.sh",
                *self.env_vars,
            ]
            runtime_path = (
                f"{self.prefix}/bin:{PurePosixPath(self.entrypoint).parent}".replace(
                    "\\", "\\\\"
                ).replace('"', '\\"')
            )
            runtime = [
                "COPY --from=build --chmod=0755 "
                + json.dumps(["/build/entrypoint.sh", self.entrypoint]),
                f'ENV PATH="{runtime_path}:$PATH"',
            ]
            entrypoint = [self.entrypoint]
        return "\n".join(
            [
                "# syntax=docker/dockerfile:1",
                f"FROM {BOOTSTRAP_IMAGE} AS bootstrap",
                # Downloads would otherwise end up in the image with conda.
                "ENV CONDA_PKGS_DIRS=/pkgs",
                "RUN " + json.dumps(bootstrap),
                f"FROM {self.base_image} AS sources",
                "USER 0",
                "RUN "
                + json.dumps(
                    [
                        "/bin/bash",
                        "-ec",
                        (
                            'for path; do if [[ -e "$path" || -L "$path" ]]; then '
                            'echo "Base image already contains $path. '
                            'Choose a base image without it." >&2; '
                            "exit 1; fi; done"
                        ),
                        "--",
                        self.workspace,
                        *(["/opt/conda"] if self.task else []),
                    ]
                ),
                f'WORKDIR "{self.workspace}"',
                "ADD " + json.dumps(["workspace.tar.gz", self.workspace + "/"]),
                # Conda creates manifests that only their owner can read.
                *(
                    ["RUN " + json.dumps(["chmod", "a+r", manifest])]
                    if self.task
                    else []
                ),
                f"FROM {self.base_image} AS build",
                "USER 0",
                "COPY --from=bootstrap /opt/conda /opt/conda",
                # Other files would make BuildKit reinstall whenever they change.
                *(
                    self.copy("sources", PurePosixPath(self.workspace) / path)
                    for path in self.install_inputs
                ),
                "COPY tools /build",
                "ENV PYTHONPATH=/build CONDA_PKGS_DIRS=/pkgs",
                'WORKDIR "/build"',
                *installs,
                "RUN --network=none " + json.dumps(prepare),
                f"FROM {self.base_image}",
                *(self.copy("build", target.prefix) for target in self.environments),
                self.copy("sources", self.workspace),
                *runtime,
                # NVIDIA's runtime hook compares this with the host's driver.
                *(
                    [f'ENV NVIDIA_REQUIRE_CUDA="cuda>={self.cuda}"']
                    if self.cuda
                    else []
                ),
                *(
                    f'ENV {name}="{escaped}"'
                    for name, value in self.env_vars.items()
                    for escaped in [re.sub(r'([\\$"])', r"\\\1", value)]
                ),
                f'WORKDIR "{self.workspace}"',
                "ENTRYPOINT " + json.dumps(entrypoint),
                "CMD " + json.dumps(list(self.command)),
                "",
            ]
        )

    def result(self) -> dict[str, object]:
        """Describe the selected workspace, platform, and image destination."""
        return {
            "success": True,
            "environment": self.environments[0].name,
            "environments": {
                target.name: target.prefix for target in self.environments
            },
            "task": self.task,
            "workspace": self.workspace,
            "prefix": self.prefix,
            "platform": self.environments[0].platform,
            "oci_platform": self.oci_platform,
            "tags": list(self.tags),
            "output": str(self.output) if self.output is not None else None,
            "load": self.load,
            "push": self.push,
            "env_vars": self.env_vars,
            "cuda": self.cuda,
        }

    def preview(self) -> dict[str, object]:
        """Describe the recipe and inputs without requiring container tooling."""
        return {
            **self.result(),
            "base_image": self.base_image,
            "builder": self.builder,
            "recipe": self.recipe(),
            "files": [
                path.relative_to(self.config.root).as_posix() for path in self.files
            ],
            "build_packages": list(self.build_packages()),
        }

    def build_packages(self) -> dict[str, Path]:
        """Use this conda-workspaces version with released builder dependencies."""
        return {"conda_workspaces": Path(__file__).parent}

    def run_builder(self, args: list[str], *, quiet: bool = False) -> None:
        """Run Buildx without shell interpolation, keeping build logs off stdout."""
        try:
            subprocess.run(
                ["docker", "buildx", *args],
                check=True,
                text=True,
                stdout=subprocess.DEVNULL if quiet else sys.stderr,
                stderr=sys.stderr,
            )
        except (OSError, subprocess.CalledProcessError) as exc:
            raise CondaWorkspacesError(
                "Docker Buildx failed to build the workspace image.",
                hints=[
                    (
                        "Check the builder output. OCI archives require "
                        "an OCI-capable driver such as docker-container."
                    )
                ],
            ) from exc

    def build(self) -> dict[str, object]:
        """Build using an existing builder or a temporary docker-container builder."""
        if shutil.which("docker") is None:
            raise CondaWorkspacesError(
                "Workspace images require Docker with the Buildx plugin.",
                hints=[
                    (
                        "Install Docker and Buildx, then retry. "
                        "--dry-run does not require them."
                    )
                ],
            )
        with tempfile.TemporaryDirectory(prefix="conda-workspace-image-") as temporary:
            directory = Path(temporary)
            context = directory / "context"
            context.mkdir()
            create_archive(
                Path(self.config.root),
                context / "workspace.tar.gz",
                ArchiveConfig(compression="gz"),
                files=self.files,
                regular_members=tuple(self.input_hashes),
                regular_member_hashes=self.input_hashes,
            )
            (context / "Dockerfile").write_text(self.recipe(), encoding="utf-8")
            for name, source in self.build_packages().items():
                # A source checkout can contain private files.
                shutil.copytree(
                    source,
                    context / "tools" / name,
                    ignore=lambda folder, names: [
                        name
                        for name in names
                        if name == "__pycache__"
                        or not (name.endswith(".py") or Path(folder, name).is_dir())
                    ],
                )
            builder = self.builder or "conda-workspaces-" + uuid.uuid4().hex
            created = False
            try:
                if self.builder is None:
                    self.run_builder(
                        ["create", "--name", builder, "--driver", "docker-container"],
                        quiet=True,
                    )
                    created = True
                args = [
                    "build",
                    "--builder",
                    builder,
                    "--platform",
                    self.oci_platform,
                    "--metadata-file",
                    str(directory / "metadata.json"),
                ]
                for tag in self.tags:
                    args.extend(["--tag", tag])
                if self.output is not None:
                    args.extend(
                        ["--output", f"type=oci,dest={directory / 'image.tar'}"]
                    )
                else:
                    args.append("--load" if self.load else "--push")
                args.append(str(context))
                self.run_builder(args)
                metadata = json.loads(
                    (directory / "metadata.json").read_text(encoding="utf-8")
                )
                if self.output is not None:
                    with atomic_binary_writer(
                        self.output, expected_generation=None
                    ) as target:
                        with (directory / "image.tar").open("rb") as source:
                            shutil.copyfileobj(source, target)
            except (OSError, ValueError) as exc:
                raise CondaWorkspacesError(
                    f"Cannot publish workspace image output: {exc}"
                ) from exc
            finally:
                if created:
                    try:
                        self.run_builder(["rm", builder], quiet=True)
                    except CondaWorkspacesError:
                        print(
                            f"Could not remove temporary Buildx builder {builder}.",
                            file=sys.stderr,
                        )
        return {
            **self.result(),
            "digest": metadata.get("containerimage.digest"),
            "image_id": metadata.get("containerimage.config.digest"),
        }
