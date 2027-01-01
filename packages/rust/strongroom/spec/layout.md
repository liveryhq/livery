# On-Disk Layout (`layout = 1`)

```text
<root>/
  strongroom.cbor                      # Root manifest (algorithm, layout=1, store_id, ?profile)
  objects/
    <alg>/<xx>/<rest>                  # Loose whole files, see "Packed and loose"
    <alg>/<xx>/<rest>.tombstone        # Physical erasure tombstones
    pack/
      <hex>.pack                       # Immutable self-contained packs (flags == 0)
      <hex>.idx                        # Immutable per-pack indexes
  refs/
    <namespace>                        # 32-byte raw SRV1 head digest
    <namespace>.lock                   # Cross-process livery_os::LockFile
  index/                               # Local state, see "Losing index/"
    midx                               # Atomically replaced SRMIDX\x00\x01 (256-entry fanout)
    midx.log                           # Append-only CRC32C L0 delta folded into midx
    dag                                # Atomically replaced SRDAG\x00\x00\x01 commit-graph + Bloom index
    dag.log                            # Append-only CRC32C L0 delta folded into dag
    unreached                          # Structured objects kept although nothing leads to them
    removing                           # Exists while sweep or compact removes files
    verified.log                       # Append-only 45-byte CRC32C verified loose entries
    seal.lock                          # Cross-process livery_os::LockFile for seal/sweep/compact
    outboards/<hex>.bao                # Optional BLAKE3 Bao outboards
    writers/<id>.cbor                  # Active WriteBatch epoch leases
    writers/<id>.roots                 # Append-only 32-byte digests reused/referenced by batch
    writers/.stage-<id>-*.part         # Packs and loose files that an open batch has written
    pruned/<ns_hex>--<ver_hex>.cbor    # Per-namespace shallow-history cut markers
    views/<id>.cbor                    # Recorded materialised views (minimal ViewRecord)
    stat/<sha256(resolved_at)>.cbor    # Flat status()/collect() stat snapshots
    extracted/<hex>                    # Read-only extracted packed blobs for Store::path() (no .x)
```

## Packed and loose

An object of at most `policy.pack_threshold` bytes goes in a pack. A larger one is a loose
file, because a checkout can clone a file that is stored whole.

The chunks and recipes of a chunked file go in packs whatever their size, because a
checkout never clones a chunk. Three cases differ:

- A chunk larger than `StoreOptions::max_pack_entry_bytes` is a loose file.
- A chunk that is already stored as a loose file stays one.
- A chunk above `policy.pack_threshold` that a read fetches by itself from a source is
  stored as a loose file, because nothing says that it is a chunk. A checkout knows the
  recipe, so it fetches the missing chunks of a file together and stores them in packs.

A reader looks in both places, so these rules concern writers only.

A sweep removes a pack when nothing in it is needed. The space of single objects in a pack
comes back with `compact`.

## Losing `index/`

`objects/`, `refs/` and `strongroom.cbor` hold every object and every head. Most of
`index/` is made from them again, but three directories have facts of their own:

| Path | When it is lost |
| --- | --- |
| `midx`, `midx.log` | Made again from the `.idx` files. |
| `dag`, `dag.log` | Made again from the versions. |
| `verified.log` | Loose objects are verified again when they are read. |
| `outboards/`, `extracted/`, `stat/` | Made again when they are needed. |
| `seal.lock` | Made again. It has no content. |
| `views/` | Nothing keeps the objects of a checked out view, and the next `sweep` can delete them. `Store::open_view` on the directory of the view writes its record again, while its objects are still stored. |
| `pruned/` | A namespace with a history window that was already swept has no mark where its history ends. `sweep` fails with `object_missing` and deletes nothing, until the next commit to that namespace writes a new cut. |
| `writers/` | Nothing keeps the objects that an open batch or a running checkout uses. |

So `index/` can be deleted when no process uses the store, but before the next `sweep`
every view has to be opened by its path.
