# Strongroom pre-Rust hardening, engine primitives, and spec completion

Status: complete

Companion to
[20261229-rust-architecture-and-performance.md](../20261229-rust-architecture-and-performance.md),
[20261229-strongroom-review.md](20261229-strongroom-review.md),
and
[20261229-strongroom-architecture-and-spec-freeze-plan.md](20261229-strongroom-architecture-and-spec-freeze-plan.md).

Consolidates every remaining Strongroom review finding (`SR-1` through `SR-6`)
plus the six `tally`-enabling engine primitives (`diff_trees`, `merge_trees`,
`update_view`, racy-clean pre-seeded `status` + auto-`SRR1` `collect`,
namespace operation-log history/restore, `SRV1` `merge_base` + `merge_versions`
+ delta-pack exchange, and algebraic `KIND_CONFLICT` checkout/resolution) into a
single executable plan before porting `livery-strongroom` to Rust. CBOR codec
review findings (`20261229-cbor-review.md`) are owned by a separate parallel
track and are intentionally excluded from this plan.

---

## Ground-truth contracts (do not violate)

1. **Clean-slate `layout = 1` wire authority:** All object, control, view, and
   index records encode as deterministic RFC 8949 section 4.2.1 CBOR
   (`livery.strongroom.cbor`) with raw 32-byte `bstr(32)` digests and exact
   20-byte ASCII UTC `YYYY-MM-DDTHH:MM:SSZ` timestamps. Every wire or control
   change (`KIND_CONFLICT`, `ViewMarker`, `ViewRecord`, `index/stat/`) updates
   `packages/strongroom/spec/*.md`, `packages/strongroom/spec/vectors/*.json`,
   and byte-identical mirrors `packages/strongroom/spec/conformance/*.json` +
   `packages/strongroom/src/livery/strongroom/testing/conformance/*.json` in
   the same PR.
2. **Closed `snake_case` error codes with descriptive messages:** Every
   `StoreError` subclass validates `code` against a closed `CODES` tuple
   matching `packages/strongroom/spec/errors.md`, while human-facing `str(err)`
   messages remain data-tailored and asserted non-empty (never matched by
   English regex in tests). `cbor.CodecError` validation is left to the
   separate CBOR review track.
3. **Multi-process and multi-worktree GC safety:** Neither `sweep()` nor
   `compact()` may delete or rewrite-drop any loose object or `.pack` belonging
   to an active `WriterLease` (verified with `(pid, proc_start)`), newer than
   `cutoff_ns = oldest_active_lease_ns - grace_ns`, or reachable from a ref head
   or `.strongroom-view` root that advanced during reachability traversal.
4. **Conflict-preserving algebra and WIP non-destruction:** 3-way directory
   merges never abort on overlapping text hunks, binary collisions,
   modify/delete, or entry-kind mismatches; they emit algebraic `KIND_CONFLICT`
   (`[6, name, removes, adds]`) entries whose terms cancel associatively and
   commutatively. Unresolved checkout conflicts fail closed on `collect()`
   (`code="unresolved_conflict"`) unless `allow_conflicts=True`, in which case
   unedited conflict-marker files (`digest == marker_digest`) round-trip back to
   their original `KIND_CONFLICT` entry rather than baking `<<<<<<<` text into a
   `KIND_BLOB`.
5. **Package boundaries, coverage, and standalone `fm`:** Never create
   `livery/__init__.py`. Do not touch `packages/toolroom/**` unless a signature
   requires it (keep `fetch_url` backwards-compatible). Do not touch
   `packages/strongroom/spec/cbor.md`, `packages/strongroom/spec/vectors/cbor.json`,
   `packages/strongroom/docs/cbor.md`, `packages/strongroom/src/livery/strongroom/cbor/**`,
   or `packages/rust/cbor/**`. Maintain `100.0%` CI union coverage on
   `packages/strongroom` (`>= 99.7%` local macOS with zero uncovered changed
   lines). Invoke gates exclusively via standalone bare `fm` or
   `fm -C=<worktree>` (never chained or wrapped).

---

## Phases

