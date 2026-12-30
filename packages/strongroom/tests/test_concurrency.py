"""Concurrency, zero-leaf-read sweep, epoch protection, and compaction tests."""

from __future__ import annotations

import concurrent.futures
import hashlib
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from livery.strongroom import cbor
from livery.strongroom._compact import compact
from livery.strongroom._errors import (
    LockTimeout,
    MissingObject,
    RefConflict,
    UnknownNamespace,
)
from livery.strongroom._formats._policy import NamespaceConfig, StoragePolicy
from livery.strongroom._formats._recipe import ChunkSeg, Recipe
from livery.strongroom._formats._tree import KIND_BLOB, KIND_TREE, Tree, TreeEntry
from livery.strongroom._objects import ObjectEngine
from livery.strongroom._refs import RefEngine
from livery.strongroom._sweep import sweep

_MP_SCRIPT = (
    "import sys\n"
    "from pathlib import Path\n"
    "from livery.strongroom._formats._policy import NamespaceConfig\n"
    "from livery.strongroom._objects import ObjectEngine\n"
    "from livery.strongroom._refs import RefEngine\n"
    "root = Path(sys.argv[1])\n"
    "wid = int(sys.argv[2])\n"
    "cfg = NamespaceConfig(\n"
    "    mutation='volatile', merge='lww', history='full', durability='os'\n"
    ")\n"
    "eng = ObjectEngine.open(root)\n"
    "refs = RefEngine(eng, {'shared': cfg}, lock_timeout=10.0)\n"
    "for i in range(10):\n"
    "    base = refs.head_version_digest('shared')\n"
    "    d = eng.put(f'proc-{wid}-{i}'.encode())\n"
    "    refs.set_ref('shared', f'p{wid}/k{i}', d, base_version=base)\n"
    "eng.close()\n"
)


# 1. Refusals first.


def test_ref_and_sweep_refusals(tmp_path: Path) -> None:
    cfg = NamespaceConfig(
        mutation="volatile", merge="conflict", history="full", durability="os"
    )
    eng = ObjectEngine.create(tmp_path / "store")
    refs = RefEngine(eng, {"ns": cfg}, lock_timeout=0.05)
    with pytest.raises(UnknownNamespace):
        refs.get_ref("nope", "a")
    assert refs.head_version("ns") is None
    assert refs.get_ref("ns", "a") is None
    assert refs.list_refs("ns") == {}

    d1 = eng.put(b"one")
    d2 = eng.put(b"two")
    refs.set_ref("ns", "a", d1)
    with pytest.raises(RefConflict):
        refs.set_ref("ns", "a", d2, expected=bytes(32))
    with pytest.raises(RefConflict):
        refs.resolve_ref("ns", "a", d2)

    # Lock timeout on live holder PID.
    lock_path = tmp_path / "store" / "refs" / "ns.lock"
    lock_path.write_bytes(
        cbor.encode({"pid": os.getpid(), "token": "other", "at_ns": time.time_ns()})
    )
    with pytest.raises(LockTimeout):
        refs.set_ref("ns", "b", d2)
    lock_path.unlink()

    # Dead PID lock is broken automatically.
    lock_path.write_bytes(
        cbor.encode({"pid": 999_999, "token": "dead", "at_ns": time.time_ns()})
    )
    refs.set_ref("ns", "b", d2)
    assert refs.get_ref("ns", "b") == d2

    # Fail-closed sweep when a reachable structured SRR1/SRT1 node is missing.
    missing_tree_d = hashlib.sha256(b"evicted-tree").digest()
    refs.set_ref("ns", "broken", missing_tree_d)
    with pytest.raises(MissingObject):
        sweep(eng, refs)
    eng.close()


# 2. 16 concurrent threads + wait-free readers (GroupCommit coalescing).


def test_16_threads_group_commit_and_wait_free_readers(tmp_path: Path) -> None:
    cfg = NamespaceConfig(
        mutation="volatile", merge="lww", history="full", durability="os"
    )
    eng = ObjectEngine.create(tmp_path / "mt")
    refs = RefEngine(eng, {"ns": cfg}, lock_timeout=15.0)
    stop = threading.Event()
    read_errors: list[BaseException] = []

    def reader() -> None:
        while not stop.is_set():
            try:
                _ = refs.list_refs("ns")
            except BaseException as err:
                read_errors.append(err)

    def writer(tid: int) -> None:
        for i in range(15):
            d = eng.put(f"t{tid}-{i}".encode())
            refs.set_ref("ns", f"t{tid}/k{i}", d)

    r_threads = [threading.Thread(target=reader, daemon=True) for _ in range(4)]
    for t in r_threads:
        t.start()
    try:
        with concurrent.futures.ThreadPoolExecutor(max_workers=16) as pool:
            futs = [pool.submit(writer, tid) for tid in range(16)]
            for fut in futs:
                fut.result()
    finally:
        stop.set()
        for t in r_threads:
            t.join()

    assert read_errors == []
    all_refs = refs.list_refs("ns")
    assert len(all_refs) == 16 * 15
    assert len(refs.list_refs("ns", prefix="t0/")) == 15
    eng.close()


