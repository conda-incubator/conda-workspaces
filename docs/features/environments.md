# Workspace environments and features

Workspace environments are named conda prefixes composed from one or
more features. Features group dependencies, channels, PyPI dependencies,
activation settings, platform constraints, and system requirements so a
workspace can define several related environments in one manifest.

## Environments

![multi-env demo](../../demos/multi-env.gif)

By default, each environment is installed under `.conda/envs/<name>/`
in the workspace root.

```toml
[environments]
default = []
test = { features = ["test"] }
docs = { features = ["docs"] }
```

The `default` environment always exists. All environments inherit the
default feature, including the top-level `[dependencies]`, unless
`no-default-feature = true` is set for that environment.

:::{note}
Pixi's `solve-group` key is accepted in manifests for compatibility but
has no effect. Conda's solver operates on a single environment at a time
and does not support cross-environment version coordination. Each
environment is solved independently.
:::

## Features

Features are composable groups of dependencies, channels, and settings.
They map to `[feature.<name>]` tables in the manifest:

```toml
[feature.test.dependencies]
pytest = ">=8.0"
pytest-cov = ">=4.0"

[feature.docs.dependencies]
sphinx = ">=7.0"
myst-parser = ">=3.0"
```

When an environment includes multiple features, dependencies are merged
in order. Later features override earlier ones for the same package name.

## Workspace dependency inheritance

Use `[workspace.dependencies]` to centralize conda specs that multiple
dependency tables should share. A table entry opts in explicitly with
`{ workspace = true }`. Pixi added the same workspace dependency
inheritance syntax in 0.70.0, and conda-workspaces reads it from
`conda.toml`, `pixi.toml`, and supported `pyproject.toml` tables.

```toml
[workspace.dependencies]
numpy = "1.*"
cmake = { version = ">=3.28", channel = "conda-forge" }

[dependencies]
numpy = { workspace = true }

[feature.build.dependencies]
cmake = { workspace = true, build = "h*" }
```

The root spec supplies the version and any other base match fields. The
consuming entry may add non-version fields such as `build`, `channel`,
or `subdir`. Restating `version` alongside `workspace = true` is an
error.

## Channels

Channels are specified at the workspace level and can be overridden per
feature:

```toml
[workspace]
channels = ["conda-forge"]

[feature.special.dependencies]
some-pkg = "*"

[feature.special]
channels = ["conda-forge", "bioconda"]
```

Feature channels are appended after workspace channels, with duplicates
removed.

(platform-targeting)=

## Platform targeting

![multi-platform demo](../../demos/multi-platform.gif)

Per-platform dependency overrides use `[target.<platform>]` tables. A target can
also be a family (`linux`, `osx`, `win` or `unix`) or a pattern such as
`"linux-*"`. If several tables match, the last one in the file wins:

```toml
[dependencies]
python = ">=3.10"

[target.linux-64.dependencies]
linux-headers = ">=5.10"

[target.osx-arm64.dependencies]
llvm-openmp = ">=14.0"
```

Platform overrides are merged on top of the base dependencies when
resolving for a specific platform.

### Known vs. declared platforms

:::{versionadded} 0.4.0
`conda workspace info` surfaces the reachable platform set as a
`known_platforms` JSON key (and a matching `Known Platforms` row in
the text view whenever a feature broadens the workspace-level set).
`conda workspace lock --platform <subdir> --output <fragment>` validates
against this same set.
:::

The workspace-level `platforms` list is the default set every
environment can be solved for. Individual features may declare
additional platforms, and those are reachable through any
environment that activates that feature. To see the full reachable
set, run:

```bash
conda workspace info            # text view, extra "Known Platforms" row
conda workspace info --json     # JSON "known_platforms" key
```

`conda workspace lock --platform <subdir> --output <fragment>` validates
against this reachable set, so typos like `lixux-64` are rejected before the
solver runs. Filtered lock runs require a separate output file.

(pypi-dependencies)=

## PyPI dependencies

PyPI dependencies are specified separately from conda dependencies:

```toml
[pypi-dependencies]
my-local-pkg = { path = ".", editable = true }
some-pypi-only = ">=1.0"

[feature.test.pypi-dependencies]
pytest-benchmark = ">=4.0"
```

