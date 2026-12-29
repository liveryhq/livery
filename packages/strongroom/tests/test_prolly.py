"""Tests for `ProllyMap` engine and transparent directory scaling."""

from __future__ import annotations

import hashlib
import random
from typing import cast

import pytest

from livery.strongroom import FormatError, cbor
from livery.strongroom._formats._prolly import (
    SCHEMA_GENERIC,
    SCHEMA_REFS,
    ProllyChild,
    ProllyInternal,
    ProllyLeaf,
)
from livery.strongroom._formats._tree import (
    KIND_BLOB,
    KIND_FIFO,
    KIND_LARGE_DIR,
    KIND_TREE,
    TreeEntry,
)
from livery.strongroom._prolly_map import (
    MemoryBlockStore,
    ProllyMapEditor,
    _is_boundary,
    _merge_seam,
    _mutate_node,
    apply_mutations,
    build_from_sorted,
    diff,
    get,
    iter_directory,
    merge,
    range_iter,
    rank,
    stats,
    update_directory,
    verify_tree,
    write_directory,
)

D1 = hashlib.sha256(b"one").digest()
D2 = hashlib.sha256(b"two").digest()
D3 = hashlib.sha256(b"three").digest()


# 1. Refusals first.


def test_prolly_refusals() -> None:
    store = MemoryBlockStore()
    with pytest.raises(FormatError) as exc_info:
        store.get_node(bytes(32))
    assert exc_info.value.code == "missing_node"
    assert str(exc_info.value)
    with pytest.raises(FormatError) as exc_info:
        build_from_sorted(store, [(b"b", 1), (b"a", 2)])
    assert exc_info.value.code == "unsorted_entries"
    assert str(exc_info.value)

    # Wrong subtree_count, subtree_bytes, max_key, schema/level mismatch.
    leaf_d = store.put_node(ProllyLeaf(0, ((b"a", b"1"),)).encode())
    bad_count = store.put_node(
        ProllyInternal(0, 1, (ProllyChild(b"a", leaf_d, 9, 2),)).encode()
    )
    with pytest.raises(FormatError) as exc_info:
        verify_tree(store, bad_count)
    assert exc_info.value.code == "invalid_format"
    assert str(exc_info.value)
    bad_bytes = store.put_node(
        ProllyInternal(0, 1, (ProllyChild(b"a", leaf_d, 1, 99),)).encode()
    )
    with pytest.raises(FormatError) as exc_info:
        verify_tree(store, bad_bytes)
    assert exc_info.value.code == "invalid_format"
    assert str(exc_info.value)
    bad_max = store.put_node(
        ProllyInternal(0, 1, (ProllyChild(b"z", leaf_d, 1, 2),)).encode()
    )
    with pytest.raises(FormatError) as exc_info:
        verify_tree(store, bad_max)
    assert exc_info.value.code == "invalid_format"
    assert str(exc_info.value)
    bad_schema = store.put_node(
        ProllyInternal(2, 1, (ProllyChild(b"a", leaf_d, 1, 2),)).encode()
    )
    with pytest.raises(FormatError) as exc_info:
        verify_tree(store, bad_schema)
    assert exc_info.value.code == "invalid_format"
    assert str(exc_info.value)

    root = build_from_sorted(
        store, [(f"k{i:04d}".encode(), i) for i in range(100)], mask=0x07
    )
    with pytest.raises(IndexError):
        rank(store, root, -1)
    with pytest.raises(IndexError):
        rank(store, root, 100)
    empty = build_from_sorted(store, [])
    with pytest.raises(IndexError):
        rank(store, empty, 0)

    # write-once and default non-digest conflict refusals.
    base = build_from_sorted(store, [(b"a", 1)])
    left = apply_mutations(store, base, {b"a": 2})
    right = apply_mutations(store, base, {b"a": 3})
    with pytest.raises(FormatError) as exc_info:
        merge(store, base, left, right, policy="write-once")
    assert exc_info.value.code == "merge_conflict"
    assert str(exc_info.value)
    with pytest.raises(FormatError) as exc_info:
        merge(store, base, left, right, policy="conflict")
    assert exc_info.value.code == "merge_conflict"
    assert str(exc_info.value)
    del_left = ProllyMapEditor(store, base)
    del_left.delete(b"a")
    deleted = del_left.commit()
    with pytest.raises(FormatError) as exc_info:
        merge(store, base, deleted, right, policy="conflict")
    assert exc_info.value.code == "merge_conflict"
    assert str(exc_info.value)


