# Compression

Pack entries carry one of four encoding codes:

- `0` (`plain`): raw uncompressed bytes. Used when input is empty or trial
  `zstd` saves less than `min_savings_pct` (default `5%`).
- `1` (`zstd`): standalone zstd frame (default level `3`).
- `2` (`zstd-dict`): zstd frame compressed with a trained dictionary object
  stored in the same pack and named by `ref_digest`.
- `3` (`zstd-delta`): zstd frame compressed with a raw prefix object named by
  `ref_digest` (stored in the same pack for `flags == 0` packs, or either in the
  same pack or already present in the receiver's store for wire-only
  `PACK_FLAG_THIN` packs).

## Window Bounds for `zstd-delta`

- **Encoder (`compress_zstd_delta`):** Sets `WindowLog` to
  `ceil(log2(prefix.len() + data.len())).clamp(10, 24)` and enables
  long-distance matching (`EnableLongDistanceMatching(true)`) whenever
  `prefix.len() + data.len() > 1 MiB` so matches across `1..8 MiB` blobs are not
  clipped by level-3 default windows.
- **Decoder (`decompress_zstd_delta`):** Bounds `WindowLogMax(24)` (`16 MiB`) so
  untrusted wire packs cannot trigger `128 MiB` (`windowLog = 27`) per-frame
  allocations.

## Window Bounds for `zstd` and `zstd-dict`

Writers use a window of at most `16 MiB` (`WindowLog = 24`) at every level, because
the pure-Rust decoder refuses larger ones. This changes levels `20` to `22`
only, whose default window is larger.

## Dictionaries

A `zstd-dict` base that is at least 8 bytes long and starts with the magic
`37 A4 30 EC` is a formatted dictionary, and readers refuse a malformed one with
`compression_error`. Any other base is raw content.

Each call creates its own zstd context. Compiled dictionaries are cached for the
process by the SHA-256 of their bytes, and encoder dictionaries by their level
too. Each of the two caches keeps at most `32` dictionaries and `16 MiB`, and
drops the one that was used longest ago.