### Phase 1: Review hardening, session writer leases, and closed `StoreError.CODES` (`SR-1`..`SR-6`)

Status: landed
Depends on: none

#### Deliverables

- **`SR-1` (Multi-process/worktree `WriterLease`, `sweep()`, and `compact()` safety):**
  - `packages/strongroom/src/livery/strongroom/_objects.py`: Make
    `ObjectEngine.writer_lease(proc_start=None)` re-entrant/ref-counted per
    engine instance and populate `WriterLease.proc_start` when provided
    (matching `TokenLock` PID-reuse safety).
  - `packages/strongroom/src/livery/strongroom/_store.py`: Expose public
    `Store.writer_lease(proc_start=None)` context manager and wrap
    `Store.collect()`.
  - `packages/strongroom/src/livery/strongroom/_sweep.py`: Change default
    `grace_ns: int = 60_000_000_000` (60 s; single-writer tests pass
    `grace_ns=-(10**12)` explicitly). Add optional `proc_start_probe` matching
    `TokenLock`. Reload `midx` at start of `sweep()`, and after
    `walk_reachable()` re-scan `refs/*` and `index/views/*`; if any head or view
    root advanced during traversal, walk and mark the newly reachable closure
    before unlinking anything.
  - `packages/strongroom/src/livery/strongroom/_compact.py`: Add optional
    `cutoff_ns: int | None = None` / `grace_ns: int = 60_000_000_000` protection
    so packs with `st_mtime_ns >= cutoff_ns` (or packs absent from the initial
    snapshot) are always treated as `kept_packs` and never rewritten/unlinked.
  - `packages/workshop/src/livery/workshop/_local_strongroom.py`: Wrap
    `ProofStore` and `CoverageStore` multi-step write+CAS blocks in
    `store.writer_lease()`, and pass `live_digests=set(res.kept_digests)` (plus
    matching grace/cutoff) in `_sweep_and_compact()`.
  - Add multi-writer concurrency regression tests simulating an in-flight writer
    landing loose blobs and a fresh `.pack` across `sweep()` and `compact()`.
- **`SR-2` (`fetch_url` exception isolation):**
  - `packages/strongroom/src/livery/strongroom/_sources.py`: Separate the HTTP
    connect/redirect/header loop from `yield response` so only the network
    opening phase translates `(OSError, http.client.HTTPException, ValueError)`
    into `Unreachable`, while `finally: connection.close()` still wraps
    `yield response`. Caller-body `OSError` (`ENOSPC`, `EACCES`),
    `FormatError`, and `cbor.CodecError` propagate with their real type. Keep
    the `fetch_url` signature backwards-compatible with `packages/toolroom`.
- **`SR-3` (`ObjectEngine.stat()` after `shed()`):**
  - `packages/strongroom/src/livery/strongroom/_objects.py`: In `stat()`, when
    `rec.pack_id == LOOSE_PACK_ID`, verify `self._loose_path(digest).is_file()`
    and return `location="absent"` if unlinked so `Store.state()` reports
    `"absent"` and `Store.fetch()` consults `OriginHint` and remote tiers.
- **`SR-4` (`O(1)` `view_record()` and stale `index/views/*.cbor` cleanup):**
  - `packages/strongroom/src/livery/strongroom/_store.py`,
    `packages/strongroom/src/livery/strongroom/_sweep.py`:
    - Resolve `Store.view_record(at_or_id)` in `O(1)` by reading
      `index/views/<id>.cbor` directly when given a bare view ID (no path
      separators), or reading `<at>/.strongroom-view`'s `ViewMarker.view_id`
      and loading that single record; fall back to scanning `self.views()` only
      when `at` no longer exists on disk.
    - During `Store.view(..., at)` and `Store.sweep()`, retire stale
      `index/views/*.cbor` records pointing at `str(at)` whose `id` no longer
      matches the directory's `.strongroom-view` (or whose directory is gone).
    - When `Store.drop_view(old_id)` is called by explicit `view_id` and `at`
      now carries a different `ViewMarker.view_id`, leave `at` untouched on disk
      and unlink only `index/views/<old_id>.cbor`.
