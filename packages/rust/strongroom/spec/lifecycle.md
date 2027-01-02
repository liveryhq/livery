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
  - On commit, all recorded objects are in `.roots` before the batch takes the seal
    lock. The file is not flushed to the disk, because a batch does not survive a
    power loss. The lease is flushed, because a sweep refuses to run while there is
    one that it cannot read.
  - The objects staged for packs go in one or more immutable `.pack`/`.idx` files
    split at `policy.pack_target` (`64 MiB`).
  - A batch compresses an object for a pack when it stages it, and keeps at most
    `policy.pack_target` of those payloads in memory. Before it goes over that, it
    writes them to a pack file in `index/writers/`. The commit moves these files
    into `objects/pack/` and writes their `.idx` files.
  - A batch also keeps the bytes of a packed object that was already stored, because
    a sweep that started earlier can still remove it. When these bytes reach
    `policy.pack_target`, the batch takes the seal lock, drops those that are still
    stored, and stages the others.
  - On a tier that is not a `LocalTier` there is no place for such a file, and the
    objects for packs stay in memory until the commit.
  - A commit that fails between two packs leaves the first in `objects/pack/`
    without an index record. The next commit of the same objects uses it, and an
    index rebuild finds it.
  - A file that a commit moves gets the time of the commit as its modification time.
  - Every structured object a batch stages records the stored objects it names in
    `.roots`. Under the seal lock the batch checks that each recorded object is
    still there, and refuses the commit with `object_missing` when one is gone.
  - An edit of a stored map records the root of that map. It does not record what the
    old nodes name, because a sweep keeps that with the root. The values of a generic
    map are recorded, because a sweep does not follow them.
  - An object that nothing leads to can outlive what it names, because a pack
    stays while it has one live object. Sweep and compact list such structured
    objects in `index/unreached`. When a batch has recorded one of them, the
    commit also looks at everything below it, and refuses with `object_missing`
    when something is gone. In a store with sources a file may be absent there,
    but a tree, map node or version may not.
  - The commit does not check other recorded objects for completeness. A store
    can hold a tree that arrived without its files.
  - Writers take `index/seal.lock` in turn and give up after
    `StoreOptions::index_lock_timeout` (`60s`).
- **One writing handle per tier that is not a `LocalTier`:**
  - Only a `LocalTier` has lock files. On any other tier the locks work inside
    one `Store` handle, so two handles that write can overwrite each other's
    index and refs. Share one handle, or make sure by other means that one
    writes at a time.
- **`kind_hint` comes from the bytes:**
  - Sweep follows references only from objects labelled as structured. Objects
    that arrive from a source, a pack or an index rebuild get the label that
    their bytes call for. Bytes stored first as a blob and then as a structured
    object are labelled structured, and compaction, erasure and index rebuilds
    keep that label.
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
  - Follows the roots of writers again in the final rescan when something below
    them was missing in the first one, because it can have arrived since.
  - Accepts a missing parent version at which any namespace cut its history, so
    a ref can keep a version whose older history is gone.
  - Creates `index/removing`, writes the index without the objects that go,
    removes their files, and then removes `index/removing`. A sweep that finds
    that file from an earlier run rebuilds the index from a listing first, and
    so finds the files that were left behind.
  - Keeps the objects in a `.roots` file without a lease for a day, and then
    removes the file.
  - Skips `NotFound` on concurrently removed records and fails closed on any
    corrupt or unreadable `refs/<namespace>`, `WriterLease`, `.roots` log,
    `ViewRecord`, view directory, or missing reachable structured node.
  - Keeps the objects of a view that is not at its recorded path and lists it in
    `SweepReport::missing_views`. That is a view whose path has no directory, has no
    marker, or has the marker of another view. A view that was moved, or whose volume
    is not mounted, looks the same as a deleted one. `SweepOptions::forget_missing_views`
    deletes the records of all such views, and `Store::forget_view(id)` the record of one.
  - A checkout or a view update holds a writer lease with the new tree as root
    until the view record is written.
  - When `dry_run = false`, also prunes unreferenced `index/extracted/<hex>`
    files, unreachable `index/dag` entries, history cuts at which no
    walk ended, and staging files (`.*.part`) that are older than a day
    and older than every live writer.
- **`Store::compact(&CompactOptions)`:**
  - Skips zero-dead packs of at least three quarters of `policy.pack_target`,
    and a single smaller one when nothing else needs work. Rolls output packs at
    `policy.pack_target`, trains zstd dictionaries, breaks cycles and bounds
    delta chains to at most `16`, holds `index/seal.lock`
    across a final rescan of `refs/*`, `index/views/*`, and live
    `index/writers/*.roots`, refuses tombstoned digests, writes replacement
    `.pack`/`.idx` files durably first, swaps `index/midx` atomically second,
    and unlinks superseded packs last, with `index/removing` in place as in
    `sweep`.
  - Reads one pack at a time and writes each new pack to `index/writers/` when it is
    full, so that only publishing needs the seal lock. With a dictionary or deltas it
    keeps the plain bytes of every object it rewrites in memory instead.
- **`Store::evict(digest, EvictScope)` and `Store::erase(digest, ...)`:**
  - `evict` removes local copies only if it has just seen another one.
    `EvictScope::LooseOnly` accepts a copy in a local pack that it reads and
    verifies, or a copy in a source. `EvictScope::All` accepts only a copy in a
    source.
  - A copy in a pack of a source counts if its bytes, read from the source now,
    verify. A loose copy in a source counts if a `head` request now gives the
    size of the object. A known pack list only says where to look: it is read
    again if it is at least 5 s old, or if a pack that it names is gone.
  - A source that does not answer, denies the request, or has an unreadable
    `strongroom.cbor` does not count. A source that is this store is refused.
  - `evict` does not keep the source from deleting its copy afterwards.
  - `erase` acquires `index/seal.lock`, writes a permanent `Tombstone` (blocking
    concurrent `WriteBatch` commits and `import_pack` from re-landing the erased
    digest), reads only the packs whose `.idx` lists the
    digest, propagates removal errors across loose, extracted, and outboard
    copies, prunes `index/dag`, and rewrites any local pack containing the erased
    digest while preserving `kind_hint` on surviving entries (write-new ->
    swap-`midx` -> unlink-old).
