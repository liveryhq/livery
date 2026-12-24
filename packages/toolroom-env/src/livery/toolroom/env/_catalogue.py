"""The catalogue: what a consumer resolves against, from the index or the records.

A consumer never replays a record. It reads the index, one core blob per
tool with its axis, versions, release metadata, and every host's
deployment, and an optional surface tree per tool holding each observed
version's CLI surface. Opening a catalogue reads and verifies the
pointer; asking for a tool fetches its single core blob; asking for a
version's CLI surface fetches only that tool's surface tree and that
version's blobs, so locking and installing never touch surface data.

Reach for [livery.toolroom.env.Catalogue.of_records][] and
[livery.toolroom.env.Catalogue.of_index][].
"""

from __future__ import annotations

import inspect
import json
import os
import re
import uuid
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, cast
from urllib.parse import urlparse

from livery.strongroom import (
    Digest,
    Entry,
    FolderSource,
    FormatError,
    HttpSource,
    LockTimeout,
    MissingObject,
    Source,
    StoreError,
    Tree,
    Unreachable,
    cbor,
    digest_of,
)
from livery.strongroom import Store as ObjectStore
from livery.toolroom.env._exclusive import exclusive
from livery.toolroom.env._fingerprint import tree_fingerprint
from livery.toolroom.env._home import Home
from livery.toolroom.env._record import (
    Deployment,
    Observation,
    Record,
    RecordError,
    observations,
    records_in,
    resolve,
    surface_at,
)
from livery.toolroom.env._signing import (
    KEYS_FILE,
    SIGNATURE_ALG,
    SK_SIGNATURE_ALG,
    SSH_SIGNATURE_ALG,
    SignatureError,
    key_id,
    parse_root_keys,
    verify_pointer,
)

POINTER = "pointer.json"
"""The pointer document at an index's root, naming each tool's core and surface."""

POINTER_SCHEMA = 2
"""The pointer document's shape this reader understands."""

BUILD_FILE = "build.json"
"""The build's record beside the pointer: what it fingerprinted, so a gate can ask."""

DEFAULT_INDEX = "https://tools.livery.sh"
"""Published tool index used by default when ``[toolroom] index`` is absent."""

DEFAULT_INDEX_KEY = "ed25519:RLS4fj7vehx1VOumCsoSftUR7utRUF0SvFXQF0+rftQ="
"""Pinned primary root public key for `DEFAULT_INDEX`."""

DEFAULT_INDEX_KEYS: tuple[str, ...] = (DEFAULT_INDEX_KEY,)
"""Pinned root trust anchors (1-of-N, primary + optional backup) for `DEFAULT_INDEX`."""


class CatalogueError(ValueError):
    """An index or a records directory that cannot be read as a catalogue."""


@dataclass(frozen=True)
class Listed:
    """One tool as the catalogue lists it.

    Attributes:
        name: The tool's name.
        kind: The installer kind, one of the record's kinds.
        description: One line on what the tool is.
        package: What a delegated kind's installer installs, when it
            differs from the name.
        mode: The record's materialisation mode; empty for the kind's default.
        runtime: What an `npm` tool runs on; empty for node.
        versions: Every version tracked, oldest first, as the record
            orders them.
        hosts: Per version, the host keys the version has an artifact
            for, with the digest of each host's deployment.
        yanked: Version string to yank reason for every yanked version.
        published_at: Version string to RFC 3339 UTC publication timestamp.
        dates: Version string to release calendar date (`YYYY-MM-DD`) when
            recorded on the version delta.
        provenance: Version string to ingestion verification provenance.
        verify: Tool-level upstream verification rule.
        allowed_origins: Tool-level allowed artifact URL prefixes.
    """

    name: str
    kind: str
    description: str
    versions: tuple[str, ...]
    hosts: Mapping[str, Mapping[str, Digest]]
    package: str = ""
    mode: str = ""
    min_version: str = ""
    runtime: str = ""
    yanked: Mapping[str, str] = field(default_factory=dict)
    published_at: Mapping[str, str] = field(default_factory=dict)
    dates: Mapping[str, str] = field(default_factory=dict)
    provenance: Mapping[str, Mapping[str, Any]] = field(default_factory=dict)
    verify: Mapping[str, Any] = field(default_factory=dict)
    allowed_origins: tuple[str, ...] = ()


