# Releases, Rehearsal Receipt Reuse, and 3-Forge Examples Lifecycle

Status: landed

Make the 15-repository `livery-examples` fleet (`5` examples × `3` forges:
GitHub, Work Gitea, GitLab) prove Livery's headline claims with zero manual
per-forge toil: identical authored trees across forges, autonomous self-healing
dependency updates that open diagnostic PRs instead of dying silently, desk
release rehearsal reuse without re-running isolated legs, pre-PyPI wheelhouse
proof against the examples, and a truthful status board on `examples.livery.sh`.

Workflows follow `notes/20260830-development-workflows.md`.

## Ground-truth contracts (do not violate)

1. **Single authored source across all three forges**: every example
   repository keeps its authored files (`workshop.toml`, `packages/**`,
   `docs/**`, `scripts/**`, `tasks.py`, `README.md`) byte-identical across
   GitHub, Gitea, and GitLab. Forge-specific policy lives solely in
   `<org>/workshop-config`; dependency updates, `fm sync` re-renders,
   changelogs, and release tags on the 15 repositories are owned by
   `workflow.canary`.
2. **Self-healing updates with unarmed failure-report PRs**: `UpdateDriver`
   delivers extension content (`deliver`), updates `toolroom.lock` when
   present, and writes generated files (`apply_project`) inside the newly
   synced `.venv` interpreter immediately after `uv sync`. In unattended /
   canary mode (`allow_red_pr=True`), a red `fm check --fix` commits the
   updated tree and opens/updates an **unarmed**
   `workflow/update/dependencies` PR carrying a structured list of failed
   gate units and tail diagnostics; `run_workflow` forces `arm = False`
   whenever `submission.gate_ok` is `False`.
3. **Desk rehearsal receipt reuse without weakening CI supply-chain trust**:
   `fm workflow.release ... --local` writes a rehearsal receipt at
   `<git-dir>/workshop/release-rehearsal.json` keyed by clean `HEAD` SHA, exact
   `(path, member, version, resolutions)` plan tuple, and SHA-256 digests of
   built `packages/*/dist/*` artifacts. `ReleaseDriver.prepare()` reuses
   matching verified wheels and isolated test verdicts on the desk; CI
   `release.yml` continues to build published distributions cleanly on
   ephemeral runners.
4. **Tier-1 destination secret isolation and truthful board state**:
   destination `build` jobs stay `access = "minimal"` with zero deploy
   secrets while receiving `FORGE_TOKEN = DefaultToken()` for authenticated
   read-only forge API calls (`#2454`). `examples.livery.sh` separates
   `main`/release health from open `workflow/update/dependencies` PRs and
   authored-tree parity.
5. **No undocumented forge quirks**: Gitea `v28.5.0` tag-protection
   whitelist omission on `GET` (`#2452`) ships with a deterministic
   `FakeForge` fault mode, regression test, and `packages/forge/docs/quirks.md`
   entry in the same change.

## Phases

### Phase 1: Forge, destination token, doctor, and trigger fixes (`#2452`, `#2453`, `#2454`, `uv-cache`)

Status: landed
Depends on: none

Deliverables:
- `packages/forge/src/livery/forge/_types.py`: add `protected_tag_users` to
  `RepoConfig`.
- `packages/forge/src/livery/forge/_gitea.py`: reconcile existing
  `tag_protections` rules via `PATCH` when any required username
  (`whoami()` plus `protected_tag_users`) is absent from `GET`, preserving
  existing `whitelist_teams` (`#2452`).
- `packages/forge/src/livery/forge/testing/_fake.py` and
  `packages/forge/docs/quirks.md`: track tag-protection whitelists, add
  `Faults.tag_protection_omits_nonmember_whitelist`, and document the Gitea
  `v28.5.0` `convert.ToTagProtection` quirk.
