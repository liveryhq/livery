# Fork pull request workflow: read-only CI gate and fork-aware submission

Status: Complete 2026-12-05 (Phase 1: PR #2018 ephemeral `check -> gate` artifact transport; Phase 2: PR #2021 read-only fork-PR mode; Phase 3: PR #2024 `Forge.fork_repo` and live Gitea 1.28 / GitLab CE 18.9 fork-PR CI conformance; Phase 4: PR #2027 `head_repo` on `PullRequests.open`/`find_by_head`, live Gitea 1.28 / GitLab CE 18.9 fork PR/MR creation and lookup, and fork-aware `fm submit`; Phase 5: `fm security.check` Gitea fork-PR guidance, read-only `check` job guard, and fork contributor documentation). Companion plan to `notes/20261205-admin-secret-isolation.md` (complete).

## The problem

Fork-based pull requests are the standard contribution model for open-source projects on GitHub, GitLab, and Gitea, and they are the only way to keep repository Actions secrets away from contributors on Gitea (which has no branch-scoped secrets). Today, fork PRs fail in livery repositories for two reasons:

1. **CI `check` and `gate` assume write access to `origin`'s state store.**
   - `check` runs with `writes=True` (`packages/workshop/src/livery/workshop/_points.py`) and pushes three things to `refs/livery/state/...` on `origin`: its ephemeral per-run leg ref (`RUNS`: `row.json` + `.workshop/leg/*.json` coverage parts), its profile trace (`TRACES`), and run metadata (`ABOUT`).
   - `gate` runs with `writes=True`, reads those per-run refs from `origin`, deletes them, and pushes persistent state (`verified` stamp, branch coverage record, `metrics` series).
   - On a fork PR on GitHub, Gitea, and GitLab, the workflow token is read-only against the upstream repository (and repository/environment secrets are withheld). Every state-store push fails with 403, breaking the gate before a verdict is produced.
2. **Local workflow CLI assumes same-repo branches.**
   - `fm submit` (`packages/workshop/src/livery/workshop/_submit.py`) pushes to `origin` and calls `repo.pr.open(plan.branch, plan.base, ...)` with a bare branch name, without distinguishing a fork `origin` from an `upstream` canonical repository or passing `fork_owner:branch` (or GitLab's `target_project_id`).

### Prior context

`notes/archive/20260907-ci-quality-plan.md` (2026-09-07) chose git ref transport (`refs/workshop/run/<id>/<leg>`) as the default for `check` -> `gate` handoff and explicitly recorded fork-PR artifact transport as an unbuilt boundary. Since then:

- `_ci_generate.py` already implemented cross-forge artifact plumbing (`publishes` / `collects`) across GitHub (`actions/upload-artifact` v7 / `download-artifact` v8), Gitea (`actions/upload-artifact` v4 / `download-artifact` v4, proven in the local Gitea loop via `nanobind` `wheels`), and GitLab (native `artifacts:` with `expire_in: 1 day`).
- Coverage's git delta-compression and content-addressed `FACTS` deduplication (`packages/extensions/coverage/src/livery/extensions/coverage/_record.py`) pays off on the **persistent** coverage records (`main` and branch records), not on the ephemeral one-shot `check` -> `gate` leg handoff that `gate` immediately deletes.

## Why separate from admin-secret isolation, and which order

Keeping this plan separate from `notes/20261205-admin-secret-isolation.md` avoids coupling two distinct subsystems (secret scoping / `CODEOWNERS` / isolated Tier 1 runners vs. `check`->`gate` transport / read-only fork detection / multi-remote CLI).

**Recommended order:** land `notes/20261205-admin-secret-isolation.md` first, then this plan:
1. Admin-secret isolation closes live secret-exfiltration holes immediately on GitHub and GitLab and introduces the `build -> artifact -> isolated publish` pattern and `fm security.check`.
2. Fork-PR workflow then builds directly on the updated `_ci_generate.py` artifact plumbing (including per-leg matrix naming) and extends `fm security.check` so Gitea repositories can verify fork-mode readiness instead of only desk-only admin operation.

## Forge facts this plan relies on

Each fact a phase builds on must be proved by a conformance scenario before code depends on it. Facts from documentation alone are marked.

| Fact | Forge | Source | Proved in |
| --- | --- | --- | --- |
| Fork `pull_request` runs receive a read-only `GITHUB_TOKEN`, no repo/environment secrets, and `pull_request.head.repo.full_name != pull_request.base.repo.full_name` in `$GITHUB_EVENT_PATH` | GitHub | GitHub Actions docs | Phase 3 |
| `actions/upload-artifact` v7 + `download-artifact` v8 support `retention-days: 1`, `pattern:`, and `merge-multiple: true` on fork `pull_request` runs, and expire automatically after 24 hours | GitHub | GitHub Actions docs | Phase 1 / Phase 3 |
| Gitea Actions withholds repo secrets on fork `pull_request` runs and exposes `pull_request.head.repo.full_name != pull_request.base.repo.full_name` in `$GITHUB_EVENT_PATH`; `actions/upload-artifact` v4 + `download-artifact` v4 support `retention-days: 1`, `pattern:`, and `merge-multiple: true` (first-time fork runs require `POST /actions/runs/{run}/approve`) | Gitea | Local Gitea 1.28 container | Phase 3 (live Gitea 1.28) |
| GitLab fork MRs run in the fork project with `CI_MERGE_REQUEST_SOURCE_PROJECT_PATH != CI_MERGE_REQUEST_PROJECT_PATH` (while `CI_PROJECT_PATH` equals the fork), cannot access `protected: true` variables, and pass native `artifacts:` with `expire_in: 1 day` between jobs in the same pipeline | GitLab | Local GitLab CE 18.9 container | Phase 3 (live GitLab CE 18.9) |
| `POST /repos/{owner}/{repo}/pulls` accepts `head: "{fork_owner}:{branch}"` for cross-repository fork PRs | GitHub / Gitea | Forge REST API docs / Local Gitea 1.28 | Phase 4 (cassettes + live Gitea 1.28) |
| Fork merge requests on GitLab are created via `POST /projects/{source_project_id}/merge_requests` with `target_project_id` pointing at the upstream project | GitLab | Local GitLab CE 18.9 container | Phase 4 (cassette + live GitLab CE 18.9) |

## Ground-truth contracts (do not violate)

1. **Fork PRs run the full verdict without write access to upstream `origin`.** A fork PR must run affected-mode narrowing and global coverage union (reading `origin`'s persistent `main` coverage record and `verified` refs read-only), fold shards, judge all floors and checks, and report a green or red `gate` verdict without ever attempting a git push to `origin`.
2. **Untrusted fork PRs never mutate persistent state.** On a fork PR, `check` and `gate` write zero refs (`verified`, branch coverage record, `metrics`, `traces`, `about`) to `origin`. When the PR merges, the trusted post-merge run on `main` updates `main`'s persistent records normally.
3. **Ephemeral transport cleans up automatically.** Every ephemeral `check -> gate` artifact sets `retention-days: 1` (GitHub/Gitea) or `expire_in: 1 day` (GitLab) so storage expires automatically with zero janitor work and negligible quota footprint.
4. **Red legs still deliver diagnostic data.** Artifact upload runs under `if: always()` with `if-no-files-found: ignore`, matching the existing red-run diagnostic guarantee.
5. **No silent degradation on same-repo write failures.** Skipping state-store writes is gated strictly on detected fork/read-only PR context, never by swallowing push errors on trusted runs where a push failure is a real fault.
6. **Persistent coverage deduplication stays on git refs.** `main` and branch coverage records, `FACTS`, `verified` stamps, and `metrics` series stay on the git state store; only the ephemeral per-run `check -> gate` handoff uses workflow artifacts.

## Phases

Each phase lands gate-green and mergeable alone. Exceptional paths and refusals are tested before happy paths.

### Phase 1: Ephemeral `check -> gate` artifact transport

**Deliverables:**
- `packages/workshop/src/livery/workshop/_ci_generate.py`:
  - Extend `_publish_step` / `_collect_step` to support:
    - Full leg-unique artifact naming on `legs` matrices (`<name>-${{ matrix.os }}-${{ matrix.python }}` plus `-${{ matrix.shard }}` when sharded) so parallel legs never collide on upload.
    - Explicit `retention-days: 1` on ephemeral artifacts on GitHub and Gitea (`expire_in: 1 day` on GitLab).
    - `if: always()` upload option so a red `check` leg still hands its timing/failure row to `gate`.
    - Per-leg subdirectory layout (`.workshop/run-legs/<leg-label>/`) so `merge-multiple: true` never overwrites `row.json` across legs.
  - Wire `check` to publish `.workshop/run-legs/` as an ephemeral artifact and `gate` to collect it (one transport path for every repository, no opt-in flag).
  - Remove `writes=True` (`contents: write`) from `check` so `check` runs least-privilege on every PR (both same-repo and fork) and drop the per-run `RUNS` ref write from `check`.
- `packages/workshop/src/livery/workshop/_metrics.py` and `_fold.py`:
  - Write the leg's `row.json` and `LEG_SPOOL` files into `.workshop/run-legs/<leg-label>/` instead of pushing `RUNS.series(run.run_id, label)`.
  - Read collected leg directories in `gate` (`run_legs`, `fold_leg`, metrics collection) from disk, with a refusal test if a required shard/leg file is malformed or missing; retire the ephemeral `RUNS` ref writer/cleanup once replaced (keeping janitor sweep for any pre-existing orphaned refs).
- `packages/workshop/tests/test_ci_generate.py` and `test_workshop_metrics.py`:
  - Refusal tests: malformed `row.json` or spool JSON in collected artifact fails naming the leg and file; missing leg produces explicit incomplete-run verdict.
  - Happy-path tests: matrix artifact names are unique across `(os, python, shard)` on GitHub, Gitea, and GitLab; `retention-days: 1` / `expire_in: 1 day` emitted; red leg upload carries `if: always()`.

**Acceptance:**
- `.venv/bin/pytest --as-livery packages/workshop/tests/test_ci_generate.py packages/workshop/tests/test_workshop_metrics.py packages/extensions/coverage/tests` exits 0.
- `.venv/bin/fm check` exits 0.

### Phase 2: Read-only fork-PR mode in `check` and `gate`

**Deliverables:**
- `packages/workshop/src/livery/workshop/_ci_context.py`:
  - Add `is_fork_pr: bool` to `RunContext`, detected deterministically per forge:
    - GitHub and Gitea: read `$GITHUB_EVENT_PATH` on `pull_request` events and compare `pull_request.head.repo.full_name != pull_request.base.repo.full_name` (treating a deleted/null head repo as fork).
    - GitLab: on merge request pipelines, compare `CI_MERGE_REQUEST_SOURCE_PROJECT_PATH != CI_PROJECT_PATH`.
- `packages/workshop/src/livery/workshop/_points.py`, `_ci_tasks.py`, `_verified.py`, `packages/extensions/coverage/src/livery/extensions/coverage/_record.py`:
  - When `run.is_fork_pr` is true:
    - Keep all **read-only** fetches from `origin` (`main` coverage record, `verified` record) active so affected-mode narrowing and global coverage union work identically to same-repo PRs.
    - Skip all **write** operations to `origin`'s state store (`verified` stamp, branch coverage record write, `metrics` series append, `TRACES` push, `ABOUT` push), printing one explicit line (`fork PR: read-only mode, skipping state-store writes`).
  - When `run.is_fork_pr` is false: keep existing fail-loud behaviour on state-store push errors (never mask a real write failure on a trusted run).
- `packages/workshop/tests/test_ci_context.py` and `test_workshop_points.py`:
  - Refusal and isolation tests: fork PR context invokes zero git push calls to `origin`; non-fork PR context still fails loudly if a state-store push fails; deleted/null head repo is treated as fork (safe default).
  - Happy-path tests: fork PR reads `main`'s coverage record, unions changed-suite parts from collected leg artifacts, judges floors accurately, and exits 0 on green / non-zero on floor regression.

**Acceptance:**
- `.venv/bin/pytest --as-livery packages/workshop/tests packages/extensions/coverage/tests` exits 0.
- `.venv/bin/fm check` exits 0.

### Phase 3: Live fork-PR conformance on Gitea, GitLab, and GitHub

**Deliverables:**
- `packages/forge/src/livery/forge/_protocol.py`, `_github.py`, `_gitea.py`, `_gitlab.py`, `testing/`:
  - Add `fork_repo(owner, name)` (or use existing repo creation/fork endpoint in dev rig) to support end-to-end fork PR testing against local Gitea and local GitLab.
- `packages/workshop/tests/` / CI e2e loop (`ci.e2e`):
  - Add a live fork-PR scenario on the local Gitea container:
    1. Fork the seeded repo under a non-admin contributor account.
    2. Push a change to the fork and open a PR against upstream `main`.
    3. Verify Gitea Actions runs `check` -> `gate` green using artifacts, withholds `FORGE_ADMIN_TOKEN`, makes zero writes to upstream `refs/livery/state/`, and merges cleanly when approved.
  - Add a live fork-MR scenario on local GitLab CE verifying `CI_MERGE_REQUEST_SOURCE_PROJECT_PATH` detection, artifact handoff, and `protected: true` variable isolation.
  - Document any observed Gitea `act_runner` artifact quirks in `packages/forge/docs/quirks.md` with deterministic reproductions.

**Acceptance:**
- `fm forge.dev.up --with-docker` followed by the fork-PR e2e scenario on local Gitea and local GitLab exits 0.
- `.venv/bin/fm check` exits 0.

### Phase 4: Fork-aware `livery.forge` PR creation and `fm submit`

**Deliverables:**
- `packages/forge/src/livery/forge/_protocol.py`, `_github.py`, `_gitea.py`, `_gitlab.py`, `testing/`:
  - Support optional `head_repo: str = ""` (or `fork_owner: str = ""`) on `PullRequests.open` and `find_by_head`:
    - GitHub and Gitea: format `head` as `f"{fork_owner}:{branch}"`.
    - GitLab: resolve the fork project ID and `POST /projects/{fork_id}/merge_requests` with `target_project_id = upstream_id`.
  - Add conformance tests for cross-repo fork PR creation and lookup.
- `packages/workshop/src/livery/workshop/_forge_lane.py` and `_submit.py`:
  - Detect fork checkouts when `origin`'s owner differs from `[forge] owner` in `workshop.toml` (supporting `upstream` remote when configured, falling back to the upstream URL from `[forge]`).
  - Push contributor branches to `origin` (the fork), rebase/diff against `upstream/<default_branch>`, and open/reuse PRs against upstream with `fork_owner`.
  - Refuse clearly (naming the remotes) if a fork checkout tries to `--arm` auto-merge without upstream write permission, instead of failing with an opaque 403.

**Acceptance:**
- `.venv/bin/pytest --as-livery packages/forge/tests packages/workshop/tests/test_workshop_submit.py` exits 0.
- Local Gitea and GitLab conformance passes fork `pr.open` and `find_by_head`.
- `.venv/bin/fm check` exits 0.

### Phase 5: Documentation and `fm security.check` integration

**Deliverables:**
- `packages/workshop/src/livery/workshop/_security.py`:
  - Update Gitea guidance in `fm security.check` to reflect verified fork-PR workflow support alongside desk-only `FORGE_ADMIN_TOKEN`.
- `docs/development/contributing.md` (or `docs/development/security.md` and `packages/workshop/docs/security.md`):
  - Document the fork contributor workflow (`git clone` fork, `upstream` remote, `fm submit`, how CI runs read-only against `main`'s coverage record, and why Gitea projects using CI-hosted admin tokens must restrict contributors to forks).

**Acceptance:**
- `.venv/bin/fm docs.build` exits 0 with zero broken links or orphan pages.
- `.venv/bin/fm check` exits 0.

## Temporary, replaced by

| Scaffold | Replaced by | Trigger |
| --- | --- | --- |
| Janitor sweep of legacy `refs/workshop/run/*` refs | Removed once no repository writes legacy per-run refs | One release cycle after Phase 1 ships |

## Decision record

- **2026-09-07 (Willem, in `notes/archive/20260907-ci-quality-plan.md`):** Recorded ref transport as the default for `check -> gate` and fork-PR artifact transport as an unbuilt contract-selected boundary.
- **2026-12-05 (Willem):** Keep fork-PR support as a separate plan from `notes/20261205-admin-secret-isolation.md`; fork PRs are a first-class workflow needed for standard open-source contributions on GitHub as well as secret isolation on Gitea.
- **2026-12-05 (Willem):** Supersede the 2026-09-07 dual-transport boundary with Option A as the only way: workflow artifacts (`retention-days: 1` / `expire_in: 1 day`) for ephemeral `check -> gate` leg handoff on every repository, git refs for persistent state (`main`/branch coverage records, `FACTS`, `verified`, `metrics`), no `[ci] accept-forks` switch and no ref-based `check -> gate` path.

## Open

None.