@dataclass(frozen=True)
class Catalogue:
    """Every tool a consumer may require, with what each version resolves to.

    Attributes:
        tools: Tool name to its listing.
    """

    tools: Mapping[str, Listed]
    _deployments: dict[tuple[str, str, str], Deployment] = field(
        default_factory=dict, repr=False, compare=False
    )
    _store: ObjectStore | None = field(default=None, repr=False, compare=False)
    _records: dict[str, Record] = field(default_factory=dict, repr=False, compare=False)
    _source: str = field(default="", repr=False, compare=False)
    _delegates: Mapping[str, Catalogue] = field(
        default_factory=dict, repr=False, compare=False
    )

    def source_of(self, name: str) -> str:
        """The portable catalogue source *name* came from, or empty when unnamed."""
        owner = self._delegates.get(name)
        if owner is not None:
            return owner.source_of(name)
        return self._source if name in self.tools else ""

    def with_source(self, source: str) -> Catalogue:
        """This catalogue tagged with portable source label *source*."""
        return self if self._source == source else replace(self, _source=source)

    @classmethod
    def layer(
        cls,
        base: Catalogue,
        overlay: Catalogue,
        *,
        base_source: str = "",
        overlay_source: str = "",
        overrides: Iterable[str] = (),
    ) -> Catalogue:
        """Layer *overlay* (local records) over *base* (the primary catalogue).

        A tool present in both catalogues refuses naming the colliding
        tools and both sources unless the tool is listed in *overrides*.
        An entry in *overrides* naming a tool absent from *overlay*
        refuses so stale overrides do not linger silently.
        """
        left = base_source or base._source or "the base catalogue"
        right = overlay_source or overlay._source or "the local records"
        override_set = set(overrides)
        unused = sorted(override_set - set(overlay.tools))
        if unused:
            names = ", ".join(unused)
            raise CatalogueError(
                f"[toolroom] overrides names {names}, which is not in {right}"
            )
        overlap = sorted((set(base.tools) & set(overlay.tools)) - override_set)
        if overlap:
            names = ", ".join(overlap)
            raise CatalogueError(
                f"tool catalogue collision for {names}: present in both"
                f" {left} and {right}; add to [toolroom] overrides to take"
                " the local record"
            )
        base_cat = replace(base, _source=base_source) if base_source else base
        overlay_cat = (
            replace(overlay, _source=overlay_source) if overlay_source else overlay
        )
        delegates: dict[str, Catalogue] = {
            **dict.fromkeys(base_cat.tools, base_cat),
            **dict.fromkeys(overlay_cat.tools, overlay_cat),
        }
        return cls(
            _LayeredTools(base_cat.tools, overlay_cat.tools), _delegates=delegates
        )

    @classmethod
    def from_table(
        cls,
        root: Path,
        table: Mapping[str, object],
        *,
        home: Home,
        offline: bool = False,
        index: str = "",
        index_key: str | Sequence[str] = "",
        records: str = "",
        read_catalogue: Callable[..., Catalogue] | None = None,
        read_records: Callable[[Path], Catalogue] | None = None,
    ) -> Catalogue:
        """The catalogue configured by *table* under *root*, layering local records.

        Reads ``[toolroom] index`` (or *index* override, defaulting to
        `DEFAULT_INDEX`), ``[toolroom] index-key`` (or *index_key*
        override), and when ``[toolroom] records`` (or *records*
        override) is set, layers that directory of `.jsonl` records over
        the primary catalogue using ``[toolroom] overrides``.

        Raises:
            CatalogueError: when ``[toolroom] overrides`` is set without
                ``[toolroom] records``, when the records path is not a
                directory, or when layering detects an unoverridden
                collision or unused override.
        """
        primary_label = index or index_label(table)
        if index:
            primary = index if "://" in index else str(root / index)
        else:
            primary = index_source(table, root)
        key: str | Sequence[str] = (
            index_key if index_key else str(table.get("index-key", "")).strip()
        )
        raw_records = records or str(table.get("records", ""))
        declared_overrides = table.get("overrides", ())
        overrides = tuple(
            str(name) for name in cast("Iterable[object]", declared_overrides)
        )
        if overrides and not raw_records:
            raise CatalogueError(
                "[toolroom] overrides requires [toolroom] records to be configured"
            )
        if read_catalogue is None:
            raw_base = cls.at(primary, home=home, offline=offline, index_key=key)
        else:
            raw_base = _invoke_catalogue_reader(read_catalogue, primary, key)
        base = raw_base.with_source(primary_label)
        local_dir = records_source(table, root, override=records)
        if local_dir is None:
            return base
        if not local_dir.is_dir():
            raise CatalogueError(f"[toolroom] records: {local_dir} is not a directory")
        open_records = read_records or (
            lambda directory: cls.of_records(directory, source=raw_records)
        )
        overlay = open_records(local_dir).with_source(raw_records)
        return cls.layer(
            base,
            overlay,
            base_source=primary_label,
            overlay_source=raw_records,
            overrides=overrides,
        )

    def listed(self, name: str) -> Listed:
        """The listing of *name*.

        Raises:
            CatalogueError: when the catalogue has no such tool, naming
                what it has.
        """
        found = self.tools.get(name)
        if found is None:
            known = ", ".join(sorted(self.tools)) or "nothing"
            raise CatalogueError(f"no record of {name}; the catalogue lists {known}")
        return found

    def deployment(self, name: str, version: str, host: str) -> Deployment:
        """The deployment of *name* at *version* on *host*.

        From the records it is resolved; from the index it is carried
        inside the tool's core blob and populated when the tool is
        listed.

        Raises:
            CatalogueError: when the version has no such host.
        """
        owner = self._delegates.get(name)
        if owner is not None:
            return owner.deployment(name, version, host)
        listed = self.listed(name)
        if host not in listed.hosts.get(version, {}):
            has = ", ".join(listed.hosts.get(version, {})) or "none"
            raise CatalogueError(
                f"{name} {version}: no host {host}; the version has {has}"
            )
        held = self._deployments.get((name, version, host))
        if held is None:  # pragma: no cover - listing fills every deployment
            raise CatalogueError(f"{name} {version} {host}: no deployment was read")
        return held

    def observation(self, name: str, version: str) -> Observation:
        """The CLI surface observation of *name* at *version*.

        From the records the surface is the version's resolved
        observation; from the index it is read on demand from the tool's
        separate surface tree (`observation` and `surface` blobs).

        Raises:
            CatalogueError: when the version was never read, or its
                blobs cannot be read.
        """
        owner = self._delegates.get(name)
        if owner is not None:
            return owner.observation(name, version)
        self.listed(name)
        record = self._records.get(name)
        if record is not None:
            found = surface_at(record, version) if version in record.versions else None
            if found is None:
                read = ", ".join(o.version for o in observations(record)) or "none"
                raise CatalogueError(
                    f"{name} {version}: never read; the versions read are {read}"
                )
            return found
        tools = self.tools
        if not isinstance(tools, _LazyTools):  # pragma: no cover - records fill it
            raise CatalogueError(f"{name} {version}: no surface was read")
        return tools.observation(name, version)

    @classmethod
    def at(
        cls,
        source: str,
        *,
        home: Home,
        offline: bool = False,
        index_key: str | Sequence[str] = "",
    ) -> Catalogue:
        """The catalogue at *source*, whichever it holds: records, or an index.

        A directory with no pointer file and record files in it is the
        authoring site's records; anything else, a directory with a
        pointer or an HTTP base, is an index read through *home*'s
        store. One decision, made here for every reader.
        """
        if is_records(source):
            if _effective_index_keys(source, index_key):
                raise CatalogueError(
                    f"{source}: [toolroom] index-key requires a signed index"
                    " (pointer.json), not an unsigned records directory"
                )
            return cls.of_records(Path(source))
        return cls.of_index(source, home=home, offline=offline, index_key=index_key)

    @classmethod
    def of_records(cls, directory: Path, *, source: str = "") -> Catalogue:
        """The catalogue of the records under *directory*, the authoring site's.

        Raises:
            RecordError: for a record that does not validate.
        """
        tools: dict[str, Listed] = {}
        deployments: dict[tuple[str, str, str], Deployment] = {}
        records: dict[str, Record] = {}
        for path in records_in(directory):
            record = Record.load(path)
            records[record.name] = record
            hosts: dict[str, dict[str, Digest]] = {}
            yanked: dict[str, str] = {}
            published_at: dict[str, str] = {}
            dates: dict[str, str] = {}
            provenance: dict[str, dict[str, Any]] = {}
            for delta in record.deltas:
                hosts[delta.version] = {}
                if delta.yanked:
                    yanked[delta.version] = delta.yanked
                if delta.published_at:
                    published_at[delta.version] = delta.published_at
                if delta.date:
                    dates[delta.version] = delta.date
                if delta.provenance:
                    provenance[delta.version] = dict(delta.provenance)
                for host in delta.hosts:
                    deployment = resolve(record, delta.version, host)
                    deployments[(record.name, delta.version, host)] = deployment
                    hosts[delta.version][host] = deployment.digest()
            tools[record.name] = Listed(
                record.name,
                record.kind,
                record.description,
                record.versions,
                hosts,
                package=record.package,
                mode=record.mode,
                min_version=record.min_version,
                runtime=record.runtime,
                yanked=yanked,
                published_at=published_at,
                dates=dates,
                provenance=provenance,
                verify=dict(record.verify),
                allowed_origins=record.allowed_origins,
            )
        return cls(tools, deployments, None, records, _source=source)

    @classmethod
    def of_index(
        cls,
        source: str,
        *,
        home: Home,
        offline: bool = False,
        label: str = "",
        index_key: str | Sequence[str] = "",
    ) -> Catalogue:
        """The catalogue of the index at *source*, a directory or an HTTP base URL.

        The pointer is read from the source and its signature is
        verified whenever *index_key* is given or *source* is an HTTP(S)
        URL (using `DEFAULT_INDEX_KEYS` when *index_key* is empty). Local
        filesystem directories stay unsigned unless *index_key* is
        passed explicitly. Each tool's core blob is fetched into *home*'s
        store on first access; its surface tree is fetched only when an
        observation is requested.

        Raises:
            CatalogueError: when the pointer cannot be read, fails
                signature verification, or is malformed.
        """
        verify_keys = _effective_index_keys(source, index_key)
        pointer = _read_verified_pointer(
            source, verify_keys, home=home, offline=offline
        )
        entries = _parse_pointer_entries(source, pointer)
        tier = _source_of(source)
        skips: list[str] = []
        store = home.open_store(sources=(tier,), offline=offline, progress=skips.append)
        portable = label or (source if "://" in source else "")
        deployments: dict[tuple[str, str, str], Deployment] = {}
        return cls(
            _LazyTools(
                store,
                entries,
                source,
                deployments,
                home=home,
                verify_key=verify_keys,
                offline=offline,
                retry_http=isinstance(tier, HttpSource),
                skips=skips,
            ),
            deployments,
            store,
            _source=portable,
        )


