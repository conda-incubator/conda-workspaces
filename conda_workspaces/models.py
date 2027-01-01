"""Data models for workspace configuration.

These dataclasses represent the parsed workspace manifest in a
format-agnostic way.  Parsers convert from pixi.toml / pyproject.toml /
conda.toml into these models; downstream code only works with
these types.

Conda dependencies use :class:`~conda.models.match_spec.MatchSpec`
directly, and channels use :class:`~conda.models.channel.Channel`,
so the workspace layer benefits from conda's own validation, URL
resolution, and spec parsing.
"""

from __future__ import annotations

import re
from collections.abc import Collection, Mapping
from dataclasses import dataclass, field, fields, replace
from fnmatch import fnmatchcase
from functools import lru_cache
from pathlib import PurePosixPath
from typing import TYPE_CHECKING, ClassVar
from urllib.parse import unquote_to_bytes, urlsplit

from packaging.markers import Marker
from packaging.utils import canonicalize_name

if TYPE_CHECKING:
    from collections.abc import Container, Iterable, Iterator

    from packaging.requirements import Requirement

from conda.base.constants import KNOWN_SUBDIRS
from conda.base.context import context as conda_context
from conda.common.path import url_to_path
from conda.models.channel import Channel
from conda.models.match_spec import MatchSpec
from conda.models.version import VersionSpec

from .exceptions import (
    CondaWorkspacesError,
    EnvironmentNameInvalidError,
    EnvironmentNotFoundError,
    FeatureNotFoundError,
    PlatformError,
)
from .paths import is_path_segment, portable_path_key

_URL_CANDIDATE_TERMINATORS = frozenset("'\"<>")

TARGET_FAMILIES = {
    "unix": ("linux", "osx", "freebsd", "emscripten"),
    "linux": ("linux",),
    "osx": ("osx",),
    "macos": ("osx",),
    "win": ("win",),
}


def matching_targets(targets: Iterable[str], platform: str, subdir: str) -> list[str]:
    """Return the *targets* that apply to *platform*, in their given order.

    As in pixi, a target is a platform name, a subdir, a family such as
    ``unix``, or a pattern for platform names such as ``linux-*``, and the
    last match wins. Dependencies and tasks share this rule, so it is not a
    method of either model.
    """
    system = subdir.partition("-")[0]
    return [
        target
        for target in targets
        if target in (platform, subdir)
        or system in TARGET_FAMILIES.get(target, ())
        or ("*" in target and fnmatchcase(platform, target))
    ]


def _url_candidate_spans(value: str) -> Iterator[tuple[int, int]]:
    """Yield URL-like spans without backtracking over unrelated text."""
    cursor = 0
    while (slashes := value.find("//", cursor)) >= 0:
        start = slashes
        scheme_end = slashes - 1
        if scheme_end > 0 and value[scheme_end] == ":":
            scheme_start = scheme_end
            while scheme_start > 0:
                character = value[scheme_start - 1]
                if not character.isascii() or not (
                    character.isalnum() or character in "+.-"
                ):
                    break
                scheme_start -= 1
            while scheme_start < scheme_end and not value[scheme_start].isalpha():
                scheme_start += 1
            if scheme_start < scheme_end:
                start = scheme_start

        end = slashes + 2
        while (
            end < len(value)
            and not value[end].isspace()
            and value[end] not in _URL_CANDIDATE_TERMINATORS
        ):
            end += 1
        yield start, end
        cursor = end


def _decode_url_bytes(value: str) -> bytes | None:
    decoded = value.encode()
    for _ in range(4):
        next_value = unquote_to_bytes(decoded)
        if next_value == decoded:
            return decoded
        decoded = next_value
    return None


def _redact_url_once(url: str) -> str:
    """Redact sensitive URL structure visible without decoding the whole value."""
    absolute_like = re.match(r"(?i)^[a-z][a-z0-9+.-]*://", url) is not None
    scheme_relative_like = url.startswith("//")
    try:
        parts = urlsplit(url)
    except ValueError:
        return "<redacted-url>" if absolute_like or scheme_relative_like else url
    if absolute_like and not parts.netloc and parts.scheme != "file":
        return "<redacted-url>"
    if scheme_relative_like and not parts.netloc:
        return "<redacted-url>"
    if not parts.scheme and not scheme_relative_like:
        return url
    if parts.scheme != "file":
        try:
            hostname = parts.hostname
            _ = parts.port
        except ValueError:
            return "<redacted-url>"
        if (
            not hostname
            or "\\" in parts.netloc
            or any(character.isspace() for character in parts.netloc)
        ):
            return "<redacted-url>"

    decoded_path = _decode_url_bytes(parts.path)
    if decoded_path is None:
        return "<redacted-url>"
    if re.search(rb"//[^/]*@", decoded_path):
        return "<redacted-url>"

    segments: list[str] = []
    redact_next = False
    path_changed = False
    for raw_segment in parts.path.split("/"):
        decoded_segment = _decode_url_bytes(raw_segment)
        if decoded_segment is None:
            return "<redacted-url>"

        normalized_segment = decoded_segment.lower()
        if redact_next:
            redact_next = False
            path_changed = True
            continue
        if normalized_segment == b"t" or normalized_segment.endswith(b"/t"):
            redact_next = True
            path_changed = True
            continue
        if normalized_segment.startswith(b"t/") or b"/t/" in normalized_segment:
            path_changed = True
            continue
        segments.append(raw_segment)
    path = "/".join(segments) if path_changed else parts.path
    redacted = parts._replace(
        netloc=parts.netloc.rpartition("@")[2],
        path=path,
        query="",
        fragment="",
    ).geturl()
    separator = url.find(":")
    if separator >= 0 and url[:separator].lower() == parts.scheme:
        redacted = url[:separator] + redacted[separator:]
    return redacted


