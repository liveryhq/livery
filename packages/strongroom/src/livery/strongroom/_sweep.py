"""Zero-leaf-read mark-and-sweep garbage collector with writer-epoch protection."""

from __future__ import annotations

import time
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import cast

from livery.strongroom._backends._local import read_bytes_retry, unlink_atomic
from livery.strongroom._errors import FormatError, MissingObject
from livery.strongroom._formats._annotation import Annotation
from livery.strongroom._formats._midx import LOOSE_PACK_ID, MultiPackIndex
from livery.strongroom._formats._prolly import (
    SCHEMA_BLOB_MAP,
    SCHEMA_DIRECTORY,
    SCHEMA_GENERIC,
    SCHEMA_REFS,
    ProllyInternal,
    ProllyLeaf,
    decode_prolly_node,
)
from livery.strongroom._formats._recipe import (
    ChunkSeg,
    Recipe,
    SliceSeg,
    SpanSeg,
)
from livery.strongroom._formats._records import (
    PrunedCut,
    ViewMarker,
    ViewRecord,
    WriterLease,
)
from livery.strongroom._formats._tree import (
    KIND_BLOB,
    KIND_CONFLICT,
    KIND_EXECUTABLE,
    KIND_LARGE_DIR,
    KIND_TREE,
    KIND_VERSION,
    SIZED_KINDS,
    Tree,
    TreeEntry,
)
from livery.strongroom._formats._version import Version
from livery.strongroom._objects import KIND_HINT_STRUCTURED, ObjectEngine
from livery.strongroom._refs import RefEngine
from livery.strongroom._store import _PID_ALIVE


@dataclass(frozen=True)
class SweepResult:
    """Summary counters returned by `sweep`."""

    reachable_objects: int
    deleted_loose: int
    deleted_packs: int
    bytes_reclaimed: int
    live_digests: frozenset[bytes] = frozenset()
    kept_digests: frozenset[bytes] = frozenset()
    reclaimed_digests: frozenset[bytes] = frozenset()


DEFAULT_GRACE_NS = 0
LEASE_CLOCK_SKEW_NS = 2_000_000_000


def _active_epoch_cutoff(
    engine: ObjectEngine,
    *,
    grace_ns: int,
    dry_run: bool = False,
    proc_start_probe: Callable[[int], int | None] | None = None,
) -> int:
    writers_dir = engine.root / "index" / "writers"
    now_ns = time.time_ns()
    oldest = now_ns + 1_000_000
    if writers_dir.exists():
        for path in sorted(writers_dir.glob("*.cbor")):
            try:
                lease = WriterLease.decode(read_bytes_retry(path))
            except Exception:
                continue
            dead = not _PID_ALIVE(lease.pid)
            if (
                not dead
                and proc_start_probe is not None
                and lease.proc_start is not None
            ):
                actual = proc_start_probe(lease.pid)
                if actual is not None and actual != lease.proc_start:
                    dead = True
            if dead:
                if not dry_run:
                    unlink_atomic(path, missing_ok=True)
                continue
            oldest = min(oldest, lease.epoch_ns - LEASE_CLOCK_SKEW_NS)
    return oldest - grace_ns