class _LayeredTools(Mapping[str, Listed]):
    """Read-only union of two tool mappings, overlay winning on overrides."""

    def __init__(
        self, base: Mapping[str, Listed], overlay: Mapping[str, Listed]
    ) -> None:
        self._base = base
        self._overlay = overlay

    def __getitem__(self, name: str) -> Listed:
        if name in self._overlay:
            return self._overlay[name]
        return self._base[name]

    def __iter__(self) -> Iterator[str]:
        yield from self._base
        for name in self._overlay:
            if name not in self._base:
                yield name

    def __len__(self) -> int:
        return len(self._base) + sum(
            1 for name in self._overlay if name not in self._base
        )


class _LazyTools(Mapping[str, Listed]):
    """The pointer's tools, each listed from its core blob on first access."""

    def __init__(
        self,
        store: ObjectStore,
        entries: dict[str, dict[str, Any]],
        source: str,
        deployments: dict[tuple[str, str, str], Deployment],
        *,
        home: Home,
        verify_key: tuple[str, ...] = (),
        offline: bool = False,
        retry_http: bool = False,
        skips: list[str] | None = None,
    ) -> None:
        self._store = store
        self._entries = entries
        self._source = source
        self._deployments = deployments
        self._verify_key = verify_key
        self._home = home
        self._offline = offline
        self.retry_http = retry_http
        self.skips = skips if skips is not None else []
        self._read: dict[str, Listed] = {}
        self._surface_members: dict[str, dict[str, Entry]] = {}
        self._refreshed: set[str] = set()
        self._propagation_retries: dict[str, int] = {}

    def refresh(self, name: str) -> bool:
        """Re-read the pointer when *name* moved, or retry HTTP 404 propagation.

        When the pointer at the source moved to a new core blob or
        surface tree for *name*, replaces the snapshot once and returns
        True. When the current live pointer on an HTTP index names an
        object that returned HTTP 404 (CDN or deploy propagation lag),
        backs off for up to `_fetch.TRIES - 1` retries so the caller
        re-attempts the fetch.
        """
        from livery.toolroom.env import _fetch

        if self._offline:
            return False
        if name not in self._refreshed:
            self._refreshed.add(name)
            try:
                fresh = _parse_pointer_entries(
                    self._source,
                    _read_verified_pointer(
                        self._source, self._verify_key, home=self._home
                    ),
                )
            except CatalogueError:
                return False
            old = self._entries.get(name, {})
            new = fresh.get(name, {})
            if new.get("core") != old.get("core") or new.get("surface") != old.get(
                "surface"
            ):
                self._entries = fresh
                self._read.pop(name, None)
                self._surface_members.pop(name, None)
                return True
        if not self.retry_http or not _not_found_skip(self.skips):
            return False
        attempt = self._propagation_retries.get(name, 0) + 1
        if attempt >= _fetch.TRIES:
            return False
        self._propagation_retries[name] = attempt
        _fetch.sleep(_fetch.BACKOFF * attempt)
        return True

    def _load(self, name: str) -> Listed:
        entry = self._entries[name]
        where = f"{self._source} {name}"
        try:
            digest = Digest.parse(entry["core"])
        except (ValueError, FormatError) as error:
            raise CatalogueError(f"{where}: invalid core digest ({error})") from None
        try:
            raw = _read_object(
                self._store, digest, retry_http=self.retry_http, skips=self.skips
            )
            data = cbor.decode(raw)
        except Exception as error:
            if isinstance(error, MissingObject) and self.refresh(name):
                return self._load(name)
            raise CatalogueError(
                f"{where}: the core blob {digest} cannot be read{_hint(error)}: {error}"
            ) from error
        held = _parse_core(name, data, self._deployments, where=where)
        _root(self._store, name, digest, self._source)
        self._read[name] = held
        return held

    def __getitem__(self, name: str) -> Listed:
        held = self._read.get(name)
        if held is None:
            held = self._load(name)
        return held

    def _load_surface_members(self, name: str) -> dict[str, Entry]:
        cached = self._surface_members.get(name)
        if cached is not None:
            return cached
        entry = self._entries[name]
        surface_raw = entry.get("surface")
        where = f"{self._source} {name}"
        if not isinstance(surface_raw, str):
            return {}
        try:
            digest = Digest.parse(surface_raw)
        except (ValueError, FormatError) as error:
            raise CatalogueError(f"{where}: invalid surface digest ({error})") from None
        tree = _tree(
            self._store,
            digest,
            where=f"{where} surface",
            retry_http=self.retry_http,
            skips=self.skips,
        )
        _root(self._store, f"{name}.surface", digest, self._source)
        members = {
            member.name: member for member in tree.entries if isinstance(member, Entry)
        }
        self._surface_members[name] = members
        return members

    def observation(self, name: str, version: str) -> Observation:
        """The version's observation, its surface read from the index's surface tree.

        Raises:
            CatalogueError: when the version was never read, or its
                blobs cannot be read.
        """
        listed = self[name]
        if version not in listed.versions:
            read = ", ".join(listed.versions) or "none"
            raise CatalogueError(
                f"{name} {version}: never read; the versions read are {read}"
            )
        where = f"{self._source} {name} {version}"
        try:
            members = self._load_surface_members(name)
        except CatalogueError as error:
            if isinstance(error.__cause__, MissingObject) and self.refresh(name):
                return self.observation(name, version)
            raise
        member = members.get(version)
        if member is None:
            raise CatalogueError(f"{where}: the version was never read")
        try:
            parts = {
                p.name: p
                for p in _tree(
                    self._store,
                    member.digest,
                    where=where,
                    retry_http=self.retry_http,
                    skips=self.skips,
                ).entries
            }
        except CatalogueError as error:
            if isinstance(error.__cause__, MissingObject) and self.refresh(name):
                return self.observation(name, version)
            raise
        seen = parts.get("observation")
        surface = parts.get("surface")
        if not isinstance(seen, Entry) or not isinstance(surface, Entry):
            raise CatalogueError(f"{where}: the version was never read")
        try:
            about = cbor.decode(
                _read_object(
                    self._store,
                    seen.digest,
                    retry_http=self.retry_http,
                    skips=self.skips,
                )
            )
            verbs = cbor.decode(
                _read_object(
                    self._store,
                    surface.digest,
                    retry_http=self.retry_http,
                    skips=self.skips,
                )
            )
        except Exception as error:
            if isinstance(error, MissingObject) and self.refresh(name):
                return self.observation(name, version)
            raise CatalogueError(
                f"{where}: the surface cannot be read{_hint(error)}: {error}"
            ) from error
        if not isinstance(about, dict) or not isinstance(verbs, dict):
            raise CatalogueError(f"{where}: the surface is not one")
        return Observation(
            version,
            str(about.get("date", "")),
            tuple(str(p) for p in about.get("platforms", ())),
            int(about.get("extractor", 0) or 0),
            str(about.get("help", "")),
            verbs,
            {
                str(verb): {
                    str(o): tuple(str(w) for w in who) for o, who in options.items()
                }
                for verb, options in (about.get("absent") or {}).items()
                if isinstance(options, dict)
            },
        )

    def __iter__(self) -> Iterator[str]:
        return iter(self._entries)

    def __len__(self) -> int:
        return len(self._entries)


