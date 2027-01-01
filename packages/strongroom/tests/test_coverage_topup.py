"""Targeted coverage tests for strongroom modules and multi-namespace sweep."""

from __future__ import annotations

import ctypes
import ctypes.util
import hashlib
import http.server
import io
import os
import struct
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from livery.strongroom import (
    Digest,
    EngineBlockStore,
    ErasedObject,
    FormatError,
    IntegrityError,
    LockTimeout,
    MissingObject,
    Namespace,
    OriginHint,
    RefConflict,
    Store,
    Subject,
    _rungs,
    _views,
    cbor,
    digest_stream,
)
from livery.strongroom._backends._fake import FakeTierBackend
from livery.strongroom._backends._http import HttpTierBackend
from livery.strongroom._compact import compact
from livery.strongroom._formats._annotation import Annotation, AnnotationRule
from livery.strongroom._formats._compression import (
    ENCODING_ZSTD,
    ENCODING_ZSTD_DELTA,
    ENCODING_ZSTD_DICT,
    compress_zstd,
    compress_zstd_delta,
    compress_zstd_dict,
    train_dictionary,
)
from livery.strongroom._formats._pack import PackInputEntry, build_pack_and_idx
from livery.strongroom._formats._policy import NamespaceConfig, StoragePolicy
from livery.strongroom._formats._prolly import SCHEMA_DIRECTORY, SCHEMA_REFS
from livery.strongroom._formats._recipe import (
    ChunkSeg,
    HoleSeg,
    Recipe,
    SliceSeg,
    SpanSeg,
)
from livery.strongroom._formats._records import PrunedCut, TierListing, WriterLease
from livery.strongroom._formats._tree import (
    KIND_BLOB,
    KIND_CONFLICT,
    KIND_EXECUTABLE,
    KIND_TREE,
    KIND_VERSION,
    ConflictTerm,
    Tree,
    TreeEntry,
)
from livery.strongroom._formats._version import Version
from livery.strongroom._objects import ObjectEngine
from livery.strongroom._prolly_map import build_from_sorted
from livery.strongroom._refs import RefEngine
from livery.strongroom._sweep import sweep
from livery.strongroom._tier import TierCapabilities


def test_digest_and_subject_and_rungs_edges(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(FormatError) as exc_info:
        Digest("md5", "0" * 32)
    assert exc_info.value.code == "unknown_algorithm"
    assert str(exc_info.value)
    with pytest.raises(FormatError) as exc_info:
        Digest("sha256", "ABCD")
    assert exc_info.value.code == "invalid_digest"
    assert str(exc_info.value)
    assert digest_stream(io.BytesIO(b"hello")) == Digest(
        "sha256", hashlib.sha256(b"hello").hexdigest()
    )

    valid_hex = hashlib.sha256(b"ok").hexdigest()
    valid_d = str(Digest("sha256", valid_hex))
    assert Subject("receipt", valid_d).value == valid_d
    assert Subject("code", valid_d).value == valid_d
    with pytest.raises(FormatError):
        Subject("receipt", "not-a-digest")

    monkeypatch.setattr(_rungs, "_DARWIN_LIBC", None)
    monkeypatch.setattr(ctypes.util, "find_library", lambda _name: None)
    with pytest.raises(_rungs.RungUnavailable) as rung_exc:
        _rungs._darwin_libc()
    assert rung_exc.value.code == "rung_unavailable"
    assert str(rung_exc.value)


def test_http_backend_query_string() -> None:
    seen: list[str] = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            seen.append(self.path)
            body = b"pong"
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: Any) -> None:
            del format, args
            return

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    t = threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True)
    t.start()
    try:
        backend = HttpTierBackend(f"http://127.0.0.1:{port}")
        status, _headers, body = backend._request_once(
            "GET", f"http://127.0.0.1:{port}/a/b?token=1", {}
        )
        assert status == 200 and body == b"pong"
        assert seen == ["/a/b?token=1"]
    finally:
        server.shutdown()
        server.server_close()
        t.join(timeout=2)


