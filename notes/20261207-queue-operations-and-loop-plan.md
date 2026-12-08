# Queue operations, recovery, and local-forge rehearsal

Status: proposed 2026-12-07. Starts after Wave 3 of
`notes/20261206-merge-queue-and-core-vocabulary-plan.md` lands (Tracks 3A
and 3C). Carries the post-Wave-3 operational items remaining from
`notes/archive/20261122-proved-changes.md` (Parts E2/F4/F5/F6).

## Ground-truth contracts (do not violate)

1. **The queue is the only normal way to land where `queue` is listed.**
   `fm submit.merge <pr>` without `--bypass-queue` refuses when `queue`
   is listed; `--bypass-queue` is the single explicit recovery path and
   records that it bypassed the queue.
2. **Urgent entries jump normal FIFO without breaking linear history.**
   An urgent entry (`queue:urgent`) orders ahead of normal queued entries
   and still passes CI against `main` before merging.
3. **Every forge behaves the same.** Label-time ordering (with PR number
   as tie-breaker), urgent priority, and recovery merge work on GitHub,
   GitLab, Gitea, and `FakeDriver`.
4. **Flaky retries are bounded.** A failing queued PR whose only failed
   units are already flagged flaky in the proved store gets at most one
   automatic rerun per `head_sha`, never an unbounded loop.
5. **The queue is rehearsed against real forge containers.** Local-forge
   e2e covers queued landings, red eviction, and a release wave landing
   through the queue before a release depends on it.
6. **Fallbacks and refusals are tested first.** Every refusal path is
   written and tested before the green path.

## Phases

Each phase lands alone, gate-green, in a day or two.

### Phase 1: Priority (`ci:urgent`), label-time order, and recovery merge (`--bypass-queue`)

Status: done 2026-12-07.

**Deliverables:**
- `packages/forge`: expose label-applied timestamp (`pr.label_applied_at(number, label)`)
  and `PullRequest.created_at` across GitHub, GitLab, Gitea, and `FakeForge`,
  falling back deterministically to PR creation time / PR number when a forge
  event is unavailable, with unit tests and replay cassettes.
- `packages/extensions/queue`:
  - Add `[queue] urgent-label` (default `"ci:urgent"`) and static
    `[[governance.labels]]` declaration in `extension.toml`.
  - Update `_queued_prs` in `_engine.py` to order urgent PRs ahead of
    normal queued PRs, ordered by label-applied time within each tier
    (falling back to `created_at` then PR number), and strip both queue labels
    on eviction.
  - Add `--urgent` to `fm submit --armed --urgent`, `fm submit.arm --urgent`,
    and `fm queue.add --urgent` (and strip any queue labels in `fm queue.drop`).
  - Have the release train arm release pull requests as urgent when
    `queue` is listed (`ReleaseDriver.urgent = True` + `ChangeRequest.urgent`).
- `packages/extensions/workflow` (extracted in Track 3C):
  - Refuse `fm submit.merge <pr>` without `--bypass-queue` when `queue`
    is listed, printing the queue command and when `--bypass-queue`
    applies.
  - Implement `fm submit.merge <pr> --bypass-queue` for recovering a
    broken `main`, printing a warning that the tree was not proved by the
    queue.

**Acceptance:**
- [x] `fm -C=.claude/worktrees/queue-ops-p1 test.pytest -- packages/forge/tests packages/extensions/queue/tests packages/extensions/workflow/tests` exits 0 (945 tests: `forge` 91.3%, `queue` 97.5%, `workflow` 86.1%), including tests written first for:
  - [x] `test_submit_merge_without_bypass_refuses_when_queue_is_listed`
  - [x] `test_urgent_entry_jumps_ahead_of_normal_fifo`
  - [x] `test_label_time_orders_earlier_armed_pr_first`
- [x] `fm -C=.claude/worktrees/queue-ops-p1 drift.check && fm -C=.claude/worktrees/queue-ops-p1 security.check --offline` exits 0.
- [x] `fm -C=.claude/worktrees/queue-ops-p1 check` exits 0.

### Phase 2: Single retry for flagged flaky units in `queue_tick`

Status: done 2026-12-07.

**Deliverables:**
- `packages/workshop`: expose `flaky_failing_units(root, head_sha, *, branch="", store=None)`
  in `livery.workshop` so queue code reads the proved store through public API
  without violating `layering.private-reaches`, failing closed when the store
  is empty/unreadable, no proved unit failed on `head_sha`, or any failing
  unit is not flagged flaky (`green` and `red` seen under the same reads).
- `packages/extensions/queue/_engine.py` (and `_entry.py` / `_tasks.py`): when
  `_check_verdict` finds a `"red"` run, check the proved store's rows for that
  run's `head_sha`. If every failing unit is already marked flaky (`green` and
  `red` seen under the same reads) and this `head_sha` has not yet been
  retried by the queue (capped at 1 automatic rerun per `head_sha`), trigger
  one rerun (`repo.checks.rerun`) and return `action="waiting"` with detail
  naming the flaky unit(s). If the rerun fails again, `rerun` is refused or
  unsupported, or any non-flaky unit failed, evict as `evicted-red` as before.

