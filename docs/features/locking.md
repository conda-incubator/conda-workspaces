(lock)=

# Locking and reproducible installs

conda-workspaces generates a `conda.lock` file in YAML format.
The lockfile records the resolved package inventory for every
environment and platform that the workspace declares. See the
[`conda.lock` format](../reference/conda-lock.md) for its fields.

:::{versionchanged} 0.4.0
`conda workspace lock` now writes a single `conda.lock` that covers
every platform declared by each environment, not just the host
platform. Target-platform solves run with `context._subdir`
overridden so conda's virtual package plugins (`__linux`, `__osx`,
`__win`) match the target platform.
:::

:::{versionadded} 0.4.0
`--platform <subdir>` (repeatable) restricts the lock run to a
subset of declared platforms. Unknown platforms raise
`PlatformError` before any solve runs. `--skip-unsolvable` keeps
locking the remaining `(environment, platform)` pairs when an
individual solve fails, aggregating the failures into
`AllTargetsUnsolvableError` only if *every* pair fails.
`SolveError` now names the target platform for easier CI triage.
:::

The `conda workspace lock` command runs the solver and records the
solution. It does not require environments to be installed first.

```bash
# Generate or update the lockfile for every platform declared in the manifest
conda workspace lock

# Lock only a subset of platforms (repeatable flag)
conda workspace lock --platform linux-64 --platform osx-arm64 --output conda.lock.unix

# Keep going when individual (environment, platform) pairs fail to solve
conda workspace lock --skip-unsolvable --output conda.lock.partial

# Install from lockfile, validating freshness against the manifest
conda workspace install --locked

# Install from lockfile as-is without checking freshness
conda workspace install --frozen
```

`--environment`, `--platform`, and `--skip-unsolvable` require `--output`.
Write these partial results to a separate file so the workspace's
complete `conda.lock` remains available.

`conda workspace lock` solves every environment for every platform it
declares in the manifest. Each solve runs with conda's
`context._subdir` pointed at the target platform so virtual packages
(`__linux`, `__osx`, `__win`) match the target, not the host.

The versions of another operating system can't be detected, so
`conda workspace lock` assumes the same ones as pixi 0.87:

| Platforms | Assumed versions |
|---|---|
| `linux-*` | `__linux` 4.18 and `__glibc` 2.28 (2.39 on `linux-riscv64`) |
| `osx-*` | `__osx` 13.0 |
| `win-*` | `__win` 10.0 |

To assume other versions, for example to support older systems, declare
them in the manifest:

```toml
[system-requirements]
libc = "2.17"
macos = "11.0"
```

Each entry only applies to platforms of its operating system. To change a
version for a single run, set `CONDA_OVERRIDE_GLIBC`, `CONDA_OVERRIDE_OSX`,
`CONDA_OVERRIDE_LINUX` or `CONDA_OVERRIDE_WIN`, which take precedence over
the manifest.

Solves are fail-fast by default. The first platform that cannot be
resolved raises an error that names the environment and the platform,
and no lockfile is written. Pass `--skip-unsolvable` to keep locking
the remaining pairs, emitting a yellow `Skipping ...` line for each
one that failed. If *every* pair fails, the command still raises
with an aggregated summary rather than writing an empty lockfile.
Non-solver errors such as a missing channel or invalid manifest always
abort regardless of the flag.

The lockfile contains all environments and their resolved packages:

```yaml
version: 1
environments:
  default:
    channels:
      - url: https://conda.anaconda.org/conda-forge/
    packages:
      linux-64:
        - conda: https://conda.anaconda.org/conda-forge/linux-64/python-3.12.0-...
  test:
    channels:
      - url: https://conda.anaconda.org/conda-forge/
    packages:
      linux-64:
        - conda: https://conda.anaconda.org/conda-forge/linux-64/python-3.12.0-...
        - conda: https://conda.anaconda.org/conda-forge/linux-64/pytest-8.0.0-...
packages:
  - conda: https://conda.anaconda.org/conda-forge/linux-64/python-3.12.0-...
    sha256: abc123...
    depends:
      - libffi >=3.4
    # ...
```

