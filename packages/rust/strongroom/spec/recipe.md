# Recipes (`SRR1`)

A recipe describes a reconstructed byte stream as a deterministic CBOR array:

```text
[b"SRR1", total_size: uint, chunker: tstr / null, segments: [+ segment]]
```

`total_size` equals the sum of segment span lengths. `segments` is non-empty.

## Segment Kinds

- `[0, digest, size]`: full chunk object (`size >= 1`).
- `[1, digest, offset, size]`: byte slice inside an object (`size >= 1`).
- `[2, data]`: non-empty inline literal bytes (such as ZIP framing headers).
- `[3, size]`: sparse zero-filled hole (`size >= 1`).
- `[4, digest, span_size]`: nested child `SRR1` recipe for `O(log N)` seeking.

## Nesting

A read follows at most `64` nested `[4, digest, span_size]` segments below the
root recipe and refuses a deeper one with `max_depth`.

## Sizes

Every length is checked before the bytes it covers are written to a file. The
`total_size` of a recipe equals the `size` of the tree entry that names it, the
`total_size` of a child recipe equals its `span_size`, and the length of a
`[0, digest, size]` object equals its `size`. A difference is refused with
`size_mismatch`. So the size in a tree entry limits how much a checkout writes.
