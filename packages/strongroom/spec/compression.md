# Compression

Pack entries carry one of four encoding codes:

- `0` (`plain`): raw uncompressed bytes. Used when input is empty or trial
  `zstd` saves less than `min_savings_pct` (default `5%`).
- `1` (`zstd`): standalone zstd frame (default level `3`).
- `2` (`zstd-dict`): zstd frame compressed with a trained dictionary object
  stored in the same pack and named by `ref_digest`.
- `3` (`zstd-delta`): zstd frame compressed with a raw prefix object stored in
  the same pack and named by `ref_digest`.

Readers reuse thread-local `zstd` decompression contexts and cache decoded
dictionaries keyed by SHA-256 of their bytes.