def is_records(source: str) -> bool:
    """Whether *source* is a directory of records rather than an index.

    A directory with no pointer file and record files in it; a URL never.
    """
    if "://" in source:
        return False
    directory = Path(source)
    return not (directory / POINTER).is_file() and bool(records_in(directory))


def records_source(
    table: Mapping[str, object], root: Path, *, override: str = ""
) -> Path | None:
    """Resolved local records directory from ``[toolroom] records`` (or *override*)."""
    raw = override or str(table.get("records", ""))
    if not raw:
        return None
    candidate = Path(raw)
    return candidate if candidate.is_absolute() else root / candidate


def index_label(table: Mapping[str, object]) -> str:
    """Portable label of *table*'s primary catalogue for lock and collision messages."""
    if "index" not in table:
        return DEFAULT_INDEX
    declared = table["index"]
    return declared if isinstance(declared, str) and declared else DEFAULT_INDEX


def sources_from_table(table: Mapping[str, object], root: Path) -> tuple[Source, ...]:
    """The mirror tiers from ``[toolroom] sources``: folders under *root* or URLs."""
    declared = cast("list[str]", table.get("sources", ()))
    found: list[Source] = []
    for entry in declared:
        if "://" in entry:
            found.append(HttpSource(entry))
        else:
            found.append(FolderSource(root / entry))
    return tuple(found)


