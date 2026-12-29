"""Tests for Phase 5 staged views, `%XX` escaping, stat cache, and annotations."""

from __future__ import annotations

import os
import stat
from pathlib import Path

import pytest

from livery.strongroom import _rungs
from livery.strongroom._errors import FormatError
from livery.strongroom._formats._annotation import Annotation, AnnotationRule
from livery.strongroom._formats._escape import escape_name
from livery.strongroom._formats._tree import (
    KIND_BLOB,
    KIND_EXECUTABLE,
    KIND_FIFO,
    KIND_SYMLINK,
    KIND_TREE,
    TreeEntry,
)
from livery.strongroom._objects import (
    KIND_HINT_STRUCTURED,
    ObjectEngine,
    detect_kind_hint,
)
from livery.strongroom._prolly_map import EngineBlockStore, write_directory
from livery.strongroom._views import (
    VIEW_MARKER_NAME,
    _stat_cache_path,
    check_required_annotations,
    collect,
    drop_view,
    path,
    prefetch,
    shed,
    view,
)

# 1. Refusals first.


def test_view_and_annotation_refusals(tmp_path: Path) -> None:
    eng = ObjectEngine.create(tmp_path / "store")
    adapter = EngineBlockStore(eng)
    blob_d = eng.put(b"hello")
    _, tree_d = write_directory(adapter, [TreeEntry(KIND_BLOB, "a.txt", 5, blob_d)])
    eng.seal()

    # Existing destination refused.
    existing = tmp_path / "exists"
    existing.mkdir()
    with pytest.raises(FormatError) as exc_info:
        view(eng, tree_d, existing)
    assert exc_info.value.code == "view_exists"
    assert str(exc_info.value)

    # Chained symlink escape refused before renaming into place.
    _, escape_tree = write_directory(
        adapter,
        [
            TreeEntry(KIND_SYMLINK, "hop1", target=".."),
            TreeEntry(KIND_SYMLINK, "hop2", target="hop1/secret"),
        ],
    )
    escaped_dest = tmp_path / "esc"
    with pytest.raises(FormatError) as exc_info:
        view(eng, escape_tree, escaped_dest)
    assert exc_info.value.code == "symlink_escape"
    assert str(exc_info.value)
    assert not escaped_dest.exists()

    # drop_view refuses missing marker or mismatched view_id.
    with pytest.raises(FormatError) as exc_info:
        drop_view(existing, "v1")
    assert exc_info.value.code == "view_missing"
    assert str(exc_info.value)
    report = view(eng, tree_d, tmp_path / "v_ok", writable=True)
    with pytest.raises(FormatError) as exc_info:
        drop_view(tmp_path / "v_ok", "wrong-id")
    assert exc_info.value.code == "view_mismatch"
    assert str(exc_info.value)
    assert (tmp_path / "v_ok").is_dir()
    drop_view(tmp_path / "v_ok", report.view_id)
    assert not (tmp_path / "v_ok").exists()

    # collect refuses non-directory.
    with pytest.raises(FormatError) as exc_info:
        collect(eng, tmp_path / "missing-dir")
    assert exc_info.value.code == "invalid_path"
    assert str(exc_info.value)

    # Annotation refusals: wrong target or missing required key.
    bad_ann = Annotation(bytes(32), (AnnotationRule("", {"license": "MIT"}),))
    with pytest.raises(FormatError) as exc_info:
        check_required_annotations(eng, tree_d, bad_ann, ("license",))
    assert exc_info.value.code == "invalid_digest"
    assert str(exc_info.value)
    partial_ann = Annotation(tree_d, (AnnotationRule("", {"license": "MIT"}),))
    check_required_annotations(eng, tree_d, partial_ann, ("license",))
    with pytest.raises(FormatError) as exc_info:
        check_required_annotations(eng, tree_d, partial_ann, ("license", "origin"))
    assert exc_info.value.code == "missing_annotation"
    assert str(exc_info.value)
    check_required_annotations(eng, tree_d, partial_ann, ())
    eng.close()


