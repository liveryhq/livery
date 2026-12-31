# livery-strongroom

Canonical Rust content-addressed storage engine, sorted `SRP1` prolly maps, wait-free MVCC
ref namespaces, commit-graph Bloom indexing, wire-only thin packs, conflict-preserving 3-way
tree merges, and zero-copy views (`layout = 1`) for the Livery ecosystem.

`livery-strongroom` builds on `livery-cbor` and (behind the default-on `fs` feature)
`livery-os` with `#![forbid(unsafe_code)]`, `#![deny(missing_docs)]`, `sha2`, pure-Rust
`ruzstd` frame decoding paired with default-on `zstd` encoding (dictionary and raw-prefix
delta frames), optional `blake3`, and feature-gated synchronous HTTP/TLS (`ureq` + `rustls`
behind `http`, zero OpenSSL, zero `tokio`). It maintains an identical `layout = 1` key and
directory hierarchy and wire representation across Linux, macOS, Windows, and
`wasm32-unknown-unknown` (`Tier`-backed stores over `MemoryTier`, R2, OPFS, or WASI).

## Compact 5-handle API

- `Store`: read, query, transfer, and maintenance facade (`create_in`, `open_in`, and
  `fs`-gated `create`, `open`, `root`, `view`, `open_view`, `views`, `path`, `fetch`,
  `write_listing`; plus `remove`, `batch`, `get`, `open_object`, `open_recipe`, `stat`,
  `state`, `objects`, `reachable`, `map`, `refs`, `ref_entry`, `head_version`,
  `namespace_history`, `merge_base`, `first_parent_may_touch`, `diff_trees`, `merge_trees`,
  `merge_versions`, `missing_objects`, `export_pack`, `import_pack`, `prefetch`, `evict`,
  `erase`, `sweep`, `compact`, `scrub`, `build_listing`, `check_required_annotations`).
- `WriteBatch`: private-staging transaction handle protected by an active writer lease and
  `index/writers/<id>.roots` deduplication log (`put`, `put_reader`, `put_tree`,
  `put_version`, `put_annotation`, `put_structured`, `fs`-gated `put_file` and `collect`,
  `build_map`, `edit_map`, `merge_trees`, `merge_versions`, `set_ref`, `remove_ref`,
  `resolve_ref`, `commit`, `commit_refs`, `abort`).
- `ObjectReader`: verified random-offset reads (`read_at`, `len`, `is_empty`) supporting
  explicit `SRR1` chunk recipes via `Store::open_recipe` and `blake3` 1 KiB Bao slices, plus
  direct loose file passthrough under `fs` (`backing_file` -> `BackingSlice`).
- `Map`: read-only `SRP1` sorted prolly map handle (`root`, `map_kind`, `len`, `is_empty`,
  `get`, `range`, `rank`, `diff`, `edit`).
- `View` (`#[cfg(feature = "fs")]`): zero-copy checkout handle (`id`, `path`, `tree`,
  `writable`, `paths`, `conflicts`, `record`, `status`, `update`, `resolve_conflict`,
  `materialize_conflict_sides`, `remove`).

## Feature flags

- `default = ["fs", "http", "blake3", "zstd"]`
- `fs`: host-OS filesystem primitives via `livery-os` (`LocalTier`, kernel `LockFile`
  cross-process coordination, `(pid, proc_start)` lease probes, zero-copy `View` checkouts,
  `Store::{create, open, view, open_view, views, path, fetch, write_listing}`,
  `WriteBatch::{put_file, collect}`, and `ObjectReader::backing_file`). When `fs` is
  disabled, the full in-store engine compiles and runs over any `Tier` (including the
  Sans-IO `MemoryTier` bridge).
- `http`: synchronous HTTP/HTTPS remote tier (`HttpTier` and `fetch_url` via `ureq` +
  `rustls`, stripping credentials across `(scheme, host, port)` redirects and coalescing
  byte-range reads).
