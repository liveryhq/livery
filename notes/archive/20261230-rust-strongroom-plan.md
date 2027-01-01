# Canonical Rust Strongroom (`livery-strongroom`) and v1 Removal

Status: landed

Companion to
[20261229-rust-architecture-and-performance.md](../20261229-rust-architecture-and-performance.md),
[20261230-rust-naming-conventions.md](../20261230-rust-naming-conventions.md),
[20261230-rust-os-plan.md](../20261230-rust-os-plan.md),
[20261230-cbor-maturin-wrapper-plan.md](../20261230-cbor-maturin-wrapper-plan.md),
[20261230-os-maturin-wrapper-plan.md](../20261230-os-maturin-wrapper-plan.md), and
[20261229-strongroom-pre-rust-plan.md](20261229-strongroom-pre-rust-plan.md).

Builds the canonical Rust `livery-strongroom` crate (`packages/rust/strongroom`, `0.1.0`)
on hardened `livery-cbor` and `livery-os` with all Strongroom v1 spec, control-record,
and facade baggage removed. Leaves pure-Python `packages/strongroom` untouched under
Option A so `setup.sh` and `WORKSHOP_SKIP_NATIVE_SYNC=1` control-plane CI jobs (`plan`,
`static`, `gate`) suffer zero bootstrap chicken-and-egg while `livery-toolroom` and
`livery-footman` port to Rust next. The `packages/python/strongroom` (`0.7.0`) `maturin`
cutover and deletion of `packages/strongroom` follow immediately after Rust `fm`
replaces the Python bootstrap path (recorded under `Temporary, replaced by`).

## Ground-truth contracts (do not violate)

1. **Pure Cargo crate, Cargo features (`fs`, `http`, `blake3`, `zstd`), `wasm32-unknown-unknown` portability, domain neutrality, and `layout = 1` wire authority:**
   - `packages/rust/strongroom` (`livery-strongroom` `0.1.0`, Edition `2024`,
     `rust-version = "1.100"`, `license = "MIT OR Apache-2.0"`,
     `#![forbid(unsafe_code)]`, `#![deny(missing_docs)]`, `[lints] workspace = true`)
     depends on hardened `livery-cbor`, `sha2`, `unicode-normalization` (pinned Unicode
     `16.0.0`, paired with a pinned Unicode `16.0.0` full case-folding table), and
     pure-Rust `ruzstd` (when `not(feature = "zstd")` or as pure-Rust fallback), with
     `default = ["fs", "http", "blake3", "zstd"]`.
   - `fs` (`dep:livery-os`) gates all host-OS and POSIX/Windows filesystem bindings
     (`LocalTier`, `FolderSource`, cross-process `livery_os::LockFile`, `(pid, proc_start)`
     liveness probing, on-disk `View` materialisation, `WriteBatch::{put_file, collect}`,
     `Store::{create, open, root, view, open_view, views, path, fetch, write_listing}`,
     and `ObjectReader::backing_file`). When `fs` is disabled, the full in-store engine
     (`Store::{create_in, open_in}`, `MemoryTier`, `FakeTier`, `WriteBatch`, `ObjectReader`,
     `Map`, `Refs`, `index/midx`, `index/dag`, `diff`/`merge`, `export_pack`/`import_pack`,
     `prefetch`, `sweep`, `compact`, `scrub`, `erase`) compiles and runs over any `Tier` on
     `wasm32-unknown-unknown` (browsers, Cloudflare Workers + R2 via Sans-IO `MemoryTier`,
     and WASI sandboxes).
   - `zstd` (`dep:zstd`, `dep:zstd-safe`) keeps C `libzstd` default-on for native targets
     and optional so `--target wasm32-unknown-unknown` (which lacks C `libc` headers for
     `zstd-sys` on all hosts) compiles cleanly using pure-Rust `ruzstd` to decode
     `ENCODING_ZSTD` (`1`), `ENCODING_ZSTD_DICT` (`2`), and raw-prefix
     `ENCODING_ZSTD_DELTA` (`3` via an RFC 8878 minimal dictionary seed swapped with the raw
     prefix window and `[1, 4, 8]` repeat offsets, failing closed with
     `FormatErrorKind::CompressionError` on corrupt frames or oversized windows), while
     encoding falls back to `ENCODING_PLAIN` (`0`) when `zstd` is disabled.
   - `blake3` (and 1024-byte Bao outboards) is enabled by default behind Cargo feature
     `blake3` so FIPS-only and minimal SHA-256-only builds compile it out cleanly.
   - Synchronous HTTP/TLS (`ureq` + `rustls`, zero OpenSSL, zero `tokio`) sits behind
     Cargo feature `http`, independent of `fs`.
   - Zero `SystemTime::now()`, `Instant::now()`, `thread::spawn`, or `getrandom`/`rand`
     outside `#[cfg(feature = "fs")]` / `#[cfg(not(target_arch = "wasm32"))]`:
     `StoreOptions::with_clock_ns` provides an injectable `u64` epoch-nanosecond clock
     (defaulting to `SystemTime::now()` on native targets and a safe non-panicking `0`
     clock on `wasm32`), and generated `store_id` / writer lease IDs hash
     `(clock_ns, atomic_counter)` (mixing `std::process::id()` only under `fs`).
   - Preserves `layout = 1` on-disk layout (`strongroom.cbor`, `objects/`, `refs/`,
     `index/`) and core wire formats (`SRT1`, `SRP1`, `SRV1`, `SRR1`, `SRA1`,
     `SRPACK\x00\x01`, `SRPIDX\x00\x01`, `SRMIDX\x00\x01`, `SRDAG\x00\x01`, 45-byte
     CRC32C `verified.log`, 32-byte raw `refs/<namespace>`) identically across Linux,
     macOS, and Windows, and keeps every on-disk `objects/pack/*.pack` and static
     HTTP/R2 tier pack strictly self-contained (`flags == 0`, byte-compatible with live
     `https://tools.livery.sh` R2 packs and pointers).
   - Keep all VCS porcelain policy (`.gitignore` grammar, secret patterns, `change-id`
     headers, sign-on-publish) out of `livery-strongroom`; `livery-strongroom` owns only
     domain-neutral storage, index, view-walk, and pack-transfer primitives.
   - `packages/rust/strongroom` is not a Python `native_member`. Pure-Python
     `packages/strongroom` and `packages/strongroom/spec/` stay untouched for the entire
     duration of this plan so `setup.sh` and CI control-plane jobs remain unaffected.