# 3. 2 concurrent OS processes racing refs/<ns>.lock + 3-way merge.


def test_two_processes_concurrent_ref_updates(tmp_path: Path) -> None:
    root = tmp_path / "mp"
    cfg = NamespaceConfig(
        mutation="volatile", merge="lww", history="full", durability="os"
    )
    eng = ObjectEngine.create(root)
    refs = RefEngine(eng, {"shared": cfg})
    init_d = eng.put(b"init")
    refs.set_ref("shared", "seed", init_d)
    eng.close()

    p1 = subprocess.Popen([sys.executable, "-c", _MP_SCRIPT, str(root), "1"])
    p2 = subprocess.Popen([sys.executable, "-c", _MP_SCRIPT, str(root), "2"])
    assert p1.wait(timeout=30) == 0
    assert p2.wait(timeout=30) == 0

    eng2 = ObjectEngine.open(root)
    refs2 = RefEngine(eng2, {"shared": cfg})
    assert len(refs2.list_refs("shared")) == 1 + 20
    eng2.close()


# 4. Zero-leaf-read sweep, active writer epoch protection, and history="none".


def test_sweep_reads_zero_leaf_blobs_and_protects_active_writers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "sweep"
    policy = StoragePolicy(pack_threshold=16)
    cfg = NamespaceConfig(
        mutation="volatile", merge="lww", history="none", durability="os"
    )
    eng = ObjectEngine.create(root, policy=policy)
    refs = RefEngine(eng, {"ns": cfg})

    leaf_data = b"LARGE-LEAF-BLOB-NEVER-READ-DURING-SWEEP"
    leaf_d = eng.put(leaf_data)
    chunk_d = eng.put(b"chunk-data-inside-recipe!")
    recipe_d = eng.put(
        Recipe(total_size=25, segments=(ChunkSeg(chunk_d, 25),)).encode()
    )
    tree_d = eng.put(
        Tree.of(
            [
                TreeEntry(KIND_BLOB, "big.bin", len(leaf_data), leaf_d),
                TreeEntry(KIND_TREE, "rec", 25, recipe_d),
            ]
        ).encode()
    )
    refs.set_ref("ns", "head", tree_d)

    # Dead loose blob (old mtime).
    dead_d = eng.put(b"DEAD-UNROOTED-LOOSE-OBJECT")
    dead_path = eng._loose_path(dead_d)
    old_ns = time.time_ns() - 60_000_000_000
    os.utime(dead_path, ns=(old_ns, old_ns))

    # Active writer epoch protects freshly created unrooted object.
    with eng.writer_lease():
        fresh_d = eng.put(b"FRESH-UNROOTED-UNDER-LEASE")
        res_protected = sweep(eng, refs, grace_ns=0)
        assert eng.stat(fresh_d).location == "loose"
        assert res_protected.deleted_loose == 1  # dead_d removed, fresh_d kept!

    # Track engine.get calls during sweep: leaf_d must NEVER be read!
    reads: list[bytes] = []
    real_get = eng.get

    def tracking_get(digest: bytes) -> bytes:
        reads.append(digest)
        return real_get(digest)

    monkeypatch.setattr(eng, "get", tracking_get)
    res = sweep(eng, refs, grace_ns=-(10**12))
    assert leaf_d not in reads
    assert chunk_d not in reads
    assert res.deleted_loose >= 1
    assert eng.stat(leaf_d).location == "loose"
    assert eng.stat(chunk_d).location == "loose"
    eng.close()


# 5. Compaction: dead-space reclamation, zstd dictionary, and raw-prefix deltas.


def test_compact_reclaims_space_with_deltas_and_dict(tmp_path: Path) -> None:
    root = tmp_path / "compact"
    eng = ObjectEngine.create(root)
    base_txt = b"header line one\nshared body text for delta\n" * 40
    next_txt = base_txt + b"small appended version two delta line!\n"
    base_d = eng.put(base_txt)
    next_d = eng.put(next_txt)
    dead_d = eng.put(b"DEAD-GARBAGE-" * 100)
    eng.seal()

    # Add 12 similar small records for zstd dictionary training.
    dict_digests = [
        eng.put(f"rec-{i:02d}:".encode() + b"common-dictionary-pattern-" * 12)
        for i in range(12)
    ]
    eng.seal()

    live = {base_d, next_d, *dict_digests}
    result = compact(
        eng,
        live_digests=live,
        train_dict=True,
        delta_pairs={next_d: base_d},
        dict_size=2048,
        grace_ns=-(10**12),
    )
    assert result.packs_before == 2
    assert result.packs_after == 1
    assert result.bytes_after < result.bytes_before
    assert eng.get(base_d) == base_txt
    assert eng.get(next_d) == next_txt
    assert eng.stat(dead_d).location == "absent"
    for idx, d in enumerate(dict_digests):
        assert (
            eng.get(d)
            == f"rec-{idx:02d}:".encode() + b"common-dictionary-pattern-" * 12
        )
    eng.close()