- `blake3`: `Algorithm::Blake3` content hashing and 1024-byte pre-order Bao streaming
  outboards (`Blake3OutboardState`, `build_bao_outboard`, `verify_bao_slice`). Disabling
  `blake3` (`default-features = false`) omits `blake3` from the compiled binary for
  SHA-256-only / FIPS builds.
- `zstd`: C `libzstd` frame, dictionary, and raw-prefix delta encoding (`compress_zstd*`,
  `train_dictionary`). When `zstd` is disabled (such as `wasm32-unknown-unknown` builds
  without a C cross-toolchain), pure-Rust `ruzstd` still decodes `Encoding::Zstd` (`1`),
  `Encoding::ZstdDict` (`2`), and raw-prefix `Encoding::ZstdDelta` (`3`) frames while new
  pack writes fall back to `Encoding::Plain` (`0`).

## Capabilities

- **Deterministic `layout = 1` codecs, explicit chunked kinds, and zero-allocation cursors:**
  Compile-time `livery_cbor::is_canonical_key_order` assertions on every fixed CBOR map
  schema (`Manifest`, `NamespaceConfig`, `StoragePolicy`, `Tombstone`, `TierListing`,
  `ViewConflict`, `ViewMarker`, `ViewRecord`); `SRT1` flat trees (`Tree`, `TreeEntry`, with
  explicit `EntryKind::ChunkedBlob = 7` and `EntryKind::ChunkedExecutable = 8` eliminating
  byte-magic guessing), `SRP1` prolly nodes (`MapKind`), `SRV1` version commits (`Version`),
  `SRA1` prefix annotations (`Annotation`), `SRPACK\x00\x01` / `SRPIDX\x00\x01`
  8-byte-aligned packs, `SRMIDX\x00\x01` 256-entry fanout multi-pack indexes,
  `SRDAG\x00\x00\x01` commit-graph indexes, and 45-byte CRC32C `verified.log` entries.
  `TreeRef<'a>` and `ProllyNodeRef<'a>` scan sorted CBOR entries sequentially with early
  exit directly over `&'a [u8]` and zero heap allocations.
- **Private-staging `WriteBatch`, two-level `midx.log` / `dag.log`, and Sans-IO `Tier`:**
  Staged small objects roll across `policy.pack_target()` `.pack` files on commit and append
  `O(1)` CRC32C-framed L0 deltas to `index/midx.log` (up to `1,024` entries before streaming
  binary fold into `index/midx`), queried via range reads (`open_readonly_shared` +
  `read_exact_at` or `Tier::get_range`) without loading whole `.pack` files into RAM.
  `StoreOptions` supports `max_pack_entry_bytes` (`256 MiB` native, `32 MiB` on `wasm32`)
  and `with_clock_ns`. `Tier` includes atomic `Tier::cas` (`TierCapabilities::cas`) and
  `MemoryTier` (`seed`, sparse coalescing `seed_range`, `take_missing_reads`, `take_writes`)
  so async JavaScript / Cloudflare Worker hosts can drive synchronous store operations in a
  Sans-IO demand-paging loop.
- **Sorted `Map` (`SRP1`), wait-free MVCC ref namespaces, and self-healing `index/dag`:**
  `O(k log N)` `edit_map` with seam repair, subtree-skipping `Map::diff`, automatic
  256-entry / 16 KiB `SRT1 <-> SRP1` directory scaling, wait-free 32-byte raw `SRV1` ref
  heads, single-map `MapKind::Refs` (`[+ [digest, ?meta]]`), `Tier::cas` and `LockFile`
  mutations (`WriteOnce`, `Monotone`, `Volatile` x `Lww`, `Conflict`, `MapUnion`),
  per-namespace `index/pruned/<ns_hex>--<digest_hex>.cbor` pruning horizons, and
  `RefCommitOptions.restore_version`. Disposable `index/dag` + `index/dag.log` (with
  iterative non-recursive indexing and automatic trailer-verified self-healing) powers
  generation-ordered max-heap `merge_base` and `monotone` ancestry checks, `O(1)` 10-bit
  `k = 7` first-parent changed-path Bloom queries (`Store::first_parent_may_touch`), and
  two-color (`WANT`/`HAVE`) frontier `missing_objects` with multi-parent `{p_i.tree}`
  subtree pruning.
