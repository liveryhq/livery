# Lifecycle: Private `WriteBatch` Staging, Verification, Sweep, Compaction, and Erasure

- **Private `WriteBatch` staging and `.roots` leases:**
  - Every `WriteBatch` registers `index/writers/<id>.cbor` (`WriterLease`) plus
    an append-only `index/writers/<id>.roots` file of raw 32-byte digests
    recording every already-existing object reused via deduplication (`put`,
    `put_reader`, `put_file`, `collect`), referenced by staged
    trees/maps/recipes/versions, or targeted by staged ref updates.
  - Staged buffers and temp files remain private to the `WriteBatch` until
    `commit()` or `commit_refs()`; dropping or calling `abort(self)` on an
    uncommitted batch cleans up its staging with zero cross-batch side effects.
  - On commit, `.roots` flushes durably before sealing, and staged small objects
    roll across one or more immutable `.pack`/`.idx` files split at
    `policy.pack_target` (`64 MiB`).
- **`ObjectReader::read_at` verification rules:**
  - `Store::open_object` reads raw object bytes without auto-expanding `SRR1`
    magic; `Store::open_recipe` opens explicit `SRR1` chunk-recipe readers.
  - Packed entries decompress (bounded by `plain_size` and
    `StoreOptions::max_pack_entry_bytes`, `256 MiB` native / `32 MiB` `wasm32`)
    and digest-verify whole when opening the reader.
  - Loose `blake3` objects verify per 1 KiB Bao slice when an outboard exists in
    `index/outboards/<hex>.bao` (otherwise verified whole on open).
  - Loose `sha256` objects verify whole on landing/fill (recorded in `midx` /
    `verified.log`), verify `file_len == plain_size` on `Store::open_object`, are
    trusted for local `read_at` slices thereafter, and re-verify whole on
    `Store::get()` and `Store::scrub()`.
  - Unverified remote `sha256` objects are never range-read directly; callers
    either fetch and verify whole or read verified `SRR1` chunk recipes.
- **`Store::sweep(&SweepOptions)`:**
  - Marks live objects in a dense `midx`-ordinal bitset, dispatching strictly on
    schema and `EntryKind` (`Tree`, `LargeDir`, `ChunkedBlob`,
    `ChunkedExecutable`, `Version`) without sniffing raw `Blob`/`Executable`
    bytes.
  - Applies `index/pruned/*.cbor` cuts strictly per namespace when walking that
    namespace's head, and treats `ErasedObject` tombstones as terminal cuts.
  - Holds `index/seal.lock` across its final rescan of `refs/*`, `index/views/*`,
    and every live `index/writers/*.roots` (walking newly reachable closures into
    the live bitset) before unlinking any loose file.
  - Skips `NotFound` on concurrently removed records and fails closed on any
    corrupt or unreadable `refs/<namespace>`, `WriterLease`, `.roots` log,
    `ViewRecord`, view directory, or missing reachable structured node.
  - Keeps the objects of a view whose directory does not exist and lists it in
    `SweepReport::missing_views`, because a volume that is not mounted looks the
    same as a deleted directory. `SweepOptions::forget_missing_views` drops the
    record instead.
  - When `dry_run = false`, also prunes unreferenced `index/extracted/<hex>`
    files and unreachable `index/dag` entries.
- **`Store::compact(&CompactOptions)`:**
  - Skips full zero-dead packs, rolls output packs at `policy.pack_target`,
    trains zstd dictionaries, breaks cycles and bounds delta chains to
    `<= MAX_PACK_REF_DEPTH` (`8`), holds `index/seal.lock` across a final rescan
    of `refs/*`, `index/views/*`, and live `index/writers/*.roots`, refuses
    tombstoned digests, writes replacement `.pack`/`.idx` files durably first,
    swaps `index/midx` atomically second, and unlinks superseded packs last.
- **`Store::evict(digest, EvictScope)` and `Store::erase(digest, ...)`:**
  - `evict` reclaims recoverable local copies (`EvictScope::LooseOnly` when
    backed by a local pack or remote tier; `EvictScope::All` when backed by a
    remote tier).
  - `erase` acquires `index/seal.lock`, writes a permanent `Tombstone` (blocking
    concurrent `WriteBatch` commits and `import_pack` from re-landing the erased
    digest), propagates removal errors across loose, extracted, and outboard
    copies, prunes `index/dag`, and rewrites any local pack containing the erased
    digest while preserving `kind_hint` on surviving entries (write-new ->
    swap-`midx` -> unlink-old).