def redact_url(url: str) -> str:
    """Remove credentials, tokens, query, and fragment from an absolute URL."""
    redacted = _redact_url_once(url)
    decoded = _decode_url_bytes(redacted)
    if decoded is None:
        return "<redacted-url>"
    try:
        decoded_text = decoded.decode()
    except UnicodeDecodeError:
        return "<redacted-url>"
    if decoded_text != redacted and _redact_url_once(decoded_text) != decoded_text:
        return "<redacted-url>"
    return redacted


def has_url_credentials(value: str) -> bool:
    """Return whether a manifest string contains sensitive URL material."""
    decoded = _decode_url_bytes(value)
    if decoded is None:
        return True
    if re.search(
        rb"(?i)(?:^|[^a-z0-9._~-])t[\\/][^\\/\s?#]+(?:[\\/]|$)",
        decoded,
    ):
        return True
    candidates = [value]
    if decoded != value.encode():
        candidates.append(decoded.decode("utf-8", errors="ignore"))
    return any(
        redact_url(candidate[start:end]) != candidate[start:end]
        for candidate in candidates
        for start, end in _url_candidate_spans(candidate)
    )


def has_match_spec_url_credentials(
    spec: MatchSpec,
    *,
    include_channel: bool = True,
) -> bool:
    """Return whether a conda MatchSpec field contains sensitive URL material."""
    return any(
        value is not None and has_url_credentials(str(value))
        for field in MatchSpec.FIELD_NAMES
        if include_channel or field != "channel"
        for value in (spec.get_raw_value(field),)
    )


def redact_url_text(value: str) -> str:
    """Remove sensitive URL material embedded in a larger diagnostic string."""
    pieces: list[str] = []
    offset = 0
    for start, end in _url_candidate_spans(value):
        pieces.append(value[offset:start])
        pieces.append(redact_url(value[start:end]))
        offset = end
    pieces.append(value[offset:])
    redacted = "".join(pieces)
    if has_url_credentials(redacted):
        return "<redacted-url-value>"
    return redacted


def has_url_credentials_in_data(value: object) -> bool:
    """Return whether nested structured data contains URL credentials."""
    values = [value]
    seen: set[int] = set()
    while values:
        current = values.pop()
        identity = id(current)
        if identity in seen:
            continue
        seen.add(identity)
        if isinstance(current, str):
            if has_url_credentials(current):
                return True
            continue
        if isinstance(current, Mapping):
            values.extend(current.keys())
            values.extend(current.values())
        elif isinstance(current, Collection) and not isinstance(
            current,
            (bytes, bytearray),
        ):
            values.extend(current)
    return False


def normalize_url_scheme(url: str) -> str:
    """Make URL schemes explicit and lowercase without changing URL identity."""
    if url.startswith("//"):
        try:
            if urlsplit(url).netloc:
                return f"https:{url}"
        except ValueError:
            return url
    match = re.match(r"(?i)^([a-z][a-z0-9+.-]*)(?=://)", url)
    if match is None:
        return url
    return match.group(1).lower() + url[match.end(1) :]


def ungrouped_channel_name(channel: Channel) -> str:
    """Return the name of *channel* itself, or its URL if it has no short name.

    conda's ``canonical_name`` returns the group a channel belongs to. That is
    ``defaults`` for ``pkgs/main``, ``pkgs/r``, and anything else listed in
    ``default_channels``, so it can't tell those channels apart.
    """
    name = channel.canonical_name
    # Only groups and the unknown channel have no base_url.
    if channel.base_url is None or Channel(name).base_url is not None:
        return name
    if Channel(channel.name).base_url == channel.base_url:
        return channel.name
    return channel.base_url


def redact_channel_name(channel: str | Channel) -> str:
    """Return a credential-free channel name for display or export.

    Conda treats a relative ``t/<token>/<channel>`` value as a named channel,
    so its canonical name still contains the token. Resolve that form only
    when redaction changes the resolved URL, while preserving ordinary names
    such as ``conda-forge``.
    """
    original = (
        ungrouped_channel_name(channel) if isinstance(channel, Channel) else channel
    )
    if original.startswith("//"):
        original = normalize_url_scheme(original)
    redacted = redact_url(original)
    if redacted != original:
        return redact_url_text(redacted)

    parsed = (
        channel
        if isinstance(channel, Channel)
        else Channel(normalize_url_scheme(channel))
    )
    location = parsed.location or ""
    if location.startswith("//"):
        token_path = f"/t/{parsed.token}" if parsed.token else ""
        return redact_url_text(
            normalize_url_scheme(redact_url(f"{location}{token_path}/{parsed.name}"))
        )

    resolved = str(parsed)
    redacted_resolved = redact_url(resolved)
    candidate = redacted_resolved if redacted_resolved != resolved else original
    return redact_url_text(candidate)


def redact_channel_url(channel: Channel) -> str:
    """Return a credential-free resolved URL for a channel or channel name."""
    if not isinstance(channel, Channel):
        return redact_channel_name(str(channel))
    canonical = redact_channel_name(channel)
    if canonical != ungrouped_channel_name(channel):
        return canonical
    value = (
        canonical if re.match(r"(?i)^[a-z][a-z0-9+.-]*://", canonical) else str(channel)
    )
    return redact_url(value)