2. **Complete removal of v1 spec and control-record baggage (no v1 back-compat):**
   - **Zero string timestamps in Strongroom:** 20-byte ASCII RFC 3339 UTC `Z` timestamps
     (`YYYY-MM-DDTHH:MM:SSZ`, `UtcTimestamp`) live in `livery-os` for `toolroom`,
     `workshop`, and `forge`. `livery-strongroom` drops `check_timestamp`, `Clock`,
     `now()`, `invalid_timestamp` from `spec/errors.md`, and `"timestamps"` from
     `spec/vectors/records.json`. Every Strongroom timestamp is a `u64` epoch nanosecond
     field (`at_ns`, `epoch_ns`, `pruned_at_ns`, `synced_at_ns`).
   - **Single-`ProllyMap` refs (`MapKind::Refs`, `SRP1` `map_kind = 2`) with uniform
     metadata-preserving candidates:**
     - Drop `RefRecord`, `Version.attachments["ref_meta"]`, mandatory `by: Subject`, and
       `SRT1` ref-map wording. Commit provenance (`receipt`, `headers`, `parents`) lives
       on `SRV1`.
     - Every ref value in `MapKind::Refs` encodes as one uniform shape:
       `[+ [digest: bstr(32), ?meta: non_empty_map]]`, strictly sorted in canonical CBOR
       byte order with no duplicate entries (`len == 1` is a clean ref; `len >= 2` is a
       conflict preserving per-candidate metadata).
     - Exact mutation and merge rules over `(digest, meta)`:
       - `write-once`: freezes `(digest, meta)`; any digest change, metadata change, or
         deletion fails with `WriteOnceRefused`.
       - `monotone`: requires `SRV1` fast-forward ancestry (`cur` is an ancestor of
         `new`, including `new == cur` for metadata-only updates); refuses non-descendants
         with `NotFastForward` and deletions with `RefProtected`.
       - `merge = "lww"`: incoming `(digest, meta)` wins, including metadata-only
         updates.
       - `merge = "conflict"`: equal `(digest, meta)` collapses to one candidate;
         differing `digest` or differing `meta` produces sorted unique candidates
         (`len >= 2`), resolved via `WriteBatch::resolve_ref`.
       - `merge = "map-union"`: requires empty `meta` on all sides (refusing non-empty
         `meta` with `FormatError(code="invalid_policy")` instead of silently dropping
         metadata) and recursively merges pointed-to `SRP1` `ProllyMap`s.
     - `RefExpect` covers metadata-only changes: `Any`, `Absent`, `Target(Digest)`, and
       `Exact { target: Digest, meta: BTreeMap<String, Value> }`.
     - Atomicity is strictly single-namespace (one `refs/<namespace>` head file per
       namespace). `WriteBatch::commit_refs(self, namespace, opts)` enforces that boundary
       in the type system and carries `base_version: Option<Digest>` inside
       `RefCommitOptions` for 3-way merge of concurrent updates.
   - **Minimal `ViewRecord` (drop `entries` and `rungs`):** `index/views/<id>.cbor`
     stores only `{id, at, tree, writable, ?paths, ?conflicts}`. Per-rung counts are
     returned directly as `ViewStats` from `Store::view()` and `View::update()` (avoiding
     stale counts after partial incremental updates). View integrity checks use
     `View::status()`.
   - **Pinned Unicode and deterministic `diff3`:** `spec/profiles.md` pins Unicode
     `16.0.0` NFC normalization and full case-folding (`unicode-normalization` + pinned
     Unicode `16.0.0` table). `spec/merge.md` (referenced from `spec/tree.md`) pins the
     exact line-level `diff3` LCS and hunk-coalescence algorithm matching
     `spec/vectors/merge.json`.
   - **Explicit chunked-file entry kinds (zero byte-magic sniffing):** `SRT1` and `SRP1`
     (`MapKind::Directory`) distinguish raw leaf files (`EntryKind::Blob = 0`,
     `EntryKind::Executable = 1`) from `SRR1` chunked files (`EntryKind::ChunkedBlob = 7`,
     `EntryKind::ChunkedExecutable = 8`, carrying logical file byte `size` and the `SRR1`
     recipe `digest`). `WriteBatch::{put, put_reader, put_file}` always record
     `KIND_HINT_BLOB = 0`; `Store::get` and `Store::open_object` never auto-expand `SRR1`
     bytes (`Store::open_recipe` opens explicit `SRR1` readers); and `sweep`, `bundle`,
     and `View` materialisation dispatch strictly on schema/entry kinds rather than
     guessing structure from payload prefixes.
   - **One 33-byte `Copy` `Digest`:**
     `Digest { algorithm: Algorithm, bytes: [u8; 32] }` (`digest.algorithm()`,
     `digest.as_bytes()`, `Digest::parse`, `Digest::from_bytes`) is used end-to-end
     internally and publicly; `<algorithm>:<64hex>` formatting happens solely at
     `Display` / `FromStr` boundaries.
3. **Private `WriteBatch` staging, existing-object reuse protection, and safe GC:**
   - Delete the global 64-shard unsealed map and per-thread pack arenas. Each
     `WriteBatch` owns private staged buffers and temp files invisible to `&Store` and
     sibling `WriteBatch`es until `commit()` or `commit_refs()`. Dropping an uncommitted
     batch discards its staging with zero cross-batch dangling references.
   - On commit, staged small objects roll across one or more immutable `.pack`/`.idx`
     files split at `policy.pack_target` (`64 MiB`).
   - Every `WriteBatch` creates `index/writers/<id>.cbor` plus an append-only
     `index/writers/<id>.roots` file (raw 32-byte digests) recording every
     already-existing digest reused via deduplication (`put`, `put_reader`, `put_file`,
     `collect`), referenced by staged trees/maps/recipes/versions, or targeted by staged
     ref updates. `.roots` is durably flushed before any commit proceeds (protecting both
     loose objects and entries inside older `.pack` files being compacted).
   - `Store::sweep()` and `Store::compact()` acquire `index/seal.lock`
     (`livery_os::LockFile`) across their final rescan of `refs/*`, `index/views/*`, and
     every live `index/writers/*.roots` (walking newly reachable closures into the live
     bitset) before unlinking any loose file or superseded `.pack`.
   - `sweep()` skips `io::ErrorKind::NotFound` on concurrently removed
     `index/views/*.cbor`, `refs/*`, and `index/writers/*` files, fails closed with
     `FormatError` / `StoreError::Io` on any corrupt or unreadable ref head, writer lease,
     `.roots` log, or view record, scopes `index/pruned/<ns_hex>--<ver_hex>.cbor` cuts
     strictly to the namespace that recorded them, and treats `StoreError::ErasedObject`
     as a terminal tombstoned cut so legal erasure never blocks `sweep` or future commits.
   - **Single pack/loose publication chokepoint and local-vs-fetching read split:**
     All pack and loose publication passes through one `index/seal.lock`-guarded helper
     that refuses tombstoned digests (`is_erased`) and bounds/breaks delta chains to
     `<= MAX_PACK_REF_DEPTH` (`8`). Internal indexers and walkers call local-only reads
     (`get_local`, retrying `midx` lookup once if a concurrent `compact()` unlinked a
     superseded pack) and never trigger remote fetches while holding `index/seal.lock`.
   - **Bounded pack decompression and streaming `import_pack`:**
     Decompression caps initial allocation to `plain_size.min(64 KiB)`, hard-stops at
     `min(plain_size, max_pack_entry_bytes) + 1` bytes (`StoreOptions::max_pack_entry_bytes`
     defaults to `256 MiB` on native targets and `32 MiB` on `wasm32`), reads individual
     pack slices via `RandomAccess` (`pread` / `get_range`) caching only `.idx` headers +
     a byte-bounded base cache, and streams `import_pack` entries without buffering an
     entire decompressed wire pack in RAM.
