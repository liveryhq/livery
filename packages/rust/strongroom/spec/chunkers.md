# Chunkers

Strongroom defines two deterministic chunking strategies returning contiguous
`(offset, size)` ranges covering the full input buffer.

- `fixed`: equal chunks of `chunk_size >= 4096` (default `65536`), with a
  shorter final tail when the input length is not divisible by `chunk_size`.
- `fastcdc`: normalized FastCDC with `4096 <= min_size < avg_size < max_size`
  and power-of-two `avg_size` (defaults `16384`, `65536`, `262144`).

The 256-entry 64-bit gear table is derived from
`SHA-256("strongroom-fastcdc-gear-v1:" || byte)[:8]` big-endian and pinned by
its SHA-256 digest in `vectors/chunkers.json`.
