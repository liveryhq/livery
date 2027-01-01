"""Local `.workshop/strongroom/` backing for desk proofs, durations, and parts.

Linked worktrees share one deduplicated strongroom object pool under the
common checkout's `.workshop/strongroom/` while writing isolated per-worktree
ref namespaces (`proved-<slug>`) using `ProllyMap` (`SRP1`) roots with
`mutation="volatile"`, `merge="map-union"`, `history="none"`, and
`durability="os"`.

All `.git/` inspection is read-only so sandboxed agents with a read-only
`.git/` directory can warm-seed from fetched `proved/main/*`,
`proved-parts/*/main/*`, and `durations/*` refs and continue recording local
proofs, durations, and namespaced CBOR parts with zero `.git/objects/` churn.
"""

from __future__ import annotations

import hashlib
import json
import statistics
import threading
from collections import defaultdict
from collections.abc import Collection, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

from livery import git
from livery.strongroom import (
    MANIFEST_NAME,
    PROLLY_MISSING,
    SCHEMA_BLOB_MAP,
    EngineBlockStore,
    ManifestError,
    Namespace,
    ObjectEngine,
    ProllyMissing,
    RefConflict,
    StoragePolicy,
    Store,
    cbor,
    compact,
    decode_prolly_node,
    prolly_apply_mutations,
    prolly_build_from_sorted,
    prolly_get,
    prolly_range_iter,
    sweep,
)
from livery.workshop._footprint import (
    Footprint,
    decode_footprint_blob,
    decode_footprint_cbor,
    encode_footprint_cbor,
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
    SCHEMA,
    HermeticDescriptor,
    Observation,
    UnitRow,
    _build_observations_bundle,
    _decode_hermetic_ring_cbor,
    _entry_before,
    _normalize_bound,
    _normalize_fp_bytes,
    _update_hermetic_ring,
    merge_unit_rows,
    read_set_blob_name,
)

POOL_SUBPATH = Path(".workshop") / "strongroom"
POOL_PACK_THRESHOLD = 4 * 1024 * 1024
_POOL_POLICY = StoragePolicy(pack_threshold=POOL_PACK_THRESHOLD)
_SEEDED_REF = "seeded"
_UNITS_REF = "units"
_READS_REF = "reads"
_HERMETIC_REF = "hermetic"
_HERMETIC_RING_REF = "hermetic-ring"
_DURATIONS_REF = "durations"
_PARTS_REF = "parts"
_KEPT_PARTS_REF = "kept-parts"
_PART_BLOBS_REF = "part-blobs"
_MAX_CAS_RETRIES = 5
_KEPT_STAMP_FMT = "%Y%m%dT%H%M%SZ"
_DURATIONS_WINDOW = 30
_DURATIONS_LOOKBACK = 15
_DURATIONS_NEWEST = 5

_POOL_CREATE_LOCK = threading.Lock()
_NS_LOCKS_GUARD = threading.Lock()
_NS_LOCKS: dict[tuple[Path, str], threading.Lock] = {}


def _ns_lock(pool_dir: Path, namespace: str) -> threading.Lock:
    key = (pool_dir.resolve(), namespace)
    with _NS_LOCKS_GUARD:
        lock = _NS_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _NS_LOCKS[key] = lock
        return lock