4. **Compact single-job public API (5 core handles, internal storage details):**
   - No `Store::put` (all object, tree, map, and ref writes go through `WriteBatch`), no
     `Store::gc` (keep explicit `sweep` and `compact`), and `shed` + `evict` merge into
     `Store::evict(digest, EvictScope::{LooseOnly, All}) -> Result<bool>`.
   - `ObjectEngine`, `RefEngine`, `Recipe`/segments, `ProllyNode`/`BlockStore`,
     `PackIndex`, `MultiPackIndex`, `DagIndex`, `WriterLease`, and `PrunedCut` stay
     `pub(crate)`.
   - Zero-copy borrowed views `TreeRef<'a>` (`SRT1` `<= 256` entries, `<= 16 KiB`) and
     `ProllyNodeRef<'a>` (`SRP1`) scan variable-length CBOR entries sequentially via
     `livery_cbor::Reader<'a>` with zero heap allocations and early exit once
     `entry_key >= target` (never pretending CBOR entries support binary search without
     an offset table), proved by a counting `#[global_allocator]` test. Across large
     directories and maps, `SRP1` tree height gives `O(log N)` block reads.
   - Fixed CBOR map schemas assert
     `const { assert!(livery_cbor::is_canonical_key_order(&[...])); }` at compile time.
   - `midx` maintains a two-level disposable index (`index/midx` base table +
     append-only CRC32C-framed `index/midx.log` L0 delta up to `1,024` entries alongside
     `index/verified.log`), folding L0 into `index/midx` via a streaming binary merge
     under `index/seal.lock` without decoding untouched base rows to structs (and scanning
     `objects/pack/*.idx` only when `index/midx` is missing or corrupt). `midx` lookups
     check the bounded in-memory L0 map first and binary-search `index/midx` via
     `RandomAccess` (`livery_os::open_readonly_shared` + `read_exact_at` on `LocalTier`,
     `Tier::get_range` on non-`fs` tiers), caching only the header, pack names, and
     1,024-byte fanout (~1.5 KiB) in RAM with zero `unsafe` `mmap`.
   - `ObjectReader::read_at` verification rules:
     - Packed entries are decompressed and digest-verified whole when opening the reader.
     - Loose `blake3` objects verify per 1 KiB Bao slice when an outboard exists in
       `index/outboards/<hex>.bao` (otherwise verified whole on open).
     - Loose `sha256` objects are verified whole on landing/fill (recorded in `midx` /
       `verified.log`), size-checked (`file_len == plain_size`) on `Store::open_object`,
       trusted for local `read_at` slices thereafter, and re-verified whole on
       `Store::get()` and `Store::scrub()`.
     - Unverified remote `sha256` objects are never range-read directly; callers either
       fetch and verify whole or read verified `SRR1` chunk recipes.
   - Materialiser and view-walk rules:
     - Loose blobs use `livery_os::clone_file` with `CloneOptions::Writable` when
       `writable`, `CloneOptions::ReadOnly` when `!writable && !(cfg!(unix) && executable)`,
       and `CloneOptions::Writable` followed by sealing when `cfg!(unix) && !writable && executable`;
       packed blobs decompress directly from `.pack` into `dest` (`MadeRung::Copy`) in
       `view()` and `update()` without touching `index/extracted/`; `index/extracted/<hex>`
       (read-only `0o444`, zero `.x` suffix on any OS) is created strictly by
       `Store::path(digest)`, unlinked on `erase()`, and pruned of unreferenced files
       during `sweep()`.
     - `View::status()` and `WriteBatch::collect()` unescape each directory's `readdir`
       batch to logical UTF-8 names and sort by logical UTF-8 bytes before advancing a
       lockstep `TreeRef<'a>` / `ProllyNodeRef<'a>` cursor over the view's base tree.
       Tracked non-directory entries in the base tree always win over ignore rules (never
       consulting `WalkFilter`). Ignored directories absent from the base tree prune
       before `readdir()` with zero inner syscalls; ignored directories present in the
       base tree descend in tracked-only mode.
     - `WalkFilter::classify(&self, rel_path, name, kind, size)` returns `Include`,
       `Ignore`, or `Quarantine { reason }`; quarantined untracked entries are neither
       read nor ingested, stay untouched on disk, and surface in
       `ViewStatus::quarantined` and `CollectedTree::quarantined`.
     - **Guarded `StatCache` alias carry-forward and parked-entry preservation:** On a
       `StatCache` hit during `collect()`, `aliases` from the matching base-tree entry are
       copied forward strictly when `base_entry.digest == cached.digest`, and non-materialised
       parked base entries (`Version`, `Fifo`, `BlockDev`, `CharDev`, `Socket`, `Whiteout`)
       not replaced on disk are preserved across `view -> collect`. `Store::view` and
       `open_view` canonicalize view paths to absolute paths, and `View::update` checks
       ancestor/descendant dirty path prefixes and refuses traversing intermediate symlinks.
5. **Disposable `index/dag` (`SRDAG\x00\x01` + `index/dag.log`) and wire-only thin packs (`PACK_FLAG_THIN = 0x0002`):**
   - `index/dag` (`SRDAG\x00\x01`, paired with an L0 `index/dag.log` delta folded every
     `1,024` commits) is a disposable binary commit-graph and first-parent changed-path
     Bloom index beside `index/midx` (deletable with zero data loss, trailer-verified on
     open and rebuilt automatically via iterative heap-stack DFS if absent or corrupt,
     updated synchronously under `index/seal.lock` whenever `SRV1` records land with zero
     unindexed tip buffer, pruned during `sweep()` and `erase()`, and read via
     `RandomAccess`).
   - Section 3 stores sorted unique 36-byte `(digest: [u8; 32], row_id: u32)` entries
     pointing into append-only `row_id` rows in Sections 4-6 (`tree`, `p0`, `p1`/octopus,
     `generation`, `bloom_offset`, `bloom_len`, `flags`), decoupling digest order from
     parent `row_id`s and Bloom offsets. Commits whose parent is an unindexed `PrunedCut`
     record `DAG_FLAG_SHALLOW_BOUNDARY = 0x0002` and `generation = 0` (disabling
     generation-floor cutoffs whenever a `generation == 0` node sits on the active walk
     frontier). Bloom filters (`10` bits/key, `k = 7`) index strictly first-parent
     `diff_trees(p0.tree, v.tree)` paths and ancestor directory prefixes, powering
     `Store::first_parent_may_touch(version, rel_path)`.
   - `Store::missing_objects` runs a two-color (`WANT` / `HAVE`) generation-ordered
     max-heap walk in `index/dag` (never walking `have_roots` back to commit 0) paired
     with lockstep tree-spine diffing (`O(k log N)`), multi-parent `{p_i.tree}` merge
     pruning, and non-directory leaf/version child closure (`SRV1` `attachments` and
     `receipt`, `SRR1` segments, `KIND_CONFLICT` digests, and `KIND_VERSION` targets).
   - `PACK_FLAG_THIN = 0x0002` in the 16-byte `SRPACK\x00\x01` header is reserved
     strictly for wire streams from `Store::export_pack` when
     `ExportOptions { thin: true, max_delta_base_bytes, .. }` is set (default
     `thin: false`, `max_delta_base_bytes = 8 MiB`); on-disk `.pack` readers continue
     rejecting `flags != 0` with `FormatErrorKind::UnsupportedFlags`. Path-matched
     `(old_digest, new_digest)` pairs emit `zstd-delta` (`encoding = 3`, `has_ref = 1`)
     even when `old_digest` is in `have` or `plain_size > policy.pack_threshold` (bounded
     by `max_delta_base_bytes`, with `WindowLog` clamped to `10..=24` and LDM above
     `1 MiB` on encode, paired with `WindowLogMax(24)` on decode). `Store::import_pack`
     resolves external `ref_digest` bases locally (failing closed with `MissingObject` if
     absent), verifies reconstructed digests and structured CBOR payloads, and thickens
     into loose whole files (`> pack_threshold`, returning `pack_name: None` when all
     entries land loose) or self-contained `flags = 0` local `.pack` files.