@dataclass(frozen=True)
class LockfileStatus:
    """Status of the lockfile relative to the workspace manifest."""

    UP_TO_DATE: ClassVar[str] = "up-to-date"
    OUT_OF_DATE: ClassVar[str] = "out-of-date"
    MISSING: ClassVar[str] = "missing"

    status: str
    reason: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "reason", redact_url_text(self.reason or ""))


@dataclass(frozen=True)
class PyPIDependency:
    """A PyPI dependency (PEP 508 string).

    Version-only dependencies are translated to conda equivalents via
    ``conda-pypi``'s grayskull mapping and merged into the same solver
    call as conda deps. Local ``path`` dependencies are built and
    installed post-solve via conda-pypi's build system. Git and URL
    dependencies are parsed for pixi manifest compatibility but are not
    installed yet.

    *marker* is a PEP 508 environment marker. *when* is the part of it that
    depends on the Python version, as a conda condition for the solver.

    *origin* is the standard ``pyproject.toml`` table that lists a requirement. It
    is ``None`` for dependencies in workspace tables.
    """

    name: str
    spec: str = ""
    extras: tuple[str, ...] = ()
    path: str | None = None
    editable: bool = False
    git: str | None = None
    branch: str | None = None
    tag: str | None = None
    rev: str | None = None
    url: str | None = None
    marker: str | None = None
    when: str | None = None
    origin: str | None = field(default=None, compare=False)

    def __post_init__(self) -> None:
        # conda only accepts lowercase extras, and Python treats spellings alike.
        extras = {canonicalize_name(extra) for extra in self.extras}
        object.__setattr__(self, "extras", tuple(sorted(extras)))
        # "*" after a name would turn it into a pattern in a conda MatchSpec.
        if self.spec == "*":
            object.__setattr__(self, "spec", "")

    @classmethod
    def from_requirement(cls, requirement: Requirement) -> PyPIDependency:
        """Convert a parsed PEP 508 requirement.

        Local directories, written as a path or a ``file://`` URL, become *path*
        so that they are installed. A URL with a fragment stays a URL because
        the fragment can select a subdirectory.
        """
        url, path = requirement.url, None
        if url and "://" not in url:
            url, path = None, url
        elif url and url.startswith("file://") and "#" not in url:
            url, path = None, url_to_path(url)
        return cls(
            name=requirement.name,
            spec=str(requirement.specifier),
            extras=tuple(requirement.extras),
            path=path,
            url=url,
            marker=str(requirement.marker) if requirement.marker else None,
        )

    @staticmethod
    def by_name(dependencies: Iterable[PyPIDependency]) -> dict[str, PyPIDependency]:
        """Key *dependencies* like a manifest table, with one entry per package."""
        table: dict[str, PyPIDependency] = {}
        for dependency in dependencies:
            if dependency.name in table:
                raise CondaWorkspacesError(
                    f"'{dependency.name}' is listed more than once with different"
                    " environment markers, which a manifest table cannot hold."
                )
            table[dependency.name] = dependency
        return table

    @classmethod
    def to_table(cls, dependencies: Iterable[PyPIDependency]) -> dict[str, object]:
        """Return *dependencies* as a manifest table."""
        return {
            name: dependency.to_manifest_toml()
            for name, dependency in cls.by_name(dependencies).items()
        }

    @property
    def key(self) -> str:
        """Return a key that keeps requirements with different markers apart."""
        name = canonicalize_name(self.name)
        return f"{name}; {self.marker}" if self.marker else name

    @property
    def has_source(self) -> bool:
        """Return whether the package comes from a path, Git repository or URL."""
        return bool(self.path or self.git or self.url)

    def __str__(self) -> str:
        if self.marker:
            return f"{replace(self, marker=None)}; {self.marker}"
        base = self.name
        if self.extras:
            base = f"{base}[{','.join(self.extras)}]"
        if self.git:
            return f"{base} @ git+{self.git}"
        if self.path:
            prefix = "-e " if self.editable else ""
            return f"{prefix}{base} @ {self.path}"
        if self.url:
            return f"{base} @ {self.url}"
        if self.spec:
            return f"{base}{self.spec}"
        return base

    def to_toml(self) -> str | dict[str, object]:
        """Return this dependency in its manifest representation."""
        fields: dict[str, object] = {
            "version": self.spec,
            "extras": list(self.extras),
            "path": self.path,
            "editable": self.editable,
            "git": self.git,
            "branch": self.branch,
            "tag": self.tag,
            "rev": self.rev,
            "url": self.url,
            "env-markers": self.marker,
        }
        return {key: value for key, value in fields.items() if value} or "*"

    def combined(self, other: PyPIDependency) -> PyPIDependency:
        """Return this requirement with the limits and extras of *other* added.

        Two different sources cannot be combined, so they are an error. *origin*
        names the last table, or none if a workspace table lists the package.
        """
        sources = [source for dep in (self, other) if (source := dep.path or dep.url)]
        if len(set(sources)) > 1:
            raise CondaWorkspacesError(
                redact_url_text(
                    f"'{self.name}' has two different sources, {' and '.join(sources)}."
                    " List only one of them."
                )
            )
        limits = {
            limit.strip()
            for spec in (self.spec, other.spec)
            for limit in spec.split(",")
        }
        return replace(
            self,
            spec=",".join(sorted(limits - {""})),
            extras=(*self.extras, *other.extras),
            path=self.path or other.path,
            url=self.url or other.url,
            origin=self.origin and other.origin,
        )

    @staticmethod
    def add_shared(
        entries: dict[str, PyPIDependency], shared: Iterable[PyPIDependency]
    ) -> dict[str, PyPIDependency]:
        """Return manifest *entries* with *shared* requirements added.

        Version limits and extras for one package add up. Sources cannot, so
        the manifest entry wins if either of the two names a source.
        """
        merged = dict(entries)
        names = {canonicalize_name(name): name for name in entries}
        for requirement in shared:
            key = names.get(canonicalize_name(requirement.name), requirement.key)
            if key in entries:
                entry = merged[key]
                if entry.has_source or requirement.has_source:
                    continue
                if (entry.marker, entry.when) != (requirement.marker, requirement.when):
                    # Keep both, so that callers report limits conda cannot add up.
                    requirement = replace(requirement, name=entry.name)
                    key = f"{requirement.name}; {requirement.marker}"
            seen = merged.get(key)
            merged[key] = seen.combined(requirement) if seen else requirement
        return merged

    @staticmethod
    @lru_cache
    def python_minors(version: str) -> tuple[int, ...]:
        """Return the Python 3 minor versions that a conda *version* allows."""
        spec = VersionSpec(version)
        return tuple(
            minor
            for minor in range(31)
            if any(spec.match(f"3.{minor}.{patch}") for patch in range(31))
        )

    def for_platform(
        self, subdir: str, python: MatchSpec | None = None
    ) -> PyPIDependency | None:
        """Apply the marker for *subdir* and the Python versions *python* allows.

        Returns ``None`` when the marker never matches. When it matches only
        some of the Python versions, *when* tells the solver which ones.
        """
        if self.marker is None:
            return self
        system, _, arch = subdir.partition("-")
        sys_platform, platform_system, os_name = {
            "linux": ("linux", "Linux", "posix"),
            "osx": ("darwin", "Darwin", "posix"),
            "win": ("win32", "Windows", "nt"),
        }.get(system, (system, system, "posix"))
        machine = {"64": "x86_64", "32": "x86"}.get(arch, arch)
        if system == "win":
            machine = {"64": "AMD64", "arm64": "ARM64"}.get(arch, machine)
        environment = {
            "sys_platform": sys_platform,
            "platform_system": platform_system,
            "os_name": os_name,
            "platform_machine": machine,
            "platform_release": "",
            "platform_version": "",
            "implementation_name": "cpython",
            "platform_python_implementation": "CPython",
        }
        version = python.get_raw_value("version") if python is not None else None
        minors = self.python_minors(version or "*") or self.python_minors("*")
        marker = Marker(self.marker)
        # shortcut: treats every patch release as X.Y.0, check each patch if
        # markers on python_full_version need to tell them apart.
        matching = [
            minor
            for minor in minors
            if marker.evaluate(
                {
                    **environment,
                    "python_version": f"3.{minor}",
                    "python_full_version": f"3.{minor}.0",
                }
            )
        ]
        if not matching:
            return None
        if len(matching) == len(minors):
            return replace(self, marker=None)
        when = "|".join(f"3.{minor}.*" for minor in matching)
        return replace(self, when=f"python {when}")

    def redacted(self) -> PyPIDependency:
        """Return a copy safe to include in diagnostic output."""
        return replace(
            self,
            spec=redact_url_text(self.spec),
            path=redact_url_text(self.path) if self.path else None,
            git=redact_url_text(self.git) if self.git else None,
            url=redact_url_text(self.url) if self.url else None,
        )

    def to_manifest_toml(self) -> str | dict[str, object]:
        """Return a safe manifest value without changing direct URL semantics."""
        if self.redacted() != self:
            raise ValueError(
                f"PyPI dependency '{self.name}' has a direct URL that cannot be"
                " written safely. Remove embedded authentication, Anaconda token"
                " paths, queries, and fragments, then configure authentication"
                " outside the workspace manifest."
            )
        return self.to_toml()


