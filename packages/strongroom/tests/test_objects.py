"""Tests for `ObjectEngine`: packing, `midx`, erasure, recipes, concurrency."""

from __future__ import annotations

import concurrent.futures
import errno
import hashlib
import io
import shutil
import threading
from pathlib import Path

import pytest

from livery.strongroom._backends._fake import FakeTierBackend
from livery.strongroom._errors import (
    ErasedObject,
    FormatError,
    IntegrityError,
    ManifestError,
    MissingObject,
    Unreachable,
)
from livery.strongroom._formats._manifest import MANIFEST_NAME, Manifest
from livery.strongroom._formats._policy import StoragePolicy
from livery.strongroom._formats._recipe import (
    ChunkSeg,
    HoleSeg,
    LiteralSeg,
    Recipe,
    SliceSeg,
    SpanSeg,
)
from livery.strongroom._objects import ObjectEngine
from livery.strongroom._tier import PolicyDenied

# 1. Refusals first.


def test_object_engine_refusals(tmp_path: Path) -> None:
    with pytest.raises(ManifestError):
        ObjectEngine.open(tmp_path / "missing")
    eng = ObjectEngine.create(tmp_path / "store")
    with pytest.raises(ManifestError):
        ObjectEngine.create(tmp_path / "store")

    # Self-source refusal by matching manifest store_id.
    self_src = FakeTierBackend()
    self_src.put(MANIFEST_NAME, eng.manifest.encode())
    with pytest.raises(ManifestError) as exc_info:
        ObjectEngine.open(tmp_path / "store", sources=[self_src])
    assert exc_info.value.code == "manifest_error"
    assert str(exc_info.value)

    # Mismatched expected digest refused on put and put_many.
    with pytest.raises(IntegrityError):
        eng.put(b"abc", expected=bytes(32))
    with pytest.raises(IntegrityError):
        eng.put_many([(b"abc", bytes(32))])

    # PolicyDenied aborts immediately without falling back to a later source.
    target = hashlib.sha256(b"protected").digest()
    key = f"objects/sha256/{target.hex()[:2]}/{target.hex()[2:]}"
    src1 = FakeTierBackend()
    src1.inject_policy_denied(key, 403)
    src2 = FakeTierBackend()
    src2.put(key, b"protected")
    guarded = ObjectEngine.open(tmp_path / "store", sources=[src1, src2])
    src2.gets = 0  # exclude _check_self_sources manifest read during open()
    with pytest.raises(PolicyDenied):
        guarded.get(target)
    assert src2.gets == 0

    # Source corruption refused.
    bad_src = FakeTierBackend()
    bad_d = hashlib.sha256(b"expected").digest()
    bad_key = f"objects/sha256/{bad_d.hex()[:2]}/{bad_d.hex()[2:]}"
    bad_src.put(bad_key, b"corrupted")
    corrupt_eng = ObjectEngine.open(tmp_path / "store", sources=[bad_src])
    with pytest.raises(IntegrityError):
        corrupt_eng.get(bad_d)

    # Oversized unsliceable remote sha256 stream refused.
    big_src = FakeTierBackend()
    big_d = hashlib.sha256(b"big").digest()
    big_key = f"objects/sha256/{big_d.hex()[:2]}/{big_d.hex()[2:]}"
    big_src.put(big_key, b"x" * 1024)
    big_eng = ObjectEngine.open(tmp_path / "store", sources=[big_src])
    with pytest.raises(FormatError) as fmt_exc:
        big_eng.open_stream(big_d, max_unverified_remote_bytes=100)
    assert fmt_exc.value.code == "out_of_range"
    assert str(fmt_exc.value)

    # Absent object raises MissingObject; source fallback skips Unreachable.
    down_src = FakeTierBackend()
    down_src.inject_fault(bad_key, Unreachable("down"))
    fallback_eng = ObjectEngine.open(tmp_path / "store", sources=[down_src])
    with pytest.raises(MissingObject):
        fallback_eng.get(bad_d)
    eng.close()


# 2. 10,000 small objects packed, index deletion + full rebuild.