- **`SR-5` (`\Z` + `re.ASCII` regexes, Windows reserved names, symlink loops):**
  - `packages/strongroom/src/livery/strongroom/_digest.py` and
    `packages/strongroom/src/livery/strongroom/_formats/_records.py`: Replace
    `$` with `\Z` and add `re.ASCII` across `_GRAMMAR`, `SHA256`, `BLAKE3`, and
    `_TIMESTAMP` (plus `len(value.encode("utf-8")) == 20` check).
  - `packages/strongroom/src/livery/strongroom/_formats/_escape.py`: Add
    `CONIN$` and `CONOUT$` to `_RESERVED_BASES` and check
    `stem.rstrip(" ").upper()` in `_is_windows_reserved()`.
  - `packages/strongroom/src/livery/strongroom/_views.py`: Catch `RuntimeError`
    (`Symlink loop`) in `_check_symlink_contained()` and raise
    `FormatError(..., code="symlink_escape")`.
  - Add corresponding vectors to `packages/strongroom/spec/vectors/escape.json`
    and `packages/strongroom/spec/vectors/records.json`.
- **`SR-6` (Self-healing `if_none_match=True` over corrupt loose files):**
  - `packages/strongroom/src/livery/strongroom/_backends/_local.py` and
    `packages/strongroom/src/livery/strongroom/_objects.py`: When
    `if_none_match=True` encounters an existing target file whose size differs
    from the verified incoming payload (or on digest mismatch in
    `_write_loose()` / `put_stream()`), atomically replace the corrupt loose
    file via `replace_atomic()`.
- **Closed `StoreError.CODES`:**
  - `packages/strongroom/src/livery/strongroom/_errors.py`,
    `packages/strongroom/src/livery/strongroom/_tier.py`, and
    `packages/strongroom/spec/errors.md`: Define closed
    `CODES: ClassVar[tuple[str, ...]]` on `StoreError` and every subclass
    matching `packages/strongroom/spec/errors.md` (including pre-registering
    `unresolved_conflict` and `dirty_view` for Phase 3), validating `code`
    membership in `StoreError.__init__`. Leave the `cbor.CodecError` section of
    `spec/errors.md` untouched.

#### Acceptance

- [x] `fm test packages/strongroom` passes with new regression tests for `SR-1` through `SR-6` and closed `StoreError.CODES`.
- [x] `fm test packages/workshop` passes with `_local_strongroom.py` lease + `kept_digests` changes.
- [x] `fm check` is green.

#### Audit

- Landed as `PR #2530` (`86e28c883d`). All `SR-1` through `SR-6` hardening checks, session writer leases, and closed `StoreError.CODES` verified green.

---

### Phase 2: Algebraic `KIND_CONFLICT`, structural `diff_trees`, and conflict-preserving 3-way `merge_trees`

Status: landed
Depends on: none

#### Deliverables

- **Algebraic `KIND_CONFLICT` (`[6, name, removes, adds]`):**
  - `packages/strongroom/src/livery/strongroom/_formats/_tree.py`: Introduce
    frozen `ConflictTerm` (nameless non-conflict `TreeEntry` payload
    `[kind, ...]`) and upgrade `KIND_CONFLICT` (`6`) wire encoding in `SRT1` to
    `[6, name, removes, adds]` (and in `SRP1` `SCHEMA_DIRECTORY` to
    `[6, removes, adds]` in `_formats/_prolly.py`), where `removes` and `adds`
    are canonically sorted non-decreasing lists with `len(adds) >= 1`,
    `len(removes) + len(adds) >= 2`, and zero overlap between `removes` and
    `adds`. This uniformly encodes modify/delete (`[base]` -> `[modified]`),
    add/add (`[]` -> `[a, b]`), modify/modify (`[base]` -> `[a, b]`), and
    file/symlink/executable/tree collisions.
  - Implement `simplify_conflict_terms(removes, adds)` performing associative,
    commutative multiset cancellation: equal terms cancel between `removes` and
    `adds`, `([], [single])` collapses to a normal `TreeEntry`, and `([], [])`
    collapses to deletion.
  - Update `packages/strongroom/src/livery/strongroom/_sweep.py` to trace all
    digests nested inside both `removes` and `adds` terms.