@dataclass
class Feature:
    """A composable group of dependencies and settings.

    Features map directly to ``[feature.<name>]`` tables in a pixi manifest.
    They can provide conda dependencies, PyPI dependencies, channel
    overrides, platform restrictions, and environment variables.

    The special feature named ``"default"`` corresponds to the top-level
    workspace dependencies.

    *requirements* come from standard Python metadata such as
    ``[dependency-groups]``, keyed by :attr:`PyPIDependency.key`. Other tools
    share them, so their limits add to those declared for the workspace.
    *requires_python* is the ``python`` dependency taken from ``[project]``, if any.
    """

    DEFAULT_NAME: ClassVar[str] = "default"

    name: str
    conda_dependencies: dict[str, MatchSpec] = field(default_factory=dict)
    pypi_dependencies: dict[str, PyPIDependency] = field(default_factory=dict)
    requirements: dict[str, PyPIDependency] = field(default_factory=dict)
    requires_python: MatchSpec | None = None
    channels: list[Channel] = field(default_factory=list)
    platforms: list[str] = field(default_factory=list)
    system_requirements: dict[str, str] = field(default_factory=dict)
    activation_scripts: list[str] = field(default_factory=list)
    activation_env: dict[str, str] = field(default_factory=dict)

    # Per-platform overrides: platform -> deps
    target_conda_dependencies: dict[str, dict[str, MatchSpec]] = field(
        default_factory=dict
    )
    target_pypi_dependencies: dict[str, dict[str, PyPIDependency]] = field(
        default_factory=dict
    )

    @property
    def is_default(self) -> bool:
        return self.name == self.DEFAULT_NAME