6. **Per-phase `100.0%` coverage, Kani verification, and standalone `fm`:**
   - Every phase lands at `100.0%` coverage on `packages/rust/strongroom`, passes
     `fm lint.kani`, `fm docs.build`, and `fm check`, and is independently mergeable.
   - Zero em-dashes in repository files or commit messages. Invoke every task as
     standalone bare `fm` or `fm -C=<worktree>` (never chained or wrapped).

## Public API Surface (5 core handles)

| Type | Responsibility | Methods |
| --- | --- | --- |
| `Store` | Open, read, inspect, and maintain | `create_in`, `open_in`, `create` (`fs`), `open` (`fs`), `remove(self)`, `get`, `open_object -> ObjectReader`, `open_recipe -> ObjectReader`, `stat`, `path` (`fs`), `fetch` (`fs`), `batch -> WriteBatch`, `view -> (View, ViewStats)` (`fs`), `open_view -> View` (`fs`), `views` (`fs`), `map(root) -> Map`, `refs`, `ref_entry`, `namespace_history`, `merge_base`, `first_parent_may_touch`, `diff_trees`, `merge_trees`, `merge_versions`, `missing_objects`, `export_pack`, `import_pack`, `prefetch`, `evict(digest, EvictScope)`, `erase`, `sweep`, `compact`, `scrub`, `write_listing` (`fs`), `build_listing` |
| `WriteBatch<'a>` | All object, tree, map, and ref writes (private staging + `.roots` lease) | `put`, `put_reader`, `put_file` (`fs`), `collect -> CollectedTree` (`fs`), `build_map`, `edit_map`, `set_ref`, `remove_ref`, `resolve_ref`, `commit(self)`, `commit_refs(self, namespace, opts) -> Digest`, `abort(self)` |
| `ObjectReader` | Random-access reads and passthrough backing | `len`, `is_empty`, `read_at(offset, &mut buf)`, `backing_file -> Option<BackingSlice>` (`fs`) |
| `Map<'a>` | Read-only `SRP1` sorted map handle | `get`, `range`, `rank`, `diff`, `edit(&mut WriteBatch)` |
| `View<'a>` (`fs`) | One materialised checkout | `id`, `path`, `tree`, `writable`, `paths`, `conflicts`, `status`, `update -> ViewStats`, `resolve_conflict`, `remove(self)` |

Supporting public types: `Digest`, `Algorithm`, `MapKind`, `TreeEntry`, `ConflictTerm`,
`CollectedTree`, `DirKind`, `NamespaceConfig`, `StoragePolicy`, `Tier` trait (`MemoryTier`
with Sans-IO `seed`, sparse `seed_range`, `take_missing_reads -> Vec<TierReadRequest>`, and
`take_writes -> Vec<TierWrite>`, `FakeTier` wrapping `MemoryTier`, `Tier::cas` +
`TierCapabilities::cas`, feature-gated `LocalTier` behind `fs`, and feature-gated
`HttpTier` behind `http`), `Source` (`Source::Tier`, `Source::Http`, and `fs`-gated
`Source::Folder`), `OriginHint`, `Grant`, `RefEntry`, `RefExpect`, `RefCommitOptions`,
`NamespaceOp`, `TreeDiffEntry`, `MergeResult`, `ViewStats`, `ViewRecord`, `ViewStatus`,
`ViewConflict`, `fs`-gated `WalkFilter` trait (`GlobWalkFilter`, `FilterDecision`,
`DiskEntryKind`, `QuarantinedPath`), `EvictScope`, `SweepReport`, `CompactReport`,
`ScrubReport`, `ImportReport`, `Landed`, `StoreError`, `FormatErrorKind`, and
`#[non_exhaustive]` `*Options` structs (`StoreOptions`, `ExportOptions`, `SweepOptions`,
`CompactOptions`, and `fs`-gated `ViewOptions`, `StatusOptions`, `CollectOptions`).

## Phases

### Phase 1: Canonical v1-free `spec/`, crate scaffold, core types, wire codecs, `SRDAG`, zero-copy views, and Kani proofs

Status: landed
Depends on: `livery-cbor` (`0.4.0`) and `livery-os` (`0.1.0`, `LockFile`, `UtcTimestamp`)

#### Deliverables

- Scaffold `packages/rust/strongroom` (`livery-strongroom` `0.1.0`,
  `default = ["fs", "http", "blake3", "zstd"]`, `unicode-normalization`), register
  `"rust/strongroom": "rust.strongroom"` in `tests/test_docs_workspace_invariants.py`,
  and copy canonical specs, golden vectors, and conformance suites into
  `packages/rust/strongroom/spec/` (leaving `packages/strongroom/spec/` untouched).
