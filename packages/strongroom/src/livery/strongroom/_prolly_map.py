"""First-class versioned `ProllyMap` (`SRP1`) engine and directory scaling.

Node boundaries are pure functions of `(level, key)` only, so value updates
never shift boundaries and insertion order never changes the root digest.
Internal child pointers carry `(subtree_count, subtree_bytes)` aggregates
supporting `O(log N)` positional `rank(i)` alongside `get`, `range`, and
`O(k log N)` subtree-skipping `diff` and 3-way `merge`.
"""

from __future__ import annotations

import bisect
import zlib
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Final, Literal, Protocol

from livery.strongroom import cbor

if TYPE_CHECKING:
    from livery.strongroom._objects import ObjectEngine
from livery.strongroom._errors import FormatError
from livery.strongroom._formats._blake3 import DIGEST_SIZE, compute_digest_bytes
from livery.strongroom._formats._prolly import (
    MAX_PROLLY_LEVEL,
    SCHEMA_DIRECTORY,
    SCHEMA_GENERIC,
    ProllyChild,
    ProllyInternal,
    ProllyLeaf,
    ProllyNode,
    decode_prolly_node,
)
from livery.strongroom._formats._tree import (
    KIND_LARGE_DIR,
    KIND_TREE,
    MAGIC_TREE,
    MAX_FLAT_TREE_BYTES,
    MAX_FLAT_TREE_ENTRIES,
    SIZED_KINDS,
    Tree,
    TreeEntry,
)

DEFAULT_BOUNDARY_MASK: Final = 0x3F
MergePolicy = Literal["lww", "write-once", "conflict", "map-union"]


class _MissingType:
    """Sentinel distinguishing an absent key from a stored `None` value."""


ProllyMissing = _MissingType
_MISSING: Final = _MissingType()
PROLLY_MISSING: Final[ProllyMissing] = _MISSING


class EngineBlockStore:
    """`BlockStore` adapter backed by a strongroom `ObjectEngine`."""

    def __init__(self, engine: ObjectEngine) -> None:
        self._engine = engine

    def put_node(self, data: bytes) -> bytes:
        """Persist encoded node bytes and return their raw digest."""
        return self._engine.put(data)

    def get_node(self, digest: bytes) -> bytes:
        """Fetch and verify encoded node bytes for *digest*."""
        return self._engine.get(digest)


class BlockStore(Protocol):
    """Minimal content-addressed node store backing a `ProllyMap`."""

    def put_node(self, data: bytes) -> bytes: ...

    def get_node(self, digest: bytes) -> bytes: ...


class MemoryBlockStore:
    """In-memory `BlockStore` tracking put/get operation counts."""

    def __init__(self, *, algorithm: str = "sha256") -> None:
        self.algorithm = algorithm
        self.nodes: dict[bytes, bytes] = {}
        self.put_count = 0
        self.get_count = 0

    def put_node(self, data: bytes) -> bytes:
        digest = compute_digest_bytes(data, self.algorithm)
        self.nodes[digest] = data
        self.put_count += 1
        return digest

    def get_node(self, digest: bytes) -> bytes:
        self.get_count += 1
        data = self.nodes.get(digest)
        if data is None:
            raise FormatError(
                f"prolly node {digest.hex()} not found",
                code="missing_node",
            )
        return data


@dataclass(frozen=True)
class DiffEntry:
    """One key-level difference between two `ProllyMap` roots."""

    key: bytes
    kind: Literal["added", "removed", "modified"]
    old_value: cbor.Value | None
    new_value: cbor.Value | None


class ConflictResolver(Protocol):
    """Callback producing a merged value for a true 3-way key conflict."""

    def __call__(
        self,
        key: bytes,
        base_val: cbor.Value | None,
        left_val: cbor.Value,
        right_val: cbor.Value,
        /,
    ) -> cbor.Value: ...