@dataclass
class Environment:
    """A named environment composed from features and private dependencies.

    This maps to a ``[environments]`` entry in a pixi manifest.
    An environment inherits the ``default`` feature plus any additional
    features listed in *features*. Dependencies declared directly on the
    environment are private to it and override dependencies from its features.

    *no_default_feature* can be set to exclude the default feature,
    matching pixi's ``no-default-feature = true`` option.
    """

    DEFAULT_NAME: ClassVar[str] = "default"

    name: str
    features: list[str] = field(default_factory=list)
    no_default_feature: bool = False
    conda_dependencies: dict[str, MatchSpec] = field(default_factory=dict)
    pypi_dependencies: dict[str, PyPIDependency] = field(default_factory=dict)
    target_conda_dependencies: dict[str, dict[str, MatchSpec]] = field(
        default_factory=dict
    )
    target_pypi_dependencies: dict[str, dict[str, PyPIDependency]] = field(
        default_factory=dict
    )

    @property
    def is_default(self) -> bool:
        return self.name == self.DEFAULT_NAME


@dataclass(frozen=True)
class ArchiveConfig:
    """Archive settings from ``[workspace.archive]``."""

    include: tuple[str, ...] = ()
    exclude: tuple[str, ...] = ()
    compression: str = "zst"
    compression_level: int | None = None


