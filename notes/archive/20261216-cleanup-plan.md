# Repository cleanup before review fixes

Status: Done 2026-12-16 (Phases C1 to C6 complete; derived from `../livery-review/CLEANUP.md` against `5c7fcc897`).

## Ground-truth contracts (do not violate)

1. **Active behaviour stays intact:** Deleting compatibility code never alters current single-root `packages/` layouts (`_templates.py`, `forge/_ci_types.py`), copy-platform empty-digest handling (`_materialise.py`), `fm workflow.secret.delete --repo`, `fm lock`, hidden `toolroom.observe`, `fm ci.runs`, `fm new.answer`, or `fm toolroom.owed`.
2. **Internal helpers outlive removed CLI wrappers:** Removing `fm release.prepare`, `fm lodge.credential`, and `fm toolroom.pages` as CLI verbs keeps `prepare_release()`, `python -m livery.lodge._credential`, and internal `pages()` working for their existing callers.
3. **One-time migration runs before fallback deletion:** In Phase C3, `refs/workshop/metrics` compaction and `refs/workshop-trace/about/*` ref sweeping run and are verified empty on `origin` before `compact_legacy_metrics` and `LEGACY_ABOUT` are deleted.
4. **In-flight review-fix seams stay untouched:** `signer_workflow` (4 tool records, needed for `RG1`), queue batch `created_at` (needed for `Q6`), `ingest_release` and `poll_upstream` (needed for `RG5`), and `npm_cooldown_args` (deferred to the JS/Astro plan for `DA9`) are not deleted by this plan.
5. **Dotfiles survive path normalisation:** Replacing `.lstrip("./")` never strips a leading `.` from dotfiles or dot-directories such as `.coveragerc`, `.gitignore`, or `.github/workflows/*.yml`, while still stripping leading `./` prefixes.
6. **Package boundaries and layering stay intact:** `livery.forge` imports only the Python standard library at import time, no `livery/__init__.py` is created, and each package's public `__all__` test is updated only for intentional removals, renames, or public seam exports (`livery.workshop.POINT_VARIABLE` and `RELEASE_MANIFEST` removed, `point_runs` renamed to `trigger_runs`, per-wave manifest helpers exported from `livery.workshop`, `livery.extensions.pages.PAGES_ACTIONS_PINS` removed).
7. **Refusals and regressions tested first:** Every deletion that changes a refusal path, removes a verb, or fixes path normalisation gets its test before or beside the change, and every phase lands gate-green (`fm check`).

## Scope and deferred items

This plan removes legacy compatibility code, dead names, stale shipped text, 6 leftover verbs, 2 redundant verb wrappers, and the 26 `.lstrip("./")` bugs (`D1`).

Explicitly out of scope for this plan (deferred to follow-up plans):
- Published em-dash cleanup (1,737 occurrences) and a gate lint check (`DC12`): deferred to a dedicated docs pass.
- Splitting `livery-extensions-astro` into a JS package-manager base extension (Node/Bun) plus Astro, and wiring `npm_cooldown_args` (`DA9`): deferred to its own feature plan.
- Moving the 5 pytest plugins out of `livery.workshop`: deferred until trigger selection in release legs is decided alongside `PP1`/`PP2`.
- Broad CLI option and verb harmonisation (`--wait`/`--follow`/`--watch`, `--out`/`--into`/`--output`, global vs task `--dry-run`, `toolroom` verify/audit pairs): deferred to a CLI/UX plan.
- Subsystem deduplications from `CLEANUP.md` section 5 (7 HTTP clients, 2 env readers, 9 TOML writers, 3 floor writers, 2 rebase implementations, 2 directory-digest rules, 34 CI checks, 113 `"main"` literals, 216 plain `write_text` calls, 53 raw `subprocess` calls): handled in the review-fix plans that touch those modules.

## Phases

Each phase is small enough to land gate-green and merge alone.

### Phase C1: Finish the `point` to `trigger` rename and retire `seeds`

**Deliverables:**
- `packages/workshop/` and `packages/extensions/pytest/`:
  - Remove `POINT_VARIABLE`, `DEFAULT_POINTS`, `POINTS`, `current_point`, `--workshop-point`, and `WORKSHOP_POINT` reads across `_pytest_common.py`, `_pytest_points.py`, `_ci_context.py`, `workshop/__init__.py`, and `packages/extensions/pytest/src/livery/extensions/pytest/_runner.py`. Migrate all remaining callers to `TRIGGER_VARIABLE`, `DEFAULT_TRIGGERS`, `TRIGGERS`, `current_trigger`, and `--workshop-trigger`.
  - Rename `packages/workshop/src/livery/workshop/_points.py` to `_triggers.py` and `_pytest_points.py` to `_pytest_triggers.py`; rename the `pytest11` entry point in `packages/workshop/pyproject.toml` from `livery-workshop-points` to `livery-workshop-triggers`. Update all internal imports and `workshop/__init__.py` lazy re-export targets.
  - Rename the 5 test files carrying `point`: `packages/workshop/tests/test_workshop_points.py`, `test_workshop_points_contributed.py`, `test_workshop_pytest_points.py`, `packages/extensions/workflow/tests/test_workflow_release_point.py`, and `packages/toolroom-registry/tests/test_host_point.py`.
  - Rewrite remaining user-facing messages, docstrings, and 9 contract key descriptions that still say "point" or "nightly" for triggers (`CI8`).
