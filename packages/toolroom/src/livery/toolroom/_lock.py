"""The lock: one version per tool for the repository, resolved against the catalogue.

A requirement is a tool's name with a floor, declared at one of the
sites, and may name the hosts it applies to; the sites' requirements
union, and the lock takes for each tool the newest version the
catalogue lists that satisfies every floor and resolves on every
host the tool is required on. A version of a downloaded kind resolves
on a host when it has that host's artifact; a delegated kind resolves
everywhere its installer does. A requirement that cannot be satisfied
refuses naming the tool, each floor and its site, and for a host that
no eligible version has, the first version that has it. A tool
required on some of the locked hosts alone is locked on those, and
the entry says which; one whose scope names no locked host is not
locked at all.

The lock is a TOML file in the repository, `toolroom.lock`, carrying
every delegated tool's resolved dependency graph inline so one file is
self-contained across checkouts and runners.

Reach for [livery.toolroom.Requirement][],
[livery.toolroom.resolve_lock][] and [livery.toolroom.Lock][].
"""

from __future__ import annotations

import json
import re
import tomllib
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, ClassVar

from livery.strongroom import Digest, FormatError, digest_of
from livery.toolroom._catalogue import (
    Catalogue,
    CatalogueError,
    Listed,
    installer_of,
    runtime_of,
)
from livery.toolroom._errors import ToolroomError
from livery.toolroom._record import DOWNLOAD_KINDS, HOSTS, version_key, version_tuple
from livery.toolroom._requirement import Requirement
from livery.toolroom._table import TableError, parse_exclude_newer, parse_glibc

LOCK_FILE = "toolroom.lock"
"""The lock's name at the repository root."""

LOCK_SCHEMA = 1
"""The lock's shape. Bumped when a reader must know."""

GRAPH_FORMATS = ("pylock", "npm-lock", "bun-lock")
"""The embedded delegated graph formats a lock may carry."""

_BARE_KEY = re.compile(r"^[A-Za-z0-9_-]+$")
_ROOT_KEYS = frozenset({"schema", "hosts", "tools"})
_TOOL_KEYS = frozenset(
    {"version", "hosts", "graph", "on", "allow-host", "env", "optional", "source"}
)
_GRAPH_KEYS = frozenset({"format", "digest", "by", "content"})


class LockError(ToolroomError, ValueError):
    """A requirement the catalogue cannot satisfy, or a malformed lockfile."""

    CODES: ClassVar[tuple[str, ...]] = (
        "constraint_unsatisfied",
        "invalid_config",
        "invalid_graph",
        "invalid_lock",
        "missing_host",
        "missing_runtime",
        "unknown_tool",
    )


@dataclass(frozen=True)
class Graph:
    """The resolved graph of a delegated tool's version, embedded in the lock.

    A delegated kind installs a graph, not a single archive: the package
    named is one of many its installer resolves, and the transitive part
    moves between resolves at one version. The graph embeds the full
    installer lockfile inline beside its SHA-256 digest so one lockfile
    reproduces the exact transitive graph on every machine.

    Attributes:
        format: The embedded payload format: ``pylock`` (PEP 751),
            ``npm-lock`` (``package-lock.json``), or ``bun-lock``
            (``bun.lock``).
        digest: SHA-256 digest of ``content`` encoded as UTF-8, catching
            any hand-edit or corruption on load.
        content: The raw graph document text.
        by: What resolved it, name and version, for the day an
            install refuses and someone must know what wrote it.
    """

    format: str
    digest: Digest
    content: str
    by: str = ""

    @classmethod
    def from_table(cls, value: Any, *, where: str) -> Graph:
        """Parse and verify a graph table from TOML *value*.

        Raises:
            LockError: when *value* is not a valid graph table or its
                content digest does not match ``digest``, naming *where*.
        """
        if not isinstance(value, dict):
            raise LockError(f"{where}: the graph is not a table", code="invalid_graph")
        unknown = sorted(set(value) - _GRAPH_KEYS)
        if unknown:
            raise LockError(
                f"{where}: unknown graph key(s): {', '.join(unknown)}",
                code="invalid_graph",
            )
        fmt = value.get("format")
        if not isinstance(fmt, str) or fmt not in GRAPH_FORMATS:
            raise LockError(
                f"{where}: graph format {fmt!r} must be one of"
                f" {', '.join(GRAPH_FORMATS)}",
                code="invalid_graph",
            )
        raw_digest = value.get("digest")
        content = value.get("content")
        by = value.get("by", "")
        if (
            not isinstance(raw_digest, str)
            or not isinstance(content, str)
            or not isinstance(by, str)
        ):
            raise LockError(f"{where}: the graph is not one", code="invalid_graph")
        try:
            digest = Digest.parse(raw_digest)
        except (ValueError, FormatError) as error:
            raise LockError(f"{where}: {error}", code="invalid_graph") from None
        actual = digest_of(content.encode("utf-8"))
        if actual != digest:
            raise LockError(
                f"{where}: graph content digest is {actual}, expected {digest}",
                code="invalid_graph",
            )
        return cls(fmt, digest, content, by)


