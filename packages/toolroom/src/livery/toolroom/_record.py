"""The tool record: one tool, every version tracked, each host's deployment and surface.

A record is inert data, authored in git as one file of JSON lines per
tool, ``records/<tool>.jsonl``: the first line is the tool axis, what
does not move with a version; a version line is one version's
arrival, forward and append-only; and the statement lines under a
version line are what its reading changed, one option, one verb's own
fields, one withdrawal or one absence per line. A deployment resolves
through four layers, most specific winning: the tool's layout, the
host's override of it, the version's override, and the version's
override for one host. A version's surface, what its command line
accepts, is carried one option at a time: a reading names the options
and the verb fields the version changed and the tool's description
when it changed, and everything else is inherited from the nearest
earlier version that has a surface. Resolution is total and checked:
loading a record resolves every host of every version and every
version's surface, and refuses a host that resolves incomplete, an
override that names a host or version the record does not carry, an
override, a verb field or an option that restates the value it
inherits, a withdrawal of what no earlier version has, a statement
under a version that was not read, and a reading below the record's
``prime``, the oldest version its history reaches. A record names a
kind, per host an artifact with a mandatory digest, and the layout; it
never runs a command. A version with no artifact is tracked for its
surface alone: it has no host and nothing installs it.

Reach for [livery.toolroom.Record.load][] to read a record,
[livery.toolroom.resolve][] for one host's deployment at one
version, and [livery.toolroom.surface_at][] for one version's
whole surface; the rest is what a load validates.
"""

from __future__ import annotations

import json
import os
import platform
import posixpath
import re
import subprocess
import sys
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, ClassVar
from urllib.parse import urlsplit

from livery.strongroom import Digest, digest_of
from livery.toolroom._errors import ToolroomError


def _version_tuple(version: str) -> tuple[int, ...]:
    """A version string reduced to comparable integers.

    Only the leading numeric run counts, and the first component carrying a
    build tag ends the read: `0.6.0-wk.5` and `1.13.0.git.kitware.jobserver-1`
    both compare as their base, `(0, 6, 0)` and `(1, 13, 0)`.

    An unreadable version yields `()`, which compares lower than everything.
    """
    parts: list[int] = []
    for piece in version.split("."):
        digits = ""
        for char in piece:
            if not char.isdigit():
                break
            digits += char
        if digits:
            parts.append(int(digits))
        if not piece.isdigit():
            break
    return tuple(parts)


version_tuple = _version_tuple


PLATFORMS = ("windows", "macos", "linux")
"""The operating systems a record may name."""

ARCHES = ("x64", "arm64")
"""The CPU architectures a record may name."""

HOSTS = (
    "linux-arm64",
    "linux-arm64-musl",
    "linux-x64",
    "linux-x64-musl",
    "macos-arm64",
    "macos-x64",
    "windows-arm64",
    "windows-x64",
)
"""The eight closed host keys in ASCII-sorted order. A record carries any subset."""

DEFAULT_HOSTS = (
    "linux-arm64",
    "linux-x64",
    "macos-arm64",
    "macos-x64",
    "windows-arm64",
    "windows-x64",
)
"""The six standard host keys locked when ``[toolroom] hosts`` is omitted."""

LIBCS: tuple[str, ...] = ("static", "glibc", "musl")
"""Closed set of Linux ABI classifications recorded on Linux artifacts."""

GLIBC_LOADERS: dict[str, tuple[str, ...]] = {
    "x64": (
        "/lib64/ld-linux-x86-64.so.2",
        "/lib/x86_64-linux-gnu/ld-linux-x86-64.so.2",
    ),
    "arm64": (
        "/lib/ld-linux-aarch64.so.1",
        "/lib/aarch64-linux-gnu/ld-linux-aarch64.so.1",
    ),
}
"""Architectural Linux glibc dynamic loaders probed at runtime by `host_key()`."""

KINDS = ("download", "pypi", "npm", "dotnet", "system")
"""The installer kinds. A `download` is fetched by URL and lands in the
store: an archive is unpacked and its root hoisted, a bare file is
saved under its `file` name, and the layout says what reaches the
outside, entry points and `paths` for a program, `env` alone for a
file that is never run (a CMake module, a plugin bundle). `pypi`
installs a package from the index through the locked `uv` installer
and `python` runtime; `npm` installs a package from npm through the
runtime the record names; `dotnet` installs a .NET tool package from
nuget.org through the dotnet SDK, its runtime; `system` verifies a
system tool against `min_version` (using `version_args` when set), and
may carry an artifact for a host that has no system tool. A kind names
where a tool comes from; how it is installed or run is a field of its
own."""

RUNTIMES = ("python", "node", "bun", "dotnet")
"""What delegated records run on and install through: `python` for
`pypi` (installed via `uv`), `node` (default) or `bun` for `npm`, and
`dotnet` for `dotnet`. The runtime is a tool of its own, locked beside
the package and supplied first."""

DOWNLOAD_KINDS = frozenset({"download"})
"""The kinds whose every host needs an artifact."""

FORMATS = ("zip", "tar", "file")
"""What a downloaded artifact is: sniffed from its URL's suffix unless
the layout's `format` says, for an artifact whose name lies."""

MODES = ("link", "path", "none")
"""How a materialised tool reaches PATH: its entry points linked into the
checkout's bin directory, its own directories on PATH, or not at all,
for a tool reached only through a typed handle."""

VERIFY_METHODS = (
    "attestation",
    "cosign",
    "minisign",
    "checksum",
    "pin-on-first-sight",
)
"""The upstream artifact verification methods a record's `verify` trust anchor
and version `provenance` may name."""


def default_mode(kind: str, paths: tuple[str, ...] = ()) -> str:
    """The materialisation mode a kind takes unless the record or the project says.

    A download with *paths* puts them on PATH, since a tool finds its
    own data by its real path; one with none is reached through its
    env alone and takes `none`; a system tool links its probed
    executable into the environment's bin directory; an installer's
    tool puts its directories on PATH.
    """
    if kind == "download":
        return "path" if paths else "none"
    if kind == "system":
        return "link"
    return "path"


PACKAGE_VAR = "$package"
"""The one substitution a deployment's env values may carry: the install root."""

VERSION_VAR = "{version}"
"""The one substitution a layout's `root` may carry: the version being resolved.

An archive whose top directory is named after its version
(`git-cliff-2.14.2/`) declares `root = "git-cliff{version}"` once on
the tool, instead of a layout override restating the version on every
version line. [livery.toolroom.resolve][] substitutes it, so a
deployment always carries the concrete directory.
""".replace("git-cliff{version}", "git-cliff-{version}")

RECORD_SUFFIX = ".jsonl"
"""A record file's suffix: `records/<tool>.jsonl`, named by the tool."""

_VERB_FIELDS = ("help", "wraps", "positional", "lead")
"""A verb's own fields, the ones a statement may set one at a time."""

_SHA256 = re.compile(r"^[a-f0-9]{64}$")
_ENV_KEY = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_OPTION_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_EXTENDS_NAME_RE = re.compile(r"^[a-z][a-z0-9_]*$")
_UTC_Z_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
_ALLOWED_ORIGIN_PATTERN = r"^https://[^\s/@?#]+(?:/[^\s?#]*)?$"

LAYOUT_KEYS = (
    "root",
    "file",
    "format",
    "entry_points",
    "executables",
    "paths",
    "env",
    "shims",
    "rename",
    "exclude",
)
"""The layout fields an override may set, in the record's key order."""

SURFACE_PLATFORMS = ("Linux", "macOS", "Windows")
"""The platforms a reading of a tool's command line may name."""

VERB_KEYS = ("help", "wraps", "positional", "lead", "options")
"""A verb's fields in a surface, in the record's key order; every one is present."""

OPTION_KEYS = (
    "flags",
    "negation",
    "help",
    "type",
    "default",
    "choices",
    "optional_value",
)
"""An option's fields in a surface, in the record's key order. Empty defaults
(`negation`, `help`, `default`, `choices`, `optional_value`) are omitted when
written."""

_OPTION_TYPES: tuple[str, ...] = ("bool", "str", "int", "float", "list[str]")

_TOOL_KEYS = (
    "name",
    "description",
    "kind",
    "extends",
    "package",
    "runtime",
    "mode",
    "min_version",
    "version_args",
    "argv",
    "prime",
    "hosts",
    "verify",
    "allowed_origins",
    "layout",
    "host_layouts",
)
_VERSION_KEYS = (
    "version",
    "date",
    "published_at",
    "yanked",
    "provenance",
    "artifacts",
    "layout",
    "host_layouts",
    "read",
)
_READ_KEYS = ("platforms", "extractor", "help")
_STATEMENT_KEYS = ("verb", "option", "gone", "absent", *_VERB_FIELDS, *OPTION_KEYS)
_ARTIFACT_KEYS = ("url", "sha256", "components", "libc", "min_glibc")
_COMPONENT_KEYS = ("url", "sha256", "root")


def _is_glibc_version(value: str) -> bool:
    parts = value.split(".")
    return len(parts) >= 2 and all(part.isascii() and part.isdigit() for part in parts)


class RecordError(ToolroomError, ValueError):
    """A record that breaks a rule; the message names the field and remediation."""

    CODES: ClassVar[tuple[str, ...]] = (
        "duplicate_entry",
        "invalid_abi",
        "invalid_argv",
        "invalid_artifact",
        "invalid_deployment",
        "invalid_extends",
        "invalid_host",
        "invalid_kind",
        "invalid_mode",
        "invalid_name",
        "invalid_origin",
        "invalid_record",
        "invalid_runtime",
        "invalid_surface",
        "invalid_timestamp",
        "invalid_verify",
        "invalid_version_args",
        "unknown_version",
    )