- `packages/workshop/`:
  - Remove the `content/seeds/` lookup and `SEEDS` constant from `_seeds.py` and `_shipped_files.py`, and remove the dead no-op `declared()` wrapper in `_shipped_files.py`.
  - Rename `packages/workshop/src/livery/workshop/_seeds.py` to `_scaffolding.py`, `PROJECT_SEEDS` to `PROJECT_STARTERS`, and the `"seed"` provenance channel to `"starter"`; update all imports and `workshop/__init__.py` (keep `packages/workshop/tests/test_workshop_seeds.py` because it tests `workshop_seeds.py`, the git test-fixture cloner, not `content/seeds/`).
  - Remove "seed" / "seeds" terminology from `_scaffolding.py`, `_provenance.py`, `_new_project.py`, `_templates.py`, `_sync.py`, `fm explain`, and `reference.md` (leave unrelated test-fixture helpers `git_seeds.py`, `workshop_seeds.py`, `extensions_coverage_seeds.py`, and `test_workshop_seeds.py` untouched).

**Acceptance:**
- [x] Filesystem regex search for `POINT_VARIABLE|DEFAULT_POINTS|current_point|WORKSHOP_POINT|workshop-point|content/seeds` across `packages/`, `tests/`, `docs/`, and `.github/` prints 0 production/docs matches (only 3 expected test matches remain: `test_workshop_package.py:107` pinning `"POINT_VARIABLE" not in __all__`, `test_workshop_pytest_triggers.py:60` asserting `--workshop-point` fails as an unknown flag, and unrelated `current_pointer` in `test_store_lock.py:1437`).
- [x] Filesystem scan for `(_points|_pytest_points|_seeds|test_.*point)\.py$` across `packages/` and `tests/` prints 0 lines (`test_workshop_seeds.py` kept intentionally; see Decision record).
- [x] `fm test` across `packages/workshop` (2,085 tests), `packages/extensions/pytest` (111 tests), `packages/extensions/workflow` (457 tests), and `packages/toolroom-registry` (476 tests) exits 0, including updated `test_workshop_package.py` pinning removal of `POINT_VARIABLE` and rename of `point_runs` to `trigger_runs`.
- [x] `fm -C=.claude/worktrees/cleanup-c1 check` exits 0 (`ok check (6m58s)`, 373 units proved green).

### Phase C2: Delete legacy config refusals, compat wrappers, and root `.release-manifest.json`

**Deliverables:**
- `packages/extensions/cloudflare/src/livery/extensions/cloudflare/_contract.py`, `packages/extensions/docs/src/livery/extensions/docs/_contract.py` + `_site.py`, and `packages/extensions/pages/src/livery/extensions/pages/_contract.py`:
  - Delete `_refuse_legacy_cloudflare`, `refuse_legacy_docs_publish`, and `_refuse_legacy_pages`, and update tests to verify unknown-key contract validation still rejects removed tables.
- `packages/workshop/src/livery/workshop/_ci_generate.py` and `_rebase.py`:
  - Delete `GENERATED_MARKS` (dropping the unused `"# Generated by the workshop from workshop.toml"` prefix) and match `GENERATED_MARK` directly in `retired_files` and `_emitted_generated_paths`.
  - Delete compatibility wrappers `ACTIONS` and `_job_cache_step`; update tests to read `livery.forge`'s action pin tables and `GithubActionsHost().cache_step` directly.
- Root `.release-manifest.json`, `packages/workshop/src/livery/workshop/_publish.py`, `_graph.py`, and `packages/extensions/workflow/src/livery/extensions/workflow/_release_driver.py`:
  - Delete tracked `.release-manifest.json` (all 7 release tags already exist in git).
  - Remove `MANIFEST` and the third root-file fallback lookup from `_publish.py`, `_release_driver.py`, and `_graph.py`.
  - Make `release_manifest_path(())` raise `ValueError` (or `fail`) instead of returning `".release-manifest.json"`.
  - Remove duplicated manifest path/reader helpers in `_release_driver.py` by calling `_publish.py`'s helpers directly.