@dataclass(frozen=True)
class Locked:
    """One tool as the lock holds it.

    Attributes:
        version: The version locked.
        hosts: Per host the tool is locked on, the deployment's
            digest; empty for a delegated kind, whose installer
            resolves the host.
        graph: The resolved graph of a delegated kind's version, or
            None for a downloaded kind and for a delegated one locked
            before a graph was written for it.
        on: The locked hosts the tool is required on, when they are
            fewer than the lock's; empty when it is required on every
            one.
        allow_host: Whether a copy of the tool already on the machine
            may serve instead of the locked version, when it satisfies
            the requirement's floor; the workspace's `host-allowed`
            list says so, and the entry carries `allow-host` so every
            checkout and CI agree on which tools may vary.
        optional: Whether every site that requires the tool marks it
            optional, so a host it is not locked on lacks it by design.
        source: Portable label of the catalogue that supplied the tool
            (such as the published index URL or a local records path);
            empty when unnamed.
        env: Whether the workspace's language environment supplies this
            tool (probed from its ``bin``/``Scripts`` directory, version
            synced from the environment lock, and no embedded graph).
    """

    version: str
    hosts: dict[str, Digest] = field(default_factory=dict)
    graph: Graph | None = None
    on: tuple[str, ...] = ()
    allow_host: bool = False
    optional: bool = False
    source: str = ""
    env: bool = False

    def applies(self, host: str) -> bool:
        """Whether the tool is locked for *host*."""
        return not self.on or host in self.on


