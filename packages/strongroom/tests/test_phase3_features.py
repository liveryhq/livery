"""Tests for Strongroom Phase 3: Unicode escaping, GC, sparse views, and streaming."""

from __future__ import annotations

import hashlib
import io
import os
import time
from pathlib import Path
from typing import Any, cast

import pytest

from livery.strongroom import (
    Digest,
    ErasedObject,
    FormatError,
    IntegrityError,
    Namespace,
    ObjectEngine,
    RecipeStream,
    StoragePolicy,
    Store,
    Subject,
    ingest_chunked_stream,
    sweep,
)
from livery.strongroom._backends._fake import FakeTierBackend
from livery.strongroom._backends._local import LocalTierBackend
from livery.strongroom._formats._blake3 import (
    Blake3OutboardState,
    build_bao_outboard,
    verify_bao_slice,
)
from livery.strongroom._formats._chunkers import (
    DEFAULT_FASTCDC_AVG,
    DEFAULT_FASTCDC_MAX,
    DEFAULT_FASTCDC_MIN,
    fastcdc_chunks,
    iter_fastcdc_stream,
)
from livery.strongroom._formats._escape import (
    NAME_BUDGET,
    escape_name,
    escape_siblings,
    unescape_name,
    validate_name,
)
from livery.strongroom._formats._records import ViewMarker, WriterLease
from livery.strongroom._views import (
    VIEW_MARKER_NAME,
    collect,
    normalize_sparse_paths,
)


class _ChunkedReader(io.RawIOBase):
    """Non-seekable stream that forbids whole-buffer reads and records chunk sizes."""

    def __init__(self, data: bytes) -> None:
        self._data = data
        self._pos = 0
        self.read_sizes: list[int] = []

    def readable(self) -> bool:
        return True

    def read(self, size: int = -1) -> bytes:
        if size is None or size < 0:
            raise AssertionError("unbounded full-buffer read() is forbidden")
        self.read_sizes.append(size)
        if self._pos >= len(self._data):
            return b""
        chunk = self._data[self._pos : self._pos + size]
        self._pos += len(chunk)
        return chunk


def test_greek_sigma_casefold_sibling_escaping_and_roundtrip(tmp_path: Path) -> None:
    names = ["\u03c2.txt", "\u03c3.txt"]  # Greek final sigma vs medial sigma
    assert names[0].casefold() == names[1].casefold()
    assert names[0].lower() == names[0]
    assert names[1].lower() == names[1]

    mapping = escape_siblings(names)
    assert mapping["\u03c2.txt"] != mapping["\u03c3.txt"]
    assert mapping["\u03c2.txt"] == "%CF%82.txt"
    assert mapping["\u03c3.txt"] == "\u03c3.txt"
    assert unescape_name(mapping["\u03c2.txt"]) == "\u03c2.txt"
    assert unescape_name(mapping["\u03c3.txt"]) == "\u03c3.txt"

    src = tmp_path / "src"
    src.mkdir()
    store = Store.create(tmp_path / "store")
    from livery.strongroom._formats._tree import KIND_BLOB, Tree, TreeEntry

    d_final = store.engine.put(b"final-sigma")
    d_medial = store.engine.put(b"medial-sigma")
    raw_tree = Tree.of(
        [
            TreeEntry(KIND_BLOB, "\u03c2.txt", len(b"final-sigma"), d_final),
            TreeEntry(KIND_BLOB, "\u03c3.txt", len(b"medial-sigma"), d_medial),
        ]
    )
    raw_root = store.engine.put(raw_tree.encode())
    root_digest = Digest("sha256", raw_root.hex())

    view_dir = tmp_path / "view"
    store.view(root_digest, view_dir, writable=True)
    assert (view_dir / "%CF%82.txt").read_bytes() == b"final-sigma"
    assert (view_dir / "\u03c3.txt").read_bytes() == b"medial-sigma"

    collected = store.collect(view_dir)
    assert collected.digest() == root_digest
    assert sorted(e.name for e in collected.entries) == ["\u03c2.txt", "\u03c3.txt"]


