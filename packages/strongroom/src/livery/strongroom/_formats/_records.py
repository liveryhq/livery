"""CBOR record codecs: Tombstone, TierListing, WriterLease, PrunedCut, View records."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime
from typing import Final, Literal, cast

from livery.strongroom import cbor
from livery.strongroom._digest import Digest
from livery.strongroom._errors import FormatError
from livery.strongroom._formats._annotation import validate_prefix
from livery.strongroom._formats._check import check_digest as _check_digest
from livery.strongroom._formats._check import check_str as _check_str
from livery.strongroom._formats._check import check_uint as _check_uint
from livery.strongroom._formats._check import decode_map as _decode_map
from livery.strongroom._formats._tree import ConflictTerm, validate_conflict_terms

SubjectKind = Literal["person", "call", "receipt", "code"]
"""Identity slot kind carried by a `Subject` record."""
SUBJECT_KINDS: Final[tuple[SubjectKind, ...]] = ("person", "call", "receipt", "code")
_TIMESTAMP = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z\Z", re.ASCII)


@dataclass(frozen=True)
class Subject:
    """A subject identity slot: person, call key, receipt digest, or code digest."""

    kind: SubjectKind
    value: str

    def __post_init__(self) -> None:
        if self.kind not in SUBJECT_KINDS:
            known = ", ".join(SUBJECT_KINDS)
            raise FormatError(
                f"subject.kind {self.kind!r} is not one of {known}",
                code="unknown_kind",
            )
        if not isinstance(self.value, str) or not self.value:
            raise FormatError("subject.value is empty", code="empty_collection")
        if self.kind in ("receipt", "code"):
            Digest.parse(self.value)


def check_timestamp(value: str, *, where: str = "timestamp") -> str:
    """Validate an exact 20-byte ASCII RFC 3339 UTC timestamp (YYYY-MM-DDTHH:MM:SSZ)."""
    if (
        not isinstance(value, str)
        or _TIMESTAMP.match(value) is None
        or len(value.encode("utf-8")) != 20
    ):
        raise FormatError(
            f"{where} {value!r} must be exact 20-byte UTC YYYY-MM-DDTHH:MM:SSZ",
            code="invalid_timestamp",
        )
    try:
        datetime.strptime(value[:-1], "%Y-%m-%dT%H:%M:%S")
    except ValueError as error:
        raise FormatError(
            f"{where} {value!r} is invalid: {error}", code="invalid_timestamp"
        ) from None
    return value


def _check_subject(kind: object, value: object, where: str) -> tuple[str, str]:
    k = _check_str(kind, f"{where}.kind")
    if k not in SUBJECT_KINDS:
        raise FormatError(f"{where}.kind {k!r} is invalid", code="unknown_kind")
    v = _check_str(value, f"{where}.value")
    return (k, v)


@dataclass(frozen=True)
class Tombstone:
    """Authoritative erasure record placed beside a removed object."""

    digest: bytes
    at_ns: int
    by_kind: str
    by_value: str
    reason: str
    superseded_by: bytes | None = None

    def __post_init__(self) -> None:
        _check_digest(self.digest, "tombstone.digest")
        _check_uint(self.at_ns, "tombstone.at_ns")
        _check_subject(self.by_kind, self.by_value, "tombstone.by")
        _check_str(self.reason, "tombstone.reason")
        if self.superseded_by is not None:
            _check_digest(self.superseded_by, "tombstone.superseded_by")

    def encode(self) -> bytes:
        payload: dict[str, cbor.Value] = {
            "digest": self.digest,
            "at_ns": self.at_ns,
            "by_kind": self.by_kind,
            "by_value": self.by_value,
            "reason": self.reason,
        }
        if self.superseded_by is not None:
            payload["superseded_by"] = self.superseded_by
        return cbor.encode(payload)

    @classmethod
    def decode(cls, data: bytes) -> Tombstone:
        try:
            raw = cbor.decode(data)
        except cbor.CodecError as error:
            raise FormatError(
                f"tombstone CBOR is invalid: {error}", code="invalid_cbor"
            ) from None
        if type(raw) is not dict:
            raise FormatError("tombstone must be a CBOR map", code="invalid_format")
        required = {"digest", "at_ns", "by_kind", "by_value", "reason"}
        allowed = required | {"superseded_by"}
        keys = set(raw)
        if not required.issubset(keys) or not keys.issubset(allowed):
            raise FormatError("tombstone has invalid keys", code="invalid_key")
        sup = raw.get("superseded_by")
        return cls(
            digest=_check_digest(raw["digest"], "tombstone.digest"),
            at_ns=_check_uint(raw["at_ns"], "tombstone.at_ns"),
            by_kind=_check_str(raw["by_kind"], "tombstone.by.kind"),
            by_value=_check_str(raw["by_value"], "tombstone.by.value"),
            reason=_check_str(raw["reason"], "tombstone.reason"),
            superseded_by=None
            if sup is None
            else _check_digest(sup, "tombstone.superseded_by"),
        )


def _check_sparse_paths(paths: tuple[str, ...], where: str) -> None:
    prev: bytes | None = None
    for entry in paths:
        if type(entry) is not str or not entry:
            raise FormatError(
                f"{where} entries must be non-empty relative paths",
                code="invalid_path",
            )
        validate_prefix(entry)
        encoded = entry.encode("utf-8")
        if prev is not None and encoded <= prev:
            raise FormatError(
                f"{where} must be strictly sorted by UTF-8 bytes",
                code="unsorted_entries",
            )
        prev = encoded


def _decode_sparse_paths(raw: cbor.Value, where: str) -> tuple[str, ...]:
    if type(raw) is not list:
        raise FormatError(
            f"{where} must be a list of relative paths", code="invalid_format"
        )
    return tuple(_check_str(item, f"{where}[]") for item in raw)


@dataclass(frozen=True)
class TierListing:
    """Static remote tier listing of published pack `.idx` and loose objects."""

    store_id: bytes
    packs: tuple[str, ...]
    loose: tuple[bytes, ...]
    pack_sizes: dict[str, int] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if type(self.store_id) is not bytes or len(self.store_id) != 16:
            raise FormatError(
                "listing.store_id must be 16 bytes", code="invalid_digest"
            )
        if any(type(name) is not str or not name for name in self.packs):
            raise FormatError(
                "listing.packs entries must be non-empty strings", code="invalid_format"
            )
        if list(self.packs) != sorted(set(self.packs)):
            raise FormatError(
                "listing.packs must be strictly sorted and unique",
                code="unsorted_entries",
            )
        for digest in self.loose:
            _check_digest(digest, "listing.loose[]")
        if list(self.loose) != sorted(set(self.loose)):
            raise FormatError(
                "listing.loose must be strictly sorted and unique",
                code="unsorted_entries",
            )
        if type(self.pack_sizes) is not dict:
            raise FormatError("listing.pack_sizes must be a map", code="invalid_format")
        pack_set = set(self.packs)
        for name, size in self.pack_sizes.items():
            if type(name) is not str or name not in pack_set:
                raise FormatError(
                    f"listing.pack_sizes key {name!r} is not listed in listing.packs",
                    code="invalid_key",
                )
            _check_uint(size, f"listing.pack_sizes[{name!r}]")

    def encode(self) -> bytes:
        payload: dict[str, cbor.Value] = {
            "store_id": self.store_id,
            "packs": list(self.packs),
            "loose": list(self.loose),
        }
        if self.pack_sizes:
            payload["pack_sizes"] = dict(self.pack_sizes)
        return cbor.encode(payload)

    @classmethod
    def decode(cls, data: bytes) -> TierListing:
        try:
            raw = cbor.decode(data)
        except cbor.CodecError as error:
            raise FormatError(
                f"listing CBOR is invalid: {error}", code="invalid_cbor"
            ) from None
        if type(raw) is not dict:
            raise FormatError("listing must be a CBOR map", code="invalid_format")
        required = {"store_id", "packs", "loose"}
        allowed = required | {"pack_sizes"}
        keys = set(raw)
        if not required.issubset(keys) or not keys.issubset(allowed):
            raise FormatError("listing has invalid keys", code="invalid_key")
        store_id = raw["store_id"]
        packs_raw = raw["packs"]
        loose_raw = raw["loose"]
        if type(store_id) is not bytes:
            raise FormatError("listing.store_id must be bytes", code="invalid_format")
        if type(packs_raw) is not list or type(loose_raw) is not list:
            raise FormatError(
                "listing.packs and listing.loose must be lists", code="invalid_format"
            )
        packs = tuple(_check_str(item, "listing.packs[]") for item in packs_raw)
        loose = tuple(_check_digest(item, "listing.loose[]") for item in loose_raw)
        pack_sizes: dict[str, int] = {}
        if "pack_sizes" in raw:
            sizes_raw = raw["pack_sizes"]
            if type(sizes_raw) is not dict:
                raise FormatError(
                    "listing.pack_sizes must be a CBOR map", code="invalid_format"
                )
            for name, size in sizes_raw.items():
                key = _check_str(name, "listing.pack_sizes key")
                pack_sizes[key] = _check_uint(size, f"listing.pack_sizes[{key!r}]")
        return cls(
            store_id=store_id,
            packs=packs,
            loose=loose,
            pack_sizes=pack_sizes,
        )


@dataclass(frozen=True)
class WriterLease:
    """Active writer epoch lease recorded under `index/writers/`."""

    writer_id: str
    pid: int
    epoch_ns: int
    token: str
    proc_start: int | None = None

    def __post_init__(self) -> None:
        _check_str(self.writer_id, "lease.writer_id")
        _check_uint(self.pid, "lease.pid")
        _check_uint(self.epoch_ns, "lease.epoch_ns")
        _check_str(self.token, "lease.token")
        if self.proc_start is not None:
            _check_uint(self.proc_start, "lease.proc_start")

    def encode(self) -> bytes:
        payload: dict[str, cbor.Value] = {
            "writer_id": self.writer_id,
            "pid": self.pid,
            "epoch_ns": self.epoch_ns,
            "token": self.token,
        }
        if self.proc_start is not None:
            payload["proc_start"] = self.proc_start
        return cbor.encode(payload)

    @classmethod
    def decode(cls, data: bytes) -> WriterLease:
        try:
            raw = cbor.decode(data)
        except cbor.CodecError as error:
            raise FormatError(
                f"lease CBOR is invalid: {error}", code="invalid_cbor"
            ) from None
        if type(raw) is not dict:
            raise FormatError("lease must be a CBOR map", code="invalid_format")
        required = {"writer_id", "pid", "epoch_ns", "token"}
        allowed = required | {"proc_start"}
        keys = set(raw)
        if not required.issubset(keys) or not keys.issubset(allowed):
            raise FormatError("lease has invalid keys", code="invalid_key")
        proc_start = (
            _check_uint(raw["proc_start"], "lease.proc_start")
            if "proc_start" in raw
            else None
        )
        return cls(
            writer_id=_check_str(raw["writer_id"], "lease.writer_id"),
            pid=_check_uint(raw["pid"], "lease.pid"),
            epoch_ns=_check_uint(raw["epoch_ns"], "lease.epoch_ns"),
            token=_check_str(raw["token"], "lease.token"),
            proc_start=proc_start,
        )


@dataclass(frozen=True)
class PrunedCut:
    """Local shallow-history marker under `index/pruned/<hex>.cbor`."""

    version_digest: bytes
    namespace: str
    pruned_at_ns: int

    def __post_init__(self) -> None:
        _check_digest(self.version_digest, "pruned.version_digest")
        _check_str(self.namespace, "pruned.namespace")
        _check_uint(self.pruned_at_ns, "pruned.pruned_at_ns")

    def encode(self) -> bytes:
        return cbor.encode(
            {
                "version_digest": self.version_digest,
                "namespace": self.namespace,
                "pruned_at_ns": self.pruned_at_ns,
            }
        )

    @classmethod
    def decode(cls, data: bytes) -> PrunedCut:
        raw = _decode_map(
            data, {"version_digest", "namespace", "pruned_at_ns"}, "pruned"
        )
        return cls(
            version_digest=_check_digest(
                raw["version_digest"], "pruned.version_digest"
            ),
            namespace=_check_str(raw["namespace"], "pruned.namespace"),
            pruned_at_ns=_check_uint(raw["pruned_at_ns"], "pruned.pruned_at_ns"),
        )


@dataclass(frozen=True)
class ViewConflict:
    """Checkout metadata for an unresolved algebraic `KIND_CONFLICT` entry."""

    removes: tuple[ConflictTerm, ...]
    adds: tuple[ConflictTerm, ...]
    marker_digest: bytes | None = None

    def __post_init__(self) -> None:
        validate_conflict_terms(self.removes, self.adds, prefix="view_conflict")
        if self.marker_digest is not None:
            _check_digest(self.marker_digest, "view_conflict.marker_digest")

    def encode_map(self) -> dict[str, cbor.Value]:
        """Encode conflict metadata as a deterministic CBOR-ready map."""
        payload: dict[str, cbor.Value] = {
            "adds": [term.to_cbor_list() for term in self.adds],
            "removes": [term.to_cbor_list() for term in self.removes],
        }
        if self.marker_digest is not None:
            payload["marker_digest"] = self.marker_digest
        return payload

    @classmethod
    def from_map(cls, raw: object, where: str) -> ViewConflict:
        """Decode and validate a `ViewConflict` from a decoded CBOR map."""
        if type(raw) is not dict:
            raise FormatError(f"{where} must be a CBOR map", code="invalid_format")
        raw_map = cast(dict[str, cbor.Value], raw)
        required = {"adds", "removes"}
        allowed = required | {"marker_digest"}
        keys = set(raw_map)
        if not required.issubset(keys) or not keys.issubset(allowed):
            raise FormatError(f"{where} has invalid keys", code="invalid_key")
        adds_raw = raw_map["adds"]
        removes_raw = raw_map["removes"]
        if type(adds_raw) is not list or type(removes_raw) is not list:
            raise FormatError(
                f"{where}.adds and {where}.removes must be lists",
                code="invalid_format",
            )
        adds = tuple(ConflictTerm.from_cbor_list(item) for item in adds_raw)
        removes = tuple(ConflictTerm.from_cbor_list(item) for item in removes_raw)
        marker_digest = (
            _check_digest(raw_map["marker_digest"], f"{where}.marker_digest")
            if "marker_digest" in raw_map
            else None
        )
        return cls(removes=removes, adds=adds, marker_digest=marker_digest)


def _check_conflicts_map(conflicts: dict[str, ViewConflict], where: str) -> None:
    if type(conflicts) is not dict:
        raise FormatError(f"{where} must be a map", code="invalid_format")
    for rel_path, vc in conflicts.items():
        if type(rel_path) is not str or not rel_path:
            raise FormatError(
                f"{where} keys must be non-empty relative paths",
                code="invalid_path",
            )
        validate_prefix(rel_path)
        if not isinstance(vc, ViewConflict):
            raise FormatError(
                f"{where}[{rel_path!r}] must be a ViewConflict",
                code="invalid_format",
            )


def _decode_conflicts_map(raw: cbor.Value, where: str) -> dict[str, ViewConflict]:
    if type(raw) is not dict:
        raise FormatError(f"{where} must be a CBOR map", code="invalid_format")
    out: dict[str, ViewConflict] = {}
    for k, v in raw.items():
        if not k:
            raise FormatError(
                f"{where} keys must be non-empty relative paths",
                code="invalid_path",
            )
        out[k] = ViewConflict.from_map(v, f"{where}[{k!r}]")
    return out


@dataclass(frozen=True)
class ViewMarker:
    """Identity marker stored inside a materialised view at `.strongroom-view`."""

    view_id: str
    root: bytes
    store_id: bytes
    writable: bool
    paths: tuple[str, ...] = ()
    conflicts: dict[str, ViewConflict] = field(default_factory=dict)

    def __post_init__(self) -> None:
        _check_str(self.view_id, "view_marker.view_id")
        _check_digest(self.root, "view_marker.root")
        if type(self.store_id) is not bytes or len(self.store_id) != 16:
            raise FormatError(
                "view_marker.store_id must be 16 bytes", code="invalid_digest"
            )
        if type(self.writable) is not bool:
            raise FormatError(
                "view_marker.writable must be a bool", code="invalid_format"
            )
        _check_sparse_paths(self.paths, "view_marker.paths")
        _check_conflicts_map(self.conflicts, "view_marker.conflicts")

    def encode(self) -> bytes:
        payload: dict[str, cbor.Value] = {
            "view_id": self.view_id,
            "root": self.root,
            "store_id": self.store_id,
            "writable": self.writable,
        }
        if self.paths:
            payload["paths"] = list(self.paths)
        if self.conflicts:
            payload["conflicts"] = {
                k: v.encode_map() for k, v in sorted(self.conflicts.items())
            }
        return cbor.encode(payload)

    @classmethod
    def decode(cls, data: bytes) -> ViewMarker:
        try:
            raw = cbor.decode(data)
        except cbor.CodecError as error:
            raise FormatError(
                f"view_marker CBOR is invalid: {error}", code="invalid_cbor"
            ) from None
        if type(raw) is not dict:
            raise FormatError("view_marker must be a CBOR map", code="invalid_format")
        required = {"view_id", "root", "store_id", "writable"}
        allowed = required | {"paths", "conflicts"}
        keys = set(raw)
        if not required.issubset(keys) or not keys.issubset(allowed):
            raise FormatError("view_marker has invalid keys", code="invalid_key")
        writable = raw["writable"]
        if type(writable) is not bool:
            raise FormatError(
                "view_marker.writable must be a bool", code="invalid_format"
            )
        store_id = raw["store_id"]
        if type(store_id) is not bytes:
            raise FormatError(
                "view_marker.store_id must be bytes", code="invalid_format"
            )
        paths = (
            _decode_sparse_paths(raw["paths"], "view_marker.paths")
            if "paths" in raw
            else ()
        )
        conflicts = (
            _decode_conflicts_map(raw["conflicts"], "view_marker.conflicts")
            if "conflicts" in raw
            else {}
        )
        return cls(
            view_id=_check_str(raw["view_id"], "view_marker.view_id"),
            root=_check_digest(raw["root"], "view_marker.root"),
            store_id=store_id,
            writable=writable,
            paths=paths,
            conflicts=conflicts,
        )


@dataclass(frozen=True)
class ViewEntry:
    """One materialised or parked entry recorded for a view."""

    path: str
    rung: str


@dataclass(frozen=True)
class ViewRecord:
    """Record of one materialised view stored under `index/views/`."""

    id: str
    at: str
    tree: Digest
    writable: bool
    entries: tuple[ViewEntry, ...] = ()
    paths: tuple[str, ...] = ()
    conflicts: dict[str, ViewConflict] = field(default_factory=dict)

    def __post_init__(self) -> None:
        _check_sparse_paths(self.paths, "view_record.paths")
        _check_conflicts_map(self.conflicts, "view_record.conflicts")

    def encode(self) -> bytes:
        payload: dict[str, cbor.Value] = {
            "id": self.id,
            "at": self.at,
            "tree": bytes.fromhex(self.tree.encoded),
            "writable": self.writable,
            "entries": [[e.path, e.rung] for e in self.entries],
        }
        if self.paths:
            payload["paths"] = list(self.paths)
        if self.conflicts:
            payload["conflicts"] = {
                k: v.encode_map() for k, v in sorted(self.conflicts.items())
            }
        return cbor.encode(payload)

    @classmethod
    def decode(cls, data: bytes, *, algorithm: str = "sha256") -> ViewRecord:
        try:
            raw = cbor.decode(data)
        except cbor.CodecError as error:
            raise FormatError(
                f"view record CBOR is invalid: {error}", code="invalid_cbor"
            ) from None
        if type(raw) is not dict:
            raise FormatError("view record must be a CBOR map", code="invalid_format")
        required = {"id", "at", "tree", "writable", "entries"}
        allowed = required | {"paths", "conflicts"}
        keys = set(raw)
        if not required.issubset(keys) or not keys.issubset(allowed):
            raise FormatError("view record has invalid keys", code="invalid_key")
        vid = raw["id"]
        at = raw["at"]
        tree_raw = raw["tree"]
        writable = raw["writable"]
        entries_raw = raw["entries"]
        if (
            type(vid) is not str
            or type(at) is not str
            or type(writable) is not bool
            or type(entries_raw) is not list
        ):
            raise FormatError(
                "view record has invalid field types", code="invalid_format"
            )
        tree_bytes = _check_digest(tree_raw, "view_record.tree")
        entries: list[ViewEntry] = []
        for item in entries_raw:
            if (
                type(item) is not list
                or len(item) != 2
                or type(item[0]) is not str
                or type(item[1]) is not str
            ):
                raise FormatError(
                    "view record entry must be [path, rung]", code="wrong_arity"
                )
            entries.append(ViewEntry(path=item[0], rung=item[1]))
        paths = (
            _decode_sparse_paths(raw["paths"], "view_record.paths")
            if "paths" in raw
            else ()
        )
        conflicts = (
            _decode_conflicts_map(raw["conflicts"], "view_record.conflicts")
            if "conflicts" in raw
            else {}
        )
        return cls(
            id=vid,
            at=at,
            tree=Digest(algorithm, tree_bytes.hex()),
            writable=writable,
            entries=tuple(entries),
            paths=paths,
            conflicts=conflicts,
        )