# 2. View -> collect round-trip with %XX escaping, read-only sealing, and stat cache.


def test_view_collect_escape_stat_cache_and_prefetch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    eng = ObjectEngine.create(tmp_path / "store")
    adapter = EngineBlockStore(eng)
    b1 = eng.put(b"print('hi')\n")
    b2 = eng.put(b"#!/bin/sh\necho ok\n")
    b3 = eng.put(b"weird name content")
    b_long = eng.put(b"long")
    long_name = "a" * 240 + ".txt"
    _, root_d = write_directory(
        adapter,
        [
            TreeEntry(KIND_BLOB, "README.md", 12, b1),
            TreeEntry(KIND_BLOB, "readme.md", 12, b1),
            TreeEntry(KIND_EXECUTABLE, "run.sh", 18, b2),
            TreeEntry(KIND_BLOB, "a:b*c", 18, b3),
            TreeEntry(KIND_BLOB, long_name, 4, b_long),
            TreeEntry(KIND_SYMLINK, "link.md", target="README.md"),
            TreeEntry(KIND_FIFO, "pipe"),
        ],
    )
    eng.seal()

    # Read-only view seals POSIX dirs to 0o555, reports escaped/parked/over_limit.
    ro_dest = tmp_path / "ro"
    ro_rep = view(eng, root_d, ro_dest, writable=False)
    assert ro_rep.parked == ("pipe",)
    assert len(ro_rep.over_limit) == 1
    assert ro_rep.escaped["a:b*c"] == escape_name("a:b*c")
    assert (ro_dest / VIEW_MARKER_NAME).is_file()
    if os.name == "posix":
        assert stat.S_IMODE(ro_dest.stat().st_mode) == 0o555
    drop_view(ro_dest, ro_rep.view_id)
    assert not ro_dest.exists()

    # Writable view -> collect round-trip restores escaped names and hits stat cache.
    rw_dest = tmp_path / "rw"
    rw_rep = view(eng, root_d, rw_dest, writable=True)
    _, collected_1 = collect(eng, rw_dest)
    put_calls: list[int] = []
    real_put = eng.put

    def tracking_put(data: bytes, **kwargs: object) -> bytes:
        if detect_kind_hint(data) != KIND_HINT_STRUCTURED:
            put_calls.append(len(data))
        return real_put(data)

    monkeypatch.setattr(eng, "put", tracking_put)
    _, collected_2 = collect(eng, rw_dest)
    assert collected_1 == collected_2
    assert put_calls == []  # Stat cache hit on every unchanged file!
    drop_view(rw_dest, rw_rep.view_id)

    # prefetch reads only structured nodes (never leaf blobs).
    reads: list[bytes] = []
    real_get = eng.get

    def tracking_get(digest: bytes) -> bytes:
        reads.append(digest)
        return real_get(digest)

    monkeypatch.setattr(eng, "get", tracking_get)
    visited = prefetch(eng, collected_1)
    assert visited == 1
    assert b1 not in reads
    assert b2 not in reads

    # shed removes a loose file and returns False if absent.
    big = b"shed-me-" * 100
    eng_s = ObjectEngine.create(tmp_path / "s2")
    big_d = eng_s.put(b"small")
    assert shed(eng_s, big_d) is False
    loose_eng = ObjectEngine.create(
        tmp_path / "s3",
        policy=eng_s.policy.__class__(pack_threshold=16),
    )
    ld = loose_eng.put(big)
    assert shed(loose_eng, ld) is True
    assert shed(loose_eng, ld) is False
    loose_eng.close()
    eng_s.close()
    eng.close()


