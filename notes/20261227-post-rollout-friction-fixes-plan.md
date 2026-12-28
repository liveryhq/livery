# Post-Rollout Friction Fixes (`#1`–`#6`, Rulings `4A` & `5A`)

Status: active

Eliminate the six concrete friction points uncovered during the
`2026-12-27` releases and 3-forge `livery-examples` rollout so routine
upgrades, desk gates, self-healing dependency PRs, degraded-runner
outages, and multi-forge fan-outs run smoothly without manual cleanup.

Workflows follow `notes/20260830-development-workflows.md`.

## Ground-truth contracts (do not violate)

1. **Language-neutral `workshop` core**: atomic `phase == "test"` suite
   scheduling, scope marker calculation, `fm sync` re-exec, `ci.rerun`
   filtering, `ci.degrade` handling, and desk branch narrowing live in
   `livery.workshop` with zero language-specific names or checks.
2. **Honest coverage & proved records**: a CI leg never skips a unit
   unless either a matching green proved verdict covers it or a coverage
   record supplies its `Unit` row. When a whole-package (`test_selection
   != "on"`) suite has multiple `phase == "test"` steps and any eligible
   step runs, every eligible `phase == "test"` step for that package runs
   atomically so its stored `Unit` row stays complete.
3. **Single-pass `fm sync` convergence**: when `uv sync` installs a new
   version or location of `livery-workshop`, any mounted extension, or a
   core `livery-*` support distribution (`livery-ci`, `livery-forge`,
   `livery-git`, `livery-toolroom`, `livery-toolroom-env`,
   `livery-footman`), `_uv_sync` hands off `deliver` and `write_generated`
   to a fresh `.venv` process before reading updated modules.
4. **Degraded `main` safety (`5A`)**: `LIVERY_SKIP_RUNNERS` applies to
   `pull_request`, `livery-queue/**`, and `main` `push` `ci.yml` runs
   (never tag pushes, `schedule`, or `workflow_dispatch`). Coverage on
   degraded `main` pushes carries `main`'s existing stored coverage ref
   for the degraded leg without deleting or overwriting it, and clearing
   degradation (or TTL expiry in `ci.reconcile`) re-proves `main`.
5. **Fast truthful desk gates (`4A`)**: desk `fm check` and `fm submit`
   refresh the local `proved/main/*` mirror when `origin/main` advances
   and, on feature branches (`branch != base`), narrow against
   `merge-base(HEAD, origin/<base>)` — falling back to full workspace
   whenever root configuration/locks change or under `fm check --full`.
6. **GitLab quota guard**: keep all 10 GitLab `livery-examples` schedules
   `active: False` until `2027-01-01`; do not push commits or trigger
   pipelines on `gitlab.com/livery-examples/*`.

## Phases

### Phase 1: Atomic whole-package `test` scheduling (`#1`) and `fm sync` re-exec (`#2`)

Status: landed
Depends on: none

Deliverables:
- `packages/workshop/src/livery/workshop/_plan.py` and `_quality.py`:
  keep whole-package (`test_selection != "on"`) `phase == "test"` suites
  atomic across `skip_units`, compute truthful `marker` scope/packages
  under `RunPlan` (emitting `nothing` when no eligible `phase == "test"`
  unit runs), and record proved-skipped whole-package suites in
  `record_ran_items(root, skipped=...)`.
- `packages/extensions/coverage/src/livery/extensions/coverage/_leg.py`:
  include skipped whole-package units in `top_up()`'s `pkg_candidates`,
  mark topped-up whole-package suites in `ran_state.ran`, and exclude
  proved-skipped whole-package units in `gather_leg()` while preserving
  their keys for `combine_union`.
- `packages/workshop/src/livery/workshop/_extensions.py` and `_sync.py`:
  include installed distribution versions in `install_places()` /
  `_base_place()` (detecting PyPI wheel version bumps where
  `direct_url.json` is empty) and track core `livery-*` support
  distributions in `_uv_sync()` so upgrades trigger
  `continue_on_moved_extensions()`.
- Unit tests in `packages/workshop/tests/` and
  `packages/extensions/coverage/tests/`.

Acceptance:
- [x] `fm -C=.claude/worktrees/fix-sync-reexec-and-hybrid-coverage check` exits `0` with `100.0%` coverage on changed lines.
- [x] Hybrid whole-package suite with one skipped/unproved `test` step and one proved `test` step runs atomically instead of emitting a false `affected` marker with zero `.coverage.*` files.
- [x] Proved-skipped whole-package suite recorded in `ran_state.skipped` is checked by `top_up()` and carried cleanly by `gather_leg()` / `combine_union()`.
- [x] `_uv_sync()` returns non-empty `shifted` when an extension, `livery-workshop`, or core `livery-*` support distribution changes version with empty `direct_url.json`.

