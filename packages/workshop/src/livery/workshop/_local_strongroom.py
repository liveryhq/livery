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
from livery.workshop._proved import (
    FAMILY,
    KEEP_READ_SETS,
    MAIN,
    PROVED_PARTS,
    Observation,
    UnitRow,
    _rows_from_observations,
    merge_unit_files,
    read_set_blob_name,
)

POOL_SUBPATH = Path(".workshop") / "strongroom"
POOL_PACK_THRESHOLD = 4 * 1024 * 1024
_POOL_POLICY = StoragePolicy(pack_threshold=POOL_PACK_THRESHOLD)
_SEEDED_REF = "seeded"
_UNITS_REF = "units"
_READS_REF = "reads"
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


def _load_blob_value(engine: ObjectEngine, raw_val: cbor.Value) -> cbor.Value:
    if type(raw_val) is bytes and len(raw_val) == 32:
        return cbor.decode(engine.get(raw_val))
    return raw_val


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

    def warm_seed_from_git(self, git_store: git.StateStore | None = None) -> int:
        """Seed missing unit rows from fetched `proved/main/*` refs read-only."""
        if self._store.ref_engine.get_ref(self.namespace, _SEEDED_REF) is not None:
            return 0
        from livery.workshop._ci_context import state_store

        seeded_units: dict[str, cbor.Value | ProllyMissing] = {}
        try:
            target = state_store(self.root) if git_store is None else git_store
            existing_root = self._map_root(_UNITS_REF)

            def _seed_from_active_snapshot() -> list[tuple[str, ...]] | None:
                main_keys = FAMILY.listed(target, MAIN)
                if main_keys:
                    for key in main_keys:
                        found = FAMILY.at(*key).rows(
                            target, only=lambda name: not name.startswith("reads/")
                        )
                        if found.failed:
                            continue
                        for raw in found.rows:
                            row = UnitRow.from_dict(raw.data)
                            if not row.unit:
                                continue
                            already, _val = prolly_get(
                                self._blocks, existing_root, row.unit.encode("utf-8")
                            )
                            if not already:
                                seeded_units[row.unit] = _to_cbor_value(dict(raw.data))
                return main_keys

            with git.fetched_snapshot(target):
                main_keys = _seed_from_active_snapshot()
            if main_keys is None:
                with git.remote_snapshot(target, quarantine=True):
                    _seed_from_active_snapshot()
        except (OSError, git.GitError, ValueError):
            pass
        if seeded_units:
            self._update_maps(unit_updates=seeded_units, mark_seeded=True)
        else:
            self._update_maps(mark_seeded=True)
        return len(seeded_units)

    def write_observations(
        self,
        observations: Sequence[Observation],
        *,
        keep: int = KEEP_READ_SETS,
    ) -> str:
        """Merge *observations* and their read-sets into this worktree's maps."""
        if not observations:
            return ""
        incoming_rows = _rows_from_observations(observations, keep=keep)
        read_updates: dict[bytes, cbor.Value] = {}
        for obs in observations:
            if obs.read_set is not None:
                fp = obs.read_set.fingerprint()
                read_updates[fp.encode("utf-8")] = _to_cbor_value(
                    obs.read_set.to_dict()
                )
        with self._store.writer_lease():
            read_digests: dict[bytes, cbor.Value | ProllyMissing] = (
                dict(_put_blobs(self._store.engine, read_updates))
                if read_updates
                else {}
            )

            with self._lock:
                for attempt in range(_MAX_CAS_RETRIES):
                    base_ver = self._store.ref_engine.head_version_digest(
                        self.namespace
                    )
                    units_root = self._map_root(_UNITS_REF)
                    merged_values: dict[bytes, cbor.Value] = {}
                    for _slug_name, row_dict in incoming_rows.items():
                        unit_key = str(row_dict.get("unit", ""))
                        if not unit_key:
                            continue
                        key_bytes = unit_key.encode("utf-8")
                        found, existing_raw = prolly_get(
                            self._blocks, units_root, key_bytes
                        )
                        existing_val = (
                            _load_blob_value(self._store.engine, existing_raw)
                            if found
                            else None
                        )
                        if found and isinstance(existing_val, Mapping):
                            merged_json = merge_unit_files(
                                {unit_key: json.dumps(existing_val, sort_keys=True)},
                                {unit_key: json.dumps(row_dict, sort_keys=True)},
                                keep=keep,
                            )
                            merged_dict = json.loads(merged_json[unit_key])
                            merged_values[key_bytes] = _to_cbor_value(merged_dict)
                        else:
                            merged_values[key_bytes] = _to_cbor_value(row_dict)
                    updates: dict[str, bytes | None] = {}
                    if merged_values:
                        unit_digests: dict[bytes, cbor.Value | ProllyMissing] = dict(
                            _put_blobs(self._store.engine, merged_values)
                        )
                        updates[_UNITS_REF] = prolly_apply_mutations(
                            self._blocks, units_root, unit_digests
                        )
                    if read_digests:
                        reads_root = self._map_root(_READS_REF)
                        updates[_READS_REF] = prolly_apply_mutations(
                            self._blocks, reads_root, read_digests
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

    def read_unit_rows(self, *, warm_seed: bool = True) -> tuple[UnitRow, ...]:
        """Return all `UnitRow`s recorded in this worktree's `ProllyMap`."""
        if warm_seed:
            self.warm_seed_from_git()
        raw_root = self._store.ref_engine.get_ref(self.namespace, _UNITS_REF)
        if raw_root is None:
            return ()
        rows: list[UnitRow] = []
        for _k, raw_val in prolly_range_iter(self._blocks, raw_root):
            val = _load_blob_value(self._store.engine, raw_val)
            if isinstance(val, Mapping):
                rows.append(UnitRow.from_dict(cast(Mapping[str, Any], val)))
        return tuple(rows)

    def get_read_set(self, fingerprint: str) -> dict[str, Any] | None:
        """Look up a decoded read-set dictionary for *fingerprint* in `O(log N)`."""
        raw_root = self._store.ref_engine.get_ref(self.namespace, _READS_REF)
        if raw_root is None:
            return None
        found, raw_val = prolly_get(self._blocks, raw_root, fingerprint.encode("utf-8"))
        if not found:
            return None
        val = _load_blob_value(self._store.engine, raw_val)
        if not isinstance(val, Mapping):
            return None
        return dict(cast(Mapping[str, Any], val))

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
                val = _load_blob_value(self._store.engine, raw_val)
                if isinstance(val, Mapping):
                    blobs[read_set_blob_name(fp)] = json.dumps(val, sort_keys=True)
        return rows, blobs

    def prune(
        self,
        *,
        drop_units: Collection[str] = (),
        dry_run: bool = False,
    ) -> tuple[int, int]:
        """Drop *drop_units* and unreferenced read-sets, then sweep the pool."""
        drop_set = set(drop_units)
        rows = self.read_unit_rows(warm_seed=False)
        dropped_unit_keys: list[str] = []
        referenced_fps: set[str] = set()
        for row in rows:
            if row.unit in drop_set or git.slug(row.unit) in drop_set:
                dropped_unit_keys.append(row.unit)
                continue
            for entry in row.entries:
                if entry.read_set:
                    referenced_fps.add(entry.read_set)

        dropped_read_keys: list[str] = []
        raw_reads = self._store.ref_engine.get_ref(self.namespace, _READS_REF)
        if raw_reads is not None:
            for k_bytes, _val in prolly_range_iter(self._blocks, raw_reads):
                fp = k_bytes.decode("utf-8")
                if fp not in referenced_fps:
                    dropped_read_keys.append(fp)

        if not dry_run and (dropped_unit_keys or dropped_read_keys):
            unit_muts: dict[bytes, cbor.Value | ProllyMissing] = {
                u.encode("utf-8"): PROLLY_MISSING for u in dropped_unit_keys
            }
            read_muts: dict[bytes, cbor.Value | ProllyMissing] = {
                fp.encode("utf-8"): PROLLY_MISSING for fp in dropped_read_keys
            }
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
