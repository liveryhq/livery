# Handover to Wave 3: items from `proved-changes` to fold in

Date: 2026-12-07.
Source plan: `notes/archive/20261122-proved-changes.md` (was on branch `docs/proved-changes-plan` at `191b81793`).
Target plan: `notes/20261206-merge-queue-and-core-vocabulary-plan.md` (Wave 3: Tracks 3A, 3B, 3C).

This note lists the items from the proved-changes plan that touch the same packages and contracts as Wave 3 (`packages/forge`, `packages/extensions/queue`, `packages/extensions/workflow`, `packages/workshop`) and were missed when the merge queue and core vocabulary work were extracted into the 2026-12-06 plan. Analyse each item and fold it into the owning Wave 3 track, or record an explicit deferral with Willem.

## For Track 3A follow-up (Track 3A landed in `#2061`, `dddf9e7aee`)

### 1. Pin `expected_head` on `PullRequests.merge_now` (Proved-changes Contract 13) — **Done (2026-12-07, Track 3A hardening)**

**Problem.** `PullRequests.merge_now(number, *, title, message="")` in `packages/forge/src/livery/forge/_protocol.py:166` accepts no expected head SHA. `queue_tick` calls `repo.pr.merge_now(pr.number, title=pr.title, message=pr.body)` in `packages/extensions/queue/src/livery/extensions/queue/_engine.py:510`. If a new commit is pushed to the PR branch between `_check_verdict(pr.head_sha)` and `merge_now`, the forge can merge the unchecked head. Note that `_gitlab.py:1202` currently calls `self.get(number)` inside `merge_now` and passes that freshly-read SHA, which still races against a push after `_check_verdict`.

**Required change.**
- Add `expected_head: str = ""` to `PullRequests.merge_now` in:
  - `packages/forge/src/livery/forge/_protocol.py:166`
  - `packages/forge/src/livery/forge/_github.py:1122` (send `"sha": expected_head` when non-empty)
  - `packages/forge/src/livery/forge/_gitlab.py:1188` (send `"sha": expected_head` when non-empty, falling back to `current.head_sha` only when omitted)
  - `packages/forge/src/livery/forge/_gitea.py:872` (send `"head_commit_id": expected_head` when non-empty)
  - `packages/forge/src/livery/forge/testing/_fake.py:1103` (raise `ForgeError(..., status=409)` when `expected_head` is non-empty and differs from `pr.head_sha`)
- Pass `expected_head=pr.head_sha` from `queue_tick` in `_engine.py:510`.
- **Important nuance in `_handle_merge_refusal` (`_engine.py:540`)**: `_is_conflict_error` currently treats every HTTP 409 as a merge conflict and evicts the PR. When `expected_head` mismatches on GitHub, GitLab, or Gitea, the forge also returns 409. Re-read `repo.pr.get(pr.number)` on 409: if `current.head_sha != pr.head_sha`, return `action="waiting"` (a new head was pushed, so CI needs to run on it), not `evicted-conflict`.
- Test the mismatch refusal first (before the happy path) on `FakeDriver` and the three backend unit tests.

### 2. Do not evict queued PRs on `cancelled` or unfinished runs (Proved-changes Contract 4) — **Done (2026-12-07, Track 3A hardening)**

**Problem.** `_check_verdict` in `packages/extensions/queue/src/livery/extensions/queue/_engine.py:280-283` checks:

```python
if job.conclusion in ("failure", "cancelled"):
    return "red", f"{run.workflow}: {job.name} ({job.conclusion})"
if run.conclusion in ("failure", "cancelled"):
    return "red", f"{run.workflow} ({run.conclusion})"
```

That evicts a queued PR whenever a run is cancelled (for example by concurrency preemption, runner shutdown, or a forge hiccup). Proved-changes Contract 4 states: *"A run that did not finish is not red."*

**Required change.**
- Distinguish `"unfinished"` (`cancelled`, `timed_out`, `stale`, `action_required` without a `failure` job) from `"red"` (`failure`) in `_check_verdict`.
- When the deciding run is unfinished and no rerun is already in progress, trigger a rerun (or return `waiting` with bounded retries, for example 1 rerun per `head_sha`, before holding or evicting so a broken runner cannot loop forever).
- Add a test proving a cancelled run does not remove the queue label on the first occurrence.

