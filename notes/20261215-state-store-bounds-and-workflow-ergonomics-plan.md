# State-store bounds, pack reclamation, and day-to-day workflow ergonomics

Status: complete 2026-12-15 (Phases E1–E6 done and audited).

## Ground-truth contracts (do not violate)

1. **State store stays 100% deletable and race-safe for concurrent CI runs:** Bounding kept `proved-parts` rows per unit, sweeping unreferenced `blobs/**`, compacting legacy `metrics` rows, and consolidating `about/<commit>` refs must never break in-flight shard/gate coverage unions or non-fast-forward `merge_refs` retries. Wiping any state-store ref falls back cleanly to a full green run.
2. **Metadata-only store inspection by default:** Read-only overview (`fm store.ls` and `fm store.ls --sizes`) must never download non-mirrored `proved-parts` blobs or mutate refs; family key counts come from one `ls-remote` listing and series row counts come from local/blobless tree entries (`tree_entries`).
3. **Invisible, session-safe object reclamation:** Users never have to run a manual state-store GC command. Desk `remote_snapshot` reads quarantine temporary fetched objects outside `.git/objects/pack` (`GIT_OBJECT_DIRECTORY` + `info/alternates`), and `fm janitor` prunes unreachable cruft (`--cruft-expiration=24.hours.ago`) automatically **only when the repository and all its linked worktrees are completely idle** (zero other live `fm` PIDs, zero git locks or in-progress merges/rebases, preserving 90-day human reflogs), deferring silently whenever any session is active and honouring `--dry-run`.
4. **One local gate pass per tree:** Checking remote base mergeability (`git merge-tree --write-tree`) before `fm submit`'s local gate and stamping `proved-local` for the committed tree on `fm commit` must never push an unproved tree or discard authored edits when `origin/main` conflicts.
5. **Base/extension layering intact:** Base `livery.workshop` names zero extension tools or coverage-specific formats (`proved-parts` per-unit kept-row caps and `blobs/` orphan sweeping operate generically across `PROVED_PARTS`); `livery.forge` imports only the Python standard library at module import time.
6. **Deterministic work-count tests, never wall-clock pytest ceilings:** Unit and integration suites assert hardware-independent operation counts (process spawns, blob decompressions, TOML/lock parses, forge requests); wall-clock benchmarks live exclusively in `fm ci.scale` and `fm ci.timings`.
7. **Refusals and fallbacks tested first:** Every refusal, active-lock skip, corrupt/legacy row fallback, merge-conflict stop, and `nofail=True` post-condition diagnostic is tested before the happy path.

## Baseline measurements (`livery`, 42 packages, 2026-12-15)

