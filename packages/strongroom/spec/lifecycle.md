# Lifecycle: Epochs, Sweep, Compaction, and Erasure

- Every write session registers an active `WriterLease` under
  `index/writers/` before landing bytes.
- `sweep(extra_roots=(), dry_run=False)` marks live objects in a dense
  `midx`-ordinal bitset, reading only structured tags (`SRV1`, `SRT1`, `SRP1`,
  `SRR1`, `SRA1`) and zero leaf blobs. It protects:
  - objects created at or after the oldest live writer epoch,
  - caller-supplied `extra_roots` (validated before touching dead leases), and
  - live `index/views/<id>.cbor` roots whose target path still exists with a
    matching `.strongroom-view` marker.
  It fails closed if any reachable structured node is missing locally.
  `dry_run=True` computes kept/reclaimed counts without deleting files.
- `history = "window"` writes local `PrunedCut` markers under `index/pruned/`;
  `history = "none"` writes parentless `Version`s for immediate reclamation.
- Compaction skips full zero-dead packs, rolls output packs at
  `policy.pack_target`, trains zstd dictionaries, builds same-pack raw-prefix
  deltas, writes all replacement `.pack`/`.idx` files durably first, swaps
  `index/midx` atomically second, and unlinks superseded packs last.
- `erase` writes a `Tombstone`, removes loose, extracted, and outboard copies,
  and rewrites any local pack containing the erased digest while preserving
  `kind_hint` on every surviving entry (same write-new -> swap-`midx` ->
  unlink-old order).
