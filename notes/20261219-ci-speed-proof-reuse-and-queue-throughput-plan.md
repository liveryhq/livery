# CI speed, per-test proof reuse, caching, and merge-queue throughput

Status: active

## Measured baseline (2026-12-19)

Measurements taken from the latest 120 rows of `refs/workshop-origin/metrics`, `refs/workshop-origin/queue/batches`, and GitHub Actions logs for `PR #2330` (`50290780567`), `QUEUE #2330` (`50292259059`), `PR #2331` (`50291091245`), and `QUEUE #2331` (`50294673320`):

- **Queue CI slower than constituent PR CI:** Across 17 paired green batches, 5 queue runs took `+2.3m` to `+5.0m` longer wall time than their slowest constituent PR (`PR #2330` 7.8m / 18.1 runner-min vs `QUEUE #2330` 11.5m / 32.3 runner-min); 3 ran at full PR cost; 5 single-PR batches already proved (`scope = "verified"`) still burned 7.3m to 11.0m.
- **Stale `owner_closure` top-up loop:** `_union.py` carries skipped per-item coverage rows with stale `owner_closure`, and sharded legs in `_leg.py` skip `shadow_select_items` and validate `_match_owner_closure`. On `QUEUE #2330`, `fm check` took 18s, then Windows inflated from 1 to 3 shards (`+168 extra`) and re-ran 168 already-proved items inside `coverage.leg` for 17.7 runner-minutes (`would run 0/56 item(s)` followed by running all 56).
- **Infinite `unrecorded` top-up loop:** `ItemReadSet.fingerprint()` hashes nondeterministic partial `files`/`absent`/`dirs` even when `unrecorded = True`, causing 19 unrecorded items (`footman`, `pytest`, `test_workshop_sparse_checkout.py`) to miss coverage reuse and spawn a second `test.pytest` pass inside `coverage.leg` (12s to 78s per shard).
- **Windows toolroom cache 100% miss rate:** On Ubuntu, `sync tools` took 0.4s to 1.0s (cache hit). On Windows, 12 of 12 shards missed the cache, re-downloaded and installed all 22 tools (39s to 51s per shard), and spent 15s to 25s in `Post Cache` uploading ~450 MB branch-scoped archives invisible to other PRs and future `livery-queue/batch-*` runs. Because `ci.yml` skips `check` on `push` to `main`, no Windows or macOS job warms `main`'s cache, and branch-scoped `livery-queue/*` and `docs` (`github.sha`-keyed) uploads evict `main`'s caches under GitHub's 10 GB budget.
- **Duplicate work inside `setup.sh` and caches:** `prepare install` ran `sync.astro` (`npm ci`, 6s to 39s) on every job and shard including `legs`, `gate`, `docs`, and non-first check shards; `actions/cache` archived `store/objects/` and `tools/` together (duplicating executables on Linux/Windows and every APFS-cloned file on macOS); 4 tools (`mypy`, `pytest`, `coverage`, `zensical`) were duplicated in `.venv` and `toolroom/uv/tools/` with drifting versions.
- **Per-item value and `sysmon` potential:** A median source edit touches 18 of 556 test files (3.2%). Benchmarking `packages/footman/tests/test_app.py` with `coverage 7.16.2` on Python 3.14 measured `ctrace` + per-function contexts at 7.54s / 15,760 KB SQLite DB, `ctrace` + file-level contexts at 6.33s / 472 KB (33x smaller), and `sysmon` + file-level contexts at 4.44s (41% faster) / 480 KB, with byte-for-byte identical `_Reducer.part_from_arcs` output.

## Ground-truth contracts (do not violate)

1. **No extension or tool hardcoding in `livery.workshop`:** `livery.workshop` never names specific extensions (`astro`, `mypy`, `pytest`, `conan`) or tool names in sync skipping, CI cache scoping, or `env`-mode resolution. All decisions derive from declarative extension metadata (`extension.toml`, queries, step declarations) and `toolroom.lock`.
2. **One proof key, no fabricated coverage or proof:** `proved` and `coverage` share one single item validity key `K` from bounded `proved/<base>/<leg>`. No unproved item is skipped, no degraded leg enters `proved/trees.legs`, and `unrecorded = True` items fall back deterministically to `fallback_fingerprint` (package closure fingerprint under default `mode = "closure"`).
3. **Uniform coverage granularity across Python versions:** Coverage contexts stored in git refs and rendered in `htmlcov` use uniform test-file granularity on Python 3.11 and 3.14, under both `ctrace` and `sysmon`, and in both `selection = "on"` and `selection = "off"` modes.
4. **Single source of truth per tool, zero version drift:** Tools that must import workspace code or plugins in-process live in `.venv` alone (version owned by `uv.lock`; `toolroom` resolves them in `env` mode with no shadow venv under `toolroom/uv/` and no manual version bumps in `toolroom.lock`). Standalone CLI tools live in `toolroom` alone (version owned by `toolroom.lock`).
5. **Strongroom POSIX object-store immutability preserved:** Blobs in `store/objects/` stay read-only (`0o444`) on POSIX; CI cache deduplication never relaxes POSIX executable hardlink safety.
6. **Cache isolation and budget discipline:** Pull-request and `livery-queue/*` jobs never upload branch-scoped `toolroom`, `docs`, or `uv-cache` archives. Only `main` (via `ci.yml` push / `warm-cache` and `nightly.yml`) writes shared caches.
7. **Package boundaries intact:** `livery.forge` stays stdlib-only at module import time; `livery.git` stays free of `livery.footman` runtime dependencies; no `livery/__init__.py` is created.

