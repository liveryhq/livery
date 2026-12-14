# livery-extensions-queue

Cross-forge merge queue for the workshop supporting both deterministic **serial**
and **batched** landing across GitHub, GitLab, and Gitea. A workspace enables it
by listing `"queue"` in `[workspace] extensions` and optionally tuning `[queue]`:

```toml
[workspace]
extensions = ["queue"]

[queue]
label = "ci:queued"
urgent-label = "ci:urgent"
mode = "batched"          # "serial" (default) or "batched"
max-batch-size = 5        # maximum PRs combined in one batch (>= 1)
batch-window-seconds = 10 # in-runner burst settle window (0..60)
poll-seconds = 15
```

## CI-hosted `queue.yml` and Tier 1 isolation

When `queue` is enabled, `fm sync` renders a dedicated `queue.yml` workflow
(or the `queue` job in `.gitlab-ci.yml`) that runs strictly from the default
branch in Tier 1 isolation:

- Executes via `uv run --isolated --no-project --with ... -- python3 -I -m livery.extensions.queue._entry`
  using only the static `--with` package closure from `uv.lock` — never running
  `setup.sh`, never importing `tasks.py`, and never executing untrusted pull
  request code.
- Runs in GitHub's protected-branches-only `environment: automation` (GitLab
  `protected: true` CI variables) with workflow concurrency
  `group: merge-queue` and `cancel-in-progress: false` so ticks serialize
  cleanly without dropping in-flight updates or merges.
- Triggers on `push` to `main`, completed `ci` `workflow_run` events,
  `workflow_dispatch` (including best-effort dispatch when queueing via
  `fm submit --armed`), and an hourly cron safety-net (`0 * * * *`) to pick up
  PRs labelled through the forge Web UI or after dropped webhooks.
- `privileged_paths` automatically adds the queue extension's editable source
  directory to `CODEOWNERS` so edits to Tier 1 queue code are protected.

## Authentication

The `queue` job needs a token in `environment: automation` that can update PR
branches, add/remove labels, post eviction comments, re-run failed CI workflows,
and merge pull requests — and whose pushes/branch updates trigger `ci.yml`
(unlike GitHub's built-in `GITHUB_TOKEN`, which suppresses downstream workflow
runs).

Two authentication paths are supported on GitHub:

### Fine-grained Personal Access Token (recommended for solo/small repos)

Create a repository-scoped fine-grained PAT (for example
`livery-automation-token`) and store it as `FORGE_TOKEN` in the protected
`automation` environment (`fm workflow.secret.set FORGE_TOKEN`). Grant these
exact 7 repository permissions:

- **Actions:** Read and write
- **Commit statuses:** Read-only
- **Contents:** Read and write
- **Issues:** Read and write
- **Metadata:** Read-only
- **Pull requests:** Read and write
- **Workflows:** Read and write

GitHub fine-grained PATs have no separate **Checks** toggle — commit status and
Actions run/job queries are covered by **Actions** and **Commit statuses**
above.

### Private GitHub App (2-click Manifest flow)

For organization repositories or short-lived minted tokens without a personal
PAT, create and provision a private GitHub App in two clicks using GitHub's App
Manifest flow:

```bash
# Org-owned private App (defaults to [forge] owner; install on "All repositories"
# so every new `fm new.project` repo in the org inherits it automatically):
fm credential.setup automation --manifest --org=<org>

# Or a personal-account private App:
fm credential.setup automation --manifest --personal

# Or save the PEM (0600) and metadata locally to upload as an org-level secret:
fm credential.setup automation --manifest --org=<org> --output-dir=./app-keys
```

`fm credential.setup <role> --manifest` (supported for `automation`, `admin`,
and `org`) starts a temporary localhost-only callback server, opens GitHub's
pre-filled App creation form with the exact repository permissions required by
the role (for `automation`: `actions: write`, `checks: read`, `contents: write`,
`issues: write`, `metadata: read`, `pull_requests: write`, `statuses: read`,
`workflows: write`), validates the CSRF `state` token on callback, exchanges
the one-time code for the App ID and RSA private key, stores the private key
into the protected `automation` (or `govern`) environment without printing it,
and prints the direct installation URL plus the `[forge.identity.<role>]`
stanza for `workshop.toml`:

