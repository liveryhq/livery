# Strongroom Clean-Slate Architecture & Golden-Vector Spec Freeze

Status: complete

Companion to [20261229-rust-architecture-and-performance.md](../20261229-rust-architecture-and-performance.md)
and [20261224-local-strongroom-and-watch-daemon.md](../20261224-local-strongroom-and-watch-daemon.md).
Freezes Strongroom at `layout = 1` with compact binary indexes, zero internal
duplication, crash-safe pack replacement, and clean docs/specs ahead of the
`livery-os` and `livery-strongroom` Rust crates.

## Ground-truth contracts (do not violate)

1. **Package boundary and PEP 420 invariant:** Never create `livery/__init__.py`.
   `livery-strongroom` keeps `__init__.py` lazy (`cbor` and `testing` load only
   on explicit import), requires zero mandatory third-party packages on Python
   3.14+ (`compression.zstd` from stdlib; optional `blake3` extra), and
   introduces zero runtime dependency on `footman`, `toolroom`, or `workshop`.
2. **Clean-slate `layout = 1` with zero `"v2"` or `"SQLite-free"` history:** All
   layout versions, binary magics, and CBOR structural tags start at `1`
   (`LAYOUT_VERSION = 1` in `strongroom.cbor`, `SRT1`, `SRP1`, `SRV1`, `SRR1`,
   `SRA1`, `SRPACK\x00\x01`, `SRPIDX\x00\x01`, `SRMIDX\x00\x01`). All
   `"Strongroom v2"`, `"v2"`, `"_v2_views"`, `"SQLite-free"`, `"zero SQLite"`,
   and `"without SQLite"` phrasing is removed across `src/`, `spec/`, `docs/`,
   `tests/`, and callers. No backwards-compatibility or dual-format reader
   shims exist in `livery.strongroom`.
3. **Raw `bstr(32)` digests and exact 20-byte timestamps everywhere in CBOR and
   `refs/`:** Every digest stored inside any CBOR object or control record
   (`SRT1`, `SRP1`, `SRV1`, `SRR1`, `SRA1`, `Tombstone`, `TierListing`,
   `PrunedCut`, `ViewMarker`, `ViewRecord`, `index/stat/*.cbor`, and
   `Version.attachments["ref_meta"]`) is a raw 32-byte CBOR `bstr(32)` - never
   a `"sha256:<hex>"` text string. Every `refs/<namespace>` head file holds the
   exact 32 raw digest bytes of its `SRV1` `Version` (never 65-byte hex text).
   Every textual timestamp validated by `check_timestamp()` or emitted by
   `now()` uses exact 20-byte ASCII RFC 3339 UTC `Z` form
   (`YYYY-MM-DDTHH:MM:SSZ`), rejecting fractional seconds, timezone offsets, and
   lowercase `t`/`z` so Rust compares timestamps as `[u8; 20]` with zero
   date-time crate.
4. **Compact binary indexes (`256`-entry `midx` fanout and 45-byte
   `verified.log`):** `index/midx` (`SRMIDX\x00\x01`) uses a 256-entry
   big-endian `u32` fanout table (`1,024` bytes, 1-byte bucket narrowing
   matching `.idx` `SRPIDX\x00\x01`), replacing the 65,536-entry (`256 KiB`)
   fanout. `index/verified.log` appends fixed 45-byte big-endian binary records
   (`>32sQBI`: 32-byte `digest`, `u64` `plain_size`, `u8` `kind_hint`, `u32`
   Castagnoli `crc32c` over the preceding 41 bytes), ignoring torn or
   CRC-invalid tail bytes on recovery with zero CBOR framing per row.
5. **Crash-safe and reader-safe pack replacement:** Neither `compact()` nor
   `erase()` may unlink an existing `.pack` or `.idx` file before all
   replacement `.pack` and `.idx` files are durably written and `index/midx` has
   been atomically replaced. Output packs roll at `policy.pack_target` rather
   than merging an entire store into one unbounded pack, and `erase()`
   preserves `kind_hint` on every surviving entry.
