# Strongroom review (`livery-strongroom` and local Strongroom pool)

Status: implemented by [20261229-strongroom-pre-rust-plan.md](../20261229-strongroom-pre-rust-plan.md)

Verified against `main` at `3e0251fce2` (2026-12-29), after Strongroom
`layout = 1` spec freeze (`30b5f0b882`) and zero-copy random-access
invariants (`3e0251fce2`).

Scope:
- `packages/strongroom/` (`layout = 1` object/pack/midx/ref/view engine,
  `spec/*.md`, `spec/vectors/*.json`, `spec/conformance/*.json`)
- `packages/workshop/src/livery/workshop/_local_strongroom.py` (shared
  multi-worktree `.workshop/strongroom/` pool for `ProofStore` and
  `CoverageStore`)
- Remaining items from the Dec 15 `strongroom` review (`S1`-`S12` + minors) and
  `notes/20261221-work-loss-and-library-safety-plan.md` Phase W4

The `layout = 1` rewrite closed `S1`, `S3`, `S4`, `S5`, `S7` (escape), `S9`,
`S11`, `S12` (constructor wiring), and cross-scheme redirect auth stripping.
Six correctness, concurrency, and input-validation findings remain valid in the
live `layout = 1` implementation and must be fixed (and captured in `spec/` /
conformance vectors where applicable) before porting `livery-strongroom` to
Rust.

---

## Still-valid findings

### 1. Concurrent `sweep()` and `compact()` can delete objects and packs written by an in-flight writer across processes or linked worktrees (`SR-1` / `S2`, High)

- **Where:**
  - `packages/strongroom/src/livery/strongroom/_objects.py:474-490, 548, 626, 694, 760`
  - `packages/strongroom/src/livery/strongroom/_sweep.py:66-84, 233, 259, 264-285, 333-376`
  - `packages/strongroom/src/livery/strongroom/_compact.py:54-100, 301-328`
  - `packages/strongroom/src/livery/strongroom/_store.py:1071-1087`
  - `packages/workshop/src/livery/workshop/_local_strongroom.py:251-258, 396-446, 542, 765`
- **Verified state on `main`:**
  1. `ObjectEngine.writer_lease()` (`_objects.py:474-490`) writes an
     `index/writers/<id>.cbor` lease only around an individual `put`,
     `put_stream`, `put_many`, or `seal` call and deletes the lease in `finally`
     before returning to the caller. Multi-step write sessions (`collect() ->
     set_ref()`, `put_tree() -> set_ref()`, `ProofStore.write_observations()`)
     hold **no** active `WriterLease` between landing blobs/trees and advancing
     the namespace ref, and `Store` exposes no public `writer_lease()` context
     manager.
  2. `sweep()` and `Store.sweep()` default `grace_ns: int = 0`
     (`cutoff_ns = oldest_active_lease - 0`, which equals `now_ns` whenever no
     lease file is currently on disk), and `sweep()` reads `refs/*` once before
     `walk_reachable` without re-checking `refs/*` before unlinking unmarked
     files. Any loose object or dead pack landed by Process A right before
     Process B calls `sweep()` has `st_mtime_ns < cutoff_ns` and is unlinked
     before Process A's `set_ref()` runs.
  3. `compact()` (`_compact.py:54-100`) scans `pack_dir.glob("*.pack")` outside
     `_seal_lock` with **zero** `cutoff_ns` or `WriterLease` check. When
     `_local_strongroom.py:_sweep_and_compact()` (`:251-258`, called by
     `ProofStore.prune()` and `CoverageStore.prune()` in linked worktrees
     sharing `<common_root>/.workshop/strongroom/`) passes
     `live_digests=set(res.live_digests)`, any pack sealed by a sibling
     worktree after `sweep` snapshotted `refs/*` has none of its new digests in
     `live_digests`; `compact()` adds that brand-new pack to `rewritten_packs`,
     drops every entry in it (`:99-100`), and unlinks the pack and `.idx`
     (`:321-327`).
