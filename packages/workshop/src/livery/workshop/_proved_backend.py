"""Unified `ProvedBackend` protocol with Git and Strongroom implementations.

Workshop core owns `Footprint` storage, 100-entry `HermeticDescriptor` rings,
duration lookback, and compact CBOR generic namespaced `parts` behind one
internal `ProvedBackend` protocol with two concrete implementations:

- `GitProvedBackend`: backed by `refs/workshop/proved/*`,
  `refs/workshop/proved-parts/*`, and `refs/workshop/durations/*`.
- `StrongroomProvedBackend`: backed by `ProllyMap` CBOR in
  `.workshop/strongroom/`, warm-seeded read-only from `.git/`.
"""

from __future__ import annotations

import contextlib
import json
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

from livery import git
from livery.strongroom import cbor
from livery.workshop._footprint import (
    Footprint,
    encode_footprint_cbor,
)
from livery.workshop._local_strongroom import (
    ProofStore,
    _collect_referenced_blob_tokens,
    _decode_git_part_bytes,
    _parse_iso_moment,
    _part_before,
    to_cbor_value,
)
from livery.workshop._proved import (
    FAMILY,
    HERMETIC_PREFIX,
    HERMETIC_RING_BLOB,
    HERMETIC_RING_LIMIT,
    KEEP_PARTS_CLOSURES,
    KEEP_READ_SETS,
    MAIN,
    PARTS_BLOBS_PREFIX,
    PARTS_KEPT_FOR,
    PARTS_MIN_KEPT_AGE,
    PROVED_PARTS,
    READS_PREFIX,
    HermeticDescriptor,
    Observation,
    UnitRow,
    _candidate_row_names,
    _decode_any_footprint_blob,
    _decode_any_unit_row,
    _entry_before,
    _is_non_row_blob,
    _lookup_footprint_in_rows,
    _normalize_bound,
    _normalize_fp_bytes,
    _read_series_rows_with_descriptors,
    _series_descriptor_loader,
    _update_hermetic_ring,
    hermetic_blob_name,
    read_set_blob_name,
)
from livery.workshop._proved import (
    write_observations as _git_write_observations,
)

PART_ENVELOPE_SCHEMA = 1
_KEPT_STAMP_FMT = "%Y%m%dT%H%M%SZ"


def encode_part_cbor(value: Any) -> bytes:
    """Encode a part payload deterministically into compact CBOR bytes."""
    if isinstance(value, bytes):
        return value
    return cbor.encode(to_cbor_value(value))


def decode_part_cbor(raw: bytes | Mapping[str, Any] | Sequence[Any]) -> Any:
    """Decode compact CBOR bytes (or already-decoded data) into Python values."""
    if isinstance(raw, (bytes, bytearray, memoryview)):
        raw_b = bytes(raw)
        if raw_b.lstrip().startswith((b"{", b"[")):
            with contextlib.suppress(UnicodeDecodeError, ValueError):
                return json.loads(raw_b.decode("utf-8"))
        return cbor.decode(raw_b)
    return raw


#: Whether an extension can still read a stored part, from its payload.
PartReader = Callable[[Mapping[str, Any]], bool]


def _reads(payload: Any, readable: PartReader | None) -> bool:
    """Whether *payload* is a part its extension can still read."""
    if payload is None:
        return False
    return readable is None or (isinstance(payload, Mapping) and readable(payload))


@dataclass(frozen=True)
class PartEnvelope:
    """Compact CBOR record for one namespaced `(unit, key)` part on a leg."""

    namespace: str
    unit: str
    key: str
    payload: Any
    blob_refs: tuple[str, ...] = ()
    run: str = ""
    sha: str = ""
    since: str = ""

    def to_record_dict(self) -> dict[str, Any]:
        """Convert to internal storage dictionary."""
        return {
            "namespace": git.slug(self.namespace),
            "unit": self.unit,
            "key": self.key,
            "payload": to_cbor_value(self.payload),
            "blob_refs": list(self.blob_refs),
            "run": self.run,
            "sha": self.sha,
            "since": self.since,
        }

    def encode_cbor(self) -> bytes:
        """Deterministically encode this part envelope as compact CBOR."""
        doc: dict[str, cbor.Value] = {
            "v": PART_ENVELOPE_SCHEMA,
            "ns": git.slug(self.namespace),
            "u": self.unit,
            "k": self.key,
            "p": to_cbor_value(self.payload),
        }
        if self.blob_refs:
            doc["b"] = list(self.blob_refs)
        if self.run:
            doc["r"] = self.run
        if self.sha:
            doc["s"] = self.sha
        if self.since:
            doc["t"] = self.since
        return cbor.encode(doc)

    @classmethod
    def from_record_dict(
        cls, data: Mapping[str, Any], *, default_namespace: str = ""
    ) -> PartEnvelope:
        """Construct a `PartEnvelope` from an internal or decoded mapping."""
        raw_refs = data.get("blob_refs")
        refs = (
            tuple(str(r) for r in raw_refs if str(r))
            if isinstance(raw_refs, (list, tuple))
            else ()
        )
        return cls(
            namespace=str(data.get("namespace") or default_namespace),
            unit=str(data.get("unit") or ""),
            key=str(data.get("key") or ""),
            payload=data.get("payload"),
            blob_refs=refs,
            run=str(data.get("run") or ""),
            sha=str(data.get("sha") or ""),
            since=str(data.get("since") or ""),
        )

    @classmethod
    def decode_bytes(
        cls,
        raw: bytes,
        *,
        namespace: str,
        fallback_name: str = "",
    ) -> PartEnvelope | None:
        """Decode either a compact CBOR `PartEnvelope` or a legacy JSON part row."""
        parsed = _decode_git_part_bytes(
            raw, namespace=namespace, fallback_name=fallback_name
        )
        if parsed is None or not parsed.get("unit") or not parsed.get("key"):
            return None
        return cls.from_record_dict(parsed, default_namespace=namespace)