def source_mark(source: str) -> str:
    """One-digest fingerprint of *source* (records tree or index pointer)."""
    if is_records(source):
        return tree_fingerprint([source])
    return str(
        digest_of(
            json.dumps(
                read_pointer(source),
                sort_keys=True,
                separators=(",", ":"),
                ensure_ascii=False,
            ).encode("utf-8")
        )
    )


def index_source(table: Mapping[str, object], root: Path) -> str:
    """Where a workspace reads its catalogue, as its ``[toolroom] index`` names it.

    Defaults to `DEFAULT_INDEX` (the published tool index) when
    ``[toolroom] index`` is omitted. A URL is read as an index; a path,
    relative to *root*, is a directory holding an index or the records
    that build one.

    Raises:
        CatalogueError: when ``index`` is present but not a non-empty string.
    """
    if "index" not in table:
        return DEFAULT_INDEX
    declared = table["index"]
    if not isinstance(declared, str) or not declared:
        raise CatalogueError(
            "[toolroom] index names no source; set it to the"
            " published index's URL, a directory holding an index or records,"
            " or omit it to use the published index"
        )
    if "://" in declared:
        return declared
    return str(root / declared)


def read_pointer(source: str) -> dict[str, Any]:
    """The pointer document at *source*, a directory or an HTTP base URL.

    Raises:
        CatalogueError: when no pointer can be read there, or what is
            read is not one.
    """
    return _read_pointer(source)