@dataclass(frozen=True)
class Lock:
    """The repository's lock: the hosts it locks for and one version per tool.

    Attributes:
        hosts: The host keys every locked download resolves on.
        tools: Tool name to its locked version and deployments.
        notes: What the resolution left out and why: an optional tool
            the catalogue could not serve. Not written to the file.
    """

    hosts: tuple[str, ...]
    tools: dict[str, Locked]
    notes: tuple[str, ...] = field(default=(), compare=False)

    def on_host(self, host: str) -> tuple[str, ...]:
        """The tools locked for *host*, in name order."""
        return tuple(
            name for name in sorted(self.tools) if self.tools[name].applies(host)
        )

    def to_toml(self) -> str:
        """Render the lock as canonical deterministic TOML with trailing newline."""
        lines: list[str] = [f"schema = {LOCK_SCHEMA}"]
        if self.hosts:
            lines.append("hosts = [")
            for host in sorted(self.hosts):
                lines.append(f"  {_toml_string(host)},")
            lines.append("]")
        else:
            lines.append("hosts = []")
        if not self.tools:
            lines.append("")
            lines.append("[tools]")
            return "\n".join(lines) + "\n"
        for name in sorted(self.tools):
            entry = self.tools[name]
            key = _toml_key(name)
            lines.append("")
            lines.append(f"[tools.{key}]")
            lines.append(f"version = {_toml_string(entry.version)}")
            if entry.on:
                scoped = ", ".join(_toml_string(h) for h in sorted(entry.on))
                lines.append(f"on = [{scoped}]")
            if entry.allow_host:
                lines.append("allow-host = true")
            if entry.env:
                lines.append("env = true")
            if entry.optional:
                lines.append("optional = true")
            if entry.source:
                lines.append(f"source = {_toml_string(entry.source)}")
            if entry.hosts:
                lines.append("")
                lines.append(f"[tools.{key}.hosts]")
                for host, digest in sorted(entry.hosts.items()):
                    lines.append(f"{_toml_key(host)} = {_toml_string(str(digest))}")
            if entry.graph is not None:
                lines.append("")
                lines.append(f"[tools.{key}.graph]")
                lines.append(f"format = {_toml_string(entry.graph.format)}")
                lines.append(f"digest = {_toml_string(str(entry.graph.digest))}")
                if entry.graph.by:
                    lines.append(f"by = {_toml_string(entry.graph.by)}")
                lines.append(f"content = {_toml_multiline(entry.graph.content)}")
        return "\n".join(lines) + "\n"

    def save(self, path: Path) -> None:
        """Write the lock to *path* as canonical UTF-8 LF TOML."""
        path.write_bytes(self.to_toml().encode("utf-8"))

    @classmethod
    def loads(cls, text: str, *, where: str = LOCK_FILE) -> Lock:
        """Parse and validate a TOML lock document from *text*.

        Raises:
            LockError: when *text* is not a valid lock of this schema,
                naming *where*.
        """
        try:
            data = tomllib.loads(text)
        except tomllib.TOMLDecodeError as error:
            raise LockError(
                f"{where}: not a lock ({error})", code="invalid_lock"
            ) from None
        if not isinstance(data, dict) or data.get("schema") != LOCK_SCHEMA:
            raise LockError(
                f"{where}: not a lock of schema {LOCK_SCHEMA}", code="invalid_lock"
            )
        unknown_root = sorted(set(data) - _ROOT_KEYS)
        if unknown_root:
            raise LockError(
                f"{where}: unknown key(s): {', '.join(unknown_root)}",
                code="invalid_lock",
            )
        hosts = data.get("hosts")
        tools = data.get("tools", {})
        if (
            not isinstance(hosts, list)
            or not all(isinstance(h, str) and h in HOSTS for h in hosts)
            or not isinstance(tools, dict)
        ):
            raise LockError(
                f"{where}: the lock names hosts outside {', '.join(HOSTS)},"
                " or no tools",
                code="invalid_lock",
            )
        locked: dict[str, Locked] = {}
        for name, entry in tools.items():
            if not isinstance(entry, dict) or not isinstance(entry.get("version"), str):
                raise LockError(
                    f"{where}: the entry for {name} is not one", code="invalid_lock"
                )
            unknown_entry = sorted(set(entry) - _TOOL_KEYS)
            if unknown_entry:
                raise LockError(
                    f"{where}: {name}: unknown key(s): {', '.join(unknown_entry)}",
                    code="invalid_lock",
                )
            raw_hosts = entry.get("hosts", {})
            if not isinstance(raw_hosts, dict) or not all(
                isinstance(k, str) and isinstance(v, str) for k, v in raw_hosts.items()
            ):
                raise LockError(
                    f"{where}: the entry for {name} is not one", code="invalid_lock"
                )
            try:
                digests = {
                    host: Digest.parse(digest) for host, digest in raw_hosts.items()
                }
            except (ValueError, FormatError) as error:
                raise LockError(
                    f"{where}: {name}: {error}", code="invalid_lock"
                ) from None
            raw_graph = entry.get("graph")
            graph = (
                None
                if raw_graph is None
                else Graph.from_table(raw_graph, where=f"{where}: {name}")
            )
            scope = entry.get("on", [])
            if not isinstance(scope, list) or not all(
                isinstance(h, str) and h in hosts for h in scope
            ):
                raise LockError(
                    f"{where}: {name}: `on` names a host outside the lock's"
                    f" ({', '.join(hosts)})",
                    code="invalid_lock",
                )
            allowed = entry.get("allow-host", False)
            if not isinstance(allowed, bool):
                raise LockError(
                    f"{where}: {name}: `allow-host` is {allowed!r}, not true or false",
                    code="invalid_lock",
                )
            from_env = entry.get("env", False)
            if not isinstance(from_env, bool):
                raise LockError(
                    f"{where}: {name}: `env` is {from_env!r}, not true or false",
                    code="invalid_lock",
                )
            if from_env and graph is not None:
                raise LockError(
                    f"{where}: {name}: `env = true` cannot carry a `graph` table",
                    code="invalid_lock",
                )
            optional = entry.get("optional", False)
            if not isinstance(optional, bool):
                raise LockError(
                    f"{where}: {name}: `optional` is {optional!r}, not true or false",
                    code="invalid_lock",
                )
            source = entry.get("source", "")
            if not isinstance(source, str):
                raise LockError(
                    f"{where}: {name}: `source` is {source!r}, not a string",
                    code="invalid_lock",
                )
            locked[str(name)] = Locked(
                entry["version"],
                digests,
                graph,
                tuple(scope),
                allowed,
                optional,
                source,
                from_env,
            )
        return cls(tuple(hosts), locked)

    @classmethod
    def load(cls, path: Path) -> Lock:
        """The lock at *path*.

        Raises:
            LockError: when the file cannot be read or is not a lock of
                this schema, naming the file.
        """
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as error:
            raise LockError(
                f"{path}: not a lock ({error})", code="invalid_lock"
            ) from None
        return cls.loads(text, where=str(path))


def _toml_key(key: str) -> str:
    """Format *key* as a bare TOML key when valid, else a quoted basic string."""
    return key if _BARE_KEY.match(key) else _toml_string(key)


def _toml_string(value: str) -> str:
    """Format *value* as a TOML basic string."""
    return json.dumps(value, ensure_ascii=False).replace("\x7f", "\\u007f")


