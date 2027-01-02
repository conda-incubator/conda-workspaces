# CLI reference

## conda workspace

`conda ws` is a shorthand alias for `conda workspace`. Both forms
accept the same subcommands, flags, and arguments.

Use `cw --version` or `conda workspace --version` to print the installed
conda-workspaces version. `ct --version` and `conda task --version` report
the same package version. `-v` remains conda's verbosity option.

### Structured output

Successful commands that advertise `--json` emit exactly one JSON
value on stdout. Successful `add`, `update`, `remove`, `platform add`,
`platform remove`, `install`,
`lock`, `clean`, `import`, and `archive` operations return:

```json
{"success": true}
```

With `--dry-run`, `lock` also returns the package changes it would make to
the lockfile, one entry per environment, platform and package:

```json
{
  "success": true,
  "up_to_date": false,
  "changes": [
    {
      "environment": "default",
      "platform": "linux-64",
      "name": "tzdata",
      "old": {"version": "2026d", "build": "h5d301ff_0", "channel": "conda-forge"},
      "new": {"version": "2026e", "build": "h5d301ff_0", "channel": "conda-forge"}
    }
  ]
}
```

`old` is `null` for an added package and `new` is `null` for a removed one.
`changes` only covers packages, so it is also empty if just a channel list or a
hash would change. `up_to_date` is `true` only if the whole lockfile would stay
the same, apart from formatting and the order of its entries. With `--output`, the comparison is with the file at that path.

Query and export commands return command-specific data. `quickstart`
returns its workspace, environment, manifest, added specs, and shell
state. `init`, `activate`, `run`, and `shell` tolerate a global
`--json` flag but intentionally emit no structured result.

For an archive URL, `quickstart` also returns `success`, `source`, `artifact`,
`receipt`, `verified`, `dry_run`, `installed`, `primed_packages`,
`cache_priming_skipped`, and `return_code`. `artifact` is the downloaded
archive's filename. `source` and `receipt` omit credentials, tokens, query
strings, and fragments. `workspace` is the restored destination, and no
temporary download path is exposed. `manifest` is null for an archive preview.
JSON output suppresses the interactive shell and keeps recovery instructions
inside structured output on failure. A nonzero installation result includes
`recovery` commands and their `recovery_shell` (`sh` or `cmd.exe`). Exceptions
use conda's structured error output with recovery hints.

`unarchive` returns `success`, `source`, `target`, `receipt`, `verified`,
`dry_run`, `installed`, `environment`, `primed_packages`,
`cache_priming_skipped`, and `return_code`. `source` and `receipt` describe the
original inputs with credentials, tokens, query strings, and fragments removed.
The result does not expose temporary download paths. `target` is the resolved
destination. `receipt` is `null` when no receipt was selected, and `verified`
reports whether receipt verification succeeded. `installed` remains false for
extraction-only operations and previews.

`conda workspace sbom --json` returns `success`, `format`, and `environment`.
It adds `content` when writing to stdout or previewing a file with `--dry-run`.
After a file is written, it returns the path in `file` instead:

```json
{
  "success": true,
  "format": "cyclonedx-json-v1.7",
  "environment": "default",
  "file": "exports/default.cdx.json"
}
```

(archive-downloads)=

### Restoring archives

`conda workspace unarchive ARCHIVE` accepts a local path or an HTTP or HTTPS
URL. The URL path must end in a valid archive filename, such as
`example.tar.zst`, `example.tar.gz`, or `example.tar.bz2`. Response headers do
not change that filename. Remote archives are downloaded into private temporary
storage and pass through the same archive validation and extraction as local
files. The default target is a directory named after the archive in the current
directory.
`--target PATH` selects another destination. The target must not already exist.

```bash
conda workspace unarchive https://example.org/workspaces/example.tar.zst --target ./example
```

Extraction does not install environments. Add `--install` to install from the
included lockfile, and `-e/--environment` to select one environment.

