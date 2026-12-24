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
