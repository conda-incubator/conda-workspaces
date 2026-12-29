"""Tests for ``ManifestParser.export`` — the manifest-format exporter plugins.

Covers :meth:`ManifestParser.export` (the default
``conda.toml`` / ``pixi.toml`` writer) and
:meth:`PyprojectTomlParser.export` (the ``[tool.conda]``-nested
override).  Verifies structural invariants (single-platform
top-level-only, multi-platform top-level intersection plus
``[target.<platform>.*]`` deltas, pypi dependencies, pyproject
nesting) and that the output round-trips through the same
parser's :meth:`parse` back to the declared specs and channels.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
import tomlkit
from conda.models.environment import Environment
from conda.models.environment import EnvironmentConfig as CondaEnvConfig
from conda.models.match_spec import MatchSpec
from conda.models.records import PackageRecord

from conda_workspaces.manifests.base import ManifestParser
from conda_workspaces.manifests.pixi_toml import PixiTomlParser
from conda_workspaces.manifests.pyproject_toml import PyprojectTomlParser
from conda_workspaces.manifests.toml import CondaTomlParser
from conda_workspaces.resolver import resolve_environment

if TYPE_CHECKING:
    from pathlib import Path


def make_env(
    platform: str,
    *,
    name: str = "default",
    conda_specs: tuple[str, ...] = ("python=3.12",),
    pypi_specs: tuple[str, ...] = (),
    channels: tuple[str, ...] = ("conda-forge",),
) -> Environment:
    """Build a minimal ``Environment`` for export-side tests.

    The three manifest exporters only look at ``requested_packages``,
    ``external_packages["pip"]``, ``config.channels``, ``name``, and
    ``platform`` — ``explicit_packages`` is intentionally left empty
    so each test exercises the declared-specs round-trip, not a
    resolver's output.
    """
    external = {"pip": list(pypi_specs)} if pypi_specs else {}
    return Environment(
        name=name,
        platform=platform,
        config=CondaEnvConfig(channels=channels),
        requested_packages=[MatchSpec(s) for s in conda_specs],
        external_packages=external,
    )


def write_and_parse(parser: ManifestParser, content: str, tmp_path: Path):
    """Write *content* to the parser's canonical filename and parse it back."""
    path = tmp_path / parser.manifest_filename
    path.write_text(content, encoding="utf-8")
    return path, parser.parse(path)


@pytest.fixture
def parsers() -> dict[str, ManifestParser]:
    return {
        "conda-toml": CondaTomlParser(),
        "pixi-toml": PixiTomlParser(),
        "pyproject-toml": PyprojectTomlParser(),
    }


@pytest.mark.parametrize(
    "format_name",
    ["conda-toml", "pixi-toml", "pyproject-toml"],
)
def test_export_single_platform_round_trips(
    format_name: str,
    parsers: dict[str, ManifestParser],
    tmp_path: Path,
) -> None:
    """Every format round-trips declared conda + pypi specs for one platform."""
    parser = parsers[format_name]
    env = make_env(
        "linux-64",
        conda_specs=("python=3.12", "numpy >=1.20"),
        pypi_specs=("requests==2.31", "pandas"),
    )

    output = parser.export([env])
    _, config = write_and_parse(parser, output, tmp_path)

    assert config.platforms == ["linux-64"]
    assert [c.canonical_name for c in config.channels] == ["conda-forge"]

    resolved = resolve_environment(config, "default", "linux-64")
    assert set(resolved.conda_dependencies) == {"python", "numpy"}
    assert resolved.conda_dependencies["python"] == MatchSpec("python=3.12")
    assert resolved.conda_dependencies["numpy"] == MatchSpec("numpy >=1.20")
    assert set(resolved.pypi_dependencies) == {"requests", "pandas"}


@pytest.mark.parametrize(
    "format_name",
    ["conda-toml", "pixi-toml", "pyproject-toml"],
)
def test_export_redacts_channel_credentials(
    format_name: str,
    parsers: dict[str, ManifestParser],
) -> None:
    env = make_env(
        "linux-64",
        channels=(
            "HTTPS://user:password@packages.test/t/secret/private?token=secret#metadata",
            "t/relative-secret/private",
        ),
    )

    output = parsers[format_name].export([env])

    assert "user" not in output
    assert "password" not in output
    assert "secret" not in output
    assert "HTTPS://packages.test/private" in output
    assert "https://conda.anaconda.org/private" in output