## Phases

Each phase is scoped to land gate-green and merge alone. Independent phases have `Depends on: none` and can branch off `main` in parallel worktrees without merge conflicts.

---

### Phase P1: Unified proved/coverage validity key, deterministic `unrecorded` keying, and stale row pruning

Status: landed
Depends on: none

**Deliverables:**
- `packages/workshop/src/livery/workshop/_proved.py`:
  - Fix `ItemReadSet.fingerprint()` so `unrecorded = True` items key deterministically on `fallback_fingerprint` alone (ignoring nondeterministic partial `files`, `absent`, and `dirs`), eliminating infinite `coverage.leg` top-up loops.
  - Expose the single canonical item validity key `K` from bounded `proved/<base>/<leg>` so `proved` and `coverage` agree on every item's validity without a separate `owner_closure` check.
  - Fix `affected_recorded_items` to compute exact changed directory listings (`_changed_listing_dirs`) instead of putting `"."` into `changed_ancestors` for nested `notes/` edits.
- `packages/workshop/src/livery/workshop/_sweep.py`:
  - In `sweep_proved_store`, prune stale per-item rows belonging to packages whose current selection mode is `"off"` (cleaning out the 259 stale pre-`062d572d9a` item rows in `proved/main/*`).
- `packages/workshop/src/livery/workshop/_declaration.py`, `_influence.py`, `_graph.py`, `contract.toml`, and monorepo `extension.toml` files:
  - Require `[inputs]` (with `reads` or explicit `always = true`) on every gated tree-side step and add `glob` input entries; add `[inputs]` to `security.toolroom-keys`, `security.toolroom-immutability`, `lint.docstrings`, `build.configure`, `build.compile`, and `build.scikit-build-core-editable`.
- `packages/extensions/coverage/src/livery/extensions/coverage/_leg.py`, `_union.py`, `_record.py`:
  - Remove `owner_closure` as a validity gate when deciding per-item reuse and extra items on both sharded and unsharded legs; decide reuse strictly from the unified validity key `K`.
  - Stop `_union.py` from carrying stale `owner_closure` fields that trigger false-positive extra-item inflation on sharded legs (`QUEUE #2330` 1->3 shards / +168 extra items bug).
  - Keep read compatibility with existing `coverage/main` records during rollout (ignore legacy `owner_closure` mismatch when unified key `K` matches).

**Acceptance:**
- [x] `fm test packages/workshop/tests/test_workshop_proved_decide.py packages/extensions/coverage` exits 0 with regression tests proving: (a) a sharded leg whose base `proved/<base>/<leg>` vouches for all items plans 0 extra items in `coverage.leg` even when legacy `owner_closure` differs; (b) an `unrecorded = True` item whose fallback package closure did not change produces the identical `ItemReadSet.fingerprint()` across runs regardless of partial `files`/`dirs` and is reused without triggering a `coverage.leg` top-up; (c) `sweep_proved_store` drops stale item rows for `selection = "off"` packages while keeping rows for `selection = "on"` packages; (d) adding `notes/foo.md` returns `no-check` (`skip_check=true`, `skip_docs=true`) and omitting `[inputs]` on a gated tree-side step raises `DeclarationError`.
- [x] `fm check` exits 0.

**Audit (2026-12-19):**
- Commands: `fm -C=.claude/worktrees/plan4-p5 layering.graph` (exit 0, 0.8s), `fm -C=.claude/worktrees/plan4-p5 check` (exit 0, 1m33s, all 362 units green; includes `test_workshop_proved_decide.py`, `test_workshop_ci_narrowing.py`, `test_workshop_declaration.py`, `test_workshop_vocabulary.py`, `packages/extensions/coverage`, `packages/extensions/pytest`).
- Contracts checked: Ground-truth contracts 1, 2, and 7 intact (zero extension/tool hardcodes in `workshop`; unified key `K` from bounded `proved/<base>/<leg>`; required `[inputs]` enforced at declaration load time).
- Verdict: ready to merge (combined Wave 1 PR with P3 and P5).