def test_compact_edge_cases_and_dict_training(tmp_path: Path) -> None:
    eng = ObjectEngine.create(
        tmp_path / "empty", policy=StoragePolicy(pack_threshold=64)
    )
    assert compact(eng).packs_before == 0
    (eng._pack_dir).mkdir(parents=True, exist_ok=True)
    assert compact(eng).packs_before == 0
    eng.close()

    eng2 = ObjectEngine.create(
        tmp_path / "dict", policy=StoragePolicy(pack_threshold=512, min_savings_pct=100)
    )
    digests: list[bytes] = []
    for i in range(16):
        sample = (
            f'{{"kind":"workshop-record","index":{i:03d},'
            f'"prefix":"alpha-beta-gamma-delta-epsilon-zeta-eta-theta-{i:03d}"}}'
        ).encode()
        digests.append(eng2.put(sample))
    eng2.seal()
    res = compact(
        eng2,
        train_dict=True,
        dict_size=4096,
        delta_pairs={
            digests[0]: digests[0],  # self-delta ignored
            b"\x01" * 32: digests[0],  # missing target ignored
        },
    )
    assert res.packs_after == 1
    for i, d in enumerate(digests):
        assert f'"index":{i:03d}'.encode() in eng2.get(d)

    # Short base delta skipped.
    short_b = eng2.put(b"tiny")
    target_b = eng2.put(b"target payload bytes " * 4)
    eng2.seal()
    compact(eng2, delta_pairs={target_b: short_b})
    assert eng2.get(target_b) == b"target payload bytes " * 4

    # Live filter keeping nothing removes all packs (with immediate zero grace).
    res_empty = compact(eng2, live_digests=set(), grace_ns=-(10**12))
    assert res_empty.packs_after == 0
    eng2.close()