def _can_literal_multiline(value: str) -> bool:
    r"""Whether *value* round-trips losslessly inside a TOML `'''\n...'''` string."""
    if not value or "'''" in value or value.endswith("'") or "\r" in value:
        return False
    return all(
        ch in ("\n", "\t") or (ord(ch) >= 0x20 and ord(ch) != 0x7F) for ch in value
    )


def _toml_multiline(value: str) -> str:
    """Format *value* as a multiline literal TOML string when lossless, else basic."""
    if _can_literal_multiline(value):
        return f"'''\n{value}'''"
    return _toml_string(value)


def with_runtimes(
    requirements: Iterable[Requirement],
    catalogue: Catalogue,
    *,
    env_tools: Mapping[str, str] | Iterable[str] = (),
) -> list[Requirement]:
    """Return *requirements* augmented with transitive runtimes and installers.

    For every required tool not supplied by *env_tools*, appends both
    `runtime_of(listed)` (for example ``python``, ``node``, ``bun``,
    ``dotnet``) and `installer_of(listed)` (for example ``uv`` for
    ``pypi`` tools), propagating the requiring tool's host `Scope` and
    optionality.
    """
    reqs = list(requirements)
    env_set = set(env_tools)
    out = list(reqs)
    unscoped_required = {req.name for req in reqs if not req.scope and not req.optional}
    seen_auto: set[tuple[str, Any, bool]] = {
        (req.name, req.scope, req.optional) for req in reqs
    }
    for req in reqs:
        if req.name in env_set:
            continue
        if req.name not in catalogue.tools:
            continue
        listed = catalogue.listed(req.name)
        for label, dep in (
            ("runtime", runtime_of(listed)),
            ("installer", installer_of(listed)),
            ("base", listed.extends),
        ):
            if not dep or dep in unscoped_required:
                continue
            key = (dep, req.scope, req.optional)
            if key in seen_auto:
                continue
            seen_auto.add(key)
            if not req.scope and not req.optional:
                unscoped_required.add(dep)
            out.append(
                Requirement(
                    dep,
                    scope=req.scope,
                    optional=req.optional,
                    site=f"{label} of {req.name}",
                )
            )
    return out