---

### Phase P2: Uniform test-file coverage granularity, `sysmon` on Python 3.14+, fast item-mode pytest startup, and hierarchical coverage rollups

Status: landed
Depends on: P1

**Deliverables:**
- `packages/extensions/pytest/src/livery/extensions/pytest/_contexts.py`, `_runner.py`, `_coverage.py`:
  - Switch `_contexts.py` in pooled (`selection = "off"`) mode to set the coverage context once per test file path rather than per `item.nodeid`, making context granularity uniform across `selection = "on"` and `"off"` and across Python 3.11 and 3.14.
  - In item mode (`selection = "on"`), disable `_contexts.py` per-function context switching on all Python versions (each subprocess runs one test file, so file-level attribution is inherent) and set `COVERAGE_CORE=sysmon` on Python 3.14+ (`ctrace` on `< 3.14`).
  - Optimize item-mode subprocess startup in `_runner.py`: pass `-p no:xdist` and `-p no:cacheprovider` (and disable any other registered plugins unused in single-file item runs), defer non-essential imports/hooks, and verify startup delta in a benchmark test or script.
  - Render `faulthandler_timeout = 120` and `faulthandler_exit_on_timeout = true` in the pytest extension's `pytest.toml` template so no deadlocked or blocked test hangs indefinitely.
- `packages/extensions/coverage/src/livery/extensions/coverage/_union.py`, `_record.py`, `_pages.py`, `_render.py`, `content/assets/coverage.js`:
  - Write hierarchical per-package rollup blobs (`rollups/<pkg-slug>.json`, `contexts = false`, referencing shared `blobs/facts/`) alongside leg records so `coverage.union` merges only changed packages ($O(\text{changed})$) instead of re-folding all packages and ~2,000 parts on every gate job.
  - Keep ref storage overhead under 1% (~60 to 120 KB gzipped per leg) and preserve full `htmlcov` rendering at test-file context granularity.

**Acceptance:**
- [x] `fm test packages/extensions/pytest packages/extensions/coverage` exits 0 with regression tests proving: (a) `_Reducer.part_from_arcs` produces identical coverage parts under `sysmon` (Python 3.14+) and `ctrace`; (b) pooled mode records test-file contexts rather than per-function nodeids and item mode disables `_contexts` switching; (c) item-mode subprocess invocations pass `-p no:xdist -p no:cacheprovider` and run green; (d) `coverage.union` reuses unchanged `rollups/<pkg-slug>.json` without reading unchanged item parts and produces identical floor verdicts to a full fold.
- [x] `fm check` exits 0.

**Audit (2026-12-19):**
- Commands: `fm -C=.claude/worktrees/plan4-p1 test packages/extensions/pytest packages/extensions/coverage tests/test_seed_pins.py packages/workshop/tests/test_workshop_proved_parts_bounds.py packages/workshop/tests/test_workshop_vocabulary.py` (exit 0, 1m35s; `packages/extensions/pytest` 99.9%, `packages/extensions/coverage` 99.7%, 0 uncovered new/modified lines or branches), `fm -C=.claude/worktrees/plan4-p5 check` (exit 0, 4m30s, all 366 units green; includes `test_coverage_rollups.py`, `test_pytest_contexts.py`, `test_pytest_coverage.py`, `test_pytest_observer_runner.py`, `test_seed_pins.py`). Measured single-item subprocess median startup dropped from 316.5ms to 255.4ms; `pytest.toml` renders `faulthandler_timeout = "120"` and `faulthandler_exit_on_timeout = true`.
- Contracts checked: Ground-truth contracts 1, 2, 3, and 7 intact (uniform test-file contexts across Python 3.11/3.14, `ctrace`/`sysmon`, and `selection = "on"`/`"off"`; zero extension/tool hardcodes in `workshop`).
- Verdict: ready to merge (combined Wave 2 PR with P4, P6, and P7).

---

### Phase P3: Merge-queue `proved/trees` fast-paths, `BatchProvenance` narrowing, and queue API/bisect optimizations

Status: landed
Depends on: none

