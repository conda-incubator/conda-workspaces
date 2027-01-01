# Changelog

All notable changes to conda-workspaces will be documented here.

The format follows [Keep a Changelog](https://keepachangelog.com/).

## Unreleased

### Added

- Add `--expect-manifest` and `--expect-lock` to `conda workspace lock --merge`.
  They take the SHA-256 checksums of the files you reviewed. If either file has
  changed since, the merge fails and writes nothing. `--expect-lock missing`
  means there was no `conda.lock`. (#269)
- Show what would change in `conda workspace lock --dry-run`, also with `--merge`.
  It lists the packages added, removed and changed for each environment and
  platform, or says that the lockfile is up to date. With `--json`, the
  packages are in `changes`, and `up_to_date` says whether the lockfile would
  stay the same. (#267)
- Read PEP 735 `[dependency-groups]` from `pyproject.toml`. An environment that
  lists a group name in its `features` gets the group's requirements as PyPI
  dependencies, including those from `include-group`. A group named `default`
  joins the default feature. Version limits add to those of conda dependencies
  and `[pypi-dependencies]` entries for the same package. (#243)
- Read `project.dependencies` from `pyproject.toml` into the default feature, and
  `[project.optional-dependencies]` as features of the same name, as pixi does.
  References to the project's own extras, such as `my-project[test]`, are
  expanded.
- Use `requires-python` from `[project]` as the `python` dependency of a
  workspace defined in `pyproject.toml`. A `python` dependency in the workspace
  configuration takes precedence. If your workspace had no `python` dependency,
  run `conda workspace lock` after upgrading. (#244)
- Support environment markers on PyPI dependencies, including `env-markers` in
  `[pypi-dependencies]` tables.
- Set default environment variables for containers with
  `conda workspace image --env-var NAME=VALUE`. They take precedence over values
  from the manifest and activation hooks, and `docker run -e` can override them.
  (#186)
- Build workspace images for CUDA on machines without a GPU. They use the `cuda`
  version from the manifest. (#187)
- Start a workspace image with a task, using `conda workspace image --task NAME`. The
  image contains every environment that the task and its dependencies use. (#171)

### Changed

- `conda workspace lock --merge` keeps the environments and platforms in
  `conda.lock` that no fragment covers. It used to drop them. You can now update
  one environment or platform and leave the rest alone. (#270)
- Environments in a `pyproject.toml` workspace now include
  `project.dependencies`, so existing `conda.lock` files may be out of date.
- Require conda 26.10, which installs conda-pypi and conda-rattler-solver and
  uses the rattler solver by default. PyPI extras and environment markers need
  it.
- Require conda-lockfiles 0.2.2.
- Install the latest conda-workspaces release and its dependencies when building
  workspace images, instead of version 0.9.0.
- Keep the installed environment when `conda workspace image --builder` runs again
  after a change to other project files. It used to download and install all
  packages again. (#185)
- `conda workspace image` no longer accepts `--e` and `--en` as short forms of
  `--environment`. Use `-e`. (#186)
- A task under `[target.<platform>.tasks]` now replaces the whole task on that
  platform, as in pixi. It used to change only the fields it set. Repeat the
  fields you want to keep. If `build` has `depends-on = ["clean"]`, replace
  `build = "nmake"` with `build = { cmd = "nmake", depends-on = ["clean"] }`. To
  change single fields and keep the rest, use `[tasks.build.target.win-64]`,
  which pixi doesn't accept.
- A list under `[target.<platform>.tasks]` now names the tasks to run on that
  platform, as it does under `[tasks]` and in pixi. It used to run as a command.
  Put any command written as a list in a table: replace
  `build = ["nmake", "all"]` with `build = { cmd = ["nmake", "all"] }`.
- Target tables now apply to the same platforms as in pixi. Besides a platform
  name or subdir, a target can be a family (`unix`, `linux`, `osx`, `macos` or
  `win`) or a pattern such as `"linux-*"`. Such tables used to be ignored. If
  your manifest has some with dependencies, run `conda workspace lock` after
  upgrading.
- If several target tables match a platform, the last one in the manifest now
  wins, as in pixi. A table for a named platform used to win over one for its
  subdir wherever it stood. To keep that, put `[target.linux-64-cuda]` after
  `[target.linux-64]`.
- A task that is only defined under `[target.<platform>.tasks]` now fails on
  other platforms, as in pixi, and `conda task list` leaves it out there. It used
  to run everywhere. To keep running it everywhere, define it under `[tasks]`. If
  other tasks depend on it and it has nothing to do elsewhere, add something like
  `setup = "echo Nothing to set up"` under `[tasks]`.
- Task dependencies now run in the order `depends-on` lists them. They used to
  run alphabetically, so `depends-on = ["test", "lint"]` ran `lint` first. To
  keep that order, write `depends-on = ["lint", "test"]`. If `test` needs `lint`
  to finish first, give `test` its own `depends-on = ["lint"]` instead.
- `conda task run` now exits with the exit code of the failed task instead of 1,
  as pixi does. A task ended by a signal gives 128 plus the signal number.

### Fixed

- Accept `subdir` in `[workspace].platforms` tables, the key that pixi's
  documentation uses. Manifests with it failed to load. `platform` still works,
  and is what conda-workspaces writes, so that earlier releases can read the
  file. An entry that sets both is an error, as in pixi.
- Apply `[system-requirements]` only to platforms that can have them.
  With `libc = "2.28"`, `conda workspace lock` failed for macOS and Windows with
  "packages not found". The same happened with `macos` and `windows` entries on
  other systems, and with `cuda` on macOS.
- Lock environments that declare `cuda` on machines without CUDA. This failed
  unless `CONDA_OVERRIDE_CUDA` was set. On machines with CUDA, the installed
  version is still used. Installing still needs the declared version or newer.
- Fail with a normal error if `[system-requirements]` contains a version range,
  such as `libc = "2.28.*"`. Locking for another system crashed with the rattler
  solver.
- Let a running task clean up when its container is stopped and `conda task run`
  is the container's first process. The stop signal never reached the task.
- `conda workspace info --json` now reports dependencies from standard
  `pyproject.toml` metadata instead of failing. Provenance adds `source`
  (`workspace` or `project`), and `location` is `null` for `project`. (#265)
- `--dry-run` no longer crashes if another conda process updates the repodata
  cache at the same time.
- Accept PyPI extras in any spelling, such as `TOML` or `Foo_Bar`, instead of
  failing with "Invalid extras names".
- Skip platforms with missing packages in `conda workspace lock --skip-unsolvable`.
  It stopped with "packages not found" instead, and still does if conda is
  offline. The reason for each skipped platform is now readable, with line
  breaks. Without the option, the error now names the environment and platform.
  With `--json`, its `exception_name` is now `SolveError`, as for other failed
  solves.
- Name the declared platform when a solve fails. For a named platform such as
  `gpu`, the error showed the subdir, such as `linux-64`.
- Install PyPI dependencies that accept any version, such as `six = "*"`. They
  were left out of the environment and `conda.lock` without an error.
- Keep all version limits when an imported or exported `pip` list names a package
  more than once. Only the last limit was kept. (#262)
- Keep features without any content in `conda workspace import`. An environment
  that listed one made the imported `conda.toml` fail to load.
- Resolve arguments for tasks run through `depends-on` the same way as for the
  task named on the command line. Defaults and `choices` apply, a missing
  argument is reported by name, and arguments passed further down the
  dependency chain are no longer lost. A `depends-on` entry that passes a value
  missing from `choices` now fails. Add the value to `choices` to keep using it.
  (#246)
- Report an error when `depends-on` entries pass different arguments to the
  same task in one run. Previously one entry's arguments were used and the
  others were ignored. To run a command with each set of arguments, write one
  task per set, each with its own `cmd`. (#246)
- Accept every supported task argument form in the `conda.toml` JSON schema and
  describe them in the specification: a plain argument name, `choices`, and
  `depends-on` arguments passed by name. Files that used them, including ones
  written by `conda task export`, failed validation.
- Accept tasks written as a list of dependencies, and `target` tables inside a
  task, in the `conda.toml` JSON schema. The schema described such a list as a
  command and rejected `{ task = "lint" }` entries in it.
- Keep list commands intact in `conda task export`. A task or platform override
  with only a list command was written as a quoted string, which failed to run.
  In files exported earlier, replace values like `"['ruff', 'check']"` with
  `{ cmd = ["ruff", "check"] }`, or export them again.
- Keep platform-specific tasks in `conda workspace import`. Tasks under
  `[target.<platform>.tasks]` were left out of the new `conda.toml`. If you
  imported a manifest earlier, import it again or copy those tasks over.
- Leave dependencies out of `conda task run --dry-run --skip-deps`. They were
  listed as "Would run", although `--skip-deps` skips them.
- Use every channel a workspace lists. Channels that conda groups under one name
  were treated as duplicates, and only the first was used. This affected
  `pkgs/main` with `pkgs/r`, and any channels listed together in the
  `default_channels` setting. Run `conda workspace lock` again if your workspace
  lists such channels.
- Show and export these channels under their own names instead of `defaults`.
- Accept a lockfile when a dependency is pinned to one of these channels. It was
  reported as out of date right after locking.
- Refuse `conda workspace lock --merge` when the result doesn't fit the manifest.
  The merge used to write such a `conda.lock` and report success. It now checks
  every platform, fails with the reason and writes nothing. (#268)
- Run workspace images that have activation scripts as any user, for example with
  `docker run --user`. Installed scripts now keep the permissions of the original.
  Since 0.10.0, only the user who installed them could read them. Rebuild affected
  images.
- Build workspace images if the workspace name or `envs-dir` contains square brackets.
  The build failed because Docker reads them as a pattern.
- Reject line breaks in `envs-dir` when building workspace images. They could add
  instructions to the generated Dockerfile.
- Check the system requirements recorded in `conda.lock` in
  `conda workspace install --frozen`, such as the glibc version. It only checked
  the ones in the packages, which can differ. (#187)
- Name the manifest setting when a system requirement has an invalid version, such
  as `cuda = ">=12.4"`. The error showed `>=>=12.4`. (#187)

## 0.14.1 — 2026-12-19

### Fixed

- Resolve a task's relative `cwd` against the manifest's directory instead of
  the caller's current directory, as pixi does. `--cwd` on the command line
  still resolves against the caller's directory. (#237)

## 0.14.0 — 2026-12-15

### Fixed

- Refuse to install workspace environments into an `envs-dir` inside a conda
  environment, such as a project-root `.conda` environment created by an
  editor. Removing that environment would also delete the workspace
  environments. (#232)
- Align the `conda.toml` specification and JSON schema with the
  implementation. The schema rejects empty, `.`, and `..` values for
  `envs-dir` and describes `solve-group` as ignored. The specification states
  that `envs-dir` cannot be the workspace root and that a `default`
  environment always exists. (#231)

## 0.13.1 — 2026-12-02

### Fixed

- Respect `workspace.envs-dir` when reading `conda.toml`, `pixi.toml`, and
  the corresponding `pyproject.toml` sections. Custom environment directories
  no longer fall back silently to `.conda/envs`.
- Exclude custom environment directories from workspace archives and image
  build contexts without scanning their installed files.

## 0.13.0 — 2026-12-01

### Added

- Added `conda workspace ship` to build native launchers from a selected locked
  workspace environment through conda-ship 0.11.1 or later, with online,
  external, and embedded package layouts. (#194)
- Added archive-URL quickstart to restore a workspace, install its selected
  locked environment, and open a shell without solving again. (#214)
- Added HTTP and HTTPS archive and receipt sources to `unarchive` and
  `WorkspaceArchive.open_source()`, with receipt verification and JSON
  results. (#213)
- Added `--version` to `cw`, `ct`, `conda workspace`, and `conda task`. (#224)
- Added Python 3.15 support. (#223)

### Changed

- Raised the minimum Python version to 3.11 to match conda-spawn 0.3.0
  on conda-forge. (#228)
- Require conda-lockfiles 0.2.1 or later. (#222)

### Fixed

- Recognize PyPI wheel URLs from the conda-pypi channel and preserve their
  solved package names, builds, and build numbers in workspace locks.
  Regenerate older wheel-containing locks that lack this metadata with
  `conda workspace lock`. (#222)
- Require conda-spawn 0.3.0 or later so `conda` commands work in workspace
  shells started from initialized POSIX and Windows PowerShell sessions.
  This also includes the cmd.exe activation fix for newer conda versions.
  (#205, #228)
- Preserve line breaks in CLI errors while escaping terminal controls. (#225)
- Use workspace channels and channel priority when building local path
  dependencies. (#227)
- Install all environments that support the host platform with
  `conda workspace install`, warning about platform exclusions. Unsupported
  explicit `-e` or `--platform` selections fail with supported-platform hints,
  as do installs with no compatible environments. Missing or invalid lock
  entries remain errors. (#219, #226)
- Select targets from the lockfile during `conda workspace install --frozen`
  when `--platform` is omitted, even after manifest platform restrictions change.
  Named targets use locked package metadata where available, with manifest
  mappings required for empty or noarch-only named targets. Apply manifest
  activation settings and local path dependencies only when the manifest target
  has the same operating system and architecture as the locked packages. (#226)
- Preserve PyPI dependency extras when constructing conda MatchSpecs. (#223)

### Security

- Resolve shell executables outside the workspace and reject workspace paths
  that conda cannot safely quote during activation. (#214)
- Run conda-ship in isolated Python mode so workspace files and `PYTHONPATH`
  cannot replace the installed builder. (#194)

## 0.12.0 — 2026-10-20

### Added

- Added `conda workspace platform add/remove` to manage workspace platforms,
  with `--feature NAME` for existing named features. The commands preserve rich
  platform definitions and inheritance, retain locked solutions, and solve only
  newly required targets. Installed environments keep their current platform.
  (#200)

### Changed

- Task commands that reference named arguments must use list-form `cmd` values.
  For example, replace `cmd = "pytest {{ test_path }} -v"` with
  `cmd = ["pytest", "{{ test_path }}", "-v"]`. Task environment values continue
  to support named arguments. See the [task argument migration guide](https://conda-incubator.github.io/conda-workspaces/features/tasks/#task-arguments).
  (#200)
- Bundled archive packages now use a temporary cache during installation.
  Extraction alone leaves them under `packages/` without priming a shared conda
  cache. Use `unarchive --install --receipt` for an offline installation. A later
  `install --locked` does not automatically read the extracted bundle. (#200)
- Python callers should remove `prime_cache=True` from
  `WorkspaceArchive.extract()` or use `WorkspaceArchive.install()` with a
  receipt for bundled installation. The `package_cache` argument is now ignored
  by both methods. (#200)
- Archive extraction is limited to 4 GiB of raw and expanded data by default.
  Use `--allow-large-archive` for trusted inputs above that limit. The 100 GiB
  hard limit still applies. (#200)
- Updated CI and release workflows to `prefix-dev/setup-pixi` 0.11.0,
  `actions/upload-artifact` 7.0.2, and `actions/download-artifact` 8.0.2. (#202)

### Fixed

- Preserve the caller's working directory in `conda workspace run`, so relative
  scripts and files resolve where the command was invoked. (#197)
- Distinguish unknown platform names from valid platforms unsupported by an
  environment, suggest close matches, and identify the manifest settings to edit.
  (#199)
- Preserve interleaved tool tables when editing `pyproject.toml` manifests.
  Workspace mutations also honor conda's configured JSON output, including
  `CONDA_JSON=true` and `--console json`. (#200)
- Validate large environment/platform lockfile matrices consistently during
  status checks and selective updates. Reuse package indexes, parsed channels,
  and validated data across targets, exports, and bulk installs. (#200)
- Bound aggregate feature merging, dependency matching, and metadata expansion
  before expensive work. Shared YAML aliases, merges, and referenced manifest
  imports remain supported within those limits. (#200)
- Validate lockfile versions, channel URLs, package metadata, and Python
  site-packages paths before package conversion. Preserve credential redaction
  for shared YAML values and discard hidden YAML metadata before publication.
  (#200)
- Bound task dry-run previews while supporting deep dependency chains and
  showing shared dependencies without repeatedly expanding them. (#200)
- Bound archive file selection, PAX metadata, decompression, and expanded receipt
  inventories. Check free disk space and available inodes before writing, and
  prune excluded environment directories during non-Git archive traversal.
  (#200)
- Escape environment names in platform warnings. (#200)

## 0.11.1 — 2026-10-02

### Changed

- Removed the undocumented `solve_prefixes` keyword from `render_lockfile()`
  and `generate_lockfile()`. Full lock generation now chooses its own temporary
  prefixes. (#189)

### Fixed

- Fixed full lock generation reusing installed native packages for other
  platforms. Each target now solves in an empty temporary prefix, independent
  of installed packages and environment history. Run `conda workspace lock`
  after upgrading to regenerate affected locks. Regeneration may update
  package versions. (#188, #189)

## 0.11.0 — 2026-10-01

### Changed

- Clarified documentation and CLI messages to distinguish workspace environments
  and configuration from the user's project. Task documentation now distinguishes
  manifest tasks from user tasks, including tasks used without a workspace.
  (#181)
- Renamed the introductory tutorial to "Your first workspace" and moved it to
  `first-workspace`. Existing tutorial URLs and section links still work. (#181)
- Updated the Pixi compatibility demo to use `[workspace]`, clarified the
  ecosystem demo, and refreshed both recordings. Legacy Pixi `[project]`
  manifests remain supported. (#181)

## 0.10.0 — 2026-09-18

### Added

- Added `conda workspace image` to build a locked Linux environment and project
  files into a container image through Docker Buildx. Images preserve activation
  and can be loaded into Docker, exported as OCI archives, or pushed to a
  registry. Python path, Git, and URL dependencies are not supported. (#175)
- Added public lock environment discovery, concrete platform inference, and
  source-preserving selection without package downloads. (#173)
- Added support for named-only locks when reconstructing metadata-only
  environments. (#173)
- Allowed lock satisfiability checks to select one environment's package
  requirements while retaining workspace declaration checks. (#176)

### Fixed

- Preserved explicit package build numbers when writing and reading workspace
  locks with released conda-lockfiles versions. (#177)
- Released temporary prefix metadata from conda's cache after selective lock
  updates, including failed updates. (#177)
- Rejected malformed channels and dependency values instead of dropping or
  coercing them. Rejected unsupported conda dependency fields and environment or
  target channel overrides before they can change the requested solve. (#172)
- Let callers of `ManifestParser.parse_text` reject embedded URL credentials
  during the same parse with `reject_url_credentials=True`. (#172)

## 0.9.0 — 2026-08-28

### Added

- Added `conda workspace sbom` to export one locked or installed workspace
  environment as a CycloneDX 1.7 JSON SBOM through the optional conda-sboms
  plugin. Lockfile mode adds validated manifest dependency roots, prefix mode
  keeps conda history roots, metadata flags set product, manufacturer, and author
  identities per export, and `--reproducible` omits unstable timestamps.
  (#159, #160)
- Added `conda workspace add -e NAME` to declare, lock, and install a named
  environment without requiring a package. Compose existing features with
  repeatable `--with-feature`, or exclude the default feature with
  `--no-default-feature`. `conda workspace remove -e NAME --all` removes the
  declaration, complete lock records, and installed prefix after task, active
  environment, and confirmation checks. `workspace envs --orphans` and
  `workspace clean -e NAME` expose and remove valid undeclared prefixes.
  (#162, #164)
- Added `conda workspace import -e NAME environment.yml` to add one complete
  environment.yml to an existing workspace with environment-private
  dependencies, refresh the complete lockfile, and install its project-local
  prefix. (#163, #166)

### Changed

- A lockfile is now current only when its environment names exactly match the
  manifest. Extra lockfile environments make it stale and trigger regeneration
  before installation. (#162, #164)
- Installation instructions and missing-plugin messages now target conda's base
  environment with channel-qualified conda-forge specs, allowing conda to
  discover conda-workspaces and its optional plugins without changing the
  configured channel list. (#161)

## 0.8.0 — 2026-07-27

### Added

- Added `conda workspace update SPECS...` to update selected conda roots without
  widening existing constraints or replacing unrelated lockfile slices. Use
  `--no-install` for lock-only updates. Replace earlier `add PACKAGE` or
  `PACKAGE=*` update workarounds with `update PACKAGE`. (#128, #144)
- `conda workspace info --json` now provides one structured workspace snapshot,
  including `environment_details`, declaration provenance, and optional installed
  packages. Consumers can replace per-environment `envs`, `info`, and `list` calls
  with `workspace info --json --packages`, and should read
  `provenance.location` instead of parsing `provenance.table`.
  `workspace envs --json` also reports `no_default_feature`. (#127, #143, #151, #152)

### Changed

- Selective installs and feature-scoped dependency changes update only affected
  prefixes while retaining a complete canonical `conda.lock`. Filtered lock
  operations now require `--output`. Use
  `conda workspace lock -e NAME --output <fragment>` for a partial lockfile, or
  `--output conda.lock` only when intentionally replacing the canonical file.
  (#121, #122, #136, #137)
- `init` and generated `quickstart` workspaces now use configured Conda channels.
  Configure conda-forge explicitly, or pass
  `-c conda-forge --override-channels`, if you relied on the former implicit
  fallback. (#129, #135)
- The global `conda workspace --file` option selects that exact manifest. Omit it
  for upward discovery. Archive installation now requires one valid root
  manifest, so remove extra root manifests before creating an installable archive.
  (#120, #131)

### Fixed

- Task templates, dependency arguments, dry runs, and cache identity now use the
  environment selected for each executable task. Explicit unavailable environment
  selectors fail instead of running in the wrong shell. Move environment selectors
  from nested aliases onto the executable dependency tasks. (#150, #153, #155)
- `quickstart -e NAME SPECS...` creates private dependencies for the named
  environment. Use `init`, then `add` without `-e`, for shared dependencies.
  Positional bootstrap specs cannot be combined with `--locked` or `--frozen`.
  (#126, #142)
- `add`, `update`, and `remove` now mutate one explicit declaration selected by
  feature, environment, and platform. Legacy `[feature.default]` remains readable
  but must be migrated before mutation. Move only its dependency and setting
  tables according to the
  [dependency mutation rules](https://conda-incubator.github.io/conda-workspaces/reference/conda-toml-spec/#dependency-mutation-rules).
  Review feature channels and platforms manually. `conda.toml` ignores
  feature-scoped tasks, so move those tasks only if you intend to activate them.
  (#125, #140)
- `--environment` now targets `[environments.NAME.dependencies]` instead of a
  same-named feature. Review `[feature.NAME]` tables created by older `add -e`
  commands, move private dependencies to the environment table, and remove the
  feature and its environment feature-list entry only when they were accidental.
  (#123, #139)
- Dependency mutation and import or export preserve representable MatchSpec fields
  instead of reducing them to versions. Unsupported dependency sources now fail
  before output is written. If an earlier `add` lost constraints, rerun each full
  MatchSpec with the feature, environment, and platform selectors identified by
  `conda workspace info --json` in `provenance.location`. (#124, #138, #147)
- Lock-backed installs now remove stale unmanaged conda packages and record only
  manifest roots as direct requests. Workspaces affected by 0.7.x should run
  `conda workspace install --force-reinstall --no-lock` once. `--no-lock`
  regenerates the lockfile from the manifest, while `--force-reinstall` recreates
  the prefixes.
  (#117, #141, #155)
- Receipt-verified bundles now prime a complete offline Conda cache. Recreate or
  re-unarchive older bundles before offline installation. Remove a conflicting
  extracted cache entry first if an earlier offline attempt created one. (#149)
- Successful mutating commands emit exactly `{"success": true}` with `--json`.
  Scripts that parsed status prose should use the `success` field. Dry runs now
  leave manifests, locks, prefixes, archives, receipts, and package caches
  unchanged. (#118, #119, #133, #134)

### Security

- Manifests, lockfiles, imports, exports, and archives reject or redact embedded
  credentials. Remove and rotate credentials, token paths, queries, and fragments
  from existing files, then configure authentication through Conda outside the
  repository. Regenerate credential-bearing lockfiles before archiving. (#147)
- Workspace mutation, environment cleanup, activation, lockfile publication, and
  archive handling reject unsafe symbolic links, paths, names, and concurrent file
  replacement. Replace linked inputs or outputs with regular workspace-local paths.
  Rename entries that are not portable across Windows and POSIX systems. (#147)
- Archive inspection and extraction now bound member count, metadata, and expanded
  size, reject unsafe or unsupported members, and consume an immutable verified
  snapshot. Repack sparse or metadata-heavy archives as ordinary files. Extraction
  destinations must be absent, not merely empty. (#147)
- Repository-controlled manifests, lockfiles, and receipts now have byte, nesting,
  and collection limits. Split oversized inputs and reduce deeply nested or very
  large collections before retrying. (#147)
- External package references in `conda.lock` are rejected by
  `conda env create --file conda.lock` because that path cannot verify them.
  Declare them in `conda.toml`, regenerate the lock, and use
  `conda workspace install`. (#147)
- Publication and installation now fail closed across validated workspace
  generations. These checks do not sandbox downstream Conda processes from an
  active same-user attacker that can swap and restore filesystem paths during a
  call. (#147)

## 0.7.0 — 2026-06-14

### Added

- Added `conda_workspaces.archive.WorkspaceArchive`, a public Python
  API for creating, inspecting, verifying, extracting, and installing
  workspace archives without importing CLI handlers. (#107)
- Pixi-style rich entries in `workspace.platforms` are now supported,
  including per-platform virtual package requirements such as `libc`,
  `macos`, and `windows`, and those entries are preserved when
  importing Pixi and `pyproject.toml` manifests. (#87,
  #90)
- `conda workspace archive --receipt [PATH]` writes an external
  in-toto Statement JSON receipt for a workspace archive, binding the
  archive, workspace manifest, `conda.lock`, and per-environment
  package inventory from the lockfile. `conda workspace unarchive
  --receipt [PATH]` verifies that receipt during extraction. The
  receipt schema is published as
  `workspace-archive-receipt-1.schema.json`. (#83,
  #84)
- Added archive receipt documentation, including a dedicated reference
  page, archive tutorial coverage, configuration guidance, README
  coverage, and a receipt demo. (#92)

### Changed

- Documentation publishing now runs for changelog-only changes, keeping
  published release notes in sync with repository updates. (#82)
- CI coverage uploads now use `codecov/codecov-action` 7.0.0.
  (#85)

### Security

- Receipt-verified archive extraction now checks the archive digest
  before extraction, stages extraction into an empty temporary target,
  verifies the extracted manifest, lockfile, and package inventory, and
  only then moves the verified workspace into place. `--require-sha256`
  can require every receipt package record to carry a SHA-256 digest.
  (#84)
- Installing from `conda.lock` now binds package references to declared
  channel URLs and exact package metadata, passes digest-bearing
  explicit specs to conda, and marks off-channel or unhashed lockfile
  refs out of date. (#93)
- Workspace environment names are now rejected when they could resolve
  outside the project-local environment prefix. (#95)
- Archive output and receipt paths now share portable validation, and
  manifest-controlled workspace names can no longer make the default
  archive path escape the workspace root. (#96)
- `conda workspace import --from conda-project` now rejects external,
  parent-traversing, absolute, drive-prefixed, or symlink-escaping
  `env_spec` file references before reading them. (#97)
- `conda workspace unarchive` now rejects targets that already point to
  a file, symlink, or non-empty directory. (#98)
- Non-git workspace archives now exclude common credential material by
  default while keeping documented template files eligible unless users
  exclude them explicitly. (#99)
- Bundled package cache priming during unarchive now requires a
  verified archive receipt before trusting bundled package metadata.
  (#100)
- Merged multi-platform lockfiles now validate conda package references
  before writing, reject conflicting metadata for the same URL, and
  require complete metadata under declared channels. (#104)

### Fixed

- Pixi-compatible rich platform entries in `[workspace].platforms` now
  preserve named platforms such as `linux-64-cuda`, generate Pixi-style
  names for unnamed rich entries, and write lockfile package sections
  under the declared platform name while solving against the backing
  conda subdir. (#106)
- `conda workspace lock`, `sync`, and archive locking now resolve
  workspace environments per target platform, so
  `[target.<platform>.dependencies]` only applies to that platform's
  solve. (#86, #89)
- Multi-platform lockfile merges now preserve manifest-declared
  environment channels as canonical, allowing platform fragments to
  omit unused channels while preserving manifest order. (#88,
  #91)
- `conda workspace archive --receipt` now fails before writing an
  archive when archive filters would omit the workspace manifest or
  `conda.lock`, avoiding archive/receipt pairs that cannot verify.
  (#84)
- Archive receipts now deduplicate identical `noarch` package records
  that appear under multiple target platforms in `conda.lock`.
  (#92)
- List-form task commands now preserve argument boundaries instead of
  being converted into shell strings, templated task arguments are
  quoted for string commands, and cache/display keys are stable across
  string and list command forms. (#101)
- Imported anaconda-project task data fields are now quoted before
  generating task commands, while explicit platform command fields are
  preserved as authored. (#102)
- Task output caching now compares file digests when available before
  reusing outputs, falling back to mtime and size for older cache
  entries. (#103)

## 0.6.0 — 2026-06-05

### Added

- `conda workspace unarchive --install` can install a selected
  environment to an explicit final prefix with `-e/--environment` and
  `--prefix`. `--dest` stages files below a filesystem root while
  preserving the requested runtime prefix inside the installed
  environment, and warns if installed files still reference the
  staging prefix. (#77, #78)
- Added `[workspace.dependencies]` inheritance for conda, pixi, and
  pyproject manifests, matching the workspace dependency feature added
  in pixi 0.70.0. (#80, #79)

## 0.5.0 — 2026-06-02

### Added

- User-level task definitions: tasks defined in `~/.conda/tasks.toml`
  are now available across all projects without repeating them in every
  manifest. Project tasks override user tasks on name collision.
  `conda task list` annotates user-sourced tasks with `(user)` in text
  output and `"source": "user"` in JSON output. XDG paths are also
  supported (`$XDG_CONFIG_HOME/conda/tasks.toml`).
  (#53, #54)
- `conda workspace archive` packages a workspace into a portable
  archive. Git repositories include tracked files by default, while
  non-git projects include workspace files filtered by built-in
  exclusions, `[workspace.archive]` settings, and `--exclude`.
  `.tar.zst` is the default output format; `.tar.gz` and `.tar.bz2`
  are also supported. (#57, #63)
- `conda workspace archive --lock` refreshes `conda.lock` before
  writing the archive, and `--bundle` includes package archives from
  the local conda package cache for offline or air-gapped installs.
  Bundled package archives are checked against lockfile SHA-256 hashes
  when hashes are available. (#57, #63, #71)
- `conda workspace unarchive` restores an archived workspace, and
  `conda workspace unarchive --install` extracts the workspace and
  installs its environments from the bundled or local package cache in
  one step. (#57, #63)
- `conda workspace install` now checks whether `conda.lock` satisfies
  the manifest before deciding whether to solve. In local use it
  prefers the lockfile when it is still valid and solves when it is
  not. In CI (`CI=true`) the default behaves like a locked install and
  fails fast when the lockfile is missing or unsatisfiable.
  (#61, #67)
- `conda workspace install --no-lock` forces a solve even when the
  existing lockfile satisfies the manifest. (#61, #67)
- `conda workspace info` now reports lockfile status
  (`up-to-date`, `out-of-date`, or `missing`) in text output and as
  `lockfile_status` in JSON output. (#61, #67)
- `conda ws` is now a short alias for `conda workspace`, with the same
  subcommands, flags, arguments, and help text. (#68, #69)
- Added tutorials and reference material for workspace archives, PyPI
  dependencies, multi-platform locking, and the `conda.toml`
  specification. (#51, #56, #65, #66)

### Changed

- The minimum supported conda dependency is now `conda >=26.3`, and
  the minimum `conda-pypi` dependency is now `conda-pypi >=0.9.0`.
  conda-workspaces also uses the current conda environment specifier
  and exporter plugin metadata APIs. (#65)
- Projects that declare PyPI dependencies now receive a clearer
  runtime warning when `conda-rattler-solver` is not installed.
  `conda-rattler-solver` remains an explicit dependency in the pixi
  development environments. (#65)

### Fixed

- `.tar.zst` archive creation and extraction now work on every
  supported Python version. Python 3.10 through 3.13 use
  `backports.zstd`; Python 3.14+ uses the standard library zstd
  support. (#72)
- Workspace archive file collection uses POSIX archive paths on
  Windows, so archives are portable across platforms.
  (#57, #63)
- Lockfile loading now raises the project-specific platform mismatch
  error for missing-platform cases instead of a generic `ValueError`.
  (#65)

### Security

- Task templates now render with Jinja2's sandboxed environment, which
  blocks template attribute traversal attacks from malicious task
  definitions. Task argument names can no longer shadow the reserved
  `conda` and `pixi` template context keys. (#55)
- Archive extraction validates every tar member before extraction,
  rejecting absolute paths, `..` path traversal, symlink escapes, and
  special file types such as device nodes and FIFOs. On Python 3.12+
  extraction also uses the standard library `filter="data"` defense.
  (#57, #63)
- Bundled archive package cache priming verifies package SHA-256
  hashes against `conda.lock` before copying archives into the local
  conda package cache. (#57, #63, #71)

## 0.4.0 — 2026-04-29

### Added

- `conda workspace quickstart` bootstraps a workspace in one step,
  composing `init`, `add`, `install`, and `shell`. Run it in an empty
  directory to scaffold a manifest, add the specs passed on the
  command line (`conda workspace quickstart python=3.14 numpy`),
  install the environment, and drop into an activated shell.
  (#22, #39)
- `conda workspace quickstart --copy` (alias `--clone`) copies an
  existing workspace's manifest from a directory or file instead of
  running `init`. `--no-shell` skips the final shell step (implied by
  `--json`). (#22, #39)
- New manifest-format exporter plugins for `conda workspace export`:
  `conda-toml`, `pixi-toml`, and `pyproject-toml`. Registered via the
  same `conda_environment_exporters` hook as `environment-yaml` and
  `conda-workspaces-lock-v1`, so per-platform projection, `--file`
  inference, and `--output` streaming carry over. Together with
  `conda workspace import`, `conda workspace` now translates in both
  directions across every supported manifest dialect.
  (#14, #41, #37, #44)
- The `pyproject-toml` exporter splices its content under
  `[tool.conda]` and preserves peer tables (`[project]`,
  `[build-system]`, `[tool.ruff]`, `[tool.pixi]`, ...) when the
  target file already exists. (#41, #44)
- `conda workspace lock --output <path>` writes the lockfile to an
  arbitrary path (e.g. `conda.lock.linux-64`) so matrix CI runners
  can each emit a per-platform fragment. (#34, #38)
- `conda workspace lock --merge <glob>` (repeatable) stitches
  lockfile fragments back into a single `conda.lock` without
  re-solving. Validates schema version and per-environment channel
  agreement, rejects overlapping `(environment, platform)` pairs
  (raising `LockfileMergeError`), and produces output byte-identical
  to a single-run `lock` over the same inputs. Mutually exclusive
  with `--environment`, `--platform`, `--skip-unsolvable`, and
  `--output`. (#34, #38)
- `conda workspace lock` now writes a single `conda.lock` covering
  every platform declared by each environment, not just the host
  platform. Solves run with `context._subdir` overridden so conda's
  virtual package plugins (`__linux`, `__osx`, `__win`) and solver
  `subdirs` resolution target the correct subdir.
  `CONDA_OVERRIDE_*` and `[system-requirements]` continue to pin
  constraints like `__glibc`, `__cuda`, or `__osx`.
  (#4, #31)
- `conda workspace lock --platform <subdir>` (repeatable) restricts
  the lock run to a subset of declared platforms. Unknown platforms
  raise `PlatformError` before any solve runs. (#4, #31)
- `conda workspace lock --skip-unsolvable` keeps locking the
  remaining `(environment, platform)` pairs when one solve fails,
  printing a yellow `Skipping ...` line for each. Raises
  `AllTargetsUnsolvableError` if every pair fails, so CI never
  writes an empty lockfile. Non-solver errors still abort regardless.
  (#33, #31)
- `--json` is now accepted across every `conda workspace` and
  `conda task` subcommand. Side-effect-only commands (`init`,
  `activate`, `run`, `shell`) used to crash with
  `unrecognized arguments: --json` when CI wrappers passed the flag
  globally; they now accept it silently and rely on the exit code.
  See the `--json contract` section in `AGENTS.md`. (#46)
- `conda workspace info --json` exposes the reachable set of
  platforms as `known_platforms` (and a `Known Platforms` row in
  text output when features broaden the workspace-level set), via
  the new `conda_workspaces.resolver.known_platforms()` helper.
  (#4, #31)
- `SolveError` names the target platform when known, so
  per-platform failures stand out in CI logs. (#4, #31)
- Inside `conda workspace shell`, `add` / `remove` / `install`
  print a hint to re-spawn the shell when a newly installed package
  drops activation scripts into `$PREFIX/etc/conda/activate.d/`.
  (#21, #28)
- New `demos/multi-platform.{tape,gif,mp4}` recording for
  cross-platform locking and the `--platform` flag. The
  `demos/lockfile` recording was refreshed to show multi-platform
  default output. (#4, #31, #45)

### Changed

- `conda workspace add` and `conda workspace remove` now install into
  the affected environment(s) and refresh `conda.lock` by default,
  matching `pixi add` / `pixi remove`. Use `--no-install`,
  `--no-lockfile-update`, `--force-reinstall`, or `--dry-run` to opt
  out. (#21, #28)
- `conda workspace install` shares a single solve/install/lock
  pipeline with `add` and `remove`
  (`conda_workspaces/cli/workspace/sync.py`). (#28)
- `conda_workspaces.parsers` renamed to `conda_workspaces.manifests`
  (named after the subject, not the verb). Class names like
  `CondaTomlParser` are unchanged; public re-exports preserved.
  (#29)
- `conda_workspaces.env_spec` shrunk to the `conda.toml` env-spec
  plugin (`CondaWorkspaceSpec`). `CondaLockSpec` was replaced by
  `conda_workspaces.lockfile.CondaLockLoader`. (#4, #29)
- Plugin metadata moved to module-level `FORMAT` / `ALIASES` /
  `DEFAULT_FILENAMES` constants. The canonical lockfile `FORMAT` is
  now `conda-workspaces-lock-v1`; `conda-workspaces-lock` and
  `workspace-lock` remain as aliases. See
  `docs/reference/format-aliases.md`. (#29, #35)
- `generate_lockfile` now builds
  `conda.models.environment.Environment` objects and delegates YAML
  serialisation to the same `multiplatform_export` hook as
  `conda export --format=conda-workspaces-lock-v1`. `conda workspace
  lock` and `conda export` now produce byte-identical output.
  (#35)
- `conda_workspaces.lockfile` owns both the write path and the
  `CondaEnvironmentSpecifier` plugin (`CondaLockLoader`), and
  delegates YAML→`Environment` conversion to
  `conda_lockfiles.rattler_lock.v6`. `conda.lock` is documented as a
  derivative of rattler-lock v6 (`pixi.lock`): same schema family,
  distinct filename and on-disk version byte. (#4, #29)
- Bumped the optional `conda-spawn` dependency floor from `>=0.0.5` to
  `>=0.1.0` to pick up the new fish/csh/tcsh/xonsh shell support and
  the double-prompt / PowerShell `-NoExit` / `$CONDA_ROOT/condabin`
  fixes. The integration in `cli/workspace/shell.py` is unchanged
  (`conda_spawn.main.spawn` is still the entry point). (#49)
- `conda task run <task>` (and the `ct run` alias) now falls back to
  the workspace's `default` environment when the task doesn't declare
  a `default_environment`, instead of inheriting whichever conda env
  happened to be active at the call site. Pass `-e` explicitly to
  override. (#26, #27)

### Fixed

- `conda workspace quickstart` crashed every invocation with
  `AttributeError: 'Namespace' object has no attribute 'verbose'`
  after conda renamed the namespace dest to `verbosity`. (#46)
- `conda workspace quickstart --json` no longer leaks Rich status
  lines from the sub-handlers (`init`, `add`, `install`) into stdout;
  the JSON payload is the only thing emitted on stdout, matching the
  documented `--json contract`. (#46)

## 0.3.0 — 2026-03-31

### Added

- `conda workspace import` command to convert `environment.yml`,
  `anaconda-project.yml`, `conda-project.yml`, `pixi.toml`, and
  `pyproject.toml` manifests to `conda.toml` (#12, #13)
- Progress output during import (reading, format detection, write status)
  (#13)
- Syntax-highlighted TOML preview in `--dry-run` mode (#13)
- `conda task add` and `conda task remove` support for `pixi.toml` and
  `pyproject.toml` manifests (#8, #9, #10)
- Codecov integration and coverage badge (#15)
- CI, docs, PyPI, and conda-forge badges to README (#15)
- Documentation for `CONDA_PKGS_DIRS` hardlink optimization in CI/Docker
  (#5, #10)
- Diataxis-organized documentation sidebar (#11)

### Changed

- Import format detection uses human-readable labels instead of class names
  (#13)
- Importers use `packaging.Requirement` for robust pip dependency parsing
  (#13)
- Simplified importer registry to a single `find_importer` function
  (#13)
- Unified installation docs (conda install and pixi global install)
  (#15)

### Fixed

- `--dry-run` output no longer strips TOML section headers in non-terminal
  environments (#13)
- Trailing dot suppressed in import status when output is in the current
  directory (#13)

## 0.2.0 — 2026-03-30

### Added

- `conda task` subcommand with `run`, `list`, `add`, `remove`, and `export`
  (#1)
- `conda workspace run` command for one-shot execution in environments
  (#1)
- Task dependencies with topological ordering (`depends-on`) (#1)
- Jinja2 template support in task commands (`{{ conda.platform }}`,
  conditionals) (#1)
- Task output caching with input/output file declarations (#1)
- Per-platform task overrides via `[target.<platform>.tasks]` (#1)
- Task arguments with default values (#1)
- Rich terminal output for all CLI commands (tables, status, errors)
  (#1)
- Structured error rendering with actionable hints (#1)
- Integration tests for CLI workflows (#1)
- Demo recordings for terminal screencasts (#1)

### Changed

- Verb-based status messages (Installing, Installed, etc.) replace
  symbol-based markers (#1)
- All CLI output routed through Rich console for consistent formatting
  (#1)
- Documentation standardized to use `conda workspace` / `conda task`
  as primary CLI forms (`cw` / `ct` noted as aliases) (#1)
- Aligned parsers with pixi workspace semantics for broader manifest
  compatibility (#1)
- Exception hierarchy expanded with type annotations and actionable hints
  (#1)

### Fixed

- JSON output in `conda task list --json` no longer includes ANSI escapes
  (#1)
- Activation script handling on Windows uses correct path validation
  (#1)
- Solver output noise suppressed during lockfile generation (#1)
- Stdout flushed after conda solver and transaction API calls (#1)

## 0.1.1 — 2026-03-05

### Changed

- Transferred repository to conda-incubator organization
- Added PyPI release workflow with trusted publishing
- Moved changelog to repository root

## 0.1.0 — 2026-03-05

### Added

- Initial implementation of conda-workspaces plugin
- `conda workspace` subcommand with `init`, `install`, `list`, `info`,
  `add`, `remove`, `clean`, `run`, and `activate` subcommands
- `conda workspace` standalone CLI (also available as `cw`)
- Parser support for `pixi.toml`, `conda.toml`, and `pyproject.toml`
  manifests
- Multi-environment workspace model with composable features
- Solve-group support for version coordination across environments
- Per-platform dependency overrides via `[target.<platform>]`
- PyPI dependency parsing (requires conda-pypi for installation)
- Project-local environments under `.conda/envs/`
- Sphinx documentation with conda-sphinx-theme
- PyPI release workflow with trusted publishing