def test_sweep_structured_nodes_leases_cuts_and_unlisted_heads(tmp_path: Path) -> None:
    eng = ObjectEngine.create(
        tmp_path / "store", policy=StoragePolicy(pack_threshold=16)
    )
    refs = RefEngine(eng, {"ns": NamespaceConfig(mutation="volatile", history="full")})

    # Corrupt + dead-PID writer leases.
    writers_dir = eng.root / "index" / "writers"
    writers_dir.mkdir(parents=True, exist_ok=True)
    (writers_dir / "corrupt.cbor").write_bytes(b"\xff\xff")
    dead_lease = WriterLease(
        writer_id="dead-writer", pid=999999, epoch_ns=time.time_ns(), token="tok"
    )
    (writers_dir / "dead.cbor").write_bytes(dead_lease.encode())

    # Unreferenced pack (to test whole-pack reclamation).
    orphan_d = eng.put(b"orphan pack data")
    eng.seal()

    # Large loose blob (to test unmarked loose skip/reclaim and keep).
    big_live = eng.put(b"L" * 64)
    big_dead = eng.put(b"D" * 64)

    # Structured nodes reachable from namespace head.
    adapter = EngineBlockStore(eng)
    att_blob = eng.put(b"attachment")
    rec_blob = eng.put(b"receipt")
    chunk_d = eng.put(b"chunk-data-123456")
    span_target = eng.put(b"span-target-bytes")
    recipe_d = eng.put(
        Recipe(
            segments=(
                ChunkSeg(digest=chunk_d, size=len(b"chunk-data-123456")),
                SliceSeg(digest=chunk_d, offset=0, size=5),
                HoleSeg(size=4),
                SpanSeg(digest=span_target, span_size=len(b"span-target-bytes")),
            ),
            total_size=len(b"chunk-data-123456") + 5 + 4 + len(b"span-target-bytes"),
        ).encode()
    )
    ann_target = eng.put(b"annotated-target")
    ann_d = eng.put(
        Annotation(
            target=ann_target,
            rules=(AnnotationRule(prefix="", claims={"k": "v"}),),
        ).encode()
    )
    nested_ver_d = eng.put(
        Version(
            tree=eng.put(b"nested-tree"),
            attachments={"a": att_blob},
            receipt=rec_blob,
        ).encode()
    )
    dir_leaf_d = build_from_sorted(
        adapter,
        [
            (
                b"f.txt",
                TreeEntry(KIND_BLOB, "f.txt", 64, big_live).to_prolly_value(),
            ),
            (
                b"sub",
                TreeEntry(KIND_TREE, "sub", 0, recipe_d).to_prolly_value(),
            ),
        ],
        schema_id=SCHEMA_DIRECTORY,
    )
    refs_leaf_d = build_from_sorted(
        adapter,
        [(b"c", sorted([ann_d, nested_ver_d]))],
        schema_id=SCHEMA_REFS,
    )
    root_tree_d = eng.put(
        Tree(
            entries=tuple(
                sorted(
                    (
                        TreeEntry(KIND_EXECUTABLE, "exec", 64, big_live),
                        TreeEntry(KIND_TREE, "dir", 0, dir_leaf_d),
                        TreeEntry(KIND_TREE, "refs", 0, refs_leaf_d),
                        TreeEntry(KIND_VERSION, "ver", 0, nested_ver_d),
                        TreeEntry(
                            KIND_CONFLICT,
                            "conf",
                            adds=tuple(
                                sorted(
                                    (
                                        ConflictTerm(KIND_TREE, 0, recipe_d),
                                        ConflictTerm(KIND_TREE, 0, ann_d),
                                    ),
                                    key=lambda t: t.canonical_key(),
                                )
                            ),
                        ),
                    ),
                    key=lambda e: e.name.encode("utf-8"),
                )
            )
        ).encode()
    )
    old_ver_d = eng.put(Version(tree=eng.put(b"old-cut")).encode())
    pruned_dir = eng.root / "index" / "pruned"
    pruned_dir.mkdir(parents=True, exist_ok=True)
    (pruned_dir / f"{old_ver_d.hex()}.cbor").write_bytes(
        PrunedCut(
            version_digest=old_ver_d,
            namespace="ns",
            pruned_at_ns=time.time_ns(),
        ).encode()
    )
    head_ver_d = eng.put(
        Version(
            tree=root_tree_d,
            parents=(old_ver_d,),
            attachments={"att": att_blob},
            receipt=rec_blob,
        ).encode()
    )
    refs.set_ref("ns", "root", head_ver_d)

    # Another worktree's unlisted namespace head protecting its own live object.
    other_live = eng.put(b"other-worktree-live-blob")
    other_tree = eng.put(
        Tree(entries=(TreeEntry(KIND_BLOB, "o", 24, other_live),)).encode()
    )
    other_ver = eng.put(Version(tree=other_tree).encode())
    (eng.root / "refs" / "proofs-wt2").write_bytes(other_ver)
    (eng.root / "refs" / ".hidden").write_bytes(b"ignore")
    (eng.root / "refs" / "bad-ref").write_bytes(b"not-32-bytes")

    eng.seal()
    past = time.time() - 60
    os.utime(eng._loose_path(big_dead), (past, past))
    for pack_p in eng._pack_dir.glob("*.pack"):
        os.utime(pack_p, (past, past))

    res = sweep(eng, refs, grace_ns=10**9)
    assert res.deleted_loose >= 1
    assert res.deleted_packs >= 1
    assert eng.get(other_live) == b"other-worktree-live-blob"
    assert eng.get(ann_target) == b"annotated-target"
    assert eng.get(span_target) == b"span-target-bytes"
    assert not (writers_dir / "dead.cbor").exists()
    assert eng.stat(orphan_d).location == "absent"
    eng.close()