**Deliverables:**
- `packages/workshop/src/livery/workshop/_proved.py`, `_legs.py`, `_shard.py`, `_ci_tasks.py`, `_pythons.py`:
  - Extend `BatchProvenance` with `base_sha`, `skip_docs`, `platform_neutral`, `skip_check`, and `every_runner`, and export Tier-1-safe `is_tree_proved`.
  - In `fm ci.legs` on `livery-queue/*` pushes:
    1. Check `proved/trees` for the pushed tree first; if already proved and non-degraded across all expected legs, emit `skip_check=true` and `skip_docs=true` immediately so `gate` stamps and completes without spinning up check or docs runners.
    2. Otherwise, run input-driven `classify_pr_changes` against `BatchProvenance.base_sha` so docs-only, platform-neutral, and narrowed queue batches run only their required legs and shards.
- `packages/extensions/queue/src/livery/extensions/queue/_batched.py`, `_batch.py`, `_engine.py`, `_hooks.py`:
  - Add synthesized-tree `proved/trees` fast-path across all three queue modes (serial, batched, speculative): if the synthesized batch tree already has a green non-degraded `proved/trees` stamp across all required legs, merge immediately without pushing a `livery-queue/*` CI run.
  - Preserve `parent_batch` across bisect steps and skip re-testing synthesized trees already recorded red.
  - Trigger urgent preemption only when the urgent PR is merge-ready (approved, green or queueable, no merge conflicts).
  - Reduce forge API traffic per tick: single-pass `_queued_prs`, cached `repo.protection`, and single-PR `_queue_verdict` shortcut.

**Acceptance:**
- [x] `fm test packages/extensions/queue packages/workshop/tests/test_workshop_ci_narrowing.py packages/workshop/tests/test_workshop_c7_shards.py` exits 0 with regression tests proving: (a) serial, batched, and speculative queue ticks merge a synthesized tree immediately when `proved/trees` already vouches for it; (b) `plan_legs` on a `livery-queue/*` push early-outs to `skip_check=true, skip_docs=true` on a proved tree and narrows to `runners[0]` / skips docs on a platform-neutral or non-docs batch using `BatchProvenance.base_sha`; (c) bisect preserves `parent_batch` and avoids re-testing known-red trees; (d) unready urgent PRs do not preempt active batches; (e) queue tick calls `repo.protection` once and scans queued PRs in one pass.
- [x] `fm check` exits 0.

**Audit (2026-12-19):**
- Commands: `fm -C=.claude/worktrees/plan4-p3 check` (exit 0, 4m44s, all 370 units green), `fm -C=.claude/worktrees/plan4-p5 layering.graph` (exit 0, 0.8s), `fm -C=.claude/worktrees/plan4-p5 check` (exit 0, 1m33s, all 362 units green; `packages/extensions/queue` 95.0% locally).
- Contracts checked: Ground-truth contracts 1, 2, and 7 intact (`is_tree_proved` rejects degraded legs and active escapes; `livery.forge` stays stdlib-only).
- Verdict: ready to merge (combined Wave 1 PR with P1 and P5).

---

### Phase P4: Dynamic per-platform `ci.balance` calibration, test-file split advisory, and metrics/PR push slimming

Status: landed
Depends on: P1

**Deliverables:**
- `packages/workshop/src/livery/workshop/_metrics.py`, `_balance.py`:
  - Fix `first_shard_head` to match the run's actual scope (affected vs full) so non-test overhead estimates reflect narrowed runs accurately.
  - Fix `ci.balance` `F` (include untraced `Check` overhead) and `O` (use `unsplit_ms` union wall), and require runner-minutes reduction alongside wall-time improvement when proposing shard or selection changes.
  - Replace hardcoded `selection = "on"` thresholds (`20.0`, `0.35`, `0.50`) with dynamic per-runner calibration derived from measured `metrics` and `measures` rows, subject to a minimum test-file floor (`k >= 3`), enabling `selection = "on"` automatically where net wall and runner-minutes improve.
  - Add an advisory report in `ci.balance` and `packages/workshop/src/livery/workshop/_narrowing_report.py` flagging multi-test files (`tests > 1`) whose wall time exceeds 15s on Ubuntu or 30s on Windows.
- `packages/extensions/pytest/src/livery/extensions/pytest/content/` (guidance fragment):
  - Document the test-file split recommendation (split multi-test files over 15s Ubuntu / 30s Windows) in the shipped pytest prose rule.
- `packages/workshop/src/livery/workshop/_traces.py`, `_metrics.py`, `_runs.py`, `_ci_tasks.py`:
  - Stop `about()` from double-pushing on PRs.
  - Slim 35 KB `metrics` rows (drop redundant per-step/unneeded payload fields while preserving all fields read by `ci.balance`, `ci.legs`, and `if-changed`) and read tail-only (`only=`) on CI paths.

