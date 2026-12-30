"""Tests for Phase 3 views, racy-clean status, conflict checkout, and merge_versions."""

from __future__ import annotations

import hashlib
import os
import stat
from pathlib import Path
from typing import Any, cast

import pytest

from livery.strongroom import (
    ConflictTerm,
    Digest,
    FormatError,
    Namespace,
    StoragePolicy,
    Store,
    ViewConflict,
    ViewMarker,
    ViewRecord,
    ViewStatus,
    cbor,
)
from livery.strongroom._formats._policy import DEFAULT_CHUNK_THRESHOLD
from livery.strongroom._formats._records import ViewEntry
from livery.strongroom._formats._tree import (
    KIND_BLOB,
    KIND_CONFLICT,
    KIND_EXECUTABLE,
    KIND_FIFO,
    KIND_LARGE_DIR,
    KIND_SYMLINK,
    KIND_TREE,
    TreeEntry,
)
from livery.strongroom._formats._version import Version
from livery.strongroom._objects import ObjectEngine
from livery.strongroom._prolly_map import (
    EngineBlockStore,
    iter_directory,
    write_directory,
)
from livery.strongroom._views import (
    VIEW_MARKER_NAME,
    _bytes_match_recipe,
    _compute_disk_path_for_logical,
    _find_disk_path_for_logical,
    _is_conflict_unresolved,
    _load_stat_cache,
    _make_ignore_fn,
    _materialize_term,
    _render_text_conflict,
    _stat_cache_path,
    _stat_entry_matches,
    _sync_view_record_conflicts,
    resolve_conflict,
    update_view,
    view,
)


def _to_digest(raw: bytes) -> Digest:
    return Digest("sha256", raw.hex())


def _sorted_terms(*terms: ConflictTerm) -> tuple[ConflictTerm, ...]:
    return tuple(sorted(terms, key=lambda t: t.canonical_key()))


def _tree_map(engine: ObjectEngine, root_d: bytes) -> dict[str, TreeEntry]:
    adapter = EngineBlockStore(engine)
    return {e.name: e for e in iter_directory(adapter, root_d)}


def _put_tree(engine: ObjectEngine, entries: list[TreeEntry]) -> bytes:
    adapter = EngineBlockStore(engine)
    _kind, root_d = write_directory(adapter, entries)
    engine.seal()
    return root_d


def _make_version(
    engine: ObjectEngine, tree_d: bytes, parents: tuple[bytes, ...] = ()
) -> bytes:
    ver = Version(tree=tree_d, parents=parents)
    digest = engine.put(ver.encode())
    engine.seal()
    return digest


def _snapshot_tree(root: Path) -> dict[str, tuple[int, int]]:
    out: dict[str, tuple[int, int]] = {}
    for p in sorted(root.rglob("*")):
        if p.is_file():
            st = p.stat()
            out[str(p.relative_to(root))] = (st.st_size, st.st_mtime_ns)
    return out


# 1. Codecs, validation, and policy chunk_threshold.


def test_view_conflict_and_policy_chunk_threshold_validation() -> None:
    d1 = hashlib.sha256(b"one").digest()
    d2 = hashlib.sha256(b"two").digest()
    d3 = hashlib.sha256(b"three").digest()
    t1 = ConflictTerm(KIND_BLOB, size=3, digest=d1)
    t2 = ConflictTerm(KIND_BLOB, size=3, digest=d2)
    t3 = ConflictTerm(KIND_BLOB, size=5, digest=d3)
    vc = ViewConflict(removes=(t1,), adds=_sorted_terms(t2, t3))
    assert ViewConflict.from_map(vc.encode_map(), "vc") == vc

    # Refusals on ViewConflict.from_map and ViewMarker/ViewRecord conflicts maps.
    for bad_raw, expected_code in (
        ("not-a-map", "invalid_format"),
        ({"adds": []}, "invalid_key"),
        ({"adds": "bad", "removes": []}, "invalid_format"),
    ):
        with pytest.raises(FormatError) as exc_info:
            ViewConflict.from_map(bad_raw, "vc")
        assert exc_info.value.code == expected_code

    sid = bytes(range(16))
    with pytest.raises(FormatError) as exc_info:
        ViewMarker("v1", d1, sid, True, conflicts=cast(Any, "bad"))
    assert exc_info.value.code == "invalid_format"
    with pytest.raises(FormatError) as exc_info:
        ViewMarker("v1", d1, sid, True, conflicts={"": vc})
    assert exc_info.value.code == "invalid_path"
    with pytest.raises(FormatError) as exc_info:
        ViewMarker("v1", d1, sid, True, conflicts={"a.txt": cast(Any, "bad")})
    assert exc_info.value.code == "invalid_format"
    with pytest.raises(FormatError) as exc_info:
        ViewMarker.decode(
            cbor.encode(
                {
                    "view_id": "v1",
                    "root": d1,
                    "store_id": sid,
                    "writable": True,
                    "conflicts": [],
                }
            )
        )
    assert exc_info.value.code == "invalid_format"

    # ViewRecord with conflicts round-trips; empty conflicts omitted on wire.
    rec = ViewRecord(
        id="r1",
        at="/tmp/v",
        tree=_to_digest(d1),
        writable=True,
        entries=(ViewEntry("a.txt", "conflict"),),
        conflicts={"a.txt": vc},
    )
    assert ViewRecord.decode(rec.encode()) == rec
    rec_clean = ViewRecord(id="r2", at="/tmp/v", tree=_to_digest(d1), writable=True)
    assert b"conflicts" not in rec_clean.encode()

    # StoragePolicy.chunk_threshold defaults to None (opt-in) and encodes custom values.
    default_pol = StoragePolicy()
    assert default_pol.chunk_threshold is None
    assert DEFAULT_CHUNK_THRESHOLD == 4 * 1024 * 1024
    assert b"chunk_threshold" not in default_pol.encode()
    custom_pol = StoragePolicy(chunk_threshold=1024)
    encoded_custom = custom_pol.encode()
    assert b"chunk_threshold" in encoded_custom
    assert StoragePolicy.decode(encoded_custom) == custom_pol

    with pytest.raises(FormatError) as exc_info:
        StoragePolicy(chunk_threshold=0)
    assert exc_info.value.code == "invalid_policy"

    with pytest.raises(FormatError) as exc_info:
        StoragePolicy.decode(b"\xff\xff")
    assert exc_info.value.code == "invalid_cbor"
    with pytest.raises(FormatError) as exc_info:
        StoragePolicy.decode(cbor.encode([1, 2]))
    assert exc_info.value.code == "invalid_format"
    with pytest.raises(FormatError) as exc_info:
        StoragePolicy.decode(cbor.encode({"extra": 1}))
    assert exc_info.value.code == "invalid_key"
    bad_pol_base = {
        "pack_threshold": 65536,
        "pack_target": 64 * 1024 * 1024,
        "min_savings_pct": 5,
        "zstd_level": 3,
        "default_namespace": default_pol.default_namespace.to_cbor_value(),
    }
    with pytest.raises(FormatError) as exc_info:
        StoragePolicy.decode(cbor.encode({**bad_pol_base, "pack_threshold": "bad"}))
    assert exc_info.value.code == "invalid_format"
    with pytest.raises(FormatError) as exc_info:
        StoragePolicy.decode(cbor.encode({**bad_pol_base, "chunk_threshold": "bad"}))
    assert exc_info.value.code == "invalid_policy"


