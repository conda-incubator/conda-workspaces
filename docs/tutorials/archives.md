# Archives

![archive demo](../../demos/archives.gif)

Package a workspace into a portable archive, then restore it on another
machine or in CI.

## Prerequisites

- conda (>= 26.10) with the conda-workspaces plugin installed
- A workspace with a manifest (`conda.toml`, `pixi.toml`, or `pyproject.toml`) and `conda.lock`

## Create a workspace archive

An archive bundles your manifest, lockfile, and source files into a
single `.tar.zst`, `.tar.gz`, or `.tar.bz2` file. In a git repo, only
tracked files are included.

```bash
conda workspace archive -o my-project.tar.zst
```

The resulting file contains everything needed to reproduce the
workspace elsewhere:

```text
my-project.tar.zst
  conda.toml
  conda.lock
  src/
    app.py
    ...
```

The selected workspace manifest and `conda.lock` must be regular files.
Replace either symlink with a regular file before creating an archive.
Archives created by other tools must also store these root members as
regular files before `unarchive --install` can use them.
An installable archive must contain exactly one valid root workspace manifest:
`conda.toml`, `pixi.toml`, or a workspace-bearing `pyproject.toml`. Remove
extra root manifests before creating the archive.

If no `-o` is given, the archive is named after the workspace
(`<name>.tar.zst`) and placed in the workspace root. The workspace name
must be a single filename segment for this default. Pass `-o/--output`
when you want to write the archive somewhere else.

New archives and receipts follow the
{ref}`generated file permissions <generated-file-permissions>`.

## Use gzip compression

For broader compatibility, use a `.tar.gz` extension:

```bash
conda workspace archive -o my-project.tar.gz
```

## Exclude files

Configure permanent file exclusions in your manifest:

```toml
[workspace.archive]
exclude = ["docs/**", "*.log", "data/raw/**"]
```

Or pass one-off exclusions on the command line:

```bash
conda workspace archive --exclude "benchmarks/**" --exclude "*.csv"
```

Both sources are combined. Built-in exclusions (`.git`, `__pycache__`,
`.conda/envs`, `.pixi`, and common credential material such as `.env`,
`.ssh`, `.aws`, and `.npmrc`) always apply regardless of configuration.

## Extract an archive

Extract the archive on the receiving machine:

```bash
conda workspace unarchive my-project.tar.zst
```

This creates a `my-project/` directory (derived from the archive
filename) containing the full workspace. To choose a different
location:

```bash
conda workspace unarchive my-project.tar.zst --target /path/to/destination
```

The target path must be absent. `unarchive` refuses to extract over an
existing file, link, or directory, including an empty directory. Remove an
empty target before retrying.

Extraction is limited to 4 GiB of raw and expanded bytes by default. Use
`--allow-large-archive` only for a trusted archive that needs more space.
The 100 GiB hard limit still applies. Unarchive checks available disk space
before snapshotting and writing extracted files or bundled package copies.
Before extraction, it also checks available inodes and limits the number of
files and directories an archive can create, including directories implied by
member paths.

After extraction, install the environments from the lockfile:

```bash
cd my-project
conda workspace install --locked
```

## Restore a hosted archive

To restore a hosted archive, install its default environment, and open a shell
in the restored workspace, use:

```bash
conda workspace quickstart https://example.org/workspaces/my-project.tar.zst
```

This creates a new `my-project/` directory and installs from the published
lockfile. Add `--no-shell` to install without opening a shell. See
{ref}`quickstart-workspace` for destination
and environment selection, receipts, and recovery after a failed install.

You can give unarchive an HTTP or HTTPS URL instead of downloading the archive
by hand. For an archive hosted at the example URL below:

```bash
conda workspace unarchive https://example.org/workspaces/my-project.tar.zst
```

The command downloads the archive into temporary storage, validates it, and
restores the workspace into `my-project/` in your current directory. That
directory must not already exist. The temporary download is removed after the
operation, and the restored workspace remains available.

For a private host, first configure the credentials using conda's existing
authentication facilities. The command has the same form:

```bash
conda workspace unarchive https://repo.example.org/workspaces/my-project.tar.zst \
  --target ./private-workspace
```

Downloads use conda's TLS settings and redirect handling. Plain HTTP is also
supported, although it does not authenticate the server or protect the
connection from modification. Choose a source you trust to provide the
workspace and its packages.