def _is_boundary(level: int, key: bytes, *, mask: int = DEFAULT_BOUNDARY_MASK) -> bool:
    """Pure hierarchical `(level, key)` boundary predicate.

    Uses CRC32 + Murmur3 fmix32 over *key* with nested power-of-two masks so
    every boundary at level `L` is also a boundary at all levels `0..L-1`.
    """
    if level >= MAX_PROLLY_LEVEL:
        return False
    bits = mask.bit_length()
    shift = (level + 1) * bits
    if shift > 32:
        return False
    h = zlib.crc32(key) & 0xFFFFFFFF
    h ^= h >> 16
    h = (h * 0x85EBCA6B) & 0xFFFFFFFF
    h ^= h >> 13
    h = (h * 0xC2B2AE35) & 0xFFFFFFFF
    h ^= h >> 16
    return (h & ((1 << shift) - 1)) == 0


def _entry_bytes(schema_id: int, key: bytes, value: cbor.Value) -> int:
    if schema_id == SCHEMA_DIRECTORY:
        if (
            type(value) is list
            and len(value) >= 2
            and type(value[0]) is int
            and value[0] in SIZED_KINDS
            and type(value[1]) is int
        ):
            return value[1]
        return 0
    if type(value) is bytes:
        return len(key) + len(value)
    return len(key) + len(cbor.encode(value))


def _store_leaf(
    store: BlockStore,
    schema_id: int,
    entries: Sequence[tuple[bytes, cbor.Value]],
) -> ProllyChild:
    leaf = ProllyLeaf(schema_id=schema_id, entries=tuple(entries))
    digest = store.put_node(leaf.encode())
    total_bytes = sum(_entry_bytes(schema_id, k, v) for k, v in entries)
    return ProllyChild(
        max_key=entries[-1][0],
        child=digest,
        subtree_count=len(entries),
        subtree_bytes=total_bytes,
    )


def _store_internal(
    store: BlockStore,
    schema_id: int,
    level: int,
    children: Sequence[ProllyChild],
) -> ProllyChild:
    node = ProllyInternal(schema_id=schema_id, level=level, children=tuple(children))
    digest = store.put_node(node.encode())
    return ProllyChild(
        max_key=children[-1].max_key,
        child=digest,
        subtree_count=sum(c.subtree_count for c in children),
        subtree_bytes=sum(c.subtree_bytes for c in children),
    )


def _chunk_leaves(
    store: BlockStore,
    schema_id: int,
    entries: Sequence[tuple[bytes, cbor.Value]],
    *,
    mask: int,
) -> list[ProllyChild]:
    chunks: list[ProllyChild] = []
    start = 0
    total = len(entries)
    for idx in range(total):
        if idx == total - 1 or _is_boundary(0, entries[idx][0], mask=mask):
            chunks.append(_store_leaf(store, schema_id, entries[start : idx + 1]))
            start = idx + 1
    return chunks


def _chunk_level(
    store: BlockStore,
    schema_id: int,
    level: int,
    children: Sequence[ProllyChild],
    *,
    mask: int,
) -> list[ProllyChild]:
    chunks: list[ProllyChild] = []
    start = 0
    total = len(children)
    for idx in range(total):
        if idx == total - 1 or _is_boundary(level, children[idx].max_key, mask=mask):
            chunks.append(
                _store_internal(store, schema_id, level, children[start : idx + 1])
            )
            start = idx + 1
    return chunks


def _empty_root(store: BlockStore, schema_id: int) -> bytes:
    return store.put_node(ProllyLeaf(schema_id=schema_id, entries=()).encode())


def _collapse_children(
    store: BlockStore,
    schema_id: int,
    level: int,
    children: list[ProllyChild],
    *,
    mask: int,
) -> bytes:
    current = children
    cur_level = level
    while len(current) > 1:
        cur_level += 1
        current = _chunk_level(store, schema_id, cur_level, current, mask=mask)
    return current[0].child


