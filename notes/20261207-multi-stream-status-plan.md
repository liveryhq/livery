# Multi-stream status and notices (Proved-changes Part G)

Status: proposed 2026-12-07. Starts after Track 3C of
`notes/20261206-merge-queue-and-core-vocabulary-plan.md` extracts `fm status`
into `packages/extensions/workflow/`. Carries Part G ("The read and the
notice") from `notes/archive/20261122-proved-changes.md`.

## Ground-truth contracts (do not violate)

1. **One line per stream, with the next action in it.** A person or an
   orchestrating agent reads every active stream without build knowledge
   or per-PR follow-up commands.
2. **Waiting on CI is never blocked.** A stream waiting for a running or
   queued CI check is not reported by `--blocked` and does not wake
   `--watch --all`. Only streams waiting on a person (conflict, dropped
   from queue, changes requested, missing required approval, red non-queued
   PR) count as blocked.
3. **One channel.** All state comes from the forge and repository through
   `livery.forge` and `fm`. No side-channel IPC between agent sessions.
4. **Machine-readable parity.** `--json` outputs the same classified
   stream records that the human one-line format prints, with stable
   field names.
5. **Single-PR `fm status` keeps its exit codes.** Adding `--all`,
   `--blocked`, and `--json` does not alter existing exit codes for
   `fm status`, `fm status <pr>`, `fm status --watch`, or
   `fm status --workflow`.

## Phases

Each phase lands alone, gate-green, in a day or two.

### Phase 1: `fm status --all` and `--json`

**Deliverables:**
- `packages/extensions/workflow` (or `packages/workshop/src/livery/workshop/_ci_tasks.py`
  before extraction) and the `status.verdict` query:
  - Add `--all` to `fm status`: list every open pull request across all
    accounts targeting `main` (and any open reserved workflow PRs),
    classified through the existing `status.verdict` contributors (so
    `packages/extensions/queue` supplies `"queued (#N)"` automatically).
  - Print one stable line per stream: PR number, branch, author/account,
    state, and next action.
  - Add `--json` to `fm status` (works for single-PR, `--all`, and
    `--workflow`) and to `fm queue.status` in `packages/extensions/queue`,
    emitting structured records (`pr`, `branch`, `author`, `state`,
    `blocked`, `next_action`, `queue_position`).

**Acceptance:**
- `pytest packages/extensions/workflow/tests packages/extensions/queue/tests packages/workshop/tests` exits 0, including tests for:
  - `test_status_all_lists_every_open_stream_one_line_each`
  - `test_status_all_json_matches_human_classification`
  - `test_queue_status_json_lists_ordered_entries`
- `fm check` exits 0.

### Phase 2: `fm status --blocked` and `fm status --watch --all`

**Deliverables:**
- Add `--blocked` to `fm status`:
  - Filters open streams to those requiring human or agent action
    (evicted from queue, merge conflict, changes requested, awaiting
    review approval, failed checks on an unqueued PR).
  - A stream waiting on CI or advancing in the queue is excluded.
  - Prints nothing and exits 0 when no stream is blocked; prints one line
    per blocked stream and exits with a dedicated non-zero blocked code
    (or 0 when combined with `--json`, decided in Open 1).
  - Combines with `--all` (all accounts) and `--json`; without `--all`,
    scopes to the current authenticated account's streams.
- Combine `--watch` with `--all` (and optionally `--blocked`):
  - Polls at `--interval` until any watched stream transitions into a
    blocked state (or all watched streams finish), prints the newly
    blocked line(s), and exits so a person or orchestrator can act.
  - Respects `--timeout` and exits cleanly on `KeyboardInterrupt`.

**Acceptance:**
- `pytest packages/extensions/workflow/tests packages/workshop/tests` exits 0, including tests written first for:
  - `test_a_stream_waiting_for_a_run_is_not_blocked`
  - `test_a_stream_queued_and_waiting_for_head_is_not_blocked`
  - `test_status_blocked_prints_nothing_when_none_blocked`
  - `test_status_watch_all_exits_when_a_stream_becomes_blocked`
- `fm check` exits 0.

## Temporary, replaced by

None.

## Decision record

- 2026-11-23, Willem: `fm status --blocked` (not a separate `fm todo`
  task) lists what waits on a person (`notes/archive/20261122-proved-changes.md`).
- 2026-11-23, Willem: cross-session requests, session addresses, and
  per-session ledgers stay deferred to a design record of their own
  (open item 13 of `proved-changes`).
- 2026-12-07, Willem: split Part G out as its own post-Wave-3 plan so
  `notes/archive/20261122-proved-changes.md` can be closed.

## Open

1. **Exit code of `fm status --blocked`.** Confirm whether `--blocked`
   exits 0 (pure query, empty output means nothing blocked) or non-zero
   when at least one stream is blocked (matching single-PR `fm status`'s
   verdict exit codes). Owner: Willem.
2. **Account scope of `fm status --watch --all`.** Proved-changes Part G
   said `--watch --all` exits when a stream *of yours* becomes blocked;
   confirm whether `--watch --all` should watch all accounts (matching
   `--all`) while `--watch --blocked` without `--all` scopes to the
   current account. Owner: Willem.