def test_post_escape_name_budget_and_escape_codes() -> None:
    raw = "%" * 86  # 86 <= 255 bytes raw, 86 * 3 = 258 > 255 bytes escaped
    assert len(raw.encode("utf-8")) <= NAME_BUDGET
    with pytest.raises(FormatError) as exc_info:
        escape_name(raw)
    assert exc_info.value.code == "name_too_long"
    assert "258" in str(exc_info.value)
    assert str(NAME_BUDGET) in str(exc_info.value)

    # Exactly 255 bytes after escaping succeeds.
    assert len(escape_name("%" * 85).encode("utf-8")) == NAME_BUDGET

    # Verify structured error codes on validate_name and unescape_name.
    cases: list[tuple[str, str, str]] = [
        ("", "invalid_name", "empty"),
        (".", "invalid_name", "."),
        ("..", "invalid_name", ".."),
        ("a/b", "forbidden_char", "/"),
        ("e\u0301", "not_nfc", "NFC"),
        ("a" * 256, "name_too_long", "256"),
        ("bad:name", "forbidden_char", ":"),
        ("trail ", "forbidden_char", "space"),
        ("CON.txt", "reserved_name", "CON.txt"),
    ]
    for bad, expected_code, _hint in cases:
        with pytest.raises(FormatError) as err:
            validate_name(bad)
        assert err.value.code == expected_code
        assert str(err.value)

    with pytest.raises(FormatError) as prof_err:
        validate_name("ok", profile=cast(Any, "weird"))
    assert prof_err.value.code == "unknown_profile"
    assert str(prof_err.value)

    escape_cases: list[tuple[str, str]] = [
        ("", "invalid_escape"),
        ("a%2", "invalid_escape"),
        ("a%2f", "invalid_escape"),
        ("a%2F", "invalid_escape"),
        ("a%00", "invalid_escape"),
        ("%FF", "invalid_utf8"),
    ]
    for bad_esc, expected_code in escape_cases:
        with pytest.raises(FormatError) as esc_err:
            unescape_name(bad_esc)
        assert esc_err.value.code == expected_code
        assert str(esc_err.value)


def test_surrogateescape_names_rejected_with_invalid_utf8(tmp_path: Path) -> None:
    bad_surrogate = "bad-\udcff.txt"
    with pytest.raises(FormatError) as err:
        validate_name(bad_surrogate)
    assert err.value.code == "invalid_utf8"
    assert "0xff" in str(err.value)

    with pytest.raises(FormatError) as esc_err:
        unescape_name(bad_surrogate)
    assert esc_err.value.code == "invalid_utf8"
    assert "0xff" in str(esc_err.value)

    # Non-surrogateescape lone high surrogate.
    with pytest.raises(FormatError) as high_err:
        validate_name("bad-\ud800.txt")
    assert high_err.value.code == "invalid_utf8"
    assert "U+D800" in str(high_err.value)

    if os.name == "posix":
        dir_path = tmp_path / "rawdir"
        dir_path.mkdir()
        raw_entry = os.fsencode(dir_path) + b"/bad-\xff.txt"
        try:
            with open(raw_entry, "wb") as fh:
                fh.write(b"raw")
        except OSError:
            # APFS/strict filesystems refuse raw non-UTF-8 filenames at open().
            return
        store = Store.create(tmp_path / "store")
        with pytest.raises(FormatError) as col_err:
            collect(store.engine, dir_path, unescape="auto")
        assert col_err.value.code == "invalid_utf8"
        assert "0xff" in str(col_err.value)