def test_remote_pack_encodings_and_listing_edges(tmp_path: Path) -> None:
    src_store = ObjectEngine.create(
        tmp_path / "src", policy=StoragePolicy(pack_threshold=16)
    )
    loose_d = src_store.put(b"Z" * 32)
    (
        src_store._loose_path(loose_d).with_name(
            src_store._loose_path(loose_d).name + ".tombstone"
        )
    ).write_bytes(b"")
    listing = src_store.build_listing()
    assert loose_d in listing.loose
    src_store.close()

    # Build a synthetic pack holding ZSTD, ZSTD_DICT, and ZSTD_DELTA entries.
    base_bytes = b"shared-prefix-content-" * 12
    target_bytes = base_bytes + b"suffix-delta-extra"
    dict_bytes = train_dictionary(
        [f'{{"rec":{i},"text":"{"abcdefghij" * 8}"}}'.encode() for i in range(16)],
        dict_size=4096,
    )
    dict_item = b'{"rec":99,"text":"' + (b"abcdefghij" * 8) + b'"}'

    base_d = hashlib.sha256(base_bytes).digest()
    target_d = hashlib.sha256(target_bytes).digest()
    dict_d = hashlib.sha256(dict_bytes).digest()
    dict_item_d = hashlib.sha256(dict_item).digest()
    zstd_bytes = b"compressible-zstd-" * 10
    zstd_d = hashlib.sha256(zstd_bytes).digest()

    entries = [
        PackInputEntry(
            base_d, compress_zstd(base_bytes), len(base_bytes), 0, ENCODING_ZSTD
        ),
        PackInputEntry(
            target_d,
            compress_zstd_delta(target_bytes, base_bytes),
            len(target_bytes),
            0,
            ENCODING_ZSTD_DELTA,
            ref_digest=base_d,
        ),
        PackInputEntry(
            dict_d, compress_zstd(dict_bytes), len(dict_bytes), 0, ENCODING_ZSTD
        ),
        PackInputEntry(
            dict_item_d,
            compress_zstd_dict(dict_item, dict_bytes),
            len(dict_item),
            0,
            ENCODING_ZSTD_DICT,
            ref_digest=dict_d,
        ),
        PackInputEntry(
            zstd_d, compress_zstd(zstd_bytes), len(zstd_bytes), 0, ENCODING_ZSTD
        ),
    ]
    pack_bytes, idx_bytes, pack_digest = build_pack_and_idx(entries)
    pack_name = f"{pack_digest.hex()}.pack"
    idx_name = f"{pack_digest.hex()}.idx"

    fake = FakeTierBackend(
        capabilities=TierCapabilities(random_read=True, list_prefix=False)
    )
    fake.put(
        "listing.cbor",
        TierListing(store_id=b"\xaa" * 16, packs=(pack_name,), loose=()).encode(),
    )
    fake.put(f"objects/pack/{pack_name}", pack_bytes)
    fake.put(f"objects/pack/{idx_name}", idx_bytes)

    dst = ObjectEngine.create(tmp_path / "dst", sources=[fake])
    assert dst.get(zstd_d) == zstd_bytes
    assert dst.get(target_d) == target_bytes
    assert dst.get(dict_item_d) == dict_item
    # Cached pack listing hit on second lookup.
    assert len(dst._source_packs(fake)) == 1

    # Corrupt payload triggers IntegrityError.
    bad_pack = bytearray(pack_bytes)
    hdr_end = 16
    bad_pack[hdr_end + 25] ^= 0xFF
    bad_fake = FakeTierBackend(
        capabilities=TierCapabilities(random_read=True, list_prefix=False)
    )
    bad_fake.put(
        "listing.cbor",
        TierListing(store_id=b"\xbb" * 16, packs=(pack_name,), loose=()).encode(),
    )
    bad_fake.put(f"objects/pack/{pack_name}", bytes(bad_pack))
    bad_fake.put(f"objects/pack/{idx_name}", idx_bytes)
    dst_bad = ObjectEngine.create(tmp_path / "dst_bad", sources=[bad_fake])
    with pytest.raises(IntegrityError):
        dst_bad.get(base_d)

    # Header mismatch (flags != 0) caught.
    bad_hdr = bytearray(pack_bytes)
    struct.pack_into(">B", bad_hdr, 16 + 2, 1)
    hdr_fake = FakeTierBackend(
        capabilities=TierCapabilities(random_read=True, list_prefix=False)
    )
    hdr_fake.put(
        "listing.cbor",
        TierListing(store_id=b"\xcc" * 16, packs=(pack_name,), loose=()).encode(),
    )
    hdr_fake.put(f"objects/pack/{pack_name}", bytes(bad_hdr))
    hdr_fake.put(f"objects/pack/{idx_name}", idx_bytes)
    dst_hdr = ObjectEngine.create(tmp_path / "dst_hdr", sources=[hdr_fake])
    with pytest.raises(FormatError):
        dst_hdr.get(base_d)

    dst.close()
    dst_bad.close()
    dst_hdr.close()


