# Gate, proof, merge-queue, and coverage soundness

Status: complete (P1 through P5 implemented and audited; Plan 3 derived from `../livery-review/REVIEW.md`, `workshop-proved.md`, `workshop-steps.md`, `workshop-ci.md`, `workshop-render.md`, `pytest-python.md`, `coverage.md`, `forge-github.md`, and `queue.md`; skips `PP1` which is owned by `notes/20261218-pytest-plugins-extraction-plan.md`).

## Design principles

- **Fingerprint equals judged set:** Every file a gate step judges on a whole run belongs to a unit's fingerprint, and every file a narrowed unit fingerprints is actually passed to the tool. Zero paths handed to a tool never records `"green"`.
- **One input-driven narrowing model:** Hardcoded `notes-only` and `docs-only` heuristics are retired. `skip_check`, `skip_docs`, and runner count are derived directly from registered gated steps' declared inputs, `[ci.jobs.pull-request.docs.inputs]`, recorded test item read-sets, step `platform-independent = true` declarations, and package `platform-neutral = true` declarations.
- **No fabricated proof:** An unrun leg is carried onto `proved/trees` only when the merge base's git tree is already proved and non-degraded for that leg. Degraded legs are never stamped into `proved/trees.legs`, `base_proved` never trusts a single green unit row, `if-changed` never reads its own run's metrics row, and the merge queue never calls a batch tip green until `required_context` exists and succeeds.
- **Honest coverage under all modes:** Every non-omitted `source` file in a Python/C++ package counts against its floor (0/N when unimported), stale carried readings are never counted on non-degraded runs while `fm ci.degrade` stays operational during runner outages, and deleted test units are pruned from main's coverage record.

## Ground-truth contracts (do not violate)