def test_sweep_extra_roots_dry_run_and_live_view_retention(tmp_path: Path) -> None:
    policy = StoragePolicy(pack_threshold=16)
    store = Store.create(
        tmp_path / "store",
        namespaces=[Namespace("main")],
        policy=policy,
    )
    actor = Subject("person", "tester")

    # Referenced via namespace head (kept).
    kept_blob = store.put(b"ref-kept-blob-over-16-bytes")
    src_ref = tmp_path / "src_ref"
    src_ref.mkdir()
    (src_ref / "ref.txt").write_bytes(b"ref-kept-blob-over-16-bytes")
    ref_tree_obj = store.collect(src_ref)
    from livery.strongroom._formats._version import Version

    ver_raw = store.engine.put(
        Version(tree=bytes.fromhex(ref_tree_obj.digest().encoded)).encode()
    )
    store.engine.seal()
    store.set_ref("main", "head", Digest("sha256", ver_raw.hex()), by=actor)

    # Extra root (plain loose leaf blob).
    extra_blob = store.put(b"extra-root-loose-payload-bytes")
    # Extra root (structured tree with a child blob).
    src_extra = tmp_path / "src_extra"
    src_extra.mkdir()
    (src_extra / "extra.txt").write_bytes(b"extra-tree-child-loose-payload!!")
    extra_tree = store.collect(src_extra)

    # Unreferenced live view tree (must be retained while view exists).
    src_view = tmp_path / "src_view"
    src_view.mkdir()
    (src_view / "view.txt").write_bytes(b"live-view-retained-loose-payload!")
    view_tree = store.collect(src_view)
    view_dir = tmp_path / "live_view"
    store.view(view_tree.digest(), view_dir, writable=True)

    # Write a mismatched tree in the view record to cover rec.tree != marker.root.
    src_alt = tmp_path / "src_alt"
    src_alt.mkdir()
    (src_alt / "alt.txt").write_bytes(b"record-tree-retained-loose-bytes!")
    alt_tree = store.collect(src_alt)
    rec = store.view_record(view_dir)
    assert rec is not None
    rec_path = store._view_record_path(rec.id)
    from livery.strongroom._formats._records import ViewRecord

    updated_rec = ViewRecord(
        id=rec.id,
        at=rec.at,
        tree=alt_tree.digest(),
        writable=rec.writable,
        entries=rec.entries,
    )
    rec_path.write_bytes(updated_rec.encode())

    # Garbage loose blob and dead pack (both old enough to reclaim).
    dead_loose = store.put(b"dead-loose-payload-exceeds-16-bytes")
    dead_packed = store.put(b"dead-pk")  # <= 16 bytes -> packed
    store.engine.seal()

    # Absent extra root (should be ignored cleanly).
    absent_root = Digest("sha256", hashlib.sha256(b"does-not-exist").hexdigest())

    # Add a stale dead-PID writer lease to verify dry_run does not unlink it.
    writers_dir = store.root / "index" / "writers"
    writers_dir.mkdir(parents=True, exist_ok=True)
    stale_lease_path = writers_dir / "dead-writer.cbor"
    stale_lease_path.write_bytes(
        WriterLease(
            writer_id="dead-writer",
            pid=999_999_999,
            epoch_ns=1,
            token="deadtok",
        ).encode()
    )

    # Add a corrupt view record, missing marker record, and mismatched view_id record.
    (store.root / "index" / "views" / "corrupt.cbor").write_bytes(b"\xff\x00")
    (store.root / "index" / "views" / "gone.cbor").write_bytes(
        ViewRecord(
            id="gone",
            at=str(tmp_path / "does-not-exist-view"),
            tree=dead_loose,
            writable=False,
        ).encode()
    )
    (store.root / "index" / "views" / "mismatch.cbor").write_bytes(
        ViewRecord(
            id="mismatch",
            at=str(view_dir),
            tree=dead_loose,
            writable=False,
        ).encode()
    )
    # Normal matching live view (rec.tree == marker.root).
    src_match = tmp_path / "src_match"
    src_match.mkdir()
    (src_match / "match.txt").write_bytes(b"matching-live-view-loose-payload!")
    match_tree = store.collect(src_match)
    match_view = tmp_path / "match_view"
    store.view(match_tree.digest(), match_view, writable=True)

    # Age dead files so they fall before cutoff.
    old_ts = time.time() - 3600
    for p in (
        store.engine._loose_path(bytes.fromhex(dead_loose.encoded)),
        *list((store.root / "objects" / "pack").glob("*")),
    ):
        if p.exists():
            os.utime(p, (old_ts, old_ts))

    # Invalid extra_roots entry rejected with FormatError(code="invalid_digest").
    with pytest.raises(FormatError) as bad_root_err:
        sweep(store.engine, store.ref_engine, extra_roots=[b"short"])
    assert bad_root_err.value.code == "invalid_digest"
    assert str(bad_root_err.value)

    # Dry-run sweep reports exact removals without deleting files or stale lease.
    dry = store.sweep(
        extra_roots=[extra_blob, extra_tree.digest(), absent_root],
        dry_run=True,
    )
    assert dead_loose in dry.removed
    assert dead_packed in dry.removed
    assert kept_blob in dry.kept
    assert extra_blob in dry.kept
    assert extra_tree.digest() in dry.kept
    assert view_tree.digest() in dry.kept
    assert alt_tree.digest() in dry.kept
    assert dry.deleted_loose == 1
    assert dry.deleted_packs >= 1
    assert dry.bytes_reclaimed > 0
    assert stale_lease_path.is_file()
    assert store.state(dead_loose) == "present"
    assert store.state(dead_packed) == "present"

    # Real sweep matches dry run and deletes dead files + stale lease.
    real = store.sweep(
        extra_roots=[extra_blob, extra_tree.digest(), absent_root],
        dry_run=False,
    )
    assert real.deleted_loose == dry.deleted_loose
    assert real.deleted_packs == dry.deleted_packs
    assert real.bytes_reclaimed == dry.bytes_reclaimed
    assert real.removed == dry.removed
    assert not stale_lease_path.exists()
    assert store.state(dead_loose) == "absent"
    assert store.state(dead_packed) == "absent"
    assert store.state(extra_blob) == "present"
    assert store.state(view_tree.digest()) == "present"
    assert store.state(alt_tree.digest()) == "present"

    # Second sweep with nothing to reclaim hits the clean no-op branch.
    noop = store.sweep(
        extra_roots=[extra_blob, extra_tree.digest(), extra_blob],
        dry_run=False,
    )
    assert noop.deleted_loose == 0
    assert noop.deleted_packs == 0
    assert noop.removed == ()

    # Dropping the view lets a subsequent sweep reclaim the view tree.
    store.drop_view(view_dir)
    # Restore record path already removed by drop_view; age view blobs.
    for d in (view_tree.digest(), alt_tree.digest()):
        lp = store.engine._loose_path(bytes.fromhex(d.encoded))
        if lp.exists():
            os.utime(lp, (old_ts, old_ts))
    after_drop = store.sweep(extra_roots=[extra_blob, extra_tree.digest()])
    assert after_drop.reachable_objects < real.reachable_objects