def _scan_refs_and_views(
    engine: ObjectEngine,
    refs: RefEngine,
    seen_heads: set[bytes],
    seen_views: set[tuple[str, bytes, bytes]],
) -> tuple[list[tuple[bytes, str]], list[Path]]:
    roots: list[tuple[bytes, str]] = []
    stale_view_paths: list[Path] = []
    for ns in sorted(refs.namespaces):
        head = refs.head_version_digest(ns)
        if head is not None and head not in seen_heads:
            seen_heads.add(head)
            roots.append((head, "version"))
    refs_dir = engine.root / "refs"
    if refs_dir.is_dir():
        for head_file in sorted(refs_dir.iterdir(), key=lambda p: p.name):
            if (
                not head_file.is_file()
                or head_file.name.startswith(".")
                or head_file.name.endswith(".lock")
            ):
                continue
            try:
                head = read_bytes_retry(head_file)
            except OSError:
                continue
            if len(head) == 32 and head not in seen_heads:
                seen_heads.add(head)
                roots.append((head, "version"))

    # Retain roots of live materialised views whose marker matches index/views/.
    views_dir = engine.root / "index" / "views"
    if views_dir.is_dir():
        for record_path in sorted(views_dir.glob("*.cbor")):
            try:
                view_rec = ViewRecord.decode(
                    read_bytes_retry(record_path), algorithm=engine.manifest.algorithm
                )
            except (OSError, FormatError):
                continue
            at_path = Path(view_rec.at)
            marker_path = at_path / ".strongroom-view"
            if not at_path.exists() and not at_path.is_symlink():
                stale_view_paths.append(record_path)
                continue
            try:
                marker = ViewMarker.decode(read_bytes_retry(marker_path))
            except (OSError, FormatError):
                continue
            if (
                marker.view_id == view_rec.id
                and marker.store_id == engine.manifest.store_id
            ):
                rec_tree_raw = bytes.fromhex(view_rec.tree.encoded)
                view_key = (view_rec.id, marker.root, rec_tree_raw)
                if view_key not in seen_views:
                    seen_views.add(view_key)
                    roots.append((marker.root, "any_node"))
                    if rec_tree_raw != marker.root:
                        roots.append((rec_tree_raw, "any_node"))
            else:
                stale_view_paths.append(record_path)
    return (roots, stale_view_paths)


def _collect_roots(
    engine: ObjectEngine,
    refs: RefEngine,
    extra_root_list: Sequence[bytes],
    midx: MultiPackIndex,
) -> tuple[
    list[tuple[bytes, str]],
    set[bytes],
    set[tuple[str, bytes, bytes]],
    list[Path],
]:
    seen_heads: set[bytes] = set()
    seen_views: set[tuple[str, bytes, bytes]] = set()
    roots, stale_view_paths = _scan_refs_and_views(engine, refs, seen_heads, seen_views)
    seen_extra: set[bytes] = set()
    for root_d in extra_root_list:
        if root_d in seen_extra or root_d in seen_heads:
            continue
        seen_extra.add(root_d)
        if midx.lookup(root_d) is not None:
            roots.append((root_d, "blob_maybe_structured"))
    return (roots, seen_heads, seen_views, stale_view_paths)


def _load_pruned_cuts(engine: ObjectEngine) -> set[bytes]:
    pruned_dir = engine.root / "index" / "pruned"
    cuts: set[bytes] = set()
    if pruned_dir.exists():
        for path in sorted(pruned_dir.glob("*.cbor")):
            cut = PrunedCut.decode(read_bytes_retry(path))
            cuts.add(cut.version_digest)
    return cuts