def _object(value: Any, allowed: tuple[str, ...], *, where: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise RecordError(
            f"{where}: expected a JSON object, got {type(value).__name__}",
            code="invalid_record",
        )
    extra = sorted(set(value) - set(allowed))
    if extra:
        raise RecordError(
            f"{where}: unknown key(s) {', '.join(extra)};"
            f" allowed keys are {', '.join(allowed)}",
            code="invalid_record",
        )
    return value


def _text(value: Any, *, where: str) -> str:
    if not isinstance(value, str):
        raise RecordError(
            f"{where}: expected a string, got {type(value).__name__}",
            code="invalid_record",
        )
    return value


def _texts(value: Any, *, where: str) -> tuple[str, ...]:
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise RecordError(
            f"{where}: expected a list of strings, got {value!r}",
            code="invalid_record",
        )
    return tuple(value)


def _mapping(value: Any, *, where: str) -> dict[str, str]:
    if not isinstance(value, dict) or not all(
        isinstance(k, str) and isinstance(v, str) for k, v in value.items()
    ):
        raise RecordError(
            f"{where}: expected an object mapping strings to strings, got {value!r}",
            code="invalid_record",
        )
    return dict(value)


@dataclass(frozen=True)
class Layout:
    """One layer's layout fields; a field left `None` is inherited.

    Attributes:
        root: The directory inside the archive to hoist to the install
            root; empty keeps the archive's own top. May carry
            `VERSION_VAR`, replaced by the version resolved, for an
            archive whose top directory is named after its version.
        file: The name a bare download (one file, no archive) is saved
            under, since the artifact carries none of its own.
        format: What the artifact is, one of `FORMATS`, for an artifact
            whose URL suffix would sniff wrong; empty sniffs.
        entry_points: Install-relative paths of the executables the
            deployment puts on PATH, annotated here and never
            discovered: they are what a bin directory links and what
            the collected tree marks executable on every platform.
        paths: Install-relative directories to put on PATH.
        env: Environment variables to set; a value may carry
            `PACKAGE_VAR`, the install root.
        shims: Link name to an executable the install carries, such as
            `node` to `bun`.
        exclude: Patterns of archive members left out before import,
            install-relative and forward-slashed, `fnmatch` style.
        rename: Install-relative source path to destination path,
            applied after unpacking so an asset whose executable ships
            under a platform-suffixed name lands under its command name.
        executables: Install-relative paths of internal helper binaries
            that must retain executable mode bits without being linked
            into `.toolroom/bin/`.
    """

    root: str | None = None
    file: str | None = None
    format: str | None = None
    entry_points: tuple[str, ...] | None = None
    paths: tuple[str, ...] | None = None
    env: Mapping[str, str] | None = None
    shims: Mapping[str, str] | None = None
    exclude: tuple[str, ...] | None = None
    rename: Mapping[str, str] | None = None
    executables: tuple[str, ...] | None = None

    def set_fields(self) -> tuple[str, ...]:
        """The fields this layer sets, in `LAYOUT_KEYS` order."""
        return tuple(key for key in LAYOUT_KEYS if getattr(self, key) is not None)

    def to_json(self) -> dict[str, Any]:
        """The set fields as a JSON object, in `LAYOUT_KEYS` order."""
        out: dict[str, Any] = {}
        for key in LAYOUT_KEYS:
            value = getattr(self, key)
            if value is None:
                continue
            out[key] = list(value) if isinstance(value, tuple) else _plain(value)
        return out

    @classmethod
    def from_json(cls, value: Any, *, where: str) -> Layout:
        """A layer from its JSON object.

        Raises:
            RecordError: when the object is not a layout, naming *where*.
        """
        data = _object(value, LAYOUT_KEYS, where=where)
        return cls(
            _text(data["root"], where=f"{where} root") if "root" in data else None,
            _text(data["file"], where=f"{where} file") if "file" in data else None,
            _text(data["format"], where=f"{where} format")
            if "format" in data
            else None,
            _texts(data["entry_points"], where=f"{where} entry_points")
            if "entry_points" in data
            else None,
            _texts(data["paths"], where=f"{where} paths") if "paths" in data else None,
            _mapping(data["env"], where=f"{where} env") if "env" in data else None,
            _mapping(data["shims"], where=f"{where} shims")
            if "shims" in data
            else None,
            _texts(data["exclude"], where=f"{where} exclude")
            if "exclude" in data
            else None,
            rename=_mapping(data["rename"], where=f"{where} rename")
            if "rename" in data
            else None,
            executables=_texts(data["executables"], where=f"{where} executables")
            if "executables" in data
            else None,
        )


def _plain(value: Any) -> Any:
    return dict(value) if isinstance(value, Mapping) else value


@dataclass(frozen=True)
class Component:
    """One archive layer of a multi-archive overlay deployment.

    Attributes:
        url: Where the component archive downloads from.
        sha256: Lowercase 64-hex-digit SHA-256 of the component archive.
        root: Optional directory inside the archive to hoist before merging
            (may carry `VERSION_VAR`).
    """

    url: str
    sha256: str
    root: str = ""

    def __post_init__(self) -> None:
        if not _SHA256.match(self.sha256):
            raise RecordError(
                f"component sha256 {self.sha256!r} is not 64 lowercase hex digits",
                code="invalid_artifact",
            )
        if not self.url:
            raise RecordError("component without a url", code="invalid_artifact")

    def to_json(self) -> dict[str, str]:
        """The component as a JSON object."""
        out = {"url": self.url, "sha256": self.sha256}
        if self.root:
            out["root"] = self.root
        return out

    @classmethod
    def from_json(cls, value: Any, *, where: str) -> Component:
        """A component from its JSON object."""
        data = _object(value, _COMPONENT_KEYS, where=where)
        for required in ("url", "sha256"):
            if required not in data:
                raise RecordError(
                    f"{where}: missing required key {required!r}",
                    code="invalid_artifact",
                )
        try:
            return cls(
                _text(data["url"], where=f"{where} url"),
                _text(data["sha256"], where=f"{where} sha256"),
                _text(data["root"], where=f"{where} root") if "root" in data else "",
            )
        except RecordError as error:
            raise RecordError(f"{where}: {error}", code=error.code) from None


def components_digest(components: tuple[Component, ...]) -> str:
    """Composite lowercase SHA-256 over deterministic CBOR of *components*.

    When a component's ``root`` contains ``{version}``, callers building
    an index or lock entry must pass the resolved components returned by
    [livery.toolroom.resolve][] so ``sha256`` matches the canonical resolved
    composite digest.
    """
    from livery.strongroom import cbor

    return digest_of(cbor.encode([comp.to_json() for comp in components])).encoded


@dataclass(frozen=True)
class Artifact:
    """One host's artifact (or multi-archive component overlay) for one version.

    Attributes:
        url: Primary download URL (first component's URL when *components* is set).
        sha256: Primary lowercase hex sha256 (composite digest over *components*
            when *components* is non-empty; mandatory 64 hex digits). For
            multi-component artifacts carrying ``{version}`` templates in
            ``Component.root``, ``resolve(record, delta.version, host).sha256``
            is the canonical resolved composite digest.
        components: Ordered multi-archive overlay components, or empty for a
            single-artifact deployment.
        libc: Optional Linux ABI classification (``"static"``, ``"glibc"``, or
            ``"musl"``); empty when unset or on non-Linux hosts.
        min_glibc: Optional minimum required glibc version (e.g. ``"2.17"``)
            when ``libc == "glibc"``; empty otherwise.
    """

    url: str
    sha256: str
    components: tuple[Component, ...] = ()
    libc: str = ""
    min_glibc: str = ""

    def __post_init__(self) -> None:
        if not _SHA256.match(self.sha256):
            raise RecordError(
                f"artifact sha256 {self.sha256!r} is not 64 lowercase hex digits",
                code="invalid_artifact",
            )
        if not self.url:
            raise RecordError("artifact without a url", code="invalid_artifact")
        if self.libc and self.libc not in LIBCS:
            raise RecordError(
                f"artifact libc {self.libc!r} is not one of {', '.join(LIBCS)}",
                code="invalid_abi",
            )
        if self.min_glibc:
            if self.libc != "glibc":
                raise RecordError(
                    f"artifact min_glibc {self.min_glibc!r} requires libc='glibc',"
                    f" got {self.libc!r}",
                    code="invalid_abi",
                )
            if not _is_glibc_version(self.min_glibc):
                raise RecordError(
                    f"artifact min_glibc {self.min_glibc!r} must be dot-separated"
                    " ASCII digits (MAJOR.MINOR[.PATCH])",
                    code="invalid_abi",
                )

    @property
    def urls(self) -> tuple[str, ...]:
        """Every origin URL fetched for this artifact."""
        if self.components:
            return tuple(comp.url for comp in self.components)
        return (self.url,)

    def to_json(self) -> dict[str, Any]:
        """The artifact as a JSON object."""
        if self.components:
            out: dict[str, Any] = {
                "components": [comp.to_json() for comp in self.components]
            }
        else:
            out = {"url": self.url, "sha256": self.sha256}
        if self.libc:
            out["libc"] = self.libc
        if self.min_glibc:
            out["min_glibc"] = self.min_glibc
        return out

    @classmethod
    def from_json(cls, value: Any, *, where: str) -> Artifact:
        """An artifact from its JSON object.

        Raises:
            RecordError: when the object is neither ``{url, sha256}`` nor a
                non-empty ``{components: [...]}`` overlay.
        """
        data = _object(value, _ARTIFACT_KEYS, where=where)
        libc = _text(data["libc"], where=f"{where} libc") if "libc" in data else ""
        min_glibc = (
            _text(data["min_glibc"], where=f"{where} min_glibc")
            if "min_glibc" in data
            else ""
        )
        if "components" in data:
            if "url" in data or "sha256" in data:
                raise RecordError(
                    f"{where}: components cannot be combined with top-level url/sha256",
                    code="invalid_artifact",
                )
            raw_list = data["components"]
            if not isinstance(raw_list, list) or not raw_list:
                raise RecordError(
                    f"{where}: components must be a non-empty list",
                    code="invalid_artifact",
                )
            comps = tuple(
                Component.from_json(item, where=f"{where} components[{idx}]")
                for idx, item in enumerate(raw_list)
            )
            try:
                return cls(
                    comps[0].url,
                    components_digest(comps),
                    comps,
                    libc=libc,
                    min_glibc=min_glibc,
                )
            except RecordError as error:
                raise RecordError(f"{where}: {error}", code=error.code) from None
        for required in ("url", "sha256"):
            if required not in data:
                raise RecordError(
                    f"{where}: missing required key {required!r}",
                    code="invalid_artifact",
                )
        try:
            return cls(
                _text(data["url"], where=f"{where} url"),
                _text(data["sha256"], where=f"{where} sha256"),
                libc=libc,
                min_glibc=min_glibc,
            )
        except RecordError as error:
            raise RecordError(f"{where}: {error}", code=error.code) from None


@dataclass(frozen=True)
class Deployment:
    """One host's complete deployment of one version: the artifact and the layout.

    Every field carries a value: the layers resolved it, and a load
    refused any host that would leave one open.

    Attributes:
        url: Where the artifact downloads from.
        sha256: The artifact's sha256.
        root: See [livery.toolroom.Layout][].
        file: See [livery.toolroom.Layout][].
        format: See [livery.toolroom.Layout][]; empty when the URL
            suffix decides.
        entry_points: See [livery.toolroom.Layout][]; empty for a
            download reached through its env alone.
        paths: See [livery.toolroom.Layout][]; empty likewise.
        env: See [livery.toolroom.Layout][].
        shims: See [livery.toolroom.Layout][].
        exclude: See [livery.toolroom.Layout][].
        rename: See [livery.toolroom.Layout][].
        executables: See [livery.toolroom.Layout][].
        components: Ordered multi-archive overlay components, or empty
            for a single-artifact deployment.
        libc: Optional Linux ABI classification (``"static"``, ``"glibc"``, or
            ``"musl"``); empty when unset.
        min_glibc: Optional minimum required glibc version when
            ``libc == "glibc"``; empty otherwise.
    """

    url: str
    sha256: str
    root: str
    file: str
    format: str
    entry_points: tuple[str, ...]
    paths: tuple[str, ...]
    env: dict[str, str]
    shims: dict[str, str]
    exclude: tuple[str, ...]
    rename: dict[str, str] = field(default_factory=dict)
    executables: tuple[str, ...] = ()
    components: tuple[Component, ...] = ()
    libc: str = ""
    min_glibc: str = ""

    def to_json(self) -> dict[str, Any]:
        """The deployment as a JSON object, every field, lists for the tuples.

        The canonical encoding of this object is what the index lands
        for the host and what a receipt's deployment digest names.
        """
        out: dict[str, Any] = {
            "url": self.url,
            "sha256": self.sha256,
            "root": self.root,
            "file": self.file,
            "format": self.format,
            "entry_points": list(self.entry_points),
            "paths": list(self.paths),
            "env": dict(self.env),
            "shims": dict(self.shims),
            "exclude": list(self.exclude),
        }
        if self.rename:
            out["rename"] = dict(self.rename)
        if self.executables:
            out["executables"] = list(self.executables)
        if self.components:
            out["components"] = [comp.to_json() for comp in self.components]
        if self.libc:
            out["libc"] = self.libc
        if self.min_glibc:
            out["min_glibc"] = self.min_glibc
        return out

    def to_cbor(self) -> dict[str, Any]:
        """The deployment as a deterministic CBOR payload map.

        Matches `to_json()` with empty optional fields omitted so every
        host deployment hashes identically across Python and Rust.
        """
        return self.to_json()

    @classmethod
    def from_json(cls, value: Any, *, where: str) -> Deployment:
        """A deployment from its JSON object, as the index carries it.

        Raises:
            RecordError: when the object is not a deployment, naming *where*.
        """
        data = _object(value, _DEPLOYMENT_KEYS, where=where)
        for required in _REQUIRED_DEPLOYMENT_KEYS:
            if required not in data:
                raise RecordError(
                    f"{where}: missing required key {required!r}",
                    code="invalid_deployment",
                )
        raw_comps = data.get("components")
        comps: tuple[Component, ...] = ()
        if raw_comps is not None:
            if not isinstance(raw_comps, list) or not raw_comps:
                raise RecordError(
                    f"{where}: components must be a non-empty list",
                    code="invalid_deployment",
                )
            comps = tuple(
                Component.from_json(item, where=f"{where} components[{idx}]")
                for idx, item in enumerate(raw_comps)
            )
        libc = _text(data["libc"], where=f"{where} libc") if "libc" in data else ""
        if libc and libc not in LIBCS:
            raise RecordError(
                f"{where}: libc {libc!r} is not one of {', '.join(LIBCS)}",
                code="invalid_abi",
            )
        min_glibc = (
            _text(data["min_glibc"], where=f"{where} min_glibc")
            if "min_glibc" in data
            else ""
        )
        if min_glibc:
            if libc != "glibc":
                raise RecordError(
                    f"{where}: min_glibc {min_glibc!r} requires libc='glibc',"
                    f" got {libc!r}",
                    code="invalid_abi",
                )
            if not _is_glibc_version(min_glibc):
                raise RecordError(
                    f"{where}: min_glibc {min_glibc!r} must be dot-separated"
                    " ASCII digits (MAJOR.MINOR[.PATCH])",
                    code="invalid_abi",
                )
        dep = cls(
            _text(data["url"], where=f"{where} url"),
            _text(data["sha256"], where=f"{where} sha256"),
            _text(data["root"], where=f"{where} root"),
            _text(data["file"], where=f"{where} file"),
            _text(data["format"], where=f"{where} format"),
            _texts(data["entry_points"], where=f"{where} entry_points"),
            _texts(data["paths"], where=f"{where} paths"),
            _mapping(data["env"], where=f"{where} env"),
            _mapping(data["shims"], where=f"{where} shims"),
            _texts(data["exclude"], where=f"{where} exclude"),
            rename=_mapping(data["rename"], where=f"{where} rename")
            if "rename" in data
            else {},
            executables=_texts(data["executables"], where=f"{where} executables")
            if "executables" in data
            else (),
            components=comps,
            libc=libc,
            min_glibc=min_glibc,
        )
        fault = _deployment_layout_fault(
            root=dep.root,
            file=dep.file,
            paths=dep.paths,
            entry_points=dep.entry_points,
            executables=dep.executables,
            components=dep.components,
            env=dep.env,
            shims=dep.shims,
            rename=dep.rename,
        )
        if fault:
            raise RecordError(f"{where}: {fault}", code="invalid_deployment")
        return dep

    def digest(self) -> Digest:
        """The deployment's name: the digest of its deterministic CBOR."""
        from livery.strongroom import cbor

        return digest_of(cbor.encode(self.to_cbor()))


_REQUIRED_DEPLOYMENT_KEYS = (
    "url",
    "sha256",
    "root",
    "file",
    "format",
    "entry_points",
    "paths",
    "env",
    "shims",
    "exclude",
)

_DEPLOYMENT_KEYS = (
    *_REQUIRED_DEPLOYMENT_KEYS,
    "rename",
    "executables",
    "components",
    "libc",
    "min_glibc",
)

#: What a field resolves to when no layer sets it.
_BUILTIN: dict[str, Any] = {
    "root": "",
    "file": "",
    "format": "",
    "entry_points": (),
    "executables": (),
    "paths": (),
    "env": {},
    "shims": {},
    "rename": {},
    "exclude": (),
}


@dataclass(frozen=True)
class Surface:
    """One version's reading of the tool's command line, as its record carries it.

    Sparse at the option: the tool's description, each verb's own
    fields and each option are inherited from the nearest earlier
    version with a surface unless this version sets them. A verb's
    first patch carries every field, since there is nothing to
    inherit; a field or an option set to the value it inherits is
    refused at load as dead data. The facts about the observation
    ride beside it and are never inherited.

    Attributes:
        platforms: The platforms that read this version, from
            `SURFACE_PLATFORMS`; at least one.
        extractor: The generation of the reader that took the reading,
            a positive integer.
        help: The tool's own description, or `None` to inherit it; the
            first surface of a record sets it.
        verbs: Verb name to its patch: an object with any of the verb's
            own fields (`help`, `wraps`, `positional`, `lead`) and
            `options`, option name to the option whole, with
            `OPTION_KEYS`, or `None` for an option this version
            withdraws; or `None` for a verb withdrawn whole. A verb not
            named is inherited. The tool's own options hang off the
            verb named `""`.
        absent: Verb name to option name to the platforms that read the
            version and did not find that option; the option name `""`
            stands for the verb itself. Every platform named is among
            `platforms`, every verb among the resolved verbs and every
            option among that verb's options.
    """

    platforms: tuple[str, ...]
    extractor: int
    help: str | None = None
    verbs: Mapping[str, Mapping[str, Any] | None] = field(default_factory=dict)
    absent: Mapping[str, Mapping[str, tuple[str, ...]]] = field(default_factory=dict)


def _patch_fault(patch: Mapping[str, Any]) -> str:
    """What is wrong with a verb patch's shape, or empty when it is one."""
    extra = sorted(set(patch) - set(VERB_KEYS))
    if extra:
        return f"a patch carries only {', '.join(VERB_KEYS)}, not {', '.join(extra)}"
    for key in ("help", "positional", "lead"):
        if key in patch and not isinstance(patch[key], str):
            return f"{key} is not a string"
    if "wraps" in patch and not isinstance(patch["wraps"], bool):
        return "wraps is not a boolean"
    options = patch.get("options", {})
    if not isinstance(options, Mapping):
        return "options is not an object"
    for name, option in options.items():
        if not _OPTION_NAME_RE.match(name):
            return (
                f"option {name!r}: invalid option name;"
                f" expected pattern {_OPTION_NAME_RE.pattern!r}"
            )
        if option is None:
            continue
        fault = _option_fault(option)
        if fault:
            joint = " " if fault.startswith("carries") else ": "
            return f"option {name!r}{joint}{fault}"
    return ""


def _option_fault(option: Any) -> str:
    """What is wrong with an option's shape; empty when valid under `OPTION_KEYS`."""
    if not isinstance(option, Mapping):
        return "is not an object"
    extra = sorted(set(option) - set(OPTION_KEYS))
    if extra:
        return (
            f"carries unknown keys {', '.join(extra)};"
            f" expected a subset of {', '.join(OPTION_KEYS)}"
        )
    if "flags" not in option:
        return "carries no flags"
    for key in ("negation", "help", "type"):
        if key in option and not isinstance(option[key], str):
            return f"{key} is not a string"
    if "type" in option and option["type"] not in _OPTION_TYPES:
        return f"type {option['type']!r} is not one of {', '.join(_OPTION_TYPES)}"
    for key in ("flags", "choices"):
        if key in option and (
            not isinstance(option[key], list | tuple)
            or not all(isinstance(item, str) for item in option[key])
        ):
            return f"{key} is not a list of strings"
    if "optional_value" in option and not isinstance(option["optional_value"], bool):
        return "optional_value is not a boolean"
    return ""


def _verb_fault(verb: Mapping[str, Any]) -> str:
    """What is wrong with a resolved verb, or empty when it has `VERB_KEYS` whole."""
    missing = [key for key in VERB_KEYS if key not in verb]
    if missing:
        return f"first appears without {', '.join(missing)}"
    return _patch_fault(verb)


def _applied(
    current: Mapping[str, Any] | None, patch: Mapping[str, Any]
) -> dict[str, Any]:
    """*patch* laid over *current*: the verb after this version, options folded."""
    folded: dict[str, Any] = dict(current) if current is not None else {}
    options: dict[str, Any] = dict(folded.get("options", {}))
    for key in _VERB_FIELDS:
        if key in patch:
            folded[key] = patch[key]
    for name, option in patch.get("options", {}).items():
        if option is None:
            options.pop(name, None)
        else:
            options[name] = option
    folded["options"] = options
    return folded


def _canonical_verb(verb: Mapping[str, Any]) -> dict[str, Any]:
    """A verb as plain data in the record's key order, options in name order."""
    return {
        "help": verb["help"],
        "wraps": verb["wraps"],
        "positional": verb["positional"],
        "lead": verb["lead"],
        "options": {
            name: _option_json(option)
            for name, option in sorted(verb["options"].items())
        },
    }


@dataclass(frozen=True)
class Observation:
    """What one version accepted, whole, and who looked: its surface resolved.

    Attributes:
        version: The version observed.
        date: The version's date, as its delta carries it.
        platforms: The platforms that read the version.
        extractor: The generation of the reader that took the reading.
        help: The tool's own description at this version.
        verbs: Every verb whole, in name order, each in `VERB_KEYS` shape
            with its options in name order; treat it as read-only.
        absent: See [livery.toolroom.Surface][].
    """

    version: str
    date: str
    platforms: tuple[str, ...]
    extractor: int
    help: str
    verbs: dict[str, dict[str, Any]]
    absent: dict[str, dict[str, tuple[str, ...]]]


@dataclass(frozen=True)
class Delta:
    """One version's arrival: its artifacts, what it overrides, and its surface.

    Attributes:
        sequence: The delta's place in the record, from 1, consecutive:
            the version line's place in the file.
        version: The version string this delta adds.
        date: When the version arrived, `YYYY-MM-DD`; empty when the
            record does not know.
        artifacts: Per host key, the artifact; the keys are the hosts
            this version has.
        layout: The version's override of the tool's layout.
        host_layouts: The version's override for one host each.
        surface: The version's reading of the command line, or `None`
            when no reading was taken; a delta carries an artifact, a
            surface, or both.
        published_at: RFC 3339 UTC timestamp when the release was
            published or admitted; empty when unknown.
        yanked: Non-empty reason string when the version has been yanked;
            empty for normal releases.
        provenance: Ingestion verification evidence recorded when the
            version was admitted; empty when unrecorded.
    """

    sequence: int
    version: str
    date: str = ""
    artifacts: dict[str, Artifact] = field(default_factory=dict)
    layout: Layout = field(default_factory=Layout)
    host_layouts: dict[str, Layout] = field(default_factory=dict)
    surface: Surface | None = None
    published_at: str = ""
    yanked: str = ""
    provenance: Mapping[str, Any] = field(default_factory=dict)

    @property
    def hosts(self) -> tuple[str, ...]:
        """The hosts this version has, the artifacts' keys."""
        return tuple(self.artifacts)


@dataclass(frozen=True)
class Record:
    """A tool across every version tracked and every host it has.

    Loading a record validates it whole; see the module docstring for
    what a load refuses.

    Attributes:
        name: The tool's name, the record file's stem and the store's
            `tools/<name>@<version>` stem.
        description: One line on what the tool is.
        kind: One of `KINDS`.
        package: What a delegated kind's installer installs, when it
            differs from the tool's name: the PyPI or npm package.
        runtime: What an `npm` tool runs on and installs through, one
            of `RUNTIMES`; empty means node. A `dotnet` tool runs on
            dotnet, and may say so.
        mode: How the tool reaches PATH once materialised, one of
            `MODES`; empty takes the kind's default.
        min_version: The floor a `system` tool must reach.
        hosts: The host keys the tool has, from `HOSTS`.
        layout: The tool's layout, the layer every host and version
            inherits.
        host_layouts: The tool's override for one host each.
        deltas: The versions, in sequence.
        prime: The oldest version the reading history reaches: no
            version below it is read, so an option present at `prime`
            claims no `since`. Empty when the history reaches as far
            back as the releases go.
        verify: Registry-side upstream verification rule (with ``method``
            in `VERIFY_METHODS` and method-specific identity fields);
            empty when undeclared.
        allowed_origins: URL prefixes (`https://...`) that every
            artifact URL for this tool must start with; empty when
            unrestricted.
        version_args: Custom arguments passed to probe a `system` tool's
            version (for example ``("-V",)``); empty defaults to
            ``("--version",)``. Allowed on `kind == "system"` only.
        argv: Default command prefix for invoking the tool when its
            executable name differs from `name`.
        extends: Base `download` tool name whose install root this
            `download` component overlays at the exact same version;
            empty for standalone tools.
    """

    name: str
    description: str = ""
    kind: str = "download"
    package: str = ""
    mode: str = ""
    min_version: str = ""
    hosts: tuple[str, ...] = ()
    layout: Layout = field(default_factory=Layout)
    host_layouts: dict[str, Layout] = field(default_factory=dict)
    deltas: tuple[Delta, ...] = ()
    prime: str = ""
    runtime: str = ""
    verify: Mapping[str, Any] = field(default_factory=dict)
    allowed_origins: tuple[str, ...] = ()
    version_args: tuple[str, ...] = ()
    argv: tuple[str, ...] = ()
    extends: str = ""

    def __post_init__(self) -> None:
        validate(self)

    @property
    def versions(self) -> tuple[str, ...]:
        """The versions tracked, in sequence."""
        return tuple(delta.version for delta in self.deltas)

    def delta_for(self, version: str) -> Delta:
        """The delta that added *version*.

        Raises:
            RecordError: when the record does not track it, naming the
                versions it does.
        """
        for delta in self.deltas:
            if delta.version == version:
                return delta
        raise RecordError(
            f"{self.name}: no version {version!r}; the record tracks"
            f" {', '.join(self.versions) or 'none'}",
            code="unknown_version",
        )

    def hosts_of(self, version: str) -> tuple[str, ...]:
        """The hosts *version* has."""
        return self.delta_for(version).hosts

    def to_json(self) -> dict[str, Any]:
        """The tool axis as a JSON object in the record's key order: the first line."""
        out: dict[str, Any] = {
            "name": self.name,
            "description": self.description,
            "kind": self.kind,
        }
        if self.extends:
            out["extends"] = self.extends
        if self.package:
            out["package"] = self.package
        if self.runtime:
            out["runtime"] = self.runtime
        if self.mode:
            out["mode"] = self.mode
        out["min_version"] = self.min_version
        if self.version_args:
            out["version_args"] = list(self.version_args)
        if self.argv:
            out["argv"] = list(self.argv)
        if self.prime:
            out["prime"] = self.prime
        out["hosts"] = list(self.hosts)
        if self.verify:
            out["verify"] = dict(self.verify)
        if self.allowed_origins:
            out["allowed_origins"] = list(self.allowed_origins)
        if self.layout.set_fields():
            out["layout"] = self.layout.to_json()
        if self.host_layouts:
            out["host_layouts"] = {k: v.to_json() for k, v in self.host_layouts.items()}
        return out

    @classmethod
    def from_json(
        cls, value: Any, deltas: tuple[Delta, ...] = (), *, where: str = "line 1"
    ) -> Record:
        """A record from the tool axis's JSON object and its *deltas*.

        Raises:
            RecordError: when the object is not a tool axis, or the
                record does not validate.
        """
        data = _object(value, _TOOL_KEYS, where=where)
        if "name" not in data:
            raise RecordError(
                f"{where}: missing required key 'name'", code="invalid_name"
            )
        raw_hosts = data.get("host_layouts", {})
        if not isinstance(raw_hosts, dict):
            raise RecordError(
                f"{where}: host_layouts is not an object", code="invalid_record"
            )
        raw_verify = data.get("verify", {})
        if not isinstance(raw_verify, dict):
            raise RecordError(
                f"{where}: verify is not an object", code="invalid_record"
            )
        raw_argv = data.get("argv")
        argv: tuple[str, ...] = ()
        if "argv" in data:
            if (
                not isinstance(raw_argv, list)
                or not raw_argv
                or not all(isinstance(item, str) and bool(item) for item in raw_argv)
            ):
                raise RecordError(
                    f"{where} argv: expected a non-empty list of non-empty strings,"
                    f" got {raw_argv!r}",
                    code="invalid_argv",
                )
            argv = tuple(raw_argv)
        return cls(
            _text(data["name"], where=f"{where} name"),
            _text(data.get("description", ""), where=f"{where} description"),
            _text(data.get("kind", "download"), where=f"{where} kind"),
            _text(data.get("package", ""), where=f"{where} package"),
            _text(data.get("mode", ""), where=f"{where} mode"),
            _text(data.get("min_version", ""), where=f"{where} min_version"),
            _texts(data.get("hosts", []), where=f"{where} hosts"),
            Layout.from_json(data.get("layout", {}), where=f"{where} layout"),
            {
                str(k): Layout.from_json(v, where=f"{where} host_layouts[{k}]")
                for k, v in raw_hosts.items()
            },
            deltas,
            _text(data.get("prime", ""), where=f"{where} prime"),
            runtime=_text(data.get("runtime", ""), where=f"{where} runtime"),
            verify=dict(raw_verify),
            allowed_origins=_texts(
                data.get("allowed_origins", []), where=f"{where} allowed_origins"
            ),
            version_args=_texts(
                data.get("version_args", []), where=f"{where} version_args"
            ),
            argv=argv,
            extends=_text(data.get("extends", ""), where=f"{where} extends"),
        )

    def lines(self) -> list[dict[str, Any]]:
        """The record as its file's lines: the axis, each version, its statements."""
        out: list[dict[str, Any]] = [self.to_json()]
        for delta in self.deltas:
            out.append(_version_line(delta))
            if delta.surface is not None:
                out.extend(_statements(delta.surface))
        return out

    @classmethod
    def parse(cls, text: str, *, where: str) -> Record:
        """A record from its file's text, one JSON object per line.

        Raises:
            RecordError: naming *where* and the line, for a line that is
                not JSON, a statement before any version line or under
                a version that was not read, an option stated twice,
                or a record that does not validate.
        """
        lines = [line for line in text.splitlines() if line.strip()]
        if not lines:
            raise RecordError(f"{where}: empty record file", code="invalid_record")
        objects: list[Any] = []
        for number, line in enumerate(lines, start=1):
            try:
                objects.append(json.loads(line))
            except json.JSONDecodeError as error:
                raise RecordError(
                    f"{where} line {number}: not JSON ({error})",
                    code="invalid_record",
                ) from None
        deltas: list[Delta] = []
        pending: _Pending | None = None
        for number, obj in enumerate(objects[1:], start=2):
            at = f"{where} line {number}"
            if not isinstance(obj, dict):
                raise RecordError(
                    f"{at}: expected a JSON object, got {type(obj).__name__}",
                    code="invalid_record",
                )
            if "version" in obj:
                if pending is not None:
                    deltas.append(pending.delta(len(deltas) + 1))
                pending = _Pending.from_json(obj, where=at)
                continue
            if "verb" not in obj:
                raise RecordError(
                    f"{at}: neither a version line nor a statement",
                    code="invalid_record",
                )
            if pending is None:
                raise RecordError(
                    f"{at}: a statement before any version line",
                    code="invalid_record",
                )
            pending.statement(obj, where=at)
        if pending is not None:
            deltas.append(pending.delta(len(deltas) + 1))
        return cls.from_json(objects[0], tuple(deltas), where=f"{where} line 1")

    @classmethod
    def load(cls, path: Path) -> Record:
        """The record in the file *path*, `records/<tool>.jsonl`.

        Raises:
            RecordError: naming the file, for a directory, a file that
                is not a record, a record named other than its file, or
                one that does not validate.
        """
        if path.is_dir():
            raise RecordError(
                f"{path}: a directory, not a record file; a record is"
                f" `<tool>{RECORD_SUFFIX}`",
                code="invalid_record",
            )
        if not path.is_file():
            raise RecordError(f"{path}: no such record", code="invalid_record")
        record = cls.parse(path.read_text("utf-8"), where=path.name)
        stem = path.name.removesuffix(RECORD_SUFFIX)
        if record.name != stem:
            raise RecordError(
                f"{path.name}: the record is named {record.name!r}, its file {stem!r}",
                code="invalid_name",
            )
        return record

    def save(self, directory: Path) -> None:
        """Write the record as `<name>.jsonl` under *directory*, one object per line."""
        directory.mkdir(parents=True, exist_ok=True)
        text = "".join(_line(obj) for obj in self.lines())
        (directory / f"{self.name}{RECORD_SUFFIX}").write_text(text, encoding="utf-8")


def records_in(directory: Path) -> list[Path]:
    """The record files under *directory*, by name; empty when it is not one."""
    if not directory.is_dir():
        return []
    return sorted(
        path
        for path in directory.iterdir()
        if path.suffix == RECORD_SUFFIX and path.is_file()
    )


def _line(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False) + "\n"


def _version_line(delta: Delta) -> dict[str, Any]:
    """A delta as its version line, keys in the record's order."""
    out: dict[str, Any] = {
        "version": delta.version,
        "date": delta.date,
    }
    if delta.published_at:
        out["published_at"] = delta.published_at
    if delta.yanked:
        out["yanked"] = delta.yanked
    if delta.provenance:
        out["provenance"] = dict(delta.provenance)
    out["artifacts"] = {k: v.to_json() for k, v in delta.artifacts.items()}
    if delta.layout.set_fields():
        out["layout"] = delta.layout.to_json()
    if delta.host_layouts:
        out["host_layouts"] = {k: v.to_json() for k, v in delta.host_layouts.items()}
    if delta.surface is not None:
        read: dict[str, Any] = {
            "platforms": list(delta.surface.platforms),
            "extractor": delta.surface.extractor,
        }
        if delta.surface.help is not None:
            read["help"] = delta.surface.help
        out["read"] = read
    return out


def _statements(surface: Surface) -> list[dict[str, Any]]:
    """A surface as its statement lines: verbs and options in name order."""
    out: list[dict[str, Any]] = []
    for name, patch in sorted(surface.verbs.items()):
        if patch is None:
            out.append({"verb": name, "gone": True})
            continue
        fields = {key: patch[key] for key in _VERB_FIELDS if key in patch}
        if fields:
            out.append({"verb": name, **fields})
        for option, value in sorted(patch.get("options", {}).items()):
            if value is None:
                out.append({"verb": name, "option": option, "gone": True})
            else:
                out.append({"verb": name, "option": option, **_option_json(value)})
    for verb, options in sorted(surface.absent.items()):
        for option, who in sorted(options.items()):
            line: dict[str, Any] = {"verb": verb}
            if option:
                line["option"] = option
            line["absent"] = list(who)
            out.append(line)
    return out


def _option_json(option: Mapping[str, Any]) -> dict[str, Any]:
    """Canonical option object in `OPTION_KEYS` order with empty defaults omitted."""
    out: dict[str, Any] = {
        "flags": list(option["flags"]),
    }
    if negation := option.get("negation", ""):
        out["negation"] = negation
    if help_text := option.get("help", ""):
        out["help"] = help_text
    out["type"] = option.get("type", "str")
    if option.get("default") is not None:
        out["default"] = option["default"]
    if choices := option.get("choices", ()):
        out["choices"] = list(choices)
    if option.get("optional_value", False):
        out["optional_value"] = True
    return out


class _Pending:
    """A version line and the statements read under it so far."""

    def __init__(
        self,
        version: str,
        date: str,
        artifacts: dict[str, Artifact],
        layout: Layout,
        host_layouts: dict[str, Layout],
        read: tuple[tuple[str, ...], int, str | None] | None,
        published_at: str = "",
        yanked: str = "",
        provenance: Mapping[str, Any] | None = None,
    ) -> None:
        self.version = version
        self.date = date
        self.artifacts = artifacts
        self.layout = layout
        self.host_layouts = host_layouts
        self.read = read
        self.published_at = published_at
        self.yanked = yanked
        self.provenance: dict[str, Any] = dict(provenance) if provenance else {}
        self.verbs: dict[str, dict[str, Any] | None] = {}
        self.absent: dict[str, dict[str, tuple[str, ...]]] = {}

    @classmethod
    def from_json(cls, data: dict[str, Any], *, where: str) -> _Pending:
        data = _object(data, _VERSION_KEYS, where=where)
        raw_artifacts = data.get("artifacts", {})
        if not isinstance(raw_artifacts, dict):
            raise RecordError(
                f"{where}: artifacts is not an object", code="invalid_record"
            )
        raw_hosts = data.get("host_layouts", {})
        if not isinstance(raw_hosts, dict):
            raise RecordError(
                f"{where}: host_layouts is not an object", code="invalid_record"
            )
        raw_prov = data.get("provenance", {})
        if not isinstance(raw_prov, dict):
            raise RecordError(
                f"{where}: provenance is not an object", code="invalid_record"
            )
        read: tuple[tuple[str, ...], int, str | None] | None = None
        if "read" in data:
            raw = _object(data["read"], _READ_KEYS, where=f"{where} read")
            for required in ("platforms", "extractor"):
                if required not in raw:
                    raise RecordError(
                        f"{where} read: missing required key {required!r}",
                        code="invalid_record",
                    )
            extractor = raw["extractor"]
            if (
                not isinstance(extractor, int)
                or isinstance(extractor, bool)
                or extractor < 1
            ):
                raise RecordError(
                    f"{where} read: extractor must be a positive integer,"
                    f" got {extractor!r}",
                    code="invalid_surface",
                )
            read = (
                _texts(raw["platforms"], where=f"{where} read platforms"),
                extractor,
                _text(raw["help"], where=f"{where} read help")
                if "help" in raw
                else None,
            )
        return cls(
            _text(data["version"], where=f"{where} version"),
            _text(data.get("date", ""), where=f"{where} date"),
            {
                str(k): Artifact.from_json(v, where=f"{where} artifacts[{k}]")
                for k, v in raw_artifacts.items()
            },
            Layout.from_json(data.get("layout", {}), where=f"{where} layout"),
            {
                str(k): Layout.from_json(v, where=f"{where} host_layouts[{k}]")
                for k, v in raw_hosts.items()
            },
            read,
            published_at=_text(
                data.get("published_at", ""), where=f"{where} published_at"
            ),
            yanked=_text(data.get("yanked", ""), where=f"{where} yanked"),
            provenance=dict(raw_prov),
        )

    def statement(self, data: dict[str, Any], *, where: str) -> None:
        """Fold one statement line in.

        Raises:
            RecordError: for a statement under a version that was not
                read, one off its shape, or an option stated twice.
        """
        if self.read is None:
            raise RecordError(
                f"{where}: a statement under version {self.version},"
                " which was not read",
                code="invalid_record",
            )
        data = _object(data, _STATEMENT_KEYS, where=where)
        verb = _text(data["verb"], where=f"{where} verb")
        option = (
            _text(data["option"], where=f"{where} option") if "option" in data else None
        )
        if "absent" in data:
            extra = sorted(set(data) - {"verb", "option", "absent"})
            if extra:
                raise RecordError(
                    f"{where}: an absence carries no {', '.join(extra)}",
                    code="invalid_surface",
                )
            who = _texts(data["absent"], where=f"{where} absent")
            slot = self.absent.setdefault(verb, {})
            if (option or "") in slot:
                raise RecordError(
                    f"{where}: an absence stated twice", code="duplicate_entry"
                )
            slot[option or ""] = who
            return
        if data.get("gone") is True:
            extra = sorted(set(data) - {"verb", "option", "gone"})
            if extra:
                raise RecordError(
                    f"{where}: a withdrawal carries no {', '.join(extra)}",
                    code="invalid_surface",
                )
            if option is None:
                if verb in self.verbs:
                    raise RecordError(
                        f"{where}: verb {verb!r} stated twice",
                        code="duplicate_entry",
                    )
                self.verbs[verb] = None
                return
            self._option(verb, option, None, where=where)
            return
        if "gone" in data:
            raise RecordError(
                f"{where}: gone must be true, got {data['gone']!r}",
                code="invalid_surface",
            )
        if option is None:
            fields = {key: data[key] for key in _VERB_FIELDS if key in data}
            extra = sorted(set(data) - {"verb", *_VERB_FIELDS})
            if extra:
                raise RecordError(
                    f"{where}: a verb line carries no {', '.join(extra)}",
                    code="invalid_surface",
                )
            if not fields:
                raise RecordError(
                    f"{where}: a verb line sets nothing", code="invalid_surface"
                )
            patch = self._patch(verb, where=where)
            for key in fields:
                if key in patch:
                    raise RecordError(
                        f"{where}: {key} of verb {verb!r} stated twice",
                        code="duplicate_entry",
                    )
            patch.update(fields)
            return
        extra = sorted(set(data) - {"verb", "option", *OPTION_KEYS})
        if extra:
            raise RecordError(
                f"{where}: an option line carries no {', '.join(extra)}",
                code="invalid_surface",
            )
        if "flags" not in data:
            raise RecordError(
                f"{where}: option {option!r} carries no flags",
                code="invalid_surface",
            )
        value = {key: data[key] for key in OPTION_KEYS if key in data}
        fault = _option_fault(value)
        if fault:
            joint = " " if fault.startswith("carries") else ": "
            raise RecordError(
                f"{where}: option {option!r}{joint}{fault}",
                code="invalid_surface",
            )
        self._option(verb, option, _option_json(value), where=where)

    def _patch(self, verb: str, *, where: str) -> dict[str, Any]:
        patch = self.verbs.get(verb)
        if verb in self.verbs and patch is None:
            raise RecordError(
                f"{where}: verb {verb!r} was withdrawn above",
                code="invalid_surface",
            )
        if patch is None:
            patch = {"options": {}}
            self.verbs[verb] = patch
        return patch

    def _option(
        self, verb: str, option: str, value: dict[str, Any] | None, *, where: str
    ) -> None:
        if not _OPTION_NAME_RE.match(option):
            raise RecordError(
                f"{where}: option {option!r}: invalid option name;"
                f" expected pattern {_OPTION_NAME_RE.pattern!r}",
                code="invalid_surface",
            )
        patch = self._patch(verb, where=where)
        if option in patch["options"]:
            raise RecordError(
                f"{where}: option {option!r} of verb {verb!r} stated twice",
                code="duplicate_entry",
            )
        patch["options"][option] = value

    def delta(self, sequence: int) -> Delta:
        surface: Surface | None = None
        if self.read is not None:
            platforms, extractor, help_ = self.read
            verbs: dict[str, dict[str, Any] | None] = {}
            for name, patch in self.verbs.items():
                if patch is None:
                    verbs[name] = None
                    continue
                trimmed = {k: v for k, v in patch.items() if k != "options"}
                if patch["options"]:
                    trimmed["options"] = patch["options"]
                verbs[name] = trimmed
            surface = Surface(platforms, extractor, help_, verbs, self.absent)
        return Delta(
            sequence,
            self.version,
            self.date,
            self.artifacts,
            self.layout,
            self.host_layouts,
            surface,
            published_at=self.published_at,
            yanked=self.yanked,
            provenance=self.provenance,
        )


def _layers(record: Record, delta: Delta, host: str) -> tuple[tuple[str, Layout], ...]:
    """The four layers for *host* at *delta*, least specific first, each named."""
    return (
        ("the tool's layout", record.layout),
        (f"the tool's {host} layout", record.host_layouts.get(host, Layout())),
        (f"version {delta.version}'s layout", delta.layout),
        (
            f"version {delta.version}'s {host} layout",
            delta.host_layouts.get(host, Layout()),
        ),
    )


def _resolve_fields(
    record: Record, delta: Delta, host: str
) -> tuple[dict[str, Any], list[str]]:
    """Every layout field resolved for *host* at *delta*, and the refusals met.

    Returns the values and the restating overrides found: an override
    whose value is what the layers below already resolve to.
    """
    values = dict(_BUILTIN)
    restated: list[str] = []
    for name, layer in _layers(record, delta, host):
        for key in layer.set_fields():
            value = getattr(layer, key)
            plain = dict(value) if isinstance(value, Mapping) else value
            if plain == values[key]:
                restated.append(f"{name} restates {key} as it inherits it")
            values[key] = plain
    return values, restated


def resolve(record: Record, version: str, host: str) -> Deployment:
    """The complete deployment of *version* on *host*, through the four layers.

    Raises:
        RecordError: when the record does not track *version*, or
            *version* has no *host*, naming what it does have.
    """
    delta = record.delta_for(version)
    if host not in delta.artifacts:
        raise RecordError(
            f"{record.name} {version}: no host {host}; the version has"
            f" {', '.join(delta.hosts) or 'none'}",
            code="invalid_host",
        )
    values, _ = _resolve_fields(record, delta, host)
    artifact = delta.artifacts[host]
    resolved_comps = tuple(
        Component(c.url, c.sha256, c.root.replace(VERSION_VAR, version))
        for c in artifact.components
    )
    resolved_sha = (
        components_digest(resolved_comps) if resolved_comps else artifact.sha256
    )
    return Deployment(
        artifact.url,
        resolved_sha,
        str(values["root"]).replace(VERSION_VAR, version),
        str(values["file"]),
        str(values["format"]),
        tuple(values["entry_points"]),
        tuple(values["paths"]),
        dict(values["env"]),
        dict(values["shims"]),
        tuple(values["exclude"]),
        rename=dict(values["rename"]),
        executables=tuple(values["executables"]),
        components=resolved_comps,
        libc=artifact.libc,
        min_glibc=artifact.min_glibc,
    )


def observations(record: Record) -> tuple[Observation, ...]:
    """Every version's whole surface, in sequence, resolved through inheritance.

    A version whose delta carries no surface is left out: nothing was
    read for it, and inheriting a reading would claim one.
    """
    out: list[Observation] = []
    help_ = ""
    verbs: dict[str, dict[str, Any]] = {}
    for delta in record.deltas:
        surface = delta.surface
        if surface is None:
            continue
        if surface.help is not None:
            help_ = surface.help
        for name, patch in surface.verbs.items():
            if patch is None:
                verbs.pop(name, None)
            else:
                verbs[name] = _canonical_verb(_applied(verbs.get(name), patch))
        out.append(
            Observation(
                delta.version,
                delta.date,
                surface.platforms,
                surface.extractor,
                help_,
                {name: verbs[name] for name in sorted(verbs)},
                {
                    verb: {option: tuple(who) for option, who in options.items()}
                    for verb, options in surface.absent.items()
                },
            )
        )
    return tuple(out)


def surface_at(record: Record, version: str) -> Observation | None:
    """The whole surface of *version*, or `None` when no reading was taken for it.

    Raises:
        RecordError: when the record does not track *version*, naming
            the versions it does.
    """
    record.delta_for(version)
    for observation in observations(record):
        if observation.version == version:
            return observation
    return None


def validate(record: Record) -> None:
    """Refuse a record that breaks a rule; every host of every version resolves.

    Raises:
        RecordError: naming the first rule broken.
    """
    where = record.name
    if not record.name:
        raise RecordError("a record needs a name", code="invalid_name")
    if record.kind not in KINDS:
        raise RecordError(
            f"{where}: kind {record.kind!r} is not one of {', '.join(KINDS)}",
            code="invalid_kind",
        )
    if record.mode and record.mode not in MODES:
        raise RecordError(
            f"{where}: mode {record.mode!r} is not one of {', '.join(MODES)}",
            code="invalid_mode",
        )
    if record.extends:
        if record.kind != "download":
            raise RecordError(
                f"{where}: extends is allowed only on kind 'download',"
                f" got {record.kind!r}",
                code="invalid_extends",
            )
        if not _EXTENDS_NAME_RE.match(record.extends) or record.extends == record.name:
            raise RecordError(
                f"{where}: extends {record.extends!r} must name a distinct"
                " valid tool identifier",
                code="invalid_extends",
            )
        if record.mode and record.mode != "none":
            raise RecordError(
                f"{where}: an extends overlay takes mode 'none' (or omits mode),"
                f" got {record.mode!r}",
                code="invalid_extends",
            )
    if record.version_args:
        if record.kind != "system":
            raise RecordError(
                f"{where}: version_args is allowed only on kind 'system',"
                f" got {record.kind!r}",
                code="invalid_version_args",
            )
        if any(not arg for arg in record.version_args):
            raise RecordError(
                f"{where}: version_args entries must be non-empty strings,"
                f" got {list(record.version_args)!r}",
                code="invalid_version_args",
            )
    if record.argv and any(
        not isinstance(item, str) or not item for item in record.argv
    ):
        raise RecordError(
            f"{where}: argv entries must be non-empty strings,"
            f" got {list(record.argv)!r}",
            code="invalid_argv",
        )
    if record.runtime and record.runtime not in RUNTIMES:
        raise RecordError(
            f"{where}: runtime {record.runtime!r} is not one of {', '.join(RUNTIMES)}",
            code="invalid_runtime",
        )
    if record.runtime and record.kind not in ("npm", "dotnet"):
        raise RecordError(
            f"{where}: a runtime is named by an npm or a dotnet record; this one is"
            f" {record.kind!r}",
            code="invalid_runtime",
        )
    if record.kind == "npm" and record.runtime not in ("", "node", "bun"):
        raise RecordError(
            f"{where}: an npm record runs on node or bun, not {record.runtime!r}",
            code="invalid_runtime",
        )
    if record.kind == "dotnet" and record.runtime not in ("", "dotnet"):
        raise RecordError(
            f"{where}: a dotnet record runs on dotnet, not {record.runtime!r}",
            code="invalid_runtime",
        )
    for host in record.hosts:
        if host not in HOSTS:
            raise RecordError(
                f"{where}: host {host!r} is not one of {', '.join(HOSTS)}",
                code="invalid_host",
            )
    if len(set(record.hosts)) != len(record.hosts):
        raise RecordError(f"{where}: a host is listed twice", code="duplicate_entry")
    for host in record.host_layouts:
        if host not in record.hosts:
            raise RecordError(
                f"{where}: the tool's {host} layout names a host the record"
                f" lacks; it has {', '.join(record.hosts) or 'none'}. List {host}"
                " in the record's `hosts` first, and `toolroom.artifacts` records"
                " its artifact",
                code="invalid_host",
            )
    if record.verify:
        method = record.verify.get("method")
        if not isinstance(method, str) or method not in VERIFY_METHODS:
            raise RecordError(
                f"{where}: verify method {method!r} is not one of"
                f" {', '.join(VERIFY_METHODS)}",
                code="invalid_verify",
            )
    for origin in record.allowed_origins:
        fault = _origin_fault(origin)
        if fault:
            raise RecordError(
                f"{where}: allowed_origins entry {origin!r} {fault}",
                code="invalid_origin",
            )
    seen: set[str] = set()
    help_: str | None = None
    verbs: dict[str, dict[str, Any]] = {}
    for index, delta in enumerate(record.deltas, start=1):
        at = f"{where} version {delta.version}"
        if delta.sequence != index:
            raise RecordError(
                f"{at}: out of sequence; expected {index}, the versions run"
                " consecutively from 1",
                code="invalid_record",
            )
        if delta.version in seen:
            raise RecordError(
                f"{at}: version {delta.version} was added before",
                code="duplicate_entry",
            )
        seen.add(delta.version)
        if delta.published_at:
            _validate_timestamp(delta.published_at, where=f"{at} published_at")
        if delta.provenance:
            prov_method = delta.provenance.get("method")
            if prov_method is not None and (
                not isinstance(prov_method, str) or prov_method not in VERIFY_METHODS
            ):
                raise RecordError(
                    f"{at}: provenance method {prov_method!r} is not one of"
                    f" {', '.join(VERIFY_METHODS)}",
                    code="invalid_verify",
                )
        for host, artifact in delta.artifacts.items():
            if host not in record.hosts:
                raise RecordError(
                    f"{at}: an artifact for {host}, a host the record lacks; it"
                    f" has {', '.join(record.hosts) or 'none'}",
                    code="invalid_host",
                )
            if artifact.libc or artifact.min_glibc:
                if not host.startswith("linux-"):
                    raise RecordError(
                        f"{at} {host}: libc/min_glibc is only valid on Linux hosts,"
                        f" got libc={artifact.libc!r},"
                        f" min_glibc={artifact.min_glibc!r}",
                        code="invalid_abi",
                    )
                if host.endswith("-musl") and artifact.libc == "glibc":
                    raise RecordError(
                        f"{at} {host}: musl host cannot carry libc='glibc' artifact",
                        code="invalid_abi",
                    )
                if not host.endswith("-musl") and artifact.libc == "musl":
                    raise RecordError(
                        f"{at} {host}: glibc host cannot carry libc='musl' artifact",
                        code="invalid_abi",
                    )
            if record.allowed_origins:
                for candidate_url in artifact.urls:
                    if not any(
                        origin_matches(candidate_url, origin)
                        for origin in record.allowed_origins
                    ):
                        raise RecordError(
                            f"{at} {host}: url {candidate_url!r} is outside"
                            " allowed_origins"
                            f" ({', '.join(record.allowed_origins)})",
                            code="invalid_origin",
                        )
        for host in delta.host_layouts:
            if host not in delta.artifacts:
                raise RecordError(
                    f"{at}: a {host} layout for a host the version lacks; it has"
                    f" {', '.join(delta.hosts) or 'none'}",
                    code="invalid_host",
                )
        if delta.layout.set_fields() and not delta.artifacts:
            raise RecordError(
                f"{at}: a layout for a version with no host", code="invalid_record"
            )
        if not delta.artifacts and delta.surface is None:
            raise RecordError(
                f"{at}: a version with neither an artifact nor a surface",
                code="invalid_record",
            )
        for host in delta.hosts:
            values, restated = _resolve_fields(record, delta, host)
            if restated:
                raise RecordError(
                    f"{at} {host}: {restated[0]}", code="invalid_deployment"
                )
            missing = _incomplete(
                record,
                values,
                delta.artifacts[host].url,
                version=delta.version,
                components=delta.artifacts[host].components,
            )
            if missing:
                raise RecordError(
                    f"{at} {host}: resolves incomplete, {missing}; every host of"
                    " every version must resolve to a whole deployment",
                    code="invalid_deployment",
                )
        if delta.surface is not None:
            if record.prime and version_key(delta.version) < version_key(record.prime):
                raise RecordError(
                    f"{at}: read below prime {record.prime}; the history reaches"
                    " no further back",
                    code="invalid_surface",
                )
            help_ = _validate_surface(delta.surface, help_, verbs, at=f"{at} read")
    # A tool-level layout that no version and host ever reads is not a
    # restatement, so a tool with no version is validated on its own.
    if not record.deltas:
        _, restated = _resolve_fields(
            record, Delta(1, "-"), record.hosts[0] if record.hosts else "-"
        )
        if restated:
            raise RecordError(f"{where}: {restated[0]}", code="invalid_deployment")


def _validate_surface(
    surface: Surface, help_: str | None, verbs: dict[str, dict[str, Any]], *, at: str
) -> str:
    """Refuse a surface that breaks a rule, and fold it into the inherited state.

    *help_* is the description inherited so far, `None` before any
    surface, and *verbs* the verbs inherited so far, rewritten in place.
    Returns the description after this surface.
    """
    if not surface.platforms:
        raise RecordError(f"{at}: no platform read it", code="invalid_surface")
    for surf_plat in surface.platforms:
        if surf_plat not in SURFACE_PLATFORMS:
            raise RecordError(
                f"{at}: platform {surf_plat!r} is not one of"
                f" {', '.join(SURFACE_PLATFORMS)}",
                code="invalid_surface",
            )
    if len(set(surface.platforms)) != len(surface.platforms):
        raise RecordError(f"{at}: a platform is listed twice", code="duplicate_entry")
    if surface.extractor < 1:
        raise RecordError(
            f"{at}: extractor is not a positive integer", code="invalid_surface"
        )
    if surface.help is None and help_ is None:
        raise RecordError(
            f"{at}: the record's first surface names no help",
            code="invalid_surface",
        )
    if surface.help is not None and surface.help == help_:
        raise RecordError(
            f"{at}: restates help as it inherits it", code="invalid_surface"
        )
    for name, patch in surface.verbs.items():
        current = verbs.get(name)
        if patch is None:
            if current is None:
                raise RecordError(
                    f"{at}: withdraws verb {name!r}, which no earlier version has",
                    code="invalid_surface",
                )
            del verbs[name]
            continue
        fault = _patch_fault(patch)
        if fault:
            raise RecordError(f"{at} verb {name!r}: {fault}", code="invalid_surface")
        if current is not None:
            for key in _VERB_FIELDS:
                if key in patch and patch[key] == current[key]:
                    raise RecordError(
                        f"{at}: restates {key} of verb {name!r} as it inherits it",
                        code="invalid_surface",
                    )
        for option, value in patch.get("options", {}).items():
            held = None if current is None else current["options"].get(option)
            if value is None and held is None:
                raise RecordError(
                    f"{at}: withdraws option {option!r} of verb {name!r}, which the"
                    " version lacks",
                    code="invalid_surface",
                )
            if (
                value is not None
                and held is not None
                and _option_json(value) == _option_json(held)
            ):
                raise RecordError(
                    f"{at}: restates option {option!r} of verb {name!r} as it"
                    " inherits it",
                    code="invalid_surface",
                )
        folded = _applied(current, patch)
        fault = _verb_fault(folded)
        if fault:
            raise RecordError(f"{at} verb {name!r}: {fault}", code="invalid_surface")
        verbs[name] = _canonical_verb(folded)
    for verb_name, options in surface.absent.items():
        if verb_name not in verbs:
            raise RecordError(
                f"{at}: absent names verb {verb_name!r}, which the version lacks",
                code="invalid_surface",
            )
        for option, who in options.items():
            if option and option not in verbs[verb_name]["options"]:
                raise RecordError(
                    f"{at}: absent names option {option!r} of verb {verb_name!r},"
                    " which the version lacks",
                    code="invalid_surface",
                )
            if not who:
                raise RecordError(
                    f"{at}: absent names no platform for {verb_name!r} {option!r}",
                    code="invalid_surface",
                )
            for surf_plat in who:
                if surf_plat not in surface.platforms:
                    raise RecordError(
                        f"{at}: absent names {surf_plat}, which did not read the"
                        f" version; it was read on {', '.join(surface.platforms)}",
                        code="invalid_surface",
                    )
    return surface.help if surface.help is not None else str(help_)


def artifact_format(url: str) -> str:
    """What the artifact at *url* is by its suffix: `zip`, `tar`, or `file`."""
    name = url.rsplit("/", 1)[-1].lower()
    if name.endswith(".zip"):
        return "zip"
    if name.endswith(TAR_SUFFIXES):
        return "tar"
    return "file"


TAR_SUFFIXES = (".tar.gz", ".tgz", ".tar.xz", ".tar.bz2", ".tar.zst", ".tzst")
"""The suffixes of the tar archives the store unpacks."""

ARCHIVE_SUFFIXES = (*TAR_SUFFIXES, ".zip")
"""The suffixes of every archive the store unpacks."""


def _validate_timestamp(value: str, *, where: str) -> None:
    """Validate an exact 20-byte ASCII RFC 3339 UTC ``Z`` timestamp."""
    if (
        not isinstance(value, str)
        or len(value) != 20
        or _UTC_Z_RE.fullmatch(value) is None
    ):
        raise RecordError(
            f"{where}: timestamp {value!r} must be exact 20-byte ASCII"
            " YYYY-MM-DDTHH:MM:SSZ",
            code="invalid_timestamp",
        )
    try:
        datetime.fromisoformat(value[:-1] + "+00:00")
    except ValueError as error:
        raise RecordError(
            f"{where}: invalid timestamp {value!r}: {error}",
            code="invalid_timestamp",
        ) from None


def _origin_fault(origin: str) -> str:
    """Return a fault string when *origin* is not a valid ``https://`` prefix."""
    if not origin.startswith("https://"):
        return "must start with https://"
    parsed = urlsplit(origin)
    if not parsed.netloc or parsed.username is not None or parsed.password is not None:
        return "must name an https:// host with no credentials"
    if parsed.query or parsed.fragment:
        return "must not include a query or fragment"
    return ""


def origin_matches(url: str, origin: str) -> bool:
    """Whether *url* falls within *origin* on an exact origin and path boundary.

    Both *url* and *origin* must use ``https://`` with no userinfo,
    matching host/port (case-insensitively), and *url*'s normalised path
    must fall under *origin*'s path on a ``/`` boundary (so
    ``https://example.test`` never admits ``https://example.test.evil.example/``
    and ``https://github.com/acme/demo`` never admits
    ``https://github.com/acme/demo-evil/``).
    """
    u = urlsplit(url)
    o = urlsplit(origin)
    if (
        u.scheme != "https"
        or o.scheme != "https"
        or not u.netloc
        or not o.netloc
        or u.username is not None
        or u.password is not None
        or o.username is not None
        or o.password is not None
    ):
        return False
    if u.netloc.lower() != o.netloc.lower():
        return False
    raw_u_path = u.path or "/"
    u_path = posixpath.normpath(raw_u_path)
    if raw_u_path.endswith("/") and not u_path.endswith("/"):
        u_path += "/"
    o_path = o.path or "/"
    if o_path == "/":
        return True
    if o_path.endswith("/"):
        return u_path.startswith(o_path)
    return u_path == o_path or u_path.startswith(o_path + "/")


def _relative_path_fault(path: str, *, allow_dot: bool = False) -> str:
    """Return a fault string if *path* is empty, absolute, or traverses upward."""
    if not path:
        return "empty path"
    if "\x00" in path:
        return f"invalid relative path {path!r}"
    if allow_dot and path == ".":
        return ""
    if path.startswith(("/", "\\")) or (len(path) >= 2 and path[1] == ":"):
        return f"absolute path {path!r}"
    parts = path.replace("\\", "/").split("/")
    if any(part in ("", ".", "..") for part in parts):
        return f"invalid relative path {path!r}"
    return ""


def _deployment_layout_fault(
    *,
    root: str,
    file: str,
    paths: tuple[str, ...],
    entry_points: tuple[str, ...],
    env: Mapping[str, str],
    shims: Mapping[str, str],
    rename: Mapping[str, str],
    executables: tuple[str, ...] = (),
    components: tuple[Component, ...] = (),
) -> str:
    """Return the first layout containment or env-key fault, or empty when safe."""
    if root:
        fault = _relative_path_fault(root)
        if fault:
            return f"root: {fault}"
    for idx, comp in enumerate(components):
        if comp.root:
            fault = _relative_path_fault(comp.root)
            if fault:
                return f"components[{idx}].root: {fault}"
    if file:
        fault = _relative_path_fault(file)
        if fault:
            return f"file: {fault}"
    for path in paths:
        fault = _relative_path_fault(path, allow_dot=True)
        if fault:
            return f"paths: {fault}"
    for entry in entry_points:
        fault = _relative_path_fault(entry)
        if fault:
            return f"entry_points: {fault}"
    entry_set = set(entry_points)
    for exe in executables:
        fault = _relative_path_fault(exe)
        if fault:
            return f"executables: {fault}"
        if exe in entry_set:
            return f"executables: {exe!r} is already declared in entry_points"
    for key in env:
        if not _ENV_KEY.match(key):
            return f"env key {key!r} is not a valid shell identifier"
    for link_name, target_name in shims.items():
        for label, item in (("link", link_name), ("target", target_name)):
            fault = _relative_path_fault(item)
            if fault:
                return f"shims {label}: {fault}"
    for src, dst in rename.items():
        for label, item in (("source", src), ("destination", dst)):
            fault = _relative_path_fault(item)
            if fault:
                return f"rename {label}: {fault}"
    return ""


def _incomplete(
    record: Record,
    values: Mapping[str, Any],
    url: str = "",
    *,
    version: str = "",
    components: tuple[Component, ...] = (),
) -> str:
    """What a resolved layout still lacks, or empty when it is whole.

    *url* is the host's artifact, which decides whether a download
    lands an archive or one bare file when the layout's `format` does
    not say.
    """
    resolved_root = (
        str(values["root"]).replace(VERSION_VAR, version)
        if version
        else str(values["root"])
    )
    resolved_comps = tuple(
        Component(
            c.url,
            c.sha256,
            c.root.replace(VERSION_VAR, version) if version else c.root,
        )
        for c in components
    )
    fault = _deployment_layout_fault(
        root=resolved_root,
        file=str(values["file"]),
        paths=tuple(values["paths"]),
        entry_points=tuple(values["entry_points"]),
        executables=tuple(values["executables"]),
        components=resolved_comps,
        env=values["env"],
        shims=values["shims"],
        rename=values["rename"],
    )
    if fault:
        return fault
    if record.kind != "download":
        return "" if values["paths"] else "paths is empty"
    if resolved_comps:
        if values["file"] or values["format"] == "file":
            return "a multi-component download unpacks archives, not a bare file"
        for comp in resolved_comps:
            comp_form = str(values["format"] or artifact_format(comp.url))
            if comp_form not in ("zip", "tar"):
                return f"component {comp.url!r} is not a zip or tar archive"
    form = str(values["format"] or artifact_format(url))
    if form not in FORMATS:
        return f"format {form!r} is not one of {', '.join(FORMATS)}"
    exposes = bool(values["paths"] or values["entry_points"])
    named = any(PACKAGE_VAR in value for value in values["env"].values())
    if record.extends:
        if exposes or named:
            return (
                "an extends overlay merges into its base tool and cannot"
                " declare paths, entry_points, or $package env values"
            )
    elif not exposes and not named:
        return (
            "nothing reaches it: no paths, no entry point, and no env value"
            f" under {PACKAGE_VAR}"
        )
    # What goes on PATH is declared, never discovered: a path directory
    # comes with the entry points in it, and an entry point with a
    # directory to be found in.
    if values["paths"] and not values["entry_points"]:
        return "no entry point is declared"
    if values["entry_points"] and not values["paths"]:
        return "an entry point is declared with no paths to find it on"
    if form == "file":
        if not values["file"]:
            return "a bare download names no file"
        # One file lands, so at most one entry point exists: that file.
        entries = tuple(values["entry_points"])
        if entries and entries != (values["file"],):
            return (
                f"a bare download's entry points are its file {values['file']!r}"
                f" alone, not {', '.join(entries)}"
            )
    return ""


_PATCHLEVEL = re.compile(r"p(\d+)$")


def version_key(version: str, date: str = "") -> tuple[tuple[int, ...], int, str]:
    """How versions order: the numeric run, OpenSSH's patchlevel, then the date.

    `version_tuple` reads two builds of one base as equal and leaves the
    tie to the caller; the patchlevel places `9.9p2` after `9.9p1`, and
    the date breaks what remains. A record's deltas run in this order.
    """
    match = _PATCHLEVEL.search(version)
    return version_tuple(version), int(match[1]) if match else 0, date


_GLIBC_VERSION_RE = re.compile(r"(\d+\.\d+(?:\.\d+)?)")


def glibc_version(*, loader_runner: Callable[[str], str] | None = None) -> str:
    """Detect the running Linux host's glibc version (e.g. ``"2.39"``), or ``""``.

    Reads ``os.confstr("CS_GNU_LIBC_VERSION")`` first on Linux, falling back
    to executing the architectural dynamic loader with ``--version`` (using
    *loader_runner* when supplied for testing). Returns ``""`` on non-Linux
    or musl-only hosts.
    """
    if loader_runner is None:
        if not sys.platform.startswith("linux"):
            return ""
        confstr = getattr(os, "confstr", None)
        if confstr is not None:
            try:
                raw = confstr("CS_GNU_LIBC_VERSION")
            except (OSError, ValueError):
                raw = None
            if isinstance(raw, str):
                match = _GLIBC_VERSION_RE.search(raw)
                if match is not None:
                    return match.group(1)
    machines = {
        "amd64": "x64",
        "x86_64": "x64",
        "x64": "x64",
        "arm64": "arm64",
        "aarch64": "arm64",
    }
    arch = machines.get(platform.machine().lower(), "")
    loaders = GLIBC_LOADERS.get(arch, ())
    if loader_runner is not None:
        for loader in loaders:
            output = loader_runner(loader)
            match = _GLIBC_VERSION_RE.search(output)
            if match is not None:
                return match.group(1)
        return ""
    for loader in loaders:
        if not Path(loader).exists():
            continue
        try:
            proc = subprocess.run(
                [loader, "--version"],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=2.0,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            continue
        match = _GLIBC_VERSION_RE.search(proc.stdout or proc.stderr or "")
        if match is not None:
            return match.group(1)
    return ""


def host_key(
    system: str | None = None,
    machine: str | None = None,
    *,
    host: str = "",
    environ: Mapping[str, str] | None = None,
    libc: str = "",
    loader_exists: Callable[[str], bool] | None = None,
) -> str:
    """The host key for this machine, or for a synthetic `(system, machine)` pair.

    Precedence when probing the current machine (`system` and `machine` omitted):
    explicit *host*, then ``TOOLROOM_HOST`` from *environ* (or ``os.environ``),
    then OS/architecture detection. On Linux, architectural glibc dynamic
    loaders are probed so a static-musl binary detects glibc hosts accurately.

    Raises:
        RecordError: for a host, platform, architecture, or libc no record can name.
    """
    if host:
        if host not in HOSTS:
            raise RecordError(
                f"unknown host {host!r}; supported hosts are {', '.join(HOSTS)}",
                code="invalid_host",
            )
        return host
    live_probe = False
    if system is None and machine is None:
        env = os.environ if environ is None else environ
        override = env.get("TOOLROOM_HOST", "").strip()
        if override:
            if override not in HOSTS:
                raise RecordError(
                    f"TOOLROOM_HOST={override!r} is not one of {', '.join(HOSTS)}",
                    code="invalid_host",
                )
            return override
        system = platform.system()
        machine = platform.machine()
        live_probe = sys.platform.startswith("linux")
    elif system is None or machine is None:
        raise RecordError(
            "host_key requires both system and machine, or neither to probe this host",
            code="invalid_host",
        )
    systems = {"Windows": "windows", "Darwin": "macos", "Linux": "linux"}
    machines = {
        "amd64": "x64",
        "x86_64": "x64",
        "x64": "x64",
        "arm64": "arm64",
        "aarch64": "arm64",
    }
    plat = systems.get(system)
    arch = machines.get(machine.lower())
    if plat is None or arch is None:
        raise RecordError(
            f"unsupported host platform/architecture {system}/{machine};"
            f" supported platforms are {', '.join(PLATFORMS)}"
            f" and architectures are {', '.join(ARCHES)}",
            code="invalid_host",
        )
    if plat == "linux":
        if libc:
            if libc == "glibc":
                return f"linux-{arch}"
            if libc == "musl":
                return f"linux-{arch}-musl"
            raise RecordError(
                f"unsupported Linux host libc {libc!r}; expected 'glibc' or 'musl'",
                code="invalid_host",
            )
        if loader_exists is not None:
            has_glibc = any(loader_exists(p) for p in GLIBC_LOADERS[arch])
            return f"linux-{arch}" if has_glibc else f"linux-{arch}-musl"
        if live_probe:
            has_glibc = any(Path(p).exists() for p in GLIBC_LOADERS[arch])
            return f"linux-{arch}" if has_glibc else f"linux-{arch}-musl"
    return f"{plat}-{arch}"


def schema() -> dict[str, Any]:
    """The JSON schema of a record file's lines, for editor completion.

    One schema, three shapes under `$defs`: `Tool` for the first line,
    `Version` for a version line and `Statement` for a line under it;
    a line is one of the three. Every object is closed to unknown keys.
    """
    layout = {
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "root": {"type": "string"},
            "file": {"type": "string"},
            "format": {"type": "string", "enum": list(FORMATS)},
            "entry_points": {"type": "array", "items": {"type": "string"}},
            "executables": {"type": "array", "items": {"type": "string"}},
            "paths": {"type": "array", "items": {"type": "string"}},
            "env": {
                "type": "object",
                "propertyNames": {"pattern": _ENV_KEY.pattern},
                "additionalProperties": {"type": "string"},
            },
            "shims": {"type": "object", "additionalProperties": {"type": "string"}},
            "rename": {"type": "object", "additionalProperties": {"type": "string"}},
            "exclude": {"type": "array", "items": {"type": "string"}},
        },
    }
    component = {
        "type": "object",
        "additionalProperties": False,
        "required": ["url", "sha256"],
        "properties": {
            "url": {"type": "string", "minLength": 1},
            "sha256": {"type": "string", "pattern": _SHA256.pattern},
            "root": {"type": "string"},
        },
    }
    artifact = {
        "oneOf": [
            {
                "type": "object",
                "additionalProperties": False,
                "required": ["url", "sha256"],
                "properties": {
                    "url": {"type": "string", "minLength": 1},
                    "sha256": {"type": "string", "pattern": _SHA256.pattern},
                    "libc": {"type": "string", "enum": list(LIBCS)},
                    "min_glibc": {
                        "type": "string",
                        "pattern": r"^[0-9]+(?:\.[0-9]+)+$",
                    },
                },
            },
            {
                "type": "object",
                "additionalProperties": False,
                "required": ["components"],
                "properties": {
                    "components": {
                        "type": "array",
                        "minItems": 1,
                        "items": {"$ref": "#/$defs/Component"},
                    },
                    "libc": {"type": "string", "enum": list(LIBCS)},
                    "min_glibc": {
                        "type": "string",
                        "pattern": r"^[0-9]+(?:\.[0-9]+)+$",
                    },
                },
            },
        ]
    }
    host_layouts = {
        "type": "object",
        "propertyNames": {"enum": list(HOSTS)},
        "additionalProperties": {"$ref": "#/$defs/Layout"},
    }
    tool = {
        "type": "object",
        "additionalProperties": False,
        "required": ["name", "hosts"],
        "properties": {
            "name": {"type": "string", "minLength": 1},
            "description": {"type": "string", "default": ""},
            "kind": {"type": "string", "enum": list(KINDS), "default": "download"},
            "extends": {"type": "string", "pattern": _EXTENDS_NAME_RE.pattern},
            "package": {"type": "string", "default": ""},
            "runtime": {"type": "string", "enum": list(RUNTIMES)},
            "mode": {"type": "string", "enum": list(MODES)},
            "min_version": {"type": "string", "default": ""},
            "version_args": {
                "type": "array",
                "items": {"type": "string", "minLength": 1},
            },
            "prime": {"type": "string", "default": ""},
            "hosts": {
                "type": "array",
                "items": {"type": "string", "enum": list(HOSTS)},
                "uniqueItems": True,
            },
            "verify": {
                "type": "object",
                "required": ["method"],
                "properties": {
                    "method": {"type": "string", "enum": list(VERIFY_METHODS)},
                },
                "additionalProperties": True,
            },
            "allowed_origins": {
                "type": "array",
                "items": {"type": "string", "pattern": _ALLOWED_ORIGIN_PATTERN},
            },
            "layout": {"$ref": "#/$defs/Layout"},
            "host_layouts": host_layouts,
        },
    }
    option = {
        "flags": {"type": "array", "items": {"type": "string"}},
        "negation": {"type": "string"},
        "help": {"type": "string"},
        "type": {"type": "string", "enum": list(_OPTION_TYPES)},
        "default": {},
        "choices": {"type": "array", "items": {"type": "string"}},
        "optional_value": {"type": "boolean"},
    }
    platforms = {
        "type": "array",
        "items": {"type": "string", "enum": list(SURFACE_PLATFORMS)},
        "minItems": 1,
        "uniqueItems": True,
    }
    version = {
        "type": "object",
        "additionalProperties": False,
        "required": ["version"],
        "properties": {
            "version": {"type": "string", "minLength": 1},
            "date": {"type": "string", "default": ""},
            "published_at": {
                "type": "string",
                "format": "date-time",
                "pattern": _UTC_Z_RE.pattern,
            },
            "yanked": {"type": "string"},
            "provenance": {
                "type": "object",
                "properties": {
                    "method": {"type": "string", "enum": list(VERIFY_METHODS)},
                },
                "additionalProperties": True,
            },
            "artifacts": {
                "type": "object",
                "propertyNames": {"enum": list(HOSTS)},
                "additionalProperties": {"$ref": "#/$defs/Artifact"},
            },
            "layout": {"$ref": "#/$defs/Layout"},
            "host_layouts": host_layouts,
            "read": {
                "type": "object",
                "additionalProperties": False,
                "required": ["platforms", "extractor"],
                "properties": {
                    "platforms": platforms,
                    "extractor": {"type": "integer", "minimum": 1},
                    "help": {"type": "string"},
                },
            },
        },
    }
    statement = {
        "type": "object",
        "additionalProperties": False,
        "required": ["verb"],
        "properties": {
            "verb": {"type": "string"},
            "option": {"type": "string"},
            "gone": {"const": True},
            "absent": platforms,
            "wraps": {"type": "boolean"},
            "positional": {"type": "string"},
            "lead": {"type": "string"},
            **option,
        },
    }
    return {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "title": "Record",
        "oneOf": [
            {"$ref": "#/$defs/Tool"},
            {"$ref": "#/$defs/Version"},
            {"$ref": "#/$defs/Statement"},
        ],
        "$defs": {
            "Layout": layout,
            "Component": component,
            "Artifact": artifact,
            "Tool": tool,
            "Version": version,
            "Statement": statement,
        },
    }


def export_schema(path: Path) -> None:
    """Write `schema()` to *path* as indented JSON with a trailing newline."""
    path.write_text(json.dumps(schema(), indent=2) + "\n", encoding="utf-8")
