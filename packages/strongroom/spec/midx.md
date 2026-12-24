# Multi-Pack and Verified-Loose Index (`midx`)

`index/midx` is a disposable, atomically replaced binary table unifying
sealed packs and verified loose files without SQLite. Deleting `index/` loses
zero data and rebuilds in one scan of `objects/`.

## Layout (`SRMIDX\x00\x01`)

1. 16-byte header: magic (8B), `flags: u16` (0), `pack_count: u16`,
   `entry_count: u32`.
2. Pack filename table (`u16` length + UTF-8 bytes) for `pack_id` `1..pack_count`.
   `pack_id = 0` is reserved for verified loose whole files.
3. 65,536-entry big-endian `u32` fanout table keyed by the first two digest
   bytes for `O(1)` bucket narrowing.
4. Sorted unique 32-byte digests (their index is the dense GC ordinal).
5. Per-entry rows (`>IQQBBH`): `pack_id`, `offset_or_size` (must equal
   `plain_size` when `pack_id = 0`), `plain_size`, `kind_hint`, `flags` (0),
   `reserved` (0).
6. 32-byte trailer digest over all preceding bytes.

Between `midx` rebuilds, newly verified loose objects append length-prefixed
CBOR records `[digest, size, kind_hint]` to `index/verified.log`. Torn tail
records are ignored on read.