def test_refs_lock_timeout_and_resolve_refusals(tmp_path: Path) -> None:
    eng = ObjectEngine.create(tmp_path / "store")
    refs = RefEngine(
        eng,
        {"ns": NamespaceConfig(mutation="volatile", merge="conflict")},
        lock_timeout=0.05,
        stale_lock_ns=10**15,
    )
    d1 = eng.put(b"one")
    d2 = eng.put(b"two")
    # Lock held by live PID times out.
    refs._refs_dir.mkdir(parents=True, exist_ok=True)
    lock_path = refs._lock_path("ns")
    lock_path.write_bytes(
        cbor.encode({"pid": os.getpid(), "token": "held", "at_ns": time.time_ns()})
    )
    with pytest.raises(LockTimeout):
        refs.set_ref("ns", "k", d1)
    lock_path.unlink()

    # Dead PID lock is broken cleanly.
    lock_path.write_bytes(
        cbor.encode({"pid": 999999, "token": "dead", "at_ns": time.time_ns()})
    )
    refs.set_ref("ns", "k", d1)
    assert refs.get_ref("ns", "k") == d1

    with pytest.raises(RefConflict) as exc_info:
        refs.resolve_ref("ns", "k", d2)
    assert exc_info.value.code == "ref_conflict"
    assert str(exc_info.value)
    eng.close()


def test_views_copy_fallback_and_prefetch_dedup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    eng = ObjectEngine.create(tmp_path / "store")
    blob = eng.put(b"hello view")
    sub = eng.put(Tree(entries=(TreeEntry(KIND_BLOB, "a.txt", 10, blob),)).encode())
    root = eng.put(
        Tree(
            entries=(
                TreeEntry(KIND_TREE, "one", 0, sub),
                TreeEntry(KIND_TREE, "two", 0, sub),
            )
        ).encode()
    )

    def _fail_clone(_src: Path, _dst: Path) -> None:
        raise _rungs.RungUnavailable(0, "no clone")

    def _fail_hardlink(_src: Path, _dst: Path) -> None:
        raise _rungs.RungUnavailable(0, "no hardlink")

    monkeypatch.setattr(_rungs, "CLONE", _fail_clone)
    monkeypatch.setattr(_rungs, "hardlink", _fail_hardlink)
    report = _views.view(eng, root, tmp_path / "v", writable=True)
    assert (tmp_path / "v" / "one" / "a.txt").read_bytes() == b"hello view"
    assert _views.prefetch(eng, root) == 2
    _views.drop_view(tmp_path / "v", report.view_id)
    eng.close()


def test_store_facade_extra_methods(tmp_path: Path) -> None:
    ns = Namespace("docs", mutation="volatile", history="none")
    store = Store.create(tmp_path / "store", namespaces=[ns])
    d1, d2 = store.put_many([(b"alpha", None), (b"beta", None)])
    assert store.read(d1) == b"alpha"
    assert store.state(d1) == "present"
    assert store.state(Digest("sha256", "0" * 64)) == "absent"
    assert store.object_path(d1).name == d1.encoded[2:]
    with store.open_stream(d2) as stream:
        assert stream.read() == b"beta"

    p_file = tmp_path / "in.bin"
    p_file.write_bytes(b"gamma")
    landed = store.land(p_file)
    assert landed.fresh and landed.size == 5
    assert not store.land(io.BytesIO(b"gamma")).fresh
    with pytest.raises(IntegrityError):
        store.land(b"gamma", expected=d1)

    # collect with symlink, subdir, and allow_names.
    src_dir = tmp_path / "src"
    (src_dir / "sub").mkdir(parents=True)
    (src_dir / "sub" / "f.txt").write_bytes(b"hi")
    (src_dir / "skip.txt").write_bytes(b"no")
    (src_dir / "lnk").symlink_to("sub/f.txt")
    (src_dir / ".strongroom-view").write_text("marker", "utf-8")
    tree = store.collect(src_dir, names=["sub", "lnk"])
    assert store.prefetch(tree.digest()) >= 1
    assert tree.digest() in store.reachable(tree.digest())

    # OriginHint unreachable logs progress and raises MissingObject.
    logs: list[str] = []
    missing_d = Digest("sha256", hashlib.sha256(b"never").hexdigest())
    hint = OriginHint(
        missing_d, "http://127.0.0.1:1/never", connect_timeout=0.1, transfer_timeout=0.1
    )
    with pytest.raises(MissingObject):
        store.fetch(missing_d, origin=hint)
    store.progress = logs.append
    with pytest.raises(MissingObject):
        store.fetch(missing_d, origin=hint)
    assert logs

    assert store.scrub().corrupt == ()
    assert store.sweep().reachable_objects >= 0
    assert store.shed(d1).removed is False
    with pytest.raises(FormatError) as exc_info:
        store.drop_view("missing-view-id")
    assert exc_info.value.code == "view_missing"
    assert str(exc_info.value)

    store.erase(d2, by=Subject("person", "tester"), reason="cleanup")
    assert store.state(d2) == "erased"
    with pytest.raises(ErasedObject):
        store.fetch(d2)
    store.close()