1. **Path-narrowing and `enabled = false` honesty:** Narrowed runs pass each reached unit every file claimed by the step in that unit (including non-`src/`/`tests/` files such as `docs/examples/` and root `tasks.py`/`conftest.py`). Turning a step off in one package contract never drops workspace `tests/` or files outside `src/`/`tests/`; turning a step off for every package runs nothing (never `WHOLE`); a unit that passed zero paths to a tool or explicitly skipped never records `"green"`.
2. **Complete unit keys and surgical `toolroom.lock` invalidation:** A package's `test.pytest` unit key covers every `source` file (not only `.py`/`.pyi`) and the package's own configuration (`pyproject.toml`, `workshop.toml`, etc.), while `README.md` (`readme`) and `CHANGELOG.md` (`prose`) stay outside `configuration` in `BASE_RULES`. Non-item steps key on `record.tools`, their extension's `[toolroom] requires`, and the workspace dependency closure of `record.extension`'s provider plus `record.extensions`. `test.pytest` wakes up item-level selection on any `toolroom.lock` change and compares recorded `native_tools` versions against `toolroom.lock` (falling back to `toolroom.lock` for unrecorded items). `drift.check` drops its per-file output filter and widens on root `pyproject.toml` and tracked directory shape.
3. **Input-driven CI leg planning and honest `proved/trees` stamping:** `plan_legs` starts `check` whenever at least one gated unit or recorded test item is affected by the PR's changed paths, starts `docs` from `[ci.jobs.pull-request.docs.inputs]`, and narrows to `runners[0]` (1 shard) only when every affected unit is `platform-independent = true` (step) or `platform-neutral = true` (package). Unrun legs are carried onto `proved/trees` only when the merge base tree is already proved and non-degraded for those legs. Degraded legs never enter `stamped.legs` and stamp readers treat degraded legs as unproved. `base_proved` checks `proved/trees` alone (no single-green-unit fallback). `if-changed` ignores rows from the current run id and writes `"unfinished"` until sibling jobs complete.
4. **Sound read-set observation and one directory digest:** The pytest observer marks an item `unrecorded = True` when any spawned child lacks a `proc-` trace, when `os.fork()` is used, or when an opened file's `(st_size, st_mtime_ns)` changes before hashing. Tracked files are never dropped by `.lstrip("./")` or ephemeral ignore names (`build`, `dist`, `site`, `node_modules`, `_cache`, `.coverage*`). Third-party distributions are resolved by imported module file path (supporting shared PEP 420 namespaces), missing-file existence probes under `root` are captured, and `_proved.py` and `_observer.py` share one single directory-listing digest function.
5. **Complete GitHub listings and truthful queue verdicts:** Every paginated GitHub listing in `livery.forge._github` (`checks.status` check-runs and commit statuses, `release.assets`, `download_asset`, `upload_asset`, `pr.reviews`, `pr.timeline`, `environments`, `secret_names`, `rulesets`) walks all pages and never silently truncates at 30 or 100 entries. `_GithubChecks.status` deduplicates check runs by newest ID per check name (`#1705`). Queue `_check_verdict` returns `"green"` only when every deciding run is `completed` and `required_context` (or every required protection context) exists and concluded `success`, and treats unrelated non-required workflow failures as notes rather than evicting as `"required check failed"`.
6. **Honest coverage floors and record integrity without breaking `ci.degrade`:** Every non-omitted `source` file in a Python/C++ package counts against its floor (0/N when unimported; 0.0% when 0 statements ran; explicit `(0 statements)` when coverable is 0), and Python/C++ packages with coverable source files and no `tests/` directory are judged against their inherited floor unless `[coverage] required = false` is set. On non-degraded runs, stale-only carried files (`reading.digest != checkout_digest`) are never counted as valid coverage and are reported uncovered by name; during an active `fm ci.degrade`, files whose only carried reading came from a degraded runner remain carried with an explicit printed warning. Ratchet marks are written only on merge/main, stored unrounded (or rounded down) per package without window eviction, queue batch push runs may persist their branch records via `put_record`, and main-record promotion drops rows of deleted test units.
7. **Package boundaries and parallel-work coordination:** `livery.forge` stays stdlib-only at module import time; `livery.git` stays free of `livery.footman` runtime dependencies; no `livery/__init__.py` is created; Plan 3 does not duplicate `PP1` (deselected/skipped pytest files) owned by `notes/20261218-pytest-plugins-extraction-plan.md`.

## Phases

Each phase is scoped to land gate-green and merge alone.

### Phase P1: Unit keys, path narrowing, `enabled = false`, and `drift.check` agreement

**Deliverables:**
- `packages/workshop/src/livery/workshop/_categories.py`:
  - Add explicit `("README.md", "readme")` and `("CHANGELOG.md", "prose")` rules above `("**", CONFIGURATION)` in `BASE_RULES` so README/CHANGELOG edits stop invalidating 341 unrelated units.
- `packages/extensions/pytest/src/livery/extensions/pytest/extension.toml`:
  - Remove the `.py`/`.pyi` suffix restriction on `{ category = "source" }` and add `{ category = "configuration" }` in `[phases.test.pytest.inputs]` so a package's own `pyproject.toml`, `workshop.toml`, `extension.toml`, templates, and non-Python sources enter its `test.pytest` unit key (`workshop-proved` #1).
- `packages/workshop/src/livery/workshop/_proved.py`, `_influence.py`:
  - In `step_fingerprint()`, feed pinned versions for both `record.tools` and the `[toolroom] requires` declared by `record.extension` (and any extension in `record.extensions`).
  - For in-repo extension providers, hash the full workspace dependency closure of `record.extension`'s provider AND each extension listed in `record.extensions` (so `test.pytest` keys on `packages/extensions/python/src/**` and its dependencies automatically).
  - For item-level steps (`test.pytest`), include `toolroom.lock`'s digest in the unit fingerprint (and in `unrecorded_fallback_fingerprint`), and extend `ItemReadSet` to record and compare `native_tool_versions: Mapping[str, str]` (pinned `toolroom.lock` version/digest for each basename in `native_tools`) inside `_item_read_set_matches_cached` (`workshop-proved` #2, Decision 2A).
  - Include root `tasks.py` and `conftest.py` in the `tests` / root unit fingerprints for steps whose inputs claim root Python/tasks sources (including type checkers).
