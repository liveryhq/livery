# Control Records

All control and index records encode as deterministic CBOR maps:

- `Tombstone` (`objects/<alg>/<xx>/<rest>.tombstone`): `digest`, `at_ns`,
  `by_kind`, `by_value`, `reason`, optional `superseded_by`.
- `TierListing`: `store_id` (16 bytes), sorted unique `packs`, sorted unique
  `loose` digests.
- `WriterLease` (`index/writers/<id>.cbor`): `writer_id`, `pid`, `epoch_ns`,
  `token`.
- `PrunedCut` (`index/pruned/<hex>.cbor`): `version_digest`, `namespace`,
  `pruned_at_ns`.
- `ViewMarker` (`.strongroom-view`): `view_id`, `root`, `store_id`, `writable`.

Subject kinds are `person`, `call`, `receipt`, and `code`.
