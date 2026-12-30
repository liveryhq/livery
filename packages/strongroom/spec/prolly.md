# Prolly Maps (`SRP1`)

`ProllyNode` (`SRP1`) is a content-addressed sorted map keyed by raw byte
strings with rolling-hash boundaries determined solely by `(level, key)`.
Value updates never shift node boundaries, and insertion order never changes
the root digest.

## Node Shapes

- Leaf (`level = 0`): `[b"SRP1", schema_id, 0, [[key, value], ...]]` with
  strictly increasing `key` bytes.
- Internal (`1 <= level <= 255`):
  `[b"SRP1", schema_id, level, [[max_key, child_digest, subtree_count, subtree_bytes], ...]]`
  with at least one child, strictly increasing `max_key`, and
  `subtree_count >= 1`.

## Schemas

- `0`: generic sorted map (`bstr -> any`).
- `1`: large directory (`name_utf8 -> tree entry tail`). Algebraic
  `KIND_CONFLICT` entries encode as `[6, removes, adds]` where each term is a
  nameless non-conflict entry tail (`[kind, ...]`).
- `2`: ref namespace (`ref_key_utf8 -> digest | sorted conflict list`).
- `3`: blob map (`bstr -> 32-byte object digest`).

Parent-pointer aggregates enable `O(log N)` positional `rank(i)` alongside
`O(log N)` lookup, range scan, and `O(k log N)` subtree-skipping `diff` and
3-way `merge`.