def test_sparse_view_prefetch_and_collect_splice(tmp_path: Path) -> None:
    # Validate normalize_sparse_paths rules.
    assert normalize_sparse_paths(None) == ()
    assert normalize_sparse_paths(["b/c", "a", "a/sub", "b/c"]) == ("a", "b/c")
    with pytest.raises(FormatError) as empty_err:
        normalize_sparse_paths([])
    assert empty_err.value.code == "invalid_path"
    assert str(empty_err.value)
    with pytest.raises(FormatError) as blank_err:
        normalize_sparse_paths([""])
    assert blank_err.value.code == "invalid_path"
    assert str(blank_err.value)
    with pytest.raises(FormatError):
        normalize_sparse_paths(["../escape"])

    # Build a multi-directory tree in a remote store.
    remote_dir = tmp_path / "remote"
    remote = Store.create(remote_dir)
    src = tmp_path / "src"
    (src / "a" / "nested").mkdir(parents=True)
    (src / "b").mkdir(parents=True)
    (src / "c").mkdir(parents=True)
    (src / "top.txt").write_bytes(b"top")
    (src / "a" / "keep.txt").write_bytes(b"keep-a")
    (src / "a" / "skip.txt").write_bytes(b"skip-a")
    (src / "a" / "nested" / "deep.txt").write_bytes(b"deep")
    (src / "b" / "untouched.txt").write_bytes(b"untouched-b")
    (src / "c" / "sym").symlink_to("../top.txt")
    (src / "c" / "x.txt").write_bytes(b"c-x")
    root_tree = remote.collect(src)
    root_d = root_tree.digest()
    remote.close()

    # Copy remote into FakeTierBackend to inspect exact fetched keys.
    backing = LocalTierBackend(remote_dir)
    fake = FakeTierBackend()
    for meta in backing.list():
        fake.put(meta.key, backing.get(meta.key))

    local = Store.create(tmp_path / "local", sources=[fake])
    # Full prefetch visits every dir; sparse prefetch skips untouched siblings.
    fetched_before = fake.gets
    visited_sparse = local.prefetch(root_d, paths=["a/nested", "c/sym"])
    assert visited_sparse == 4  # root, a, a/nested, c (b skipped!)
    assert fake.gets > fetched_before

    # Sparse view materialises only matching subtrees and persists ViewMarker.paths.
    view_dir = tmp_path / "sparse_view"
    rec = local.view(
        root_d,
        view_dir,
        writable=True,
        paths=["a/nested", "a/nested/deep.txt", "c"],
    )
    assert rec.paths == ("a/nested", "c")
    assert (view_dir / "a" / "nested" / "deep.txt").read_bytes() == b"deep"
    assert (view_dir / "c" / "x.txt").read_bytes() == b"c-x"
    assert not (view_dir / "a" / "skip.txt").exists()
    assert not (view_dir / "b").exists()
    assert not (view_dir / "top.txt").exists()

    marker = ViewMarker.decode((view_dir / VIEW_MARKER_NAME).read_bytes())
    assert marker.paths == ("a/nested", "c")

    # Zero-edit collect reproduces the exact original tree digest!
    unchanged = local.collect(view_dir)
    assert unchanged.digest() == root_d

    # Edit inside sparse prefix, add new file outside prefix, delete c/x.txt.
    (view_dir / "a" / "nested" / "deep.txt").write_bytes(b"deep-updated")
    (view_dir / "c" / "x.txt").unlink()
    (view_dir / "added.txt").write_bytes(b"new-top-file")
    spliced = local.collect(view_dir)

    # Full checkout of the spliced tree verifies edits + untouched siblings.
    full_dir = tmp_path / "full_after"
    local.view(spliced.digest(), full_dir, writable=False)
    assert (full_dir / "a" / "nested" / "deep.txt").read_bytes() == b"deep-updated"
    assert (full_dir / "a" / "keep.txt").read_bytes() == b"keep-a"
    assert (full_dir / "a" / "skip.txt").read_bytes() == b"skip-a"
    assert (full_dir / "b" / "untouched.txt").read_bytes() == b"untouched-b"
    assert (full_dir / "top.txt").read_bytes() == b"top"
    assert (full_dir / "added.txt").read_bytes() == b"new-top-file"
    assert not (full_dir / "c" / "x.txt").exists()
    assert (full_dir / "c" / "sym").is_symlink()

    # Duplicate logical name under sparse ancestor directory raises duplicate_entry.
    dup_dir = tmp_path / "dup_view"
    local.view(root_d, dup_dir, writable=True, paths=["c/x.txt"])
    (dup_dir / "c" / "%78.txt").write_bytes(b"dup")
    with pytest.raises(FormatError) as dup_err:
        local.collect(dup_dir)
    assert dup_err.value.code == "duplicate_entry"
    assert str(dup_err.value)

    # Replace sparse ancestor directory with a regular file -> spliced cleanly.
    rep_dir = tmp_path / "rep_view"
    local.view(root_d, rep_dir, writable=True, paths=["a/nested"])
    import shutil

    shutil.rmtree(rep_dir / "a")
    (rep_dir / "a").write_bytes(b"a-is-file")
    rep_tree = local.collect(rep_dir)
    rep_check = tmp_path / "rep_check"
    local.view(rep_tree.digest(), rep_check)
    assert (rep_check / "a").read_bytes() == b"a-is-file"
    assert (rep_check / "b" / "untouched.txt").read_bytes() == b"untouched-b"

    # Deleting a file-level sparse target and its empty ancestor omits both cleanly.
    del_dir = tmp_path / "del_view"
    local.view(root_d, del_dir, writable=True, paths=["b/untouched.txt"])
    shutil.rmtree(del_dir / "b")
    del_tree = local.collect(del_dir)
    del_check = tmp_path / "del_check"
    local.view(del_tree.digest(), del_check)
    assert not (del_check / "b").exists()
    assert (del_check / "top.txt").read_bytes() == b"top"


