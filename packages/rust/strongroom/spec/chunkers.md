# Chunkers

Strongroom defines two deterministic chunking strategies returning contiguous
`(offset, size)` ranges covering the full input buffer. An empty input has no ranges.

- `fixed`: equal chunks of `chunk_size >= 4096` (default `65536`), with a
  shorter final tail when the input length is not divisible by `chunk_size`.
- `fastcdc`: content-defined chunks with the cuts of FastCDC 2020 (Xia et al., "The
  Design of Fast Content-Defined Chunking for Data Deduplication Based Storage Systems",
  IEEE TPDS 31(9)) at normalization level 2.

A reader of a recipe never runs a chunker, so a store reads files that were cut by any
chunker.

## `fastcdc` Sizes

`4096 <= min_size < avg_size < max_size`, with defaults `16384`, `65536` and `262144`.
`avg_size` is a power of two and at most `4194304`. `min_size` and `max_size` are even.
Any other value is refused with `invalid_chunk_size`.

## `fastcdc` Gear Table

`GEAR` has 256 unsigned 64-bit entries. `GEAR[b]` is the first 8 bytes, big-endian, of
the MD5 digest of byte `b` repeated 64 times. MD5 only makes the table reproducible, and
nothing depends on its security. `vectors/chunkers.json` has the SHA-256 digest of the
256 entries written big-endian in order.

## `fastcdc` Masks

With `n = log2(avg_size)`, `mask_s` is the mask with `n + 2` one bits and `mask_l` the
mask with `n - 2` one bits.

| One bits | Mask |
| --- | --- |
| 11 | `0x0000d90003530000` |
| 12 | `0x0000d90103530000` |
| 13 | `0x0000d90303530000` |
| 14 | `0x0000d90313530000` |
| 15 | `0x0000d90f03530000` |
| 16 | `0x0000d90303537000` |
| 17 | `0x0000d90703537000` |
| 18 | `0x0000d90707537000` |
| 19 | `0x0000d91707537000` |
| 20 | `0x0000d91747537000` |
| 21 | `0x0000d91767537000` |
| 22 | `0x0000d93767537000` |
| 23 | `0x0000d93777537000` |
| 24 | `0x0000d93777577000` |

Each byte shifts the hash left by one bit, so bit `k` of the hash depends on the last
`k + 1` bytes. Every mask has bit 47 as its highest bit, so a cut depends on 48 bytes.
A mask of the lowest bits gives chunks of the same average size that deduplicate worse.
The masks are the constants of the `fastcdc` Rust crate.

## `fastcdc` Cuts

The length of the next chunk, where `data` is the rest of the input and all arithmetic
is modulo `2^64`:

```text
if len(data) <= min_size: return len(data)
end    = min(len(data), max_size)
normal = min(avg_size, end)
hash   = 0
for i in min_size .. (end rounded down to even) - 1:
    hash = (hash << 1) + GEAR[data[i]]
    mask = mask_s if i < (normal rounded down to even) else mask_l
    if hash & mask == 0: return i
return end
```

The byte at `i` completes the match and is the first byte of the next chunk. Each chunk
starts with `hash = 0`. An implementation can hash two bytes per step, as the paper
describes, with the same cuts.

## Vectors

`vectors/chunkers.json` gives the chunk sizes in order for an input of `input_len` bytes:

- `zeros`: every byte is zero.
- `counter`: the SHA-256 digests of `"strongroom-chunker-vector:" || i`, for `i = 0, 1,
  2, ...` as 8 bytes big-endian, concatenated and cut off at `input_len`.