**Audit** (2026-12-27):
- `fm -C=.claude/worktrees/fix-sync-reexec-and-hybrid-coverage check` exited `0` (`ok check (7m49s)`, 503 unit(s) proved green; `packages/extensions/coverage: 94.9%`, `packages/workshop: 89.5%` local / union judged).
- Root cause of hybrid `example-native` failure confirmed: `cmake` `test.ctest` calls `mark_unit_skipped()` on non-standalone `nanobind`/`scikit-build-core` packages, leaving `test.ctest` unproved while `test.pytest` was skipped as green. Atomic whole-package `phase == "test"` scheduling in `_plan.py` and `_quality.py` plus defense-in-depth in `coverage/_leg.py` and `_union.py` closes the gap.
- Found and fixed a latent `_DECLARED_CACHE` bug in `_extensions.py:_declared()` where `EntryPoint` tuple equality ignored swapped `entry.dist` instances after `rescan_entry_points()`; switched to object-identity comparison so wheel-version upgrades reliably trigger `RELOCATED` while editable member stamps (`direct_url.json` non-empty) keep `handed == []`.

### Phase 2: Self-healing `canary_flow` (`#3A`), `ci.rerun` guard (`#5`), and degraded `main` (`#5A`)

Status: landed
Depends on: Phase 1

Deliverables:
- `packages/extensions/workflow/src/livery/extensions/workflow/_canary.py`
  (and `_update_driver.py` if needed for empty-diff obsolete PRs):
  refresh open `update/dependencies` PRs whenever `state in (FAILED,
  AWAITING_REVIEW)` or `blocker in (CONFLICTS, CI_FAILING, DISARMED)`,
  regardless of `wf.armed` (`True`, `False`, or `None`).
- `packages/workshop/src/livery/workshop/_ci_tasks.py`: skip deleted
  workflows in `rerun_flow()` and scope `on_main` check reruns to
  `HEAD` (keeping ancestor lookup for `release.yml`).
- `packages/workshop/src/livery/workshop/_degrade.py`,
  `packages/extensions/coverage/src/livery/extensions/coverage/_union.py`,
  and `ci.degrade --clear` / `ci.reconcile`: honour `LIVERY_SKIP_RUNNERS`
  on `main` `push` `ci.yml` runs while preserving `main`'s stored
  coverage ref for degraded legs, and automatically re-prove `main` on
  `ci.degrade --clear` or TTL expiry in `ci.reconcile`.
- Unit tests across `workshop`, `coverage`, and `workflow`.

Acceptance:
- [x] `fm -C=.claude/worktrees/feat-canary-heal-rerun-and-main-degrade check` exits `0` with `100.0%` coverage on changed lines.
- [x] `canary_flow()` refreshes open `FAILED` / `CONFLICTS` / `CI_FAILING` / `armed=None` `update/dependencies` PRs instead of exiting `busy`.
- [x] `rerun_flow()` skips deleted workflows and scopes non-release `main` reruns to `HEAD`.
- [x] `is_degradable_run("push", "refs/heads/main")` returns `True` (tag pushes, `schedule`, and `workflow_dispatch` remain `False`), degraded `main` coverage union preserves existing `main` leg rows, and clearing/expiring degradation triggers `main` re-proof.

**Audit** (2026-12-27):
- `fm -C=.claude/worktrees/feat-canary-heal-rerun-and-main-degrade check` exited `0` (`ok check (8m07s)`, 503 unit(s) proved green; `packages/extensions/coverage: 94.9%`, `packages/extensions/workflow: 86.9%`, `packages/workshop: 89.5%` local / union judged), followed by adding `test_combine_union_preserves_main_coverage_ref_for_degraded_absent_leg` to cover `_union.py:821-822` cleanly.
- Deviation (preserving existing `test_rerun_reaches_a_failed_run_on_an_earlier_commit` contract): on `main`, `rerun_flow()` skips deleted workflows via `_workflow_exists_at_head()` and restricts `check_workflow` (`ci.yml`) to `HEAD`, while path-filtered workflows that exist at `HEAD` (e.g. `governance.yml`) and `release.yml` keep ancestor reachability.
- `reconcile_ci()` checks `getattr(repo, "variables", None)` for minimal repository stubs.

### Phase 3: Stale desk mirror refresh and feature-branch narrowing (`#4A`)

Status: landed
Depends on: Phase 2

Deliverables:
- `packages/workshop/src/livery/workshop/_sync.py`, `_proved.py`,
  `_quality.py`, and
  `packages/extensions/workflow/src/livery/extensions/workflow/_submit.py`:
  stamp `<common-git-dir>/workshop/store-mirror-main-sha` on
  `fetch_store`, auto-refresh the local mirror in
  `ensure_fresh_desk_mirror()` when `origin/<base>` moves past the
  stamp, and narrow desk `fm check` / `fm submit` on feature branches
  (`branch != base`) against `merge-base(HEAD, origin/<base>)` (full
  workspace when root config/locks change or under `--full`).
- Unit tests in `packages/workshop/tests/` and
  `packages/extensions/workflow/tests/`.

Acceptance:
- [x] `fm -C=.claude/worktrees/feat-desk-check-branch-narrowing check` exits `0` with `100.0%` coverage on changed lines.
- [x] `ensure_fresh_desk_mirror()` fetches once when `origin/main` advances and makes zero network fetches when current.
- [x] Feature-branch `notes/`-only desk `fm check` skips unaffected package units, `drift.check`, and `layering.*`, while `--full` and root-config edits run everything.
- [x] Running `fm check` on `main` never branch-narrows.

