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

### Phase 1: Priority (`queue:urgent`), label-time order, and recovery merge (`--bypass-queue`)

**Deliverables:**
- `packages/forge`: expose label-applied timestamp on queued pull
  requests (or a helper `pr.label_applied_at(number, label)`) across
  GitHub, GitLab, Gitea, and `FakeDriver`, falling back deterministically
  to PR creation time / PR number when a forge event is unavailable, with
  unit tests and cassettes.
- `packages/extensions/queue`:
  - Add `[queue] urgent-label` (default `"queue:urgent"`) and static
    `[[governance.labels]]` declaration in `extension.toml`.
  - Update `_queued_prs` in `_engine.py` to order urgent PRs ahead of
    normal queued PRs, ordered by label-applied time within each tier.
  - Add `--urgent` to `fm submit --armed --urgent` and `fm queue.add --urgent`.
  - Have the release train arm release pull requests as urgent when
    `queue` is listed, via the core "send a change" seam.
- `packages/extensions/workflow` (extracted in Track 3C):
  - Refuse `fm submit.merge <pr>` without `--bypass-queue` when `queue`
    is listed, printing the queue command and when `--bypass-queue`
    applies.
  - Implement `fm submit.merge <pr> --bypass-queue` for recovering a
    broken `main`, printing a warning that the tree was not proved by the
    queue.

**Acceptance:**
- `pytest packages/forge/tests packages/extensions/queue/tests packages/extensions/workflow/tests` exits 0, including tests written first for:
  - `test_submit_merge_without_bypass_refuses_when_queue_is_listed`
  - `test_urgent_entry_jumps_ahead_of_normal_fifo`
  - `test_label_time_orders_earlier_armed_pr_first`
- `fm check` exits 0.

### Phase 2: Single retry for flagged flaky units in `queue_tick`

**Deliverables:**
- `packages/extensions/queue/_engine.py`: when `_check_verdict` finds a
  `"red"` run, check the proved store's rows for that run's `head_sha`.
  If every failing unit is already marked flaky (`green` and `red` seen
  under the same reads) and this `head_sha` has not yet been retried by
  the queue, trigger one rerun (`repo.checks.rerun`) and return
  `action="waiting"` with detail naming the flaky unit. If the rerun
  fails again, or any non-flaky unit failed, evict as `evicted-red` as
  before.

**Acceptance:**
- `pytest packages/extensions/queue/tests` exits 0, including:
  - `test_non_flaky_failure_evicts_immediately`
  - `test_flagged_flaky_unit_retries_once_then_evicts_on_second_red`
- `fm check` exits 0.

### Phase 3: Local-forge e2e loop (`fm ci.e2e --scenario=queue`)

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
- `fm ci.e2e --scenario=queue` exits 0 on Gitea and GitLab.
- `fm ci.e2e --scenario=release` exits 0 with `queue` enabled.
- `fm check` exits 0.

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

## Open

1. **Label name alignment (`ci:queued` vs `queue:armed`).** Wave 1B shipped
   `ci:queued` as the default `[queue] label`, while the 2026-11-23 ruling
   used `queue:armed` / `queue:urgent`. Decide before Phase 1 whether to
   keep `ci:queued` + `ci:urgent` or standardize on `queue:armed` +
   `queue:urgent`. Owner: Willem.
2. **Release-time retry cap.** Confirm whether 1 automatic rerun per
   `head_sha` for a flagged flaky unit is the right ceiling in Phase 2.
   Owner: Willem.