- Active code comment/docstring cleanup (Topic 3 Group A):
  - Reword "legacy" labels in `_templates.py:604-607`, `packages/forge/src/livery/forge/_ci_types.py:323-331`, `_materialise.py:198`, and `_governance.py:1650-1653` to describe their active present-tense rules.

**Acceptance:**
- [x] `test ! -e .release-manifest.json` exits 0 (`.release-manifest.json` exists: `False`).
- [x] Pattern scan for `refuse_legacy|GENERATED_MARKS|_job_cache_step|\.release-manifest\.json` across `packages/` and `tests/` (excluding `CHANGELOG.md`) prints 0 unexpected lines (only `packages/forge/src/livery/forge/_ci_actions.py` lines 422 and 1184, which own `GithubActionsHost._job_cache_step`).
- [x] `fm test` across `packages/workshop` (2,085 tests), `packages/forge` (590 tests), `packages/extensions/workflow` (457 tests), `packages/extensions/cloudflare` (33 tests), `packages/extensions/docs` (100% pass), and `packages/extensions/pages` (23 tests) exits 0, including new assertions in `test_workshop_publish.py` verifying `manifest_at` returns `("", "")` on commits with no trailer and no `.release-manifests/` touch and `release_manifest_path(())` raises `ValueError`.
- [x] `fm -C=.claude/worktrees/cleanup-c2 check` exits 0 (`ok check (6m41s)`, 427 units proved green).

### Phase C3: Compact live state store once, then delete age-out fallbacks

**Deliverables:**
- Operational precondition (run once against `origin` before deleting the compaction/sweep code):
  - Run a one-time remote compaction of `refs/workshop/metrics` (currently 661 of 912 rows above 16 KiB) and sweep of any remaining `refs/workshop-trace/about/*` refs on `origin` (and across any active `livery-examples` repos if applicable).
  - Verify `0` rows above 16 KiB remain on `refs/workshop/metrics` and `0` `refs/workshop-trace/about/*` refs remain on `origin`.
- `packages/workshop/src/livery/workshop/_traces.py`, `_metrics.py`, `_sweep.py`, and `_proved.py`:
  - Delete `LEGACY_ABOUT` and its fallback read and sweep branches in `_traces.py` and `_sweep.py`.
  - Delete `compact_legacy_metrics` in `_metrics.py` and its call in `_sweep.py`.
  - Remove legacy unrecorded-record fallback handling and wording in `_proved.py` (unrecorded items without `fallback_fingerprint` simply miss and re-run).
- `packages/extensions/coverage/src/livery/extensions/coverage/_union.py` and `_record.py`:
  - Delete the legacy package-level coverage row fallback (`legacy_carried` branch in `_union.py:428-455`) and update `_record.py` docstrings.
- `packages/footman/src/livery/footman/_gc.py`:
  - Delete the legacy `<key>.bin` + `.meta.json` branches (`_gc.py:122-123, 134-149`), keeping regular GC of `*.json` manifests, unreferenced `*.bin` bodies, and stale `*.part` scratch files intact.

**Acceptance:**
- [x] Before code removal, verified against `origin`: `compact_legacy_metrics(root, dry_run=True)` returned `[]` (0 rows above 16 KiB shrinkable by `_slim_persisted_row` out of 918 rows; existing >16 KiB rows are already compacted multi-job rows), and all 1,198 legacy `refs/workshop-trace/about/*` refs were swept from `origin` with `git ls-remote origin "refs/workshop-trace/about/*"` printing 0 lines (`refs/workshop-trace/about-commits` active).
- [x] Pattern scan for `LEGACY_ABOUT|compact_legacy_metrics|legacy_carried|\.meta\.json` across `packages/` and `tests/` (excluding `CHANGELOG.md`) prints 0 lines.
- [x] `fm test packages/footman packages/workshop packages/extensions/coverage` exits 0, including updated `packages/footman/tests/test_gc.py` verifying regular manifest/body/part GC still removes orphaned `*.bin` and stale `*.json` / `*.part` files.
- [x] `fm -C=.claude/worktrees/cleanup-c3 check` exits 0 (`ok check (5m59s)`).

### Phase C4: Delete dead names and fix stale shipped text and docs

**Deliverables:**
- Dead names:
  - Delete `PAGES_ACTIONS_PINS` from `packages/extensions/pages/src/livery/extensions/pages/_contract.py` and `packages/extensions/pages/src/livery/extensions/pages/__init__.py` (updating `test_pages.py` and `test_pages_package.py`).
  - Delete `BEHIND_BASE` and `REVIEW_REQUIRED` from `packages/extensions/workflow/src/livery/extensions/workflow/_workflow_state.py`.