Use `--receipt` to require the conventional sibling receipt,
`--receipt PATH` for a local receipt, or `--receipt URL` for an explicitly
located remote receipt. Without `--receipt`, unarchive does not request a
sibling receipt. See [Archive receipt reference](archive-receipts.md) for
selection, verification, and trust rules.

Downloads use conda's authentication and TLS settings. Redirects may switch
between HTTP and HTTPS, following conda's behavior, but cannot use other
schemes. Configure credentials through conda's existing authentication
facilities before retrieving an archive from a private host.

Connection retries use conda's settings. HTTP error responses abort the
download without automatic status retries, which could otherwise consume an
unbounded error body before the download size checks run.

Servers must send archive and receipt files without HTTP content compression.
Downloads request `Accept-Encoding: identity` and reject other HTTP
`Content-Encoding` values so download size limits apply to the transferred
bytes. The archive file's own compression, such as `.tar.gz` or `.tar.zst`,
remains supported.

`--dry-run` downloads and validates remote inputs in temporary storage. It
leaves the target and environment prefixes unchanged. With `--install`,
validation can also download packages into a temporary cache. Temporary
downloads are removed when the operation finishes or fails.

### Quickstart from an archive URL

```bash
conda workspace quickstart https://example.org/workspaces/example.tar.zst
```

This restores a new workspace, installs the selected environment from its
published `conda.lock`, and opens a shell in that workspace. The default
environment is `default`. Select another with `-e/--environment`.
The manifest, lockfile, and project files are preserved. A missing or stale
lockfile stops the operation instead of triggering a new solve.

The positional arguments determine which quickstart flow runs:

| Input | Behavior |
| --- | --- |
| One HTTP or HTTPS URL ending in `.tar.zst`, `.tar.zstd`, `.tar.gz`, or `.tgz` | Restore a workspace archive |
| Package specs, including URLs ending in `.conda` or `.tar.bz2` | Add packages to a workspace in the current directory |
| `--archive` with one archive URL | Restore a workspace archive, including `.tar.bz2` |

Filename matching uses the decoded URL path, excluding queries and fragments.
Use `--archive` for a workspace archive with the `.tar.bz2` suffix, which is
also used by conda packages:

```bash
conda workspace quickstart --archive https://example.org/workspaces/example.tar.bz2
```

Archive URLs cannot be combined with extra positional arguments. Quickstart
does not probe a server or retry a failed archive operation as a package
operation to decide how to interpret an input.

Conda's `MatchSpec` parser identifies package specifications, including
URL-qualified channels such as `https://conda.anaconda.org/conda-forge::numpy`
and bracketed URL selectors. Conda's registered package formats remain
available. `--archive` explicitly selects workspace restoration when a
filename format overlaps.

By default, the URL filename without its archive suffix names a new directory
under the current directory. The derived name must be a valid directory name.
`--target PATH` selects a different destination. An existing destination,
including an empty directory or symlink, is rejected. Archive metadata and
redirects cannot change the destination.

Archive quickstart rejects `--copy`/`--clone`, `--file`, `--format`, `--name`,
`--platform`, `-c/--channel`, `--override-channels`, `--force-reinstall`, and
`--frozen`. These options would select another source or change the published
workspace. `--locked` is accepted but unnecessary because archive installation
always uses the lockfile. `--copy` and `--clone` remain local manifest-copy
operations.

`--receipt`, `--receipt PATH`, and `--receipt URL` use the
{ref}`archive receipt rules <remote-archive-receipts>`.
`--require-sha256` requires a receipt and checks its conda package records.
`--allow-large-archive` raises the usual archive size limit.
These archive options and `--target` require an archive URL.

`--no-shell` suppresses the shell without skipping installation. `--json`
also suppresses the shell. `--dry-run` downloads and validates the archive
and selected environment without creating the destination. See
{ref}`the quickstart guide <quickstart-workspace>` for recovery
after an installation or shell failure.

### Shell startup

`conda workspace shell` and quickstart's shell step require conda-spawn 0.3.0
or later for activation and the interactive session. This version fixes
`conda` commands in shells started from initialized POSIX and Windows
PowerShell sessions, and activation with newer conda versions in cmd.exe.
The shell executable must be outside the workspace. Lookup uses absolute
PATH directories and ignores relative
entries and executables that resolve into the workspace.