@pytest.mark.parametrize(
    "format_name",
    ["conda-toml", "pixi-toml", "pyproject-toml"],
)
def test_export_makes_scheme_relative_channel_identity_explicit(
    format_name: str,
    parsers: dict[str, ManifestParser],
    tmp_path: Path,
) -> None:
    parser = parsers[format_name]
    output = parser.export(
        [
            make_env(
                "linux-64",
                channels=("//packages.example.test/team/channel",),
            )
        ]
    )

    assert "https://packages.example.test/team/channel" in output
    assert '"//packages.example.test/team/channel"' not in output

    _, config = write_and_parse(parser, output, tmp_path)

    assert [channel.canonical_name for channel in config.channels] == [
        "https://packages.example.test/team/channel"
    ]


@pytest.mark.parametrize(
    "format_name",
    ["conda-toml", "pixi-toml", "pyproject-toml"],
)
def test_export_preserves_conda_source_identity(
    format_name: str,
    parsers: dict[str, ManifestParser],
    tmp_path: Path,
) -> None:
    url = "https://repo.example.test/linux-64/pkg-1.0-py312_0.conda"
    digest = "a" * 64
    direct = MatchSpec(MatchSpec(url), sha256=digest)
    env = make_env(
        "linux-64",
        conda_specs=("conda-forge::python=3.12",),
    )
    env.requested_packages.append(direct)

    output = parsers[format_name].export([env])
    _, config = write_and_parse(parsers[format_name], output, tmp_path)
    resolved = resolve_environment(config, "default", "linux-64")

    python = resolved.conda_dependencies["python"]
    package = resolved.conda_dependencies["pkg"]
    assert str(python.get_raw_value("channel")) == (
        "https://conda.anaconda.org/conda-forge"
    )
    assert package.get_raw_value("url") == url
    assert package.get_raw_value("sha256") == digest
    assert package.get_raw_value("subdir") == "linux-64"
    assert str(package.version) == "1.0"
    assert str(package.get_raw_value("build")) == "py312_0"


@pytest.mark.parametrize(
    "format_name",
    ["conda-toml", "pixi-toml", "pyproject-toml"],
)
def test_export_keeps_platform_specific_conda_sources_separate(
    format_name: str,
    parsers: dict[str, ManifestParser],
    tmp_path: Path,
) -> None:
    urls = {
        "linux-64": "https://linux.example.test/linux-64/pkg-1.0-py_0.conda",
        "osx-arm64": "https://mac.example.test/osx-arm64/pkg-1.0-py_0.conda",
    }
    envs = [make_env(platform, conda_specs=(url,)) for platform, url in urls.items()]

    output = parsers[format_name].export(envs)
    _, config = write_and_parse(parsers[format_name], output, tmp_path)

    for platform, url in urls.items():
        resolved = resolve_environment(config, "default", platform)
        assert resolved.conda_dependencies["pkg"].get_raw_value("url") == url


@pytest.mark.parametrize(
    "format_name",
    ["conda-toml", "pixi-toml", "pyproject-toml"],
)
def test_export_preserves_named_pypi_direct_urls_and_extras(
    format_name: str,
    parsers: dict[str, ManifestParser],
    tmp_path: Path,
) -> None:
    url = "https://files.example.test/foo-1.0-py3-none-any.whl"
    env = make_env(
        "linux-64",
        pypi_specs=(f"foo[extra] @ {url}",),
    )

    output = parsers[format_name].export([env])
    _, config = write_and_parse(parsers[format_name], output, tmp_path)
    dependency = resolve_environment(
        config,
        "default",
        "linux-64",
    ).pypi_dependencies["foo"]

    assert dependency.url == url
    assert dependency.extras == ("extra",)


@pytest.mark.parametrize(
    ("raw", "message"),
    [
        ("foo>=1; python_version < '3.13'", "environment marker"),
        ("https://files.example.test/foo.whl", "invalid PyPI dependency"),
        ("-e ./foo", "invalid PyPI dependency"),
    ],
    ids=["marker", "bare-url", "editable"],
)
def test_export_rejects_unrepresentable_pypi_dependencies(
    raw: str,
    message: str,
    parsers: dict[str, ManifestParser],
) -> None:
    env = make_env("linux-64", pypi_specs=(raw,))

    with pytest.raises(ValueError, match=message):
        parsers["conda-toml"].export([env])


