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
  `subtree_count >= 1`.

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
`O(log N)` lookup, range scan, and `O(k log N)` subtree-skipping `diff` and
3-way `merge`.
