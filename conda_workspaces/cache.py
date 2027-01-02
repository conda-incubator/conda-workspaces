"""Task output caching using file fingerprints.

Cache entries are stored in a platform-appropriate directory via
``platformdirs``. Each task base directory gets a subdirectory keyed
by a hash of its path. This is the manifest directory, or the invocation
directory when only user tasks are available. Within that, each task has
a JSON file containing fingerprints of its inputs and outputs.

SHA-256 digests are the file identity.
"""

from __future__ import annotations

import glob
import hashlib
import json
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import quote

from platformdirs import user_cache_dir

if TYPE_CHECKING:
    from typing import Any


def _cache_root() -> Path:
    """Return the platform-appropriate root cache directory."""
    return Path(user_cache_dir("conda-workspaces"))


def _task_cache_dir(task_base_dir: Path) -> Path:
    """Return the cache directory for a task base directory, creating it if needed."""
    key = hashlib.sha256(str(task_base_dir.resolve()).encode()).hexdigest()[:16]
    d = _cache_root() / key
    d.mkdir(parents=True, exist_ok=True)
    return d


def _cache_file(task_base_dir: Path, task_name: str) -> Path:
    """Return the JSON cache file path for a specific task."""
    return _task_cache_dir(task_base_dir) / f"{quote(task_name, safe='')}.json"


def _file_sha256(path: str) -> str:
    """Return the hex SHA-256 digest of the file at *path*."""
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(8192), b""):
            h.update(chunk)
    return h.hexdigest()


def _expand_globs(patterns: list[str], cwd: Path) -> list[str]:
    """Expand glob patterns relative to *cwd*, return sorted paths."""
    result: set[str] = set()
    for pattern in patterns:
        expanded = glob.glob(str(cwd / pattern), recursive=True)
        result.update(expanded)
    return sorted(result)


def _fingerprint_files(paths: list[str]) -> dict[str, dict[str, Any]]:
    """Build a fingerprint dict: ``{path: {sha256}}``."""
    fp: dict[str, dict[str, Any]] = {}
    for p in paths:
        try:
            digest = _file_sha256(p)
        except OSError:
            continue
        fp[p] = {"sha256": digest}
    return fp


def _compute_entry(
    cmd: str | list[str],
    env: dict[str, str],
    input_files: list[str],
    output_files: list[str],
    conda_prefix: Path | None = None,
) -> dict[str, Any]:
    """Compute a cache entry from current state."""
    cmd_data = (
        cmd
        if isinstance(cmd, str)
        else json.dumps(cmd, ensure_ascii=True, separators=(",", ":"))
    )
    cmd_hash = hashlib.sha256(cmd_data.encode()).hexdigest()
    env_hash = hashlib.sha256(json.dumps(env, sort_keys=True).encode()).hexdigest()
    return {
        "cmd_hash": cmd_hash,
        "env_hash": env_hash,
        "conda_prefix": str(conda_prefix) if conda_prefix is not None else None,
        "inputs": _fingerprint_files(input_files),
        "outputs": _fingerprint_files(output_files),
    }


def is_cached(
    project_root: Path,
    task_name: str,
    cmd: str | list[str],
    env: dict[str, str],
    input_patterns: list[str],
    output_patterns: list[str],
    cwd: Path,
    *,
    conda_prefix: Path | None = None,
) -> bool:
    """Check whether the task can be skipped (cache hit).

    *project_root* is the manifest directory, or the invocation directory
    when only user tasks are available. The keyword name is retained for
    compatibility.

    Returns True only when all of the following hold:

    1. A cache entry exists for the task.
    2. The command and env hashes match.
    3. All input files match by SHA-256 digest.
    4. All output files still exist and match.
    """
    cf = _cache_file(project_root, task_name)
    if not cf.exists():
        return False

    try:
        cached = json.loads(cf.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return False

    input_files = _expand_globs(input_patterns, cwd)
    output_files = _expand_globs(output_patterns, cwd)

    current = _compute_entry(
        cmd,
        env,
        input_files,
        output_files,
        conda_prefix=conda_prefix,
    )

    if cached.get("cmd_hash") != current["cmd_hash"]:
        return False
    if cached.get("env_hash") != current["env_hash"]:
        return False
    if cached.get("conda_prefix") != current["conda_prefix"]:
        return False

    if not _files_match(cached.get("inputs", {}), current["inputs"]):
        return False
    if not _files_match(cached.get("outputs", {}), current["outputs"]):
        return False

    return True


def _files_match(cached: dict[str, Any], current: dict[str, Any]) -> bool:
    """Compare two fingerprint dicts."""
    if set(cached.keys()) != set(current.keys()):
        return False
    for path, cur in current.items():
        prev = cached.get(path)
        if prev is None:
            return False
        if prev.get("sha256") != cur.get("sha256"):
            return False
    return True


def save_cache(
    project_root: Path,
    task_name: str,
    cmd: str | list[str],
    env: dict[str, str],
    input_patterns: list[str],
    output_patterns: list[str],
    cwd: Path,
    *,
    conda_prefix: Path | None = None,
) -> None:
    """Write or update the cache entry for a task.

    *project_root* is the manifest directory, or the invocation directory
    when only user tasks are available. The keyword name is retained for
    compatibility.
    """
    input_files = _expand_globs(input_patterns, cwd)
    output_files = _expand_globs(output_patterns, cwd)
    entry = _compute_entry(
        cmd,
        env,
        input_files,
        output_files,
        conda_prefix=conda_prefix,
    )
    cf = _cache_file(project_root, task_name)
    cf.write_text(json.dumps(entry, indent=2), encoding="utf-8")
