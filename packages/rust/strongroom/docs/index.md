# livery-strongroom

Canonical Rust content-addressed storage engine, sorted `SRP1` prolly maps, wait-free MVCC
ref namespaces, commit-graph Bloom indexing, wire-only thin packs, conflict-preserving 3-way
tree merges, and zero-copy views (`layout = 1`).

## Design scope

`livery-strongroom` owns the `layout = 1` Strongroom specification (`spec/`), golden vectors
(`spec/vectors/`), and conformance suites (`spec/conformance/`), implementing the complete
storage engine in safe Rust (`#![forbid(unsafe_code)]`, `#![deny(missing_docs)]`) on top of
`livery-cbor` and (behind the default-on `fs` feature) `livery-os`:

- Compact 5-handle public API (`Store`, `WriteBatch`, `ObjectReader`, `Map`, and `fs`-gated
  `View`) plus `Tier` (`MemoryTier`, `FakeTier`, `fs`-gated `LocalTier`, and `http`-gated
  `HttpTier`).
- Identical `layout = 1` key/directory layout (`strongroom.cbor`, `objects/`, `refs/`,
  `index/`) and binary / deterministic-CBOR wire formats across Linux, macOS, Windows, and
  `wasm32-unknown-unknown`, compatible with static HTTP/R2 range tiers such as
  `https://tools.livery.sh`.
- Zero-allocation borrowed directory and prolly cursors (`TreeRef<'a>`, `ProllyNodeRef<'a>`)
  and compile-time `livery_cbor::is_canonical_key_order` schema assertions.
- Granular Cargo features (`default = ["fs", "http", "blake3", "zstd"]`) so `wasm32` targets
  (browsers, Cloudflare Workers + R2, WASI), offline tools, or SHA-256-only / FIPS builds
  compile without host OS, C `zstd-sys`, network, or `blake3` linkage while pure-Rust
  `ruzstd` continues decoding `zstd`, dictionary, and raw-prefix delta `.pack` frames.

## Architecture and subsystems

- **Digests, Bao outboards, chunkers, and `%XX` profiles:** 33-byte `Copy` `Digest`,
  `Algorithm` (`Sha256` and feature-gated `Blake3`), 1024-byte pre-order Bao outboards and
  slice verification, `crc32c` and `crc32_ieee`, `fixed_chunks` and normalized
  `fastcdc_chunks` / `FastCdcStream`, and pinned Unicode 16.0.0 NFC + full case-folding
  `%XX` filename escaping (`Profile::Portable`, `Profile::Permissive`).
- **Private-staging `WriteBatch`, packs, `midx` + `midx.log`, Sans-IO `Tier`, and `ObjectReader`:**
  `SRPACK\x00\x01` (plain, `zstd`, trained dictionary, raw-prefix delta frames, bounded
  streaming decompression up to `StoreOptions::max_pack_entry_bytes`, and wire-only
  `PACK_FLAG_THIN = 0x0002`), `SRPIDX\x00\x01`, zero-`mmap` two-level `SRMIDX\x00\x01` +
  `index/midx.log` (`1,024`-entry L0 overlay with streaming binary fold), 45-byte CRC32C
  `verified.log`, `index/writers/<id>.roots` deduplication leases, injectable
  `StoreOptions::with_clock_ns`, `Tier::cas`, Sans-IO `MemoryTier` (`seed`, sparse
  coalescing `seed_range`, `take_missing_reads`, `take_writes`), verified random-offset
  `ObjectReader::read_at` (with explicit `Store::open_recipe` for `SRR1` chunk recipes and
  `EntryKind::ChunkedBlob` / `ChunkedExecutable` eliminating byte-magic guessing),
  recoverable `Store::evict`, raw-tier `Store::scrub`, and permanent `Store::erase`
  tombstones enforced across commits, compaction, and pack import.