def resolve_lock(
    catalogue: Catalogue,
    requirements: Iterable[Requirement],
    *,
    hosts: Iterable[str],
    keep: Lock | None = None,
    upgrade: Iterable[str] = (),
    host_allowed: Iterable[str] = (),
    env_tools: Mapping[str, str] | Iterable[str] = (),
    exclude_newer: datetime | str | None = None,
    now: datetime | None = None,
    glibc: str = "",
) -> Lock:
    """The lock for *requirements* against *catalogue*, on *hosts*.

    Each tool takes the newest version that satisfies every floor
    declared for it and resolves on every host it is required on: the
    union of its requirements' scopes, the whole of *hosts* for one
    with no scope. A tool required on fewer hosts than the lock's is
    locked on those and its entry names them; one whose scopes reach
    no locked host is left out. A tool *keep* already locks stays at
    its version when that version still satisfies and resolves,
    unless it is named in *upgrade*; a tool no requirement names any
    more leaves the lock. A tool named in *host_allowed* carries the
    allowance in its entry, whatever *keep* said of it: the allowance
    is the sites' current word, never a kept one.

    A tool named in *env_tools* is supplied by the workspace's language
    environment rather than the store: its entry carries ``env = true``,
    omits host digests and any dependency graph, and takes the version
    mapped in *env_tools* directly when non-empty (falling back to the
    catalogue when empty).

    An optional requirement (``?``) is never refused. Its hosts join a
    tool's entry where the version the required sites chose has an
    artifact; a tool every site marks optional takes the newest
    version satisfying its floors that resolves somewhere, is locked
    where it resolves, and its entry says ``optional``. What is left
    out, a host or a whole tool, is named in the lock's ``notes``.

    Raises:
        LockError: naming the first requirement that cannot be met:
            a tool the catalogue does not list, a floor above every
            version, an environment version below a declared floor, or
            a host no eligible version has.
    """
    locked_hosts = tuple(hosts)
    for host in locked_hosts:
        if host not in HOSTS:
            raise LockError(
                f"host {host!r} is not one of {', '.join(HOSTS)}",
                code="invalid_config",
            )
    max_glibc = ""
    if glibc.strip():
        try:
            max_glibc = parse_glibc(glibc)
        except TableError as error:
            raise LockError(str(error), code="invalid_config") from None
    cutoff: datetime | None = None
    if isinstance(exclude_newer, str):
        if exclude_newer.strip():
            try:
                cutoff = parse_exclude_newer(exclude_newer, now=now)
            except TableError as error:
                raise LockError(str(error), code="invalid_config") from None
    elif exclude_newer is not None:
        cutoff = (
            exclude_newer.astimezone(UTC)
            if exclude_newer.tzinfo is not None
            else exclude_newer.replace(tzinfo=UTC)
        )
    by_tool: dict[str, list[Requirement]] = {}
    for requirement in requirements:
        by_tool.setdefault(requirement.name, []).append(requirement)
    moving = set(upgrade)
    allowed = set(host_allowed)
    env_map: dict[str, str] = (
        dict(env_tools)
        if isinstance(env_tools, Mapping)
        else dict.fromkeys(env_tools, "")
    )
    overlays_by_base: dict[str, list[str]] = {}
    for ext_name in sorted(by_tool):
        if ext_name not in catalogue.tools:
            continue
        ext_listed = catalogue.listed(ext_name)
        if not ext_listed.extends:
            continue
        base_name = ext_listed.extends
        if ext_name in env_map or base_name in env_map:
            raise LockError(
                f"{ext_name}: extends overlay and its base {base_name!r} cannot"
                " use env_tools",
                code="invalid_config",
            )
        ext_wants = by_tool[ext_name]
        if base_name not in catalogue.tools:
            if any(not w.optional for w in ext_wants):
                raise LockError(
                    f"{base_name}: unknown base tool extended by {ext_name}",
                    code="unknown_tool",
                )
            continue
        base_listed = catalogue.listed(base_name)
        if base_listed.kind != "download" or base_listed.extends:
            raise LockError(
                f"{ext_name}: base tool {base_name!r} must be a standalone"
                " 'download' record",
                code="invalid_config",
            )
        overlays_by_base.setdefault(base_name, []).append(ext_name)
        base_reqs = by_tool.setdefault(base_name, [])
        existing_keys = {(r.scope, r.optional) for r in base_reqs}
        for req in ext_wants:
            if (req.scope, req.optional) not in existing_keys:
                existing_keys.add((req.scope, req.optional))
                base_reqs.append(
                    Requirement(
                        base_name,
                        scope=req.scope,
                        optional=req.optional,
                        site=f"base of {ext_name}",
                    )
                )
    tools: dict[str, Locked] = {}
    notes: list[str] = []
    ordered_names = sorted(
        by_tool,
        key=lambda n: (bool(n in catalogue.tools and catalogue.tools[n].extends), n),
    )
    for name in ordered_names:
        wants = by_tool[name]
        required = [want for want in wants if not want.optional]
        must = tuple(
            host
            for host in locked_hosts
            if any(host in want.on(locked_hosts) for want in required)
        )
        may = tuple(
            host
            for host in locked_hosts
            if host not in must
            and any(host in want.on(locked_hosts) for want in wants if want.optional)
        )
        if not must and not may:
            continue
        sites = ", ".join(sorted({w.site for w in wants if w.site})) or "a requirement"
        try:
            listed = catalogue.listed(name)
        except CatalogueError as error:
            if not required:
                notes.append(f"{name}: optional and not catalogued ({error}); left out")
                continue
            raise LockError(
                f"{error}; required by {sites}", code="unknown_tool"
            ) from None
        is_env = name in env_map
        env_version = env_map.get(name, "")
        held = keep.tools.get(name) if keep and name not in moving else None
        if listed.extends:
            base_name = listed.extends
            base_locked = tools.get(base_name)
            if base_locked is None:
                notes.append(
                    f"{name}: optional, and base tool {base_name} was left out;"
                    " left out"
                )
                continue
            version = base_locked.version
            base_hosts = base_locked.on or locked_hosts
            if required:
                reach = (
                    *must,
                    *(
                        host
                        for host in may
                        if host in base_hosts
                        and _resolves(listed, version, (host,), max_glibc=max_glibc)
                    ),
                )
            else:
                version_ok = (
                    version in listed.versions
                    and not listed.yanked.get(version)
                    and all(want.satisfied_by(version) for want in wants)
                    and (
                        (held is not None and held.version == version)
                        or _within_cutoff(listed, version, cutoff)
                    )
                )
                reach = (
                    tuple(
                        host
                        for host in may
                        if host in base_hosts
                        and _resolves(listed, version, (host,), max_glibc=max_glibc)
                    )
                    if version_ok
                    else ()
                )
                if not reach:
                    notes.append(
                        f"{name}: optional, and base {base_name} {version} has no"
                        f" matching overlay on {', '.join(may)}; left out"
                    )
                    continue
        elif is_env and env_version:
            if not all(want.satisfied_by(env_version) for want in wants):
                if not required:
                    notes.append(
                        f"{name}: optional, environment version {env_version} does not"
                        f" satisfy {', '.join(str(w) for w in wants)}; left out"
                    )
                    continue
                declared = "; ".join(
                    f"{want} ({want.site or 'a requirement'})"
                    for want in wants
                    if want.constraints
                )
                raise LockError(
                    f"{name}: environment version {env_version} does not satisfy"
                    f" {declared}",
                    code="constraint_unsatisfied",
                )
            version = env_version
            reach = (*must, *may)
        else:
            req_overlays: list[tuple[Listed, list[Requirement], tuple[str, ...]]] = []
            for ext_name in overlays_by_base.get(name, ()):
                ext_wants = by_tool[ext_name]
                ext_req = [w for w in ext_wants if not w.optional]
                ext_must = tuple(
                    h
                    for h in locked_hosts
                    if any(h in w.on(locked_hosts) for w in ext_req)
                )
                if ext_must:
                    req_overlays.append(
                        (catalogue.listed(ext_name), ext_wants, ext_must)
                    )
            if required:
                if req_overlays:
                    keep_ok = (
                        held is not None
                        and _eligible(
                            listed, held.version, wants, must, max_glibc=max_glibc
                        )
                        and all(
                            ov_listed.name not in moving
                            and (
                                keep is None
                                or keep.tools.get(ov_listed.name) is None
                                or keep.tools[ov_listed.name].version == held.version
                            )
                            and _eligible(
                                ov_listed,
                                held.version,
                                ov_wants,
                                ov_must,
                                max_glibc=max_glibc,
                            )
                            for ov_listed, ov_wants, ov_must in req_overlays
                        )
                    )
                    if keep_ok:
                        assert held is not None
                        version = held.version
                    else:
                        version = _newest_with_overlays(
                            listed,
                            wants,
                            must,
                            req_overlays,
                            cutoff=cutoff,
                            max_glibc=max_glibc,
                        )
                else:
                    version = (
                        held.version
                        if held is not None
                        and _eligible(
                            listed, held.version, wants, must, max_glibc=max_glibc
                        )
                        else _newest(
                            listed, wants, must, cutoff=cutoff, max_glibc=max_glibc
                        )
                    )
            else:
                found = _newest_anywhere(
                    listed, wants, may, held, cutoff=cutoff, max_glibc=max_glibc
                )
                if found is None:
                    notes.append(
                        f"{name}: optional, and no version satisfying"
                        f" {', '.join(str(w) for w in wants)} resolves on"
                        f" {', '.join(may)}; left out"
                    )
                    continue
                version = found
            reach = (
                (*must, *may)
                if is_env
                else (
                    *must,
                    *(
                        host
                        for host in may
                        if _resolves(listed, version, (host,), max_glibc=max_glibc)
                    ),
                )
            )
        on = tuple(host for host in locked_hosts if host in reach)
        absent = [host for host in may if host not in on]
        if absent:
            notes.append(
                f"{name}: optional, {version} has no artifact for"
                f" {', '.join(absent)}; left out there"
            )
        scope = on if on != locked_hosts else ()
        if is_env:
            tools[name] = Locked(
                version,
                on=scope,
                optional=not required,
                source=catalogue.source_of(name),
                env=True,
            )
            continue
        fresh = _locked(listed, version, on, scope)
        if (
            held is not None
            and held.version == version
            and listed.kind in DOWNLOAD_KINDS
        ):
            moved_hosts = sorted(
                host
                for host in on
                if host in held.hosts
                and host in fresh.hosts
                and held.hosts[host] != fresh.hosts[host]
            )
            if moved_hosts:
                notes.append(
                    f"{name} {version}: deployment digest moved in the catalogue for"
                    f" {', '.join(moved_hosts)}"
                )
        tools[name] = replace(
            fresh,
            allow_host=name in allowed,
            optional=not required,
            source=catalogue.source_of(name),
        )
    ordered_tools = {k: tools[k] for k in sorted(tools)}
    return Lock(locked_hosts, ordered_tools, tuple(notes))