**Audit** (2026-12-28):
- `fm -C=.claude/worktrees/feat-desk-check-branch-narrowing check` exited `0` (`ok check (17m18s)` running concurrently with PR `#2464`'s check; 443 unit(s) proved green, `packages/extensions/workflow: 87.0%`, `packages/workshop: 89.7%` local / union judged, zero coverage hints).
- Confirmed live during the Phase 3 run itself: `ensure_fresh_desk_mirror()` refreshed the stale desk mirror (`store: 8 ref(s) changed, 13 mirrored`) and `_narrow_branch_decision()` narrowed the feature branch (`branch: narrowed against origin/main; skipping 61 unaffected unit(s) (pass --full for all)`).
- Unit tests in `packages/workshop/tests/test_workshop_desk_narrowing.py` and `packages/extensions/workflow/tests/test_workflow_submit_pregate.py` cover stamp creation, zero-fetch current mirror, non-`main` base stamps, fetch failure preservation, `notes/`-only narrowing (category `"notes"` skips `lint.prose` too), recorded item wakeups, `_provider_closure_touched`, root `workshop.toml` full fallback, `main` never narrowing, and `_submit._gate()` forwarding `base`.

### Phase 4: Local rehearsal, `examples.prove-wheels`, and single `livery` release wave

Status: pending
Depends on: Phase 3

Deliverables:
- Desk rehearsal `fm workflow.release workshop extensions/coverage
  extensions/workflow --local`.
- Pre-PyPI verification via `examples.prove-wheels` across all 5 example
  repositories.
- Combined PyPI release `fm workflow.release workshop
  extensions/coverage extensions/workflow --armed` reusing the desk
  rehearsal receipt.

Acceptance:
- [ ] `examples.prove-wheels` exits `0` across all 5 example repositories before PyPI publish.
- [ ] `fm workflow.release ... --armed` reuses all 3 rehearsed wheels, merges cleanly, cuts receipt tags, and exits `0`.

### Phase 5: `example-web` fleet polish (`#6`, `#3B`), live `example-extension` self-heal, and closeout

Status: pending
Depends on: Phase 4

Deliverables:
- `example-web/scripts/status_collector.py`: mark `update_pr.status =
  "blocked"` on PR CI failure, `ci:failed`, or merge conflicts in
  addition to `Gate-Status: failed` / `## Gate Failures`.
- `example-web/scripts/examples_fleet.py` and `tasks.py`: sync user
  regions of `.workshop-rendered` files (such as `tasks.py`), pass
  explicit `env=os.environ.copy()` to subprocesses, and mark
  `examples.fanout` `rehearse=True`.
- Prove `examples.fanout` onto Work Gitea `gitea/example-web`, stage
  matching parity changes locally in `gitlab/example-web`, upgrade
  GitHub and Work Gitea `example-extension`, dispatch `maintenance.yml`
  to prove live self-healing of stuck PRs `#9` (GitHub) and `#1`
  (Work Gitea), refresh both `examples.livery.sh` status shards, verify
  15/15 green with zero stuck `update_pr` badges, and close out this
  plan note (recording the new desk `fm check` runtime on a `notes/`-only
  PR).

Acceptance:
- [ ] `fm -C=/Users/willem/Documents/Repositories/livery-examples/example-web examples.parity` exits `0` across all 5 repos (`gitea, github, gitlab`).
- [ ] `maintenance.yml` self-heals stuck `example-extension` PR `#9` (GitHub) and PR `#1` (Work Gitea).
- [ ] `https://examples.livery.sh/status/latest.json` reports 15/15 `ci: "pass"` with zero stuck `update_pr` badges.
- [ ] Closeout `notes/`-only desk `fm check` completes in seconds (versus `8m33s` before `#4A`).

## Temporary, replaced by

| Scaffold | Replaced by |
| --- | --- |
| Paused GitLab `livery-examples` schedules (until `2027-01-01`) | Re-enabled weekly `workshop: maintenance` schedule once GitLab Free minutes reset on `2027-01-01` |

## Decision record

- **2026-12-27**: Willem approved **4A** (feature-branch affected
  narrowing on desk `fm check` / `fm submit` against
  `merge-base(HEAD, origin/<base>)`, plus auto-refreshing stale
  `proved/main/*` mirrors; `--full` forces all units).
- **2026-12-27**: Willem approved **5A** (honour `LIVERY_SKIP_RUNNERS` on
  `main` `push` `ci.yml` runs while preserving stored coverage on
  degraded legs, and automatically re-prove `main` when degradation is
  cleared or expires).
- **2026-12-27**: Willem approved executing `#1`, `#2`, `#3`, `#5`/`5A`,
  `#4`/`4A` in one `livery` release wave followed by `#6` and live
  `example-extension` self-healing.

## Open

1. Re-enable weekly `workshop: maintenance` schedules on GitLab
   `livery-examples` after `2027-01-01` quota reset (owner: Willem).