- **Recursive structural diff (`Store.diff_trees`):**
  - Add `packages/strongroom/src/livery/strongroom/_diff.py` and expose
    `Store.diff_trees(old_tree, new_tree, *, paths=None) -> tuple[TreeDiffEntry, ...]`.
  - Diff flat `SRT1`, `SRP1` `KIND_LARGE_DIR`, and mixed `SRT1 <-> SRP1`
    boundary transitions recursively, skipping equal subtree digests and
    unchanged `ProllyInternal` nodes (`O(changed * log N)`). Support optional
    normalized sparse `paths` prefixes.
- **Conflict-preserving 3-way merge (`Store.merge_trees`):**
  - Add `packages/strongroom/src/livery/strongroom/_merge.py` and expose
    `Store.merge_trees(base_tree, ours_tree, theirs_tree, *, text_merge=True) -> MergeResult`.
  - Handle `O(1)` equal-subtree short-circuits, recursive merges across `SRT1`
    and `SRP1` boundaries, deterministic pure-Python line-level `diff3`
    auto-merge for UTF-8 text blobs (`<= 16 MiB`, zero NUL bytes, with 3-way
    executable-bit resolution), algebraic multiset composition
    `(ours + theirs - base)` when inputs already contain `KIND_CONFLICT` entries
    (auto-resolving chained rebases), and automatic promotion/demotion across
    the 256-entry / 16 KiB `SRT1 <-> SRP1` threshold.
- **Specs and golden vectors:**
  - Update `packages/strongroom/spec/tree.md`,
    `packages/strongroom/spec/prolly.md`, and
    `packages/strongroom/spec/vectors/tree.json`.
  - Add `packages/strongroom/spec/vectors/merge.json` covering `SRT1 <-> SRP1`
    diff, clean `diff3` text merge, overlapping text conflict, modify/delete,
    file/symlink collision, and chained `(A + C - B) + (D - C) = A + D - B`
    algebraic cancellation.

#### Acceptance

- [x] `fm test packages/strongroom` passes with algebraic conflict, `diff_trees`, and `merge_trees` vector/property tests.
- [x] `fm docs.build` is green.
- [x] `fm check` is green.

#### Audit

- Verified on `feat/strongroom-conflict-diff-merge` (2026-12-29, landed as `PR #2528`, `371f13ffaa`):
  - `fm test packages/strongroom`: `ok test (1m24s)`, `99.8%` local macOS coverage (`9577/9598`, `100.0%` on `_formats/_tree.py`, `_diff.py`, `_merge.py`, and all changed lines in `_sweep.py` and `_store.py`).
  - `fm docs.build`: `ok docs.build (3m22s)`, `906 page(s)`, zero issues.
  - All static gates green (`mypy`, `basedpyright`, `typecomplete.basedpyright`, `pyrefly`, `ty`, `ruff`, `docstrings`, `docrefs`, `doclinks`, `platform-scoping`, `path-sort`, `no-kill-zero`, `layering.*`, `drift.check`).
  - Deviation: 3-way executable mode merge uses `o.kind if (o.kind == t.kind or o.kind != b.kind) else t.kind` instead of raw XOR so both sides setting `+x` resolves to `KIND_EXECUTABLE`.

---

### Phase 3: Pre-seeded racy-clean `status()`, incremental `update_view()`, auto-`SRR1` `collect()`, checkout conflict resolution, and `merge_versions()`

Status: landed
Depends on: Phase 1, Phase 2, Phase 4

#### Deliverables

- **Conflict metadata in `ViewMarker` and `ViewRecord`:**
  - Extend `ViewMarker` (`.strongroom-view`) and `ViewRecord`
    (`index/views/<id>.cbor`) in `_formats/_records.py` with optional
    `conflicts: dict[str, ViewConflict]` (`removes`, `adds`, optional
    `marker_digest: bstr(32)`).
  - Update `packages/strongroom/spec/records.md`,
    `packages/strongroom/spec/materialiser.md`, and
    `packages/strongroom/spec/vectors/records.json`.
