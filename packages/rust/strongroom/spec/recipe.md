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
