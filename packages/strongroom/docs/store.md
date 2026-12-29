# Store

`livery.strongroom.Store` composes two focused engines:

1. `ObjectEngine` (`_objects.py`): 64-way sharded unsealed table, thread-local
   pack arenas with `plain` incompressible bypass (`< 5%` savings), loose files
   above `pack_threshold` (default `64 KiB`), compact `index/midx` with
   stamp-based cross-process reload, bounded-memory `put_stream()` /
   `ingest_chunked_stream()`, `SRR1` seekable `RecipeStream`, physical
   erasure rewriting local packs, and remote packed-source `Range` fetches via
   `list_prefix` or `listing.cbor`.
2. `RefEngine` (`_refs.py`): wait-free single-head MVCC reads, token-verified
   `refs/<namespace>.lock`, optimistic 3-way `ProllyMap` CAS merges, in-process
   group commit, and orthogonal `NamespaceConfig` policies.

Supporting modules cover zero-leaf-read mark-and-sweep (`sweep` with
`extra_roots`, `dry_run`, and live view retention), crash-safe dead-space pack
compaction rolling at `policy.pack_target` with trained zstd dictionaries and
same-pack raw-prefix deltas (`compact`), and parallel sibling-staged views
(`view`, `collect`, `drop_view`, `prefetch`, `shed`, `path`).