- **Pre-seeded racy-clean `index/stat/<key>.cbor` and `Store.status()`:**
  - Upgrade `index/stat/<key>.cbor` to
    `{ "synced_at_ns": uint, "entries": { rel_path: [size, mtime_ns, ctime_ns, ino, digest, is_exec] } }`.
  - Pre-seed it during `view()` and `update_view()` so the first `status()`
    call avoids hashing untouched files.
  - Enforce the racy-clean guard: any file with `mtime_ns >= synced_at_ns` or a
    `(ctime_ns, ino)` mismatch forces a content re-hash so sub-millisecond edits
    cannot slip past `mtime_ns`.
  - Expose read-only `Store.status(at, *, ignore=None) -> ViewStatus` returning
    sorted `(modified, added, removed, conflicted)` path tuples with zero store
    writes.
- **Checkout conflict materialisation and resolution (`Store.resolve_conflict`):**
  - Materialise UTF-8 text conflicts with deterministic `diff3` markers
    (`<<<<<<< side 1`, `||||||| base`, `=======`, `>>>>>>> side 2`) into
    `<path>` and record `marker_digest` in `ViewMarker.conflicts`.
  - Materialise the surviving entry for modify/delete conflicts and record the
    path in `ViewMarker.conflicts`.
  - Leave binary and file-vs-directory conflict candidates safely in the store
    (supporting optional `materialize_sides=True`).
  - Add `Store.resolve_conflict(at, rel_path, *, choice=...)` accepting side
    index, `"base"`, `"delete"`, or `"working"`, updating disk and clearing
    `ViewMarker.conflicts[rel_path]`.
  - In `Store.collect(at, *, allow_conflicts=False, ignore=None, chunk_threshold=...)`:
    - Refuse unresolved conflicts by default with
      `FormatError(code="unresolved_conflict")`.
    - When `allow_conflicts=True` (WIP snapshots), round-trip any conflicted
      path whose on-disk digest still equals `marker_digest` (or still carries
      generated conflict markers, or has `marker_digest is None`) back to its
      original `KIND_CONFLICT` entry untouched; ingest edited marker-free files
      as normal `KIND_BLOB` / `KIND_EXECUTABLE` entries and drop them from
      `ViewMarker.conflicts`.
- **Ignore rules and automatic FastCDC `SRR1` chunking in `collect()`:**
  - Support `ignore` pattern/predicate filtering in both `status()` and
    `collect()`.
  - Add opt-in `chunk_threshold: int | None = None` to `StoragePolicy`
    (providing `DEFAULT_CHUNK_THRESHOLD = 4 * 1024 * 1024` as a recommended
    opt-in value) and automatically chunk files at or above the effective
    `chunk_threshold` into FastCDC `SRR1` recipes inside `collect()`.
- **Incremental checkout switching (`Store.update_view`):**
  - Expose `Store.update_view(at, target_tree, *, paths=None, force=False) -> ViewRecord`.
  - Run `status(at)` first and refuse dirty local edits on affected paths with
    `FormatError(code="dirty_view")` unless `force=True`.
  - Diff `(ViewMarker.root, ViewMarker.paths) -> (target_tree, paths)` and
    apply only the delta file/directory creations, updates, and removals in
    place, updating `.strongroom-view`, `index/views/<id>.cbor`, and
    `index/stat/<key>.cbor` atomically.
- **Version merge helper (`Store.merge_versions`) and `missing_objects` conflict traversal:**
  - Add `Store.merge_versions(ours_version, theirs_version, *, text_merge=True) -> MergeResult`
    combining `merge_base` (recursively merging multiple LCAs into a virtual
    base tree on criss-cross merges) with `merge_trees`.
  - Ensure `missing_objects` traces `KIND_CONFLICT` `removes`/`adds` digests.