def _load_node(store: BlockStore, digest: bytes) -> ProllyNode:
    return decode_prolly_node(store.get_node(digest))


def build_from_sorted(
    store: BlockStore,
    entries: Sequence[tuple[bytes, cbor.Value]],
    *,
    schema_id: int = SCHEMA_GENERIC,
    mask: int = DEFAULT_BOUNDARY_MASK,
) -> bytes:
    """Build a canonical `SRP1` root from strictly sorted `(key, value)` pairs."""
    if not entries:
        return _empty_root(store, schema_id)
    prev: bytes | None = None
    for key, _val in entries:
        if prev is not None and key <= prev:
            raise FormatError(
                "entries must be strictly sorted with unique keys",
                code="unsorted_entries",
            )
        prev = key
    level_children = _chunk_leaves(store, schema_id, entries, mask=mask)
    return _collapse_children(store, schema_id, 0, level_children, mask=mask)


def verify_tree(store: BlockStore, root: bytes) -> tuple[int, int]:
    """Validate every node and aggregate in *root*, returning `(count, bytes)`."""
    node = _load_node(store, root)
    if isinstance(node, ProllyLeaf):
        total_bytes = sum(_entry_bytes(node.schema_id, k, v) for k, v in node.entries)
        return (len(node.entries), total_bytes)
    total_count = 0
    total_bytes = 0
    for child in node.children:
        c_node = _load_node(store, child.child)
        if c_node.schema_id != node.schema_id or c_node.level != node.level - 1:
            raise FormatError(
                "prolly child schema_id or level mismatch",
                code="invalid_format",
            )
        c_max = (
            c_node.entries[-1][0]
            if isinstance(c_node, ProllyLeaf)
            else c_node.children[-1].max_key
        )
        if c_max != child.max_key:
            raise FormatError(
                "prolly child max_key does not match child node",
                code="invalid_format",
            )
        c_count, c_bytes = verify_tree(store, child.child)
        if c_count != child.subtree_count:
            raise FormatError(
                f"prolly subtree_count mismatch: {child.subtree_count} != {c_count}",
                code="invalid_format",
            )
        if c_bytes != child.subtree_bytes:
            raise FormatError(
                f"prolly subtree_bytes mismatch: {child.subtree_bytes} != {c_bytes}",
                code="invalid_format",
            )
        total_count += c_count
        total_bytes += c_bytes
    return (total_count, total_bytes)


def stats(store: BlockStore, root: bytes) -> tuple[int, int]:
    """Return `(entry_count, byte_total)` for *root* in O(1) node reads."""
    node = _load_node(store, root)
    if isinstance(node, ProllyLeaf):
        total_bytes = sum(_entry_bytes(node.schema_id, k, v) for k, v in node.entries)
        return (len(node.entries), total_bytes)
    return (
        sum(child.subtree_count for child in node.children),
        sum(child.subtree_bytes for child in node.children),
    )


def get(store: BlockStore, root: bytes, key: bytes) -> tuple[bool, cbor.Value | None]:
    """Look up *key* in O(log N), returning `(found, value_or_none)`."""
    node = _load_node(store, root)
    while isinstance(node, ProllyInternal):
        max_keys = [child.max_key for child in node.children]
        pos = bisect.bisect_left(max_keys, key)
        if pos >= len(node.children):
            return (False, None)
        node = _load_node(store, node.children[pos].child)
    keys = [k for k, _ in node.entries]
    pos = bisect.bisect_left(keys, key)
    if pos < len(node.entries) and node.entries[pos][0] == key:
        return (True, node.entries[pos][1])
    return (False, None)