Current conda activation code cannot safely quote all prefix paths. Shell
startup rejects workspace paths containing quotes, shell expansion or
command characters, or control characters. Spaces and Unicode text are
supported. For archive quickstart, choose a suitable full destination path
with `--target`, or use `--no-shell` to restore and install without starting
a shell. A failed shell step leaves the installed workspace in place.

(generated-file-permissions)=

### Generated file permissions

On POSIX systems, new manifests, lockfiles, export files, workspace archives,
OCI archive files, and receipts use mode `0600`, or a more restrictive mode
set by the process umask. Replacing an existing regular file preserves its
read, write, and execute permission bits. To share a generated file with
other users, set its permissions explicitly after writing it.

### Environment selection

When neither `-e/--environment` nor `--platform` is given,
`conda workspace install` installs the environments that support the current
platform and warns about each skipped environment. Feature platform restrictions
apply to this selection. If no environment supports the platform, installation
fails before changing any prefix.

Explicitly selecting an unavailable environment with `-e` fails with its
supported platforms. An explicit `--platform` must be supported by every
selected environment. It never skips unavailable environments automatically.
Use `-e` to narrow the selection.

### Locked installation

`conda workspace install --locked` requires a current lockfile. `--frozen`
uses the existing lockfile without checking whether the manifest has changed.
Both stop if the machine doesn't meet the system requirements in the lockfile.
Without `--platform`, frozen installs choose a compatible target from the
lockfile, even if the manifest's platform restrictions have changed. Without
`-e`, the environment names considered still come from the current manifest.
Missing environment entries and invalid lockfile data remain errors.
Manifest activation settings and local path dependencies are applied only when
the manifest can still resolve the selected target for the same operating system
and architecture as the locked packages.
For named locked targets without platform-specific packages, the manifest must
still provide the platform mapping. Otherwise installation fails because the
lockfile does not identify the target's operating system and architecture.

Both modes accept `--platform NAME` to select a declared platform variant for
the current machine. Its conda subdir must match the native platform. This
option does not enable installation for a different operating system or
architecture.

`-p/--prefix PATH` installs the selected environment at an explicit prefix.
It requires `-e/--environment` and either `--locked` or `--frozen`.

Add `--download-only` to validate and fetch locked packages without creating,
removing, or updating environment prefixes or building local Python packages.
It requires `--locked` or `--frozen`. Locked installation with `--dry-run`
fetches packages into a temporary cache to complete validation without changing
the environment, with or without `--download-only`.

(feature-platforms)=
### Platform management

Use `platform add` and `platform remove` to edit the workspace platform list.
Add `--feature NAME` to edit an existing named feature instead:

```bash
conda workspace platform add linux-64 win-64
conda workspace platform remove win-64
conda workspace platform add --feature tools linux-64
conda workspace platform remove --feature tools linux-64
conda workspace --file pyproject.toml platform add win-64
```

Both commands accept one or more platform names. Without `--feature`, they edit
`[workspace].platforms`, including legacy `[project].platforms` in `pixi.toml`.
With `--feature`, they edit `[feature.NAME].platforms`. For `pyproject.toml`,
they edit the corresponding selected `[tool.conda]` or `[tool.pixi]` tables.
They do not create features. Omit `--feature` to change workspace platforms
instead of using the unsupported `--feature default`.

Added names must be concrete platforms recognized by conda, or custom names
already declared in the workspace. `noarch` is a package category, not a solve
target, so it cannot be added, including through a custom name. Typo suggestions
are advisory. Adding an already listed platform has no effect. Removing a
platform that is not explicitly listed in the selected table is an error.

Workspace changes affect environments that derive their platforms from the
workspace. Explicit feature platform lists are unchanged.
Removing the last workspace platform retains `platforms = []`, so environments
that inherit it use the native platform. Existing rich platform entries keep
their subdir mappings, system requirements, and comments. A workspace definition
with a custom subdir mapping or system requirements cannot be removed while a
feature still references it. Remove those feature references first. An ordinary
platform such as `linux-64` can remain in a feature after removal from the
workspace list.