```toml
[forge.identity.automation]
source = "app"
app-id = 123456
```

After adding that stanza and installing the App on your repository (or on
**All repositories** in the organization), run `fm sync` and verify with
`fm credential.status --live`. Pass `--no-browser` in headless terminals or
`--dry-run` to preview the manifest settings without creating an App.

## Branch protection and freshness

The extension declares a data-only conditional strictness rule
(`[governance.protection.strict-when]`), which `fm sync` resolves statically into
`.workshop-governance.toml` so isolated `govern` never imports extension Python:

- **`mode = "serial"`:** resolves to `strict = true`, requiring PR branches to
  be up to date with `main` before merging. Each tick checks `repo.pr.is_behind`,
  updates behind-base heads via `repo.pr.update_branch`, and waits for fresh CI.
- **`mode = "batched"`:** resolves to `strict = false` alongside required
  status check `gate`, allowing the queue to land every member of a green batch
  back-to-back via `merge_now` without redundant branch updates between members.

In both modes, `queue_tick` pins `expected_head = pr.head_sha` on
`repo.pr.merge_now`. If a PR head moves concurrently and the forge answers HTTP
`409`, the queue leaves the PR queued and re-evaluates the new head on the next
tick rather than merging an unverified commit or evicting spuriously.

## Batched mode (`mode = "batched"`)

When `[queue] mode = "batched"` is configured, `queue_tick` combines ready
same-tier pull requests into synthetic batch branches under
`refs/heads/livery-queue/batch-<id>` and verifies the combined tree in one CI
run before landing each PR as its own linear squash on `main`.

### Admission, fast-path, and settle window

- **Always-on pre-check and strict FIFO:** Every PR must pass its own narrowed
  PR `gate` before joining a batch, carry no review or governance hold, and not
  be a draft. Batches collect the longest ready prefix up to `max-batch-size`
  within one priority tier (`ci:urgent` PRs never share a batch with normal
  `ci:queued` PRs).
- **Single-PR up-to-date fast-path:** If only 1 PR is ready and it is already up
  to date with `main` and green, `queue_tick` lands it immediately via
  `merge_now` with zero settle wait and zero synthetic branch. A lone
  behind-`main` PR runs as a 1-PR `livery-queue/batch-<id>` branch without
  mutating the author's branch or dismissing approvals.
- **In-runner settle window:** When launching a fresh non-urgent, non-bisect
  batch with fewer than `max-batch-size` ready PRs and
  `batch-window-seconds > 0` (default `10`, bounded `0..60`), the already-booted
  runner waits `batch-window-seconds` once and re-lists open queued PRs to
  coalesce bursts submitted seconds apart.

### Pure-git synthesis, conflict handling, and cross-branch proof reuse

- **Zero working-tree execution:** `queue.yml` synthesizes each batch commit
  chain purely in `.git/objects` via `git merge-tree --write-tree` and
  `git commit-tree`, writes active slot state to `refs/workshop/queue/state` and
  batch provenance to `refs/workshop/queue/batches`, and pushes the tip to
  `refs/heads/livery-queue/batch-<id>` using `FORGE_TOKEN`.
- **Conflict classification:** If a PR conflicts against `main` alone, it is
  evicted immediately as `evicted-conflict` so PRs behind it continue. If a PR
  merges cleanly onto `main` alone but conflicts textually with an earlier batch
  member, only that conflicting PR is skipped for the current batch and left
  queued for the next batch without false eviction, while subsequent disjoint
  PRs continue into the batch.
- **Consumer-repo Tier 1 `.workshop-rendered` healing:** On consumer
  repositories (pinned `livery-workshop` wheel, non-editable), a merge conflict
  confined strictly to `.workshop-rendered` JSON receipt files is healed purely
  over `.git/objects` JSON blobs via key-level 3-way merge and a scratch
  `GIT_INDEX_FILE` — executing zero PR code. `uv.lock` conflicts and
  editable-workshop repositories stay desk-side via `fm rebase`.
