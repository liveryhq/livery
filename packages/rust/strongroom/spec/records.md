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
  `namespace`, `pruned_at_ns` (scoped strictly to `namespace`). For a namespace
  over 64 bytes `<ns_hex>` is `long-` and the hex digest of its name. Readers of
  one namespace take the cut versions from the file names.
- `ViewMarker` (`.strongroom-view`): `view_id`, `root`, `store_id`, `writable`,
  `profile` (`"portable"` or `"permissive"`), `materialize_sides: bool`, optional sorted `paths: [tstr]` for sparse checkouts, optional `conflicts:
  {rel_path: {adds: [term...], removes: [term...], ?marker_digest: bstr(32)}}`
  (omitted when empty). `view_id` is 1 to 64 characters of `[A-Za-z0-9_-]`, since
  it names the record file.
- `ViewRecord` (`index/views/<id>.cbor`): `id` (as `view_id`), canonical absolute `at`, `tree`
  (raw `bstr(32)`), `writable`, `profile`, `materialize_sides`, optional sorted `paths: [tstr]`, optional
  `conflicts` map matching `ViewMarker.conflicts` (omitted when empty). Per-rung
  materialisation counts are returned directly as `ViewStats` from `Store::view()`
  and `View::update()` rather than persisted in `ViewRecord`.
- Stat cache (`index/stat/<sha256(resolved_at)>.cbor`): `{synced_at_ns: uint,
  entries: {rel_path: [size, mtime_ns, ctime_ns, ino, digest, flags]}}` (`bit 0`
  executable, `bit 1` `SRR1` chunked). A cache hit requires
  `max(mtime_ns, ctime_ns) + step < synced_at_ns` for the file on disk, where
  `step` is 2 s when one of the two is in whole seconds, else 10 ms when one is
  in whole hundredths of a second, else 0. It also requires a
  matching size, exec bit, `mtime_ns`, and `(ctime_ns, ino)` when `ino != 0`.

## Unknown keys

One rule covers all CBOR maps above except the stat cache, and the root manifest
`strongroom.cbor`:

- A reader skips a key that it does not know when the name of the key starts with
  `opt_`.
- A reader refuses the record with `invalid_key` when it has any other key that the
  reader does not know.

A new key gets the prefix `opt_` only when a reader that skips it still does the right
thing. So it never names an object that has to be kept, and never changes how a view is
read or written. A `sweep` that meets an `opt_` key keeps the same objects as the version
that wrote it. A `sweep` that meets another unknown key fails and deletes nothing, and no
operation on a view with such a key changes the view.

A program that writes a record again leaves out the `opt_` keys that it does not know.

The stat cache ignores every key that it does not know, because all it has can be read
again from the files. Objects with a content address (`SRT1`, `SRP1`, `SRV1`, `SRR1`,
`SRA1`) have a fixed form, because every version of a program has to give the same content
the same digest.

In `vectors/records.json`, `reencoded` is what a reader writes that does not know the
`opt_` keys of `hex`.

## Subjects

Subject kinds are `person`, `call`, `receipt`, and `code`.
