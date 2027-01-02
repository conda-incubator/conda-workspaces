"""Tests for conda_workspaces.lockfile."""

from __future__ import annotations

import io
import json
import os
from contextlib import nullcontext
from copy import deepcopy
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
from ruamel.yaml.composer import Composer

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import PurePosixPath

    from tests.conftest import SnapshotTree

from conda.auxlib import NULL
from conda.base.constants import UpdateModifier
from conda.base.context import context as conda_context
from conda.common.serialize.yaml import dump as yaml_dump
from conda.common.serialize.yaml import load as yaml_load
from conda.core.prefix_data import PrefixData
from conda.exceptions import PackagesNotFoundError, UnavailableInvalidChannel
from conda.history import History
from conda.models.channel import Channel as CondaChannel
from conda.models.environment import EnvironmentConfig
from conda.models.match_spec import MatchSpec
from conda.models.records import PackageRecord, PrefixRecord
from conda_lockfiles.load_yaml import load_yaml

import conda_workspaces.lockfile as lockfile_module
import conda_workspaces.parsing as parsing_module
import conda_workspaces.paths as paths_module
import conda_workspaces.resolver as resolver_module
from conda_workspaces._lockfile_compat import WorkspaceLock
from conda_workspaces.context import WorkspaceContext
from conda_workspaces.exceptions import (
    CondaWorkspacesError,
    EnvironmentNotFoundError,
    LockfileIntegrityError,
    LockfileMergeError,
    LockfileNotFoundError,
    LockfileStaleError,
    PlatformError,
    SolveError,
)
from conda_workspaces.export import multiplatform_export
from conda_workspaces.lockfile import (
    ALIASES,
    DEFAULT_FILENAMES,
    FORMAT,
    LOCKFILE_NAME,
    LOCKFILE_VERSION,
    CondaLockLoader,
    LockfileInstallPlan,
    _SolvedEnvironment,
    check_lockfile_satisfiability,
    generate_lockfile,
    install_from_lockfile,
    load_lockfile_data,
    load_lockfile_path,
    lockfile_changes,
    lockfile_path,
    merge_lockfiles,
    render_lockfile,
    write_lockfile,
)
from conda_workspaces.models import (
    Channel,
    Environment,
    Feature,
    LockfileStatus,
    PyPIDependency,
    WorkspaceConfig,
)
from conda_workspaces.resolver import ResolvedEnvironment, resolve_environment


@pytest.fixture
def race_symlink_on_publish(
    monkeypatch: pytest.MonkeyPatch,
) -> Callable[[Path, Path], list[bool]]:
    """Replace one output with a symlink immediately before atomic publish."""
    original_rename = paths_module.rename_noreplace

    def install(output: Path, outside: Path) -> list[bool]:
        raced = [False]

        def race_rename(*args, **kwargs) -> None:
            destination = args[1]
            if Path(destination).name == output.name and not raced[0]:
                raced[0] = True
                output.symlink_to(outside)
            original_rename(*args, **kwargs)

        monkeypatch.setattr(paths_module, "rename_noreplace", race_rename)
        return raced

    return install


@pytest.fixture
def lockfile_content() -> str:
    """A valid ``conda.lock`` body with one environment and two platforms."""
    return (
        "version: 1\n"
        "environments:\n"
        "  default:\n"
        "    channels:\n"
        "    - url: https://conda.anaconda.org/conda-forge\n"
        "    packages:\n"
        "      linux-64:\n"
        "      - conda: https://conda.anaconda.org/conda-forge/linux-64/"
        "python-linux-64.conda\n"
        "      osx-arm64:\n"
        "      - conda: https://conda.anaconda.org/conda-forge/osx-arm64/"
        "python-osx-arm64.conda\n"
        "packages:\n"
        "- conda: https://conda.anaconda.org/conda-forge/linux-64/"
        "python-linux-64.conda\n"
        f"  sha256: {'a' * 64}\n"
        "- conda: https://conda.anaconda.org/conda-forge/osx-arm64/"
        "python-osx-arm64.conda\n"
        f"  sha256: {'b' * 64}\n"
    )


@pytest.fixture
def lockfile_with_platforms(tmp_path: Path, lockfile_content: str) -> Path:
    """Write ``lockfile_content`` to tmp_path/conda.lock and return the path."""
    path = tmp_path / LOCKFILE_NAME
    path.write_text(lockfile_content, encoding="utf-8")
    return path


@pytest.fixture(
    params=[
        pytest.param(
            {"pypi": "https://files.pythonhosted.org/pkg.whl"},
            id="external-only",
        ),
        pytest.param(
            {
                "conda": (
                    "https://conda.anaconda.org/conda-forge/linux-64/"
                    "python-3.12.0-hab00c5b_0.conda"
                ),
                "pypi": "https://files.pythonhosted.org/pkg.whl",
            },
            id="mixed",
        ),
    ]
)
def non_conda_only_environment_ref(
    request: pytest.FixtureRequest,
) -> dict[str, str]:
    """Return a lock environment ref that is not exactly one conda entry."""
    return dict(request.param)


def test_load_lockfile_data_rejects_size_before_yaml_parsing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[object] = []
    monkeypatch.setattr(lockfile_module, "MAX_LOCKFILE_BYTES", 8)
    monkeypatch.setattr(
        parsing_module.YAML,
        "compose",
        lambda self, content: calls.append(content),
    )

    with pytest.raises(ValueError, match="maximum size"):
        load_lockfile_data("version: 1\n")

    assert calls == []


@pytest.mark.parametrize(
    ("content", "boundary", "match"),
    [
        ("[]\n", "mapping", "must contain a mapping"),
        (
            "version: 1\nenvironments:\n  default:\n    packages: {}\n",
            "depth",
            "nesting depth",
        ),
        (
            "version: 1\npackages:\n- one\n- two\n",
            "collection",
            "collection",
        ),
    ],
    ids=["mapping", "depth", "collection"],
)
def test_load_lockfile_data_enforces_shape_limits(
    monkeypatch: pytest.MonkeyPatch,
    content: str,
    boundary: str,
    match: str,
) -> None:
    if boundary == "depth":
        monkeypatch.setattr(lockfile_module, "MAX_LOCKFILE_DEPTH", 1)
    elif boundary == "collection":
        monkeypatch.setattr(lockfile_module, "MAX_LOCKFILE_COLLECTION_ITEMS", 1)

    with pytest.raises(ValueError, match=match):
        load_lockfile_data(content)


@pytest.mark.parametrize(
    ("content", "collection_limit", "item_limit", "maximum_scalar_nodes"),
    [
        (
            "root:\n" + "".join(f"  - value{i}\n" for i in range(256)),
            4,
            1000,
            5,
        ),
        (
            "root:\n" + "".join(f"  key{i}: value{i}\n" for i in range(256)),
            4,
            1000,
            9,
        ),
        (
            "root:\n" + "".join(f"  - value{i}\n" for i in range(256)),
            1000,
            4,
            4,
        ),
    ],
    ids=["sequence", "mapping", "total-items"],
)
def test_load_lockfile_data_limits_collection_during_composition(
    monkeypatch: pytest.MonkeyPatch,
    content: str,
    collection_limit: int,
    item_limit: int,
    maximum_scalar_nodes: int,
) -> None:
    monkeypatch.setattr(
        lockfile_module, "MAX_LOCKFILE_COLLECTION_ITEMS", collection_limit
    )
    monkeypatch.setattr(lockfile_module, "MAX_LOCKFILE_ITEMS", item_limit)
    original_compose = Composer.compose_scalar_node
    composed_scalars = 0

    def count_scalar(self: Composer, anchor: str | None) -> object:
        nonlocal composed_scalars
        composed_scalars += 1
        return original_compose(self, anchor)

    monkeypatch.setattr(Composer, "compose_scalar_node", count_scalar)

    with pytest.raises(ValueError, match="maximum collection items"):
        load_lockfile_data(content)

    assert composed_scalars <= maximum_scalar_nodes


def test_load_lockfile_data_wraps_parser_recursion_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fail_parse(stream):
        raise RecursionError("nested input")

    monkeypatch.setattr(
        parsing_module.YAML, "compose", lambda self, stream: fail_parse(stream)
    )

    with pytest.raises(ValueError, match="Invalid lockfile YAML"):
        load_lockfile_data("version: 1\n")


@pytest.mark.parametrize("nested", [False, True], ids=["repeated", "nested"])
def test_load_lockfile_data_bounds_merge_construction(
    monkeypatch: pytest.MonkeyPatch, nested: bool
) -> None:
    monkeypatch.setattr(lockfile_module, "MAX_LOCKFILE_ITEMS", 50)
    source = "&base {" + ", ".join(f"key{i}: {i}" for i in range(8)) + "}"
    merges = ", ".join([source, *(["*base"] * 8)])
    record = "{<<: [" + merges + "]}"
    if nested:
        record = "{<<: [&nested " + record + ", *nested]}"

    with pytest.raises(ValueError, match="collection items"):
        load_lockfile_data("record: " + record)


def test_load_lockfile_data_preserves_merge_precedence_and_aliases() -> None:
    data = load_lockfile_data(
        "base: &base {winner: base, inherited: yes}\n"
        "other: &other {winner: other, extra: value}\n"
        "record: &record {<<: [*base, *other], extra: explicit}\n"
        "alias: *record\n"
        "single: {<<: *base, winner: explicit}\n"
    )

    assert data["record"] == {"winner": "base", "inherited": "yes", "extra": "explicit"}
    assert data["alias"] is data["record"]
    assert data["single"] == {"winner": "explicit", "inherited": "yes"}


