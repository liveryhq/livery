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

Readers reuse thread-local `zstd` decompression contexts and cache decoded
dictionaries keyed by SHA-256 of their bytes.