@dataclass
class WorkspaceConfig:
    """Complete parsed workspace configuration.

    This is the top-level model that parsers produce.  It contains
    all channels, platforms, features, and environments defined in
    a workspace manifest.

    *manifest_path* points to the file that was parsed (for error
    messages and relative path resolution).
    """

    name: str | None = None
    version: str | None = None
    description: str | None = None

    channels: list[Channel] = field(default_factory=list)
    platforms: list[str] = field(default_factory=list)
    platform_subdirs: dict[str, str] = field(default_factory=dict)
    platform_system_requirements: dict[str, dict[str, str]] = field(
        default_factory=dict
    )

    # Root-level dependency pool from [workspace.dependencies].
    # Concrete feature dependencies may opt in with { workspace = true }.
    workspace_dependencies: dict[str, MatchSpec] = field(default_factory=dict)

    # Features keyed by name; always includes "default"
    features: dict[str, Feature] = field(default_factory=dict)

    # Environments keyed by name; always includes "default"
    environments: dict[str, Environment] = field(default_factory=dict)

    # Workspace root directory (parent of manifest file)
    root: str = ""

    # Path to the manifest file that was parsed
    manifest_path: str = ""

    # Directory for workspace-local environments (default: .conda/envs)
    envs_dir: str = ".conda/envs"

    # Preview / optional fields
    channel_priority: str | None = None  # "strict" | "flexible" | "disabled"
    archive: ArchiveConfig = field(default_factory=ArchiveConfig)

    platform_requirement_toml_aliases: ClassVar[dict[str, str]] = {
        "glibc": "libc",
        "__glibc": "__glibc",
        "osx": "macos",
        "__osx": "__osx",
        "win": "windows",
        "__win": "__win",
    }
    rich_platform_name_order: ClassVar[tuple[str, ...]] = (
        "cuda",
        "archspec",
        "glibc",
        "linux",
        "osx",
        "win",
    )
    _platform_name_segment_re: ClassVar[re.Pattern[str]] = re.compile(r"[^A-Za-z0-9]+")

    @property
    def _manifest_text(self) -> str | None:
        """Return the exact manifest generation accepted by the parser."""
        return self.__dict__.get("_accepted_manifest_text")

    @_manifest_text.setter
    def _manifest_text(self, value: str | None) -> None:
        self.__dict__["_accepted_manifest_text"] = value

    def __post_init__(self) -> None:
        """Ensure the default feature and environment always exist.

        Also validates that all declared platforms map to recognised
        conda subdirs (e.g. ``linux-64``, ``osx-arm64``).  Pixi rich
        platforms may use workspace-scoped names such as
        ``linux-64-cuda``; those names stay in :attr:`platforms`, while
        :attr:`platform_subdirs` records the concrete conda subdir the
        solver should use.
        """
        if Feature.DEFAULT_NAME not in self.features:
            self.features[Feature.DEFAULT_NAME] = Feature(name=Feature.DEFAULT_NAME)
        if Environment.DEFAULT_NAME not in self.environments:
            self.environments[Environment.DEFAULT_NAME] = Environment(
                name=Environment.DEFAULT_NAME
            )

        environment_keys: dict[tuple[str, ...], str] = {}
        for name in self.environments:
            if not is_path_segment(name):
                raise EnvironmentNameInvalidError(name)
            key = portable_path_key(PurePosixPath(name))
            existing = environment_keys.get(key)
            if existing is not None:
                raise EnvironmentNameInvalidError(
                    name,
                    reason=f"it conflicts with environment '{existing}'",
                )
            environment_keys[key] = name

        for platform in self.platforms:
            self.platform_subdirs.setdefault(platform, platform)

        invalid = [
            subdir
            for platform in self.platforms
            if (subdir := self.platform_subdirs[platform]) not in KNOWN_SUBDIRS
        ]
        if invalid:
            raise PlatformError(
                ", ".join(invalid),
                sorted(KNOWN_SUBDIRS),
            )

    def validate_new_environment_name(self, name: str) -> None:
        """Reject a new environment name that collides on portable filesystems."""
        if not is_path_segment(name):
            raise EnvironmentNameInvalidError(name)
        key = portable_path_key(PurePosixPath(name))
        for existing in self.environments:
            if portable_path_key(PurePosixPath(existing)) == key:
                raise EnvironmentNameInvalidError(
                    name,
                    reason=f"it conflicts with environment '{existing}'",
                )

    @staticmethod
    def default_system_requirements_for_subdir(subdir: str) -> dict[str, str]:
        """Return Pixi's default rich-platform requirements for *subdir*."""
        if subdir.startswith("linux-"):
            return {"glibc": "2.28", "linux": "4.18"}
        if subdir.startswith("osx-"):
            return {"osx": "13.0"}
        return {}

    @staticmethod
    def system_requirement_applies(name: str, subdir: str) -> bool:
        """Return whether *subdir* can have the virtual package *name*, as in Pixi."""
        match name.removeprefix("__"):
            case "linux" | "libc" | "glibc" | "musl" | "eglibc":
                return subdir.startswith("linux-")
            case "osx" | "macos":
                return subdir.startswith("osx-")
            case "win" | "windows":
                return subdir.startswith("win-")
            case "cuda":
                return not subdir.startswith("osx-")
            case _:
                return True

    @classmethod
    def platform_name_segment(cls, value: str) -> str:
        """Sanitize one rich-platform name segment the way Pixi does."""
        return cls._platform_name_segment_re.sub("-", value).strip("-")

    @classmethod
    def synthesize_platform_name(
        cls,
        subdir: str,
        requirements: dict[str, str],
    ) -> str:
        """Return Pixi's generated name for an unnamed rich platform."""
        defaults = cls.default_system_requirements_for_subdir(subdir)
        segments = [subdir]

        canonical_requirements: dict[str, str] = {}
        raw_requirements: dict[str, str] = {}
        for name, value in requirements.items():
            bare_name = name.removeprefix("__")
            if bare_name in cls.rich_platform_name_order:
                canonical_requirements[bare_name] = value
            else:
                raw_requirements[name] = value

        for name in cls.rich_platform_name_order:
            value = canonical_requirements.get(name)
            if value is None or defaults.get(name) == value:
                continue
            key = cls.platform_name_segment(name)
            val = cls.platform_name_segment(value)
            if key and val:
                segments.extend((key, val))

        for name in sorted(raw_requirements):
            value = raw_requirements[name]
            key = cls.platform_name_segment(name.removeprefix("__"))
            val = cls.platform_name_segment(value)
            if key and val:
                segments.extend((key, val))

        return "-".join(segment for segment in segments if segment)

    def platform_subdir(self, platform: str) -> str:
        """Return the concrete conda subdir for a declared platform name."""
        return self.platform_subdirs.get(platform, platform)

    def platform_names_for_subdir(
        self,
        subdir: str,
        platforms: Iterable[str] | None = None,
    ) -> list[str]:
        """Return declared platform names that solve against *subdir*."""
        candidates = list(platforms or self.platforms)
        return [
            platform
            for platform in candidates
            if self.platform_subdir(platform) == subdir
        ]

    def resolve_platform_name(
        self,
        requested: str,
        platforms: Iterable[str] | None = None,
    ) -> str:
        """Resolve a requested name or subdir to a declared platform name."""
        candidates = list(platforms or self.platforms)
        if requested in candidates:
            return requested
        matches = self.platform_names_for_subdir(requested, candidates)
        if matches:
            return matches[0]
        raise PlatformError(
            requested,
            sorted(candidates),
            known_platforms=(*self.platforms, *self.platform_subdirs),
        )

    def get_environment(self, name: str) -> Environment:
        """Return the environment with *name*, raising if not found."""
        if name not in self.environments:
            raise EnvironmentNotFoundError(name, list(self.environments.keys()))
        return self.environments[name]

    def resolve_features(self, environment: Environment) -> list[Feature]:
        """Return the ordered list of features for *environment*.

        By default, the ``default`` feature is prepended unless the
        environment sets ``no_default_feature``.
        """
        result: list[Feature] = []
        seen: set[str] = set()
        if not environment.no_default_feature:
            result.append(self.features[Feature.DEFAULT_NAME])
            seen.add(Feature.DEFAULT_NAME)

        for fname in environment.features:
            if fname not in self.features:
                raise FeatureNotFoundError(fname, environment.name)
            if fname not in seen:
                result.append(self.features[fname])
                seen.add(fname)

        return result

    def resolution_work_items(
        self, environment: Environment, platform: str | None = None
    ) -> int:
        """Count feature inputs before merges can discard overlapping entries.

        Resolution and lockfile status share this accounting so that checking
        an existing lockfile cannot bypass the feature-merge work limit.
        """
        items = (
            1
            + len(self.channels)
            + len(self.platforms)
            + len(self.platform_subdirs)
            + len(environment.conda_dependencies)
            + len(environment.pypi_dependencies)
        )
        items += self.target_work_items(environment, platform)
        if platform is not None:
            items += len(self.platform_system_requirements.get(platform, {}))
        for feature in self.resolve_features(environment):
            items += (
                1
                + len(feature.conda_dependencies)
                + len(feature.pypi_dependencies)
                + len(feature.requirements)
                + len(feature.channels)
                + len(feature.platforms)
                + len(feature.system_requirements)
                + len(feature.activation_scripts)
                + len(feature.activation_env)
            )
            items += self.target_work_items(feature, platform)
        return items

    def target_work_items(
        self, owner: Feature | Environment, platform: str | None
    ) -> int:
        """Count *owner*'s target tables, plus the entries that *platform* merges."""
        if platform is None:
            return 0
        items = 0
        for tables in (owner.target_conda_dependencies, owner.target_pypi_dependencies):
            items += len(tables)
            for key in self.target_platform_keys(platform, tables):
                items += len(tables[key])
        return items

    def merged_conda_dependencies(
        self,
        environment: Environment,
        platform: str | None = None,
    ) -> dict[str, MatchSpec]:
        """Merge conda dependencies across features for *environment*.

        Later features override earlier ones.  If *platform* is given,
        target-specific dependencies are also merged in.
        """
        merged: dict[str, MatchSpec] = {}
        for feature in self.resolve_features(environment):
            merged.update(feature.conda_dependencies)
            targets = feature.target_conda_dependencies
            for key in self.target_platform_keys(platform, targets):
                merged.update(targets[key])
        merged.update(environment.conda_dependencies)
        targets = environment.target_conda_dependencies
        for key in self.target_platform_keys(platform, targets):
            merged.update(targets[key])
        return merged

    def merged_pypi_dependencies(
        self,
        environment: Environment,
        platform: str | None = None,
    ) -> dict[str, PyPIDependency]:
        """Merge PyPI dependencies across features for *environment*.

        Environment markers are applied for *platform*, or for the current
        platform when it is not given.
        Feature *requirements* add their limits. A conda dependency replaces one
        with a source or a condition on the Python version.
        """
        merged: dict[str, PyPIDependency] = {}
        for feature in self.resolve_features(environment):
            merged.update(feature.pypi_dependencies)
            targets = feature.target_pypi_dependencies
            for key in self.target_platform_keys(platform, targets):
                merged.update(targets[key])
        merged.update(environment.pypi_dependencies)
        targets = environment.target_pypi_dependencies
        for key in self.target_platform_keys(platform, targets):
            merged.update(targets[key])
        requirements = [
            requirement
            for feature in self.resolve_features(environment)
            for requirement in feature.requirements.values()
        ]
        if not requirements and not any(dep.marker for dep in merged.values()):
            return merged

        from conda_pypi.translate import (  # type: ignore[import-untyped]
            pypi_to_conda_name,
        )

        conda_dependencies = self.merged_conda_dependencies(environment, platform)
        conda_names = {spec.name for spec in conda_dependencies.values()}
        python = conda_dependencies.get("python")
        subdir = self.platform_subdir(platform) if platform else conda_context.subdir

        resolved = {
            name: applied
            for name, dependency in merged.items()
            if (applied := dependency.for_platform(subdir, python))
        }
        return PyPIDependency.add_shared(
            resolved,
            [
                applied
                for requirement in requirements
                if (applied := requirement.for_platform(subdir, python))
                and not (
                    (applied.has_source or applied.when)
                    and pypi_to_conda_name(applied.name) in conda_names
                )
            ],
        )

    def with_requirements_as_dependencies(self) -> WorkspaceConfig:
        """Return a copy that lists feature *requirements* as PyPI dependencies.

        ``conda.toml`` only has dependency tables, where a later entry replaces
        an earlier one instead of adding its limits. An environment gets its own
        entry for each package where that would make a difference.
        """

        def listing(skipped: Container[str] = ()) -> WorkspaceConfig:
            features = {
                name: replace(
                    feature,
                    pypi_dependencies=PyPIDependency.by_name(
                        PyPIDependency.add_shared(
                            feature.pypi_dependencies,
                            [
                                requirement
                                for requirement in feature.requirements.values()
                                if canonicalize_name(requirement.name) not in skipped
                            ],
                        ).values()
                    ),
                    requirements={},
                )
                for name, feature in self.features.items()
            }
            return replace(self, features=features)

        wanted = {
            name: {
                platform: PyPIDependency.by_name(
                    self.merged_pypi_dependencies(environment, platform).values()
                )
                for platform in self.platforms
            }
            for name, environment in self.environments.items()
        }
        # A table cannot say that something else provides a package in some
        # environments, so the environments that do need it list it themselves.
        config = listing()
        skipped = {
            canonicalize_name(dependency.name)
            for name, environment in self.environments.items()
            for platform, row in wanted[name].items()
            for dependency in config.merged_pypi_dependencies(
                environment, platform
            ).values()
            if dependency.name not in row
        }
        config = replace(listing(skipped), environments={})
        for name, environment in self.environments.items():
            rows = {}
            for platform, row in wanted[name].items():
                listed = config.merged_pypi_dependencies(environment, platform)
                rows[platform] = {
                    package: dependency
                    for package, dependency in row.items()
                    if dependency not in listed.values()
                }
            own = dict(environment.pypi_dependencies)
            targets = dict(environment.target_pypi_dependencies)
            first = next(iter(rows.values()), {})
            if not targets and all(row == first for row in rows.values()):
                own |= first
            else:
                # A platform with a conda table keeps its place in the file.
                conda_targets = dict.fromkeys(environment.target_conda_dependencies, {})
                targets = conda_targets | targets
                for platform, row in rows.items():
                    if row:
                        targets[platform] = targets.get(platform, {}) | row
            changed = replace(
                environment, pypi_dependencies=own, target_pypi_dependencies=targets
            )
            for platform, row in wanted[name].items():
                listed = config.merged_pypi_dependencies(changed, platform)
                for package, dependency in row.items():
                    if dependency not in listed.values():
                        raise CondaWorkspacesError(
                            f"Environment '{name}' lists '{package}' for overlapping"
                            f" targets, so conda.toml cannot hold its limits for"
                            f" {platform}. List it for one target only."
                        )
            config.environments[name] = changed
        return config

    def merged_system_requirements(
        self,
        environment: Environment,
        platform: str | None = None,
    ) -> dict[str, str]:
        """Merge system requirements across features for *environment*.

        With a *platform*, leave out feature requirements that only apply to
        other operating systems. Those declared for the platform always apply.
        """
        merged: dict[str, str] = {}
        for feature in self.resolve_features(environment):
            merged.update(feature.system_requirements)
        if platform:
            subdir = self.platform_subdir(platform)
            merged = {
                name: version
                for name, version in merged.items()
                if self.system_requirement_applies(name, subdir)
            }
            merged.update(self.platform_system_requirements.get(platform, {}))
        return merged

    def target_platform_keys(
        self, platform: str | None, targets: Iterable[str]
    ) -> list[str]:
        """Return the *targets* that apply to *platform* in merge order."""
        if platform is None:
            return []
        return matching_targets(targets, platform, self.platform_subdir(platform))

    def platforms_for_toml(self) -> list[str | dict[str, str]]:
        """Return platforms in a TOML shape compatible with Pixi."""
        result: list[str | dict[str, str]] = []
        for platform in self.platforms:
            subdir = self.platform_subdir(platform)
            requirements = self.platform_system_requirements.get(platform)
            if not requirements:
                if platform == subdir:
                    result.append(platform)
                else:
                    result.append({"name": platform, "platform": subdir})
                continue
            entry = {"platform": subdir}
            if platform != self.synthesize_platform_name(subdir, requirements):
                entry["name"] = platform
            entry.update(
                {
                    self.platform_requirement_toml_aliases.get(name, name): value
                    for name, value in requirements.items()
                }
            )
            result.append(entry)
        return result

    def merged_channels(self, environment: Environment) -> list[Channel]:
        """Merge channels across features for *environment*.

        Feature-specific channels are appended after the workspace-level
        channels, preserving priority order.  Duplicates are removed.
        """
        seen: set[str] = set()
        result: list[Channel] = []
        for ch in self.channels:
            if (name := ungrouped_channel_name(ch)) not in seen:
                seen.add(name)
                result.append(ch)
        for feature in self.resolve_features(environment):
            for ch in feature.channels:
                if (name := ungrouped_channel_name(ch)) not in seen:
                    seen.add(name)
                    result.append(ch)
        return result