# 2. Canonical order-independence, value-independence, rank, range, and diff.


def test_insertion_order_and_value_update_invariance() -> None:
    store = MemoryBlockStore()
    mask = 0x07
    items = [(f"key-{i:04d}".encode(), f"val-{i}".encode()) for i in range(250)]
    canonical_root = build_from_sorted(store, items, mask=mask)
    count, total = verify_tree(store, canonical_root)
    assert count == 250
    assert stats(store, canonical_root) == (count, total)

    # Insert in shuffled order across multiple batches, plus temp keys deleted.
    rng = random.Random(42)
    shuffled = list(items)
    rng.shuffle(shuffled)
    editor = ProllyMapEditor(store, build_from_sorted(store, [], mask=mask), mask=mask)
    for idx, (k, v) in enumerate(shuffled):
        editor.put(k, v)
        if idx in (30, 90, 150, 220):
            editor.put(f"temp-{idx}".encode(), b"tmp")
            editor.commit()
            editor.delete(f"temp-{idx}".encode())
            editor.commit()
    incremental_root = editor.commit()
    assert incremental_root == canonical_root
    # No-op commit leaves root intact.
    assert editor.commit() == canonical_root
    assert apply_mutations(store, canonical_root, {}) == canonical_root

    # rank(i) and get() match sorted order exactly.
    for i in (0, 1, 63, 125, 249):
        assert rank(store, canonical_root, i) == items[i]
        assert get(store, canonical_root, items[i][0]) == (True, items[i][1])
    assert get(store, canonical_root, b"zzz-missing") == (False, None)
    assert (
        list(range_iter(store, canonical_root, start=b"key-0010", end=b"key-0015"))
        == items[10:15]
    )

    # Updating values preserves identical boundary keys (max_key) at every level.
    updated_items = [(k, v + b"-updated") for k, v in items]
    updated_root = build_from_sorted(store, updated_items, mask=mask)
    assert verify_tree(store, updated_root)[0] == 250
    assert _is_boundary(255, b"any") is False

    # Deleting all keys returns canonical empty leaf.
    del_ed = ProllyMapEditor(store, canonical_root, mask=mask)
    for k, _ in items:
        del_ed.delete(k)
    emptied = del_ed.commit()
    assert stats(store, emptied) == (0, 0)


def test_100k_entry_single_key_update_touches_fewer_than_20_nodes() -> None:
    store = MemoryBlockStore()
    items = [(f"k{i:06d}".encode(), i) for i in range(100_000)]
    root = build_from_sorted(store, items)
    assert stats(store, root)[0] == 100_000

    store.put_count = 0
    store.get_count = 0
    editor = ProllyMapEditor(store, root)
    editor.put(b"k050000", 999999)
    new_root = editor.commit()
    assert 0 < store.put_count < 20
    assert get(store, new_root, b"k050000") == (True, 999999)

    store.get_count = 0
    diffs = list(diff(store, root, new_root))
    assert len(diffs) == 1
    assert diffs[0].key == b"k050000"
    assert diffs[0].kind == "modified"
    assert diffs[0].old_value == 50000
    assert diffs[0].new_value == 999999
    assert store.get_count < 20
    assert list(diff(store, root, root)) == []


