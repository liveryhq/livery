# Pack and Index Binary Formats

## `.pack` (`SRPACK\x00\x01`)

1. 16-byte big-endian header: magic (8B `b"SRPACK\x00\x01"`), `flags: u16`
   (`0x0000` for all on-disk and static HTTP/R2 packs; bit `0x0001` reserved for
   encrypted index and refused; bit `0x0002 = PACK_FLAG_THIN` reserved strictly
   for wire transfer streams), `reserved: u16` (0), `entry_count: u32`.
2. Sequence of 8-byte aligned entries: `kind_hint: u8`, `encoding: u8`
   (`0=plain`, `1=zstd`, `2=zstd-dict`, `3=zstd-delta`), `flags: u8` (0),
   `has_ref: u8` (`0|1`), `plain_size: u64`, `payload_len: u64`, optional
   `ref_digest: 32B` (same-pack base when `header.flags == 0`; same-pack or
   receiver-local external base when `header.flags == PACK_FLAG_THIN`),
   `payload`, zero padding to 8 bytes. `has_ref` is `1` for encodings `2` and
   `3` and `0` for encodings `0` and `1`; readers refuse any other combination.
3. 32-byte address-space trailer digest over all preceding bytes.

Every on-disk `objects/pack/*.pack` file and every static HTTP/R2 tier pack is
strictly self-contained (`flags == 0`); on-disk `.pack` readers reject
`flags != 0` with `FormatError(code="unsupported_flags")`.

An entry with encoding `2` or `3` names its base by `ref_digest`, and the base
can name a base of its own. A chain has at most `16` references
(`MAX_PACK_REF_DEPTH`). Writers store the next object whole, and readers refuse
a longer chain with `FormatError(code="max_depth")`.

## `.idx` (`SRPIDX\x00\x01`)

1. 16-byte header: magic (8B `b"SRPIDX\x00\x01"`), `flags: u16` (0),
   `reserved: u16` (0), `entry_count: u32`.
2. 32-byte `pack_digest` binding the index to its pack.
3. 256-entry big-endian `u32` monotonic fanout table (`fanout[255] == count`).
4. Sorted unique 32-byte digests.
5. Per-entry rows (`>QQIBBH`): `offset`, `plain_size`, `crc32c`, `encoding`,
   `flags` (0), `reserved` (0).
6. 32-byte trailer digest over all preceding bytes.

CRC-32C uses the reflected Castagnoli polynomial `0x82F63B78`.

## Frontier Discovery and Streaming `.pack` Transfer

- `Store::missing_objects(want_roots, have_roots)`:
  - When roots are indexed `SRV1` versions in `index/dag` ([dag.md](dag.md)),
    runs a two-color (`WANT` / `HAVE`) generation-ordered max-heap walk to find
    `want \ have` commits without walking `have_roots` back to commit 0, paired
    with lockstep tree-spine diffing (`O(k log N)`).
  - Multi-parent merge guard: when a `WANT` version has `>= 2` parents, cursors
    step across all parent trees `{p_i.tree}` (or nearest `HAVE` frontier trees)
    and prune any subtree or entry in `O(1)` when its digest matches at that
    path/node in any parent tree (parentless `WANT` roots diff against the empty
    tree).
  - Leaf and version child closure: whenever a new `SRV1` or changed
    `SRT1`/`SRP1` leaf entry is emitted, walks its non-directory children
    (`SRV1` `attachments` and `receipt`, `SRR1` recipe segment digests,
    `KIND_CONFLICT` `removes`/`adds` digests, and `KIND_VERSION` targets),
    deduplicated against the emitted set and `HAVE`.
  - Falls back to post-order DFS reachability closure for non-`SRV1` roots or
    unindexed versions.
- `Store::export_pack(want_roots, have_roots, &opts)`:
  - Default `ExportOptions { thin: false, .. }` encodes the missing closure into
    a self-contained `flags = 0` `.pack` with zero external delta bases (or a
    valid 0-entry `.pack` when nothing is missing).
  - Refuses an object above `StoreOptions::max_pack_entry_bytes` with
    `FormatError(code="out_of_range")`, naming the object, its size and the
    limit, because a receiver with the same limit refuses the whole pack.
    `max_delta_base_bytes` is capped by the same limit.
  - When `ExportOptions { thin: true, max_delta_base_bytes, .. }` is set
    (default `max_delta_base_bytes = 8 MiB`), sets header `flags = PACK_FLAG_THIN`
    (`0x0002`) and pairs modified blobs `(old_digest, new_digest)` discovered at
    identical paths during frontier tree-spine diffing. Compresses `new_bytes`
    using `encoding = 3` (`zstd-delta`) against `old_bytes` with `has_ref = 1`
    and `ref_digest = old_digest` even when `old_digest` is in `have` (omitted
    from the wire pack) and even when `plain_size > policy.pack_threshold` (up
    to `max_delta_base_bytes`), emitting the delta whenever savings meet
    `policy.min_savings_pct`.
- `Store::import_pack(pack_bytes)`:
  - Validates the pack header (`flags == 0` or `flags == PACK_FLAG_THIN`),
    trailer digest, record alignment and padding, bounded payload decompression
    (`plain_size <= StoreOptions::max_pack_entry_bytes`, `256 MiB` native /
    `32 MiB` `wasm32`, streaming output up to `plain_size + 1` without trusting
    unverified `plain_size` for initial allocation), content digests, tombstones
    (refusing erased digests with `ErasedObject`), and structured CBOR encodings
    when `kind_hint == KIND_HINT_STRUCTURED`, streaming landed entries without
    holding the entire decompressed pack in RAM and updating `index/dag`
    synchronously when `SRV1` versions land.
  - Decodes each base together with everything that depends on it before the next
    base, and reads external bases one at a time. Memory holds one reference
    chain: the base in use, the entry being decoded, and at most `64 MiB` of the
    bases below them. Bases dropped to stay within that are decoded again.
  - Self-contained (`flags == 0`) packs refuse external `ref_digest` bases with
    `FormatError(code="missing_ref_target")`.
  - Thin (`PACK_FLAG_THIN`) packs resolve external `ref_digest` bases from the
    local `Store` (failing closed with `MissingObject` when absent or
    `ErasedObject` when tombstoned) and thicken through `WriteBatch`: entries
    `> policy.pack_threshold` land as verified loose whole files, and the other
    entries re-encode into normal `flags = 0` self-contained local packs
    (`ImportReport { imported > 0, pack_name: None }` when all thin entries thicken
    to loose objects). A chunk that a recipe later in the same pack names goes in a
    pack whatever its size. `export_pack` writes chunks before their recipe.