def range_iter(
    store: BlockStore,
    root: bytes,
    start: bytes | None = None,
    end: bytes | None = None,
) -> Iterator[tuple[bytes, cbor.Value]]:
    """Yield `(key, value)` pairs where `start <= key < end` in sorted order."""
    node = _load_node(store, root)
    if isinstance(node, ProllyLeaf):
        for key, value in node.entries:
            if start is not None and key < start:
                continue
            if end is not None and key >= end:
                break
            yield (key, value)
        return
    start_idx = 0
    if start is not None:
        start_idx = bisect.bisect_left(
            [child.max_key for child in node.children], start
        )
    prev_max: bytes | None = (
        None if start_idx == 0 else node.children[start_idx - 1].max_key
    )
    for child in node.children[start_idx:]:
        if end is not None and prev_max is not None and prev_max >= end:
            break
        yield from range_iter(store, child.child, start=start, end=end)
        prev_max = child.max_key


def rank(store: BlockStore, root: bytes, index: int) -> tuple[bytes, cbor.Value]:
    """Return the `(key, value)` at sorted position *index* in O(log N)."""
    if index < 0:
        raise IndexError(f"rank index {index} out of range")
    node = _load_node(store, root)
    remaining = index
    while isinstance(node, ProllyInternal):
        for child in node.children:
            if remaining < child.subtree_count:
                node = _load_node(store, child.child)
                break
            remaining -= child.subtree_count
        else:
            raise IndexError(f"rank index {index} out of range")
    if remaining >= len(node.entries):
        raise IndexError(f"rank index {index} out of range")
    return node.entries[remaining]


def _apply_leaf_mutations(
    entries: Sequence[tuple[bytes, cbor.Value]],
    muts: Sequence[tuple[bytes, cbor.Value | _MissingType]],
) -> list[tuple[bytes, cbor.Value]]:
    table: dict[bytes, cbor.Value] = dict(entries)
    for key, val in muts:
        if isinstance(val, _MissingType):
            table.pop(key, None)
        else:
            table[key] = val
    return sorted(table.items(), key=lambda pair: pair[0])


def _merge_seam(
    store: BlockStore,
    left_child: ProllyChild,
    right_child: ProllyChild,
    *,
    level: int,
    schema_id: int,
    mask: int,
    has_right: bool,
) -> tuple[list[ProllyChild], bool]:
    """Repair a missing boundary between adjacent *left_child* and *right_child*."""
    l_node = _load_node(store, left_child.child)
    r_node = _load_node(store, right_child.child)
    if isinstance(l_node, ProllyLeaf) and isinstance(r_node, ProllyLeaf):
        merged = list(l_node.entries) + list(r_node.entries)
        if has_right and not _is_boundary(0, merged[-1][0], mask=mask):
            return ([_store_leaf(store, schema_id, merged)], True)
        return (_chunk_leaves(store, schema_id, merged, mask=mask), False)
    assert isinstance(l_node, ProllyInternal) and isinstance(r_node, ProllyInternal)
    acc = list(l_node.children[:-1])
    pending = l_node.children[-1]
    r_children = list(r_node.children)
    needs = not _is_boundary(level - 1, pending.max_key, mask=mask)
    for r_idx, r_item in enumerate(r_children):
        if not needs:
            acc.append(pending)
            acc.extend(r_children[r_idx:])
            break
        item_has_right = r_idx < len(r_children) - 1 or has_right
        seam, needs = _merge_seam(
            store,
            pending,
            r_item,
            level=level - 1,
            schema_id=schema_id,
            mask=mask,
            has_right=item_has_right,
        )
        acc.extend(seam[:-1])
        pending = seam[-1]
    else:
        acc.append(pending)
    if needs:
        return ([_store_internal(store, schema_id, level, acc)], True)
    if has_right and not _is_boundary(level, acc[-1].max_key, mask=mask):
        return ([_store_internal(store, schema_id, level, acc)], True)
    return (_chunk_level(store, schema_id, level, acc, mask=mask), False)