@dataclass
class TaskArg:
    """A named argument that can be passed to a task."""

    name: str
    default: str | None = None
    choices: list[str] | None = None

    def to_toml(self) -> dict[str, object]:
        """Serialize to a TOML-compatible dict."""
        entry: dict[str, object] = {"arg": self.name}
        if self.default is not None:
            entry["default"] = self.default
        if self.choices is not None:
            entry["choices"] = self.choices
        return entry


@dataclass
class TaskDependency:
    """A reference to another task that must run first."""

    task: str
    args: list[str | dict[str, str]] = field(default_factory=list)
    environment: str | None = None

    def to_toml(self) -> str | dict[str, object]:
        """Serialize to a TOML-compatible value (string or dict)."""
        if self.args or self.environment:
            entry: dict[str, object] = {"task": self.task}
            if self.args:
                entry["args"] = self.args
            if self.environment:
                entry["environment"] = self.environment
            return entry
        return self.task


@dataclass
class TaskOverride:
    """Per-platform override for any task field.

    Non-None fields replace the base task's values when the override
    is merged into a Task via ``Task.resolve_for_platform``.
    """

    cmd: str | list[str] | None = None
    args: list[TaskArg] | None = None
    depends_on: list[TaskDependency] | None = None
    cwd: str | None = None
    env: dict[str, str] | None = None
    inputs: list[str] | None = None
    outputs: list[str] | None = None
    clean_env: bool | None = None