def test_sparse_prefetch_full_and_missing_target(tmp_path: Path) -> None:
    store = Store.create(tmp_path / "store")
    src = tmp_path / "src"
    (src / "dir" / "sub" / "leaf").mkdir(parents=True)
    (src / "dir" / "sub" / "leaf" / "f.txt").write_bytes(b"hello")
    (src / "dup" / "leaf").mkdir(parents=True)
    (src / "dup" / "leaf" / "f.txt").write_bytes(b"hello")
    root_tree = store.collect(src)
    assert store.prefetch(root_tree.digest()) == 4
    # Two sparse prefixes pointing at shared leaf tree digest exercise seen_full/nodes.
    assert store.prefetch(root_tree.digest(), paths=["dir/sub", "dup"]) == 4
    assert store.prefetch(root_tree.digest(), paths=["nonexistent/path"]) == 1

    # Also exercise seen_nodes deduplication when a dir is visited both sparse & full.
    from livery.strongroom._formats._tree import KIND_TREE, Tree, TreeEntry

    leaf_d = store.engine.put(Tree.of([]).encode())
    shared_root = store.engine.put(
        Tree.of(
            [
                TreeEntry(KIND_TREE, "a", 0, leaf_d),
                TreeEntry(KIND_TREE, "b", 0, leaf_d),
            ]
        ).encode()
    )
    shared_digest = Digest("sha256", shared_root.hex())
    assert store.prefetch(shared_digest, paths=["a", "b"]) == 2
    assert store.prefetch(shared_digest, paths=["a/missing", "b"]) == 2

    # Parent with full_subtree=True encountering a child already in seen_full.
    parent_d = store.engine.put(
        Tree.of([TreeEntry(KIND_TREE, "child", 0, leaf_d)]).encode()
    )
    diamond_d = store.engine.put(
        Tree.of(
            [
                TreeEntry(KIND_TREE, "a_parent", 0, parent_d),
                TreeEntry(KIND_TREE, "z_direct", 0, leaf_d),
            ]
        ).encode()
    )
    assert (
        store.prefetch(
            Digest("sha256", diamond_d.hex()), paths=["a_parent", "z_direct"]
        )
        == 3
    )

    # Sparse view with a missing target creates no empty parent directories.
    vdir = tmp_path / "v_missing"
    store.view(root_tree.digest(), vdir, paths=["nonexistent/path"])
    assert not (vdir / "nonexistent").exists()