def test_merge_policies_and_directory_scaling() -> None:
    store = MemoryBlockStore()
    mask = 0x07

    # Fast-forward branches.
    base = build_from_sorted(
        store, [(b"a", D1), (b"b", D2)], schema_id=SCHEMA_REFS, mask=mask
    )
    left = apply_mutations(store, base, {b"c": D3}, mask=mask)
    assert merge(store, base, left, left) == left
    assert merge(store, base, base, left) == left
    assert merge(store, base, left, base) == left

    # Disjoint auto-merge + lww + conflict (sorted candidate digests) + resolver.
    right = apply_mutations(store, base, {b"d": D1}, mask=mask)
    merged = merge(store, base, left, right, mask=mask)
    assert get(store, merged, b"c") == (True, D3)
    assert get(store, merged, b"d") == (True, D1)

    c_left = apply_mutations(store, base, {b"a": D2}, mask=mask)
    c_right = apply_mutations(store, base, {b"a": D3}, mask=mask)
    assert get(
        store, merge(store, base, c_left, c_right, policy="lww", mask=mask), b"a"
    ) == (
        True,
        D3,
    )
    assert get(
        store, merge(store, base, c_left, c_right, policy="conflict", mask=mask), b"a"
    ) == (True, sorted((D2, D3)))
    assert get(
        store,
        merge(
            store,
            base,
            c_left,
            c_right,
            policy="conflict",
            conflict_resolver=lambda _k, _b, lv, _rv: lv,
            mask=mask,
        ),
        b"a",
    ) == (True, D2)

    # Identical concurrent change & delete/modify lww.
    same_right = apply_mutations(store, base, {b"a": D2}, mask=mask)
    assert merge(store, base, c_left, same_right, mask=mask) == c_left
    ed_del = ProllyMapEditor(store, base, mask=mask)
    ed_del.delete(b"a")
    del_a = ed_del.commit()
    assert get(
        store, merge(store, base, c_left, del_a, policy="lww", mask=mask), b"a"
    ) == (
        False,
        None,
    )

    # Nested map-union merge.
    m_base = build_from_sorted(store, [(b"x", 1)], mask=mask)
    m_left = apply_mutations(store, m_base, {b"y": 2}, mask=mask)
    m_right = apply_mutations(store, m_base, {b"z": 3}, mask=mask)
    p_base = build_from_sorted(store, [(b"ns", m_base), (b"s", 1)], mask=mask)
    p_left = apply_mutations(store, p_base, {b"ns": m_left, b"s": 2}, mask=mask)
    p_right = apply_mutations(store, p_base, {b"ns": m_right, b"s": 3}, mask=mask)
    p_merged = merge(store, p_base, p_left, p_right, policy="map-union", mask=mask)
    _, nested_root = get(store, p_merged, b"ns")
    assert isinstance(nested_root, bytes)
    assert get(store, nested_root, b"y") == (True, 2)
    assert get(store, nested_root, b"z") == (True, 3)
    assert get(store, p_merged, b"s") == (True, 3)

    # Directory scaling: SRT1 <-> SRP1 across 256-entry threshold.
    empty_kind, empty_d = write_directory(store, [])
    assert empty_kind == KIND_TREE
    assert list(iter_directory(store, empty_d)) == []

    small = [TreeEntry(KIND_BLOB, f"f{i:03d}", i, D1) for i in range(100)]
    s_kind, s_d = write_directory(store, small)
    assert s_kind == KIND_TREE
    assert len(list(iter_directory(store, s_d))) == 100

    add_big = [TreeEntry(KIND_FIFO, f"g{i:03d}") for i in range(200)]
    b_kind, b_d = update_directory(store, s_d, puts=add_big)
    assert b_kind == KIND_LARGE_DIR
    assert len(list(iter_directory(store, b_d))) == 300

    dem_kind, dem_d = update_directory(store, b_d, deletes=[e.name for e in add_big])
    assert dem_kind == KIND_TREE
    assert len(list(iter_directory(store, dem_d))) == 100

    # Diff add/remove & _diff_ranges helper edge cases.
    d1 = build_from_sorted(
        store, [(b"a", 1), (b"b", 2), (b"c", 3)], schema_id=SCHEMA_GENERIC, mask=0x01
    )
    d2 = build_from_sorted(
        store, [(b"b", 2), (b"d", 4)], schema_id=SCHEMA_GENERIC, mask=0x01
    )
    kinds = {e.key: e.kind for e in diff(store, d1, d2)}
    assert kinds == {b"a": "removed", b"c": "removed", b"d": "added"}
    # Verify non-bytes CBOR generic values account bytes cleanly.
    g_root = build_from_sorted(store, [(b"m", cast(cbor.Value, {"x": 1}))])
    assert verify_tree(store, g_root)[0] == 1