@runtime_checkable
class ProvedBackend(Protocol):
    """Unified storage protocol for unit proofs, footprints, durations, and parts."""

    def write_observations(
        self,
        observations: Sequence[Observation],
        *,
        base: str = MAIN,
        leg: str = "local",
        keep: int = KEEP_READ_SETS,
    ) -> str:
        """Persist *observations*, their `Footprint` blobs, and hermetic descriptors."""
        ...

    def read_unit_rows(
        self, *, base: str = MAIN, leg: str = "local"
    ) -> tuple[UnitRow, ...]:
        """Read all current `UnitRow`s for `(base, leg)`."""
        ...

    def lookup_unit_rows(
        self,
        target_units: Collection[str],
        *,
        bases: Sequence[str] = (MAIN,),
        leg: str = "local",
        before: datetime | None = None,
    ) -> dict[str, list[tuple[UnitRow, dict[str, Footprint]]]]:
        """Look up candidate `UnitRow`s and `Footprint` read-sets for *target_units*."""
        ...

    def get_footprint(
        self, fingerprint: str, *, base: str = MAIN, leg: str = "local"
    ) -> Footprint | None:
        """Read one `Footprint` by hex *fingerprint*."""
        ...

    def put_footprints(
        self,
        footprints: Mapping[str, Footprint],
        *,
        base: str = MAIN,
        leg: str = "local",
    ) -> str:
        """Write `Footprint` v2 CBOR blobs keyed by hex fingerprint."""
        ...

    def get_hermetic_descriptor(
        self, hermetic_fp: bytes | str, *, base: str = MAIN, leg: str = "local"
    ) -> HermeticDescriptor | None:
        """Resolve a `HermeticDescriptor` from the 100-entry bounded ring."""
        ...

    def read_durations(
        self,
        leg: str,
        *,
        before: datetime | None = None,
        scope: str = "",
    ) -> tuple[dict[str, float], float, tuple[str, ...]]:
        """Read `(medians, head, row_names)` for *leg* before optional *before*."""
        ...

    def write_durations(
        self,
        leg: str,
        items: Mapping[str, float],
        *,
        head: float = 0.0,
        scope: str = "full",
        run_id: str = "",
        when: datetime | None = None,
    ) -> str:
        """Record one run's item durations and shard head for *leg*."""
        ...

    def put_parts(
        self,
        namespace: str,
        parts: Sequence[PartEnvelope],
        *,
        blobs: Mapping[str, bytes] | None = None,
        base: str = MAIN,
        leg: str = "local",
        valid_units: Collection[str] | None = None,
        now: datetime | None = None,
    ) -> str:
        """Write compact CBOR namespaced *parts* and optional shared *blobs*."""
        ...

    def get_part(
        self,
        namespace: str,
        unit: str,
        *,
        key: str | None = None,
        bases: Sequence[str] = (MAIN,),
        leg: str = "local",
        before: datetime | None = None,
    ) -> PartEnvelope | None:
        """Look up `(namespace, unit)` across *bases* (checking current and kept)."""
        ...

    def has_part(
        self,
        namespace: str,
        unit: str,
        *,
        key: str,
        bases: Sequence[str] = (MAIN,),
        leg: str = "local",
        before: datetime | None = None,
    ) -> bool:
        """Whether `(namespace, unit)` holds a valid part at *key* across *bases*."""
        ...

    def has_parts(
        self,
        namespace: str,
        unit_keys: Mapping[str, str],
        *,
        bases: Sequence[str] = (MAIN,),
        leg: str = "local",
        before: datetime | None = None,
        readable: PartReader | None = None,
    ) -> frozenset[str]:
        """Return the *unit_keys* present at their mapped keys across *bases*.

        A part *readable* refuses, or one with no payload, is not present.
        """
        ...

    def list_parts(
        self,
        namespace: str,
        *,
        base: str = MAIN,
        leg: str = "local",
        before: datetime | None = None,
    ) -> dict[str, PartEnvelope]:
        """Return current parts for `(namespace, base, leg)` keyed by unit."""
        ...

    def put_part_blobs(
        self,
        namespace: str,
        blobs: Mapping[str, bytes],
        *,
        base: str = MAIN,
        leg: str = "local",
    ) -> str:
        """Persist content-addressed shared blobs under *namespace*."""
        ...

    def get_part_blobs(
        self,
        namespace: str,
        blob_ids: Collection[str],
        *,
        bases: Sequence[str] = (MAIN,),
        leg: str = "local",
    ) -> dict[str, bytes]:
        """Load content-addressed shared blobs under *namespace* across *bases*."""
        ...

    def promote_parts(
        self,
        namespace: str,
        *,
        source_bases: Sequence[str],
        target_base: str = MAIN,
        legs: Sequence[str],
        valid_units_by_leg: Mapping[str, Collection[str]] | None = None,
        now: datetime | None = None,
    ) -> str:
        """Promote *namespace* parts from *source_bases* onto *target_base*."""
        ...

    def prune(
        self,
        *,
        drop_units: Collection[str] = (),
        valid_part_units: Mapping[tuple[str, str], Collection[str]] | None = None,
        now: datetime | None = None,
        dry_run: bool = False,
    ) -> dict[str, int]:
        """Prune dropped units, unreferenced footprints, >100 ring items, and parts."""
        ...


def _clean_base_slug(base: str) -> str:
    clean = base.strip().removeprefix("refs/heads/")
    if not clean or clean == MAIN:
        return MAIN
    return git.slug(clean)


def _git_part_row_name(unit: str) -> str:
    return f"{git.slug(unit)}.cbor"


def _git_kept_part_name(stamp: str, closure_key: str, unit: str) -> str:
    return f"{stamp}.{closure_key}.{_git_part_row_name(unit)}"


def _is_git_current_part(name: str) -> bool:
    return (
        "/" not in name and name.count(".") == 1 and name.endswith((".cbor", ".json"))
    )


def _parse_git_kept_part(name: str) -> tuple[datetime, str, str] | None:
    if "/" in name or name.startswith(PARTS_BLOBS_PREFIX):
        return None
    if name.endswith(".cbor"):
        stem = name.removesuffix(".cbor")
    elif name.endswith(".json"):
        stem = name.removesuffix(".json")
    else:
        return None
    pieces = stem.split(".")
    if len(pieces) != 3 or not pieces[1] or not pieces[2]:
        return None
    try:
        dt = datetime.strptime(pieces[0], _KEPT_STAMP_FMT).replace(tzinfo=UTC)
    except ValueError:
        return None
    return dt, pieces[1], pieces[2]


def _prunable_git_kept_names(names: Iterable[str], moment: datetime) -> frozenset[str]:
    drop: set[str] = set()
    by_slug: dict[str, list[tuple[datetime, str, str]]] = {}
    for name in names:
        if "/" in name or name.startswith(PARTS_BLOBS_PREFIX) or name.count(".") <= 1:
            continue
        parsed = _parse_git_kept_part(name)
        if parsed is None:
            drop.add(name)
            continue
        when, closure_key, slug = parsed
        if moment - when > PARTS_KEPT_FOR:
            drop.add(name)
            continue
        by_slug.setdefault(slug, []).append((when, closure_key, name))

    for entries in by_slug.values():
        young: list[tuple[datetime, str, str]] = []
        aged: list[tuple[datetime, str, str]] = []
        for entry in entries:
            if moment - entry[0] < PARTS_MIN_KEPT_AGE:
                young.append(entry)
            else:
                aged.append(entry)
        young.sort(key=lambda item: (item[0], item[2]), reverse=True)
        young_closures: set[str] = set()
        for _w, closure_key, name in young:
            if closure_key in young_closures:
                drop.add(name)
            else:
                young_closures.add(closure_key)
        budget = max(0, KEEP_PARTS_CLOSURES - len(young_closures))
        seen = set(young_closures)
        added = 0
        aged.sort(key=lambda item: (item[0], item[2]), reverse=True)
        for _w, closure_key, name in aged:
            if closure_key in seen:
                drop.add(name)
            elif added < budget:
                seen.add(closure_key)
                added += 1
            else:
                drop.add(name)
    return frozenset(drop)