- Clean v1 remnants and specify `tally`-enabling refinements in
  `packages/rust/strongroom/spec/`:
  - `records.md` and `vectors/records.json`: remove 20-byte ASCII timestamp rules and
    `"timestamps"` vectors (owned by `livery-os`); remove `ViewRecord.entries` and
    `rungs`.
  - `refs.md`, `prolly.md`, `vectors/refs.json`, and `vectors/prolly.json`: rename
    `SRP1`'s `schema_id` (`SCHEMA_GENERIC`, `SCHEMA_DIRECTORY`, `SCHEMA_REFS`,
    `SCHEMA_BLOB_MAP`) to `map_kind: MapKind` (`MapKind::{Generic = 0, Directory = 1,
    Refs = 2, BlobMap = 3}`); remove `ref_meta` and `SRT1` ref-map wording; specify
    uniform `[+ [digest: bstr(32), ?meta: non_empty_map]]` values, `(digest, meta)`
    mutation and merge rules (`write-once`, `monotone`, `lww`, `conflict`, `map-union`),
    and single-namespace atomicity.
  - `profiles.md` and new `merge.md` (linked from `tree.md`): pin Unicode `16.0.0` NFC +
    full case-folding and deterministic line-level `diff3` LCS/hunk coalescence.
  - `pack.md` and new `dag.md` (linked from `layout.md` and `README.md`): specify
    wire-only `PACK_FLAG_THIN = 0x0002` (with `WindowLog` `10..=24` / `WindowLogMax(24)`
    and thickening on `import_pack`, keeping on-disk `.pack` files strictly `flags == 0`)
    and disposable `index/dag` (`SRDAG\x00\x01`, 36-byte `(digest, row_id)` Section 3,
    append-only `row_id` Sections 4-6, `DAG_FLAG_BLOOM_ALL = 0x0001`,
    `DAG_FLAG_SHALLOW_BOUNDARY = 0x0002` with `generation = 0`, and `10`-bit `k = 7`
    first-parent changed-path Bloom slab).
  - `layout.md`, `digest.md`, `materialiser.md`, `lifecycle.md`, and `errors.md`: update
    `stat/<sha256(resolved_at)>.cbor`, phrase `blake3` as a default-on Cargo feature,
    document `index/writers/<id>.roots`, `index/dag`, incremental `midx`, `read_at`
    verification rules, fail-closed `sweep()` on corrupt view records, direct
    `.pack -> dest` decompression, `index/extracted/<hex>` without `.x`, lockstep
    logical-UTF-8-sorted base-tree cursor with tracked-over-ignore precedence, scoped
    `WalkFilter` / `QuarantinedPath`, unconditional `StatCache` alias carry-forward, map
    `StoreError::LockTimeout` `.code()` to `"lock_timeout"` (matching
    `livery_os::OsError::LockTimeout` instead of v1 `"store_busy"`), and remove
    `invalid_timestamp` and the duplicated `cbor.CodecError` table.
- Implement core modules (`#![forbid(unsafe_code)]`, `#![deny(missing_docs)]`):
  - `error.rs`, `digest.rs` (33-byte `Copy` `Digest`, `sha256`, feature-gated `blake3` +
    Bao, `crc32c`, IEEE `crc32`), `chunkers.rs` (`fixed`, normalized `fastcdc` with pinned
    gear table), and `escape.rs` (pinned Unicode `16.0.0` NFC + casefold + `%XX` +
    Windows reserved names).
  - Format codecs with compile-time `is_canonical_key_order` assertions: `manifest.rs`,
    `policy.rs`, `tree.rs` (single `TreeEntry` enum, `ConflictTerm`,
    `simplify_conflict_terms`, zero-alloc early-exit linear-scan `TreeRef<'a>`),
    `prolly.rs` (`SRP1`, `map_kind: MapKind` replacing `schema_id`, uniform
    `MapKind::Refs` candidate codec, zero-alloc early-exit linear-scan
    `ProllyNodeRef<'a>`), `version.rs`, `recipe.rs`, `annotation.rs`,
    `records.rs` (zero string timestamps, minimal `ViewRecord`), `compression.rs`
    (with `WindowLog` `10..=24`, LDM `> 1 MiB`, and `WindowLogMax(24)` delta guards),
    `pack.rs` (including `PACK_FLAG_THIN` wire framing while rejecting `flags != 0` on
    disk), `midx.rs`, and `dag.rs` (`SRDAG\x00\x01` binary codec and Bloom filter).
- Add crate-internal golden-vector tests, counting-allocator zero-alloc tests proving
  `TreeRef::lookup` and `ProllyNodeRef::lookup` perform zero heap allocations, Kani
  proofs (`proof_crc32c_and_vlog_framing`, `proof_pack_padding_and_fanout`,
  `proof_prolly_boundary_hierarchy`, `proof_dag_framing_and_bloom`), and initial
  `README.md` / `docs/index.md` at `100.0%` coverage.

#### Acceptance

- [x] `fm -C=<worktree> test packages/rust/strongroom` exits 0 across all golden vectors, `SRDAG` / thin-pack framing tests, `ruzstd` pure-Rust decode tests, and zero-allocation tests.
- [x] `fm -C=<worktree> coverage.report packages/rust/strongroom` reports `100.0%` (`100.0% (39802/39802) - no missing lines or branches`).
- [x] `fm -C=<worktree> lint.kani packages/rust/strongroom` exits 0 (`1m40s` across all 6 Kani proofs).
- [x] `cargo check --manifest-path packages/rust/strongroom/Cargo.toml --no-default-features` and `cargo test --offline --no-default-features --features blake3 --tests` (with `RUSTFLAGS="-D warnings"`) exit 0.
- [x] `cargo check --manifest-path packages/rust/strongroom/Cargo.toml --target wasm32-unknown-unknown --no-default-features --features blake3` exits 0 (`1.85s` via hermetic `toolroom` `rust_std_wasm32_unknown_unknown` `1.100.1`, continuously gated in `build.cargo` via `[[rust.targets]]`).
- [x] `fm -C=<worktree> lint.clippy`, `fm -C=<worktree> lint.rustdoc`, `fm -C=<worktree> docs.build`, and `fm -C=<worktree> check` exit 0.

---

### Phase 2: `Tier`, `ObjectEngine`, `ObjectReader`, incremental `midx`, private-staging `WriteBatch`, leases, `sweep`, `compact`, and `erase`

Status: landed
Depends on: Phase 1

#### Deliverables

- `tier.rs`: `Tier: Send + Sync`, `TierCapabilities`, `Grant`, `ObjectMeta`,
  `validate_tier_key`, `LocalTier` (built on `livery_os`), `FakeTier`, and feature-gated
  `http.rs` (`HttpTier` + `fetch_url` via `ureq` + `rustls`, redirect header stripping on
  `(scheme, host, port)` changes, range coalescing, `401`/`403`/`451` -> `PolicyDenied`,
  `404` -> `MissingObject`).
- `objects.rs` and `midx_store.rs`:
  - `ObjectEngine` with zero global unsealed map and zero per-thread pack arenas.
  - Incremental `midx` merge under `index/seal.lock` (`livery_os::LockFile`) without
    re-reading older `.idx` files; full `.idx` rebuild only when `midx` is missing or
    corrupt; `read_exact_at` lookups caching only header, pack table, and fanout in RAM
    (zero `unsafe` `mmap`).
  - `ObjectReader` implementing the explicit `read_at` verification rules (packed whole,
    loose `blake3` Bao slice, loose `sha256` size-check + landing verification, no
    unverified remote `sha256` range reads) and `backing_file` (verifying loose presence
    after `evict`).
  - `SRR1` `FastCDC` chunked ingest (`ingest_chunked_stream`), `build_listing` /
    `write_listing`, remote pack range reads, `evict(digest, EvictScope::{LooseOnly, All})`,
    `scrub`, and crash-safe `erase` preserving `kind_hint` and pruning `index/dag`.
