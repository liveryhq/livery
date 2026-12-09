# livery-extensions-queue

Cross-forge serial merge queue for the workshop. A workspace enables it by
listing `"queue"` in `[workspace] extensions` and optionally tuning `[queue]`:

```toml
[workspace]
extensions = ["queue"]

[queue]
label = "ci:queued"
urgent-label = "ci:urgent"
mode = "serial"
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

The extension statically declares `[governance.protection] strict = true`, which
`fm workflow.configure` (and the CI `govern` job) applies to the default branch
so GitHub/GitLab require PRs to be up to date with `main` before merging.

During each tick, `queue_tick` also enforces freshness directly:

- Checks `repo.pr.is_behind` in addition to forge mergeability state, updating
  any behind-base head with `repo.pr.update_branch` and waiting for fresh CI on
  the updated commit before merging.
- Pins `expected_head = pr.head_sha` on `repo.pr.merge_now`. If the branch head
  moved concurrently and the forge answers HTTP `409`, the queue leaves the PR
  queued and waits cleanly for CI on the new head on the next tick rather than
  merging an unverified commit or evicting spuriously.

## `[ci] main-check` and always-on `gate` narrowing verification

Enabling `queue` defaults `[ci] main-check` to `"never"` (overridable in
`workshop.toml` to `"if-unproved"` or `"always"`):

- **`"never"` (default with `queue`):** skips the `legs` and `check` jobs on
  `push` to `main` (avoiding redundant runner boot and test execution for trees
  the serial queue already proved green on up-to-date PR heads). `gate` still
  runs on `main` (`if: always()`), runs `<0.1s` narrowing verification in
  `ci.fold` against `refs/workshop/proved/trees`, and promotes the proved test
  and coverage records directly to `main`.
- **`"if-unproved"`:** runs `legs` on `push` to `main`, verifies narrowing, and
  skips `check` when HEAD's exact tree is already proved across all required
  legs.
- **`"always"`:** runs `legs` and `check` on every push to `main` while still
  verifying narrowing when `queue` is enabled.

Whenever `queue` is enabled — including under default `main-check = "never"` —
`gate` (`ci.fold`) verifies on every push to `main` that HEAD's git tree SHA is
recorded in `refs/workshop/proved/trees` across every configured `main` leg. If
an unproved commit lands (for example after a `--bypass-queue` merge or a broken
branch-protection rule), `gate` fails loudly naming the commit, tree SHA, and
missing legs. Non-queue workspaces never run this narrowing assertion, and
manual `workflow_dispatch` runs on `main` always run the full gate.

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
  tier and current classified state (`ready`, `behind`, `waiting`, `held`,
  `conflict`, `red`).
- `fm queue.add [--pr=VALUE] [--urgent]` — add the normal or urgent queue label
  to a pull request (this branch's open PR when omitted).
- `fm queue.drop [--pr=VALUE]` — remove any queue labels from a pull request
  (this branch's open PR when omitted).
- `fm queue.tick` — run one deterministic step of the serial merge queue:
  evict conflicting or red entries with an explanatory comment, update a
  behind-base head, wait on pending CI or review holds, and merge green
  up-to-date heads before advancing to the next queued PR.
- `fm queue.watch [--interval=N]` — poll `queue.tick` repeatedly on `[queue]
  poll-seconds` (default `15`) until interrupted; useful for local or offline
  queue driving.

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