- **Fix:**
  - Expose `Store.writer_lease()` and wrap multi-step store mutations
    (`Store.collect`, `ProofStore` / `CoverageStore` write+CAS blocks, and
    `toolroom` archive ingest) in a session `writer_lease()`.
  - Give `sweep()` / `Store.sweep()` a non-zero default `grace_ns` (for example
    `60_000_000_000` = 60 s, overridable explicitly with `grace_ns=0` in
    single-writer unit tests) and re-scan `refs/*` if any ref head changed
    during `walk_reachable`.
  - Pass `cutoff_ns` (or active writer epoch) into `compact()` so packs with
    `st_mtime_ns >= cutoff_ns` (or packs absent from the caller's initial
    snapshot) are always treated as `kept_packs` and never rewritten/unlinked,
    and pass `set(res.kept_digests)` in `_local_strongroom.py:_sweep_and_compact`.

### 2. `fetch_url` yields inside `try / except (OSError, HTTPException, ValueError)` and recasts caller body errors as `Unreachable` (`SR-2` / `S6`, Medium)

- **Where:**
  - `packages/strongroom/src/livery/strongroom/_sources.py:188-230`
  - Callers: `packages/strongroom/src/livery/strongroom/_store.py:876-885`,
    `packages/toolroom/src/livery/toolroom/_fetch.py:107-118, 154-169`
- **Verified state on `main`:**
  In `fetch_url` (`_sources.py:224`), `yield response` sits inside the `try:`
  block caught by `except (OSError, http.client.HTTPException) as error:`
  (`:226`) and `except ValueError as error:` (`:228`). Note that Strongroom's
  own `FormatError` and `cbor.CodecError` inherit from `ValueError` or
  `StoreError`, and local disk errors (`ENOSPC`, `EACCES`) during
  `self.engine.put_stream(resp, expected=raw)` inside `with fetch_url(...)` are
  `OSError`. When local disk fills up while streaming an origin download in
  `Store.fetch`, `fetch_url` catches the local `OSError`, converts it into
  `Unreachable`, logs it to `self.progress`, tries the next hint, and raises a
  misleading `MissingObject` instead of surfacing the disk error.
- **Fix:**
  Separate the HTTP connect/redirect/header loop from `yield response` so only
  the network opening phase translates `(OSError, HTTPException, ValueError)`
  into `Unreachable` (while `finally: connection.close()` still closes the
  socket around `yield response`). Caller-body exceptions (or socket read errors
  explicitly handled by streaming callers) propagate with their real type.

### 3. `ObjectEngine.stat()` trusts `midx` for loose entries without checking disk presence, breaking `Store.state()` and `Store.fetch()` after `Store.shed()` (`SR-3`, Medium)

- **Where:**
  - `packages/strongroom/src/livery/strongroom/_views.py:575-582` (`shed`)
  - `packages/strongroom/src/livery/strongroom/_objects.py:928-941` (`stat`)
  - `packages/strongroom/src/livery/strongroom/_store.py:807-815, 849-886`
    (`state`, `fetch`)
- **Verified state on `main`:**
  `shed()` unlinks `objects/<alg>/<aa>/<rest>` (and `.bao`) without updating
  `index/midx`. `ObjectEngine.get()` (`_objects.py:1232-1237`) checks
  `loose.is_file()` and falls back to `TierBackend` sources on miss, **but**
  `ObjectEngine.stat()` (`_objects.py:931-934`) returns `location="loose"`
  straight from `midx` without checking `self._loose_path(digest).is_file()`.
  Consequently, after `store.shed(d)`:
  1. `store.state(d)` returns `"present"` instead of `"absent"`.
  2. `store.fetch(d, origin=hint)` sees `loc == "loose"` (`_store.py:854`),
     short-circuits straight to `self.path(d)` without consulting `OriginHint`,
     and raises `MissingObject` when no `TierBackend` holds `d`.
- **Fix:**
  In `ObjectEngine.stat()`, verify `self._loose_path(digest).is_file()` when
  `rec.pack_id == LOOSE_PACK_ID` (returning `location="absent"` if unlinked).
  Keep the same rule in `livery-strongroom` (Rust) `backing_file()`.

### 4. Superseded `index/views/<id>.cbor` records break `Store.view_record(at)` and `Store.drop_view()`, and `view_record` decodes all views in `O(V)` (`SR-4` / `S8` + `S10`, Medium)

- **Where:**
  - `packages/strongroom/src/livery/strongroom/_store.py:1111-1186`
  - `packages/strongroom/src/livery/strongroom/_views.py:341-356`
