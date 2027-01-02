# Policies

Each ref namespace carries an orthogonal `NamespaceConfig` CBOR map:

- `mutation`: `"write-once" | "monotone" | "volatile"`.
- `merge`: `"lww" | "conflict" | "map-union"`.
- `history`: `"full" | "window" | "none"` (`history_window >= 1` required if
  and only if `history = "window"`).
- `durability`: `"full"` (`F_FULLFSYNC` on macOS, `fsync` elsewhere), `"os"`
  (seal-before-ref and atomic replace without hardware barrier), or `"none"`.
  It covers what the store holds. The files of a view are copies and are never
  flushed.
- `profile`: `"portable" | "permissive"`.
- `required_annotations`: optional sorted unique list of claim keys required
  across every entry before committing to the namespace.

`StoragePolicy` pairs store defaults (`pack_threshold = 65536`,
`pack_target = 67108864`, `min_savings_pct = 5`, `zstd_level = 3`, optional
opt-in `chunk_threshold` omitted on the wire when `None`;
`DEFAULT_CHUNK_THRESHOLD = 4194304` is provided as a recommended opt-in value)
with a default `NamespaceConfig`. A policy outside these bounds is refused:
`pack_target >= 4096`, `min_savings_pct <= 100`, `zstd_level` from 1 to 22, and
`chunk_threshold >= 1` when it is present.