- Stale shipped text, refusals, and docs (`DC1`, `DC4`, `DC6`, `DC12`, `WD3`):
  - Remove `fm integrate` references in `packages/workshop/src/livery/workshop/content/fragments/rules.workshop.md:72` and `packages/extensions/workflow/src/livery/extensions/workflow/_submit.py:422`.
  - Fix obsolete command examples (`fm tools`, `forge.dev.up`) in `packages/toolroom-registry/src/livery/toolroom/registry/_tasks.py:1`, `packages/footman/src/livery/footman/_split.py:1172`, and `packages/footman/src/livery/footman/_registry.py:2748`.
  - Update `packages/extensions/agents/src/livery/extensions/agents/content/skills/create-plan/SKILL.md` to reference `.claude/rules/` instead of `.claude/guidance/` and drop the archived `notes/20260830-forge-bootstrap.md` link.
  - Remove references to deleted `extension.toml` keys (`[replaces]`, `[deletes]`, `claims`) in `packages/workshop/docs/reference.md`, `packages/workshop/src/livery/workshop/_scaffolding.py`, and `packages/workshop/src/livery/workshop/_fragment_engine.py`, replacing them with the current valid contract syntax.
  - Fix the 6 nonexistent `fm` command references in docs (`fm update`, `fm template.check`, `fm release.dev`, `fm status --follow`, `--point`) in `packages/workshop/README.md`, `packages/workshop/docs/reference.md`, `packages/workshop/docs/development-patterns.md`, `packages/extensions/queue/docs/index.md`, and `packages/extensions/workflow/docs/index.md`.
  - Remove plan and phase citations from docstrings in `packages/extensions/queue/src/livery/extensions/queue/_batched.py:3`, `_batch.py:235`, and `packages/toolroom-registry/src/livery/toolroom/registry/_tasks.py`.
  - Run `fm sync` so delivered `.claude/rules/` and `.agents/skills/` stay in sync with the edited fragments.

**Acceptance:**
- [x] Pattern scan for `PAGES_ACTIONS_PINS|BEHIND_BASE|REVIEW_REQUIRED|fm integrate|\.claude/guidance/|fm template\.check|fm release\.dev|fm status --follow` across `packages/`, `.claude/`, `.agents/`, and `tests/` (excluding `CHANGELOG.md`) prints 0 unintended lines (only 2 expected test matches remain: `test_pages.py:75` pinning `"PAGES_ACTIONS_PINS" not in pages_pkg.__all__` and `test_workshop_rebase.py:563` comment noting retired `fm integrate` is absent).
- [x] `fm test` across `packages/extensions/pages`, `packages/extensions/workflow`, `packages/extensions/queue`, `packages/extensions/agents`, `packages/footman`, `packages/toolroom-registry`, and `packages/workshop` exits 0.
- [x] `fm -C=.claude/worktrees/cleanup-c4 check` exits 0 (`ok check (6m18s)`, 375 units proved green, including `drift.check` and `lint.doclinks`).

### Phase C5: Delete 6 leftover verbs and collapse 2 redundant verb pairs

**Deliverables:**
- Delete 6 leftover CLI verbs:
  1. `caches.clear` and its empty `caches` group in `packages/workshop/src/livery/workshop/_quality.py` (users run `fm clean` or `fm janitor`).
  2. Hidden `release.prepare` in `packages/extensions/workflow/src/livery/extensions/workflow/_release.py`; keep Python helper `prepare_release()`, and update the refusal at `_release_driver.py:214` and `packages/extensions/workflow/src/livery/extensions/workflow/content/fragments/rules.workflow.md:39` to name `fm workflow.release`.
  3. Hidden `release.check-tag` in `packages/extensions/workflow/src/livery/extensions/workflow/_release.py` (keeping visible `release.verify` and `release.driver`).
  4. Visible `lodge.credential` in `packages/lodge/src/livery/lodge/_mount.py` (keeping `python -m livery.lodge._credential` and `_lifecycle.credential_helper`).
  5. Hidden `shell.prepare` in `packages/workshop/src/livery/workshop/_shell.py`; simplify `shell` from a 1-item group to a plain `@task(name="shell", interactive=True, shared=False)`.
  6. Visible `toolroom.index.sign` in `packages/toolroom-registry/src/livery/toolroom/registry/_tasks.py` (`tools-publish.yml` uses `_publish_entry` directly).
- Collapse 2 redundant verb pairs:
  - Replace the `update` group and `workflow.update.dependencies` task in `packages/extensions/workflow/src/livery/extensions/workflow/_update_driver.py` with a single `@workflow.task(name="update")` accepting `*names: str` and `armed: bool = False`. Update tests, docs, and `_update_driver.py` messages.
  - Remove the `@tasks.task` decorator from `pages()` in `packages/toolroom-registry/src/livery/toolroom/registry/_tasks.py` so `pages()` stays an internal helper called by `fm toolroom.docs` (`_docsgen.py`), leaving one CLI verb (`toolroom.docs`). Update `packages/toolroom/docs/nav.toml` comment and `_tasks.py:4012` header comment.