**Acceptance:**
- [x] `fm -C=.claude/worktrees/queue-ops-p2 test.pytest -- packages/extensions/queue/tests packages/workshop/tests/test_workshop_proved.py` exits 0, including:
  - [x] `test_non_flaky_failure_evicts_immediately`
  - [x] `test_flagged_flaky_unit_retries_once_then_evicts_on_second_red`
- [x] `fm -C=.claude/worktrees/queue-ops-p2 check` exits 0.

### Phase 3: Local-forge e2e loop (`fm ci.e2e --scenario=queue`)

Status: implemented 2026-12-07 (offline `FakeForge` + real-git + real `queue_tick` rehearsals green for Gitea and GitLab; live container pass pending running local forge containers).

**Deliverables:**
- `packages/workshop` (or the extracted e2e loop package from Track 3C):
  - Add `--scenario=queue` to `fm ci.e2e`: opens three queued PRs on the
    seeded local forge (Gitea and GitLab), with one carrying a failing
    test or merge conflict. Runs the queue ticks and verifies two land in
    order as linear squashes on `main`, the failing one is evicted with
    its reason comment and label removed, and `main`'s post-merge run
    executes no check units when `[ci] main-check = "never"` is set.
  - Exercise `--scenario=release` with `queue` enabled so a release PR
    lands as an urgent queued entry.

**Acceptance:**
- [ ] `fm ci.e2e --scenario=queue` exits 0 on live Gitea and GitLab containers (not run: `docker ps` showed 0 running forge containers and `fm devenv.ls` showed stopped host devenvs; offline `FakeForge` + real-git + real `queue_tick` rehearsal passes on both `gitea` and `gitlab`).
- [ ] `fm ci.e2e --scenario=release --with-queue` exits 0 on live containers with `queue` enabled (not run: local forge containers stopped; offline `FakeForge` + real-git + real `queue_tick` urgent release rehearsal passes on both `gitea` and `gitlab`).
- [x] `fm -C=.claude/worktrees/queue-ops-p3 test.pytest -- packages/workshop-e2e/tests` exits 0 (155 tests, `packages/workshop-e2e` 76.0% >= 70.0% floor).
- [x] `fm -C=.claude/worktrees/queue-ops-p3 check` exits 0.

### Phase 4: Release trailer rename (`Mined-At` to `Changelog-At`)

Status: done 2026-12-07.

**Deliverables:**
- Rename the release squash body marker `Mined-At:` to `Changelog-At:` in
  the release driver, publish parser, docs, and tests (`_publish.py`,
  `_release_driver.py`, `packages/workshop/docs/releases.md`, and their
  extracted home in Track 3C).
- Accept legacy `Mined-At:` only when reading historical release squashes
  already on `main`, while writing `Changelog-At:` on every new release
  PR. Land while no release wave is in flight.

**Acceptance:**
- [x] `pytest packages/workshop/tests packages/extensions/nanobind/tests` (and
  `packages/extensions/workflow/tests` or `packages/extensions/release/tests`)
  exits 0, including a test proving new release PRs write `Changelog-At:`
  and historical `Mined-At:` squashes still parse.
- [x] `fm check` exits 0.

## Temporary, replaced by

| Temporary artifact | Introduced in | Replaced / removed by |
| --- | --- | --- |
| Accepting legacy `Mined-At:` on read | Phase 4 | Removed once every active repository has cut a release carrying `Changelog-At:` |

## Decision record

- 2026-11-23, Willem: urgent label is `queue:urgent` (`--urgent`), recovery
  merge is `fm submit.merge <number> --bypass-queue`, and `fm submit.merge`
  without `--bypass-queue` lands nothing where the queue is listed
  (`notes/archive/20261122-proved-changes.md`).
- 2026-12-07, Willem: organise remaining proved-changes items into
  follow-up plans after Wave 3 so `notes/archive/20261122-proved-changes.md`
  can be closed as superseded.
- 2026-12-07, Willem: keep `ci:queued` as default `[queue] label` and use
  `ci:urgent` as default `[queue] urgent-label` (zero migration friction on
  live `liveryhq/livery`), resolving Open #1.
- 2026-12-07, Willem: cap automatic flaky reruns in `queue_tick` at 1
  automatic rerun per `head_sha` (matching the 1-rerun cap for
  unfinished/cancelled runs), resolving Open #2.

## Open

1. ~~**Label name alignment (`ci:queued` vs `queue:armed`).**~~ **Resolved
   2026-12-07 (Willem):** keep `ci:queued` as default `[queue] label` and use
   `ci:urgent` as default `[queue] urgent-label`.
2. ~~**Release-time retry cap.**~~ **Resolved 2026-12-07 (Willem):** cap
   automatic flaky reruns at 1 automatic rerun per `head_sha` (matching the
   1-rerun cap for unfinished/cancelled runs).