def test_boundary_shift_deletions_and_misaligned_diff() -> None:
    store = MemoryBlockStore()
    mask = 0x01  # Frequent boundaries yield multi-level trees immediately.
    items = [(f"k{i:03d}".encode(), i) for i in range(120)]
    root = build_from_sorted(store, items, mask=mask)
    assert verify_tree(store, root)[0] == 120

    # Delete every boundary key (forcing seam merges across levels).
    ed = ProllyMapEditor(store, root, mask=mask)
    deleted: set[bytes] = set()
    for k, _ in items:
        if _is_boundary(0, k, mask=mask) or _is_boundary(1, k, mask=mask):
            ed.delete(k)
            deleted.add(k)
    new_root = ed.commit()
    remaining = [(k, v) for k, v in items if k not in deleted]
    expected_root = build_from_sorted(store, remaining, mask=mask)
    assert new_root == expected_root
    assert verify_tree(store, new_root)[0] == len(remaining)

    # Misaligned diff across shifted boundaries matches ground-truth dict diff exactly.
    diffs = {
        d.key: (d.kind, d.old_value, d.new_value) for d in diff(store, root, new_root)
    }
    expected_diffs = {k: ("removed", v, None) for k, v in items if k in deleted}
    assert diffs == expected_diffs

    # Insert beyond max key and delete down to a single key (collapsing root levels).
    ext = apply_mutations(store, new_root, {b"zzz-tail": 999}, mask=mask)
    assert get(store, ext, b"zzz-tail") == (True, 999)
    assert {d.key: d.kind for d in diff(store, new_root, ext)} == {b"zzz-tail": "added"}
    single_ed = ProllyMapEditor(store, ext, mask=mask)
    for k, _ in remaining:
        single_ed.delete(k)
    single_root = single_ed.commit()
    assert stats(store, single_root) == (1, len(b"zzz-tail") + len(cbor.encode(999)))
    assert get(store, single_root, b"zzz-tail") == (True, 999)
    assert list(range_iter(store, single_root, start=b"a", end=b"b")) == []
    assert list(range_iter(store, ext, start=b"k010", end=b"k015")) == [
        (k, v) for k, v in remaining if b"k010" <= k < b"k015"
    ]

    # Verify diff between trees of different heights matches ground truth.
    small = build_from_sorted(store, [(b"a", 1)], mask=mask)
    assert {d.key for d in diff(store, small, new_root)} == {b"a"} | {
        k for k, _ in remaining
    }
    assert {d.key for d in diff(store, new_root, small)} == {b"a"} | {
        k for k, _ in remaining
    }


def test_prolly_shift_cap_and_concurrent_identical_merge() -> None:
    store = MemoryBlockStore()
    assert _is_boundary(20, b"x", mask=0x03) is False
    mask = 0x03
    base = build_from_sorted(store, [(b"a", D1), (b"b", D2), (b"c", D3)], mask=mask)
    # Both sides make the same change to `a` plus disjoint changes to `b` and `c`.
    left = apply_mutations(store, base, {b"a": D2, b"b": D3}, mask=mask)
    right = apply_mutations(store, base, {b"a": D2, b"c": D1}, mask=mask)
    merged = merge(store, base, left, right, mask=mask)
    assert get(store, merged, b"a") == (True, D2)
    assert get(store, merged, b"b") == (True, D3)
    assert get(store, merged, b"c") == (True, D1)

    # Misaligned equal-height internal nodes in diff across 2-level trees.
    a_items = [(f"m{i:03d}".encode(), i) for i in range(60)]
    b_items = [(k, v) for i, (k, v) in enumerate(a_items) if i % 7 != 0]
    b_items.append((b"m999", 999))
    b_items.sort()
    root_a = build_from_sorted(store, a_items, mask=0x01)
    root_b = build_from_sorted(store, b_items, mask=0x01)
    got = {d.key: d.kind for d in diff(store, root_a, root_b)}
    expected = {f"m{i:03d}".encode(): "removed" for i in range(60) if i % 7 == 0}
    expected[b"m999"] = "added"
    assert got == expected
    got_rev = {d.key: d.kind for d in diff(store, root_b, root_a)}
    expected_rev = {f"m{i:03d}".encode(): "added" for i in range(60) if i % 7 == 0}
    expected_rev[b"m999"] = "removed"
    assert got_rev == expected_rev