def to_cbor_value(value: Any) -> cbor.Value:
    """Convert *value* recursively into a `livery.strongroom.cbor.Value`."""
    if value is None or isinstance(value, (bool, int, float, bytes, str)):
        return value
    if isinstance(value, Mapping):
        return {str(k): to_cbor_value(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [to_cbor_value(item) for item in value]
    return str(value)


def resolve_local_strongroom(root: Path) -> tuple[Path, str]:
    """Return `(pool_dir, worktree_slug)` for *root* without writing `.git/`.

    Linked worktrees created via `git worktree add` share
    `<common_root>/.workshop/strongroom` when that location is writable;
    standalone checkouts and sandboxes restricting writes outside *root* use
    `<root>/.workshop/strongroom`.
    """
    resolved = root.resolve()
    digest = hashlib.sha256(str(resolved).encode("utf-8")).hexdigest()[:12]
    slug = f"wt-{digest}"

    dot_git = resolved / ".git"
    if dot_git.is_file():
        try:
            text = dot_git.read_text(encoding="utf-8").strip()
        except OSError:
            return resolved / POOL_SUBPATH, slug
        if text.startswith("gitdir:"):
            raw_gitdir = text.removeprefix("gitdir:").strip()
            gitdir = Path(raw_gitdir)
            if not gitdir.is_absolute():
                gitdir = (resolved / gitdir).resolve()
            else:
                gitdir = gitdir.resolve()
            common_file = gitdir / "commondir"
            common_git = gitdir
            if common_file.is_file():
                try:
                    raw_common = common_file.read_text(encoding="utf-8").strip()
                    common_path = Path(raw_common)
                    common_git = (
                        common_path.resolve()
                        if common_path.is_absolute()
                        else (gitdir / common_path).resolve()
                    )
                except OSError:
                    common_git = gitdir
            if common_git.name == ".git":
                candidate = common_git.parent / POOL_SUBPATH
                try:
                    candidate.mkdir(parents=True, exist_ok=True)
                    return candidate, slug
                except OSError:
                    pass
    return resolved / POOL_SUBPATH, slug


def _has_legacy_hex_refs(pool_dir: Path) -> bool:
    refs_dir = pool_dir / "refs"
    if not refs_dir.is_dir():
        return False
    for entry in refs_dir.iterdir():
        if (
            not entry.is_file()
            or entry.name.startswith(".")
            or entry.name.endswith(".lock")
        ):
            continue
        try:
            if entry.stat().st_size != 32:
                return True
        except OSError:
            continue
    return False


def _open_pool(pool_dir: Path, namespaces: Sequence[Namespace]) -> Store:
    with _POOL_CREATE_LOCK:
        if (pool_dir / MANIFEST_NAME).is_file():
            if _has_legacy_hex_refs(pool_dir):
                Store.drop(pool_dir, views=False)
            else:
                return Store.open(
                    pool_dir,
                    namespaces=namespaces,
                    policy=_POOL_POLICY,
                    auto_seal=True,
                )
        pool_dir.parent.mkdir(parents=True, exist_ok=True)
        try:
            store = Store.create(
                pool_dir,
                namespaces=namespaces,
                policy=_POOL_POLICY,
                auto_seal=True,
            )
        except ManifestError:
            return Store.open(
                pool_dir,
                namespaces=namespaces,
                policy=_POOL_POLICY,
                auto_seal=True,
            )
        gitignore = pool_dir / ".gitignore"
        if not gitignore.exists():
            gitignore.write_text("*\n", encoding="utf-8")
        return store


def _ns_config(name: str) -> Namespace:
    return Namespace(
        name,
        mutation="volatile",
        merge="map-union",
        history="none",
        durability="os",
    )


def _empty_map(blocks: EngineBlockStore) -> bytes:
    return prolly_build_from_sorted(blocks, [], schema_id=SCHEMA_BLOB_MAP)


def _put_blobs(
    engine: ObjectEngine, items: Mapping[bytes, cbor.Value]
) -> dict[bytes, bytes]:
    keys = list(items.keys())
    digests = engine.put_many([(cbor.encode(items[k]), None) for k in keys])
    return dict(zip(keys, digests, strict=True))


def _put_raw_blobs(
    engine: ObjectEngine, items: Mapping[bytes, bytes]
) -> dict[bytes, bytes]:
    keys = list(items.keys())
    digests = engine.put_many([(items[k], None) for k in keys])
    return dict(zip(keys, digests, strict=True))


def _load_blob_value(engine: ObjectEngine, raw_val: cbor.Value) -> cbor.Value:
    if type(raw_val) is bytes and len(raw_val) == 32:
        return cbor.decode(engine.get(raw_val))
    return raw_val


def _load_raw_bytes(engine: ObjectEngine, raw_val: cbor.Value) -> bytes | None:
    if type(raw_val) is bytes:
        if len(raw_val) == 32:
            try:
                return engine.get(raw_val)
            except Exception:
                return raw_val
        return raw_val
    if type(raw_val) is str:
        return raw_val.encode("utf-8")
    return None


def _decode_stored_unit_row(
    engine: ObjectEngine,
    raw_val: cbor.Value,
    *,
    descriptor_loader: Any = None,
) -> UnitRow | None:
    if type(raw_val) is bytes and len(raw_val) == 32:
        raw_bytes = engine.get(raw_val)
        decoded = cbor.decode(raw_bytes)
        if not isinstance(decoded, Mapping):
            return None
        if decoded.get("schema") == SCHEMA and "rows" in decoded:
            return UnitRow.decode_cbor(raw_bytes, descriptor_loader=descriptor_loader)
        return UnitRow.from_dict(
            cast("Mapping[str, Any]", decoded),
            descriptor_loader=descriptor_loader,
        )
    if isinstance(raw_val, Mapping):
        return UnitRow.from_dict(
            cast("Mapping[str, Any]", raw_val),
            descriptor_loader=descriptor_loader,
        )
    return None


def _decode_stored_footprint(
    engine: ObjectEngine, raw_val: cbor.Value
) -> Footprint | None:
    if type(raw_val) is bytes and len(raw_val) == 32:
        raw_bytes = engine.get(raw_val)
        decoded = cbor.decode(raw_bytes)
        if not isinstance(decoded, Mapping):
            return None
        if (
            decoded.get("schema") == 2
            and "entries" not in decoded
            and "entry" not in decoded
        ):
            return decode_footprint_cbor(raw_bytes)
        return decode_footprint_blob(cast("Mapping[str, Any]", decoded))
    if isinstance(raw_val, Mapping):
        return decode_footprint_blob(cast("Mapping[str, Any]", raw_val))
    return None


def _resolve_blob_map_root(
    engine: ObjectEngine, blocks: EngineBlockStore, raw: bytes | None
) -> bytes:
    if raw is None:
        return _empty_map(blocks)
    node = decode_prolly_node(blocks.get_node(raw))
    if node.schema_id == SCHEMA_BLOB_MAP:
        return raw
    existing = dict(prolly_range_iter(blocks, raw))
    digests = _put_blobs(engine, existing)
    pairs: list[tuple[bytes, cbor.Value]] = [(k, digests[k]) for k in sorted(digests)]
    return prolly_build_from_sorted(blocks, pairs, schema_id=SCHEMA_BLOB_MAP)


def _encode_muts(
    engine: ObjectEngine,
    muts: Mapping[bytes, cbor.Value | ProllyMissing],
) -> dict[bytes, cbor.Value | ProllyMissing]:
    to_store: dict[bytes, cbor.Value] = {}
    out: dict[bytes, cbor.Value | ProllyMissing] = {}
    for key, value in muts.items():
        if isinstance(value, ProllyMissing):
            out[key] = value
        else:
            to_store[key] = value
    if to_store:
        out.update(_put_blobs(engine, to_store))
    return out


def _encode_raw_muts(
    engine: ObjectEngine,
    muts: Mapping[bytes, bytes | ProllyMissing],
) -> dict[bytes, cbor.Value | ProllyMissing]:
    to_store: dict[bytes, bytes] = {}
    out: dict[bytes, cbor.Value | ProllyMissing] = {}
    for key, value in muts.items():
        if isinstance(value, ProllyMissing):
            out[key] = value
        else:
            to_store[key] = value
    if to_store:
        out.update(_put_raw_blobs(engine, to_store))
    return out


def _sweep_and_compact(store: Store, *, grace_ns: int = 60_000_000_000) -> None:
    res = sweep(store.engine, store.ref_engine, grace_ns=grace_ns)
    compact(
        store.engine,
        live_digests=set(res.kept_digests),
        grace_ns=grace_ns,
        train_dict=True,
        auto_delta=True,
    )


def _norm_base(base: str) -> str:
    clean = base.strip().removeprefix("refs/heads/")
    if not clean or clean == MAIN:
        return MAIN
    if clean == "local":
        return "local"
    return git.slug(clean)


def _norm_leg(leg: str) -> str:
    from livery.workshop._shard import platform_leg

    clean = platform_leg(leg.strip())
    if not clean or clean == "local":
        return "local"
    return git.slug(clean)


def _unit_map_key(base: str, leg: str, unit: str) -> bytes:
    return f"{_norm_base(base)}\x00{_norm_leg(leg)}\x00{unit}".encode()


def _split_unit_map_key(raw_key: bytes) -> tuple[str, str, str]:
    text = raw_key.decode("utf-8")
    parts = text.split("\x00", 2)
    if len(parts) == 3:
        return parts[0], parts[1], parts[2]
    return "local", "local", text


def _part_map_key(namespace: str, base: str, leg: str, unit: str) -> bytes:
    ns = git.slug(namespace)
    return f"{ns}\x00{_norm_base(base)}\x00{_norm_leg(leg)}\x00{unit}".encode()


def _kept_part_map_key(
    namespace: str, base: str, leg: str, stamp: str, key: str, unit: str
) -> bytes:
    ns = git.slug(namespace)
    return (
        f"{ns}\x00{_norm_base(base)}\x00{_norm_leg(leg)}\x00{stamp}\x00{key}\x00{unit}"
    ).encode()


def _part_blob_map_key(namespace: str, blob_id: str) -> bytes:
    return f"{git.slug(namespace)}\x00{blob_id}".encode()


def _parse_iso_moment(stamp: str) -> datetime | None:
    if not stamp:
        return None
    try:
        dt = datetime.fromisoformat(stamp)
    except ValueError:
        return None
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=UTC)


def _part_before(since: str, bound: datetime | None) -> bool:
    """Whether a part stored at *since* is older than *bound*; an unstamped one is."""
    if bound is None:
        return True
    if not since:
        return True
    dt = _parse_iso_moment(since)
    if dt is None:
        return False
    return dt < bound


def _collect_referenced_blob_tokens(
    value: Any, candidates: frozenset[str], out: set[str]
) -> None:
    if not candidates:
        return
    if isinstance(value, str):
        if value in candidates:
            out.add(value)
    elif isinstance(value, Mapping):
        for k, v in value.items():
            if isinstance(k, str) and k in candidates:
                out.add(k)
            _collect_referenced_blob_tokens(v, candidates, out)
    elif isinstance(value, (list, tuple)):
        for item in value:
            _collect_referenced_blob_tokens(item, candidates, out)


class ProofStore:
    """Unified local strongroom `ProllyMap` store for proofs, durations, and parts."""

    def __init__(self, root: Path, pool_dir: Path, slug: str) -> None:
        self.root: Path = root.resolve()
        self.pool_dir: Path = pool_dir
        self.slug: str = slug
        self.namespace: str = f"proved-{slug}"
        self._store = _open_pool(pool_dir, [_ns_config(self.namespace)])
        self._blocks = EngineBlockStore(self._store.engine)
        self._lock = _ns_lock(pool_dir, self.namespace)

    @classmethod
    def for_checkout(cls, root: Path) -> ProofStore:
        """Open (or create) the unified local `ProofStore` for checkout *root*."""
        pool_dir, slug = resolve_local_strongroom(root)
        return cls(root, pool_dir, slug)

    def _map_root(self, ref_name: str) -> bytes:
        raw = self._store.ref_engine.get_ref(self.namespace, ref_name)
        return _resolve_blob_map_root(self._store.engine, self._blocks, raw)

    def _update_maps(
        self,
        *,
        unit_updates: Mapping[str, cbor.Value | ProllyMissing] | None = None,
        read_updates: Mapping[str, cbor.Value | ProllyMissing] | None = None,
        mark_seeded: bool = False,
    ) -> None:
        with self._store.writer_lease():
            unit_muts = (
                _encode_muts(
                    self._store.engine,
                    {k.encode("utf-8"): v for k, v in unit_updates.items()},
                )
                if unit_updates
                else None
            )
            read_muts = (
                _encode_muts(
                    self._store.engine,
                    {k.encode("utf-8"): v for k, v in read_updates.items()},
                )
                if read_updates
                else None
            )
            with self._lock:
                for attempt in range(_MAX_CAS_RETRIES):
                    base_ver = self._store.ref_engine.head_version_digest(
                        self.namespace
                    )
                    updates: dict[str, bytes | None] = {}
                    if unit_muts:
                        units_root = self._map_root(_UNITS_REF)
                        updates[_UNITS_REF] = prolly_apply_mutations(
                            self._blocks, units_root, unit_muts
                        )
                    if read_muts:
                        reads_root = self._map_root(_READS_REF)
                        updates[_READS_REF] = prolly_apply_mutations(
                            self._blocks, reads_root, read_muts
                        )
                    if mark_seeded:
                        seeded_blob = self._store.engine.put(b"1")
                        updates[_SEEDED_REF] = seeded_blob
                    if not updates:
                        return
                    try:
                        self._store.ref_engine.set_refs(
                            self.namespace, updates, base_version=base_ver
                        )
                        return
                    except RefConflict:
                        if attempt + 1 >= _MAX_CAS_RETRIES:
                            raise

    def _read_ring_bytes(self) -> bytes | None:
        ring_digest = self._store.ref_engine.get_ref(self.namespace, _HERMETIC_RING_REF)
        if ring_digest is None:
            return None
        try:
            return self._store.engine.get(ring_digest)
        except Exception:
            return None

    def _existing_hermetic_fps(self, hermetic_root: bytes) -> list[bytes]:
        return [
            k_bytes
            for k_bytes, _val in prolly_range_iter(self._blocks, hermetic_root)
            if len(k_bytes) == 32
        ]

    def warm_seed_from_git(self, git_store: git.StateStore | None = None) -> int:
        """Seed missing unit rows, descriptors, durations, and parts from `.git/`."""
        if self._store.ref_engine.get_ref(self.namespace, _SEEDED_REF) is not None:
            return 0
        from livery.workshop._ci_context import state_store
        from livery.workshop._shard import DURATIONS

        seeded_unit_cbor: dict[bytes, bytes] = {}
        seeded_hermetic_cbor: dict[bytes, bytes] = {}
        touched_hfps: list[bytes] = []
        seeded_parts: dict[bytes, cbor.Value] = {}
        seeded_part_blobs: dict[bytes, bytes] = {}
        seeded_durations: dict[bytes, cbor.Value] = {}

        try:
            target = state_store(self.root) if git_store is None else git_store
            existing_units = self._map_root(_UNITS_REF)
            existing_parts = self._map_root(_PARTS_REF)
            existing_durs = self._map_root(_DURATIONS_REF)

            def _seed_from_active_snapshot() -> bool:
                saw_any_listing = False
                main_keys = FAMILY.listed(target, MAIN)
                if main_keys is not None:
                    saw_any_listing = True
                    for key in main_keys:
                        leg_slug = key[1] if len(key) > 1 else "local"
                        found = FAMILY.at(*key).rows(
                            target,
                            only=lambda name: not name.startswith(READS_PREFIX),
                        )
                        if found.failed:
                            continue
                        for bname, raw_b in found.blob_bytes.items():
                            if (
                                bname.startswith(HERMETIC_PREFIX)
                                and bname != HERMETIC_RING_BLOB
                            ):
                                try:
                                    desc = HermeticDescriptor.decode_cbor(raw_b)
                                except Exception:
                                    continue
                                seeded_hermetic_cbor[desc.hermetic_fp] = raw_b
                                touched_hfps.append(desc.hermetic_fp)
                        for raw in found.rows:
                            row = UnitRow.from_dict(raw.data)
                            if not row.unit:
                                continue
                            u_key = _unit_map_key(MAIN, leg_slug, row.unit)
                            already, _val = prolly_get(
                                self._blocks, existing_units, u_key
                            )
                            if not already and u_key not in seeded_unit_cbor:
                                seeded_unit_cbor[u_key] = row.encode_cbor()

                parts_keys = PROVED_PARTS.listed(target)
                if parts_keys is not None:
                    saw_any_listing = True
                    for ns_slug, base_slug, leg_slug in parts_keys:
                        if base_slug != MAIN:
                            continue
                        series = PROVED_PARTS.at(ns_slug, base_slug, leg_slug)
                        raw_tree = git.read_bytes(target, series.ref)
                        if raw_tree.failed or not raw_tree.files:
                            continue
                        for fname, raw_bytes in raw_tree.files.items():
                            if fname.startswith(PARTS_BLOBS_PREFIX):
                                rel_blob = fname.removeprefix(PARTS_BLOBS_PREFIX)
                                b_key = _part_blob_map_key(ns_slug, rel_blob)
                                seeded_part_blobs.setdefault(b_key, raw_bytes)
                                if rel_blob.startswith("facts/") and rel_blob.endswith(
                                    ".json"
                                ):
                                    short_id = rel_blob.removeprefix(
                                        "facts/"
                                    ).removesuffix(".json")
                                    seeded_part_blobs.setdefault(
                                        _part_blob_map_key(ns_slug, short_id),
                                        raw_bytes,
                                    )
                                continue
                            if "/" in fname or fname.count(".") != 1:
                                continue
                            parsed_entry = _decode_git_part_bytes(
                                raw_bytes,
                                namespace=ns_slug,
                                fallback_name=fname,
                            )
                            if parsed_entry is None:
                                continue
                            unit_str = str(parsed_entry.get("unit", ""))
                            if not unit_str:
                                continue
                            p_key = _part_map_key(ns_slug, MAIN, leg_slug, unit_str)
                            already_p, _ = prolly_get(
                                self._blocks, existing_parts, p_key
                            )
                            if not already_p and p_key not in seeded_parts:
                                seeded_parts[p_key] = to_cbor_value(parsed_entry)

                dur_keys = DURATIONS.listed(target)
                if dur_keys is not None:
                    saw_any_listing = True
                    for d_key in dur_keys:
                        leg_s = d_key[0]
                        d_map_key = _norm_leg(leg_s).encode("utf-8")
                        already_d, _ = prolly_get(
                            self._blocks, existing_durs, d_map_key
                        )
                        if already_d or d_map_key in seeded_durations:
                            continue
                        d_found = DURATIONS.at(*d_key).rows(target)
                        if d_found.failed or not d_found.rows:
                            continue
                        entries_list: list[dict[str, Any]] = []
                        for d_row in d_found.rows[:_DURATIONS_WINDOW]:
                            raw_items = d_row.data.get("items")
                            clean_items = (
                                {
                                    str(k): float(v)
                                    for k, v in raw_items.items()
                                    if isinstance(v, (int, float))
                                    and not isinstance(v, bool)
                                }
                                if isinstance(raw_items, Mapping)
                                else {}
                            )
                            raw_head = d_row.data.get("head", 0.0)
                            head_val = (
                                float(raw_head)
                                if isinstance(raw_head, (int, float))
                                and not isinstance(raw_head, bool)
                                else 0.0
                            )
                            entries_list.append(
                                {
                                    "name": d_row.name,
                                    "when": d_row.when,
                                    "scope": str(d_row.data.get("scope", "") or ""),
                                    "head": max(0.0, head_val),
                                    "items": clean_items,
                                    "run": str(d_row.data.get("run", "") or ""),
                                }
                            )
                        if entries_list:
                            seeded_durations[d_map_key] = to_cbor_value(entries_list)
                return saw_any_listing

            with git.fetched_snapshot(target):
                saw = _seed_from_active_snapshot()
            if not saw:
                with git.remote_snapshot(target, quarantine=True):
                    _seed_from_active_snapshot()
        except (OSError, git.GitError, ValueError):
            pass

        if (
            not seeded_unit_cbor
            and not seeded_hermetic_cbor
            and not seeded_parts
            and not seeded_part_blobs
            and not seeded_durations
        ):
            self._update_maps(mark_seeded=True)
            return 0

        with self._store.writer_lease():
            unit_digests: dict[bytes, cbor.Value | ProllyMissing] = (
                dict(_put_raw_blobs(self._store.engine, seeded_unit_cbor))
                if seeded_unit_cbor
                else {}
            )
            h_digests_all = (
                _put_raw_blobs(self._store.engine, seeded_hermetic_cbor)
                if seeded_hermetic_cbor
                else {}
            )
            part_digests: dict[bytes, cbor.Value | ProllyMissing] = (
                _encode_muts(self._store.engine, seeded_parts) if seeded_parts else {}
            )
            blob_digests: dict[bytes, cbor.Value | ProllyMissing] = (
                _encode_raw_muts(self._store.engine, seeded_part_blobs)
                if seeded_part_blobs
                else {}
            )
            dur_digests: dict[bytes, cbor.Value | ProllyMissing] = (
                _encode_muts(self._store.engine, seeded_durations)
                if seeded_durations
                else {}
            )
            seeded_blob = self._store.engine.put(b"1")
            with self._lock:
                for attempt in range(_MAX_CAS_RETRIES):
                    base_ver = self._store.ref_engine.head_version_digest(
                        self.namespace
                    )
                    updates: dict[str, bytes | None] = {_SEEDED_REF: seeded_blob}
                    if unit_digests:
                        updates[_UNITS_REF] = prolly_apply_mutations(
                            self._blocks, self._map_root(_UNITS_REF), unit_digests
                        )
                    if part_digests:
                        updates[_PARTS_REF] = prolly_apply_mutations(
                            self._blocks, self._map_root(_PARTS_REF), part_digests
                        )
                    if blob_digests:
                        updates[_PART_BLOBS_REF] = prolly_apply_mutations(
                            self._blocks, self._map_root(_PART_BLOBS_REF), blob_digests
                        )
                    if dur_digests:
                        updates[_DURATIONS_REF] = prolly_apply_mutations(
                            self._blocks, self._map_root(_DURATIONS_REF), dur_digests
                        )
                    if h_digests_all:
                        h_root = self._map_root(_HERMETIC_REF)
                        prev_fps = self._existing_hermetic_fps(h_root)
                        ring_fps, ring_cbor = _update_hermetic_ring(
                            self._read_ring_bytes(),
                            touched_hfps,
                            existing_blob_names=(
                                f"{HERMETIC_PREFIX}{fp.hex()}.cbor" for fp in prev_fps
                            ),
                            limit=HERMETIC_RING_LIMIT,
                        )
                        allowed_set = set(ring_fps)
                        h_muts: dict[bytes, cbor.Value | ProllyMissing] = {
                            hfp: dig
                            for hfp, dig in h_digests_all.items()
                            if hfp in allowed_set
                        }
                        for old_fp in prev_fps:
                            if old_fp not in allowed_set:
                                h_muts[old_fp] = PROLLY_MISSING
                        if h_muts:
                            updates[_HERMETIC_REF] = prolly_apply_mutations(
                                self._blocks, h_root, h_muts
                            )
                        updates[_HERMETIC_RING_REF] = self._store.engine.put(ring_cbor)
                    try:
                        self._store.ref_engine.set_refs(
                            self.namespace, updates, base_version=base_ver
                        )
                        break
                    except RefConflict:
                        if attempt + 1 >= _MAX_CAS_RETRIES:
                            raise
        return len(seeded_unit_cbor) + len(seeded_parts)

    def write_observations(
        self,
        observations: Sequence[Observation],
        *,
        base: str = "local",
        leg: str = "local",
        keep: int = KEEP_READ_SETS,
    ) -> str:
        """Merge *observations*, `Footprint` v2 CBOR, and 100-entry hermetic ring."""
        if not observations:
            return ""
        grouped_rows, descriptors_by_fp, touched_hfps = _build_observations_bundle(
            self.root, observations, keep=keep
        )
        read_raw_blobs: dict[bytes, bytes] = {}
        for obs in observations:
            if obs.read_set is not None:
                fp = obs.read_set.fingerprint()
                read_raw_blobs[fp.encode("utf-8")] = encode_footprint_cbor(obs.read_set)
        hermetic_raw_blobs: dict[bytes, bytes] = {
            hfp: desc.encode_cbor() for hfp, desc in descriptors_by_fp.items()
        }
        with self._store.writer_lease():
            read_digests: dict[bytes, cbor.Value | ProllyMissing] = (
                dict(_put_raw_blobs(self._store.engine, read_raw_blobs))
                if read_raw_blobs
                else {}
            )
            hermetic_digests = (
                _put_raw_blobs(self._store.engine, hermetic_raw_blobs)
                if hermetic_raw_blobs
                else {}
            )

            with self._lock:
                for attempt in range(_MAX_CAS_RETRIES):
                    base_ver = self._store.ref_engine.head_version_digest(
                        self.namespace
                    )
                    units_root = self._map_root(_UNITS_REF)
                    merged_raw_rows: dict[bytes, bytes] = {}
                    for _slug_name, new_row in grouped_rows.items():
                        if not new_row.unit:
                            continue
                        key_bytes = _unit_map_key(base, leg, new_row.unit)
                        found, existing_raw = prolly_get(
                            self._blocks, units_root, key_bytes
                        )
                        existing_row = (
                            _decode_stored_unit_row(self._store.engine, existing_raw)
                            if found
                            else None
                        )
                        if existing_row is not None and existing_row.entries:
                            combined = merge_unit_rows(existing_row, new_row, keep=keep)
                            merged_raw_rows[key_bytes] = combined.encode_cbor()
                        else:
                            merged_raw_rows[key_bytes] = new_row.encode_cbor()
                    updates: dict[str, bytes | None] = {}
                    if merged_raw_rows:
                        unit_digests: dict[bytes, cbor.Value | ProllyMissing] = dict(
                            _put_raw_blobs(self._store.engine, merged_raw_rows)
                        )
                        updates[_UNITS_REF] = prolly_apply_mutations(
                            self._blocks, units_root, unit_digests
                        )
                    if read_digests:
                        reads_root = self._map_root(_READS_REF)
                        updates[_READS_REF] = prolly_apply_mutations(
                            self._blocks, reads_root, read_digests
                        )
                    if hermetic_digests:
                        h_root = self._map_root(_HERMETIC_REF)
                        prev_fps = self._existing_hermetic_fps(h_root)
                        ring_fps, ring_cbor = _update_hermetic_ring(
                            self._read_ring_bytes(),
                            touched_hfps,
                            existing_blob_names=(
                                f"{HERMETIC_PREFIX}{fp.hex()}.cbor" for fp in prev_fps
                            ),
                            limit=HERMETIC_RING_LIMIT,
                        )
                        allowed_set = set(ring_fps)
                        h_muts: dict[bytes, cbor.Value | ProllyMissing] = {
                            hfp: dig
                            for hfp, dig in hermetic_digests.items()
                            if hfp in allowed_set
                        }
                        for old_fp in prev_fps:
                            if old_fp not in allowed_set:
                                h_muts[old_fp] = PROLLY_MISSING
                        if h_muts:
                            updates[_HERMETIC_REF] = prolly_apply_mutations(
                                self._blocks, h_root, h_muts
                            )
                        updates[_HERMETIC_RING_REF] = self._store.engine.put(ring_cbor)
                    if not updates:
                        return ""
                    try:
                        self._store.ref_engine.set_refs(
                            self.namespace, updates, base_version=base_ver
                        )
                        return ""
                    except RefConflict:
                        if attempt + 1 >= _MAX_CAS_RETRIES:
                            raise
        return ""

    def put_footprints(self, footprints: Mapping[str, Footprint]) -> str:
        """Persist `Footprint` v2 CBOR blobs keyed by their hex digest."""
        if not footprints:
            return ""
        raw_blobs = {
            fp.encode("utf-8"): encode_footprint_cbor(obj)
            for fp, obj in footprints.items()
            if fp
        }
        if not raw_blobs:
            return ""
        with self._store.writer_lease():
            digests: dict[bytes, cbor.Value | ProllyMissing] = dict(
                _put_raw_blobs(self._store.engine, raw_blobs)
            )
            with self._lock:
                for attempt in range(_MAX_CAS_RETRIES):
                    base_ver = self._store.ref_engine.head_version_digest(
                        self.namespace
                    )
                    reads_root = self._map_root(_READS_REF)
                    new_root = prolly_apply_mutations(self._blocks, reads_root, digests)
                    try:
                        self._store.ref_engine.set_refs(
                            self.namespace,
                            {_READS_REF: new_root},
                            base_version=base_ver,
                        )
                        return ""
                    except RefConflict:
                        if attempt + 1 >= _MAX_CAS_RETRIES:
                            raise
        return ""

    def get_hermetic_descriptor(
        self, hermetic_fp: bytes | str
    ) -> HermeticDescriptor | None:
        """Look up a `HermeticDescriptor` in the 100-entry ring in `O(log N)`."""
        hfp = _normalize_fp_bytes(hermetic_fp, allow_empty=True)
        if len(hfp) != 32:
            return None
        raw_root = self._store.ref_engine.get_ref(self.namespace, _HERMETIC_REF)
        if raw_root is None:
            return None
        found, raw_val = prolly_get(self._blocks, raw_root, hfp)
        if not found or type(raw_val) is not bytes or len(raw_val) != 32:
            return None
        try:
            return HermeticDescriptor.decode_cbor(self._store.engine.get(raw_val))
        except Exception:
            return None

    def read_unit_rows(
        self,
        *,
        base: str | None = None,
        leg: str | None = None,
        warm_seed: bool = True,
    ) -> tuple[UnitRow, ...]:
        """Return `UnitRow`s recorded in this worktree's `ProllyMap`."""
        if warm_seed:
            self.warm_seed_from_git()
        raw_root = self._store.ref_engine.get_ref(self.namespace, _UNITS_REF)
        if raw_root is None:
            return ()
        want_base = _norm_base(base) if base is not None else None
        want_leg = _norm_leg(leg) if leg is not None else None
        merged_by_unit: dict[str, UnitRow] = {}
        for k_bytes, raw_val in prolly_range_iter(self._blocks, raw_root):
            k_base, k_leg, _u = _split_unit_map_key(k_bytes)
            if want_base is not None and k_base != want_base:
                continue
            if want_leg is not None and k_leg != want_leg:
                continue
            row = _decode_stored_unit_row(
                self._store.engine,
                raw_val,
                descriptor_loader=self.get_hermetic_descriptor,
            )
            if row is None:
                continue
            prev = merged_by_unit.get(row.unit)
            if prev is None:
                merged_by_unit[row.unit] = row
            else:
                merged_by_unit[row.unit] = merge_unit_rows(prev, row).with_descriptors(
                    descriptor_loader=self.get_hermetic_descriptor
                )
        return tuple(merged_by_unit[u] for u in sorted(merged_by_unit))

    def get_footprint(self, fingerprint: str) -> Footprint | None:
        """Look up a decoded `Footprint` for *fingerprint* in `O(log N)`."""
        raw_root = self._store.ref_engine.get_ref(self.namespace, _READS_REF)
        if raw_root is None:
            return None
        found, raw_val = prolly_get(self._blocks, raw_root, fingerprint.encode("utf-8"))
        if not found:
            return None
        return _decode_stored_footprint(self._store.engine, raw_val)

    def get_read_set(self, fingerprint: str) -> dict[str, Any] | None:
        """Look up a decoded read-set dictionary for *fingerprint* in `O(log N)`."""
        fp_obj = self.get_footprint(fingerprint)
        return fp_obj.to_dict() if fp_obj is not None else None

    def lookup_item_rows(
        self,
        target_units: Collection[str],
        *,
        bases: Sequence[str] | None = None,
        leg: str | None = None,
        before: datetime | None = None,
    ) -> dict[str, list[tuple[UnitRow, dict[str, Footprint]]]]:
        """Look up candidate item rows and footprints for *target_units*."""
        if not target_units:
            return {}
        self.warm_seed_from_git()
        raw_units = self._store.ref_engine.get_ref(self.namespace, _UNITS_REF)
        if raw_units is None:
            return {}
        bound = _normalize_bound(before)
        grouped: dict[str, list[tuple[UnitRow, dict[str, Footprint]]]] = {}
        fp_cache: dict[str, Footprint | None] = {}

        if bases is not None and leg is not None:
            norm_bases = tuple(dict.fromkeys(_norm_base(b) for b in bases))
            norm_l = _norm_leg(leg)
            candidate_keys: list[tuple[str, bytes]] = [
                (uid, _unit_map_key(b, norm_l, uid))
                for b in norm_bases
                for uid in target_units
            ]
        else:
            want_bases = {_norm_base(b) for b in bases} if bases is not None else None
            want_leg = _norm_leg(leg) if leg is not None else None
            wanted_set = set(target_units)
            candidate_keys = []
            for k_bytes, _v in prolly_range_iter(self._blocks, raw_units):
                kb, kl, ku = _split_unit_map_key(k_bytes)
                if ku not in wanted_set:
                    continue
                if want_bases is not None and kb not in want_bases:
                    continue
                if want_leg is not None and kl != want_leg:
                    continue
                candidate_keys.append((ku, k_bytes))

        for _uid, key_bytes in candidate_keys:
            found, raw_val = prolly_get(self._blocks, raw_units, key_bytes)
            if not found:
                continue
            row = _decode_stored_unit_row(
                self._store.engine,
                raw_val,
                descriptor_loader=self.get_hermetic_descriptor,
            )
            if row is None or not row.entries:
                continue
            if bound is not None:
                eligible = tuple(e for e in row.entries if _entry_before(e, bound))
                if not eligible:
                    continue
                row = UnitRow(
                    unit=row.unit,
                    step=row.step,
                    target=row.target,
                    entries=eligible,
                    descriptors=row._descriptors,
                    descriptor_loader=self.get_hermetic_descriptor,
                )
            decoded_map: dict[str, Footprint] = {}
            needs_rs = False
            for entry in row.entries:
                if not entry.read_set:
                    continue
                needs_rs = True
                if entry.read_set not in fp_cache:
                    fp_cache[entry.read_set] = self.get_footprint(entry.read_set)
                fp_obj = fp_cache[entry.read_set]
                if fp_obj is not None:
                    decoded_map[entry.read_set] = fp_obj
            if needs_rs and not decoded_map:
                continue
            grouped.setdefault(row.unit, []).append((row, decoded_map))
        return grouped

    def read_rows_with_blobs(
        self, *, warm_seed: bool = True
    ) -> tuple[tuple[UnitRow, ...], dict[str, str]]:
        """Return `(rows, reads_blobs)` matching `git.Rows` blob naming."""
        rows = self.read_unit_rows(warm_seed=warm_seed)
        blobs: dict[str, str] = {}
        raw_reads = self._store.ref_engine.get_ref(self.namespace, _READS_REF)
        if raw_reads is not None:
            for k_bytes, raw_val in prolly_range_iter(self._blocks, raw_reads):
                fp = k_bytes.decode("utf-8")
                fp_obj = _decode_stored_footprint(self._store.engine, raw_val)
                if fp_obj is not None:
                    blobs[read_set_blob_name(fp)] = json.dumps(
                        fp_obj.to_dict(), sort_keys=True
                    )
        return rows, blobs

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
        """Append a duration row for *leg*, keeping `_DURATIONS_WINDOW` rows."""
        moment = (when or datetime.now(UTC)).astimezone(UTC)
        stamp = moment.isoformat()
        row_name = f"{run_id or moment.strftime(_KEPT_STAMP_FMT)}.cbor"
        new_entry: dict[str, Any] = {
            "name": row_name,
            "when": stamp,
            "scope": scope,
            "head": max(0.0, float(head)),
            "items": {
                k: max(0.0, float(v))
                for k, v in items.items()
                if isinstance(v, (int, float)) and not isinstance(v, bool)
            },
            "run": run_id,
        }
        leg_key = _norm_leg(leg).encode("utf-8")
        with self._store.writer_lease(), self._lock:
            for attempt in range(_MAX_CAS_RETRIES):
                base_ver = self._store.ref_engine.head_version_digest(self.namespace)
                d_root = self._map_root(_DURATIONS_REF)
                found, raw_val = prolly_get(self._blocks, d_root, leg_key)
                existing: list[dict[str, Any]] = []
                if found:
                    decoded = _load_blob_value(self._store.engine, raw_val)
                    if isinstance(decoded, list):
                        existing = [
                            dict(cast("Mapping[str, Any]", item))
                            for item in decoded
                            if isinstance(item, Mapping)
                        ]
                combined = [new_entry, *existing]
                combined.sort(key=lambda r: str(r.get("when", "")), reverse=True)
                combined = combined[:_DURATIONS_WINDOW]
                muts = _encode_muts(
                    self._store.engine, {leg_key: to_cbor_value(combined)}
                )
                new_root = prolly_apply_mutations(self._blocks, d_root, muts)
                try:
                    self._store.ref_engine.set_refs(
                        self.namespace,
                        {_DURATIONS_REF: new_root},
                        base_version=base_ver,
                    )
                    return ""
                except RefConflict:
                    if attempt + 1 >= _MAX_CAS_RETRIES:
                        raise
        return ""

    def read_durations(
        self,
        leg: str,
        *,
        before: datetime | None = None,
        scope: str = "",
    ) -> tuple[dict[str, float], float, tuple[str, ...]]:
        """Return `(medians, head, row_names)` as `_shard.read_durations` does."""
        self.warm_seed_from_git()
        raw_root = self._store.ref_engine.get_ref(self.namespace, _DURATIONS_REF)
        if raw_root is None:
            return {}, 0.0, ()
        found, raw_val = prolly_get(
            self._blocks, raw_root, _norm_leg(leg).encode("utf-8")
        )
        if not found:
            return {}, 0.0, ()
        decoded = _load_blob_value(self._store.engine, raw_val)
        if not isinstance(decoded, list):
            return {}, 0.0, ()
        bound = _normalize_bound(before)
        eligible: list[Mapping[str, Any]] = []
        for entry in decoded:
            if not isinstance(entry, Mapping):
                continue
            if bound is not None:
                dt = _parse_iso_moment(str(entry.get("when", "") or ""))
                if dt is None or dt >= bound:
                    continue
            eligible.append(entry)
            if len(eligible) >= _DURATIONS_LOOKBACK:
                break
        if not eligible:
            return {}, 0.0, ()

        def _scope_ok(row_data: Mapping[str, Any]) -> bool:
            rec_s = str(row_data.get("scope", "") or "")
            if scope == "affected":
                return rec_s == "affected"
            if scope == "full":
                return rec_s in ("full", "")
            return True

        head_rows = (
            [r for r in eligible if _scope_ok(r)][:_DURATIONS_NEWEST]
            if scope
            else eligible[:_DURATIONS_NEWEST]
        )
        head_names = {str(r.get("name", "")) for r in head_rows}
        seen: dict[str, list[float]] = defaultdict(list)
        used: list[str] = []
        for row_data in eligible:
            r_name = str(row_data.get("name", ""))
            contributed = r_name in head_names
            held = row_data.get("items")
            if isinstance(held, Mapping):
                for name, sec in held.items():
                    if isinstance(sec, (int, float)) and not isinstance(sec, bool):
                        vals = seen[str(name)]
                        if len(vals) < _DURATIONS_NEWEST:
                            vals.append(float(sec))
                            contributed = True
            if contributed and r_name:
                used.append(r_name)
        medians = {
            name: round(statistics.median(vals), 1)
            for name, vals in sorted(seen.items())
        }
        heads = [
            max(0.0, float(r.get("head", 0.0)))
            for r in head_rows
            if isinstance(r.get("head", 0.0), (int, float))
            and not isinstance(r.get("head", 0.0), bool)
        ]
        head_med = round(statistics.median(heads), 1) if heads else 0.0
        return medians, head_med, tuple(used)

    def put_part_records(
        self,
        namespace: str,
        entries: Sequence[Mapping[str, Any]],
        *,
        blobs: Mapping[str, bytes] | None = None,
        base: str = "local",
        leg: str = "local",
        valid_units: Collection[str] | None = None,
        now: datetime | None = None,
    ) -> str:
        """Write compact CBOR namespaced part records with kept-demotion and blobs."""
        if not namespace.strip():
            return "refusing: namespace is required"
        moment = (now or datetime.now(UTC)).astimezone(UTC)
        stamp = moment.strftime(_KEPT_STAMP_FMT)
        default_since = moment.isoformat()
        ns_slug = git.slug(namespace)
        base_slug = _norm_base(base)
        leg_slug = _norm_leg(leg)

        with self._store.writer_lease(), self._lock:
            for attempt in range(_MAX_CAS_RETRIES):
                base_ver = self._store.ref_engine.head_version_digest(self.namespace)
                parts_root = self._map_root(_PARTS_REF)
                kept_root = self._map_root(_KEPT_PARTS_REF)
                blobs_root = self._map_root(_PART_BLOBS_REF)

                part_muts: dict[bytes, cbor.Value | ProllyMissing] = {}
                kept_muts: dict[bytes, cbor.Value | ProllyMissing] = {}

                for raw_entry in entries:
                    unit = str(raw_entry.get("unit", "")).strip()
                    key = str(raw_entry.get("key", "")).strip()
                    if not unit or not key:
                        continue
                    record_dict: dict[str, Any] = {
                        "namespace": ns_slug,
                        "unit": unit,
                        "key": key,
                        "payload": raw_entry.get("payload"),
                        "blob_refs": list(raw_entry.get("blob_refs") or ()),
                        "run": str(raw_entry.get("run", "") or ""),
                        "sha": str(raw_entry.get("sha", "") or ""),
                        "since": str(raw_entry.get("since", "") or default_since),
                    }
                    p_key = _part_map_key(ns_slug, base_slug, leg_slug, unit)
                    found_old, old_raw = prolly_get(self._blocks, parts_root, p_key)
                    if found_old:
                        old_val = _load_blob_value(self._store.engine, old_raw)
                        if isinstance(old_val, Mapping):
                            old_key = str(old_val.get("key", "") or "")
                            if old_key and old_key != key:
                                k_key = _kept_part_map_key(
                                    ns_slug, base_slug, leg_slug, stamp, old_key, unit
                                )
                                kept_muts[k_key] = old_val
                    part_muts[p_key] = to_cbor_value(record_dict)

                if valid_units is not None:
                    allowed = set(valid_units)
                    prefix = f"{ns_slug}\x00{base_slug}\x00{leg_slug}\x00".encode()
                    for k_bytes, old_raw in prolly_range_iter(self._blocks, parts_root):
                        if not k_bytes.startswith(prefix):
                            continue
                        u_name = k_bytes[len(prefix) :].decode("utf-8")
                        if u_name not in allowed and k_bytes not in part_muts:
                            old_val = _load_blob_value(self._store.engine, old_raw)
                            if isinstance(old_val, Mapping):
                                old_key = str(old_val.get("key", "") or "")
                                if old_key:
                                    k_key = _kept_part_map_key(
                                        ns_slug,
                                        base_slug,
                                        leg_slug,
                                        stamp,
                                        old_key,
                                        u_name,
                                    )
                                    kept_muts[k_key] = old_val
                            part_muts[k_bytes] = PROLLY_MISSING

                # Prune expired/excess kept parts for (ns_slug, base_slug, leg_slug).
                kept_prefix = f"{ns_slug}\x00{base_slug}\x00{leg_slug}\x00".encode()
                candidate_kept: dict[bytes, tuple[datetime, str, str]] = {}
                for k_bytes, _v in prolly_range_iter(self._blocks, kept_root):
                    if not k_bytes.startswith(kept_prefix):
                        continue
                    tail = k_bytes[len(kept_prefix) :].decode("utf-8")
                    segs = tail.split("\x00", 2)
                    if len(segs) != 3:
                        kept_muts[k_bytes] = PROLLY_MISSING
                        continue
                    try:
                        k_dt = datetime.strptime(segs[0], _KEPT_STAMP_FMT).replace(
                            tzinfo=UTC
                        )
                    except ValueError:
                        kept_muts[k_bytes] = PROLLY_MISSING
                        continue
                    candidate_kept[k_bytes] = (k_dt, segs[1], segs[2])
                for k_bytes, k_val in list(kept_muts.items()):
                    if isinstance(k_val, ProllyMissing) or not k_bytes.startswith(
                        kept_prefix
                    ):
                        continue
                    tail = k_bytes[len(kept_prefix) :].decode("utf-8")
                    segs = tail.split("\x00", 2)
                    if len(segs) == 3:
                        k_dt = datetime.strptime(segs[0], _KEPT_STAMP_FMT).replace(
                            tzinfo=UTC
                        )
                        candidate_kept[k_bytes] = (k_dt, segs[1], segs[2])

                for drop_key in _prunable_kept_map_keys(candidate_kept, moment):
                    if drop_key in kept_muts:
                        del kept_muts[drop_key]
                    else:
                        kept_muts[drop_key] = PROLLY_MISSING

                updates: dict[str, bytes | None] = {}
                if part_muts:
                    enc_p = _encode_muts(self._store.engine, part_muts)
                    updates[_PARTS_REF] = prolly_apply_mutations(
                        self._blocks, parts_root, enc_p
                    )
                if kept_muts:
                    enc_k = _encode_muts(self._store.engine, kept_muts)
                    updates[_KEPT_PARTS_REF] = prolly_apply_mutations(
                        self._blocks, kept_root, enc_k
                    )
                if blobs:
                    raw_blob_muts: dict[bytes, bytes | ProllyMissing] = {
                        _part_blob_map_key(ns_slug, bid): raw_b
                        for bid, raw_b in blobs.items()
                    }
                    enc_b = _encode_raw_muts(self._store.engine, raw_blob_muts)
                    updates[_PART_BLOBS_REF] = prolly_apply_mutations(
                        self._blocks, blobs_root, enc_b
                    )
                if not updates:
                    return ""
                try:
                    self._store.ref_engine.set_refs(
                        self.namespace, updates, base_version=base_ver
                    )
                    return ""
                except RefConflict:
                    if attempt + 1 >= _MAX_CAS_RETRIES:
                        raise
        return ""

    def get_part_record(
        self,
        namespace: str,
        unit: str,
        *,
        key: str | None = None,
        bases: Sequence[str] = ("local", MAIN),
        leg: str = "local",
        before: datetime | None = None,
    ) -> dict[str, Any] | None:
        """Look up a stored part record across *bases* (current then kept)."""
        if not namespace.strip() or not unit.strip():
            return None
        self.warm_seed_from_git()
        ns_slug = git.slug(namespace)
        leg_slug = _norm_leg(leg)
        bound = _normalize_bound(before)
        raw_parts = self._store.ref_engine.get_ref(self.namespace, _PARTS_REF)
        raw_kept = self._store.ref_engine.get_ref(self.namespace, _KEPT_PARTS_REF)

        norm_bases = tuple(dict.fromkeys(_norm_base(b) for b in bases))
        for b_slug in norm_bases:
            if raw_parts is not None:
                p_key = _part_map_key(ns_slug, b_slug, leg_slug, unit)
                found, raw_val = prolly_get(self._blocks, raw_parts, p_key)
                if found:
                    val = _load_blob_value(self._store.engine, raw_val)
                    if isinstance(val, Mapping) and _part_before(
                        str(val.get("since") or ""), bound
                    ):
                        rec_key = str(val.get("key", "") or "")
                        if key is None or rec_key == key:
                            return dict(cast("Mapping[str, Any]", val))
            if key is not None and raw_kept is not None:
                k_prefix = f"{ns_slug}\x00{b_slug}\x00{leg_slug}\x00".encode()
                k_suffix = f"\x00{key}\x00{unit}".encode()
                matches: list[tuple[bytes, cbor.Value]] = [
                    (kb, rv)
                    for kb, rv in prolly_range_iter(self._blocks, raw_kept)
                    if kb.startswith(k_prefix) and kb.endswith(k_suffix)
                ]
                for _kb, rv in sorted(matches, key=lambda pair: pair[0], reverse=True):
                    val = _load_blob_value(self._store.engine, rv)
                    if (
                        isinstance(val, Mapping)
                        and str(val.get("key", "") or "") == key
                        and _part_before(str(val.get("since") or ""), bound)
                    ):
                        return dict(cast("Mapping[str, Any]", val))
        return None

    def list_part_records(
        self,
        namespace: str,
        *,
        base: str = "local",
        leg: str = "local",
        before: datetime | None = None,
    ) -> dict[str, dict[str, Any]]:
        """List current part records for `(namespace, base, leg)` keyed by unit."""
        self.warm_seed_from_git()
        raw_parts = self._store.ref_engine.get_ref(self.namespace, _PARTS_REF)
        if raw_parts is None:
            return {}
        bound = _normalize_bound(before)
        fields = (git.slug(namespace), _norm_base(base), _norm_leg(leg), "")
        prefix = "\x00".join(fields).encode()
        out: dict[str, dict[str, Any]] = {}
        for k_bytes, raw_val in prolly_range_iter(self._blocks, raw_parts):
            if not k_bytes.startswith(prefix):
                continue
            val = _load_blob_value(self._store.engine, raw_val)
            if isinstance(val, Mapping) and _part_before(
                str(val.get("since") or ""), bound
            ):
                u_name = k_bytes[len(prefix) :].decode("utf-8")
                out[u_name] = dict(cast("Mapping[str, Any]", val))
        return out

    def put_part_blobs(self, namespace: str, blobs: Mapping[str, bytes]) -> str:
        """Store content-addressed shared part blobs under *namespace*."""
        if not blobs:
            return ""
        ns_slug = git.slug(namespace)
        raw_muts: dict[bytes, bytes | ProllyMissing] = {
            _part_blob_map_key(ns_slug, bid): data for bid, data in blobs.items()
        }
        with self._store.writer_lease():
            enc = _encode_raw_muts(self._store.engine, raw_muts)
            with self._lock:
                for attempt in range(_MAX_CAS_RETRIES):
                    base_ver = self._store.ref_engine.head_version_digest(
                        self.namespace
                    )
                    b_root = self._map_root(_PART_BLOBS_REF)
                    new_root = prolly_apply_mutations(self._blocks, b_root, enc)
                    try:
                        self._store.ref_engine.set_refs(
                            self.namespace,
                            {_PART_BLOBS_REF: new_root},
                            base_version=base_ver,
                        )
                        return ""
                    except RefConflict:
                        if attempt + 1 >= _MAX_CAS_RETRIES:
                            raise
        return ""

    def get_part_blobs(
        self, namespace: str, blob_ids: Collection[str]
    ) -> dict[str, bytes]:
        """Read content-addressed shared part blobs under *namespace*."""
        if not blob_ids:
            return {}
        self.warm_seed_from_git()
        raw_root = self._store.ref_engine.get_ref(self.namespace, _PART_BLOBS_REF)
        if raw_root is None:
            return {}
        ns_slug = git.slug(namespace)
        out: dict[str, bytes] = {}
        for bid in blob_ids:
            found, raw_val = prolly_get(
                self._blocks, raw_root, _part_blob_map_key(ns_slug, bid)
            )
            if not found:
                continue
            data = _load_raw_bytes(self._store.engine, raw_val)
            if data is not None:
                out[bid] = data
        return out

    def promote_part_records(
        self,
        namespace: str,
        *,
        source_bases: Sequence[str],
        target_base: str = MAIN,
        legs: Sequence[str],
        valid_units_by_leg: Mapping[str, Collection[str]] | None = None,
        now: datetime | None = None,
    ) -> str:
        """Promote part records from *source_bases* onto *target_base* across *legs*."""
        moment = (now or datetime.now(UTC)).astimezone(UTC)
        promoted_since = moment.isoformat()
        target_slug = _norm_base(target_base)
        clean_sources = [
            _norm_base(s)
            for s in source_bases
            if s.strip() and _norm_base(s) != target_slug
        ]
        if not clean_sources or not legs:
            return ""
        for idx, src_slug in enumerate(clean_sources):
            is_final = idx + 1 == len(clean_sources)
            for leg in legs:
                src_records = self.list_part_records(namespace, base=src_slug, leg=leg)
                tgt_existing = self.list_part_records(
                    namespace, base=target_slug, leg=leg
                )
                to_put: list[dict[str, Any]] = []
                for u_name, rec in src_records.items():
                    if not is_final and u_name in tgt_existing:
                        old_run = str(tgt_existing[u_name].get("run", "") or "")
                        new_run = str(rec.get("run", "") or "")
                        if (
                            old_run.isdigit()
                            and new_run.isdigit()
                            and int(new_run) < int(old_run)
                        ):
                            continue
                    stamped = dict(rec)
                    if (
                        u_name not in tgt_existing
                        or tgt_existing[u_name].get("key") != rec.get("key")
                        or tgt_existing[u_name].get("payload") != rec.get("payload")
                    ):
                        stamped["since"] = promoted_since
                    to_put.append(stamped)
                valid_for_leg = (
                    valid_units_by_leg.get(leg)
                    if (is_final and valid_units_by_leg is not None)
                    else None
                )
                if to_put or valid_for_leg is not None:
                    self.put_part_records(
                        namespace,
                        to_put,
                        base=target_slug,
                        leg=leg,
                        valid_units=valid_for_leg,
                        now=moment,
                    )
        return ""

    def prune(
        self,
        *,
        drop_units: Collection[str] = (),
        valid_part_units: Mapping[tuple[str, str], Collection[str]] | None = None,
        now: datetime | None = None,
        dry_run: bool = False,
    ) -> tuple[int, int]:
        """Drop *drop_units*, unused read-sets, old ring items and orphan parts."""
        summary = self.prune_summary(
            drop_units=drop_units,
            valid_part_units=valid_part_units,
            now=now,
            dry_run=dry_run,
        )
        return summary["units"], summary["reads"]

    def prune_summary(
        self,
        *,
        drop_units: Collection[str] = (),
        valid_part_units: Mapping[tuple[str, str], Collection[str]] | None = None,
        now: datetime | None = None,
        dry_run: bool = False,
    ) -> dict[str, int]:
        """Detailed prune across units, footprints, hermetic ring, parts, and blobs."""
        moment = (now or datetime.now(UTC)).astimezone(UTC)
        drop_set = set(drop_units)
        raw_units_root = self._store.ref_engine.get_ref(self.namespace, _UNITS_REF)
        dropped_unit_keys: list[bytes] = []
        referenced_fps: set[str] = set()
        referenced_hfps: list[bytes] = []
        if raw_units_root is not None:
            for k_bytes, raw_val in prolly_range_iter(self._blocks, raw_units_root):
                row = _decode_stored_unit_row(
                    self._store.engine,
                    raw_val,
                    descriptor_loader=self.get_hermetic_descriptor,
                )
                if row is None:
                    continue
                if row.unit in drop_set or git.slug(row.unit) in drop_set:
                    dropped_unit_keys.append(k_bytes)
                    continue
                for entry in row.entries:
                    if entry.read_set:
                        referenced_fps.add(entry.read_set)
                    if len(entry.hermetic_fp) == 32:
                        referenced_hfps.append(entry.hermetic_fp)

        dropped_read_keys: list[bytes] = []
        raw_reads = self._store.ref_engine.get_ref(self.namespace, _READS_REF)
        if raw_reads is not None:
            for k_bytes, _val in prolly_range_iter(self._blocks, raw_reads):
                fp = k_bytes.decode("utf-8")
                if fp not in referenced_fps:
                    dropped_read_keys.append(k_bytes)

        dropped_hfps: list[bytes] = []
        updated_ring_cbor: bytes | None = None
        raw_h_root = self._store.ref_engine.get_ref(self.namespace, _HERMETIC_REF)
        if raw_h_root is not None:
            prev_fps = self._existing_hermetic_fps(raw_h_root)
            if len(prev_fps) > HERMETIC_RING_LIMIT:
                ring_fps, updated_ring_cbor = _update_hermetic_ring(
                    self._read_ring_bytes(),
                    referenced_hfps,
                    existing_blob_names=(
                        f"{HERMETIC_PREFIX}{fp.hex()}.cbor" for fp in prev_fps
                    ),
                    limit=HERMETIC_RING_LIMIT,
                )
                allowed_h = set(ring_fps)
                dropped_hfps = [fp for fp in prev_fps if fp not in allowed_h]
            elif self._read_ring_bytes() is not None:
                cur_ring = _decode_hermetic_ring_cbor(self._read_ring_bytes())
                if len(cur_ring) > HERMETIC_RING_LIMIT:
                    _, updated_ring_cbor = _update_hermetic_ring(
                        self._read_ring_bytes(),
                        (),
                        limit=HERMETIC_RING_LIMIT,
                    )

        dropped_part_keys: list[bytes] = []
        dropped_kept_keys: list[bytes] = []
        surviving_part_records: list[Mapping[str, Any]] = []
        dropped_part_records: list[Mapping[str, Any]] = []

        raw_parts_root = self._store.ref_engine.get_ref(self.namespace, _PARTS_REF)
        norm_valid_parts: dict[tuple[str, str], set[str]] | None = None
        if valid_part_units is not None:
            norm_valid_parts = {
                (git.slug(ns), _norm_leg(lg)): set(units)
                for (ns, lg), units in valid_part_units.items()
            }
        if raw_parts_root is not None:
            for k_bytes, raw_val in prolly_range_iter(self._blocks, raw_parts_root):
                segs = k_bytes.decode("utf-8").split("\x00", 3)
                val = _load_blob_value(self._store.engine, raw_val)
                rec_map = (
                    cast("Mapping[str, Any]", val) if isinstance(val, Mapping) else {}
                )
                if len(segs) == 4 and norm_valid_parts is not None:
                    ns_s, _b_s, lg_s, u_s = segs
                    allowed_u = norm_valid_parts.get((ns_s, lg_s))
                    if allowed_u is not None and u_s not in allowed_u:
                        dropped_part_keys.append(k_bytes)
                        if rec_map:
                            dropped_part_records.append(rec_map)
                        continue
                if rec_map:
                    surviving_part_records.append(rec_map)

        raw_kept_root = self._store.ref_engine.get_ref(self.namespace, _KEPT_PARTS_REF)
        if raw_kept_root is not None:
            by_scope: dict[
                tuple[str, str, str], dict[bytes, tuple[datetime, str, str]]
            ] = {}
            kept_vals: dict[bytes, Mapping[str, Any]] = {}
            for k_bytes, raw_val in prolly_range_iter(self._blocks, raw_kept_root):
                val = _load_blob_value(self._store.engine, raw_val)
                if isinstance(val, Mapping):
                    kept_vals[k_bytes] = cast("Mapping[str, Any]", val)
                segs = k_bytes.decode("utf-8").split("\x00", 5)
                if len(segs) != 6:
                    dropped_kept_keys.append(k_bytes)
                    continue
                try:
                    k_dt = datetime.strptime(segs[3], _KEPT_STAMP_FMT).replace(
                        tzinfo=UTC
                    )
                except ValueError:
                    dropped_kept_keys.append(k_bytes)
                    continue
                by_scope.setdefault((segs[0], segs[1], segs[2]), {})[k_bytes] = (
                    k_dt,
                    segs[4],
                    segs[5],
                )
            for group_candidates in by_scope.values():
                dropped_kept_keys.extend(
                    _prunable_kept_map_keys(group_candidates, moment)
                )
            drop_k_set = set(dropped_kept_keys)
            for k_bytes, rec_map in kept_vals.items():
                if k_bytes in drop_k_set:
                    dropped_part_records.append(rec_map)
                else:
                    surviving_part_records.append(rec_map)

        dropped_blob_keys: list[bytes] = []
        raw_blobs_root = self._store.ref_engine.get_ref(self.namespace, _PART_BLOBS_REF)
        if raw_blobs_root is not None:
            blob_entries_by_ns: dict[str, list[tuple[bytes, str]]] = {}
            for k_bytes, _v in prolly_range_iter(self._blocks, raw_blobs_root):
                ns_s, sep, bid = k_bytes.decode("utf-8").partition("\x00")
                if sep:
                    blob_entries_by_ns.setdefault(ns_s, []).append((k_bytes, bid))
            for ns_s, ns_blobs in blob_entries_by_ns.items():
                ns_surviving = [
                    r
                    for r in surviving_part_records
                    if git.slug(str(r.get("namespace", ns_s))) == ns_s
                ]
                if not ns_surviving:
                    dropped_blob_keys.extend(kb for kb, _ in ns_blobs)
                    continue
                cand_tokens: set[str] = set()
                for _kb, bid in ns_blobs:
                    cand_tokens.add(bid)
                    cand_tokens.add(Path(bid).stem)
                cand_frozen = frozenset(t for t in cand_tokens if t)
                referenced_tokens: set[str] = set()
                for r in ns_surviving:
                    for br in r.get("blob_refs") or ():
                        referenced_tokens.add(str(br))
                    _collect_referenced_blob_tokens(
                        r.get("payload"), cand_frozen, referenced_tokens
                    )
                if not referenced_tokens:
                    ns_dropped = [
                        r
                        for r in dropped_part_records
                        if git.slug(str(r.get("namespace", ns_s))) == ns_s
                    ]
                    dropped_refs: set[str] = set()
                    for r in ns_dropped:
                        for br in r.get("blob_refs") or ():
                            dropped_refs.add(str(br))
                        _collect_referenced_blob_tokens(
                            r.get("payload"), cand_frozen, dropped_refs
                        )
                    if not dropped_refs:
                        continue
                for kb, bid in ns_blobs:
                    stem = Path(bid).stem
                    if bid not in referenced_tokens and (
                        not stem or stem not in referenced_tokens
                    ):
                        dropped_blob_keys.append(kb)

        if not dry_run and (
            dropped_unit_keys
            or dropped_read_keys
            or dropped_hfps
            or updated_ring_cbor is not None
            or dropped_part_keys
            or dropped_kept_keys
            or dropped_blob_keys
        ):
            with self._store.writer_lease(), self._lock:
                base_ver = self._store.ref_engine.head_version_digest(self.namespace)
                updates: dict[str, bytes | None] = {}
                if dropped_unit_keys:
                    updates[_UNITS_REF] = prolly_apply_mutations(
                        self._blocks,
                        self._map_root(_UNITS_REF),
                        dict.fromkeys(dropped_unit_keys, PROLLY_MISSING),
                    )
                if dropped_read_keys:
                    updates[_READS_REF] = prolly_apply_mutations(
                        self._blocks,
                        self._map_root(_READS_REF),
                        dict.fromkeys(dropped_read_keys, PROLLY_MISSING),
                    )
                if dropped_hfps:
                    updates[_HERMETIC_REF] = prolly_apply_mutations(
                        self._blocks,
                        self._map_root(_HERMETIC_REF),
                        dict.fromkeys(dropped_hfps, PROLLY_MISSING),
                    )
                if updated_ring_cbor is not None:
                    updates[_HERMETIC_RING_REF] = self._store.engine.put(
                        updated_ring_cbor
                    )
                if dropped_part_keys:
                    updates[_PARTS_REF] = prolly_apply_mutations(
                        self._blocks,
                        self._map_root(_PARTS_REF),
                        dict.fromkeys(dropped_part_keys, PROLLY_MISSING),
                    )
                if dropped_kept_keys:
                    updates[_KEPT_PARTS_REF] = prolly_apply_mutations(
                        self._blocks,
                        self._map_root(_KEPT_PARTS_REF),
                        dict.fromkeys(dropped_kept_keys, PROLLY_MISSING),
                    )
                if dropped_blob_keys:
                    updates[_PART_BLOBS_REF] = prolly_apply_mutations(
                        self._blocks,
                        self._map_root(_PART_BLOBS_REF),
                        dict.fromkeys(dropped_blob_keys, PROLLY_MISSING),
                    )
                self._store.ref_engine.set_refs(
                    self.namespace, updates, base_version=base_ver
                )
            _sweep_and_compact(self._store)
        return {
            "units": len(dropped_unit_keys),
            "reads": len(dropped_read_keys),
            "hermetic": len(dropped_hfps),
            "parts": len(dropped_part_keys) + len(dropped_kept_keys),
            "part_blobs": len(dropped_blob_keys),
        }


def _prunable_kept_map_keys(
    candidates: Mapping[bytes, tuple[datetime, str, str]],
    moment: datetime,
) -> frozenset[bytes]:
    drop: set[bytes] = set()
    by_unit: dict[str, list[tuple[datetime, str, bytes]]] = {}
    for k_bytes, (when, closure_key, unit_name) in candidates.items():
        if moment - when > PARTS_KEPT_FOR:
            drop.add(k_bytes)
            continue
        by_unit.setdefault(unit_name, []).append((when, closure_key, k_bytes))

    for entries in by_unit.values():
        young: list[tuple[datetime, str, bytes]] = []
        aged: list[tuple[datetime, str, bytes]] = []
        for entry in entries:
            if moment - entry[0] < PARTS_MIN_KEPT_AGE:
                young.append(entry)
            else:
                aged.append(entry)
        young.sort(key=lambda item: (item[0], item[2]), reverse=True)
        young_closures: set[str] = set()
        for _w, closure_key, k_bytes in young:
            if closure_key in young_closures:
                drop.add(k_bytes)
            else:
                young_closures.add(closure_key)
        budget = max(0, KEEP_PARTS_CLOSURES - len(young_closures))
        seen = set(young_closures)
        added = 0
        aged.sort(key=lambda item: (item[0], item[2]), reverse=True)
        for _w, closure_key, k_bytes in aged:
            if closure_key in seen:
                drop.add(k_bytes)
            elif added < budget:
                seen.add(closure_key)
                added += 1
            else:
                drop.add(k_bytes)
    return frozenset(drop)


def _decode_git_part_bytes(
    raw_bytes: bytes,
    *,
    namespace: str,
    fallback_name: str = "",
) -> dict[str, Any] | None:
    stripped = raw_bytes.lstrip()
    if stripped.startswith(b"{"):
        try:
            loaded = json.loads(raw_bytes.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            return None
        if not isinstance(loaded, Mapping):
            return None
        unit = str(
            loaded.get("unit", "")
            or fallback_name.removesuffix(".json").removesuffix(".cbor")
        )
        key = str(loaded.get("key") or loaded.get("closure") or "")
        payload = loaded.get("payload")
        if payload is None and "parts" in loaded:
            payload = {
                name: loaded[name] for name in ("schema", "parts") if name in loaded
            }
        return {
            "namespace": namespace,
            "unit": unit,
            "key": key,
            "payload": payload,
            "blob_refs": list(loaded.get("blob_refs") or ()),
            "run": str(loaded.get("run", "") or ""),
            "sha": str(loaded.get("sha", "") or ""),
            "since": str(loaded.get("since") or loaded.get("when") or ""),
        }
    try:
        decoded = cbor.decode(raw_bytes)
    except Exception:
        return None
    if not isinstance(decoded, Mapping):
        return None
    return {
        "namespace": str(decoded.get("ns") or decoded.get("namespace") or namespace),
        "unit": str(decoded.get("u") or decoded.get("unit") or ""),
        "key": str(decoded.get("k") or decoded.get("key") or ""),
        "payload": decoded.get("p") if "p" in decoded else decoded.get("payload"),
        "blob_refs": list(decoded.get("b") or decoded.get("blob_refs") or ()),
        "run": str(decoded.get("r") or decoded.get("run") or ""),
        "sha": str(decoded.get("s") or decoded.get("sha") or ""),
        "since": str(decoded.get("t") or decoded.get("since") or ""),
    }


__all__ = [
    "POOL_PACK_THRESHOLD",
    "POOL_SUBPATH",
    "ProofStore",
    "resolve_local_strongroom",
    "to_cbor_value",
]