def test_10k_packed_objects_and_index_rebuild(tmp_path: Path) -> None:
    root = tmp_path / "store"
    eng = ObjectEngine.create(root)
    items = [(f"obj-{i:05d}-".encode() + b"x" * 190, None) for i in range(10_000)]
    digests = eng.put_many(items)
    assert eng.stat(digests[0]).location == "unsealed"
    packs = eng.seal()
    assert len(packs) == 1
    assert eng.stat(digests[0]).location == "packed"

    assert {p.name for p in root.iterdir()} <= {
        "strongroom.cbor",
        "objects",
        "refs",
        "index",
    }

    # Delete entire disposable index/ and rebuild cleanly from objects/.
    shutil.rmtree(root / "index")
    reopened = ObjectEngine.open(root)
    # Also remove .idx to prove rebuild_idx_from_pack works during rebuild_index.
    for idx_file in (root / "objects" / "pack").glob("*.idx"):
        idx_file.unlink()
    midx = reopened.rebuild_index()
    assert len(list(midx.iter_entries())) == 10_000
    assert reopened.get(digests[0]) == items[0][0]
    assert reopened.get(digests[-1]) == items[-1][0]
    reopened.close()
    eng.close()


# 3. Physical erasure rewrites packs so erased bytes vanish completely.


def test_physical_pack_erasure_and_loose_blake3(tmp_path: Path) -> None:
    root = tmp_path / "store"
    policy = StoragePolicy(pack_threshold=1024, min_savings_pct=0)
    eng = ObjectEngine.create(root, policy=policy)
    secret = b"TOP-SECRET-TOKEN-999999"
    sibling = b"ordinary-sibling-payload"
    secret_d = eng.put(secret)
    sibling_d = eng.put(sibling)
    eng.seal()

    # Verify secret is gone from every .pack file after erase().
    eng.erase(secret_d, by_kind="person", by_value="willem", reason="gdpr", at_ns=10)
    for pack_file in (root / "objects" / "pack").glob("*.pack"):
        assert secret not in pack_file.read_bytes()
    assert eng.stat(secret_d).location == "erased"
    assert eng.get(sibling_d) == sibling
    with pytest.raises(ErasedObject):
        eng.get(secret_d)
    with pytest.raises(ErasedObject):
        eng.put(secret)
    with pytest.raises(ErasedObject):
        eng.open_stream(secret_d)
    eng.close()

    # Loose object (> pack_threshold) with blake3 Bao outboard + index rebuild.
    b3_root = tmp_path / "b3"
    b3 = ObjectEngine.create(
        b3_root,
        algorithm="blake3",
        policy=StoragePolicy(pack_threshold=128),
    )
    large = b"blake3-loose-payload-" * 20
    large_d = b3.put(large)
    assert (b3_root / "index" / "outboards" / f"{large_d.hex()}.bao").is_file()
    b3.seal()
    assert b3.stat(large_d).location == "loose"
    assert b3.get(large_d) == large
    b3.rebuild_index()
    assert b3.get(large_d) == large
    b3.close()


# 4. Unified SRR1 Recipe seeking across chunk, slice, literal, hole, and span.


def test_recipe_stream_seeking_and_remote_fallback(tmp_path: Path) -> None:
    root = tmp_path / "store"
    eng = ObjectEngine.create(root)
    chunk_d = eng.put(b"HEADER")
    base_d = eng.put(b"0123456789ABCDEF")
    inner_r = Recipe(total_size=5, segments=(LiteralSeg(b"INNER"),))
    inner_d = eng.put(inner_r.encode())
    recipe = Recipe(
        total_size=6 + 4 + 3 + 1024 + 5,
        segments=(
            ChunkSeg(chunk_d, 6),
            SliceSeg(base_d, 10, 4),  # "ABCD"
            LiteralSeg(b"LIT"),
            HoleSeg(1024),
            SpanSeg(inner_d, 5),
        ),
    )
    recipe_d = eng.put(recipe.encode())
    eng.seal()

    stream = eng.open_stream(recipe_d)
    assert stream.readable() and stream.seekable()
    assert stream.read(13) == b"HEADERABCDLIT"
    assert stream.tell() == 13
    stream.seek(-5, io.SEEK_END)
    assert stream.read(10) == b"INNER"
    stream.seek(10, io.SEEK_SET)
    buf = bytearray(3)
    assert stream.readinto(buf) == 3
    assert bytes(buf) == b"LIT"
    stream.seek(0, io.SEEK_CUR)
    assert stream.read(4) == b"\x00\x00\x00\x00"
    with pytest.raises(ValueError):
        stream.seek(-1, io.SEEK_SET)
    with pytest.raises(ValueError):
        stream.seek(0, 99)

    # Whole-blob fallback notification from remote source.
    remote = FakeTierBackend()
    remote_data = b"remote-blob"
    remote_d = hashlib.sha256(remote_data).digest()
    remote_key = f"objects/sha256/{remote_d.hex()[:2]}/{remote_d.hex()[2:]}"
    remote.put(remote_key, remote_data)
    remote.put(MANIFEST_NAME, Manifest("sha256", 1, bytes(16)).encode())
    notes: list[str] = []
    client = ObjectEngine.open(root, sources=[remote])
    r_stream = client.open_stream(remote_d, on_fallback=notes.append)
    assert r_stream.read() == remote_data
    assert len(notes) == 1
    assert client.fetch_many([remote_d]) == {remote_d: remote_data}
    assert len(client.stat_many([remote_d, bytes(32)])) == 2
    client.close()
    eng.close()