def test_streaming_put_land_collect_sha256_and_blake3(tmp_path: Path) -> None:
    policy = StoragePolicy(pack_threshold=1024)
    big_payload = os.urandom(2 * 1024 * 1024 + 321)  # > 2 MiB
    small_payload = b"small-packed-payload"

    # SHA-256 store with non-seekable reader enforcing bounded chunk sizes.
    s_sha = Store.create(tmp_path / "sha", policy=policy)
    r_big = _ChunkedReader(big_payload)
    landed = s_sha.land_stream(cast(Any, r_big))
    assert landed.fresh is True
    assert landed.size == len(big_payload)
    assert landed.digest.encoded == hashlib.sha256(big_payload).hexdigest()
    assert all(sz <= (1 << 20) for sz in r_big.read_sizes)
    assert s_sha.get(landed.digest) == big_payload

    # Re-landing same big payload reports fresh=False.
    landed_again = s_sha.land_stream(io.BytesIO(big_payload))
    assert landed_again.fresh is False
    assert landed_again.digest == landed.digest

    # Small payload takes the packed fast path.
    r_small = _ChunkedReader(small_payload)
    landed_small = s_sha.land_stream(cast(Any, r_small))
    assert landed_small.fresh is True
    assert landed_small.size == len(small_payload)
    assert s_sha.get(landed_small.digest) == small_payload

    # Store.land(Path), Store.land(bytes), Store.land(IO).
    big_file = tmp_path / "big.bin"
    big_file.write_bytes(big_payload)
    assert s_sha.land(big_file).fresh is False
    assert s_sha.land(b"tiny-bytes").fresh is True
    assert s_sha.land(io.BytesIO(b"tiny-io")).fresh is True

    # Digest mismatch cleans up staging file.
    wrong = bytes(32)
    with pytest.raises(IntegrityError) as mm_err:
        s_sha.engine.put_stream(io.BytesIO(big_payload), expected=wrong)
    assert mm_err.value.code == "digest_mismatch"
    assert str(mm_err.value)
    assert not list((s_sha.root / "objects" / "sha256").glob(".stage-*.part"))

    # Erased large object refused and staging file cleaned up.
    erased_data = b"E" * 2048
    erased_d = s_sha.land(erased_data).digest
    s_sha.erase(erased_d, by=Subject("person", "tester"), reason="test")
    with pytest.raises(ErasedObject) as er_err:
        s_sha.engine.put_stream(io.BytesIO(erased_data))
    assert er_err.value.code == "object_erased"
    assert not list((s_sha.root / "objects" / "sha256").glob(".stage-*.part"))

    # Invalid chunk_size rejected.
    with pytest.raises(FormatError) as cs_err:
        s_sha.engine.put_stream(io.BytesIO(b"x"), chunk_size=0)
    assert cs_err.value.code == "invalid_chunk_size"

    # collect() streams files > pack_threshold without read_bytes().
    c_dir = tmp_path / "collect_big"
    c_dir.mkdir()
    (c_dir / "big.bin").write_bytes(big_payload)
    c_tree = s_sha.collect(c_dir)
    assert c_tree.entries[0].digest == landed.digest  # type: ignore[union-attr]

    # BLAKE3 store: streaming Bao outboard matches build_bao_outboard exactly.
    s_b3 = Store.create(tmp_path / "b3", algorithm="blake3", policy=policy)
    b3_data = bytes(range(256)) * 200  # 51,200 bytes (> 1024-byte Bao chunks)
    r_b3 = _ChunkedReader(b3_data)
    landed_b3 = s_b3.land_stream(cast(Any, r_b3))
    exp_root, exp_outboard = build_bao_outboard(b3_data)
    assert landed_b3.digest.encoded == exp_root.hex()
    bao_path = s_b3.root / "index" / "outboards" / f"{exp_root.hex()}.bao"
    actual_outboard = bao_path.read_bytes()
    assert actual_outboard == exp_outboard
    assert verify_bao_slice(exp_root, actual_outboard, 1024, b3_data[1024:2048])

    # Single-chunk and empty Blake3OutboardState checks.
    st_empty = Blake3OutboardState()
    st_empty.update(b"")
    assert st_empty.finalize() == build_bao_outboard(b"")
    st_one = Blake3OutboardState()
    st_one.update(b"abc")
    assert st_one.finalize() == build_bao_outboard(b"abc")