- **Cross-branch proved-unit reuse:** CI on `livery-queue/**` loads proved
  records from `{batch, *member_branches, parent_batch, main}` via
  `BatchProvenance`. Disjoint PRs skip unchanged units and shrink shards
  proportionally; overlapping read-sets automatically reselect on the combined
  tree.

### `[skip ci]` landing and `proved/trees` batch provenance

- When a batch's `livery-queue/batch-<id>` tip finishes green, `ci.verdict`
  stamps the batch tip tree `T_K` in `refs/workshop/proved/trees` as
  `kind = "direct"` and each unproved intermediate squash tree `T_1..T_{K-1}` as
  `kind = "batch-member"` referencing `batch_tree = T_K`.
- `queue_tick` transitions the slot to `"landing"`, verifies
  `repo.branch_sha(base)` before every merge, and calls
  `repo.pr.merge_now(..., expected_head=...)` in FIFO order:
  - Intermediate commits `M_1..M_{K-1}` append `[skip ci]` with batch
    provenance (`[skip ci] (x/n in batch <id>: PR #<pr>; batch: #...)`) to the
    squash body so forges boot zero runners for intermediate steps; `M_K`
    neutralizes any manual skip-CI directive in the PR title/body, omits
    `[skip ci]` (appending `Merged as n/n in batch <id> (...)`), and runs
    `main`'s post-merge `gate`, `docs`/`pages`, `govern` (diffing across
    preceding `[skip ci]` commits), `release`, and `janitor` once for the batch.
  - If `main` moves out-of-band or a PR head races mid-landing after at least
    one `[skip ci]` commit already landed, the queue stops landing, dispatches
    `ci.yml` on `main`, deletes the batch branch, and re-batches the remaining
    PRs.
  - If an intermediate `batch-member` commit ever triggers `main` CI without
    `[skip ci]`, `gate` verifies its `batch_tree` is proved `direct` across all
    legs and fast-exits redundant post-merge jobs when already superseded on
    `origin/main`.
- After landing (or retiring), `queue_tick` deletes `refs/heads/livery-queue/batch-<id>`
  and clears the active slot.

### Bisect-on-red, urgent preemption, and fork fallback

- **Flaky-first red handling and prefix-first binary bisect:** When a batch run
  turns red, `queue_tick` first checks `flaky_failing_units` across the batch,
  member, and `main` refs and grants at most 1 bounded rerun per `tip_sha` when
  every failing unit is already flagged flaky. Otherwise, a size-1 batch evicts
  its PR (`evicted-red`), and a multi-PR batch splits its prefix at
  `mid = (len(members) + 1) // 2` (`n=2 -> 1`, `n=3 -> 2`, `n=4 -> 2`,
  `n=5 -> 3`), deleting the parent batch branch while keeping `parent_batch` in
  provenance so passing units are reused. Innocent prefix PRs land together in
  a batch, and mutual cross-PR interaction failures isolate and evict only the
  later culprit in strict FIFO order.
- **`ci:urgent` preemption:** When a `ci:urgent` PR arrives while a normal batch
  is `"running"`, `queue_tick` cancels the batch's active run(s), deletes its
  branch, and launches an urgent-only batch (or fast-path lands the urgent PR)
  immediately. Completed unit proofs from the cancelled batch remain in
  `proved/` for reuse. An active `"landing"` batch is never interrupted.
- **Fork PR serial fallback:** Fork PRs (`pr.is_fork`) always fall back to
  serial landing on every forge and are never pushed onto `livery-queue/*`
  branches, preventing any upstream secret or cache exposure.

## `[ci] main-check` and state-store-safe promotion

Enabling `queue` defaults `[ci] main-check` to `"never"` (overridable in
`workshop.toml` to `"if-unproved"` or `"always"`):

- **`"never"` (default with `queue`):** skips the `legs` and `check` jobs on
  `push` to `main` (avoiding redundant runner boot and test execution for trees
  the serial or batched queue already proved green on up-to-date PR heads).
  `gate` still runs on `main` (`if: always()`), reads `refs/workshop/proved/trees`
  in `ci.fold`, and promotes the proved test and coverage records directly to
  `main`.