def _mutate_node(
    store: BlockStore,
    node: ProllyNode,
    muts: Sequence[tuple[bytes, cbor.Value | _MissingType]],
    *,
    mask: int,
    has_right: bool,
) -> tuple[list[ProllyChild], bool]:
    """Apply sorted *muts* to *node*.

    Returns `(replacement_children_at_node_level, needs_merge_with_right)`.
    """
    if isinstance(node, ProllyLeaf):
        merged = _apply_leaf_mutations(node.entries, muts)
        if not merged:
            return ([], False)
        last_key = merged[-1][0]
        if has_right and not _is_boundary(0, last_key, mask=mask):
            return ([_store_leaf(store, node.schema_id, merged)], True)
        return (_chunk_leaves(store, node.schema_id, merged, mask=mask), False)

    # Route sorted mutations into overlapping child buckets.
    children = list(node.children)
    buckets: dict[int, list[tuple[bytes, cbor.Value | _MissingType]]] = {}
    child_idx = 0
    last_idx = len(children) - 1
    for key, val in muts:
        while child_idx < last_idx and key > children[child_idx].max_key:
            child_idx += 1
        buckets.setdefault(child_idx, []).append((key, val))

    new_children: list[ProllyChild] = []
    pending_merge: ProllyChild | None = None
    for idx, child in enumerate(children):
        child_muts = buckets.get(idx)
        if child_muts is None and pending_merge is None:
            new_children.append(child)
            continue
        c_has_right = idx < last_idx or has_right
        if child_muts is not None:
            c_node = _load_node(store, child.child)
            sub_res, sub_needs = _mutate_node(
                store, c_node, child_muts, mask=mask, has_right=c_has_right
            )
        else:
            sub_res, sub_needs = ([child], False)
        if not sub_res:
            continue
        if pending_merge is not None:
            seam, seam_needs = _merge_seam(
                store,
                pending_merge,
                sub_res[0],
                level=node.level - 1,
                schema_id=node.schema_id,
                mask=mask,
                has_right=len(sub_res) > 1 or c_has_right,
            )
            sub_res = seam + sub_res[1:]
            if len(sub_res) == 1:
                sub_needs = seam_needs
            pending_merge = None
        if sub_needs and idx < last_idx:
            new_children.extend(sub_res[:-1])
            pending_merge = sub_res[-1]
            continue
        if sub_needs and idx == last_idx and has_right:
            new_children.extend(sub_res)
            return (
                [_store_internal(store, node.schema_id, node.level, new_children)],
                True,
            )
        new_children.extend(sub_res)

    if pending_merge is not None:
        new_children.append(pending_merge)
        if has_right:
            return (
                [_store_internal(store, node.schema_id, node.level, new_children)],
                True,
            )
    if not new_children:
        return ([], False)
    if has_right and not _is_boundary(node.level, new_children[-1].max_key, mask=mask):
        return (
            [_store_internal(store, node.schema_id, node.level, new_children)],
            True,
        )
    return (
        _chunk_level(store, node.schema_id, node.level, new_children, mask=mask),
        False,
    )


def apply_mutations(
    store: BlockStore,
    root: bytes,
    mutations: Mapping[bytes, cbor.Value | _MissingType],
    *,
    mask: int = DEFAULT_BOUNDARY_MASK,
) -> bytes:
    """Apply batched key mutations in O(k log N), yielding the canonical root."""
    if not mutations:
        return root
    node = _load_node(store, root)
    ordered = sorted(mutations.items(), key=lambda pair: pair[0])
    replacements, _ = _mutate_node(store, node, ordered, mask=mask, has_right=False)
    if not replacements:
        return _empty_root(store, node.schema_id)
    if isinstance(node, ProllyLeaf):
        return _collapse_children(store, node.schema_id, 0, replacements, mask=mask)
    if len(replacements) == 1:
        # Collapse single-child internal levels until leaf or >= 2 children.
        cur_digest = replacements[0].child
        while True:
            cur_node = _load_node(store, cur_digest)
            if isinstance(cur_node, ProllyInternal) and len(cur_node.children) == 1:
                cur_digest = cur_node.children[0].child
            else:
                return cur_digest
    return _collapse_children(
        store, node.schema_id, node.level, replacements, mask=mask
    )