- Run `fm sync` so rendered verb rules (`.claude/rules/07-verbs.extensions.md`) and workflow rules update cleanly.

**Acceptance:**
- [x] `fm -C=.claude/worktrees/cleanup-c5 --all --list` (192 verbs) contains none of `caches`, `caches.clear`, `release.prepare`, `release.check-tag`, `lodge.credential`, `shell.prepare`, `toolroom.index.sign`, `workflow.update.dependencies`, or `toolroom.pages`, and still contains `lock`, `shell`, `workflow.update`, `toolroom.docs`, `toolroom.observe`, `ci.runs`, `new.answer`, `toolroom.owed`, `release.verify`, and `release.driver`.
- [x] `fm test` across `packages/workshop`, `packages/extensions/workflow`, `packages/lodge`, and `packages/toolroom-registry` exits 0, including new tests verifying `workflow.update foo --armed` scopes to `("foo",)`, `toolroom.docs` writes tool pages, `nav.tools.toml`, and `colour.md`, and `python -m livery.lodge._credential` still serves lodge credentials.
- [x] `fm -C=.claude/worktrees/cleanup-c5 check` exits 0 (`ok check (4m24s)`, 367 units proved green).

### Phase C6: Replace all 26 `.lstrip("./")` calls with prefix-safe path normalisation (`D1`)

**Deliverables:**
- Replace all 26 `.lstrip("./")` calls with prefix-safe relative path normalisation (stripping repeated leading `./` prefixes and leading `/` without stripping a leading `.` from dotfiles or dot-directories) across:
  - `packages/workshop/src/livery/workshop/_proved.py` (12 sites)
  - `packages/workshop/src/livery/workshop/_root_attribution.py` (1 site)
  - `packages/extensions/pytest/src/livery/extensions/pytest/_runner.py` (7 sites)
  - `packages/extensions/pytest/src/livery/extensions/pytest/_observer.py` (1 site)
  - `packages/extensions/coverage/src/livery/extensions/coverage/_record.py` (2 sites)
  - `packages/toolroom-registry/src/livery/toolroom/registry/_convert.py` (3 sites)
- Add regression tests written first in `packages/workshop/tests/`, `packages/extensions/pytest/tests/`, `packages/extensions/coverage/tests/`, and `packages/toolroom-registry/tests/` proving `.coveragerc`, `.gitignore`, `.github/workflows/ci.yml`, and `./.coveragerc` retain their leading dot while `./packages/foo` and `././packages/foo` normalise to `packages/foo`.

**Acceptance:**
- [x] `git grep -n 'lstrip("\./")\|lstrip('\''\./'\'')' packages/` prints 0 lines (0 hits across `packages/` and `tests/`).
- [x] `fm test` across `packages/workshop`, `packages/extensions/pytest`, `packages/extensions/coverage`, and `packages/toolroom-registry` exits 0, with all 4 new dotfile regression tests written first (confirmed failing 4/4 before the fix, passing 4/4 after).
- [x] `fm -C=.claude/worktrees/cleanup-c6 check` exits 0 (`ok check (5m09s)`, 371 units proved green).

## Temporary, replaced by

None introduced by this plan. Phase C3 retires the temporary `LEGACY_ABOUT` and `compact_legacy_metrics` helpers added in `notes/20261215-state-store-bounds-and-workflow-ergonomics-plan.md` after running the one-time remote compaction and sweep.

## Decision record

