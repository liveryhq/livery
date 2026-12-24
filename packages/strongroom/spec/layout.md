# On-Disk Layout (`layout = 1`)

```text
<root>/
  strongroom.cbor          # Root manifest (algorithm, layout=1, store_id, ?profile)
  objects/
    <alg>/<xx>/<rest>      # Loose whole objects above pack_threshold
    <alg>/<xx>/<rest>.tombstone
    pack/
      <hex>.pack           # Immutable sealed packs
      <hex>.idx            # Immutable per-pack indexes
  refs/
    <namespace>            # Single mutable SRV1 head digest
    <namespace>.lock       # Cross-process token-verified temp+link lock
  index/                   # Fully disposable local state (zero SQLite)
    midx                   # Atomically replaced SRMIDX\x00\x01
    verified.log           # Append-only verified loose entries
    outboards/<hex>.bao    # Optional BLAKE3 Bao outboards
    writers/<id>.cbor      # Active writer epoch leases
    pruned/<hex>.cbor      # Shallow-history cut markers
    stat/<root>.cbor       # Flat collect() stat snapshots
    extracted/<hex>        # Extracted packed blobs for path()
```
