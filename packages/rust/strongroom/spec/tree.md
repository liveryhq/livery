# Flat Trees (`SRT1`)

A flat directory tree encodes as a deterministic CBOR 4-element array:

```text
[b"SRT1", entry_count: uint, byte_total: uint, entries: [* tree_entry]]
```

- `entry_count` equals `len(entries)` and is at most `256`.
- Total encoded byte length is at most `16384` bytes; larger directories use
  [prolly.md](prolly.md) `MapKind::Directory` (`map_kind = 1`).
- Entries are strictly sorted by UTF-8 bytes of `name`, with no duplicates.
- `byte_total` equals the sum of `size` across sized entry kinds.
- Zero-copy borrowed readers (`TreeRef<'a>`) scan entries sequentially via
  `livery_cbor::Reader<'a>` with zero heap allocations and early exit once
  `entry_key >= target`.
- Directory diffing and 3-way conflict-preserving merging are specified in
  [merge.md](merge.md).

## Entry Kinds

- `0` blob, `1` executable blob, `2` flat tree, `4` version, `5` large dir,
  `7` chunked blob (`SRR1` recipe), `8` chunked executable (`SRR1` recipe):
  `[kind, name, size, digest, ?aliases]`. `aliases`, when present, is non-empty.
  For `7` and `8`, `size` is the logical unchunked byte length and `digest`
  names the `SRR1` recipe object; `0` and `1` always name raw unexpanded leaf
  blobs regardless of payload bytes.
- `3` symlink: `[3, name, target]` (relative, NFC, no NUL).
- `6` conflict: `[6, name, removes, adds]` where `removes` and `adds` are arrays
  of nameless non-conflict entry tails (`[kind, ...]`, identical to `SRP1`
  `map_kind = 1` values). Invariants: `len(adds) >= 1`,
  `len(removes) + len(adds) >= 2`, `removes` and `adds` are each sorted in
  non-decreasing canonical CBOR byte order, and the two multisets are disjoint.
- `16` block device, `17` char device: `[kind, name, major, minor]`.
- `18` FIFO, `19` socket, `20` whiteout: `[kind, name]`.

## Nesting Limit

A walk over a directory tree (diff, merge, and the required annotation check)
follows at most `1,024` levels below the root and refuses a
deeper tree (`max_depth`). Walks keep their open directories on the heap, so the
depth of a tree never reaches the thread's stack.
