# Multi-Pack and Verified-Loose Index (`midx`)

`index/midx` is a disposable, atomically replaced binary table unifying
sealed packs and verified loose files. Deleting `index/` loses zero data and
rebuilds in one scan of `objects/`.

## Layout (`SRMIDX\x00\x01`)

1. 16-byte header: magic (8B), `flags: u16` (0), `pack_count: u16`,
   `entry_count: u32`.
2. Pack filename table (`u16` length + UTF-8 bytes) for `pack_id` `1..pack_count`.
   `pack_id = 0` is reserved for verified loose whole files.
3. 256-entry big-endian `u32` fanout table (1,024 bytes) keyed by `digest[0]`
   for `O(1)` bucket narrowing, matching `.idx` (`SRPIDX\x00\x01`). An empty
   `midx` encodes to `1,072` bytes (`16 + 1024 + 32`).
4. Sorted unique 32-byte digests (their index is the dense GC ordinal).
5. Per-entry rows (`>IQQBBH`): `pack_id`, `offset_or_size` (must equal
   `plain_size` when `pack_id = 0`), `plain_size`, `kind_hint`, `flags` (0),
   `reserved` (0).
6. 32-byte trailer digest over all preceding bytes.

Between `midx` rebuilds, newly verified loose objects append fixed 45-byte
big-endian records (`>32sQBI`) to `index/verified.log`: 32-byte `digest`,
`u64` `plain_size`, `u8` `kind_hint`, and `u32` Castagnoli `crc32c` over the
preceding 41 bytes. Truncated or CRC-invalid tail bytes are ignored on read.