def _version_timestamp(listed: Listed, version: str) -> datetime | None:
    """Publication UTC timestamp for *version*, or None when undated.

    Prefers the registry's observed ``published_at`` RFC 3339 timestamp;
    falls back to the release ``date`` (conservatively end-of-day UTC
    ``23:59:59Z``) for records without ``published_at``.
    """
    raw = listed.published_at.get(version, "")
    if raw:
        try:
            iso = raw[:-1] + "+00:00" if raw.endswith(("Z", "z")) else raw
            parsed = datetime.fromisoformat(iso)
            return (
                parsed.astimezone(UTC)
                if parsed.tzinfo is not None
                else parsed.replace(tzinfo=UTC)
            )
        except ValueError:
            return None
    raw_date = listed.dates.get(version, "")
    if raw_date:
        try:
            parsed_date = datetime.strptime(raw_date, "%Y-%m-%d").replace(
                hour=23, minute=59, second=59, tzinfo=UTC
            )
            return parsed_date
        except ValueError:
            return None
    return None


def _within_cutoff(listed: Listed, version: str, cutoff: datetime | None) -> bool:
    """Whether *version* is old enough to pass *cutoff* (or no cutoff is set)."""
    if cutoff is None:
        return True
    ts = _version_timestamp(listed, version)
    return ts is not None and ts <= cutoff