6. **Zero internal engine duplication:** One digest registry (`sha256` and
   `blake3` in `_digest.py`), one validation module (`_formats/_check.py`), one
   HTTP connection and `(scheme, hostname, port)` redirect-isolation layer
   (`_backends/_http.py` backing `fetch_url`), one cross-process token-verified
   `TokenLock` (`_locks.py` matching `livery-os`), one `EngineBlockStore`
   (`_prolly_map.py`), one pack-record decoder (`_pack.py`), one directory
   materialiser/collector (`_views.py` backing `Store.view` and
   `Store.collect`), and one structured reachability walker (`_sweep.py` backing
   `Store.sweep` and `Store.reachable`).
7. **Live `https://tools.livery.sh` R2 continuity:** `.pack` (`SRPACK\x00\x01`),
   `.idx` (`SRPIDX\x00\x01`), `strongroom.cbor`, and `TierListing`
   (`listing.cbor` default keys `{"store_id", "packs", "loose"}`) remain
   byte-compatible with live R2 packs while `livery-toolroom 0.17.0`
   (`livery-strongroom 0.6.4`) consumers are active. `TierListing.decode()`
   accepts optional `"pack_sizes": {tstr: uint}`, while `build_listing()` /
   `write_listing()` only emits `"pack_sizes"` when `include_pack_sizes=True`
   until Toolroom's release cutover retires `0.6.4` readers.
8. **Standalone bare `fm` execution:** Every task and gate runs as standalone
   bare `fm ...` or `fm -C=<worktree> ...`.
9. **Structured `snake_case` error codes paired with rich data-tailored human
   messages, zero English-prose test coupling, and zero dead exceptions:** Delete
   unused v1 pending-group exceptions (`RefTampered`, `NoSuchPending`,
   `NotAGroup`, `GroupHalfApplied`) from `_errors.py` and `__init__.py`. Give
   `StoreError` (and every subclass) and `cbor.CodecError` a closed `snake_case`
   `.code: str` attribute mapping 1:1 to Rust `StoreError` / `FormatErrorKind` /
   `CodecError` enum variants. Structured `.code` **never** replaces or shortens
   the human-readable English error message: every error MUST carry a rich,
   descriptive English message tailored to the offending input data (naming the
   field, path, key, or byte offset, what was found, and what was expected -
   never a bare code or generic fixed phrase). Assert `.code` (and non-empty
   `str(err)`) in `packages/strongroom/spec/vectors/*.json`,
   `spec/conformance/*.json`, and `packages/strongroom/tests/` instead of
   English message regexes (`pytest.raises(..., match=...)`), freeing both
   Python and Rust `Display` implementations to produce richer diagnostics. In
   `vectors/cbor.json`, add `"code"` alongside `"reason"` until
   `packages/rust/cbor/tests/vectors.rs` switches to `CodecError::code()`.

## Phases

### Phase 1: Compact `layout = 1` binary and CBOR formats

Status: landed
Depends on: none

#### Deliverables
- `packages/strongroom/src/livery/strongroom/_formats/_midx.py`:
  - Shrink `MIDX_FANOUT_SIZE` from `65536` to `256` (`1,024` bytes, keyed by
    `digest[0]`, matching `.idx` `SRPIDX\x00\x01`; empty `midx` encodes to
    `1,072` bytes).
  - Replace length-prefixed CBOR rows in `verified.log` with fixed 45-byte
    big-endian records (`>32sQBI`: `digest`, `plain_size`, `kind_hint`,
    Castagnoli `crc32c` over the first 41 bytes). Ignore truncated or
    CRC-invalid tail records cleanly on decode.
- `packages/strongroom/src/livery/strongroom/_refs.py`:
  - Write and read `refs/<namespace>` as exact 32 raw digest bytes (rejecting
    any file whose length is not `DIGEST_SIZE`).
  - Move `ref_meta` out of `Version.headers` into
    `Version.attachments["ref_meta"]` backed by an `SRP1` `ProllyMap` so per-ref
    metadata updates are `O(log N)` instead of rewriting the full namespace map
    on every commit. Encode `digest` and optional `previous` inside `ref_meta`
    values as raw `bstr(32)` rather than `"sha256:<hex>"` strings.