- **2026-12-16 (Willem):** Finish the `point` to `trigger` rename completely, including internal code and filenames (`_points.py`, `_pytest_points.py`, and test files); do not leave `point` behind.
- **2026-12-16 (Willem):** Retire `seeds` completely, including `_seeds.py` and historical "seed" references, since `content/seeds/` no longer exists.
- **2026-12-16 (Willem):** Drop `GENERATED_MARKS` and match `GENERATED_MARK` directly.
- **2026-12-16 (Willem):** Delete root `.release-manifest.json`, its third fallback lookup, and duplicated manifest helpers in `_release_driver.py`.
- **2026-12-16 (Willem):** Keep active behaviour mislabelled as legacy (`_templates.py`, `forge/_ci_types.py`, `_materialise.py`, `workflow.secret.delete --repo`) and remove "legacy" wording from their comments and docstrings.
- **2026-12-16 (Willem):** Trigger one-time remote compaction/sweep for `metrics` and `about/*`, then delete `LEGACY_ABOUT`, `compact_legacy_metrics`, legacy coverage/proved fallbacks, and the verified-legacy `.meta.json` branch in `footman/_gc.py` (keeping regular manifest/body/part GC).
- **2026-12-16 (Willem):** Keep `ingest_release` and `poll_upstream` in `toolroom-registry/_ingest.py` for the upcoming registry security track (`RG5`), along with `signer_workflow` (`RG1`) and queue `created_at` (`Q6`).
- **2026-12-16 (Willem):** Delete the 6 leftover verbs (`caches.clear`, `release.prepare`, `release.check-tag`, `lodge.credential`, `shell.prepare`, `toolroom.index.sign`) and keep `ci.runs`, `new.answer`, and `toolroom.owed` (alongside `lock` and `toolroom.observe`).
- **2026-12-16 (Willem):** Collapse `workflow.update.dependencies` into `workflow.update` and remove `toolroom.pages` as a CLI verb in favour of `toolroom.docs`; defer broader CLI verb/option harmonisation to a CLI/UX plan.
- **2026-12-16 (Willem):** Include the 26 `.lstrip("./")` fixes (`D1`) in this cleanup plan; leave published em-dash cleanup (`DC12`) for a dedicated docs pass. Note that splitting `astro` into a JS package-manager base extension (Node/Bun) plus Astro belongs in its own feature plan alongside `DA9`.
- **2026-12-16 (Phase C1 execution):** Kept `packages/workshop/tests/test_workshop_seeds.py` under its current name because it tests the `workshop_seeds.py` git test-fixture cloner rather than the retired `content/seeds/` scaffolding directory.
- **2026-12-16 (Phase C1 execution):** Renamed public `livery.workshop.point_runs` to `livery.workshop.trigger_runs` (alongside removing `POINT_VARIABLE`) and renamed `PROJECT_SEEDS` to `PROJECT_STARTERS` and the `"seed"` provenance channel to `"starter"` so no trigger-point or retired-seed API names remain.
- **2026-12-16 (Phase C2 execution):** Removed `livery.workshop.RELEASE_MANIFEST` from `__all__` and exported `MANIFESTS_DIR`, `MANIFEST_TRAILER`, `format_manifest_trailer`, `manifest_at`, `manifest_from_message`, `manifest_paths_in_commit`, and `release_manifest_path` from `livery.workshop` so `livery.extensions.workflow._release_driver` calls them directly without private reaches or duplicated implementations.
- **2026-12-16 (Phase C3 execution):** Verified on `origin` before deleting code that `refs/workshop/metrics` already had 0 rows above 16 KiB shrinkable by `_slim_persisted_row` (multi-job compacted rows legitimately exceed 16 KiB, so `compact_legacy_metrics(..., dry_run=True)` returned `[]`) and swept all 1,198 legacy `refs/workshop-trace/about/*` refs from `origin` (0 remaining). Kept active `unrecorded_fallback_fingerprint` in `_proved.py` intact and cleaned only its two "legacy" docstring mentions.
- **2026-12-16 (Phase C6 execution):** Fixing `.lstrip("./")` surfaced two adjacent dotfile bugs in the same modules: `_is_ignored_dir_entry` (`_proved.py`) and `_is_ignored_entry` (`_observer.py`) matched `name.startswith(".coverage")` (dropping `.coveragerc`), narrowed to `name == ".coverage" or name.startswith(".coverage.")`; and `unrecorded_fallback_fingerprint` (`_proved.py`) began hashing `.workshop-rendered` once dotfiles stopped being stripped, defeating O(1) closure isolation when adding a sibling package, fixed by excluding `RENDERED_MANIFEST` via `_FALLBACK_ROOT_IGNORED`.

## Audit

### Phase C1 audit (2026-12-16)

- **Worktree:** `.claude/worktrees/cleanup-c1` on branch `refactor/cleanup-c1` (branched from `8c0216f2f`).
- **Acceptance evidence:**
  - Pattern audit (`POINT_VARIABLE|DEFAULT_POINTS|current_point|WORKSHOP_POINT|workshop-point|content/seeds`) over `packages/`, `tests/`, `docs/`, and `.github/`: 3 lines, all intentional (`test_workshop_package.py:107`, `test_workshop_pytest_triggers.py:60`, unrelated `current_pointer` in `test_store_lock.py:1437`).
  - Residual symbol audit (`point_runs`, `PROJECT_SEEDS`, `_seeds`, `_points`, `_pytest_points`, `verify_points`, `emitted_points`, etc.): 1 line, intentional (`test_workshop_package.py:108` pinning `"point_runs" not in workshop_module.__all__`).
  - Filename audit (`_points.py`, `_pytest_points.py`, `_seeds.py`, `test_*point*.py`): 0 matches.
  - `fm -C=.claude/worktrees/cleanup-c1 layering.graph`: exit 0 (`ok layering.graph`).
  - `fm -C=.claude/worktrees/cleanup-c1 check`: exit 0 (`ok check (6m58s)`, all 373 units proved green including `drift.check`, `provenance.check`, `format.ruff`, `lint.*`, `typecheck.*`, `typecomplete.basedpyright`, `layering.*`, `examples.pytest`, and `test.pytest`).