def test_ingest_chunked_stream_matches_fastcdc_chunks(tmp_path: Path) -> None:
    payload = bytes((i * 37 + (i >> 3)) & 0xFF for i in range(600_000))
    expected_ranges = fastcdc_chunks(
        payload,
        min_size=DEFAULT_FASTCDC_MIN,
        avg_size=DEFAULT_FASTCDC_AVG,
        max_size=DEFAULT_FASTCDC_MAX,
    )
    expected_chunks = [payload[off : off + sz] for off, sz in expected_ranges]

    streamed_chunks = list(
        iter_fastcdc_stream(_ChunkedReader(payload), read_size=40_000)  # type: ignore[arg-type]
    )
    assert streamed_chunks == expected_chunks

    with pytest.raises(FormatError) as bad_rs:
        list(iter_fastcdc_stream(io.BytesIO(b"x"), read_size=0))
    assert bad_rs.value.code == "invalid_chunk_size"

    engine = ObjectEngine.create(tmp_path / "chunk_store")
    recipe_d, recipe = ingest_chunked_stream(
        engine,
        cast(Any, _ChunkedReader(payload)),
    )
    assert recipe.chunker == "fastcdc"
    assert recipe.total_size == len(payload)
    assert len(recipe.segments) == len(expected_chunks)
    with RecipeStream(engine, recipe) as rs:
        assert rs.read() == payload
    assert engine.get(recipe_d) == recipe.encode()

    with pytest.raises(FormatError) as empty_err:
        ingest_chunked_stream(engine, io.BytesIO(b""))
    assert empty_err.value.code == "empty_recipe"
    assert str(empty_err.value)
