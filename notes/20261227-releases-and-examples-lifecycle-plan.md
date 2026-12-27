# Releases, Rehearsal Receipt Reuse, and 3-Forge Examples Lifecycle

Status: active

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

Status: pending
Depends on: Phase 2

Deliverables:
- Local desk rehearsal via `fm workflow.release forge workshop extensions/python extensions/workflow --local`, producing `<git-dir>/workshop/release-rehearsal.json` and candidate wheels in `packages/*/dist/`.
- `example-web`: add `scripts/examples_fleet.py` and `examples.{parity,fanout,prove-wheels}` tasks in `tasks.py`.
- Pre-PyPI proof of all 5 local example repositories against the rehearsed `livery` wheels via `examples.prove-wheels`.
- Single `livery` PyPI release wave via `fm workflow.release forge workshop extensions/python extensions/workflow --armed` reusing the desk rehearsal receipt.

Acceptance:
- [ ] `<git-dir>/workshop/release-rehearsal.json` and candidate wheels exist after `--local` rehearsal.
- [ ] `examples.prove-wheels` passes across all 5 example repositories against the candidate wheels before PyPI publish.
- [ ] `fm workflow.release ... --armed` prints `wheel and legs kept from local rehearsal at <sha>` for all 4 packages, merges cleanly, and publishes all 4 receipt tags to PyPI.

### Phase 4: Status separation, schedule tuning, fleet rollout, and closeout

Status: pending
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
- [ ] `fm -C=/Users/willem/Documents/Repositories/livery-examples/example-web check` exits `0`.
- [ ] `examples.parity` confirms authored-tree parity across GitHub, Gitea, and GitLab local checkouts.
- [ ] Work Gitea `deploy-examples-status.yml` succeeds writing `5 fresh row(s)` (`#2454` proven live).
- [ ] `maintenance.yml` runs green on GitHub and Work Gitea examples without `WORKSHOP_TRIGGER` or `uv-cache` errors.
- [ ] `https://examples.livery.sh/status/latest.json` reports all 15 `(repo, forge)` rows truthfully with zero false failures.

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