def test_remote_pack_cache_avoids_thrashing_and_lazy_heads(tmp_path: Path) -> None:
    """Issue #2403: cache remote pack indices, load concurrently, and HEAD lazily."""
    from livery.strongroom import FolderSource
    from livery.strongroom._formats._compression import ENCODING_PLAIN
    from livery.strongroom._formats._pack import PackInputEntry

    def _make_pack(payloads: list[bytes]) -> tuple[list[bytes], str, str, bytes, bytes]:
        digests = [hashlib.sha256(p).digest() for p in payloads]
        entries = [
            PackInputEntry(
                digest=d,
                kind_hint=0,
                encoding=ENCODING_PLAIN,
                plain_size=len(p),
                payload=p,
            )
            for d, p in zip(digests, payloads, strict=True)
        ]
        pack_bytes, idx_bytes, pack_digest = build_pack_and_idx(entries)
        return (
            digests,
            f"{pack_digest.hex()}.pack",
            f"{pack_digest.hex()}.idx",
            pack_bytes,
            idx_bytes,
        )

    d_a, pn_a, in_a, pb_a, ib_a = _make_pack([b"pack-a-first", b"pack-a-last"])
    d_b, pn_b, in_b, pb_b, ib_b = _make_pack([b"pack-b-first", b"pack-b-last"])
    d_c, pn_c, in_c, pb_c, ib_c = _make_pack([b"pack-c-only"])

    class _CountingBackend(FakeTierBackend):
        def __init__(self) -> None:
            super().__init__(
                capabilities=TierCapabilities(random_read=True, list_prefix=False)
            )
            self.get_keys: list[str] = []
            self.head_keys: list[str] = []

        def get(self, key: str, *, grant: Any = None) -> bytes:
            self.get_keys.append(key)
            return super().get(key, grant=grant)

        def head(self, key: str, *, grant: Any = None) -> Any:
            self.head_keys.append(key)
            return super().head(key, grant=grant)

    missing_pack = f"{'f' * 64}.pack"
    remote = _CountingBackend()
    remote.put(
        "listing.cbor",
        TierListing(
            store_id=b"\x42" * 16,
            packs=tuple(sorted((pn_a, pn_b, pn_c, missing_pack))),
            loose=(),
        ).encode(),
    )
    for pn, iname, pb, ib in (
        (pn_a, in_a, pb_a, ib_a),
        (pn_b, in_b, pb_b, ib_b),
        (pn_c, in_c, pb_c, ib_c),
    ):
        remote.put(f"objects/pack/{pn}", pb)
        remote.put(f"objects/pack/{iname}", ib)

    dst = ObjectEngine.create(tmp_path / "dst_http", sources=[remote])
    # First pack A entry loads listing + 3 .idx concurrently; 0 HEADs, 0 loose GETs.
    assert dst.get(d_a[0]) == b"pack-a-first"
    assert dst.get(d_a[1]) == b"pack-a-last"
    assert dst.get(d_b[0]) == b"pack-b-first"
    assert dst.get(d_b[1]) == b"pack-b-last"
    assert dst.get(d_c[0]) == b"pack-c-only"
    # Second lookup against pack C hits cached _source_pack_sizes without another HEAD.
    assert dst._remote_pack_size(remote, f"objects/pack/{pn_c}") == len(pb_c)
    # Two missing objects hit cache with 0 listing/idx reloads and 1 loose GET each.
    missing_1 = hashlib.sha256(b"missing-1").digest()
    missing_2 = hashlib.sha256(b"missing-2").digest()
    with pytest.raises(MissingObject):
        dst.get(missing_1)
    with pytest.raises(MissingObject):
        dst.get(missing_2)
    assert remote.get_keys.count("listing.cbor") == 1
    assert remote.get_keys.count(f"objects/pack/{in_a}") == 1
    assert remote.get_keys.count(f"objects/pack/{in_b}") == 1
    assert remote.get_keys.count(f"objects/pack/{in_c}") == 1
    assert (
        remote.get_keys.count(
            f"objects/sha256/{missing_1.hex()[:2]}/{missing_1.hex()[2:]}"
        )
        == 1
    )
    assert (
        remote.get_keys.count(
            f"objects/sha256/{missing_2.hex()[:2]}/{missing_2.hex()[2:]}"
        )
        == 1
    )
    assert len([k for k in remote.get_keys if k.startswith("objects/sha256/")]) == 2
    assert len(remote.head_keys) <= 3
    assert remote.head_keys.count(f"objects/pack/{pn_c}") <= 1
    dst.close()

    # Live local FolderSource (list_prefix=True) refreshes on a new sealed pack.
    src_store = Store.create(tmp_path / "src_local")
    first_d = src_store.put(b"first-pack-object")
    src_store.seal()
    local_dst = Store.create(
        tmp_path / "dst_local", sources=[FolderSource(tmp_path / "src_local")]
    )
    assert local_dst.get(first_d) == b"first-pack-object"
    absent_d = Digest("sha256", hashlib.sha256(b"not-yet-sealed").hexdigest())
    with pytest.raises(MissingObject):
        local_dst.get(absent_d)
    second_d = src_store.put(b"second-pack-object")
    src_store.seal()
    assert local_dst.get(second_d) == b"second-pack-object"
    local_dst.close()
    src_store.close()

    # Unreachable during remote pack range read falls back to MissingObject.
    from livery.strongroom._errors import Unreachable

    class _UnreachableRangeBackend(FakeTierBackend):
        def get_range(
            self, key: str, offset: int, length: int, *, grant: Any = None
        ) -> bytes:
            del key, offset, length, grant
            raise Unreachable("range failed")

    unr_remote = _UnreachableRangeBackend(
        capabilities=TierCapabilities(random_read=True, list_prefix=False)
    )
    unr_remote.put(
        "listing.cbor",
        TierListing(store_id=b"\x43" * 16, packs=(pn_a,), loose=()).encode(),
    )
    unr_remote.put(f"objects/pack/{pn_a}", pb_a)
    unr_remote.put(f"objects/pack/{in_a}", ib_a)
    unr_dst = ObjectEngine.create(tmp_path / "dst_unr", sources=[unr_remote])
    with pytest.raises(MissingObject):
        unr_dst.get(d_a[0])
    unr_dst.close()