@dataclass(frozen=True)
class _KeptRow:
    """Match a top-level file name that ends in one of *tails*."""

    tails: tuple[str, ...]

    def __call__(self, name: str) -> bool:
        return "/" not in name and name.endswith(self.tails)


class GitProvedBackend:
    """`ProvedBackend` backed by `refs/workshop/proved/*` and `proved-parts/*`."""

    def __init__(self, root: Path, *, store: git.StateStore | None = None) -> None:
        self.root: Path = root.resolve()
        self._explicit_store: git.StateStore | None = store

    @property
    def store(self) -> git.StateStore:
        from livery.workshop._ci_context import state_store

        if self._explicit_store is not None:
            return self._explicit_store
        return state_store(self.root)

    def _proved_series(self, base: str, leg: str) -> git.Series:
        from livery.workshop._shard import platform_leg

        return FAMILY.series(_clean_base_slug(base), platform_leg(leg))

    def _parts_series(self, namespace: str, base: str, leg: str) -> git.Series:
        from livery.workshop._shard import platform_leg

        return PROVED_PARTS.series(
            git.slug(namespace), _clean_base_slug(base), platform_leg(leg)
        )

    def write_observations(
        self,
        observations: Sequence[Observation],
        *,
        base: str = MAIN,
        leg: str = "local",
        keep: int = KEEP_READ_SETS,
    ) -> str:
        from livery.workshop._shard import platform_leg

        if not observations:
            return ""
        return _git_write_observations(
            self.root,
            observations,
            base=_clean_base_slug(base),
            leg=platform_leg(leg),
            keep=keep,
            store=self.store,
        )

    def read_unit_rows(
        self, *, base: str = MAIN, leg: str = "local"
    ) -> tuple[UnitRow, ...]:
        series = self._proved_series(base, leg)
        rows, _why = _read_series_rows_with_descriptors(
            self.store, series, current_hfp=b""
        )
        return tuple(rows)

    def lookup_unit_rows(
        self,
        target_units: Collection[str],
        *,
        bases: Sequence[str] = (MAIN,),
        leg: str = "local",
        before: datetime | None = None,
    ) -> dict[str, list[tuple[UnitRow, dict[str, Footprint]]]]:
        if not target_units:
            return {}
        wanted_set = frozenset(target_units)
        wanted_rows = _candidate_row_names(wanted_set)
        bound = _normalize_bound(before)
        grouped: dict[str, list[tuple[UnitRow, dict[str, Footprint]]]] = {}

        norm_bases = tuple(dict.fromkeys(_clean_base_slug(b) for b in bases))
        for b_slug in norm_bases:
            series = self._proved_series(b_slug, leg)
            found = series.rows(self.store, only=wanted_rows.__contains__)
            if found.failed:
                continue
            rows_pre: list[UnitRow] = []
            for raw in found.rows:
                row = UnitRow.from_dict(raw.data)
                if row.unit not in wanted_set:
                    continue
                if bound is not None:
                    eligible = tuple(e for e in row.entries if _entry_before(e, bound))
                    if not eligible:
                        continue
                    row = replace(row, entries=eligible)
                rows_pre.append(row)
            if not rows_pre:
                continue

            hfp_blobs = {
                hermetic_blob_name(e.hermetic_fp): e.hermetic_fp
                for r in rows_pre
                for e in r.entries
                if len(e.hermetic_fp) == 32
            }
            preloaded: dict[bytes, HermeticDescriptor | None] = {}
            if hfp_blobs:
                h_found = git.read_bytes(
                    self.store, series.ref, only=hfp_blobs.__contains__
                )
                if not h_found.failed:
                    for bname, hfp in hfp_blobs.items():
                        raw_h = (h_found.files or {}).get(bname)
                        if raw_h is not None:
                            with contextlib.suppress(Exception):
                                preloaded[hfp] = HermeticDescriptor.decode_cbor(raw_h)
                        else:
                            preloaded[hfp] = None
            loader = _series_descriptor_loader(
                self.store, series.ref, preloaded=preloaded
            )
            bound_descs = {k: v for k, v in preloaded.items() if v is not None}

            needed_blobs: set[str] = set()
            bound_rows: list[UnitRow] = []
            for r in rows_pre:
                bound_rows.append(
                    r.with_descriptors(
                        descriptors=bound_descs, descriptor_loader=loader
                    )
                )
                for e in r.entries:
                    if e.read_set:
                        needed_blobs.add(read_set_blob_name(e.read_set))
                        needed_blobs.add(f"{READS_PREFIX}{e.read_set}.json")

            blob_cache: dict[str, Footprint | None] = {}
            if needed_blobs:
                blobs_found = series.rows(self.store, only=needed_blobs.__contains__)
                if not blobs_found.failed:
                    seen_digests = {
                        bpath.removeprefix(READS_PREFIX)
                        .removesuffix(".cbor")
                        .removesuffix(".json")
                        for bpath in (*blobs_found.blob_bytes, *blobs_found.blobs)
                        if bpath.startswith(READS_PREFIX)
                    }
                    for dig in seen_digests:
                        blob_cache[dig] = _lookup_footprint_in_rows(blobs_found, dig)

            for r in bound_rows:
                decoded_map: dict[str, Footprint] = {}
                for e in r.entries:
                    if e.read_set and blob_cache.get(e.read_set) is not None:
                        fp_val = blob_cache[e.read_set]
                        if fp_val is not None:
                            decoded_map[e.read_set] = fp_val
                grouped.setdefault(r.unit, []).append((r, decoded_map))
        return grouped

    def get_footprint(
        self, fingerprint: str, *, base: str = MAIN, leg: str = "local"
    ) -> Footprint | None:
        if not fingerprint:
            return None
        series = self._proved_series(base, leg)
        cbor_name = read_set_blob_name(fingerprint)
        json_name = f"{READS_PREFIX}{fingerprint}.json"
        wanted = frozenset({cbor_name, json_name})
        found = git.read_bytes(self.store, series.ref, only=wanted.__contains__)
        if found.failed or not found.files:
            return None
        raw = found.files.get(cbor_name) or found.files.get(json_name)
        if raw is None:
            return None
        try:
            return _decode_any_footprint_blob(raw)
        except Exception:
            return None

    def put_footprints(
        self,
        footprints: Mapping[str, Footprint],
        *,
        base: str = MAIN,
        leg: str = "local",
    ) -> str:
        if not footprints:
            return ""
        series = self._proved_series(base, leg)
        files: dict[str, str | bytes] = {
            read_set_blob_name(fp): encode_footprint_cbor(obj)
            for fp, obj in footprints.items()
            if fp
        }
        return git.put(
            self.store,
            series.ref,
            files,
            message=f"proved: put {len(files)} footprint(s)",
        )

    def get_hermetic_descriptor(
        self, hermetic_fp: bytes | str, *, base: str = MAIN, leg: str = "local"
    ) -> HermeticDescriptor | None:
        hfp = _normalize_fp_bytes(hermetic_fp, allow_empty=True)
        if len(hfp) != 32:
            return None
        series = self._proved_series(base, leg)
        bname = hermetic_blob_name(hfp)
        found = git.read_bytes(self.store, series.ref, only=bname.__eq__)
        if found.failed or not found.files or bname not in found.files:
            return None
        try:
            return HermeticDescriptor.decode_cbor(found.files[bname])
        except Exception:
            return None

    def read_durations(
        self,
        leg: str,
        *,
        before: datetime | None = None,
        scope: str = "",
    ) -> tuple[dict[str, float], float, tuple[str, ...]]:
        from livery.workshop._shard import DURATIONS, LOOKBACK, NEWEST, platform_leg

        series = DURATIONS.series(platform_leg(leg))
        found = series.rows(self.store)
        if found.failed or not found.rows:
            return {}, 0.0, ()
        bound = _normalize_bound(before)
        eligible: list[git.Row] = []
        for row in found.rows:
            if bound is not None:
                dt = _parse_iso_moment(row.when)
                if dt is None or dt >= bound:
                    continue
            eligible.append(row)
            if len(eligible) >= LOOKBACK:
                break
        if not eligible:
            return {}, 0.0, ()

        def _row_scope_ok(r: git.Row) -> bool:
            rec_s = str(r.data.get("scope", "") or "")
            if scope == "affected":
                return rec_s == "affected"
            if scope == "full":
                return rec_s in ("full", "")
            return True

        import statistics
        from collections import defaultdict

        head_rows = (
            [r for r in eligible if _row_scope_ok(r)][:NEWEST]
            if scope
            else eligible[:NEWEST]
        )
        head_names = {r.name for r in head_rows}
        seen: dict[str, list[float]] = defaultdict(list)
        used: list[str] = []
        for r in eligible:
            contributed = r.name in head_names
            held = r.data.get("items")
            if isinstance(held, Mapping):
                for name, sec in held.items():
                    if isinstance(sec, (int, float)) and not isinstance(sec, bool):
                        vals = seen[str(name)]
                        if len(vals) < NEWEST:
                            vals.append(float(sec))
                            contributed = True
            if contributed:
                used.append(r.name)
        medians = {
            name: round(statistics.median(vals), 1)
            for name, vals in sorted(seen.items())
        }
        heads = [
            max(0.0, float(r.data.get("head", 0.0)))
            for r in head_rows
            if isinstance(r.data.get("head", 0.0), (int, float))
            and not isinstance(r.data.get("head", 0.0), bool)
        ]
        head_med = round(statistics.median(heads), 1) if heads else 0.0
        return medians, head_med, tuple(used)

    def write_durations(
        self,
        leg: str,
        items: Mapping[str, float],
        *,
        head: float = 0.0,
        scope: str = "full",
        run_id: str = "",
        when: datetime | None = None,
    ) -> str:
        from livery.workshop._shard import DURATIONS, platform_leg

        moment = (when or datetime.now(UTC)).astimezone(UTC)
        series = DURATIONS.series(platform_leg(leg))
        row_stem = git.slug(run_id or moment.strftime("%Y%m%d%H%M%S%f"))
        payload: dict[str, Any] = {
            "schema": series.schema,
            "run": run_id,
            "scope": scope,
            "head": max(0.0, float(head)),
            "items": {
                k: max(0.0, float(v))
                for k, v in items.items()
                if isinstance(v, (int, float)) and not isinstance(v, bool)
            },
            "when": moment.isoformat(),
        }
        return git.put(
            self.store,
            series.ref,
            {f"{row_stem}.json": json.dumps(payload, sort_keys=True)},
            window=series.window,
            message=f"durations: {platform_leg(leg)} ({len(payload['items'])} item(s))",
        )

    def put_parts(
        self,
        namespace: str,
        parts: Sequence[PartEnvelope],
        *,
        blobs: Mapping[str, bytes] | None = None,
        base: str = MAIN,
        leg: str = "local",
        valid_units: Collection[str] | None = None,
        now: datetime | None = None,
    ) -> str:
        if not namespace.strip():
            return "refusing: namespace is required"
        moment = (now or datetime.now(UTC)).astimezone(UTC)
        stamp = moment.strftime(_KEPT_STAMP_FMT)
        default_since = moment.isoformat()
        ns_slug = git.slug(namespace)
        series = self._parts_series(ns_slug, base, leg)

        incoming_files: dict[str, bytes] = {}
        for part in parts:
            if not part.unit or not part.key:
                continue
            stamped_part = (
                part
                if part.since
                else replace(part, namespace=ns_slug, since=default_since)
            )
            incoming_files[_git_part_row_name(stamped_part.unit)] = (
                stamped_part.encode_cbor()
            )
        if blobs:
            for bid, raw_b in blobs.items():
                b_path = (
                    bid
                    if bid.startswith(PARTS_BLOBS_PREFIX)
                    else f"{PARTS_BLOBS_PREFIX}{bid}"
                )
                incoming_files[b_path] = raw_b

        allowed_names: set[str] | None = (
            {_git_part_row_name(u) for u in valid_units}
            if valid_units is not None
            else None
        )

        existing_tree = git.read_bytes(self.store, series.ref)
        existing_files = (
            dict(existing_tree.files or {}) if not existing_tree.failed else {}
        )

        current_rows: dict[str, bytes] = {}
        kept_rows: dict[str, bytes] = {}
        blob_rows: dict[str, bytes] = {}
        nested_rows: dict[str, bytes] = {}

        for fname, raw_b in existing_files.items():
            if fname.startswith(PARTS_BLOBS_PREFIX):
                blob_rows[fname] = raw_b
            elif "/" in fname:
                nested_rows[fname] = raw_b
            elif _is_git_current_part(fname):
                cbor_fname = f"{fname.rsplit('.', 1)[0]}.cbor"
                current_rows[cbor_fname] = raw_b
            else:
                kept_rows[fname] = raw_b

        for cbor_fname, new_bytes in incoming_files.items():
            if cbor_fname.startswith(PARTS_BLOBS_PREFIX):
                blob_rows[cbor_fname] = new_bytes
                continue
            old_bytes = current_rows.get(cbor_fname)
            if old_bytes is not None and old_bytes != new_bytes:
                old_env = PartEnvelope.decode_bytes(
                    old_bytes, namespace=ns_slug, fallback_name=cbor_fname
                )
                new_env = PartEnvelope.decode_bytes(
                    new_bytes, namespace=ns_slug, fallback_name=cbor_fname
                )
                if (
                    old_env is not None
                    and new_env is not None
                    and old_env.key
                    and old_env.key != new_env.key
                ):
                    kept_rows[f"{stamp}.{old_env.key}.{cbor_fname}"] = (
                        old_env.encode_cbor()
                    )
            current_rows[cbor_fname] = new_bytes

        if allowed_names is not None:
            for cbor_fname in [n for n in list(current_rows) if n not in allowed_names]:
                old_bytes = current_rows.pop(cbor_fname)
                old_env = PartEnvelope.decode_bytes(
                    old_bytes, namespace=ns_slug, fallback_name=cbor_fname
                )
                if old_env is not None and old_env.key:
                    kept_rows[f"{stamp}.{old_env.key}.{cbor_fname}"] = (
                        old_env.encode_cbor()
                    )

        for drop_kept in _prunable_git_kept_names(kept_rows, moment):
            kept_rows.pop(drop_kept, None)

        final_files: dict[str, str | bytes] = {
            **current_rows,
            **kept_rows,
            **nested_rows,
            **blob_rows,
        }
        drop_old = [name for name in existing_files if name not in final_files]
        return git.put(
            self.store,
            series.ref,
            final_files,
            remove=drop_old,
            message=f"proved-parts({ns_slug}): {len(parts)} part(s)",
        )

    def get_part(
        self,
        namespace: str,
        unit: str,
        *,
        key: str | None = None,
        bases: Sequence[str] = (MAIN,),
        leg: str = "local",
        before: datetime | None = None,
    ) -> PartEnvelope | None:
        if not namespace.strip() or not unit.strip():
            return None
        ns_slug = git.slug(namespace)
        unit_slug = git.slug(unit)
        cbor_name = f"{unit_slug}.cbor"
        json_name = f"{unit_slug}.json"
        bound = _normalize_bound(before)

        norm_bases = tuple(dict.fromkeys(_clean_base_slug(b) for b in bases))
        for b_slug in norm_bases:
            series = self._parts_series(ns_slug, b_slug, leg)
            cur_read = git.read_bytes(
                self.store,
                series.ref,
                only=lambda name: name in (cbor_name, json_name),
            )
            if not cur_read.failed and cur_read.files:
                raw_cur = cur_read.files.get(cbor_name) or cur_read.files.get(json_name)
                if raw_cur is not None:
                    env = PartEnvelope.decode_bytes(
                        raw_cur, namespace=ns_slug, fallback_name=cbor_name
                    )
                    if (
                        env is not None
                        and env.unit == unit
                        and _part_before(env.to_record_dict(), bound)
                        and (key is None or env.key == key)
                    ):
                        return env

            if key is not None:
                kept = _KeptRow((f".{key}.{cbor_name}", f".{key}.{json_name}"))
                kept_read = git.read_bytes(self.store, series.ref, only=kept)
                if not kept_read.failed and kept_read.files:
                    for k_name in sorted(kept_read.files, reverse=True):
                        env = PartEnvelope.decode_bytes(
                            kept_read.files[k_name],
                            namespace=ns_slug,
                            fallback_name=k_name,
                        )
                        if (
                            env is not None
                            and env.unit == unit
                            and env.key == key
                            and _part_before(env.to_record_dict(), bound)
                        ):
                            return env
        return None

    def has_part(
        self,
        namespace: str,
        unit: str,
        *,
        key: str,
        bases: Sequence[str] = (MAIN,),
        leg: str = "local",
        before: datetime | None = None,
    ) -> bool:
        if not unit or not key:
            return False
        return unit in self.has_parts(
            namespace, {unit: key}, bases=bases, leg=leg, before=before
        )

    def has_parts(
        self,
        namespace: str,
        unit_keys: Mapping[str, str],
        *,
        bases: Sequence[str] = (MAIN,),
        leg: str = "local",
        before: datetime | None = None,
        readable: PartReader | None = None,
    ) -> frozenset[str]:
        if not namespace.strip() or not unit_keys:
            return frozenset()
        ns_slug = git.slug(namespace)
        bound = _normalize_bound(before)
        pending: dict[str, str] = {
            u: k for u, k in unit_keys.items() if u.strip() and k.strip()
        }
        if not pending:
            return frozenset()
        matched: set[str] = set()
        norm_bases = tuple(dict.fromkeys(_clean_base_slug(b) for b in bases))

        for b_slug in norm_bases:
            if not pending:
                break
            series = self._parts_series(ns_slug, b_slug, leg)
            cur_candidates: dict[str, tuple[str, str]] = {}
            kept_tails: dict[str, tuple[str, str]] = {}
            for u, k in pending.items():
                u_slug = git.slug(u)
                cur_candidates[f"{u_slug}.cbor"] = (u, k)
                cur_candidates[f"{u_slug}.json"] = (u, k)
                kept_tails[f".{k}.{u_slug}.cbor"] = (u, k)
                kept_tails[f".{k}.{u_slug}.json"] = (u, k)

            def _select_part_files(
                fname: str,
                cc: dict[str, tuple[str, str]] = cur_candidates,
                kt: dict[str, tuple[str, str]] = kept_tails,
            ) -> bool:
                if fname in cc:
                    return True
                if fname.startswith("rollups/") and fname.endswith((".cbor", ".json")):
                    return True
                if "/" in fname:
                    return False
                return any(fname.endswith(tail) for tail in kt)

            found = git.read_bytes(self.store, series.ref, only=_select_part_files)
            if found.failed or not found.files:
                continue

            # A rollup repeats a current row's key, never that it still reads.
            unread: set[str] = set()
            # 1. Current unit rows (.cbor preferred over .json).
            for fname in sorted(
                (f for f in found.files if f in cur_candidates),
                key=lambda x: (not x.endswith(".cbor"), x),
            ):
                u, expected_key = cur_candidates[fname]
                if u not in pending:
                    continue
                env = PartEnvelope.decode_bytes(
                    found.files[fname], namespace=ns_slug, fallback_name=fname
                )
                if (
                    env is not None
                    and env.unit == u
                    and env.key == expected_key
                    and _part_before(env.to_record_dict(), bound)
                ):
                    if not _reads(env.payload, readable):
                        unread.add(u)
                        continue
                    matched.add(u)
                    pending.pop(u, None)

            # 2. Kept rows matching .<key>.<slug>.{cbor,json}.
            if pending:
                for fname in sorted(
                    (
                        f
                        for f in found.files
                        if "/" not in f and f not in cur_candidates
                    ),
                    reverse=True,
                ):
                    for tail, (u, expected_key) in kept_tails.items():
                        if u not in pending or not fname.endswith(tail):
                            continue
                        env = PartEnvelope.decode_bytes(
                            found.files[fname],
                            namespace=ns_slug,
                            fallback_name=fname,
                        )
                        if (
                            env is not None
                            and env.unit == u
                            and env.key == expected_key
                            and _part_before(env.to_record_dict(), bound)
                            and _reads(env.payload, readable)
                        ):
                            matched.add(u)
                            pending.pop(u, None)
                            break

            # 3. Pre-folded package rollups (rollups/<pkg-slug>.{cbor,json}).
            if pending and bound is None:
                for fname, raw_b in found.files.items():
                    if not fname.startswith("rollups/"):
                        continue
                    decoded_rollup = decode_part_cbor(raw_b)
                    if not isinstance(decoded_rollup, Mapping):
                        continue
                    r_units = decoded_rollup.get("units")
                    if not isinstance(r_units, Mapping):
                        continue
                    for u, expected_key in list(pending.items()):
                        if u in unread:
                            continue
                        if str(r_units.get(u, "")) == expected_key:
                            matched.add(u)
                            pending.pop(u, None)
        return frozenset(matched)

    def list_parts(
        self,
        namespace: str,
        *,
        base: str = MAIN,
        leg: str = "local",
        before: datetime | None = None,
    ) -> dict[str, PartEnvelope]:
        ns_slug = git.slug(namespace)
        series = self._parts_series(ns_slug, base, leg)
        found = git.read_bytes(self.store, series.ref, only=_is_git_current_part)
        if found.failed or not found.files:
            return {}
        bound = _normalize_bound(before)
        out: dict[str, PartEnvelope] = {}
        # Decode .json first, then .cbor so .cbor wins if both exist.
        ordered = sorted(
            found.files.items(), key=lambda pair: (pair[0].endswith(".cbor"), pair[0])
        )
        for fname, raw_b in ordered:
            env = PartEnvelope.decode_bytes(
                raw_b, namespace=ns_slug, fallback_name=fname
            )
            if (
                env is not None
                and env.unit
                and _part_before(env.to_record_dict(), bound)
            ):
                out[env.unit] = env
        return out

    def put_part_blobs(
        self,
        namespace: str,
        blobs: Mapping[str, bytes],
        *,
        base: str = MAIN,
        leg: str = "local",
    ) -> str:
        if not blobs:
            return ""
        ns_slug = git.slug(namespace)
        series = self._parts_series(ns_slug, base, leg)
        files: dict[str, str | bytes] = {
            (
                bid
                if bid.startswith(PARTS_BLOBS_PREFIX)
                else f"{PARTS_BLOBS_PREFIX}{bid}"
            ): raw_b
            for bid, raw_b in blobs.items()
        }
        return git.put(
            self.store,
            series.ref,
            files,
            message=f"proved-parts({ns_slug}): put {len(files)} blob(s)",
        )

    def get_part_blobs(
        self,
        namespace: str,
        blob_ids: Collection[str],
        *,
        bases: Sequence[str] = (MAIN,),
        leg: str = "local",
    ) -> dict[str, bytes]:
        if not blob_ids:
            return {}
        ns_slug = git.slug(namespace)
        remaining = set(blob_ids)
        out: dict[str, bytes] = {}
        norm_bases = tuple(dict.fromkeys(_clean_base_slug(b) for b in bases))
        for b_slug in norm_bases:
            if not remaining:
                break
            series = self._parts_series(ns_slug, b_slug, leg)
            candidates: dict[str, str] = {}
            for bid in remaining:
                full_p = (
                    bid
                    if bid.startswith(PARTS_BLOBS_PREFIX)
                    else f"{PARTS_BLOBS_PREFIX}{bid}"
                )
                candidates[full_p] = bid
                if "/" not in bid and not bid.endswith(".json"):
                    candidates[f"{PARTS_BLOBS_PREFIX}facts/{bid}.json"] = bid
            found = git.read_bytes(self.store, series.ref, only=candidates.__contains__)
            if found.failed or not found.files:
                continue
            for path_key, raw_b in found.files.items():
                orig_id = candidates[path_key]
                if orig_id in remaining:
                    out[orig_id] = raw_b
                    remaining.discard(orig_id)
        return out

    def promote_parts(
        self,
        namespace: str,
        *,
        source_bases: Sequence[str],
        target_base: str = MAIN,
        legs: Sequence[str],
        valid_units_by_leg: Mapping[str, Collection[str]] | None = None,
        now: datetime | None = None,
    ) -> str:
        moment = (now or datetime.now(UTC)).astimezone(UTC)
        promoted_since = moment.isoformat()
        ns_slug = git.slug(namespace)
        target_slug = _clean_base_slug(target_base)
        clean_sources = [
            _clean_base_slug(s)
            for s in source_bases
            if s.strip() and _clean_base_slug(s) != target_slug
        ]
        if not clean_sources or not legs:
            return ""

        for idx, src_slug in enumerate(clean_sources):
            is_final = idx + 1 == len(clean_sources)
            for leg in legs:
                src_series = self._parts_series(ns_slug, src_slug, leg)
                src_tree = git.read_bytes(self.store, src_series.ref)
                if src_tree.failed or not src_tree.files:
                    continue
                tgt_existing = self.list_parts(ns_slug, base=target_slug, leg=leg)
                src_parts: list[PartEnvelope] = []
                src_blobs: dict[str, bytes] = {}
                for fname, raw_b in src_tree.files.items():
                    if fname.startswith(PARTS_BLOBS_PREFIX):
                        src_blobs[fname.removeprefix(PARTS_BLOBS_PREFIX)] = raw_b
                        continue
                    if not _is_git_current_part(fname):
                        continue
                    env = PartEnvelope.decode_bytes(
                        raw_b, namespace=ns_slug, fallback_name=fname
                    )
                    if env is None:
                        continue
                    if not is_final and env.unit in tgt_existing:
                        old_run = tgt_existing[env.unit].run
                        if (
                            old_run.isdigit()
                            and env.run.isdigit()
                            and int(env.run) < int(old_run)
                        ):
                            continue
                    old_cur = tgt_existing.get(env.unit)
                    if (
                        old_cur is None
                        or old_cur.key != env.key
                        or old_cur.payload != env.payload
                    ):
                        env = replace(env, since=promoted_since)
                    src_parts.append(env)
                valid_for_leg = (
                    valid_units_by_leg.get(leg)
                    if (is_final and valid_units_by_leg is not None)
                    else None
                )
                why = self.put_parts(
                    ns_slug,
                    src_parts,
                    blobs=src_blobs or None,
                    base=target_slug,
                    leg=leg,
                    valid_units=valid_for_leg,
                    now=moment,
                )
                if why:
                    return why
        return ""

    def prune(
        self,
        *,
        drop_units: Collection[str] = (),
        valid_part_units: Mapping[tuple[str, str], Collection[str]] | None = None,
        now: datetime | None = None,
        dry_run: bool = False,
    ) -> dict[str, int]:
        from livery.workshop._shard import platform_leg

        moment = (now or datetime.now(UTC)).astimezone(UTC)
        drop_set = set(drop_units)
        dropped_units = 0
        dropped_reads = 0
        dropped_hermetic = 0
        dropped_parts = 0
        dropped_blobs = 0
        ops: list[git.RefMerge] = []

        proved_keys = FAMILY.listed(self.store) or ()
        for b_slug, l_slug in proved_keys:
            series = FAMILY.at(b_slug, l_slug)
            tree = git.read_bytes(self.store, series.ref)
            if tree.failed or not tree.files:
                continue
            dead_rows: set[str] = set()
            referenced_reads: set[str] = set()
            referenced_hfps: list[bytes] = []
            for fname, raw_b in tree.files.items():
                if _is_non_row_blob(fname):
                    continue
                try:
                    row = _decode_any_unit_row(raw_b)
                except Exception:
                    continue
                if row.unit in drop_set or git.slug(row.unit) in drop_set:
                    dead_rows.add(fname)
                    continue
                for entry in row.entries:
                    if entry.read_set:
                        referenced_reads.add(read_set_blob_name(entry.read_set))
                        referenced_reads.add(f"{READS_PREFIX}{entry.read_set}.json")
                    if len(entry.hermetic_fp) == 32:
                        referenced_hfps.append(entry.hermetic_fp)
            orphan_reads = {
                fname
                for fname in tree.files
                if fname.startswith(READS_PREFIX) and fname not in referenced_reads
            }
            h_names = [
                fname
                for fname in tree.files
                if fname.startswith(HERMETIC_PREFIX) and fname != HERMETIC_RING_BLOB
            ]
            evicted_h: set[str] = set()
            new_ring_cbor: bytes | None = None
            if len(h_names) > HERMETIC_RING_LIMIT:
                ring_fps, new_ring_cbor = _update_hermetic_ring(
                    tree.files.get(HERMETIC_RING_BLOB),
                    referenced_hfps,
                    existing_blob_names=h_names,
                    limit=HERMETIC_RING_LIMIT,
                )
                allowed_h = {hermetic_blob_name(fp) for fp in ring_fps}
                evicted_h = {n for n in h_names if n not in allowed_h}

            dropped_units += len(dead_rows)
            dropped_reads += len(orphan_reads)
            dropped_hermetic += len(evicted_h)
            to_drop = dead_rows | orphan_reads | evicted_h
            if (to_drop or new_ring_cbor is not None) and not dry_run:

                def _make_proved_merge(
                    drop_names: frozenset[str], ring_b: bytes | None
                ) -> Callable[
                    [dict[str, bytes], dict[str, bytes], Callable[[bytes], bytes]],
                    tuple[dict[str, bytes], Mapping[str, bytes | str]],
                ]:
                    def _merge_fn(
                        ex: dict[str, bytes],
                        _inc: dict[str, bytes],
                        _rb: Callable[[bytes], bytes],
                    ) -> tuple[dict[str, bytes], Mapping[str, bytes | str]]:
                        kept_oids = {k: v for k, v in ex.items() if k not in drop_names}
                        extra_b: dict[str, bytes | str] = {}
                        if ring_b is not None:
                            extra_b[HERMETIC_RING_BLOB] = ring_b
                        return kept_oids, extra_b

                    return _merge_fn

                ops.append(
                    git.RefMerge(
                        source=series.ref,
                        target=series.ref,
                        message="proved: prune stale rows and blobs",
                        merge_bytes=_make_proved_merge(
                            frozenset(to_drop), new_ring_cbor
                        ),
                    )
                )

        norm_valid_parts: dict[tuple[str, str], set[str]] | None = None
        if valid_part_units is not None:
            norm_valid_parts = {
                (git.slug(ns), git.slug(platform_leg(lg))): {
                    _git_part_row_name(u) for u in units
                }
                | {f"{git.slug(u)}.json" for u in units}
                for (ns, lg), units in valid_part_units.items()
            }

        parts_keys = PROVED_PARTS.listed(self.store) or ()
        for ns_slug, b_slug, l_slug in parts_keys:
            series = PROVED_PARTS.at(ns_slug, b_slug, l_slug)
            tree = git.read_bytes(self.store, series.ref)
            if tree.failed or not tree.files:
                continue
            allowed_p = (
                norm_valid_parts.get((ns_slug, l_slug))
                if norm_valid_parts is not None
                else None
            )
            drop_p: set[str] = set()
            surviving_envs: list[PartEnvelope] = []
            dropped_envs: list[PartEnvelope] = []
            kept_names = [
                n
                for n in tree.files
                if not n.startswith(PARTS_BLOBS_PREFIX)
                and "/" not in n
                and not _is_git_current_part(n)
            ]
            pruned_k = _prunable_git_kept_names(kept_names, moment)
            drop_p.update(pruned_k)

            for fname, raw_b in tree.files.items():
                if fname.startswith(PARTS_BLOBS_PREFIX) or "/" in fname:
                    continue
                if (
                    _is_git_current_part(fname)
                    and allowed_p is not None
                    and fname not in allowed_p
                ):
                    drop_p.add(fname)
                env = PartEnvelope.decode_bytes(
                    raw_b, namespace=ns_slug, fallback_name=fname
                )
                if env is not None:
                    if fname in drop_p:
                        dropped_envs.append(env)
                    else:
                        surviving_envs.append(env)

            blob_names = [n for n in tree.files if n.startswith(PARTS_BLOBS_PREFIX)]
            drop_b: set[str] = set()
            if blob_names:
                if not surviving_envs:
                    drop_b.update(blob_names)
                else:
                    cand_tokens: set[str] = set()
                    for bname in blob_names:
                        rel_b = bname.removeprefix(PARTS_BLOBS_PREFIX)
                        cand_tokens.add(bname)
                        cand_tokens.add(rel_b)
                        cand_tokens.add(Path(bname).stem)
                    cand_frozen = frozenset(t for t in cand_tokens if t)
                    ref_tokens: set[str] = set()
                    for env in surviving_envs:
                        ref_tokens.update(env.blob_refs)
                        _collect_referenced_blob_tokens(
                            env.payload, cand_frozen, ref_tokens
                        )
                    has_links = bool(ref_tokens)
                    if not has_links:
                        drop_refs: set[str] = set()
                        for env in dropped_envs:
                            drop_refs.update(env.blob_refs)
                            _collect_referenced_blob_tokens(
                                env.payload, cand_frozen, drop_refs
                            )
                        has_links = bool(drop_refs)
                    if has_links:
                        for bname in blob_names:
                            rel_b = bname.removeprefix(PARTS_BLOBS_PREFIX)
                            stem = Path(bname).stem
                            if (
                                bname not in ref_tokens
                                and rel_b not in ref_tokens
                                and (not stem or stem not in ref_tokens)
                            ):
                                drop_b.add(bname)

            dropped_parts += len(drop_p)
            dropped_blobs += len(drop_b)
            drop_total = drop_p | drop_b
            if drop_total and not dry_run:

                def _make_parts_prune(
                    drop_names: frozenset[str],
                ) -> Callable[
                    [dict[str, bytes], dict[str, bytes], Callable[[bytes], bytes]],
                    tuple[dict[str, bytes], Mapping[str, bytes | str]],
                ]:
                    return lambda ex, _inc, _rb: (
                        {k: v for k, v in ex.items() if k not in drop_names},
                        {},
                    )

                ops.append(
                    git.RefMerge(
                        source=series.ref,
                        target=series.ref,
                        message=f"proved-parts({ns_slug}): prune stale rows and blobs",
                        merge_bytes=_make_parts_prune(frozenset(drop_total)),
                    )
                )

        if ops and not dry_run:
            git.merge_refs(self.store, ops, ci_only=False)

        return {
            "units": dropped_units,
            "reads": dropped_reads,
            "hermetic": dropped_hermetic,
            "parts": dropped_parts,
            "part_blobs": dropped_blobs,
        }