If the publisher supplies the conventional sibling receipt, require it with
`--receipt`:

```bash
conda workspace unarchive https://example.org/workspaces/my-project.tar.zst \
  --receipt \
  --target ./verified-workspace
```

This retrieves `my-project.tar.zst.receipt.json` from the same URL directory
and verifies it before accepting the workspace. A missing or invalid receipt
stops restoration. Without `--receipt`, unarchive does not request that file.
A receipt provided separately can be selected with `--receipt PATH` or
`--receipt URL`. See {ref}`remote-archive-receipts` for examples and trust details.

To install a hosted workspace in the same operation, add `--install`:

```bash
conda workspace unarchive https://example.org/workspaces/my-project.tar.zst \
  --receipt \
  --target ./installed-workspace \
  --install
```

Without a verified receipt, installation can still use conda's normal package
download path, but it does not use packages bundled inside the archive.
Extraction alone does not install packages or run manifest tasks.

## Extract and install in one step

![archive install demo](../../demos/archives-install.gif)

Pass `--install` to extract the archive and install all environments
from the lockfile in a single command:

```bash
conda workspace unarchive my-project.tar.zst --target /path/to/destination --install
```

This extracts the archive, then runs the equivalent of
`conda workspace install --locked` in the extracted workspace.

## Install an environment to an explicit prefix

Use `-e/--environment` with `--prefix` to install one archived workspace
environment to a final runtime prefix:

```bash
conda workspace unarchive my-project.tar.zst \
  --target /tmp/workspace \
  --install \
  -e runtime \
  --prefix /opt/runtime
```

This extracts the workspace into `/tmp/workspace` and installs the
`runtime` environment from the lockfile directly at `/opt/runtime`.

For image builders or staged filesystem roots, add `--dest`:

```bash
conda workspace unarchive my-project.tar.zst \
  --target /tmp/workspace \
  --install \
  --dest /tmp/rootfs \
  -e runtime \
  --prefix /opt/runtime
```

With `--dest`, files are written under `/tmp/rootfs/opt/runtime`, but
the environment's final runtime prefix remains `/opt/runtime`.
`unarchive` warns if any installed files still reference the physical
staging prefix.

## Lock before archiving

If your lockfile is out of date or does not exist yet, pass `--lock`
to solve and write `conda.lock` before creating the archive:

```bash
conda workspace archive --lock
```

This is equivalent to running `conda workspace lock` followed by
`conda workspace archive` in a single command.

## Preview archive operations

Preview archive creation with `--dry-run`:

```bash
conda workspace archive --lock --receipt --dry-run -o my-project.tar.zst
```

The command validates the workspace and solves the requested lock data,
then reports the archive and receipt paths without writing any of them.

Preview extraction and installation the same way:

```bash
conda workspace unarchive my-project.tar.zst \
  --target /tmp/workspace \
  --install \
  --dry-run
```

The archive is staged in a temporary directory so its manifest, lockfile,
packages, and optional receipt follow the same validation path as a real
extraction. The staging directory is discarded, the requested target and
package cache remain unchanged, and no environment prefix is created or changed.

For a remote archive, a preview still downloads the archive and any requested
receipt to validate them:

```bash
conda workspace unarchive https://example.org/workspaces/my-project.tar.zst \
  --receipt \
  --target ./preview-workspace \
  --dry-run
```

Temporary downloads are removed afterward. Add `--json` when a script needs a
single structured result rather than progress messages.

## Write a receipt for verification

![archive receipt demo](../../demos/archives-receipt.gif)

Pass `--receipt` to write an external JSON receipt next to the archive:

```bash
conda workspace archive --lock --receipt -o my-project.tar.zst
```

This creates:

```text
my-project.tar.zst
my-project.tar.zst.receipt.json
```

The receipt is an in-toto Statement that records SHA-256 digests for
the archive, the manifest, and `conda.lock`, plus a per-environment
package inventory from the lockfile. Use an explicit receipt path when
your release process stores attestations separately:

```bash
conda workspace archive \
  --receipt attestations/my-project.receipt.json \
  -o dist/my-project.tar.zst
```

On the receiving side, pass `--receipt` to verify before the workspace
is moved into place:

```bash
conda workspace unarchive my-project.tar.zst --receipt --target /tmp/verified
```

Or point to the explicit receipt path:

```bash
conda workspace unarchive dist/my-project.tar.zst \
  --receipt attestations/my-project.receipt.json \
  --target /tmp/verified
```

Verified extraction checks the archive digest before extraction, then
extracts to a temporary staging directory, verifies the extracted
manifest, lockfile, and package inventory, and only then moves the
workspace to the target. The target path must be absent.

Receipts require both the manifest and `conda.lock` to be present in the
archive. If `include`, `exclude`, or `--exclude` filters would remove
either file, `conda workspace archive --receipt` fails before writing
the archive or receipt.

For stricter package inventory checks, require every compared package
record to include SHA-256:

```bash
conda workspace unarchive my-project.tar.zst \
  --receipt \
  --require-sha256 \
  --target /tmp/verified
```

## Bundle packages for offline use

![archive bundle demo](../../demos/archives-bundle.gif)

When the target machine has no internet access, use `--bundle` to
include all resolved conda package archives (`.conda` or `.tar.bz2`)
inside the archive.

You need a lockfile first. Pass `--lock` to generate one automatically,
or run `conda workspace lock` beforehand.

```bash
conda workspace archive --lock --bundle -o my-project-offline.tar.zst
```

This adds a `packages/` directory inside the archive. Package hashes
are verified against the lockfile before bundling. Archives created by
other tools must store each package file directly under `packages/`,
without nested directories or links.

On the receiving end, pair bundled archives with a receipt. The combined
`unarchive --install` command verifies the receipt and stages bundled packages
in a temporary cache for that installation:

```bash
conda workspace archive --lock --bundle --receipt -o my-project-offline.tar.zst
CONDA_OFFLINE=true conda workspace unarchive my-project-offline.tar.zst \
  --receipt \
  --install
```

Omit `--install` when you only want to extract the files. Extraction leaves
bundled packages in the workspace's `packages/` directory and does not add
records to a conda package cache:

```bash
conda workspace unarchive my-project-offline.tar.zst --receipt
```

Use the combined command above for an offline installation with an empty
cache. A later plain `conda workspace install --locked` does not automatically
read the extracted `packages/` directory.

## Security

Archives are extracted with path traversal protection. Every member is
validated before extraction: absolute paths, `..` components, symlinks
escaping the target directory, hardlinks, and special file types (device
nodes, FIFOs) are all rejected. Extraction also requires a supported Python
patch release that provides `tarfile.data_filter`. Update Python before
retrying if that filter is unavailable.

Archive creation and extraction use descriptor-relative filesystem operations
when the platform provides them. On platforms without those APIs, member
validation and path-based publication checks remain in place, but an active
process running as the same operating-system user can still race a parent path
or junction by swapping and restoring it during one operation.

When `--bundle` is used, package hashes are verified against the
lockfile's SHA256 entries at archive creation and before receipt-verified
temporary staging for installation. Packages without a SHA256 entry in the
lockfile are rejected instead of being staged for installation.

Receipt verification covers package archives used from the bundle. The
temporary package cache is removed after the combined installation. An
unsigned receipt does not establish that its claimed channel supplied those
packages.

### Trust model for bundled archives

The package hashes in a bundled archive match the lockfile included in
the archive. The lockfile itself is not externally signed. An untrusted
source could alter both the packages and the lockfile so their hashes
still match.

To guard against this:

- Obtain archives only from trusted sources.
- Use `--receipt` and distribute the receipt through a separate trusted
  channel when bundled packages should be used for offline installation.
- Use `conda workspace install --locked` so the solver does not
  silently add packages beyond what the lockfile specifies.

### Trust model for receipts

A receipt is an integrity record, not a signature. It can detect that an
archive, extracted manifest, extracted lockfile, or lockfile package
inventory differs from the receipt. It does not prove who created the
receipt.

For provenance-sensitive workflows, distribute the receipt through a
separate trusted channel or sign it with your release signing system.
Pair `--receipt` with `--bundle` when you want one archive to carry the
package artifacts and one sidecar receipt to bind the archive to the
lockfile inventory.

## Next steps

- {ref}`Archive configuration <archive-configuration>` for all archive settings
- {ref}`Archives <archives>` for a feature overview
- [Archive receipt reference](../reference/archive-receipts.md) for the
  receipt JSON format and verification rules
- [CLI reference](../reference/cli.md) for the full `archive` and
  `unarchive` command-line options