def build_current(index: Path, records: Path | None = None) -> bool:
    """Whether the index at *index* stands as its build record fingerprints it.

    The build writes `build.json` beside the pointer with a stat fingerprint
    (and an optional relative records path when *records* shares a local
    ancestor with *index*). Current means the pointer is there, the record
    reads, and the fingerprint stands; anything else, an absent record
    included, is not current. Stats alone are read, so the answer costs
    milliseconds and a caller can skip a build, or the spawn of one,
    without reading a record.
    """
    try:
        held = json.loads((index / BUILD_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    if not isinstance(held, dict) or not (index / POINTER).is_file():
        return False
    rec = held.get("records")
    if not isinstance(rec, dict):
        return False
    if records is not None:
        target = records
    else:
        raw_path = rec.get("path")
        if not isinstance(raw_path, str) or not raw_path:
            return False
        candidate = Path(raw_path)
        target = candidate if candidate.is_absolute() else (index / candidate).resolve()
    return bool(tree_fingerprint([target]) == rec.get("fingerprint"))


def _invoke_catalogue_reader(
    reader: Callable[..., Catalogue],
    source: str,
    index_key: str | Sequence[str],
) -> Catalogue:
    """Call *reader* with *index_key*, refusing if it would drop a configured key."""
    sig = inspect.signature(reader)
    params = list(sig.parameters.values())
    accepts_kw = "index_key" in sig.parameters or any(
        p.kind == inspect.Parameter.VAR_KEYWORD for p in params
    )
    if accepts_kw:
        return reader(source, index_key=index_key)
    positional = [
        p
        for p in params
        if p.kind
        in (
            inspect.Parameter.POSITIONAL_ONLY,
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
        )
    ]
    has_var_pos = any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in params)
    if len(positional) >= 2 or has_var_pos:
        return reader(source, index_key)
    has_key = bool(index_key.strip() if isinstance(index_key, str) else any(index_key))
    if has_key:
        raise CatalogueError(
            "[toolroom] index-key is configured, but the catalogue reader does not"
            " accept index_key"
        )
    return reader(source)


def _effective_index_keys(
    source: str, index_key: str | Sequence[str]
) -> tuple[str, ...]:
    """Pinned root public keys for *source*, or empty for unsigned local."""
    if isinstance(index_key, str):
        if index_key.strip():
            return tuple(k.strip() for k in index_key.split(",") if k.strip())
    elif index_key:
        return tuple(
            k.strip() for entry in index_key for k in entry.split(",") if k.strip()
        )
    if urlparse(source).scheme in ("http", "https"):
        return DEFAULT_INDEX_KEYS
    return ()


def _read_pointer(source: str) -> dict[str, Any]:
    parsed = urlparse(source)
    try:
        if parsed.scheme in ("http", "https"):
            from livery.toolroom.env._engine import download

            text = download(source.rstrip("/") + "/" + POINTER).decode("utf-8")
        else:
            text = (Path(source) / POINTER).read_text(encoding="utf-8")
        found = json.loads(text)
    except (OSError, ValueError, Unreachable) as error:
        raise CatalogueError(f"{source}: no pointer can be read ({error})") from None
    if (
        not isinstance(found, dict)
        or found.get("schema") != POINTER_SCHEMA
        or not isinstance(found.get("tools"), dict)
    ):
        raise CatalogueError(
            f"{source}: {POINTER} is not a pointer document of schema {POINTER_SCHEMA}"
        )
    return found


_INDEX_STATE_FILE = "state.json"


def _is_not_found(error: BaseException) -> bool:
    """Whether *error* represents an HTTP 404 (absent file) rather than a 5xx/fault."""
    if isinstance(error, Unreachable):
        return error.status == 404
    return "404" in str(error)


def _read_keys(source: str) -> dict[str, Any] | None:
    """Read optional `keys.json` beside `pointer.json`, or `None` when absent."""
    parsed = urlparse(source)
    try:
        if parsed.scheme in ("http", "https"):
            from livery.toolroom.env._engine import download

            try:
                text = download(source.rstrip("/") + "/" + KEYS_FILE).decode("utf-8")
            except (OSError, Unreachable) as error:
                if _is_not_found(error):
                    return None
                raise CatalogueError(
                    f"{source}: {KEYS_FILE} fetch failed ({error})"
                ) from None
        else:
            path = Path(source) / KEYS_FILE
            if not path.is_file():
                return None
            text = path.read_text(encoding="utf-8")
        found = json.loads(text)
    except CatalogueError:
        raise
    except (OSError, ValueError) as error:
        raise CatalogueError(
            f"{source}: {KEYS_FILE} cannot be read ({error})"
        ) from None
    if not isinstance(found, dict):
        raise CatalogueError(f"{source}: {KEYS_FILE} is not a JSON object")
    return found


def _needs_keys_doc(pointer: Mapping[str, Any], root_keys: Sequence[str]) -> bool:
    """Whether *pointer* carries a signature from a key outside *root_keys*."""
    sigs = pointer.get("signatures")
    if not isinstance(sigs, list):
        return False
    root_kids = {key_id(k) for k in parse_root_keys(root_keys)}
    for entry in sigs:
        if (
            isinstance(entry, dict)
            and entry.get("alg") in (SIGNATURE_ALG, SSH_SIGNATURE_ALG, SK_SIGNATURE_ALG)
            and entry.get("keyid") not in root_kids
        ):
            return True
    return False


def _doc_version(document: Mapping[str, Any] | None) -> int:
    if document is None:
        return 0
    raw = document.get("version")
    if isinstance(raw, int) and not isinstance(raw, bool) and raw > 0:
        return raw
    return 0


def _atomic_write_json(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.parent / f".{path.name}.{uuid.uuid4().hex[:8]}"
    tmp.write_text(json.dumps(payload, sort_keys=True), encoding="utf-8")
    os.replace(tmp, path)


def _read_index_state(index_dir: Path) -> tuple[int, int]:
    path = index_dir / _INDEX_STATE_FILE
    if not path.is_file():
        return 0, 0
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return 0, 0
    if not isinstance(data, dict):
        return 0, 0
    raw_k = data.get("keys_version", 0)
    raw_p = data.get("pointer_version", 0)
    keys_ver = (
        raw_k
        if isinstance(raw_k, int) and not isinstance(raw_k, bool) and raw_k > 0
        else 0
    )
    ptr_ver = (
        raw_p
        if isinstance(raw_p, int) and not isinstance(raw_p, bool) and raw_p > 0
        else 0
    )
    return keys_ver, ptr_ver


def _read_cached_index(
    source: str, index_dir: Path
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    ptr_path = index_dir / POINTER
    if not ptr_path.is_file():
        raise CatalogueError(
            f"{source}: offline mode has no cached verified {POINTER} in {index_dir};"
            " run online once to populate the local cache"
        )
    try:
        pointer = json.loads(ptr_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise CatalogueError(
            f"{source}: cached {POINTER} cannot be read ({error})"
        ) from None
    if (
        not isinstance(pointer, dict)
        or pointer.get("schema") != POINTER_SCHEMA
        or not isinstance(pointer.get("tools"), dict)
    ):
        raise CatalogueError(
            f"{source}: cached {POINTER} is not a pointer document of schema"
            f" {POINTER_SCHEMA}"
        )
    keys_path = index_dir / KEYS_FILE
    keys_doc: dict[str, Any] | None = None
    if keys_path.is_file():
        try:
            loaded_keys = json.loads(keys_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as error:
            raise CatalogueError(
                f"{source}: cached {KEYS_FILE} cannot be read ({error})"
            ) from None
        if not isinstance(loaded_keys, dict):
            raise CatalogueError(f"{source}: cached {KEYS_FILE} is not a JSON object")
        keys_doc = loaded_keys
    return pointer, keys_doc


def _write_cached_index(
    source: str,
    index_dir: Path,
    pointer: Mapping[str, Any],
    keys_doc: Mapping[str, Any] | None,
    *,
    prev_keys_version: int,
    prev_pointer_version: int,
) -> None:
    _atomic_write_json(index_dir / POINTER, pointer)
    if keys_doc is not None:
        _atomic_write_json(index_dir / KEYS_FILE, keys_doc)
    _atomic_write_json(
        index_dir / _INDEX_STATE_FILE,
        {
            "source": source.rstrip("/") if "://" in source else source,
            "keys_version": max(prev_keys_version, _doc_version(keys_doc)),
            "pointer_version": max(prev_pointer_version, _doc_version(pointer)),
        },
    )


def _read_verified_pointer(
    source: str,
    verify_keys: tuple[str, ...],
    *,
    home: Home,
    offline: bool = False,
) -> dict[str, Any]:
    """Read `pointer.json` from *source* or *home*'s cache when offline and verify."""
    is_http = urlparse(source).scheme in ("http", "https")
    if offline and is_http:
        idx_dir = home.index_dir(source)
        pointer, keys_doc = _read_cached_index(source, idx_dir)
        min_keys_ver, min_ptr_ver = _read_index_state(idx_dir)
        try:
            verify_pointer(
                pointer,
                verify_keys,
                keys_doc=keys_doc if _needs_keys_doc(pointer, verify_keys) else None,
                min_version=min_ptr_ver,
                min_keys_version=min_keys_ver,
            )
        except SignatureError as error:
            raise CatalogueError(f"{source}: {error}") from error
        return pointer

    pointer = _read_pointer(source)
    if not verify_keys:
        return pointer
    try:
        keys_doc = _read_keys(source) if _needs_keys_doc(pointer, verify_keys) else None
    except SignatureError as error:
        raise CatalogueError(f"{source}: {error}") from error
    idx_dir = home.index_dir(source)
    with exclusive(home.locks / f"index-{idx_dir.name}.lock"):
        min_keys_ver, min_ptr_ver = _read_index_state(idx_dir)
        try:
            verify_pointer(
                pointer,
                verify_keys,
                keys_doc=keys_doc,
                min_version=min_ptr_ver,
                min_keys_version=min_keys_ver,
            )
        except SignatureError as error:
            raise CatalogueError(f"{source}: {error}") from error
        _write_cached_index(
            source,
            idx_dir,
            pointer,
            keys_doc,
            prev_keys_version=min_keys_ver,
            prev_pointer_version=min_ptr_ver,
        )
    return pointer


def _parse_core(
    name: str,
    data: Any,
    deployments: dict[tuple[str, str, str], Deployment],
    *,
    where: str,
) -> Listed:
    """Decode one tool's core blob into `Listed` and populate *deployments*."""
    if not isinstance(data, dict) or "tool" not in data or "versions" not in data:
        raise CatalogueError(f"{where}: the core blob names no tool or versions")
    try:
        record = Record.from_json(data["tool"], where=f"{where} tool")
    except RecordError as error:
        raise CatalogueError(
            f"{where}: the tool's axis cannot be read: {error}"
        ) from error
    raw_versions = data["versions"]
    if not isinstance(raw_versions, list):
        raise CatalogueError(f"{where}: versions is not a list")
    versions: list[str] = []
    hosts: dict[str, dict[str, Digest]] = {}
    yanked: dict[str, str] = {}
    published_at: dict[str, str] = {}
    dates: dict[str, str] = {}
    provenance: dict[str, dict[str, Any]] = {}
    for entry in raw_versions:
        if not isinstance(entry, dict) or not isinstance(entry.get("version"), str):
            raise CatalogueError(f"{where}: a version entry is not one")
        version = entry["version"]
        versions.append(version)
        if isinstance(entry.get("yanked"), str) and entry["yanked"]:
            yanked[version] = entry["yanked"]
        if isinstance(entry.get("published-at"), str) and entry["published-at"]:
            published_at[version] = entry["published-at"]
        if isinstance(entry.get("date"), str) and entry["date"]:
            dates[version] = entry["date"]
        if isinstance(entry.get("provenance"), dict) and entry["provenance"]:
            provenance[version] = dict(entry["provenance"])
        raw_hosts = entry.get("hosts", {})
        if not isinstance(raw_hosts, dict):
            raise CatalogueError(f"{where} {version}: hosts is not an object")
        version_hosts: dict[str, Digest] = {}
        for host, raw_dep in raw_hosts.items():
            try:
                dep = Deployment.from_json(raw_dep, where=f"{where} {version} {host}")
            except RecordError as error:
                raise CatalogueError(
                    f"{where} {version} {host}: invalid deployment: {error}"
                ) from error
            deployments[(name, version, str(host))] = dep
            version_hosts[str(host)] = dep.digest()
        hosts[version] = version_hosts
    return Listed(
        name,
        record.kind,
        record.description,
        tuple(versions),
        hosts,
        package=record.package,
        mode=record.mode,
        min_version=record.min_version,
        runtime=record.runtime,
        yanked=yanked,
        published_at=published_at,
        dates=dates,
        provenance=provenance,
        verify=dict(record.verify),
        allowed_origins=record.allowed_origins,
    )


def _root(store: ObjectStore, name: str, digest: Digest, source: str) -> None:
    """Name a tool's fetched index object under ``tools/index/<name>`` to keep it."""
    from livery.toolroom.env._engine import BY
    from livery.toolroom.env._home import TOOLS

    path = f"index/{name}"
    try:
        current = store.ref(TOOLS, path)
        if current != digest:
            store.set_ref(
                TOOLS, path, digest, previous=current, by=BY, meta={"source": source}
            )
    except (LockTimeout, StoreError, OSError):
        return


def _source_of(source: str) -> Source:
    parsed = urlparse(source)
    if parsed.scheme in ("http", "https"):
        return HttpSource(source)
    return FolderSource(Path(source))


_HTTP_STATUS = re.compile(r": HTTP (\d{3})$")


def _parse_pointer_entries(
    source: str, pointer: dict[str, Any]
) -> dict[str, dict[str, Any]]:
    entries: dict[str, dict[str, Any]] = {}
    for name, entry in sorted(pointer["tools"].items()):
        if not isinstance(entry, dict) or not isinstance(entry.get("core"), str):
            raise CatalogueError(f"{source}: the pointer's entry for {name} is not one")
        if "surface" in entry and not isinstance(entry["surface"], str):
            raise CatalogueError(f"{source}: the pointer's entry for {name} is not one")
        entries[str(name)] = entry
    return entries


def _transient_skip(skips: list[str]) -> bool:
    """Whether the last HTTP skip recorded by strongroom is worth retrying."""
    if not skips:
        return False
    match = _HTTP_STATUS.search(skips[-1])
    if match is None:
        return True
    status = int(match[1])
    return status in (408, 429) or 500 <= status < 600


def _not_found_skip(skips: list[str]) -> bool:
    """Whether the last HTTP skip recorded by strongroom was HTTP 404."""
    if not skips:
        return False
    match = _HTTP_STATUS.search(skips[-1])
    return match is not None and int(match[1]) == 404


def _hint(error: BaseException) -> str:
    """Append a stale-index hint when *error* is a missing object."""
    if isinstance(error, MissingObject):
        return " (the tool index may have moved since this snapshot; fetch it again)"
    return ""


def _read_object(
    store: ObjectStore,
    digest: Digest,
    *,
    retry_http: bool,
    skips: list[str],
) -> bytes:
    """Fetch *digest*'s bytes from *store*, retrying transient HTTP failures."""
    from livery.toolroom.env import _fetch

    attempts = _fetch.TRIES if retry_http else 1
    attempt = 0
    while True:
        attempt += 1
        skips.clear()
        try:
            return store.fetch(digest).read_bytes()
        except MissingObject:
            if attempt < attempts and _transient_skip(skips):
                _fetch.sleep(_fetch.BACKOFF * attempt)
                continue
            raise


def _tree(
    store: ObjectStore,
    digest: Digest,
    *,
    where: str,
    retry_http: bool,
    skips: list[str],
) -> Tree:
    try:
        return Tree.decode(
            _read_object(store, digest, retry_http=retry_http, skips=skips)
        )
    except Exception as error:
        raise CatalogueError(
            f"{where}: the tree {digest} cannot be read{_hint(error)}: {error}"
        ) from error