- **Sorted `Map` (`SRP1`), MVCC ref namespaces, `index/dag` + `dag.log`, and 3-way merges:**
  `Map` (`get`, `range`, `rank`, `diff`, `edit`), `WriteBatch::build_map` / `edit_map`,
  automatic 256-entry / 16 KiB `SRT1 <-> SRP1` directory transitions, wait-free 32-byte
  `SRV1` ref heads over single-map `MapKind::Refs` (`[+ [digest, ?meta]]`), `Tier::cas` and
  `LockFile` `WriteBatch::commit_refs` (`WriteOnce`, `Monotone`, `Volatile` x `Lww`,
  `Conflict`, `MapUnion`), per-namespace `index/pruned/<ns_hex>--<digest_hex>.cbor` window
  cuts, self-healing `index/dag` (`SRDAG\x00\x00\x01`) + `index/dag.log` with iterative
  indexing powering generation-heap `Store::merge_base` / `monotone` checks, 10-bit `k = 7`
  first-parent changed-path Bloom queries (`Store::first_parent_may_touch`), and two-color
  (`WANT`/`HAVE`) frontier `Store::missing_objects`, plus conflict-preserving 3-way
  `merge_trees` / `merge_versions` (Myers 1986 Section 4B linear-space `diff3_text_merge`
  and algebraic `EntryKind::Conflict` cancellation).
- **Hardened zero-copy `View` (`fs`), `WalkFilter` quarantine, `sweep`, `compact`, and thin packs:**
  Canonicalized checkout paths, symlink-escape guards, untracked-file protection across
  directory replacements, `livery_os::clone_file` delegation for loose blobs, direct
  packed-blob decompression to destination paths (reserving `index/extracted/<hex>` strictly
  for `Store::path`), lockstep logical-UTF-8-sorted `View::status` and `WriteBatch::collect`
  preserving parked `Fifo`/`Device`/`Version` entries and digest-verified `StatCache`
  `TreeEntry` `aliases`, `WalkFilter` (`GlobWalkFilter`) `FilterDecision::Quarantine`
  (`QuarantinedPath`), fail-closed `Store::sweep`, cycle- and depth-bounded `Store::compact`,
  and bounded streaming `Store::export_pack` / `Store::import_pack`.

## Errors and Kani proofs

`StoreError` is `#[non_exhaustive]` and exposes `pub const fn code(&self) -> &'static str`
matching the closed error codes in `spec/errors.md`.

`src/lib.rs` defines six inline `#[cfg(kani)]` proofs executed by `fm lint.kani`:

- `proof_crc32_table_steps_match_bitwise_gf2`: proves single-byte equivalence between table
  and bitwise GF(2) steps for CRC32C and IEEE CRC32 across all `(u32, u8)` inputs
  (`#[kani::unwind(10)]`).
- `proof_crc32c_and_vlog_framing`: proves 45-byte `verified.log` round-trip bijection across
  all `([u8; 32], u64, u8)` inputs and rejection of any non-zero 32-bit CRC32C bit flip
  (`#[kani::unwind(47)]`).
- `proof_pack_padding_and_fanout`: proves 8-byte pack padding invariants across all
  non-overflowing `usize` lengths and verifies `build_fanout_from_first_bytes` and
  `fanout_bucket_bounds` over symbolic sorted byte sequences (`#[kani::unwind(260)]`).
- `proof_prolly_boundary_hierarchy`: proves `SRP1` level-containment hierarchy and
  `MAX_PROLLY_LEVEL` / zero-mask bounds across all `(u32, u8, u32)` inputs.
- `proof_hex_decode_bijection`: proves lowercase hex decode bijection across all 2-byte
  values and 4-byte candidate strings (`#[kani::unwind(6)]`).
- `proof_dag_framing_and_bloom`: proves `SRDAG\x00\x00\x01` section offset bounds across all
  `(u32, u32, usize)` inputs and proves changed-path Bloom byte sizing and bit indexing
  (`k = 7`, `10` bits/key) cannot overflow or index out of bounds.