class ProllyMapEditor:
    """Accumulates puts and deletes and commits them in one canonical batch."""

    def __init__(
        self,
        store: BlockStore,
        root: bytes,
        *,
        mask: int = DEFAULT_BOUNDARY_MASK,
    ) -> None:
        self._store = store
        self._root = root
        self._mask = mask
        self._pending: dict[bytes, cbor.Value | _MissingType] = {}

    def put(self, key: bytes, value: cbor.Value) -> None:
        self._pending[key] = value

    def delete(self, key: bytes) -> None:
        self._pending[key] = _MISSING

    def commit(self) -> bytes:
        """Apply all buffered mutations and return the new root digest."""
        if not self._pending:
            return self._root
        self._root = apply_mutations(
            self._store, self._root, self._pending, mask=self._mask
        )
        self._pending.clear()
        return self._root


def _diff_leaf_streams(
    old_it: Iterator[tuple[bytes, cbor.Value]],
    new_it: Iterator[tuple[bytes, cbor.Value]],
) -> Iterator[DiffEntry]:
    old_cur = next(old_it, None)
    new_cur = next(new_it, None)
    while old_cur is not None or new_cur is not None:
        if old_cur is None:
            assert new_cur is not None
            yield DiffEntry(new_cur[0], "added", None, new_cur[1])
            new_cur = next(new_it, None)
        elif new_cur is None or old_cur[0] < new_cur[0]:
            yield DiffEntry(old_cur[0], "removed", old_cur[1], None)
            old_cur = next(old_it, None)
        elif new_cur[0] < old_cur[0]:
            yield DiffEntry(new_cur[0], "added", None, new_cur[1])
            new_cur = next(new_it, None)
        else:
            if old_cur[1] != new_cur[1]:
                yield DiffEntry(old_cur[0], "modified", old_cur[1], new_cur[1])
            old_cur = next(old_it, None)
            new_cur = next(new_it, None)


def _diff_fast(
    store: BlockStore,
    old_root: bytes,
    new_root: bytes,
) -> Iterator[DiffEntry]:
    """Subtree-skipping O(k log N) diff between two `ProllyMap` roots."""
    if old_root == new_root:
        return
    old_node = _load_node(store, old_root)
    new_node = _load_node(store, new_root)

    if isinstance(old_node, ProllyLeaf) and isinstance(new_node, ProllyLeaf):
        yield from _diff_leaf_streams(iter(old_node.entries), iter(new_node.entries))
        return

    # Align internal node children by exact `(prev_max, max_key, digest)` spans.
    # Descend equal-height internal nodes directly to stay O(k log N) without
    # scanning skipped leaf subtrees.
    if (
        isinstance(old_node, ProllyInternal)
        and isinstance(new_node, ProllyInternal)
        and old_node.level == new_node.level
    ):
        oc = old_node.children
        nc = new_node.children
        i = 0
        j = 0
        while i < len(oc) or j < len(nc):
            if i < len(oc) and j < len(nc):
                o_lo = None if i == 0 else oc[i - 1].max_key
                n_lo = None if j == 0 else nc[j - 1].max_key
                if (
                    o_lo == n_lo
                    and oc[i].max_key == nc[j].max_key
                    and oc[i].child == nc[j].child
                ):
                    i += 1
                    j += 1
                    continue
                if oc[i].max_key == nc[j].max_key and o_lo == n_lo:
                    yield from _diff_fast(store, oc[i].child, nc[j].child)
                    i += 1
                    j += 1
                    continue
            # Advance both cursors until their merged spans re-synchronize at max_key.
            o_digests: list[bytes] = []
            n_digests: list[bytes] = []
            o_end: bytes | None = None
            n_end: bytes | None = None
            if i < len(oc):
                o_digests.append(oc[i].child)
                o_end = oc[i].max_key
                i += 1
            if j < len(nc):
                n_digests.append(nc[j].child)
                n_end = nc[j].max_key
                j += 1
            while o_end is not None and n_end is not None and o_end != n_end:
                if o_end < n_end:
                    if i >= len(oc):
                        break
                    o_digests.append(oc[i].child)
                    o_end = oc[i].max_key
                    i += 1
                else:
                    if j >= len(nc):
                        break
                    n_digests.append(nc[j].child)
                    n_end = nc[j].max_key
                    j += 1
            if o_end is not None and n_end is not None and o_end != n_end:
                # Reached end of one side; drain remaining children on the other.
                while i < len(oc):
                    o_digests.append(oc[i].child)
                    i += 1
                while j < len(nc):
                    n_digests.append(nc[j].child)
                    j += 1
            yield from _diff_leaf_streams(
                _iter_chain(store, o_digests),
                _iter_chain(store, n_digests),
            )
        return

    yield from _diff_leaf_streams(
        range_iter(store, old_root),
        range_iter(store, new_root),
    )