- `packages/strongroom/src/livery/strongroom/_formats/_records.py` and
  `packages/strongroom/src/livery/strongroom/_store.py`:
  - Encode `ViewRecord.tree` (`index/views/<id>.cbor`) as raw `bstr(32)` and
    validate timestamps with `check_timestamp()`.
  - Tighten `check_timestamp()` to exact 20-byte ASCII RFC 3339 UTC `Z` form
    (`YYYY-MM-DDTHH:MM:SSZ`), rejecting fractional seconds, timezone offsets,
    and lowercase `t`/`z`.
  - Allow optional `"proc_start": uint` on `WriterLease` (and lockfile CBOR
    maps `refs/<ns>.lock` and `index/seal.lock`) so `livery-os` can write
    PID-reuse-safe `(pid, process_start_time)` leases without breaking interop
    on `.workshop/strongroom/`.
  - Allow optional `"paths": [tstr]` on `ViewMarker` (`.strongroom-view`) to
    support sparse checkouts without a future schema bump.
  - Extend `TierListing.decode()` to accept optional
    `"pack_sizes": {tstr: uint}` (requiring every key in `pack_sizes` to appear
    in `packs` with non-negative `uint` values), and add
    `include_pack_sizes: bool = False` on `build_listing()` / `write_listing()`
    (default `False` during live R2 transition).
- `packages/strongroom/src/livery/strongroom/_objects.py` and `_store.py`:
  - In `ObjectEngine.open()`, rebuild `index/midx` automatically when `index/midx` or `index/verified.log` exists on disk but fails to decode (self-healing pre-freeze 65,536-entry `midx` files from CI caches and developer stores without dropping packs).
  - Add `_upgrade_pre_freeze_store()` in `Store.open()` to losslessly upgrade 64/65-byte ASCII hex `refs/*` heads (migrating `Version.headers["ref_meta"]` to `Version.attachments["ref_meta"]` with raw `bstr(32)` digests) and string-typed `index/views/*.cbor` `tree` fields in place.
- `packages/workshop/src/livery/workshop/_local_strongroom.py`:
  - In `_open_pool()`, detect any legacy 65-byte hex `refs/*` file inside
    disposable `.workshop/strongroom/` and reset the pool cleanly so existing
    developer desks upgrade automatically without errors.

#### Acceptance
- [x] `fm check` passes green across `packages/strongroom` and
  `packages/workshop`.
- [x] `fm layering.graph` passes green.
- [x] Unit tests verify `len(build_midx([], [])) == 1072`, 45-byte CRC32C
  `verified.log` torn-tail and flipped-bit recovery, 32-byte `refs/<namespace>`,
  `O(log N)` `Version.attachments["ref_meta"]` updates with `bstr(32)` digests,
  20-byte timestamp rejection of fractional seconds and offsets, optional
  `WriterLease.proc_start`, optional `ViewMarker.paths`, and optional
  `TierListing.pack_sizes`.

#### Audit
- `vectors/midx.json` shrunk from ~1.05 MB to 5,482 bytes (`len(build_midx([], [])) == 1072`, 45-byte CRC32C `verified.log` records).
- `test_v2_vectors.py`, `test_v2_formats_coverage.py`, `test_v2_full_coverage.py`, `test_v2_store_facade.py`, and `packages/workshop/tests/test_local_strongroom.py` pass with zero uncovered changed lines.
- `fm layering.graph`, `fm lint.ruff`, `fm typecheck packages/strongroom` (after `getattr`/`setattr` cleanup), and `fm commit` pre-commit check green.

---

### Phase 2: Engine deduplication, crash-safe `compact` / `erase`, and unified `Store` facade

Status: landed
Depends on: Phase 1

#### Deliverables
- **Single digest registry:** Merge `blake3` support from `_formats/_blake3.py`
  into `_digest.py` so `ALGORITHMS`, `Digest.parse`, `digest_of`,
  `digest_stream`, and `Store.create(..., algorithm="blake3")` all share one
  registry (fixing `blake3` store creation).
- **Single validator module:** Extract shared `_check_digest`, `_check_uint`,
  `_check_pos_int`, `_check_str`, and `_decode_map` helpers into
  `packages/strongroom/src/livery/strongroom/_formats/_check.py` and remove
  duplicates from `_tree.py`, `_prolly.py`, `_version.py`, `_recipe.py`,
  `_annotation.py`, `_records.py`, and `_policy.py`.