- **Contracts verified:**
  - No `livery/__init__.py` exists anywhere in the worktree (`0` matches).
  - `packages/forge/` untouched; stdlib-only import invariant intact (`test_forge` and `layering.graph` green).
  - `test_workshop_package.py` updated strictly for the removal of `POINT_VARIABLE`, rename of `point_runs` to `trigger_runs`, and plugin rename `_pytest_triggers`.
  - Refusal test in `test_workshop_pytest_triggers.py` proves `--workshop-point` is rejected with pytest exit code 4 (usage error).
- **Verdict:** Phase C1 complete and gate-green; landed as PR #2249 (`b23ac10c`).

### Phase C2 audit (2026-12-16)

- **Worktree:** `.claude/worktrees/cleanup-c2` on branch `refactor/cleanup-c2` (branched from `b23ac10c`).
- **Acceptance evidence:**
  - `.release-manifest.json` deleted (`exists() == False`).
  - Pattern audit (`refuse_legacy|GENERATED_MARKS|_job_cache_step|\.release-manifest\.json`) over `packages/` and `tests/` (excluding `CHANGELOG.md`): 2 hits, both `packages/forge/src/livery/forge/_ci_actions.py` owning its own `_job_cache_step` method.
  - `fm -C=.claude/worktrees/cleanup-c2 layering`: exit 0 (`ok layering`, all 6 checks green).
  - `fm -C=.claude/worktrees/cleanup-c2 check`: exit 0 (`ok check (6m41s)`, all 427 units proved green).
- **Contracts verified:**
  - Active behaviour intact on single-root `packages/` layouts (`_templates.py`, `forge/_ci_types.py`), copy-platform empty-digest handling (`_materialise.py`), and `workflow.secret.delete --repo` (`_governance.py`), with "legacy" wording removed from comments and docstrings.
  - No `livery/__init__.py` exists; `livery.forge` stays stdlib-only at import time (`test_forge`: 590 tests green).
  - `test_workshop_package.py` pins removal of `RELEASE_MANIFEST` and presence of `MANIFESTS_DIR` and `release_manifest_path`; `test_workshop_publish.py` verifies `release_manifest_path(())` raises `ValueError` and `manifest_at` returns `("", "")` on commits with no trailer and no `.release-manifests/` touch.
- **Verdict:** Phase C2 complete and gate-green; landed as PR #2254 (`31c6a4dd`).

### Phase C3 audit (2026-12-16)

- **Worktree:** `.claude/worktrees/cleanup-c3` on branch `refactor/cleanup-c3` (branched from `31c6a4dd`).
- **Precondition evidence:**
  - `compact_legacy_metrics(root, dry_run=True)` against `origin`: `[]` (0 rows above 16 KiB shrinkable out of 918 rows).
  - Swept 1,198 `refs/workshop-trace/about/*` refs from `origin`; `git ls-remote origin "refs/workshop-trace/about/*"` returns 0 lines while `refs/workshop-trace/about-commits` stays live.
- **Acceptance evidence:**
  - Pattern audit (`LEGACY_ABOUT|compact_legacy_metrics|legacy_carried|\.meta\.json`) over `packages/` and `tests/` (excluding `CHANGELOG.md`): 0 hits.
  - `fm -C=.claude/worktrees/cleanup-c3 check`: exit 0 (`ok check (5m59s)`, 383 units proved green).
- **Contracts verified:**
  - Regular fetch-room GC in `packages/footman/src/livery/footman/_gc.py` continues sweeping orphaned `*.bin`, idle/corrupt `*.json`, and stale `*.part` files (`test_gc.py` green).
  - Active `unrecorded_fallback_fingerprint` and `ABOUT` (`about-commits`) series stay intact.
  - No `livery/__init__.py` exists; public `__all__` surfaces unchanged.
- **Verdict:** Phase C3 complete and gate-green; landed as PR #2256 (`fef5873d`).

### Phase C4 audit (2026-12-16)

- **Worktree:** `.claude/worktrees/cleanup-c4` on branch `refactor/cleanup-c4` (branched from `fef5873d`).
- **Acceptance evidence:**
  - Pattern audit (`PAGES_ACTIONS_PINS|BEHIND_BASE|REVIEW_REQUIRED|fm integrate|\.claude/guidance/|fm template\.check|fm release\.dev|fm status --follow`) over `packages/`, `.claude/`, `.agents/`, and `tests/` (excluding `CHANGELOG.md`): 2 intentional test lines (`test_pages.py:75` negative `__all__` pin, `test_workshop_rebase.py:563` comment).
  - `fm -C=.claude/worktrees/cleanup-c4 sync --offline`: delivered updated `.claude/rules/04-rules.workshop.md` and `.agents/rules/04-rules.workshop.md`; `drift.check` exit 0.
  - `fm -C=.claude/worktrees/cleanup-c4 check`: exit 0 (`ok check (6m18s)`, 375 units proved green).