def test_hardlink_mode_isolation_path_nested_and_cache_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    eng = ObjectEngine.create(tmp_path / "store")
    adapter = EngineBlockStore(eng)
    shared_bytes = b"#!/bin/sh\necho shared\n"
    shared_d = eng.put(shared_bytes)
    loose_eng = ObjectEngine.create(
        tmp_path / "loose",
        policy=eng.policy.__class__(pack_threshold=8),
    )
    loose_d = loose_eng.put(shared_bytes)
    loose_adapter = EngineBlockStore(loose_eng)
    eng.seal()

    # path() extracts packed blobs into index/extracted/ and returns loose paths.
    packed_path = path(eng, shared_d)
    assert packed_path.read_bytes() == shared_bytes
    assert packed_path.parent.name == "extracted"
    packed_exec = path(eng, shared_d, executable=True)
    assert packed_exec != packed_path
    assert packed_exec.read_bytes() == shared_bytes
    assert path(loose_eng, loose_d) == loose_eng._loose_path(loose_d)

    # Force hardlink/copy fallback to prove sibling mode bits never clobber each other.
    def no_clone(src: Path, dest: Path) -> None:
        raise _rungs.RungUnavailable("clone disabled")

    monkeypatch.setattr(_rungs, "CLONE", no_clone)

    _, sub_d = write_directory(
        adapter,
        [
            TreeEntry(KIND_BLOB, "data.txt", len(shared_bytes), shared_d),
            TreeEntry(KIND_EXECUTABLE, "run.sh", len(shared_bytes), shared_d),
        ],
    )
    _, root_d = write_directory(adapter, [TreeEntry(KIND_TREE, "sub", 0, sub_d)])
    eng.seal()

    ro_dest = tmp_path / "ro_packed"
    rep = view(eng, root_d, ro_dest, writable=False)
    if os.name == "posix":
        assert stat.S_IMODE((ro_dest / "sub" / "data.txt").stat().st_mode) == 0o444
        assert stat.S_IMODE((ro_dest / "sub" / "run.sh").stat().st_mode) == 0o555
        assert stat.S_IMODE(packed_path.stat().st_mode) == 0o444
        assert stat.S_IMODE(packed_exec.stat().st_mode) == 0o555

    # Nested prefetch and annotation check walk subdirectories.
    assert prefetch(eng, root_d) == 2
    ann = Annotation(root_d, (AnnotationRule("", {"license": "MIT"}),))
    check_required_annotations(eng, root_d, ann, ("license",))

    # Same digest in loose store keeps loose object mode unmutated.
    _, loose_root = write_directory(
        loose_adapter,
        [
            TreeEntry(KIND_BLOB, "data.txt", len(shared_bytes), loose_d),
            TreeEntry(KIND_EXECUTABLE, "run.sh", len(shared_bytes), loose_d),
        ],
    )
    loose_dest = tmp_path / "ro_loose"
    loose_rep = view(loose_eng, loose_root, loose_dest, writable=False)
    if os.name == "posix":
        assert stat.S_IMODE((loose_dest / "data.txt").stat().st_mode) == 0o444
        assert stat.S_IMODE((loose_dest / "run.sh").stat().st_mode) == 0o555
        assert (
            stat.S_IMODE(loose_eng._loose_path(loose_d).stat().st_mode) & 0o111
        ) == 0

    # Corrupt and non-dict stat cache files are ignored cleanly.
    rw_dest = tmp_path / "rw_perm"
    rw_rep = view(eng, root_d, rw_dest, writable=True, profile="permissive")
    cache_file = _stat_cache_path(eng, rw_dest)
    cache_file.parent.mkdir(parents=True, exist_ok=True)
    cache_file.write_bytes(b"\xff\xff")
    _, c1 = collect(eng, rw_dest, profile="permissive")
    cache_file.write_bytes(b"\x81\x01")  # CBOR array [1], not a dict
    _, c2 = collect(eng, rw_dest, profile="permissive")
    assert c1 == c2
    if os.name == "posix":
        assert c1 == root_d

    drop_view(ro_dest, rep.view_id)
    drop_view(loose_dest, loose_rep.view_id)
    drop_view(rw_dest, rw_rep.view_id)
    loose_eng.close()
    eng.close()