def _newest_anywhere(
    listed: Listed,
    wants: list[Requirement],
    hosts: tuple[str, ...],
    held: Locked | None,
    *,
    cutoff: datetime | None = None,
    max_glibc: str = "",
) -> str | None:
    """For an optional tool: the version to lock, or None when none resolves anywhere.

    The version *held* stands while it still satisfies and resolves on
    a host it was locked on; otherwise the newest version satisfying
    every floor and *cutoff* that resolves on at least one of *hosts*.
    """

    def reaches(version: str) -> bool:
        return any(
            _resolves(listed, version, (host,), max_glibc=max_glibc) for host in hosts
        )

    if (
        held is not None
        and held.version in listed.versions
        and not listed.yanked.get(held.version)
        and reaches(held.version)
        and all(want.satisfied_by(held.version) for want in wants)
    ):
        return held.version
    ordered = sorted(listed.versions, key=version_key)
    for version in reversed(ordered):
        if (
            not listed.yanked.get(version)
            and _within_cutoff(listed, version, cutoff)
            and all(want.satisfied_by(version) for want in wants)
            and reaches(version)
        ):
            return version
    return None


def _padded_glibc_ok(required: str, limit: str) -> bool:
    req = version_tuple(required)
    cap = version_tuple(limit)
    width = max(len(req), len(cap))
    return (*req, *(0,) * (width - len(req))) <= (*cap, *(0,) * (width - len(cap)))


def _eligible(
    listed: Listed,
    version: str,
    wants: list[Requirement],
    hosts: tuple[str, ...],
    *,
    max_glibc: str = "",
) -> bool:
    return (
        version in listed.versions
        and not listed.yanked.get(version)
        and all(want.satisfied_by(version) for want in wants)
        and _resolves(listed, version, hosts, max_glibc=max_glibc)
    )


def _resolves(
    listed: Listed,
    version: str,
    hosts: tuple[str, ...],
    *,
    max_glibc: str = "",
) -> bool:
    if listed.kind not in DOWNLOAD_KINDS:
        return True
    for host in hosts:
        if listed.deployment_digest(version, host) is None:
            return False
        if max_glibc and host in ("linux-x64", "linux-arm64"):
            libc, min_glibc = listed.abi_for(version, host)
            if (
                libc == "glibc"
                and min_glibc
                and not _padded_glibc_ok(min_glibc, max_glibc)
            ):
                return False
    return True


def _newest_with_overlays(
    listed: Listed,
    wants: list[Requirement],
    hosts: tuple[str, ...],
    overlays: Sequence[tuple[Listed, list[Requirement], tuple[str, ...]]],
    *,
    cutoff: datetime | None = None,
    max_glibc: str = "",
) -> str:
    """Newest version satisfying *listed* and all required *overlays* together."""
    _newest(listed, wants, hosts, cutoff=cutoff, max_glibc=max_glibc)
    for ov_listed, ov_wants, ov_hosts in overlays:
        _newest(ov_listed, ov_wants, ov_hosts, cutoff=cutoff, max_glibc=max_glibc)
    for version in sorted(listed.versions, key=version_key, reverse=True):
        if (
            _within_cutoff(listed, version, cutoff)
            and _eligible(listed, version, wants, hosts, max_glibc=max_glibc)
            and all(
                _within_cutoff(ov_listed, version, cutoff)
                and _eligible(
                    ov_listed, version, ov_wants, ov_hosts, max_glibc=max_glibc
                )
                for ov_listed, ov_wants, ov_hosts in overlays
            )
        ):
            return version
    names = ", ".join(ov_listed.name for ov_listed, _, _ in overlays)
    raise LockError(
        f"{listed.name}: no single version satisfies {listed.name} and its"
        f" extends overlay(s) ({names})",
        code="constraint_unsatisfied",
    )