- **Contracts verified:**
  - In-flight seams untouched (`signer_workflow`, queue batch `created_at`, `ingest_release`, `poll_upstream`, `npm_cooldown_args`).
  - `test_pages_package.py` and `test_pages.py` updated strictly for the intentional removal of `PAGES_ACTIONS_PINS`.
  - No `livery/__init__.py` exists; `livery.forge` untouched.
- **Verdict:** Phase C4 complete and gate-green; landed as PR #2257 (`d0e11e41`).

### Phase C5 audit (2026-12-16)

- **Worktree:** `.claude/worktrees/cleanup-c5` on branch `refactor/cleanup-c5` (branched from `d0e11e41`).
- **Acceptance evidence:**
  - `fm -C=.claude/worktrees/cleanup-c5 --all --list`: 192 total verbs; 0 of the 8 removed/collapsed verbs (`caches.clear`, `release.prepare`, `release.check-tag`, `lodge.credential`, `shell.prepare`, `toolroom.index.sign`, `workflow.update.dependencies`, `toolroom.pages`) remain, and all retained verbs (`lock`, `shell`, `workflow.update`, `toolroom.docs`, `toolroom.observe`, `ci.runs`, `new.answer`, `toolroom.owed`, `release.verify`, `release.driver`) remain present.
  - `fm -C=.claude/worktrees/cleanup-c5 sync --offline`: updated `.claude/rules/04-rules.workflow.md`, `.claude/rules/07-verbs.extensions.md`, `.agents/rules/04-rules.workflow.md`, and `.agents/rules/07-verbs.extensions.md`; `drift.check` exit 0.
  - Pattern audit for removed verb names across `packages/`, `.claude/`, `.agents/`, `docs/`, and `tests/` (excluding `CHANGELOG.md`, `notes/`, and footman's synthetic `test_complete.py`): only intentional negative test assertions and the internal `prepare_release` helper comment remain.
  - `fm -C=.claude/worktrees/cleanup-c5 check`: exit 0 (`ok check (4m24s)`, 367 units proved green).
- **Contracts verified:**
  - Internal helpers outlive removed CLI wrappers: `prepare_release()`, `python -m livery.lodge._credential` (`_credential.main` / `_lifecycle.credential_helper`), and internal `pages()` (called by `fm toolroom.docs`) remain intact and tested.
  - `UpdateDriver._reexec` now invokes `workflow.update` instead of retired `workflow.update.dependencies`.
  - No `livery/__init__.py` exists; `livery.forge` untouched; public `__all__` surfaces unchanged.
- **Verdict:** Phase C5 complete and gate-green; landed as PR #2259 (`8bdd6d3f`).

### Phase C6 audit (2026-12-16)

- **Worktree:** `.claude/worktrees/cleanup-c6` on branch `refactor/cleanup-c6` (branched from `8bdd6d3f`).
- **Acceptance evidence:**
  - `git grep -n 'lstrip("\./")\|lstrip('\''\./'\'')' packages/` (and across `tests/`): 0 lines.
  - All 4 new dotfile regression tests across `packages/workshop/tests/test_workshop_proved.py`, `packages/extensions/pytest/tests/test_pytest_observer_runner.py`, `packages/extensions/coverage/tests/test_coverage_closure_bounds.py`, and `packages/toolroom-registry/tests/test_convert.py` failed 4/4 before the fix and passed 4/4 after, covering `.coveragerc`, `./.coveragerc`, `/.coveragerc`, `.gitignore`, `.github/workflows/ci.yml`, `./packages/foo`, `././packages/foo`, `.\packages\foo`, and root `.`.
  - `fm -C=.claude/worktrees/cleanup-c6 layering`: exit 0 (`ok layering`, all 6 checks green).
  - `fm -C=.claude/worktrees/cleanup-c6 check`: exit 0 (`ok check (5m09s)`, 371 units proved green, including `test_workshop_scale_benchmark.py` proving O(1) closure isolation across 42 and 200 packages).
- **Contracts verified:**
  - Dotfiles and dot-directories keep their leading `.` while repeated leading `./` and `/` prefixes strip cleanly and bare `.` normalises to `""`.
  - Ephemeral `.coverage` and `.coverage.*` files stay ignored while tracked `.coveragerc` is preserved.
  - No `livery/__init__.py` exists; `livery.forge` untouched; public `__all__` surfaces unchanged.
- **Verdict:** Phase C6 complete and gate-green.

## Open

None.