Measured immediately after landing `notes/20261214-monorepo-scalability.md` and `notes/20261215-package-layout-and-sparse-checkouts-plan.md` (PR #2202):

| Surface | Live measurement (2026-12-15) | Root cause & day-to-day friction |
|---|---|---|
| `refs/workshop/proved-parts/coverage/main/<leg>` (3 OS legs) | **`2,997.2 MiB` logical (`32,712` files; `30,220` unique blobs, `~260+ MiB` packed)** — `469` current rows (`49.9 MiB`/leg, avg `108.8 KiB`/row) + **`9,420` 24h kept rows (`966.1 MiB`/leg)** + `1,251` `blobs/` (`22.7 MiB`/leg) | `_merge_parts_entries_for_promotion` and `put_record` keep every replaced closure for 24h with no per-unit count cap (~20 merges/day × `50 MiB`/leg = `1.0 GiB`/leg), and `sweep_proved_store` never prunes orphaned `blobs/**` in `PROVED_PARTS`. |
| `fm store.ls` & `refs/workshop-trace/about/<commit>` | **`1m 38s` wall time, downloads `315.4 MiB` pack**; `about/<commit>` holds **`1,195` refs** (`stale_after = 90d`) and `run/<run>/<leg>` holds `129` refs | `ls_flow` opens `remote_snapshot(..., fetch=git.WHOLE)` (fetching every remote `proved-parts` blob) and calls `item.rows()` (decompressing and JSON-parsing every row) just to print `len(rows)` and `len(keys)`. `1,195` `about/*` refs inflate every `ls-remote` / `fetch` advertisement. |
| Local `.git/objects/pack` on developer machine | **`3.90 GiB` on disk (`1,411,932` packed objects)** vs **`37.87 MiB` packed reachable** across `--all` (`19.93 MiB` code + `17.89 MiB` local/mirrored state store = `50,385` objects) | **99.0% (`~3.86 GiB`) is unreachable state-store churn**: parentless `root_commit` updates orphan old trees/blobs immediately, while git's default `gc.pruneExpire = 2.weeks.ago` retains them in multi-GB cruft packs that `fm janitor` never prunes. |
| `refs/workshop/metrics` (`855` rows, window `1000`) | **`41.15 MiB` raw** mirrored by `fm sync` | Post-S2 rows are ~3.2 KiB (targeting `~2.7 MiB`), but ~850 pre-S2 historical rows (`50–174 KiB` each) remain mirrored into every checkout until 1,000 CI runs turn over or a sweep compacts them. |
| `fm commit` → `fm submit` local gate & `origin/main` races | **2 × ~3m15s (`~6.5 min`)** on foundational package edits (`livery.git`, ~313 units) | `submit_flow` fetches `origin` before `_gate()`, but only discovers `origin/main` conflicts *after* running `_gate()` and pushing (`exit 10`), forcing a merge and a second 3m20s gate. `fm commit` also runs `check` before creating the commit, and `_proved_decision` re-runs historically flaky units on immediate `fm submit`. |
| Self-heal merge conflict continuation (`MERGE_HEAD`) | Stops inside `git merge --no-edit origin/main`; `fm rebase --continue` refuses | Resolving a conflict paused by `fm submit` self-heal cannot continue via `fm rebase --continue`, while `fm commit chore "merge origin/main"` derives a 7-package conventional scope from `origin/main`'s changed paths. |
| Cross-platform `toolroom` stdin & `nofail=True` git plumbing | Windows `text=True` translates `\n` → `\r\n` on `str` `input=`, breaking `git fetch --stdin` (`invalid refspec '<oid>\r'`); `nofail=True` discards `stderr` | CLI plumbing (`git fetch --stdin`, `cat-file`, `update-ref`) expects LF-terminated lines on every OS, and discarding `stderr` when a `nofail=True` post-condition fails turns a 1-line git error into an opaque `KeyError`. |
| Merge-queue early leg failures (`fm status` / `queue_tick`) | 1-PR batch `6680c0f76d3b` failed on `macos-latest` at 28m while `fm status` showed `[1 PR, running] — green` for >30m more | `queue_status` and `_batch_tip_verdict` wait for final `gate` completion before surfacing red check legs, and 1-PR batches keep running sibling OS shards even when no multi-PR bisection is needed. |

## Phases

Each phase lands gate-green and mergeable alone; disjoint file ownership allows parallel worker waves where phases do not touch the same module.

### Phase E1 — Closure-scoped coverage keys, per-unit `proved-parts` caps, `blobs/**` sweep & `metrics` compaction

**Deliverables:**
- `packages/extensions/coverage/src/livery/extensions/coverage/_record.py` and `packages/workshop/src/livery/workshop/_proved.py`:
  - Replace raw whole-file `ROOT_PINS = ("pyproject.toml", "uv.lock")` hashing in `coverage/_record.py` with per-package lock-closure digests (matching Phase S1's `step_fingerprint` closure scoping) so ordinary PRs rotate only the 1–5 affected units' coverage closures instead of all 469 units at once.
  - Bound kept `<stamp>.<closure>.<row_name>.json` rows per unit slug to `KEEP_PARTS_CLOSURES = 5` newest distinct closures **with a `2h` minimum-age floor** (never evicting any kept row `< 2h` old so in-flight CI runs cannot miss in `coverage.union`, with `PARTS_KEPT_FOR = timedelta(days=1)` as the outer age ceiling) across `put_record`, `_merge_parts_entries_for_promotion`, and `sweep_proved_store`.
  - Extend `_merge_parts_entries_for_promotion` and `sweep_proved_store` to prune unreferenced `blobs/**` entries in `PROVED_PARTS` (collecting referenced digests from live current and retained kept rows via OID-preserving `merge_refs`).
- `packages/workshop/src/livery/workshop/_metrics.py` and `packages/workshop/src/livery/workshop/_sweep.py`:
  - Add an idempotent remote sweep step compacting oversized legacy `refs/workshop/metrics` rows (`> 16 KiB` pre-S2 task maps) through `_slim_persisted_row` in a single OID-preserving `merge_refs` commit, leaving already-compact rows untouched by OID.

**Acceptance:**
- [x] `fm test packages/workshop packages/extensions/coverage` exits 0, including tests written first for:
  - [x] Bumping an unrelated sibling package's version or dependency in `uv.lock` leaving unaffected units' coverage `closure` digest unchanged.
  - [x] Sequential promotions replacing the same unit across 10 distinct closures retaining all rows `< 2h` old (zero mid-run eviction) and trimming rows `>= 2h` old to at most `KEEP_PARTS_CLOSURES` (`5`) newest closures (dropping rows `> 24h`), while pruning unreferenced `blobs/facts/*` entries and keeping all referenced `blobs/facts/*` intact.
  - [x] Legacy 120 KiB `metrics` rows compacting to `< 16 KiB` in one remote sweep while preserving compact rows' exact blob OIDs (`0` rewrites on a second sweep).
- [x] `fm check` exits 0.

### Phase E2 — Metadata-only `fm store.ls`, ephemeral snapshot quarantine, single-series `about` & idle-only auto-reclamation

**Deliverables:**
- `packages/workshop/src/livery/workshop/_store_tasks.py` and `packages/git/src/livery/git/_store.py`:
  - Make `ls_flow` (`fm store.ls`) metadata-only: count `Keyed` keys from the snapshot's single `ls-remote` map (`0` pack fetches) and count `Series` rows from local/mirrored `tree_entries` (`0` blob decompressions or JSON parses), adding `--sizes` on `fm store.ls` for optional raw/packed MiB breakdown without introducing extra top-level verbs.
  - Quarantine read-only desk `remote_snapshot` fetches (`not store.in_ci`) into an ephemeral `GIT_OBJECT_DIRECTORY` wired via `info/alternates` to `<commondir>/objects` so `fm store.ls` and `fm store.show` reuse local objects and clean up fetched temporary packs on block exit (`0` unreachable packs left in `.git/objects/pack`).
- `packages/workshop/src/livery/workshop/_traces.py` and `packages/workshop/src/livery/workshop/_series.py`:
  - Replace per-commit `refs/workshop-trace/about/<commit>` refs (`ABOUT`, currently `1,195` refs) with a single windowed `Series("about-commits", window=500, namespace=git.TRACE_NAMESPACE)` keyed by `<run_id_padded>-<commit>.json` (avoiding git directory/file ref conflicts with pre-existing `refs/workshop-trace/about/<commit>` refs, keeping `LEGACY_ABOUT` read fallback, and sweeping expired legacy `about/<commit>` refs in `sweep_store`).
- `packages/git/src/livery/git/_plugin.py`, `packages/workshop/src/livery/workshop/_sweep.py`, and `packages/git/src/livery/git/_ops.py`:
  - Track active `fm` processes per common git directory via lightweight `<pid>` lease files under `<footman.cache_dir()>/git-active/` (ignoring dead PIDs via `os.kill(pid, 0)`).
  - In `fm janitor` (`sweep_store`, local scope), when unreachable cruft in `.git/objects/pack` exceeds `max(512 MiB, 4 × reachable_disk_bytes)`: defer silently whenever any other live `fm` PID is active across the repository's worktrees or any `.git/*.lock` / `MERGE_HEAD` / `rebase-*` / `gc.pid` exists; when completely idle, automatically run `git repack --cruft --cruft-expiration=24.hours.ago -d` (preserving all 90-day human reflogs while reclaiming orphaned non-reflogged state-store blobs older than 24h, and reporting reclaimable MiB without repacking under `--dry-run`).

**Acceptance:**
- [x] `fm test packages/git packages/workshop` exits 0, including tests written first for:
  - [x] `fm store.ls` and `fm store.show` against an origin holding unmirrored remote series leaving `0` new `.pack` or loose object files in the checkout's `.git/objects`.
  - [x] `fm janitor` deferring cruft repacking (`0` `git repack` spawns) whenever another live `fm` PID lease or linked-worktree `MERGE_HEAD`/lock is present, reporting reclaimable MiB on `--dry-run`, and automatically reclaiming `>24h` orphaned non-reflogged state-store objects while keeping reflog-reachable human commits intact when idle.
  - [x] Writing and reading commit trace metadata through the windowed `about-commits` series while still reading legacy `refs/workshop-trace/about/<sha>` fallback refs.
- [x] `fm check` exits 0.

### Phase E3 — Pre-gate base currency in `fm submit`, single-gate `fm commit` → `fm submit` & `MERGE_HEAD` continuation

**Deliverables:**
- `packages/extensions/workflow/src/livery/extensions/workflow/_submit.py`:
  - After the initial `git.fetch(root)` in `submit_flow` and *before* running `_gate()`, probe mergeability against `<base_remote>/<base>` via `git merge-tree --write-tree HEAD <base_remote>/<base>` (~20 ms, pure object-store check): when `HEAD` conflicts with `<base_remote>/<base>`, run generated-file auto-heal integration up front (or stop immediately naming the conflicting authored paths) so `fm submit` never spends minutes proving a stale conflicting tree.
- `packages/extensions/workflow/src/livery/extensions/workflow/_commit.py` and `packages/workshop/src/livery/workshop/_proved.py`:
  - Stamp `proved-local` with the newly committed `HEAD` tree/SHA at the end of a checked `commit_flow` (`check=True`), and allow local `_proved_decision` (`run=None`) to trust a green `proved-local` entry recorded at the exact current `HEAD` tree OID without re-running historically flaky units a second time on immediate `fm submit`.
- `packages/workshop/src/livery/workshop/_rebase.py` and `packages/extensions/workflow/src/livery/extensions/workflow/_commit.py`:
  - Support finishing an in-progress `MERGE_HEAD` via `fm rebase --continue` (and `fm commit` with no `type`/`subject` while `MERGE_HEAD` is present): run `resolve_generated_conflicts`, stage resolved files, refuse if unmerged paths or conflict markers remain, refresh `uv.lock` via `_refresh_lock_after_clean_merge` when manifests merged on both sides, and commit with `git commit --no-edit` preserving git's merge subject rather than synthesising a conventional `type(scope): ...` subject from `origin/main`'s files.

**Acceptance:**
- [x] `fm test packages/workshop packages/extensions/workflow` exits 0, including tests written first for:
  - [x] `fm submit` refusing (or auto-healing generated conflicts) *before* invoking `_gate` (`0` gate runs on the stale tree) when `origin/main` has a conflicting commit.
  - [x] `fm commit fix "..."` followed immediately by `fm submit` executing `test.pytest` once (`0` duplicate unit runs in `_gate`), including for units carrying historical flaky flags in `proved/main/*`.
  - [x] Resolving an authored conflict paused in `MERGE_HEAD` and running `fm rebase --continue` (or bare `fm commit`) producing a two-parent merge commit with refreshed `uv.lock` and git's merge subject, and refusing while conflict markers remain.
- [x] `fm check` exits 0.

### Phase E4 — Cross-platform `toolroom` LF stdin semantics & `nofail=True` promisor diagnostics

**Deliverables:**
- `packages/toolroom/src/livery/toolroom/tools/_host.py`:
  - Feed `str` `input=` payloads to child processes encoded as UTF-8 bytes (`input.encode("utf-8")`) without `text=True` `os.linesep` translation on `stdin` (while keeping UTF-8 text decoding on `stdout` / `stderr`), so `\n` in `input="..."` arrives as exact `LF` on Windows, macOS, and Linux alike.
- `packages/git/src/livery/git/_objects.py`:
  - In `fault_in` (and `_get_object` / `_get_raw` / `tree_files`), inspect the `git fetch --stdin` `Result` whenever a requested OID is still absent from `repo.object_store` after the fetch: raise `KeyError` (or `GitError` at the `livery.git` boundary) carrying git's exit code and `stderr` detail when `result.code != 0` instead of discarding `stderr`.

**Acceptance:**
- [x] `fm test packages/toolroom packages/git` exits 0, including tests written first for:
  - [x] `_host.run` delivering `"line1\nline2\n"` to a child reading raw `sys.stdin.buffer.read()` as exact `b"line1\nline2\n"` (`b"\r"` absent) regardless of `os.linesep`.
  - [x] `fault_in` / `file_at` surfacing git's `stderr` message when the promisor `git fetch --stdin` exits non-zero and leaves the object missing, while still raising normal `KeyError` / `""` on genuinely nonexistent OIDs where no error detail applies.
- [x] `fm check` exits 0.

### Phase E5 — Live failing-job visibility in `fm status` / `queue.status` & 1-PR merge-queue batch fail-fast

**Deliverables:**
- `packages/extensions/queue/src/livery/extensions/queue/_batched.py`, `_engine.py`, and `_hooks.py`:
  - Inspect completed check-run jobs on `active.tip_sha` during `queue_status` and `_batch_tip_verdict` even while the overall run / `gate` job is still in progress: when any required check leg (`check (...)`, `docs`, `legs`) has already completed with `failure` / `timed_out` / `cancelled`, render the failing job name(s) in `QueueStatusEntry.batch_role` and `detail` (`batch #1 [1 PR, failing: check (macos-latest, 3.14)]`).
  - For **single-PR batches** (`len(active.members) == 1`), allow `_batch_tip_verdict` / `queue_tick` to transition to red as soon as a required check leg finishes red (evaluating single-retry flaky eligibility first; if non-flaky or already retried, call `_cancel_active_runs(repo, active.tip_sha)`, retire the batch, and evict the PR immediately without waiting 30+ minutes for sibling OS shards to finish). Multi-PR batches (`len(active.members) >= 2`) continue reporting `failing: ...` in `queue_status` while letting in-flight signal settle (or bisecting per existing flaky/bisect rules).

**Acceptance:**
- [x] `fm test packages/extensions/queue packages/extensions/workflow` exits 0, including tests written first for:
  - [x] `queue_status` and `fm status` displaying `failing: check (macos-latest, 3.14)` while `ubuntu-latest` and `windows-latest` are still `in_progress` and `gate` has not started.
  - [x] `queue_tick` on a 1-PR batch with 1 failed non-flaky check leg and 2 `in_progress` sibling legs immediately cancelling the active run on `active.tip_sha`, retiring the batch, and evicting the PR without waiting for `gate`.
  - [x] `queue_tick` on a 1-PR batch whose failing leg is flagged flaky triggering the single bounded rerun instead of evicting.
- [x] `fm check` exits 0.

### Phase E6 — Work-count performance test guardrails & workshop testing guidance

**Deliverables:**
- `packages/extensions/pytest/src/livery/extensions/pytest/` and `tests/`:
  - Contribute a `Prose` guidance fragment from the `pytest` extension (composed by `fm sync` into agent and human guidance) stating the performance testing contract: unit and integration tests assert deterministic work counts (process spawns via `counting_spawns`, blob decompressions, TOML/lock parses, HTTP/forge calls); wall-clock timings belong strictly to `fm ci.scale` and `fm ci.timings`.
  - Add a fast static test invariant in `tests/` scanning `packages/**/tests/**/test_*.py` and `tests/**/test_*.py` to refuse new wall-clock performance assertions (`assert elapsed < ...` / `perf_counter()` latency ceilings, with an explicit allowlist only for genuine timeout/cancellation mechanics tests).

**Acceptance:**
- [x] `fm sync` and `fm drift.check` exit 0 with updated composed guidance.
- [x] `fm test packages/extensions/pytest` and `fm test tests` exit 0, including a test proving the static invariant catches a synthetic `elapsed = time.perf_counter() - t0; assert elapsed < 1.0` performance ceiling and allows deterministic count assertions.
- [x] `fm check` exits 0.

## Temporary, replaced by

| Temporary mechanism | Introduced in | Replaced / retired by |
|---|---|---|
| Legacy `refs/workshop-trace/about/<commit>` read fallback in `livery.workshop._traces` | Phase E2 | Retired once `sweep_store` has migrated/expired all pre-E2 `refs/workshop-trace/about/*` refs on `origin` (>90 days or after one full remote migration sweep) |

## Decision record

- 2026-12-15, Willem: After landing Phases S1–S6 (`notes/20261214-monorepo-scalability.md`) and Phases L1–L3 / P1–P3 (`notes/20261215-package-layout-and-sparse-checkouts-plan.md`), live state-store audit and retrospective identified eight day-to-day improvements worth addressing together: (1) closure-scoped coverage keys + per-unit cap (`KEEP_PARTS_CLOSURES = 5` with `2h` min-age floor) + `blobs/**` sweeping on `proved-parts` (`3.0 GiB` on `coverage/main/*`) and pre-S2 `metrics` compaction (`41.2 MiB`), (2) metadata-only `fm store.ls` (`--sizes`) + quarantining read-only `remote_snapshot` fetches and consolidating 1,195 `about/<commit>` refs, (3) completely invisible, idle-only automatic cruft reclamation in `fm janitor` (active `fm` PID leases across shared worktrees so cleanup never runs alongside an active session and users never have to know about or run a manual state-store GC command), (4) pre-gate `origin/main` conflict check in `fm submit` and single-gate `fm commit` → `fm submit`, (5) `MERGE_HEAD` continuation in `fm rebase --continue` / `fm commit`, (6) cross-platform LF `stdin` in `toolroom` + `nofail=True` promisor stderr diagnostics, (7) early failing-job visibility in `fm status` and fail-fast eviction on 1-PR merge-queue batches, and (8) codifying deterministic work-count assertions over wall-clock pytest ceilings.

- 2026-12-15, Willem: Executed and audited Phases E1–E6 across 5 parallel Neon workers coordinated on Carbon. Named the consolidated trace series `refs/workshop-trace/about-commits` (`Series("about-commits", window=500, namespace=git.TRACE_NAMESPACE)`) to avoid git directory/file ref conflicts while `LEGACY_ABOUT` (`refs/workshop-trace/about/<commit>`) ages out, placed per-process `<pid>` active-session leases in `livery.git._plugin` (`<footman.cache_dir()>/git-active/`) so `packages/footman` required zero changes, and added keyword-only `quarantine: bool = False` on `git.remote_snapshot` (enabled on desk `store.ls` / `store.show` / trace reads) preserving default warm-snapshot persistence. Audit evidence: `fm format --fix`, `fm drift.check`, `fm lint`, `fm typecheck`, all 6 `fm layering` checks (`layering.graph` included), and `fm test` across `packages/toolroom` (187), `packages/git` (192, 100% line+branch coverage on `_objects.py` and `_plugin.py` + 100% on touched `_ops.py`/`_store.py` lines), `packages/workshop` (2,075), `packages/extensions/coverage` (340), `packages/extensions/pytest` (111), `packages/extensions/queue` (104), `packages/extensions/workflow` (457), and `tests/` exited 0 with zero drift.

## Open

None.