def _iter_chain(
    store: BlockStore, digests: Sequence[bytes]
) -> Iterator[tuple[bytes, cbor.Value]]:
    for d in digests:
        yield from range_iter(store, d)


def diff(store: BlockStore, old_root: bytes, new_root: bytes) -> Iterator[DiffEntry]:
    """Yield `DiffEntry` records transforming *old_root* into *new_root*."""
    yield from _diff_fast(store, old_root, new_root)


def merge(
    store: BlockStore,
    base_root: bytes,
    left_root: bytes,
    right_root: bytes,
    *,
    policy: MergePolicy = "conflict",
    conflict_resolver: ConflictResolver | None = None,
    mask: int = DEFAULT_BOUNDARY_MASK,
) -> bytes:
    """Three-way merge *left_root* and *right_root* against *base_root*.

    Identical subtrees fast-forward with zero reads. True key conflicts follow
    *policy*: `"lww"`, `"write-once"`, `"conflict"`, or `"map-union"`.
    """
    if left_root == right_root or right_root == base_root:
        return left_root
    if left_root == base_root:
        return right_root

    left_diffs: dict[bytes, DiffEntry] = {
        d.key: d for d in diff(store, base_root, left_root)
    }
    right_diffs: dict[bytes, DiffEntry] = {
        d.key: d for d in diff(store, base_root, right_root)
    }
    muts: dict[bytes, cbor.Value | _MissingType] = {}

    for key in sorted(set(left_diffs) | set(right_diffs)):
        ld = left_diffs.get(key)
        rd = right_diffs.get(key)
        if rd is None:
            assert ld is not None
            muts[key] = _MISSING if ld.kind == "removed" else ld.new_value
            continue
        if ld is None:
            muts[key] = _MISSING if rd.kind == "removed" else rd.new_value
            continue
        if ld.kind == rd.kind and ld.new_value == rd.new_value:
            muts[key] = _MISSING if ld.kind == "removed" else ld.new_value
            continue
        if ld.kind == "removed" or rd.kind == "removed":
            if policy == "lww":
                muts[key] = _MISSING if rd.kind == "removed" else rd.new_value
                continue
            raise FormatError(
                f"3-way merge delete/modify conflict on key {key!r}",
                code="merge_conflict",
            )
        assert ld.new_value is not None and rd.new_value is not None
        if policy == "lww":
            muts[key] = rd.new_value
        elif policy == "write-once":
            raise FormatError(
                f"write-once merge conflict on key {key!r}",
                code="merge_conflict",
            )
        elif policy == "map-union":
            if (
                type(ld.new_value) is bytes
                and len(ld.new_value) == DIGEST_SIZE
                and (type(rd.new_value) is bytes and len(rd.new_value) == DIGEST_SIZE)
            ):
                nested_base = (
                    ld.old_value
                    if type(ld.old_value) is bytes and len(ld.old_value) == DIGEST_SIZE
                    else _empty_root(store, SCHEMA_GENERIC)
                )
                muts[key] = merge(
                    store,
                    nested_base,
                    ld.new_value,
                    rd.new_value,
                    policy="map-union",
                    mask=mask,
                )
            else:
                muts[key] = rd.new_value
        else:
            if conflict_resolver is not None:
                muts[key] = conflict_resolver(
                    key, ld.old_value, ld.new_value, rd.new_value
                )
            elif (
                type(ld.new_value) is bytes
                and len(ld.new_value) == DIGEST_SIZE
                and type(rd.new_value) is bytes
                and len(rd.new_value) == DIGEST_SIZE
            ):
                muts[key] = sorted((ld.new_value, rd.new_value))
            else:
                raise FormatError(
                    f"merge conflict on key {key!r}",
                    code="merge_conflict",
                )

    return apply_mutations(store, base_root, muts, mask=mask)


