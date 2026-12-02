from __future__ import annotations

import gzip
import hashlib
import io
import json
import logging
import os
import shutil
import ssl
import subprocess
import tarfile
from contextlib import contextmanager
from pathlib import Path, PureWindowsPath
from types import SimpleNamespace
from typing import TYPE_CHECKING

import conda.gateways.connection.session as conda_session_module
import pytest
import trustme
from conda import CondaError
from conda.base.context import context as conda_context
from conda.core.package_cache_data import PackageCacheData
from conda.gateways.connection.session import CondaSession
from pytest_httpserver import HTTPServer
from requests.auth import AuthBase
from urllib3.response import HTTPResponse as RawHTTPResponse
from werkzeug import Response

import conda_workspaces.archive as archive_module
import conda_workspaces.paths as paths_module
from conda_workspaces.archive import (
    ALLOWED_TAR_TYPES,
    WorkspaceArchive,
    add_files_to_tar,
    collect_archive_files,
    collect_bundle_packages,
    create_archive,
    extract_archive,
    file_contains_bytes,
    inspect_archive,
    open_tar,
    parse_relative_archive_path,
    read_tar_members,
    url_to_filename,
    validate_tar_member,
    validate_tar_members,
    verify_package_hashes,
)
from conda_workspaces.context import WorkspaceContext
from conda_workspaces.exceptions import (
    ArchiveError,
    ArchiveHashMismatchError,
    ArchivePathTraversalError,
    CondaWorkspacesError,
)
from conda_workspaces.manifests import detect_and_parse
from conda_workspaces.models import ArchiveConfig
from conda_workspaces.receipts import ArchiveReceipt

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from requests import PreparedRequest
    from requests import Response as HTTPResponse

    from tests.conftest import SnapshotTree


@pytest.fixture
def project_dir(tmp_path: Path) -> Path:
    """Create a minimal project directory with various files."""
    (tmp_path / "conda.toml").write_text("[workspace]\nname = 'test'\n")
    (tmp_path / "conda.lock").write_text("version: 1\n")
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "main.py").write_text("print('hello')\n")
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "big.bin").write_text("binary data\n")
    (tmp_path / ".env").write_text("SECRET=abc\n")
    return tmp_path


@pytest.mark.skipif(os.name != "nt", reason="Windows stat semantics")
@pytest.mark.parametrize("follow_symlinks", [True, False], ids=["stat", "lstat"])
def test_file_generation_matches_windows_file_descriptor(
    tmp_path: Path,
    follow_symlinks: bool,
) -> None:
    path = tmp_path / "input.txt"
    path.write_text("content", encoding="utf-8")
    path_stat = path.stat() if follow_symlinks else path.lstat()

    with path.open("rb") as stream:
        descriptor_stat = os.fstat(stream.fileno())

    assert archive_module.file_generation(path_stat) == archive_module.file_generation(
        descriptor_stat
    )
    assert archive_module.file_generation(path_stat)[-1] == getattr(
        path_stat,
        "st_birthtime_ns",
        path_stat.st_ctime_ns,
    )


@pytest.fixture
def git_project(project_dir: Path) -> Path:
    """Initialize a git repo and track some files."""
    subprocess.run(["git", "init"], cwd=project_dir, check=True, capture_output=True)
    subprocess.run(
        ["git", "config", "user.email", "test@test.com"],
        cwd=project_dir,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "config", "user.name", "Test"],
        cwd=project_dir,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "add", "conda.toml", "conda.lock", "src/main.py"],
        cwd=project_dir,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "commit", "-m", "init"],
        cwd=project_dir,
        check=True,
        capture_output=True,
    )
    return project_dir


@pytest.fixture
def lockfile_with_packages(project_dir: Path) -> Path:
    """Create a conda.lock with fake package entries and matching .conda files."""
    pkg_content = b"fake conda package data"
    sha256 = hashlib.sha256(pkg_content).hexdigest()

    lockfile_content = f"""\
version: 1
environments:
  default:
    channels:
      - url: https://conda.anaconda.org/conda-forge/
    packages:
      linux-64:
        - conda: https://conda.anaconda.org/conda-forge/linux-64/zlib-1.2.13-h4dc568a_6.conda
      osx-arm64:
        - conda: https://conda.anaconda.org/conda-forge/osx-arm64/zlib-1.2.13-h53f4e23_6.conda
packages:
  - conda: https://conda.anaconda.org/conda-forge/linux-64/zlib-1.2.13-h4dc568a_6.conda
    sha256: {sha256}
    md5: abc123
    name: zlib
    version: 1.2.13
    build: h4dc568a_6
    subdir: linux-64
    depends: []
  - conda: https://conda.anaconda.org/conda-forge/osx-arm64/zlib-1.2.13-h53f4e23_6.conda
    sha256: {sha256}
    md5: def456
    name: zlib
    version: 1.2.13
    build: h53f4e23_6
    subdir: osx-arm64
    depends: []
"""
    (project_dir / "conda.lock").write_text(lockfile_content, encoding="utf-8")

    cache_dir = project_dir / "pkg_cache"
    cache_dir.mkdir()
    (cache_dir / "zlib-1.2.13-h4dc568a_6.conda").write_bytes(pkg_content)
    (cache_dir / "zlib-1.2.13-h53f4e23_6.conda").write_bytes(pkg_content)

    return project_dir


@pytest.fixture
def bundled_archive(lockfile_with_packages: Path, tmp_path: Path) -> tuple[Path, Path]:
    """Create a bundled archive from lockfile_with_packages, return (archive, root)."""
    cache_dir = lockfile_with_packages / "pkg_cache"
    lockfile = lockfile_with_packages / "conda.lock"
    packages = collect_bundle_packages(lockfile, [cache_dir])
    output = tmp_path / "bundled.tar.gz"
    config = ArchiveConfig()
    create_archive(lockfile_with_packages, output, config, bundle_packages=packages)
    return output, lockfile_with_packages


@pytest.fixture
def workspace_archive_project(tmp_path: Path) -> Path:
    """Create a workspace that can be archived through the public API."""
    platform = conda_context.subdir
    root = tmp_path / "workspace"
    root.mkdir()
    (root / "conda.toml").write_text(
        f"""\
[workspace]
name = "archive-api-test"
channels = ["conda-forge"]
platforms = ["{platform}"]
""",
        encoding="utf-8",
    )
    (root / "conda.lock").write_text(
        f"""\
version: 1
environments:
  default:
    channels:
      - url: https://conda.anaconda.org/conda-forge/
    packages:
      {platform}: []
packages: []
""",
        encoding="utf-8",
    )
    (root / "src").mkdir()
    (root / "src" / "app.py").write_text("print('hello')\n", encoding="utf-8")
    return root


@pytest.fixture
def receipt_bundled_archive_factory(
    tmp_path: Path,
) -> Callable[[str, str, bytes, str | None], WorkspaceArchive]:
    """Build receipt-backed archives with one bundled package."""

    def build(
        label: str,
        package_name: str,
        package_content: bytes,
        manifest_dependency: str | None = None,
    ) -> WorkspaceArchive:
        root = tmp_path / label
        root.mkdir()
        dependency = (
            f'\n[dependencies]\n{manifest_dependency} = ">=1"\n'
            if manifest_dependency is not None
            else ""
        )
        (root / "conda.toml").write_text(
            f"""\
[workspace]
name = "{label}"
channels = ["conda-forge"]
platforms = ["{conda_context.subdir}"]
{dependency}""",
            encoding="utf-8",
        )
        package_url = (
            "https://conda.anaconda.org/conda-forge/"
            f"{conda_context.subdir}/{package_name}"
        )
        (root / "conda.lock").write_text(
            f"""\
version: 1
environments:
  default:
    channels:
      - url: https://conda.anaconda.org/conda-forge/
    packages:
      {conda_context.subdir}:
        - conda: {package_url}
packages:
  - conda: {package_url}
    sha256: {hashlib.sha256(package_content).hexdigest()}
    name: {label}
    version: "1.0"
    build: h0
    subdir: {conda_context.subdir}
    depends: []
""",
            encoding="utf-8",
        )
        package = tmp_path / f"{label}-cache" / package_name
        package.parent.mkdir()
        package.write_bytes(package_content)
        archive_path = tmp_path / f"{label}.tar.gz"
        archive_config = ArchiveConfig()
        create_archive(
            root,
            archive_path,
            archive_config,
            bundle_packages=[package],
        )
        receipt_path = ArchiveReceipt.default_path(archive_path)
        ArchiveReceipt.build(
            root=root,
            archive_path=archive_path,
            archive_config=archive_config,
            manifest_path=root / "conda.toml",
            lockfile_path=root / "conda.lock",
            environment_prefixes={"default": ".conda/envs/default"},
            options={"bundle": True, "lock": False},
        ).write(receipt_path)
        return WorkspaceArchive(archive_path, receipt=receipt_path)

    return build


@pytest.fixture
def installable_bundled_archive(
    receipt_bundled_archive_factory: Callable[
        [str, str, bytes, str | None], WorkspaceArchive
    ],
) -> WorkspaceArchive:
    """Build a receipt-backed bundle containing one valid conda package."""
    package = io.BytesIO()
    index = json.dumps(
        {
            "name": "offline-demo",
            "version": "1.0",
            "build": "h0",
            "build_number": 0,
            "subdir": conda_context.subdir,
            "depends": [],
        }
    ).encode()
    files = b"share/offline-demo.txt\n"
    payload = b"installed offline\n"
    with tarfile.open(fileobj=package, mode="w:bz2") as tar:
        for name, content in (
            ("info/index.json", index),
            ("info/files", files),
            ("share/offline-demo.txt", payload),
        ):
            member = tarfile.TarInfo(name)
            member.mode = 0o644
            member.size = len(content)
            tar.addfile(member, io.BytesIO(content))
    return receipt_bundled_archive_factory(
        "offline-demo",
        "offline-demo-1.0-h0.tar.bz2",
        package.getvalue(),
        "offline-demo",
    )


def test_collect_files_git_tracked(git_project: Path) -> None:
    config = ArchiveConfig()
    files = collect_archive_files(git_project, config)
    rel_paths = {f.relative_to(git_project).as_posix() for f in files}
    assert "conda.toml" in rel_paths
    assert "conda.lock" in rel_paths
    assert "src/main.py" in rel_paths
    assert ".env" not in rel_paths
    assert "data/big.bin" not in rel_paths


def test_collect_files_non_git(project_dir: Path) -> None:
    config = ArchiveConfig()
    files = collect_archive_files(project_dir, config)
    rel_paths = {f.relative_to(project_dir).as_posix() for f in files}
    assert "conda.toml" in rel_paths
    assert "src/main.py" in rel_paths
    assert "data/big.bin" in rel_paths
    assert ".env" not in rel_paths


@pytest.mark.parametrize(
    ("tracked", "removed"),
    [(False, False), (True, False), (True, True)],
    ids=["filesystem", "git", "git-missing-files"],
)
def test_collect_files_bounds_excluded_candidates(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    tracked: bool,
    removed: bool,
) -> None:
    for index in range(3):
        (tmp_path / f"excluded-{index}.txt").write_text("data")
    if tracked:
        subprocess.run(["git", "init"], cwd=tmp_path, check=True, capture_output=True)
        subprocess.run(
            ["git", "add", "."], cwd=tmp_path, check=True, capture_output=True
        )
    if removed:
        for index in range(3):
            (tmp_path / f"excluded-{index}.txt").unlink()
    monkeypatch.setattr(archive_module, "MAX_ARCHIVE_CANDIDATES", 2)

    with pytest.raises(ArchiveError, match="candidate"):
        collect_archive_files(tmp_path, ArchiveConfig(exclude=("*",)))


@pytest.mark.parametrize(
    "excluded_directory,envs_dir",
    [
        (".git", None),
        (".conda/envs", None),
        (".pixi", None),
        ("__pycache__", None),
        (".CoNdA/ENVS", None),
        (".PiXi", None),
        ("devenv/envs", "devenv/envs"),
        ("devenv/envs[local]", "devenv/envs[local]"),
        ("devenv/ENVS", "devenv/envs"),
    ],
    ids=[
        "git",
        "conda-envs",
        "pixi",
        "pycache",
        "conda-envs-case",
        "pixi-case",
        "custom-envs",
        "literal-brackets",
        "custom-envs-case",
    ],
)
def test_collect_files_prunes_excluded_directories(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    excluded_directory: str,
    envs_dir: str | None,
) -> None:
    manifest = tmp_path / "conda.toml"
    manifest.write_text("[workspace]\n", encoding="utf-8")
    excluded = tmp_path / excluded_directory
    excluded.mkdir(parents=True)
    for index in range(3):
        (excluded / f"package-{index}.txt").write_text("data", encoding="utf-8")
    scanned: list[Path] = []
    original_scandir = os.scandir

    def record_scandir(path: str | Path) -> os.ScandirIterator[str]:
        scanned.append(Path(path))
        return original_scandir(path)

    monkeypatch.setattr(archive_module.os, "scandir", record_scandir)
    monkeypatch.setattr(
        archive_module,
        "MAX_ARCHIVE_CANDIDATES",
        len(Path(excluded_directory).parts) + 1,
    )

    files = collect_archive_files(
        tmp_path,
        ArchiveConfig(include=("*",)),
        extra_files=(excluded / "package-0.txt",),
        envs_dir=tmp_path / envs_dir if envs_dir is not None else None,
    )

    assert files == [manifest]
    assert excluded not in scanned