def test_export_rejects_pypi_credentials_without_echoing_them(
    parsers: dict[str, ManifestParser],
) -> None:
    env = make_env(
        "linux-64",
        pypi_specs=("foo @ https://user:SENSITIVE@files.example.test/foo.whl",),
    )

    with pytest.raises(ValueError) as caught:
        parsers["conda-toml"].export([env])

    assert "SENSITIVE" not in str(caught.value)


@pytest.mark.parametrize(
    "format_name",
    ["conda-toml", "pixi-toml", "pyproject-toml"],
)
def test_export_uses_exact_explicit_package_when_roots_are_absent(
    format_name: str,
    parsers: dict[str, ManifestParser],
    tmp_path: Path,
) -> None:
    url = "https://repo.example.test/linux-64/pkg-1.0-py312_0.conda"
    digest = "b" * 64
    env = Environment(
        name="default",
        platform="linux-64",
        config=CondaEnvConfig(channels=("conda-forge",)),
        explicit_packages=[
            PackageRecord(
                name="pkg",
                version="1.0",
                build="py312_0",
                build_number=0,
                channel="https://repo.example.test",
                subdir="linux-64",
                fn="pkg-1.0-py312_0.conda",
                url=url,
                sha256=digest,
            )
        ],
    )

    output = parsers[format_name].export([env])
    _, config = write_and_parse(parsers[format_name], output, tmp_path)
    package = resolve_environment(
        config,
        "default",
        "linux-64",
    ).conda_dependencies["pkg"]

    assert package.get_raw_value("url") == url
    assert package.get_raw_value("sha256") == digest


@pytest.mark.parametrize(
    "format_name",
    ["conda-toml", "pixi-toml", "pyproject-toml"],
)
def test_export_multi_platform_emits_target_deltas(
    format_name: str,
    parsers: dict[str, ManifestParser],
    tmp_path: Path,
) -> None:
    """Shared specs at the top level; divergent specs under ``[target.*]``."""
    parser = parsers[format_name]
    envs = [
        make_env(
            "linux-64",
            conda_specs=("python=3.12", "numpy >=1.20"),
            pypi_specs=("requests==2.31",),
        ),
        make_env(
            "osx-arm64",
            conda_specs=("python=3.12", "numpy >=1.20", "appnope"),
            pypi_specs=("requests==2.31",),
        ),
    ]

    output = parser.export(envs)
    path, config = write_and_parse(parser, output, tmp_path)

    assert config.platforms == ["linux-64", "osx-arm64"]

    linux = resolve_environment(config, "default", "linux-64")
    osx = resolve_environment(config, "default", "osx-arm64")
    assert set(linux.conda_dependencies) == {"python", "numpy"}
    assert set(osx.conda_dependencies) == {"python", "numpy", "appnope"}
    # Shared specs are written once at the top level — the resolver
    # returns the same object identity-checkable spec on both
    # platforms.  Target-override sections only appear for deltas.
    assert set(linux.pypi_dependencies) == {"requests"}
    assert set(osx.pypi_dependencies) == {"requests"}


def test_export_pyproject_nests_under_tool_conda(
    parsers: dict[str, ManifestParser],
) -> None:
    """PyprojectTomlParser wraps every table under ``[tool.conda]``."""
    parser = parsers["pyproject-toml"]
    env = make_env("linux-64", conda_specs=("python=3.12",))

    output = parser.export([env])
    data = tomlkit.loads(output).unwrap()

    assert set(data) == {"tool"}
    assert set(data["tool"]) == {"conda"}
    conda = data["tool"]["conda"]
    assert conda["workspace"]["platforms"] == ["linux-64"]
    assert conda["dependencies"] == {"python": "3.12.*"}