- **`"if-unproved"`:** runs `legs` on `push` to `main` and skips `check` when
  HEAD's exact tree is already proved across all required legs; if the tree is
  not proved (for example on a brand-new repository's initial birth push or
  after wiping the state store), `check` runs in full and repopulates
  `proved/trees`.
- **`"always"`:** runs `legs` and `check` on every push to `main`.

When birthing a new repository with `queue` enabled, `fm new.project` seeds
`[ci] main-check = "if-unproved"` so the initial unprotected birth push to
`main` runs `check` and passes green. Once branch protection is turned on,
setup PR #1 (`chore/setup-check`) removes that override and re-renders `ci.yml`
so merging it transitions the workspace to `queue`'s default `"never"`.

Every `[ci] main-check` policy treats `refs/workshop/*` strictly as an
acceleration cache: deleting 100% of the state store never breaks CI. Under
`"if-unproved"` and `"always"`, missing `proved/trees` simply runs `check` in
full; under `"never"`, `gate` logs that the tree was not promoted and exits
cleanly so the next pull request or manual `workflow_dispatch` repopulates the
store.

## Operations

### Queueing and priority ordering

- `fm submit --armed` queues the current branch's PR by applying `ci:queued`
  (via the `submit.arm` hook) and triggers a best-effort `workflow_dispatch` of
  `queue.yml` on the base branch.
- `fm submit --armed --urgent` (or `fm queue.add --pr=<N> --urgent`) applies
  `ci:urgent`, ordering the PR ahead of normal `ci:queued` entries.
- Within each priority tier (`ci:urgent` first, then `ci:queued`), entries are
  ordered FIFO by when the queue label was applied (`label_applied_at`, falling
  back to PR creation time and PR number when a forge omits label timestamps).

### Queue verbs

- `fm queue.status` — read-only FIFO list of queued PRs with their priority
  tier, current classified state (`ready`, `behind`, `waiting`, `held`,
  `conflict`, `red`), and active batch role badge in batched mode (for example
  `batch #1 [3 PRs, running]`, `bisecting`, or `landing`). `fm status --follow`
  and `fm submit --armed` automatically stream live CI jobs from the active
  `livery-queue/*` batch tip while a PR is batched.
- `fm queue.add [--pr=VALUE] [--urgent]` — add the normal or urgent queue label
  to a pull request (this branch's open PR when omitted).
- `fm queue.drop [--pr=VALUE]` — remove any queue labels from a pull request
  (this branch's open PR when omitted).
- `fm queue.tick` — run one deterministic step of the configured merge queue
  (`serial` or `batched`): reconcile active batches or heads, preempt for
  urgent entries, bisect or evict red/conflicting entries with explanatory
  comments, and land green PRs as linear squashes.
- `fm queue.watch [--interval=N]` — poll `queue.tick` repeatedly on `[queue]
  poll-seconds` (default `15`) until interrupted; useful for local or offline
  queue driving.
- `fm ci.flaky [--all] [--json]` — inspect test units flagged flaky in the
  proved store (`green > 0` and `red > 0` on the same fingerprint). Defaults to
  active flakes matching the current checkout so fixing a flaky test clears it
  automatically; pass `--all` for historical entries.

### Recovery, reruns, and safety-net polling

- **Emergency bypass:** `fm submit.merge` refuses while `queue` is enabled
  unless `--bypass-queue` is passed (reserved for recovering a broken default
  branch when CI cannot pass through the queue).
- **Bounded automatic reruns:** a queued PR whose CI run ended unfinished
  (`cancelled`, `timed_out`, `stale`, `action_required`) or failed exclusively
  on test units already flagged flaky in the workshop's proved store receives
  at most **1 automatic rerun per `head_sha`**. If the rerun also fails or ends
  unfinished, the PR is evicted (red) or held (unfinished) rather than looping.
- **Hourly cron safety-net:** `queue.yml` runs on `0 * * * *` in addition to
  event triggers (`push`, `workflow_run`, `workflow_dispatch`) so PRs labelled
  manually in the Web UI or affected by a dropped webhook still drain without
  manual intervention.