### 3. Add a scheduled polling fallback to the CI queue workflow (Proved-changes Contract 14) — **Done (2026-12-07, Track 3A hardening)**

**Problem.** `.github/workflows/queue.yml` (shipped in `#2061`) lists event triggers only (`pull_request_target` labeled, `push` to `main`, `workflow_run` completed, `workflow_dispatch`). Proved-changes Contract 14 states: *"Polling is the baseline. A scheduled run brings the queue in line. An event only makes it sooner."* Without a cron fallback, a dropped webhook, a cancelled queue run, or a transient forge API error leaves the queue stopped until a person intervenes.

**Required change.**
- Add a lightweight `schedule` trigger (for example every 10 or 15 minutes) to the isolated CI queue workflow in `packages/extensions/queue/extension.toml`, sharing the same non-cancelling concurrency group `merge-queue`.
- Confirm the empty-queue path exits fast (one PR list API call, zero git checkout) so idle polls cost near zero runner time.

### 4. Reconcile `only_at("merge", "scheduled")` tests with `[ci] main-check = "never"` — **Done (2026-12-07, Track 3A hardening)**

**Observation.** Three tests in `packages/extensions/nanobind/tests/test_nanobind_kind.py` (lines 539, 975, 1051) carry `@pytest.mark.only_at("merge", "scheduled")`.

**Check needed.** Once Track 3A enables `[ci] main-check = "never"`, `merge` skips `check`, so those three tests will execute on `scheduled` runs only and never before landing. Decide whether that is intended (the comment at line 537 says PR legs intentionally skip the heavy wheel/conan build) and document it in `main-check`'s docs and tests, or update the marker if they should run on `pull-request`.

### 5. Clean up `ci.migrate-scheduled` once origin refs have migrated — **Done (2026-12-07, Track 3A hardening)**

`packages/workshop/src/livery/workshop/_ci_tasks.py:1722` still carries the temporary one-off `migrate-scheduled` task from Track 1A (`notes/20261206-merge-queue-and-core-vocabulary-plan.md`, "Temporary, replaced by"). Delete it (and `test_workshop_migrate_scheduled.py`) in a follow-up cleanup PR once origin's `nightly` refs are migrated.

## For Track 3C (`feat/wave-3c-workflow`)

### 6. Confirm the `workflow` vs `release` extension boundary (2026-11-23 ruling) — **Postponed, not forgotten (2026-12-07, Willem)**

**Resolution (2026-12-07).** Willem decided to postpone (not forget) splitting `packages/extensions/release/` (e.g., `conventional-release` as a swappable release strategy alongside future `tag-release`, `changeset-release`, and `continuous-release` extensions) out of `packages/extensions/workflow/`. Recorded in `notes/20261206-merge-queue-and-core-vocabulary-plan.md` (Decision record and Open #4).

**Conflict between notes.**
- On 2026-11-23 (`notes/archive/20261122-proved-changes.md`, Decision record and Open 6), Willem ruled three independent extensions with no `requires` between them: `livery-extensions-workflow`, `livery-extensions-release`, and `livery-extensions-issues`. Reason: *"3, but I'm not convinced workflow and release have to depend on eachother if we have the right extension points in core."* The release train reaches the workflow only through the core "send a change" seam.
- Track 3C in `notes/20261206-merge-queue-and-core-vocabulary-plan.md:290-293` currently bundles the release train inside `packages/extensions/workflow/`.

**Action.** Before implementing Track 3C, confirm with Willem whether Track 3C should split `packages/extensions/release/` out alongside `packages/extensions/workflow/` (honouring the 2026-11-23 ruling) or intentionally keep them combined and append a reversing decision to the plan's Decision record.

## Items intentionally NOT in Wave 3 (tracked in separate post-Wave-3 plans)

Do not expand Wave 3 with these; they have their own plans ready to run after Wave 3 merges:

- `notes/20261207-queue-operations-and-loop-plan.md`: `queue:urgent` priority (including urgent release PRs), `fm submit.merge --bypass-queue` recovery merge, label-time FIFO ordering, flaky-unit single retry, `fm ci.e2e --scenario=queue` local-forge rehearsal, and `Mined-At` -> `Changelog-At`.
- `notes/20261207-multi-stream-status-plan.md`: Proved-changes Part G (`fm status --all`, `fm status --blocked`, `fm status --watch --all`, JSON output).