- **Verified state on `main`:**
  `.strongroom-view` (`ViewMarker`) fixed the data-loss half of `S8` (preventing
  `_views.drop_view` from deleting a newer view directory), **but**:
  1. When a view directory `at` is deleted externally (`rm -rf` or temp cleanup)
     and a new view is materialised at the same `at`, `Store.view()` writes
     `index/views/<new_id>.cbor` without removing superseded records whose
     `rec.at == str(at)`.
  2. `Store.view_record(at_or_id)` calls `self.views()`, reading and
     CBOR-decoding **every** `index/views/*.cbor` file (including every entry's
     path and rung, `O(V * E)` across toolroom's `ensure` probes, `S10`) in
     random UUID filename order (`sorted(glob("*.cbor"))`). When `old_id < new_id`
     lexicographically (~50% of the time), `store.view_record(at)` returns the
     stale `old_id` record, and `store.drop_view(at)` fails with
     `FormatError(code="view_mismatch")`.
  3. Calling `store.drop_view(old_id)` when `at` now holds `new_id` also raises
     `FormatError(code="view_mismatch")` before unlinking `old_id.cbor`, making
     the stale record impossible to drop through the API.
- **Fix:**
  - Make `Store.view_record(at_or_id)` `O(1)` in the common cases:
    1. If `isinstance(at_or_id, str)` and `(self._views_dir / f"{at_or_id}.cbor")`
       is a file (with no path separators), decode that single file directly.
    2. If `Path(at_or_id) / ".strongroom-view"` exists, read `ViewMarker.view_id`
       (a tiny header) and load `index/views/<view_id>.cbor` directly if present.
    3. Fall back to scanning `self.views()` only when `at` no longer exists on
       disk.
  - When `Store.view(..., at)` creates a new view at `at` (and during
    `Store.sweep()`), retire any stale `index/views/*.cbor` record pointing at
    `str(at)` whose `id != report.view_id` (or whose `at` directory no longer
    carries a matching `.strongroom-view`).
  - When `Store.drop_view(old_id)` is called by explicit `view_id` and `at` now
    carries a different `ViewMarker.view_id`, leave `at` untouched on disk and
    unlink `index/views/<old_id>.cbor` (or distinguish path vs ID calls cleanly).

### 5. Regex `$` and Unicode `\d` flaws in `Digest` and `check_timestamp`, plus incomplete Windows reserved-name and symlink-cycle handling (`SR-5` / `S12` & `S7` minors, Low-Medium)

- **Where:**
  - `packages/strongroom/src/livery/strongroom/_digest.py:25-27, 61, 64`
  - `packages/strongroom/src/livery/strongroom/_formats/_records.py:22, 45-58`
  - `packages/strongroom/src/livery/strongroom/_formats/_escape.py:15-40`
  - `packages/strongroom/src/livery/strongroom/_views.py:103-113`
- **Verified state on `main`:**
  1. **Trailing newline accepted in `Digest` and `check_timestamp`:** Python's
     `$` in `re.compile(r"^[a-f0-9]{64}$")` matches before a trailing `\n`!
     `Digest("sha256", "a" * 64 + "\n")` and
     `Digest.parse("sha256:" + "a" * 64 + "\n")` currently succeed and preserve
     a 65-character `.encoded` with `\n` (which then fails `bytes.fromhex` or
     corrupts filenames).
  2. **Non-ASCII digits accepted in 20-byte timestamps:** `_TIMESTAMP =
     re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")` lacks `re.ASCII` and
     uses `$` instead of `\Z`. Twenty-character strings using Arabic-Indic or
     Devanagari Unicode digits match both `_TIMESTAMP` and `datetime.strptime`,
     encoding to >20 UTF-8 bytes in violation of `spec/records.md`'s exact
     20-byte ASCII contract.
  3. **Windows reserved device stems (`CONIN$`, `CONOUT$`, trailing spaces
     before `.ext`):** `_escape.py:15-37` added superscript `COM\u00b9`..`LPT\u00b3`,
     but omits `CONIN$` and `CONOUT$`, and checks `stem = name.split(".", 1)[0]`
     without `.rstrip(" ")`, whereas Win32 treats `"CON .txt"` and
     `"nul .tar.gz"` as reserved device names.
  4. **Self-referential symlink cycle in `_check_symlink_contained`:**
     `_views.py:108-109` calls `candidate.resolve()` without catching
     `RuntimeError` (`Symlink loop`), leaking raw `RuntimeError` instead of
     `FormatError(..., code="symlink_escape")`.
- **Fix:**
  Replace `$` with `\Z` and add `re.ASCII` across `_digest.py` and
  `_formats/_records.py` (plus `len(value.encode("utf-8")) == 20`); add
  `CONIN$` / `CONOUT$` and `stem.rstrip(" ")` in `_escape.py` (adding vectors to
  `spec/vectors/escape.json` and `records.json`); catch `RuntimeError` in
  `_check_symlink_contained` and raise `FormatError(..., code="symlink_escape")`.

### 6. Write-path `if_none_match=True` skips integrity check over a corrupt pre-existing loose file (`SR-6`, Low)

- **Where:**
  - `packages/strongroom/src/livery/strongroom/_backends/_local.py:213-215, 245-246`
  - `packages/strongroom/src/livery/strongroom/_objects.py:523, 608`
- **Verified state on `main`:**
  `ObjectEngine.get()` (`_objects.py:1234-1236`) now hashes loose files on read
  and raises `IntegrityError` if disk bytes were corrupted, so silent bad reads
  are blocked. However, `LocalTierBackend.put(..., if_none_match=True)` and
  `place_file(..., if_none_match=True)` return early whenever `target.is_file()`
  is true without verifying size or digest, so re-landing valid bytes (`put` /
  `fetch`) over a truncated or corrupted loose file does not self-heal it.
- **Fix:**
  When `if_none_match=True` hits an existing loose file whose size differs from
  the incoming verified payload (or on explicit `land`/`put` when size mismatches),
  atomically replace the corrupt loose file with the verified incoming bytes.

---

## Notes for upcoming `livery-os` and `livery-strongroom`

- `notes/20261229-rust-architecture-and-performance.md` section 6 (`3e0251fce2`)
  establishes four day-1 Rust invariants (`open_readonly_shared` + `read_at`,
  zero-copy `TreeRef<'a>` / `ProllyNodeRef<'a>` binary search over
  `livery_cbor::Reader<'a>`, `ObjectEngine::read_at` + `backing_file`, and
  feature-gated `http`).
- Fixing `SR-1` through `SR-6` in Python + `packages/strongroom/spec/` first
  ensures the Rust port inherits clean concurrency rules (`WriterLease` +
  `cutoff_ns` across both `sweep` and `compact`), exact `stat` semantics after
  `shed`, `O(1)` `.strongroom-view` lookup, and airtight `escape.json` /
  `records.json` / `digest.json` vectors.

---

## Resolved / superseded items verified on `main`

| Original Finding | Status on `main` (`3e0251fce2`) | Verification |
| --- | --- | --- |
| **`S1`** Ref lock empty-file / stale-unlink race (`RefTampered`) | **Fixed** | `TokenLock` (`_locks.py:26-130`) uses temp-file + `os.link` + CBOR owner token verification. |
| **`S3`** `shed` + `sweep` deleting unique blobs under absent tree | **Fixed** | `sweep` calls `walk_reachable(..., allow_missing=False)` (`_sweep.py:148-153`), failing closed before any unlink. |
| **`S4`** Interrupted view creation wedging retries | **Fixed** | Views build in `.{name}.{vid}.part` and `os.rename` atomically, cleaning `stage` on `BaseException` (`_views.py:213-327`). |
| **`S5`** Empty/corrupt verified mark breaking reads/sweeps | **Fixed** | Per-object mark files replaced by `index/midx` + 45-byte CRC32C `verified.log` (`_objects.py:395-444`). |
| **`S7`** View link rung / symlink escaping view root | **Fixed** (except cycle `RuntimeError` in `SR-5`) | Store-symlink rung removed; tree symlinks checked via `.resolve()` containment (`_views.py:103-113, 286-293`). |
| **`S9`** `sweep` reading every reachable leaf blob whole | **Fixed** | 1-byte `kind_hint` in `midx` skips leaf blob reads (`_sweep.py:125-146`). |
| **`S11`** Group of `k` ref moves costing `k^2 / 2` reads | **Fixed** | `_groups.py` deleted; `_GroupBatcher` (`_refs.py:444-543`) batches Prolly-tree updates in one commit. |
| `https -> http` redirect forwarding `Authorization` | **Fixed** | `http_origin` (`_sources.py:183-197`, `_backends/_http.py`) compares `(scheme, hostname, port)`. |
