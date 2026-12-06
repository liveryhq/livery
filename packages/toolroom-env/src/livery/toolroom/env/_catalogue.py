"""The catalogue: what a consumer resolves against, from the index or the records.

A consumer never replays a record. It reads the index, one tree per
tool with the versions in order, each host's deployment and each
version's stub, and resolves against that; the authoring site, which
holds the records that build the index, reads them directly and gets
the same catalogue. An index is read on demand: the pointer first, a
tool's tree when the tool is asked for, a version's hosts when a lock
needs them, so listing eleven locked tools costs eleven trees and
never every version of every tool. Either way a deployment's digest is the digest of
its canonical JSON, so a lock written against the records names the
same deployment a consumer fetches from the index.

Reach for [livery.toolroom.env.Catalogue.of_records][] and
[livery.toolroom.env.Catalogue.of_index][].
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, cast
from urllib.parse import urlparse

from livery.strongroom import (
    Digest,
    Entry,
    FolderSource,
    HttpSource,
    LockTimeout,
    MissingObject,
    Source,
    StoreError,
    Tree,
    canonical,
    digest_of,
)
from livery.strongroom import Store as ObjectStore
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

POINTER = "pointer.json"
"""The pointer document at an index's root, naming each tool's tree."""

POINTER_SCHEMA = 1
"""The pointer document's shape this reader understands."""

BUILD_FILE = "build.json"
"""The build's record beside the pointer: what it fingerprinted, so a gate can ask."""