@pytest.mark.parametrize(
    "format_name",
    ["conda-toml", "pixi-toml"],
)
def test_export_conda_and_pixi_write_top_level_tables(
    format_name: str,
    parsers: dict[str, ManifestParser],
) -> None:
    """conda.toml / pixi.toml keep ``[workspace]`` + ``[dependencies]`` at root."""
    parser = parsers[format_name]
    env = make_env("linux-64", conda_specs=("python=3.12",))

    data = tomlkit.loads(parser.export([env])).unwrap()

    assert data["workspace"]["platforms"] == ["linux-64"]
    assert data["dependencies"] == {"python": "3.12.*"}
    assert "tool" not in data


def test_export_omits_empty_pypi_and_target_tables(
    parsers: dict[str, ManifestParser],
) -> None:
    """No pypi deps + single-platform → no ``[pypi-dependencies]`` / ``[target]``."""
    parser = parsers["conda-toml"]
    env = make_env("linux-64", conda_specs=("python=3.12",))

    data = tomlkit.loads(parser.export([env])).unwrap()

    assert "pypi-dependencies" not in data
    assert "target" not in data


def test_export_empty_envs_raises(parsers: dict[str, ManifestParser]) -> None:
    """``manifest_data([])`` is nonsensical — fail fast."""
    with pytest.raises(ValueError, match="At least one Environment"):
        parsers["conda-toml"].export([])


@pytest.mark.parametrize(
    ("parser_cls", "filename", "exporter_format"),
    [
        (CondaTomlParser, "conda.toml", "conda-toml"),
        (PixiTomlParser, "pixi.toml", "pixi-toml"),
        (PyprojectTomlParser, "pyproject.toml", "pyproject-toml"),
    ],
)
def test_parser_exporter_class_attrs(
    parser_cls: type[ManifestParser],
    filename: str,
    exporter_format: str,
) -> None:
    """Each parser advertises its exporter plugin identity + filename."""
    assert parser_cls.exporter_format == exporter_format
    assert parser_cls.filenames[0] == filename


def test_merge_export_default_overwrites(
    parsers: dict[str, ManifestParser],
    tmp_path: Path,
) -> None:
    """``conda.toml`` / ``pixi.toml`` regeneration is a full replacement."""
    parser = parsers["conda-toml"]
    existing = tmp_path / "conda.toml"
    existing.write_text("[workspace]\nname = 'stale'\n", encoding="utf-8")

    fresh = "[workspace]\nname = 'fresh'\n"
    assert parser.merge_export(existing, fresh) == fresh


_PYPROJECT_WITH_PEERS = """\
[build-system]
requires = ["hatchling"]
build-backend = "hatchling.build"

[project]
name = "pkg"
version = "0.1.0"

[tool.ruff]
line-length = 100

[tool.conda]
workspace = {name = "stale", channels = [], platforms = []}
"""

_PYPROJECT_WITH_TOOL_PIXI = """\
[tool.pixi]
version = "0.42"
"""


@pytest.mark.parametrize(
    ("existing", "expected_preserved"),
    [
        pytest.param(
            _PYPROJECT_WITH_PEERS,
            {
                ("build-system", "build-backend"): "hatchling.build",
                ("project", "name"): "pkg",
                ("project", "version"): "0.1.0",
                ("tool", "ruff", "line-length"): 100,
            },
            id="peer-tables",
        ),
        pytest.param(
            _PYPROJECT_WITH_TOOL_PIXI,
            {("tool", "pixi", "version"): "0.42"},
            id="tool-pixi",
        ),
    ],
)
def test_pyproject_merge_export_preserves_existing_tables(
    parsers: dict[str, ManifestParser],
    tmp_path: Path,
    existing: str,
    expected_preserved: dict[tuple[str, ...], object],
) -> None:
    """Non-``[tool.conda]`` tables survive; stale ``[tool.conda]`` is replaced."""
    parser = parsers["pyproject-toml"]
    path = tmp_path / "pyproject.toml"
    path.write_text(existing, encoding="utf-8")

    env = make_env("linux-64", conda_specs=("python=3.12",))
    merged = parser.merge_export(path, parser.export([env]))
    data = tomlkit.loads(merged).unwrap()

    for keys, value in expected_preserved.items():
        cursor: object = data
        for key in keys:
            cursor = cursor[key]  # type: ignore[index]
        assert cursor == value
    assert data["tool"]["conda"]["workspace"]["name"] == "default"
    assert data["tool"]["conda"]["workspace"]["platforms"] == ["linux-64"]