**Acceptance:**
- [x] `fm test packages/workshop packages/extensions/pytest` exits 0 with regression tests proving: (a) `ci.balance` calibrates per-runner selection thresholds from measured rows rather than fixed constants and keeps packages with `< 3` test files on `"off"`; (b) `first_shard_head`, `F`, and `O` match measured fixture timelines and enforce runner-minutes acceptance; (c) `ci.balance` / `ci.narrowing` reports multi-test files exceeding 15s Ubuntu / 30s Windows; (d) `about()` performs at most one push per PR run; (e) slimmed metrics rows stay readable by `ci.balance` and tail-only `only=` reads avoid scanning full history.
- [x] `fm check` exits 0.

**Audit (2026-12-19):**
- Commands: `fm -C=.claude/worktrees/plan4-p3 test` on `test_workshop_balance.py`, `test_workshop_metrics.py`, `test_workshop_ci_diagnostics.py`, `test_workshop_traces.py`, `test_workshop_vocabulary.py`, `test_workshop_shard.py`, `test_workshop_fold.py`, `test_workshop_due.py`, `test_workshop_footprint.py`, `test_workshop_legs.py`, `test_workshop_store_ergonomics.py`, `test_pytest_guidance.py` (exit 0, 1m03s), `fm -C=.claude/worktrees/plan4-p5 check` (exit 0, 4m30s, all 366 units green).
- Contracts checked: Ground-truth contracts 1 and 7 intact (zero extension/tool hardcodes in `workshop`; split guidance delivered via pytest extension fragment).
- Verdict: ready to merge (combined Wave 2 PR with P2, P6, and P7).

---

### Phase P5: Generic CI caching, read-only PR/queue restores, `main` cache warming, generic `[phases.sync]` deferral, and strongroom cache dedup

Status: landed
Depends on: none

**Deliverables:**
- `packages/forge/src/livery/forge/_ci_actions.py`, `_ci_types.py`, `packages/workshop/src/livery/workshop/_ci_generate.py`, `_entry.py`, `_ci_tasks.py`:
  - Emit read-only `actions/cache/restore` on `pull_request` and `livery-queue/*` jobs for `toolroom`, `docs`, and `uv-cache` (never save branch-scoped caches from PRs or one-shot queue branches).
  - Fix the `docs` cache key by removing `github.sha` (`docs-${{ runner.os }}-${{ runner.arch }}-${{ hashFiles('uv.lock') }}`), restoring read-only on PR/queue and saving on `push` to `main` only.
  - Emit a `pull_request` concurrency group (`cancel-in-progress: true`) in generated `ci.yml`.
  - Emit a lightweight `warm-cache` job on `push` to `main` across `[ci] runners` that restores and saves `tools-v2-<os>-<arch>-<hash>` and `uv-<os>-<arch>-<python>-<hash>` only when the primary key misses, keeping `main`'s caches populated for Ubuntu, macOS, and Windows.
  - Cache `$RUNNER_TEMP/uv-cache` on `main` without `uv cache prune --ci` (pruning only workspace editable builds while keeping prebuilt PyPI wheels); verify via CI timing comparison on Ubuntu and Windows that restore + `uv sync` beats uncached download (revert `uv-cache` restore/save if slower on median).
  - Automatically omit `actions/cache` and `fm toolroom.sync` (via `WORKSHOP_SKIP_TOOLS=1`) on control-plane jobs whose declared entries/steps require zero external tools (`legs`, `gate`, `release-dispatch`, `govern`).
  - Automatically compute per-job tool subsets for non-`check` jobs (`docs`, `build-*`) from their declared extensions/steps, hashing only those tools' lock entries in the cache key and passing `--tools=...` to `fm sync --locked`.
- `packages/workshop/src/livery/workshop/_declaration.py`, `_sync.py`, `_lifecycle.py`, `_phases.py`, `packages/extensions/conan/src/livery/extensions/conan/extension.toml`:
  - Add declarative `before-venv = true` flag (default `false`) on `[phases.sync.<step>]`; set `before-venv = true` on `[phases.sync.conan]`.
  - On CI, `setup.sh` runs only `before-venv` sync steps; `fm ci.run` runs remaining `[phases.sync.*]` steps on demand for only the packages and extensions active on that job/shard (automatically skipping `sync.astro` on `legs`, `gate`, `docs`, `release-dispatch`, non-first shards, and unaffected PRs without naming `astro` in `workshop`).
- `packages/strongroom/src/livery/strongroom/_views.py`, `packages/toolroom-env/src/livery/toolroom/env/_home.py`, `_engine.py`:
  - Exclude `tools/` materialized views from the `actions/cache` archive path (archive `store/`, `uv/`, `npm/`, `dotnet/`, `graphs/`, `indexes/` only) and re-materialize `tools/` views locally from `store/objects/` on restore with zero network calls, eliminating 2x archive duplication of executables on Linux/Windows and all APFS-cloned files on macOS while keeping `store/objects/` at `0o444` on POSIX.
  - In `_views.py`, allow hardlinking executable entries on platforms where `_MODE_CARRIES_EXECUTABLE` is `False` (Windows), making local Windows view materialization instant without copies.