@dataclass
class Task:
    """A single task definition with all its configuration."""

    name: str
    cmd: str | list[str] | None = None
    args: list[TaskArg] = field(default_factory=list)
    depends_on: list[TaskDependency] = field(default_factory=list)
    cwd: str | None = None
    env: dict[str, str] = field(default_factory=dict)
    description: str | None = None
    inputs: list[str] = field(default_factory=list)
    outputs: list[str] = field(default_factory=list)
    clean_env: bool = False
    default_environment: str | None = None
    platforms: dict[str, TaskOverride | Task] | None = None
    # Defined only in target tables. An empty task is valid, so it needs a flag.
    target_only: bool = False

    @property
    def is_alias(self) -> bool:
        """True when the task is just a dependency grouping with no command."""
        return self.cmd is None and bool(self.depends_on)

    @property
    def is_hidden(self) -> bool:
        """Hidden tasks (prefixed with ``_``) are omitted from listings."""
        return self.name.startswith("_")

    def resolve_args(self, values: list[str | dict[str, str]]) -> dict[str, str]:
        """Map *values*, given by position or by name, to this task's arguments.

        Arguments without a value use their default.
        """
        result: dict[str, str] = {}
        for i, value in enumerate(values):
            if isinstance(value, dict):
                result.update(value)
            elif i < len(self.args):
                result[self.args[i].name] = value
        for arg in self.args:
            if arg.name not in result:
                if arg.default is None:
                    raise CondaWorkspacesError(
                        f"Missing required argument '{arg.name}' for task '{self.name}'"
                    )
                result[arg.name] = arg.default
            elif arg.choices and result[arg.name] not in arg.choices:
                raise CondaWorkspacesError(
                    f"Invalid value '{result[arg.name]}' for argument '{arg.name}' "
                    f"in task '{self.name}'. Choices: {', '.join(arg.choices)}"
                )
        return result

    def resolve_for_platform(self, subdir: str, platform: str | None = None) -> Task:
        """Return this task with every matching platform override applied.

        *subdir* is a conda platform string such as ``linux-64`` or ``osx-arm64``,
        *platform* the name the workspace gives it, if different.
        If there is no matching override the task is returned unchanged.
        An override that is itself a task replaces this one.
        """
        task = self
        overrides = self.platforms or {}
        for target in matching_targets(overrides, platform or subdir, subdir):
            override = overrides[target]
            if isinstance(override, Task):
                task = override
                continue
            values = {f.name: getattr(override, f.name) for f in fields(override)}
            task = replace(
                task, **{name: v for name, v in values.items() if v is not None}
            )
        return task