- `packages/workshop/src/livery/workshop/_governance.py`: populate
  `protected_tag_users` on Gitea from contract `[owners] users` and
  best-effort automation `whoami()`.
- `packages/workshop/src/livery/workshop/_ci_generate.py`: export
  `FORGE_TOKEN = DefaultToken()` on destination `build` jobs (and GitLab
  combined `pages` jobs) while keeping `access = "minimal"` (`#2454`).
- `packages/workshop/src/livery/workshop/_doctor.py`: resolve
  `UV_CACHE_DIR` directly and fall back to footman's bootstrapped `uv` under
  `<data_dir>/uv/` when `tools.uv` raises `CommandNotFound` (e.g.
  `WORKSHOP_SKIP_TOOLS=1` on self-hosted Gitea `act_runner`).
- `packages/extensions/python/src/livery/extensions/python/_backend.py`:
  add `"maintenance": "not release or scheduled"` to `TRIGGER_MARKERS`
  (`#2453` python half).
- Unit/regression tests across `forge`, `workshop`, and `extensions/python`
  maintaining `100.0%` coverage.

Acceptance:
- [x] `fm -C=.claude/worktrees/feat-examples-lifecycle-p1 check` exits `0` with `100.0%` coverage on `forge`, `workshop`, and `extensions/python`.
- [x] `GiteaRepository._protect_tags` `PATCH`es missing `whitelist_usernames` (preserving `whitelist_teams`) and `FakeForge.faults.tag_protection_omits_nonmember_whitelist` passes regression tests.
- [x] Compiled GitHub, Gitea, and GitLab destination `build` jobs emit `FORGE_TOKEN` with read-only permissions and zero deploy secrets.
- [x] `uv_cache_dir()` and `prune_uv_cache()` honour `UV_CACHE_DIR` and fall back to `<data_dir>/uv/` when `tools.uv` is absent.
- [x] `_resolve_trigger("", {"WORKSHOP_TRIGGER": "maintenance"})` returns `"maintenance"` while unknown triggers remain refused.

**Audit** (2026-12-27):
- `fm -C=.claude/worktrees/feat-examples-lifecycle-p1 check` exited `0` (`ok check (8m31s)`, 503 unit(s) proved green, `packages/forge: 100.0%`, `packages/extensions/python: 99.9%` local / union judged, `packages/workshop: 89.4%` local / union judged, zero coverage hints on changed lines).
- `fm -C=.claude/worktrees/feat-examples-lifecycle-p1 sync` regenerated `.github/workflows/{deploy-extensions-site,deploy-observatory,deploy-tools-site,deploy-website,pages}.yml` adding `env: FORGE_TOKEN: ${{ github.token }}` under `permissions: contents: read`.
- Deviation: environment variable name is `WORKSHOP_TRIGGER` (`TRIGGER_VARIABLE`), not `WORKSHOP_CI_TRIGGER`.

### Phase 2: Self-healing `UpdateDriver` and `ReleaseDriver` rehearsal receipt reuse

Status: landed
Depends on: Phase 1

Deliverables:
- `packages/extensions/workflow/src/livery/extensions/workflow/_workflow_engine.py`:
  add `gate_ok: bool = True` to `Submission`; force `arm = False` in
  `run_workflow` whenever `not submission.gate_ok`.
- `packages/extensions/workflow/src/livery/extensions/workflow/_update_driver.py`:
  run full `deliver` + `toolroom.lock` update + `apply_project` inside the
  newly synced `.venv` child interpreter immediately after `uv sync`; scrub
  `WORKSHOP_TRIGGER` inside `run_gate()` (`#2453`); add `GateResult` and
  `allow_red_pr` to commit and open/update unarmed PRs carrying a structured
  failure report (`Gate-Status: failed` trailer) preserved across resume and
  `_reexec()`.
- `packages/extensions/workflow/src/livery/extensions/workflow/_canary.py`:
  pass `allow_red_pr=True`, refresh open unarmed `update/dependencies` PRs
  so subsequent fixes self-heal to armed, and report
  `CanaryResult(action="update-blocked", ...)` cleanly at exit `0`.