def test_pyproject_merge_export_omits_project_dependency_duplicates(
    parsers: dict[str, ManifestParser],
    tmp_path: Path,
) -> None:
    existing = """\
[project]
name = "pkg"
dependencies = ["requests>=2", "numpy>=1"]

[tool.conda]
workspace = {name = "stale", channels = ["conda-forge"], platforms = ["linux-64"]}
"""
    parser = parsers["pyproject-toml"]
    path = tmp_path / "pyproject.toml"
    path.write_text(existing, encoding="utf-8")
    env = make_env(
        "linux-64",
        pypi_specs=("requests>=2", "numpy>=2", "httpx>=0.27"),
    )

    merged = parser.merge_export(path, parser.export([env]))
    data = tomlkit.loads(merged).unwrap()

    assert data["project"]["dependencies"] == ["requests>=2", "numpy>=1"]
    assert data["tool"]["conda"]["pypi-dependencies"] == {
        "numpy": {"version": ">=2"},
        "httpx": {"version": ">=0.27"},
    }


def test_pyproject_merge_export_dedups_project_dependency_equivalents(
    parsers: dict[str, ManifestParser],
) -> None:
    existing = """\
[project]
name = "pkg"
dependencies = [
    "pkg[a,b]>=2,<3",
    "extra-only[foo]",
    "local[qux] @ ./local",
]

[tool.conda]
workspace = {name = "pkg", channels = ["conda-forge"], platforms = ["linux-64"]}
"""
    exported = """\
[tool.conda]
workspace = {name = "default", channels = ["conda-forge"], platforms = ["linux-64"]}

[tool.conda.pypi-dependencies]
pkg = {version = ">=2,<3", extras = ["b", "a"]}
extra-only = {extras = ["foo"]}
local = {path = "./local", extras = ["qux"]}
"""
    parser = parsers["pyproject-toml"]

    merged = parser.merge_export_text(existing, exported)
    data = tomlkit.loads(merged).unwrap()

    assert "pypi-dependencies" not in data["tool"]["conda"]


def test_pyproject_merge_export_returns_exported_without_tool_conda(
    parsers: dict[str, ManifestParser],
) -> None:
    parser = parsers["pyproject-toml"]
    existing = '[project]\nname = "pkg"\n'
    exported = "[tool.ruff]\nline-length = 100\n"

    assert parser.merge_export_text(existing, exported) == exported


@pytest.mark.parametrize(
    ("existing", "expected_pypi"),
    [
        pytest.param(
            'project = "bad"\n',
            {"requests": ">=2", "httpx": ">=0.27"},
            id="non-table-project",
        ),
        pytest.param(
            """\
[project]
name = "pkg"
dependencies = [1, "pytest >>> 8", "requests>=2"]
""",
            {"httpx": ">=0.27"},
            id="skips-non-string-and-invalid-project-dependencies",
        ),
        pytest.param(
            """\
[project]
name = "pkg"
dependencies = ["requests>=2; python_version >= '3.11'"]
""",
            {"requests": ">=2", "httpx": ">=0.27"},
            id="marker-must-match",
        ),
    ],
)
def test_pyproject_merge_export_filters_project_dependencies(
    parsers: dict[str, ManifestParser],
    existing: str,
    expected_pypi: dict[str, str],
) -> None:
    parser = parsers["pyproject-toml"]
    exported = """\
[tool.conda.pypi-dependencies]
requests = ">=2"
httpx = ">=0.27"
"""

    merged = parser.merge_export_text(existing, exported)
    data = tomlkit.loads(merged).unwrap()

    assert data["tool"]["conda"]["pypi-dependencies"] == expected_pypi


def test_pyproject_merge_export_cleans_up_empty_target_tables(
    parsers: dict[str, ManifestParser],
) -> None:
    existing = """\
[project]
name = "pkg"
dependencies = ["requests>=2", "numpy>=1"]
"""
    exported = """\
[tool.conda]
workspace = {name = "default", channels = ["conda-forge"], platforms = ["linux-64"]}

[tool.conda.target.linux-64.pypi-dependencies]
requests = ">=2"

[tool.conda.target.osx-64.pypi-dependencies]
numpy = ">=1"
"""
    parser = parsers["pyproject-toml"]

    merged = parser.merge_export_text(existing, exported)
    data = tomlkit.loads(merged).unwrap()

    assert "target" not in data["tool"]["conda"]
    assert "pypi-dependencies" not in data["tool"]["conda"]


