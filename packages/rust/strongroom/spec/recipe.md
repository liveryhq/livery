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

A writer of a chunked file splits the list of its chunks into groups, so that a read
opens a few small recipes and an edit replaces a few small recipes. The list of level 0
is the file's `[0, digest, size]` segments in order.

1. Walk the list and add each segment to the current group. The group ends after a
   segment when it has 1,024 segments, or when it has at least 64 and the last byte of
   that segment's `digest` is zero. The end of the list ends the last group.
2. Store each group as a recipe with the file's `chunker`.
3. If there is one group, its recipe is the root. Otherwise the list of the next level has
   one `[4, digest, span_size]` segment for each group in order. Go to step 1.

A group has about 320 segments on average, and its recipe is at most 48 KiB. The groups
depend only on the chunks, so the same chunks give the same root. After an inserted
chunk, the groups are the same again from the next place where both lists end a group,
usually within one or two groups. A file of at most 64 chunks has one recipe.

A reader accepts any nesting, so a recipe can also list every chunk in one level. A read
follows at most `64` nested `[4, digest, span_size]` segments below the
root recipe and refuses a deeper one with `max_depth`.

## Sizes

Every length is checked before the bytes it covers are written to a file. The
`total_size` of a recipe equals the `size` of the tree entry that names it, the
`total_size` of a child recipe equals its `span_size`, and the length of a
`[0, digest, size]` object equals its `size`. A difference is refused with
`size_mismatch`. So the size in a tree entry limits how much a checkout writes.

## Vectors

`vectors/recipe.json` has encoded recipes in `cases`, refused ones in `refusals`, and in
`nesting` the root digest of files with `segment_count` chunks. Chunk `i` has the digest
SHA-256 of `"strongroom-recipe-vector:" || i`, with `i` as 8 bytes big-endian, the size
`16384 + (i * 7919) mod 245761`, and the chunker `fastcdc`. In a `repeated` file, every
chunk is chunk `0`. The root is in the `sha256` address space.
