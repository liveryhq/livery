# Flat Trees (`SRT1`)

A flat directory tree encodes as a deterministic CBOR 4-element array:

```text
[b"SRT1", entry_count: uint, byte_total: uint, entries: [* tree_entry]]
```

- `entry_count` equals `len(entries)` and is at most `256`.
- Total encoded byte length is at most `16384` bytes; larger directories use
  [prolly.md](prolly.md) `schema_id = 1`.
- Entries are strictly sorted by UTF-8 bytes of `name`, with no duplicates.
- `byte_total` equals the sum of `size` across sized entry kinds.

## Entry Kinds

- `0` blob, `1` executable blob, `2` flat tree, `4` version, `5` large dir:
  `[kind, name, size, digest, ?aliases]`. `aliases`, when present, is non-empty.
- `3` symlink: `[3, name, target]` (relative, NFC, no NUL).
- `6` conflict: `[6, name, removes, adds]` where `removes` and `adds` are arrays
  of nameless non-conflict entry tails (`[kind, ...]`, identical to `SRP1`
  `schema_id = 1` values). Invariants: `len(adds) >= 1`,
  `len(removes) + len(adds) >= 2`, `removes` and `adds` are each sorted in
  non-decreasing canonical CBOR byte order, and the two multisets are disjoint.
- `16` block device, `17` char device: `[kind, name, major, minor]`.
- `18` FIFO, `19` socket, `20` whiteout: `[kind, name]`.
