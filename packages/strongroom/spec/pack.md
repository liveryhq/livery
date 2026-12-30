# Pack and Index Binary Formats

## `.pack` (`SRPACK\x00\x01`)

1. 16-byte big-endian header: magic (8B), `flags: u16` (bit `0x0001` reserved
   for encrypted index, refused), `reserved: u16` (0), `entry_count: u32`.
2. Sequence of 8-byte aligned entries: `kind_hint: u8`, `encoding: u8`
   (`0=plain`, `1=zstd`, `2=zstd-dict`, `3=zstd-delta`), `flags: u8` (0),
   `has_ref: u8` (`0|1`), `plain_size: u64`, `payload_len: u64`, optional
   same-pack `ref_digest: 32B`, `payload`, zero padding to 8 bytes.
3. 32-byte address-space trailer digest over all preceding bytes.

## `.idx` (`SRPIDX\x00\x01`)

1. 16-byte header: magic (8B), `flags: u16` (0), `reserved: u16` (0),
   `entry_count: u32`.
2. 32-byte `pack_digest` binding the index to its pack.
3. 256-entry big-endian `u32` monotonic fanout table (`fanout[255] == count`).
4. Sorted unique 32-byte digests.
5. Per-entry rows (`>QQIBBH`): `offset`, `plain_size`, `crc32c`, `encoding`,
   `flags` (0), `reserved` (0).
6. 32-byte trailer digest over all preceding bytes.

CRC-32C uses the reflected Castagnoli polynomial `0x82F63B78`.

## Delta discovery and streaming `.pack` transfer

- `missing_objects(engine, want_roots, *, have_roots=())` computes the local
  reachable closure of `have_roots` (skipping absent roots and absent generic
  children) and walks `want_roots` in deterministic post-order DFS (children
  before parents), immediately pruning any digest already in `have` or already
  visited without descending into its children.
- `export_pack(engine, want_roots, *, have_roots=())` seals the engine, encodes
  the missing closure into a self-contained `.pack` with zero external delta
  base references, and returns the raw `.pack` bytes (a valid 0-entry `.pack`
  when nothing is missing).
- `import_pack(engine, pack_bytes)` validates the pack header, trailer digest,
  record alignment and padding, payload decompression (refusing unresolved or
  external dict/delta base references), content digests, and structured object
  encodings (`SRV1`, `SRT1`, `SRP1`, `SRR1`, `SRA1`). Empty packs return
  `ImportReport(imported=0, pack_name=None)` without writing files. Non-empty
  packs rebuild the canonical `.idx`, write `objects/pack/<pack_digest>.pack`
  and `.idx` with `if_none_match=True` under `writer_lease()` and `_seal_lock`,
  and rebuild `index/midx`.