- `batch.rs`: private-staging `WriteBatch<'a>` (`put`, `put_reader`, `put_file`,
  `index/writers/<id>.cbor` + append-only `.roots` flushed before commit, clean
  drop/`abort(self)` rollback, and `policy.pack_target` rollover across multiple
  `.pack`/`.idx` files on `commit()`).
- `sweep.rs` and `compact.rs`:
  - Dense `midx`-ordinal bitset `sweep()` acquiring `index/seal.lock` across the final
    rescan of `refs/*`, `index/views/*`, and live `index/writers/*.roots` (walking newly
    reachable closures), skipping `NotFound` and failing closed on corrupt/unreadable
    view records, pruning unreferenced `index/extracted/<hex>` and unreachable `index/dag`
    entries, and returning count/byte `SweepReport`.
  - `pack_target`-rolling `compact()` (zstd dictionary training, raw-prefix deltas,
    write-new -> swap-`midx` -> unlink-old crash safety) sharing `index/seal.lock` and
    live `.roots` protection.
- Concurrency regression tests proving: (a) an existing unreferenced loose or packed
  object reused inside a `WriteBatch` survives concurrent `sweep()` and `compact()`,
  (b) dropping batch A cannot leave dangling references in batch B, and (c) corrupt
  `index/views/*.cbor` makes `sweep()` fail closed.

#### Acceptance

- [x] `fm -C=<worktree> test packages/rust/strongroom` exits 0 covering `Tier` (`MemoryTier` sparse `seed_range` / `take_missing_reads` / `take_writes`, `FakeTier`, `LocalTier`, `HttpTier`, `Tier::cas`), `ObjectReader`, incremental `midx` (`RandomAccess` `File` vs `Tier` and `index/midx.log` L0 fold), `WriteBatch` rollover/rollback, dedup-vs-`sweep`/`compact` concurrency, fail-closed `sweep`, `index/dag` pruning, and `erase`.
- [x] `fm -C=<worktree> coverage.report packages/rust/strongroom` reports `100.0%` (`100.0% (39802/39802) - no missing lines or branches`).
- [x] `cargo check --manifest-path packages/rust/strongroom/Cargo.toml --no-default-features` (and `cargo test --offline --no-default-features --tests` with `RUSTFLAGS="-D warnings"`) exits 0 with zero `livery-os`, HTTP/TLS, or C `zstd-sys` dependencies.
- [x] `cargo check --manifest-path packages/rust/strongroom/Cargo.toml --target wasm32-unknown-unknown --no-default-features --features blake3` exits 0 (`1.85s`, plus `--no-default-features` in `1.13s`, both gated in `packages/rust/strongroom/workshop.toml` `[[rust.targets]]`).
- [x] `fm -C=<worktree> lint.clippy`, `fm -C=<worktree> lint.rustdoc`, and `fm -C=<worktree> check` exit 0.

---

### Phase 3: `Map`, single-map `MapKind::Refs` + `index/dag`, `diff`/`merge`, lockstep `View` materialiser, thin-pack `bundle`, `Store` facade, and conformance

Status: landed
Depends on: Phase 2

#### Deliverables

- `prolly_map.rs` and `map.rs`: `pub(crate)` `BlockStore`, `build_from_sorted`,
  `verify_tree`, `O(k log N)` `apply_mutations`, `diff`, 3-way `merge`, and
  `SRT1 <-> SRP1` directory helpers, exposed publicly via `Map<'a>` (`get`, `range`,
  `rank`, `diff`, `edit(&mut WriteBatch)`) and `WriteBatch::{build_map, edit_map}`.
- `refs.rs` and `dag.rs`: wait-free 32-byte head reads, cross-process
  `livery_os::LockFile`, uniform `[[digest, ?meta], ...]` `MapKind::Refs` values,
  `(digest, meta)` mutation and merge rules (including `map-union` rejecting non-empty
  `meta`), `RefExpect::{Any, Absent, Target, Exact}`, `RefCommitOptions` with
  `base_version`, single-namespace `WriteBatch::commit_refs`, `namespace_history`,
  `restore_namespace`, synchronous `index/dag` maintenance under `index/seal.lock`,
  `(generation, row_id)` max-heap `merge_base` and `monotone` ancestry checks (respecting
  `generation == 0` `DAG_FLAG_SHALLOW_BOUNDARY` nodes and `index/pruned/*.cbor` cuts),
  and `Store::first_parent_may_touch`.
- `diff.rs` and `merge.rs`: recursive `diff_trees` and deterministic `diff3` 3-way
  `merge_trees` / `merge_versions` (matching `spec/vectors/merge.json` and `spec/merge.md`).
- `views.rs`: `View<'a>` (`status`, `update -> ViewStats`, `resolve_conflict`,
  `remove(self)` via `livery_os::remove_sealed_all`), `Store::view -> (View, ViewStats)`,
  lockstep logical-UTF-8-sorted base-tree cursor with tracked-over-ignore precedence,
  directory-scoped `WalkFilter` (`GlobWalkFilter`, `FilterDecision::Quarantine`,
  `QuarantinedPath` on `ViewStatus` and `CollectedTree`),
  `WriteBatch::collect -> CollectedTree` (with sparse splicing, opt-in FastCDC `SRR1`
  chunking, unconditional `StatCache` alias carry-forward, and `allow_conflicts`),
  `prefetch()`, `check_required_annotations()`, `livery_os::clone_file` with
  `!writable && !(cfg!(unix) && executable)` hardlink gating, direct `.pack -> dest`
  decompression, and `index/extracted/<hex>` strictly for `Store::path(digest)` (zero
  `.x` suffix).
- `bundle.rs` and `store.rs`: two-color (`WANT` / `HAVE`) frontier `missing_objects`
  with multi-parent `{p_i.tree}` merge pruning and non-directory leaf/version child
  closure, `export_pack` with `ExportOptions { thin, max_delta_base_bytes }` and
  path-matched `zstd-delta` emission, thickening `import_pack` (testing external
  `MissingObject` refusal, intra-pack delta chains, and `ImportReport { imported > 0,
  pack_name: None }` when all thin entries land loose), and the final compact `Store`
  facade (`StoreOptions`, `ViewOptions`, `StatusOptions`, `CollectOptions`,
  `ExportOptions`, `SweepOptions`, `CompactOptions`) with zero `Store::put` and zero
  `Store::gc`.
- Data-driven tests executing all 5 `packages/rust/strongroom/spec/conformance/*.json`
  suites (updated for unified candidate shape, `Exact`, `base_version`, and
  `"lock_timeout"`), complete crate docs, and plan closeout to
  `notes/archive/20261230-rust-strongroom-plan.md`.

#### Acceptance