def test_schema_blob_map_reachable_sweep_and_auto_delta_compact(
    tmp_path: Path,
) -> None:
    """Cover SCHEMA_BLOB_MAP GC traversal, live_digests, and auto_delta compaction."""
    import random

    from livery.strongroom import (
        SCHEMA_BLOB_MAP,
        SCHEMA_GENERIC,
        EngineBlockStore,
        Namespace,
        Store,
        prolly_build_from_sorted,
        sweep,
    )
    from livery.strongroom._formats._compression import ENCODING_ZSTD_DELTA
    from livery.strongroom._formats._pack import decode_idx, rebuild_idx_from_pack

    ns = Namespace(
        "maps",
        mutation="volatile",
        merge="map-union",
        history="none",
        durability="os",
    )
    store = Store.create(
        tmp_path / "blob_map_store",
        namespaces=[ns],
        policy=StoragePolicy(pack_threshold=256 * 1024),
        auto_seal=True,
    )
    blocks = EngineBlockStore(store.engine)
    rng = random.Random(20261226)

    tiny = b"tiny"  # < 64 bytes, excluded from auto_delta candidates.
    small_base = b"S" * 80  # enters recent_bases; < min_base_len for 4 KiB targets.
    base_4k = bytes((i * 31 + 7) & 0xFF for i in range(4096))
    sim_1 = base_4k[:-32] + b"ALPHA_VARIANT_ONE_0123456789abcd"
    sim_2 = base_4k[:-32] + b"BRAVO_VARIANT_TWO_0123456789wxyz"
    rand_1 = rng.randbytes(4096)
    rand_2 = rng.randbytes(4096)
    dead_packed = b"dead-packed-payload-" * 8

    all_live = [tiny, small_base, base_4k, sim_1, sim_2, rand_1, rand_2]
    live_digests = store.engine.put_many([(b, None) for b in all_live])
    dead_d = store.engine.put(dead_packed)
    store.seal()

    # Pack a second loose dead file (> pack_threshold) to check sweep + live_digests.
    dead_loose = rng.randbytes(300 * 1024)
    dead_loose_d = store.engine.put(dead_loose)
    assert store.engine._loose_path(dead_loose_d).is_file()

    # Build a SCHEMA_BLOB_MAP root pointing to every live digest.
    pairs = sorted(
        ((f"k{i}".encode(), d) for i, d in enumerate(live_digests)),
        key=lambda item: item[0],
    )
    map_root = prolly_build_from_sorted(blocks, pairs, schema_id=SCHEMA_BLOB_MAP)
    generic_root = prolly_build_from_sorted(
        blocks, [(b"meta", 1)], schema_id=SCHEMA_GENERIC
    )
    store.ref_engine.set_refs("maps", {"entries": map_root, "generic": generic_root})
    store.seal()

    # Store.reachable() traverses SCHEMA_BLOB_MAP and includes all mapped blobs.
    reachable = store.reachable(Digest("sha256", map_root.hex()))
    for d in live_digests:
        assert Digest("sha256", d.hex()) in reachable
    assert Digest("sha256", dead_d.hex()) not in reachable

    # sweep() retains mapped blobs in res.live_digests and deletes dead loose file.
    sw = sweep(store.engine, store.ref_engine, grace_ns=-(10**12))
    for d in live_digests:
        assert d in sw.live_digests
    assert dead_d not in sw.live_digests
    assert dead_loose_d not in sw.live_digests
    assert sw.deleted_loose == 1

    # Secondary readers opened before compaction verify stale-midx reload & cache
    # eviction once the old pack is unlinked.
    reader_uncached = Store.open(store.root)
    reader_uncached.objects()
    reader_cached = Store.open(store.root)
    assert reader_cached.engine.get(live_digests[0]) == tiny

    # auto_delta with delta_window=0 is a no-op for delta pairing.
    res_no_delta = store.compact(
        live_digests=set(sw.live_digests),
        auto_delta=True,
        delta_window=0,
        grace_ns=-(10**12),
    )
    assert res_no_delta.packs_after == 1
    assert store.engine.stat(dead_d).location == "absent"
    assert reader_uncached.engine.get(live_digests[2]) == base_4k
    reader_cached.objects()
    assert reader_cached.engine._pack_data_cache == {}
    reader_uncached.close()
    reader_cached.close()

    # auto_delta with delta_window=2 pairs sim_1 and sim_2 as depth-1 deltas and
    # evicts from recent_bases once rand_1/rand_2 overflow the window.
    res_delta = store.compact(
        live_digests=set(sw.live_digests),
        train_dict=True,
        auto_delta=True,
        delta_window=2,
        grace_ns=-(10**12),
    )
    assert res_delta.packs_after == 1
    pack_path = next((store.root / "objects" / "pack").glob("*.pack"))
    idx_path = pack_path.with_suffix(".idx")
    idx = decode_idx(idx_path.read_bytes())
    assert any(row[3] == ENCODING_ZSTD_DELTA for row in idx.rows)
    assert rebuild_idx_from_pack(pack_path.read_bytes()) == idx_path.read_bytes()

    for expected, d in zip(all_live, live_digests, strict=True):
        assert store.engine.get(d) == expected
    store.close()