- **Single HTTP transport & redirect isolation:** Route `fetch_url` in
  `_sources.py` through `_backends/_http.py`'s shared keep-alive connection and
  `(scheme, hostname, port)` redirect-isolation logic so `https -> http`
  same-host downgrades strip authorization/grant headers consistently and HTTP
  `401`/`403`/`451` raise `PolicyDenied`.
- **Single cross-process lock:** Extract `_locks.py:TokenLock` (temp-file plus
  hardlink, owner-token verified unlink, optional `proc_start` liveness check)
  and replace the duplicated `_SealLock` in `_objects.py` and `_head_lock` in
  `_refs.py`.
- **Structured `.code` errors and dead-exception removal (`_errors.py`,
  `__init__.py`, `cbor/`):**
  - Delete dead v1 pending-group exceptions (`RefTampered`, `NoSuchPending`,
    `NotAGroup`, `GroupHalfApplied`) from `_errors.py` and `__init__.py`.
  - Add a closed `snake_case` `.code: str` attribute on `StoreError` (and every
    subclass) and on `cbor.CodecError` mapping 1:1 to Rust error enum variants,
    including closed `FormatError` sub-codes (`invalid_cbor`, `bad_magic`,
    `wrong_arity`, `unknown_kind`, `invalid_digest`, `unknown_algorithm`,
    `trailer_mismatch`, `unsorted_entries`, `not_nfc`, `name_too_long`,
    `forbidden_char`, `reserved_name`, `invalid_escape`, `symlink_escape`,
    `invalid_timestamp`, `invalid_key`, `missing_annotation`, and related
    closed structural codes), while keeping and enriching data-tailored English
    error messages (naming the offending field, path, key, or byte offset, what
    was found, and what was expected).
- **Single `EngineBlockStore` and pack-record decoder:** Delete
  `_EngineBlockAdapter` (`_v2_views.py`) and `_EngineBlockStore` (`_refs.py`),
  reusing `EngineBlockStore` from `_prolly_map.py`. Share one pack-entry header
  decoder helper in `_formats/_pack.py` between local reads and
  `ObjectEngine._read_remote_pack_entry`.
- **Crash-safe, bounded-pack `compact()` and `erase()`:**
  - Fix `ObjectEngine.erase()` to preserve `kind_hint = pack_data[offset]` on
    every surviving `PackInputEntry` so `sweep()` never loses structured node
    hints and deletes live subtrees.
  - Rewrite `compact()` and `erase()` to write all replacement `.pack` and
    `.idx` files durably first, atomically replace `index/midx` second, and
    unlink superseded `.pack` and `.idx` files last.
  - Roll output packs in `compact()` at `policy.pack_target` instead of merging
    an entire store into one unbounded pack, and skip already-full packs with
    zero dead entries.
  - In `ObjectEngine.seal()`, skip rebuilding `index/midx` when dirty arenas are
    empty, `verified.log` is absent, and `index/midx` already exists.
- **Unified `Store` facade (`_store.py`):**
  - Delegate `Store.collect()` directly to the views module's `collect()` with
    `profile` forwarded and `unescape="auto"` (restoring `%XX` when collecting
    a `.strongroom-view` directory while ingesting raw `%` filenames intact from
    external directories).
  - Return actual per-entry `MadeRung` outcomes from `view()` instead of
    re-walking disk and hardcoding `rung="clone"` in `ViewRecord`.
  - Unify `Store.reachable()` onto `_sweep.py`'s single reachability walker so
    `SRR1` recipes, `SRA1` annotations, `KIND_CONFLICT` candidates,
    `Version.attachments`, and `Version.receipt` are traversed identically.
  - Fix `Store.set_ref(..., previous=...)` and `Store.drop_ref(..., previous=...)`
    to distinguish omitted `_UNSET` from explicit `None` and forward
    `expected=previous` to `RefEngine.set_ref`, restoring compare-and-swap
    protection.

#### Acceptance
- [x] `fm check` passes green across `packages/strongroom` (and any affected
  dependent package tests).
