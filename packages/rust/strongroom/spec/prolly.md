# Prolly Maps (`SRP1`)

`ProllyNode` (`SRP1`) is a content-addressed sorted map keyed by raw byte
strings with rolling-hash boundaries determined solely by `(level, key)`.
Value updates never shift node boundaries, and insertion order never changes
the root digest.

## Node Shapes

- Leaf (`level = 0`): `[b"SRP1", map_kind, 0, [[key, value], ...]]` with
  strictly increasing `key` bytes.
- Internal (`1 <= level <= 255`):
  `[b"SRP1", map_kind, level, [[max_key, child_digest, subtree_count, subtree_bytes], ...]]`
  with at least one child, strictly increasing `max_key`, and
  `subtree_count >= 1`. `subtree_count` is the number of entries below the
  child, and `subtree_bytes` is the sum of their key lengths and encoded value
  lengths.

## Reading a Child

A node can come from another machine, so a reader checks each child it opens
against the row that names it, and refuses the map when one of these is false:

- The child has the parent's `map_kind`, and its `level` is the parent's
  `level` minus one (`invalid_format`).
- The child's last key is the row's `max_key`, and its first key sorts after
  the `max_key` of the row before it (`invalid_key`).
- The child's entry count and byte total are the row's `subtree_count` and
  `subtree_bytes` (`size_mismatch`).

The totals of one node add up to at most 64 bits (`out_of_range`). These rules
make every key reachable by one path only, and the root's level bounds the
depth of every walk.

Zero-copy borrowed readers (`ProllyNodeRef<'a>`) scan entries sequentially via
`livery_cbor::Reader<'a>` with zero heap allocations and early exit once
`entry_key >= target`; across large maps and directories, `SRP1` tree height
provides `O(log N)` block reads.

## Map Kinds (`MapKind`)

- `0` (`MapKind::Generic`): generic sorted map (`bstr -> any`).
- `1` (`MapKind::Directory`): large directory (`name_utf8 -> tree entry tail`).
  Algebraic `KIND_CONFLICT` entries encode as `[6, removes, adds]` where each
  term is a nameless non-conflict entry tail (`[kind, ...]`).
- `2` (`MapKind::Refs`): ref namespace (`ref_key_utf8 -> [+ [digest: bstr(32),
  ?meta: non_empty_map]]`). Every ref value is a non-empty array of candidates
  strictly sorted in canonical CBOR byte order with no duplicates (`len == 1` is
  a clean ref; `len >= 2` is a conflict preserving per-candidate metadata).
- `3` (`MapKind::BlobMap`): blob map (`bstr -> 32-byte object digest`).

Parent-pointer aggregates enable `O(log N)` positional `rank(i)` alongside
`O(log N)` lookup and range scan. `diff` and the 3-way `merge` skip children
that both sides share, which costs `O(k log N)` for `k` changed entries between
roots of equal level. Roots of different levels share no level to compare, so a
diff between them reads both maps in full.

A `map-union` merge follows at most 32 maps nested as values of other maps and
refuses a deeper nesting (`max_depth`).