# 5. 16-thread concurrent readers and writers stress test.


def test_16_thread_concurrent_put_get_and_seal(tmp_path: Path) -> None:
    eng = ObjectEngine.create(tmp_path / "mt")

    def worker(tid: int) -> None:
        batch = [(f"t{tid}-i{i}-".encode() + b"payload" * 8, None) for i in range(60)]
        digests = eng.put_many(batch)
        if tid % 4 == 0:
            eng.seal()
        read_back = eng.get_many(digests)
        assert read_back == [data for data, _ in batch]

    with concurrent.futures.ThreadPoolExecutor(max_workers=16) as pool:
        futs = [pool.submit(worker, tid) for tid in range(16)]
        for fut in futs:
            fut.result()
    eng.seal()
    eng.close()


def test_multi_instance_concurrent_open_put_seal_and_get(tmp_path: Path) -> None:
    root = tmp_path / "shared"
    ObjectEngine.create(root).close()

    collected: list[bytes] = []
    lock = threading.Lock()

    def worker(tid: int) -> None:
        eng = ObjectEngine.open(root)
        try:
            items = [f"inst-{tid}-item-{i}-".encode() + b"z" * 40 for i in range(12)]
            digests = [eng.put(b) for b in items]
            eng.seal()
            reader = ObjectEngine.open(root)
            try:
                assert [reader.get(d) for d in digests] == items
                assert all(reader.stat(d).location == "packed" for d in digests)
            finally:
                reader.close()
            with lock:
                collected.extend(digests)
        finally:
            eng.close()

    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        futs = [pool.submit(worker, tid) for tid in range(8)]
        for fut in futs:
            fut.result()

    verifier = ObjectEngine.open(root)
    try:
        assert len(collected) == 96
        for d in collected:
            assert verifier.stat(d).location == "packed"
            assert verifier.get(d).startswith(b"inst-")
    finally:
        verifier.close()


def test_concurrent_loose_and_packed_puts_with_seals_and_reads(
    tmp_path: Path,
) -> None:
    root = tmp_path / "mixed"
    policy = StoragePolicy(pack_threshold=64)
    ObjectEngine.create(root, policy=policy).close()

    expected_loose: dict[bytes, bytes] = {}
    expected_packed: dict[bytes, bytes] = {}
    lock = threading.Lock()

    def worker(tid: int) -> None:
        eng = ObjectEngine.open(root, policy=policy)
        try:
            for i in range(15):
                loose_data = f"loose-{tid}-{i}-".encode() + b"L" * 80
                packed_data = f"p-{tid}-{i}-".encode() + b"P" * 16
                ld = eng.put(loose_data)
                pd = eng.put(packed_data)
                if i % 3 == 0:
                    eng.seal()
                assert eng.get(ld) == loose_data
                assert eng.get(pd) == packed_data
                assert eng.stat(ld).location in ("loose", "packed")
                assert eng.stat(pd).location in ("unsealed", "packed")
                with lock:
                    expected_loose[ld] = loose_data
                    expected_packed[pd] = packed_data
            eng.seal()
        finally:
            eng.close()

    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        futs = [pool.submit(worker, tid) for tid in range(8)]
        for fut in futs:
            fut.result()

    verifier = ObjectEngine.open(root, policy=policy)
    try:
        verifier.seal()
        assert len(expected_loose) == 120
        assert len(expected_packed) == 120
        for d, data in expected_loose.items():
            assert verifier.stat(d).location == "loose"
            assert verifier.get(d) == data
        for d, data in expected_packed.items():
            assert verifier.stat(d).location == "packed"
            assert verifier.get(d) == data
    finally:
        verifier.close()