- [x] `fm layering.graph` passes green.
- [x] Regression tests verify: `erase()` preserves `kind_hint` on surviving
  structured objects across a subsequent `sweep()`; `compact()` rolls packs at
  `policy.pack_target` and keeps old packs readable until `index/midx` swaps;
  `Store.create(..., algorithm="blake3")` succeeds end-to-end; `fetch_url`
  strips sensitive headers on `https -> http` redirects; `Store.set_ref` and
  `Store.drop_ref` raise `RefConflict` on mismatched `previous`; and
  `Store.view()` -> `Store.collect()` round-trips `%XX`-escaped names while
  external `Store.collect()` preserves literal `%` filenames.

#### Audit
- Deduplicated digest registry (`_digest.py` + `blake3_hasher`), field validators (`_formats/_check.py`), HTTP origin/redirect isolation (`_backends/_http.py` + `_sources.py`), cross-process lock (`_locks.py:TokenLock`), `EngineBlockStore` (`_prolly_map.py`), pack entry header decoder (`_formats/_pack.py:decode_pack_entry_header`), reachability walker (`_sweep.py:walk_reachable`), and `Store.collect()` (`_v2_views.collect(..., unescape="auto")`).
- Removed dead v1 exceptions (`RefTampered`, `NoSuchPending`, `NotAGroup`, `GroupHalfApplied`) and added closed `snake_case` `.code: str` across `StoreError` subclasses, `PolicyDenied`, and `cbor.CodecError` while preserving and enriching data-tailored English messages.
- Fixed `erase()` `kind_hint` preservation, crash-safe write-new -> swap-`midx` -> unlink-old ordering in `compact()` and `erase()`, `compact()` rolling at `policy.pack_target` (skipping full zero-dead packs and grouping multi-hop `ref_digest` chains), fast-noop `seal()`, actual `MadeRung` reporting in `Store.view()`, and `_UNSET` CAS protection in `Store.set_ref` / `Store.drop_ref`.
- `packages/strongroom/tests/test_phase2_regressions.py` + full `packages/strongroom` suite, `fm layering.graph`, `fm lint.ruff`, and all 4 typecheckers pass green.

---

### Phase 3: Unicode `%XX` fixes, external GC roots, sparse views, and streaming ingest

Status: landed
Depends on: Phase 2

#### Deliverables
- **Unicode `%XX` collision and budget safety (`_formats/_escape.py`, views
  module):**
  - Check `ch.casefold() != ch` (or direct collision-set escaping for pairs such
    as Greek `ς`/`σ`) when `case_collision=True` so every colliding sibling
    maps to a distinct on-disk name.
  - Enforce the `255` UTF-8 byte ceiling *after* `%XX` escaping (raising
    `FormatError` rather than failing at `open()` with `ENAMETOOLONG`).
  - Map non-UTF-8 `surrogateescape` directory entries from `collect()` cleanly
    to `FormatError` with the offending byte context.
- **External GC roots, `dry_run`, and live view retention (`_sweep.py`,
  `_store.py`):**
  - Add `extra_roots: Iterable[bytes] = ()` and `dry_run: bool = False` to
    `sweep()` and `Store.sweep()`.
  - Automatically treat live `index/views/*.cbor` roots (whose target path still
    exists with matching `.strongroom-view`) as GC roots during `sweep()`.
  - Eliminate `Store.sweep()`'s redundant double `set(self.objects())`
    full-store materialisations by returning removed/kept summaries directly
    from `_sweep.py`.
  - Do not edit `packages/toolroom/**` in this phase; Toolroom's spec-freeze
    session consumes `Store.sweep(extra_roots=..., dry_run=...)` in its own
    `toolroom gc` phase to avoid overlapping edits.
- **Sparse checkouts (views module, `Store.view`, `Store.collect`,
  `prefetch`):**
  - Add optional `paths: Sequence[str] | None = None` to `view()` and
    `prefetch()`, persisting normalized relative prefixes in `ViewMarker.paths`
    and materialising/fetching only matching subtrees.
  - On `collect()` of a sparse view carrying `ViewMarker.paths`, splice the
    collected subtrees back onto `ViewMarker.root` so unmodified siblings remain
    intact.