- Regenerate `.github/workflows/ci.yml` and `setup.sh` via `fm sync`.

**Acceptance:**
- [x] `fm test packages/strongroom packages/toolroom-env packages/forge packages/workshop packages/extensions/conan packages/extensions/astro` exits 0 with regression tests proving: (a) generated `ci.yml` uses `actions/cache/restore` on PR/queue jobs, `warm-cache` on `push` to `main` across all `[ci] runners`, PR concurrency cancellation, no `github.sha` in the `docs` cache key, no toolroom cache/sync on `legs`/`gate`/`release-dispatch`/`govern`, and subset tool caches on `docs`/`build-*`; (b) `[phases.sync.*]` steps without `before-venv = true` skip in CI `setup.sh` and run inside `fm ci.run` only when an active package holds their extension; (c) restoring a cached `toolroom` directory without `tools/` re-materializes all download tools offline from `store/objects/` in one pass and keeps POSIX `store/objects/` blobs `0o444`; (d) `test_workshop_vocabulary.py` passes with zero hardcoded extension/tool names.
- [ ] Live CI verification on the phase PR and following merge to `main`: Windows `sync tools` drops from 39s-51s to `< 5s` on warm cache, `prepare install` drops to `0s` on non-first shards and non-astro PRs, and `uv-cache` median timing is recorded in the phase audit.
- [x] `fm check` exits 0.