class StrongroomProvedBackend:
    """`ProvedBackend` backed by `ProllyMap` CBOR in `.workshop/strongroom/`."""

    def __init__(self, store: ProofStore) -> None:
        self.root: Path = store.root
        self.proof_store: ProofStore = store

    @classmethod
    def for_checkout(cls, root: Path) -> StrongroomProvedBackend:
        """Open (or create) the `StrongroomProvedBackend` for checkout *root*."""
        return cls(ProofStore.for_checkout(root))

    def warm_seed_from_git(self, git_store: git.StateStore | None = None) -> int:
        """Seed unit rows, descriptors, durations and parts from `.git/`, read-only."""
        return self.proof_store.warm_seed_from_git(git_store=git_store)

    def write_observations(
        self,
        observations: Sequence[Observation],
        *,
        base: str = MAIN,
        leg: str = "local",
        keep: int = KEEP_READ_SETS,
    ) -> str:
        return self.proof_store.write_observations(
            observations, base=base, leg=leg, keep=keep
        )

    def read_unit_rows(
        self, *, base: str = MAIN, leg: str = "local"
    ) -> tuple[UnitRow, ...]:
        return self.proof_store.read_unit_rows(base=base, leg=leg)

    def lookup_unit_rows(
        self,
        target_units: Collection[str],
        *,
        bases: Sequence[str] = (MAIN,),
        leg: str = "local",
        before: datetime | None = None,
    ) -> dict[str, list[tuple[UnitRow, dict[str, Footprint]]]]:
        return self.proof_store.lookup_item_rows(
            target_units, bases=bases, leg=leg, before=before
        )

    def get_footprint(
        self, fingerprint: str, *, base: str = MAIN, leg: str = "local"
    ) -> Footprint | None:
        del base, leg
        return self.proof_store.get_footprint(fingerprint)

    def put_footprints(
        self,
        footprints: Mapping[str, Footprint],
        *,
        base: str = MAIN,
        leg: str = "local",
    ) -> str:
        del base, leg
        return self.proof_store.put_footprints(footprints)

    def get_hermetic_descriptor(
        self, hermetic_fp: bytes | str, *, base: str = MAIN, leg: str = "local"
    ) -> HermeticDescriptor | None:
        del base, leg
        return self.proof_store.get_hermetic_descriptor(hermetic_fp)

    def read_durations(
        self,
        leg: str,
        *,
        before: datetime | None = None,
        scope: str = "",
    ) -> tuple[dict[str, float], float, tuple[str, ...]]:
        return self.proof_store.read_durations(leg, before=before, scope=scope)

    def write_durations(
        self,
        leg: str,
        items: Mapping[str, float],
        *,
        head: float = 0.0,
        scope: str = "full",
        run_id: str = "",
        when: datetime | None = None,
    ) -> str:
        return self.proof_store.write_durations(
            leg, items, head=head, scope=scope, run_id=run_id, when=when
        )

    def put_parts(
        self,
        namespace: str,
        parts: Sequence[PartEnvelope],
        *,
        blobs: Mapping[str, bytes] | None = None,
        base: str = MAIN,
        leg: str = "local",
        valid_units: Collection[str] | None = None,
        now: datetime | None = None,
    ) -> str:
        records = [p.to_record_dict() for p in parts]
        return self.proof_store.put_part_records(
            namespace,
            records,
            blobs=blobs,
            base=base,
            leg=leg,
            valid_units=valid_units,
            now=now,
        )

    def get_part(
        self,
        namespace: str,
        unit: str,
        *,
        key: str | None = None,
        bases: Sequence[str] = (MAIN,),
        leg: str = "local",
        before: datetime | None = None,
    ) -> PartEnvelope | None:
        found = self.proof_store.get_part_record(
            namespace, unit, key=key, bases=bases, leg=leg, before=before
        )
        if found is None:
            return None
        return PartEnvelope.from_record_dict(found, default_namespace=namespace)

    def has_part(
        self,
        namespace: str,
        unit: str,
        *,
        key: str,
        bases: Sequence[str] = (MAIN,),
        leg: str = "local",
        before: datetime | None = None,
    ) -> bool:
        return (
            self.proof_store.get_part_record(
                namespace, unit, key=key, bases=bases, leg=leg, before=before
            )
            is not None
        )

    def has_parts(
        self,
        namespace: str,
        unit_keys: Mapping[str, str],
        *,
        bases: Sequence[str] = (MAIN,),
        leg: str = "local",
        before: datetime | None = None,
        readable: PartReader | None = None,
    ) -> frozenset[str]:
        matched: set[str] = set()
        for u, k in unit_keys.items():
            if not u or not k:
                continue
            held = self.proof_store.get_part_record(
                namespace, u, key=k, bases=bases, leg=leg, before=before
            )
            if held is not None and _reads(held.get("payload"), readable):
                matched.add(u)
        return frozenset(matched)

    def list_parts(
        self,
        namespace: str,
        *,
        base: str = MAIN,
        leg: str = "local",
        before: datetime | None = None,
    ) -> dict[str, PartEnvelope]:
        records = self.proof_store.list_part_records(
            namespace, base=base, leg=leg, before=before
        )
        return {
            u: PartEnvelope.from_record_dict(rec, default_namespace=namespace)
            for u, rec in records.items()
        }

    def put_part_blobs(
        self,
        namespace: str,
        blobs: Mapping[str, bytes],
        *,
        base: str = MAIN,
        leg: str = "local",
    ) -> str:
        del base, leg
        return self.proof_store.put_part_blobs(namespace, blobs)

    def get_part_blobs(
        self,
        namespace: str,
        blob_ids: Collection[str],
        *,
        bases: Sequence[str] = (MAIN,),
        leg: str = "local",
    ) -> dict[str, bytes]:
        del bases, leg
        return self.proof_store.get_part_blobs(namespace, blob_ids)

    def promote_parts(
        self,
        namespace: str,
        *,
        source_bases: Sequence[str],
        target_base: str = MAIN,
        legs: Sequence[str],
        valid_units_by_leg: Mapping[str, Collection[str]] | None = None,
        now: datetime | None = None,
    ) -> str:
        return self.proof_store.promote_part_records(
            namespace,
            source_bases=source_bases,
            target_base=target_base,
            legs=legs,
            valid_units_by_leg=valid_units_by_leg,
            now=now,
        )

    def prune(
        self,
        *,
        drop_units: Collection[str] = (),
        valid_part_units: Mapping[tuple[str, str], Collection[str]] | None = None,
        now: datetime | None = None,
        dry_run: bool = False,
    ) -> dict[str, int]:
        return self.proof_store.prune_summary(
            drop_units=drop_units,
            valid_part_units=valid_part_units,
            now=now,
            dry_run=dry_run,
        )


def select_proved_backend(
    root: Path,
    *,
    local: bool | None = None,
    store: git.StateStore | None = None,
) -> ProvedBackend:
    """Return `StrongroomProvedBackend` at desk and `GitProvedBackend` in CI."""
    if store is not None or local is False:
        return GitProvedBackend(root, store=store)
    if local is True:
        return StrongroomProvedBackend.for_checkout(root)
    from livery.workshop._ci_context import ci_run

    if ci_run() is not None:
        return GitProvedBackend(root)
    return StrongroomProvedBackend.for_checkout(root)


__all__ = [
    "PART_ENVELOPE_SCHEMA",
    "GitProvedBackend",
    "PartEnvelope",
    "ProvedBackend",
    "StrongroomProvedBackend",
    "decode_part_cbor",
    "encode_part_cbor",
    "select_proved_backend",
]