- **Bounded-memory streaming ingest (`_objects.py`, `_store.py`, views module):**
  - Add `ObjectEngine.put_stream()` / `Store.land_stream()` streaming payloads
    in `1 MiB` chunks directly to a staged loose file when larger than
    `policy.pack_threshold` (never buffering multi-hundred-MB files in RAM), and
    route `Store.land()` and `collect()` through it.
  - Add a streaming FastCDC `SRR1` `Recipe` builder helper
    (`ingest_chunked_stream`) for callers that opt into chunked deduplication
    on large artifacts.

#### Acceptance
- [x] `fm check` passes green across `packages/strongroom`.
- [x] `fm layering.graph` passes green.
- [x] Unit tests verify: Greek `ς`/`σ` sibling escaping in `escape_siblings()`;
  post-`%XX` names exceeding `255` UTF-8 bytes raise `FormatError`;
  `sweep(extra_roots=..., dry_run=True)` retains extra roots and live view roots
  without deleting files; sparse `view(..., paths=...)` -> edit -> `collect()`
  preserves untouched sibling subtrees; and streaming `land()` / `put_stream()`
  handles payloads exceeding `pack_threshold` without single-buffer reads.

#### Audit
- `_formats/_escape.py`: added `_check_utf8_str()` surrogate/`invalid_utf8` rejection (including POSIX `surrogateescape` byte context), explicit `.code` attributes on all `FormatError` raises, `ch.casefold() != ch` sibling collision escaping (Greek final/medial sigma), and post-`%XX` 255-byte ceiling enforcement (`name_too_long`).
- `_sweep.py` and `_store.py`: added `extra_roots` (validated before `_active_epoch_cutoff()` so invalid arguments have no disk side effects), `dry_run`, automatic live view root retention from `index/views/*.cbor` matching `.strongroom-view`, `kept_digests`/`reclaimed_digests` on `SweepResult`, and removed both `set(self.objects())` scans in `Store.sweep()`.
- `_v2_views.py` and `_store.py`: added `normalize_sparse_paths()`, sparse `view(..., paths=...)` and `prefetch(..., paths=...)`, `ViewReport.paths` / `ViewRecord.paths`, and recursive 3-way sparse `collect()` splicing against `ViewMarker.root`.
- `_formats/_blake3.py`, `_backends/_local.py`, `_formats/_chunkers.py`, `_objects.py`, `_store.py`, and `__init__.py`: added `Blake3OutboardState`, `LocalTierBackend.place_file`, `ObjectEngine.put_stream`, `Store.land_stream` (routing `Store.land()`, `Store.fetch()`, and `_v2_views.collect()` through `put_stream`), `iter_fastcdc_stream`, and lazy-exported `ingest_chunked_stream`.
- Verification: `packages/strongroom/tests/test_phase3_features.py` + full `packages/strongroom` suite green (`99.7%` local coverage, 0 uncovered changed lines/branches), `fm lint.ruff`, `fm layering.graph`, and all 4 typecheckers (`ty`, `pyrefly`, `mypy`, `basedpyright`) green.

---

### Phase 4: Clean-slate `layout = 1` rename, `spec/` rewrite, and golden-vector freeze

Status: landed
Depends on: Phase 1, Phase 2, Phase 3

#### Deliverables
- Rename `packages/strongroom/src/livery/strongroom/_v2_views.py` -> `_views.py`
  and `packages/strongroom/tests/test_v2_*.py` -> clean `test_*.py` filenames.
- Remove every `"Strongroom v2"`, `"v2"`, `"SQLite-free"`, `"zero SQLite"`, and
  `"without SQLite"` reference from `packages/strongroom/{src,spec,docs,tests}`
  and `packages/workshop/src/livery/workshop/_local_strongroom.py`.