- At closeout (once Phases 1 through 4 are all `Status: landed`), flip the
  top-level `Status:` line of this plan to `complete`, move it to
  `notes/archive/20261229-strongroom-pre-rust-plan.md`, and update referencing
  links.

#### Acceptance

- [x] `fm test packages/strongroom` passes covering racy-clean `status()`, `update_view()`, auto-`SRR1` `collect()`, ignore rules, text/modify-delete/binary conflict checkout, WIP `allow_conflicts=True` round-trip, `resolve_conflict()`, and `merge_versions()`.
- [x] `fm coverage.report packages/strongroom` reports zero uncovered changed lines (`>= 99.7%` local macOS; `100.0%` CI union).
- [x] `fm docs.build` is green.
- [x] `fm check` is green.

#### Audit

- Verified on `feat/strongroom-views-status-conflicts` (2026-12-30):
  - `fm test packages/strongroom`: `ok test (43s)`, `99.8%` local macOS coverage, zero uncovered changed lines or branches.
  - Static checks green: `mypy`, `basedpyright`, `typecomplete.basedpyright`, `pyrefly`, `ty`, `lint.ruff`, `format.ruff`, `lint.docstrings`, `lint.platform-scoping`.
  - Specs and golden vectors updated: `spec/records.md`, `spec/materialiser.md`, `spec/policy.md`, and `spec/vectors/records.json`.

---

### Phase 4: Namespace operation log (`undo`), `SRV1` `merge_base`, and delta-pack exchange

Status: landed
Depends on: none

#### Deliverables

- **Namespace operation log and forward-committing undo (`_refs.py`, `_store.py`, `spec/refs.md`):**
  - Add `Store.namespace_history(namespace, *, limit: int | None = None) -> tuple[NamespaceOp, ...]`
    walking the namespace's `refs/<namespace>` `SRV1` `Version` chain and
    returning `(version, parents, refs_root, receipt, headers)`.
  - Add `Store.restore_namespace(namespace, op_digest, *, headers=(), receipt=None) -> Digest`
    committing a new forward `SRV1` head that restores the target operation's
    ref map and `ref_meta` attachment atomically under `TokenLock` (so `tally`
    `undo` stays wait-free for readers, auditable, and itself undoable).
  - Document both operations in `packages/strongroom/spec/refs.md`.
- **`SRV1` DAG ancestry (`_dag.py`, `_store.py`):**
  - Add `Store.merge_base(v1, v2) -> tuple[Digest, ...]` computing maximal
    common ancestors (LCAs) over `SRV1.parents` via two-color BFS frontier
    traversal while respecting `index/pruned/` cuts cleanly.
- **Missing-closure delta discovery and `.pack` streaming (`_bundle.py`, `_store.py`, `spec/pack.md`):**
  - Add `Store.missing_objects(want_roots, *, have_roots=()) -> tuple[Digest, ...]`
    computing `reachable(want_roots) \ reachable(have_roots)` by pruning shared
    `SRV1` / `SRT1` / `SRP1` / `SRR1` subtrees present in the `have_roots`
    closure.
  - Add `Store.export_pack(want_roots, *, have_roots=()) -> bytes` and
    `Store.import_pack(pack_bytes) -> ImportReport` validating pack magic, entry
    digests, CRC32C, zstd frames, and structured object schemas under
    `Store.writer_lease()` (or `ObjectEngine.writer_lease()`) before landing and
    rebuilding `index/midx`.
  - Add golden/conformance tests for criss-cross `merge_base`,
    `restore_namespace`, and delta `export_pack` / `import_pack`.

#### Acceptance

- [x] `fm test packages/strongroom` passes covering `namespace_history`, `restore_namespace`, criss-cross `merge_base`, `missing_objects`, and `export_pack` / `import_pack` (including corrupt-pack refusal).
- [x] `fm coverage.report packages/strongroom` reports zero uncovered changed lines (`>= 99.7%` local macOS; `100.0%` CI union).
- [x] `fm docs.build` is green.
- [x] `fm check` is green.

#### Audit

- Landed as `PR #2533` (`96cd1e4fd0`). Namespace operation log, forward-committing `restore_namespace`, criss-cross `merge_base`, and delta `export_pack`/`import_pack` verified green.