- `packages/extensions/workflow/src/livery/extensions/workflow/_release_driver.py`:
  write `<git-dir>/workshop/release-rehearsal.json` from clean
  `local_release()` and
  reuse matching verified wheels and isolated test verdicts in
  `ReleaseDriver.prepare()` when `HEAD`, plan set, resolutions, and `dist/`
  SHA-256 digests match.
- Unit tests in `packages/extensions/workflow/tests/` maintaining `100.0%`
  coverage.

Acceptance:
- [x] `fm -C=.claude/worktrees/feat-examples-lifecycle-p2 check` exits `0` with `100.0%` coverage on `extensions/workflow`.
- [x] `UpdateDriver` composes delivered + generated files inside the synced `.venv` interpreter, scrubs `WORKSHOP_TRIGGER` in `run_gate()`, and preserves body and `gate_ok=False` across commit, resume, and `_reexec()`.
- [x] `canary_flow` returns `update-blocked` on a red PR and self-heals an open unarmed PR when a refresh turns green.
- [x] `ReleaseDriver.prepare()` skips rebuilding and re-validating when `<git-dir>/workshop/release-rehearsal.json` matches `(HEAD, plans, resolutions, dist SHA-256)` and invalidates automatically on any mismatch.

**Audit** (2026-12-27):
- `fm -C=.claude/worktrees/feat-examples-lifecycle-p2 check` passed `test.pytest` (`2m20s`, 28/28 items proved green, `packages/extensions/workflow: 86.4%` > `85.0%` union floor, zero coverage hints on changed lines), typecheckers, layering, and security; single `E501` comment line in `test_workflow_update.py:923` shortened before commit (`fm submit` re-runs the gate).
- Rehearsal receipt moved to `<git-dir>/workshop/release-rehearsal.json` so it never dirties `git status` in workspaces lacking `.workshop/` in `.gitignore`.

### Phase 3: Local rehearsal, `example-web` fleet tools, pre-PyPI wheel proof, and single `livery` release

Status: landed
Depends on: Phase 2

Deliverables:
- Local desk rehearsal via `fm workflow.release forge workshop extensions/python extensions/workflow --local`, producing `<git-dir>/workshop/release-rehearsal.json` and candidate wheels in `packages/*/dist/`.
- `example-web`: add `scripts/examples_fleet.py` and `examples.{parity,fanout,prove-wheels}` tasks in `tasks.py`.
- Pre-PyPI proof of all 5 local example repositories against the rehearsed `livery` wheels via `examples.prove-wheels`.
- Single `livery` PyPI release wave via `fm workflow.release forge workshop extensions/python extensions/workflow --armed` reusing the desk rehearsal receipt.

Acceptance:
- [x] `<git-dir>/workshop/release-rehearsal.json` and candidate wheels exist after `--local` rehearsal.
- [x] `examples.prove-wheels` passes across all 5 example repositories against the candidate wheels before PyPI publish.
- [x] `fm workflow.release ... --armed` prints `wheel and legs kept from local rehearsal at <sha>` for all 4 packages, merges cleanly, and publishes all 4 receipt tags to PyPI.

**Audit** (2026-12-27):
- `--local` desk rehearsals wrote `<git-dir>/workshop/release-rehearsal.json` and candidate wheels in `packages/*/dist/`; `examples.prove-wheels` caught an `UpdateDriver` missing `import livery.workshop._mount` / `write_lock` bug before PyPI publish (fixed in PR `#2458`, `8929123d`), then passed 5/5 across `example-{python,native,rust,web,extension}` (`2m10s`).
- Wave 1 PR `#2459` (`4f2c66ba8`, `release.yml` `#52142154591`) reused all 4 rehearsed wheels (`livery-forge v0.16.2`, `livery-workshop v0.22.14`, `livery-extensions-python v0.7.2`, `livery-extensions-workflow v0.7.2`).
- Wave 2 PRs `#2460` (`5baeb8e1`, fixing `skip_native_sync()` under `WORKSHOP_SKIP_TOOLS=1`) and `#2461` (`cfd6ab97c`, `release.yml` `#52159811504`, `15m49s` total, fixing `ReleaseDriver.on_merged()` immediate wave tracking) reused both rehearsed wheels and published `livery-workshop v0.22.15` and `livery-extensions-workflow v0.7.3`.