def test_pyproject_merge_export_keeps_non_table_target_entries(
    parsers: dict[str, ManifestParser],
) -> None:
    existing = """\
[project]
name = "pkg"
dependencies = ["requests>=2"]
"""
    exported = """\
[tool.conda]
workspace = {name = "default", channels = ["conda-forge"], platforms = ["linux-64"]}

[tool.conda.target]
bad = "value"

[tool.conda.target.linux-64]
pypi-dependencies = "not-a-table"

[tool.conda.target.osx-64.pypi-dependencies]

[tool.conda.target.win-64.pypi-dependencies]
requests = ">=2"
"""
    parser = parsers["pyproject-toml"]

    merged = parser.merge_export_text(existing, exported)
    data = tomlkit.loads(merged).unwrap()

    target = data["tool"]["conda"]["target"]
    assert target["bad"] == "value"
    assert target["linux-64"]["pypi-dependencies"] == "not-a-table"
    assert "osx-64" not in target
    assert "win-64" not in target


@pytest.mark.parametrize("scheme", ["relative", "file", "remote"])
def test_pyproject_merge_export_dedups_url_dependency_forms(
    parsers: dict[str, ManifestParser],
    tmp_path: Path,
    scheme: str,
) -> None:
    if scheme == "relative":
        requirement = "local @ ./local"
        exported_url = "./local"
    elif scheme == "file":
        local_uri = tmp_path / "local"
        requirement = f"local @ {local_uri.as_uri()}"
        exported_url = local_uri.as_uri()
    else:
        requirement = "local @ https://example.com/pkg.whl"
        exported_url = "https://example.com/pkg.whl"
    existing = f'[project]\nname = "pkg"\ndependencies = ["{requirement}"]\n'
    exported = f"""\
[tool.conda]
workspace = {{name = "default", channels = ["conda-forge"], platforms = ["linux-64"]}}

[tool.conda.pypi-dependencies]
local = {{ url = "{exported_url}" }}
"""
    parser = parsers["pyproject-toml"]

    merged = parser.merge_export_text(existing, exported)
    data = tomlkit.loads(merged).unwrap()

    assert "pypi-dependencies" not in data["tool"]["conda"]


def test_pyproject_merge_export_handles_invalid_exported_specifier(
    parsers: dict[str, ManifestParser],
) -> None:
    existing = """\
[project]
name = "pkg"
dependencies = ["requests>=2"]
"""
    exported = """\
[tool.conda.pypi-dependencies]
requests = "6.*"
"""
    parser = parsers["pyproject-toml"]

    merged = parser.merge_export_text(existing, exported)
    data = tomlkit.loads(merged).unwrap()

    assert data["tool"]["conda"]["pypi-dependencies"] == {"requests": "6.*"}


def test_export_handles_wildcard_pypi_spec(
    parsers: dict[str, ManifestParser],
) -> None:
    """Wildcard PyPI specs (``name = "*"``) round-trip through invalid PEP 508.

    :meth:`~conda_workspaces.models.PyPIDependency.__str__` returns
    ``"requests*"`` for ``requests = "*"``, which is not a valid PEP
    508 requirement and makes
    :class:`packaging.requirements.Requirement` raise.  The exporter
    falls back to splitting name from tail so the output matches
    ``environment-yaml``'s resilience (emit ``requests*`` /
    ``requests = "*"`` rather than crashing).
    """
    parser = parsers["conda-toml"]
    env = Environment(
        name="default",
        platform="linux-64",
        config=CondaEnvConfig(channels=("conda-forge",)),
        requested_packages=[MatchSpec("python=3.12")],
        external_packages={"pip": ["requests*"]},
    )

    data = tomlkit.loads(parser.export([env])).unwrap()
    assert data["pypi-dependencies"] == {"requests": "*"}


def test_intersect_rows_filters_mismatches() -> None:
    """Rows only survive the intersection when every platform has the same value."""
    per_platform = {
        "linux-64": {"a": "1", "b": "1", "c": "1"},
        "osx-arm64": {"a": "1", "b": "2"},
    }
    common = ManifestParser._intersect_rows(per_platform)
    assert common == {"a": "1"}