---

## Temporary, replaced by

| Temporary artifact | Replaced by |
| --- | --- |
| Python reference implementations of Phases 1-4 in `packages/strongroom/src/livery/strongroom/` | `packages/rust/strongroom` (`livery-strongroom` crate + `maturin` Python bindings) |
| Spec and vector ownership in `packages/strongroom/spec/` | `packages/rust/strongroom/spec/` when `livery-strongroom` switches to its `maturin` wheel (per `notes/20261229-rust-architecture-and-performance.md` section 2) |

---

## Decision record

- **2026-12-29 (Closed-source `strongroom-fs` boundary):** Moved all
  `strongroom-fs`, `livery-strongroom-vfs`, `WinFsp`, and `FSKit` architecture
  out of `notes/20261229-rust-architecture-and-performance.md` into confidential
  `../livery-planning/docs/20261229-strongroom-fs-and-readset-architecture.md`.
  Public `livery` retains only the four generic zero-copy random-access and
  embeddability invariants in section 6.
- **2026-12-29 (CBOR review excluded):** `20261229-cbor-review.md` is owned by
  a separate parallel session; CBOR codec changes (`CBOR-1`..`CBOR-4`) are
  excluded from this plan so the two tracks stay conflict-free.
- **2026-12-29 (Algebraic `KIND_CONFLICT` and WIP preservation):** Upgraded
  `KIND_CONFLICT` from a flat candidate digest list to `[6, name, removes, adds]`
  so merges preserve base terms, modify/delete conflicts, and entry-kind
  conflicts while cancelling associatively across chained rebases. Added
  `ViewMarker.conflicts` with `marker_digest` so `collect(allow_conflicts=True)`
  round-trips unedited conflict-marker files back into structured
  `KIND_CONFLICT` entries instead of baking markers into blobs.
- **2026-12-29 (Maximum parallelism via `merge_versions` in Phase 3):** Placed
  `Store.merge_versions()` in Phase 3 so Phases 1, 2, and 4 carry zero mutual
  dependencies and execute concurrently in Wave 1 before Phase 3 closes out the
  plan in Wave 2.
- **2026-12-29 (Phase 1 `grace_ns = 0` default with live-lease skew margin & tuple `CODES`):**
  Kept `grace_ns = 0` as the default on `sweep()` / `Store.sweep()` /
  `compact()` / `Store.compact()` so single-writer callers (`Home.gc()` and
  ephemeral CI `Home.sweep()`) immediately reclaim orphans when no
  `WriterLease` is active, while applying `LEASE_CLOCK_SKEW_NS = 2_000_000_000`
  to every live lease epoch plus a post-walk lease/ref/view re-scan and keeping
  `grace_ns = 60_000_000_000` in `_local_strongroom._sweep_and_compact()`.
  Switched `StoreError.CODES` from `frozenset` to sorted `tuple[str, ...]` to
  match `livery.toolroom`'s `FetchError` / `PolicyDenied` subclass contract
  with zero `packages/toolroom/**` edits.
- **2026-12-29 (Racy-clean `index/stat/` and forward-committing undo):**
  Pre-seeding `index/stat/<key>.cbor` on `view()`/`update_view()` with
  `(size, mtime_ns, ctime_ns, ino, digest, is_exec)` plus `synced_at_ns` closes
  sub-millisecond edit races on `status()`. `restore_namespace()` commits a new
  forward `SRV1` head rather than mutating history so readers stay wait-free and
  undo itself is undoable.
- **2026-12-30 (Opt-in `StoragePolicy.chunk_threshold` default `None`):**
  Changed `StoragePolicy.chunk_threshold` default from `4 MiB` to `None`
  (keeping `DEFAULT_CHUNK_THRESHOLD = 4 * 1024 * 1024` exported for explicit
  opt-in) so default `collect()` preserves raw blob digests and C-speed
  `put_stream()` streaming for `toolroom` archives while `tally` and dataset
  stores opt into FastCDC `SRR1` chunking explicitly.

---

## Open

None.