def test_rebuild_index_and_listing_ignore_staged_part_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from livery.strongroom import _objects
    from livery.strongroom._backends._local import read_bytes_retry

    root = tmp_path / "staged_store"
    policy = StoragePolicy(pack_threshold=64)
    eng = ObjectEngine.create(root, policy=policy)
    loose_data = b"loose-object-payload-" * 8
    loose_d = eng.put(loose_data)
    assert eng.stat(loose_d).location == "loose"
    eng.close()

    # Valid verified.log without midx should not trigger a rebuild on open().
    assert (root / "index" / "verified.log").is_file()
    assert not (root / "index" / "midx").is_file()

    # Drop in-flight .part staging files and a hidden dotfile.
    shard = root / "objects" / "sha256" / loose_d.hex()[:2]
    part_obj = shard / f".{loose_d.hex()[2:]}.deadbeef.part"
    part_obj.write_bytes(b"partial-bytes")
    (shard / ".hidden-tmp").write_bytes(b"ignored")
    root_part = root / ".strongroom.cbor.deadbeef.part"
    root_part.write_bytes(b"partial-manifest")

    reopened = ObjectEngine.open(root, policy=policy)
    assert not (root / "index" / "midx").is_file()
    assert reopened.get(loose_d) == loose_data

    midx = reopened.rebuild_index()
    assert midx.lookup(loose_d) is not None
    listing = reopened.build_listing(include_pack_sizes=True)
    assert listing.loose == (loose_d,)
    listed_keys = [m.key for m in reopened._local.list()]
    assert not any(k.endswith(".part") for k in listed_keys)
    reopened.close()

    # Concurrent FileNotFoundError during open(), rebuild_index(), and list().
    real_read = read_bytes_retry
    midx_path = root / "index" / "midx"
    vlog_path = root / "index" / "verified.log"
    midx_path.unlink()
    vlog_path.write_bytes(b"not-a-45-byte-verified-log")

    def _vanish_vlog(p: Path) -> bytes:
        if p == vlog_path:
            raise FileNotFoundError(p)
        return real_read(p)

    monkeypatch.setattr(_objects, "read_bytes_retry", _vanish_vlog)
    vanished_open = ObjectEngine.open(root, policy=policy)
    assert not midx_path.is_file()
    vanished_open.close()

    def _vanish_loose(p: Path) -> bytes:
        if p == root / "objects" / "sha256" / loose_d.hex()[:2] / loose_d.hex()[2:]:
            raise FileNotFoundError(p)
        return real_read(p)

    monkeypatch.setattr(_objects, "read_bytes_retry", _vanish_loose)
    vanish_eng = ObjectEngine.open(root, policy=policy)
    vanish_eng.rebuild_index()
    vanish_eng.close()

    monkeypatch.setattr(_objects, "read_bytes_retry", real_read)
    real_stat = Path.stat

    def _vanish_stat(self: Path, *, follow_symlinks: bool = True) -> object:
        if self == part_obj or self.name == loose_d.hex()[2:]:
            # As the system raises it: before 3.14 Path.is_file reads errno.
            raise FileNotFoundError(errno.ENOENT, "vanished", str(self))
        return real_stat(self, follow_symlinks=follow_symlinks)

    monkeypatch.setattr(Path, "stat", _vanish_stat)
    vanish_list_eng = ObjectEngine.open(root, policy=policy)
    assert all(
        not m.key.endswith(loose_d.hex()[2:]) for m in vanish_list_eng._local.list()
    )
    vanish_list_eng.close()
    monkeypatch.setattr(Path, "stat", real_stat)

    # Pre-freeze corrupt verified.log without midx self-heals on open().
    midx_path.unlink(missing_ok=True)
    vlog_path.write_bytes(b"legacy-non-45-byte-cbor-log")
    healed = ObjectEngine.open(root, policy=policy)
    assert midx_path.is_file()
    assert healed.get(loose_d) == loose_data
    healed.close()
