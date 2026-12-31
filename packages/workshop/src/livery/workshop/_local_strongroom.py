"""Local `.workshop/strongroom/` backing for desk proofs and coverage parts.

Linked worktrees share one deduplicated strongroom object pool under the
common checkout's `.workshop/strongroom/` while writing isolated per-worktree
ref namespaces (`proofs-<slug>` and `coverage-<slug>`) using `ProllyMap`
(`SRP1`) roots with `mutation="volatile"`, `merge="map-union"`,
`history="none"`, and `durability="os"`.

All `.git/` inspection is read-only so sandboxed agents with a read-only
`.git/` directory can warm-seed from fetched `proved/main/*` and
`proved-parts/coverage/main/*` refs and continue recording local proofs and
coverage parts with zero `.git/objects/` churn.
"""

from __future__ import annotations

import hashlib
import json
import threading
from collections.abc import Collection, Mapping, Sequence
from datetime import datetime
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
    KEEP_READ_SETS,
    MAIN,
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
_PARTS_REF = "parts"
_FACTS_REF = "facts"
_MAX_CAS_RETRIES = 5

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


def _to_cbor_value(value: Any) -> cbor.Value:
    if value is None or isinstance(value, (bool, int, float, bytes, str)):
        return value
    if isinstance(value, Mapping):
        return {str(k): _to_cbor_value(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_to_cbor_value(item) for item in value]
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
            cast(Mapping[str, Any], decoded),
            descriptor_loader=descriptor_loader,
        )
    if isinstance(raw_val, Mapping):
        return UnitRow.from_dict(
            cast(Mapping[str, Any], raw_val),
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
        return decode_footprint_blob(cast(Mapping[str, Any], decoded))
    if isinstance(raw_val, Mapping):
        return decode_footprint_blob(cast(Mapping[str, Any], raw_val))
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


def _sweep_and_compact(store: Store, *, grace_ns: int = 60_000_000_000) -> None:
    res = sweep(store.engine, store.ref_engine, grace_ns=grace_ns)
    compact(
        store.engine,
        live_digests=set(res.kept_digests),
        grace_ns=grace_ns,
        train_dict=True,
        auto_delta=True,
    )


class ProofStore:
    """Local strongroom `ProllyMap` store for desk proof rows and read-sets."""

    def __init__(self, root: Path, pool_dir: Path, slug: str) -> None:
        self.root: Path = root.resolve()
        self.pool_dir: Path = pool_dir
        self.slug: str = slug
        self.namespace: str = f"proofs-{slug}"
        self._store = _open_pool(pool_dir, [_ns_config(self.namespace)])
        self._blocks = EngineBlockStore(self._store.engine)
        self._lock = _ns_lock(pool_dir, self.namespace)

    @classmethod
    def for_checkout(cls, root: Path) -> ProofStore:
        """Open (or create) the local `ProofStore` for checkout *root*."""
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
        """Seed missing unit rows and hermetic descriptors from `proved/main/*`."""
        if self._store.ref_engine.get_ref(self.namespace, _SEEDED_REF) is not None:
            return 0
        from livery.workshop._ci_context import state_store

        seeded_unit_cbor: dict[bytes, bytes] = {}
        seeded_hermetic_cbor: dict[bytes, bytes] = {}
        touched_hfps: list[bytes] = []
        try:
            target = state_store(self.root) if git_store is None else git_store
            existing_root = self._map_root(_UNITS_REF)

            def _seed_from_active_snapshot() -> list[tuple[str, ...]] | None:
                main_keys = FAMILY.listed(target, MAIN)
                if main_keys:
                    for key in main_keys:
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
                            u_key = row.unit.encode("utf-8")
                            already, _val = prolly_get(
                                self._blocks, existing_root, u_key
                            )
                            if not already and u_key not in seeded_unit_cbor:
                                seeded_unit_cbor[u_key] = row.encode_cbor()
                return main_keys

            with git.fetched_snapshot(target):
                main_keys = _seed_from_active_snapshot()
            if main_keys is None:
                with git.remote_snapshot(target, quarantine=True):
                    _seed_from_active_snapshot()
        except (OSError, git.GitError, ValueError):
            pass

        if not seeded_unit_cbor and not seeded_hermetic_cbor:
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
            seeded_blob = self._store.engine.put(b"1")
            with self._lock:
                for attempt in range(_MAX_CAS_RETRIES):
                    base_ver = self._store.ref_engine.head_version_digest(
                        self.namespace
                    )
                    updates: dict[str, bytes | None] = {_SEEDED_REF: seeded_blob}
                    if unit_digests:
                        units_root = self._map_root(_UNITS_REF)
                        updates[_UNITS_REF] = prolly_apply_mutations(
                            self._blocks, units_root, unit_digests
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
        return len(seeded_unit_cbor)

    def write_observations(
        self,
        observations: Sequence[Observation],
        *,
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
                        key_bytes = new_row.unit.encode("utf-8")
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

    def read_unit_rows(self, *, warm_seed: bool = True) -> tuple[UnitRow, ...]:
        """Return all `UnitRow`s recorded in this worktree's `ProllyMap`."""
        if warm_seed:
            self.warm_seed_from_git()
        raw_root = self._store.ref_engine.get_ref(self.namespace, _UNITS_REF)
        if raw_root is None:
            return ()
        rows: list[UnitRow] = []
        for _k, raw_val in prolly_range_iter(self._blocks, raw_root):
            row = _decode_stored_unit_row(
                self._store.engine,
                raw_val,
                descriptor_loader=self.get_hermetic_descriptor,
            )
            if row is not None:
                rows.append(row)
        return tuple(rows)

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
        for uid in target_units:
            found, raw_val = prolly_get(self._blocks, raw_units, uid.encode("utf-8"))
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

    def prune(
        self,
        *,
        drop_units: Collection[str] = (),
        dry_run: bool = False,
    ) -> tuple[int, int]:
        """Drop *drop_units*, unreferenced read-sets, and >100 hermetic ring entries."""
        drop_set = set(drop_units)
        rows = self.read_unit_rows(warm_seed=False)
        dropped_unit_keys: list[str] = []
        referenced_fps: set[str] = set()
        referenced_hfps: list[bytes] = []
        for row in rows:
            if row.unit in drop_set or git.slug(row.unit) in drop_set:
                dropped_unit_keys.append(row.unit)
                continue
            for entry in row.entries:
                if entry.read_set:
                    referenced_fps.add(entry.read_set)
                if len(entry.hermetic_fp) == 32:
                    referenced_hfps.append(entry.hermetic_fp)

        dropped_read_keys: list[str] = []
        raw_reads = self._store.ref_engine.get_ref(self.namespace, _READS_REF)
        if raw_reads is not None:
            for k_bytes, _val in prolly_range_iter(self._blocks, raw_reads):
                fp = k_bytes.decode("utf-8")
                if fp not in referenced_fps:
                    dropped_read_keys.append(fp)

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

        if not dry_run and (
            dropped_unit_keys
            or dropped_read_keys
            or dropped_hfps
            or updated_ring_cbor is not None
        ):
            unit_muts: dict[bytes, cbor.Value | ProllyMissing] = {
                u.encode("utf-8"): PROLLY_MISSING for u in dropped_unit_keys
            }
            read_muts: dict[bytes, cbor.Value | ProllyMissing] = {
                fp.encode("utf-8"): PROLLY_MISSING for fp in dropped_read_keys
            }
            h_muts: dict[bytes, cbor.Value | ProllyMissing] = dict.fromkeys(
                dropped_hfps, PROLLY_MISSING
            )
            with self._store.writer_lease(), self._lock:
                base_ver = self._store.ref_engine.head_version_digest(self.namespace)
                updates: dict[str, bytes | None] = {}
                if unit_muts:
                    updates[_UNITS_REF] = prolly_apply_mutations(
                        self._blocks, self._map_root(_UNITS_REF), unit_muts
                    )
                if read_muts:
                    updates[_READS_REF] = prolly_apply_mutations(
                        self._blocks, self._map_root(_READS_REF), read_muts
                    )
                if h_muts:
                    updates[_HERMETIC_REF] = prolly_apply_mutations(
                        self._blocks, self._map_root(_HERMETIC_REF), h_muts
                    )
                if updated_ring_cbor is not None:
                    updates[_HERMETIC_RING_REF] = self._store.engine.put(
                        updated_ring_cbor
                    )
                self._store.ref_engine.set_refs(
                    self.namespace, updates, base_version=base_ver
                )
            _sweep_and_compact(self._store)
        return len(dropped_unit_keys), len(dropped_read_keys)


class CoverageStore:
    """Local strongroom `ProllyMap` store for desk coverage parts and facts."""

    def __init__(self, root: Path, pool_dir: Path, slug: str) -> None:
        self.root: Path = root.resolve()
        self.pool_dir: Path = pool_dir
        self.slug: str = slug
        self.namespace: str = f"coverage-{slug}"
        self._store = _open_pool(pool_dir, [_ns_config(self.namespace)])
        self._blocks = EngineBlockStore(self._store.engine)
        self._lock = _ns_lock(pool_dir, self.namespace)

    @classmethod
    def for_checkout(cls, root: Path) -> CoverageStore:
        """Open (or create) the local `CoverageStore` for checkout *root*."""
        pool_dir, slug = resolve_local_strongroom(root)
        return cls(root, pool_dir, slug)

    def _map_root(self, ref_name: str) -> bytes:
        raw = self._store.ref_engine.get_ref(self.namespace, ref_name)
        return _resolve_blob_map_root(self._store.engine, self._blocks, raw)

    def _commit(
        self,
        *,
        part_muts: Mapping[bytes, cbor.Value | ProllyMissing] | None = None,
        fact_muts: Mapping[bytes, cbor.Value | ProllyMissing] | None = None,
        mark_seeded: bool = False,
    ) -> None:
        with self._store.writer_lease():
            encoded_parts = (
                _encode_muts(self._store.engine, part_muts) if part_muts else None
            )
            encoded_facts = (
                _encode_muts(self._store.engine, fact_muts) if fact_muts else None
            )
            with self._lock:
                for attempt in range(_MAX_CAS_RETRIES):
                    base_ver = self._store.ref_engine.head_version_digest(
                        self.namespace
                    )
                    updates: dict[str, bytes | None] = {}
                    if encoded_parts:
                        updates[_PARTS_REF] = prolly_apply_mutations(
                            self._blocks, self._map_root(_PARTS_REF), encoded_parts
                        )
                    if encoded_facts:
                        updates[_FACTS_REF] = prolly_apply_mutations(
                            self._blocks, self._map_root(_FACTS_REF), encoded_facts
                        )
                    if mark_seeded:
                        updates[_SEEDED_REF] = self._store.engine.put(b"1")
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

    def warm_seed_from_git(self, git_store: git.StateStore | None = None) -> int:
        """Seed missing coverage parts and facts from `proved-parts/coverage/main/*`."""
        if self._store.ref_engine.get_ref(self.namespace, _SEEDED_REF) is not None:
            return 0
        from livery.workshop._ci_context import state_store

        part_muts: dict[bytes, cbor.Value | ProllyMissing] = {}
        fact_muts: dict[bytes, cbor.Value | ProllyMissing] = {}
        try:
            target = state_store(self.root) if git_store is None else git_store
            existing_parts = self._map_root(_PARTS_REF)

            def _seed_from_active_snapshot() -> list[tuple[str, ...]] | None:
                keys = PROVED_PARTS.listed(target, "coverage", MAIN)
                if keys:
                    for key in keys:
                        found = PROVED_PARTS.at(*key).rows(target)
                        if found.failed:
                            continue
                        for raw in found.rows:
                            if "/" in raw.name:
                                continue
                            unit = str(raw.data.get("unit", "")) or (
                                raw.name.removesuffix(".json")
                            )
                            key_bytes = unit.encode("utf-8")
                            already, _val = prolly_get(
                                self._blocks, existing_parts, key_bytes
                            )
                            if not already:
                                part_muts[key_bytes] = _to_cbor_value(dict(raw.data))
                        for blob_name, blob_text in found.blobs.items():
                            if blob_name.startswith("blobs/facts/"):
                                fact_id = blob_name.removeprefix(
                                    "blobs/facts/"
                                ).removesuffix(".json")
                                fact_muts[fact_id.encode("utf-8")] = blob_text
                return keys

            with git.fetched_snapshot(target):
                keys = _seed_from_active_snapshot()
            if keys is None:
                with git.remote_snapshot(target, quarantine=True):
                    _seed_from_active_snapshot()
        except (OSError, git.GitError, ValueError):
            pass
        self._commit(
            part_muts=part_muts or None,
            fact_muts=fact_muts or None,
            mark_seeded=True,
        )
        return len(part_muts)

    def put_part(
        self,
        unit: str,
        row_key: str,
        payload: Mapping[str, Any],
        *,
        facts: Mapping[str, str] | None = None,
    ) -> None:
        """Write one coverage part for *unit* at *row_key* and optional *facts*."""
        part_muts: dict[bytes, cbor.Value | ProllyMissing] = {
            unit.encode("utf-8"): _to_cbor_value(
                {"unit": unit, "key": row_key, "payload": dict(payload)}
            )
        }
        fact_muts: dict[bytes, cbor.Value | ProllyMissing] | None = None
        if facts:
            fact_muts = {k.encode("utf-8"): v for k, v in facts.items()}
        self._commit(part_muts=part_muts, fact_muts=fact_muts)

    def get_part(
        self, unit: str, *, row_key: str | None = None
    ) -> dict[str, Any] | None:
        """Read a coverage part for *unit*, checking *row_key* when supplied."""
        raw_root = self._store.ref_engine.get_ref(self.namespace, _PARTS_REF)
        if raw_root is None:
            return None
        found, raw_val = prolly_get(self._blocks, raw_root, unit.encode("utf-8"))
        if not found:
            return None
        val = _load_blob_value(self._store.engine, raw_val)
        if not isinstance(val, Mapping):
            return None
        entry = dict(cast(Mapping[str, Any], val))
        if row_key is not None:
            if str(entry.get("key", "")) != row_key:
                return None
            payload = entry.get("payload")
            return dict(payload) if isinstance(payload, Mapping) else None
        return entry

    def list_parts(self) -> dict[str, dict[str, Any]]:
        """Return all stored coverage parts keyed by unit name."""
        raw_root = self._store.ref_engine.get_ref(self.namespace, _PARTS_REF)
        if raw_root is None:
            return {}
        out: dict[str, dict[str, Any]] = {}
        for k_bytes, raw_val in prolly_range_iter(self._blocks, raw_root):
            val = _load_blob_value(self._store.engine, raw_val)
            if isinstance(val, Mapping):
                out[k_bytes.decode("utf-8")] = dict(cast(Mapping[str, Any], val))
        return out

    def put_facts(self, facts: Mapping[str, str]) -> None:
        """Store shared coverage facts blobs in the `facts` `ProllyMap`."""
        if not facts:
            return
        self._commit(fact_muts={k.encode("utf-8"): v for k, v in facts.items()})

    def get_fact(self, name: str) -> str | None:
        """Read a stored facts blob by *name*, or `None` when absent."""
        raw_root = self._store.ref_engine.get_ref(self.namespace, _FACTS_REF)
        if raw_root is None:
            return None
        found, raw_val = prolly_get(self._blocks, raw_root, name.encode("utf-8"))
        if not found:
            return None
        val = _load_blob_value(self._store.engine, raw_val)
        if type(val) is not str:
            return None
        return val

    def prune(
        self,
        *,
        valid_units: Collection[str] | None = None,
        referenced_facts: Collection[str] | None = None,
        dry_run: bool = False,
    ) -> tuple[int, int]:
        """Drop stale parts/facts outside *valid_units* / *referenced_facts*."""
        dropped_parts: list[bytes] = []
        if valid_units is not None:
            valid_set = set(valid_units)
            raw_parts = self._store.ref_engine.get_ref(self.namespace, _PARTS_REF)
            if raw_parts is not None:
                for k_bytes, _val in prolly_range_iter(self._blocks, raw_parts):
                    if k_bytes.decode("utf-8") not in valid_set:
                        dropped_parts.append(k_bytes)
        dropped_facts: list[bytes] = []
        if referenced_facts is not None:
            ref_set = set(referenced_facts)
            raw_facts = self._store.ref_engine.get_ref(self.namespace, _FACTS_REF)
            if raw_facts is not None:
                for k_bytes, _val in prolly_range_iter(self._blocks, raw_facts):
                    if k_bytes.decode("utf-8") not in ref_set:
                        dropped_facts.append(k_bytes)
        if not dry_run and (dropped_parts or dropped_facts):
            part_muts: dict[bytes, cbor.Value | ProllyMissing] = dict.fromkeys(
                dropped_parts, PROLLY_MISSING
            )
            fact_muts: dict[bytes, cbor.Value | ProllyMissing] = dict.fromkeys(
                dropped_facts, PROLLY_MISSING
            )
            self._commit(
                part_muts=part_muts or None,
                fact_muts=fact_muts or None,
            )
            _sweep_and_compact(self._store)
        return len(dropped_parts), len(dropped_facts)


__all__ = [
    "POOL_PACK_THRESHOLD",
    "POOL_SUBPATH",
    "CoverageStore",
    "ProofStore",
    "resolve_local_strongroom",
]