- Rewrite `packages/strongroom/spec/*.md` to document the frozen `layout = 1`
  contracts concisely with zero prior-version history:
  - `spec/midx.md` (`256`-entry fanout and 45-byte CRC32C `verified.log`).
  - `spec/refs.md` (32-byte raw `refs/<namespace>` head file and `SRP1`
    `Version.attachments["ref_meta"]`).
  - `spec/records.md` (20-byte `YYYY-MM-DDTHH:MM:SSZ` timestamps, `ViewRecord`
    with `bstr(32)` `tree`, optional `WriterLease.proc_start`, optional
    `ViewMarker.paths`, optional `TierListing.pack_sizes`).
  - `spec/layout.md` (list `index/views/<id>.cbor`, remove SQLite wording).
  - `spec/lifecycle.md` (write-new -> swap-`midx` -> unlink-old compaction,
    `pack_target` rolling, `erase()` `kind_hint` preservation, `extra_roots`,
    `dry_run`, and live view retention).
  - `spec/profiles.md` (`casefold()` sibling escaping and post-escape
    `255`-byte check).
  - `spec/materialiser.md` (sparse `paths` views and `unescape="auto"`).
  - `spec/errors.md` (closed `snake_case` `.code` table for `StoreError`,
    `FormatError`, and `cbor.CodecError` mapping 1:1 to Rust error enums).
  - `spec/README.md` (frozen `layout = 1` status, zero `"v2"` / `"SQLite-free"`
    labels).
- Regenerate and expand `packages/strongroom/spec/vectors/*.json` (especially
  shrinking `vectors/midx.json` from ~1 MiB to a few KiB with the 256-entry
  fanout and adding 45-byte `verified.log`, 32-byte `refs`, `ref_meta`,
  `ViewRecord`, `ViewMarker.paths`, `WriterLease.proc_start`, and Greek `ς`/`σ`
  escape vectors) and `packages/strongroom/spec/conformance/*.json`:
  - Populate `"code"` on every refusal vector in
    `packages/strongroom/spec/vectors/*.json` (keeping `"reason"` alongside
    `"code"` in `vectors/cbor.json` until `packages/rust/cbor/tests/vectors.rs`
    switches to `CodecError::code()`) and `"expect_code"` in
    `spec/conformance/*.json`.
  - Replace every `pytest.raises(..., match=...)` English message regex in
    `packages/strongroom/tests/` with `.code == "..."` assertions plus
    non-empty `str(err)` checks (preserving rich data-tailored human messages).

#### Acceptance
- [x] `fm check` passes green across all affected packages.
- [x] `fm docs.build` passes green.
- [x] `fm coverage.report packages/strongroom` passes at `100.0%` coverage.
- [x] `git grep -n -i 'sqlite' -- packages/strongroom/src packages/strongroom/spec packages/strongroom/docs packages/strongroom/tests` returns no matches.
- [x] `git grep -n -i '\bv2\b|_v2_' -- packages/strongroom/src packages/strongroom/spec packages/strongroom/docs packages/strongroom/tests packages/workshop/src/livery/workshop/_local_strongroom.py` returns no matches.
- [x] `git grep -n 'pytest\.raises.*match=' -- packages/strongroom/tests` returns no matches.
- [x] `git grep -n -E 'RefTampered|NoSuchPending|NotAGroup|GroupHalfApplied' -- packages/` returns no matches.