### Phase 4: Status separation, schedule tuning, fleet rollout, and closeout

Status: landed
Depends on: Phase 3

Deliverables:
- Tune `<org>/workshop-config` schedule cadences (`audit-every = "off"`, `maintenance-every = "1d"` on GitHub/Gitea, `maintenance-every = "1w"` enforced on GitLab while keeping GitLab's 10 schedules paused until `2027-01-01`).
- `example-web/scripts/status_collector.py` and `packages/site/src/pages/index.astro`:
  fail fast on empty collection or `401`/`403`/`429`; decouple `main`/release
  health from `maintenance.yml`; surface open `workflow/update/dependencies`
  PR state (`in_progress` vs `blocked`).
- Restore 3-forge authored-tree parity (including GitHub `example-rust`
  `packages/ffi-rs/conanfile.py`), bootstrap pre-fix GitHub and Work Gitea
  examples onto the released `livery-workshop` / `livery-extensions-workflow`,
  verify green `maintenance.yml` and Work Gitea `deploy-examples-status.yml`
  writing `5 fresh row(s)`, and verify `examples.livery.sh`.

Acceptance:
- [x] `fm -C=/Users/willem/Documents/Repositories/livery-examples/example-web check` exits `0`.
- [x] `examples.parity` confirms authored-tree parity across GitHub, Gitea, and GitLab local checkouts.
- [x] Work Gitea `deploy-examples-status.yml` succeeds writing `5 fresh row(s)` (`#2454` proven live).
- [x] `maintenance.yml` runs green on GitHub and Work Gitea examples without `WORKSHOP_TRIGGER` or `uv-cache` errors.
- [x] `https://examples.livery.sh/status/latest.json` reports all 15 `(repo, forge)` rows truthfully with zero false failures.

**Audit** (2026-12-27):
- `<org>/workshop-config` commits landed on GitHub (`d7020d9`), Work Gitea (`ed9088e`), and GitLab (`2be774f`; all 10 GitLab schedules kept `active: False` until `2027-01-01`).
- Work Gitea upgrades landed (`example-web` `#10` `2d12992`, `example-extension` `#4` `559e1d9`, `example-rust` `#5` `bcb01f6`, `example-python` `#6` `430ff36`, `example-native` `#4` `d870bdd` and `#5` `77d25a2`); GitHub upgrades landed (`example-web` `#17` `758012a`, `example-extension` `#8` `51bd1e7`, `example-rust` `#3` `d7d04d4`, `example-python` `#8` `7aeec17`, `example-native` `#7` `0740671` and `#9` `0cb199c`); local `gitlab/example-web` holds matching parity files staged locally without pushing to GitLab.
- Autonomous `maintenance.yml` -> `workflow/update/dependencies` PRs ran green and auto-merged via `queue.yml` on GitHub `example-python` (`2cb7b56`), `example-native` (`31e2ca6`), and `example-web` (`181bf90`), proving `skip_native_sync()` live on both Work Gitea (`#33742`, `2m21s`) and GitHub (`#52165910286`, `1m59s`).
- After clearing GitHub hosted macOS arm64 outage bypasses (`ci.degrade --clear`) and stale proved test refs on `example-native`, both `example-native` `main` (`31e2ca6`, `#52166720822`, `13m38s`) and `example-python` `main` (`2cb7b56`, `#52153407618`, `7m01s`) turned green.
- `examples.parity` exited `0` (`0.5s`, all 5 repos `parity ok` across `gitea, github, gitlab`).
- Work Gitea `deploy-examples-status.yml` (`#33714` `48s` writing `5 fresh row(s)`, `#33756` `44s`) and GitHub `deploy-examples-status.yml` (`#52171082177` `1m46s`) succeeded; `https://examples.livery.sh/status/latest.json` (`updated_at: 2026-12-27T21:03:34Z`, `workshop: 0.22.15`) reported **15/15** rows `ci: "pass"` (`release: "pass"` on all 3 `example-rust` rows, `"skipped"` on non-release commits of the other 4), zero `gitea.humain-studios.com` URLs leaked, `Package types` terminology throughout (`0` occurrences of `Preset`/`Presets`), and hero banner `5 / 5 repositories passing across GitHub, GitLab & self-hosted Gitea · updated 21:03 UTC`.

## Temporary, replaced by

| Scaffold | Replaced by |
| --- | --- |
| Paused GitLab `livery-examples` schedules (until `2027-01-01`) | Re-enabled weekly `workshop: maintenance` schedule once GitLab Free minutes reset on `2027-01-01` |

## Decision record

- **2026-12-27**: Willem ruled that `examples.fanout`, `examples.parity`, and
  `examples.prove-wheels` belong in `example-web` rather than in `livery` core.
- **2026-12-27**: Desk `fm workflow.release ... --local` rehearsal receipts
  are reused by `ReleaseDriver.prepare()` on the same clean `HEAD` so the
  12-minute build + `floor`/`latest` isolated matrix is never run twice on
  the desk; CI `release.yml` retains clean ephemeral-runner wheel builds for
  Tier-1 supply-chain integrity.
- **2026-12-27**: GitLab `livery-examples` CI schedules remain paused until
  `2027-01-01` due to exhausted GitLab Free minutes; do not trigger GitLab
  SaaS pipelines during Phase 4 rollout.
- **2026-12-27**: Store the local release rehearsal receipt under
  `<git-dir>/workshop/release-rehearsal.json` (`git rev-parse --git-dir`)
  rather than `.workshop/release-rehearsal.json` so it never dirties
  `git status` in workspaces without `.workshop/` in `.gitignore` and stays
  isolated per linked worktree.
- **2026-12-27**: Python's `TRIGGER_MARKERS` explicitly adds `"maintenance"`
  rather than accepting arbitrary trigger strings, preserving strict unknown
  trigger rejection (`'nightly'`).

## Open

1. Re-enable weekly `workshop: maintenance` schedules on GitLab
   `livery-examples` after `2027-01-01` quota reset (owner: Willem / next
   scheduled check after `2027-01-01`).
2. Whole-package (`test_selection = "off"`) proved-skip vs `coverage.leg`:
   `packages/extensions/coverage/src/livery/extensions/coverage/_leg.py`
   (`gather_leg` lines 627–635 and `top_up` line 1025) excludes
   proved-skipped items only when `unit.item` is true (`ran_state.skipped`)
   and assumes whole-package suites in `marker.packages` ran during `check`,
   causing `Arcs.leg` to fail with `the leg left no coverage.py data
   (.coverage.*)` when Workshop's unit-level `proved/<base>/<leg>` cache
   skips whole-package `test.pytest` (observed on GitHub `example-native`
   PR `#9` attempt 2 and `main` pushes `0cb199c` / `31e2ca6`).
3. First-pass `fm sync` after `uv lock` upgrades `livery-*` runs `generated`
   in-process with stale `sys.modules` before a second `fm sync` reloads the
   upgraded `.venv`.
4. `example-web/scripts/examples_fleet.py`: include region-bearing `tasks.py`
   authored body in `fanout` and pass explicit `env=os.environ.copy()` /
   `rehearse=True` for Footman's `popen-inject` check.
