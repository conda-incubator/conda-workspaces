# Build a workspace image

![workspace image demo](../../demos/image.gif)

`conda workspace image` builds one locked Linux environment and the workspace's
project files into a runnable container image. It delegates image construction
to Docker Buildx and installs packages through conda inside the Linux builder.

Install Docker with Buildx and ensure its daemon is running. Image tooling is
optional for other workspace commands and for `image --dry-run`.

## Prepare the environment

Set the workspace's `name`, declare a runtime environment and Linux platform in
the manifest, then generate `conda.lock`. The image command requires a current,
complete lockfile and never updates the source manifest or lockfile. The
workspace name must be a nonempty portable directory name without dollar signs
or apostrophes. Image environment paths have the same restriction. Conda expands
environment variables when activating a prefix, and Dockerfile parsing
interprets apostrophes in source paths. Spaces are supported.

Applications can run directly from the copied project files, for example with
`python -m myapp` or `python app.py`. Declare their runtime requirements in the
selected environment. Version-based PyPI dependencies use the existing
conda-pypi integration. Python path, Git, and URL dependencies are not supported
by the image command.

Local Python package builds are tracked in
[#178](https://github.com/conda-incubator/conda-workspaces/issues/178). They will
use the shared workspace installer once conda-pypi provides strict builds with
locked requirements and activated backends through
[conda-pypi#521](https://github.com/conda/conda-pypi/pull/521) and
[conda-pypi#523](https://github.com/conda/conda-pypi/pull/523).

The [container example](https://github.com/conda-incubator/conda-workspaces/tree/main/examples/container)
includes application source files, activation settings, and a lockfile for both
supported Linux architectures. Build it with the image command in its README.

## Build and run

```bash
conda workspace image -e runtime --platform linux-64 \
  -t myapp:latest --load -- python -m myapp

docker run --rm myapp:latest
```

Use `linux-aarch64` for ARM64. A named workspace platform that maps to either
supported subdir is also accepted. Building for another architecture requires
a builder capable of running that architecture, either natively or with
emulation.

The command after `--` becomes the image's default command. Docker command
arguments override it while preserving activation:

```bash
docker run --rm myapp:latest python -c 'import sys; print(sys.prefix)'
```

The final image contains selected project files at `/workspaces/<name>`, using
the manifest's workspace name. This is also its working directory. The selected
environment stays at `/workspaces/<name>/.conda/envs/<environment>`. Its `bin`
directory and `/workspaces/<name>/.conda/bin` are on `PATH`. The workspace's
`workspace-entrypoint` applies conda environment variables and sources activation
hooks before using `exec` to start the application. Startup performs no
installation or solving. Conda and temporary build tools are excluded unless
the selected environment or base image itself includes them.

Mount runtime data into a subdirectory, for example
`--mount type=bind,src=/path/to/data,dst=/workspaces/myapp/data` for a workspace
named `myapp`. Mounting over `/workspaces/myapp` would hide both its project
files and installed environment.

Choose a compatible glibc-based Linux base with `/bin/bash`:

```bash
conda workspace image -e runtime --platform linux-64 \
  --base-image ubuntu:24.04 -t myapp:latest --load -- python -m myapp
```

The default is `debian:bookworm-slim`. The build checks native virtual packages
against locked package and manifest requirements. The runtime host must also
meet kernel, CPU, and driver requirements. Pin base images by digest when a
stable base is required. The bootstrap image is versioned. It installs native
Linux tool dependencies separately from the locked application. The build
uses a copy of the invoking conda-workspaces Python sources and a released
conda-pypi package.

The generated recipe uses the ordinary install command for both phases,
equivalent to:

```dockerfile
RUN /opt/conda/bin/python -m conda workspace install \
    --frozen -e runtime --platform linux-64 --download-only
RUN --network=none /opt/conda/bin/python -m conda workspace install \
    --frozen -e runtime --platform linux-64
```

`conda workspace image` has already checked the selected environment in the
lockfile against the manifest, so both phases use `--frozen`. They still check
system requirements such as glibc. The first phase fetches the packages without
creating an environment. The second installs them with
networking disabled. The generated commands use the selected manifest, environment,
and platform.
`conda_workspaces.image_entrypoint` then renders the runtime activation wrapper.

The base must not already contain the selected workspace path, such as
`/workspaces/myapp`. Other directories under `/workspaces` are allowed. This
prevents files from an earlier version of the selected workspace or environment
surviving a new build. Extend an existing workspace image with a downstream
Dockerfile.

Each invocation builds one workspace and selects one default command or task.
Named workspace directories can coexist, each keeping its own manifest,
environment, and activation wrapper. Their task and dependency graphs remain
separate.

## Start with a task

Use `--task` instead of a command to start the container with a task from the
manifest:

```bash
conda workspace image --task check --platform linux-64 -t myapp:latest --load

docker run --rm myapp:latest
```

The container runs the task with `conda task run`, after the tasks it depends on.
Arguments after the image name become the values of the task's `args`, in the same
order. They can start with a dash. The task ignores any others:

```bash
docker run --rm myapp:latest tests/unit
```

The image contains every environment that the task and its dependencies use. `-e`
works as it does for `conda task run`. Without it, the task runs in its
`default-environment`, or in `default` if it has none. Every task has to be in the
manifest and run inside the workspace directory.

The container ends with the exit code of the task. `docker stop` gives a running
task time to clean up, 10 seconds by default.

Images that start with a task differ from other workspace images:

- They include conda and conda-workspaces, which adds more than 400 MB. The base
  image must not contain `/opt/conda`.
- They need a writable `/tmp` for activation scripts and the task cache. If you use
  `docker run --read-only`, add `--tmpfs /tmp`. The cache starts empty in each
  container.
- Variables from the manifest, activation hooks and the task's `env` replace values
  from `--env-var` and `docker run -e`. Tasks with `clean-env` don't get those values.
- They don't have a `workspace-entrypoint`. To run something else, use
  `docker run --entrypoint`.

## Set environment defaults

Use `--env-var` to set variables for running containers without changing the
manifest. Repeat it for more variables:

```bash
conda workspace image -e runtime --platform linux-64 \
  --env-var APP_MODE=production --env-var LOG_LEVEL=info \
  -t myapp:latest --load -- python -m myapp
```

Values are used literally, without shell expansion. They replace values that the
manifest or an activation hook sets for the same variable, except in images that
[start with a task](#start-with-a-task). To change one for a single container, use
`docker run -e`:

```bash
docker run --rm -e APP_MODE=debug myapp:latest
```

You can also pass variables that have no default in the image. If the manifest or a
hook sets the same variable, it replaces the value you passed.

Activation hooks can read these variables, but package installation doesn't see
them. You can't set `PATH`, `CONDARC`, names that start with `CONDA_` or `BASH_`, or
other variables that conda or bash controls, such as `PWD`.

Anyone with the image can read these values, so don't use `--env-var` for
passwords or tokens. Pass those when you start the container.

## Build for NVIDIA GPUs

You can build an image for CUDA on a machine without a GPU. Declare the CUDA
version in the manifest, add the CUDA packages you need to its dependencies, then
lock and build as usual:

```toml
[system-requirements]
cuda = "12.4"
```

The version only says what the host supports. It doesn't install any CUDA libraries.
A `cuda` version on an entry in [`platforms`](../reference/conda-toml-spec.md)
works too, and takes precedence.

The build assumes that this CUDA version is available and checks everything else
as usual. If the environment needs CUDA and the manifest has no exact version, the
command stops before it builds anything. It also stops if a locked package doesn't
work with the declared version. Packages that use the GPU while they install still
need one.

You don't need a special base image. The CUDA libraries come from the packages in
the environment, and the host only provides the driver, which has to support the
declared version or a newer one. To use Docker, install the
[NVIDIA Container Toolkit](https://docs.nvidia.com/datacenter/cloud-native/container-toolkit/latest/install-guide.html)
on the host and give the container access to the GPUs:

```bash
docker run --rm --gpus all myapp:latest
```

With Apptainer, add `--nv` to the command in
[Run with Apptainer](#run-with-apptainer). On WSL, `--nv` doesn't find the GPU by
itself, so add these options too:

```bash
--bind /dev/dxg --bind /usr/lib/wsl --env LD_LIBRARY_PATH=/usr/lib/wsl/lib
```

The image stores the declared version in `NVIDIA_REQUIRE_CUDA`. If Docker uses
NVIDIA's runtime hook, it won't start the container with a driver that is too old.
Docker with CDI and Apptainer's `--nv` start it anyway, and your program may fail
when it uses the GPU.

This value replaces the one from a base image such as `nvidia/cuda`, which may
also allow certain older drivers. Use `--env-var` to set a different value.

## Extend the image

Use the generated image in `FROM` to add files and build steps:

```dockerfile
FROM myapp:latest
WORKDIR /srv/app
COPY app.py .
RUN workspace-entrypoint python -m py_compile app.py
CMD ["python", "app.py"]
```

Ordinary commands such as `RUN python --version` find the selected environment
through `PATH`. Docker build steps do not use the image's `ENTRYPOINT`. Invoke
`workspace-entrypoint` explicitly when a build step needs manifest environment
variables or activation hooks. The derived image retains the activating
entrypoint for its runtime command. Changing `WORKDIR` changes the command's
working directory without relocating the installed environment.

For a multistage build using `COPY --from`, preserve the installed prefix's
absolute path and use a compatible Linux base. Copying `/workspaces/<name>` to
the same location includes the environment, project files, and its activation
wrapper at `/workspaces/<name>/.conda/bin/workspace-entrypoint`. Copying files
does not carry image configuration such as `PATH`, `ENTRYPOINT`, `CMD`,
`WORKDIR`, or `--env-var` defaults. Set those in the final stage as needed.

## Export or publish

Choose exactly one destination. `--load` loads an image into the local Docker
image store. `--push` publishes tagged images through the builder's registry
support and existing authentication:

```bash
conda workspace image -e runtime --platform linux-64 \
  -t registry.example.org/myapp:latest --push -- python -m myapp
```

`-o/--output` writes a standard OCI image layout tar archive:

```bash
conda workspace image -e runtime --platform linux-64 \
  -t myapp:latest -o myapp.oci.tar -- python -m myapp
```

The archive contains `oci-layout`, `index.json`, and content-addressed blobs.
Use an OCI-aware tool to copy or import it, for example:

```bash
skopeo copy oci-archive:myapp.oci.tar docker-daemon:myapp:latest
```

Use `--load` when loading directly into Docker, whose archive import support
varies by image store. Existing output files are never overwritten. A failed
build does not publish a partial archive.

By default the command creates a temporary `docker-container` Buildx builder
and removes it afterward. For repeated builds, reuse a builder and its cache:

```bash
docker buildx create --name workspace-images --driver docker-container
conda workspace image -e runtime --platform linux-64 \
  --builder workspace-images -t myapp:latest --load -- python -m myapp
```

An explicitly selected builder remains available after the command. It keeps the
installed environment and uses it again if only other project files change. The
next build downloads and installs all packages if you select another environment or
platform, or if one of these changes: the manifest, `conda.lock`, an activation
script of the environment, the base image, or conda-workspaces itself. A temporary
builder keeps nothing between commands. To clear the cache, run
`docker buildx prune --builder workspace-images`.

OCI archive
exports require a supporting driver such as `docker-container`. See Docker's
[OCI exporter documentation](https://docs.docker.com/build/exporters/oci-docker/).

## Run with Apptainer

Many clusters provide Apptainer instead of Docker. Convert a published image to
a SIF file there, then run it:

```bash
apptainer build myapp.sif docker://registry.example.org/myapp:latest
apptainer run --compat --cwd /workspaces/myapp myapp.sif
```

Without a registry, write the image with `-o myapp.oci.tar`, copy the archive to
the cluster, and convert it there:

```bash
apptainer build myapp.sif oci-archive:myapp.oci.tar
```

Use both options each time you run the file:

- `--cwd` starts the command in the workspace directory. Conversion drops the
  image's working directory, so `python -m myapp` may not find your files
  without it.
- `--compat` passes arguments on unchanged. Without it, Apptainer replaces
  `$HOME` and runs `$(command)` inside arguments. The option also keeps the
  environment variables of the host out of the container and discards files
  written inside the image when the command ends.

To run another command, add it after the file name. `apptainer exec` skips
activation, so put `workspace-entrypoint` before the command there:

```bash
apptainer exec --compat --cwd /workspaces/myapp myapp.sif \
  workspace-entrypoint python -m myapp
```

Mount data below the workspace directory, and use `--env` to change a variable
that you set with `--env-var`:

```bash
apptainer run --compat --cwd /workspaces/myapp \
  --bind /path/to/data:/workspaces/myapp/data --env APP_MODE=debug myapp.sif
```

To share the exact SIF file, push it to a registry that accepts OCI artifacts:

```bash
apptainer push myapp.sif oras://registry.example.org/myapp:sif
```

Others can then download it:

```bash
apptainer pull myapp.sif oras://registry.example.org/myapp:sif
```

## Inspect the inputs

```bash
conda workspace image -e runtime --platform linux-64 \
  -t myapp:latest --load --dry-run --json -- python -m myapp
```

The preview includes the recipe, build package names, selected files, environment,
platform, base, tags, environment defaults, and destination. Successful builds
return these fields in JSON: `environment`, `environments`, `task`, `workspace`,
`prefix`, `platform`, `oci_platform`, `tags`, `output`, `load`, `push`, `env_vars`,
`cuda`, `digest`, and `image_id`. Build logs go to stderr.

Project files follow the existing [archive selection rules](../features/archives.md).
Git workspaces include tracked files, plus the manifest and lockfile when
allowed by the archive filters. Required activation scripts must be included.
Ensure the selected files include the application modules used by the runtime
command.

Python path, Git, and URL dependencies, editable installs, and local conda
channels are rejected. Container configuration schemas and multi-architecture
image indexes are not supported.
