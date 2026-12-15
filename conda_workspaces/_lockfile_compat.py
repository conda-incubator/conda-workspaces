"""Preserve workspace package metadata with released conda-lockfiles models."""

from __future__ import annotations

from conda_lockfiles.rattler_lock.v6 import RattlerLockV6, RattlerLockV6Package


class WorkspaceLockPackage(RattlerLockV6Package):
    # Remove the build-number extension once the minimum version includes
    # https://github.com/conda/conda-lockfiles/pull/175.
    build_number: int | None = None
    # Wheel filenames cannot recover the solved conda build or subdirectory.
    name: str | None = None
    version: str | None = None
    build: str | None = None
    subdir: str | None = None


class WorkspaceLock(RattlerLockV6):
    # Narrowing the field makes pydantic validate entries as WorkspaceLockPackage.
    packages: list[WorkspaceLockPackage]  # ty: ignore[incompatible-attribute-override]