DEFAULT_INDEX = "https://docs.livery.sh/tools"
"""Published tool index used by default when ``[toolroom] index`` is absent."""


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
        records: str = "",
        read_catalogue: Callable[[str], Catalogue] | None = None,
        read_records: Callable[[Path], Catalogue] | None = None,
    ) -> Catalogue:
        """The catalogue configured by *table* under *root*, layering local records.

        Reads ``[toolroom] index`` (or *index* override, defaulting to
        `DEFAULT_INDEX`), and when ``[toolroom] records`` (or *records*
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
        raw_records = records or str(table.get("records", ""))
        declared_overrides = table.get("overrides", ())
        overrides = tuple(
            str(name) for name in cast("Iterable[object]", declared_overrides)
        )
        if overrides and not raw_records:
            raise CatalogueError(
                "[toolroom] overrides requires [toolroom] records to be configured"
            )
        open_primary = read_catalogue or (
            lambda src: cls.at(src, home=home, offline=offline)
        )
        base = open_primary(primary).with_source(primary_label)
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

        From the records it is resolved; from the index it is the blob
        the tool's tree names, fetched through the sources.

        Raises:
            CatalogueError: when the version has no such host, or the
                blob cannot be read.
        """
        owner = self._delegates.get(name)
        if owner is not None:
            return owner.deployment(name, version, host)
        listed = self.listed(name)
        digest = listed.hosts.get(version, {}).get(host)
        if digest is None:
            has = ", ".join(listed.hosts.get(version, {})) or "none"
            raise CatalogueError(
                f"{name} {version}: no host {host}; the version has {has}"
            )
        held = self._deployments.get((name, version, host))
        if held is not None:
            return held
        if self._store is None:  # pragma: no cover - records fill every deployment
            raise CatalogueError(f"{name} {version} {host}: no deployment was read")
        tools = self.tools
        retry_http = isinstance(tools, _LazyTools) and tools.retry_http
        skips = tools.skips if isinstance(tools, _LazyTools) else []
        try:
            raw = _read_object(self._store, digest, retry_http=retry_http, skips=skips)
            data = json.loads(raw)
        except Exception as error:
            if (
                isinstance(error, MissingObject)
                and isinstance(tools, _LazyTools)
                and tools.refresh(name)
            ):
                return self.deployment(name, version, host)
            raise CatalogueError(
                f"{name} {version} {host}: the deployment {digest} cannot be read"
                f"{_hint(error)}: {error}"
            ) from error
        found = Deployment.from_json(data, where=f"{name} {version} {host}")
        self._deployments[(name, version, host)] = found
        return found

    def observation(self, name: str, version: str) -> Observation:
        """The CLI surface observation of *name* at *version*.

        From the records the surface is the version's resolved
        observation; from the index it is the version's `observation`
        and `surface` blobs.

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
    def at(cls, source: str, *, home: Home, offline: bool = False) -> Catalogue:
        """The catalogue at *source*, whichever it holds: records, or an index.

        A directory with no pointer file and record files in it is the
        authoring site's records; anything else, a directory with a
        pointer or an HTTP base, is an index read through *home*'s
        store. One decision, made here for every reader.
        """
        if is_records(source):
            return cls.of_records(Path(source))
        return cls.of_index(source, home=home, offline=offline)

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
            for delta in record.deltas:
                hosts[delta.version] = {}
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
            )
        return cls(tools, deployments, None, records, _source=source)

    @classmethod
    def of_index(
        cls, source: str, *, home: Home, offline: bool = False, label: str = ""
    ) -> Catalogue:
        """The catalogue of the index at *source*, a directory or an HTTP base URL.

        The pointer is read from the source; a tool's tree is fetched
        into the home's store through the source when the tool is first
        asked for, and a version's hosts when they are, so a second read
        answers from the machine and a read touches only what it needs.

        Raises:
            CatalogueError: when the pointer cannot be read or is not
                one; a tree the pointer names and cannot be fetched
                refuses when its tool is asked for.
        """
        pointer = _read_pointer(source)
        entries = _parse_pointer_entries(source, pointer)
        tier = _source_of(source)
        skips: list[str] = []
        store = home.open_store(sources=(tier,), offline=offline, progress=skips.append)
        portable = label or (source if "://" in source else "")
        return cls(
            _LazyTools(
                store,
                entries,
                source,
                retry_http=isinstance(tier, HttpSource),
                skips=skips,
            ),
            {},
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
    """The pointer's tools, each listed from its tree on first access."""

    def __init__(
        self,
        store: ObjectStore,
        entries: dict[str, dict[str, Any]],
        source: str,
        *,
        retry_http: bool = False,
        skips: list[str] | None = None,
    ) -> None:
        self._store = store
        self._entries = entries
        self._source = source
        self.retry_http = retry_http
        self.skips = skips if skips is not None else []
        self._read: dict[str, Listed] = {}
        self._members: dict[str, dict[str, Any]] = {}
        self._refreshed: set[str] = set()
        self._propagation_retries: dict[str, int] = {}

    def refresh(self, name: str) -> bool:
        """Re-read the pointer when *name*'s tree moved, or retry HTTP 404 propagation.

        When the pointer at the source moved to a new tree for *name*,
        replaces the snapshot once and returns True. When the current
        live pointer on an HTTP index names an object that returned
        HTTP 404 (CDN or deploy propagation lag), backs off for up to
        `_fetch.TRIES - 1` retries so the caller re-attempts the fetch.
        """
        from livery.toolroom.env import _fetch

        if name not in self._refreshed:
            self._refreshed.add(name)
            try:
                fresh = _parse_pointer_entries(
                    self._source, _read_pointer(self._source)
                )
            except CatalogueError:
                return False
            if fresh.get(name, {}).get("tree") != self._entries.get(name, {}).get(
                "tree"
            ):
                self._entries = fresh
                self._read.pop(name, None)
                self._members.pop(name, None)
                return True
        if not self.retry_http or not _not_found_skip(self.skips):
            return False
        attempt = self._propagation_retries.get(name, 0) + 1
        if attempt >= _fetch.TRIES:
            return False
        self._propagation_retries[name] = attempt
        _fetch.sleep(_fetch.BACKOFF * attempt)
        return True

    def _refresh_members(self, name: str) -> dict[str, Any] | None:
        if not self.refresh(name):
            return None
        if name not in self._members:
            self._load(name)
        return self._members.get(name)

    def _load(self, name: str) -> Listed:
        entry = self._entries[name]
        where = f"{self._source} {name}"
        digest = Digest.parse(entry["tree"])
        try:
            tree = _tree(
                self._store,
                digest,
                where=where,
                retry_http=self.retry_http,
                skips=self.skips,
            )
            _root(self._store, name, digest, self._source)
            self._members[name] = {member.name: member for member in tree.entries}
            held = _listed(
                self._store,
                name,
                tree,
                where=where,
                retry_http=self.retry_http,
                skips=self.skips,
                refresh=lambda: self._refresh_members(name),
            )
        except CatalogueError as error:
            if isinstance(error.__cause__, MissingObject) and self.refresh(name):
                return self._load(name)
            raise
        self._read[name] = held
        return held

    def __getitem__(self, name: str) -> Listed:
        held = self._read.get(name)
        if held is None:
            held = self._load(name)
        return held

    def observation(self, name: str, version: str) -> Observation:
        """The version's observation, its surface read from the index.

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
        member = self._members[name].get(version)
        if not isinstance(member, Entry):
            raise CatalogueError(f"{where}: the tree has no entry for {version}")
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
            about = json.loads(
                _read_object(
                    self._store,
                    seen.digest,
                    retry_http=self.retry_http,
                    skips=self.skips,
                )
            )
            verbs = json.loads(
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


class _LazyHosts(Mapping[str, Mapping[str, Digest]]):
    """Per version the hosts' deployment digests; a version's tree is read on access."""

    def __init__(
        self,
        store: ObjectStore,
        members: dict[str, Any],
        versions: tuple[str, ...],
        where: str,
        *,
        retry_http: bool,
        skips: list[str],
        refresh: Callable[[], dict[str, Any] | None],
    ) -> None:
        self._store = store
        self._members = members
        self._versions = versions
        self._where = where
        self._retry_http = retry_http
        self._skips = skips
        self._refresh = refresh
        self._read: dict[str, dict[str, Digest]] = {}

    def __getitem__(self, version: str) -> Mapping[str, Digest]:
        if version not in self._versions:
            raise KeyError(version)
        held = self._read.get(version)
        if held is None:
            while True:
                try:
                    held = _hosts_of(
                        self._store,
                        self._members,
                        version,
                        where=self._where,
                        retry_http=self._retry_http,
                        skips=self._skips,
                    )
                    break
                except CatalogueError as error:
                    if isinstance(error.__cause__, MissingObject):
                        fresh = self._refresh()
                        if fresh is not None:
                            self._members = fresh
                            continue
                    raise
            self._read[version] = held
        return held

    def __iter__(self) -> Iterator[str]:
        return iter(self._versions)

    def __len__(self) -> int:
        return len(self._versions)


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
    return str(digest_of(canonical(read_pointer(source))))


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


def build_current(index: Path) -> bool:
    """Whether the index at *index* stands as its build record fingerprints it.

    The build writes `build.json` beside the pointer, naming the records
    directory with a stat fingerprint. Current means the pointer is
    there, the record reads, and the fingerprint stands; anything else,
    an absent record included, is not current. Stats alone are read, so the answer costs
    milliseconds and a caller can skip a build, or the spawn of one,
    without reading a record.
    """
    try:
        held = json.loads((index / BUILD_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    if not isinstance(held, dict) or not (index / POINTER).is_file():
        return False
    records = held.get("records")
    if not isinstance(records, dict) or not isinstance(records.get("path"), str):
        return False
    return bool(tree_fingerprint([records["path"]]) == records.get("fingerprint"))


def _read_pointer(source: str) -> dict[str, Any]:
    parsed = urlparse(source)
    try:
        if parsed.scheme in ("http", "https"):
            from livery.toolroom.env._engine import download

            text = download(source.rstrip("/") + "/" + POINTER).decode("utf-8")
        else:
            text = (Path(source) / POINTER).read_text(encoding="utf-8")
        found = json.loads(text)
    except (OSError, ValueError) as error:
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


def _root(store: ObjectStore, name: str, digest: Digest, source: str) -> None:
    """Name the tool's index tree under ``tools/index/<name>``, so a sweep keeps it.

    A tree the catalogue fetched is reached by nothing else: the next
    sweep would evict it with the record, the versions and the surfaces
    inside it, and the next read would fetch them all again. The ref
    moves by compare-and-swap when the pointer names another tree. A
    ref that cannot be written leaves the read standing; the next read
    roots it.
    """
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
        if not isinstance(entry, dict) or not isinstance(entry.get("tree"), str):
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


def _listed(
    store: ObjectStore,
    name: str,
    tree: Tree,
    *,
    where: str,
    retry_http: bool,
    skips: list[str],
    refresh: Callable[[], dict[str, Any] | None],
) -> Listed:
    by_name = {member.name: member for member in tree.entries}
    axis = by_name.get("tool")
    order = by_name.get("versions")
    if not isinstance(axis, Entry) or not isinstance(order, Entry):
        raise CatalogueError(f"{where}: the tool's tree names no tool or versions")
    try:
        record = Record.from_json(
            json.loads(
                _read_object(store, axis.digest, retry_http=retry_http, skips=skips)
            ),
            where=f"{where} tool",
        )
        versions = json.loads(
            _read_object(store, order.digest, retry_http=retry_http, skips=skips)
        )
    except (MissingObject, RecordError, ValueError, OSError) as error:
        raise CatalogueError(
            f"{where}: the tool's axis cannot be read{_hint(error)}: {error}"
        ) from error
    if not isinstance(versions, list) or not all(isinstance(v, str) for v in versions):
        raise CatalogueError(f"{where}: the versions blob is not a list of strings")
    hosts = _LazyHosts(
        store,
        dict(by_name),
        tuple(versions),
        where,
        retry_http=retry_http,
        skips=skips,
        refresh=refresh,
    )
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
    )


def _hosts_of(
    store: ObjectStore,
    members: dict[str, Any],
    version: str,
    *,
    where: str,
    retry_http: bool,
    skips: list[str],
) -> dict[str, Digest]:
    """The hosts' deployment digests of *version*, from its tree under the tool's."""
    member = members.get(version)
    if not isinstance(member, Entry):
        raise CatalogueError(f"{where}: the tree has no entry for {version}")
    found: dict[str, Digest] = {}
    version_tree = _tree(
        store,
        member.digest,
        where=f"{where} {version}",
        retry_http=retry_http,
        skips=skips,
    )
    for part in version_tree.entries:
        if part.name == "hosts" and isinstance(part, Entry):
            for host in _tree(
                store,
                part.digest,
                where=f"{where} {version} hosts",
                retry_http=retry_http,
                skips=skips,
            ).entries:
                if isinstance(host, Entry):
                    found[host.name] = host.digest
    return found
