# On-Disk Layout (`layout = 1`)

```text
<root>/
  strongroom.cbor                      # Root manifest (algorithm, layout=1, store_id, ?profile)
  objects/
    <alg>/<xx>/<rest>                  # Loose whole objects above pack_threshold
    <alg>/<xx>/<rest>.tombstone        # Physical erasure tombstones
    pack/
      <hex>.pack                       # Immutable self-contained packs (flags == 0)
      <hex>.idx                        # Immutable per-pack indexes
  refs/
    <namespace>                        # 32-byte raw SRV1 head digest
    <namespace>.lock                   # Cross-process livery_os::LockFile
  index/                               # Fully disposable local state
    midx                               # Atomically replaced SRMIDX\x00\x01 (256-entry fanout)
    midx.log                           # Append-only CRC32C L0 delta folded into midx
    dag                                # Atomically replaced SRDAG\x00\x01 commit-graph + Bloom index
    dag.log                            # Append-only CRC32C L0 delta folded into dag
    verified.log                       # Append-only 45-byte CRC32C verified loose entries
    seal.lock                          # Cross-process livery_os::LockFile for seal/sweep/compact
    outboards/<hex>.bao                # Optional BLAKE3 Bao outboards
    writers/<id>.cbor                  # Active WriteBatch epoch leases
    writers/<id>.roots                 # Append-only 32-byte digests reused/referenced by batch
    pruned/<ns_hex>--<ver_hex>.cbor    # Per-namespace shallow-history cut markers
    views/<id>.cbor                    # Recorded materialised views (minimal ViewRecord)
    stat/<sha256(resolved_at)>.cbor    # Flat status()/collect() stat snapshots
    extracted/<hex>                    # Read-only extracted packed blobs for Store::path() (no .x)
```
