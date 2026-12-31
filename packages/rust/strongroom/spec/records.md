# Control Records

All control and index records encode as deterministic CBOR maps with raw
32-byte `bstr(32)` digests and `u64` Unix epoch nanosecond integer timestamps
(`at_ns`, `epoch_ns`, `pruned_at_ns`, `synced_at_ns`; Strongroom never persists
text timestamps):

- `Tombstone` (`objects/<alg>/<xx>/<rest>.tombstone`): `digest`, `at_ns`,
  `by_kind`, `by_value`, `reason`, optional `superseded_by`.
- `TierListing`: `store_id` (16 bytes), sorted unique `packs`, sorted unique
  `loose` digests, optional `pack_sizes: {tstr: uint}` (every key must appear
  in `packs`; `write_listing` emits it when `include_pack_sizes = true`).
- `WriterLease` (`index/writers/<id>.cbor`): `writer_id`, `pid`, `epoch_ns`,
  `token`, optional `proc_start: uint`. Paired with an append-only
  `index/writers/<id>.roots` file of raw 32-byte digests recording existing
  objects reused or referenced by an uncommitted `WriteBatch`.
- `PrunedCut` (`index/pruned/<ns_hex>--<ver_hex>.cbor`): `version_digest`,
  `namespace`, `pruned_at_ns` (scoped strictly to `namespace`).
- `ViewMarker` (`.strongroom-view`): `view_id`, `root`, `store_id`, `writable`,
  optional sorted `paths: [tstr]` for sparse checkouts, optional `conflicts:
  {rel_path: {adds: [term...], removes: [term...], ?marker_digest: bstr(32)}}`
  (omitted when empty).
- `ViewRecord` (`index/views/<id>.cbor`): `id`, canonical absolute `at`, `tree`
  (raw `bstr(32)`), `writable`, optional sorted `paths: [tstr]`, optional
  `conflicts` map matching `ViewMarker.conflicts` (omitted when empty). Per-rung
  materialisation counts are returned directly as `ViewStats` from `Store::view()`
  and `View::update()` rather than persisted in `ViewRecord`.
- Stat cache (`index/stat/<sha256(resolved_at)>.cbor`): `{synced_at_ns: uint,
  entries: {rel_path: [size, mtime_ns, ctime_ns, ino, digest, flags]}}` (`bit 0`
  executable, `bit 1` `SRR1` chunked). A cache hit requires
  `mtime_ns < synced_at_ns` plus matching size, exec bit, `mtime_ns`, and
  `(ctime_ns, ino)` when `ino != 0`.

Subject kinds are `person`, `call`, `receipt`, and `code`.
