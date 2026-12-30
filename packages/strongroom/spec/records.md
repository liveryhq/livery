# Control Records

All control and index records encode as deterministic CBOR maps with raw
32-byte `bstr(32)` digests and exact 20-byte ASCII RFC 3339 UTC `Z` timestamps
(`YYYY-MM-DDTHH:MM:SSZ`, rejecting fractional seconds, offsets, and lowercase
`t`/`z`):

- `Tombstone` (`objects/<alg>/<xx>/<rest>.tombstone`): `digest`, `at_ns`,
  `by_kind`, `by_value`, `reason`, optional `superseded_by`.
- `TierListing`: `store_id` (16 bytes), sorted unique `packs`, sorted unique
  `loose` digests, optional `pack_sizes: {tstr: uint}` (every key must appear
  in `packs`; `build_listing`/`write_listing` emit it when
  `include_pack_sizes=True`).
- `WriterLease` (`index/writers/<id>.cbor`): `writer_id`, `pid`, `epoch_ns`,
  `token`, optional `proc_start: uint` (also allowed on `TokenLock` files
  `refs/<ns>.lock` and `index/seal.lock`).
- `PrunedCut` (`index/pruned/<hex>.cbor`): `version_digest`, `namespace`,
  `pruned_at_ns`.
- `ViewMarker` (`.strongroom-view`): `view_id`, `root`, `store_id`, `writable`,
  optional sorted `paths: [tstr]` for sparse checkouts, optional `conflicts:
  {rel_path: {adds: [term...], removes: [term...], ?marker_digest: bstr(32)}}`
  (omitted when empty).
- `ViewRecord` (`index/views/<id>.cbor`): `id`, `at`, `tree` (raw `bstr(32)`),
  `writable`, `entries: [[path, rung]]`, optional sorted `paths: [tstr]`,
  optional `conflicts` map matching `ViewMarker.conflicts` (omitted when
  empty).
- Stat cache (`index/stat/<sha256(resolved_at)>.cbor`): `{synced_at_ns: uint,
  entries: {rel_path: [size, mtime_ns, ctime_ns, ino, digest, is_exec]}}`. A
  cache hit requires `mtime_ns < synced_at_ns` plus matching size, exec bit,
  `mtime_ns`, and `(ctime_ns, ino)` when `ino != 0`.

Subject kinds are `person`, `call`, `receipt`, and `code`.