- **Wire-only thin packs (`PACK_FLAG_THIN = 0x0002`), thickened on landing:**
  `ExportOptions::thin()` pairs modified blobs at identical paths across the `want \ have`
  commit delta (sanitized to depth `<= MAX_PACK_REF_DEPTH - 1`) and emits `zstd-delta`
  records (`WindowLog` `10..=24`, LDM above `1 MiB`) referencing `have_roots` or
  `> pack_threshold` bases while keeping every on-disk `.pack` strictly self-contained
  (`flags == 0`). `Store::import_pack` streams resolved entries with bounded memory,
  enforces `WindowLogMax(24)` and `max_pack_entry_bytes`, refuses tombstoned objects or
  bases, verifies digests and `KIND_HINT_STRUCTURED` CBOR schemas, and thickens entries into
  verified loose files or `flags == 0` local packs.
- **Linear-space 3-way text merges and hardened zero-copy `View` materialiser:**
  Recursive `diff_trees` and `merge_trees` / `merge_versions` combining Myers 1986 Section
  4B linear-space (`O(N + M)`) bidirectional divide-and-conquer `diff3_text_merge` (up to
  `16 MiB`), 3-way executable-bit merges, and algebraic `EntryKind::Conflict`
  `[removes, adds]` multiset cancellation. Under `fs`, `Store::view` and `View::update`
  canonicalize checkout paths, refuse symlinked parent directory traversal, protect
  untracked files across file/directory transitions, delegate loose blobs to
  `livery_os::clone_file`, decompress packed blobs directly into destination files while
  reserving `index/extracted/<hex>` strictly for `Store::path`, preserve parked
  `Fifo`/`Device`/`Version` entries across `collect()`, and carry `StatCache` `TreeEntry`
  `aliases` forward only when the base entry digest still matches.

## Structured errors and formal verification

`StoreError` is `#[non_exhaustive]` with a closed `snake_case` `StoreError::code()` contract
matching `spec/errors.md`.

`src/lib.rs` defines six `#[cfg(kani)]` bounded model-checking proofs verified by
`fm lint.kani`:

- `proof_crc32_table_steps_match_bitwise_gf2`: proves single-byte equivalence between the
  256-entry lookup tables and branchless GF(2) polynomial division for both CRC32C
  (Castagnoli) and IEEE CRC32 across all `2^40` `(u32, u8)` states (`#[kani::unwind(10)]`).
- `proof_crc32c_and_vlog_framing`: proves exact 45-byte `verified.log` round-trip encoding
  across all `2^328` `([u8; 32], u64, u8)` inputs and proves any non-zero 32-bit XOR mask on
  the trailing CRC32C field is rejected (`#[kani::unwind(47)]`).
- `proof_pack_padding_and_fanout`: proves 8-byte pack entry alignment (`pad < 8` and
  `(raw_len + pad) % 8 == 0`) across all non-overflowing `usize` lengths and calls the crate's
  `build_fanout_from_first_bytes` and `fanout_bucket_bounds` helpers over symbolic sorted
  first-byte sequences (`#[kani::unwind(260)]`).
- `proof_prolly_boundary_hierarchy`: proves `SRP1` content-defined boundary hierarchy
  (`is_prolly_boundary_hash(level, h, mask) => is_prolly_boundary_hash(level - 1, h, mask)`)
  and `MAX_PROLLY_LEVEL` / zero-mask termination across all `(u32, u8, u32)` inputs.
- `proof_hex_decode_bijection`: proves exact round-trip and canonical lowercase rejection
  bijection of `hex_decode_exact::<2>` across all `2^16` byte pairs and all `2^32` 4-byte
  candidate strings (`#[kani::unwind(6)]`).
- `proof_dag_framing_and_bloom`: proves `SRDAG\x00\x00\x01` section offset overflow safety
  across all `(u32, u32, usize)` header counts and proves changed-path Bloom byte sizing and
  double-hashed bit indexing (`k = 7`, `10` bits/key) never overflow or index out of bounds.