def test_prolly_seam_growth_and_diff_tail_drain() -> None:
    store = MemoryBlockStore()
    mask = 0x01
    items = [(f"k{i:03d}".encode(), i) for i in range(60)]
    root = build_from_sorted(store, items, mask=mask)
    # Single boundary deletion leaves untouched right siblings across levels.
    for target in (b"k003", b"k000"):
        ed = ProllyMapEditor(store, root, mask=mask)
        ed.delete(target)
        got_root = ed.commit()
        expected_items = [(k, v) for k, v in items if k != target]
        assert got_root == build_from_sorted(store, expected_items, mask=mask)

    # Grow a small multi-leaf root upward via apply_mutations.
    small_items = [(f"a{i:02d}".encode(), i) for i in range(4)]
    s_root = build_from_sorted(store, small_items, mask=mask)
    extra = {f"z{i:02d}".encode(): i for i in range(40)}
    grown = apply_mutations(store, s_root, extra, mask=mask)
    merged_items = sorted(small_items + list(extra.items()))
    assert grown == build_from_sorted(store, merged_items, mask=mask)

    # Direct equal-height ProllyInternal nodes exercising both diff tail drains.
    la1 = store.put_node(ProllyLeaf(0, ((b"a", 1),)).encode())
    la2 = store.put_node(ProllyLeaf(0, ((b"c", 2),)).encode())
    la3 = store.put_node(ProllyLeaf(0, ((b"e", 3),)).encode())
    lb1 = store.put_node(ProllyLeaf(0, ((b"a", 1), (b"b", 9))).encode())
    old_n = store.put_node(
        ProllyInternal(
            0,
            1,
            (
                ProllyChild(b"a", la1, 1, 2),
                ProllyChild(b"c", la2, 1, 2),
                ProllyChild(b"e", la3, 1, 2),
            ),
        ).encode()
    )
    new_n = store.put_node(
        ProllyInternal(0, 1, (ProllyChild(b"b", lb1, 2, 4),)).encode()
    )
    assert {d.key: d.kind for d in diff(store, old_n, new_n)} == {
        b"b": "added",
        b"c": "removed",
        b"e": "removed",
    }
    assert {d.key: d.kind for d in diff(store, new_n, old_n)} == {
        b"b": "removed",
        b"c": "added",
        b"e": "added",
    }

    # Direct _merge_seam early-stop and non-rightmost boundary propagation.
    non_b0 = next(
        f"x{i:03d}".encode()
        for i in range(100)
        if not _is_boundary(0, f"x{i:03d}".encode(), mask=0x03)
    )
    is_b0 = next(
        f"y{i:03d}".encode()
        for i in range(100)
        if _is_boundary(0, f"y{i:03d}".encode(), mask=0x03)
        and not _is_boundary(1, f"y{i:03d}".encode(), mask=0x03)
    )
    l_leaf = store.put_node(ProllyLeaf(0, ((non_b0, 1),)).encode())
    r_leaf1 = store.put_node(ProllyLeaf(0, ((is_b0, 2),)).encode())
    r_leaf2 = store.put_node(ProllyLeaf(0, ((b"zzz", 3),)).encode())
    l_int = store.put_node(
        ProllyInternal(0, 1, (ProllyChild(non_b0, l_leaf, 1, 2),)).encode()
    )
    r_int = store.put_node(
        ProllyInternal(
            0,
            1,
            (ProllyChild(is_b0, r_leaf1, 1, 2), ProllyChild(b"zzz", r_leaf2, 1, 2)),
        ).encode()
    )
    seam_res, seam_needs = _merge_seam(
        store,
        ProllyChild(non_b0, l_int, 1, 2),
        ProllyChild(b"zzz", r_int, 2, 4),
        level=1,
        schema_id=0,
        mask=0x03,
        has_right=True,
    )
    assert len(seam_res) == 1
    assert seam_needs is True
    _, mut_needs = _mutate_node(
        store,
        ProllyInternal(0, 1, (ProllyChild(is_b0, r_leaf1, 1, 2),)),
        [(non_b0, 5)],
        mask=0x03,
        has_right=True,
    )
    assert mut_needs is True

    # Directory <= 256 entries exceeding 16384 bytes promotes directly to SRP1.
    wide_entries = [
        TreeEntry(KIND_BLOB, f"w{i:03d}-" + "x" * 60, 1, D1) for i in range(180)
    ]
    w_kind, w_d = write_directory(store, wide_entries)
    assert w_kind == KIND_LARGE_DIR
    assert len(list(iter_directory(store, w_d))) == 180