def test_load_lockfile_data_bounds_merge_scalar_comparisons(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(lockfile_module, "MAX_LOCKFILE_BYTES", 1024)
    source = '&base {"' + "k" * 200 + '": value}'
    content = "record: {<<: [" + ", ".join([source, *(["*base"] * 32)]) + "]}"

    with pytest.raises(ValueError, match="expanded string"):
        load_lockfile_data(content)


@pytest.mark.parametrize(
    "content",
    ["record: !TEST_ONLY_SECRET value", "1: value", "record: &cycle [*cycle]"],
    ids=["custom-tag", "non-string-key", "cyclic-alias"],
)
def test_load_lockfile_data_rejects_unsupported_yaml_values(content: str) -> None:
    with pytest.raises(ValueError):
        load_lockfile_data(content)


@pytest.mark.parametrize(
    "metadata",
    [
        (
            '<<: {url: "https://user:TEST_ONLY_SECRET@example.invalid/file"}\n'
            "url: https://example.invalid/file\n"
        ),
        "url: https://example.invalid/file # TEST_ONLY_SECRET\n",
    ],
    ids=["hidden-merge", "comment"],
)
@pytest.mark.parametrize("source", ["parsed", "in-memory"])
def test_redact_lockfile_discards_yaml_serializer_metadata(
    metadata: str, source: str
) -> None:
    content = "record:\n" + "".join(
        "  " + line + "\n" for line in metadata.splitlines()
    )
    data = (
        load_lockfile_data(content)
        if source == "parsed"
        else yaml_load(io.StringIO(content))
    )

    redacted = CondaLockLoader.redact_data_urls(data)
    output = io.StringIO()
    yaml_dump(redacted, output)

    assert "TEST_ONLY_SECRET" not in output.getvalue()
    assert redacted["record"] == {"url": "https://example.invalid/file"}


@pytest.fixture
def selective_lock_data() -> dict:
    """Canonical lock data with shared, untouched, and unreferenced records."""
    channel = "https://conda.anaconda.org/conda-forge"
    python_linux = f"{channel}/linux-64/python-3.10.0-h1_0.conda"
    python_osx = f"{channel}/osx-arm64/python-3.10.0-h2_0.conda"
    pytest_linux = f"{channel}/linux-64/pytest-8.0.0-py_0.conda"
    certifi = f"{channel}/noarch/certifi-2026.1-pyhd_0.conda"
    orphan = f"{channel}/noarch/orphan-1.0-0.conda"
    pypi = "https://files.pythonhosted.org/packages/requests-2.0.whl"
    return {
        "version": 1,
        "environments": {
            "default": {
                "channels": [{"url": channel}],
                "packages": {
                    "linux-64": [
                        {"conda": python_linux},
                        {"conda": certifi},
                        {"pypi": pypi},
                    ],
                    "osx-arm64": [
                        {"conda": python_osx},
                        {"conda": certifi},
                    ],
                },
            },
            "test": {
                "channels": [{"url": channel}],
                "packages": {
                    "linux-64": [
                        {"conda": pytest_linux},
                        {"conda": certifi},
                    ]
                },
            },
        },
        "packages": [
            {
                "conda": python_linux,
                "sha256": "a" * 64,
                "depends": ["openssl >=3"],
                "constrains": ["python_abi 3.10.* *_cp310"],
                "license": "PSF-2.0",
                "size": 10,
            },
            {"conda": python_osx, "sha256": "b" * 64},
            {"conda": pytest_linux, "sha256": "c" * 64},
            {"conda": certifi, "md5": "d" * 32},
            {"conda": orphan, "sha256": "e" * 64},
            {"pypi": pypi},
        ],
    }


@pytest.fixture
def install_record() -> PrefixRecord:
    """A fetched package record without virtual requirements."""
    return PrefixRecord(
        name="python",
        version="3.12",
        build="0",
        build_number=0,
        channel="@",
        subdir="linux-64",
    )


@pytest.fixture
def workspace_ctx_factory(tmp_path: Path) -> Callable[..., WorkspaceContext]:
    """Factory fixture that builds a ``WorkspaceContext`` rooted at tmp_path.

    Accepts ``platform`` (default ``"linux-64"``) and ``env_names``
    (default ``["default"]``) so each test can tweak just the bits it
    cares about.
    """

    def _factory(
        platform: str = "linux-64",
        env_names: list[str] | None = None,
    ) -> WorkspaceContext:
        if env_names is None:
            env_names = ["default"]
        config = WorkspaceConfig(
            name="lock-test",
            channels=[Channel("conda-forge")],
            platforms=[platform],
            features={"default": Feature(name="default")},
            environments={n: Environment(name=n) for n in env_names},
            root=str(tmp_path),
            manifest_path=str(tmp_path / "pixi.toml"),
        )
        ctx = WorkspaceContext(config)
        ctx._cache["platform"] = platform
        return ctx

    return _factory


def test_lockfile_path_returns_conda_lock(
    tmp_path: Path, workspace_ctx_factory: Callable[..., WorkspaceContext]
) -> None:
    ctx = workspace_ctx_factory()
    assert lockfile_path(ctx) == tmp_path / LOCKFILE_NAME


def test_plugin_metadata() -> None:
    """Plugin metadata is exposed as module-level ``Final`` constants."""
    assert FORMAT == "conda-workspaces-lock-v1"
    assert "conda-workspaces-lock" in ALIASES
    assert "workspace-lock" in ALIASES
    assert DEFAULT_FILENAMES == (LOCKFILE_NAME,)
    assert LOCKFILE_VERSION == 1


@pytest.mark.parametrize(
    ("filename", "content", "expected"),
    [
        (
            "conda.lock",
            "version: 1\nenvironments: {}\npackages: []\n",
            True,
        ),
        ("pixi.lock", "version: 1\n", False),
        ("pixi.lock", "version: 6\n", False),
        ("conda.lock", "version: 6\n", False),
        ("conda.lock", "{{not yaml::", False),
        ("conda.lock", None, False),
    ],
    ids=[
        "conda-lock-v1",
        "pixi-lock-wrong-name",
        "pixi-lock-v6",
        "conda-lock-v6",
        "invalid-yaml",
        "missing",
    ],
)
def test_conda_lock_loader_can_handle(
    tmp_path: Path, filename: str, content: str | None, expected: bool
) -> None:
    path = tmp_path / filename
    if content is not None:
        path.write_text(content, encoding="utf-8")
    assert CondaLockLoader(path).can_handle() is expected


def test_conda_lock_loader_caches_data(lockfile_with_platforms: Path) -> None:
    """_data is read once and cached across calls."""
    loader = CondaLockLoader(lockfile_with_platforms)
    assert loader.can_handle() is True
    assert loader._data_cache is not None

    lockfile_with_platforms.write_text("version: 99\n", encoding="utf-8")
    assert loader.can_handle() is True


def test_conda_lock_loader_available_platforms(
    lockfile_with_platforms: Path,
) -> None:
    loader = CondaLockLoader(lockfile_with_platforms)
    assert loader.available_platforms == ("linux-64", "osx-arm64")


def test_conda_lock_loader_platforms_for_named_environment(
    lockfile_with_platforms: Path,
) -> None:
    data = load_lockfile_data(lockfile_with_platforms.read_bytes())
    data["environments"]["test"] = {
        "channels": [],
        "packages": {"win-64": []},
    }
    loader = CondaLockLoader(lockfile_with_platforms, data=data)

    assert loader.platforms_for("test") == ("win-64",)


@pytest.fixture
def fake_records_factory(monkeypatch: pytest.MonkeyPatch):
    """Stub conda-lockfiles' URL -> PackageRecord conversion.

    Returns a closure that records invocations so tests can assert on
    which URLs were passed through.  Patches the name as imported into
    ``conda_lockfiles.rattler_lock.v6`` (that is where the helper we
    reuse looks it up).
    """
    calls: list[dict] = []

    class FakeRecord:
        def __init__(self, url: str, metadata: dict):
            self.url = url
            self.name = "python"
            self.python_site_packages_path = metadata.get("python_site_packages_path")
            self.sha256 = metadata.get("sha256")

    def fake_records_from_conda_urls(metadata_by_url, **kwargs):
        calls.append(dict(metadata_by_url))
        return tuple(
            FakeRecord(url, metadata) for url, metadata in metadata_by_url.items()
        )

    monkeypatch.setattr(
        "conda_lockfiles.rattler_lock.v6.records_from_conda_urls",
        fake_records_from_conda_urls,
    )
    return calls


@pytest.mark.parametrize(
    ("platform", "expected_url"),
    [
        (
            "linux-64",
            "https://conda.anaconda.org/conda-forge/linux-64/python-linux-64.conda",
        ),
        (
            "osx-arm64",
            "https://conda.anaconda.org/conda-forge/osx-arm64/python-osx-arm64.conda",
        ),
    ],
    ids=["linux-64", "osx-arm64"],
)
def test_conda_lock_loader_env_for_platform(
    lockfile_with_platforms: Path,
    fake_records_factory: list,
    platform: str,
    expected_url: str,
) -> None:
    loader = CondaLockLoader(lockfile_with_platforms)
    env = loader.env_for(platform)

    assert env.platform == platform
    assert len(env.explicit_packages) == 1
    assert env.explicit_packages[0].url == expected_url


@pytest.mark.parametrize(
    ("metadata_only", "expected_calls"),
    [(False, 1), (True, 0)],
    ids=["generic", "metadata-only"],
)
def test_conda_lock_loader_env_for_rich_platform(
    lockfile_with_platforms: Path,
    fake_records_factory: list[dict[str, object]],
    metadata_only: bool,
    expected_calls: int,
) -> None:
    data = load_lockfile_data(lockfile_with_platforms.read_bytes())
    packages = data["environments"]["default"]["packages"]
    packages["linux-64-cuda"] = packages.pop("linux-64")
    loader = CondaLockLoader(lockfile_with_platforms, data=data)

    env = loader.env_for(
        "linux-64-cuda",
        package_platform="linux-64",
        metadata_only=metadata_only,
    )

    assert len(fake_records_factory) == expected_calls
    assert env.platform == "linux-64"
    assert getattr(env, "lock_platform") == "linux-64-cuda"
    assert len(env.explicit_packages) == 1
    assert "/linux-64/" in env.explicit_packages[0].url


@pytest.mark.parametrize(
    "metadata_only", [False, True], ids=["generic", "metadata-only"]
)
def test_conda_lock_loader_converts_rich_targets_without_recopying_full_document(
    lockfile_with_platforms: Path,
    fake_records_factory: list[dict[str, object]],
    monkeypatch: pytest.MonkeyPatch,
    metadata_only: bool,
) -> None:
    data = load_lockfile_data(lockfile_with_platforms.read_bytes())
    packages = data["environments"]["default"]["packages"]
    packages["linux-64-cuda11"] = packages.pop("linux-64")
    numpy_url = "https://conda.anaconda.org/conda-forge/linux-64/numpy-1.0.0-py_0.conda"
    packages["linux-64-cuda12"] = [{"conda": numpy_url}]
    data["packages"].append({"conda": numpy_url, "sha256": "c" * 64})
    loader = CondaLockLoader(lockfile_with_platforms, data=data)
    full_document_copies = 0
    full_index_builds = 0
    original_plain_document = lockfile_module.plain_document
    original_index = CondaLockLoader.package_records_by_url_from_data

    def count_full_document_copy(document: dict, **kwargs: object) -> dict:
        nonlocal full_document_copies
        if (
            len(document.get("environments", {}).get("default", {}).get("packages", {}))
            == 3
        ):
            full_document_copies += 1
        return original_plain_document(document, **kwargs)

    def count_full_index(document: dict) -> dict:
        nonlocal full_index_builds
        if len(document.get("packages", [])) == 3:
            full_index_builds += 1
        return original_index(document)

    monkeypatch.setattr(lockfile_module, "plain_document", count_full_document_copy)
    monkeypatch.setattr(
        CondaLockLoader,
        "package_records_by_url_from_data",
        staticmethod(count_full_index),
    )

    envs = loader.envs_for(
        {"linux-64-cuda11": "linux-64", "linux-64-cuda12": "linux-64"},
        metadata_only=metadata_only,
    )

    assert full_document_copies == 1
    assert full_index_builds == 1
    assert [env.platform for env in envs] == ["linux-64", "linux-64"]
    assert [getattr(env, "lock_platform") for env in envs] == [
        "linux-64-cuda11",
        "linux-64-cuda12",
    ]
    assert [record.url for env in envs for record in env.explicit_packages] == [
        packages["linux-64-cuda11"][0]["conda"],
        numpy_url,
    ]
    assert len(fake_records_factory) == (0 if metadata_only else 2)


def test_conda_lock_loader_bounds_aliased_targets_before_batch_conversion(
    lockfile_with_platforms: Path,
    lockfile_data_source: Callable[[dict[str, Any]], dict[str, Any]],
    fake_records_factory: list[dict[str, object]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    data = load_lockfile_data(lockfile_with_platforms.read_bytes())
    refs = data["environments"]["default"]["packages"]["linux-64"] * 12
    data["environments"]["default"]["packages"] = {
        f"linux-64-cuda{index}": refs for index in range(12)
    }
    loader = CondaLockLoader(
        lockfile_with_platforms,
        data=lockfile_data_source(data),
    )
    targets = loader._data["environments"]["default"]["packages"]
    assert targets["linux-64-cuda0"] is targets["linux-64-cuda11"]
    monkeypatch.setattr(lockfile_module, "MAX_LOCKFILE_ITEMS", 100)

    with pytest.raises(ValueError, match="maximum expanded collection items"):
        loader.envs_for(
            {"linux-64-cuda0": "linux-64", "linux-64-cuda1": "linux-64"},
        )

    assert fake_records_factory == []


@pytest.mark.parametrize(
    "metadata_only", [False, True], ids=["generic", "metadata-only"]
)
def test_conda_lock_loader_bounds_selected_aliased_dependencies_before_conversion(
    monkeypatch: pytest.MonkeyPatch,
    lockfile_with_platforms: Path,
    lockfile_data_source: Callable[[dict[str, Any]], dict[str, Any]],
    metadata_only: bool,
) -> None:
    data = load_lockfile_data(lockfile_with_platforms.read_bytes())
    channel = data["environments"]["default"]["channels"][0]["url"]
    depends = [f"dependency-{index} >=1" for index in range(64)]
    urls = [f"{channel}/linux-64/demo-{index}-1.0-0.conda" for index in range(32)]
    data["environments"]["default"]["packages"]["linux-64"] = [
        {"conda": url} for url in urls
    ]
    data["packages"] = [
        {"conda": url, "sha256": "a" * 64, "depends": depends} for url in urls
    ]
    data = lockfile_data_source(data)
    loader = CondaLockLoader(lockfile_with_platforms, data=data)
    assert (
        loader._data["packages"][0]["depends"]
        is loader._data["packages"][-1]["depends"]
    )

    monkeypatch.setattr(lockfile_module, "MAX_LOCKFILE_ITEMS", 1_000)

    def reject_conversion(*_args: object, **_kwargs: object) -> None:
        pytest.fail("Conversion received expanded lockfile dependencies")

    if metadata_only:
        monkeypatch.setattr(PackageRecord, "from_objects", reject_conversion)
    else:
        monkeypatch.setattr(WorkspaceLock, "model_validate", reject_conversion)

    with pytest.raises(ValueError, match="maximum expanded collection items"):
        loader.env_for("linux-64", metadata_only=metadata_only)


def test_conda_lock_loader_metadata_only_ignores_unselected_aliased_dependencies(
    monkeypatch: pytest.MonkeyPatch,
    lockfile_with_platforms: Path,
    lockfile_data_source: Callable[[dict[str, Any]], dict[str, Any]],
) -> None:
    data = load_lockfile_data(lockfile_with_platforms.read_bytes())
    channel = data["environments"]["default"]["channels"][0]["url"]
    selected_url = data["environments"]["default"]["packages"]["linux-64"][0]["conda"]
    depends = [f"dependency-{index} >=1" for index in range(64)]
    urls = [f"{channel}/linux-64/unused-{index}-1.0-0.conda" for index in range(32)]
    data["environments"]["unused"] = {
        "channels": [{"url": channel}],
        "packages": {"linux-64": [{"conda": url} for url in urls]},
    }
    data["packages"].extend(
        {"conda": url, "sha256": "a" * 64, "depends": depends} for url in urls
    )
    data = lockfile_data_source(data)
    loader = CondaLockLoader(lockfile_with_platforms, data=data)
    assert (
        loader._data["packages"][-1]["depends"]
        is loader._data["packages"][-32]["depends"]
    )

    monkeypatch.setattr(lockfile_module, "MAX_LOCKFILE_ITEMS", 1_000)
    with pytest.raises(ValueError, match="maximum expanded collection items"):
        parsing_module.DocumentExpansionBudget(
            items=1_000,
            strings=lockfile_module.MAX_LOCKFILE_BYTES,
        ).consume(loader._data, label="Lockfile")

    env = loader.env_for("linux-64", metadata_only=True)

    assert [record.url for record in env.explicit_packages] == [selected_url]


def test_conda_lock_loader_env_redacts_urls_before_conversion(
    lockfile_with_platforms: Path,
    fake_records_factory: list[dict],
) -> None:
    data = load_lockfile_data(lockfile_with_platforms.read_bytes())
    clean_url = data["environments"]["default"]["packages"]["linux-64"][0]["conda"]
    credential_url = clean_url.replace(
        "https://conda.anaconda.org/conda-forge",
        "https://user:password@conda.anaconda.org/t/secret/conda-forge",
    )
    data["environments"]["default"]["channels"] = [
        {"url": ("https://user:password@conda.anaconda.org/t/secret/conda-forge")}
    ]
    data["environments"]["default"]["packages"]["linux-64"][0]["conda"] = credential_url
    data["packages"][0]["conda"] = credential_url

    env = CondaLockLoader(lockfile_with_platforms, data=data).env_for("linux-64")

    assert env.explicit_packages[0].url == clean_url
    assert [set(call) for call in fake_records_factory] == [{clean_url}]
    assert "secret" not in repr(fake_records_factory)
    assert "password" not in repr(fake_records_factory)


@pytest.mark.parametrize(
    "external_ref",
    [
        pytest.param(
            {"pypi": "https://files.pythonhosted.org/pkg.whl"},
            id="pypi",
        ),
        pytest.param(
            {"pip": "https://files.pythonhosted.org/pkg.whl"},
            id="pip",
        ),
        pytest.param(
            {"url": "https://files.example/pkg.whl"},
            id="generic-url",
        ),
        pytest.param(
            {"npm": "https://registry.example/pkg.tgz"},
            id="unknown-manager",
        ),
    ],
)
def test_conda_lock_loader_env_rejects_unverifiable_external_refs(
    lockfile_with_platforms: Path,
    fake_records_factory: list,
    external_ref: dict[str, str],
) -> None:
    data = load_lockfile_data(lockfile_with_platforms.read_bytes())
    data["environments"]["default"]["packages"]["linux-64"].append(external_ref)
    loader = CondaLockLoader(lockfile_with_platforms, data=data)

    with pytest.raises(LockfileIntegrityError) as exc_info:
        loader.env_for("linux-64")

    assert "cannot be verified from conda.lock" in exc_info.value.reason
    assert "regenerate the lockfile" in exc_info.value.reason
    assert "conda workspace install" in exc_info.value.reason
    assert fake_records_factory == []


@pytest.mark.parametrize(
    ("mutation", "match"),
    [
        ("off-channel", "not under any channel"),
        ("missing-record", "no top-level package record"),
        ("missing-digest", "missing a sha256 or md5 digest"),
    ],
)
def test_conda_lock_loader_env_validates_package_integrity_before_conversion(
    lockfile_with_platforms: Path,
    fake_records_factory: list,
    mutation: str,
    match: str,
) -> None:
    data = load_lockfile_data(lockfile_with_platforms.read_bytes())
    ref = data["environments"]["default"]["packages"]["linux-64"][0]
    original_url = ref["conda"]
    if mutation == "off-channel":
        bad_url = "https://attacker.example/linux-64/python-linux-64.conda"
        ref["conda"] = bad_url
        data["packages"][0]["conda"] = bad_url
    elif mutation == "missing-record":
        data["packages"] = [
            record for record in data["packages"] if record["conda"] != original_url
        ]
    else:
        del data["packages"][0]["sha256"]

    loader = CondaLockLoader(lockfile_with_platforms, data=data)
    with pytest.raises(LockfileIntegrityError, match=match):
        loader.env_for("linux-64")


def test_conda_lock_loader_env_uses_context_subdir(
    lockfile_with_platforms: Path,
    fake_records_factory: list,
) -> None:
    """``env`` property delegates to ``env_for(context.subdir)``."""
    from conda.base.context import context

    if context.subdir not in ("linux-64", "osx-arm64"):
        pytest.skip(f"test fixture does not cover {context.subdir}")

    loader = CondaLockLoader(lockfile_with_platforms)
    env = loader.env

    assert env.platform == context.subdir


@pytest.mark.parametrize(
    ("content", "env_for_kwargs", "match"),
    [
        (None, {"platform": "win-64"}, "does not include packages for"),
        (
            "version: 1\nenvironments:\n  test: {}\npackages: []\n",
            {"platform": "linux-64", "name": "default"},
            "not found in lockfile",
        ),
        (
            "version: 99\nenvironments: {}\npackages: []\n",
            {"platform": "linux-64"},
            f"Unsupported {LOCKFILE_NAME} version",
        ),
    ],
    ids=["missing-platform", "missing-environment", "wrong-version"],
)
def test_conda_lock_loader_env_for_errors(
    tmp_path: Path,
    lockfile_with_platforms: Path,
    content: str | None,
    env_for_kwargs: dict,
    match: str,
) -> None:
    """``env_for`` raises ``ValueError`` for missing / malformed inputs.

    ``content=None`` reuses ``lockfile_with_platforms`` (a realistic
    multi-platform lockfile) so the missing-platform message can name
    real alternatives.
    """
    if content is None:
        path = lockfile_with_platforms
    else:
        path = tmp_path / LOCKFILE_NAME
        path.write_text(content, encoding="utf-8")

    loader = CondaLockLoader(path)
    with pytest.raises(ValueError, match=match):
        loader.env_for(**env_for_kwargs)


class _FakePkg:
    """Minimal stand-in for ``PackageRecord`` used by lockfile tests."""

    def __init__(
        self,
        name: str,
        url: str,
        sha256: str = "a" * 64,
        **metadata: object,
    ) -> None:
        self.name = name
        self.url = url
        self.sha256 = sha256
        self.metadata = metadata

    def get(self, key: str, default: object = None) -> object:
        if key == "sha256":
            return self.sha256
        return self.metadata.get(key, default)


def test_conda_lock_loader_compose_redacts_every_serialized_url() -> None:
    channel = (
        "HTTPS://channel-user:channel-password@repo.example.test/"
        "t/channel-token/private?channel-query=secret#channel-fragment"
    )
    package_url = (
        "HTTPS://package-user:package-password@repo.example.test/"
        "t/package-token/private/linux-64/python-3.12.0-0.conda"
        "?package-query=secret#package-fragment"
    )
    pypi_url = (
        "HTTPS://pypi-user:pypi-password@files.example.test/t/pypi-token/"
        "python.whl?pypi-query=secret#pypi-fragment"
    )
    environment = _SolvedEnvironment(
        name="default",
        platform="linux-64",
        package_platform="linux-64",
        config=EnvironmentConfig(channels=(channel,)),
        explicit_packages=[_FakePkg("python", package_url)],
        external_packages={"pypi": [pypi_url]},
    )

    result = CondaLockLoader.compose([environment])

    expected_package_url = (
        "HTTPS://repo.example.test/private/linux-64/python-3.12.0-0.conda"
    )
    assert result["environments"]["default"] == {
        "channels": [{"url": "HTTPS://repo.example.test/private"}],
        "packages": {
            "linux-64": [
                {"conda": expected_package_url},
                {"pypi": "HTTPS://files.example.test/python.whl"},
            ]
        },
    }
    assert result["packages"] == [{"conda": expected_package_url, "sha256": "a" * 64}]
    serialized = repr(result)
    for secret in (
        "channel-user",
        "channel-password",
        "channel-token",
        "channel-query",
        "channel-fragment",
        "package-user",
        "package-password",
        "package-token",
        "package-query",
        "package-fragment",
        "pypi-user",
        "pypi-password",
        "pypi-token",
        "pypi-query",
        "pypi-fragment",
    ):
        assert secret not in serialized


@pytest.mark.parametrize("metadata_field", ["depends", "constrains"])
def test_conda_lock_loader_compose_redacts_nested_package_metadata(
    metadata_field: str,
) -> None:
    credential = "https://nested-user:LEAKME@evil.example/t/token/pkg"
    environment = _SolvedEnvironment(
        name="default",
        platform="linux-64",
        package_platform="linux-64",
        config=EnvironmentConfig(channels=("https://repo.example/channel",)),
        explicit_packages=[
            _FakePkg(
                "python",
                "https://repo.example/channel/linux-64/python-3.12.0-0.conda",
                **{metadata_field: [credential]},
            )
        ],
    )

    result = CondaLockLoader.compose([environment])
    exported = multiplatform_export([environment])

    assert result["packages"][0][metadata_field] == ["https://evil.example/pkg"]
    assert "LEAKME" not in repr(result)
    assert "LEAKME" not in exported


@pytest.mark.parametrize("metadata_field", ["depends", "constrains"])
def test_conda_lock_loader_compose_sanitizes_before_metadata_validation(
    metadata_field: str,
) -> None:
    credential = "https://nested-user:LEAKME@evil.example/pkg"
    environment = _SolvedEnvironment(
        name="default",
        platform="linux-64",
        package_platform="linux-64",
        config=EnvironmentConfig(channels=("https://repo.example/channel",)),
        explicit_packages=[
            _FakePkg(
                "python",
                "https://repo.example/channel/linux-64/python-3.12.0-0.conda",
                **{metadata_field: {credential: "invalid"}},
            )
        ],
    )

    with pytest.raises(ValueError) as exc_info:
        CondaLockLoader.compose([environment])

    assert "credentials in a mapping key" in str(exc_info.value)
    assert "LEAKME" not in str(exc_info.value)
    assert "nested-user" not in str(exc_info.value)


def test_conda_lock_loader_compose_merges_prefix_and_solver_metadata() -> None:
    channel = "https://repo.example.test/channel"
    url = f"{channel}/linux-64/python-3.14.0-0.conda"
    installed = _FakePkg(
        "python",
        url,
        md5="b" * 32,
        depends=["python_abi 3.14.* *_cp314"],
        constrains=["blas 2.308   openblas"],
        features=("old", "legacy"),
        track_features=("old-track",),
        license_family="BSD",
    )
    solved = _FakePkg(
        "python",
        url,
        md5="b" * 32,
        depends=[],
        constrains=[],
        features=(),
        track_features=(),
    )
    environments = [
        _SolvedEnvironment(
            name=name,
            platform="linux-64",
            package_platform="linux-64",
            config=EnvironmentConfig(channels=(channel,)),
            explicit_packages=[record],
        )
        for name, record in (("default", installed), ("test", solved))
    ]

    result = CondaLockLoader.compose(environments)

    assert result["packages"] == [
        {
            "conda": url,
            "sha256": "a" * 64,
            "md5": "b" * 32,
            "license_family": "BSD",
        }
    ]


@pytest.mark.parametrize(
    "build_number", [None, 0, 7], ids=["absent", "zero", "nonzero"]
)
@pytest.mark.parametrize(
    "metadata_only", [False, True], ids=["generic", "metadata-only"]
)
def test_conda_lock_loader_roundtrip_preserves_explicit_build_number(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    build_number: int | None,
    metadata_only: bool,
) -> None:
    channel = "https://repo.example.test/channel"
    url = f"{channel}/linux-64/python-3.14.0-test_3.conda"
    cached_record = PackageRecord(
        name="python",
        version="3.14.0",
        build="test_3",
        build_number=11,
        channel=channel,
        subdir="linux-64",
        url=url,
        sha256="a" * 64,
    )
    monkeypatch.setattr(
        "conda_lockfiles.records_from_conda_urls.ProgressiveFetchExtract.execute",
        lambda self: None,
    )
    monkeypatch.setattr(
        "conda_lockfiles.records_from_conda_urls.PackageCacheData.query_all",
        lambda spec: iter((cached_record,)),
    )
    environment = _SolvedEnvironment(
        name="default",
        platform="linux-64",
        package_platform="linux-64",
        config=EnvironmentConfig(channels=(channel,)),
        explicit_packages=[_FakePkg("python", url, build_number=build_number)],
    )

    result = CondaLockLoader.compose([environment])
    if build_number is None:
        assert "build_number" not in result["packages"][0]
    else:
        assert result["packages"][0]["build_number"] == build_number
    content = io.StringIO()
    yaml_dump(result, content)
    path = tmp_path / LOCKFILE_NAME
    path.write_text(content.getvalue(), encoding="utf-8")

    env = CondaLockLoader(path).env_for("linux-64", metadata_only=metadata_only)

    expected = build_number
    if expected is None:
        expected = 3 if metadata_only else cached_record.build_number
    record = env.explicit_packages[0]
    assert record.build_number == expected
    assert MatchSpec(name="python", build_number=expected).match(record)
    assert cached_record.build_number == 11


def test_conda_lock_loader_rejects_metadata_conflicts_after_redaction() -> None:
    channel = "https://repo.example.test/private"
    package_path = "/private/linux-64/python-3.12.0-0.conda"
    environments = [
        _SolvedEnvironment(
            name=name,
            platform="linux-64",
            package_platform="linux-64",
            config=EnvironmentConfig(channels=(channel,)),
            explicit_packages=[
                _FakePkg(
                    "python",
                    f"https://{name}:password@repo.example.test{package_path}",
                    digest * 64,
                )
            ],
        )
        for name, digest in (("default", "a"), ("dev", "b"))
    ]

    with pytest.raises(ValueError, match="Conflicting package metadata"):
        CondaLockLoader.compose(environments)


def test_conda_lock_loader_compose_redacts_relative_channel_token() -> None:
    environment = _SolvedEnvironment(
        name="default",
        platform="linux-64",
        package_platform="linux-64",
        config=EnvironmentConfig(channels=("t/SENSITIVE-VALUE/private",)),
        explicit_packages=[],
    )

    result = CondaLockLoader.compose([environment])

    assert result["environments"]["default"]["channels"] == [
        {"url": "https://conda.anaconda.org/private"}
    ]


@pytest.mark.parametrize("duplicate_count", [1, 32], ids=["single", "repeated"])
@pytest.mark.parametrize("metadata_shape", ["container", "scalar"])
def test_package_records_by_url_reuses_shared_metadata_comparisons(
    duplicate_count: int,
    metadata_shape: str,
) -> None:
    comparisons = 0

    class ComparableValue:
        def __eq__(self, other: object) -> bool:
            nonlocal comparisons
            comparisons += 1
            assert comparisons == 1, "Revisited shared package metadata"
            return isinstance(other, ComparableValue)

    left_value = ComparableValue()
    right_value = ComparableValue()
    left = (
        {"values": [left_value] * 4096} if metadata_shape == "container" else left_value
    )
    right = (
        {"values": [right_value] * 4096}
        if metadata_shape == "container"
        else right_value
    )
    url = "https://repo.example.test/linux-64/demo-1.0-0.conda"
    first = {"conda": url, "metadata": left}
    duplicates = [{"conda": url, "metadata": right} for _ in range(duplicate_count)]

    records = CondaLockLoader.package_records_by_url_from_data(
        {"packages": [first, *duplicates]}
    )

    assert records == {url: first}
    assert comparisons == 1


@pytest.mark.parametrize("count", [1, 8, 32], ids=["single", "eight", "thirty-two"])
@pytest.mark.parametrize(
    "record_shape", ["alias", "distinct-urls"], ids=["record-alias", "shared-path"]
)
def test_package_records_by_url_validates_shared_site_packages_path_once(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    lockfile_data_source: Callable[[dict[str, Any]], dict[str, Any]],
    count: int,
    record_shape: str,
) -> None:
    site_packages_path = "lib/" + "nested/" * 292 + "site-packages"
    record = {
        "conda": "https://repo.example/linux-64/demo-0.conda",
        "python_site_packages_path": site_packages_path,
    }
    records = (
        [record] * count
        if record_shape == "alias"
        else [
            {**record, "conda": f"https://repo.example/linux-64/demo-{index}.conda"}
            for index in range(count)
        ]
    )
    data = lockfile_data_source({"version": 1, "environments": {}, "packages": records})
    loader = CondaLockLoader(tmp_path / LOCKFILE_NAME, data=data)
    calls: list[str] = []
    original_parse = lockfile_module.parse_relative_posix_path

    def record_parse(path: str) -> PurePosixPath:
        calls.append(path)
        return original_parse(path)

    monkeypatch.setattr(lockfile_module, "parse_relative_posix_path", record_parse)

    assert len(loader.package_records_by_url()) == (
        1 if record_shape == "alias" else count
    )
    assert calls == [site_packages_path]


def test_package_record_index_is_not_mutated_by_returned_mapping(
    tmp_path: Path,
    lockfile_data_factory,
) -> None:
    loader = CondaLockLoader(tmp_path / LOCKFILE_NAME, data=lockfile_data_factory())
    records = loader.package_records_by_url()
    records.clear()

    assert len(loader.package_records_by_url()) == 2
    assert len(loader.explicit_package_specs_for("linux-64")) == 1


@pytest.mark.parametrize("count", [1, 8, 32], ids=["single", "eight", "thirty-two"])
@pytest.mark.parametrize(
    "entry_shape", ["alias", "distinct-entries"], ids=["entry-alias", "shared-url"]
)
def test_conda_lock_loader_expands_repeated_channel_url_once(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    lockfile_data_source: Callable[[dict[str, Any]], dict[str, Any]],
    count: int,
    entry_shape: str,
) -> None:
    url = "https://repo.example/channel"
    entry = {"url": url}
    channels = (
        [entry] * count
        if entry_shape == "alias"
        else [{"url": url} for _ in range(count)]
    )
    data = lockfile_data_source(
        {
            "version": 1,
            "environments": {
                "default": {"channels": channels, "packages": {"linux-64": []}}
            },
            "packages": [],
        }
    )
    loader = CondaLockLoader(tmp_path / LOCKFILE_NAME, data=data)
    calls: list[bool] = []

    def record_urls(
        channel: CondaChannel,
        *,
        with_credentials: bool,
        subdirs: tuple[str, ...],
    ) -> list[str]:
        assert str(channel) == url
        assert subdirs == ("linux-64", "noarch")
        calls.append(with_credentials)
        return [f"{url}/{subdir}" for subdir in subdirs]

    monkeypatch.setattr(CondaChannel, "urls", record_urls)

    env_data = loader._env_data()
    assert loader.channel_urls_for(env_data, "linux-64") == (
        f"{url}/linux-64",
        f"{url}/noarch",
    )
    assert calls == [False, True]


@pytest.mark.parametrize(
    "site_packages_path",
    [
        "../outside",
        "lib/../../outside",
        "/outside",
        "C:/outside",
        "C:outside",
        "\\\\server\\share\\outside",
        "\\outside",
        "lib\\site-packages",
        "",
        ".",
        "lib/\0outside",
        42,
        False,
        ["TEST_ONLY_SECRET"],
        {"TEST_ONLY_SECRET": []},
    ],
    ids=[
        "parent",
        "nested-parent",
        "absolute",
        "windows-absolute",
        "windows-drive",
        "windows-unc",
        "windows-root",
        "backslash",
        "empty",
        "current-directory",
        "nul",
        "integer",
        "boolean",
        "list",
        "mapping",
    ],
)
@pytest.mark.parametrize("source", ["conda", "url"], ids=["conda", "legacy-url"])
@pytest.mark.parametrize("route", ["generic", "metadata-only", "records"])
def test_conda_lock_loader_rejects_unsafe_python_site_packages_path(
    lockfile_with_platforms: Path,
    fake_records_factory: list[dict[str, object]],
    site_packages_path: object,
    source: str,
    route: str,
) -> None:
    data = load_lockfile_data(lockfile_with_platforms.read_bytes())
    metadata = data["packages"][0]
    metadata[source] = metadata.pop("conda")
    metadata["python_site_packages_path"] = site_packages_path
    loader = CondaLockLoader(lockfile_with_platforms, data=data)

    with pytest.raises(
        (ValueError, LockfileIntegrityError),
        match="python_site_packages_path must be a relative POSIX path",
    ) as exc_info:
        if route == "records":
            loader.package_records_for_env_data(data, "default", "linux-64")
        else:
            loader.env_for("linux-64", metadata_only=route == "metadata-only")

    assert "TEST_ONLY_SECRET" not in str(exc_info.value)
    assert fake_records_factory == []


@pytest.mark.parametrize(
    "metadata",
    [
        {},
        {"python_site_packages_path": None},
        {"python_site_packages_path": "Lib/site-packages"},
        {"python_site_packages_path": "lib/python3.13t/site-packages"},
    ],
    ids=["omitted", "null", "windows", "free-threaded"],
)
@pytest.mark.parametrize(
    ("route", "source"),
    [
        ("generic", "conda"),
        ("metadata-only", "conda"),
        ("records", "conda"),
        ("records", "url"),
    ],
    ids=["generic", "metadata-only", "records", "legacy-records"],
)
def test_conda_lock_loader_preserves_python_site_packages_path(
    lockfile_with_platforms: Path,
    fake_records_factory: list[dict[str, object]],
    metadata: dict[str, str | None],
    route: str,
    source: str,
) -> None:
    data = load_lockfile_data(lockfile_with_platforms.read_bytes())
    record_data = data["packages"][0]
    record_data[source] = record_data.pop("conda")
    record_data.update(metadata)
    loader = CondaLockLoader(lockfile_with_platforms, data=data)

    if route == "records":
        records = loader.package_records_for_env_data(data, "default", "linux-64")
    else:
        records = loader.env_for(
            "linux-64", metadata_only=route == "metadata-only"
        ).explicit_packages

    assert records[0].python_site_packages_path == metadata.get(
        "python_site_packages_path"
    )
    assert records[0].sha256 == "a" * 64


def test_conda_lock_loader_reconstructs_package_records_from_metadata(
    selective_lock_data: dict,
) -> None:
    records = CondaLockLoader.package_records_for_env_data(
        selective_lock_data,
        "default",
        "linux-64",
    )

    assert [record.name for record in records] == ["python", "certifi"]
    python, certifi = records
    assert (
        python.version,
        python.build,
        python.build_number,
        python.channel.canonical_name,
        python.subdir,
        python.depends,
        python.constrains,
        python.sha256,
    ) == (
        "3.10.0",
        "h1_0",
        0,
        "conda-forge",
        "linux-64",
        ("openssl >=3",),
        ("python_abi 3.10.* *_cp310",),
        "a" * 64,
    )
    assert certifi.subdir == "noarch"
    assert certifi.md5 == "d" * 32


@pytest.fixture(
    params=[
        ("pyqplot", "pyqplot", "0.7.3", "py3_none_any_0", 0, "noarch", "py3-none-any"),
        (
            "example-wheel",
            "example_wheel",
            "1.2.0",
            "cp313_cp313_manylinux_2_17_x86_64_7",
            7,
            "linux-64",
            "cp313-cp313-manylinux_2_17_x86_64",
        ),
        (
            "airflow",
            "apache_airflow",
            "3.0.0",
            "py3_none_any_0",
            0,
            "noarch",
            "py3-none-any",
        ),
    ],
    ids=["universal", "platform-specific", "mapped-name"],
)
def wheel_lockfile(
    request: pytest.FixtureRequest,
) -> tuple[dict[str, Any], PackageRecord]:
    name, wheel_name, version, build, build_number, subdir, tags = request.param
    filename = f"{wheel_name}-{version}-{tags}.whl"
    channel = "https://conda.anaconda.org/conda-pypi"
    record = PackageRecord(
        name=name,
        version=version,
        build=build,
        build_number=build_number,
        channel=channel,
        subdir=subdir,
        fn=filename,
        url=f"https://files.pythonhosted.org/packages/ab/cd/{filename}",
        sha256="a" * 64,
        depends=[],
    )
    environment = _SolvedEnvironment(
        name="default",
        platform="linux-64",
        package_platform="linux-64",
        config=EnvironmentConfig(channels=(channel,)),
        explicit_packages=[record],
    )
    return CondaLockLoader.compose([environment]), record


@pytest.mark.parametrize("route", ["records", "metadata-only"])
def test_wheel_lockfile_preserves_identity_and_satisfies_manifest(
    wheel_lockfile: tuple[dict[str, Any], PackageRecord],
    satisfiability_config_factory: Callable[..., WorkspaceConfig],
    monkeypatch: pytest.MonkeyPatch,
    route: str,
) -> None:
    data, original = wheel_lockfile
    monkeypatch.setattr(
        "conda_lockfiles.rattler_lock.v6.records_from_conda_urls",
        lambda *args, **kwargs: pytest.fail("wheel metadata required a download"),
    )
    loader = CondaLockLoader(LOCKFILE_NAME, data=data)
    if route == "records":
        records = loader.package_records_for("default", "linux-64")
    else:
        records = loader.env_for("linux-64", metadata_only=True).explicit_packages
    (record,) = records
    assert (
        record.name,
        record.version,
        record.build,
        record.build_number,
        record.channel.canonical_name,
        record.subdir,
        record.fn,
        record.url,
        record.sha256,
    ) == (
        original.name,
        original.version,
        original.build,
        original.build_number,
        "conda-pypi",
        original.subdir,
        original.fn,
        original.url,
        original.sha256,
    )
    config = satisfiability_config_factory(
        platforms=["linux-64"],
        channels=["conda-pypi"],
        deps={
            original.name: MatchSpec(
                name=original.name,
                version=original.version,
                build=original.build,
                build_number=original.build_number,
                channel="conda-pypi",
            )
        },
    )
    status = check_lockfile_satisfiability(config, loader, "linux-64")
    assert status.status == LockfileStatus.UP_TO_DATE, status.reason


@pytest.mark.parametrize("field", ["name", "version", "build"])
@pytest.mark.parametrize(
    "value", [None, "", 42], ids=["missing", "empty", "non-string"]
)
def test_wheel_lockfile_requires_solved_identity(
    wheel_lockfile: tuple[dict[str, Any], PackageRecord],
    field: str,
    value: object,
) -> None:
    data, _ = wheel_lockfile
    metadata = data["packages"][0]
    if value is None:
        metadata.pop(field)
    else:
        metadata[field] = value

    with pytest.raises(ValueError, match="Regenerate the lockfile"):
        CondaLockLoader.package_records_for_env_data(data, "default", "linux-64")


@pytest.mark.parametrize("present", [False, True], ids=["missing", "null"])
def test_wheel_lockfile_requires_build_number(
    wheel_lockfile: tuple[dict[str, Any], PackageRecord], present: bool
) -> None:
    data, _ = wheel_lockfile
    metadata = data["packages"][0]
    if present:
        metadata["build_number"] = None
    else:
        del metadata["build_number"]

    with pytest.raises(
        ValueError, match="missing build_number metadata.*Regenerate the lockfile"
    ):
        CondaLockLoader.package_records_for_env_data(data, "default", "linux-64")


@pytest.mark.parametrize("field", ["name", "version", "build"])
@pytest.mark.parametrize(
    "value",
    ["../../outside", "..\\outside", "C:outside", "bad\x00value"],
    ids=["parent", "windows-parent", "windows-drive", "nul"],
)
def test_wheel_lockfile_rejects_unsafe_identity_before_prefix_writes(
    wheel_lockfile: tuple[dict[str, Any], PackageRecord],
    tmp_path: Path,
    field: str,
    value: str,
) -> None:
    data, _ = wheel_lockfile
    data["packages"][0][field] = value
    prefix = tmp_path / "seed"

    with pytest.raises(ValueError, match="unsafe identity metadata"):
        CondaLockLoader.seed_prefix_from_data(data, "default", "linux-64", prefix, ())

    assert not prefix.exists()


@pytest.mark.parametrize(
    ("field", "value", "match"),
    [
        ("subdir", "win-64", "does not match target"),
        ("fn", "different.whl", "disagrees with its fn metadata"),
    ],
    ids=["wrong-platform", "wrong-filename"],
)
def test_wheel_lockfile_rejects_conflicting_metadata(
    wheel_lockfile: tuple[dict[str, Any], PackageRecord],
    field: str,
    value: str,
    match: str,
) -> None:
    data, _ = wheel_lockfile
    data["packages"][0][field] = value
    with pytest.raises(ValueError, match=match):
        CondaLockLoader.package_records_for_env_data(data, "default", "linux-64")


@pytest.mark.parametrize("rich_target", [False, True], ids=["subdir", "rich-target"])
def test_wheel_lockfile_reconstructs_shared_artifact_for_each_platform(
    rich_target: bool,
) -> None:
    filename = "example-1.0-cp313-cp313-macosx_11_0_universal2.whl"
    environments = [
        _SolvedEnvironment(
            name="default",
            platform=f"{platform}-custom" if rich_target else platform,
            package_platform=platform,
            config=EnvironmentConfig(
                channels=(
                    "https://conda.anaconda.org/conda-forge",
                    "https://conda.anaconda.org/conda-pypi",
                )
            ),
            explicit_packages=[
                PackageRecord(
                    name="example",
                    version="1.0",
                    build="cp313_cp313_macosx_11_0_universal2_0",
                    build_number=0,
                    subdir=platform,
                    channel="conda-pypi",
                    fn=filename,
                    url=f"https://files.pythonhosted.org/packages/ab/cd/{filename}",
                    sha256="a" * 64,
                    depends=[],
                ),
                PackageRecord(
                    name="python",
                    version="3.13.0",
                    build="0",
                    build_number=0,
                    subdir=platform,
                    channel="conda-forge",
                    fn="python-3.13.0-0.conda",
                    url=(
                        f"https://conda.anaconda.org/conda-forge/{platform}/"
                        "python-3.13.0-0.conda"
                    ),
                    sha256="b" * 64,
                    depends=[],
                ),
            ],
        )
        for platform in ("osx-64", "osx-arm64")
    ]
    data = CondaLockLoader.compose(environments)
    loader = CondaLockLoader(LOCKFILE_NAME, data=data)

    for platform in ("osx-64", "osx-arm64"):
        target = f"{platform}-custom" if rich_target else platform
        record, _ = loader.package_records_for("default", target)
        assert record.name == "example"
        assert record.subdir == platform
        assert loader.package_platform_for(target) == platform


@pytest.fixture
def locked_targets() -> Callable[[dict[str, tuple[str, ...]]], CondaLockLoader]:
    """Build target records with real conda URLs and no package downloads."""

    def create(targets: dict[str, tuple[str, ...]]) -> CondaLockLoader:
        records: dict[str, dict[str, str]] = {}
        packages: dict[str, list[dict[str, str]]] = {}
        for target, subdirs in targets.items():
            packages[target] = []
            for subdir in subdirs:
                url = (
                    f"https://conda.anaconda.org/conda-forge/{subdir}/probe-1.0-0.conda"
                )
                records[url] = {"conda": url, "sha256": "a" * 64}
                packages[target].append({"conda": url})
        return CondaLockLoader(
            LOCKFILE_NAME,
            data={
                "version": 1,
                "environments": {
                    "default": {
                        "channels": [{"url": "https://conda.anaconda.org/conda-forge"}],
                        "packages": packages,
                    }
                },
                "packages": list(records.values()),
            },
        )

    return create


@pytest.mark.parametrize(
    "targets, mappings, expected",
    [
        ({"linux-64": (), "new-target": ()}, {"new-target": "linux-64"}, "linux-64"),
        ({"old-target": ("linux-64",)}, {}, "old-target"),
        ({"old-target": ("linux-64",)}, {"old-target": "win-64"}, "old-target"),
        ({"old-target": ("noarch",)}, {"old-target": "linux-64"}, "old-target"),
        ({"old-target": ()}, {"old-target": "linux-64"}, "old-target"),
        ({"second": ("linux-64",), "first": ("linux-64",)}, {}, "first"),
    ],
    ids=["exact-host", "removed-name", "remapped-name", "noarch", "empty", "ordered"],
)
def test_locked_platform_selection_uses_record_subdir(
    locked_targets: Callable[[dict[str, tuple[str, ...]]], CondaLockLoader],
    targets: dict[str, tuple[str, ...]],
    mappings: dict[str, str],
    expected: str,
) -> None:
    loader = locked_targets(targets)

    assert loader.resolve_platform_for("linux-64", platform_subdirs=mappings) == (
        expected,
        "linux-64",
    )


@pytest.mark.parametrize(
    "targets, error",
    [
        ({"win-64": ("win-64",)}, PlatformError),
        ({"unknown": ()}, LockfileIntegrityError),
        ({"unknown": ("noarch",)}, LockfileIntegrityError),
        ({"mixed": ("linux-64", "win-64")}, LockfileIntegrityError),
    ],
    ids=["unsupported", "unknown-empty", "unknown-noarch", "mixed-subdirs"],
)
def test_locked_platform_selection_distinguishes_unsupported_and_invalid(
    locked_targets: Callable[[dict[str, tuple[str, ...]]], CondaLockLoader],
    targets: dict[str, tuple[str, ...]],
    error: type[Exception],
) -> None:
    loader = locked_targets(targets)

    with pytest.raises(error):
        loader.resolve_platform_for("linux-64")


@pytest.mark.parametrize(
    "mutation",
    ["missing-environment", "missing-record", "external-ref", "wrong-metadata"],
)
def test_locked_platform_selection_does_not_skip_invalid_targets(
    locked_targets: Callable[[dict[str, tuple[str, ...]]], CondaLockLoader],
    mutation: str,
) -> None:
    loader = locked_targets({"foreign": ("win-64",)})
    data = loader._data
    if mutation == "missing-environment":
        data["environments"].clear()
    elif mutation == "missing-record":
        data["packages"].clear()
    elif mutation == "external-ref":
        data["environments"]["default"]["packages"]["foreign"] = [{"pypi": "bad"}]
    else:
        data["packages"][0]["subdir"] = "linux-64"

    with pytest.raises((ValueError, LockfileIntegrityError)):
        loader.resolve_platform_for("linux-64")


@pytest.mark.parametrize("scope", ["targets", "environments"])
@pytest.mark.parametrize(
    "limit, value, match",
    [
        ("MAX_LOCKFILE_BATCH_TARGETS", 2, "target count"),
        ("MAX_LOCKFILE_BATCH_PACKAGE_REFS", 2, "package references"),
        ("MAX_LOCKFILE_BATCH_EXPANDED_ITEMS", 100, "expanded collection items"),
    ],
    ids=["target-count", "package-refs", "expanded-records"],
)
def test_locked_platform_selection_bounds_total_work(
    locked_targets: Callable[[dict[str, tuple[str, ...]]], CondaLockLoader],
    monkeypatch: pytest.MonkeyPatch,
    scope: str,
    limit: str,
    value: int,
    match: str,
) -> None:
    monkeypatch.setattr(lockfile_module, limit, value)
    loader = locked_targets(
        {
            f"foreign-{index}": ("win-64",)
            for index in range(4 if scope == "targets" else 1)
        }
    )
    data = loader._data
    data["packages"][0]["depends"] = [f"dependency-{index} >=1" for index in range(40)]
    if scope == "environments":
        environment = data["environments"]["default"]
        data["environments"] = {f"env-{index}": environment for index in range(4)}

    with pytest.raises(LockfileIntegrityError, match=match):
        for name in data["environments"]:
            try:
                loader.resolve_platform_for("linux-64", name)
            except PlatformError:
                pass


@pytest.mark.parametrize(
    ("mutation", "match"),
    [
        pytest.param(
            lambda data: data["environments"].pop("default"),
            "Environment 'default' is missing",
            id="missing-environment",
        ),
        pytest.param(
            lambda data: data["environments"]["default"]["packages"].pop("linux-64"),
            "does not include platform 'linux-64'",
            id="missing-platform",
        ),
        pytest.param(
            lambda data: data["packages"].pop(0),
            "has no top-level record",
            id="missing-package-record",
        ),
    ],
)
def test_conda_lock_loader_reconstruct_package_record_errors(
    selective_lock_data: dict,
    mutation,
    match: str,
) -> None:
    mutation(selective_lock_data)

    with pytest.raises(ValueError, match=match):
        CondaLockLoader.package_records_for_env_data(
            selective_lock_data,
            "default",
            "linux-64",
        )


def test_conda_lock_loader_seeds_prefix_metadata_and_requested_history(
    tmp_path: Path,
    selective_lock_data: dict,
) -> None:
    prefix = tmp_path / "metadata-prefix"

    records = CondaLockLoader.seed_prefix_from_data(
        selective_lock_data,
        "default",
        "linux-64",
        prefix,
        [MatchSpec("python >=3.10")],
    )

    assert [record.name for record in records] == ["python", "certifi"]
    prefix_data = PrefixData(str(prefix))
    assert prefix_data.get("python").version == "3.10.0"
    assert prefix_data.get("certifi").subdir == "noarch"
    requested = History(str(prefix)).get_requested_specs_map()
    assert set(requested) == {"python"}
    assert str(requested["python"].version) == ">=3.10"


def test_conda_lock_loader_preserves_rich_requested_history(
    tmp_path: Path,
    selective_lock_data: dict,
) -> None:
    prefix = tmp_path / "metadata-prefix"
    spec = MatchSpec(
        name="python",
        channel="conda-forge",
        subdir="linux-64",
        version="3.10.0",
        build="h1_0",
        sha256="a" * 64,
    )

    CondaLockLoader.seed_prefix_from_data(
        selective_lock_data,
        "default",
        "linux-64",
        prefix,
        [spec],
    )

    assert History(str(prefix)).get_requested_specs_map()["python"] == spec


def test_conda_lock_loader_replace_solutions_preserves_and_canonicalizes(
    selective_lock_data: dict,
) -> None:
    channel = "https://conda.anaconda.org/conda-forge"
    python_new = f"{channel}/linux-64/python-3.12.0-h3_0.conda"
    certifi = f"{channel}/noarch/certifi-2026.1-pyhd_0.conda"
    certifi_record = next(
        record
        for record in selective_lock_data["packages"]
        if record.get("conda") == certifi
    )
    certifi_record.update(
        {
            "url": certifi_record.pop("conda"),
            "pypi": "https://files.example.test/stale.whl",
            "depends": ["python"],
            "license_family": "Other",
        }
    )
    baseline = deepcopy(selective_lock_data)
    updated = _SolvedEnvironment(
        name="default",
        platform="linux-64",
        package_platform="linux-64",
        config=EnvironmentConfig(channels=(channel,)),
        explicit_packages=[
            _FakePkg("python", python_new),
            _FakePkg(
                "certifi",
                certifi,
                depends=["openssl"],
                license="ISC",
            ),
        ],
    )

    result = CondaLockLoader.replace_solutions(selective_lock_data, [updated])

    assert selective_lock_data == baseline
    assert result["environments"]["default"]["packages"]["linux-64"] == [
        {"conda": certifi},
        {"conda": python_new},
    ]
    assert (
        result["environments"]["default"]["packages"]["osx-arm64"]
        == baseline["environments"]["default"]["packages"]["osx-arm64"]
    )
    assert result["environments"]["test"] == baseline["environments"]["test"]
    referenced_urls = [
        record.get("conda") or record.get("pypi") for record in result["packages"]
    ]
    assert referenced_urls.count(certifi) == 1
    assert python_new in referenced_urls
    assert f"{channel}/linux-64/python-3.10.0-h1_0.conda" not in referenced_urls
    assert f"{channel}/noarch/orphan-1.0-0.conda" not in referenced_urls
    merged_certifi = next(
        record for record in result["packages"] if record.get("conda") == certifi
    )
    assert merged_certifi == {
        "conda": certifi,
        "sha256": "a" * 64,
        "md5": "d" * 32,
        "depends": ["openssl"],
        "license": "ISC",
        "license_family": "Other",
    }


def test_conda_lock_loader_replace_solutions_redacts_legacy_baseline(
    selective_lock_data: dict,
) -> None:
    channel = "https://conda.anaconda.org/conda-forge"
    clean_pytest = f"{channel}/linux-64/pytest-8.0.0-py_0.conda"
    credential_channel = (
        "HTTPS://legacy-user:legacy-password@conda.anaconda.org/"
        "t/legacy-token/conda-forge?legacy-query=secret#legacy-fragment"
    )
    credential_pytest = (
        "HTTPS://legacy-user:legacy-password@conda.anaconda.org/"
        "t/legacy-token/conda-forge/linux-64/pytest-8.0.0-py_0.conda"
        "?legacy-query=secret#legacy-fragment"
    )
    test_environment = selective_lock_data["environments"]["test"]
    test_environment["channels"] = [credential_channel]
    test_environment["packages"]["linux-64"][0]["conda"] = credential_pytest
    for record in selective_lock_data["packages"]:
        if record.get("conda") == clean_pytest:
            record["conda"] = credential_pytest
            break
    baseline = deepcopy(selective_lock_data)
    certifi = f"{channel}/noarch/certifi-2026.1-pyhd_0.conda"
    updated = _SolvedEnvironment(
        name="default",
        platform="linux-64",
        package_platform="linux-64",
        config=EnvironmentConfig(channels=(channel,)),
        explicit_packages=[
            _FakePkg(
                "python",
                f"{channel}/linux-64/python-3.12.0-h3_0.conda",
            ),
            _FakePkg("certifi", certifi),
        ],
    )

    result = CondaLockLoader.replace_solutions(selective_lock_data, [updated])

    redacted_pytest = (
        "HTTPS://conda.anaconda.org/conda-forge/linux-64/pytest-8.0.0-py_0.conda"
    )
    assert selective_lock_data == baseline
    assert result["environments"]["test"]["channels"] == [
        {"url": "HTTPS://conda.anaconda.org/conda-forge"}
    ]
    assert result["environments"]["test"]["packages"]["linux-64"][0] == {
        "conda": redacted_pytest
    }
    assert any(record.get("conda") == redacted_pytest for record in result["packages"])
    serialized = repr(result)
    for secret in (
        "legacy-user",
        "legacy-password",
        "legacy-token",
        "legacy-query",
        "legacy-fragment",
    ):
        assert secret not in serialized


def test_conda_lock_loader_redacts_unknown_url_fields() -> None:
    data = {
        "version": 1,
        "metadata": {
            "mirror": "https://user:password@repo.example/t/token/channel?secret=yes"
        },
    }

    result = CondaLockLoader.redact_data_urls(data)

    assert result["metadata"]["mirror"] == "https://repo.example/channel"
    assert data["metadata"]["mirror"].startswith("https://user:password@")


@pytest.fixture(params=["in-memory", "yaml"])
def lockfile_data_source(
    request: pytest.FixtureRequest,
) -> Callable[[dict[str, Any]], dict[str, Any]]:
    def prepare(data: dict[str, Any]) -> dict[str, Any]:
        if request.param == "yaml":
            content = io.StringIO()
            yaml_dump(data, content)
            return load_lockfile_data(content.getvalue())
        return data

    return prepare


@pytest.mark.parametrize("container_type", ["mapping", "sequence"])
def test_conda_lock_loader_redacts_shared_containers_once(
    monkeypatch: pytest.MonkeyPatch,
    lockfile_data_source: Callable[[dict[str, Any]], dict[str, Any]],
    container_type: str,
) -> None:
    url = "https://user:password@repo.example/t/token/channel?secret=yes"
    leaf: dict[str, Any] | list[Any] = (
        {"url": url} if container_type == "mapping" else [url]
    )
    graph = leaf
    for _ in range(10):
        graph = (
            {"left": graph, "right": graph}
            if container_type == "mapping"
            else [graph, graph]
        )
    data = lockfile_data_source({"version": 1, "metadata": graph, "leaf": leaf})
    baseline = deepcopy(data)
    calls: list[str] = []
    original_redact_url = lockfile_module.redact_url

    def record_redaction(value: str) -> str:
        calls.append(value)
        return original_redact_url(value)

    monkeypatch.setattr(lockfile_module, "redact_url", record_redaction)

    result = CondaLockLoader.redact_data_urls(data)

    assert calls == [url]
    assert data == baseline
    assert not lockfile_module.has_url_credentials_in_data(result)
    current = result["metadata"]
    for _ in range(10):
        left, right = (
            (current["left"], current["right"])
            if container_type == "mapping"
            else current
        )
        assert left is right
        current = left
    assert current is result["leaf"]
    assert current == (
        {"url": "https://repo.example/channel"}
        if container_type == "mapping"
        else ["https://repo.example/channel"]
    )


@pytest.mark.parametrize("container_type", ["mapping", "sequence"])
def test_conda_lock_loader_redacts_cyclic_in_memory_data_once(
    monkeypatch: pytest.MonkeyPatch,
    container_type: str,
) -> None:
    url = "https://user:password@repo.example/channel"
    container: dict[str, Any] | list[Any]
    if container_type == "mapping":
        container = {"url": url}
        container["self"] = container
    else:
        container = [url]
        container.append(container)
    data = {"version": 1, "metadata": container}
    calls: list[str] = []
    original_redact_url = lockfile_module.redact_url

    def record_redaction(value: str) -> str:
        calls.append(value)
        assert len(calls) == 1, "Revisited a cyclic container"
        return original_redact_url(value)

    monkeypatch.setattr(lockfile_module, "redact_url", record_redaction)

    result = CondaLockLoader.redact_data_urls(data)

    assert calls == [url]
    assert not lockfile_module.has_url_credentials_in_data(result)
    redacted = result["metadata"]
    assert redacted is not container
    if isinstance(container, dict):
        assert redacted["self"] is redacted
        assert redacted["url"] == "https://repo.example/channel"
        assert container["self"] is container
        assert container["url"] == url
    else:
        assert redacted[1] is redacted
        assert redacted[0] == "https://repo.example/channel"
        assert container[1] is container
        assert container[0] == url


@pytest.mark.parametrize(
    ("alias_type", "entry_type"),
    [
        ("environment", "string"),
        ("environment", "mapping"),
        ("channels", "string"),
        ("channels", "mapping"),
        ("entry", "mapping"),
    ],
    ids=[
        "environment-string",
        "environment-mapping",
        "channels-string",
        "channels-mapping",
        "entry-mapping",
    ],
)
def test_conda_lock_loader_normalizes_shared_channels_once(
    monkeypatch: pytest.MonkeyPatch,
    lockfile_data_source: Callable[[dict[str, Any]], dict[str, Any]],
    alias_type: str,
    entry_type: str,
) -> None:
    urls = [f"https://user:password@repo.example/channel-{index}" for index in range(4)]
    channels = urls if entry_type == "string" else [{"url": url} for url in urls]
    environment = {"channels": channels}
    data = lockfile_data_source(
        {
            "version": 1,
            "environments": {
                f"env-{index}": (
                    environment
                    if alias_type == "environment"
                    else {
                        "channels": list(channels)
                        if alias_type == "entry"
                        else channels
                    }
                )
                for index in range(32)
            },
        }
    )
    baseline = deepcopy(data)
    calls: list[str] = []
    original_redact_channel_name = lockfile_module.redact_channel_name

    def record_redaction(value: str) -> str:
        calls.append(value)
        return original_redact_channel_name(value)

    monkeypatch.setattr(lockfile_module, "redact_channel_name", record_redaction)

    result = CondaLockLoader.redact_data_urls(data)

    assert calls == urls
    assert data == baseline
    assert not lockfile_module.has_url_credentials_in_data(result)
    first_environment = result["environments"]["env-0"]
    assert first_environment["channels"] == [
        {"url": f"https://repo.example/channel-{index}"} for index in range(4)
    ]
    for current in result["environments"].values():
        if alias_type != "entry":
            assert current["channels"] is first_environment["channels"]
        assert current["channels"] == first_environment["channels"]
        if alias_type == "environment":
            assert current is first_environment


def test_conda_lock_loader_rejects_credentials_in_structured_metadata() -> None:
    data = {
        "version": 1,
        "metadata": {"note": "fetch https://user:password@repo.example/channel"},
    }

    with pytest.raises(ValueError, match="structured metadata"):
        CondaLockLoader.redact_data_urls(data)


@pytest.mark.parametrize(
    "placement",
    [
        "mapping-value",
        "sequence-value",
        "mapping-key",
        "channel-string",
        "channel-mapping",
    ],
)
def test_conda_lock_loader_processes_scalar_aliases_once(
    monkeypatch: pytest.MonkeyPatch,
    placement: str,
) -> None:
    value = (
        "metadata-" * 512
        if placement == "mapping-key"
        else ("https://user:password@repo.example/t/token/" + "channel-" * 512)
    )
    entry = {
        "mapping-value": "{value: *scalar}",
        "sequence-value": "[*scalar]",
        "mapping-key": "{*scalar : safe}",
        "channel-string": "{channels: [*scalar]}",
        "channel-mapping": "{channels: [{url: *scalar}]}",
    }[placement]
    content = f"version: 1\nscalar: &scalar {value}\n"
    if placement.startswith("channel"):
        content += "environments:\n" + "".join(
            f"  env-{index}: {entry}\n" for index in range(32)
        )
    else:
        content += "metadata:\n" + f"  - {entry}\n" * 32
    data = load_lockfile_data(content)
    scalar = data["scalar"]
    calls = dict.fromkeys(
        ("redact_url", "redact_channel_name", "has_url_credentials"), 0
    )
    for name in calls:
        original = getattr(lockfile_module, name)

        def record(value: str, *, original=original, name=name):
            if value == scalar:
                calls[name] += 1
            return original(value)

        monkeypatch.setattr(lockfile_module, name, record)

    result = CondaLockLoader.redact_data_urls(data)

    assert calls["redact_url"] == 1
    assert calls["redact_channel_name"] == int(placement.startswith("channel"))
    assert calls["has_url_credentials"] == int(placement == "mapping-key")
    assert data["scalar"] == value
    assert not lockfile_module.has_url_credentials_in_data(result)
    expected = (
        value
        if placement == "mapping-key"
        else ("https://repo.example/" + "channel-" * 512)
    )
    assert result["scalar"] == expected
    if placement.startswith("channel"):
        assert all(
            env["channels"] == [{"url": expected}]
            for env in result["environments"].values()
        )
    else:
        expected_entry = {
            "mapping-value": {"value": expected},
            "sequence-value": [expected],
            "mapping-key": {expected: "safe"},
        }[placement]
        assert result["metadata"] == [expected_entry] * 32


@pytest.mark.parametrize("operation", ["parse", "redact"])
@pytest.mark.parametrize("placement", ["mapping-key", "package-url", "metadata"])
@pytest.mark.parametrize("references", [1, 8], ids=["within-limit", "over-limit"])
def test_lockfile_limits_expanded_scalar_text(
    monkeypatch: pytest.MonkeyPatch,
    operation: str,
    placement: str,
    references: int,
) -> None:
    value = "https://repo.example/" + "a" * 256
    entry = {
        "mapping-key": "{*scalar : safe}",
        "package-url": "{conda: *scalar}",
        "metadata": "{metadata: *scalar}",
    }[placement]
    content = f"scalar: &scalar {value}\npackages:\n" + f"  - {entry}\n" * references
    data = load_lockfile_data(content)
    monkeypatch.setattr(lockfile_module, "MAX_LOCKFILE_BYTES", 1024)
    assert len(content.encode()) < 1024

    if references == 8:
        with pytest.raises(ValueError, match="string content"):
            if operation == "parse":
                load_lockfile_data(content)
            else:
                CondaLockLoader.redact_data_urls(data)
    elif operation == "parse":
        assert load_lockfile_data(content) == data
    else:
        assert CondaLockLoader.redact_data_urls(data) == data


@pytest.fixture
def fake_solver_factory(monkeypatch: pytest.MonkeyPatch):
    """Replace ``ResolvedEnvironment.solve_for_platform`` with a deterministic stub.

    The stub returns one package per ``(env, platform)`` pair whose URL
    encodes both, so tests can assert platform-specific records landed
    in the right slots of the lockfile.  Each call is recorded so tests
    can assert the order and platform targets passed through.
    """
    calls: list[tuple[str, str]] = []

    def _factory(failures: set[tuple[str, str]] | None = None) -> list:
        failures = failures or set()

        def fake_solve(self, platform, *, prefix):
            calls.append((self.name, platform))
            if (self.name, platform) in failures:
                raise SolveError(self.name, "unsatisfiable", platform=platform)
            return [
                _FakePkg(
                    "python",
                    "https://conda.anaconda.org/conda-forge/"
                    f"{platform}/python-{self.name}-{platform}.conda",
                ),
            ]

        monkeypatch.setattr(ResolvedEnvironment, "solve_for_platform", fake_solve)
        return calls

    return _factory


@pytest.fixture
def resolved_envs_factory():
    """Build a ``{name: ResolvedEnvironment}`` dict from a minimal spec.

    Each keyword argument is an environment name mapped to the list of
    declared platforms (or ``None`` for "no declared platforms, fall
    back to the host at lock time"):

        resolved_envs_factory(default=["linux-64", "osx-arm64"], test=["linux-64"])
    """

    def _factory(**envs: list[str] | None) -> dict[str, ResolvedEnvironment]:
        return {
            name: ResolvedEnvironment(
                name=name,
                channels=[Channel("conda-forge")],
                platforms=platforms,
            )
            for name, platforms in envs.items()
        }

    return _factory


@pytest.mark.parametrize("omitted", ["environment", "platform"])
@pytest.mark.parametrize("stale", [False, True], ids=["valid", "stale"])
def test_render_lockfile_checks_retained_targets_once(
    workspace_ctx_factory,
    lockfile_data_factory,
    monkeypatch: pytest.MonkeyPatch,
    omitted: str,
    stale: bool,
) -> None:
    dependencies = {"python": MatchSpec("python >=4" if stale else "python >=3")}
    config = WorkspaceConfig(
        channels=[Channel("conda-forge")],
        platforms=["linux-64", "osx-arm64"],
        environments={"default": Environment(name="default")},
    )
    data = lockfile_data_factory()
    if omitted == "environment":
        config.environments["retained"] = Environment(
            name="retained", conda_dependencies=dependencies
        )
        data["environments"]["retained"] = data["environments"]["default"]
    else:
        config.environments["default"].target_conda_dependencies = {
            "osx-arm64": dependencies
        }
    resolved = {"default": resolve_environment(config, "default")}
    resolved["default"].platforms = ["linux-64"]
    original_resolve = resolver_module.resolve_environment
    resolved_names: list[str] = []

    def record_resolve(config, name, platform=None, **kwargs):
        resolved_names.append(name)
        return original_resolve(config, name, platform, **kwargs)

    monkeypatch.setattr(resolver_module, "resolve_environment", record_resolve)
    ctx = workspace_ctx_factory(platform="linux-64")
    if stale:
        with pytest.raises(LockfileStaleError, match="python"):
            render_lockfile(
                ctx, resolved, config=config, baseline_data=data, update_targets={}
            )
    else:
        render_lockfile(
            ctx, resolved, config=config, baseline_data=data, update_targets={}
        )
    assert resolved_names == list(config.environments)


def test_render_lockfile_selective_update_only_replaces_target(
    workspace_ctx_factory: Callable[..., WorkspaceContext],
    selective_lock_data: dict,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    channel = "https://conda.anaconda.org/conda-forge"
    python_new = f"{channel}/linux-64/python-3.12.0-h3_0.conda"
    certifi = f"{channel}/noarch/certifi-2026.1-pyhd_0.conda"
    ctx = workspace_ctx_factory(platform="linux-64", env_names=["default", "test"])
    resolved_envs = {
        "default": ResolvedEnvironment(
            name="default",
            channels=[Channel(channel)],
            platforms=["linux-64", "osx-arm64"],
            conda_dependencies={"python": MatchSpec("python >=3.10")},
            pypi_dependencies={
                "certifi": PyPIDependency(name="certifi", spec=">=2026")
            },
        ),
        "test": ResolvedEnvironment(
            name="test",
            channels=[Channel(channel)],
            platforms=["linux-64"],
            conda_dependencies={"pytest": MatchSpec("pytest >=8")},
        ),
    }
    baseline = deepcopy(selective_lock_data)
    calls: list[tuple[str, str, Path, set[str], str, set[str]]] = []
    monkeypatch.setattr(
        "conda_workspaces.envs._build_pypi_specs",
        lambda resolved: [MatchSpec("certifi >=2026")],
    )

    def fake_solve(self, platform, *, prefix, update_names=None):
        prefix = Path(prefix)
        requested = History(str(prefix)).get_requested_specs_map()
        installed = PrefixData(str(prefix))
        calls.append(
            (
                self.name,
                platform,
                prefix,
                set(update_names or ()),
                installed.get("python").version,
                set(requested),
            )
        )
        return [
            _FakePkg("certifi", certifi),
            _FakePkg("python", python_new),
        ]

    monkeypatch.setattr(ResolvedEnvironment, "solve_for_platform", fake_solve)
    progress: list[tuple[str, str]] = []

    content = render_lockfile(
        ctx,
        resolved_envs,
        baseline_data=selective_lock_data,
        update_targets={("default", "linux-64"): {"python"}},
        progress=lambda name, platform: progress.append((name, platform)),
    )

    assert selective_lock_data == baseline
    assert progress == [("default", "linux-64")]
    assert len(calls) == 1
    name, platform, solve_prefix, update_names, version, requested = calls[0]
    assert (name, platform, update_names, version, requested) == (
        "default",
        "linux-64",
        {"python"},
        "3.10.0",
        {"certifi", "python"},
    )
    assert not solve_prefix.exists()
    assert not any(prefix == solve_prefix for prefix, _ in PrefixData._cache_)

    result = load_lockfile_data(content)
    assert result["environments"]["default"]["packages"]["linux-64"] == [
        {"conda": certifi},
        {"conda": python_new},
    ]
    assert (
        result["environments"]["default"]["packages"]["osx-arm64"]
        == baseline["environments"]["default"]["packages"]["osx-arm64"]
    )
    assert result["environments"]["test"] == baseline["environments"]["test"]


def test_render_lockfile_reuses_prepared_baseline_for_multiple_update_targets(
    workspace_ctx_factory: Callable[..., WorkspaceContext],
    resolved_envs_factory,
    selective_lock_data: dict,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ctx = workspace_ctx_factory(env_names=["default", "test"])
    resolved = resolved_envs_factory(
        default=["linux-64", "osx-arm64"], test=["linux-64"]
    )
    seeded_loaders: list[CondaLockLoader] = []
    environment_expansions: list[int] = []
    selected_records: list[int] = []
    baseline_copies = 0
    original_seed = CondaLockLoader.seed_prefix_from_data
    original_redact = CondaLockLoader.redact_data_urls
    original_consume = parsing_module.DocumentExpansionBudget.consume

    def record_seed(data, *args, **kwargs):
        assert isinstance(data, CondaLockLoader)
        seeded_loaders.append(data)
        return original_seed(data, *args, **kwargs)

    def record_redaction(data: dict[str, Any]) -> dict[str, Any]:
        nonlocal baseline_copies
        if data is selective_lock_data:
            baseline_copies += 1
        return original_redact(data)

    def record_expansion(
        budget: parsing_module.DocumentExpansionBudget,
        value: object,
        *,
        label: str,
    ) -> None:
        if isinstance(value, dict) and set(value) == {"environment"}:
            environment_expansions.append(
                sum(len(refs) for refs in value["environment"]["packages"].values())
            )
        elif isinstance(value, dict) and set(value) == {"packages"}:
            selected_records.append(len(value["packages"]))
        return original_consume(budget, value, label=label)

    def solve(self, platform, *, prefix, update_names=None):
        package = "python" if self.name == "default" else "pytest"
        return [
            _FakePkg(
                package,
                f"https://conda.anaconda.org/conda-forge/{platform}/"
                f"{package}-9.0-0.conda",
            )
        ]

    monkeypatch.setattr(CondaLockLoader, "seed_prefix_from_data", record_seed)
    monkeypatch.setattr(
        CondaLockLoader, "redact_data_urls", staticmethod(record_redaction)
    )
    monkeypatch.setattr(ResolvedEnvironment, "solve_for_platform", solve)
    monkeypatch.setattr(
        parsing_module.DocumentExpansionBudget, "consume", record_expansion
    )

    rendered = render_lockfile(
        ctx,
        resolved,
        baseline_data=selective_lock_data,
        update_targets={
            ("default", "linux-64"): {"python"},
            ("default", "osx-arm64"): {"python"},
            ("test", "linux-64"): {"pytest"},
        },
    )

    assert len(seeded_loaders) == 3
    assert seeded_loaders[0] is seeded_loaders[1] is seeded_loaders[2]
    assert baseline_copies == 1
    assert environment_expansions == [5, 2]
    assert selected_records == [2, 2, 2]
    updated = load_lockfile_data(rendered)
    for name, platform, package in (
        ("default", "linux-64", "python"),
        ("default", "osx-arm64", "python"),
        ("test", "linux-64", "pytest"),
    ):
        refs = updated["environments"][name]["packages"][platform]
        assert any(f"{package}-9.0-0.conda" in ref["conda"] for ref in refs)


@pytest.mark.parametrize(
    ("target_count", "rejected"),
    [(2, False), (4, True)],
    ids=["within-expanded-limit", "aliased-targets-exceed-limit"],
)
def test_prepared_lockfile_checks_expanded_environment_once(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    target_count: int,
    rejected: bool,
) -> None:
    url = "https://repo.example.test/channel/linux-64/python-3.12.0-0.conda"
    targets = f"      target-0: &refs\n      - conda: {url}\n"
    targets += "".join(
        f"      target-{index}: *refs\n" for index in range(1, target_count)
    )
    content = (
        "version: 1\n"
        "environments:\n"
        "  default:\n"
        "    channels:\n"
        "    - url: https://repo.example.test/channel\n"
        "    packages:\n"
        f"{targets}"
        "packages:\n"
        f"- conda: {url}\n"
        f"  sha256: {'a' * 64}\n"
    )
    monkeypatch.setattr(lockfile_module, "MAX_LOCKFILE_ITEMS", 20)
    data = load_lockfile_data(content)
    loader = CondaLockLoader(tmp_path / LOCKFILE_NAME, data=data)

    if rejected:
        with pytest.raises(ValueError, match="expanded collection items"):
            loader.package_records_for(
                "default", "target-0", package_platform="linux-64"
            )
    else:
        records = loader.package_records_for(
            "default", "target-0", package_platform="linux-64"
        )
        assert len(records) == 1
        assert records[0].name == "python"


@pytest.mark.parametrize("change", ["add", "remove", "rich-target"])
def test_render_lockfile_preserves_existing_platform_solutions(
    workspace_ctx_factory: Callable[..., WorkspaceContext],
    selective_lock_data: dict,
    resolved_envs_factory,
    monkeypatch: pytest.MonkeyPatch,
    change: str,
) -> None:
    channel = "https://conda.anaconda.org/conda-forge"
    certifi = f"{channel}/noarch/certifi-2026.1-pyhd_0.conda"
    selective_lock_data["metadata"] = {"source": "existing lock"}
    selective_lock_data["environments"]["default"]["metadata"] = {"retain": True}
    shared_record = next(
        record
        for record in selective_lock_data["packages"]
        if record.get("conda") == certifi
    )
    shared_record["license"] = "original metadata"
    baseline = deepcopy(selective_lock_data)
    added = "linux-64-cuda" if change == "rich-target" else "win-64"
    platforms = ["linux-64"]
    if change != "remove":
        platforms.extend(["osx-arm64", added])
    resolved = resolved_envs_factory(default=platforms, test=["linux-64"])
    resolved["default"].platform_subdirs[added] = (
        "linux-64" if change == "rich-target" else "win-64"
    )
    calls: list[tuple[str, str]] = []

    def solve(self, platform, *, prefix):
        calls.append((self.name, platform))
        return [
            _FakePkg("certifi", certifi, md5="d" * 32, license="new metadata"),
            _FakePkg("python", f"{channel}/{platform}/python-3.12.0-new_0.conda"),
        ]

    monkeypatch.setattr(ResolvedEnvironment, "solve_for_platform", solve)
    ctx = workspace_ctx_factory(env_names=["default", "test"])

    result = load_lockfile_data(
        render_lockfile(
            ctx,
            resolved,
            baseline_data=selective_lock_data,
            preserve_existing=True,
        )
    )

    assert selective_lock_data == baseline
    assert calls == (
        []
        if change == "remove"
        else [("default", "linux-64" if change == "rich-target" else "win-64")]
    )
    assert result["metadata"] == baseline["metadata"]
    assert result["environments"]["test"] == baseline["environments"]["test"]
    result_env = result["environments"]["default"]
    assert result_env["metadata"] == baseline["environments"]["default"]["metadata"]
    assert set(result_env["packages"]) == set(platforms)
    for target in set(platforms) & {"linux-64", "osx-arm64"}:
        assert (
            result_env["packages"][target]
            == baseline["environments"]["default"]["packages"][target]
        )
    packages = {
        record.get("conda") or record.get("pypi"): record
        for record in result["packages"]
    }
    assert packages[certifi] == shared_record
    assert f"{channel}/noarch/orphan-1.0-0.conda" not in packages
    if change == "remove":
        assert f"{channel}/osx-arm64/python-3.10.0-h2_0.conda" not in packages


@pytest.mark.parametrize("failure", ["solve", "shared-hash-conflict"])
def test_render_lockfile_preservation_failure_keeps_baseline(
    workspace_ctx_factory: Callable[..., WorkspaceContext],
    selective_lock_data: dict,
    resolved_envs_factory,
    monkeypatch: pytest.MonkeyPatch,
    failure: str,
) -> None:
    baseline = deepcopy(selective_lock_data)
    prefixes: list[Path] = []

    def solve(self, platform, *, prefix):
        prefixes.append(Path(prefix))
        if failure == "solve":
            raise SolveError(self.name, "unsatisfiable", platform=platform)
        return [
            _FakePkg(
                "certifi",
                "https://conda.anaconda.org/conda-forge/noarch/certifi-2026.1-pyhd_0.conda",
                md5="f" * 32,
            )
        ]

    monkeypatch.setattr(ResolvedEnvironment, "solve_for_platform", solve)
    error = SolveError if failure == "solve" else ValueError
    match = "unsatisfiable" if failure == "solve" else "Conflicting package metadata"
    with pytest.raises(error, match=match):
        render_lockfile(
            workspace_ctx_factory(env_names=["default", "test"]),
            resolved_envs_factory(
                default=["linux-64", "osx-arm64", "win-64"], test=["linux-64"]
            ),
            baseline_data=selective_lock_data,
            preserve_existing=True,
        )

    assert selective_lock_data == baseline
    assert len(prefixes) == 1
    assert not prefixes[0].exists()
    assert not any(prefix == prefixes[0] for prefix, _ in PrefixData._cache_)


@pytest.mark.parametrize(
    "options",
    [
        {},
        {"baseline_data": {}, "update_targets": {}},
        {"baseline_data": {}, "platforms": ("linux-64",)},
        {"baseline_data": {}, "skip_unsolvable": True},
    ],
    ids=[
        "missing-baseline",
        "selective-updates",
        "partial-platforms",
        "partial-solves",
    ],
)
def test_render_lockfile_rejects_incomplete_preservation_modes(
    workspace_ctx_factory: Callable[..., WorkspaceContext],
    options: dict,
) -> None:
    with pytest.raises(ValueError, match="preserv"):
        render_lockfile(workspace_ctx_factory(), {}, preserve_existing=True, **options)


@pytest.mark.parametrize("failure", ["seed", "missing-root", "solve"])
def test_render_lockfile_releases_temporary_prefix_after_update_failure(
    workspace_ctx_factory: Callable[..., WorkspaceContext],
    selective_lock_data: dict,
    monkeypatch: pytest.MonkeyPatch,
    failure: str,
) -> None:
    ctx = workspace_ctx_factory(platform="linux-64")
    resolved = ResolvedEnvironment(
        name="default",
        channels=[Channel("conda-forge")],
        platforms=["linux-64"],
        conda_dependencies={"python": MatchSpec("python >=3.10")},
    )
    prefixes: list[Path] = []
    original_seed = CondaLockLoader.seed_prefix_from_data
    baseline = deepcopy(selective_lock_data)

    def seed(data, name, target, prefix, requested_specs, **kwargs):
        prefixes.append(prefix)
        records = original_seed(data, name, target, prefix, requested_specs, **kwargs)
        if failure == "seed":
            raise ValueError("seed failed")
        return records

    def solve(self, platform, *, prefix, update_names=None):
        raise SolveError(self.name, "solve failed", platform=platform)

    monkeypatch.setattr(CondaLockLoader, "seed_prefix_from_data", seed)
    monkeypatch.setattr(ResolvedEnvironment, "solve_for_platform", solve)
    update_names = {"absent"} if failure == "missing-root" else {"python"}
    error = SolveError if failure == "solve" else LockfileIntegrityError
    match = "missing requested roots" if failure == "missing-root" else failure

    with pytest.raises(error, match=match):
        render_lockfile(
            ctx,
            {"default": resolved},
            baseline_data=selective_lock_data,
            update_targets={("default", "linux-64"): update_names},
        )

    assert len(prefixes) == 1
    assert not prefixes[0].exists()
    assert not any(prefix == prefixes[0] for prefix, _ in PrefixData._cache_)
    assert selective_lock_data == baseline


def test_write_lockfile_writes_rendered_content(
    workspace_ctx_factory: Callable[..., WorkspaceContext],
) -> None:
    ctx = workspace_ctx_factory()

    result = write_lockfile(ctx, "version: 1\n")

    assert result == lockfile_path(ctx)
    assert result.read_text(encoding="utf-8") == "version: 1\n"


@pytest.mark.parametrize("mutation", ["rewrite", "replace"])
def test_write_lockfile_rejects_changed_default_generation(
    workspace_ctx_factory: Callable[..., WorkspaceContext],
    monkeypatch: pytest.MonkeyPatch,
    mutation: str,
) -> None:
    ctx = workspace_ctx_factory()
    output = lockfile_path(ctx)
    output.write_text("original", encoding="utf-8")
    concurrent = "concurrent"
    atomic_write_text = lockfile_module.atomic_write_text

    def replace_before_publication(path: Path, content: str, **kwargs) -> None:
        if mutation == "rewrite":
            output.write_text(concurrent, encoding="utf-8")
        else:
            replacement = output.with_name("replacement.lock")
            replacement.write_text(concurrent, encoding="utf-8")
            replacement.replace(output)
        atomic_write_text(path, content, **kwargs)

    monkeypatch.setattr(
        lockfile_module,
        "atomic_write_text",
        replace_before_publication,
    )

    with pytest.raises(ValueError, match="changed before writing"):
        write_lockfile(ctx, "version: 1\n")

    assert output.read_text(encoding="utf-8") == concurrent


def test_write_lockfile_does_not_follow_raced_symlink(
    tmp_path: Path,
    workspace_ctx_factory: Callable[..., WorkspaceContext],
    race_symlink_on_publish: Callable[[Path, Path], list[bool]],
) -> None:
    ctx = workspace_ctx_factory()
    output = tmp_path / LOCKFILE_NAME
    outside = tmp_path / "outside.lock"
    outside.write_text("keep\n", encoding="utf-8")
    raced = race_symlink_on_publish(output, outside)

    with pytest.raises(FileExistsError):
        write_lockfile(ctx, "version: 1\n")

    assert raced == [True]
    assert output.is_symlink()
    assert outside.read_text(encoding="utf-8") == "keep\n"


@pytest.mark.parametrize(
    ("envs", "host", "requested_platforms", "expected_pairs"),
    [
        pytest.param(
            {"default": ["linux-64", "osx-arm64"], "test": ["linux-64"]},
            "linux-64",
            None,
            {("default", "linux-64"), ("default", "osx-arm64"), ("test", "linux-64")},
            id="all-declared-platforms",
        ),
        pytest.param(
            {"default": None},
            "linux-64",
            None,
            {("default", "linux-64")},
            id="host-fallback-when-undeclared",
        ),
        pytest.param(
            {"default": ["linux-64", "osx-arm64"], "test": ["linux-64"]},
            "linux-64",
            ("osx-arm64",),
            {("default", "osx-arm64")},
            id="requested-platforms-intersect-declared",
        ),
    ],
)
def test_generate_lockfile_solves_expected_pairs(
    tmp_path: Path,
    workspace_ctx_factory: Callable[..., WorkspaceContext],
    fake_solver_factory,
    resolved_envs_factory,
    envs: dict[str, list[str] | None],
    host: str,
    requested_platforms: tuple[str, ...] | None,
    expected_pairs: set[tuple[str, str]],
) -> None:
    """Intersection of declared platforms with the requested subset."""
    ctx = workspace_ctx_factory(platform=host, env_names=list(envs))
    calls = fake_solver_factory()
    resolved_envs = resolved_envs_factory(**envs)

    result = generate_lockfile(ctx, resolved_envs, platforms=requested_platforms)
    assert result == tmp_path / LOCKFILE_NAME
    assert set(calls) == expected_pairs

    content = result.read_text(encoding="utf-8")
    assert f"version: {LOCKFILE_VERSION}" in content
    for env_name, platform in expected_pairs:
        assert f"python-{env_name}-{platform}.conda" in content


def test_generate_lockfile_rejects_custom_output_changed_during_rendering(
    tmp_path: Path,
    workspace_ctx_factory: Callable[..., WorkspaceContext],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ctx = workspace_ctx_factory()
    output = tmp_path / "custom.lock"
    output.write_text("original", encoding="utf-8")
    concurrent = "concurrent"

    def replace_output(*args, **kwargs) -> str:
        output.write_text(concurrent, encoding="utf-8")
        return "version: 1\nenvironments: {}\npackages: []\n"

    monkeypatch.setattr(lockfile_module, "render_lockfile", replace_output)

    with pytest.raises(ValueError, match="changed before writing"):
        generate_lockfile(ctx, {}, output_path=output)

    assert output.read_text(encoding="utf-8") == concurrent


@pytest.mark.parametrize("explicit_output", [False, True], ids=["default", "explicit"])
def test_generate_lockfile_rejects_symlink_output_before_solving(
    tmp_path: Path,
    workspace_ctx_factory: Callable[..., WorkspaceContext],
    fake_solver_factory,
    resolved_envs_factory,
    explicit_output: bool,
) -> None:
    ctx = workspace_ctx_factory(platform="linux-64", env_names=["default"])
    calls = fake_solver_factory()
    resolved_envs = resolved_envs_factory(default=["linux-64"])
    outside = tmp_path / "outside.lock"
    outside.write_text("keep\n", encoding="utf-8")
    output = tmp_path / ("fragment.lock" if explicit_output else LOCKFILE_NAME)
    output.symlink_to(outside)

    with pytest.raises(ValueError, match="symbolic link"):
        generate_lockfile(
            ctx,
            resolved_envs,
            output_path=output if explicit_output else None,
        )

    assert calls == []
    assert output.is_symlink()
    assert outside.read_text(encoding="utf-8") == "keep\n"


@pytest.mark.parametrize("explicit_output", [False, True], ids=["default", "explicit"])
@pytest.mark.parametrize("preexisting", [False, True], ids=["absent", "existing"])
def test_generate_lockfile_dry_run_preserves_output(
    tmp_path: Path,
    workspace_ctx_factory: Callable[..., WorkspaceContext],
    fake_solver_factory,
    resolved_envs_factory,
    snapshot_tree: SnapshotTree,
    explicit_output: bool,
    preexisting: bool,
) -> None:
    ctx = workspace_ctx_factory(platform="linux-64", env_names=["default"])
    calls = fake_solver_factory()
    resolved_envs = resolved_envs_factory(default=["linux-64"])
    output = (
        tmp_path / "fragments" / "conda.lock.linux-64"
        if explicit_output
        else tmp_path / LOCKFILE_NAME
    )
    if preexisting:
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_bytes(b"existing lock")
    before = snapshot_tree(tmp_path)

    result = generate_lockfile(
        ctx,
        resolved_envs,
        output_path=output if explicit_output else None,
        dry_run=True,
    )

    assert result == output
    assert calls == [("default", "linux-64")]
    assert snapshot_tree(tmp_path) == before


def test_generate_lockfile_dry_run_isolates_package_cache(
    tmp_path: Path,
    workspace_ctx_factory: Callable[..., WorkspaceContext],
    resolved_envs_factory,
    monkeypatch: pytest.MonkeyPatch,
    snapshot_tree: SnapshotTree,
) -> None:
    ctx = workspace_ctx_factory(platform="linux-64", env_names=["default"])
    resolved_envs = resolved_envs_factory(default=["linux-64"])
    configured_cache = tmp_path / "configured-pkgs"
    configured_cache.mkdir()
    (configured_cache / "keep.txt").write_bytes(b"keep")
    repodata_cache = configured_cache / "cache"
    repodata_cache.mkdir()
    (repodata_cache / "cached.json").write_bytes(b"cached")
    solver_caches: list[tuple[Path, ...]] = []

    def cache_writing_solve(self, platform, *, prefix):
        caches = tuple(Path(path) for path in conda_context.pkgs_dirs)
        cache = caches[0]
        assert (cache / "cache" / "cached.json").read_bytes() == b"cached"
        cache.mkdir(parents=True, exist_ok=True)
        (cache / "solver-write.txt").write_bytes(b"solver")
        solver_caches.append(caches)
        return [
            _FakePkg(
                "python",
                "https://conda.anaconda.org/conda-forge/"
                f"{platform}/python-{self.name}-{platform}.conda",
            )
        ]

    monkeypatch.setattr(
        ResolvedEnvironment,
        "solve_for_platform",
        cache_writing_solve,
    )

    with conda_context._override("_pkgs_dirs", (str(configured_cache),)):
        before = snapshot_tree(configured_cache)
        generate_lockfile(ctx, resolved_envs, dry_run=True)
        assert snapshot_tree(configured_cache) == before
        assert conda_context.pkgs_dirs == (str(configured_cache),)

    assert len(solver_caches) == 1
    assert solver_caches[0][1:] == (configured_cache,)
    assert not solver_caches[0][0].exists()


@pytest.mark.parametrize(
    "failure", [None, "raise", "skip"], ids=["success", "failure", "skip-unsolvable"]
)
def test_generate_lockfile_ignores_installed_prefix(
    workspace_ctx_factory: Callable[..., WorkspaceContext],
    resolved_envs_factory,
    selective_lock_data: dict,
    monkeypatch: pytest.MonkeyPatch,
    snapshot_tree: SnapshotTree,
    failure: str | None,
) -> None:
    ctx = workspace_ctx_factory(platform="osx-arm64")
    resolved_envs = resolved_envs_factory(default=["linux-64", "osx-arm64"])
    installed_prefix = ctx.env_prefix("default")
    CondaLockLoader.seed_prefix_from_data(
        selective_lock_data,
        "default",
        "osx-arm64",
        installed_prefix,
        [MatchSpec("python=3.10"), MatchSpec("certifi")],
    )
    before = snapshot_tree(installed_prefix)
    output = lockfile_path(ctx)
    output.write_bytes(b"previous lock")
    prefixes: list[Path] = []
    histories: list[dict[str, MatchSpec]] = []
    channel = "https://conda.anaconda.org/conda-forge"

    def fake_solve(self, platform, *, prefix):
        prefix = Path(prefix)
        prefixes.append(prefix)
        histories.append(History(str(prefix)).get_requested_specs_map())
        installed = list(PrefixData(str(prefix)).iter_records())
        if failure is not None and platform == "linux-64":
            raise SolveError(self.name, "solve failed", platform=platform)
        return installed or [
            _FakePkg("python", f"{channel}/{platform}/python-3.12.0-0.conda")
        ]

    monkeypatch.setattr(ResolvedEnvironment, "solve_for_platform", fake_solve)

    if failure == "raise":
        with pytest.raises(SolveError, match="solve failed"):
            generate_lockfile(ctx, resolved_envs)
        assert output.read_bytes() == b"previous lock"
    else:
        generate_lockfile(ctx, resolved_envs, skip_unsolvable=failure == "skip")
        result = load_lockfile_data(output.read_bytes())
        targets = ["osx-arm64"] if failure == "skip" else ["linux-64", "osx-arm64"]
        assert result["environments"]["default"]["packages"] == {
            platform: [{"conda": f"{channel}/{platform}/python-3.12.0-0.conda"}]
            for platform in targets
        }

    assert snapshot_tree(installed_prefix) == before
    assert histories == [{}] * len(prefixes)
    assert len(prefixes) == (1 if failure == "raise" else 2)
    assert len(set(prefixes)) == len(prefixes)
    assert all(not prefix.exists() for prefix in prefixes)
    assert not any(prefix in prefixes for prefix, _ in PrefixData._cache_)


def test_generate_lockfile_rejects_manifest_output_before_solving(
    tmp_path: Path,
    workspace_ctx_factory: Callable[..., WorkspaceContext],
    fake_solver_factory,
    resolved_envs_factory,
    snapshot_tree: SnapshotTree,
) -> None:
    ctx = workspace_ctx_factory(platform="linux-64", env_names=["default"])
    manifest = Path(ctx.config.manifest_path)
    manifest.write_text("[workspace]\nname = 'keep'\n", encoding="utf-8")
    calls = fake_solver_factory()
    resolved_envs = resolved_envs_factory(default=["linux-64"])
    before = snapshot_tree(tmp_path)

    with pytest.raises(ValueError, match="cannot overwrite"):
        generate_lockfile(
            ctx,
            resolved_envs,
            output_path=manifest,
            dry_run=True,
        )

    assert calls == []
    assert snapshot_tree(tmp_path) == before


def test_generate_lockfile_rejects_invalid_output_target(
    tmp_path: Path,
    workspace_ctx_factory: Callable[..., WorkspaceContext],
    fake_solver_factory,
    resolved_envs_factory,
    snapshot_tree: SnapshotTree,
) -> None:
    ctx = workspace_ctx_factory(platform="linux-64", env_names=["default"])
    fake_solver_factory()
    resolved_envs = resolved_envs_factory(default=["linux-64"])
    output = tmp_path / "fragments" / "conda.lock.linux-64"
    output.mkdir(parents=True)
    before = snapshot_tree(tmp_path)

    with pytest.raises(IsADirectoryError):
        generate_lockfile(
            ctx,
            resolved_envs,
            output_path=output,
            dry_run=True,
        )

    assert snapshot_tree(tmp_path) == before


@pytest.mark.parametrize(
    ("platform", "expected_extra", "forbidden"),
    [
        pytest.param(
            "linux-64",
            frozenset(),
            frozenset(
                {
                    "python.app",
                    "anaconda_prompt",
                    "anaconda_powershell_prompt",
                }
            ),
            id="linux-64",
        ),
        pytest.param(
            "linux-aarch64",
            frozenset(),
            frozenset(
                {
                    "python.app",
                    "anaconda_prompt",
                    "anaconda_powershell_prompt",
                }
            ),
            id="linux-aarch64",
        ),
        pytest.param(
            "osx-arm64",
            frozenset({"python.app"}),
            frozenset({"anaconda_prompt", "anaconda_powershell_prompt"}),
            id="osx-arm64",
        ),
        pytest.param(
            "win-64",
            frozenset({"anaconda_prompt", "anaconda_powershell_prompt"}),
            frozenset({"python.app"}),
            id="win-64",
        ),
    ],
)
def test_generate_lockfile_resolves_target_dependencies_per_platform(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    platform: str,
    expected_extra: frozenset[str],
    forbidden: frozenset[str],
) -> None:
    """Target dependency tables are scoped to their matching platform."""
    config = WorkspaceConfig(
        name="target-dep-repro",
        channels=[
            Channel("https://repo.anaconda.com/pkgs/main"),
            Channel("https://repo.anaconda.com/pkgs/msys2"),
        ],
        platforms=["linux-64", "linux-aarch64", "osx-arm64", "win-64"],
        features={
            "default": Feature(
                name="default",
                conda_dependencies={
                    "python": MatchSpec("python=3.13"),
                    "conda": MatchSpec("conda==26.5.2"),
                    "menuinst": MatchSpec("menuinst"),
                },
                target_conda_dependencies={
                    "osx-arm64": {"python.app": MatchSpec("python.app")},
                    "win-64": {
                        "anaconda_prompt": MatchSpec("anaconda_prompt"),
                        "anaconda_powershell_prompt": MatchSpec(
                            "anaconda_powershell_prompt"
                        ),
                    },
                },
            )
        },
        environments={"default": Environment(name="default")},
        root=str(tmp_path),
        manifest_path=str(tmp_path / "conda.toml"),
    )
    ctx = WorkspaceContext(config)
    ctx._cache["platform"] = "osx-arm64"
    resolved_envs = {
        "default": resolve_environment(config, "default", platform=ctx.platform)
    }
    observed_deps: dict[str, set[str]] = {}

    def fake_solve(self, platform, *, prefix):
        observed_deps[platform] = set(self.conda_dependencies)
        return [
            _FakePkg(name, f"https://example.com/{name}-{platform}.conda")
            for name in sorted(self.conda_dependencies)
        ]

    monkeypatch.setattr(ResolvedEnvironment, "solve_for_platform", fake_solve)

    result = generate_lockfile(ctx, resolved_envs, config=config)

    common = {"conda", "menuinst", "python"}
    assert observed_deps[platform] == common | expected_extra

    data = load_yaml(result)
    package_refs = data["environments"]["default"]["packages"][platform]
    locked_names = {
        ref["conda"].rpartition("/")[2].removesuffix(f"-{platform}.conda")
        for ref in package_refs
    }
    assert expected_extra <= locked_names
    assert not forbidden & locked_names


@pytest.mark.parametrize(
    ("platform", "expected_requirements"),
    [
        pytest.param("linux-64", {"glibc": "2.28"}, id="linux-64"),
        pytest.param("linux-aarch64", {"glibc": "2.28"}, id="linux-aarch64"),
        pytest.param("osx-arm64", {}, id="osx-arm64"),
        pytest.param("win-64", {}, id="win-64"),
    ],
)
def test_generate_lockfile_resolves_rich_platform_system_requirements(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    platform: str,
    expected_requirements: dict[str, str],
) -> None:
    """Rich-platform requirements are scoped to their matching platform."""
    config = WorkspaceConfig(
        name="rich-platform-sysreq-repro",
        channels=[Channel("conda-forge")],
        platforms=["linux-64", "linux-aarch64", "osx-arm64", "win-64"],
        platform_system_requirements={
            "linux-64": {"glibc": "2.28"},
            "linux-aarch64": {"glibc": "2.28"},
        },
        features={"default": Feature(name="default")},
        environments={"default": Environment(name="default")},
        root=str(tmp_path),
        manifest_path=str(tmp_path / "conda.toml"),
    )
    ctx = WorkspaceContext(config)
    ctx._cache["platform"] = "osx-arm64"
    resolved_envs = {
        "default": resolve_environment(config, "default", platform=ctx.platform)
    }
    observed_requirements: dict[str, dict[str, str]] = {}
    observed_overrides: dict[str, dict[str, str]] = {}

    def fake_solve(self, platform, *, prefix):
        observed_requirements[platform] = dict(self.system_requirements)
        observed_overrides[platform] = self.virtual_package_overrides(platform)
        return [_FakePkg("python", f"https://example.com/python-{platform}.conda")]

    monkeypatch.setattr(ResolvedEnvironment, "solve_for_platform", fake_solve)

    with conda_context._override("_subdir", "osx-arm64"):
        generate_lockfile(ctx, resolved_envs, config=config)

    assert observed_requirements[platform] == expected_requirements
    if platform.startswith("linux-"):
        assert observed_overrides[platform]["CONDA_OVERRIDE_GLIBC"] == "2.28"
    else:
        assert "CONDA_OVERRIDE_GLIBC" not in observed_overrides[platform]


def test_generate_lockfile_uses_named_rich_platform_as_lock_key(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Named rich platforms solve with the subdir but lock under the name."""
    config = WorkspaceConfig(
        name="named-rich-platform-lock",
        channels=[Channel("conda-forge")],
        platforms=["linux-64-cuda"],
        platform_subdirs={"linux-64-cuda": "linux-64"},
        platform_system_requirements={"linux-64-cuda": {"cuda": "12.0"}},
        features={"default": Feature(name="default")},
        environments={"default": Environment(name="default")},
        root=str(tmp_path),
        manifest_path=str(tmp_path / "conda.toml"),
    )
    ctx = WorkspaceContext(config)
    ctx._cache["platform"] = "linux-64"
    resolved_envs = {
        "default": resolve_environment(config, "default", platform=ctx.platform)
    }
    observed: list[tuple[str, dict[str, str]]] = []

    def fake_solve(
        self: ResolvedEnvironment,
        platform: str,
        *,
        prefix: str | Path,
    ) -> list[_FakePkg]:
        observed.append((platform, dict(self.system_requirements)))
        return [
            _FakePkg(
                "python",
                f"https://conda.anaconda.org/conda-forge/{platform}/python-rich.conda",
            )
        ]

    monkeypatch.setattr(ResolvedEnvironment, "solve_for_platform", fake_solve)

    result = generate_lockfile(ctx, resolved_envs, config=config)

    assert observed == [("linux-64", {"cuda": "12.0"})]
    data = load_yaml(result)
    packages = data["environments"]["default"]["packages"]
    assert set(packages) == {"linux-64-cuda"}
    assert packages["linux-64-cuda"] == [
        {"conda": ("https://conda.anaconda.org/conda-forge/linux-64/python-rich.conda")}
    ]


def test_generate_lockfile_progress_callback(
    workspace_ctx_factory: Callable[..., WorkspaceContext],
    fake_solver_factory,
    resolved_envs_factory,
) -> None:
    """``progress`` is invoked once per ``(env, platform)`` pair, in order."""
    ctx = workspace_ctx_factory(env_names=["default"])
    fake_solver_factory()
    resolved_envs = resolved_envs_factory(default=["linux-64", "osx-arm64"])

    events: list[tuple[str, str]] = []
    generate_lockfile(
        ctx,
        resolved_envs,
        progress=lambda env, platform: events.append((env, platform)),
    )
    assert events == [("default", "linux-64"), ("default", "osx-arm64")]


@pytest.mark.parametrize(
    "failing_pair",
    [
        ("default", "linux-64"),
        ("default", "osx-arm64"),
    ],
    ids=["fails-on-first-platform", "fails-on-second-platform"],
)
def test_generate_lockfile_fails_fast_on_solve_error(
    workspace_ctx_factory: Callable[..., WorkspaceContext],
    fake_solver_factory,
    resolved_envs_factory,
    failing_pair: tuple[str, str],
) -> None:
    """Default behaviour: first unsolvable pair raises and writes no lockfile."""
    from conda_workspaces.exceptions import SolveError

    env_name, failing_platform = failing_pair
    ctx = workspace_ctx_factory(env_names=[env_name])
    fake_solver_factory(failures={failing_pair})
    resolved_envs = resolved_envs_factory(**{env_name: ["linux-64", "osx-arm64"]})

    with pytest.raises(SolveError, match=failing_platform):
        generate_lockfile(ctx, resolved_envs)
    assert not lockfile_path(ctx).exists()


def test_generate_lockfile_skip_unsolvable_partial(
    workspace_ctx_factory: Callable[..., WorkspaceContext],
    fake_solver_factory,
    resolved_envs_factory,
) -> None:
    """``skip_unsolvable=True`` writes the solvable pairs and invokes on_skip."""
    ctx = workspace_ctx_factory(env_names=["default", "test"])
    fake_solver_factory(failures={("default", "osx-arm64")})
    resolved_envs = resolved_envs_factory(
        default=["linux-64", "osx-arm64"],
        test=["linux-64"],
    )

    skipped: list[tuple[str, str, str]] = []

    def _on_skip(env: str, platform: str, exc) -> None:
        skipped.append((env, platform, exc.reason))

    result = generate_lockfile(
        ctx,
        resolved_envs,
        skip_unsolvable=True,
        on_skip=_on_skip,
    )

    assert skipped == [("default", "osx-arm64", "unsatisfiable")]
    content = result.read_text(encoding="utf-8")
    assert "python-default-linux-64.conda" in content
    assert "python-test-linux-64.conda" in content
    assert "python-default-osx-arm64.conda" not in content


@pytest.fixture
def partly_available(tmp_path: Path) -> ResolvedEnvironment:
    """An environment with a package that its ``gpu`` platform doesn't have."""
    package = {
        "name": "example",
        "version": "1.0",
        "build": "0",
        "build_number": 0,
        "depends": [],
        "subdir": "osx-arm64",
        "sha256": "a" * 64,
    }
    for subdir, packages in (
        ("linux-64", {}),
        ("osx-arm64", {"example-1.0-0.conda": package}),
        ("noarch", {}),
    ):
        (tmp_path / "channel" / subdir).mkdir(parents=True)
        (tmp_path / "channel" / subdir / "repodata.json").write_text(
            json.dumps({"info": {"subdir": subdir}, "packages.conda": packages})
        )
    return ResolvedEnvironment(
        name="default",
        platforms=["gpu", "osx-arm64"],
        platform_subdirs={"gpu": "linux-64"},
        channels=[Channel((tmp_path / "channel").as_uri())],
        conda_dependencies={"example": MatchSpec("example")},
    )


def test_generate_lockfile_skips_platform_with_missing_package(
    workspace_ctx_factory: Callable[..., WorkspaceContext],
    partly_available: ResolvedEnvironment,
) -> None:
    """A package that one platform doesn't have counts as unsolvable there."""
    ctx = workspace_ctx_factory()
    skipped: list[tuple[str, str | None]] = []

    with pytest.raises(SolveError, match="(?s)platform 'gpu'.*example"):
        generate_lockfile(ctx, {"default": partly_available})
    path = generate_lockfile(
        ctx,
        {"default": partly_available},
        skip_unsolvable=True,
        on_skip=lambda env, platform, exc: skipped.append((platform, exc.platform)),
    )

    assert skipped == [("gpu", "gpu")]
    assert "osx-arm64/example-1.0-0.conda" in path.read_text(encoding="utf-8")


@pytest.mark.parametrize(
    ("channel", "offline", "error"),
    [
        ("missing", False, UnavailableInvalidChannel),
        ("channel", True, PackagesNotFoundError),
    ],
    ids=["missing-channel", "offline"],
)
def test_generate_lockfile_skip_unsolvable_still_aborts(
    tmp_path: Path,
    workspace_ctx_factory: Callable[..., WorkspaceContext],
    partly_available: ResolvedEnvironment,
    channel: str,
    offline: bool,
    error: type[Exception],
) -> None:
    """Errors that don't prove that a platform is unsolvable aren't skipped."""
    ctx = workspace_ctx_factory()
    partly_available.channels = [Channel((tmp_path / channel).as_uri())]

    with conda_context._override("offline", offline), pytest.raises(error):
        generate_lockfile(ctx, {"default": partly_available}, skip_unsolvable=True)
    assert not lockfile_path(ctx).exists()


def test_generate_lockfile_skip_unsolvable_all_fail(
    workspace_ctx_factory: Callable[..., WorkspaceContext],
    fake_solver_factory,
    resolved_envs_factory,
) -> None:
    """When every pair fails, ``skip_unsolvable`` raises AllTargetsUnsolvableError."""
    from conda_workspaces.exceptions import AllTargetsUnsolvableError

    ctx = workspace_ctx_factory(env_names=["default", "test"])
    all_pairs = {
        ("default", "linux-64"),
        ("default", "osx-arm64"),
        ("test", "linux-64"),
    }
    fake_solver_factory(failures=all_pairs)
    resolved_envs = resolved_envs_factory(
        default=["linux-64", "osx-arm64"],
        test=["linux-64"],
    )

    with pytest.raises(AllTargetsUnsolvableError) as excinfo:
        generate_lockfile(ctx, resolved_envs, skip_unsolvable=True)
    assert len(excinfo.value.failures) == len(all_pairs)
    assert not lockfile_path(ctx).exists()


@pytest.mark.parametrize(
    ("platform", "write_lockfile", "env_name", "match"),
    [
        ("linux-64", False, "default", None),
        ("linux-64", True, "no-such-env", "no-such-env"),
        ("win-64", True, "default", "default"),
    ],
    ids=["missing-file", "missing-env", "missing-platform"],
)
def test_install_from_lockfile_errors(
    tmp_path: Path,
    workspace_ctx_factory: Callable[..., WorkspaceContext],
    lockfile_content: str,
    platform: str,
    write_lockfile: bool,
    env_name: str,
    match: str | None,
) -> None:
    """``install_from_lockfile`` raises ``LockfileNotFoundError`` for the
    three failure modes: no file at all, wrong env name, wrong platform.
    """
    ctx = workspace_ctx_factory(platform=platform)
    if write_lockfile:
        (tmp_path / LOCKFILE_NAME).write_text(lockfile_content, encoding="utf-8")

    with pytest.raises(LockfileNotFoundError, match=match):
        install_from_lockfile(ctx, env_name)


@pytest.mark.parametrize("use_locked_platform", [False, True], ids=["manifest", "lock"])
@pytest.mark.parametrize("platform", [None, "linux-special"], ids=["native", "named"])
def test_lockfile_install_resolves_target_dependencies_before_preflight(
    tmp_path: Path,
    workspace_ctx_factory: Callable[..., WorkspaceContext],
    monkeypatch: pytest.MonkeyPatch,
    platform: str | None,
    use_locked_platform: bool,
) -> None:
    ctx = workspace_ctx_factory()
    ctx.config.platforms.append("linux-special")
    ctx.config.platform_subdirs["linux-special"] = "linux-64"
    feature = ctx.config.features["default"]
    feature.pypi_dependencies["app"] = PyPIDependency("app", path="missing-generic")
    for target, version in (("linux-64", "3.11"), ("linux-special", "3.12")):
        (tmp_path / target).mkdir()
        feature.target_pypi_dependencies[target] = {
            "app": PyPIDependency("app", path=target)
        }
        feature.target_conda_dependencies[target] = {
            "python": MatchSpec(f"python >={version}")
        }
    data = {
        "version": 1,
        "environments": {
            "default": {
                "channels": [],
                "packages": {"linux-64": [], "linux-special": []},
            }
        },
        "packages": [],
    }
    monkeypatch.setattr(conda_context, "_native_subdir", lambda: "linux-64")
    monkeypatch.setattr("conda.misc.get_package_records_from_explicit", lambda urls: [])

    plan = LockfileInstallPlan.prepare(
        ctx,
        "default",
        platform=platform,
        lockfile_data=data,
        use_locked_platform=use_locked_platform,
    )

    selected = platform or "linux-64"
    assert plan.resolved is not None
    assert plan.resolved.pypi_dependencies["app"].path == str(tmp_path / selected)
    expected_version = "3.12" if platform else "3.11"
    assert f"python[version='>={expected_version}']" in (plan.requested_specs or [])
    assert feature.pypi_dependencies["app"].path == "missing-generic"
    assert not plan.prefix.exists()


@pytest.mark.parametrize("use_locked_platform", [False, True], ids=["manifest", "lock"])
def test_lockfile_install_rejects_foreign_platform_before_fetch(
    workspace_ctx_factory: Callable[..., WorkspaceContext],
    monkeypatch: pytest.MonkeyPatch,
    use_locked_platform: bool,
) -> None:
    ctx = workspace_ctx_factory()
    monkeypatch.setattr(conda_context, "_native_subdir", lambda: "osx-arm64")
    monkeypatch.setattr(
        "conda.misc.get_package_records_from_explicit",
        lambda urls: pytest.fail("fetched packages for a foreign platform"),
    )

    with pytest.raises(CondaWorkspacesError, match="Cannot install platform"):
        LockfileInstallPlan.prepare(
            ctx,
            "default",
            platform="linux-64",
            lockfile_data={"version": 1},
            use_locked_platform=use_locked_platform,
        )
    assert not ctx.env_prefix("default").exists()


@pytest.mark.parametrize(
    "target, platforms, mappings, keep_manifest_metadata",
    [
        ("linux-64", ["win-64"], {}, False),
        ("linux-64", ["replacement"], {"replacement": "linux-64"}, True),
        ("old-target", ["win-64"], {}, False),
        ("old-target", ["old-target"], {"old-target": "win-64"}, False),
    ],
    ids=["removed-host", "remapped-host", "removed-name", "remapped-name"],
)
def test_lockfile_install_keeps_locked_target_when_manifest_changes(
    locked_targets: Callable[[dict[str, tuple[str, ...]]], CondaLockLoader],
    workspace_ctx_factory: Callable[..., WorkspaceContext],
    monkeypatch: pytest.MonkeyPatch,
    target: str,
    platforms: list[str],
    mappings: dict[str, str],
    keep_manifest_metadata: bool,
) -> None:
    ctx = workspace_ctx_factory()
    ctx.config.platforms = platforms
    ctx.config.platform_subdirs = mappings
    feature = ctx.config.features["default"]
    feature.activation_env = {
        "SOURCE_PLATFORM": ctx.config.platform_subdir(platforms[0])
    }
    feature.target_conda_dependencies = {
        "linux-64": {"python": MatchSpec("python >=3.11")},
        "win-64": {"python": MatchSpec("python >=3.12")},
    }
    loader = locked_targets({target: ("linux-64",)})
    selected: list[tuple[str, str | None]] = []
    original_specs = loader.explicit_package_specs_for

    def explicit_specs(
        platform: str, name: str, *, package_platform: str | None = None
    ) -> list[str]:
        selected.append((platform, package_platform))
        return original_specs(platform, name, package_platform=package_platform)

    monkeypatch.setattr(loader, "explicit_package_specs_for", explicit_specs)
    monkeypatch.setattr("conda.misc.get_package_records_from_explicit", lambda urls: [])

    plan = LockfileInstallPlan.prepare(
        ctx, "default", lockfile_loader=loader, use_locked_platform=True
    )

    assert selected == [(target, "linux-64")]
    assert (plan.resolved is not None) is keep_manifest_metadata
    if plan.resolved is not None:
        assert plan.resolved.activation_env == {"SOURCE_PLATFORM": "linux-64"}
        assert plan.requested_specs == ["python[version='>=3.11']"]
    else:
        assert plan.requested_specs is None
    assert not plan.prefix.exists()


@pytest.mark.parametrize(
    "source, version, rejected",
    [
        ("depends", None, True),
        ("depends", "2.17", True),
        ("depends", "2.31", False),
        ("constrains", None, False),
        ("constrains", "2.17", True),
        ("constrains", "2.31", False),
        ("system-alias", "2.17", True),
        ("system-alias", "2.31", False),
        ("requested", None, True),
        ("locked-depends", None, True),
        ("locked-depends", "2.17", True),
        ("locked-depends", "2.31", False),
        ("locked-constrains", None, False),
        ("locked-constrains", "2.17", True),
    ],
    ids=[
        "required-absent",
        "required-old",
        "required-compatible",
        "optional-absent",
        "optional-old",
        "optional-compatible",
        "system-alias-old",
        "system-alias-compatible",
        "requested-absent",
        "locked-required-absent",
        "locked-required-old",
        "locked-required-compatible",
        "locked-optional-absent",
        "locked-optional-old",
    ],
)
@pytest.mark.parametrize(
    ("platform", "prefix"),
    [("linux-64", None), (None, None), ("linux-64", "image")],
    ids=["platform", "locked-platform", "prefix"],
)
def test_lockfile_install_checks_actual_virtual_packages_before_prefix_creation(
    tmp_path: Path,
    workspace_ctx_factory: Callable[..., WorkspaceContext],
    monkeypatch: pytest.MonkeyPatch,
    install_record: PrefixRecord,
    source: str,
    version: str | None,
    rejected: bool,
    platform: str | None,
    prefix: str | None,
) -> None:
    ctx = workspace_ctx_factory()
    monkeypatch.setattr(conda_context, "_subdir", "osx-arm64")
    monkeypatch.setattr(conda_context, "_native_subdir", lambda: "linux-64")
    channel = "https://conda.anaconda.org/conda-forge"
    url = f"{channel}/linux-64/python-3.12-0.conda"
    other = f"{channel}/noarch/tzdata-2026a-0.conda"
    locked = {"conda": url, "sha256": "a" * 64}
    if source in {"depends", "constrains"}:
        setattr(install_record, source, ["__glibc >=2.28"])
    elif source.startswith("locked-"):
        # Repodata patches can add requirements that the package itself lacks.
        locked[source.removeprefix("locked-")] = ["__glibc >=2.28"]
    elif source == "system-alias":
        ctx.config.features["default"].system_requirements = {"libc": "2.28"}
    else:
        ctx.config.features["default"].conda_dependencies = {
            "__glibc": MatchSpec("__glibc >=2.28")
        }
    actual = (
        []
        if version is None
        else [
            PrefixRecord.from_objects(install_record, name="__glibc", version=version)
        ]
    )
    observed_subdirs: list[str] = []

    def get_virtual_package_records() -> list[PrefixRecord]:
        observed_subdirs.append(conda_context.subdir)
        return actual

    monkeypatch.setattr(
        conda_context.plugin_manager,
        "get_virtual_package_records",
        get_virtual_package_records,
    )
    monkeypatch.setattr(
        "conda.misc.get_package_records_from_explicit", lambda urls: [install_record]
    )
    data = {
        "version": 1,
        "environments": {
            "default": {
                "channels": [{"url": channel}],
                "packages": {"linux-64": [{"conda": other}, {"conda": url}]},
            }
        },
        "packages": [{"conda": other, "sha256": "b" * 64}, locked],
    }
    prepare = partial(
        LockfileInstallPlan.prepare,
        ctx,
        "default",
        platform=platform,
        prefix=tmp_path / prefix if prefix else None,
        use_locked_platform=platform is None,
        lockfile_data=data,
    )
    if rejected:
        with pytest.raises(CondaWorkspacesError, match="__glibc"):
            prepare()
    else:
        prepare()
    assert observed_subdirs == ["linux-64"]
    assert conda_context.subdir == "osx-arm64"
    assert not ctx.env_prefix("default").exists()


@pytest.mark.parametrize(
    ("metadata", "reason"),
    [
        ({"depends": "python"}, "depends"),
        ({"build_number": "first"}, "build_number"),
        ({"name": "numpy"}, "name metadata"),
    ],
    ids=["list", "number", "name"],
)
def test_lockfile_install_names_invalid_package_metadata(
    workspace_ctx_factory: Callable[..., WorkspaceContext],
    monkeypatch: pytest.MonkeyPatch,
    metadata: dict[str, str],
    reason: str,
) -> None:
    monkeypatch.setattr(conda_context, "_native_subdir", lambda: "linux-64")
    channel = "https://conda.anaconda.org/conda-forge"
    url = f"{channel}/linux-64/python-3.12-0.conda"
    data = {
        "version": 1,
        "environments": {
            "default": {
                "channels": [{"url": channel}],
                "packages": {"linux-64": [{"conda": url}]},
            }
        },
        "packages": [{"conda": url, "sha256": "a" * 64, **metadata}],
    }

    with pytest.raises(LockfileIntegrityError, match=reason):
        LockfileInstallPlan.prepare(
            workspace_ctx_factory(), "default", platform="linux-64", lockfile_data=data
        )


def test_install_from_lockfile_rejects_explicit_prefix_replacement(
    tmp_path: Path,
    workspace_ctx_factory: Callable[..., WorkspaceContext],
) -> None:
    ctx = workspace_ctx_factory()

    with pytest.raises(CondaWorkspacesError, match="explicit prefix"):
        install_from_lockfile(
            ctx,
            "default",
            prefix=tmp_path / "explicit",
            replace_existing=True,
            dry_run=True,
        )


@pytest.mark.parametrize("dry_run", [False, True], ids=["install", "dry-run"])
@pytest.mark.parametrize(
    "replace_existing",
    [False, True],
    ids=["update", "replace"],
)
def test_install_from_lockfile(
    tmp_path: Path,
    workspace_ctx_factory: Callable[..., WorkspaceContext],
    monkeypatch: pytest.MonkeyPatch,
    dry_run: bool,
    replace_existing: bool,
    install_record: PrefixRecord,
) -> None:
    """install_from_lockfile validates URLs before its dry-run write boundary."""
    ctx = workspace_ctx_factory()
    python_url = "https://example.com/channel/linux-64/python-3.12-0.conda"
    numpy_url = "https://example.com/channel/noarch/numpy-2.0-0.conda"
    python_sha256 = "a" * 64
    numpy_md5 = "b" * 32

    lockfile = tmp_path / LOCKFILE_NAME
    lockfile.write_text(
        "version: 1\n"
        "environments:\n"
        "  default:\n"
        "    channels:\n"
        "    - url: https://example.com/channel\n"
        "    packages:\n"
        "      linux-64:\n"
        f"      - conda: {python_url}\n"
        f"      - conda: {numpy_url}\n"
        "packages:\n"
        f"- conda: {python_url}\n"
        f"  sha256: {python_sha256}\n"
        f"- conda: {numpy_url}\n"
        f"  md5: {numpy_md5}\n",
        encoding="utf-8",
    )

    records_sentinel = [install_record]
    get_records_calls: list[list] = []

    def fake_get_records(lines):
        get_records_calls.append(lines)
        return records_sentinel

    monkeypatch.setattr(
        "conda.misc.get_package_records_from_explicit",
        fake_get_records,
    )

    install_calls: list[dict] = []

    def fake_install(*, package_cache_records, prefix, requested_specs=None):
        install_calls.append(
            {
                "records": package_cache_records,
                "prefix": prefix,
                "requested_specs": requested_specs,
            }
        )

    monkeypatch.setattr(
        "conda.misc.install_explicit_packages",
        fake_install,
    )

    prefix = ctx.env_prefix("default")
    marker = prefix / "old-prefix"
    if replace_existing:
        prefix.mkdir(parents=True)
        marker.write_text("old", encoding="utf-8")

    install_from_lockfile(
        ctx,
        "default",
        dry_run=dry_run,
        replace_existing=replace_existing,
    )

    assert len(get_records_calls) == 1
    assert get_records_calls[0] == [
        f"{python_url}#sha256:{python_sha256}",
        f"{numpy_url}#{numpy_md5}",
    ]
    if dry_run:
        assert install_calls == []
        assert prefix.exists() is replace_existing
        assert marker.exists() is replace_existing
    else:
        assert len(install_calls) == 1
        assert install_calls[0]["records"] == records_sentinel
        assert install_calls[0]["prefix"] == str(prefix)
        assert install_calls[0]["requested_specs"] == []
        assert not marker.exists()


@pytest.mark.parametrize(
    "external_ref",
    [
        pytest.param(
            {"pypi": "https://files.pythonhosted.org/pkg.whl"},
            id="pypi",
        ),
        pytest.param(
            {"pip": "https://files.pythonhosted.org/pkg.whl"},
            id="pip",
        ),
        pytest.param(
            {"url": "https://files.example/pkg.whl"},
            id="generic-url",
        ),
        pytest.param(
            {"npm": "https://registry.example/pkg.tgz"},
            id="unknown-manager",
        ),
        pytest.param(
            {
                "conda": "https://example.com/channel/linux-64/python.conda",
                "pypi": "https://files.pythonhosted.org/pkg.whl",
            },
            id="mixed-sources",
        ),
    ],
)
def test_install_from_lockfile_rejects_external_refs_before_fetch(
    tmp_path: Path,
    workspace_ctx_factory: Callable[..., WorkspaceContext],
    monkeypatch: pytest.MonkeyPatch,
    external_ref: dict[str, str],
) -> None:
    ctx = workspace_ctx_factory()
    (tmp_path / LOCKFILE_NAME).write_text(
        "version: 1\n"
        "environments:\n"
        "  default:\n"
        "    channels:\n"
        "    - url: https://example.com/channel\n"
        "    packages:\n"
        "      linux-64: []\n"
        "packages: []\n",
        encoding="utf-8",
    )
    data = load_lockfile_data((tmp_path / LOCKFILE_NAME).read_bytes())
    data["environments"]["default"]["packages"]["linux-64"] = [external_ref]
    data["packages"] = [{**external_ref, "sha256": "a" * 64}]
    fetched: list[list[str]] = []
    monkeypatch.setattr(
        "conda.misc.get_package_records_from_explicit",
        lambda urls: fetched.append(list(urls)) or [],
    )

    with pytest.raises(LockfileIntegrityError) as exc_info:
        install_from_lockfile(
            ctx,
            "default",
            lockfile_data=data,
        )

    assert "cannot be installed exactly" in exc_info.value.reason
    assert "regenerate the lockfile" in exc_info.value.reason
    assert fetched == []


def test_lockfile_install_plan_reuses_prefetched_records(
    tmp_path: Path,
    workspace_ctx_factory: Callable[..., WorkspaceContext],
    monkeypatch: pytest.MonkeyPatch,
    install_record: PrefixRecord,
) -> None:
    ctx = workspace_ctx_factory()
    (tmp_path / LOCKFILE_NAME).write_text(
        "version: 1\n"
        "environments:\n"
        "  default:\n"
        "    channels: []\n"
        "    packages:\n"
        "      linux-64: []\n"
        "packages: []\n",
        encoding="utf-8",
    )
    records = [install_record]
    fetches: list[list[str]] = []
    installs: list[list[object]] = []
    monkeypatch.setattr(
        "conda.misc.get_package_records_from_explicit",
        lambda urls: fetches.append(list(urls)) or records,
    )
    monkeypatch.setattr(
        "conda.misc.install_explicit_packages",
        lambda **kwargs: installs.append(kwargs["package_cache_records"]),
    )

    plan = LockfileInstallPlan.prepare(ctx, "default")
    plan.execute()

    assert fetches == [[]]
    assert installs == [records]


@pytest.mark.parametrize(
    "appearance",
    ["before", "during"],
    ids=["before-preflight", "during-package-fetch"],
)
def test_lockfile_install_plan_requires_absent_prefix(
    tmp_path: Path,
    workspace_ctx_factory: Callable[..., WorkspaceContext],
    monkeypatch: pytest.MonkeyPatch,
    appearance: str,
) -> None:
    ctx = workspace_ctx_factory()
    (tmp_path / LOCKFILE_NAME).write_text(
        "version: 1\n"
        "environments:\n"
        "  default:\n"
        "    channels: []\n"
        "    packages:\n"
        "      linux-64: []\n"
        "packages: []\n",
        encoding="utf-8",
    )
    prefix = ctx.env_prefix("default")
    if appearance == "before":
        prefix.mkdir(parents=True)

    def fetch(_urls: list[str]) -> list[PackageRecord]:
        if appearance == "before":
            pytest.fail("fetched packages for an existing prefix")
        prefix.mkdir(parents=True)
        return []

    monkeypatch.setattr(
        "conda.misc.get_package_records_from_explicit",
        fetch,
    )

    with pytest.raises(CondaWorkspacesError, match="prefix already exists"):
        LockfileInstallPlan.prepare(ctx, "default", require_absent=True)


def test_install_from_lockfile_revalidates_workspace_after_package_fetch(
    tmp_path: Path,
    workspace_ctx_factory: Callable[..., WorkspaceContext],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ctx = workspace_ctx_factory()
    (tmp_path / LOCKFILE_NAME).write_text(
        "version: 1\n"
        "environments:\n"
        "  default:\n"
        "    channels: []\n"
        "    packages:\n"
        "      linux-64: []\n"
        "packages: []\n",
        encoding="utf-8",
    )
    changed = [False]

    def fetch_records(urls):
        changed[0] = True
        return []

    def validate_workspace() -> None:
        if changed[0]:
            raise CondaWorkspacesError("workspace root changed")

    mutations: list[str] = []
    monkeypatch.setattr(
        "conda.misc.get_package_records_from_explicit",
        fetch_records,
    )
    monkeypatch.setattr(
        "conda.misc.install_explicit_packages",
        lambda **kwargs: mutations.append(kwargs["prefix"]),
    )

    with pytest.raises(CondaWorkspacesError, match="workspace root changed"):
        install_from_lockfile(
            ctx,
            "default",
            validate_workspace=validate_workspace,
        )

    assert mutations == []
    assert not ctx.env_prefix("default").exists()


@pytest.mark.parametrize(
    ("replace_existing", "expected_prune"),
    [(False, True), (True, False)],
    ids=["update", "replace"],
)
def test_install_from_lockfile_dry_run_builds_requested_and_prune_plan(
    tmp_path: Path,
    workspace_ctx_factory: Callable[..., WorkspaceContext],
    monkeypatch: pytest.MonkeyPatch,
    replace_existing: bool,
    expected_prune: bool,
) -> None:
    ctx = workspace_ctx_factory()
    ctx.config.features["default"].conda_dependencies = {
        "python": MatchSpec("python >=3.10")
    }
    ctx.config.features["default"].pypi_dependencies = {
        "local-project": PyPIDependency(
            name="local-project",
            path=str(tmp_path),
            editable=True,
        )
    }
    ctx.config.features["default"].activation_env = {"DEMO": "value"}
    prefix = ctx.env_prefix("default")
    (prefix / "conda-meta").mkdir(parents=True)
    extra = PrefixRecord(
        name="extra",
        version="1.0",
        build="0",
        build_number=0,
        channel="https://example.com/channel",
        subdir="linux-64",
        fn="extra-1.0-0.conda",
        url="https://example.com/channel/linux-64/extra-1.0-0.conda",
        depends=[],
    )
    History(str(prefix)).init_log_file()
    PrefixData(str(prefix)).insert(extra)
    (tmp_path / LOCKFILE_NAME).write_text(
        "version: 1\n"
        "environments:\n"
        "  default:\n"
        "    channels: []\n"
        "    packages:\n"
        "      linux-64: []\n"
        "packages: []\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(
        "conda.misc.get_package_records_from_explicit",
        lambda urls: [],
    )
    monkeypatch.setattr(
        "conda.misc.install_explicit_packages",
        lambda **kwargs: pytest.fail("dry-run mutated the prefix"),
    )

    plan = install_from_lockfile(
        ctx,
        "default",
        dry_run=True,
        replace_existing=replace_existing,
    )

    assert {MatchSpec(spec).name for spec in plan.requested_specs or ()} == {
        "python",
        "local-project",
    }
    assert (plan.prune_setup is not None) is expected_prune
    if plan.prune_setup is not None:
        assert [record.name for record in plan.prune_setup.unlink_precs] == ["extra"]
    assert PrefixData(str(prefix)).get("extra", None) == extra


@pytest.mark.parametrize("dry_run", [False, True], ids=["install", "dry-run"])
@pytest.mark.parametrize(
    "invalid_input",
    ["activation-symlink", "missing-path-dependency"],
    ids=["activation", "path-dependency"],
)
def test_install_from_lockfile_prevalidates_post_install_inputs(
    tmp_path: Path,
    workspace_ctx_factory: Callable[..., WorkspaceContext],
    monkeypatch: pytest.MonkeyPatch,
    snapshot_tree: SnapshotTree,
    dry_run: bool,
    invalid_input: str,
) -> None:
    ctx = workspace_ctx_factory()
    prefix = ctx.env_prefix("default")
    if invalid_input == "activation-symlink":
        ctx.config.features["default"].activation_env = {"DEMO": "value"}
        state = prefix / "conda-meta" / "state"
        state.parent.mkdir(parents=True)
        outside = tmp_path / "outside-state"
        outside.write_text("{}", encoding="utf-8")
        state.symlink_to(outside)
        match = "Activation metadata path cannot contain a symlink"
    else:
        ctx.config.features["default"].pypi_dependencies = {
            "missing": PyPIDependency(
                name="missing",
                path=str(tmp_path / "missing-project"),
            )
        }
        match = "must be an existing regular directory"
    (tmp_path / LOCKFILE_NAME).write_text(
        "version: 1\n"
        "environments:\n"
        "  default:\n"
        "    channels: []\n"
        "    packages:\n"
        "      linux-64: []\n"
        "packages: []\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(
        "conda.misc.get_package_records_from_explicit",
        lambda urls: [],
    )
    monkeypatch.setattr(
        "conda.misc.install_explicit_packages",
        lambda **kwargs: pytest.fail("invalid inputs mutated the prefix"),
    )
    before = snapshot_tree(tmp_path)

    with pytest.raises((CondaWorkspacesError, SolveError), match=match):
        install_from_lockfile(ctx, "default", dry_run=dry_run)

    assert snapshot_tree(tmp_path) == before


def test_install_from_lockfile_rejects_parent_replacement_before_conda(
    tmp_path: Path,
    workspace_ctx_factory: Callable[..., WorkspaceContext],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    if not paths_module.supports_anchored_directory_operations():
        pytest.skip("descriptor-relative directory operations are unavailable")
    ctx = workspace_ctx_factory()
    ctx.envs_dir.mkdir(parents=True)
    (tmp_path / LOCKFILE_NAME).write_text(
        "version: 1\n"
        "environments:\n"
        "  default:\n"
        "    channels: []\n"
        "    packages:\n"
        "      linux-64: []\n"
        "packages: []\n",
        encoding="utf-8",
    )
    original_mkdir = os.mkdir
    detached = ctx.envs_dir.with_name("detached-envs")
    raced: list[bool] = []

    def replace_parent_before_leaf(
        path: str | os.PathLike[str],
        mode: int = 0o777,
        *,
        dir_fd: int | None = None,
    ) -> None:
        if path == "default" and dir_fd is not None and not raced:
            raced.append(True)
            ctx.envs_dir.rename(detached)
            original_mkdir(ctx.envs_dir)
        original_mkdir(path, mode, dir_fd=dir_fd)

    mutations: list[str] = []
    monkeypatch.setattr(lockfile_module.os, "mkdir", replace_parent_before_leaf)
    monkeypatch.setattr(
        "conda.misc.get_package_records_from_explicit",
        lambda urls: [],
    )
    monkeypatch.setattr(
        "conda.misc.install_explicit_packages",
        lambda **kwargs: mutations.append(kwargs["prefix"]),
    )

    with pytest.raises(CondaWorkspacesError, match="changed during install"):
        install_from_lockfile(ctx, "default")

    assert raced == [True]
    assert mutations == []


@pytest.mark.parametrize(
    (
        "candidate_locked",
        "path_declared",
        "candidate_installed",
        "expected_requested",
    ),
    [
        (False, False, False, {"python"}),
        (True, False, True, {"python"}),
        (False, True, True, {"boltons", "python"}),
    ],
    ids=["removed-package", "transitive-package", "local-path-package"],
)
def test_install_from_lockfile_reconciles_prefix_and_requested_specs(
    tmp_path: Path,
    workspace_ctx_factory: Callable[..., WorkspaceContext],
    monkeypatch: pytest.MonkeyPatch,
    candidate_locked: bool,
    path_declared: bool,
    candidate_installed: bool,
    expected_requested: set[str],
) -> None:
    """Locked installs remove extras and clear stale direct requests."""
    ctx = workspace_ctx_factory()
    ctx.config.features["default"].conda_dependencies = {"python": MatchSpec("python")}
    if path_declared:
        ctx.config.features["default"].pypi_dependencies = {
            "boltons": PyPIDependency(name="boltons", path=".")
        }
    prefix = ctx.env_prefix("default")
    (prefix / "conda-meta").mkdir(parents=True)
    history = History(str(prefix))
    Path(history.path).write_text(
        "==> 2026-07-25 00:00:00 <==\n# cmd: test setup\n",
        encoding="utf-8",
    )

    def prefix_record(name: str) -> PrefixRecord:
        return PrefixRecord(
            name=name,
            version="1.0",
            build="0",
            build_number=0,
            channel="https://example.com/channel",
            subdir="linux-64",
            fn=f"{name}-1.0-0.conda",
            url=f"https://example.com/channel/linux-64/{name}-1.0-0.conda",
            depends=[],
        )

    python_record = prefix_record("python")
    candidate_record = prefix_record("boltons")
    prefix_data = PrefixData(str(prefix))
    prefix_data.insert(python_record)
    prefix_data.insert(candidate_record)
    history.write_specs(update_specs=(MatchSpec("python"), MatchSpec("boltons")))

    locked_records = [python_record]
    package_refs = f"      - conda: {python_record.url}\n"
    package_rows = f"- conda: {python_record.url}\n  sha256: {'a' * 64}\n"
    if candidate_locked:
        locked_records.append(candidate_record)
        package_refs += f"      - conda: {candidate_record.url}\n"
        package_rows += f"- conda: {candidate_record.url}\n  sha256: {'b' * 64}\n"
    (tmp_path / LOCKFILE_NAME).write_text(
        "version: 1\n"
        "environments:\n"
        "  default:\n"
        "    channels:\n"
        "    - url: https://example.com/channel\n"
        "    packages:\n"
        "      linux-64:\n"
        f"{package_refs}"
        "packages:\n"
        f"{package_rows}",
        encoding="utf-8",
    )

    monkeypatch.setattr(
        "conda.misc.get_package_records_from_explicit",
        lambda urls: locked_records,
    )
    install_calls: list[dict[str, object]] = []
    monkeypatch.setattr(
        "conda.misc.install_explicit_packages",
        lambda **kwargs: install_calls.append(kwargs),
    )
    path_install_calls: list[str] = []
    monkeypatch.setattr(
        "conda_workspaces.envs._install_path_deps",
        lambda prefix, resolved: path_install_calls.append(resolved.name),
    )

    install_from_lockfile(ctx, "default")

    installed_names = {record.name for record in PrefixData(str(prefix)).iter_records()}
    assert ("boltons" in installed_names) is candidate_installed
    assert set(History(str(prefix)).get_requested_specs_map()) == expected_requested
    assert set(install_calls[0]["requested_specs"]) == expected_requested
    assert path_install_calls == ["default"]


@pytest.mark.parametrize("dry_run", [False, True], ids=["install", "dry-run"])
@pytest.mark.parametrize(
    "prefix_setup",
    ["file", "file-ancestor"],
)
def test_install_from_lockfile_rejects_invalid_prefix_before_writes(
    tmp_path: Path,
    workspace_ctx_factory: Callable[..., WorkspaceContext],
    snapshot_tree: SnapshotTree,
    dry_run: bool,
    prefix_setup: str,
) -> None:
    ctx = workspace_ctx_factory(platform="linux-64")
    (tmp_path / LOCKFILE_NAME).write_text(
        "version: 1\nenvironments:\n  default:\n    channels: []\n"
        "    packages:\n      linux-64: []\npackages: []\n",
        encoding="utf-8",
    )
    blocked = tmp_path / "blocked-prefix"
    blocked.write_bytes(b"keep")
    prefix = blocked if prefix_setup == "file" else blocked / "environment"
    before = snapshot_tree(tmp_path)
    expected_error = (
        CondaWorkspacesError if prefix_setup == "file" else NotADirectoryError
    )

    with pytest.raises(expected_error):
        install_from_lockfile(
            ctx,
            "default",
            prefix=prefix,
            dry_run=dry_run,
        )

    assert snapshot_tree(tmp_path) == before


@pytest.mark.parametrize("dry_run", [False, True], ids=["install", "dry-run"])
def test_install_from_lockfile_rejects_envs_dir_inside_environment(
    tmp_path: Path,
    workspace_ctx_factory: Callable[..., WorkspaceContext],
    snapshot_tree: SnapshotTree,
    dry_run: bool,
) -> None:
    ctx = workspace_ctx_factory(platform="linux-64")
    (tmp_path / LOCKFILE_NAME).write_text(
        "version: 1\nenvironments:\n  default:\n    channels: []\n"
        "    packages:\n      linux-64: []\npackages: []\n",
        encoding="utf-8",
    )
    history = tmp_path / ".conda" / "conda-meta" / "history"
    history.parent.mkdir(parents=True)
    history.touch()
    before = snapshot_tree(tmp_path)

    with pytest.raises(CondaWorkspacesError, match="inside the conda environment"):
        install_from_lockfile(ctx, "default", dry_run=dry_run)

    assert snapshot_tree(tmp_path) == before


@pytest.mark.parametrize(
    ("package_url", "expected"),
    [
        pytest.param(
            "https://EXAMPLE.com:443/channel/linux-64/package%20name.conda?token=x",
            True,
            id="normalized-safe-child",
        ),
        pytest.param(
            "https://example.com/channel/linux-64/../../outside/package.conda",
            False,
            id="dot-segments",
        ),
        pytest.param(
            "https://example.com/channel/linux-64/%2e%2e/outside/package.conda",
            False,
            id="encoded-dot-segment",
        ),
        pytest.param(
            "https://example.com/channel/linux-64/%252e%252e/outside/package.conda",
            False,
            id="double-encoded-dot-segment",
        ),
        pytest.param(
            "https://example.com/channel/linux-64/%2f..%2foutside/package.conda",
            False,
            id="encoded-path-separators",
        ),
        pytest.param(
            "https://example.com/channel/linux-64",
            False,
            id="channel-is-not-its-own-child",
        ),
        pytest.param(
            "https://example.com/channel/linux-64-other/package.conda",
            False,
            id="channel-segment-prefix-is-not-child",
        ),
        pytest.param(
            "https://user@example.com/channel/linux-64/package.conda",
            False,
            id="different-url-credentials",
        ),
    ],
)
def test_url_matches_channel_rejects_path_escapes(
    package_url: str,
    expected: bool,
) -> None:
    assert (
        CondaLockLoader.url_matches_channel(
            package_url,
            ("https://example.com/channel/linux-64",),
        )
        is expected
    )


@pytest.mark.parametrize("channel_count", [1, 500], ids=["few", "many"])
def test_channel_lookup_work_depends_on_package_path_depth(
    channel_count: int,
) -> None:
    channel_urls = tuple(
        f"https://example.com/other-{index}/linux-64" for index in range(channel_count)
    ) + ("https://example.com/selected/linux-64",)
    package_url = "https://example.com/selected/linux-64/package.conda"
    locations = CondaLockLoader._channel_locations(channel_urls)
    probes: list[object] = []

    class CountingTree(dict[str, Any]):
        def __contains__(self, key: object) -> bool:
            probes.append(key)
            return super().__contains__(key)

        def get(self, key: str, default: Any = None) -> Any:
            probes.append(key)
            return super().get(key, default)

    def count_probes(node: dict[str, Any]) -> CountingTree:
        return CountingTree({key: count_probes(child) for key, child in node.items()})

    package_location = CondaLockLoader.url_location(package_url)
    assert package_location is not None
    origin, package_path = package_location
    locations[origin] = count_probes(locations[origin])

    assert CondaLockLoader._url_matches_locations(package_url, locations)
    assert len(probes) <= 2 * len(package_path)


@pytest.mark.parametrize(
    ("package_url", "channel_urls", "expected"),
    [
        pytest.param(
            "https://files.pythonhosted.org/packages/pkg-1.0.whl",
            ("https://conda.anaconda.org/conda-pypi/noarch",),
            True,
            id="conda-pypi-wheel",
        ),
        pytest.param(
            "https://files.pythonhosted.org/packages/pkg-1.0.whl",
            ("https://conda.anaconda.org/conda-forge/noarch",),
            False,
            id="wheel-without-conda-pypi",
        ),
        pytest.param(
            "https://example.com/packages/pkg-1.0.whl",
            ("https://conda.anaconda.org/conda-pypi/noarch",),
            False,
            id="other-external-origin",
        ),
    ],
)
def test_url_matches_channel_wheel_origin(
    package_url: str,
    channel_urls: tuple[str, ...],
    expected: bool,
) -> None:
    assert CondaLockLoader.url_matches_channel(package_url, channel_urls) is expected


def test_url_matches_grouped_conda_pypi_channel(grouped_channels: None) -> None:
    assert CondaLockLoader.url_matches_channel(
        "https://files.pythonhosted.org/packages/pkg-1.0.whl",
        ("https://conda.anaconda.org/conda-pypi",),
    )


@pytest.mark.parametrize("metadata_only", [False, True], ids=["full", "metadata"])
def test_conda_lock_loader_keeps_grouped_channel_names(
    grouped_channels: None,
    selective_lock_data: dict,
    fake_records_factory: list[dict[str, object]],
    tmp_path: Path,
    metadata_only: bool,
) -> None:
    environment = selective_lock_data["environments"]["default"]
    environment["channels"].append({"url": "https://conda.anaconda.org/bioconda"})
    environment["packages"]["osx-arm64"].pop()
    loader = CondaLockLoader(tmp_path / "conda.lock", data=selective_lock_data)

    (env,) = loader.envs_for({"osx-arm64": None}, metadata_only=metadata_only)

    assert env.config.channels == ("conda-forge", "bioconda")


def test_satisfiability_accepts_pin_to_grouped_channel(
    grouped_channels: None,
    satisfiability_config_factory: Callable[..., WorkspaceConfig],
    selective_lock_data: dict,
) -> None:
    del selective_lock_data["environments"]["test"]
    del selective_lock_data["environments"]["default"]["packages"]["linux-64"]
    config = satisfiability_config_factory(
        platforms=["osx-arm64"],
        channels=["conda-forge"],
        deps={"certifi": MatchSpec(name="certifi", channel="conda-forge")},
    )

    status = check_lockfile_satisfiability(config, selective_lock_data, "osx-arm64")

    assert status.status == LockfileStatus.UP_TO_DATE, status.reason


def test_conda_lock_loader_assigns_wheels_to_grouped_conda_pypi(
    grouped_channels: None,
    wheel_lockfile: tuple[dict[str, Any], PackageRecord],
) -> None:
    data, _ = wheel_lockfile

    (record,) = CondaLockLoader.package_records_for_env_data(
        data, "default", "linux-64"
    )

    assert record.channel.base_url == "https://conda.anaconda.org/conda-pypi"


@pytest.mark.parametrize(
    ("record", "detail"),
    [
        ({"sha256": "invalid"}, "invalid sha256 digest"),
        ({"md5": "invalid"}, "invalid md5 digest"),
        ({}, "missing a sha256 or md5 digest"),
    ],
    ids=["sha256", "md5", "missing"],
)
def test_digest_integrity_errors_redact_package_credentials(
    tmp_path: Path,
    record: dict[str, str],
    detail: str,
) -> None:
    package_url = (
        "HTTPS://digest-user:digest-password@conda.anaconda.org/"
        "t/digest-token/private/linux-64/python-3.12.0-0.conda"
        "?digest-query=secret#digest-fragment"
    )

    with pytest.raises(LockfileIntegrityError) as exc_info:
        CondaLockLoader.digest_fragment_for_record(
            record,
            package_url,
            path=tmp_path / LOCKFILE_NAME,
        )

    assert detail in exc_info.value.reason
    assert (
        "HTTPS://conda.anaconda.org/private/linux-64/python-3.12.0-0.conda"
        in exc_info.value.reason
    )
    for secret in (
        "digest-user",
        "digest-password",
        "digest-token",
        "digest-query",
        "digest-fragment",
    ):
        assert secret not in str(exc_info.value)


@pytest.mark.parametrize(
    ("package_url", "package_record", "match"),
    [
        pytest.param(
            "https://attacker.example/pkgs/linux-64/python-3.11.9-hbad_0.tar.bz2",
            {
                "conda": (
                    "https://attacker.example/pkgs/linux-64/"
                    "python-3.11.9-hbad_0.tar.bz2"
                ),
                "sha256": "0" * 64,
            },
            "not under any channel",
            id="off-channel",
        ),
        pytest.param(
            (
                "https://example.com/channel/linux-64/../../outside/"
                "python-3.11.9-hbad_0.tar.bz2"
            ),
            {
                "conda": (
                    "https://example.com/channel/linux-64/../../outside/"
                    "python-3.11.9-hbad_0.tar.bz2"
                ),
                "sha256": "0" * 64,
            },
            "not under any channel",
            id="channel-path-traversal",
        ),
        pytest.param(
            (
                "https://example.com/channel/linux-64/%2e%2e/outside/"
                "python-3.11.9-hbad_0.tar.bz2"
            ),
            {
                "conda": (
                    "https://example.com/channel/linux-64/%2e%2e/outside/"
                    "python-3.11.9-hbad_0.tar.bz2"
                ),
                "sha256": "0" * 64,
            },
            "not under any channel",
            id="encoded-channel-path-traversal",
        ),
        pytest.param(
            "https://example.com/channel/linux-64/python-3.11.9-hgood_0.tar.bz2",
            None,
            "no top-level package record",
            id="missing-top-level-record",
        ),
        pytest.param(
            "https://example.com/channel/linux-64/python-3.11.9-hgood_0.tar.bz2",
            {
                "conda": (
                    "https://example.com/channel/linux-64/python-3.11.9-hgood_0.tar.bz2"
                )
            },
            "missing a sha256 or md5 digest",
            id="missing-digest",
        ),
        pytest.param(
            "https://example.com/channel/linux-64/python-3.11.9-hgood_0.tar.bz2",
            {
                "conda": (
                    "https://example.com/channel/linux-64/python-3.11.9-hgood_0.tar.bz2"
                ),
                "sha256": "not-a-valid-sha256",
            },
            "invalid sha256 digest",
            id="invalid-sha256",
        ),
    ],
)
def test_install_from_lockfile_rejects_unbound_package_refs(
    tmp_path: Path,
    workspace_ctx_factory: Callable[..., WorkspaceContext],
    monkeypatch: pytest.MonkeyPatch,
    package_url: str,
    package_record: dict[str, str] | None,
    match: str,
) -> None:
    """Locked installs reject refs that are not bound to channel + hash metadata."""
    ctx = workspace_ctx_factory()
    packages = [] if package_record is None else [package_record]
    lockfile = {
        "version": LOCKFILE_VERSION,
        "environments": {
            "default": {
                "channels": [{"url": "https://example.com/channel"}],
                "packages": {"linux-64": [{"conda": package_url}]},
            }
        },
        "packages": packages,
    }
    buf = io.StringIO()
    yaml_dump(lockfile, buf)
    (tmp_path / LOCKFILE_NAME).write_text(buf.getvalue(), encoding="utf-8")

    get_records_calls: list[list] = []

    def fake_get_records(lines):
        get_records_calls.append(lines)
        return []

    monkeypatch.setattr(
        "conda.misc.get_package_records_from_explicit",
        fake_get_records,
    )

    with pytest.raises(LockfileIntegrityError) as exc_info:
        install_from_lockfile(ctx, "default")

    assert match in exc_info.value.reason
    assert get_records_calls == []


@pytest.mark.parametrize("metadata_field", ["depends", "constrains"])
@pytest.mark.parametrize(
    "metadata_value",
    [
        pytest.param(
            "https://nested-user:LEAKME@evil.example/t/token/pkg",
            id="direct-url",
        ),
        pytest.param(
            "python >=3.11 from https://nested-user:LEAKME@evil.example/pkg",
            id="embedded-url",
        ),
    ],
)
def test_lockfile_status_redacts_nested_metadata_before_validation(
    workspace_ctx_factory: Callable[..., WorkspaceContext],
    metadata_field: str,
    metadata_value: str,
) -> None:
    ctx = workspace_ctx_factory()
    channel = str(Channel("conda-forge"))
    package_url = f"{channel}/linux-64/python-3.12.0-0.conda"
    data = {
        "version": LOCKFILE_VERSION,
        "environments": {
            "default": {
                "channels": [{"url": channel}],
                "packages": {"linux-64": [{"conda": package_url}]},
            }
        },
        "packages": [
            {
                "conda": package_url,
                "sha256": "a" * 64,
                metadata_field: [metadata_value],
            }
        ],
    }

    status = check_lockfile_satisfiability(ctx.config, data, "linux-64")

    assert status.status == LockfileStatus.OUT_OF_DATE
    assert "LEAKME" not in status.reason
    assert "nested-user" not in status.reason
    assert "LEAKME" in repr(data)


@pytest.mark.parametrize(
    "package_url",
    [
        pytest.param(
            "https://attacker.example/pkgs/linux-64/python-3.11.9-hbad_0.tar.bz2",
            id="off-channel",
        ),
        pytest.param(
            "https://conda.anaconda.org/conda-forge/linux-64/../../outside/"
            "python-3.11.9-hbad_0.tar.bz2",
            id="channel-path-traversal",
        ),
    ],
)
def test_lockfile_status_rejects_off_channel_package_refs(package_url: str) -> None:
    """Freshness checks reject the off-channel URL used by the scan PoC."""
    config = WorkspaceConfig(
        name="lock-test",
        channels=[Channel("conda-forge")],
        platforms=["linux-64"],
        features={
            "default": Feature(
                name="default",
                conda_dependencies={"python": MatchSpec("python >=3.11")},
            )
        },
        environments={"default": Environment(name="default")},
    )
    lockfile_data = {
        "version": LOCKFILE_VERSION,
        "environments": {
            "default": {
                "channels": [{"url": str(Channel("conda-forge"))}],
                "packages": {"linux-64": [{"conda": package_url}]},
            }
        },
        "packages": [{"conda": package_url, "sha256": "0" * 64}],
    }

    status = check_lockfile_satisfiability(config, lockfile_data, "linux-64")

    assert status.status == LockfileStatus.OUT_OF_DATE
    assert "not under a declared channel" in status.reason


def test_lockfile_status_rejects_non_conda_only_package_refs(
    satisfiability_config_factory,
    lockfile_data_factory,
    non_conda_only_environment_ref: dict[str, str],
) -> None:
    """Freshness rejects external-only and mixed package references."""
    config = satisfiability_config_factory(platforms=["linux-64"])
    data = lockfile_data_factory()
    data["environments"]["default"]["packages"]["linux-64"].append(
        non_conda_only_environment_ref
    )

    status = check_lockfile_satisfiability(config, data, "linux-64")

    assert status.status == LockfileStatus.OUT_OF_DATE
    assert "must contain exactly one 'conda' entry" in status.reason


def test_install_from_lockfile_explicit_prefix_override(
    tmp_path: Path,
    workspace_ctx_factory: Callable[..., WorkspaceContext],
    monkeypatch: pytest.MonkeyPatch,
    install_record: PrefixRecord,
) -> None:
    """install_from_lockfile can install elsewhere while embedding a final prefix."""
    ctx = workspace_ctx_factory()
    package_url = "https://example.com/channel/linux-64/python-3.12-0.conda"
    package_sha256 = "a" * 64

    lockfile = tmp_path / LOCKFILE_NAME
    lockfile.write_text(
        "version: 1\n"
        "environments:\n"
        "  default:\n"
        "    channels:\n"
        "    - url: https://example.com/channel\n"
        "    packages:\n"
        "      linux-64:\n"
        f"      - conda: {package_url}\n"
        "packages:\n"
        f"- conda: {package_url}\n"
        f"  sha256: {package_sha256}\n",
        encoding="utf-8",
    )

    records_sentinel = [install_record]

    def fake_get_records(lines):
        assert lines == [f"{package_url}#sha256:{package_sha256}"]
        return records_sentinel

    monkeypatch.setattr(
        "conda.misc.get_package_records_from_explicit",
        fake_get_records,
    )

    install_prefix = tmp_path / "rootfs" / "opt" / "runtime"
    final_prefix = tmp_path / "final" / "runtime"
    install_calls: list[dict] = []

    def fake_install(*, package_cache_records, prefix, requested_specs=None):
        install_calls.append(
            {
                "records": package_cache_records,
                "prefix": prefix,
                "requested_specs": requested_specs,
                "target_prefix_override": conda_context.target_prefix_override,
            }
        )

    monkeypatch.setattr(
        "conda.misc.install_explicit_packages",
        fake_install,
    )

    install_from_lockfile(
        ctx,
        "default",
        prefix=install_prefix,
        target_prefix_override=final_prefix,
    )

    assert len(install_calls) == 1
    assert install_calls[0]["records"] == records_sentinel
    assert install_calls[0]["prefix"] == str(install_prefix)
    assert install_calls[0]["requested_specs"] == []
    assert install_calls[0]["target_prefix_override"] == str(final_prefix)
    assert conda_context.target_prefix_override == ""


@pytest.mark.parametrize(
    ("host", "target", "expected"),
    [
        ("linux-64", "linux-64", {}),
        ("linux-64", "linux-aarch64", {}),
        ("osx-arm64", "osx-64", {}),
        ("linux-64", "osx-arm64", {"CONDA_OVERRIDE_OSX": "11.0"}),
        ("linux-64", "osx-64", {"CONDA_OVERRIDE_OSX": "10.15"}),
        (
            "osx-arm64",
            "linux-64",
            {"CONDA_OVERRIDE_LINUX": "4.18", "CONDA_OVERRIDE_GLIBC": "2.17"},
        ),
        (
            "osx-arm64",
            "linux-aarch64",
            {"CONDA_OVERRIDE_LINUX": "4.18", "CONDA_OVERRIDE_GLIBC": "2.17"},
        ),
        ("linux-64", "win-64", {"CONDA_OVERRIDE_WIN": "0"}),
        (
            "win-64",
            "linux-64",
            {"CONDA_OVERRIDE_LINUX": "4.18", "CONDA_OVERRIDE_GLIBC": "2.17"},
        ),
        ("linux-64", "noarch", {}),
    ],
    ids=[
        "native-linux",
        "linux-to-linux-cross-arch",
        "osx-to-osx-cross-arch",
        "linux-to-osx-arm64",
        "linux-to-osx-64",
        "osx-to-linux-64",
        "osx-to-linux-aarch64",
        "linux-to-win",
        "win-to-linux",
        "noarch-target",
    ],
)
def test_virtual_package_overrides_by_target(
    monkeypatch: pytest.MonkeyPatch,
    host: str,
    target: str,
    expected: dict[str, str],
) -> None:
    """Overrides trigger only when host family differs from the target family."""
    monkeypatch.setattr(conda_context, "_subdir", host)
    monkeypatch.delenv("CONDA_OVERRIDE_LINUX", raising=False)
    monkeypatch.delenv("CONDA_OVERRIDE_GLIBC", raising=False)
    monkeypatch.delenv("CONDA_OVERRIDE_OSX", raising=False)
    monkeypatch.delenv("CONDA_OVERRIDE_WIN", raising=False)

    env = ResolvedEnvironment(name="test")
    assert env.virtual_package_overrides(target) == expected


def test_virtual_package_overrides_respect_existing_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Explicit ``CONDA_OVERRIDE_*`` values win over the baseline."""
    monkeypatch.setattr(conda_context, "_subdir", "osx-arm64")
    monkeypatch.setenv("CONDA_OVERRIDE_LINUX", "5.15")
    monkeypatch.setenv("CONDA_OVERRIDE_GLIBC", "2.28")

    env = ResolvedEnvironment(name="test")
    assert env.virtual_package_overrides("linux-64") == {}


@pytest.mark.parametrize(
    ("system_requirements", "expected"),
    [
        (
            {},
            {"CONDA_OVERRIDE_LINUX": "4.18", "CONDA_OVERRIDE_GLIBC": "2.17"},
        ),
        (
            {"glibc": "2.28"},
            {"CONDA_OVERRIDE_LINUX": "4.18", "CONDA_OVERRIDE_GLIBC": "2.28"},
        ),
        (
            {"libc": "2.28"},
            {"CONDA_OVERRIDE_LINUX": "4.18", "CONDA_OVERRIDE_GLIBC": "2.28"},
        ),
        (
            {"__glibc": "2.34"},
            {"CONDA_OVERRIDE_LINUX": "4.18", "CONDA_OVERRIDE_GLIBC": "2.34"},
        ),
        (
            {"linux": "5.10"},
            {
                "CONDA_OVERRIDE_LINUX": "5.10",
                "CONDA_OVERRIDE_GLIBC": "2.17",
            },
        ),
        (
            {"osx": "12.0"},
            {"CONDA_OVERRIDE_LINUX": "4.18", "CONDA_OVERRIDE_GLIBC": "2.17"},
        ),
        (
            {"glibc": "2.28.*"},
            {"CONDA_OVERRIDE_LINUX": "4.18", "CONDA_OVERRIDE_GLIBC": "2.17"},
        ),
    ],
    ids=[
        "default-baseline",
        "bare-name-wins",
        "pixi-name-wins",
        "dunder-name-wins",
        "linux-kernel-requirement",
        "unrelated-requirement-ignored",
        "range-ignored",
    ],
)
def test_virtual_package_overrides_lift_system_requirements(
    monkeypatch: pytest.MonkeyPatch,
    system_requirements: dict[str, str],
    expected: dict[str, str],
) -> None:
    """``[system-requirements]`` versions are lifted into the overrides."""
    monkeypatch.setattr(conda_context, "_subdir", "osx-arm64")
    monkeypatch.delenv("CONDA_OVERRIDE_GLIBC", raising=False)
    monkeypatch.delenv("CONDA_OVERRIDE_LINUX", raising=False)

    env = ResolvedEnvironment(name="test", system_requirements=system_requirements)
    assert env.virtual_package_overrides("linux-64") == expected


@pytest.mark.parametrize("host", ["osx-arm64", "linux-64"])
@pytest.mark.parametrize(
    ("declared", "detected", "override", "expected"),
    [
        ({"cuda": "12"}, NULL, None, ["12"]),
        ({"cuda": "12"}, "13.0", None, ["13.0"]),
        ({"cuda": "12"}, NULL, "12.4", ["12.4"]),
        ({"cuda": "12"}, NULL, "", []),
        ({}, NULL, None, []),
        ({"cuda": "*"}, NULL, None, []),
        ({"cuda": "12,<13"}, NULL, None, []),
    ],
    ids=[
        "declared",
        "detected-wins",
        "override-wins",
        "override-off",
        "undeclared",
        "any-version",
        "range",
    ],
)
def test_declared_cuda_is_used_without_cuda_on_the_machine(
    monkeypatch: pytest.MonkeyPatch,
    host: str,
    declared: dict[str, str],
    detected: Any,
    override: str | None,
    expected: list[str],
) -> None:
    """The declared version only fills in for CUDA that conda can't detect."""
    monkeypatch.setattr(conda_context, "_subdir", host)
    monkeypatch.setattr(
        "conda.plugins.virtual_packages.cuda.cached_cuda_version", lambda: detected
    )
    monkeypatch.delenv("CONDA_OVERRIDE_CUDA", raising=False)
    if override is not None:
        monkeypatch.setenv("CONDA_OVERRIDE_CUDA", override)

    env = ResolvedEnvironment(name="test", system_requirements=declared)
    with env.scoped_virtual_packages("linux-64"):
        records = conda_context.plugin_manager.get_virtual_package_records()

    assert [record.version for record in records if record.name == "__cuda"] == expected


@pytest.fixture
def empty_linux_lock(
    workspace_ctx_factory: Callable[..., WorkspaceContext],
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[WorkspaceContext, dict[str, Any]]:
    """A linux-64 lockfile without packages, usable from any machine."""
    monkeypatch.setattr(conda_context, "_native_subdir", lambda: "linux-64")
    monkeypatch.setattr("conda.misc.get_package_records_from_explicit", lambda urls: [])
    return workspace_ctx_factory(), {
        "version": 1,
        "environments": {
            "default": {
                "channels": [{"url": "https://conda.anaconda.org/conda-forge"}],
                "packages": {"linux-64": []},
            }
        },
        "packages": [],
    }


def test_lockfile_install_checks_declared_cuda_on_this_machine(
    empty_linux_lock: tuple[WorkspaceContext, dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A lockfile that is current for the declared CUDA still needs real CUDA."""
    monkeypatch.delenv("CONDA_OVERRIDE_CUDA", raising=False)
    monkeypatch.setattr(
        "conda.plugins.virtual_packages.cuda.cached_cuda_version", lambda: NULL
    )
    ctx, data = empty_linux_lock
    ctx.config.platform_system_requirements = {"linux-64": {"cuda": "12"}}

    status = check_lockfile_satisfiability(ctx.config, data, "linux-64")
    assert status.status == LockfileStatus.UP_TO_DATE, status.reason
    with pytest.raises(CondaWorkspacesError, match="does not satisfy __cuda"):
        LockfileInstallPlan.prepare(
            ctx, "default", platform="linux-64", lockfile_data=data
        )


@pytest.mark.parametrize(
    ("declared", "unsatisfied"),
    [
        ({"cuda": "12.4"}, None),
        ({"cuda": "12.6"}, "__cuda"),
        ({"cuda": "12.4", "glibc": "99"}, "__glibc"),
    ],
    ids=["same-version", "newer-version", "other-requirement"],
)
def test_lockfile_install_with_cuda_override_keeps_other_checks(
    empty_linux_lock: tuple[WorkspaceContext, dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
    declared: dict[str, str],
    unsatisfied: str | None,
) -> None:
    """Image builds set this override on machines without a GPU."""
    monkeypatch.setenv("CONDA_OVERRIDE_CUDA", "12.4")
    ctx, data = empty_linux_lock
    ctx.config.platform_system_requirements = {"linux-64": declared}

    with (
        nullcontext()
        if unsatisfied is None
        else pytest.raises(CondaWorkspacesError, match=f"not satisfy {unsatisfied}")
    ):
        LockfileInstallPlan.prepare(
            ctx, "default", platform="linux-64", lockfile_data=data
        )


@pytest.mark.parametrize(
    (
        "host",
        "target",
        "system_requirements",
        "expected_glibc_during_solve",
        "expected_linux_during_solve",
    ),
    [
        ("osx-arm64", "linux-64", {}, "2.17", "4.18"),
        ("osx-arm64", "linux-64", {"linux": "5.10"}, "2.17", "5.10"),
        ("linux-64", "linux-64", {"linux": "5.10"}, None, None),
    ],
    ids=[
        "cross-compile-seeds-baseline",
        "cross-compile-seeds-linux-requirement",
        "native-leaves-env-unchanged",
    ],
)
def test_solve_for_platform_virtual_package_env(
    monkeypatch: pytest.MonkeyPatch,
    workspace_ctx_factory: Callable[..., WorkspaceContext],
    resolved_envs_factory,
    host: str,
    target: str,
    system_requirements: dict[str, str],
    expected_glibc_during_solve: str | None,
    expected_linux_during_solve: str | None,
) -> None:
    """``solve_for_platform`` seeds baselines only when host differs from target."""
    monkeypatch.setattr(conda_context, "_subdir", host)
    monkeypatch.delenv("CONDA_OVERRIDE_GLIBC", raising=False)
    monkeypatch.delenv("CONDA_OVERRIDE_LINUX", raising=False)

    ctx = workspace_ctx_factory()
    resolved = resolved_envs_factory(default=[target])["default"]
    resolved.conda_dependencies = {"python": MatchSpec("python=3.12")}
    resolved.system_requirements = system_requirements

    observed: dict[str, object] = {}

    class FakeSolver:
        def __init__(self, *args, **kwargs) -> None:
            observed["CONDA_OVERRIDE_GLIBC"] = os.environ.get("CONDA_OVERRIDE_GLIBC")
            observed["CONDA_OVERRIDE_LINUX"] = os.environ.get("CONDA_OVERRIDE_LINUX")
            observed["_subdir"] = conda_context.subdir

        def solve_final_state(self, **kwargs) -> list:
            observed["solve_kwargs"] = kwargs
            return []

    monkeypatch.setattr(
        conda_context.plugin_manager,
        "get_cached_solver_backend",
        lambda: FakeSolver,
    )

    resolved.solve_for_platform(target, prefix=ctx.env_prefix(resolved.name))

    assert observed["CONDA_OVERRIDE_GLIBC"] == expected_glibc_during_solve
    assert observed["CONDA_OVERRIDE_LINUX"] == expected_linux_during_solve
    assert observed["_subdir"] == target
    assert observed["solve_kwargs"] == {"prune": True}
    # After the solve, any baseline the context manager applied must
    # have been restored — nothing leaks into the surrounding process.
    assert os.environ.get("CONDA_OVERRIDE_GLIBC") is None
    assert os.environ.get("CONDA_OVERRIDE_LINUX") is None


def test_solve_for_platform_selective_update_uses_constrained_root(
    monkeypatch: pytest.MonkeyPatch,
    workspace_ctx_factory: Callable[..., WorkspaceContext],
) -> None:
    ctx = workspace_ctx_factory()
    python_spec = MatchSpec(
        name="python",
        version=">=3.10",
        channel="conda-forge",
        subdir="linux-64",
        build="py_0",
        sha256="a" * 64,
    )
    resolved = ResolvedEnvironment(
        name="default",
        channels=[Channel("conda-forge")],
        conda_dependencies={
            "numpy": MatchSpec("numpy <2"),
            "python": python_spec,
        },
        pypi_dependencies={"requests": PyPIDependency(name="requests", spec=">=2")},
    )
    observed: dict[str, object] = {}

    class FakeSolver:
        def __init__(self, prefix, channels, subdirs, specs_to_add=(), **kwargs):
            observed["prefix"] = prefix
            observed["channels"] = channels
            observed["subdirs"] = subdirs
            observed["specs"] = list(specs_to_add)
            observed["constructor_kwargs"] = kwargs

        def solve_final_state(self, **kwargs):
            observed["solve_kwargs"] = kwargs
            return []

    monkeypatch.setattr(
        conda_context.plugin_manager,
        "get_cached_solver_backend",
        lambda: FakeSolver,
    )

    resolved.solve_for_platform(
        "linux-64",
        prefix=ctx.env_prefix("default"),
        update_names={"python"},
    )

    specs = observed["specs"]
    assert isinstance(specs, list)
    assert specs == [python_spec]
    assert observed["constructor_kwargs"] == {"command": "update"}
    assert observed["solve_kwargs"] == {
        "update_modifier": UpdateModifier.FREEZE_INSTALLED,
        "prune": False,
    }


def test_solve_for_platform_selective_update_rejects_undeclared_root(
    workspace_ctx_factory: Callable[..., WorkspaceContext],
) -> None:
    ctx = workspace_ctx_factory()
    resolved = ResolvedEnvironment(
        name="default",
        conda_dependencies={"python": MatchSpec("python >=3.10")},
    )

    with pytest.raises(ValueError, match="undeclared conda dependencies: numpy"):
        resolved.solve_for_platform(
            "linux-64",
            prefix=ctx.env_prefix("default"),
            update_names={"numpy"},
        )


@pytest.fixture
def write_fragment() -> Callable[[WorkspaceContext, dict, str], Path]:
    """Factory that solves one platform into a ``conda.lock.<platform>`` fragment.

    ``conda_lockfiles.load_yaml`` caches parsed YAML by path; fragment
    files are rewritten between calls in the merge tests, so the
    factory evicts the cache after every write to keep subsequent
    reads fresh.
    """

    def _factory(ctx: WorkspaceContext, resolved_envs, platform: str) -> Path:
        target = ctx.root / f"conda.lock.{platform}"
        generate_lockfile(
            ctx,
            resolved_envs,
            platforms=(platform,),
            output_path=target,
        )
        load_yaml.cache_clear()
        return target

    return _factory


def test_merge_lockfiles_byte_stable_with_single_run(
    workspace_ctx_factory: Callable[..., WorkspaceContext],
    fake_solver_factory,
    resolved_envs_factory,
    write_fragment: Callable[[WorkspaceContext, dict, str], Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Merging per-platform fragments must match a single-run lockfile byte-for-byte."""
    ctx_single = workspace_ctx_factory(env_names=["default", "test"])
    fake_solver_factory()
    solve = ResolvedEnvironment.solve_for_platform
    shared = PackageRecord(
        name="tzdata",
        version="2026e",
        build="0",
        build_number=0,
        url="https://conda.anaconda.org/conda-forge/noarch/tzdata-2026e-0.conda",
        sha256="a" * 64,
    )
    monkeypatch.setattr(
        ResolvedEnvironment,
        "solve_for_platform",
        lambda self, platform, **kwargs: [
            *solve(self, platform, **kwargs),
            *([shared] if self.name == "default" else []),
        ],
    )
    resolved_envs = resolved_envs_factory(
        default=["linux-64", "osx-arm64"],
        test=["linux-64", "osx-arm64"],
    )
    single_path = generate_lockfile(ctx_single, resolved_envs)
    single_content = single_path.read_text(encoding="utf-8")

    ctx_split = workspace_ctx_factory(env_names=["default", "test"])
    ctx_split.config.platforms.append("osx-arm64")
    resolved_envs_split = resolved_envs_factory(
        default=["linux-64", "osx-arm64"],
        test=["linux-64", "osx-arm64"],
    )
    frag_linux = write_fragment(ctx_split, resolved_envs_split, "linux-64")
    frag_osx = write_fragment(ctx_split, resolved_envs_split, "osx-arm64")

    # Delete any lockfile left behind by the fragment solves so the
    # merge writes into a clean slate.
    merged_path = lockfile_path(ctx_split)
    if merged_path.exists():
        merged_path.unlink()

    result = merge_lockfiles([frag_linux, frag_osx], ctx_split)
    assert result == merged_path
    assert merged_path.read_text(encoding="utf-8") == single_content


def test_merge_lockfiles_dry_run_preserves_output(
    workspace_ctx_factory: Callable[..., WorkspaceContext],
    fake_solver_factory,
    resolved_envs_factory,
    write_fragment: Callable[[WorkspaceContext, dict, str], Path],
    snapshot_tree: SnapshotTree,
) -> None:
    ctx = workspace_ctx_factory(env_names=["default"])
    ctx.config.platforms.append("osx-arm64")
    fake_solver_factory()
    resolved_envs = resolved_envs_factory(default=["linux-64", "osx-arm64"])
    fragments = [
        write_fragment(ctx, resolved_envs, "linux-64"),
        write_fragment(ctx, resolved_envs, "osx-arm64"),
    ]
    target = lockfile_path(ctx)
    target.write_bytes(b"existing lock")
    content: list[str] = []
    before = snapshot_tree(ctx.root)

    result = merge_lockfiles(
        fragments, ctx, dry_run=True, publish_lockfile=content.append
    )

    assert result == target
    assert snapshot_tree(ctx.root) == before
    assert list(load_lockfile_data(content[0])["environments"]) == ["default"]


def test_lockfile_changes_after_platform_changed_subdir(tmp_path: Path) -> None:
    """Only the changed platform is reported, with its old package."""

    def content(subdir: str) -> str:
        base = "https://conda.anaconda.org/conda-forge"
        packages = {
            "board": f"{base}/{subdir}/demo-1.0-{subdir.replace('-', '_')}.conda",
            "osx-arm64": f"{base}/osx-arm64/demo-1.0-0.conda",
        }
        data = {
            "version": 1,
            "environments": {
                "default": {
                    "channels": [{"url": base}],
                    "packages": {
                        name: [{"conda": url}] for name, url in packages.items()
                    },
                }
            },
            "packages": [
                {"conda": url, "sha256": "a" * 64} for url in packages.values()
            ],
        }
        return json.dumps(data)

    path = tmp_path / LOCKFILE_NAME
    path.write_text(content("linux-64"), encoding="utf-8")

    changes = lockfile_changes(path, content("linux-aarch64"))

    assert changes is not None
    assert [
        (change["platform"], change["old"]["build"], change["new"]["build"])
        for change in changes
    ] == [("board", "linux_64", "linux_aarch64")]


@pytest.mark.parametrize("dry_run", [False, True], ids=["write", "dry-run"])
@pytest.mark.parametrize(
    ("change", "reason"),
    [
        pytest.param(
            "dependency", "Dependency 'ca-certificates' is required", id="dependency"
        ),
        pytest.param("other-platform", "for platform 'osx-arm64'", id="other-platform"),
        pytest.param("environment", "'test' is declared", id="environment"),
        pytest.param("platform", "Platform 'win-64' is declared", id="platform"),
        pytest.param("removed", "not declared in the manifest", id="removed"),
        pytest.param("empty", "'default' is declared", id="empty"),
        pytest.param(
            "removed-platform",
            "Platform 'osx-arm64' is not declared",
            id="removed-platform",
        ),
    ],
)
def test_merge_lockfiles_rejects_result_that_does_not_fit_manifest(
    workspace_ctx_factory: Callable[..., WorkspaceContext],
    fake_solver_factory,
    resolved_envs_factory,
    write_fragment: Callable[[WorkspaceContext, dict, str], Path],
    snapshot_tree: SnapshotTree,
    change: str,
    reason: str,
    dry_run: bool,
) -> None:
    ctx = workspace_ctx_factory()
    ctx.config.platforms.append("osx-arm64")
    fake_solver_factory()
    platforms = ["linux-64", "osx-arm64"]
    resolved_envs = resolved_envs_factory(default=platforms)
    fragments = [write_fragment(ctx, resolved_envs, platform) for platform in platforms]
    dependency = {"ca-certificates": MatchSpec("ca-certificates")}
    if change == "dependency":
        ctx.config.features["default"].conda_dependencies.update(dependency)
    elif change == "other-platform":
        ctx.config.features["default"].target_conda_dependencies["osx-arm64"] = (
            dependency
        )
    elif change == "environment":
        ctx.config.environments["test"] = Environment(name="test")
    elif change == "platform":
        ctx.config.platforms.append("win-64")
    elif change == "removed-platform":
        ctx.config.platforms.remove("osx-arm64")
    elif change == "empty":
        del fragments[1:]
        fragments[0].write_text("version: 1\nenvironments: {}\npackages: []\n")
    else:
        ctx.config.environments = {"test": Environment(name="test")}
    lockfile_path(ctx).write_bytes(fragments[0].read_bytes())
    before = snapshot_tree(ctx.root)

    with pytest.raises(LockfileMergeError, match=reason):
        merge_lockfiles(fragments, ctx, dry_run=dry_run)

    assert snapshot_tree(ctx.root) == before


def test_merge_lockfiles_limits_apply_per_platform(
    workspace_ctx_factory: Callable[..., WorkspaceContext],
    fake_solver_factory,
    resolved_envs_factory,
    write_fragment: Callable[[WorkspaceContext, dict, str], Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """More platforms don't make a merge hit the limits sooner."""
    platforms = ["linux-64", "osx-arm64", "win-64"]
    ctx = workspace_ctx_factory()
    ctx.config.platforms = platforms
    fake_solver_factory()
    resolved_envs = resolved_envs_factory(default=platforms)
    fragments = [write_fragment(ctx, resolved_envs, platform) for platform in platforms]
    monkeypatch.setattr(lockfile_module, "MAX_LOCKFILE_BATCH_PACKAGE_REFS", 1)

    merge_lockfiles(fragments, ctx)

    assert lockfile_path(ctx).is_file()


@pytest.mark.parametrize("platform", ["linux-64", "osx-arm64"], ids=["this", "other"])
def test_merge_lockfiles_ignores_system_versions(
    workspace_ctx_factory: Callable[..., WorkspaceContext],
    fake_solver_factory,
    resolved_envs_factory,
    write_fragment: Callable[[WorkspaceContext, dict, str], Path],
    platform: str,
) -> None:
    """The merging machine can't know the system versions of the locking one."""
    ctx = workspace_ctx_factory(platform=platform)
    fake_solver_factory()
    fragment = write_fragment(ctx, resolved_envs_factory(default=[platform]), platform)
    data = load_lockfile_data(fragment.read_text(encoding="utf-8"))
    data["packages"][0]["depends"] = ["__glibc >=99", "__cuda >=99"]
    data["packages"][0]["constrains"] = ["__unix <0"]
    with fragment.open("w", encoding="utf-8") as stream:
        yaml_dump(data, stream)
    ctx.config.platform_system_requirements = {platform: {"cuda": "99"}}
    ctx.config.features["default"].conda_dependencies["__archspec"] = MatchSpec(
        "__archspec * nope"
    )

    merge_lockfiles([fragment], ctx)

    assert lockfile_path(ctx).is_file()


@pytest.fixture
def partial_merge(
    workspace_ctx_factory: Callable[..., WorkspaceContext],
    fake_solver_factory,
    resolved_envs_factory,
) -> tuple[WorkspaceContext, Path]:
    """Lock two environments on two platforms, then ``extra`` on ``linux-64`` alone."""
    ctx = workspace_ctx_factory(env_names=["default", "extra"])
    ctx.config.platforms.append("osx-arm64")
    fake_solver_factory()
    platforms = ["linux-64", "osx-arm64"]
    resolved_envs = resolved_envs_factory(default=platforms, extra=platforms)
    generate_lockfile(ctx, resolved_envs)
    fragment = generate_lockfile(
        ctx,
        {"extra": resolved_envs["extra"]},
        platforms=("linux-64",),
        output_path=ctx.root / "part.lock",
    )
    return ctx, fragment


def test_merge_lockfiles_keeps_targets_without_fragment(
    partial_merge: tuple[WorkspaceContext, Path],
) -> None:
    ctx, fragment = partial_merge
    output = lockfile_path(ctx)
    updated = "python-extra-linux-65.conda"
    expected = output.read_text(encoding="utf-8").replace(
        "python-extra-linux-64.conda", updated
    )
    fragment.write_text(
        fragment.read_text(encoding="utf-8").replace(
            "python-extra-linux-64.conda", updated
        ),
        encoding="utf-8",
    )

    merge_lockfiles([fragment], ctx)

    assert updated in expected
    assert output.read_text(encoding="utf-8") == expected


def test_merge_lockfiles_keeps_platforms_without_platform_list(
    partial_merge: tuple[WorkspaceContext, Path],
) -> None:
    """Without a platform list, no locked platform counts as undeclared."""
    ctx, fragment = partial_merge
    ctx.config.platforms.clear()
    expected = lockfile_path(ctx).read_text(encoding="utf-8")

    merge_lockfiles([fragment], ctx)

    assert lockfile_path(ctx).read_text(encoding="utf-8") == expected


@pytest.mark.parametrize("removed", ["environment", "platform"])
def test_merge_lockfiles_drops_undeclared_targets(
    partial_merge: tuple[WorkspaceContext, Path], removed: str
) -> None:
    ctx, fragment = partial_merge
    data = load_lockfile_path(lockfile_path(ctx))
    if removed == "environment":
        data["environments"]["old"] = data["environments"]["default"]
    else:
        packages = data["environments"]["default"]["packages"]
        packages["win-64"] = packages["linux-64"]
    content = io.StringIO()
    yaml_dump(data, content)
    lockfile_path(ctx).write_text(content.getvalue(), encoding="utf-8")

    merge_lockfiles([fragment], ctx)

    merged = load_lockfile_path(lockfile_path(ctx))["environments"]
    assert {name: list(env["packages"]) for name, env in merged.items()} == {
        "default": ["linux-64", "osx-arm64"],
        "extra": ["linux-64", "osx-arm64"],
    }


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        pytest.param("dependency", "for platform 'osx-arm64'", id="dependency"),
        pytest.param("channel", "Channel mismatch", id="channel"),
        pytest.param("invalid", "existing conda.lock", id="invalid"),
        pytest.param("unreadable", "existing conda.lock", id="unreadable"),
    ],
)
def test_merge_lockfiles_rejects_kept_targets_that_do_not_fit_manifest(
    partial_merge: tuple[WorkspaceContext, Path],
    snapshot_tree: SnapshotTree,
    monkeypatch: pytest.MonkeyPatch,
    change: str,
    reason: str,
) -> None:
    ctx, fragment = partial_merge
    if change == "dependency":
        ctx.config.features["default"].target_conda_dependencies["osx-arm64"] = {
            "ca-certificates": MatchSpec("ca-certificates")
        }
    elif change == "channel":
        ctx.config.channels.append(Channel("bioconda"))
    elif change == "invalid":
        lockfile_path(ctx).write_text("existing lock", encoding="utf-8")
    else:

        def deny(path: Path) -> None:
            raise PermissionError(f"Permission denied: {path}")

        monkeypatch.setattr(lockfile_module, "load_lockfile_path", deny)
    before = snapshot_tree(ctx.root)

    with pytest.raises(LockfileMergeError, match=reason):
        merge_lockfiles([fragment], ctx)

    assert snapshot_tree(ctx.root) == before


@pytest.mark.parametrize(
    ("update", "expected"),
    [
        pytest.param({}, ["sha256", "license", "conda"], id="equal"),
        pytest.param({"license": "MIT"}, "MIT", id="metadata"),
        pytest.param({"sha256": "b" * 64}, None, id="digest"),
    ],
)
def test_merge_lockfiles_reconciles_records_shared_with_kept_targets(
    partial_merge: tuple[WorkspaceContext, Path],
    update: dict[str, str],
    expected: str | list[str] | None,
) -> None:
    """Equal records stay untouched, and a fragment's metadata wins otherwise."""
    ctx, fragment = partial_merge
    url = f"{Channel('conda-forge')}/noarch/demo-1.0-0.conda"
    metadata = {"sha256": "a" * 64, "license": "BSD"}
    for path, record in (
        (lockfile_path(ctx), {**metadata, "conda": url}),
        (fragment, {"conda": url, **metadata, **update}),
    ):
        data = load_lockfile_path(path)
        for environment in data["environments"].values():
            for refs in environment["packages"].values():
                refs.append({"conda": url})
        data["packages"].append(record)
        content = io.StringIO()
        yaml_dump(data, content)
        path.write_text(content.getvalue(), encoding="utf-8")

    if expected is None:
        with pytest.raises(LockfileMergeError, match="Conflicting package metadata"):
            merge_lockfiles([fragment], ctx)
        return
    merge_lockfiles([fragment], ctx)

    record = CondaLockLoader(lockfile_path(ctx)).package_records_by_url()[url]
    assert expected in (list(record), record["license"])


def test_merge_lockfiles_rejects_output_changed_while_reading_fragments(
    workspace_ctx_factory: Callable[..., WorkspaceContext],
    fake_solver_factory,
    resolved_envs_factory,
    write_fragment: Callable[[WorkspaceContext, dict, str], Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ctx = workspace_ctx_factory(env_names=["default"])
    fake_solver_factory()
    fragment = write_fragment(
        ctx,
        resolved_envs_factory(default=["linux-64"]),
        "linux-64",
    )
    output = lockfile_path(ctx)
    output.write_text("original", encoding="utf-8")
    concurrent = "concurrent"
    read_regular_file_bytes = lockfile_module.read_regular_file_bytes
    raced = False

    def replace_output(path: Path, *args, **kwargs) -> bytes:
        nonlocal raced
        if path == fragment and not raced:
            output.write_text(concurrent, encoding="utf-8")
            raced = True
        return read_regular_file_bytes(path, *args, **kwargs)

    monkeypatch.setattr(
        lockfile_module,
        "read_regular_file_bytes",
        replace_output,
    )

    with pytest.raises(ValueError, match="changed before writing"):
        merge_lockfiles([fragment], ctx)

    assert raced is True
    assert output.read_text(encoding="utf-8") == concurrent


def test_merge_lockfiles_does_not_follow_raced_symlink(
    tmp_path: Path,
    workspace_ctx_factory: Callable[..., WorkspaceContext],
    fake_solver_factory,
    resolved_envs_factory,
    write_fragment: Callable[[WorkspaceContext, dict, str], Path],
    race_symlink_on_publish: Callable[[Path, Path], list[bool]],
) -> None:
    ctx = workspace_ctx_factory(env_names=["default"])
    fake_solver_factory()
    resolved_envs = resolved_envs_factory(default=["linux-64"])
    fragment = write_fragment(ctx, resolved_envs, "linux-64")
    output = lockfile_path(ctx)
    outside = tmp_path / "outside.lock"
    outside.write_text("keep\n", encoding="utf-8")
    raced = race_symlink_on_publish(output, outside)

    with pytest.raises(FileExistsError):
        merge_lockfiles([fragment], ctx)

    assert raced == [True]
    assert output.is_symlink()
    assert outside.read_text(encoding="utf-8") == "keep\n"


def test_merge_lockfiles_rejects_symlinked_fragment(
    tmp_path: Path,
    workspace_ctx_factory: Callable[..., WorkspaceContext],
    fake_solver_factory,
    resolved_envs_factory,
    write_fragment: Callable[[WorkspaceContext, dict, str], Path],
) -> None:
    ctx = workspace_ctx_factory(env_names=["default"])
    fake_solver_factory()
    fragment = write_fragment(
        ctx,
        resolved_envs_factory(default=["linux-64"]),
        "linux-64",
    )
    linked_fragment = tmp_path / "linked.lock"
    linked_fragment.symlink_to(fragment)

    with pytest.raises(LockfileMergeError, match="does not exist"):
        merge_lockfiles([linked_fragment], ctx)


def test_merge_lockfiles_rejects_oversized_fragment(
    monkeypatch: pytest.MonkeyPatch,
    workspace_ctx_factory: Callable[..., WorkspaceContext],
    fake_solver_factory,
    resolved_envs_factory,
    write_fragment: Callable[[WorkspaceContext, dict, str], Path],
) -> None:
    ctx = workspace_ctx_factory(env_names=["default"])
    fake_solver_factory()
    fragment = write_fragment(
        ctx,
        resolved_envs_factory(default=["linux-64"]),
        "linux-64",
    )
    monkeypatch.setattr(lockfile_module, "MAX_LOCKFILE_BYTES", 8)

    with pytest.raises(LockfileMergeError, match="cannot be read safely"):
        merge_lockfiles([fragment], ctx)


@pytest.mark.parametrize(
    ("budget", "match"),
    [
        pytest.param("bytes", "aggregate maximum size", id="bytes"),
        pytest.param("items", "aggregate collection items", id="items"),
        pytest.param("strings", "string content", id="strings"),
    ],
)
def test_merge_lockfiles_enforces_aggregate_fragment_budgets(
    tmp_path: Path,
    workspace_ctx_factory: Callable[..., WorkspaceContext],
    monkeypatch: pytest.MonkeyPatch,
    budget: str,
    match: str,
) -> None:
    ctx = workspace_ctx_factory()
    content = "version: 1\nenvironments: {}\npackages: []\n"
    if budget == "strings":
        content += "scalar: &scalar " + "a" * 256 + "\nmetadata: [*scalar]\n"
    fragments = [tmp_path / "conda.lock.a", tmp_path / "conda.lock.b"]
    for fragment in fragments:
        fragment.write_bytes(content.encode("utf-8"))
    if budget == "bytes":
        monkeypatch.setattr(
            lockfile_module,
            "MAX_LOCKFILE_BYTES",
            len(content.encode("utf-8")) + 1,
        )
    elif budget == "strings":
        monkeypatch.setattr(lockfile_module, "MAX_LOCKFILE_BYTES", 1024)
        assert sum(fragment.stat().st_size for fragment in fragments) < 1024
        load_lockfile_data(content)
    else:
        monkeypatch.setattr(lockfile_module, "MAX_LOCKFILE_ITEMS", 4)

    with pytest.raises(LockfileMergeError, match=match):
        merge_lockfiles(fragments, ctx)


@pytest.mark.parametrize(
    ("budget", "match"),
    [
        pytest.param("bytes", "maximum (?:size|expanded string content)", id="bytes"),
        pytest.param("items", "Merged lockfile.*collection items", id="items"),
    ],
)
def test_merge_lockfiles_enforces_merged_structure_budgets(
    tmp_path: Path,
    workspace_ctx_factory: Callable[..., WorkspaceContext],
    monkeypatch: pytest.MonkeyPatch,
    budget: str,
    match: str,
) -> None:
    ctx = workspace_ctx_factory()
    ctx.config.channels = [
        Channel(f"https://repo{index}.example.test/a-long-channel-name")
        for index in range(5)
    ]
    content = (
        "version: 1\n"
        "environments:\n"
        "  default:\n"
        "    channels: []\n"
        "    packages: {}\n"
        "packages: []\n"
    )
    fragment = tmp_path / "conda.lock.fragment"
    fragment.write_text(content, encoding="utf-8")
    if budget == "bytes":
        monkeypatch.setattr(
            lockfile_module,
            "MAX_LOCKFILE_BYTES",
            len(content.encode("utf-8")) + 10,
        )
    else:
        monkeypatch.setattr(lockfile_module, "MAX_LOCKFILE_ITEMS", 12)

    with pytest.raises(LockfileMergeError, match=match):
        merge_lockfiles([fragment], ctx)


@pytest.mark.parametrize("metadata", ["ordinary", "merge", "comment"])
def test_merge_lockfiles_redacts_credentialed_fragment_urls(
    tmp_path: Path,
    workspace_ctx_factory: Callable[..., WorkspaceContext],
    metadata: str,
) -> None:
    ctx = workspace_ctx_factory(env_names=["default"])
    channel = (
        "https://merge-user:merge-password@conda.anaconda.org/"
        "t/merge-token/private?merge-query=secret#merge-fragment"
    )
    ctx.config.channels = [Channel(channel)]
    package_url = (
        "HTTPS://merge-user:merge-password@conda.anaconda.org/"
        "t/merge-token/private/linux-64/python-3.12.0-0.conda"
        "?merge-query=secret#merge-fragment"
    )
    fragment = tmp_path / "conda.lock.linux-64"
    fragment.write_text(
        "version: 1\n"
        "environments:\n"
        "  default:\n"
        "    channels:\n"
        f'    - url: "{channel}"\n'
        "    packages:\n"
        "      linux-64:\n"
        f'      - conda: "{package_url}"\n'
        "packages:\n"
        + (
            f'- <<: {{conda: "{package_url}"}}\n'
            if metadata == "merge"
            else f'- conda: "{package_url}"\n'
        )
        + (f"  # {package_url}\n" if metadata == "comment" else "")
        + f"  sha256: {'a' * 64}\n",
        encoding="utf-8",
    )
    load_yaml.cache_clear()

    output = merge_lockfiles([fragment], ctx)

    merged = load_yaml(output)
    expected_channel = "https://conda.anaconda.org/private"
    expected_package = (
        "HTTPS://conda.anaconda.org/private/linux-64/python-3.12.0-0.conda"
    )
    assert merged["environments"]["default"] == {
        "channels": [{"url": expected_channel}],
        "packages": {"linux-64": [{"conda": expected_package}]},
    }
    assert merged["packages"] == [{"conda": expected_package, "sha256": "a" * 64}]
    content = output.read_text(encoding="utf-8")
    for secret in (
        "merge-user",
        "merge-password",
        "merge-token",
        "merge-query",
        "merge-fragment",
    ):
        assert secret not in content


def test_merge_lockfiles_validates_output_before_reading_fragments(
    tmp_path: Path,
    workspace_ctx_factory: Callable[..., WorkspaceContext],
) -> None:
    ctx = workspace_ctx_factory()
    ctx.config.manifest_path = str(lockfile_path(ctx))

    with pytest.raises(ValueError, match="cannot overwrite"):
        merge_lockfiles([tmp_path / "missing-fragment"], ctx)


@pytest.mark.parametrize("dry_run", [False, True], ids=["write", "dry-run"])
def test_merge_lockfiles_rejects_empty_input(
    workspace_ctx_factory: Callable[..., WorkspaceContext],
    dry_run: bool,
) -> None:
    """An empty fragment list is a user error."""
    ctx = workspace_ctx_factory()
    with pytest.raises(LockfileMergeError, match="no lockfile fragments"):
        merge_lockfiles([], ctx, dry_run=dry_run)


def test_merge_lockfiles_missing_file(
    tmp_path: Path,
    workspace_ctx_factory: Callable[..., WorkspaceContext],
) -> None:
    ctx = workspace_ctx_factory()
    with pytest.raises(LockfileMergeError, match="does not exist"):
        merge_lockfiles([tmp_path / "missing.lock"], ctx)


@pytest.fixture(params=["list", "mapping"], ids=["aliased-list", "aliased-mapping"])
def aliased_lockfile_scalar(request: pytest.FixtureRequest) -> str:
    """A small YAML graph that expands when converted to a string."""
    content = "a0: &a0 [value]\n"
    for depth in range(1, 9):
        alias = f"*a{depth - 1}"
        value = (
            f"[{alias}, {alias}]"
            if request.param == "list"
            else f"{{left: {alias}, right: {alias}}}"
        )
        content += f"a{depth}: &a{depth} {value}\n"
    return content


@pytest.mark.parametrize(
    "consumer",
    ["status", "environments", "merge"],
    ids=["satisfiability", "discovery", "fragment-merge"],
)
@pytest.mark.parametrize(
    "version",
    ["*a8", "true", "1.0", '"1"', "null"],
    ids=["alias", "boolean", "float", "string", "missing"],
)
def test_lockfile_rejects_noninteger_version_without_expanding_aliases(
    tmp_path: Path,
    workspace_ctx_factory: Callable[..., WorkspaceContext],
    aliased_lockfile_scalar: str,
    consumer: str,
    version: str,
) -> None:
    ctx = workspace_ctx_factory()
    content = aliased_lockfile_scalar + (
        f"version: {version}\nenvironments: {{}}\npackages: []\n"
    )
    path = tmp_path / LOCKFILE_NAME
    path.write_text(content, encoding="utf-8")
    data = load_lockfile_data(content)
    loader = CondaLockLoader(path, data=data)
    assert loader.can_handle() is False

    if consumer == "status":
        result = check_lockfile_satisfiability(ctx.config, data, "linux-64")
        assert result.status == LockfileStatus.OUT_OF_DATE
        message = result.reason
    else:
        with pytest.raises((ValueError, LockfileMergeError)) as exc_info:
            if consumer == "environments":
                _ = loader.available_environments
            else:
                merge_lockfiles([path], ctx, dry_run=True)
        message = str(exc_info.value)
    assert "version" in message.lower()
    assert len(message) < 512


@pytest.mark.parametrize(
    "environment", ["default", "unlisted"], ids=["known", "unknown"]
)
def test_merge_lockfiles_rejects_aliased_channel_urls(
    tmp_path: Path,
    workspace_ctx_factory: Callable[..., WorkspaceContext],
    aliased_lockfile_scalar: str,
    environment: str,
) -> None:
    ctx = workspace_ctx_factory()
    fragment = tmp_path / "fragment.lock"
    fragment.write_text(
        aliased_lockfile_scalar + f"version: 1\nenvironments:\n  {environment}:\n"
        "    channels: [{url: *a8}]\n    packages: {}\npackages: []\n",
        encoding="utf-8",
    )
    with pytest.raises(LockfileMergeError, match="invalid channels"):
        merge_lockfiles([fragment], ctx, dry_run=True)
    assert not lockfile_path(ctx).exists()


def test_merge_lockfiles_rejects_wrong_version(
    tmp_path: Path,
    workspace_ctx_factory: Callable[..., WorkspaceContext],
) -> None:
    ctx = workspace_ctx_factory()
    bad = tmp_path / "conda.lock.bad"
    bad.write_text(
        "version: 99\nenvironments: {}\npackages: []\n",
        encoding="utf-8",
    )
    with pytest.raises(LockfileMergeError, match="version"):
        merge_lockfiles([bad], ctx)


def test_merge_lockfiles_fills_manifest_channels_for_fragment_subset(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Merge accepts fragments that omit an unused manifest-declared channel."""
    main = "https://repo.anaconda.com/pkgs/main"
    msys2 = "https://repo.anaconda.com/pkgs/msys2"
    config = WorkspaceConfig(
        name="fragment-channel-subset",
        channels=[Channel(main), Channel(msys2)],
        platforms=["linux-64", "win-64"],
        features={"default": Feature(name="default")},
        environments={"default": Environment(name="default")},
        root=str(tmp_path),
        manifest_path=str(tmp_path / "conda.toml"),
    )
    ctx = WorkspaceContext(config)
    ctx._cache["platform"] = "linux-64"
    resolved_envs = {
        "default": ResolvedEnvironment(
            name="default",
            platforms=["linux-64", "win-64"],
        )
    }

    def fake_solve(
        self: ResolvedEnvironment,
        platform: str,
        *,
        prefix: str | Path,
    ) -> list[_FakePkg]:
        return [_FakePkg("python", f"{main}/{platform}/python-{platform}.conda")]

    monkeypatch.setattr(ResolvedEnvironment, "solve_for_platform", fake_solve)

    frag_linux = generate_lockfile(
        ctx,
        resolved_envs,
        config=config,
        platforms=("linux-64",),
        output_path=tmp_path / "conda.lock.linux-64",
    )
    frag_win = generate_lockfile(
        ctx,
        resolved_envs,
        config=config,
        platforms=("win-64",),
        output_path=tmp_path / "conda.lock.win-64",
    )

    win_data = load_yaml(frag_win)
    win_data["environments"]["default"]["channels"] = [{"url": main}]
    buf = io.StringIO()
    yaml_dump(win_data, buf)
    frag_win.write_text(buf.getvalue(), encoding="utf-8")
    load_yaml.cache_clear()

    merged_path = merge_lockfiles([frag_linux, frag_win], ctx)
    merged = load_yaml(merged_path)

    assert merged["environments"]["default"]["channels"] == [
        {"url": main},
        {"url": msys2},
    ]
    assert set(merged["environments"]["default"]["packages"]) == {
        "linux-64",
        "win-64",
    }


def test_merge_lockfiles_preserves_manifest_channels_with_canonical_collision(
    grouped_channels: None,
    tmp_path: Path,
) -> None:
    """Merge preserves distinct manifest URLs even if conda canonicalizes them alike."""
    main = "https://repo.anaconda.com/pkgs/main"
    r = "https://repo.anaconda.com/pkgs/r"

    config = WorkspaceConfig(
        name="fragment-channel-collision",
        channels=[CondaChannel(main), CondaChannel(r)],
        platforms=["linux-64"],
        features={"default": Feature(name="default")},
        environments={"default": Environment(name="default")},
        root=str(tmp_path),
        manifest_path=str(tmp_path / "conda.toml"),
    )
    env = config.environments["default"]
    assert [str(ch) for ch in config.merged_channels(env)] == [main, r]
    ctx = WorkspaceContext(config)

    fragment = tmp_path / "conda.lock.linux-64"
    fragment.write_text(
        f"""\
version: 1
environments:
  default:
    channels:
    - url: {main}
    packages:
      linux-64:
      - conda: {main}/linux-64/python-linux-64.conda
packages:
- conda: {main}/linux-64/python-linux-64.conda
  sha256: {"a" * 64}
""",
        encoding="utf-8",
    )
    load_yaml.cache_clear()

    merged_path = merge_lockfiles([fragment], ctx)
    merged = load_yaml(merged_path)

    assert merged["environments"]["default"]["channels"] == [
        {"url": main},
        {"url": r},
    ]
    result = check_lockfile_satisfiability(config, merged, "linux-64")
    assert result.status == LockfileStatus.UP_TO_DATE


@pytest.mark.parametrize(
    ("fragment_channels", "case"),
    [
        pytest.param(
            [
                "https://repo.anaconda.com/pkgs/main",
                "https://repo.anaconda.com/pkgs/extra",
            ],
            "unknown",
            id="unknown-channel",
        ),
        pytest.param(
            [
                "https://repo.anaconda.com/pkgs/msys2",
                "https://repo.anaconda.com/pkgs/main",
            ],
            "reordered",
            id="reordered-subset",
        ),
    ],
)
def test_merge_lockfiles_rejects_manifest_channel_mismatch(
    tmp_path: Path,
    fragment_channels: list[str],
    case: str,
) -> None:
    """Fragments can omit manifest channels but cannot add or reorder them."""
    main = "https://repo.anaconda.com/pkgs/main"
    msys2 = "https://repo.anaconda.com/pkgs/msys2"
    config = WorkspaceConfig(
        name=f"fragment-channel-{case}",
        channels=[Channel(main), Channel(msys2)],
        platforms=["linux-64"],
        features={"default": Feature(name="default")},
        environments={"default": Environment(name="default")},
        root=str(tmp_path),
        manifest_path=str(tmp_path / "conda.toml"),
    )
    ctx = WorkspaceContext(config)
    channel_lines = "\n".join(f"    - url: {url}" for url in fragment_channels)
    fragment = tmp_path / "conda.lock.linux-64"
    fragment.write_text(
        f"""\
version: 1
environments:
  default:
    channels:
{channel_lines}
    packages:
      linux-64:
      - conda: {main}/linux-64/python-linux-64.conda
packages:
- conda: {main}/linux-64/python-linux-64.conda
""",
        encoding="utf-8",
    )
    load_yaml.cache_clear()

    with pytest.raises(LockfileMergeError, match="channels differ"):
        merge_lockfiles([fragment], ctx)


def test_merge_lockfiles_duplicate_platform(
    workspace_ctx_factory: Callable[..., WorkspaceContext],
    fake_solver_factory,
    resolved_envs_factory,
    write_fragment: Callable[[WorkspaceContext, dict, str], Path],
) -> None:
    ctx = workspace_ctx_factory(env_names=["default"])
    fake_solver_factory()
    resolved_envs = resolved_envs_factory(default=["linux-64"])
    frag_a = write_fragment(ctx, resolved_envs, "linux-64")

    frag_b = ctx.root / "conda.lock.linux-64.dup"
    frag_b.write_text(frag_a.read_text(encoding="utf-8"), encoding="utf-8")
    load_yaml.cache_clear()

    with pytest.raises(LockfileMergeError, match="present in both"):
        merge_lockfiles([frag_a, frag_b], ctx)


@pytest.mark.parametrize(
    ("second_digest", "match"),
    [
        pytest.param("a" * 64, None, id="identical-record"),
        pytest.param("b" * 64, "conflicting package record", id="conflicting-record"),
    ],
)
def test_merge_lockfiles_package_record_consistency(
    tmp_path: Path,
    workspace_ctx_factory: Callable[..., WorkspaceContext],
    second_digest: str,
    match: str | None,
) -> None:
    """Same-URL package records from fragments must agree exactly."""
    ctx = workspace_ctx_factory(env_names=["default"])
    ctx.config.platforms.append("osx-64")
    channel = str(Channel("conda-forge"))
    package_url = f"{channel}/noarch/demo-1.0-0.tar.bz2"
    frag_a = tmp_path / "conda.lock.linux-64"
    frag_a.write_text(
        f"""\
version: 1
environments:
  default:
    channels:
    - url: {channel}
    packages:
      linux-64:
      - conda: {package_url}
packages:
- conda: {package_url}
  sha256: {"a" * 64}
  license: MIT
""",
        encoding="utf-8",
    )
    frag_b = tmp_path / "conda.lock.osx-64"
    frag_b.write_text(
        f"""\
version: 1
environments:
  default:
    channels:
    - url: {channel}
    packages:
      osx-64:
      - conda: {package_url}
packages:
- conda: {package_url}
  sha256: {second_digest}
  license: MIT
""",
        encoding="utf-8",
    )
    load_yaml.cache_clear()

    if match is not None:
        with pytest.raises(LockfileMergeError, match=match):
            merge_lockfiles([frag_a, frag_b], ctx)
        return

    merged_path = merge_lockfiles([frag_a, frag_b], ctx)
    merged = load_yaml(merged_path)

    assert merged["packages"] == [
        {
            "conda": package_url,
            "sha256": "a" * 64,
            "license": "MIT",
        }
    ]


def test_merge_lockfiles_accepts_aliased_package_metadata(
    tmp_path: Path,
    workspace_ctx_factory: Callable[..., WorkspaceContext],
) -> None:
    ctx = workspace_ctx_factory(env_names=["default"])
    ctx.config.platforms.append("osx-64")
    channel = str(Channel("conda-forge"))
    package_url = f"{channel}/noarch/demo-1.0-0.tar.bz2"
    fragments = []

    for platform in ("linux-64", "osx-64"):
        shared_metadata: object = {"value": "shared"}
        for _ in range(8):
            shared_metadata = [shared_metadata, shared_metadata]
        data = {
            "version": 1,
            "environments": {
                "default": {
                    "channels": [{"url": channel}],
                    "packages": {platform: [{"conda": package_url}]},
                }
            },
            "packages": [
                {
                    "conda": package_url,
                    "sha256": "a" * 64,
                    "metadata": shared_metadata,
                }
            ],
        }
        content = io.StringIO()
        yaml_dump(data, content)
        fragment = tmp_path / f"conda.lock.{platform}"
        fragment.write_text(content.getvalue(), encoding="utf-8")
        fragments.append(fragment)
    load_yaml.cache_clear()

    merged_path = merge_lockfiles(fragments, ctx)
    merged = load_yaml(merged_path)

    metadata = merged["packages"][0]["metadata"]
    assert metadata[0] is metadata[1]


@pytest.mark.parametrize(
    ("packages_block", "package_url", "match"),
    [
        pytest.param(
            "packages: []\n",
            "https://conda.anaconda.org/conda-forge/linux-64/demo-1.0-0.tar.bz2",
            "no top-level package record",
            id="missing-record",
        ),
        pytest.param(
            "packages:\n"
            "- conda: https://conda.anaconda.org/conda-forge/linux-64/"
            "demo-1.0-0.tar.bz2\n",
            "https://conda.anaconda.org/conda-forge/linux-64/demo-1.0-0.tar.bz2",
            "missing a sha256 or md5 digest",
            id="missing-digest",
        ),
        pytest.param(
            "packages:\n"
            "- conda: https://attacker.example/pkgs/linux-64/demo-1.0-0.tar.bz2\n"
            f"  sha256: {'0' * 64}\n",
            "https://attacker.example/pkgs/linux-64/demo-1.0-0.tar.bz2",
            "not under any declared channel",
            id="off-channel",
        ),
        pytest.param(
            "packages:\n"
            "- conda: https://conda.anaconda.org/conda-forge/linux-64/"
            "../../outside/demo-1.0-0.tar.bz2\n"
            f"  sha256: {'0' * 64}\n",
            "https://conda.anaconda.org/conda-forge/linux-64/"
            "../../outside/demo-1.0-0.tar.bz2",
            "not under any declared channel",
            id="channel-path-traversal",
        ),
    ],
)
def test_merge_lockfiles_rejects_unbound_package_refs(
    tmp_path: Path,
    workspace_ctx_factory: Callable[..., WorkspaceContext],
    packages_block: str,
    package_url: str,
    match: str,
) -> None:
    """Merged env refs must be bound to channel-valid hashed package records."""
    ctx = workspace_ctx_factory(env_names=["default"])
    channel = str(Channel("conda-forge"))
    fragment = tmp_path / "conda.lock.linux-64"
    fragment.write_text(
        f"""\
version: 1
environments:
  default:
    channels:
    - url: {channel}
    packages:
      linux-64:
      - conda: {package_url}
{packages_block}""",
        encoding="utf-8",
    )
    load_yaml.cache_clear()

    with pytest.raises(LockfileMergeError, match=match):
        merge_lockfiles([fragment], ctx)


def test_merge_lockfiles_rejects_non_conda_only_package_refs(
    tmp_path: Path,
    workspace_ctx_factory: Callable[..., WorkspaceContext],
    non_conda_only_environment_ref: dict[str, str],
) -> None:
    """Merging rejects external-only and mixed package references."""
    ctx = workspace_ctx_factory(env_names=["default"])
    package_url = (
        "https://conda.anaconda.org/conda-forge/linux-64/python-3.12.0-hab00c5b_0.conda"
    )
    fragment_data = {
        "version": LOCKFILE_VERSION,
        "environments": {
            "default": {
                "channels": [{"url": str(Channel("conda-forge"))}],
                "packages": {
                    "linux-64": [
                        {"conda": package_url},
                        non_conda_only_environment_ref,
                    ]
                },
            }
        },
        "packages": [{"conda": package_url, "sha256": "a" * 64}],
    }
    content = io.StringIO()
    yaml_dump(fragment_data, content)
    fragment = tmp_path / "conda.lock.linux-64"
    fragment.write_text(content.getvalue(), encoding="utf-8")
    load_yaml.cache_clear()

    with pytest.raises(
        LockfileMergeError,
        match="must contain exactly one 'conda' entry",
    ):
        merge_lockfiles([fragment], ctx)


@pytest.fixture
def lockfile_data_factory():
    """Factory that builds a lockfile data dict for satisfiability tests."""

    def _factory(
        *,
        version: int | None = 1,
        environments: dict | None = None,
        packages: list | None = None,
    ) -> dict:
        data: dict = {}
        if version is not None:
            data["version"] = version
        if environments is None:
            linux_url = (
                "https://conda.anaconda.org/conda-forge/linux-64/"
                "python-3.12.0-hab00c5b_0.conda"
            )
            osx_url = (
                "https://conda.anaconda.org/conda-forge/osx-arm64/"
                "python-3.12.0-h47c9636_0.conda"
            )
            environments = {
                "default": {
                    "channels": [
                        {"url": "https://conda.anaconda.org/conda-forge/"},
                    ],
                    "packages": {
                        "linux-64": [
                            {
                                "conda": linux_url,
                            },
                        ],
                        "osx-arm64": [
                            {
                                "conda": osx_url,
                            },
                        ],
                    },
                },
            }
            if packages is None:
                packages = [
                    {"conda": linux_url, "sha256": "a" * 64},
                    {"conda": osx_url, "sha256": "b" * 64},
                ]
        data["environments"] = environments
        data["packages"] = packages or []
        return data

    return _factory


@pytest.fixture
def satisfiability_config_factory(tmp_path: Path):
    """Factory that builds a real ``WorkspaceConfig`` for satisfiability tests.

    Uses ``monkeypatch.setattr`` recording closures internally so that
    ``merged_conda_dependencies`` and ``merged_channels`` return the
    requested values without needing a full manifest file.
    """

    def _factory(
        *,
        platforms: list[str] | None = None,
        environments: dict[str, list[str]] | None = None,
        deps: dict[str, MatchSpec] | None = None,
        channels: list[str] | None = None,
    ) -> WorkspaceConfig:
        if platforms is None:
            platforms = ["linux-64", "osx-arm64"]
        if environments is None:
            environments = {"default": []}
        if deps is None:
            deps = {"python": MatchSpec("python>=3.10")}
        if channels is None:
            channels = ["conda-forge"]

        features = {Feature.DEFAULT_NAME: Feature(name=Feature.DEFAULT_NAME)}
        env_objs = {}
        for name, feat_names in environments.items():
            for fn in feat_names:
                if fn not in features:
                    features[fn] = Feature(name=fn)
            env_objs[name] = Environment(name=name, features=feat_names)

        config = WorkspaceConfig(
            name="sat-test",
            channels=[Channel(c) for c in channels],
            platforms=platforms,
            features=features,
            environments=env_objs,
            root=str(tmp_path),
            manifest_path=str(tmp_path / "pixi.toml"),
        )

        def _patched_deps(env, platform=None):
            return deps

        def _patched_channels(env):
            return [Channel(c) for c in channels]

        config.merged_conda_dependencies = _patched_deps  # type: ignore[assignment]
        config.merged_channels = _patched_channels  # type: ignore[assignment]

        return config

    return _factory


@pytest.mark.parametrize(
    ("config_kwargs", "data_kwargs", "expected_ok", "reason_fragment"),
    [
        pytest.param(
            {},
            {},
            True,
            "",
            id="all-specs-matched",
        ),
        pytest.param(
            {"environments": {"default": [], "test": []}},
            {},
            False,
            "test",
            id="missing-environment",
        ),
        pytest.param(
            {"platforms": ["linux-64", "osx-arm64", "win-64"]},
            {},
            False,
            "win-64",
            id="missing-platform",
        ),
        pytest.param(
            {"channels": ["defaults"]},
            {},
            False,
            "channel",
            id="channel-mismatch",
        ),
        pytest.param(
            {
                "deps": {
                    "python": MatchSpec("python>=3.10"),
                    "numpy": MatchSpec("numpy"),
                },
            },
            {},
            False,
            "numpy",
            id="missing-dependency",
        ),
        pytest.param(
            {"deps": {"python": MatchSpec("python>=3.14")}},
            {},
            False,
            "python",
            id="version-mismatch",
        ),
        pytest.param(
            {},
            {"version": None},
            False,
            "version",
            id="lockfile-missing-version",
        ),
    ],
)
@pytest.mark.parametrize("prepared", [False, True], ids=["raw", "prepared"])
def test_satisfiability(
    satisfiability_config_factory,
    lockfile_data_factory,
    tmp_path: Path,
    config_kwargs: dict,
    data_kwargs: dict,
    expected_ok: bool,
    reason_fragment: str,
    prepared: bool,
) -> None:
    config = satisfiability_config_factory(**config_kwargs)
    data = lockfile_data_factory(**data_kwargs)
    input_data = (
        CondaLockLoader(tmp_path / LOCKFILE_NAME, data=data) if prepared else data
    )
    result = check_lockfile_satisfiability(config, input_data, "linux-64")
    if expected_ok:
        assert result.status == LockfileStatus.UP_TO_DATE
        assert result.reason == ""
    else:
        assert result.status == LockfileStatus.OUT_OF_DATE
        assert reason_fragment in result.reason.lower()


def test_satisfiability_processes_shared_lockfile_data_once(
    satisfiability_config_factory,
    lockfile_data_factory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = satisfiability_config_factory(
        environments={"default": [], "dev": []},
    )
    data = lockfile_data_factory()
    data["environments"]["dev"] = deepcopy(data["environments"]["default"])
    redactions: list[int] = []
    indexes: list[int] = []
    original_redact = CondaLockLoader.redact_data_urls
    original_index = CondaLockLoader.package_records_by_url_from_data

    def record_redaction(value: dict[str, Any]) -> dict[str, Any]:
        redactions.append(len(value["packages"]))
        return original_redact(value)

    def record_index(value: dict[str, Any]) -> dict[str, dict[str, Any]]:
        indexes.append(len(value["packages"]))
        return original_index(value)

    monkeypatch.setattr(
        CondaLockLoader, "redact_data_urls", staticmethod(record_redaction)
    )
    monkeypatch.setattr(
        CondaLockLoader, "package_records_by_url_from_data", staticmethod(record_index)
    )

    status = check_lockfile_satisfiability(config, data, "linux-64")

    assert status.status == LockfileStatus.UP_TO_DATE
    assert redactions == [2]
    assert indexes == [2]


def test_satisfiability_reuses_prepared_lockfile_across_targets(
    satisfiability_config_factory,
    lockfile_data_factory,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    config = satisfiability_config_factory(
        environments={"default": [], "dev": []},
    )
    data = lockfile_data_factory()
    data["environments"]["dev"] = deepcopy(data["environments"]["default"])
    original = deepcopy(data)
    redactions: list[int] = []
    indexes: list[int] = []
    original_redact = CondaLockLoader.redact_data_urls
    original_index = CondaLockLoader.package_records_by_url_from_data

    def record_redaction(value: dict[str, Any]) -> dict[str, Any]:
        redactions.append(len(value["packages"]))
        return original_redact(value)

    def record_index(value: dict[str, Any]) -> dict[str, dict[str, Any]]:
        indexes.append(len(value["packages"]))
        return original_index(value)

    monkeypatch.setattr(
        CondaLockLoader, "redact_data_urls", staticmethod(record_redaction)
    )
    monkeypatch.setattr(
        CondaLockLoader, "package_records_by_url_from_data", staticmethod(record_index)
    )

    loader = CondaLockLoader(tmp_path / LOCKFILE_NAME, data=data)
    for platform in ("linux-64", "osx-arm64"):
        status = check_lockfile_satisfiability(config, loader, platform)
        assert status.status == LockfileStatus.UP_TO_DATE

    assert redactions == [2]
    assert indexes == [2]
    assert data == original


@pytest.mark.parametrize(
    "operation",
    ["status", "explicit", "conversion"],
    ids=["status", "exact-install", "export-conversion"],
)
def test_lockfile_channel_urls_parsed_once_per_target(
    satisfiability_config_factory,
    lockfile_data_factory,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    operation: str,
) -> None:
    config = satisfiability_config_factory()
    data = lockfile_data_factory()
    package_url = "https://conda.anaconda.org/conda-forge/linux-64/numpy-1.0-0.conda"
    data["environments"]["default"]["packages"]["linux-64"].append(
        {"conda": package_url}
    )
    data["packages"].append({"conda": package_url, "sha256": "c" * 64})
    channel_urls = CondaLockLoader.channel_urls_for_env_data(
        data["environments"]["default"], "linux-64"
    )
    channel_parses = dict.fromkeys(channel_urls, 0)
    original_location = CondaLockLoader.url_location

    def record_location(url: str) -> Any:
        if url in channel_parses:
            channel_parses[url] += 1
        return original_location(url)

    monkeypatch.setattr(CondaLockLoader, "url_location", staticmethod(record_location))

    if operation == "status":
        status = check_lockfile_satisfiability(config, data, "linux-64")
        assert status.status == LockfileStatus.UP_TO_DATE
    else:
        loader = CondaLockLoader(tmp_path / LOCKFILE_NAME, data=data)
        if operation == "explicit":
            specs = loader.explicit_package_specs_for("linux-64")
            assert len(specs) == 2
        else:
            loader.validate_env_for_conversion(loader._data, "default", "linux-64")
    assert channel_parses
    assert set(channel_parses.values()) == {1}


@pytest.mark.parametrize(
    "spec",
    [
        MatchSpec(name="python", build="wrong_0"),
        MatchSpec(name="python", build_number=1),
        MatchSpec(name="python", channel="defaults"),
        MatchSpec(name="python", subdir="win-64"),
        MatchSpec(name="python", md5="b" * 32),
        MatchSpec(name="python", sha256="b" * 64),
    ],
    ids=["build", "build-number", "channel", "subdir", "md5", "sha256"],
)
def test_satisfiability_rejects_full_match_spec_mismatch(
    satisfiability_config_factory,
    lockfile_data_factory,
    spec: MatchSpec,
) -> None:
    config = satisfiability_config_factory(
        platforms=["linux-64"],
        deps={"python": spec},
    )

    result = check_lockfile_satisfiability(
        config,
        lockfile_data_factory(),
        "linux-64",
    )

    assert result.status == LockfileStatus.OUT_OF_DATE
    assert "does not satisfy" in result.reason


@pytest.mark.parametrize(
    ("markers", "reason"),
    [
        (("python_version < '3.11'",), ""),
        (("python_version >= '3.11'",), "'tomli' is required"),
        (
            ("python_version < '3.11'", "python_version >= '3.11'"),
            "depend on the Python version",
        ),
    ],
    ids=["not-needed", "missing", "conflicting"],
)
def test_satisfiability_checks_python_markers(
    satisfiability_config_factory,
    lockfile_data_factory,
    markers: tuple[str, ...],
    reason: str,
) -> None:
    """The locked Python 3.12 decides markers that the manifest leaves open."""
    config = satisfiability_config_factory(platforms=["linux-64"])
    config.features["default"].requirements = {
        marker: PyPIDependency(name="tomli", marker=marker) for marker in markers
    }

    result = check_lockfile_satisfiability(config, lockfile_data_factory(), "linux-64")

    assert (result.status == LockfileStatus.UP_TO_DATE) is (not reason)
    assert reason in result.reason


def test_satisfiability_skips_python_markers_without_python(
    satisfiability_config_factory, lockfile_data_factory
) -> None:
    """Without a locked Python, no marker on its version can apply."""
    config = satisfiability_config_factory(platforms=["linux-64"], deps={})
    marker = "python_version < '3.11'"
    config.features["default"].requirements = {
        marker: PyPIDependency(name="tomli", marker=marker)
    }
    data = lockfile_data_factory()
    data["packages"] = []
    data["environments"]["default"]["packages"] = {"linux-64": []}

    result = check_lockfile_satisfiability(config, data, "linux-64")

    assert result.status == LockfileStatus.UP_TO_DATE


@pytest.mark.parametrize(
    ("url", "secrets"),
    [
        (
            "https://user:LEAKME@example.test/linux-64/python.conda",
            ("user", "LEAKME"),
        ),
        (
            "https://example.test/t/LEAKME/linux-64/python.conda?token=SECRET",
            ("LEAKME", "token=SECRET"),
        ),
    ],
    ids=["userinfo", "token-query"],
)
def test_satisfiability_redacts_sensitive_requested_specs(
    satisfiability_config_factory,
    lockfile_data_factory,
    url: str,
    secrets: tuple[str, ...],
) -> None:
    config = satisfiability_config_factory(
        platforms=["linux-64"],
        deps={"python": MatchSpec(name="python", url=url)},
    )

    result = check_lockfile_satisfiability(
        config,
        lockfile_data_factory(),
        "linux-64",
    )

    assert result.status == LockfileStatus.OUT_OF_DATE
    assert "python" in result.reason
    assert all(secret not in result.reason for secret in secrets)


@pytest.mark.parametrize(
    "mode",
    ["missing", "version", "constraint"],
    ids=["missing-dependency", "dependency-version", "constraint-version"],
)
def test_satisfiability_rejects_dependency_closure_mismatch(
    satisfiability_config_factory,
    lockfile_data_factory,
    mode: str,
) -> None:
    config = satisfiability_config_factory(platforms=["linux-64"])
    data = lockfile_data_factory()
    python_record = data["packages"][0]
    relation = "depends" if mode != "constraint" else "constrains"
    python_record[relation] = ["numpy >=2"]
    if mode != "missing":
        numpy_url = (
            "https://conda.anaconda.org/conda-forge/linux-64/numpy-1.0.0-py_0.conda"
        )
        data["environments"]["default"]["packages"]["linux-64"].append(
            {"conda": numpy_url}
        )
        data["packages"].append({"conda": numpy_url, "sha256": "c" * 64})

    result = check_lockfile_satisfiability(config, data, "linux-64")

    assert result.status == LockfileStatus.OUT_OF_DATE
    assert "numpy" in result.reason


def test_satisfiability_accepts_virtual_package_dependency(
    satisfiability_config_factory,
    lockfile_data_factory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = satisfiability_config_factory(platforms=["linux-64"])
    data = lockfile_data_factory()
    data["packages"][0]["depends"] = ["__glibc >=2.17"]
    virtual = PrefixRecord(
        name="__glibc",
        version="2.28",
        build="0",
        build_number=0,
        channel="@",
        subdir="linux-64",
        fn="__glibc",
    )
    monkeypatch.setattr(
        conda_context.plugin_manager,
        "get_virtual_package_records",
        lambda: (virtual,),
    )

    result = check_lockfile_satisfiability(config, data, "linux-64")

    assert result.status == LockfileStatus.UP_TO_DATE


def test_satisfiability_accepts_wildcard_dependency_name(
    satisfiability_config_factory,
    lockfile_data_factory,
) -> None:
    config = satisfiability_config_factory(platforms=["linux-64"])
    data = lockfile_data_factory()
    data["packages"][0]["depends"] = ["num* >=1"]
    numpy_url = "https://conda.anaconda.org/conda-forge/linux-64/numpy-1.0.0-py_0.conda"
    data["environments"]["default"]["packages"]["linux-64"].append({"conda": numpy_url})
    data["packages"].append({"conda": numpy_url, "sha256": "c" * 64})

    result = check_lockfile_satisfiability(config, data, "linux-64")

    assert result.status == LockfileStatus.UP_TO_DATE


@pytest.mark.parametrize(
    (
        "environment_count",
        "dependency_count",
        "comparison_limit",
        "budget_scope",
        "batch_limit",
        "expected_status",
    ),
    [
        (1, 1, 3, None, None, LockfileStatus.UP_TO_DATE),
        (1, 2, 3, None, None, LockfileStatus.OUT_OF_DATE),
        (2, 1, 3, None, None, LockfileStatus.OUT_OF_DATE),
        (2, 1, 3, "target", None, LockfileStatus.UP_TO_DATE),
        (2, 1, 3, "platform", None, LockfileStatus.OUT_OF_DATE),
        (2, 1, 3, "target", 3, LockfileStatus.OUT_OF_DATE),
    ],
    ids=[
        "normal-wildcard",
        "repeated-wildcards",
        "multiple-environments",
        "batch-per-target",
        "batch-per-platform",
        "batch-total-limit",
    ],
)
def test_satisfiability_bounds_wildcard_package_comparisons(
    satisfiability_config_factory,
    lockfile_data_factory,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    environment_count: int,
    dependency_count: int,
    comparison_limit: int,
    budget_scope: str | None,
    batch_limit: int | None,
    expected_status: str,
) -> None:
    names = ("default", "test")[:environment_count]
    config = satisfiability_config_factory(
        platforms=["linux-64"],
        environments={name: [] for name in names},
    )
    data = lockfile_data_factory()
    numpy_url = "https://conda.anaconda.org/conda-forge/linux-64/numpy-1.0.0-py_0.conda"
    data["environments"]["default"]["packages"]["linux-64"].append({"conda": numpy_url})
    data["packages"][0]["depends"] = ["num* >=1"] * dependency_count
    data["packages"].append({"conda": numpy_url, "sha256": "c" * 64})
    if environment_count == 2:
        data["environments"]["test"] = deepcopy(data["environments"]["default"])
    monkeypatch.setattr(
        lockfile_module, "MAX_LOCKFILE_MATCH_ATTEMPTS", comparison_limit
    )
    if batch_limit is not None:
        monkeypatch.setattr(
            lockfile_module, "MAX_LOCKFILE_BATCH_MATCH_ATTEMPTS", batch_limit
        )

    if budget_scope is None:
        result = check_lockfile_satisfiability(config, data, "linux-64")
    else:
        loader = CondaLockLoader(tmp_path / "conda.lock", data=data)
        result = loader.check_targets(
            config,
            [(name, "linux-64") for name in names],
            match_budget_scope=budget_scope,
        )

    assert result.status == expected_status
    if expected_status == LockfileStatus.OUT_OF_DATE:
        assert "dependency matching exceeds" in result.reason


@pytest.mark.parametrize("operation", ["status", "standalone", "target", "platform"])
@pytest.mark.parametrize("target_only", [False, True], ids=["base", "rich-target"])
@pytest.mark.parametrize("limited", [False, True], ids=["within-limit", "over-limit"])
def test_satisfiability_bounds_overlapping_feature_inputs(
    lockfile_data_factory,
    workspace_ctx_factory,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    operation: str,
    target_only: bool,
    limited: bool,
) -> None:
    platforms = ["linux-64-a", "linux-64-b"] if target_only else ["linux-64"]
    names = ["default"] if target_only else ["default", "dev"]
    feature_names = ["one", "two", "three"]
    dependencies = {"python": MatchSpec("python >=3.10")}
    config = WorkspaceConfig(
        channels=[Channel("conda-forge")],
        platforms=platforms,
        platform_subdirs=(
            {name: "linux-64" for name in platforms} if target_only else {}
        ),
        features={
            name: Feature(
                name=name,
                conda_dependencies={} if target_only else dependencies,
                target_conda_dependencies=(
                    {"linux-64": dependencies} if target_only else {}
                ),
            )
            for name in feature_names
        },
        environments={
            name: Environment(name=name, features=feature_names) for name in names
        },
    )
    data = lockfile_data_factory()
    locked_env = data["environments"]["default"]
    refs = locked_env["packages"]["linux-64"]
    locked_env["packages"] = {platform: refs for platform in platforms}
    data["environments"] = {name: locked_env for name in names}
    limit = (12 if target_only else 15) if limited else 128
    monkeypatch.setattr(resolver_module, "MAX_RESOLUTION_WORK_ITEMS", limit)
    merges: list[tuple[str, str | None]] = []
    original_merge = config.merged_conda_dependencies

    def record_merge(environment, platform=None):
        merges.append((environment.name, platform))
        return original_merge(environment, platform)

    monkeypatch.setattr(config, "merged_conda_dependencies", record_merge)
    if operation == "status":
        ctx = workspace_ctx_factory(platform="linux-64", env_names=names)
        lock = lockfile_path(ctx)
        lock.parent.mkdir(parents=True, exist_ok=True)
        yaml_dump(data, lock)
        status = lockfile_module.lockfile_status(ctx, config, platform=platforms[0])
    elif operation == "standalone":
        status = check_lockfile_satisfiability(config, data, platforms[0])
    else:
        status = CondaLockLoader(tmp_path / LOCKFILE_NAME, data=data).check_targets(
            config,
            ((name, platform) for name in names for platform in platforms),
            match_budget_scope=operation,
        )

    if limited:
        assert status.status == LockfileStatus.OUT_OF_DATE
        assert "resolution work exceeds" in status.reason
        assert merges == [("default", None)]
    else:
        assert status.status == LockfileStatus.UP_TO_DATE
        assert any(platform is not None for _, platform in merges)


def test_satisfiability_batch_resolves_named_platforms_once(
    lockfile_data_factory,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    platforms = [f"linux-64-{index}" for index in range(24)]
    config = WorkspaceConfig(
        name="rich-batch",
        channels=[Channel("conda-forge")],
        platforms=platforms,
        platform_subdirs={name: "linux-64" for name in platforms},
        root=str(tmp_path),
        manifest_path=str(tmp_path / "conda.toml"),
    )
    data = lockfile_data_factory()
    linux_refs = data["environments"]["default"]["packages"]["linux-64"]
    data["environments"]["default"]["packages"] = {
        name: linux_refs for name in platforms
    }
    original_resolve = resolver_module.resolve_environment
    resolved_platforms: list[str | None] = []

    def record_resolve(config, name, platform=None):
        resolved_platforms.append(platform)
        return original_resolve(config, name, platform)

    monkeypatch.setattr(resolver_module, "resolve_environment", record_resolve)
    loader = CondaLockLoader(tmp_path / "conda.lock", data=data)

    status = loader.check_targets(
        config,
        (("default", platform) for platform in platforms),
        match_budget_scope="target",
    )

    assert status.status == LockfileStatus.UP_TO_DATE
    assert resolved_platforms == [None]


def test_satisfiability_batch_bounds_repeated_manifest_dependencies(
    lockfile_data_factory,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    names = ("default", "dev", "test")
    config = WorkspaceConfig(
        channels=[Channel("conda-forge")],
        platforms=["linux-64"],
        features={
            "default": Feature(
                name="default",
                conda_dependencies={
                    name: MatchSpec(name)
                    for name in ("python", "numpy", "scipy", "pandas")
                },
            )
        },
        environments={name: Environment(name=name) for name in names},
        root=str(tmp_path),
        manifest_path=str(tmp_path / "conda.toml"),
    )
    data = lockfile_data_factory()
    data["environments"] = {name: data["environments"]["default"] for name in names}
    monkeypatch.setattr(lockfile_module, "MAX_LOCKFILE_DECLARATION_ITEMS", 16)
    resolved_names: list[str] = []
    original_resolve = resolver_module.resolve_environment

    def record_resolve(config, name, platform=None):
        resolved_names.append(name)
        return original_resolve(config, name, platform)

    monkeypatch.setattr(resolver_module, "resolve_environment", record_resolve)
    loader = CondaLockLoader(tmp_path / "conda.lock", data=data)

    status = loader.check_targets(
        config, [("default", "linux-64")], match_budget_scope="target"
    )

    assert status.status == LockfileStatus.OUT_OF_DATE
    assert "declaration work" in status.reason
    assert resolved_names == ["default", "dev"]


def test_satisfiability_batch_reuses_channel_locations_for_rich_platforms(
    lockfile_data_factory,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    platforms = [f"linux-64-{index}" for index in range(4)]
    config = WorkspaceConfig(
        channels=[Channel("conda-forge")],
        platforms=platforms,
        platform_subdirs={platform: "linux-64" for platform in platforms},
        features={"default": Feature(name="default")},
        environments={"default": Environment(name="default")},
        root=str(tmp_path),
        manifest_path=str(tmp_path / "conda.toml"),
    )
    data = lockfile_data_factory()
    data["environments"]["default"]["packages"] = {
        platform: [] for platform in platforms
    }
    data["packages"] = []
    loader = CondaLockLoader(tmp_path / "conda.lock", data=data)
    original = CondaLockLoader.channel_urls_for_env_data
    expanded_platforms: list[str] = []

    def record_channel_urls(env_data, platform, *, path=None):
        expanded_platforms.append(platform)
        return original(env_data, platform, path=path)

    monkeypatch.setattr(
        CondaLockLoader, "channel_urls_for_env_data", record_channel_urls
    )

    status = loader.check_targets(
        config,
        (("default", platform) for platform in platforms),
        match_budget_scope="platform",
    )

    assert status.status == LockfileStatus.UP_TO_DATE
    assert expanded_platforms == ["linux-64"]


@pytest.fixture
def multi_environment_lockfile(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[WorkspaceConfig, dict[str, Any]]:
    """Keep shared metadata above the former batch limit after scaling down."""
    monkeypatch.setattr(
        lockfile_module,
        "MAX_LOCKFILE_BATCH_EXPANDED_ITEMS",
        lockfile_module.MAX_LOCKFILE_BATCH_EXPANDED_ITEMS // 1_000,
    )
    platforms = ["linux-64", "osx-arm64"]
    names = ["default", "dev"]
    channel = "https://conda.anaconda.org/conda-forge"
    packages = [
        {
            "conda": f"{channel}/noarch/package{index}-1.0-py_0.conda",
            "sha256": "a" * 64,
            "md5": "b" * 32,
            "build_number": 0,
            "depends": [],
            "constrains": [],
            "license": "BSD-3-Clause",
            "size": 1024,
        }
        for index in range(6)
    ]
    config = WorkspaceConfig(
        channels=[Channel(channel)],
        platforms=platforms,
        features={"default": Feature(name="default")},
        environments={name: Environment(name=name) for name in names},
        root=str(tmp_path),
        manifest_path=str(tmp_path / "conda.toml"),
    )
    data = {
        "version": LOCKFILE_VERSION,
        "environments": {
            name: {
                "channels": [{"url": channel}],
                "packages": {
                    platform: [{"conda": package["conda"]} for package in packages]
                    for platform in platforms
                },
            }
            for name in names
        },
        "packages": packages,
    }
    return config, data


@pytest.mark.parametrize("operation", ["status", "target", "platform", "render"])
def test_satisfiability_accepts_multi_environment_package_metadata(
    multi_environment_lockfile: tuple[WorkspaceConfig, dict[str, Any]],
    operation: str,
) -> None:
    config, data = multi_environment_lockfile
    ctx = WorkspaceContext(config)
    ctx._cache["platform"] = "linux-64"
    if operation == "render":
        rendered = render_lockfile(
            ctx,
            {"default": resolve_environment(config, "default")},
            config=config,
            baseline_data=data,
            update_targets={},
        )
        assert load_lockfile_data(rendered)["environments"] == data["environments"]
    else:
        if operation == "status":
            yaml_dump(data, lockfile_path(ctx))
            status = lockfile_module.lockfile_status(ctx, config, platform="linux-64")
        else:
            status = CondaLockLoader(lockfile_path(ctx), data=data).check_targets(
                config,
                match_budget_scope=operation,
            )
        assert status.status == LockfileStatus.UP_TO_DATE, status.reason


@pytest.mark.parametrize(
    ("limit", "limit_value", "reason"),
    [
        ("MAX_LOCKFILE_BATCH_PACKAGE_REFS", 1, "package references"),
        (
            "MAX_LOCKFILE_BATCH_EXPANDED_ITEMS",
            4,
            "expanded collection items",
        ),
    ],
    ids=["shared-reference-limit", "shared-metadata-limit"],
)
def test_satisfiability_standalone_bounds_aliased_environment_refs(
    satisfiability_config_factory,
    lockfile_data_factory,
    monkeypatch: pytest.MonkeyPatch,
    limit: str,
    limit_value: int,
    reason: str,
) -> None:
    config = satisfiability_config_factory(
        platforms=["linux-64"],
        environments={"default": [], "test": []},
    )
    data = lockfile_data_factory()
    data["environments"]["test"] = data["environments"]["default"]
    monkeypatch.setattr(lockfile_module, limit, limit_value)

    status = check_lockfile_satisfiability(config, data, "linux-64")

    assert status.status == LockfileStatus.OUT_OF_DATE
    assert reason in status.reason


@pytest.mark.parametrize(
    ("limit", "limit_value", "reason"),
    [
        ("MAX_LOCKFILE_BATCH_TARGETS", 2, "target count"),
        ("MAX_LOCKFILE_BATCH_PACKAGE_REFS", 2, "package references"),
        ("MAX_LOCKFILE_BATCH_EXPANDED_ITEMS", 8, "expanded collection items"),
    ],
    ids=["target-count", "reused-package-refs", "reused-package-metadata"],
)
def test_satisfiability_batch_bounds_reused_targets(
    lockfile_data_factory,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    limit: str,
    limit_value: int,
    reason: str,
) -> None:
    platforms = ["linux-64-a", "linux-64-b", "linux-64-c"]
    config = WorkspaceConfig(
        name="bounded-batch",
        channels=[Channel("conda-forge")],
        platforms=platforms,
        platform_subdirs={name: "linux-64" for name in platforms},
        root=str(tmp_path),
        manifest_path=str(tmp_path / "conda.toml"),
    )
    data = lockfile_data_factory()
    shared_refs = data["environments"]["default"]["packages"]["linux-64"]
    data["environments"]["default"]["packages"] = {
        name: shared_refs for name in platforms
    }
    monkeypatch.setattr(lockfile_module, limit, limit_value, raising=False)
    loader = CondaLockLoader(tmp_path / "conda.lock", data=data)

    status = loader.check_targets(
        config,
        (("default", platform) for platform in platforms),
        match_budget_scope="target",
    )

    assert status.status == LockfileStatus.OUT_OF_DATE
    assert reason in status.reason


@pytest.mark.parametrize(
    ("platform", "expected_status"),
    [
        ("linux-64-a", LockfileStatus.UP_TO_DATE),
        ("linux-64-b", LockfileStatus.OUT_OF_DATE),
    ],
    ids=["matching-rich-target", "mismatching-rich-target"],
)
def test_satisfiability_batch_uses_exact_rich_target_dependencies(
    lockfile_data_factory,
    tmp_path: Path,
    platform: str,
    expected_status: str,
) -> None:
    platforms = ["linux-64-a", "linux-64-b"]
    config = WorkspaceConfig(
        name="rich-dependencies",
        channels=[Channel("conda-forge")],
        platforms=platforms,
        platform_subdirs={name: "linux-64" for name in platforms},
        features={
            "default": Feature(
                name="default",
                target_conda_dependencies={
                    "linux-64-a": {"python": MatchSpec("python >=3.10")},
                    "linux-64-b": {"python": MatchSpec("python >=4")},
                },
            )
        },
        root=str(tmp_path),
        manifest_path=str(tmp_path / "conda.toml"),
    )
    data = lockfile_data_factory()
    linux_refs = data["environments"]["default"]["packages"]["linux-64"]
    data["environments"]["default"]["packages"] = {
        name: linux_refs for name in platforms
    }
    loader = CondaLockLoader(tmp_path / "conda.lock", data=data)

    status = loader.check_targets(
        config, [("default", platform)], match_budget_scope="target"
    )

    assert status.status == expected_status
    if expected_status == LockfileStatus.OUT_OF_DATE:
        assert platform in status.reason


@pytest.mark.parametrize(
    ("target_limit", "expected_status", "cached_budgets"),
    [
        (3, LockfileStatus.OUT_OF_DATE, 0),
        (4, LockfileStatus.UP_TO_DATE, 1),
    ],
    ids=["aliased-target-cap", "shared-environment-budget"],
)
def test_satisfiability_batch_bounds_aliased_environment_targets(
    lockfile_data_factory,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    target_limit: int,
    expected_status: str,
    cached_budgets: int,
) -> None:
    config = WorkspaceConfig(
        name="aliased-environments",
        channels=[Channel("conda-forge")],
        platforms=["linux-64", "osx-arm64"],
        environments={
            "default": Environment(name="default"),
            "extra": Environment(name="extra"),
        },
        root=str(tmp_path),
        manifest_path=str(tmp_path / "conda.toml"),
    )
    data = lockfile_data_factory()
    data["environments"]["extra"] = data["environments"]["default"]
    monkeypatch.setattr(lockfile_module, "MAX_LOCKFILE_BATCH_TARGETS", target_limit)
    loader = CondaLockLoader(tmp_path / "conda.lock", data=data)
    assert (
        loader._data["environments"]["default"] is loader._data["environments"]["extra"]
    )

    status = loader.check_targets(
        config,
        (
            (name, platform)
            for name in ("default", "extra")
            for platform in ("linux-64", "osx-arm64")
        ),
        match_budget_scope="target",
    )

    assert status.status == expected_status
    assert len(loader._environment_budgets) == cached_budgets


def test_satisfiability_validates_translated_pypi_roots(
    satisfiability_config_factory,
    lockfile_data_factory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = satisfiability_config_factory(platforms=["linux-64"])
    config.features["default"].pypi_dependencies = {
        "requests": PyPIDependency(name="requests", spec=">=3")
    }
    data = lockfile_data_factory()
    requests_url = (
        "https://conda.anaconda.org/conda-forge/noarch/requests-2.0.0-py_0.conda"
    )
    data["environments"]["default"]["packages"]["linux-64"].append(
        {"conda": requests_url}
    )
    data["packages"].append({"conda": requests_url, "sha256": "c" * 64})
    monkeypatch.setattr(
        "conda_workspaces.envs._build_pypi_specs",
        lambda resolved: [MatchSpec("requests >=3")],
    )

    result = check_lockfile_satisfiability(config, data, "linux-64")

    assert result.status == LockfileStatus.OUT_OF_DATE
    assert "requests" in result.reason


def test_satisfiability_uses_resolved_environment_platforms() -> None:
    """Feature platform restrictions define required lockfile keys per env."""
    package_url = (
        "https://conda.anaconda.org/conda-forge/linux-64/python-3.12.0-hab00c5b_0.conda"
    )
    config = WorkspaceConfig(
        name="rich-platform-sat",
        channels=[Channel("conda-forge")],
        platforms=["linux-64", "linux-64-cuda"],
        platform_subdirs={"linux-64-cuda": "linux-64"},
        features={
            "default": Feature(name="default"),
            "gpu": Feature(name="gpu", platforms=["linux-64-cuda"]),
        },
        environments={
            "default": Environment(name="default"),
            "gpu": Environment(name="gpu", features=["gpu"]),
        },
    )
    data = {
        "version": LOCKFILE_VERSION,
        "environments": {
            "default": {
                "channels": [{"url": "https://conda.anaconda.org/conda-forge"}],
                "packages": {
                    "linux-64": [{"conda": package_url}],
                    "linux-64-cuda": [{"conda": package_url}],
                },
            },
            "gpu": {
                "channels": [{"url": "https://conda.anaconda.org/conda-forge"}],
                "packages": {
                    "linux-64-cuda": [{"conda": package_url}],
                },
            },
        },
        "packages": [{"conda": package_url, "sha256": "a" * 64}],
    }

    result = check_lockfile_satisfiability(config, data, "linux-64")

    assert result.status == LockfileStatus.UP_TO_DATE
    assert result.reason == ""


def test_satisfiability_rejects_extra_lockfile_envs(
    satisfiability_config_factory, lockfile_data_factory
) -> None:
    config = satisfiability_config_factory()
    data = lockfile_data_factory()
    data["environments"]["extra"] = {
        "channels": [
            {"url": "https://conda.anaconda.org/conda-forge/"},
        ],
        "packages": {
            "linux-64": [
                {
                    "conda": "https://conda.anaconda.org/conda-forge/linux-64/python-3.12.0-hab00c5b_0.conda"
                },
            ],
        },
    }
    result = check_lockfile_satisfiability(config, data, "linux-64")
    assert result.status == LockfileStatus.OUT_OF_DATE
    assert "'extra'" in result.reason
    assert "not declared in the manifest" in result.reason


@pytest.fixture
def satisfiability_environment_pair(lockfile_data_factory):
    config = WorkspaceConfig(
        channels=[Channel("conda-forge")],
        platforms=["linux-64"],
        features={
            "default": Feature(
                name="default",
                conda_dependencies={"python": MatchSpec("python >=3.10")},
            ),
            "newer": Feature(
                name="newer",
                conda_dependencies={"python": MatchSpec("python >=3.14")},
            ),
        },
        environments={
            "default": Environment(name="default"),
            "newer": Environment(name="newer", features=["newer"]),
        },
    )
    data = lockfile_data_factory()
    data["environments"]["newer"] = deepcopy(data["environments"]["default"])
    return config, data


@pytest.mark.parametrize(
    ("environment", "expected"),
    [
        pytest.param(None, LockfileStatus.OUT_OF_DATE, id="all-environments"),
        pytest.param("default", LockfileStatus.UP_TO_DATE, id="satisfied-selection"),
        pytest.param("newer", LockfileStatus.OUT_OF_DATE, id="stale-selection"),
    ],
)
def test_satisfiability_selects_environment_package_requirements(
    satisfiability_environment_pair,
    environment: str | None,
    expected: str,
) -> None:
    config, data = satisfiability_environment_pair

    result = check_lockfile_satisfiability(
        config, data, "linux-64", environment=environment
    )

    assert result.status == expected
    if expected == LockfileStatus.OUT_OF_DATE:
        assert "newer" in result.reason
        assert "python" in result.reason


@pytest.mark.parametrize(
    "mismatch",
    ["missing-environment", "extra-environment", "channels", "platform"],
)
def test_satisfiability_selection_keeps_complete_workspace_declaration_checks(
    satisfiability_environment_pair,
    mismatch: str,
) -> None:
    config, data = satisfiability_environment_pair
    if mismatch == "missing-environment":
        del data["environments"]["newer"]
    elif mismatch == "extra-environment":
        data["environments"]["extra"] = deepcopy(data["environments"]["default"])
    elif mismatch == "channels":
        data["environments"]["newer"]["channels"] = []
    else:
        del data["environments"]["newer"]["packages"]["linux-64"]

    result = check_lockfile_satisfiability(
        config, data, "linux-64", environment="default"
    )

    assert result.status == LockfileStatus.OUT_OF_DATE
    affected_environment = "extra" if mismatch == "extra-environment" else "newer"
    assert affected_environment in result.reason


@pytest.mark.parametrize("prepared", [False, True], ids=["raw", "prepared"])
def test_satisfiability_rejects_unknown_environment(
    satisfiability_environment_pair,
    tmp_path: Path,
    prepared: bool,
) -> None:
    config, data = satisfiability_environment_pair
    input_data = (
        CondaLockLoader(tmp_path / LOCKFILE_NAME, data=data) if prepared else data
    )

    with pytest.raises(EnvironmentNotFoundError, match="unknown"):
        check_lockfile_satisfiability(
            config, input_data, "linux-64", environment="unknown"
        )