PyPI package names are translated to their conda equivalents via the
[grayskull mapping](https://github.com/conda/grayskull) and merged
into the same solver call as conda dependencies. `conda-pypi` delegates
to the configured solver backend to resolve conda and PyPI packages
together in a single pass and handles `.whl` installation.

To use PyPI dependencies you need:

- [conda-pypi](https://github.com/conda/conda-pypi) for name mapping and
  wheel extraction, which is installed with conda
- [conda-rattler-solver](https://github.com/conda-incubator/conda-rattler-solver)
  as the solver backend, which is conda's default unless you have configured
  another solver
- The `conda-pypi` channel (`conda config --append channels conda-pypi`)
  which serves pure Python packages from PyPI as conda packages using
  sharded repodata (requires the rattler solver)

Local path dependencies (e.g. `path = "."`) are handled separately via
`conda-pypi`'s build system after the main solve completes. Builds use the
workspace environment's channels and channel priority. Missing build
requirements are installed into the target environment and can add or update
packages there, including after a locked install.

Git and URL dependencies are parsed for pixi manifest compatibility but are not
installed yet. `conda workspace install` skips them with a warning.

(dependency-groups)=

### Python project dependencies

In a `pyproject.toml`, `project.dependencies` are part of the default feature.
An environment can also use the project's optional dependencies and its
[dependency groups](https://packaging.python.org/en/latest/specifications/dependency-groups/)
by listing them as features:

```toml
[project]
name = "my-project"
dependencies = ["requests>=2", "tomli; python_version < '3.11'"]

[project.optional-dependencies]
plot = ["matplotlib"]

[dependency-groups]
test = ["pytest>=8", "coverage[toml]"]
dev = [{ include-group = "test" }, "my-project[plot]", "ruff"]

[tool.conda.workspace]
channels = ["conda-forge"]
platforms = ["linux-64", "osx-arm64"]

[tool.conda.dependencies]
python = ">=3.12"

[tool.conda.environments]
test = ["test"]
dev = ["dev"]
```

An extra or group named `default` is also part of the default feature. Others that
no environment lists are ignored. If a feature with the same name exists, the
requirements are added to it. If an extra and a group share a name, the group is
used.

When these requirements, a `[pypi-dependencies]` table or the conda dependencies
need the same package, all their version limits apply. Metadata shared with other
Python tools can say `numpy>=1.26` while the workspace asks for a specific conda
build of NumPy, which then has to be 1.26 or newer.

A local path, Git repository or URL can't be combined with other entries. If a
requirement and a `[pypi-dependencies]` table list the same package and one of
them names such a source, the table entry is used. A conda dependency also
replaces a requirement that names a source.

Naming two different sources for one package in the same group or extra is an
error. So is using groups or extras with different sources in one environment,
unless a table entry or conda dependency replaces them.

A reference to the project's own extras, such as `my-project[plot]`, adds their
requirements but doesn't install the project. For that, add the project as a
[path dependency](#pypi-dependencies). The reference can't have a version, URL or
environment marker.

### Environment markers

Markers such as `sys_platform == 'win32'` are checked for each platform the
workspace locks. Markers on the Python version are checked against the workspace's
`python` dependency, or `requires-python` if there is none. If that leaves both
outcomes open, the solver decides once it has picked a Python version. This needs
the rattler solver, conda's default. libmamba ignores the condition and always
installs the package, so conda-workspaces prints a warning.

conda can't solve for one package under two conditions, such as
`numpy<2; python_version < '3.12'` next to `numpy>=2; python_version >= '3.12'`.
Narrow the `python` dependency so that only one of them applies, or add a conda
dependency on the package, which replaces requirements that depend on the Python
version.

See the [PyPI dependencies tutorial](../tutorials/pypi-dependencies.md)
for a full walkthrough including editable installs and troubleshooting.

## No-default-feature

An environment can opt out of inheriting the default feature:

```toml
[environments]
minimal = { features = ["minimal"], no-default-feature = true }
```

This is useful for environments that need a completely independent
dependency set.

## Activation

Features can specify activation scripts and environment variables:

```toml
[activation]
scripts = ["scripts/activate.sh"]
env = { MY_VAR = "value" }

[feature.dev.activation]
env = { DEBUG = "1" }
```

Activation settings are merged across features when composing an
environment. After `conda workspace install`, environment variables are
written to the prefix state file (available via `conda activate`) and
activation scripts are copied to `$PREFIX/etc/conda/activate.d/`.

## System requirements

System requirements declare minimum system-level dependencies:

```toml
[system-requirements]
cuda = "12"
glibc = "2.17"
```

System requirements are added as virtual package constraints
(`__cuda >=12`, `__glibc >=2.17`) during environment solving. This
ensures the solver only picks packages compatible with the declared
system capabilities.

`conda workspace lock` solves for the declared `cuda` version, so you can lock
a CUDA environment on a machine without CUDA. If your packages need a newer CUDA
version, declare that version. Installing the environment still requires a
machine with the declared CUDA version or newer. The same goes for `archspec`
and for virtual packages that a conda plugin adds, such as `__cuda_arch` from
`nvidia-virtual-packages`.

## Channel priority

The workspace-level `channel-priority` setting overrides conda's global
channel priority during solving and local path dependency builds:

```toml
[workspace]
channels = ["conda-forge"]
channel-priority = "strict"
```

Valid values are `strict`, `flexible`, and `disabled`. When not set,
conda's default channel priority applies.