def test_collect_files_does_not_follow_directory_symlinks(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "workspace"
    root.mkdir()
    manifest = root / "conda.toml"
    manifest.write_text("[workspace]\n", encoding="utf-8")
    external = tmp_path / "external"
    external.mkdir()
    for index in range(3):
        (external / f"package-{index}.txt").write_text("data", encoding="utf-8")
    try:
        (root / "linked-directory").symlink_to(external, target_is_directory=True)
    except OSError as exc:
        pytest.skip(f"symlink setup unavailable: {exc}")
    monkeypatch.setattr(archive_module, "MAX_ARCHIVE_CANDIDATES", 2)

    assert collect_archive_files(root, ArchiveConfig()) == [manifest]


def test_collect_files_bounds_eligible_directories(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for index in range(3):
        (tmp_path / f"directory-{index}").mkdir()
    monkeypatch.setattr(archive_module, "MAX_ARCHIVE_CANDIDATES", 2)

    with pytest.raises(ArchiveError, match="candidate"):
        collect_archive_files(tmp_path, ArchiveConfig())


@pytest.mark.parametrize(
    "exit_during_kill", [False, True], ids=["running", "exited-before-kill"]
)
def test_git_tracked_files_stops_subprocess_when_selection_aborts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    exit_during_kill: bool,
) -> None:
    tracked = tmp_path / "tracked.txt"
    tracked.write_text("data")

    class RecordingStdout:
        closed = False

        def read(self, _size: int) -> bytes:
            return b"tracked.txt\0"

        def close(self) -> None:
            self.closed = True

    class RecordingProcess:
        stdout = RecordingStdout()
        killed = False
        waited = False

        def poll(self) -> int | None:
            return -9 if self.killed else None

        def kill(self) -> None:
            self.killed = True
            if exit_during_kill:
                raise ProcessLookupError

        def wait(self) -> int:
            self.waited = True
            return -9 if self.killed else 0

    process = RecordingProcess()
    monkeypatch.setattr(archive_module.subprocess, "Popen", lambda *_a, **_k: process)

    files = archive_module.git_tracked_files(tmp_path)
    assert next(files) == tracked
    files.close()

    assert process.killed
    assert process.waited
    assert process.stdout.closed


def test_collect_files_bounds_pattern_comparisons(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    (tmp_path / "data.txt").write_text("data")
    monkeypatch.setattr(archive_module, "MAX_ARCHIVE_USER_PATTERN_MATCHES", 100)
    config = ArchiveConfig(include=tuple(f"absent-{index}" for index in range(101)))

    with pytest.raises(ArchiveError, match="pattern"):
        collect_archive_files(tmp_path, config)


def test_collect_files_bounds_builtin_pattern_comparisons(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    (tmp_path / "data.txt").write_text("data")
    monkeypatch.setattr(archive_module, "MAX_ARCHIVE_PATTERN_MATCHES", 1)

    with pytest.raises(ArchiveError, match="pattern comparison"):
        collect_archive_files(tmp_path, ArchiveConfig())


def test_collect_files_bounds_long_pattern_work(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    (tmp_path / "data.txt").write_text("data")
    monkeypatch.setattr(archive_module, "BUILTIN_SENSITIVE_EXCLUDE_EXCEPTIONS", ())
    monkeypatch.setattr(archive_module, "BUILTIN_SENSITIVE_EXCLUDE_PATTERNS", ())
    monkeypatch.setattr(archive_module, "MAX_ARCHIVE_PATTERN_CHARACTERS", 10)

    with pytest.raises(ArchiveError, match="pattern character work"):
        collect_archive_files(tmp_path, ArchiveConfig(include=("missing",)))


def test_collect_files_checks_candidate_path_length_before_matching(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    (tmp_path / "overlong-name.txt").write_text("data")
    monkeypatch.setattr(archive_module, "MAX_ARCHIVE_PATH_BYTES", 8)

    with pytest.raises(ArchiveError, match="candidate path"):
        collect_archive_files(tmp_path, ArchiveConfig())


def test_collect_files_bounds_pattern_count_before_scanning(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(archive_module, "MAX_ARCHIVE_SELECTION_PATTERNS", 2)

    with pytest.raises(ArchiveError, match="patterns"):
        collect_archive_files(
            tmp_path,
            ArchiveConfig(include=("first", "second", "third")),
        )


@pytest.mark.parametrize(
    "relative_path",
    [
        ".env",
        ".env.production",
        ".env.local",
        ".env.production.local",
        ".aws/credentials",
        ".azure/msal_token_cache.json",
        ".config/gcloud/application_default_credentials.json",
        ".condarc",
        ".docker/config.json",
        ".git-credentials",
        ".gnupg/private-keys-v1.d/key",
        ".kube/config",
        ".netrc",
        ".npmrc",
        ".pypirc",
        ".ssh/id_rsa",
        ".terraform/terraform.tfstate",
        "app.key",
        "credentials.p12",
        "credentials.pfx",
        "credentials.pem",
        "identity.jks",
        "identity.keystore",
        "kubeconfig",
        "secret.secret",
        "secrets",
        "secrets.yaml",
        "terraform.tfstate",
        "terraform.tfstate.backup",
        "nested/.env",
        "nested/.ssh/id_ed25519",
        "nested/secrets/token.txt",
        ".ENV",
        ".AWS/credentials",
        "Secrets/token.txt",
        ".conda/WORKSPACE.LOCK",
    ],
    ids=[
        "dotenv",
        "dotenv-environment",
        "dotenv-local",
        "dotenv-env-local",
        "aws-credentials",
        "azure-config",
        "gcloud-config",
        "condarc",
        "docker-config",
        "git-credentials",
        "gnupg",
        "kube-config",
        "netrc",
        "npmrc",
        "pypirc",
        "ssh-key",
        "terraform-dir",
        "key-file",
        "p12-file",
        "pfx-file",
        "pem-file",
        "jks-file",
        "keystore-file",
        "kubeconfig",
        "secret-extension",
        "secrets-file",
        "secrets-yaml",
        "terraform-state",
        "terraform-state-backup",
        "nested-dotenv",
        "nested-ssh-key",
        "nested-secrets-dir",
        "uppercase-dotenv",
        "uppercase-aws",
        "uppercase-secrets-dir",
        "uppercase-publication-lock",
    ],
)
def test_collect_files_excludes_default_sensitive_files(
    project_dir: Path,
    relative_path: str,
) -> None:
    path = project_dir / relative_path
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("SECRET=abc\n", encoding="utf-8")

    config = ArchiveConfig()
    files = collect_archive_files(project_dir, config)
    rel_paths = {f.relative_to(project_dir).as_posix() for f in files}

    assert relative_path not in rel_paths
    assert "conda.toml" in rel_paths


@pytest.mark.parametrize(
    "relative_path",
    [
        ".env.dist",
        ".env.example",
        ".env.sample",
        ".env.template",
        "docs/secrets-guide.md",
        "nested/.env.example",
        "nested/id_rsa.pub",
    ],
    ids=[
        "dotenv-dist",
        "dotenv-example",
        "dotenv-sample",
        "dotenv-template",
        "secrets-doc",
        "nested-dotenv-example",
        "nested-public-key",
    ],
)
def test_collect_files_keeps_safe_examples(
    project_dir: Path,
    relative_path: str,
) -> None:
    path = project_dir / relative_path
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("TOKEN=\n", encoding="utf-8")

    config = ArchiveConfig()
    files = collect_archive_files(project_dir, config)
    rel_paths = {f.relative_to(project_dir).as_posix() for f in files}

    assert relative_path in rel_paths


def test_collect_files_builtin_exclusions(project_dir: Path) -> None:
    (project_dir / ".git").mkdir()
    (project_dir / ".git" / "HEAD").write_text("ref: refs/heads/main\n")
    (project_dir / ".conda").mkdir()
    (project_dir / ".conda" / "envs").mkdir()
    (project_dir / ".conda" / "envs" / "default").mkdir()
    (project_dir / ".conda" / "envs" / "default" / "marker").write_text("")
    (project_dir / ".pixi").mkdir()
    (project_dir / ".pixi" / "envs").mkdir()

    config = ArchiveConfig()
    files = collect_archive_files(project_dir, config)
    rel_strs = {f.relative_to(project_dir).as_posix() for f in files}

    assert not any(p.startswith(".git/") or p == ".git" for p in rel_strs)
    assert not any(p.startswith(".conda/envs") for p in rel_strs)
    assert not any(p.startswith(".pixi/") for p in rel_strs)


def test_collect_files_include_filter(project_dir: Path) -> None:
    config = ArchiveConfig(include=("src/**",))
    files = collect_archive_files(project_dir, config)
    rel_paths = {f.relative_to(project_dir).as_posix() for f in files}
    assert "src/main.py" in rel_paths
    assert "conda.toml" not in rel_paths


def test_collect_files_include_and_exclude(project_dir: Path) -> None:
    """Include narrows, then exclude removes from that set."""
    config = ArchiveConfig(include=("src/**", "conda.toml"), exclude=("src/main.py",))
    files = collect_archive_files(project_dir, config)
    rel_paths = {f.relative_to(project_dir).as_posix() for f in files}
    assert "conda.toml" in rel_paths
    assert "src/main.py" not in rel_paths


def test_collect_files_custom_exclude(project_dir: Path) -> None:
    config = ArchiveConfig(exclude=("data/**",))
    files = collect_archive_files(project_dir, config)
    rel_paths = {f.relative_to(project_dir).as_posix() for f in files}
    assert "data/big.bin" not in rel_paths
    assert "conda.toml" in rel_paths


@pytest.mark.parametrize("suffix", [".tar.gz", ".tar.zst", ".tar.bz2"])
def test_create_archive(project_dir: Path, tmp_path: Path, suffix: str) -> None:
    (project_dir / ".npmrc").write_text("//registry.example/:_authToken=secret\n")
    (project_dir / ".ssh").mkdir()
    (project_dir / ".ssh" / "id_rsa").write_text("secret\n")

    output = tmp_path / "out" / f"project{suffix}"
    config = ArchiveConfig()
    create_archive(project_dir, output, config)

    assert output.is_file()
    with open_tar(output) as tf:
        names = tf.getnames()
    assert "conda.toml" in names
    assert "conda.lock" in names
    assert "src/main.py" in names
    assert ".env" not in names
    assert ".npmrc" not in names
    assert ".ssh/id_rsa" not in names


def test_create_archive_excludes_self(project_dir: Path) -> None:
    output = project_dir / "project.tar.gz"
    config = ArchiveConfig()
    create_archive(project_dir, output, config)

    with tarfile.open(output, "r:gz") as tf:
        names = tf.getnames()
    assert "project.tar.gz" not in names


def test_create_archive_output_dir_created(project_dir: Path, tmp_path: Path) -> None:
    output = tmp_path / "deep" / "nested" / "archive.tar.gz"
    config = ArchiveConfig()
    create_archive(project_dir, output, config)
    assert output.is_file()


def test_add_files_to_tar_writes_posix_member_names(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class RecordingTar:
        def __init__(self) -> None:
            self.arcnames: list[str] = []

    tf = RecordingTar()

    def record_arcname(
        _tf: object,
        _path: object,
        arcname: str,
        **_kwargs: object,
    ) -> None:
        tf.arcnames.append(arcname)

    @contextmanager
    def accept_synthetic_root(_path: object):
        yield None

    monkeypatch.setattr(archive_module, "anchored_directory", accept_synthetic_root)
    monkeypatch.setattr(archive_module, "add_archive_file_to_tar", record_arcname)

    add_files_to_tar(
        tf,
        PureWindowsPath("C:/workspace"),
        [PureWindowsPath("C:/workspace/src/main.py")],
    )

    assert tf.arcnames == ["src/main.py"]


@pytest.mark.parametrize(
    ("limit_name", "limit_value", "message"),
    [
        ("MAX_ARCHIVE_EXPANDED_BYTES", 4, "maximum size"),
        ("MAX_ARCHIVE_MEMBERS", 1, "more than"),
        ("MAX_ARCHIVE_COMPONENTS", 1, "maximum cumulative component"),
    ],
    ids=["bytes", "members", "path-components"],
)
def test_add_files_to_tar_checks_aggregate_limits_before_next_payload(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    limit_name: str,
    limit_value: int,
    message: str,
) -> None:
    first = tmp_path / "first.txt"
    second = tmp_path / "second.txt"
    first.write_bytes(b"data")
    second.write_bytes(b"more")
    original_open = os.open
    opened_payloads: list[str] = []

    with archive_module.anchored_directory(tmp_path) as root_descriptor:
        if root_descriptor is None:
            pytest.skip("directory descriptors are not available")

        def record_payload_open(
            path: str | os.PathLike[str],
            flags: int,
            mode: int = 0o777,
            *,
            dir_fd: int | None = None,
        ) -> int:
            if path in {first.name, second.name}:
                opened_payloads.append(os.fspath(path))
            return original_open(path, flags, mode, dir_fd=dir_fd)

        monkeypatch.setattr(archive_module.os, "open", record_payload_open)
        monkeypatch.setattr(archive_module, limit_name, limit_value)
        with tarfile.open(fileobj=io.BytesIO(), mode="w:") as tf:
            write_limits = archive_module._ArchiveWriteLimits()
            add_files_to_tar(
                tf,
                tmp_path,
                [first],
                root_descriptor=root_descriptor,
                write_limits=write_limits,
            )
            with pytest.raises(ArchiveError, match=message):
                archive_module.add_packages_to_tar(
                    tf,
                    [second],
                    write_limits=write_limits,
                )
            assert tf.getnames() == [first.name]

    assert opened_payloads == [first.name]


def test_extract_archive_basic(project_dir: Path, tmp_path: Path) -> None:
    archive_path = tmp_path / "test.tar.gz"
    config = ArchiveConfig()
    create_archive(project_dir, archive_path, config)

    target = tmp_path / "extracted"
    result = extract_archive(archive_path, target)

    assert result == target
    assert (target / "conda.toml").is_file()
    assert (target / "conda.lock").is_file()
    assert (target / "src" / "main.py").is_file()


@pytest.mark.parametrize(
    ("allow_large_archive", "succeeds"),
    [(False, False), (True, True)],
    ids=["default-limit", "trusted-opt-in"],
)
def test_extract_archive_requires_opt_in_above_default_expanded_limit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    allow_large_archive: bool,
    succeeds: bool,
) -> None:
    archive_path = tmp_path / "test.tar.gz"
    payload = b"x" * 100_000
    with tarfile.open(archive_path, "w:gz") as tf:
        member = tarfile.TarInfo("data")
        member.size = len(payload)
        tf.addfile(member, io.BytesIO(payload))
    raw_size = archive_path.stat().st_size
    assert raw_size < len(payload)
    monkeypatch.setattr(archive_module, "DEFAULT_ARCHIVE_EXTRACT_BYTES", raw_size)
    target = tmp_path / "extracted"

    if succeeds:
        extract_archive(archive_path, target, allow_large_archive=allow_large_archive)
        assert (target / "data").read_bytes() == payload
    else:
        with pytest.raises(ArchiveError, match="default extraction limit"):
            extract_archive(
                archive_path, target, allow_large_archive=allow_large_archive
            )
        assert not target.exists()


@pytest.mark.parametrize(
    ("allow_large_archive", "succeeds"),
    [(False, False), (True, True)],
    ids=["default-raw-limit", "trusted-opt-in"],
)
def test_extract_archive_requires_opt_in_above_default_raw_limit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    allow_large_archive: bool,
    succeeds: bool,
) -> None:
    archive_path = tmp_path / "test.tar.gz"
    with tarfile.open(archive_path, "w:gz") as tf:
        member = tarfile.TarInfo("data")
        member.size = 1
        tf.addfile(member, io.BytesIO(b"x"))
    monkeypatch.setattr(
        archive_module, "DEFAULT_ARCHIVE_EXTRACT_BYTES", archive_path.stat().st_size - 1
    )
    target = tmp_path / "extracted"

    if succeeds:
        extract_archive(archive_path, target, allow_large_archive=allow_large_archive)
        assert (target / "data").read_bytes() == b"x"
    else:
        with pytest.raises(ArchiveError, match="maximum size"):
            extract_archive(
                archive_path, target, allow_large_archive=allow_large_archive
            )
        assert not target.exists()


@pytest.mark.parametrize("allow_large_archive", [False, True])
def test_extract_archive_checks_free_space_before_writing_members(
    project_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    allow_large_archive: bool,
) -> None:
    archive_path = tmp_path / "test.tar.gz"
    create_archive(project_dir, archive_path, ArchiveConfig())
    monkeypatch.setattr(
        archive_module.shutil,
        "disk_usage",
        lambda _path: SimpleNamespace(free=1),
    )
    target = tmp_path / "extracted"

    with pytest.raises(ArchiveError, match="more free space"):
        extract_archive(archive_path, target, allow_large_archive=allow_large_archive)

    assert not target.exists()


@pytest.mark.parametrize("allow_large_archive", [False, True])
@pytest.mark.parametrize(
    "names",
    [
        pytest.param(("first/child", "second/child"), id="distinct"),
        pytest.param(("First/child", "first/other"), id="case-variants"),
        pytest.param(
            (
                "caf\N{LATIN SMALL LETTER E WITH ACUTE}/child",
                "cafe\N{COMBINING ACUTE ACCENT}/other",
            ),
            id="unicode-variants",
        ),
    ],
)
def test_extract_archive_bounds_implicit_directories_before_writing_members(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    allow_large_archive: bool,
    names: tuple[str, str],
) -> None:
    archive_path = tmp_path / "test.tar.gz"
    with tarfile.open(archive_path, "w:gz") as tf:
        for name in names:
            tf.addfile(tarfile.TarInfo(name))
    monkeypatch.setattr(
        archive_module, "MAX_ARCHIVE_FILESYSTEM_ENTRIES", 3, raising=False
    )
    target = tmp_path / "extracted"

    with pytest.raises(ArchiveError, match="filesystem entries"):
        extract_archive(
            archive_path,
            target,
            allow_large_archive=allow_large_archive,
        )

    assert not target.exists()


@pytest.mark.parametrize("explicit_directory", [False, True])
def test_extract_archive_accepts_exact_filesystem_entry_limit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    explicit_directory: bool,
) -> None:
    archive_path = tmp_path / "test.tar.gz"
    with tarfile.open(archive_path, "w:gz") as tf:
        if explicit_directory:
            directory = tarfile.TarInfo("shared")
            directory.type = tarfile.DIRTYPE
            tf.addfile(directory)
        for name in ("shared/first", "shared/second"):
            tf.addfile(tarfile.TarInfo(name))
    monkeypatch.setattr(archive_module, "MAX_ARCHIVE_FILESYSTEM_ENTRIES", 3)
    target = tmp_path / "extracted"

    extract_archive(archive_path, target)

    assert (target / "shared" / "first").is_file()
    assert (target / "shared" / "second").is_file()


@pytest.mark.parametrize("allow_large_archive", [False, True])
@pytest.mark.parametrize(
    ("resource", "message"),
    [
        pytest.param("metadata-bytes", "more free space", id="metadata-bytes"),
        pytest.param("inodes", "free filesystem entries", id="inodes"),
    ],
)
def test_extract_archive_preflights_filesystem_metadata(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    allow_large_archive: bool,
    resource: str,
    message: str,
) -> None:
    archive_path = tmp_path / "test.tar.gz"
    with tarfile.open(archive_path, "w:gz") as tf:
        for name in ("first/child", "second/child"):
            tf.addfile(tarfile.TarInfo(name))
    if resource == "metadata-bytes":
        monkeypatch.setattr(
            archive_module, "ARCHIVE_STAGING_ENTRY_BYTES", 10, raising=False
        )
        free_bytes = archive_module.ARCHIVE_STAGING_RESERVE_BYTES + 39
        monkeypatch.setattr(
            archive_module.shutil,
            "disk_usage",
            lambda _path: SimpleNamespace(free=free_bytes),
        )
    else:
        monkeypatch.setattr(
            archive_module.shutil,
            "disk_usage",
            lambda _path: SimpleNamespace(free=10**12),
        )
        monkeypatch.setattr(
            archive_module.os,
            "statvfs",
            lambda _path: SimpleNamespace(f_files=10, f_favail=3),
            raising=False,
        )
    target = tmp_path / "extracted"

    with pytest.raises(ArchiveError, match=message):
        extract_archive(
            archive_path,
            target,
            allow_large_archive=allow_large_archive,
        )

    assert not target.exists()


def test_archive_staging_space_bounds_filesystem_entry_count(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(archive_module, "MAX_ARCHIVE_FILESYSTEM_ENTRIES", 3)

    with pytest.raises(ArchiveError, match="filesystem entries"):
        archive_module.require_archive_staging_space(
            tmp_path,
            0,
            filesystem_entries=4,
        )


def test_read_tar_members_stops_before_next_payload_at_extract_limit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    archive_path = tmp_path / "test.tar.gz"
    with tarfile.open(archive_path, "w:gz") as tf:
        for name in ("first", "second"):
            payload = b"12345"
            member = tarfile.TarInfo(name)
            member.size = len(payload)
            tf.addfile(member, io.BytesIO(payload))

    with tarfile.open(archive_path, "r:gz") as tf:
        original_next = tf.next
        calls = 0

        def record_next() -> tarfile.TarInfo | None:
            nonlocal calls
            calls += 1
            return original_next()

        monkeypatch.setattr(tf, "next", record_next)
        with pytest.raises(ArchiveError, match="default extraction limit"):
            read_tar_members(tf, max_expanded_bytes=4)

    assert calls == 1


def test_extract_archive_rejects_concurrent_target_creation(
    project_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    archive_path = tmp_path / "test.tar.gz"
    create_archive(project_dir, archive_path, ArchiveConfig())
    target = tmp_path / "extracted"
    original_rename = archive_module.rename_noreplace
    raced = False

    def create_target(*args, **kwargs) -> None:
        nonlocal raced
        if not raced:
            target.mkdir()
            raced = True
        original_rename(*args, **kwargs)

    monkeypatch.setattr(archive_module, "rename_noreplace", create_target)

    with pytest.raises(ArchiveError, match="target changed"):
        extract_archive(archive_path, target)

    assert raced is True
    assert not any(target.iterdir())


def test_extract_archive_anchors_target_parent_during_publication(
    project_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    if not paths_module.supports_anchored_directory_operations():
        pytest.skip("descriptor-relative directory operations are unavailable")
    archive_path = tmp_path / "test.tar.gz"
    create_archive(project_dir, archive_path, ArchiveConfig())
    parent = tmp_path / "target-parent"
    target = parent / "extracted"
    displaced = tmp_path / "displaced-target-parent"
    external = tmp_path / "external-target-parent"
    external.mkdir()
    original_rename = archive_module.rename_noreplace
    raced = False

    def replace_parent(*args, **kwargs) -> None:
        nonlocal raced
        if Path(args[1]).name == target.name and not raced:
            parent.rename(displaced)
            parent.symlink_to(external, target_is_directory=True)
            raced = True
        original_rename(*args, **kwargs)

    monkeypatch.setattr(archive_module, "rename_noreplace", replace_parent)

    with pytest.raises(ArchiveError, match="target changed"):
        extract_archive(archive_path, target)

    assert raced is True
    assert (displaced / target.name).is_dir()
    assert not (external / target.name).exists()


def test_extract_archive_does_not_publish_partial_staging(
    project_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    archive_path = tmp_path / "test.tar.gz"
    create_archive(project_dir, archive_path, ArchiveConfig())
    target = tmp_path / "extracted"

    original_extract = archive_module.extract_tar_members
    extracted = False

    def fail_extract(tf, members, target) -> None:
        nonlocal extracted
        original_extract(tf, members[:1], target)
        extracted = True
        raise RuntimeError("extraction failed")

    monkeypatch.setattr(archive_module, "extract_tar_members", fail_extract)

    with pytest.raises(RuntimeError, match="extraction failed"):
        extract_archive(archive_path, target)

    assert extracted is True
    assert not target.exists()


def test_extract_archive_validates_source_before_publication(
    project_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    archive_path = tmp_path / "test.tar.gz"
    create_archive(project_dir, archive_path, ArchiveConfig())
    target = tmp_path / "extracted"
    original_extract = archive_module.extract_tar_members
    replaced = False

    def replace_source_after_extract(*args, **kwargs) -> None:
        nonlocal replaced
        original_extract(*args, **kwargs)
        replacement = tmp_path / "replacement.tar.gz"
        replacement.write_bytes(archive_path.read_bytes())
        os.replace(replacement, archive_path)
        replaced = True

    monkeypatch.setattr(
        archive_module,
        "extract_tar_members",
        replace_source_after_extract,
    )

    with pytest.raises(
        ArchiveError,
        match="changed while reading|cannot be opened safely",
    ):
        extract_archive(archive_path, target)

    if os.name != "nt":
        assert replaced is True
    assert not target.exists()


def test_extract_archive_rejects_staging_swap_during_member_writes(
    project_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    if not paths_module.supports_anchored_directory_operations():
        pytest.skip("descriptor-relative directory operations are unavailable")
    archive_path = tmp_path / "test.tar.gz"
    create_archive(project_dir, archive_path, ArchiveConfig())
    target = tmp_path / "extracted"
    displaced = tmp_path / "displaced-staging"
    outside = tmp_path / "outside-staging"
    outside.mkdir()
    original_extract = archive_module.extract_tar_member
    raced = False

    def replace_staging(*args, **kwargs) -> None:
        nonlocal raced
        if not raced:
            root_descriptor = kwargs["root_descriptor"]
            root_identity = os.fstat(root_descriptor)
            candidates = target.parent.glob(f".{target.name}.extract-*/workspace")
            staged = next(
                candidate
                for candidate in candidates
                if (candidate.lstat().st_dev, candidate.lstat().st_ino)
                == (root_identity.st_dev, root_identity.st_ino)
            )
            staged.rename(displaced)
            staged.symlink_to(outside, target_is_directory=True)
            raced = True
        original_extract(*args, **kwargs)

    monkeypatch.setattr(archive_module, "extract_tar_member", replace_staging)

    with pytest.raises(ArchiveError, match="staging changed"):
        extract_archive(archive_path, target)

    assert raced is True
    assert not any(outside.iterdir())
    assert any(displaced.rglob("*"))
    assert not target.exists()


def test_extract_archive_rejects_existing_empty_target(
    project_dir: Path,
    tmp_path: Path,
) -> None:
    archive_path = tmp_path / "test.tar.gz"
    config = ArchiveConfig()
    create_archive(project_dir, archive_path, config)
    target = tmp_path / "extracted"
    target.mkdir()

    with pytest.raises(ArchiveError, match="existing target"):
        extract_archive(archive_path, target)

    assert not any(target.iterdir())


@pytest.mark.parametrize(
    "target_setup",
    ["empty", "non-empty", "file-target", "symlink-target"],
    ids=["empty", "non-empty", "file-target", "symlink-target"],
)
def test_extract_archive_rejects_existing_target(
    project_dir: Path,
    tmp_path: Path,
    existing_extract_target: Callable[[str], Path],
    target_setup: str,
) -> None:
    archive_path = tmp_path / "test.tar.gz"
    config = ArchiveConfig()
    create_archive(project_dir, archive_path, config)
    target = existing_extract_target(target_setup)

    with pytest.raises(ArchiveError, match="Cannot extract archive"):
        extract_archive(archive_path, target)

    if target_setup == "non-empty":
        assert (target / "conda.toml").read_text(encoding="utf-8") == "trusted = true\n"
    elif target_setup == "file-target":
        assert target.read_text(encoding="utf-8") == "trusted file\n"


@pytest.mark.parametrize(
    ("name", "link_type", "linkname"),
    [
        pytest.param("../../../etc/passwd", None, None, id="dotdot-traversal"),
        pytest.param("/tmp/evil_file", None, None, id="absolute-path"),
        pytest.param("C:/tmp/evil_file", None, None, id="windows-drive"),
        pytest.param("dir\\evil_file", None, None, id="windows-backslash"),
        pytest.param("escape", tarfile.SYMTYPE, "../../../etc", id="symlink-escape"),
    ],
)
def test_extract_archive_path_traversal_blocked(
    tmp_path: Path,
    name: str,
    link_type: int | None,
    linkname: str | None,
) -> None:
    evil_archive = tmp_path / "evil.tar.gz"
    with tarfile.open(evil_archive, "w:gz") as tf:
        info = tarfile.TarInfo(name=name)
        if link_type is not None:
            info.type = link_type
            info.linkname = linkname
        else:
            info.size = 4
        tf.addfile(info, io.BytesIO(b"evil") if info.size else None)

    target = tmp_path / "safe"
    with pytest.raises(ArchivePathTraversalError):
        extract_archive(evil_archive, target)


def test_extract_archive_requires_stdlib_data_filter(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    archive = tmp_path / "unsafe-mode.tar.gz"
    with tarfile.open(archive, "w:gz") as tf:
        member = tarfile.TarInfo("script")
        member.mode = 0o6777
        member.size = 4
        tf.addfile(member, io.BytesIO(b"data"))
    monkeypatch.delattr(tarfile, "data_filter")

    with pytest.raises(ArchiveError, match="requires Python's tar data filter"):
        extract_archive(archive, tmp_path / "target")


@pytest.mark.parametrize(
    ("names", "message"),
    [
        (["path", "path"], "duplicate member"),
        (["Path", "path"], "duplicate member"),
        (
            [
                "caf\N{LATIN SMALL LETTER E WITH ACUTE}",
                "caf\N{LATIN SMALL LETTER E}\N{COMBINING ACUTE ACCENT}",
            ],
            "duplicate member",
        ),
        (["path", "path/child"], "nested under"),
        (["Path", "path/child"], "nested under"),
        (["path/child", "path"], "conflicts with nested member"),
    ],
    ids=[
        "duplicate",
        "case-insensitive-duplicate",
        "unicode-normalized-duplicate",
        "parent-first",
        "case-insensitive-parent-first",
        "child-first",
    ],
)
def test_validate_tar_members_rejects_conflicting_topology(
    names: list[str],
    message: str,
) -> None:
    members = [tarfile.TarInfo(name) for name in names]

    with pytest.raises(ArchiveError, match=message):
        validate_tar_members(members)


def test_validate_tar_members_detects_case_insensitive_link_cycle() -> None:
    first = tarfile.TarInfo("First")
    first.type = tarfile.SYMTYPE
    first.linkname = "second"
    second = tarfile.TarInfo("Second")
    second.type = tarfile.SYMTYPE
    second.linkname = "first"

    with pytest.raises(ArchiveError, match="reference cycle"):
        validate_tar_members([first, second])


@pytest.mark.parametrize(
    ("boundary", "match"),
    [
        pytest.param("path-depth", "maximum path depth", id="path-depth"),
        pytest.param("path-bytes", "maximum length", id="path-bytes"),
        pytest.param("link-depth", "link target", id="link-depth"),
        pytest.param("link-bytes", "link target", id="link-bytes"),
        pytest.param("expanded-bytes", "maximum size", id="expanded-bytes"),
    ],
)
def test_validate_tar_members_enforces_resource_boundaries(
    monkeypatch: pytest.MonkeyPatch,
    boundary: str,
    match: str,
) -> None:
    member_name = {
        "path-depth": "a/b/c",
        "path-bytes": "large",
    }.get(boundary, "file")
    member = tarfile.TarInfo(member_name)
    if boundary == "path-depth":
        monkeypatch.setattr(archive_module, "MAX_ARCHIVE_PATH_DEPTH", 2)
    elif boundary == "path-bytes":
        monkeypatch.setattr(archive_module, "MAX_ARCHIVE_PATH_BYTES", 4)
    elif boundary == "link-depth":
        monkeypatch.setattr(archive_module, "MAX_ARCHIVE_PATH_DEPTH", 2)
        member.type = tarfile.SYMTYPE
        member.linkname = "a/b/c"
    elif boundary == "link-bytes":
        monkeypatch.setattr(archive_module, "MAX_ARCHIVE_PATH_BYTES", 4)
        member.type = tarfile.SYMTYPE
        member.linkname = "large"
    else:
        monkeypatch.setattr(archive_module, "MAX_ARCHIVE_EXPANDED_BYTES", 3)
        member.size = 4

    with pytest.raises(ArchiveError, match=match):
        validate_tar_members([member])


def test_validate_tar_members_counts_link_fallback_size(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    payload = tarfile.TarInfo("payload")
    payload.size = 4
    link = tarfile.TarInfo("link")
    link.type = tarfile.SYMTYPE
    link.linkname = "payload"
    monkeypatch.setattr(archive_module, "MAX_ARCHIVE_EXPANDED_BYTES", 7)

    with pytest.raises(ArchiveError, match="link fallbacks"):
        validate_tar_members([payload, link])

    monkeypatch.setattr(archive_module, "MAX_ARCHIVE_EXPANDED_BYTES", 8)
    assert validate_tar_members([payload, link]) == 8


def test_validate_tar_members_rejects_hardlinks() -> None:
    payload = tarfile.TarInfo("payload")
    payload.size = 4
    link = tarfile.TarInfo("link")
    link.type = tarfile.LNKTYPE
    link.linkname = "payload"

    with pytest.raises(ArchivePathTraversalError):
        validate_tar_members([payload, link])


def test_validate_tar_members_bounds_cumulative_path_components(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(archive_module, "MAX_ARCHIVE_COMPONENTS", 3)

    with pytest.raises(ArchiveError, match="cumulative component"):
        validate_tar_members(
            [
                tarfile.TarInfo("first/entry"),
                tarfile.TarInfo("second/entry"),
            ]
        )


def test_read_tar_members_stops_at_member_limit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    archive = tmp_path / "too-many.tar.gz"
    with tarfile.open(archive, "w:gz") as tf:
        tf.addfile(tarfile.TarInfo("first"))
        tf.addfile(tarfile.TarInfo("second"))
    monkeypatch.setattr(archive_module, "MAX_ARCHIVE_MEMBERS", 1)

    with open_tar(archive) as tf, pytest.raises(ArchiveError, match="members"):
        read_tar_members(tf)


def test_read_tar_members_checks_size_before_advancing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    archive = tmp_path / "too-large.tar.gz"
    with tarfile.open(archive, "w:gz") as tf:
        tf.addfile(tarfile.TarInfo("first"))
        second = tarfile.TarInfo("second")
        second.size = 4
        tf.addfile(second, io.BytesIO(b"data"))
        tf.addfile(tarfile.TarInfo("third"))
    monkeypatch.setattr(archive_module, "MAX_ARCHIVE_EXPANDED_BYTES", 3)

    with open_tar(archive) as tf:
        original_next = tf.next
        calls = 0

        def recording_next() -> tarfile.TarInfo | None:
            nonlocal calls
            calls += 1
            return original_next()

        monkeypatch.setattr(tf, "next", recording_next)
        with pytest.raises(ArchiveError, match="maximum size"):
            read_tar_members(tf)

    assert calls == 2


@pytest.mark.parametrize(
    "pax_size", ["0", "1", "invalid"], ids=["zero", "one", "invalid"]
)
@pytest.mark.parametrize(
    "member_sizes", [(2048,), (1024, 1024)], ids=["single", "cumulative"]
)
@pytest.mark.parametrize("long_name", [False, True], ids=["plain", "gnu-longname"])
def test_open_tar_bounds_raw_sizes_before_global_pax_overrides(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    pax_size: str,
    member_sizes: tuple[int, ...],
    long_name: bool,
) -> None:
    archive = tmp_path / "global-pax-size.tar.gz"
    contents = bytearray(tarfile.TarInfo.create_pax_global_header({"size": pax_size}))
    for index, size in enumerate(member_sizes):
        member = tarfile.TarInfo(f"file-{index}" + ("x" * 150 if long_name else ""))
        member.size = size
        contents.extend(member.tobuf(format=tarfile.GNU_FORMAT))
        contents.extend(b"x" * size)
    contents.extend(b"\0" * (tarfile.BLOCKSIZE * 2))
    archive.write_bytes(gzip.compress(contents))
    monkeypatch.setattr(archive_module, "MAX_ARCHIVE_EXPANDED_BYTES", 1024)

    with pytest.raises(ArchiveError, match="maximum size"):
        with open_tar(archive) as tf:
            read_tar_members(tf)


@pytest.mark.parametrize("raw_first", [False, True], ids=["pax-first", "raw-first"])
def test_read_tar_members_counts_mixed_raw_and_pax_sizes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    raw_first: bool,
) -> None:
    archive = tmp_path / "mixed-pax-size.tar.gz"
    contents = bytearray(tarfile.TarInfo.create_pax_global_header({"size": "0"}))
    for index, raw_size in enumerate((1024, 0) if raw_first else (0, 1024)):
        member = tarfile.TarInfo(f"file-{index}")
        member.size = raw_size
        if not raw_size:
            member.pax_headers = {"size": "1024"}
        contents.extend(member.tobuf(format=tarfile.PAX_FORMAT))
        contents.extend(b"x" * 1024)
    contents.extend(b"\0" * (tarfile.BLOCKSIZE * 2))
    archive.write_bytes(gzip.compress(contents))
    monkeypatch.setattr(archive_module, "MAX_ARCHIVE_EXPANDED_BYTES", 1024)

    with open_tar(archive) as tf, pytest.raises(ArchiveError, match="maximum size"):
        read_tar_members(tf)


@pytest.mark.parametrize("global_header", [False, True], ids=["local", "global"])
def test_read_tar_members_bounds_pax_expanded_sizes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    global_header: bool,
) -> None:
    archive = tmp_path / "expanded-pax-size.tar.gz"
    member = tarfile.TarInfo("file")
    contents = bytearray()
    if global_header:
        contents.extend(tarfile.TarInfo.create_pax_global_header({"size": "2048"}))
    else:
        member.pax_headers = {"size": "2048"}
    contents.extend(member.tobuf(format=tarfile.PAX_FORMAT))
    contents.extend(b"x" * 2048)
    contents.extend(b"\0" * (tarfile.BLOCKSIZE * 2))
    archive.write_bytes(gzip.compress(contents))
    monkeypatch.setattr(archive_module, "MAX_ARCHIVE_EXPANDED_BYTES", 1024)

    with open_tar(archive) as tf, pytest.raises(ArchiveError, match="maximum size"):
        read_tar_members(tf)


@pytest.mark.parametrize("bounded", [False, True], ids=["stdlib", "bounded"])
@pytest.mark.parametrize(
    ("global_size", "local_headers", "raw_size", "long_name"),
    [
        ("4", None, 4, False),
        (None, {"size": "4"}, 0, False),
        ("0", {"size": "4"}, 0, False),
        ("4", {"comment": "local"}, 0, False),
        ("4", None, 4, True),
    ],
    ids=[
        "global",
        "local",
        "local-overrides-global",
        "local-inherits-global",
        "gnu-longname",
    ],
)
def test_open_tar_preserves_pax_file_sizes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    global_size: str | None,
    local_headers: dict[str, str] | None,
    raw_size: int,
    long_name: bool,
    bounded: bool,
) -> None:
    archive = tmp_path / "supported-pax-size.tar.gz"
    contents = bytearray()
    if global_size is not None:
        contents.extend(tarfile.TarInfo.create_pax_global_header({"size": global_size}))
    names = [f"file-{index}" + ("x" * 150 if long_name else "") for index in range(2)]
    for name in names:
        member = tarfile.TarInfo(name)
        member.size = raw_size
        if local_headers is not None:
            member.pax_headers = local_headers
        contents.extend(
            member.tobuf(format=tarfile.GNU_FORMAT if long_name else tarfile.PAX_FORMAT)
        )
        contents.extend(b"data" + b"\0" * (tarfile.BLOCKSIZE - 4))
    contents.extend(b"\0" * (tarfile.BLOCKSIZE * 2))
    archive.write_bytes(gzip.compress(contents))
    monkeypatch.setattr(archive_module, "MAX_ARCHIVE_EXPANDED_BYTES", 8)

    with open_tar(archive) if bounded else tarfile.open(archive) as tf:
        members = read_tar_members(tf)
        assert [member.name for member in members] == names
        assert [member.size for member in members] == [4, 4]
        for member in members:
            stream = tf.extractfile(member)
            assert stream is not None
            with stream:
                assert stream.read() == b"data"


@pytest.mark.parametrize(
    ("suffix", "force_zstd_fallback"),
    [(".tar.gz", False), (".tar.bz2", False), (".tar.zst", False), (".tar.zst", True)],
    ids=["gzip", "bzip2", "zstd", "zstd-fallback"],
)
@pytest.mark.parametrize("corruption", ["invalid", "truncated"])
def test_open_tar_reports_corrupt_content(
    project_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    suffix: str,
    force_zstd_fallback: bool,
    corruption: str,
) -> None:
    archive = tmp_path / f"broken{suffix}"
    create_archive(project_dir, archive, ArchiveConfig())
    archive.write_bytes(
        b"not an archive" if corruption == "invalid" else archive.read_bytes()[:8]
    )
    if force_zstd_fallback:
        monkeypatch.setattr(archive_module, "tarfile_supports_zstd", lambda: False)

    with pytest.raises(ArchiveError, match="Cannot read archive") as error:
        with open_tar(archive) as tf:
            read_tar_members(tf)

    assert archive.name in str(error.value)
    assert str(tmp_path) not in str(error.value)
    assert error.value.__cause__ is not None


def test_open_tar_rejects_symlink_input(project_dir: Path, tmp_path: Path) -> None:
    archive = tmp_path / "archive.tar.gz"
    create_archive(project_dir, archive, ArchiveConfig())
    alias = tmp_path / "alias.tar.gz"
    alias.symlink_to(archive)

    with pytest.raises(ArchiveError, match="opened safely|stable regular file"):
        inspect_archive(alias)


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="FIFO requires POSIX")
def test_open_tar_rejects_fifo_without_blocking(tmp_path: Path) -> None:
    archive = tmp_path / "archive.tar.gz"
    os.mkfifo(archive)

    with pytest.raises(ArchiveError, match="stable regular file"):
        inspect_archive(archive)


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="FIFO requires POSIX")
def test_file_contains_bytes_rejects_fifo_and_symlink(tmp_path: Path) -> None:
    target = tmp_path / "target"
    target.write_bytes(b"needle")
    alias = tmp_path / "alias"
    alias.symlink_to(target)
    fifo = tmp_path / "fifo"
    os.mkfifo(fifo)

    assert file_contains_bytes(alias, b"needle") is False
    assert file_contains_bytes(fifo, b"needle") is False


@pytest.mark.parametrize(
    ("metadata", "message", "processor"),
    [
        ("longlink", "link target metadata", "_proc_gnulong"),
        ("pax", "metadata expands", "_proc_pax"),
    ],
    ids=["gnu-longlink", "pax"],
)
def test_open_tar_rejects_oversized_metadata_before_reading_payload(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    metadata: str,
    message: str,
    processor: str,
) -> None:
    archive = tmp_path / f"large-{metadata}.tar.gz"
    if metadata == "longlink":
        with tarfile.open(archive, "w:gz", format=tarfile.GNU_FORMAT) as tf:
            member = tarfile.TarInfo("link")
            member.type = tarfile.SYMTYPE
            member.linkname = "x" * 200
            tf.addfile(member)
        monkeypatch.setattr(archive_module, "MAX_ARCHIVE_PATH_BYTES", 64)
    else:
        with tarfile.open(archive, "w:gz", format=tarfile.PAX_FORMAT) as tf:
            member = tarfile.TarInfo("file")
            member.pax_headers = {"comment": "x" * 200}
            tf.addfile(member)
        monkeypatch.setattr(archive_module, "MAX_ARCHIVE_METADATA_BYTES", 64)

    def fail_read(*args: object, **kwargs: object) -> None:
        raise AssertionError("metadata payload was read")

    monkeypatch.setattr(tarfile.TarInfo, processor, fail_read)

    with pytest.raises(ArchiveError, match=message):
        with open_tar(archive):
            pass


@pytest.mark.parametrize(
    ("limit", "headers", "records", "message"),
    [
        ("MAX_ARCHIVE_METADATA_HEADERS", 2, 1, "metadata headers"),
        ("MAX_ARCHIVE_PAX_RECORDS", 1, 2, "PAX metadata records"),
    ],
    ids=["nested-headers", "pax-records"],
)
def test_open_tar_bounds_pax_metadata_structure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    limit: str,
    headers: int,
    records: int,
    message: str,
) -> None:
    archive = tmp_path / "bounded-pax.tar.gz"
    payload = b"5 x=\n" * records
    padding = b"\0" * (-len(payload) % tarfile.BLOCKSIZE)
    contents = bytearray()
    for index in range(headers):
        metadata = tarfile.TarInfo(f"pax-{index}")
        metadata.type = tarfile.XHDTYPE
        metadata.size = len(payload)
        contents.extend(metadata.tobuf(format=tarfile.PAX_FORMAT))
        contents.extend(payload)
        contents.extend(padding)
    contents.extend(tarfile.TarInfo("file").tobuf(format=tarfile.PAX_FORMAT))
    contents.extend(b"\0" * (tarfile.BLOCKSIZE * 2))
    archive.write_bytes(gzip.compress(contents))
    monkeypatch.setattr(archive_module, limit, 1)

    with pytest.raises(ArchiveError, match=message):
        with open_tar(archive):
            pass


def test_open_tar_bounds_total_interleaved_metadata_headers(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    archive = tmp_path / "interleaved-pax.tar.gz"
    payload = b"5 x=\n"
    padding = b"\0" * (-len(payload) % tarfile.BLOCKSIZE)
    contents = bytearray()
    for index in range(2):
        metadata = tarfile.TarInfo(f"pax-{index}")
        metadata.type = tarfile.XHDTYPE
        metadata.size = len(payload)
        contents.extend(metadata.tobuf(format=tarfile.PAX_FORMAT))
        contents.extend(payload)
        contents.extend(padding)
        contents.extend(tarfile.TarInfo(f"file-{index}").tobuf())
    contents.extend(b"\0" * (tarfile.BLOCKSIZE * 2))
    archive.write_bytes(gzip.compress(contents))
    monkeypatch.setattr(archive_module, "MAX_ARCHIVE_METADATA_HEADERS_TOTAL", 1)

    with pytest.raises(ArchiveError, match="total metadata headers"):
        with open_tar(archive) as tf:
            read_tar_members(tf)


@pytest.mark.parametrize("local_headers", [False, True], ids=["global", "local"])
@pytest.mark.parametrize(
    ("limit", "maximum", "message"),
    [
        ("MAX_ARCHIVE_PAX_RECORDS", 5, "expanded PAX metadata records"),
        ("MAX_ARCHIVE_METADATA_BYTES", 150, "expanded PAX metadata text"),
    ],
    ids=["records", "text"],
)
def test_open_tar_bounds_repeated_global_pax_metadata(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    local_headers: bool,
    limit: str,
    maximum: int,
    message: str,
) -> None:
    archive = tmp_path / "global-pax.tar.gz"
    with tarfile.open(
        archive,
        "w:gz",
        format=tarfile.PAX_FORMAT,
        pax_headers={"comment": "x" * 32, "vendor": "y" * 32},
    ) as tf:
        for index in range(3):
            member = tarfile.TarInfo(f"file-{index}")
            if local_headers:
                member.pax_headers = {"local": "value"}
            tf.addfile(member)
    monkeypatch.setattr(archive_module, limit, maximum)

    with pytest.raises(ArchiveError, match=message):
        with open_tar(archive) as tf:
            read_tar_members(tf)


def test_open_tar_rechecks_changed_global_pax_text(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    archive = tmp_path / "changed-global-pax.tar.gz"
    contents = bytearray()
    for index, value in enumerate(("x", "y" * 64)):
        payload = f"{len(value) + 12} comment={value}\n".encode()
        metadata = tarfile.TarInfo(f"pax-{index}")
        metadata.type = tarfile.XGLTYPE
        metadata.size = len(payload)
        contents.extend(metadata.tobuf())
        contents.extend(payload)
        contents.extend(b"\0" * (-len(payload) % tarfile.BLOCKSIZE))
        for member_index in range(3):
            contents.extend(tarfile.TarInfo(f"file-{index}-{member_index}").tobuf())
    contents.extend(b"\0" * (tarfile.BLOCKSIZE * 2))
    archive.write_bytes(gzip.compress(contents))
    monkeypatch.setattr(archive_module, "MAX_ARCHIVE_METADATA_BYTES", 150)

    with pytest.raises(ArchiveError, match="expanded PAX metadata text"):
        with open_tar(archive) as tf:
            read_tar_members(tf)


def test_open_tar_bounds_global_copy_before_local_pax_processing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    archive = tmp_path / "local-pax-copy.tar.gz"
    with tarfile.open(
        archive,
        "w:gz",
        format=tarfile.PAX_FORMAT,
        pax_headers={"comment": "global", "vendor": "value"},
    ) as tf:
        tf.addfile(tarfile.TarInfo("first"))
        member = tarfile.TarInfo("second")
        member.pax_headers = {"comment": "local"}
        tf.addfile(member)
    monkeypatch.setattr(archive_module, "MAX_ARCHIVE_PAX_RECORDS", 3)

    def fail_processing(*args: object, **kwargs: object) -> None:
        raise AssertionError("local PAX metadata copied global headers")

    with open_tar(archive) as tf:
        monkeypatch.setattr(tarfile.TarInfo, "_proc_pax", fail_processing)
        with pytest.raises(ArchiveError, match="expanded PAX metadata records"):
            read_tar_members(tf)


def test_open_tar_preserves_global_and_local_pax_metadata(tmp_path: Path) -> None:
    archive = tmp_path / "supported-pax.tar.gz"
    long_name = "nested/" + "x" * 150
    with tarfile.open(
        archive,
        "w:gz",
        format=tarfile.PAX_FORMAT,
        pax_headers={"comment": "global", "mtime": "123.25"},
    ) as tf:
        member = tarfile.TarInfo(long_name)
        member.pax_headers = {"comment": "local", "mtime": "456.5"}
        tf.addfile(member)
        tf.addfile(tarfile.TarInfo("plain"))

    with open_tar(archive) as tf:
        members = read_tar_members(tf)

    assert [member.name for member in members] == [long_name, "plain"]
    assert [member.mtime for member in members] == [456.5, 123.25]
    assert [member.pax_headers["comment"] for member in members] == ["local", "global"]


def test_open_tar_rejects_unsupported_member_before_processing_payload(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    archive = tmp_path / "unsupported.tar.gz"
    member = tarfile.TarInfo("device")
    member.type = tarfile.CHRTYPE
    member.size = 4
    archive.write_bytes(
        gzip.compress(
            member.tobuf()
            + b"data"
            + b"\0" * (tarfile.BLOCKSIZE - 4)
            + b"\0" * (tarfile.BLOCKSIZE * 2)
        )
    )

    def fail_processing(*args: object, **kwargs: object) -> None:
        raise AssertionError("unsupported member payload was processed")

    monkeypatch.setattr(tarfile.TarInfo, "_proc_builtin", fail_processing)

    with pytest.raises(ArchiveError, match="unsupported type"):
        with open_tar(archive):
            pass


@pytest.mark.parametrize(
    "pax_headers",
    [
        {"GNU.sparse.size": "1", "GNU.sparse.offset": "0"},
        {"GNU.sparse.map": "0,1"},
        {"GNU.sparse.major": "1", "GNU.sparse.minor": "0"},
    ],
    ids=["pax-0.0", "pax-0.1", "pax-1.0"],
)
def test_open_tar_rejects_pax_sparse_metadata_before_map_processing(
    tmp_path: Path,
    pax_headers: dict[str, str],
) -> None:
    archive = tmp_path / "sparse.tar.gz"
    payload = b"0\n"
    with tarfile.open(archive, "w:gz", format=tarfile.PAX_FORMAT) as tf:
        member = tarfile.TarInfo("sparse")
        member.size = len(payload)
        member.pax_headers = pax_headers
        tf.addfile(member, io.BytesIO(payload))

    with pytest.raises(ArchiveError, match="Sparse archive members"):
        with open_tar(archive):
            pass


def test_open_tar_rejects_gnu_sparse_before_extension_processing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    archive = tmp_path / "sparse.tar.gz"
    with tarfile.open(archive, "w:gz", format=tarfile.GNU_FORMAT) as tf:
        member = tarfile.TarInfo("sparse")
        member.type = tarfile.GNUTYPE_SPARSE
        tf.addfile(member)

    def fail_read(*args: object, **kwargs: object) -> None:
        raise AssertionError("GNU sparse extension metadata was read")

    monkeypatch.setattr(tarfile.TarInfo, "_proc_sparse", fail_read)

    with pytest.raises(ArchiveError, match="Sparse archive members"):
        with open_tar(archive):
            pass


def test_workspace_archive_dry_run_rejects_invalid_member_topology(
    tmp_path: Path,
    snapshot_tree: SnapshotTree,
) -> None:
    archive = tmp_path / "unsafe.tar.gz"
    with tarfile.open(archive, "w:gz") as tar:
        manifest = b"[workspace]\nname = 'unsafe'\n"
        manifest_info = tarfile.TarInfo("conda.toml")
        manifest_info.size = len(manifest)
        tar.addfile(manifest_info, io.BytesIO(manifest))
        link = tarfile.TarInfo("dangling-hardlink")
        link.type = tarfile.LNKTYPE
        link.linkname = "missing"
        tar.addfile(link)
    before = snapshot_tree(tmp_path)

    with pytest.raises(ArchiveError):
        WorkspaceArchive(archive).extract(
            target=tmp_path / "target",
            dry_run=True,
        )

    assert snapshot_tree(tmp_path) == before


@pytest.mark.parametrize(
    ("path", "allow_parent"),
    [
        ("conda.toml", False),
        ("envs/default/conda-meta/history", False),
        ("../target", True),
    ],
    ids=["file", "nested", "link-parent"],
)
def test_parse_relative_archive_path_allows_valid_paths(
    path: str,
    allow_parent: bool,
) -> None:
    assert parse_relative_archive_path(path, allow_parent=allow_parent).as_posix()


@pytest.mark.parametrize(
    ("path", "allow_parent"),
    [
        ("", False),
        ("/tmp/evil", False),
        ("C:/tmp/evil", False),
        ("dir\\evil", False),
        ("dir/../evil", False),
        ("dir/./evil", False),
        ("dir//evil", False),
        ("bad\0path", False),
        ("C:evil", True),
    ],
    ids=[
        "empty",
        "absolute",
        "windows-drive",
        "backslash",
        "parent",
        "current-dir",
        "double-slash",
        "nul",
        "drive-relative-link",
    ],
)
def test_parse_relative_archive_path_rejects_unsafe_paths(
    path: str,
    allow_parent: bool,
) -> None:
    with pytest.raises(ValueError):
        parse_relative_archive_path(path, allow_parent=allow_parent)


def test_extract_archive_zst(project_dir: Path, tmp_path: Path) -> None:
    archive_path = tmp_path / "test.tar.zst"
    config = ArchiveConfig()
    create_archive(project_dir, archive_path, config)

    target = tmp_path / "extracted"
    extract_archive(archive_path, target)

    assert (target / "conda.toml").is_file()
    assert (target / "src" / "main.py").is_file()


def test_collect_bundle_packages_missing(
    lockfile_with_packages: Path,
) -> None:
    empty_cache = lockfile_with_packages / "empty_cache"
    empty_cache.mkdir()
    lockfile = lockfile_with_packages / "conda.lock"
    with pytest.raises(ArchiveError, match="not found in cache"):
        collect_bundle_packages(lockfile, [empty_cache])


def test_collect_bundle_packages(lockfile_with_packages: Path) -> None:
    cache_dir = lockfile_with_packages / "pkg_cache"
    lockfile = lockfile_with_packages / "conda.lock"
    packages = collect_bundle_packages(lockfile, [cache_dir])
    assert len(packages) == 2
    filenames = {p.name for p in packages}
    assert "zlib-1.2.13-h4dc568a_6.conda" in filenames
    assert "zlib-1.2.13-h53f4e23_6.conda" in filenames


def test_collect_bundle_packages_rejects_filename_collision(project_dir: Path) -> None:
    """Flat archive bundles must not silently collapse package filenames."""
    lockfile_content = """\
version: 1
packages:
  - conda: https://example.com/channel-a/linux-64/same-1.0-h0.conda
    sha256: aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa
  - conda: https://example.com/channel-b/linux-64/same-1.0-h0.conda
    sha256: bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb
"""
    lockfile = project_dir / "conda.lock"
    lockfile.write_text(lockfile_content, encoding="utf-8")

    cache_dir = project_dir / "pkg_cache"
    cache_dir.mkdir(exist_ok=True)
    (cache_dir / "same-1.0-h0.conda").write_bytes(b"package")

    with pytest.raises(ArchiveError, match="filename collision"):
        collect_bundle_packages(lockfile, [cache_dir])


def test_verify_package_hashes_pass(lockfile_with_packages: Path) -> None:
    cache_dir = lockfile_with_packages / "pkg_cache"
    lockfile = lockfile_with_packages / "conda.lock"
    packages = collect_bundle_packages(lockfile, [cache_dir])
    verify_package_hashes(packages, lockfile)


def test_verify_package_hashes_fail(lockfile_with_packages: Path) -> None:
    cache_dir = lockfile_with_packages / "pkg_cache"
    lockfile = lockfile_with_packages / "conda.lock"
    (cache_dir / "zlib-1.2.13-h4dc568a_6.conda").write_bytes(b"tampered")
    packages = collect_bundle_packages(lockfile, [cache_dir])
    with pytest.raises(ArchiveHashMismatchError, match="zlib-1.2.13-h4dc568a_6"):
        verify_package_hashes(packages, lockfile)


def test_create_archive_with_bundle(
    bundled_archive: tuple[Path, Path],
) -> None:
    output, _ = bundled_archive
    with tarfile.open(output, "r:gz") as tf:
        names = tf.getnames()
    assert "packages/zlib-1.2.13-h4dc568a_6.conda" in names
    assert "packages/zlib-1.2.13-h53f4e23_6.conda" in names
    assert "conda.toml" in names


@pytest.mark.parametrize(
    ("member_kind", "member_name", "message"),
    [
        ("nested", "packages/nested/demo-1.0-h0.conda", "direct children"),
        ("symlink", "packages/demo-1.0-h0.conda", "regular file"),
        ("hardlink", "packages/demo-1.0-h0.conda", "unsupported type"),
    ],
    ids=["nested", "symlink", "hardlink"],
)
def test_workspace_archive_rejects_non_regular_or_nested_bundled_packages(
    tmp_path: Path,
    member_kind: str,
    member_name: str,
    message: str,
) -> None:
    package_content = b"package"
    archive_path = tmp_path / "workspace.tar.gz"
    with tarfile.open(archive_path, "w:gz") as tar:
        if member_kind in {"symlink", "hardlink"}:
            payload = tarfile.TarInfo("payload")
            payload.size = len(package_content)
            tar.addfile(payload, io.BytesIO(package_content))
            member = tarfile.TarInfo(member_name)
            member.type = (
                tarfile.SYMTYPE if member_kind == "symlink" else tarfile.LNKTYPE
            )
            member.linkname = payload.name
            tar.addfile(member)
        else:
            member = tarfile.TarInfo(member_name)
            member.size = len(package_content)
            tar.addfile(member, io.BytesIO(package_content))
    with pytest.raises(ArchiveError, match=message):
        inspect_archive(archive_path)


def test_inspect_archive_lightweight(project_dir: Path, tmp_path: Path) -> None:
    output = tmp_path / "test.tar.gz"
    config = ArchiveConfig()
    create_archive(project_dir, output, config)

    info = inspect_archive(output)
    assert info["has_manifest"] is True
    assert info["has_lockfile"] is True
    assert info["has_packages"] is False


def test_inspect_archive_bundled(bundled_archive: tuple[Path, Path]) -> None:
    output, _ = bundled_archive
    info = inspect_archive(output)
    assert info["has_manifest"] is True
    assert info["has_lockfile"] is True
    assert info["has_packages"] is True
    assert info["package_count"] == 2


def test_inspect_archive_counts_legacy_package_archives(tmp_path: Path) -> None:
    archive = tmp_path / "legacy.tar.gz"
    with tarfile.open(archive, "w:gz") as tf:
        manifest = tarfile.TarInfo(name="conda.toml")
        manifest.size = 0
        tf.addfile(manifest, io.BytesIO(b""))
        package = tarfile.TarInfo(name="packages/legacy-1.0-h123.tar.bz2")
        package.size = 4
        tf.addfile(package, io.BytesIO(b"data"))

    result = inspect_archive(archive)

    assert result["has_packages"] is True
    assert result["package_count"] == 1


def test_inspect_archive_not_workspace(tmp_path: Path) -> None:
    archive = tmp_path / "random.tar.gz"
    with tarfile.open(archive, "w:gz") as tf:
        info = tarfile.TarInfo(name="readme.txt")
        info.size = 5
        tf.addfile(info, io.BytesIO(b"hello"))

    result = inspect_archive(archive)
    assert result["has_manifest"] is False


def test_inspect_archive_ignores_ambient_symlinks(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    archive = tmp_path / "workspace.tar.gz"
    with tarfile.open(archive, "w:gz") as tar:
        content = b"safe"
        info = tarfile.TarInfo("linkdir/file.txt")
        info.size = len(content)
        tar.addfile(info, io.BytesIO(content))

    ambient = tmp_path / "ambient"
    ambient.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (ambient / "linkdir").symlink_to(outside, target_is_directory=True)
    monkeypatch.chdir(ambient)

    assert inspect_archive(archive)["has_manifest"] is False


@pytest.mark.parametrize("suffix", archive_module.ARCHIVE_SUFFIXES)
@pytest.mark.parametrize("explicit_cwd", [False, True], ids=["cwd", "explicit-cwd"])
def test_workspace_archive_default_target(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    suffix: str,
    explicit_cwd: bool,
) -> None:
    monkeypatch.chdir(tmp_path)
    archive = WorkspaceArchive(tmp_path / "downloads" / f"example{suffix}")

    assert archive.default_target(tmp_path if explicit_cwd else None) == (
        tmp_path / "example"
    )


@pytest.mark.parametrize(
    "stem",
    ["", ".", "..", "NUL", "CON", "workspace.", "workspace "],
    ids=["empty", "dot", "parent", "nul", "con", "trailing-dot", "trailing-space"],
)
def test_workspace_archive_default_target_rejects_unsafe_name(
    tmp_path: Path,
    stem: str,
) -> None:
    archive = WorkspaceArchive(tmp_path / f"{stem}.tar.gz")

    with pytest.raises(ArchiveError, match="default extraction directory"):
        archive.default_target(tmp_path)


def test_workspace_archive_create_writes_receipt(
    workspace_archive_project: Path,
) -> None:
    output = workspace_archive_project / "workspace.tar.gz"

    archive = WorkspaceArchive.create(
        workspace=workspace_archive_project,
        output=output,
        receipt=True,
    )

    assert archive.path == output.resolve()
    assert archive.receipt_path == output.resolve().with_name(
        "workspace.tar.gz.receipt.json"
    )
    assert archive.path.is_file()
    assert archive.receipt_path is not None
    assert archive.receipt_path.is_file()
    assert archive.inspect()["has_manifest"] is True
    assert archive.verify().workspace_paths == ("conda.toml", "conda.lock")


@pytest.mark.parametrize("receipt", [False, True], ids=["archive", "receipt"])
@pytest.mark.parametrize(
    "envs_dir",
    [".conda/envs", "devenv/envs", "devenv/envs[local]"],
    ids=["default", "custom", "literal-brackets"],
)
def test_workspace_archive_excludes_environment_directory(
    workspace_archive_project: Path,
    monkeypatch: pytest.MonkeyPatch,
    envs_dir: str,
    receipt: bool,
) -> None:
    root = workspace_archive_project
    manifest = root / "conda.toml"
    manifest.write_text(
        manifest.read_text(encoding="utf-8").replace(
            "[workspace]\n", f'[workspace]\nenvs-dir = "{envs_dir}"\n'
        ),
        encoding="utf-8",
    )
    envs_path = root / envs_dir
    prefix = envs_path / "default"
    prefix.mkdir(parents=True)
    for index in range(20):
        (prefix / f"package-{index}.txt").write_text("installed package")
    sibling = envs_path.with_name(envs_path.name + "-source") / "keep.txt"
    sibling.parent.mkdir()
    sibling.write_text("workspace source")
    monkeypatch.setattr(archive_module, "MAX_ARCHIVE_CANDIDATES", 12)

    archive = WorkspaceArchive.create(
        workspace=root,
        output=root.parent / "workspace.tar.gz",
        receipt=receipt,
    )

    with tarfile.open(archive.path, "r:gz") as result:
        names = result.getnames()
    assert "src/app.py" in names
    assert sibling.relative_to(root).as_posix() in names
    assert not any(name.startswith(f"{envs_dir}/") for name in names)


def test_workspace_archive_build_receipt_uses_legacy_signature(
    workspace_archive_project: Path,
) -> None:
    output = workspace_archive_project / "workspace.tar.gz"
    archive = WorkspaceArchive.create(
        workspace=workspace_archive_project,
        output=output,
    )
    _, config = detect_and_parse(workspace_archive_project / "conda.toml")

    receipt = WorkspaceArchive.build_receipt(
        ctx=WorkspaceContext(config),
        archive_path=archive.path,
        archive_config=config.archive,
        manifest_path=workspace_archive_project / "conda.toml",
        lockfile_path=workspace_archive_project / "conda.lock",
        options={"bundle": False, "lock": False},
    )

    receipt.verify_archive(archive.path)
    assert receipt.workspace_paths == ("conda.toml", "conda.lock")


@pytest.mark.parametrize("dry_run", [False, True], ids=["create", "dry-run"])
@pytest.mark.parametrize(
    "source",
    [
        "manifest",
        "manifest-relative-token",
        "manifest-encoded-relative-token",
        "manifest-double-encoded-relative-token",
        "manifest-task-relative-token",
        "lockfile",
        "lockfile-metadata",
        "lockfile-comment",
        "lockfile-quoted-metadata",
    ],
)
def test_workspace_archive_create_rejects_embedded_credentials(
    workspace_archive_project: Path,
    tmp_path: Path,
    dry_run: bool,
    source: str,
) -> None:
    if source.startswith("manifest"):
        path = workspace_archive_project / "conda.toml"
        if source == "manifest-task-relative-token":
            path.write_text(
                path.read_text(encoding="utf-8")
                + '\n[tasks]\nleak = "curl -fsSL t/VALIDATION-LEAK/private/file.txt"\n',
                encoding="utf-8",
            )
        else:
            channel = {
                "manifest": "https://user:secret@repo.example/conda",
                "manifest-relative-token": "nested/t/secret/conda-forge",
                "manifest-encoded-relative-token": "t%2Fsecret%2Fconda-forge",
                "manifest-double-encoded-relative-token": (
                    "t%252Fsecret%252Fconda-forge"
                ),
            }[source]
            path.write_text(
                path.read_text(encoding="utf-8").replace(
                    'channels = ["conda-forge"]',
                    f"channels = [{json.dumps(channel)}]",
                ),
                encoding="utf-8",
            )
    elif source == "lockfile":
        path = workspace_archive_project / "conda.lock"
        path.write_text(
            path.read_text(encoding="utf-8").replace(
                "https://conda.anaconda.org/conda-forge/",
                "https://user:secret@conda.anaconda.org/conda-forge/",
            ),
            encoding="utf-8",
        )
    elif source == "lockfile-metadata":
        path = workspace_archive_project / "conda.lock"
        path.write_text(
            path.read_text(encoding="utf-8")
            + "metadata:\n"
            + "  mirror: https://user:secret@repo.example/conda\n",
            encoding="utf-8",
        )
    else:
        path = workspace_archive_project / "conda.lock"
        credential = "https://user:secret@repo.example/t/token/conda?query=secret"
        addition = (
            f"# source {credential}\n"
            if source == "lockfile-comment"
            else f"metadata: {{note: {json.dumps(credential)}}}\n"
        )
        path.write_text(
            path.read_text(encoding="utf-8") + addition,
            encoding="utf-8",
        )
    output = tmp_path / "workspace.tar.gz"

    with pytest.raises(ArchiveError, match="credentials embedded"):
        WorkspaceArchive.create(
            workspace=workspace_archive_project,
            output=output,
            dry_run=dry_run,
        )

    assert not output.exists()


def test_workspace_archive_create_binds_manifest_bytes_to_archive(
    workspace_archive_project: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manifest = workspace_archive_project / "conda.toml"
    output = tmp_path / "workspace.tar.gz"
    original_add = archive_module.add_regular_file_to_tar
    replaced = False

    def replace_manifest_before_add(*args, **kwargs) -> None:
        nonlocal replaced
        path = args[1]
        if path == manifest and not replaced:
            manifest.write_text(
                manifest.read_text(encoding="utf-8").replace(
                    "archive-api-test",
                    "archive-api-evil",
                ),
                encoding="utf-8",
            )
            replaced = True
        original_add(*args, **kwargs)

    monkeypatch.setattr(
        archive_module,
        "add_regular_file_to_tar",
        replace_manifest_before_add,
    )

    with pytest.raises(ArchiveHashMismatchError, match="conda.toml"):
        WorkspaceArchive.create(
            workspace=workspace_archive_project,
            output=output,
        )

    assert replaced is True
    assert not output.exists()


def test_workspace_archive_create_binds_ordinary_file_generation(
    workspace_archive_project: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = workspace_archive_project / "src" / "app.py"
    output = tmp_path / "workspace.tar.gz"
    original_addfile = tarfile.TarFile.addfile
    rewritten = False

    def rewrite_after_add(
        self: tarfile.TarFile,
        member: tarfile.TarInfo,
        fileobj: object = None,
    ) -> None:
        nonlocal rewritten
        original_addfile(self, member, fileobj)  # ty: ignore[invalid-argument-type]
        if member.name == "src/app.py" and not rewritten:
            source.write_text("print('changed')\n", encoding="utf-8")
            rewritten = True

    monkeypatch.setattr(tarfile.TarFile, "addfile", rewrite_after_add)

    with pytest.raises(ArchiveError, match="changed while reading"):
        WorkspaceArchive.create(
            workspace=workspace_archive_project,
            output=output,
        )

    assert rewritten is True
    assert not output.exists()


def test_workspace_archive_create_does_not_follow_replaced_ordinary_file(
    workspace_archive_project: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = workspace_archive_project / "src" / "app.py"
    output = tmp_path / "workspace.tar.gz"
    original_add = archive_module.add_regular_file_to_tar
    replaced = False

    def replace_before_open(*args, **kwargs) -> None:
        nonlocal replaced
        path = args[1]
        if path == source and not replaced:
            source.unlink()
            source.symlink_to(workspace_archive_project / "conda.toml")
            replaced = True
        original_add(*args, **kwargs)

    monkeypatch.setattr(
        archive_module,
        "add_regular_file_to_tar",
        replace_before_open,
    )

    with pytest.raises(ArchiveError, match="Cannot archive regular file safely"):
        WorkspaceArchive.create(
            workspace=workspace_archive_project,
            output=output,
        )

    assert replaced is True
    assert not output.exists()


def test_create_archive_reads_member_through_anchored_parent(
    project_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    if not paths_module.supports_anchored_directory_operations():
        pytest.skip("descriptor-relative directory operations are unavailable")
    source_parent = project_dir / "src"
    moved_parent = project_dir / "src-original"
    output = tmp_path / "workspace.tar.gz"
    original_open = os.open
    raced = False

    def replace_parent_before_leaf_open(
        path: str | os.PathLike[str],
        flags: int,
        mode: int = 0o777,
        *,
        dir_fd: int | None = None,
    ) -> int:
        nonlocal raced
        if path == "main.py" and dir_fd is not None and not raced:
            raced = True
            source_parent.rename(moved_parent)
            source_parent.mkdir()
            (source_parent / "main.py").write_text(
                "print('replaced')\n",
                encoding="utf-8",
            )
            assert flags & getattr(os, "O_NOFOLLOW", 0)
            assert flags & getattr(os, "O_NONBLOCK", 0)
        return original_open(path, flags, mode, dir_fd=dir_fd)

    monkeypatch.setattr(archive_module.os, "open", replace_parent_before_leaf_open)

    create_archive(project_dir, output, ArchiveConfig())

    assert raced is True
    with open_tar(output) as tf:
        stream = tf.extractfile("src/main.py")
        assert stream is not None
        assert stream.read() == b"print('hello')\n"


def test_workspace_archive_create_uses_frozen_anchored_workspace(
    workspace_archive_project: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    if not paths_module.supports_anchored_directory_operations():
        pytest.skip("descriptor-relative directory operations are unavailable")
    output = tmp_path / "workspace.tar.gz"
    displaced = tmp_path / "trusted-workspace"
    replacement = tmp_path / "replacement-workspace"
    shutil.copytree(workspace_archive_project, replacement)
    (replacement / "src" / "app.py").write_text(
        "print('attacker')\n",
        encoding="utf-8",
    )
    (replacement / "untracked-secret.txt").write_text(
        "attacker selected this path\n",
        encoding="utf-8",
    )
    original_create = archive_module.create_archive
    swapped = False

    def swap_root_after_collection(*args, **kwargs) -> Path:
        nonlocal swapped
        workspace_archive_project.rename(displaced)
        replacement.rename(workspace_archive_project)
        swapped = True
        try:
            return original_create(*args, **kwargs)
        finally:
            workspace_archive_project.rename(replacement)
            displaced.rename(workspace_archive_project)

    monkeypatch.setattr(
        archive_module,
        "create_archive",
        swap_root_after_collection,
    )

    WorkspaceArchive.create(
        workspace=workspace_archive_project,
        output=output,
    )

    assert swapped is True
    with open_tar(output) as tf:
        assert "untracked-secret.txt" not in tf.getnames()
        stream = tf.extractfile("src/app.py")
        assert stream is not None
        assert stream.read() == b"print('hello')\n"


def test_workspace_archive_create_rejects_root_swap_during_collection(
    workspace_archive_project: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    if not paths_module.supports_anchored_directory_operations():
        pytest.skip("descriptor-relative directory operations are unavailable")
    output = tmp_path / "workspace.tar.gz"
    displaced = tmp_path / "displaced-workspace"
    replacement = tmp_path / "replacement-workspace"
    shutil.copytree(workspace_archive_project, replacement)
    original_collect = archive_module.collect_archive_files
    swapped = False

    def swap_and_restore_root(*args, **kwargs) -> list[Path]:
        nonlocal swapped
        files = original_collect(*args, **kwargs)
        workspace_archive_project.rename(displaced)
        replacement.rename(workspace_archive_project)
        workspace_archive_project.rename(replacement)
        displaced.rename(workspace_archive_project)
        swapped = True
        return files

    monkeypatch.setattr(
        archive_module,
        "collect_archive_files",
        swap_and_restore_root,
    )

    with pytest.raises(ArchiveError, match="root changed"):
        WorkspaceArchive.create(
            workspace=workspace_archive_project,
            output=output,
        )

    assert swapped is True
    assert not output.exists()


def test_create_archive_preserves_existing_output_on_write_failure(
    project_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    output = tmp_path / "workspace.tar.gz"
    output.write_bytes(b"existing archive")

    def fail_add(*args: object, **kwargs: object) -> None:
        raise RuntimeError("archive write failed")

    monkeypatch.setattr(archive_module, "add_files_to_tar", fail_add)

    with pytest.raises(RuntimeError, match="archive write failed"):
        create_archive(project_dir, output, ArchiveConfig())

    assert output.read_bytes() == b"existing archive"


@pytest.mark.parametrize("mutation", ["replace", "rewrite"])
def test_create_archive_rejects_changed_validated_output_generation(
    project_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mutation: str,
) -> None:
    output = tmp_path / "workspace.tar.gz"
    output.write_bytes(b"existing archive")
    concurrent_content = b"concurrent archive generation"
    original_atomic_binary_writer = archive_module.atomic_binary_writer

    @contextmanager
    def mutate_before_write(path: Path, **kwargs):
        if mutation == "replace":
            replacement = output.with_name("replacement.tar.gz")
            replacement.write_bytes(concurrent_content)
            replacement.replace(output)
        else:
            output.write_bytes(concurrent_content)
        with original_atomic_binary_writer(path, **kwargs) as stream:
            yield stream

    monkeypatch.setattr(
        archive_module,
        "atomic_binary_writer",
        mutate_before_write,
    )

    with pytest.raises(ValueError, match="changed before writing"):
        create_archive(project_dir, output, ArchiveConfig())

    assert output.read_bytes() == concurrent_content


def test_workspace_archive_rejects_symlink_alias(
    workspace_archive_project: Path,
    tmp_path: Path,
) -> None:
    output = tmp_path / "workspace.tar.gz"
    created = WorkspaceArchive.create(
        workspace=workspace_archive_project,
        output=output,
        receipt=True,
    )
    alias = tmp_path / "alias.tar.gz"
    alias.symlink_to(output)

    archive = WorkspaceArchive(alias, receipt=created.receipt_path)

    assert archive.path == alias.absolute()
    assert archive.receipt_path == created.receipt_path
    with pytest.raises(ArchiveError, match="opened safely|stable regular file"):
        archive.inspect()


def test_workspace_archive_extract_rejects_receipt_bound_manifest_symlink(
    workspace_archive_project: Path,
    tmp_path: Path,
    snapshot_tree: SnapshotTree,
) -> None:
    (workspace_archive_project / "pixi.toml").symlink_to("conda.toml")
    archive = WorkspaceArchive.create(
        workspace=workspace_archive_project,
        output=tmp_path / "workspace.tar.gz",
        receipt=True,
    )
    assert archive.receipt_path is not None
    statement = json.loads(archive.receipt_path.read_text(encoding="utf-8"))
    statement["predicate"]["workspace"]["manifest"] = "pixi.toml"
    for subject in statement["subject"]:
        if subject["name"] == "conda.toml":
            subject["name"] = "pixi.toml"
    archive.receipt_path.write_text(
        json.dumps(statement),
        encoding="utf-8",
    )
    before = snapshot_tree(tmp_path)

    with pytest.raises(
        ArchiveError,
        match="Receipt workspace manifest is not a regular archive member",
    ):
        archive.extract(
            target=tmp_path / "extracted",
            dry_run=True,
        )

    assert snapshot_tree(tmp_path) == before


@pytest.mark.parametrize(
    ("unsafe_alias", "message"),
    [
        ("manifest-symlink", "symbolic links are not supported"),
        ("archive-symlink", "cannot be a symbolic link"),
        ("receipt-hardlink", "archived workspace input"),
    ],
)
def test_workspace_archive_create_dry_run_rejects_unsafe_aliases(
    workspace_archive_project: Path,
    tmp_path: Path,
    snapshot_tree: SnapshotTree,
    unsafe_alias: str,
    message: str,
) -> None:
    source = workspace_archive_project / "src" / "app.py"
    output = tmp_path / "workspace.tar.gz"
    receipt = None
    if unsafe_alias == "manifest-symlink":
        manifest = workspace_archive_project / "conda.toml"
        target = tmp_path / "outside-manifest"
        manifest.rename(target)
        manifest.symlink_to(target)
    elif unsafe_alias == "archive-symlink":
        output.symlink_to(source)
    else:
        receipt = workspace_archive_project / "receipt.json"
        receipt.hardlink_to(source)
    before = snapshot_tree(tmp_path)

    with pytest.raises(ArchiveError, match=message):
        WorkspaceArchive.create(
            workspace=workspace_archive_project,
            output=output,
            receipt=receipt,
            dry_run=True,
        )

    assert snapshot_tree(tmp_path) == before
    assert source.read_text(encoding="utf-8") == "print('hello')\n"


def test_workspace_archive_create_rejects_symlinked_output_parent(
    workspace_archive_project: Path,
    tmp_path: Path,
) -> None:
    external = tmp_path / "external"
    external.mkdir()
    alias = tmp_path / "alias"
    alias.symlink_to(external, target_is_directory=True)

    with pytest.raises(NotADirectoryError, match="symbolic link"):
        WorkspaceArchive.create(
            workspace=workspace_archive_project,
            output=alias / "workspace.tar.gz",
        )

    assert not (external / "workspace.tar.gz").exists()


def test_workspace_archive_create_rejects_manifest_symlink_before_reading(
    workspace_archive_project: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manifest = workspace_archive_project / "conda.toml"
    target = tmp_path / "outside-manifest"
    manifest.rename(target)
    manifest.symlink_to(target)
    original_read_text = Path.read_text
    reads: list[Path] = []

    def recording_read_text(path: Path, *args: object, **kwargs: object) -> str:
        reads.append(path)
        return original_read_text(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", recording_read_text)

    with pytest.raises(ArchiveError, match="symbolic links are not supported"):
        WorkspaceArchive.create(
            workspace=workspace_archive_project,
            output=tmp_path / "workspace.tar.gz",
            dry_run=True,
        )

    assert manifest not in reads


@pytest.mark.parametrize(
    "alias_kind",
    ["direct", "symlink", "hardlink"],
    ids=["direct", "symlink", "hardlink"],
)
def test_create_archive_rejects_output_colliding_with_bundled_package(
    project_dir: Path,
    tmp_path: Path,
    snapshot_tree: SnapshotTree,
    alias_kind: str,
) -> None:
    package = tmp_path / "cache" / "demo-1.0-h0.conda"
    package.parent.mkdir()
    package.write_bytes(b"package")
    if alias_kind == "direct":
        output = package
    else:
        output = tmp_path / "workspace.tar.gz"
        if alias_kind == "symlink":
            output.symlink_to(package)
        else:
            output.hardlink_to(package)
    before = snapshot_tree(tmp_path)

    with pytest.raises(
        ArchiveError,
        match=(
            "cannot be a symbolic link"
            if alias_kind == "symlink"
            else "Archive output cannot overwrite a bundled package input"
        ),
    ):
        create_archive(
            project_dir,
            output,
            ArchiveConfig(),
            bundle_packages=[package],
        )

    assert snapshot_tree(tmp_path) == before
    assert package.read_bytes() == b"package"


def test_workspace_archive_create_reads_current_manifest(
    workspace_archive_project: Path,
    tmp_path: Path,
) -> None:
    secret = workspace_archive_project / "secret.txt"
    secret.write_text("keep out\n", encoding="utf-8")
    first = WorkspaceArchive.create(
        workspace=workspace_archive_project,
        output=tmp_path / "first.tar.gz",
    )
    manifest = workspace_archive_project / "conda.toml"
    manifest.write_text(
        manifest.read_text(encoding="utf-8")
        + '\n[workspace.archive]\nexclude = ["secret.txt"]\n',
        encoding="utf-8",
    )

    second = WorkspaceArchive.create(
        workspace=workspace_archive_project,
        output=tmp_path / "second.tar.gz",
    )

    with open_tar(first.path) as tar:
        assert "secret.txt" in tar.getnames()
    with open_tar(second.path) as tar:
        assert "secret.txt" not in tar.getnames()


def test_workspace_archive_create_reads_current_manifest_selection(
    workspace_archive_project: Path,
    tmp_path: Path,
) -> None:
    WorkspaceArchive.create(
        workspace=workspace_archive_project,
        output=tmp_path / "first.tar.gz",
    )
    (workspace_archive_project / "conda.toml").write_text(
        "[project]\nname = 'not-a-workspace'\n",
        encoding="utf-8",
    )
    (workspace_archive_project / "pixi.toml").write_text(
        f"""\
[workspace]
name = "selected-pixi"
channels = ["conda-forge"]
platforms = ["{conda_context.subdir}"]
""",
        encoding="utf-8",
    )

    archive = WorkspaceArchive.create(
        workspace=workspace_archive_project,
        output=tmp_path / "second.tar.gz",
    )

    result = archive.extract(target=tmp_path / "extracted", prime_cache=False)
    assert (
        WorkspaceArchive.resolve_extracted_manifest(result.target).name == "pixi.toml"
    )


def test_workspace_archive_lock_includes_generated_lock_in_git_repo(
    workspace_archive_project: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lockfile = workspace_archive_project / "conda.lock"
    lockfile.unlink()
    subprocess.run(
        ["git", "init"],
        cwd=workspace_archive_project,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "add", "conda.toml", "src/app.py"],
        cwd=workspace_archive_project,
        check=True,
        capture_output=True,
    )
    monkeypatch.setattr(
        "conda_workspaces.resolver.resolve_all_environments",
        lambda config, platform: {"default": object()},
    )
    monkeypatch.setattr(
        "conda_workspaces.lockfile.render_lockfile",
        lambda ctx, resolved_envs, **kwargs: (
            """\
version: 1
environments:
  default:
    channels: []
    packages:
      linux-64: []
packages: []
"""
        ),
    )

    archive = WorkspaceArchive.create(
        workspace=workspace_archive_project,
        output=tmp_path / "workspace.tar.gz",
        lock=True,
        receipt=True,
    )

    with open_tar(archive.path) as tar:
        assert "conda.lock" in tar.getnames()
    result = archive.extract(target=tmp_path / "extracted")
    assert result.verified is True
    assert (result.target / "conda.lock").is_file()


def test_workspace_archive_lock_rejects_concurrent_manifest_change(
    workspace_archive_project: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manifest = workspace_archive_project / "conda.toml"
    lockfile = workspace_archive_project / "conda.lock"
    original_lock = lockfile.read_text(encoding="utf-8")
    monkeypatch.setattr(
        "conda_workspaces.resolver.resolve_all_environments",
        lambda config, platform: {"default": object()},
    )

    def render_and_change_manifest(*args: object, **kwargs: object) -> str:
        manifest.write_text(
            manifest.read_text(encoding="utf-8") + "\n# concurrent change\n",
            encoding="utf-8",
        )
        return "version: 1\nenvironments: {}\npackages: []\n"

    monkeypatch.setattr(
        "conda_workspaces.lockfile.render_lockfile",
        render_and_change_manifest,
    )
    output = tmp_path / "workspace.tar.gz"

    with pytest.raises(CondaWorkspacesError, match="manifest changed"):
        WorkspaceArchive.create(
            workspace=workspace_archive_project,
            output=output,
            lock=True,
        )

    assert lockfile.read_text(encoding="utf-8") == original_lock
    assert not output.exists()


@pytest.mark.parametrize("target", ["archive", "receipt", "lockfile"])
@pytest.mark.parametrize("mutation", ["rewrite", "replace"])
def test_workspace_archive_lock_captures_outputs_before_rendering(
    workspace_archive_project: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    target: str,
    mutation: str,
) -> None:
    output = tmp_path / "workspace.tar.gz"
    receipt = output.with_name(f"{output.name}.receipt.json")
    lockfile = workspace_archive_project / "conda.lock"
    selected = {
        "archive": output,
        "receipt": receipt,
        "lockfile": lockfile,
    }[target]
    selected.write_bytes(f"original {target}".encode())
    concurrent = f"concurrent {target}".encode()
    generated_lock = (
        f"version: 1\nenvironments:\n  default:\n    channels: []\n"
        f"    packages:\n      {conda_context.subdir}: []\npackages: []\n"
    )
    monkeypatch.setattr(
        "conda_workspaces.resolver.resolve_all_environments",
        lambda config, platform: {"default": object()},
    )

    def render_and_replace_output(*args: object, **kwargs: object) -> str:
        if mutation == "rewrite":
            selected.write_bytes(concurrent)
        else:
            replacement = selected.with_name(f"{selected.name}.replacement")
            replacement.write_bytes(concurrent)
            replacement.replace(selected)
        return generated_lock

    monkeypatch.setattr(
        "conda_workspaces.lockfile.render_lockfile",
        render_and_replace_output,
    )

    with pytest.raises((CondaWorkspacesError, ValueError), match="changed"):
        WorkspaceArchive.create(
            workspace=workspace_archive_project,
            output=output,
            lock=True,
            receipt=target == "receipt",
        )

    assert selected.read_bytes() == concurrent


def test_workspace_archive_reads_bundle_lock_under_publication_guard(
    lockfile_with_packages: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    held = False

    @contextmanager
    def record_guard(stream):
        nonlocal held
        held = True
        try:
            yield
        finally:
            held = False

    original_collect = archive_module.collect_bundle_packages

    def collect_under_guard(*args: object, **kwargs: object) -> list[Path]:
        assert held
        return original_collect(*args, **kwargs)

    monkeypatch.setattr("conda_workspaces.publication.lock", record_guard)
    monkeypatch.setattr(
        archive_module,
        "collect_bundle_packages",
        collect_under_guard,
    )
    cache_dir = lockfile_with_packages / "pkg_cache"

    with conda_context._override("_pkgs_dirs", (str(cache_dir),)):
        archive = WorkspaceArchive.create(
            workspace=lockfile_with_packages,
            output=tmp_path / "workspace.tar.gz",
            bundle=True,
        )

    assert archive.path.is_file()


def test_workspace_archive_reads_receipt_lock_under_publication_guard(
    workspace_archive_project: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    held = False

    @contextmanager
    def record_guard(stream):
        nonlocal held
        held = True
        try:
            yield
        finally:
            held = False

    original_load = archive_module.load_lockfile_data

    def load_under_guard(content: str | bytes) -> dict:
        assert held
        return original_load(content)

    monkeypatch.setattr("conda_workspaces.publication.lock", record_guard)
    monkeypatch.setattr(archive_module, "load_lockfile_data", load_under_guard)

    archive = WorkspaceArchive.create(
        workspace=workspace_archive_project,
        output=tmp_path / "workspace.tar.gz",
        receipt=True,
    )

    assert archive.receipt_path is not None
    assert archive.receipt_path.is_file()


def test_workspace_archive_receipt_uses_captured_manifest_and_lockfile(
    workspace_archive_project: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manifest = workspace_archive_project / "conda.toml"
    lockfile = workspace_archive_project / "conda.lock"
    output = tmp_path / "workspace.tar.gz"
    original_build = ArchiveReceipt.build_from_captured
    replaced = False

    def replace_inputs_before_receipt(**kwargs) -> ArchiveReceipt:
        nonlocal replaced
        manifest.write_text(
            manifest.read_text(encoding="utf-8").replace(
                "archive-api-test",
                "archive-api-replaced",
            ),
            encoding="utf-8",
        )
        lockfile.write_text(
            lockfile.read_text(encoding="utf-8") + "# replaced\n",
            encoding="utf-8",
        )
        replaced = True
        return original_build(**kwargs)

    monkeypatch.setattr(
        ArchiveReceipt,
        "build_from_captured",
        staticmethod(replace_inputs_before_receipt),
    )

    archive = WorkspaceArchive.create(
        workspace=workspace_archive_project,
        output=output,
        receipt=True,
    )

    assert replaced is True
    assert archive.receipt_path is not None
    receipt = ArchiveReceipt.load(archive.receipt_path)
    with open_tar(output) as tf:
        manifest_stream = tf.extractfile("conda.toml")
        lockfile_stream = tf.extractfile("conda.lock")
        assert manifest_stream is not None
        assert lockfile_stream is not None
        archived_manifest = manifest_stream.read()
        archived_lockfile = lockfile_stream.read()
    subjects = receipt.subject_digests
    assert subjects[output.name] == hashlib.sha256(output.read_bytes()).hexdigest()
    assert subjects["conda.toml"] == hashlib.sha256(archived_manifest).hexdigest()
    assert subjects["conda.lock"] == hashlib.sha256(archived_lockfile).hexdigest()
    assert subjects["conda.toml"] != hashlib.sha256(manifest.read_bytes()).hexdigest()
    assert subjects["conda.lock"] != hashlib.sha256(lockfile.read_bytes()).hexdigest()


@pytest.mark.parametrize("receipt", [False, True], ids=["archive", "receipt"])
def test_workspace_archive_rejects_post_publication_replacement(
    workspace_archive_project: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    receipt: bool,
) -> None:
    output = tmp_path / "workspace.tar.gz"
    receipt_path = ArchiveReceipt.default_path(output)
    original_create = archive_module.create_archive
    replaced = False

    def replace_after_create(*args, **kwargs) -> Path:
        nonlocal replaced
        result = original_create(*args, **kwargs)
        replacement = tmp_path / "replacement.tar.gz"
        replacement.write_bytes(b"replacement archive")
        os.replace(replacement, output)
        replaced = True
        return result

    monkeypatch.setattr(archive_module, "create_archive", replace_after_create)

    with pytest.raises(ArchiveError, match="Archive output changed"):
        WorkspaceArchive.create(
            workspace=workspace_archive_project,
            output=output,
            receipt=receipt,
        )

    assert replaced is True
    assert output.read_bytes() == b"replacement archive"
    assert not receipt_path.exists()


@pytest.mark.parametrize("race", ["rewrite", "replace"])
def test_workspace_archive_receipt_rejects_changed_archive_output(
    workspace_archive_project: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    race: str,
) -> None:
    output = tmp_path / "workspace.tar.gz"
    receipt_path = ArchiveReceipt.default_path(output)
    original_write = ArchiveReceipt.write

    def change_archive_after_write(
        self: ArchiveReceipt,
        path: Path,
        **kwargs: object,
    ) -> Path:
        result = original_write(self, path, **kwargs)
        if race == "rewrite":
            output.write_bytes(b"rewritten archive")
        else:
            replacement = tmp_path / "replacement.tar.gz"
            replacement.write_bytes(b"replacement archive")
            os.replace(replacement, output)
        return result

    monkeypatch.setattr(ArchiveReceipt, "write", change_archive_after_write)

    with pytest.raises(ArchiveError, match="Archive output changed"):
        WorkspaceArchive.create(
            workspace=workspace_archive_project,
            output=output,
            receipt=True,
        )

    if race == "replace":
        assert output.read_bytes() == b"replacement archive"
    else:
        assert not output.exists()
    assert not receipt_path.exists()


def test_workspace_archive_receipt_rejects_replacement_after_write(
    workspace_archive_project: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    output = tmp_path / "workspace.tar.gz"
    receipt_path = ArchiveReceipt.default_path(output)
    replacement_content = b'{"attacker": true}\n'
    original_write = ArchiveReceipt.write

    def replace_receipt_after_write(
        self: ArchiveReceipt,
        path: Path,
        **kwargs: object,
    ) -> Path:
        result = original_write(self, path, **kwargs)
        replacement = tmp_path / "replacement-receipt.json"
        replacement.write_bytes(replacement_content)
        os.replace(replacement, path)
        return result

    monkeypatch.setattr(ArchiveReceipt, "write", replace_receipt_after_write)

    with pytest.raises(ArchiveHashMismatchError):
        WorkspaceArchive.create(
            workspace=workspace_archive_project,
            output=output,
            receipt=True,
        )

    assert not output.exists()
    assert receipt_path.read_bytes() == replacement_content


def test_workspace_archive_receipt_failure_keeps_published_lock(
    workspace_archive_project: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lockfile = workspace_archive_project / "conda.lock"
    generated_lock = (
        f"version: 1\nenvironments:\n  default:\n    channels: []\n"
        f"    packages:\n      {conda_context.subdir}: []\npackages: []\n"
    )
    monkeypatch.setattr(
        "conda_workspaces.resolver.resolve_all_environments",
        lambda config, platform: {"default": object()},
    )
    monkeypatch.setattr(
        "conda_workspaces.lockfile.render_lockfile",
        lambda ctx, resolved_envs, **kwargs: generated_lock,
    )

    def fail_write(
        _self: ArchiveReceipt,
        _path: Path,
        **_kwargs: object,
    ) -> Path:
        raise RuntimeError("receipt failed")

    monkeypatch.setattr(
        ArchiveReceipt,
        "write",
        fail_write,
    )
    output = tmp_path / "workspace.tar.gz"
    receipt = output.with_name(f"{output.name}.receipt.json")

    with pytest.raises(RuntimeError, match="receipt failed"):
        WorkspaceArchive.create(
            workspace=workspace_archive_project,
            output=output,
            lock=True,
            receipt=True,
        )

    assert lockfile.read_text(encoding="utf-8") == generated_lock
    assert not output.exists()
    assert not receipt.exists()


@pytest.mark.parametrize("dry_run", [False, True], ids=["create", "dry-run"])
def test_workspace_archive_failure_keeps_only_published_lock(
    workspace_archive_project: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    snapshot_tree: SnapshotTree,
    dry_run: bool,
) -> None:
    lockfile = workspace_archive_project / "conda.lock"
    lockfile.unlink()
    outside = tmp_path / "outside.txt"
    outside.write_text("outside\n", encoding="utf-8")
    (workspace_archive_project / "outside-link").symlink_to(Path("..") / outside.name)
    generated_lock = f"""\
version: 1
environments:
  default:
    channels: []
    packages:
      {conda_context.subdir}: []
packages: []
"""
    monkeypatch.setattr(
        "conda_workspaces.resolver.resolve_all_environments",
        lambda config, platform: {"default": object()},
    )
    monkeypatch.setattr(
        "conda_workspaces.lockfile.render_lockfile",
        lambda ctx, resolved_envs, **kwargs: generated_lock,
    )
    output = tmp_path / "workspace.tar.gz"
    before = snapshot_tree(tmp_path)

    with pytest.raises(ArchivePathTraversalError):
        WorkspaceArchive.create(
            workspace=workspace_archive_project,
            output=output,
            lock=True,
            dry_run=dry_run,
        )

    after = snapshot_tree(tmp_path)
    if not dry_run:
        after.pop("workspace/conda.lock")
        after.pop("workspace/.conda/workspace.lock")
        after.pop("workspace/.conda")
    assert after == before
    if dry_run:
        assert not lockfile.exists()
    else:
        assert lockfile.read_text(encoding="utf-8") == generated_lock
    assert not output.exists()


def test_workspace_archive_extract_uses_receipt(
    workspace_archive_project: Path,
    tmp_path: Path,
) -> None:
    archive = WorkspaceArchive.create(
        workspace=workspace_archive_project,
        output=tmp_path / "workspace.tar.gz",
        receipt=True,
    )

    result = archive.extract(
        target=tmp_path / "extracted",
        require_sha256=True,
    )

    assert result.target == (tmp_path / "extracted").resolve()
    assert result.verified is True


def test_workspace_archive_extract_uses_one_immutable_snapshot(
    workspace_archive_project: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    archive = WorkspaceArchive.create(
        workspace=workspace_archive_project,
        output=tmp_path / "workspace.tar.gz",
        receipt=True,
    )
    expected_manifest = (workspace_archive_project / "conda.toml").read_bytes()
    replacement = tmp_path / "replacement.tar.gz"
    with tarfile.open(replacement, "w:gz") as tf:
        content = b"[workspace]\nname = 'replacement'\n"
        member = tarfile.TarInfo("conda.toml")
        member.size = len(content)
        tf.addfile(member, io.BytesIO(content))
    original_snapshot = WorkspaceArchive.snapshot_archive
    replaced = False

    def replace_after_snapshot(
        source: Path,
        destination: Path,
        *,
        allow_large_archive: bool = False,
    ) -> None:
        nonlocal replaced
        original_snapshot(source, destination, allow_large_archive=allow_large_archive)
        replacement.replace(source)
        replaced = True

    monkeypatch.setattr(
        WorkspaceArchive,
        "snapshot_archive",
        staticmethod(replace_after_snapshot),
    )
    target = tmp_path / "extracted"

    result = archive.extract(target=target)

    assert replaced is True
    assert result.verified is True
    assert (target / "conda.toml").read_bytes() == expected_manifest
    assert result.receipt_path == archive.receipt_path
    assert (result.target / "src" / "app.py").is_file()


def test_workspace_archive_snapshot_rejects_oversized_input(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = tmp_path / "archive.tar"
    source.write_bytes(b"12345")
    monkeypatch.setattr(archive_module, "MAX_ARCHIVE_RAW_BYTES", 4)

    with pytest.raises(ArchiveError, match="maximum size"):
        WorkspaceArchive.snapshot_archive(source, tmp_path / "snapshot.tar")


def test_workspace_archive_snapshot_checks_space_before_copy(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = tmp_path / "archive.tar"
    source.write_bytes(b"12345")
    before = {path.name for path in tmp_path.iterdir()}
    monkeypatch.setattr(
        archive_module.shutil,
        "disk_usage",
        lambda _path: SimpleNamespace(free=4),
    )

    with pytest.raises(ArchiveError, match="more free space"):
        WorkspaceArchive.snapshot_archive(source, tmp_path / "snapshot.tar")

    assert {path.name for path in tmp_path.iterdir()} == before


@pytest.mark.parametrize(
    ("allow_large_archive", "succeeds"),
    [(False, False), (True, True)],
    ids=["default-raw-limit", "trusted-opt-in"],
)
def test_workspace_archive_snapshot_requires_opt_in_above_default_raw_limit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    allow_large_archive: bool,
    succeeds: bool,
) -> None:
    source = tmp_path / "archive.tar"
    source.write_bytes(b"12345")
    destination = tmp_path / "snapshot.tar"
    monkeypatch.setattr(archive_module, "DEFAULT_ARCHIVE_EXTRACT_BYTES", 4)

    if succeeds:
        WorkspaceArchive.snapshot_archive(
            source, destination, allow_large_archive=allow_large_archive
        )
        assert destination.read_bytes() == source.read_bytes()
    else:
        with pytest.raises(ArchiveError, match="default extraction limit"):
            WorkspaceArchive.snapshot_archive(
                source, destination, allow_large_archive=allow_large_archive
            )
        assert not destination.exists()


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="FIFO requires POSIX")
def test_workspace_archive_snapshot_rejects_fifo_without_blocking(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = tmp_path / "archive.tar"
    os.mkfifo(source)
    original_open = os.open
    opened = False

    def require_nonblocking_open(
        path: str | bytes | os.PathLike[str] | os.PathLike[bytes],
        flags: int,
        mode: int = 0o777,
        *,
        dir_fd: int | None = None,
    ) -> int:
        nonlocal opened
        if Path(path).name == source.name and dir_fd is not None:
            opened = True
            assert flags & os.O_NONBLOCK
        return original_open(path, flags, mode, dir_fd=dir_fd)

    monkeypatch.setattr(archive_module.os, "open", require_nonblocking_open)

    with pytest.raises(ArchiveError, match="stable regular file"):
        WorkspaceArchive.snapshot_archive(source, tmp_path / "snapshot.tar")

    assert opened


def test_workspace_archive_snapshot_rejects_same_length_rewrite(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = tmp_path / "archive.tar"
    source.write_bytes(b"AAAA")
    original_lstat = Path.lstat
    replaced = False

    def rewrite_after_stat(self: Path):
        nonlocal replaced
        result = original_lstat(self)
        if self == source and not replaced:
            replaced = True
            source.write_bytes(b"BBBB")
            os.utime(
                source,
                ns=(result.st_atime_ns, result.st_mtime_ns + 1_000_000_000),
            )
        return result

    monkeypatch.setattr(Path, "lstat", rewrite_after_stat)

    with pytest.raises(ArchiveError, match="changed while reading|stable regular file"):
        WorkspaceArchive.snapshot_archive(source, tmp_path / "snapshot.tar")

    assert replaced is True


def test_workspace_archive_extract_verifies_receipt_before_inspection(
    workspace_archive_project: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    archive = WorkspaceArchive.create(
        workspace=workspace_archive_project,
        output=tmp_path / "workspace.tar.gz",
        receipt=True,
    )
    archive.path.write_bytes(archive.path.read_bytes() + b"tampered")

    def fail_inspection(path: Path) -> dict[str, object]:
        raise AssertionError(f"archive was inspected before verification: {path}")

    monkeypatch.setattr(archive_module, "inspect_archive", fail_inspection)

    with pytest.raises(ArchiveHashMismatchError):
        archive.extract(
            target=tmp_path / "extracted",
            require_sha256=True,
            dry_run=True,
        )


def test_workspace_archive_extract_rejects_existing_empty_target(
    workspace_archive_project: Path,
    tmp_path: Path,
) -> None:
    archive = WorkspaceArchive.create(
        workspace=workspace_archive_project,
        output=tmp_path / "workspace.tar.gz",
    )
    target = tmp_path / "extracted"
    target.mkdir(mode=0o700)
    os.utime(target, ns=(1_700_000_000_123_456_789, 1_700_000_001_987_654_321))
    expected = target.stat()
    with pytest.raises(ArchiveError, match="existing target"):
        archive.extract(target=target)

    actual = target.stat()
    assert actual.st_ino == expected.st_ino
    assert actual.st_uid == expected.st_uid
    assert actual.st_gid == expected.st_gid
    assert actual.st_mode == expected.st_mode
    assert actual.st_atime_ns == expected.st_atime_ns
    assert actual.st_mtime_ns == expected.st_mtime_ns
    assert not any(target.iterdir())


def test_workspace_archive_extract_rejects_concurrent_target_creation(
    workspace_archive_project: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    archive = WorkspaceArchive.create(
        workspace=workspace_archive_project,
        output=tmp_path / "workspace.tar.gz",
    )
    target = tmp_path / "extracted"
    original_rename = archive_module.rename_noreplace
    raced = False

    def create_target(*args, **kwargs):
        nonlocal raced
        if not raced:
            target.mkdir()
            raced = True
        return original_rename(*args, **kwargs)

    monkeypatch.setattr(archive_module, "rename_noreplace", create_target)

    with pytest.raises(ArchiveError, match="target changed"):
        archive.extract(target=target)

    assert raced is True
    assert not any(target.iterdir())


def test_workspace_archive_extract_rejects_target_swap(
    workspace_archive_project: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    archive = WorkspaceArchive.create(
        workspace=workspace_archive_project,
        output=tmp_path / "workspace.tar.gz",
    )
    target = tmp_path / "extracted"
    outside = tmp_path / "outside"
    outside.mkdir()
    extract = extract_archive

    def swap_target(
        archive_path: Path,
        staged: Path,
        *,
        allow_large_archive: bool = False,
    ) -> Path:
        result = extract(archive_path, staged, allow_large_archive=allow_large_archive)
        if target.exists():
            target.rmdir()
        target.symlink_to(outside, target_is_directory=True)
        return result

    monkeypatch.setattr("conda_workspaces.archive.extract_archive", swap_target)

    with pytest.raises(ArchiveError, match="target changed"):
        archive.extract(target=target)

    assert target.is_symlink()
    assert not any(outside.iterdir())


def test_workspace_archive_extract_anchors_target_parent_during_promotion(
    workspace_archive_project: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    if not paths_module.supports_anchored_directory_operations():
        pytest.skip("descriptor-relative directory operations are unavailable")
    archive = WorkspaceArchive.create(
        workspace=workspace_archive_project,
        output=tmp_path / "workspace.tar.gz",
    )
    parent = tmp_path / "target-parent"
    target = parent / "extracted"
    displaced = tmp_path / "displaced-target-parent"
    external_parent = tmp_path / "external-target-parent"
    external_parent.mkdir()
    original_rename = archive_module.rename_noreplace
    raced = False

    def replace_parent(*args, **kwargs):
        nonlocal raced
        destination = args[1]
        if Path(destination).name == target.name and not raced:
            raced = True
            parent.rename(displaced)
            parent.symlink_to(external_parent, target_is_directory=True)
        return original_rename(*args, **kwargs)

    monkeypatch.setattr(archive_module, "rename_noreplace", replace_parent)

    with pytest.raises(ArchiveError, match="target changed"):
        archive.extract(target=target)

    assert raced
    assert not (external_parent / target.name).exists()
    assert (displaced / target.name).is_dir()


def test_workspace_archive_extract_rejects_live_target_replacement(
    workspace_archive_project: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    archive = WorkspaceArchive.create(
        workspace=workspace_archive_project,
        output=tmp_path / "workspace.tar.gz",
    )
    target = tmp_path / "extracted"
    displaced = tmp_path / "published-extracted"
    original_rename = archive_module.rename_noreplace
    raced = False

    def replace_published_target(*args, **kwargs) -> None:
        nonlocal raced
        original_rename(*args, **kwargs)
        destination = args[1]
        if Path(destination).name == target.name and not raced:
            target.rename(displaced)
            target.mkdir()
            raced = True

    monkeypatch.setattr(archive_module, "rename_noreplace", replace_published_target)

    with pytest.raises(ArchiveError, match="target changed"):
        archive.extract(target=target)

    assert raced
    assert not any(target.iterdir())
    assert (displaced / "conda.toml").is_file()


def test_workspace_archive_receipt_refreshes_lockfile_cache(
    workspace_archive_project: Path,
    tmp_path: Path,
) -> None:
    WorkspaceArchive.create(
        workspace=workspace_archive_project,
        output=tmp_path / "first.tar.gz",
        receipt=True,
    )
    package_name = "demo-1.0-h0.conda"
    package_url = (
        f"https://conda.anaconda.org/conda-forge/{conda_context.subdir}/{package_name}"
    )
    (workspace_archive_project / "conda.lock").write_text(
        f"""\
version: 1
environments:
  default:
    channels:
      - url: https://conda.anaconda.org/conda-forge/
    packages:
      {conda_context.subdir}:
        - conda: {package_url}
packages:
  - conda: {package_url}
    sha256: {"a" * 64}
    name: demo
    version: "1.0"
    build: h0
    subdir: {conda_context.subdir}
    depends: []
""",
        encoding="utf-8",
    )

    archive = WorkspaceArchive.create(
        workspace=workspace_archive_project,
        output=tmp_path / "second.tar.gz",
        receipt=True,
    )
    result = archive.extract(
        target=tmp_path / "extracted",
        prime_cache=False,
    )

    assert result.verified is True
    assert package_name in (result.target / "conda.lock").read_text(encoding="utf-8")


@pytest.mark.parametrize(
    "explicit_cache",
    [False, True],
    ids=["configured-cache", "explicit-cache"],
)
def test_workspace_archive_extract_does_not_prime_package_cache(
    tmp_path: Path,
    receipt_bundled_archive_factory: Callable[
        [str, str, bytes, str | None], WorkspaceArchive
    ],
    explicit_cache: bool,
) -> None:
    archive = receipt_bundled_archive_factory(
        "untrusted",
        "python-1.0-h0.conda",
        b"untrusted package",
        None,
    )
    target = tmp_path / "extracted"
    package_cache = tmp_path / "package-cache"
    kwargs = {"package_cache": package_cache} if explicit_cache else {}

    PackageCacheData.clear()
    try:
        with conda_context._override("_pkgs_dirs", (str(package_cache),)):
            result = archive.extract(target=target, **kwargs)
    finally:
        PackageCacheData.clear()

    assert result.primed_packages == 0
    assert result.cache_priming_skipped is True
    assert not package_cache.exists()


@pytest.mark.parametrize(
    "explicit_cache",
    [False, True],
    ids=["configured-cache", "explicit-cache"],
)
def test_workspace_archive_extract_rejects_package_cache_priming(
    tmp_path: Path,
    receipt_bundled_archive_factory: Callable[
        [str, str, bytes, str | None], WorkspaceArchive
    ],
    explicit_cache: bool,
) -> None:
    archive = receipt_bundled_archive_factory(
        "untrusted",
        "python-1.0-h0.conda",
        b"untrusted package",
        None,
    )
    target = tmp_path / "extracted"
    package_cache = tmp_path / "package-cache"
    kwargs = {"package_cache": package_cache} if explicit_cache else {}

    PackageCacheData.clear()
    try:
        with conda_context._override("_pkgs_dirs", (str(package_cache),)):
            with pytest.raises(ArchiveError, match="Persistent package cache priming"):
                archive.extract(target=target, prime_cache=True, **kwargs)
    finally:
        PackageCacheData.clear()

    assert not target.exists()
    assert not package_cache.exists()


def test_workspace_archive_install_rejects_cache_stem_collisions_before_staging(
    tmp_path: Path,
    snapshot_tree: SnapshotTree,
) -> None:
    root = tmp_path / "collision-workspace"
    root.mkdir()
    (root / "conda.toml").write_text(
        f"""\
[workspace]
name = "collision"
channels = ["conda-forge"]
platforms = ["{conda_context.subdir}"]
""",
        encoding="utf-8",
    )
    packages = [
        ("demo-1.0-h0.conda", b"conda package"),
        ("demo-1.0-h0.tar.bz2", b"tar package"),
    ]
    package_records = []
    package_paths = []
    for filename, content in packages:
        url = (
            f"https://conda.anaconda.org/conda-forge/{conda_context.subdir}/{filename}"
        )
        package_records.append(
            f"""\
  - conda: {url}
    sha256: {hashlib.sha256(content).hexdigest()}
    name: demo
    version: "1.0"
    build: h0
    subdir: {conda_context.subdir}
    depends: []
"""
        )
        package_path = tmp_path / "source-cache" / filename
        package_path.parent.mkdir(exist_ok=True)
        package_path.write_bytes(content)
        package_paths.append(package_path)
    environment_records = "\n".join(
        f"        - conda: https://conda.anaconda.org/conda-forge/{conda_context.subdir}/{filename}"
        for filename, _ in packages
    )
    (root / "conda.lock").write_text(
        f"""\
version: 1
environments:
  default:
    channels:
      - url: https://conda.anaconda.org/conda-forge/
    packages:
      {conda_context.subdir}:
{environment_records}
packages:
{"".join(package_records)}""",
        encoding="utf-8",
    )
    archive_path = tmp_path / "collision.tar.gz"
    archive_config = ArchiveConfig()
    create_archive(
        root,
        archive_path,
        archive_config,
        bundle_packages=package_paths,
    )
    receipt_path = ArchiveReceipt.default_path(archive_path)
    ArchiveReceipt.build(
        root=root,
        archive_path=archive_path,
        archive_config=archive_config,
        manifest_path=root / "conda.toml",
        lockfile_path=root / "conda.lock",
        environment_prefixes={"default": ".conda/envs/default"},
        options={"bundle": True, "lock": False},
    ).write(receipt_path)
    archive = WorkspaceArchive(archive_path, receipt=receipt_path)
    before = snapshot_tree(tmp_path)

    with pytest.raises(ArchiveError, match="same extracted cache entry"):
        archive.install(target=tmp_path / "extracted", dry_run=True)

    assert snapshot_tree(tmp_path) == before


@pytest.mark.parametrize(
    ("race", "error", "match"),
    [
        pytest.param(
            "symlink",
            ArchiveError,
            "source",
            id="symlink-source",
        ),
        pytest.param(
            "content",
            ArchiveHashMismatchError,
            "Hash mismatch",
            id="changed-content",
        ),
        pytest.param(
            "fifo",
            ArchiveError,
            "source",
            id="fifo-source",
            marks=pytest.mark.skipif(
                not hasattr(os, "mkfifo"),
                reason="FIFO requires POSIX",
            ),
        ),
    ],
)
def test_workspace_archive_install_revalidates_cache_source_during_copy(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    installable_bundled_archive: WorkspaceArchive,
    race: str,
    error: type[ArchiveError],
    match: str,
) -> None:
    archive = installable_bundled_archive
    target = tmp_path / "extracted"
    outside = tmp_path / "outside-package"
    with open_tar(archive.path) as tar:
        package = tar.extractfile("packages/offline-demo-1.0-h0.tar.bz2")
        assert package is not None
        outside_content = package.read()
        outside.write_bytes(outside_content)
    original_open = archive_module.open_stable_regular_file
    raced = False

    @contextmanager
    def race_source_open(
        path: Path,
        *,
        label: str,
        maximum_bytes: int | None = None,
    ):
        nonlocal raced
        if label == "Bundled package source" and not raced:
            raced = True
            if race == "symlink":
                path.unlink()
                path.symlink_to(outside)
            elif race == "fifo":
                path.unlink()
                os.mkfifo(path)
            else:
                path.write_bytes(b"x" * path.stat().st_size)
        with original_open(
            path,
            label=label,
            maximum_bytes=maximum_bytes,
        ) as stream:
            yield stream

    monkeypatch.setattr(archive_module, "open_stable_regular_file", race_source_open)

    with pytest.raises(error, match=match):
        archive.install(target=target)

    assert raced
    assert not target.exists()
    assert outside.read_bytes() == outside_content


@pytest.mark.parametrize(
    ("runtime_prefix", "dest", "expected_staged_prefix", "expected_runtime_prefix"),
    [
        ("tmp-runtime", None, Path("direct-runtime"), None),
        (
            "/opt/runtime",
            "rootfs",
            Path("rootfs") / "opt" / "runtime",
            "/opt/runtime",
        ),
    ],
    ids=["direct-prefix", "staged-dest"],
)
def test_workspace_archive_install_uses_public_handler(
    workspace_archive_project: Path,
    tmp_path: Path,
    runtime_prefix: str,
    dest: str | None,
    expected_staged_prefix: Path,
    expected_runtime_prefix: str | None,
) -> None:
    archive = WorkspaceArchive.create(
        workspace=workspace_archive_project,
        output=tmp_path / "workspace.tar.gz",
    )
    calls: list[tuple[Path, str | None, Path | None, str | None]] = []

    def install_handler(
        workspace: Path,
        environment: str | None,
        install_prefix: Path | None,
        target_prefix_override: str | None,
    ) -> int:
        calls.append((workspace, environment, install_prefix, target_prefix_override))
        if install_prefix is not None:
            install_prefix.mkdir(parents=True, exist_ok=True)
            (install_prefix / "prefix.txt").write_text(
                str(install_prefix),
                encoding="utf-8",
            )
        return 0

    dest_path = tmp_path / dest if dest is not None else None
    prefix = (
        str(tmp_path / "direct-runtime")
        if runtime_prefix == "tmp-runtime"
        else runtime_prefix
    )
    result = archive.install(
        target=tmp_path / "extracted",
        environment="default",
        prefix=prefix,
        dest=dest_path,
        install_handler=install_handler,
    )

    resolved_install_prefix = tmp_path / expected_staged_prefix
    assert calls == [
        (
            (tmp_path / "extracted").resolve(),
            "default",
            resolved_install_prefix,
            expected_runtime_prefix,
        )
    ]
    assert result.return_code == 0
    assert result.install_prefix == resolved_install_prefix
    assert result.runtime_prefix == expected_runtime_prefix
    if expected_runtime_prefix is None:
        assert result.prefix_reference_matches == ()
    else:
        assert result.prefix_reference_matches == (
            resolved_install_prefix / "prefix.txt",
        )


@pytest.mark.parametrize("always_softlink", [False, True])
def test_workspace_archive_installs_bundle_from_empty_cache_offline(
    installable_bundled_archive: WorkspaceArchive,
    tmp_path: Path,
    always_softlink: bool,
) -> None:
    cache = tmp_path / "configured-cache"
    target = tmp_path / "workspace"
    private_caches: list[Path] = []

    def install_from_private_cache(
        workspace: Path,
        environment: str | None,
        prefix: Path | None,
        target_prefix_override: str | None,
    ) -> int:
        private_caches.append(Path(conda_context.pkgs_dirs[0]))
        assert conda_context.always_copy is True
        return WorkspaceArchive.install_from_lockfile(
            workspace,
            environment,
            prefix,
            target_prefix_override,
        )

    PackageCacheData.clear()
    try:
        with (
            conda_context._override("_pkgs_dirs", (str(cache),)),
            conda_context._override("offline", True),
            conda_context._override("always_softlink", always_softlink),
        ):
            result = installable_bundled_archive.install(
                target=target,
                package_cache=cache,
                install_handler=install_from_private_cache,
            )
    finally:
        PackageCacheData.clear()

    assert result.return_code == 0
    assert result.primed_packages == 1
    assert len(private_caches) == 1
    assert private_caches[0] != cache
    assert not private_caches[0].exists()
    assert not cache.exists()
    assert (
        target / ".conda" / "envs" / "default" / "share" / "offline-demo.txt"
    ).read_text(encoding="utf-8") == "installed offline\n"


def test_workspace_archive_install_checks_private_cache_space_before_copy(
    installable_bundled_archive: WorkspaceArchive,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    original_disk_usage = archive_module.shutil.disk_usage
    original_open = archive_module.open_stable_regular_file
    source_opened = False

    def limited_cache_space(path: Path):
        if "conda-workspaces-pkgs-" in path.name:
            return SimpleNamespace(free=1)
        return original_disk_usage(path)

    @contextmanager
    def record_source_open(
        path: Path,
        *,
        label: str,
        maximum_bytes: int | None = None,
    ):
        nonlocal source_opened
        if label == "Bundled package source":
            source_opened = True
        with original_open(path, label=label, maximum_bytes=maximum_bytes) as stream:
            yield stream

    monkeypatch.setattr(archive_module.shutil, "disk_usage", limited_cache_space)
    monkeypatch.setattr(archive_module, "open_stable_regular_file", record_source_open)
    target = tmp_path / "extracted"

    with pytest.raises(ArchiveError, match="more free space"):
        installable_bundled_archive.install(target=target)

    assert source_opened is False
    assert not target.exists()


@pytest.mark.parametrize("dry_run", [False, True], ids=["install", "preview"])
def test_workspace_archive_install_preflights_cache_entries(
    installable_bundled_archive: WorkspaceArchive,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    dry_run: bool,
) -> None:
    monkeypatch.setattr(
        archive_module.shutil,
        "disk_usage",
        lambda _path: SimpleNamespace(free=10**12),
    )

    def available_entries(path: Path) -> SimpleNamespace:
        name = Path(path).name
        low_cache = (
            name.startswith("conda-workspaces-")
            and not name.startswith("conda-workspaces-pkgs-")
            if dry_run
            else name.startswith("conda-workspaces-pkgs-")
        )
        return SimpleNamespace(f_files=10, f_favail=1 if low_cache else 10)

    monkeypatch.setattr(archive_module.os, "statvfs", available_entries, raising=False)
    target = tmp_path / "extracted"

    with pytest.raises(ArchiveError, match="free filesystem entries"):
        installable_bundled_archive.install(target=target, dry_run=dry_run)

    assert not target.exists()


@pytest.mark.parametrize("dry_run", [False, True], ids=["install", "preview"])
def test_workspace_archive_install_rejects_package_growth_after_space_check(
    installable_bundled_archive: WorkspaceArchive,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    dry_run: bool,
) -> None:
    original_open = archive_module.open_stable_regular_file
    changed = False

    @contextmanager
    def grow_package_before_open(
        path: Path,
        *,
        label: str,
        maximum_bytes: int | None = None,
    ):
        nonlocal changed
        if label == "Bundled package source" and not changed:
            path.write_bytes(path.read_bytes() + b"extra")
            changed = True
        with original_open(path, label=label, maximum_bytes=maximum_bytes) as stream:
            yield stream

    if dry_run:

        def reject_link(_source: Path, _target: Path) -> None:
            raise OSError("hard links unavailable")

        monkeypatch.setattr(archive_module.os, "link", reject_link)
    monkeypatch.setattr(
        archive_module, "open_stable_regular_file", grow_package_before_open
    )
    target = tmp_path / "extracted"

    with pytest.raises(ArchiveError, match="maximum size"):
        installable_bundled_archive.install(target=target, dry_run=dry_run)

    assert changed is True
    assert not target.exists()


def test_workspace_archive_install_rejects_cache_archive_changed_during_preflight(
    installable_bundled_archive: WorkspaceArchive,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    import conda_workspaces.lockfile as lockfile_module

    cache = tmp_path / "package-cache"
    target = tmp_path / "workspace"
    handler_calls: list[Path] = []

    def change_cached_package(*_args: object, **_kwargs: object) -> None:
        package = Path(conda_context.pkgs_dirs[0]) / "offline-demo-1.0-h0.tar.bz2"
        content = package.read_bytes()
        package.write_bytes(b"x" * len(content))

    monkeypatch.setattr(
        lockfile_module,
        "install_from_lockfile",
        change_cached_package,
    )

    with pytest.raises(ArchiveHashMismatchError):
        installable_bundled_archive.install(
            target=target,
            package_cache=cache,
            install_handler=lambda workspace, *_: handler_calls.append(workspace) or 0,
        )

    assert handler_calls == []
    assert not target.exists()


def test_workspace_archive_install_validates_manifest_before_public_handler(
    workspace_archive_project: Path,
    tmp_path: Path,
    snapshot_tree: SnapshotTree,
) -> None:
    (workspace_archive_project / "pixi.toml").write_text(
        "[workspace]\nname = 'ambiguous'\n",
        encoding="utf-8",
    )
    archive = WorkspaceArchive.create(
        workspace=workspace_archive_project,
        output=tmp_path / "workspace.tar.gz",
    )
    calls: list[Path] = []
    before = snapshot_tree(tmp_path)

    with pytest.raises(ArchiveError, match="multiple workspace manifests"):
        archive.install(
            target=tmp_path / "extracted",
            install_handler=lambda workspace, *_: calls.append(workspace) or 0,
            dry_run=True,
        )

    assert calls == []
    assert snapshot_tree(tmp_path) == before


@pytest.mark.parametrize(
    ("root_manifests", "expected"),
    [
        ({"conda.toml": "not a workspace\n"}, "no valid workspace manifest"),
        (
            {
                "conda.toml": "[workspace]\nname = 'conda'\n",
                "pixi.toml": "[workspace]\nname = 'pixi'\n",
            },
            "multiple workspace manifests",
        ),
    ],
    ids=["invalid-root", "ambiguous-root"],
)
def test_resolve_extracted_manifest_stays_at_archive_root(
    tmp_path: Path,
    root_manifests: dict[str, str],
    expected: str,
) -> None:
    (tmp_path / "conda.toml").write_text(
        "[workspace]\nname = 'parent'\n",
        encoding="utf-8",
    )
    extracted = tmp_path / "extracted"
    extracted.mkdir()
    for filename, content in root_manifests.items():
        (extracted / filename).write_text(content, encoding="utf-8")

    with pytest.raises(ArchiveError, match=expected):
        WorkspaceArchive.resolve_extracted_manifest(extracted)


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"prefix": "/opt/runtime"}, "--prefix requires an explicit environment"),
        (
            {"environment": "default", "prefix": "relative/runtime"},
            "--prefix must be an absolute path",
        ),
        (
            {"environment": "default", "dest": "rootfs"},
            "--dest requires --prefix",
        ),
    ],
    ids=["prefix-without-env", "relative-prefix", "dest-without-prefix"],
)
def test_workspace_archive_install_rejects_invalid_prefix_options(
    workspace_archive_project: Path,
    tmp_path: Path,
    kwargs: dict[str, str],
    message: str,
) -> None:
    archive = WorkspaceArchive.create(
        workspace=workspace_archive_project,
        output=tmp_path / "workspace.tar.gz",
    )

    with pytest.raises(ArchiveError, match=message):
        archive.install(target=tmp_path / "extracted", **kwargs)


def test_workspace_archive_install_rejects_symlinked_dest(
    workspace_archive_project: Path,
    tmp_path: Path,
) -> None:
    archive = WorkspaceArchive.create(
        workspace=workspace_archive_project,
        output=tmp_path / "workspace.tar.gz",
    )
    external = tmp_path / "external"
    external.mkdir()
    dest = tmp_path / "dest"
    dest.symlink_to(external, target_is_directory=True)

    with pytest.raises(ArchiveError, match="--dest cannot be a symbolic link"):
        archive.install(
            target=tmp_path / "extracted",
            environment="default",
            prefix="/opt/runtime",
            dest=dest,
            dry_run=True,
        )

    assert not any(external.iterdir())


def test_archive_roundtrip(git_project: Path, tmp_path: Path) -> None:
    """Full round-trip: create archive, extract, verify contents match."""
    config = ArchiveConfig()
    archive_path = tmp_path / "roundtrip.tar.gz"
    create_archive(git_project, archive_path, config)

    target = tmp_path / "extracted"
    extract_archive(archive_path, target)

    assert (target / "conda.toml").read_text() == (
        git_project / "conda.toml"
    ).read_text()
    assert (target / "conda.lock").read_text() == (
        git_project / "conda.lock"
    ).read_text()
    assert (target / "src" / "main.py").read_text() == (
        git_project / "src" / "main.py"
    ).read_text()

    assert not (target / ".env").exists()
    assert not (target / "data").exists()


@pytest.mark.parametrize(
    "file_type",
    [
        tarfile.CHRTYPE,
        tarfile.BLKTYPE,
        tarfile.FIFOTYPE,
    ],
    ids=["char-device", "block-device", "fifo"],
)
def test_validate_tar_member_rejects_special_file_types(
    tmp_path: Path, file_type: bytes
) -> None:
    member = tarfile.TarInfo(name="evil_device")
    member.type = file_type
    with pytest.raises(ArchivePathTraversalError):
        validate_tar_member(member, tmp_path)


def test_validate_tar_member_allows_regular_types(tmp_path: Path) -> None:
    for file_type in ALLOWED_TAR_TYPES:
        member = tarfile.TarInfo(name="normal_file")
        member.type = file_type
        if file_type in {tarfile.LNKTYPE, tarfile.SYMTYPE}:
            member.linkname = "normal_target"
        validate_tar_member(member, tmp_path)


def test_verify_package_hashes_rejects_missing_hash(tmp_path: Path) -> None:
    pkg = tmp_path / "nohash-1.0-h000.conda"
    pkg.write_bytes(b"data")

    lockfile_content = """\
version: 1
environments:
  default:
    channels:
      - url: https://conda.anaconda.org/conda-forge/
    packages:
      linux-64:
        - conda: https://conda.anaconda.org/conda-forge/linux-64/nohash-1.0-h000.conda
packages:
  - conda: https://conda.anaconda.org/conda-forge/linux-64/nohash-1.0-h000.conda
    name: nohash
    version: "1.0"
    build: h000
    subdir: linux-64
    depends: []
"""
    lockfile = tmp_path / "conda.lock"
    lockfile.write_text(lockfile_content, encoding="utf-8")

    with pytest.raises(ArchiveError, match="Cannot verify bundled package"):
        verify_package_hashes([pkg], lockfile)


@pytest.mark.parametrize(
    ("url", "filename"),
    [
        (
            "https://example.com/linux-64/pkg-1.0-h0.conda?token=abc",
            "pkg-1.0-h0.conda",
        ),
        ("https://example.com/linux-64/pkg-1.0-h0.tar.bz2", "pkg-1.0-h0.tar.bz2"),
    ],
    ids=["conda-with-query", "tar-bz2"],
)
def test_url_to_filename(url: str, filename: str) -> None:
    assert url_to_filename(url) == filename


def test_url_to_filename_rejects_non_package_url() -> None:
    with pytest.raises(ArchiveError, match="Cannot determine"):
        url_to_filename("https://example.com/linux-64/repodata.json")


def test_url_to_filename_error_redacts_embedded_and_relative_credentials() -> None:
    value = (
        "download https://user:ABSOLUTE-LEAK@packages.example.test/repodata.json "
        "from t/RELATIVE-LEAK/private"
    )

    with pytest.raises(ArchiveError) as caught:
        url_to_filename(value)

    message = str(caught.value)
    assert "ABSOLUTE-LEAK" not in message
    assert "RELATIVE-LEAK" not in message


@pytest.fixture
def https_archive_server(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> Iterator[tuple[HTTPServer, Path]]:
    ca = trustme.CA()
    server_context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ca.issue_cert("localhost").configure_cert(server_context)
    ca_path = tmp_path / "ca.pem"
    ca.cert_pem.write_to_path(ca_path)

    # Conda captures ssl_verify when it creates a cached session.
    monkeypatch.setattr(CondaSession._thread_local, "sessions", {}, raising=False)
    archive_module.get_session.cache_clear()
    for variable in ("REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE"):
        monkeypatch.delenv(variable, raising=False)
    try:
        with HTTPServer(ssl_context=server_context) as server:
            yield server, ca_path
    finally:
        for session in CondaSession._thread_local.sessions.values():
            session.close()
        archive_module.get_session.cache_clear()


@pytest.mark.parametrize("trusted", [False, True], ids=["untrusted", "configured-ca"])
def test_remote_archive_https_uses_conda_certificate_verification(
    https_archive_server: tuple[HTTPServer, Path],
    downloadable_archive: WorkspaceArchive,
    trusted: bool,
    tmp_path: Path,
) -> None:
    server, ca_path = https_archive_server
    server.expect_request("/example.tar.gz").respond_with_data(
        downloadable_archive.path.read_bytes()
    )
    assert downloadable_archive.receipt_path is not None
    server.expect_request("/example.tar.gz.receipt.json").respond_with_data(
        downloadable_archive.receipt_path.read_bytes()
    )
    source = server.url_for("/example.tar.gz")
    target = tmp_path / "restored"
    with (
        conda_context._override("ssl_verify", str(ca_path) if trusted else True),
        conda_context._override("remote_max_retries", 0),
    ):
        if not trusted:
            with pytest.raises(ArchiveError, match="Could not download"):
                with WorkspaceArchive.open_source(source, receipt=True):
                    pytest.fail("An untrusted HTTPS certificate was accepted")
            assert not server.log
            assert not target.exists()
        else:
            with WorkspaceArchive.open_source(source, receipt=True) as archive:
                assert archive.extract(target=target).verified
            assert (target / "app.py").read_text() == 'print("hello")\n'
            assert len(server.log) == 2


@pytest.mark.parametrize("receipt_kind", ["none", "sibling", "local", "remote"])
@pytest.mark.parametrize("dry_run", [False, True], ids=["extract", "dry-run"])
def test_open_remote_archive_preserves_verification_and_cleans_downloads(
    httpserver: HTTPServer,
    downloadable_archive: WorkspaceArchive,
    receipt_kind: str,
    dry_run: bool,
    tmp_path: Path,
) -> None:
    assert downloadable_archive.receipt_path is not None
    httpserver.expect_request("/example.tar.gz").respond_with_data(
        downloadable_archive.path.read_bytes()
    )
    httpserver.expect_request("/example.tar.gz.receipt.json").respond_with_data(
        downloadable_archive.receipt_path.read_bytes()
    )
    source = httpserver.url_for("/example.tar.gz")
    receipt = {
        "none": None,
        "sibling": True,
        "local": downloadable_archive.receipt_path,
        "remote": source + ".receipt.json",
    }[receipt_kind]
    target = tmp_path / "restored"
    with WorkspaceArchive.open_source(source, receipt=receipt) as archive:
        temporary = archive.path.parent
        assert archive.path.name == "example.tar.gz"
        result = archive.extract(target=target, dry_run=dry_run)
        assert result.verified is (receipt_kind != "none")
        assert target.exists() is not dry_run
        if not dry_run:
            assert (target / "app.py").read_text() == 'print("hello")\n'
    assert not temporary.exists()
    assert len(httpserver.log) == (2 if receipt_kind in {"sibling", "remote"} else 1)


@pytest.mark.parametrize("receipt_failure", ["missing", "invalid", "mismatch"])
def test_remote_receipt_failure_never_publishes_target(
    httpserver: HTTPServer,
    downloadable_archive: WorkspaceArchive,
    receipt_failure: str,
    tmp_path: Path,
) -> None:
    assert downloadable_archive.receipt_path is not None
    httpserver.expect_request("/example.tar.gz").respond_with_data(
        downloadable_archive.path.read_bytes()
    )
    if receipt_failure != "missing":
        content = downloadable_archive.receipt_path.read_bytes()
        if receipt_failure == "invalid":
            content = b"not json"
        else:
            data = json.loads(content)
            data["subject"][0]["digest"]["sha256"] = "0" * 64
            content = json.dumps(data).encode()
        httpserver.expect_request("/example.tar.gz.receipt.json").respond_with_data(
            content
        )
    else:
        httpserver.expect_request("/example.tar.gz.receipt.json").respond_with_data(
            status=404
        )
    target = tmp_path / "restored"
    with pytest.raises(ArchiveError):
        with WorkspaceArchive.open_source(
            httpserver.url_for("/example.tar.gz"), receipt=True
        ) as archive:
            archive.extract(target=target)
    assert not target.exists()


@pytest.mark.parametrize("declared_length", ["1024", ""], ids=["declared", "streamed"])
@pytest.mark.parametrize("kind", ["archive", "receipt"])
def test_remote_downloads_enforce_byte_limits(
    httpserver: HTTPServer,
    downloadable_archive: WorkspaceArchive,
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
    declared_length: str,
) -> None:
    import conda_workspaces.receipts as receipts_module

    route = "/example.tar.gz"
    if kind == "archive":
        monkeypatch.setattr(archive_module, "DEFAULT_ARCHIVE_EXTRACT_BYTES", 64)
    else:
        monkeypatch.setattr(receipts_module, "MAX_RECEIPT_BYTES", 64)
        httpserver.expect_request(route).respond_with_data(
            downloadable_archive.path.read_bytes()
        )
        route += ".receipt.json"
    response = Response(iter([b"x" * 1024]))
    if declared_length:
        response.headers["Content-Length"] = declared_length
    httpserver.expect_request(route).respond_with_response(response)
    with pytest.raises(ArchiveError, match="limit"):
        with WorkspaceArchive.open_source(
            httpserver.url_for("/example.tar.gz"), receipt=kind == "receipt"
        ):
            pytest.fail("Oversized download was accepted")


@pytest.mark.parametrize("suffix", ["?signature=secret", "#fragment"])
def test_remote_sibling_receipt_rejects_ambiguous_url_before_download(
    httpserver: HTTPServer,
    suffix: str,
) -> None:
    with pytest.raises(ArchiveError, match="explicit"):
        with WorkspaceArchive.open_source(
            httpserver.url_for("/example.tar.gz") + suffix, receipt=True
        ):
            pytest.fail("Ambiguous sibling location accepted")
    assert httpserver.log == []


@pytest.mark.parametrize(
    "name",
    ["%2e%2e%2fexample.tar.gz", "%5cexample.tar.gz", "CON.tar.gz", "", "download"],
)
def test_remote_archive_rejects_unsafe_or_unknown_name(
    httpserver: HTTPServer,
    name: str,
) -> None:
    with pytest.raises(ArchiveError):
        with WorkspaceArchive.open_source(httpserver.url_for("/" + name)):
            pytest.fail("Unsafe download name accepted")
    assert httpserver.log == []


@pytest.mark.parametrize("failure", ["status", "truncated", "truncated-identity"])
def test_remote_download_errors_redact_credentials_and_query(
    httpserver: HTTPServer,
    failure: str,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = "/t/path-secret/example.tar.gz"
    response = (
        Response(b"secret response", status=403)
        if failure == "status"
        else Response(iter([b"short"]), headers={"Content-Length": "100"})
    )
    if failure == "truncated-identity":
        response.headers["Content-Encoding"] = "identity"
    httpserver.expect_request(
        path, query_string="signature=query-secret"
    ).respond_with_response(response)
    source = httpserver.url_for(path + "?signature=query-secret").replace(
        "http://", "http://fake-user:password-secret@"
    )

    def allow_short_response(response: HTTPResponse, **kwargs: object) -> HTTPResponse:
        # urllib3 1.26 leaves length enforcement to the caller.
        response.raw.enforce_content_length = False
        return response

    session = archive_module.get_session(source)
    monkeypatch.setitem(session.hooks, "response", [allow_short_response])
    # Server access logs contain the test credentials, unlike client diagnostics.
    caplog.set_level(logging.CRITICAL, logger="werkzeug")
    with caplog.at_level(logging.DEBUG):
        with pytest.raises(ArchiveError) as error:
            with WorkspaceArchive.open_source(source):
                pytest.fail("Failed download accepted")
    diagnostic = str(error.value) + caplog.text
    assert "query-secret" not in diagnostic
    assert "path-secret" not in diagnostic
    assert "password-secret" not in diagnostic
    assert "fake-user" not in diagnostic
    assert "example.tar.gz" in str(error.value)


def test_remote_redirect_drops_source_credentials_and_does_not_read_redirect_body(
    httpserver: HTTPServer,
    downloadable_archive: WorkspaceArchive,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from conda.gateways.connection.session import get_session

    with HTTPServer() as destination:
        httpserver.expect_request("/example.tar.gz").respond_with_response(
            Response(
                iter([]),
                status=302,
                headers={
                    "Location": destination.url_for("/other.tar.gz"),
                    "Content-Length": str(2**30),
                },
            )
        )
        destination.expect_request("/other.tar.gz").respond_with_data(
            downloadable_archive.path.read_bytes()
        )
        source = httpserver.url_for("/example.tar.gz").replace(
            "http://", "http://user:secret@"
        )
        session = get_session(source)
        monkeypatch.setitem(session.headers, "X-API-Key", "source-secret")
        with WorkspaceArchive.open_source(source) as archive:
            assert archive.path.read_bytes() == downloadable_archive.path.read_bytes()
            assert archive.path.name == "example.tar.gz"
        assert httpserver.log[0][0].headers["X-API-Key"] == "source-secret"
        assert "Authorization" not in destination.log[0][0].headers
        assert "X-API-Key" not in destination.log[0][0].headers


@pytest.mark.parametrize("scheme", ["file", "ftp"])
def test_remote_archive_rejects_redirect_to_other_protocol(
    httpserver: HTTPServer,
    downloadable_archive: WorkspaceArchive,
    scheme: str,
) -> None:
    destination = (
        downloadable_archive.path.as_uri()
        if scheme == "file"
        else "ftp://example.invalid/example.tar.gz"
    )
    httpserver.expect_request("/example.tar.gz").respond_with_data(
        status=302, headers={"Location": destination}
    )
    with pytest.raises(ArchiveError, match="HTTP"):
        with WorkspaceArchive.open_source(httpserver.url_for("/example.tar.gz")):
            pytest.fail("A non-HTTP redirect was followed")


def test_remote_archive_offline_mode_makes_no_request(
    httpserver: HTTPServer,
) -> None:
    with conda_context._override("offline", True):
        with pytest.raises(ArchiveError, match="offline"):
            with WorkspaceArchive.open_source(httpserver.url_for("/example.tar.gz")):
                pytest.fail("Offline download accepted")
    assert httpserver.log == []


def test_remote_download_rejects_unbounded_http_content_encoding(
    httpserver: HTTPServer,
    tmp_path: Path,
) -> None:
    httpserver.expect_request("/example.tar.gz").respond_with_response(
        Response(
            iter([gzip.compress(b"ok") + gzip.compress(b"") * 100]),
            headers={"Content-Encoding": "gzip"},
        )
    )
    with pytest.raises(ArchiveError, match="encoding"):
        WorkspaceArchive.download_source(
            httpserver.url_for("/example.tar.gz"),
            tmp_path / "download",
            maximum_bytes=64,
        )


def test_remote_download_redacts_authentication_plugin_errors(
    httpserver: HTTPServer,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    class FailingAuth(AuthBase):
        def __call__(self, request: PreparedRequest) -> PreparedRequest:
            raise CondaError(f"Authentication failed: {request.url}")

    source = httpserver.url_for("/example.tar.gz?signature=query-secret").replace(
        "http://", "http://fake-user:password-secret@"
    )
    session = archive_module.get_session(source)
    monkeypatch.setattr(session, "auth", FailingAuth())
    with pytest.raises(ArchiveError) as error:
        WorkspaceArchive.download_source(
            source, tmp_path / "download", maximum_bytes=64
        )
    assert "query-secret" not in str(error.value)
    assert "password-secret" not in str(error.value)
    assert "fake-user" not in str(error.value)
    assert "example.tar.gz" in str(error.value)
    assert not httpserver.log


@pytest.mark.parametrize(
    "source",
    [
        "C://archives/example.tar.gz",
        "c://archives/example.tar.gz",
        "C:/archives/example.tar.gz",
        r"C:\archives\example.tar.gz",
        "//server/share/example.tar.gz",
        r"\\server\share\example.tar.gz",
        "/archives/https://example.tar.gz",
    ],
    ids=[
        "drive-upper",
        "drive-lower",
        "drive-slash",
        "drive-backslash",
        "unc-slash",
        "unc-backslash",
        "posix",
    ],
)
def test_open_source_preserves_local_path_spellings(source: str) -> None:
    receipt = source + ".receipt.json"
    with WorkspaceArchive.open_source(source, receipt=receipt) as archive:
        assert archive.path == Path(source).expanduser().absolute()
        assert archive.receipt == receipt
    assert WorkspaceArchive.source_label(source) == source
    assert WorkspaceArchive.source_label(receipt) == receipt


@pytest.mark.parametrize("host", ["example.org:bad", "[bad]", ""])
def test_open_source_rejects_malformed_urls_without_exposing_credentials(
    host: str,
) -> None:
    source = (
        f"https://fake-user:password-secret@{host}/example.tar.gz"
        "?signature=query-secret"
    )
    with pytest.raises(ArchiveError) as error:
        with WorkspaceArchive.open_source(source):
            pytest.fail("A malformed URL was accepted")
    diagnostic = str(error.value) + WorkspaceArchive.source_label(source)
    assert "fake-user" not in diagnostic
    assert "password-secret" not in diagnostic
    assert "query-secret" not in diagnostic


@pytest.mark.parametrize("status_code", [413, 429, 500, 503])
def test_remote_status_errors_do_not_read_bodies_or_change_shared_retries(
    httpserver: HTTPServer,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    status_code: int,
) -> None:
    httpserver.expect_request("/example.tar.gz").respond_with_data(
        b"x" * 1024 * 1024, status=status_code
    )
    source = httpserver.url_for("/example.tar.gz")
    shared = archive_module.get_session(source)
    original_adapter = shared.get_adapter(source)
    policy = original_adapter.max_retries.new(total=1, backoff_factor=0)
    monkeypatch.setattr(original_adapter, "max_retries", policy)
    body_reads: list[int] = []
    original_read = RawHTTPResponse.read

    def record_read(
        response: RawHTTPResponse,
        amt: int | None = None,
        decode_content: bool | None = None,
        cache_content: bool = False,
    ) -> bytes:
        data = original_read(response, amt, decode_content, cache_content)
        if response.status == status_code:
            body_reads.append(len(data))
        return data

    monkeypatch.setattr(RawHTTPResponse, "read", record_read)
    downloaded = tmp_path / "download"
    with pytest.raises(ArchiveError, match=f"HTTP {status_code}"):
        WorkspaceArchive.download_source(source, downloaded, maximum_bytes=64)
    assert body_reads == []
    assert len(httpserver.log) == 1
    assert not downloaded.exists()
    assert shared.get_adapter(source) is original_adapter
    assert original_adapter.max_retries is policy


@pytest.mark.parametrize("redirect_kind", ["local-file", "cross-origin"])
def test_remote_proxy_authentication_preserves_redirect_checks(
    httpserver: HTTPServer,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    redirect_kind: str,
) -> None:
    local = tmp_path / "local.tar.gz"
    local.write_bytes(b"local file must not be downloaded")
    destination = (
        local.as_uri()
        if redirect_kind == "local-file"
        else "http://other.example.invalid/download.tar.gz"
    )
    httpserver.expect_oneshot_request("/example.tar.gz").respond_with_data(status=407)
    httpserver.expect_request("/example.tar.gz").respond_with_data(
        status=302, headers={"Location": destination}
    )
    httpserver.expect_request("/download.tar.gz").respond_with_data(b"ok")
    source = "http://download.example.invalid/example.tar.gz"
    session = archive_module.get_session(source)
    monkeypatch.setitem(session.proxies, "http", httpserver.url_for("/"))
    monkeypatch.setitem(session.headers, "X-API-Key", "source-secret")
    monkeypatch.setattr(session, "trust_env", False)

    def proxy_credentials(scheme: str) -> tuple[str, str]:
        assert scheme == "http"
        return "test-user", "test-password"

    monkeypatch.setattr(
        conda_session_module, "get_proxy_username_and_pass", proxy_credentials
    )
    downloaded = tmp_path / "download"
    if redirect_kind == "local-file":
        with pytest.raises(ArchiveError, match="HTTP"):
            WorkspaceArchive.download_source(source, downloaded, maximum_bytes=64)
        assert not downloaded.exists()
        assert len(httpserver.log) == 2
    else:
        WorkspaceArchive.download_source(source, downloaded, maximum_bytes=64)
        assert downloaded.read_bytes() == b"ok"
        assert len(httpserver.log) == 3
        assert "X-API-Key" not in httpserver.log[-1][0].headers
    assert httpserver.log[0][0].headers["X-API-Key"] == "source-secret"
    assert "Proxy-Authorization" in httpserver.log[1][0].headers