def _newest(
    listed: Listed,
    wants: list[Requirement],
    hosts: tuple[str, ...],
    *,
    cutoff: datetime | None = None,
    max_glibc: str = "",
) -> str:
    """The newest version satisfying every floor, *cutoff*, and host, or a refusal."""
    ordered = sorted(listed.versions, key=version_key)
    live = [v for v in ordered if not listed.yanked.get(v)]
    constrained = [want for want in wants if want.constraints]
    matching = [v for v in live if all(want.satisfied_by(v) for want in wants)]
    satisfying = [v for v in matching if _within_cutoff(listed, v, cutoff)]
    if not satisfying:
        if matching and cutoff is not None:
            newest_excluded = matching[-1]
            ts = _version_timestamp(listed, newest_excluded)
            when = ts.strftime("%Y-%m-%dT%H:%M:%SZ") if ts is not None else "undated"
            cutoff_str = cutoff.strftime("%Y-%m-%dT%H:%M:%SZ")
            raise LockError(
                f"{listed.name}: every matching version is excluded by"
                f" exclude-newer ({cutoff_str}); newest excluded is"
                f" {newest_excluded} ({when})",
                code="constraint_unsatisfied",
            )
        yanked_match = [
            v
            for v in ordered
            if listed.yanked.get(v) and all(want.satisfied_by(v) for want in wants)
        ]
        if yanked_match:
            newest_yanked = yanked_match[-1]
            reason = listed.yanked[newest_yanked]
            raise LockError(
                f"{listed.name}: every matching version is yanked"
                f" ({newest_yanked}: {reason})",
                code="constraint_unsatisfied",
            )
        declared = "; ".join(
            f"{want} ({want.site or 'a requirement'})" for want in constrained
        )
        raise LockError(
            f"{listed.name}: no version satisfies {declared}; the newest version"
            f" listed is {live[-1] if live else 'none'}",
            code="constraint_unsatisfied",
        )
    resolving = [
        v for v in satisfying if _resolves(listed, v, hosts, max_glibc=max_glibc)
    ]
    if resolving:
        return resolving[-1]
    if cutoff is not None:
        matching_resolving = [
            v for v in matching if _resolves(listed, v, hosts, max_glibc=max_glibc)
        ]
        if matching_resolving:
            newest_excluded = matching_resolving[-1]
            ts = _version_timestamp(listed, newest_excluded)
            when = ts.strftime("%Y-%m-%dT%H:%M:%SZ") if ts is not None else "undated"
            cutoff_str = cutoff.strftime("%Y-%m-%dT%H:%M:%SZ")
            raise LockError(
                f"{listed.name}: every matching version is excluded by"
                f" exclude-newer ({cutoff_str}); newest excluded is"
                f" {newest_excluded} ({when})",
                code="constraint_unsatisfied",
            )
    for host in hosts:
        if not any(listed.deployment_digest(v, host) is not None for v in satisfying):
            first = next(
                (v for v in live if listed.deployment_digest(v, host) is not None),
                None,
            )
            if first is None:
                raise LockError(
                    f"{listed.name}: no version has host {host}; the lock covers"
                    f" {', '.join(hosts)}",
                    code="missing_host",
                )
            raise LockError(
                f"{listed.name}: no version satisfying"
                f" {', '.join(str(w) for w in constrained) or 'the requirement'} has"
                f" host {host}; the first version that has it is {first}",
                code="missing_host",
            )
        if max_glibc and host in ("linux-x64", "linux-arm64"):
            glibc_reqs = [
                listed.abi_for(v, host)[1]
                for v in satisfying
                if listed.deployment_digest(v, host) is not None
                and listed.abi_for(v, host)[0] == "glibc"
                and listed.abi_for(v, host)[1]
            ]
            if glibc_reqs and not any(
                _padded_glibc_ok(req, max_glibc) for req in glibc_reqs
            ):
                lowest = min(glibc_reqs, key=version_tuple)
                raise LockError(
                    f"{listed.name}: no matching version for {host} fits"
                    f" [toolroom] glibc = {max_glibc!r}; lowest required min_glibc"
                    f" is {lowest}",
                    code="missing_host",
                )
    raise LockError(  # pragma: no cover - every host is had by some version above
        f"{listed.name}: no version resolves on every locked host",
        code="missing_host",
    )


def _locked(
    listed: Listed, version: str, hosts: tuple[str, ...], scope: tuple[str, ...]
) -> Locked:
    if listed.kind not in DOWNLOAD_KINDS:
        return Locked(version, on=scope)
    digests: dict[str, Digest] = {}
    for host in hosts:
        digest = listed.deployment_digest(version, host)
        assert digest is not None
        digests[host] = digest
    return Locked(version, digests, on=scope)