- [x] `fm -C=<worktree> test packages/rust/strongroom` exits 0 (`18s`, 109 tests across 7 binaries) across all unit, vector (`merge.json`), `index/dag` Bloom/frontier/shallow, thin-pack round-trip, lockstep `WalkFilter`/quarantine/`StatCache`-alias materialiser, `Map`, `RefExpect` / `map-union` / `base_version`, 21 named adversarial review regressions (including 6-thread concurrent `get` + `commit` + `compact` + `sweep`), full non-`fs` `Store::create_in(MemoryTier)` Sans-IO lifecycle (`WriteBatch` -> `commit_refs` -> `diff_trees` -> `merge_trees` -> `merge_base` / `index/dag` -> `export_pack` / `import_pack` -> `sweep` / `compact`), and all 5 conformance suites.
- [x] `fm -C=<worktree> coverage.report packages/rust/strongroom` reports `100.0%` (`100.0% (39802/39802) - no missing lines or branches`).
- [x] `cargo check --manifest-path packages/rust/strongroom/Cargo.toml --target wasm32-unknown-unknown --no-default-features --features blake3` exits 0 (`1.85s`, plus `--no-default-features` in `1.13s`, both gated in `packages/rust/strongroom/workshop.toml` `[[rust.targets]]`).
- [x] `fm -C=<worktree> lint.clippy` (`1.7s`), `fm -C=<worktree> lint.rustdoc` (`2.2s`), `fm -C=<worktree> docs.build` (`4m14s`, 933 pages, zero issues), and `fm -C=<worktree> check` exit 0.

**Audit (2026-12-31):**
- Verified fresh in `/Users/willem/.local/share/footman/worktrees/livery/feat-rust-strongroom-and-maturin`:
  - `fm -C=... test packages/rust/strongroom`: exit 0 (`18s`, 109 tests across 7 binaries).
  - `fm -C=... coverage.report packages/rust/strongroom`: `100.0% (39802/39802) - no missing lines or branches`.
  - `cargo check --offline --locked --manifest-path packages/rust/strongroom/Cargo.toml --target wasm32-unknown-unknown --no-default-features --features blake3` (`1.85s`) and `--target wasm32-unknown-unknown --no-default-features` (`1.13s`) via `toolroom`'s `extends = "rust"` composite sysroot view (`rust@1.100.1` + `rust_std_wasm32_unknown_unknown@1.100.1`), and gated automatically on `fm build.cargo` / `fm check` (`1.1s`).
  - `RUSTFLAGS="-D warnings" cargo test --offline --no-default-features --tests` and `--no-default-features --features blake3 --tests`: exit 0 (`0` warnings, 15 and 16 non-`fs` tests passing including Sans-IO `MemoryTier` demand-paging and pure-Rust `ruzstd` golden frames).
  - `fm -C=... lint.kani packages/rust/strongroom`: exit 0 (`1m40s` across all 6 `livery-strongroom` harnesses).
  - `fm -C=... lint.clippy`: exit 0 (`1.7s`).
  - `fm -C=... lint.rustdoc`: exit 0 (`2.2s`).
  - `fm -C=... format.rustfmt`: exit 0 (`5.7s`).
  - `fm -C=... docs.build`: exit 0 (`4m14s`, 933 pages, `rustdoc API pages for rust/cbor, rust/os, rust/strongroom`, zero issues).
- Contracts checked: `#![forbid(unsafe_code)]`, `#![deny(missing_docs)]`, and `[lints] workspace = true` active; zero em-dashes; pure-Python `packages/strongroom` and `packages/strongroom/spec` untouched; no `livery/__init__.py`.

## Temporary, replaced by

| Scaffold | Replaced by | Status |
| --- | --- | --- |
| Pure-Python `packages/strongroom` and `packages/strongroom/spec/` | Rust `livery-toolroom` + `livery-footman` (removing Python bootstrap from `setup.sh` and control-plane CI jobs), followed by `packages/python/strongroom` (`0.7.0`, `maturin`, bumping `toolroom` `LAYOUT_VERSION` from `1` to `2`, auto-resetting disposable `.workshop/strongroom`, dropping `"livery.strongroom._store"` from `lint.no-kill-zero`, migrating callers off `livery.strongroom.cbor` to `livery.cbor`, and deleting `packages/strongroom` including `packages/strongroom/notes/20260911-strongroom-plan.md` and orphaned `docs/_generated/api/{_canonical,_fields,_groups,_lifecycle}.md`) | active |

## Decision record

- **2026-12-30, Willem:** Treat pure-Python `packages/strongroom` as a retired prototype
  and `packages/rust/strongroom` as the canonical implementation with zero v1
  backwards-compatibility obligation.
- **2026-12-30, Willem:** Keep `blake3` enabled by default as a Cargo feature
  (`default = ["http", "blake3"]`) so FIPS-only and minimal builds compile it out cleanly
  via `--no-default-features`.
- **2026-12-30, Willem:** Move exact 20-byte ASCII `YYYY-MM-DDTHH:MM:SSZ`
  `UtcTimestamp` to `livery-os` (landed in `livery-os` `0.1.0`); remove all string
  timestamps from `livery-strongroom`.
- **2026-12-30, Willem (Option A):** Move straight from `livery-strongroom` to Rust
  `livery-toolroom` (and `livery-footman`), deferring the `packages/python/strongroom`
  `maturin` cutover and `git rm -rf packages/strongroom` until after Rust `fm` breaks
  the `setup.sh` / `WORKSHOP_SKIP_NATIVE_SYNC=1` Python bootstrap cycle.
- **2026-12-30 (Second-opinion review fixes):**
  - Replaced global unsealed map and per-thread arenas with private `WriteBatch` staging,
    `pack_target` rollover, and append-only `index/writers/<id>.roots` flushed before
    commit and re-scanned under `index/seal.lock` by `sweep()` and `compact()` (closing
    the dedup-skip vs. GC/compact race for both loose and packed objects).
  - Replaced unimplementable CBOR binary search with zero-allocation early-exit linear
    scan in `TreeRef<'a>` and `ProllyNodeRef<'a>`, and replaced `unsafe` `mmap` with
    incremental `midx` merge plus `read_exact_at` lookups caching only header/packs/fanout.
  - Unified `MapKind::Refs` (`SRP1` `map_kind = 2`) values to
    `[+ [digest: bstr(32), ?meta: non_empty_map]]` with explicit `(digest, meta)` rules
    (`map-union` rejects non-empty `meta`), metadata-aware `RefExpect::Exact`,
    `base_version` on `RefCommitOptions`, and single-namespace `WriteBatch::commit_refs`.
  - Dropped `entries` and `rungs` from `ViewRecord` (returning `ViewStats` from
    `view()`/`update()`), made `sweep()` fail closed on corrupt view records, defined
    explicit `ObjectReader::read_at` verification rules, pinned Unicode `16.0.0` and
    deterministic `diff3`, adopted the compact 5-handle API (`Store`, `WriteBatch`,
    `ObjectReader`, `Map`, `View`), merged `shed` into `Store::evict`, dropped `Store::put`
    and `Store::gc`, and moved `WriteBatch`, leases, `sweep`, and `compact` into Phase 2.