Changing a shared feature affects every environment that includes it. Adding
the first explicit platform starts a new list with the requested names. It
does not copy the inherited workspace platforms. Removing the last explicit
platform removes the setting, so environments derive their supported platforms
from their other features or the workspace.

By default, these commands update `conda.lock` without installing or changing
any environment prefix. Existing solutions for retained targets stay unchanged,
new targets are solved, and removed targets are dropped. If the lockfile is
stale, refresh it with `conda workspace lock` before editing platforms.
A missing lockfile is generated for the complete resulting workspace.

Use `--no-lockfile-update` to edit only the manifest. `--dry-run` validates
and previews the change without writing the manifest, lockfile, or prefixes.
Combining both flags previews only the manifest change.

The dependency command `conda workspace add --platform` continues to select
a platform-specific dependency table. It does not declare platform support.

### Workspace images

`conda workspace image` uses Docker Buildx to build a Linux image with your project
files and the environment they run in. It requires `--platform`, one of `--load`,
`--push`, or `-o/--output`, and something to start: either `-e/--environment` with a
command after `--`, or `--task` with a task from the manifest. Loading and pushing
also require `-t/--tag`. Tags may be repeated.

An image with `--task` contains every environment that the task and its
dependencies use. `-e` then works as it does for `conda task run`.

Applications can run from copied project files. Python path, Git, and URL
dependencies and editable installs are unsupported. Version-based PyPI
dependencies use the existing conda-pypi integration.

`--base-image` selects the Linux base. `--builder` reuses an existing Buildx
builder. `--env-var NAME=VALUE` sets a default environment variable for running
containers and may be repeated. The image stores the values, so don't use it for
secrets. Images for CUDA use the `cuda` version from the manifest, so the machine
that builds them only needs a GPU if a package uses it during installation. `--dry-run` previews the recipe and inputs without
invoking Docker. `--json` returns the environments, task, conda and OCI platforms, tags,
destination, environment defaults, CUDA version, and resulting image digests. See [Build a workspace image](../how-to/image.md)
for the complete workflow and source restrictions.

### Workspace launchers

`conda workspace ship` delegates a selected locked environment to conda-ship.
It requires `-e/--environment`, `--platform`, and `-o/--output DIR`. The
command reads the existing `conda.lock` without solving, installing a local
environment, or modifying the manifest or lockfile.

`--delegate-executable` overrides the executable configured in
`[tool.conda-ship]`. `--artifact-layout online|external|embedded` overrides the
manifest's layout. Runtime naming and version settings remain in
`[tool.conda-ship]`. The global `--file` option selects the exact source manifest.

`--dry-run` previews the build without downloading packages or writing
artifacts. `--json` emits one result on stdout with `success`, `environment`,
`platform`, `output`, and `dry_run`. `output` is the absolute output directory,
and `dry_run` indicates whether this was a preview. The detailed builder plan
and build diagnostics go to stderr. A failed builder preserves its exit code
and emits no success result. Named platform variants and local path, Git, or
URL PyPI dependencies are unsupported. No project source files or manifest
tasks are copied into the launcher.

The launcher installs its managed environment on first use. Online artifacts
download packages then, while external and embedded bundles download them
during the build. Install conda-ship 0.11.1 or later in the environment that
runs conda with `conda install -n base "conda-forge::conda-ship>=0.11.1"`,
replacing `base` if needed. See
[Ship a workspace environment](../how-to/ship.md) for prerequisites and examples.

### Importing manifests

Without `-e/--environment`, `conda workspace import SOURCE` converts a
supported source manifest into a complete new `conda.toml`. It does not merge
with an existing workspace, update `conda.lock`, or install an environment.
Use `-o/--output` to select another output path. The global `--file` option is
not accepted in this conversion mode.

When importing `pixi.toml` or `pyproject.toml`, the source must be a regular
file without symbolic links in its directory path. This also applies to
`--dry-run`.