#### Audit
- Renamed `_v2_views.py` to `_views.py` and all 11 `test_v2_*.py` modules to clean `test_*.py` filenames, scrubbed all `v2`, `_v2_`, `SQLite-free`, `zero SQLite`, and `without SQLite` wording across `packages/strongroom/{src,spec,docs,tests}`, `packages/strongroom/scripts/measure.py`, and `packages/workshop/src/livery/workshop/_local_strongroom.py`.
- Added closed `snake_case` `.code` values across every remaining `FormatError`, `RungUnavailable`, `_digest.registered()`, and `cbor/_codec.py` raise (aligned 1:1 with `packages/rust/cbor/src/error.rs`), removed the dead `if err_code is not None:` optional branch in `testing/_conformance.py`, and removed the unreachable `unknown_encoding` branch in `_objects.py:_read_remote_pack_entry` (already guarded by `decode_pack_entry_header`).
- Authored `packages/strongroom/spec/errors.md` and rewrote `spec/{README,layout,midx,refs,records,lifecycle,profiles,materialiser}.md` plus `docs/{index,standard,store,platforms,cbor}.md` for frozen `layout = 1` with zero em-dashes.
- Updated `spec/conformance/{retention,conflicts,refs}.json` and byte-identical mirror `src/livery/strongroom/testing/conformance/*.json` (`diff -ru` empty), populated closed `"code"` on all refusal vectors in `spec/vectors/*.json` (`cbor.json` retaining `"reason"` alongside `"code"` and preserving UTF-8), expanded `midx.json` (`empty-midx` 1,072B + decoded `verified_log`), `escape.json` (Greek sigma sibling case + `escape_refusals`), and `records.json` (`pack_sizes`, `proc_start`, `paths`, `view_record`, `timestamps`), and created `spec/vectors/refs.json`.
- Replaced every `pytest.raises(..., match=...)` in `packages/strongroom/tests/` with `.code` plus non-empty `str(exc)` assertions, updated `test_phase2_regressions.py` to assert the exact exported `StoreError` subclass set without naming deleted exceptions, and covered remote pack missing `ref_digest` (`has_ref=0`) in `test_full_coverage.py`.
- Verification: `fm format.ruff`, `fm lint.ruff`, `fm layering.graph`, `fm typecheck packages/strongroom packages/workshop` (all 4 checkers), `fm test packages/rust/cbor` (`livery-cbor::vectors`), `fm test packages/workshop/tests/test_local_strongroom.py`, `fm docs.build` (906 pages, no issues), `fm test packages/strongroom` (`99.8%` local macOS coverage, zero uncovered changed lines/branches; remaining lines are platform-specific Windows/non-POSIX paths judged by the CI 3-OS union), and all 4 `git grep` acceptance commands return zero matches.
- Fixed concurrent `.part` staging race caught on PR `#2520` (`ubuntu-latest`): skipped hidden dotfiles and `.part` staging files in `ObjectEngine.rebuild_index()`, `ObjectEngine.build_listing()`, and `LocalTierBackend.list()`, handled concurrent `FileNotFoundError` cleanly, and updated `ObjectEngine.open()` to only self-heal `index/verified.log` when non-empty and invalid (avoiding unnecessary rebuilds against live writes).

## Temporary, replaced by

| Scaffold | Replaced by | Target |
| --- | --- | --- |
| `include_pack_sizes: bool = False` default in `build_listing()` / `write_listing()` | Default flipped to `True` once `livery-strongroom 0.6.4` readers on `https://tools.livery.sh` retire | Toolroom Phase 7 |
| `ObjectEngine.open()` `midx` self-healing and `_upgrade_pre_freeze_store()` in `Store.open()` | Preserves live CI `tools-v3-...` caches and developer `~/.local/share/footman/toolroom/store` data across the `layout = 1` freeze without re-downloading tools; retired with the Python reference engine | Stage 5 |
| Disposable `.workshop/strongroom/` 32-byte `refs/*` sanity reset in `livery.workshop._local_strongroom:_open_pool` | Native Rust `livery-strongroom` backing `ProofStore` and `CoverageStore` | Stage 5 |
| `"reason"` retained alongside `"code"` in `packages/strongroom/spec/vectors/cbor.json` | Removed once `packages/rust/cbor/tests/vectors.rs` asserts `CodecError::code()` | Next `livery-cbor` update |
| Python `livery-strongroom` reference engine | Native Rust `livery-strongroom` (`packages/rust/strongroom`, built on `livery-cbor` and `livery-os`) wrapped via `maturin` | Stage 5 |

## Decision record

- **2026-12-29, Willem:** Name the shared narrow Rust OS and filesystem
  foundation crate `livery-os` (`packages/rust/os`), layered between
  `livery-cbor` and `livery-strongroom` / `livery-toolroom` / `livery-footman`.
- **2026-12-29, Willem:** Drop all `"SQLite-free"` and `"Strongroom v2"`
  migration phrasing, reset and freeze Strongroom cleanly at `layout = 1`,
  eliminate internal code and facade duplication, and make every binary and CBOR
  format as compact and efficient as possible ahead of the Rust port.
- **2026-12-29, Willem:** Give Strongroom and CBOR errors a closed `snake_case`
  `.code` attribute mapping 1:1 to Rust error enum variants, assert `.code`
  (and non-empty `str(err)`) in spec vectors and tests instead of English
  message substrings, keep and enrich data-tailored English error descriptions
  (never bare codes or generic fixed phrases), and delete unused legacy
  exception classes.

## Open

None.
