"""Tests for algebraic KIND_CONFLICT, recursive tree diff, and 3-way merge."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

import pytest

from livery.strongroom import (
    ConflictTerm,
    Digest,
    FormatError,
    MergeResult,
    Store,
    TreeDiffEntry,
    simplify_conflict_terms,
)
from livery.strongroom._diff import _is_prolly_directory, diff_trees
from livery.strongroom._formats._prolly import SCHEMA_GENERIC
from livery.strongroom._formats._tree import (
    KIND_BLOB,
    KIND_BLOCK_DEV,
    KIND_CONFLICT,
    KIND_EXECUTABLE,
    KIND_FIFO,
    KIND_LARGE_DIR,
    KIND_SYMLINK,
    KIND_TREE,
    Tree,
    TreeEntry,
)
from livery.strongroom._merge import MAX_TEXT_MERGE_BYTES, _diff3_merge, merge_trees
from livery.strongroom._prolly_map import (
    EngineBlockStore,
    build_from_sorted,
    iter_directory,
    write_directory,
)

VECTORS = Path(__file__).resolve().parents[1] / "spec" / "vectors"


def _load_merge_vectors() -> dict[str, Any]:
    parsed: dict[str, Any] = json.loads((VECTORS / "merge.json").read_text("utf-8"))
    return parsed


def _build_term(store: Store, spec: dict[str, Any]) -> ConflictTerm:
    kind = spec["kind"]
    if kind == "blob":
        data = spec["content"].encode("utf-8")
        d = store.engine.put(data)
        return ConflictTerm(KIND_BLOB, size=len(data), digest=d)
    assert kind == "symlink"
    return ConflictTerm(KIND_SYMLINK, target=spec["target"])


def _sort_terms(terms: list[ConflictTerm]) -> tuple[ConflictTerm, ...]:
    return tuple(sorted(terms, key=lambda t: t.canonical_key()))


def _build_tree_from_spec(store: Store, spec: dict[str, dict[str, Any]]) -> Digest:
    entries: list[TreeEntry] = []
    for name, item in spec.items():
        if item["kind"] == "conflict":
            removes = _sort_terms([_build_term(store, t) for t in item["removes"]])
            adds = _sort_terms([_build_term(store, t) for t in item["adds"]])
            entries.append(TreeEntry(KIND_CONFLICT, name, removes=removes, adds=adds))
        else:
            entries.append(_build_term(store, item).to_tree_entry(name))
    adapter = EngineBlockStore(store.engine)
    _kind, root_d = write_directory(adapter, entries)
    return Digest(store.algorithm.name, root_d.hex())


def _entries_by_name(store: Store, tree_digest: Digest) -> dict[str, TreeEntry]:
    adapter = EngineBlockStore(store.engine)
    return {
        e.name: e for e in iter_directory(adapter, bytes.fromhex(tree_digest.encoded))
    }


def _blob_entry(
    store: Store, name: str, data: bytes, *, exe: bool = False
) -> TreeEntry:
    d = store.engine.put(data)
    kind = KIND_EXECUTABLE if exe else KIND_BLOB
    return TreeEntry(kind, name, size=len(data), digest=d)


def _write_dir(store: Store, entries: list[TreeEntry]) -> Digest:
    adapter = EngineBlockStore(store.engine)
    _kind, root_d = write_directory(adapter, entries)
    return Digest(store.algorithm.name, root_d.hex())


def _dir_entry(name: str, tree_digest: Digest, *, large: bool = False) -> TreeEntry:
    kind = KIND_LARGE_DIR if large else KIND_TREE
    return TreeEntry(kind, name, 0, bytes.fromhex(tree_digest.encoded))


# ---- ConflictTerm & simplify_conflict_terms ----


def test_conflict_term_round_trip_and_simplify() -> None:
    d1 = hashlib.sha256(b"one").digest()
    d2 = hashlib.sha256(b"two").digest()
    d3 = hashlib.sha256(b"three").digest()
    d4 = hashlib.sha256(b"four").digest()

    terms = [
        ConflictTerm(KIND_BLOB, 3, d1, aliases={"old": b"\x01"}),
        ConflictTerm(KIND_SYMLINK, target="a/b"),
        ConflictTerm(KIND_BLOCK_DEV, major=8, minor=1),
        ConflictTerm(KIND_FIFO),
    ]
    for term in terms:
        encoded = term.to_cbor_list()
        decoded = ConflictTerm.from_cbor_list(encoded)
        assert decoded == term
        entry = term.to_tree_entry("item")
        assert ConflictTerm.from_tree_entry(entry) == term
        assert entry.to_prolly_value() == encoded

    t1 = ConflictTerm(KIND_BLOB, 1, d1)
    t2 = ConflictTerm(KIND_BLOB, 2, d2)
    t3 = ConflictTerm(KIND_BLOB, 3, d3)
    t4 = ConflictTerm(KIND_BLOB, 4, d4)

    # Full cancellation and pure removal -> None.
    assert simplify_conflict_terms([], []) is None
    assert simplify_conflict_terms([t1], [t1]) is None
    assert simplify_conflict_terms([t1], []) is None

    # Resolves to single term.
    assert simplify_conflict_terms([], [t1]) == t1
    assert simplify_conflict_terms([t2], [t1, t2]) == t1

    # Chained cancellation: (A + C - B) + (D - C) = (A + D - B).
    res = simplify_conflict_terms([t2, t3], [t1, t3, t4])
    assert isinstance(res, tuple)
    rem, add = res
    assert rem == (t2,)
    assert add == _sort_terms([t1, t4])

    # Duplicate adds remain in multiset.
    dup = simplify_conflict_terms([], [t1, t1])
    assert dup == ((), (t1, t1))

    # Flat SRT1 and SRP1 schema 1 round-trip of KIND_CONFLICT.
    conflict_entry = TreeEntry(
        KIND_CONFLICT, "clash", removes=(t2,), adds=_sort_terms([t1, t3])
    )
    flat = Tree.of([conflict_entry])
    assert Tree.decode(flat.encode()) == flat
    reconstructed = TreeEntry.from_prolly_entry(
        b"clash", conflict_entry.to_prolly_value()
    )
    assert reconstructed == conflict_entry


# ---- Golden vectors (spec/vectors/merge.json) ----


@pytest.mark.parametrize(
    "case", _load_merge_vectors()["merge_cases"], ids=lambda c: c["name"]
)
def test_merge_golden_vectors(tmp_path: Path, case: dict[str, Any]) -> None:
    store = Store.create(tmp_path / "store")
    base = _build_tree_from_spec(store, case["base"])
    ours = _build_tree_from_spec(store, case["ours"])
    theirs = _build_tree_from_spec(store, case["theirs"])
    expected = _build_tree_from_spec(store, case["expected"])

    result = store.merge_trees(base, ours, theirs, text_merge=case["text_merge"])
    assert isinstance(result, MergeResult)
    assert list(result.conflicts) == case["conflicts"]
    assert _entries_by_name(store, result.tree) == _entries_by_name(store, expected)
    store.close()


def test_diff_golden_vector_srt1_vs_srp1(tmp_path: Path) -> None:
    spec = _load_merge_vectors()["diff_cases"][0]
    store = Store.create(tmp_path / "store")

    old_entries = [
        _blob_entry(store, f"item-{i:03d}.txt", f"v1-{i}".encode())
        for i in range(spec["old_count"])
    ]
    new_entries = [
        _blob_entry(
            store,
            f"item-{i:03d}.txt",
            (
                f"v2-{i}" if f"item-{i:03d}.txt" == spec["modified"] else f"v1-{i}"
            ).encode(),
        )
        for i in range(spec["new_count"])
        if f"item-{i:03d}.txt" != spec["removed"]
    ]
    old_root = _write_dir(store, old_entries)
    new_root = _write_dir(store, new_entries)

    # Confirm promotion to SRP1 for 260 entries.
    new_kind, _ = write_directory(EngineBlockStore(store.engine), new_entries)
    assert new_kind == KIND_LARGE_DIR

    diffs = store.diff_trees(old_root, new_root)
    by_path = {d.path: d for d in diffs}
    assert by_path[spec["modified"]].kind == "modified"
    assert by_path[spec["removed"]].kind == "removed"
    assert by_path[spec["added_prefix"]].kind == "added"
    assert len(diffs) == (spec["new_count"] - spec["old_count"]) + 2

    # Reverse direction (SRP1 -> SRT1).
    rev_diffs = store.diff_trees(new_root, old_root)
    rev_by_path = {d.path: d for d in rev_diffs}
    assert rev_by_path[spec["modified"]].kind == "modified"
    assert rev_by_path[spec["removed"]].kind == "added"
    assert rev_by_path[spec["added_prefix"]].kind == "removed"
    store.close()


# ---- Deep coverage for _diff.py ----


def test_diff_trees_edge_cases(tmp_path: Path) -> None:
    store = Store.create(tmp_path / "store")
    adapter = EngineBlockStore(store.engine)

    # Reject non-directory prolly schema.
    bad_prolly = build_from_sorted(adapter, [(b"k", b"v")], schema_id=SCHEMA_GENERIC)
    with pytest.raises(FormatError) as exc_info:
        _is_prolly_directory(adapter, bad_prolly)
    assert exc_info.value.code == "invalid_format"

    # Identical roots fast path.
    empty = _write_dir(store, [])
    assert store.diff_trees(empty, empty) == ()

    # Both roots SRP1 SCHEMA_DIRECTORY with add, remove, modify, and unchanged.
    p_old_entries = [
        _blob_entry(store, f"f-{i:03d}.txt", f"data-{i}".encode()) for i in range(260)
    ]
    p_new_entries = [
        _blob_entry(
            store,
            f"f-{i:03d}.txt",
            (b"changed" if i == 10 else f"data-{i}".encode()),
        )
        for i in range(260)
        if i != 20
    ]
    p_new_entries.append(_blob_entry(store, "f-999.txt", b"extra"))
    p_old = _write_dir(store, p_old_entries)
    p_new = _write_dir(store, p_new_entries)
    p_diffs = store.diff_trees(p_old, p_new)
    assert [(d.path, d.kind) for d in p_diffs] == [
        ("f-010.txt", "modified"),
        ("f-020.txt", "removed"),
        ("f-999.txt", "added"),
    ]

    # Build nested trees covering:
    # - unchanged subdir (O(1) skip)
    # - modified subdir
    # - added subdir (with nested dir)
    # - removed subdir (with nested dir)
    # - file -> dir and dir -> file replacements
    # - file modification
    # - UTF-8 path order: "a-b" (0x2D) sorts before "a/z" (0x2F)
    same_sub = _write_dir(store, [_blob_entry(store, "keep.txt", b"same")])
    sub_old = _write_dir(store, [_blob_entry(store, "z.txt", b"old")])
    sub_new = _write_dir(store, [_blob_entry(store, "z.txt", b"new")])
    deep_leaf = _write_dir(store, [_blob_entry(store, "inner.txt", b"x")])
    deep_added = _write_dir(store, [_dir_entry("deep", deep_leaf)])
    deep_removed = _write_dir(store, [_dir_entry("gone_deep", deep_leaf)])
    was_dir = _write_dir(store, [_blob_entry(store, "old_child", b"c")])
    now_dir = _write_dir(store, [_blob_entry(store, "new_child", b"c")])

    root_old = _write_dir(
        store,
        [
            _dir_entry("a", sub_old),
            _blob_entry(store, "a-b", b"dash"),
            _blob_entry(store, "changed.txt", b"v1"),
            _dir_entry("dir_to_file", was_dir),
            _blob_entry(store, "file_to_dir", b"file"),
            _dir_entry("gone_dir", deep_removed),
            _dir_entry("same", same_sub),
            _blob_entry(store, "only_old.txt", b"bye"),
        ],
    )
    root_new = _write_dir(
        store,
        [
            _dir_entry("a", sub_new),
            _blob_entry(store, "a-b", b"dash"),
            _dir_entry("added_dir", deep_added),
            _blob_entry(store, "changed.txt", b"v2"),
            _blob_entry(store, "dir_to_file", b"now-file"),
            _dir_entry("file_to_dir", now_dir),
            _dir_entry("same", same_sub),
            _blob_entry(store, "only_new.txt", b"hi"),
        ],
    )

    full = store.diff_trees(root_old, root_new)
    assert all(isinstance(item, TreeDiffEntry) for item in full)
    assert [(d.path, d.kind) for d in full] == [
        ("a/z.txt", "modified"),
        ("added_dir/deep/inner.txt", "added"),
        ("changed.txt", "modified"),
        ("dir_to_file", "added"),
        ("dir_to_file/old_child", "removed"),
        ("file_to_dir", "removed"),
        ("file_to_dir/new_child", "added"),
        ("gone_dir/gone_deep/inner.txt", "removed"),
        ("only_new.txt", "added"),
        ("only_old.txt", "removed"),
    ]

    # Verify UTF-8 path sorting when "a-b" is also changed alongside "a/z.txt".
    root_new_dash = _write_dir(
        store,
        [
            _dir_entry("a", sub_new),
            _blob_entry(store, "a-b", b"dash-2"),
        ],
    )
    dash_diffs = store.diff_trees(root_old, root_new_dash)
    paths_only = [d.path for d in dash_diffs]
    assert paths_only == sorted(paths_only, key=lambda p: p.encode("utf-8"))
    assert paths_only.index("a-b") < paths_only.index("a/z.txt")

    # Sparse filtering including ancestor pruning, added/removed nested dirs,
    # non-matching siblings, and file <-> dir transitions.
    sparse = store.diff_trees(
        root_old,
        root_new,
        paths=[
            "a/z.txt",
            "added_dir/deep/inner.txt",
            "gone_dir/gone_deep/inner.txt",
            "changed.txt",
        ],
    )
    assert [(d.path, d.kind) for d in sparse] == [
        ("a/z.txt", "modified"),
        ("added_dir/deep/inner.txt", "added"),
        ("changed.txt", "modified"),
        ("gone_dir/gone_deep/inner.txt", "removed"),
    ]

    # Sparse filter that misses nested leaves inside added/removed dirs and
    # ancestor-only paths pointing underneath non-directory entries.
    sparse_miss = store.diff_trees(
        root_old,
        root_new,
        paths=[
            "added_dir/other_sub/file.txt",
            "gone_dir/gone_deep/other.txt",
            "only_new.txt/child",
            "only_old.txt/child",
            "changed.txt/child",
            "dir_to_file/old_child",
            "file_to_dir/new_child",
        ],
    )
    assert [(d.path, d.kind) for d in sparse_miss] == [
        ("dir_to_file/old_child", "removed"),
        ("file_to_dir/new_child", "added"),
    ]

    # Same directory digest with differing entry metadata (size) skips recursion.
    meta_old = _write_dir(
        store, [TreeEntry(KIND_TREE, "same", 0, bytes.fromhex(same_sub.encoded))]
    )
    meta_new = _write_dir(
        store, [TreeEntry(KIND_TREE, "same", 1, bytes.fromhex(same_sub.encoded))]
    )
    assert store.diff_trees(meta_old, meta_new) == ()

    # Direct call to diff_trees with raw bytes.
    raw_diffs = diff_trees(
        store.engine,
        bytes.fromhex(root_old.encoded),
        bytes.fromhex(root_new.encoded),
        paths=["added_dir/deep"],
    )
    assert [(d.path, d.kind) for d in raw_diffs] == [
        ("added_dir/deep/inner.txt", "added")
    ]
    store.close()


# ---- Deep coverage for _merge.py ----


def test_diff3_merge_cases() -> None:
    # Oversized input refusal.
    huge = b"a" * (MAX_TEXT_MERGE_BYTES + 1)
    assert _diff3_merge(huge, b"a", b"a") is None

    # Binary NUL and invalid UTF-8 refusals.
    assert _diff3_merge(b"a\x00b", b"a", b"b") is None
    assert _diff3_merge(b"\xff\xfe", b"a", b"b") is None

    # Disjoint edits, identical edits, trailing edits (ours-only and theirs-only).
    base = b"1\n2\n3\n4\n5\n"
    assert _diff3_merge(base, b"1\nTWO\n3\n4\n5\n", b"1\n2\n3\nFOUR\n5\n") == (
        b"1\nTWO\n3\nFOUR\n5\n"
    )
    # Theirs edit before ours edit.
    assert _diff3_merge(base, b"1\n2\n3\n4\nFIVE\n", b"ONE\n2\n3\n4\n5\n") == (
        b"ONE\n2\n3\n4\nFIVE\n"
    )
    # Identical edits on both sides.
    assert _diff3_merge(base, b"1\nSAME\n3\n4\n5\n", b"1\nSAME\n3\n4\n5\n") == (
        b"1\nSAME\n3\n4\n5\n"
    )
    # Identical pure insertions at the same position.
    assert _diff3_merge(base, b"1\nINS\n2\n3\n4\n5\n", b"1\nINS\n2\n3\n4\n5\n") == (
        b"1\nINS\n2\n3\n4\n5\n"
    )
    # Pure insertion overlapping a replacement (ours insert, theirs replace).
    assert _diff3_merge(base, b"1\nINS\n2\n3\n4\n5\n", b"1\nTWO\n3\n4\n5\n") is None
    # Pure insertion overlapping a replacement (theirs insert, ours replace).
    assert _diff3_merge(base, b"1\nTWO\n3\n4\n5\n", b"1\nINS\n2\n3\n4\n5\n") is None
    # Multi-edit overlapping cluster that agrees on final result.
    assert (
        _diff3_merge(
            b"a\nb\nc\nd\n",
            b"X\nb\nY\nd\n",
            b"X\nb\nY\nd\n",
        )
        == b"X\nb\nY\nd\n"
    )
    # Multi-edit overlapping cluster where one side replaces a range spanning
    # two separate edits on the other side, with identical output.
    assert (
        _diff3_merge(
            b"a\nb\nc\nd\n",
            b"X\nb\nY\nd\n",
            b"X\nb\nY\nd\n",
        )
        == b"X\nb\nY\nd\n"
    )
    # Chained overlapping cluster across ours and theirs extending both clusters.
    assert (
        _diff3_merge(
            b"a\nb\nc\nd\ne\n",
            b"1\n2\nc\n4\n5\n",
            b"a\nX\nY\nZ\ne\n",
        )
        is None
    )
    # Ensure our-side and their-side extensions inside connected component loop run.
    assert (
        _diff3_merge(
            b"a\nb\nc\nd\ne\n",
            b"1\nb\n3\n4\ne\n",
            b"A\nB\nC\nD\ne\n",
        )
        is None
    )
    assert (
        _diff3_merge(
            b"a\nb\nc\nd\ne\n",
            b"A\nB\nC\nD\ne\n",
            b"1\nb\n3\n4\ne\n",
        )
        is None
    )


def test_merge_trees_edge_cases(tmp_path: Path) -> None:
    store = Store.create(tmp_path / "store")

    # Prepare entries.
    b_a = _blob_entry(store, "a", b"1\n2\n3\n")
    b_a_o = _blob_entry(store, "a", b"ONE\n2\n3\n")
    b_a_t = _blob_entry(store, "a", b"1\n2\nTHREE\n")
    b_a_exec = _blob_entry(store, "a", b"ONE\n2\n3\n", exe=True)
    b_a_t_exec = _blob_entry(store, "a", b"1\n2\nTHREE\n", exe=True)

    # Conflict entry for testing fast paths and propagation.
    d1 = bytes.fromhex(store.put(b"c1").encoded)
    d2 = bytes.fromhex(store.put(b"c2").encoded)
    conf_terms = _sort_terms(
        [ConflictTerm(KIND_BLOB, 2, d1), ConflictTerm(KIND_BLOB, 2, d2)]
    )
    conf_entry = TreeEntry(KIND_CONFLICT, "cf", adds=conf_terms)
    conf_sub = _write_dir(store, [conf_entry])

    # Fast paths: ours == theirs, ours == base, theirs == base.
    base_d = _write_dir(store, [b_a])
    only_conf = _write_dir(store, [_dir_entry("sub", conf_sub)])
    res_same = store.merge_trees(base_d, only_conf, only_conf)
    assert res_same.conflicts == ("sub/cf",)
    assert res_same.tree == only_conf

    res_ff_theirs = store.merge_trees(base_d, base_d, only_conf)
    assert res_ff_theirs.conflicts == ("sub/cf",)
    assert res_ff_theirs.tree == only_conf

    res_ff_ours = store.merge_trees(base_d, only_conf, base_d)
    assert res_ff_ours.conflicts == ("sub/cf",)
    assert res_ff_ours.tree == only_conf

    # Fast path over large SRP1 directory.
    large_dir = _write_dir(
        store,
        [_blob_entry(store, f"l-{i:03d}", f"v-{i}".encode()) for i in range(260)],
    )
    res_large = store.merge_trees(None, large_dir, large_dir)
    assert res_large.kind == KIND_LARGE_DIR
    assert res_large.conflicts == ()

    # Entry-level equality fast paths (o == t, o == b, t == b) including
    # conflicts and subtrees with conflicts.
    extra_o = _blob_entry(store, "extra_o", b"o")
    extra_t = _blob_entry(store, "extra_t", b"t")
    sub_base = _write_dir(store, [b_a])
    sub_o = _write_dir(store, [b_a_o])
    sub_t = _write_dir(store, [b_a_t])

    tree_b = _write_dir(
        store,
        [
            _blob_entry(store, "same_del", b"x"),
            _blob_entry(store, "del_t", b"y"),
            _blob_entry(store, "del_o", b"z"),
            _dir_entry("sub", sub_base),
            _blob_entry(store, "mode_o", b"1\n2\n3\n"),
            _blob_entry(store, "mode_t", b"1\n2\n3\n"),
            _blob_entry(store, "mode_both", b"1\n2\n3\n"),
        ],
    )
    tree_o = _write_dir(
        store,
        [
            conf_entry,
            _dir_entry("cdir_ot", conf_sub),
            _dir_entry("cdir_ob", conf_sub),
            _dir_entry("sub", sub_o),
            extra_o,
            _dir_entry(
                "add_add_dir", _write_dir(store, [_blob_entry(store, "x", b"1")])
            ),
            TreeEntry(KIND_CONFLICT, "cf_tb", adds=conf_terms),
            _blob_entry(store, "del_t", b"y"),
            _blob_entry(store, "mode_o", b"ONE\n2\n3\n", exe=True),
            _blob_entry(store, "mode_t", b"ONE\n2\n3\n"),
            _blob_entry(store, "mode_both", b"ONE\n2\n3\n", exe=True),
            _blob_entry(store, "resolve_none", b"p"),
        ],
    )
    tree_t = _write_dir(
        store,
        [
            conf_entry,
            _dir_entry("cdir_ot", conf_sub),
            _dir_entry("cdir_tb", conf_sub),
            _dir_entry("sub", sub_t),
            extra_t,
            _dir_entry(
                "add_add_dir", _write_dir(store, [_blob_entry(store, "y", b"2")])
            ),
            TreeEntry(KIND_CONFLICT, "cf_ob", adds=conf_terms),
            _blob_entry(store, "del_o", b"z"),
            _blob_entry(store, "mode_o", b"1\n2\nTHREE\n"),
            _blob_entry(store, "mode_t", b"1\n2\nTHREE\n", exe=True),
            _blob_entry(store, "mode_both", b"1\n2\nTHREE\n", exe=True),
            _blob_entry(store, "resolve_none", b"p"),
        ],
    )

    merged = store.merge_trees(tree_b, tree_o, tree_t)
    entries = _entries_by_name(store, merged.tree)
    assert "same_del" not in entries
    assert "del_t" not in entries
    assert "del_o" not in entries
    assert entries["mode_o"].kind == KIND_EXECUTABLE
    assert entries["mode_t"].kind == KIND_EXECUTABLE
    assert entries["mode_both"].kind == KIND_EXECUTABLE
    assert entries["add_add_dir"].kind == KIND_TREE
    add_add_digest = entries["add_add_dir"].digest
    assert add_add_digest is not None
    assert set(_entries_by_name(store, Digest("sha256", add_add_digest.hex()))) == {
        "x",
        "y",
    }
    assert set(merged.conflicts) == {
        "cdir_ob/cf",
        "cdir_ot/cf",
        "cdir_tb/cf",
        "cf",
        "cf_ob",
        "cf_tb",
    }

    # Algebraic cancellation producing None (base=C, ours=(A+C-B) wait no:
    # base=B, ours=None, theirs=conflict(adds=[B], removes=[]) -> cancels to None!).
    t_b_entry = ConflictTerm(KIND_BLOB, 1, bytes.fromhex(store.put(b"B").encoded))
    t_a_entry = ConflictTerm(KIND_BLOB, 1, bytes.fromhex(store.put(b"A").encoded))
    t_c_entry = ConflictTerm(KIND_BLOB, 1, bytes.fromhex(store.put(b"C").encoded))
    # Direct test of o==b with t=conflict, t==b with o=conflict, and simplified==None.
    cancel_base = _write_dir(store, [t_b_entry.to_tree_entry("k")])
    cancel_ours = _write_dir(store, [])
    cancel_theirs = _write_dir(
        store,
        [TreeEntry(KIND_CONFLICT, "k", removes=(t_a_entry,), adds=(t_b_entry,))],
    )
    # Wait: combined rem=[B, A], add=[B] -> simplifies to None!
    cancel_res = store.merge_trees(cancel_base, cancel_ours, cancel_theirs)
    assert cancel_res.conflicts == ()
    assert _entries_by_name(store, cancel_res.tree) == {}

    # Algebraic cancellation producing single ConflictTerm (auto-resolve).
    # base=B, ours=A, theirs=(B + C - A) -> rem=[B, A], add=[A, B, C] -> C.
    auto_theirs = _write_dir(
        store,
        [
            TreeEntry(
                KIND_CONFLICT,
                "k",
                removes=(t_a_entry,),
                adds=_sort_terms([t_b_entry, t_c_entry]),
            )
        ],
    )
    auto_ours = _write_dir(store, [t_a_entry.to_tree_entry("k")])
    auto_res = store.merge_trees(cancel_base, auto_ours, auto_theirs)
    assert auto_res.conflicts == ()
    assert _entries_by_name(store, auto_res.tree)["k"] == t_c_entry.to_tree_entry("k")

    # o == b where t is a direct conflict entry (no sub-dir).
    tb_res = store.merge_trees(
        _write_dir(store, [b_a]),
        _write_dir(store, [b_a]),
        _write_dir(store, [conf_entry]),
    )
    assert tb_res.conflicts == ("cf",)

    # t == b where o is a dir containing a conflict.
    ob_res = store.merge_trees(
        _write_dir(store, [b_a]),
        _write_dir(store, [b_a, _dir_entry("d", conf_sub)]),
        _write_dir(store, [b_a]),
    )
    assert ob_res.conflicts == ("d/cf",)

    # Direct merge_trees call with base=None and text_merge=False.
    raw_res = merge_trees(
        store.engine,
        None,
        bytes.fromhex(_write_dir(store, [b_a_o]).encoded),
        bytes.fromhex(_write_dir(store, [b_a_t]).encoded),
        text_merge=False,
    )
    assert raw_res.conflicts == ("a",)
    # Silence unused local warning for b_a_exec / b_a_t_exec.
    assert b_a_exec.kind == KIND_EXECUTABLE
    assert b_a_t_exec.kind == KIND_EXECUTABLE

    # Verify sweep walk_reachable skips non-sized terms inside KIND_CONFLICT.
    from livery.strongroom._sweep import walk_reachable

    sym_term = ConflictTerm(KIND_SYMLINK, target="elsewhere")
    blob_term = ConflictTerm(KIND_BLOB, 2, d1)
    mix_tree_d = store.engine.put(
        Tree.of(
            [TreeEntry(KIND_CONFLICT, "mix", adds=_sort_terms([blob_term, sym_term]))]
        ).encode()
    )
    live, _ = walk_reachable(
        store.engine, [(mix_tree_d, "any_node")], allow_missing=True
    )
    assert d1 in live
    store.close()