**Audit (2026-12-19):**
- Commands: `fm -C=.claude/worktrees/plan4-p5 layering.graph` (exit 0, 0.8s), `fm -C=.claude/worktrees/plan4-p5 check` (exit 0, 1m33s, all 362 units green; `drift.check` green; `packages/strongroom` 99.8% / 100% `_views.py`, `packages/toolroom-env` 99.4% / 100% `_home.py` + `_supply_download`, `packages/forge` 94.2%, `test_workshop_vocabulary.py` green, `test_seed_pins.py` green).
- Contracts checked: Ground-truth contracts 1, 5, 6, and 7 intact (zero extension/tool hardcodes in `workshop`; POSIX `store/objects/` stays `0o444`; PR/queue jobs restore read-only; `livery.forge` stays stdlib-only).
- Open deferred item: On the first post-merge `main` push (`6373e52e9b`), `warm-cache` populated caches on all three platforms (Ubuntu 46s, macOS 105s, Windows 140s), `gate` `Enter the workspace` dropped 14s -> 8s, `docs` dropped 14s -> 9s, `build-website` dropped 16s -> 10s, and `main` push wall dropped 927s -> 280s. Wave 2 also expands `_run_deferred_sync` across `dependencies_closure` so `build-tools-site` and `build-extensions-site` sync `packages/website` before building. Warm-cache Windows `sync tools` and `uv-cache` median timings (acceptance item 2 and Open item #1) will be recorded from Wave 2's CI run against the warmed caches.
- Verdict: ready to merge (combined Wave 1 PR with P1 and P3).

---

### Phase P6: Single-source-of-truth `env`-mode tools and standalone `mypy`

Status: landed
Depends on: none

**Deliverables:**
- `packages/toolroom-env/src/livery/toolroom/env/_lock.py`, `_engine.py`, `_toolenv.py`:
  - Add generic `env` resolution mode (parallel to `system-check` for host binaries): probes the language environment's `bin`/`Scripts` directory, verifies the binary and version floor, writes a receipt with the environment's actual version, and creates zero directories under `toolroom/uv/`.
  - For `env`-mode tools, omit `[tools.<name>.graph]` from `toolroom.lock` and sync `version` directly from the environment / `uv.lock` so developers never update venv tool versions in two places.
- `packages/workshop/src/livery/workshop/_tools.py`, `_tool_tasks.py`, `_env_tasks.py`:
  - Automatically classify any tool already supplied by extensions' `python.dev-group` or `python.docs-group` (`pytest`, `coverage`, `zensical`, or any future in-env Python tool) as `env`-mode without hardcoding tool names.
  - Regenerate typed `tools.<name>` stubs in `typings/` at the `uv.lock` / `.venv` version, eliminating silent version drift between `toolroom.lock` and `.venv`.
- `packages/extensions/mypy/src/livery/extensions/mypy/extension.toml`, `packages/extensions/mypy/src/livery/extensions/mypy/` (and tests):
  - Pass `--python-executable={python}` (pointing to `.venv`'s interpreter) in `[phases.typecheck.mypy]` and stop contributing `mypy>=1.14` to `python.dev-group` by default so `mypy` runs solely from `toolroom/uv/` (matching `ruff`, `ty`, `pyrefly`, and `basedpyright`).
  - Add an opt-in `[phases.typecheck.mypy] in-venv = false` option: setting `in-venv = true` in a workspace with in-process mypy plugins re-adds `mypy` to `python.dev-group`, which automatically switches `toolroom` to `env` mode for `mypy`.
- Sync root `pyproject.toml`, `toolroom.lock`, `uv.lock`, and `typings/` via `fm sync`.

**Acceptance:**
- [x] `fm test packages/toolroom-env packages/toolroom packages/workshop packages/extensions/mypy` exits 0 with regression tests proving: (a) tools declared in `python.dev-group` / `python.docs-group` resolve in `env` mode with zero installs under `toolroom/uv/`, receipts matching `.venv` versions, and no `[graph]` block in `toolroom.lock`; (b) updating a package version in `uv.lock` updates its `env`-mode tool receipt and stub on `fm sync` with no manual edit to `toolroom.lock`; (c) `mypy` runs from `toolroom/uv/` against `.venv` via `--python-executable` when `in-venv = false`, and moves back into `python.dev-group` + `env` mode when `in-venv = true`; (d) `fm toolroom.list` reports versions matching `.toolenv/receipts/*.json` with zero drift.
- [x] `fm check` exits 0.

**Audit (2026-12-19):**
- Commands: `fm -C=.claude/worktrees/plan4-p6 test` targeted suite (exit 0, 1m17s), `fm -C=.claude/worktrees/plan4-p6 coverage.report packages/toolroom-env packages/extensions/mypy` (100.0% mypy, 99.4% toolroom-env with 100% on all new/modified lines and branches), `fm -C=.claude/worktrees/plan4-p5 toolroom.list` (exit 0, 0.6s; `pytest 9.1.1`, `coverage 7.16.2`, `zensical 0.0.59` in-process `env` mode; `mypy 2.4.1` standalone; zero receipt drift), `fm -C=.claude/worktrees/plan4-p5 check` (exit 0, 4m30s, all 366 units green).
- Contracts checked: Ground-truth contracts 1, 4, 6, and 7 intact (zero hardcoded tool/extension names in `workshop`; `uv.lock` single source of truth for `env`-mode tools; `docs` CI job drops toolroom cache steps and sets `WORKSHOP_SKIP_TOOLS=1`).
- Verdict: ready to merge (combined Wave 2 PR with P2, P4, and P7).

---

### Phase P7: CI-path `perf-scale.md` hot-path optimizations

Status: landed
Depends on: none

**Deliverables:**
- `packages/workshop/src/livery/workshop/_runners.py`:
  - Cache `filter_packages_for_leg` and `_contract_key` per leg/contract evaluation to remove repeated TOML/contract walks across steps.
- `packages/workshop/src/livery/workshop/_templates.py`, `_steps.py`:
  - Optimize `outputs()` and `drift_check(files)` to avoid redundant rendering and stat passes over unchanged templates.
- `packages/workshop/src/livery/workshop/_declaration.py` (and `layering.graph` callers):
  - Compute `installed_provides` once per run instead of per package during `layering.graph`.
- `packages/workshop/src/livery/workshop/_proved.py`, `_influence.py`, `packages/git/src/livery/git/`, `packages/footman/src/livery/footman/_entries.py`:
  - Cache extension provider lookups per `FingerprintContext` in `step_fingerprint()`.
  - Memoize `git.is_sparse_checkout(root)` per root path.
  - Cache `entries._scan()` per `tuple(sys.path)` so repeated entry-point scans during `fm check` / `fm ci.legs` do not re-walk `site-packages`.

**Acceptance:**
- [x] `fm test packages/footman packages/git packages/workshop` exits 0 with unit tests verifying cache invalidation when `sys.path`, contract files, or sparse-checkout state changes, plus regression coverage for `filter_packages_for_leg`, `drift_check`, `layering.graph`, and `step_fingerprint`.
- [x] `fm check` exits 0.

**Audit (2026-12-19):**
- Commands: `fm -C=.claude/worktrees/plan4-p7 test` (`packages/footman` 93.1%, `packages/git` 99.5% with 100% on all new cache lines/branches, plus workshop cache/template/proved suites, exit 0), `fm -C=.claude/worktrees/plan4-p5 layering.graph` (0.1s step / 0.3s total), `fm -C=.claude/worktrees/plan4-p7 drift.check` (1.4s step / 1.6s total; in-process hot-path profile 10.91s / 45.0M calls -> 3.89s / 10.4M calls), `fm -C=.claude/worktrees/plan4-p5 check` (exit 0, 4m30s, all 366 units green including MiniJinja self-shadowed `{% set x = x | default(...) %}` regression test).
- Contracts checked: Ground-truth contracts 1 and 7 intact (`livery.git` stays free of `livery.footman` runtime imports; zero extension/tool hardcodes in `workshop`).
- Verdict: ready to merge (combined Wave 2 PR with P2, P4, and P6).

---

## Temporary, replaced by

| Temporary mechanism | Replaced by | Removed in |
|---|---|---|
| Read compatibility in `coverage._leg` / `_union` for legacy `coverage/main` rows carrying `owner_closure` and missing `rollups/` | Fresh `coverage/main` records written with unified key `K` and `rollups/<pkg-slug>.json` after first green main fold | Follow-up cleanup after 1 green main cycle |
| Measured CI A/B check for unpruned `uv-cache` restoration on Ubuntu and Windows | Confirmed keep or drop based on median `Enter the workspace` wall time | P5 audit |

## Decision record

- **2026-12-19 (Unified proof key):** User approved unifying `proved` and `coverage` item validity onto a single key `K` from bounded `proved/<base>/<leg>`, dropping `owner_closure` as a validity gate, and pruning stale `selection = "off"` item rows in `sweep_proved_store` (Decision 1A-1).
- **2026-12-19 (Hierarchical coverage rollups):** User approved adding per-package `rollups/<pkg-slug>.json` (`contexts = false`, sharing `blobs/facts/`, `< 1%` ref overhead) to make `coverage.union` $O(\text{changed})$ (Decision 1B-1).
- **2026-12-19 (Uniform test-file coverage granularity & `sysmon`):** User rejected Python-version-dependent ref differences and approved uniform test-file granularity across Python 3.11 and 3.14, both `ctrace` and `sysmon`, and both `selection = "on"` and `"off"`, enabling `COVERAGE_CORE=sysmon` on Python 3.14+ in item mode (Decision 1C-1).
- **2026-12-19 (Deterministic `unrecorded` fallback & dynamic `ci.balance`):** User approved keying `unrecorded = True` items solely by `fallback_fingerprint` (Decision 2A-1), dynamically calibrating `ci.balance` selection thresholds per runner platform from measured rows with a minimum file floor (`k >= 3`) plus test-file split advisories (Decision 2B-1), and keeping isolated subprocesses in item mode while optimizing pytest plugin/startup overhead (Decision 2C-1).
- **2026-12-19 (Queue throughput & zero-tradeoff CI fixes):** User ruled that zero-tradeoff speedups and bug fixes require no choice prompt: `proved/trees` fast-paths in queue and `ci.legs`, `BatchProvenance` input-driven narrowing, bisect/preemption/API fixes, PR concurrency cancellation, `docs` cache key fix, `about()` single-push, slim `metrics`, and `perf-scale.md` hot-path caches are all locked in.
- **2026-12-19 (Generic CI caching & single-source-of-truth tool placement):** User required zero extension/tool hardcoding in `workshop` (generic `[phases.sync]` `before-venv` deferral, automatic zero-tool and subset-tool job caches, read-only PR/queue restores + `main` `warm-cache`, strongroom `tools/` exclusion from cache archive) and flagged double version maintenance for venv tools; resolved by making `uv.lock` the single source of truth for `env`-mode tools (`pytest`, `coverage`, `zensical`) with zero `[graph]` entries in `toolroom.lock` and moving `mypy` out of `.venv` to standalone `toolroom/uv/` by default (with opt-in `in-venv = true` for mypy-plugin workspaces).
- **2026-12-19 (Required `[inputs]`, two combined PRs, and pytest `faulthandler_timeout`):** Live `PR #2333` (`notes/`-only) took 16m28s across 5 runners due to missing `[inputs]` on `security.toolroom-*` and root-dir ancestor expansion in `affected_recorded_items`; user approved requiring `[inputs]` (with `reads` or explicit `always = true`) on all gated tree-side steps in P1, combining the plan into two PRs (Wave 1: P1+P3+P5; Wave 2: P2+P4+P6+P7), and adding built-in `faulthandler_timeout = 120` + `faulthandler_exit_on_timeout = true` to `pytest.toml` in P2.

## Open

1. **Unpruned `uv-cache` net wall-time win (Owner: agent in P5 audit):** Verify from live GitHub Actions timings after P5 lands whether restoring unpruned `$RUNNER_TEMP/uv-cache` (prebuilt wheels kept, editable workspace builds pruned) beats uncached PyPI download on both Ubuntu and Windows; drop `uv-cache` caching if median wall time does not improve.