# 2. Pre-seeded racy-clean stat cache and read-only Store.status().


def test_racy_clean_stat_cache_and_readonly_status(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = Store.create(tmp_path / "store")
    b1 = store.put(b"hello world\n")
    b2 = store.put(b"#!/bin/sh\necho ok\n")
    raw_b1 = bytes.fromhex(b1.encoded)
    raw_b2 = bytes.fromhex(b2.encoded)
    root_d = _put_tree(
        store.engine,
        [
            TreeEntry(KIND_BLOB, "a.txt", 12, raw_b1),
            TreeEntry(KIND_EXECUTABLE, "run.sh", 18, raw_b2),
            TreeEntry(KIND_BLOB, "weird:name", 12, raw_b1),
            TreeEntry(KIND_SYMLINK, "link.txt", target="a.txt"),
            TreeEntry(KIND_FIFO, "ignored_fifo"),
        ],
    )
    at = tmp_path / "checkout"
    store.view(_to_digest(root_d), at, writable=True)

    # Legacy stat cache dict (missing synced_at_ns/entries) treated as cold miss.
    cache_path = _stat_cache_path(store.engine, at)
    orig_cache_bytes = cache_path.read_bytes()
    cache_path.write_bytes(cbor.encode({"a.txt": [12, 100, raw_b1, False]}))
    assert _load_stat_cache(store.engine, at) == ({}, 0)

    # Entry with malformed row is skipped cleanly.
    cache_path.write_bytes(
        cbor.encode({"synced_at_ns": 9999, "entries": {"bad.txt": [1, 2]}})
    )
    assert _load_stat_cache(store.engine, at) == ({}, 9999)

    # Restore valid pre-seeded stat cache and verify racy-clean matching helper.
    cache_path.write_bytes(orig_cache_bytes)
    cached, synced_at_ns = _load_stat_cache(store.engine, at)
    assert "a.txt" in cached
    assert "weird:name" in cached
    st_a = (at / "a.txt").lstat()
    assert _stat_entry_matches(st_a, cached["a.txt"], False, synced_at_ns + 10**9)
    # Same-tick (mtime_ns >= synced_at_ns) forces re-hash!
    assert not _stat_entry_matches(st_a, cached["a.txt"], False, st_a.st_mtime_ns)
    # ctime_ns / ino mismatch forces re-hash!
    bad_ctime = (
        cached["a.txt"][0],
        cached["a.txt"][1],
        cached["a.txt"][2] + 1,
        cached["a.txt"][3] or 123,
        cached["a.txt"][4],
        cached["a.txt"][5],
    )
    assert not _stat_entry_matches(st_a, bad_ctime, False, synced_at_ns + 10**9)

    # First status() after view() avoids hashing untouched files and makes zero writes.
    before_store = _snapshot_tree(store.root)
    hash_calls: list[int] = []
    import livery.strongroom._digest as digest_mod
    import livery.strongroom._views as views_mod

    real_digest_stream = digest_mod.digest_stream

    def spy_digest_stream(*args: Any, **kwargs: Any) -> Any:
        hash_calls.append(1)
        return real_digest_stream(*args, **kwargs)

    # Force synced_at_ns strictly ahead so APFS same-tick won't mask the cache hit.
    payload = cbor.decode(orig_cache_bytes)
    assert type(payload) is dict
    payload["synced_at_ns"] = st_a.st_mtime_ns + 10**9
    cache_path.write_bytes(cbor.encode(payload))
    before_store = _snapshot_tree(store.root)

    monkeypatch.setattr(views_mod, "digest_stream", spy_digest_stream)
    st = store.status(at)
    assert isinstance(st, ViewStatus)
    assert st.is_clean
    assert hash_calls == []
    assert _snapshot_tree(store.root) == before_store

    # Racy-clean fallback hashes when synced_at_ns <= mtime_ns.
    payload["synced_at_ns"] = 0
    cache_path.write_bytes(cbor.encode(payload))
    st_racy = store.status(at)
    assert st_racy.is_clean
    assert len(hash_calls) >= 1

    # Detect modified, added, removed, symlink change, exec-bit flip, and ignore rules.
    (at / "a.txt").write_bytes(b"changed same")  # same size (12 bytes)
    (at / "extra.tmp").write_bytes(b"temp")
    (at / "build").mkdir()
    (at / "build" / "out.o").write_bytes(b"obj")
    (at / "link.txt").unlink()
    os.symlink("run.sh", at / "link.txt")
    (at / "run.sh").unlink()
    (at / "run.sh").write_bytes(b"#!/bin/sh\necho ok\n")
    os.chmod(at / "run.sh", 0o644)
    (at / "weird%3Aname").unlink()

    st_dirty = store.status(at)
    assert not st_dirty.is_clean
    assert st_dirty.modified == (
        ("a.txt", "link.txt", "run.sh") if os.name == "posix" else ("a.txt", "link.txt")
    )
    assert st_dirty.added == ("build/out.o", "extra.tmp")
    assert st_dirty.removed == ("weird:name",)
    assert st_dirty.conflicted == ()

    # Ignore by glob pattern and by callable predicate.
    st_glob = store.status(at, ignore=("*.tmp", "build"))
    assert st_glob.added == ()
    st_pred = store.status(
        at, ignore=lambda rel: rel.endswith(".tmp") or "build" in rel
    )
    assert st_pred.added == ()
    assert _make_ignore_fn(None)("anything") is False

    # Symlink replaced by regular file is modified.
    (at / "link.txt").unlink()
    (at / "link.txt").write_bytes(b"not a symlink")
    assert "link.txt" in store.status(at).modified

    # Missing marker and wrong store_id refusals.
    empty_dir = tmp_path / "empty"
    empty_dir.mkdir()
    with pytest.raises(FormatError) as exc_info:
        store.status(empty_dir)
    assert exc_info.value.code == "view_missing"

    other = Store.create(tmp_path / "other")
    with pytest.raises(FormatError) as exc_info:
        other.status(at)
    assert exc_info.value.code == "view_mismatch"

    # Sparse view status ignores unmaterialised siblings.
    sub_d = _put_tree(store.engine, [TreeEntry(KIND_BLOB, "doc.md", 12, raw_b1)])
    sp_root = _put_tree(
        store.engine,
        [
            TreeEntry(KIND_TREE, "docs", 0, sub_d),
            TreeEntry(KIND_BLOB, "secret.txt", 12, raw_b1),
        ],
    )
    sp_at = tmp_path / "sparse_view"
    store.view(_to_digest(sp_root), sp_at, writable=True, paths=("docs",))
    assert store.status(sp_at).is_clean
    other.close()
    store.close()


# 3. Auto-SRR1 chunk_threshold and ignore rules in collect().


def test_collect_auto_chunk_threshold_and_ignore(tmp_path: Path) -> None:
    store = Store.create(
        tmp_path / "store", policy=StoragePolicy(chunk_threshold=16384)
    )
    work = tmp_path / "work"
    work.mkdir()
    big_data = bytes((i * 73 + 19) & 0xFF for i in range(40_000))
    (work / "big.bin").write_bytes(big_data)
    (work / "small.txt").write_bytes(b"tiny")
    (work / "skip.log").write_bytes(b"noise")
    (work / "cache").mkdir()
    (work / "cache" / "item").write_bytes(b"ignored")

    collected = store.collect(work, ignore=("*.log", "cache"))
    tree_entries = _tree_map(store.engine, bytes.fromhex(collected.digest().encoded))
    assert set(tree_entries) == {"big.bin", "small.txt"}
    big_entry = tree_entries["big.bin"]
    assert big_entry.digest is not None
    assert big_entry.size == len(big_data)
    recipe_bytes = store.engine.get(big_entry.digest)
    assert recipe_bytes.startswith(b"\x84\x44SRR1")

    # Non-recipe helper check returns False.
    small_entry = tree_entries["small.txt"]
    assert small_entry.digest is not None
    assert not _bytes_match_recipe(store.engine, small_entry.digest, work / "small.txt")

    # Cold-cache status() compares chunked SRR1 file cleanly & detects edits.
    v_at = tmp_path / "v_chunked"
    store.view(collected.digest(), v_at, writable=True)
    # Materialised big.bin is a raw file, but its tree entry is an SRR1 recipe;
    # wait: write raw big_data over v_at/big.bin so cold-cache hits _bytes_match_recipe!
    (v_at / "big.bin").write_bytes(big_data)
    _stat_cache_path(store.engine, v_at).unlink()
    assert _bytes_match_recipe(store.engine, big_entry.digest, v_at / "big.bin")
    assert store.status(v_at).is_clean
    (v_at / "big.bin").write_bytes(b"X" + big_data[1:])
    assert not _bytes_match_recipe(store.engine, big_entry.digest, v_at / "big.bin")
    assert store.status(v_at).modified == ("big.bin",)

    # Invalid chunk_threshold refused.
    with pytest.raises(FormatError) as exc_info:
        store.collect(work, chunk_threshold=0)
    assert exc_info.value.code == "invalid_policy"

    # Sparse view collect honors ignore rules and splices onto ViewMarker.root.
    sp_base = _put_tree(
        store.engine,
        [
            TreeEntry(KIND_BLOB, "keep.txt", 4, store.engine.put(b"keep")),
            TreeEntry(
                KIND_TREE,
                "src",
                0,
                _put_tree(
                    store.engine,
                    [TreeEntry(KIND_BLOB, "a.py", 1, store.engine.put(b"x"))],
                ),
            ),
        ],
    )
    sp_at = tmp_path / "sp"
    store.view(_to_digest(sp_base), sp_at, writable=True, paths=("src",))
    (sp_at / "src" / "temp.pyc").write_bytes(b"junk")
    (sp_at / "src" / "a.py").write_bytes(b"y")
    sp_tree = store.collect(sp_at, ignore=("*.pyc",))
    sp_map = _tree_map(store.engine, bytes.fromhex(sp_tree.digest().encoded))
    assert "keep.txt" in sp_map
    src_map = _tree_map(store.engine, cast(bytes, sp_map["src"].digest))
    assert set(src_map) == {"a.py"}
    store.close()


# 4. KIND_CONFLICT checkout, WIP allow_conflicts=True, and resolve_conflict().


def test_conflict_checkout_collect_wip_and_resolve(tmp_path: Path) -> None:
    store = Store.create(tmp_path / "store")
    eng = store.engine
    base_d = eng.put(b"base line\n")
    s1_d = eng.put(b"side one\n")
    s2_d = eng.put(b"side two\n")
    s3_d = eng.put(b"side three\n")
    bin1_d = eng.put(b"\x00\x01\x02")
    bin2_d = eng.put(b"\x00\x03\x04")
    sub_dir_d = _put_tree(eng, [TreeEntry(KIND_BLOB, "inner.txt", 2, eng.put(b"in"))])

    t_base = ConflictTerm(KIND_BLOB, size=10, digest=base_d)
    t_s1 = ConflictTerm(KIND_BLOB, size=9, digest=s1_d)
    t_s2 = ConflictTerm(KIND_BLOB, size=9, digest=s2_d)
    t_s3 = ConflictTerm(KIND_BLOB, size=11, digest=s3_d)
    t_bin1 = ConflictTerm(KIND_BLOB, size=3, digest=bin1_d)
    t_bin2 = ConflictTerm(KIND_BLOB, size=3, digest=bin2_d)
    t_sym = ConflictTerm(KIND_SYMLINK, target="note.txt")
    t_dir = ConflictTerm(KIND_TREE, size=0, digest=sub_dir_d)

    # 3-side rendering helper covers `======= side 2`.
    rendered_3 = _render_text_conflict(["base"], ["a", "b", "c"])
    assert b"======= side 2\n" in rendered_3
    assert b">>>>>>> side 3\n" in rendered_3

    # Build a tree exercising text w/ base, add/add w/o base, modify/delete blob,
    # modify/delete symlink, and binary modify/modify (Case C).
    conflict_root = _put_tree(
        eng,
        [
            TreeEntry(
                KIND_CONFLICT,
                "text.txt",
                removes=(t_base,),
                adds=_sorted_terms(t_s1, t_s2),
            ),
            TreeEntry(
                KIND_CONFLICT,
                "addadd.txt",
                removes=(),
                adds=_sorted_terms(t_s1, t_s3),
            ),
            TreeEntry(
                KIND_CONFLICT,
                "moddel.txt",
                removes=(t_base,),
                adds=(t_s1,),
            ),
            TreeEntry(
                KIND_CONFLICT,
                "symdel",
                removes=(t_base,),
                adds=(t_sym,),
            ),
            TreeEntry(
                KIND_CONFLICT,
                "bin.dat",
                removes=(t_base,),
                adds=_sorted_terms(t_bin1, t_bin2),
            ),
            TreeEntry(
                KIND_CONFLICT,
                "typecoll",
                removes=(t_base,),
                adds=_sorted_terms(t_s1, t_dir),
            ),
            TreeEntry(KIND_BLOB, "note.txt", 9, s1_d),
        ],
    )

    at = tmp_path / "conf_view"
    rec = store.view(_to_digest(conflict_root), at, writable=True)
    assert set(rec.conflicts) == {
        "addadd.txt",
        "bin.dat",
        "moddel.txt",
        "symdel",
        "text.txt",
        "typecoll",
    }

    # Case A: diff3 markers written with & without base.
    text_body = (at / "text.txt").read_text("utf-8")
    assert "<<<<<<< side 1" in text_body
    assert "||||||| base" in text_body
    assert "=======" in text_body
    assert ">>>>>>> side 2" in text_body

    addadd_body = (at / "addadd.txt").read_text("utf-8")
    assert "<<<<<<< side 1" in addadd_body
    assert "||||||| base" not in addadd_body
    assert ">>>>>>> side 2" in addadd_body

    # Case B: surviving entry materialised.
    assert (at / "moddel.txt").read_bytes() == b"side one\n"
    assert (at / "symdel").is_symlink()
    assert os.readlink(at / "symdel") == "note.txt"

    # Case C: no marker bytes written for binary or type collision.
    assert not (at / "bin.dat").exists()
    assert not (at / "typecoll").exists()

    st = store.status(at)
    assert st.conflicted == (
        "addadd.txt",
        "bin.dat",
        "moddel.txt",
        "symdel",
        "text.txt",
        "typecoll",
    )

    # collect(allow_conflicts=False) refuses with unresolved_conflict.
    with pytest.raises(FormatError) as exc_info:
        store.collect(at)
    assert exc_info.value.code == "unresolved_conflict"

    # collect(allow_conflicts=True) round-trips all conflicts back to KIND_CONFLICT!
    wip = store.collect(at, allow_conflicts=True)
    wip_map = _tree_map(eng, bytes.fromhex(wip.digest().encoded))
    for name in ("addadd.txt", "bin.dat", "moddel.txt", "symdel", "text.txt"):
        assert wip_map[name].kind == KIND_CONFLICT

    # Non-UTF-8 blob in add/add falls through to Case C cleanly.
    bad_utf8_d = eng.put(b"\xff\xfe\xfd")
    t_bad_utf8 = ConflictTerm(KIND_BLOB, size=3, digest=bad_utf8_d)
    bad_utf8_root = _put_tree(
        eng,
        [
            TreeEntry(
                KIND_CONFLICT,
                "latin.txt",
                removes=(t_base,),
                adds=_sorted_terms(t_s1, t_bad_utf8),
            )
        ],
    )
    bu_at = tmp_path / "bad_utf8_view"
    bu_rep = view(eng, bad_utf8_root, bu_at, writable=True, materialize_sides=True)
    assert bu_rep.conflicts["latin.txt"].marker_digest is None
    assert (bu_at / "latin.txt.conflict-1").is_file()
    assert (bu_at / "latin.txt.conflict-2").is_file()

    # Partial edit leaving conflict markers still counts as unresolved.
    (at / "text.txt").write_bytes(b"<<<<<<< side 1\nhi\n=======\nbye\n>>>>>>> side 2\n")
    assert _is_conflict_unresolved(eng, at, "text.txt", rec.conflicts["text.txt"])
    # Replacing symlink with a file resolves symlink conflict.
    (at / "symdel").unlink()
    (at / "symdel").write_bytes(b"regular")
    # Deleting moddel.txt resolves modify/delete conflict.
    (at / "moddel.txt").unlink()
    # Editing markers out of text.txt resolves it.
    (at / "text.txt").write_bytes(b"resolved text\n")

    st_after = store.status(at)
    assert "text.txt" in st_after.modified
    assert "symdel" in st_after.modified
    assert "moddel.txt" in st_after.removed
    assert "text.txt" not in st_after.conflicted
    assert "moddel.txt" not in st_after.conflicted

    # Collecting with allow_conflicts=True drops resolved paths from ViewMarker.
    store.collect(at, allow_conflicts=True)
    updated_marker = ViewMarker.decode((at / VIEW_MARKER_NAME).read_bytes())
    assert "text.txt" not in updated_marker.conflicts
    assert "moddel.txt" not in updated_marker.conflicts
    assert "symdel" not in updated_marker.conflicts
    assert "bin.dat" in updated_marker.conflicts

    # resolve_conflict() materialize_sides keeps conflict active and writes sidecars.
    rec_sides = store.resolve_conflict(at, "bin.dat", materialize_sides=True)
    assert "bin.dat" in rec_sides.conflicts
    assert (at / "bin.dat.conflict-1").is_file()
    assert (at / "bin.dat.conflict-2").is_file()

    # resolve_conflict() choices: int, base, delete, working.
    with pytest.raises(FormatError) as exc_info:
        store.resolve_conflict(at, "nonexistent", choice=0)
    assert exc_info.value.code == "invalid_path"
    with pytest.raises(FormatError) as exc_info:
        store.resolve_conflict(at, "bin.dat", choice=99)
    assert exc_info.value.code == "out_of_range"
    with pytest.raises(FormatError) as exc_info:
        store.resolve_conflict(at, "addadd.txt", choice="base")
    assert exc_info.value.code == "invalid_format"
    with pytest.raises(FormatError) as exc_info:
        store.resolve_conflict(at, "bin.dat", choice=cast(Any, "bogus"))
    assert exc_info.value.code == "unknown_kind"

    rec_bin = store.resolve_conflict(at, "bin.dat", choice=0)
    assert "bin.dat" not in rec_bin.conflicts
    assert (at / "bin.dat").is_file()

    rec_add = store.resolve_conflict(at, "addadd.txt", choice="working")
    assert "addadd.txt" not in rec_add.conflicts

    rec_type = store.resolve_conflict(
        at, "typecoll", choice=0 if rec.conflicts["typecoll"].adds[0] == t_dir else 1
    )
    assert "typecoll" not in rec_type.conflicts
    assert (at / "typecoll" / "inner.txt").read_bytes() == b"in"

    # Resolve with base and delete on a fresh read-only view (exercises unseal/re-seal).
    ro_at = tmp_path / "ro_conf"
    store.view(_to_digest(conflict_root), ro_at, writable=False)
    store.resolve_conflict(ro_at, "text.txt", choice="base")
    assert (ro_at / "text.txt").read_bytes() == b"base line\n"
    store.resolve_conflict(ro_at, "symdel", choice=0)
    assert (ro_at / "symdel").is_symlink()
    store.resolve_conflict(ro_at, "moddel.txt", choice="delete")
    assert not (ro_at / "moddel.txt").exists()
    if os.name == "posix":
        assert stat.S_IMODE(ro_at.stat().st_mode) == 0o555

    # Low-level resolve_conflict without ViewRecord file succeeds cleanly.
    orphan_at = tmp_path / "orphan_conf"
    orphan_rep = view(eng, bad_utf8_root, orphan_at, writable=True)
    _sync_view_record_conflicts(
        eng, ViewMarker.decode((orphan_at / VIEW_MARKER_NAME).read_bytes())
    )
    m_after = resolve_conflict(eng, orphan_at, "latin.txt", choice=0)
    assert m_after.view_id == orphan_rep.view_id
    assert not m_after.conflicts
    store.close()


# 5. Incremental update_view().


def test_update_view_delta_dirty_readonly_and_sparse(tmp_path: Path) -> None:
    store = Store.create(tmp_path / "store")
    eng = store.engine
    a1 = eng.put(b"alpha-1\n")
    a2 = eng.put(b"alpha-2\n")
    b1 = eng.put(b"beta-1\n")
    c1 = eng.put(b"gamma-1\n")
    d_sub1 = _put_tree(eng, [TreeEntry(KIND_BLOB, "sub.txt", 7, b1)])
    t1 = _put_tree(
        eng,
        [
            TreeEntry(KIND_BLOB, "keep.txt", 8, a1),
            TreeEntry(KIND_BLOB, "change.txt", 8, a1),
            TreeEntry(KIND_BLOB, "drop.txt", 8, c1),
            TreeEntry(KIND_TREE, "dir", 0, d_sub1),
            TreeEntry(KIND_SYMLINK, "oldlink", target="keep.txt"),
        ],
    )
    t_conflict = _put_tree(
        eng,
        [
            TreeEntry(KIND_BLOB, "keep.txt", 8, a1),
            TreeEntry(KIND_BLOB, "change.txt", 8, a2),
            TreeEntry(KIND_SYMLINK, "newlink", target="keep.txt"),
            TreeEntry(KIND_FIFO, "parked_fifo"),
            TreeEntry(
                KIND_CONFLICT,
                "cf.txt",
                removes=(ConflictTerm(KIND_BLOB, size=8, digest=a1),),
                adds=_sorted_terms(
                    ConflictTerm(KIND_BLOB, size=8, digest=a2),
                    ConflictTerm(KIND_BLOB, size=7, digest=b1),
                ),
            ),
        ],
    )

    at = tmp_path / "u_view"
    store.view(_to_digest(t1), at, writable=True)
    keep_ino_before = (at / "keep.txt").lstat().st_ino

    # Dirty path outside delta is allowed; dirty path inside delta refuses.
    (at / "untracked.txt").write_bytes(b"ok")
    (at / "change.txt").write_bytes(b"local edit")
    with pytest.raises(FormatError) as exc_info:
        store.update_view(at, _to_digest(t_conflict))
    assert exc_info.value.code == "dirty_view"

    # Force update applies only delta (keep.txt untouched with identical inode!).
    rec = store.update_view(at, _to_digest(t_conflict), force=True)
    assert (at / "keep.txt").lstat().st_ino == keep_ino_before
    assert (at / "change.txt").read_bytes() == b"alpha-2\n"
    assert not (at / "drop.txt").exists()
    assert not (at / "dir").exists()
    assert not (at / "oldlink").exists()
    assert (at / "newlink").is_symlink()
    assert "cf.txt" in rec.conflicts
    assert "parked_fifo" not in _tree_map(eng, t1)

    # Read-only view update unseals and re-seals cleanly on POSIX.
    ro_at = tmp_path / "u_ro"
    store.view(_to_digest(t1), ro_at, writable=False)
    ro_rec = store.update_view(ro_at, _to_digest(t_conflict))
    assert "cf.txt" in ro_rec.conflicts
    if os.name == "posix":
        assert stat.S_IMODE(ro_at.stat().st_mode) == 0o555

    # Sparse scope change (expand and shrink).
    sp_at = tmp_path / "u_sp"
    store.view(_to_digest(t1), sp_at, writable=True, paths=("dir",))
    assert (sp_at / "dir" / "sub.txt").is_file()
    assert not (sp_at / "keep.txt").exists()
    store.update_view(sp_at, _to_digest(t1), paths=("dir", "keep.txt"))
    assert (sp_at / "keep.txt").is_file()
    store.update_view(sp_at, _to_digest(t1), paths=("keep.txt",))
    assert not (sp_at / "dir").exists()
    assert (sp_at / "keep.txt").is_file()

    # Low-level update_view with missing record still returns valid report.
    lv_at = tmp_path / "u_lv"
    view(eng, t1, lv_at, writable=True)
    lv_rep = update_view(eng, lv_at, t_conflict)
    assert "cf.txt" in lv_rep.conflicts
    store.close()


# 6. merge_versions() (linear, diamond, disjoint, criss-cross) and missing_objects().


def test_merge_versions_and_missing_objects_conflict_traversal(tmp_path: Path) -> None:
    store = Store.create(tmp_path / "store", namespaces=[Namespace("main")])
    eng = store.engine

    b_base = eng.put(b"line1\nline2\nline3\n")
    b_o = eng.put(b"OURS1\nline2\nline3\n")
    b_t = eng.put(b"line1\nline2\nTHEIRS3\n")
    b_conflict = eng.put(b"CONFLICT1\nline2\nline3\n")

    t_base = _put_tree(eng, [TreeEntry(KIND_BLOB, "f.txt", 18, b_base)])
    t_o = _put_tree(eng, [TreeEntry(KIND_BLOB, "f.txt", 18, b_o)])
    t_t = _put_tree(eng, [TreeEntry(KIND_BLOB, "f.txt", 20, b_t)])
    t_c = _put_tree(eng, [TreeEntry(KIND_BLOB, "f.txt", 22, b_conflict)])

    # Linear / fast-forward.
    v_base = _make_version(eng, t_base)
    v_o = _make_version(eng, t_o, parents=(v_base,))
    res_ff = store.merge_versions(_to_digest(v_base), _to_digest(v_o))
    assert not res_ff.conflicts
    assert res_ff.tree == _to_digest(t_o)

    # Diamond merge with clean diff3 auto-merge.
    v_t = _make_version(eng, t_t, parents=(v_base,))
    res_dia = store.merge_versions(_to_digest(v_o), _to_digest(v_t))
    assert not res_dia.conflicts
    dia_map = _tree_map(eng, bytes.fromhex(res_dia.tree.encoded))
    assert eng.get(cast(bytes, dia_map["f.txt"].digest)) == b"OURS1\nline2\nTHEIRS3\n"

    # Disjoint histories (0 LCAs).
    t_x = _put_tree(eng, [TreeEntry(KIND_BLOB, "x.txt", 1, eng.put(b"x"))])
    t_y = _put_tree(eng, [TreeEntry(KIND_BLOB, "y.txt", 1, eng.put(b"y"))])
    v_x = _make_version(eng, t_x)
    v_y = _make_version(eng, t_y)
    res_dis = store.merge_versions(_to_digest(v_x), _to_digest(v_y))
    assert not res_dis.conflicts
    assert set(_tree_map(eng, bytes.fromhex(res_dis.tree.encoded))) == {
        "x.txt",
        "y.txt",
    }

    # Criss-cross merge (2 LCAs folded into virtual base tree).
    v_l1 = _make_version(eng, t_o, parents=(v_base,))
    v_l2 = _make_version(eng, t_t, parents=(v_base,))
    v_top1 = _make_version(eng, t_c, parents=(v_l1, v_l2))
    v_top2 = _make_version(eng, t_t, parents=(v_l2, v_l1))
    res_cc = store.merge_versions(_to_digest(v_top1), _to_digest(v_top2))
    assert res_cc.kind in (KIND_TREE, KIND_LARGE_DIR)

    # missing_objects traverses KIND_CONFLICT removes and adds.
    d_rem = eng.put(b"removed-term")
    d_add1 = eng.put(b"added-term-1")
    d_add2 = eng.put(b"added-term-2")
    cf_tree = _put_tree(
        eng,
        [
            TreeEntry(
                KIND_CONFLICT,
                "item",
                removes=(ConflictTerm(KIND_BLOB, size=12, digest=d_rem),),
                adds=_sorted_terms(
                    ConflictTerm(KIND_BLOB, size=12, digest=d_add1),
                    ConflictTerm(KIND_BLOB, size=12, digest=d_add2),
                ),
            )
        ],
    )
    missing = set(store.missing_objects([_to_digest(cf_tree)]))
    assert _to_digest(d_rem) in missing
    assert _to_digest(d_add1) in missing
    assert _to_digest(d_add2) in missing
    store.close()


def test_phase3_remaining_edge_branches(tmp_path: Path) -> None:
    store = Store.create(tmp_path / "store")
    eng = store.engine
    b_txt = eng.put(b"hello\n")
    b_alt = eng.put(b"world\n")
    b_bin = eng.put(b"\xff\xfe\xfd")

    # Escaped lookup/compute helpers & missing parent directory.
    esc_root = tmp_path / "esc_dir"
    esc_root.mkdir()
    (esc_root / "a%3Ab").write_bytes(b"x")
    assert (
        _find_disk_path_for_logical(esc_root, "no_dir/file", profile="portable") is None
    )
    assert (
        _find_disk_path_for_logical(esc_root, "a:b/child", profile="portable") is None
    )
    assert _find_disk_path_for_logical(esc_root, "a:b", profile="portable") == (
        esc_root / "a%3Ab"
    )
    assert _find_disk_path_for_logical(esc_root, "missing", profile="portable") is None
    assert (
        _find_disk_path_for_logical(esc_root, "missing", profile="permissive") is None
    )
    assert _compute_disk_path_for_logical(esc_root, "a:b", profile="portable") == (
        esc_root / "a%3Ab"
    )
    assert _compute_disk_path_for_logical(esc_root, "c:d", profile="portable") == (
        esc_root / "c%3Ad"
    )
    assert _compute_disk_path_for_logical(esc_root, "x/y", profile="permissive") == (
        esc_root / "x" / "y"
    )
    assert _compute_disk_path_for_logical(esc_root, "no/dir/z", profile="portable") == (
        esc_root / "no" / "dir" / "z"
    )

    # _prune_empty_dirs stops when parent still holds a sibling file.
    prune_root = _put_tree(
        eng,
        [
            TreeEntry(
                KIND_TREE,
                "grp",
                0,
                _put_tree(
                    eng,
                    [
                        TreeEntry(KIND_BLOB, "keep.txt", 6, b_txt),
                        TreeEntry(KIND_BLOB, "gone.txt", 6, b_alt),
                    ],
                ),
            )
        ],
    )
    prune_after = _put_tree(
        eng,
        [
            TreeEntry(
                KIND_TREE,
                "grp",
                0,
                _put_tree(eng, [TreeEntry(KIND_BLOB, "keep.txt", 6, b_txt)]),
            )
        ],
    )
    p_at = tmp_path / "p_view"
    store.view(_to_digest(prune_root), p_at, writable=True)
    store.update_view(p_at, _to_digest(prune_after))
    assert (p_at / "grp" / "keep.txt").is_file()
    assert not (p_at / "grp" / "gone.txt").exists()

    # Non-UTF-8 base blob falls through to Case C, and nested dir + symlink in conflict.
    nested_sub = _put_tree(eng, [TreeEntry(KIND_BLOB, "deep.txt", 6, b_txt)])
    complex_dir = _put_tree(
        eng,
        [
            TreeEntry(KIND_TREE, "nested", 0, nested_sub),
            TreeEntry(KIND_SYMLINK, "ln", target="nested/deep.txt"),
            TreeEntry(KIND_FIFO, "parked_in_dir"),
        ],
    )
    t_txt = ConflictTerm(KIND_BLOB, size=6, digest=b_txt)
    t_alt = ConflictTerm(KIND_BLOB, size=6, digest=b_alt)
    t_bin = ConflictTerm(KIND_BLOB, size=3, digest=b_bin)
    t_sym = ConflictTerm(KIND_SYMLINK, target="a.txt")
    t_cdir = ConflictTerm(KIND_TREE, size=0, digest=complex_dir)

    edge_cf_sub = _put_tree(
        eng,
        [
            TreeEntry(
                KIND_CONFLICT,
                "binbase.txt",
                removes=(t_bin,),
                adds=_sorted_terms(t_txt, t_alt),
            ),
            TreeEntry(
                KIND_CONFLICT,
                "dirsym",
                removes=(t_sym,),
                adds=_sorted_terms(t_txt, t_cdir),
            ),
            TreeEntry(KIND_BLOB, "a.txt", 6, b_txt),
        ],
    )
    edge_root = _put_tree(eng, [TreeEntry(KIND_TREE, "sub", 0, edge_cf_sub)])

    # Sparse ancestor dir with unresolved conflict + ignored sibling.
    sp_at = tmp_path / "edge_sp"
    sp_rec = store.view(
        _to_digest(edge_root),
        sp_at,
        writable=True,
        paths=("sub/a.txt", "sub/binbase.txt", "sub/dirsym"),
    )
    (sp_at / "sub" / "skip.tmp").write_bytes(b"tmp")
    wip_sp = store.collect(sp_at, ignore=("*.tmp",), allow_conflicts=True)
    sp_sub = _tree_map(eng, bytes.fromhex(wip_sp.digest().encoded))["sub"]
    assert sp_sub.digest is not None
    sub_entries = _tree_map(eng, sp_sub.digest)
    assert sub_entries["binbase.txt"].kind == KIND_CONFLICT
    assert "skip.tmp" not in sub_entries

    # Status when regular file is replaced by a directory on disk.
    (sp_at / "sub" / "a.txt").unlink()
    (sp_at / "sub" / "a.txt").mkdir()
    assert "sub/a.txt" in store.status(sp_at).modified

    # Directory occupying a conflict path counts as resolved.
    (sp_at / "sub" / "binbase.txt").mkdir()
    assert not _is_conflict_unresolved(
        eng, sp_at, "sub/binbase.txt", sp_rec.conflicts["sub/binbase.txt"]
    )
    # _materialize_conflict_sidecars skips non-blob terms (KIND_TREE).
    store.resolve_conflict(sp_at, "sub/dirsym", materialize_sides=True)
    # _materialize_term skips non-materialisable marker kinds cleanly.
    _materialize_term(
        eng,
        sp_at,
        ConflictTerm(KIND_FIFO),
        sp_at / "noop",
        writable=True,
        profile="portable",
    )
    # Resolve removes the directory cleanly via _remove_dest.
    dir_idx = 0 if sp_rec.conflicts["sub/dirsym"].adds[0] == t_cdir else 1
    store.resolve_conflict(sp_at, "sub/dirsym", choice=dir_idx)
    deep_txt = sp_at / "sub" / "dirsym" / "nested" / "deep.txt"
    assert deep_txt.read_bytes() == b"hello\n"
    assert (sp_at / "sub" / "dirsym" / "ln").is_symlink()

    # Corrupt index/views/<id>.cbor handled gracefully in _sync_view_record_conflicts.
    rec_file = store._view_record_path(sp_rec.id)
    rec_file.write_bytes(b"\xff\xff")
    _sync_view_record_conflicts(
        eng, ViewMarker.decode((sp_at / VIEW_MARKER_NAME).read_bytes())
    )
    # Store.resolve_conflict falls back cleanly when ViewRecord file is absent.
    rec_file.unlink()
    fallback_rec = store.resolve_conflict(sp_at, "sub/binbase.txt", choice=0)
    assert fallback_rec.id == sp_rec.id
    assert "sub/binbase.txt" not in fallback_rec.conflicts

    # Symlink base resolution clears stat cache.
    sym_root = _put_tree(
        eng,
        [
            TreeEntry(KIND_BLOB, "a.txt", 6, b_txt),
            TreeEntry(
                KIND_CONFLICT,
                "sbase",
                removes=(t_sym,),
                adds=_sorted_terms(t_txt, t_alt),
            ),
        ],
    )
    sym_at = tmp_path / "sym_base"
    store.view(_to_digest(sym_root), sym_at, writable=True)
    store.resolve_conflict(sym_at, "sbase", choice="base")
    assert (sym_at / "sbase").is_symlink()

    # Symlink conflict replaced with different target resolves cleanly.
    sym_cf = ViewConflict(removes=(t_txt,), adds=(t_sym,))
    wrong_sym = tmp_path / "wrong_sym"
    os.symlink("other.txt", wrong_sym)
    assert not _is_conflict_unresolved(eng, tmp_path, "wrong_sym", sym_cf)
    # Non-symlink conflict replaced by a symlink resolves cleanly.
    blob_cf = ViewConflict(removes=(t_txt,), adds=(t_alt,))
    assert not _is_conflict_unresolved(eng, tmp_path, "wrong_sym", blob_cf)
    # _bytes_match_recipe returns False for a non-SRR1 structured object (SRT1).
    assert not _bytes_match_recipe(eng, edge_root, sym_at / "a.txt")
    # Also exercise midx=None branch in _bytes_match_recipe.
    saved_midx = eng._midx
    eng._midx = None
    assert not _bytes_match_recipe(eng, edge_root, sym_at / "a.txt")
    eng._midx = saved_midx

    # update_view removes an absent Case C conflict cleanly (disk_p is None).
    bin_cf_tree = _put_tree(
        eng,
        [
            TreeEntry(
                KIND_CONFLICT,
                "absent.bin",
                removes=(t_txt,),
                adds=_sorted_terms(
                    t_bin,
                    ConflictTerm(KIND_BLOB, size=3, digest=eng.put(b"\x00\x01\x02")),
                ),
            )
        ],
    )
    empty_t = _put_tree(eng, [])
    abs_at = tmp_path / "abs_cf"
    store.view(_to_digest(bin_cf_tree), abs_at, writable=True)
    store.update_view(abs_at, _to_digest(empty_t), force=True)
    assert not (abs_at / "absent.bin").exists()

    # collect() ignores .strongroom-view markers belonging to another store.
    other = Store.create(tmp_path / "other_store")
    other.collect(sym_at)
    other.close()
    store.close()