def walk_reachable(
    engine: ObjectEngine,
    roots: Sequence[tuple[bytes, str]],
    *,
    pruned: set[bytes] | None = None,
    midx: MultiPackIndex | None = None,
    allow_missing: bool = False,
) -> tuple[frozenset[bytes], bytearray | None]:
    """Traverse structured nodes from *roots*, returning `(live_digests, bitset)`."""
    pruned_set = pruned if pruned is not None else set()
    bitset = bytearray((len(midx.digests) + 7) // 8) if midx is not None else None
    marked_extra: set[bytes] = set()
    seen_structured: set[bytes] = set()

    def _mark(digest: bytes) -> bool:
        if midx is not None and bitset is not None:
            ordinal = midx.ordinal(digest)
            if ordinal is not None:
                byte_i = ordinal >> 3
                bit = 1 << (ordinal & 7)
                if bitset[byte_i] & bit:
                    return False
                bitset[byte_i] |= bit
                return True
        if digest in marked_extra:
            return False
        marked_extra.add(digest)
        return True

    def _is_structured_hint(digest: bytes) -> bool:
        if midx is None:
            return True
        rec = midx.lookup(digest)
        if rec is None:
            return False
        return rec.kind_hint == KIND_HINT_STRUCTURED

    work = list(roots)
    while work:
        digest, kind = work.pop()
        if kind == "version" and digest in pruned_set:
            continue
        _mark(digest)
        if digest in seen_structured:
            continue
        if (
            not allow_missing
            and kind == "blob_maybe_structured"
            and not _is_structured_hint(digest)
        ):
            continue
        seen_structured.add(digest)
        try:
            data = engine.get(digest)
        except MissingObject:
            if allow_missing:
                continue
            raise
        if kind == "version":
            ver = Version.decode(data)
            work.append((ver.tree, "any_node"))
            for parent in ver.parents:
                if parent not in pruned_set:
                    work.append((parent, "version"))
            for att_d in ver.attachments.values():
                work.append((att_d, "blob_maybe_structured"))
            if ver.receipt is not None:
                work.append((ver.receipt, "blob_maybe_structured"))
        elif kind == "any_node":
            if data.startswith(b"\x84\x44SRT1"):
                tree = Tree.decode(data)
                for entry in tree.entries:
                    _enqueue_entry(entry, work)
            elif data.startswith(b"\x84\x44SRP1"):
                node = decode_prolly_node(data)
                if isinstance(node, ProllyInternal):
                    for child in node.children:
                        work.append((child.child, "any_node"))
                else:
                    assert isinstance(node, ProllyLeaf)
                    if node.schema_id == SCHEMA_DIRECTORY:
                        for k_bytes, v_raw in node.entries:
                            entry = TreeEntry.from_prolly_entry(k_bytes, v_raw)
                            _enqueue_entry(entry, work)
                    elif node.schema_id == SCHEMA_REFS:
                        for _k, v_raw in node.entries:
                            if type(v_raw) is bytes:
                                work.append((v_raw, "any_node"))
                            elif type(v_raw) is list:
                                for item in v_raw:
                                    if type(item) is bytes:
                                        work.append((item, "any_node"))
                    elif node.schema_id == SCHEMA_BLOB_MAP:
                        for _k, v_raw in node.entries:
                            work.append((cast(bytes, v_raw), "blob_maybe_structured"))
                    elif allow_missing and node.schema_id == SCHEMA_GENERIC:
                        for _k, v_raw in node.entries:
                            if type(v_raw) is bytes and len(v_raw) == 32:
                                work.append((v_raw, "blob_maybe_structured"))
            elif data.startswith(b"\x86\x44SRV1"):
                ver = Version.decode(data)
                work.append((ver.tree, "any_node"))
                for parent in ver.parents:
                    if parent not in pruned_set:
                        work.append((parent, "version"))
                for att_d in ver.attachments.values():
                    work.append((att_d, "blob_maybe_structured"))
                if ver.receipt is not None:
                    work.append((ver.receipt, "blob_maybe_structured"))
            elif data.startswith(b"\x84\x44SRR1"):
                recipe = Recipe.decode(data)
                for seg in recipe.segments:
                    if isinstance(seg, (ChunkSeg, SliceSeg)):
                        _mark(seg.digest)
                    elif isinstance(seg, SpanSeg):
                        work.append((seg.digest, "any_node"))
            elif data.startswith(b"\x83\x44SRA1"):
                ann = Annotation.decode(data)
                work.append((ann.target, "any_node"))
        else:
            # kind == "blob_maybe_structured" with kind_hint == KIND_HINT_STRUCTURED
            work.append((digest, "any_node"))
            seen_structured.discard(digest)

    if midx is not None and bitset is not None:
        live_set = frozenset(
            d for i, d in enumerate(midx.digests) if bitset[i >> 3] & (1 << (i & 7))
        ) | frozenset(marked_extra)
    else:
        live_set = frozenset(marked_extra)
    return (live_set, bitset)


def sweep(
    engine: ObjectEngine,
    refs: RefEngine,
    *,
    grace_ns: int = DEFAULT_GRACE_NS,
    extra_roots: Iterable[bytes] = (),
    dry_run: bool = False,
    proc_start_probe: Callable[[int], int | None] | None = None,
) -> SweepResult:
    """Mark live objects from namespace heads, extra roots, and live views.

    Structured nodes (`SRV1`, `SRT1`, `SRP1`, `SRR1`, `SRA1`) are traversed;
    leaf blobs (`kind_hint == 0`) are marked directly in a dense `midx`-ordinal
    bitset without ever reading their bytes. Missing reachable structured nodes
    fail closed before any deletion occurs. When `dry_run=True`, counters and
    digest sets are computed without unlinking files, removing stale writer
    leases, or rebuilding `index/midx`.
    """
    engine.seal()
    engine._load_midx_if_present()
    midx = engine._midx
    if midx is None:
        midx = engine.rebuild_index()
    all_before = frozenset(midx.digests)
    extra_root_list: list[bytes] = []
    for root_d in extra_roots:
        if type(root_d) is not bytes or len(root_d) != 32:
            raise FormatError(
                f"extra_roots entry {root_d!r} must be a 32-byte raw digest",
                code="invalid_digest",
            )
        extra_root_list.append(root_d)
    cutoff_ns = _active_epoch_cutoff(
        engine,
        grace_ns=grace_ns,
        dry_run=dry_run,
        proc_start_probe=proc_start_probe,
    )
    pruned = _load_pruned_cuts(engine)

    roots, seen_heads, seen_views, stale_view_paths = _collect_roots(
        engine, refs, extra_root_list, midx
    )

    live_set, bitset = walk_reachable(engine, roots, pruned=pruned, midx=midx)
    assert bitset is not None

    # Re-scan refs, views, and active writer leases once after the initial walk
    # so concurrently advanced heads, new views, or late writers are protected.
    cutoff_ns = min(
        cutoff_ns,
        _active_epoch_cutoff(
            engine,
            grace_ns=grace_ns,
            dry_run=True,
            proc_start_probe=proc_start_probe,
        ),
    )
    new_roots, stale_after = _scan_refs_and_views(engine, refs, seen_heads, seen_views)
    stale_view_paths.extend(stale_after)
    if new_roots:
        if any(midx.lookup(d) is None for d, _kind in new_roots):
            engine._load_midx_if_present()
            assert engine._midx is not None
            midx = engine._midx
            all_before = all_before | frozenset(midx.digests)
            bitset = bytearray((len(midx.digests) + 7) // 8)
            for d in live_set:
                ordinal = midx.ordinal(d)
                if ordinal is not None:
                    bitset[ordinal >> 3] |= 1 << (ordinal & 7)
        new_live, new_bitset = walk_reachable(
            engine, new_roots, pruned=pruned, midx=midx
        )
        assert new_bitset is not None
        live_set = live_set | new_live
        for idx in range(len(bitset)):
            bitset[idx] |= new_bitset[idx]

    if not dry_run and stale_view_paths:
        for stale_path in dict.fromkeys(stale_view_paths):
            unlink_atomic(stale_path, missing_ok=True)

    def _is_marked(digest: bytes) -> bool:
        ordinal = midx.ordinal(digest)
        assert ordinal is not None
        return bool(bitset[ordinal >> 3] & (1 << (ordinal & 7)))

    # Reclaim unmarked loose files older than active writer epoch cutoff.
    deleted_loose = 0
    deleted_packs = 0
    bytes_reclaimed = 0
    reclaimed_loose: set[bytes] = set()
    reclaimed_pack_ids: set[int] = set()
    for rec in list(midx.iter_entries()):
        if rec.pack_id == LOOSE_PACK_ID and not _is_marked(rec.digest):
            path = engine._loose_path(rec.digest)
            try:
                info = path.stat()
            except FileNotFoundError:
                continue
            if info.st_mtime_ns < cutoff_ns:
                reclaimed_loose.add(rec.digest)
                if not dry_run:
                    unlink_atomic(path, missing_ok=True)
                    unlink_atomic(
                        engine._outboards_dir / f"{rec.digest.hex()}.bao",
                        missing_ok=True,
                    )
                deleted_loose += 1
                bytes_reclaimed += info.st_size

    # Reclaim whole packs where zero entries are marked and older than cutoff.
    pack_live: dict[int, bool] = dict.fromkeys(
        range(1, len(midx.pack_names) + 1), False
    )
    for rec in midx.iter_entries():
        if rec.pack_id != LOOSE_PACK_ID and _is_marked(rec.digest):
            pack_live[rec.pack_id] = True
    for pack_id, pack_name in enumerate(midx.pack_names, start=1):
        if pack_live[pack_id]:
            continue
        pack_path = engine._pack_dir / pack_name
        try:
            info = pack_path.stat()
        except FileNotFoundError:
            continue
        if info.st_mtime_ns < cutoff_ns:
            idx_path = pack_path.with_suffix(".idx")
            idx_size = idx_path.stat().st_size if idx_path.is_file() else 0
            reclaimed_pack_ids.add(pack_id)
            if not dry_run:
                engine._close_pack_cache(pack_name)
                unlink_atomic(pack_path, missing_ok=True)
                unlink_atomic(idx_path, missing_ok=True)
            deleted_packs += 1
            bytes_reclaimed += info.st_size + idx_size

    if not dry_run and (deleted_loose or deleted_packs):
        with engine._seal_lock:
            engine._rebuild_midx_locked()
        assert engine._midx is not None
        kept_set = frozenset(engine._midx.digests)
        reclaimed_set = all_before - kept_set
    elif deleted_loose or deleted_packs:
        reclaimed_set = frozenset(
            rec.digest
            for rec in midx.iter_entries()
            if (rec.pack_id == LOOSE_PACK_ID and rec.digest in reclaimed_loose)
            or (rec.pack_id in reclaimed_pack_ids)
        )
        kept_set = all_before - reclaimed_set
    else:
        kept_set = all_before
        reclaimed_set = frozenset()

    return SweepResult(
        reachable_objects=len(live_set),
        deleted_loose=deleted_loose,
        deleted_packs=deleted_packs,
        bytes_reclaimed=bytes_reclaimed,
        live_digests=live_set,
        kept_digests=kept_set,
        reclaimed_digests=reclaimed_set,
    )


def _enqueue_entry(entry: TreeEntry, work: list[tuple[bytes, str]]) -> None:
    if entry.kind in (KIND_BLOB, KIND_EXECUTABLE):
        assert entry.digest is not None
        work.append((entry.digest, "blob_maybe_structured"))
    elif entry.kind in (KIND_TREE, KIND_LARGE_DIR):
        assert entry.digest is not None
        work.append((entry.digest, "any_node"))
    elif entry.kind == KIND_VERSION:
        assert entry.digest is not None
        work.append((entry.digest, "version"))
    elif entry.kind == KIND_CONFLICT:
        for term in (*entry.removes, *entry.adds):
            if term.kind in SIZED_KINDS and term.digest is not None:
                tag = (
                    "blob_maybe_structured"
                    if term.kind in (KIND_BLOB, KIND_EXECUTABLE)
                    else "any_node"
                )
                work.append((term.digest, tag))
    elif entry.kind in SIZED_KINDS and entry.digest is not None:  # pragma: no cover
        work.append((entry.digest, "any_node"))


__all__ = ["MissingObject", "SweepResult", "sweep", "walk_reachable"]