## Automatic lockfile management

`conda workspace install` checks whether the lockfile satisfies the
manifest before deciding how to install. When the lockfile covers all
declared environments, channels, platforms, and dependency specs, it
installs directly from the lockfile with no solver needed. When the
lockfile is missing or out of date, it falls back to a full solve and
regenerates `conda.lock`.

This means day-to-day installs are fast while the lockfile stays current
when the manifest changes. The check compares the manifest's dependency
specs against locked package versions, so whitespace or comment changes
do not trigger a re-solve.

| Lockfile state | Default behavior | `--locked` | `--frozen` | `--no-lock` |
| --- | --- | --- | --- | --- |
| Satisfiable | Install from lockfile | Install from lockfile | Install from lockfile | Full solve |
| Not satisfiable | Full solve + update lockfile | Error | Install from lockfile | Full solve |
| Missing | Full solve + create lockfile | Error | Error | Full solve |

Use `--no-lock` to force a full solve even when the lockfile is
satisfiable, for example to pick up channel updates without editing
the manifest.

## Lock freshness indicator

`conda workspace info` shows the lockfile status:

```bash
conda workspace info
```

The Lockfile row shows `up-to-date` (green), `out-of-date` (yellow),
or `missing` (red). The JSON output includes a `lockfile_status` field:

```bash
conda workspace info --json | jq .lockfile_status
```

## CI-friendly defaults

When the `CI` environment variable is set (`true`, `1`, or `yes`),
`conda workspace install` behaves like `--locked`: it requires a
satisfiable lockfile and fails if it is missing or out of date. This
prevents accidental re-solves in CI that could produce different
results than local development.

```yaml
# GitHub Actions example
- run: conda workspace install  # uses lockfile, fails if out of date
  env:
    CI: true  # set by GitHub Actions automatically
```

To override this in CI, for example in a nightly job that refreshes
the lockfile, pass `--no-lock`:

```bash
conda workspace install --no-lock
```

## CI-split locking with `--merge`

![ci-split demo](../../demos/ci-split.gif)

:::{versionadded} 0.4.0
`conda workspace lock --output <path>` writes the solved lockfile
to an arbitrary path so matrix runners can each emit one fragment.
`--merge <glob>` stitches fragments into a single `conda.lock`
without running the solver, validating schema version, channel
lists, and rejecting overlapping `(environment, platform)` pairs.
:::

Solving every platform in one job becomes expensive as a workspace
grows. `conda workspace lock` supports matrix pipelines that split
solving across runners and stitch the fragments back together on a
coordinator job:

```bash
# In a matrix job, per platform
conda workspace lock --platform linux-64 --output conda.lock.linux-64
conda workspace lock --platform osx-arm64 --output conda.lock.osx-arm64
conda workspace lock --platform win-64 --output conda.lock.win-64

# On the coordinator: no solver runs, fragments are combined in place
conda workspace lock --merge "conda.lock.*"
```

`--output` writes the solved lockfile to the given path instead of the
default `<workspace>/conda.lock`. With `--platform`, each matrix runner
writes records for its selected platforms and environments.

`--merge` loads every fragment, validates that they agree on schema
version and on each shared environment's channel list, and rejects
overlapping `(environment, platform)` pairs. On success the merged
`conda.lock` is byte-stable with what a single-run
`conda workspace lock` would produce for the same inputs. `--merge`
is mutually exclusive with `--environment`, `--platform`,
`--skip-unsolvable`, and `--output`.

You can also point to a specific manifest with `--file` / `-f`:

```bash
conda workspace --file path/to/conda.toml install
```

See [Lockfile management](../tutorials/lockfile-management.md) for a
guided workflow that creates, installs from, and updates a lockfile.