- **2026-12-30, Willem (Cross-crate naming alignment):** Aligned `livery-strongroom`
  identifiers with `livery-cbor`, `livery-os`, and `toolroom`: renamed `SRP1`
  `schema_id` (`SCHEMA_*`) to `map_kind: MapKind` (`MapKind::{Generic, Directory, Refs,
  BlobMap}`), renamed `DigestAlg` / `alg` to `Algorithm` / `algorithm`, aligned
  `StoreError::LockTimeout` `.code()` from `"store_busy"` to `"lock_timeout"` (matching
  `livery_os::OsError::LockTimeout`), and adopted `Store::remove(self)`,
  `View::remove(self)`, `WriteBatch::remove_ref`, and `WriteBatch::abort(self)` so
  Rust `Drop` exclusively frees an in-memory handle while `remove` deletes persisted
  state and `abort` rolls back staged writes (matching `AtomicFile`/`AtomicDir`).
- **2026-12-31, Willem (`tally`-enabling engine refinements):**
  - Added wire-only thin packs (`PACK_FLAG_THIN = 0x0002` via `ExportOptions { thin,
    max_delta_base_bytes }`) with path-matched `zstd-delta` emission (`WindowLog` clamped
    to `10..=24`, LDM `> 1 MiB`, paired with `WindowLogMax(24)` on decode) and thickening
    on `Store::import_pack`, keeping all on-disk and HTTP/R2 `.pack` files strictly
    self-contained (`flags == 0`).
  - Added disposable `index/dag` (`SRDAG\x00\x01`, 36-byte `(digest, row_id)` Section 3
    pointing into append-only `row_id` Sections 4-6, synchronous updates under
    `index/seal.lock`, `DAG_FLAG_SHALLOW_BOUNDARY = 0x0002` with `generation = 0` for
    `PrunedCut`-parented commits, and strictly first-parent `10`-bit `k = 7` changed-path
    Bloom filters exposed via `Store::first_parent_may_touch`), powering generation-heap
    `merge_base` / `monotone` checks and two-color `WANT` / `HAVE` frontier
    `missing_objects` with multi-parent `{p_i.tree}` merge pruning and leaf/version child
    closure.
  - Replaced flat ignore callbacks with a logical-UTF-8-sorted lockstep base-tree cursor
    where tracked entries always win over ignore rules, paired with directory-scoped
    `WalkFilter` (`classify(rel_path, name, kind, size)`), `GlobWalkFilter`, and
    `FilterDecision::Quarantine` (`QuarantinedPath` on `ViewStatus` and `CollectedTree`),
    keeping VCS porcelain policy out of `livery-strongroom`.
  - Kept `TreeEntry` free of synchronous Git-LFS `record_sha256_alias` hashing (leaving
    whole-file SHA-256 to `tally`'s async Git-edge index so `collect()` and `SRR1`
    commits never block on serial SHA-256), while fixing `StatCache` hits during
    `collect()` to preserve existing base-tree `aliases` unconditionally.
- **2026-12-31, Willem (`wasm32-unknown-unknown` portability, `fs`/`zstd` Cargo feature split, and Sans-IO `MemoryTier`):**
  - Split Cargo features into `default = ["fs", "http", "blake3", "zstd"]` (`fs = ["dep:livery-os"]`, `zstd = ["dep:zstd", "dep:zstd-safe"]` with pure-Rust `ruzstd` fallback) and made `cargo check --target wasm32-unknown-unknown --no-default-features --features blake3` an unconditional acceptance gate.
  - Exposed `Store::create_in(tier, algorithm, opts)` and `Store::open_in(tier, opts)` over a synchronous `Tier` extended with `Tier::cas` + `TierCapabilities::cas`, keeping native `File` `pread` (`RandomAccess`) and temp-file streaming fast paths when `LocalTier` (`fs`) is active while routing all non-`fs` persistence through `Tier` keys (`cas` on `refs/<ns>`, append-free `midx` / `<id>.roots`).
  - Added Sans-IO async-host bridging on `MemoryTier` (`seed`, sparse non-overlapping byte-extent `seed_range`, demand-paging miss capture `take_missing_reads -> Vec<TierReadRequest>`, and dirty-write journal `take_writes -> Vec<TierWrite>`, with `FakeTier` wrapping `MemoryTier`) so Cloudflare Workers + R2 and browser `fetch` hosts drive 10 TB stores synchronously without `async` infection in Rust.
  - Added `StoreOptions::with_clock_ns` (avoiding `SystemTime::now()`, `Instant::now()`, `thread::spawn`, and `getrandom`/`rand` on `wasm32-unknown-unknown`).
- **2026-12-31, Willem (Pre-WASM adversarial review fixes):**
  - Added `EntryKind::ChunkedBlob = 7` and `EntryKind::ChunkedExecutable = 8` (plus explicit `Store::open_recipe`), eliminating all byte-magic sniffing on user blobs (`put_bytes` / `put_reader` / `put_file` always record `KIND_HINT_BLOB = 0`).
  - Split internal `get_local` from source-fetching `get` (retrying `midx` once across concurrent `compact()` pack swaps and never holding `index/seal.lock` across remote fetches), centralized pack/loose sealing to enforce tombstones (`is_erased`) and `<= MAX_PACK_REF_DEPTH` (`8`) cycle-free delta chains across `WriteBatch`, `compact`, `export_pack`, `import_pack`, and `erase`, and verified `index/dag` trailers with iterative non-recursive rebuilds.
  - Adopted two-level base + L0 delta logs (`index/midx.log` and `index/dag.log`, folded every `1,024` entries via streaming binary merge), range-based `.pack` reads without whole-pack RAM caching, linear-space `diff3` LCS, and `StoreOptions::max_pack_entry_bytes` (`256 MiB` native / `32 MiB` `wasm32`) with streaming `import_pack`.
  - Fixed per-namespace `PrunedCut` scoping, fail-closed `sweep()` on unreadable ref heads and leases, canonical absolute `ViewRecord.at` paths, ancestor/descendant dirty checks and symlink-traversal refusal in `View::update`, parked-entry and digest-matched alias preservation in `collect()`, post-merge `Monotone` fast-forward enforcement, target existence checks in `commit_refs`, raw-disk error-collecting `scrub()`, and RFC 3986 query-string redirect parsing.
- **2026-12-31, Willem (Separate `rust_std_wasm32_unknown_unknown` `toolroom` `extends = "rust"` component and declarative `[[rust.targets]]` gate):**
  - Added first-class `extends` component overlays to `toolroom` (co-version locking in `with_runtimes` / `resolve_lock` and Strongroom `SRT1`/`SRP1` composite tree views in `Store.overlay_ensured` / `Env.create` / `Home.gc`) so standalone `toolroom` environments work identically with or without `workshop`.
  - Added `packages/toolroom-registry/records/rust_std_wasm32_unknown_unknown.jsonl` (`1.100.1`, `extends = "rust"`), preserving immutable `rust@1.100.1` ledger digests and keeping host-only workspaces and CI shards free of extra target downloads.
  - Wired declarative `[[rust.targets]]` cross-target verification into `livery-extensions-rust` (`build.cargo`), gating both `--no-default-features --features blake3` and `--no-default-features` on `wasm32-unknown-unknown` for `packages/rust/strongroom`.

## Open

None.
