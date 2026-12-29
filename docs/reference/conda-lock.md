# `conda.lock` format

`conda.lock` records the packages of every environment and platform in a
workspace. This page describes version 1 of the format, as conda-workspaces
writes and reads it. To create or install from a lockfile, see
[Locking and reproducible installs](../features/locking.md).

| Field | Value |
|---|---|
| File name | `conda.lock` |
| Format | YAML |
| Version | `1` |
| Plugin name | `conda-workspaces-lock-v1` (see [format aliases](format-aliases.md)) |
| Based on | [rattler-lock][rattler-lock] v6, which `pixi.lock` used before v7 |

Moving to a lockfile format that all conda tools share is tracked in
[issue 260][issue].

[rattler-lock]: https://github.com/conda/rattler/tree/main/crates/rattler_lock
[issue]: https://github.com/conda-incubator/conda-workspaces/issues/260

## Example

This file locks one environment for one platform, with a conda package and a
wheel:

```yaml
version: 1
environments:
  default:
    channels:
      - url: https://conda.anaconda.org/conda-forge
      - url: https://conda.anaconda.org/conda-pypi
    packages:
      linux-64:
        - conda: https://files.pythonhosted.org/packages/76/c6/c88e154df9c4e1a2a66ccf0005a88dfb2650c1dffb6f5ce603dfbd452ce3/idna-3.10-py3-none-any.whl
        - conda: https://conda.anaconda.org/conda-forge/noarch/tzdata-2025b-h78e105d_0.conda
packages:
  - conda: https://files.pythonhosted.org/packages/76/c6/c88e154df9c4e1a2a66ccf0005a88dfb2650c1dffb6f5ce603dfbd452ce3/idna-3.10-py3-none-any.whl
    name: idna
    version: '3.10'
    build: py3_none_any_0
    build_number: 0
    subdir: noarch
    sha256: 946d195a0d259cbba61165e88e65941f16e9b36ea6ddb97f00452bae8b1287d3
    size: 70442
  - conda: https://conda.anaconda.org/conda-forge/noarch/tzdata-2025b-h78e105d_0.conda
    build_number: 0
    sha256: 5aaa366385d716557e365f0a4e9c3fca43ba196872abbbe3d56bb610d131e192
    md5: 4222072737ccff51314b5ece9c7d6f5a
    license: LicenseRef-Public-Domain
    size: 122968
```

## Top level

| Key | Type | Description |
|---|---|---|
| `version` | integer | Always `1`. |
| `environments` | mapping | Environment names and their contents. |
| `packages` | list | One record for each package URL used in the file. |

## Environments

| Key | Type | Description |
|---|---|---|
| `channels` | list of `url` mappings | The environment's channels, highest priority first. |
| `packages` | mapping | Platform names, each with a list of packages. |

Each entry in a platform's list has a single key, `conda`, with the URL of a
record in the top-level `packages` list.

A platform is a conda subdir such as `linux-64`, or the name of a
[platform defined in the manifest](conda-toml-spec.md), such as
`linux-64-cuda`. The file doesn't store the subdir or the virtual packages of a
named platform. The subdir comes from the package URLs, or from the manifest if
the platform has only `noarch` packages or none.

## Packages

| Key | Type | Description |
|---|---|---|
| `conda` | string | Package URL. Required. |
| `name`, `version`, `build` | string | Only written for wheels, and required for them. |
| `subdir` | string | Only written for wheels that work on every platform, as `noarch`. |
| `build_number` | integer | Required for wheels. |
| `sha256`, `md5` | string | Hashes of the package file. At least one is required, and `sha256` is used if both are present. |
| `depends`, `constrains` | list of strings | The package's dependencies and constraints. |
| `features` | string | Names separated by spaces. |
| `track_features` | list of strings | Features the package tracks. |
| `license`, `license_family` | string | License as stated in the package. |
| `size` | integer | Size of the package file in bytes. |
| `python_site_packages_path` | string | Relative path to `site-packages`, for Python packages that set one. |

Keys without a value are left out, and unknown keys are ignored.

The name, version, build and subdir of a conda package come from its URL. A
wheel's file name doesn't contain its conda build, so these values are stored in
the record. A wheel without `subdir` gets the subdir of the platform it is
installed on, because one wheel can work on several, such as macOS `universal2`
wheels.

## Validation

conda-workspaces refuses to install from a lockfile unless:

- `version` is the integer `1`.
- Every package URL has a record with a valid hash. Several records for the same
  URL must be identical.
- Every package URL is in one of the environment's channels, under the
  platform's subdir or `noarch`. With the `conda-pypi` channel, URLs under
  `https://files.pythonhosted.org/` are also allowed.
- Every entry in a platform's list is a `conda` entry. Exporting an environment
  that has pip packages adds `pip` entries, and the resulting file can't be
  installed.
- The file is at most 128 MiB, with at most 100,000 items in one list or mapping
  and 1,000,000 in total.

Credentials in URLs are removed when a lockfile is written or read.

`conda env create --file conda.lock` installs the environment named `default`
for the current platform.

## Differences from rattler-lock v6

- `version` is `1`. rattler-lock has its own version 1 with a different layout.
- Platforms can have custom names. rattler-lock v6 only allows conda subdirs.
- Wheels are binary packages, and their `subdir` can be missing. rattler reads a
  wheel in a v6 file as a source package and requires `subdir`.
- A hash is required. It is optional in rattler-lock v6.
- `pypi` entries aren't supported.

A `conda.lock` file without named platforms or wheels becomes a valid
rattler-lock v6 file when `version` is changed to `6`.