def write_directory(
    store: BlockStore,
    entries: Sequence[TreeEntry],
    *,
    mask: int = DEFAULT_BOUNDARY_MASK,
) -> tuple[int, bytes]:
    """Persist *entries* as flat `SRT1` if small, or `SRP1` (`schema_id = 1`)."""
    ordered = sorted(entries, key=lambda entry: entry.name.encode("utf-8"))
    if len(ordered) <= MAX_FLAT_TREE_ENTRIES:
        raw = Tree(entries=tuple(ordered)).encode() if len(ordered) == 0 else None
        if raw is None:
            candidate = cbor.encode(
                [
                    MAGIC_TREE,
                    len(ordered),
                    Tree(entries=tuple(ordered)).byte_total,
                    [entry.to_cbor_list() for entry in ordered],
                ]
            )
            if len(candidate) <= MAX_FLAT_TREE_BYTES:
                raw = candidate
        if raw is not None:
            return (KIND_TREE, store.put_node(raw))
    pairs: list[tuple[bytes, cbor.Value]] = [
        (entry.name.encode("utf-8"), entry.to_prolly_value()) for entry in ordered
    ]
    return (
        KIND_LARGE_DIR,
        build_from_sorted(store, pairs, schema_id=SCHEMA_DIRECTORY, mask=mask),
    )


def iter_directory(store: BlockStore, root_digest: bytes) -> Iterator[TreeEntry]:
    """Iterate `TreeEntry` objects from either a flat `SRT1` or `SRP1` directory."""
    raw = store.get_node(root_digest)
    decoded = cbor.decode(raw)
    if type(decoded) is list and decoded and decoded[0] == MAGIC_TREE:
        yield from Tree.decode(raw).entries
        return
    for key, val in range_iter(store, root_digest):
        yield TreeEntry.from_prolly_entry(key, val)


def update_directory(
    store: BlockStore,
    root_digest: bytes,
    *,
    puts: Sequence[TreeEntry] = (),
    deletes: Sequence[str] = (),
    mask: int = DEFAULT_BOUNDARY_MASK,
) -> tuple[int, bytes]:
    """Update a flat or prolly directory, promoting/demoting across thresholds."""
    by_name: dict[str, TreeEntry] = {
        entry.name: entry for entry in iter_directory(store, root_digest)
    }
    for name in deletes:
        by_name.pop(name, None)
    for entry in puts:
        by_name[entry.name] = entry
    return write_directory(store, list(by_name.values()), mask=mask)


prolly_apply_mutations = apply_mutations
prolly_build_from_sorted = build_from_sorted
prolly_diff = diff
prolly_get = get
prolly_merge = merge
prolly_range_iter = range_iter