Use `-e/--environment` to import one `environment.yml` or `environment.yaml`
as a new named environment in an existing workspace:

```bash
conda workspace import -e test environment.yml
conda workspace --file path/to/pixi.toml import -e test environment.yml
```

The positional path is always the source. The global `--file` option selects
the exact `conda.toml`, `pixi.toml`, or supported `pyproject.toml` to modify.
`-o/--output` cannot be combined with `-e/--environment`.

The imported conda and PyPI dependencies are private to the new environment,
which does not inherit the workspace's default dependencies. If the source
omits `channels` or `platforms`, the new environment uses the workspace
values. An explicit channel list must match the workspace channels in the
same normalized order, and the `nodefaults` marker is rejected. An explicit
platform list must match the declared workspace platform names.

Named import updates the complete `conda.lock` and installs the new environment
by default. `--no-install` updates the manifest and complete lockfile without
changing a prefix. `--no-lockfile-update` updates only the manifest.
`--force-reinstall` permits replacement of an existing inactive target prefix
and cannot be combined with either opt-out. Use `--dry-run` to validate and
solve the prospective workspace without writing the manifest, lockfile, or
prefix.

### Workspace snapshot

`conda workspace info --json` returns the workspace metadata and lock
status together with `environment_details`. Each environment entry
includes its declared features, `no_default_feature`, prefix,
installation state, channels, supported platforms, and one resolution
for every platform. Resolved conda and PyPI dependencies include the
winning manifest table:

```json
{
  "spec": "python >=3.12 py*",
  "provenance": {
    "source": "workspace",
    "table": "[environments.test.dependencies]",
    "location": {
      "environment": "test",
      "feature": null,
      "platform": null
    },
    "inherited_from": "[workspace.dependencies]"
  }
}
```

`source` is `"workspace"` when the dependency comes from a manifest
dependency table. Use `provenance.location` to build the `--environment`,
`--feature`, and `--platform` selectors accepted by `workspace remove` and,
for conda dependencies, `workspace update`. PyPI removals also need `--pypi`,
identified by the containing `pypi_dependencies` collection. `environment` and
`feature` are mutually exclusive, and all three fields are `null` for a
top-level default declaration. `platform` is the manifest target key accepted
by `--platform`, including a rich workspace platform name rather than only its
resolved conda subdir. `table` is the human-readable manifest location and
should not be parsed by programs.

`source` is `"project"` when a `pyproject.toml` workspace takes the dependency
from standard Python metadata. `[project] requires-python` supplies `python`;
`[project] dependencies` supplies the default feature;
`[project.optional-dependencies] <extra>` and `[dependency-groups] <group>`
supply the feature that lists the extra or group. `location` is `null` because
`workspace remove` and `workspace update` cannot change these tables.

A workspace `python` dependency replaces `requires-python`. Version limits for a
PyPI package add up instead, so `spec` can include limits from tables that
`table` does not name. `table` is the workspace table if one applies, and
otherwise the last project table that lists the package.

`inherited_from` appears only when the winning conda declaration uses
`{ workspace = true }`. In that case, `location` still identifies the
declaration selected for mutation. Rich platform entries report both the
declared platform name and its conda subdir. PyPI specs use their
manifest-compatible structured form so Git selectors and editable paths remain
available to consumers.

Pass `--packages` to include each installed prefix's package records:

```bash
conda workspace info --json --packages
```

Without `--json`, `--packages` appends package tables to the workspace
overview.

This single call replaces separate `workspace envs`,
`workspace info -e`, and `workspace list -e` calls for every
environment. Without `--packages`, package records are omitted.
Uninstalled environments have an empty `packages` list when package
records are requested.

Auto-generated from the `conda workspace` argument parser.

```{eval-rst}
.. argparse::
   :module: conda_workspaces.cli
   :func: generate_workspace_parser
   :prog: conda workspace
```

## conda task

Auto-generated from the `conda task` argument parser.

```{eval-rst}
.. argparse::
   :module: conda_workspaces.cli
   :func: generate_task_parser
   :prog: conda task
```