- `packages/workshop/src/livery/workshop/_steps.py`, `_phases.py`, `_words.py`:
  - Fix `scoped_paths()` (`workshop-steps` #1 and #2): hand each narrowed unit every path the step claims under that unit (including non-`src/`/`tests/` files such as `docs/examples/` and `trampoline/`, plus root `tasks.py`/`conftest.py` for the `tests` unit); preserve the `tests` unit when one package sets `enabled = false`; return `()` (run nothing, never `WHOLE`) when zero members are enabled; print the contract file that actually set `enabled = false`; never record `"green"` for a unit when zero paths were passed to its tool.
- `packages/workshop/src/livery/workshop/_templates.py`, `_steps.py`, `_influence.py`:
  - Drop the per-file output filter in `drift_check` (`workshop-render` #4) since full rendering already ran, and widen `drift.check` on root `pyproject.toml` (`requires-python`) and tracked directory additions/removals (`python_dirs`, `root / "tests"`).

**Acceptance:**
- [x] `fm test packages/workshop packages/extensions/pytest packages/extensions/python` exits 0 with regression tests proving: editing a package's `extension.toml` or `pyproject.toml` moves its own `test.pytest` key; editing `README.md` does not move unrelated code units; bumping `node` in `toolroom.lock` moves `astro` units and wakes `test.pytest` item selection to re-run only items whose `native_tools` include `node` (and unrecorded items); editing `packages/extensions/python/src/.../_backend.py` moves `test.pytest` keys; narrowed `lint.ruff` and `lint.rumdl` judge files outside `src/`/`tests/` and root `tasks.py`/`conftest.py`; `enabled = false` in one package preserves `tests/` and in all packages runs nothing; editing `requires-python` or adding the first file in `tests/` fails `drift.check` for stale `mypy.ini`/`ruff.toml`/`pytest.toml`.
- [x] `fm check` exits 0.

**Audit (2026-12-18):**
- Commands: `fm -C=.claude/worktrees/plan3-p1 test packages/workshop/tests/test_workshop_p1_soundness.py packages/extensions/pytest/tests/test_pytest_c4_reads.py` (exit 0), `fm -C=.claude/worktrees/plan3-p1 test tests/test_seed_pins.py` (exit 0), `fm -C=.claude/worktrees/plan3-p1 check` (exit 0).
- Contracts checked: Ground-truth contracts 1, 2, and 7 intact (`livery.workshop` keeps zero extension/tool hardcodes via `.toolenv/receipts/*.json` alias discovery and `ci.test-items` query; `test_workshop_vocabulary.py` passes).
- Verdict: ready to merge.

### Phase P2: Input-driven CI leg planning, honest `proved/trees` stamping, `base_proved`, `if-changed`, and red-leg/attribution integrity

**Deliverables:**
- `packages/extensions/astro/src/livery/extensions/astro/extension.toml`:
  - Reuse step-level `platform-independent = true` (already declared on `main` for `lint.doclinks`, `lint.docrefs`, `format.rumdl`, `lint.rumdl`, `lint.typos`, and built-ins) and add `platform-independent = true` on `lint.astro-links`.
- `packages/workshop/src/livery/workshop/_graph.py`, `_legs.py`:
  - Retire hardcoded `notes-only` and `docs-only` tiers (`workshop-proved` #3, `workshop-ci` #2, Revised Decision 3): compute affected gated units and affected recorded test items directly from changed paths against the step registry and base read-sets; set `skip_check = True` only when 0 gated units and 0 test items are affected; set `skip_docs` from `[ci.jobs.pull-request.docs.inputs]`; narrow `check` to `runners[0]` (1 shard) only when every affected unit is `platform-independent = true` (step) or `platform-neutral = true` (package).
  - Read bytes and treat non-UTF-8 files outside packages as unexplained (non-platform-neutral full check) instead of raising `UnicodeDecodeError` (`workshop-proved` #9).
- `packages/workshop/src/livery/workshop/_ci_tasks.py`, `_proved.py`, `_degrade.py`:
  - Fix `_stamp_green_tree()`: carry an unrun leg onto `proved/trees` only when the merge base's git tree is already proved and non-degraded for that leg in `proved/trees`; never add degraded runners' unrun legs to `stamped.legs` (record them in `degraded` only, using exact `runner_of_leg(leg)` matching instead of `startswith(f"check-{runner}-")`); make `_tree_proved_for_legs()` and `base_proved()` treat degraded legs as unproved.
  - Drop the single-green-unit-row fallback from `base_proved()` (`workshop-proved` #4): `base_proved()` vouches for a base from non-degraded `proved/trees` coverage across every expected leg alone.
- `packages/workshop/src/livery/workshop/_triggers.py`, `_metrics.py`, `_ci_tasks.py`:
  - Fix `if-changed` (`workshop-ci` #1): skip rows matching the current run id in `last_verdict_sha()`; have `ci.metrics.record` write `"unfinished"` when sibling jobs are still running or the job list is empty, and `"red"` when its own job's entries failed.
- `packages/workshop/src/livery/workshop/_quality.py`, `_phases.py`, `_fold.py`, `packages/extensions/clang-tidy/src/livery/extensions/clang/tidy/_steps.py`:
  - Spool and upload leg proved observations even when a check leg fails (`workshop-proved` #5), and let `_fold.py` flush completed shards' observations so red verdicts and flaky retries work on sharded platforms.
  - Derive each package's `test.pytest` unit verdict from that package's actual item/suite results rather than marking every package in the batch red (`workshop-proved` #8).
  - When a running unit declares `after = [...]` (e.g. `lint.clang-tidy` after `build.configure`), re-run proved prerequisite units in the same package when required outputs are missing, and support an explicit `"skipped"` unit verdict so a step that judged nothing never records `"green"` (`workshop-steps` #3).

**Acceptance:**
- [x] `fm test packages/workshop packages/extensions/docs packages/extensions/mkdocstrings packages/extensions/clang-tidy packages/extensions/workflow` exits 0 with regression tests proving: a pure `notes/` PR has 0 affected units (`skip_check=True, skip_docs=True`); a `docs/ethos.md` PR runs 1 leg for `lint.doclinks`/`lint.docrefs`; a PR editing a doc read by a test runs that test; a non-UTF-8 root file does not crash `classify_pr_changes`/`plan_legs`; a skipped or platform-neutral PR on an unproved/red base stamps only legs that ran; degraded legs never appear in `stamped.legs` and fail `base_proved`; `base_proved` returns `False` when only unit rows exist without a `proved/trees` stamp; `fm ci.rerun` of a red scheduled job is due again (`entry_due` ignores current run id and unfinished runs); a red check leg persists its red row through the fold; one failing package in a multi-package `test.pytest` call marks only that package red; a skipped `after=` downstream step does not record `"green"`.
- [x] `fm check` exits 0.

**Audit (2026-12-18):**
- Commands: `fm -C=.claude/worktrees/plan3-p2 test packages/workshop/tests/test_workshop_c7_shards.py packages/workshop/tests/test_workshop_proved_decide.py packages/workshop/tests/test_workshop_ci_narrowing.py packages/workshop/tests/test_workshop_p2_soundness.py` (exit 0), `fm -C=.claude/worktrees/plan3-p2 test packages/extensions/docs packages/extensions/mkdocstrings packages/extensions/clang-tidy packages/extensions/workflow packages/extensions/coverage packages/extensions/pytest packages/extensions/python` (exit 0), `fm -C=.claude/worktrees/plan3-p2 check` (exit 0).
- Contracts checked: Ground-truth contracts 3 and 7 intact (hardcoded `notes-only` and `docs-only` tiers retired; input-driven `no-check` / `platform-neutral` / `full` classification and `[ci.jobs.pull-request.docs.inputs]` `skip_docs`; honest `proved/trees` stamping with exact `runner_of_leg` matching; `base_proved` requires non-degraded `proved/trees`; `if-changed` skips own run id and marks incomplete siblings `unfinished`; red-leg spooling, per-package verdict attribution, and `after=` prerequisite un-skipping verified; `test_workshop_vocabulary.py` passes).
- Verdict: ready to merge.

### Phase P3: Pytest observer read-set soundness and unified directory digest

**Deliverables:**
- `packages/workshop/src/livery/workshop/_proved.py`:
  - Fix `unrecorded_fallback_fingerprint()` (`workshop-proved` #7, `pytest-python` #3): replace `.lstrip("./")` with `.removeprefix("./")` so tracked dotfiles (`.coveragerc`, `.github/workflows/*.yml`, etc.) are retained, and apply `_is_ignored_dir_entry` only to untracked entries so tracked paths like `packages/extensions/scikit-build-core/src/livery/extensions/scikit/build/core/**` are never dropped.
  - Export one canonical `dir_listing_digest(root, directory, *, tracked=...)` function in `livery.workshop._proved` that drops only untracked/ephemeral entries (never tracked `build`/`dist`/`site`/`node_modules` directories).
- `packages/extensions/pytest/src/livery/extensions/pytest/_observer.py`, `_runner.py`:
  - Call `livery.workshop._proved.dir_listing_digest` directly in `_observer.py` instead of maintaining a second `_dir_digest` implementation (`pytest-python` #11).
  - Count completed `proc-*.json` traces against `alive-*.flag` files (`pytest-python` #2): any spawned child that wrote an `alive` flag and left no `proc-` trace (e.g. terminated server fixture) marks `unrecorded = True`.
  - Detect `os.fork()` via `os.register_at_fork` / audit hook (writing a `forked.flag` in `out_dir`) so forked children ending via `os._exit()` mark `unrecorded = True` instead of silently losing reads (`pytest-python` #2).
  - Stop dropping tracked first-party paths matching `_cache` or `.coverage*` (such as `http_cache/` or `.coveragerc.jinja`) from recorded read-sets (`pytest-python` #3).
  - Record `(st_size, st_mtime_ns)` at first open inside the audit hook and mark `unrecorded = True` if either differs when the parent hashes the file (`pytest-python` #4).
  - Resolve third-party distributions per imported module file path (under `site-packages`) rather than subtracting `first_party_roots` top-level names, so shared PEP 420 namespaces (like `livery.*`) pin installed third-party sibling packages accurately (`pytest-python` #5).
  - Capture missing-file existence probes under `root` (e.g. `os.stat`/`Path.exists`/`is_file` misses by pinning the probed parent directory listing or recording absent paths) so creating a previously absent config file invalidates the item (`pytest-python` #5).
  - Record `native_tool_versions` alongside `native_tools` using `toolroom.lock` versions so Phase P1's item-level `native_tools` comparison is populated on every observed run.

**Acceptance:**
- [x] `fm test packages/workshop packages/extensions/pytest packages/extensions/python` exits 0 with regression tests proving: `unrecorded_fallback_fingerprint` keeps `.coveragerc`, `.github/workflows/*.yml`, and `scikit/build/core/**`; `_observer` and `_proved` produce identical directory digests for `.`, `packages/tools-site`, and `scikit/`; a terminated child process and a forked child calling `os._exit()` both set `unrecorded=True`; tracked `http_cache/` and `.coveragerc.jinja` stay in recorded read-sets; modifying a read file mid-test sets `unrecorded=True`; a shared PEP 420 third-party distribution appears in `dists`; creating a file probed via `Path.exists()`/`is_file()` invalidates the item.
- [x] `fm check` exits 0.

**Audit (2026-12-18):**
- Commands: `fm -C=.claude/worktrees/plan3-p3 test packages/extensions/pytest packages/workshop/tests/test_workshop_proved.py packages/workshop/tests/test_workshop_p3_soundness.py packages/extensions/python` (exit 0), `fm -C=.claude/worktrees/plan3-p3 check` (exit 0 after rebasing onto `main`).
- Contracts checked: Ground-truth contracts 4 and 7 intact (`_observer.py` keeps zero top-level `livery.workshop` / `pathlib` / `importlib.metadata` imports; `dir_listing_digest` is the single canonical implementation shared by `_proved.py`, `_observer.py`, and `_runner.py`; `packages/extensions/pytest` coverage 99.6% locally with only Windows `not hasattr(os, "register_at_fork")` uncovered on macOS).
- Verdict: ready to merge.

### Phase P4: GitHub pagination, check-run deduplication, and merge-queue batch verification

**Deliverables:**
- `packages/forge/src/livery/forge/_github.py`:
  - Paginate `_GithubChecks.status()` across all pages (`per_page=100`) for both `/commits/{sha}/check-runs` and `/commits/{sha}/status`, raising if truncated (`forge-github` #1).
  - Deduplicate check runs in `_GithubChecks.status()` by newest check-run ID per check name so a passing re-run supersedes an earlier failed attempt of the same check (`#1705`).
  - Paginate the 6 remaining single-page GitHub reads (`forge-github` #3): `release.assets` / `download_asset` / `upload_asset` listing, `pr.reviews`, `pr.timeline`, `environments`, `secret_names`, and `rulesets` (walking wrapped list keys per page where applicable).
- `packages/extensions/queue/src/livery/extensions/queue/_engine.py`, `_batched.py`, `packages/forge/src/livery/forge/testing/_fake.py`:
  - Fix `_check_verdict()` (`queue` #1 and #11): never return `"green"` from `CombinedStatus(state="success")` alone before `required_context` (or every required protection context) exists and concluded `success` and every deciding workflow run for it is `completed`; return `_CheckVerdict("pending", f"waiting for {required_context}")` during the gap between `legs` and `check`/`gate`.
  - Judge red vs green from `required_context` / protection's `required_contexts`, reporting unrelated non-required workflow failures as notes instead of evicting as `"required check failed"`.
  - Add a regression test on `FakeForge` exercising the `legs`-only intermediate state on a batch tip (asserting `waiting`, never `merged`) and non-required workflow failure handling.

**Acceptance:**
- [x] `fm test packages/forge packages/extensions/queue packages/extensions/workflow` exits 0 with regression tests proving: a failing or pending 31st check run on page 2 yields `failure` / `pending` in `_GithubChecks.status()`; a newer green check run of the same name supersedes an older failed check run; a 31st release asset, 101st PR review/timeline event, 31st environment, 31st secret, and 31st ruleset are all returned without truncation; a batch tip listing only `legs: success` (before `check`/`gate` exist) returns `waiting` and does not merge; a failing non-required workflow beside a green `gate` does not evict as `"required check failed"`.
- [x] `fm check` exits 0.

**Audit (2026-12-18):**
- Commands: `fm -C=.claude/worktrees/plan3-p4 test packages/forge packages/extensions/queue packages/extensions/workflow` (exit 0), `fm -C=.claude/worktrees/plan3-p4 lint` (exit 0), `fm -C=.claude/worktrees/plan3-p4 typecheck` (exit 0), `fm -C=.claude/worktrees/plan3-p4 drift.check` (exit 0), and full `fm -C=.claude/worktrees/plan3-p4 check` (re-run after rebasing onto `main`).
- Contracts checked: `livery.forge` stays stdlib-only at module import time; `_GithubChecks.status()` and the six listing reads paginate at `per_page=100` and refuse truncated listings; `packages/forge/docs/quirks.md` records both GitHub quirks with deterministic reproductions (`test_github_p4_pagination.py`, `test_queue_p4_verdict.py`); `packages/forge` coverage 93.8% (floor 87.0%), `packages/extensions/queue` 95.3% (floor 95.0%), `packages/extensions/workflow` 86.3% (floor 85.0%).
- Verdict: ready to merge (combined with Phase P5).

### Phase P5: Coverage honesty (zero-hit files, testless packages, stale carried files, and main/batch records)

**Deliverables:**
- `packages/extensions/coverage/src/livery/extensions/coverage/_floors.py`, `_format.py`, `packages/extensions/pytest/src/livery/extensions/pytest/_coverage.py`:
  - Count every non-omitted `source` file in each Python/C++ package (`coverage` #1a, #1b; Decision 4A-1): enumerate `source` files on disk respecting `.coveragerc` `[run] omit`, compute coverable statement/branch counts for unreached files via `coverage.py`'s parser so they contribute `0 / N` to the package total and appear in `fm coverage.report`; report `0.0%` when `coverable > 0` and `covered == 0`, and print an explicit `(0 statements)` note when `coverable == 0`.
  - Enforce the inherited floor on Python/C++ packages with coverable `source` files even when no `tests/` directory exists unless `[coverage] required = false` is declared (`coverage` #1c; Decision 4B-1), and omit non-Python/non-C++ packages (e.g. Astro sites) cleanly from `figures()`.
  - Fix stale-only carried files (`coverage` #5; Decision 4C-1 with `ci.degrade` guard): when no kept reading matches `checkout_digest`, treat the edited file as uncovered (`0 / N`) and report it by name (pointing to `fm submit --every-runner` on narrowed PRs), EXCEPT when an active `fm ci.degrade` skipped the runner that supplied the carried reading, in which case keep the carried reading with an explicit printed warning so `ci.degrade` stays operational during runner outages.
  - Fix degraded-runner leg matching in `_union.py` to use exact `runner_of_leg(leg) in degraded_names` rather than `startswith(f"check-{runner}-")`.
- `packages/extensions/coverage/src/livery/extensions/coverage/_marks.py`, `_floors.py`:
  - Write ratchet marks only at merge/main (never on pull-request runs, `coverage` #4), keep one newest row per package so marks are never evicted past 400 packages and write one run's marks in a single put (`coverage` #2), and store marks unrounded (or rounded down) so `epsilon = 0` never fails on the same union (`coverage` #7).
- `packages/extensions/coverage/src/livery/extensions/coverage/_record.py`, `_union.py`, `_pages.py`, `packages/workshop/src/livery/workshop/_proved.py`:
  - Allow `put_record()` to accept `push` runs whose `run.ref` matches the queue branch target (`livery-queue/batch-*`) so batch measurements persist and promote (`coverage` #6).
  - Prune deleted test units from main's coverage record during promotion (`coverage` #3) and skip missing units when rendering coverage pages so `fm docs.publish` never fails on deleted test/source files under `queue`.
- Update the two old pinning tests in `packages/extensions/coverage/tests/test_coverage.py` and verify every package in this monorepo meets its floor cleanly under zero-hit accounting.

**Acceptance:**
- [x] `fm test packages/extensions/coverage packages/extensions/pytest packages/workshop` exits 0 with regression tests proving: an unimported 500-line module lowers a package's coverage below 100% and appears in `fm coverage.report`; a package whose tests hit 0 statements scores `0.0%`; a testless Python package with source files fails an inherited floor unless `required = false`; an edited file with only a stale carried reading fails by name on a normal PR (and warns while staying carried when that runner is actively degraded via `LIVERY_SKIP_RUNNERS`); PR runs never mutate shared ratchet marks; 450 packages under auto-ratchet retain every package's mark in one put; `epsilon = 0` with `2/3` statements passes consistently across runs; `put_record` accepts a `livery-queue/batch-*` push run; promoting after deleting a test file removes its row from main's coverage record and `docs.publish` succeeds.
- [x] `fm check` exits 0 across the entire workspace under zero-hit coverage accounting.

**Audit (2026-12-18):**
- Commands: `fm -C=.claude/worktrees/plan3-p5 test packages/extensions/coverage packages/extensions/pytest` (exit 0), `fm -C=.claude/worktrees/plan3-p5 test packages/extensions/coverage/tests/test_coverage_p5_honesty.py packages/workshop/tests/test_workshop_proved_trees.py` (exit 0), `fm -C=.claude/worktrees/plan3-p5 lint` (exit 0), `fm -C=.claude/worktrees/plan3-p5 typecheck` (exit 0), `fm -C=.claude/worktrees/plan3-p5 layering` (exit 0), `fm -C=.claude/worktrees/plan3-p5 drift.check` (exit 0), and full `fm -C=.claude/worktrees/plan3-p5 check` (re-run after rebasing onto `main`).
- Contracts checked: Ground-truth contracts 6 and 7 intact (`livery.extensions.coverage` keeps zero dependency on `coverage` or `livery.extensions.pytest`, invoking `Arcs.unreached` through `coverage.measurers`; `_proved.py` `_resolve_valid_rows_lookup` and `sweep_proved` check `workshop.toml` rather than `pyproject.toml` so deleted test units prune on promotion; `packages/extensions/coverage` coverage 99.7% locally with zero uncovered changed lines, `packages/extensions/pytest` 99.7%).
- Verdict: ready to merge (combined with Phase P4).

## Temporary, replaced by

| Scaffold | Replaced by | Target |
| --- | --- | --- |
| None | All changes replace unsound paths directly with no compatibility shims | N/A |

## Decision record

- **2026-12-18, Willem (Decision 1, Plan 3 scope = 1A):** Include the tightly-coupled medium-severity soundness fixes from `workshop-proved` (#5 red-leg spool, #8 per-package verdict attribution, #9 binary-file crash), `workshop-steps` (#3 `after=` skipped-as-green), `pytest-python` (#3, #4, #5, #11 observer gaps and unified directory digest), `forge-github` (#3 remaining single-page truncations and `#1705` check-run dedup), `queue` (#11 non-required workflow eviction), and `coverage` (#2 to #7 marks/batch/stale-row integrity) alongside the 13 remaining `REVIEW.md` gate items (skipping `PP1`, owned by `notes/20261218-pytest-plugins-extraction-plan.md`).
- **2026-12-18, Willem (Decision 2, `toolroom.lock` and provider closures = 2A):** Keep tool invalidation surgical: non-item steps key on `record.tools`, their extension's `[toolroom] requires`, and the workspace dependency closure of `record.extension`'s provider plus `record.extensions`; `test.pytest` includes `toolroom.lock` in its unit key to wake item-level selection and compares recorded `native_tools` versions against `toolroom.lock` (plus `toolroom.lock` in `unrecorded_fallback_fingerprint`).
- **2026-12-18, Willem (Decision 3, input-driven CI narrowing and stamping):** Retire hardcoded `notes-only` and `docs-only` tiers completely. Work out required checks from the affected files via registered gated step inputs and recorded item read-sets (starting `check` iff >= 1 unit/item is affected; starting `docs` from `[ci.jobs.pull-request.docs.inputs]`; narrowing to `runners[0]` only when every affected unit is `platform-neutral = true` by step or package). Fix `README.md`/`CHANGELOG.md` in `BASE_RULES`, carry unrun legs onto `proved/trees` only from a proved non-degraded merge base, and never add degraded legs to `stamped.legs`.
- **2026-12-18, Willem (Decision 4, coverage honesty = 4A-1, 4B-1, 4C-1 with `ci.degrade` guard):** Count every non-omitted `source` file in Python/C++ packages (0/N when unimported, 0.0% when 0 covered, explicit `(0 statements)` when coverable is 0), enforce the inherited floor on testless Python/C++ packages unless `[coverage] required = false`, and refuse stale-only carried files by name on normal runs while preserving carried readings with a printed warning for runners actively skipped by `fm ci.degrade`.

## Open

None.
