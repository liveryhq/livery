# Lifecycle: Epochs, Sweep, Compaction, and Erasure

- Every write session registers an active `WriterLease` under
  `index/writers/` before landing bytes.
- `sweep` marks live objects in a dense `midx`-ordinal bitset, reading only
  structured tags (`SRV1`, `SRT1`, `SRP1`, `SRR1`, `SRA1`) and zero leaf
  blobs. It protects objects created at or after the oldest live writer epoch
  and fails closed if any reachable structured node is missing locally.
- `history = "window"` writes local `PrunedCut` markers under `index/pruned/`;
  `history = "none"` writes parentless `RefVersion`s for immediate reclamation.
- Compaction merges under-filled packs, trains zstd dictionaries, builds
  same-path raw-prefix deltas, and atomically replaces `index/midx`.
- `erase` writes a `Tombstone`, removes loose and extracted copies, and
  rewrites any local pack containing the erased digest.
