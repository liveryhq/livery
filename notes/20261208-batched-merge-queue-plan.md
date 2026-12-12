# Batched and speculative merge queue

Status: Phases 1–5 merged on `main` 2026-12-09 (live multi-PR batched wave verified on `liveryhq/livery` via `#2106`/`#2107`/`#2108`; only live Docker container `queue-batched` rehearsal remains pending).
Follows `notes/20261206-merge-queue-and-core-vocabulary-plan.md` (Wave 3
complete, serial CI queue live on `liveryhq/livery`) and
`notes/20261207-queue-operations-and-loop-plan.md` (Phases 1–4 implemented).
Resolves Open #3 of `notes/20261206-merge-queue-and-core-vocabulary-plan.md`.

## Problem and what exists today

Read in the code on 2026-12-08:

- `packages/extensions/queue/` runs a deterministic **serial** merge queue
  (`mode = "serial"`, `label = "ci:queued"`, `urgent-label = "ci:urgent"`),
  executed in Tier 1 isolation via `queue.yml` (`uv run --isolated --no-project`
  + `python3 -I -m livery.extensions.queue._entry` under `environment: automation`,
  concurrency group `merge-queue`).
- Every queued PR lands strictly one at a time: when PR #1 merges, PR #2 becomes
  behind `main`, `queue_tick` calls `repo.pr.update_branch(2)`, waits for a full
  CI round-trip on PR #2, merges PR #2, then repeats for PR #3. At depth `N`
  (common during 10-agent waves), wall time scales as `O(N * T_CI)`
  and every PR pays full runner startup and cross-package check overhead after
  every single landing ahead of it.
- `packages/extensions/queue/extension.toml` declares `[governance.protection]
  strict = true`, which configures GitHub `required_status_checks.strict = true`
  and Gitea `block_on_outdated_branch = true` (with `enforce_admins = true` /
  `apply_to_admins = true`). GitLab Free has no strict branch toggle and enforces
  `only_allow_merge_if_pipeline_succeeds = true`.
- `packages/workshop/src/livery/workshop/_proved.py` already maintains:
  - Content-addressed step-level unit rows (`step_fingerprint`) and item-level
    observed read-sets (`ItemReadSet`, stored under `reads/<digest>.json` blobs)
    in `refs/workshop/proved/<base>/<leg>`.
  - `refs/workshop/proved/trees` (`ProvedTree(tree, branch, run, sha, legs, when)`),
    stamped by `ci.verdict` (`_stamp_green_tree` in `_ci_tasks.py`) and read on
    `push` to `main` by `_legs.py` (`_try_verified_main_early_out`,
    `verify_queue_main_narrowing`, `promote_main_from_proved_tree`).
  - `flaky_failing_units(root, head_sha, branch=...)`, already wired into
    `_engine.py` for 1 bounded rerun before red eviction.
- Today, `lookup_proved_rows` and `lookup_proved_item_rows` load only
  `(<current_branch>, leg)` and `(main, leg)` on non-`main` runs; a synthetic
  batch branch cannot yet reuse proofs already computed on its member PR branches.
- `packages/git/src/livery/git/_ops.py` already wraps `git merge-tree --write-tree`
  (`livery.git.merge_tree`), which computes a merged git tree purely in
  `.git/objects` without touching the working tree or index.

### Why livery's batched queue is distinct

Generic merge queues treat CI as a black box: combining `[A, B, C, D]` re-runs
the whole suite, bisecting on failure re-runs the whole suite again, and
preempting for an urgent fix throws away every completed check. Livery already
has content-addressed per-unit and per-item read-sets (`_proved.py`) and
tree-keyed proofs (`proved/trees`):

1. **Cross-branch proof reuse on synthetic batches.** When PR `A` (`packages/forge/`)
   and PR `B` (`packages/website/`) already ran their own PR `gate` and wrote
   `proved/<branch>/<leg>`, a batch branch `livery-queue/batch-<id>` combining
   `main + A + B` loads proved rows from `{batch, branch(A), branch(B), main}`.
   - **Disjoint PRs:** every unit and test item in `forge` whose `ItemReadSet`
     does not touch `website` matches `A`'s proved row; every unit in `website`
     matches `B`'s proved row; every untouched package matches `main`. Only units
     whose read-sets actually span both changes (such as workspace-wide
     `drift.check@.`, `docs`, or cross-package integration tests) execute, and
     `plan_legs` shrinks shards proportionally (down to 1 shard).
   - **Overlapping PRs:** any unit or test item in `B` whose `ItemReadSet` reads
     a file modified by `A` has a changed digest and is automatically selected on
     the combined tree `main + A + B`.
2. **Proof-preserving bisect and preemption.** When a failing batch `[A, B, C, D]`
   splits into `[A, B]` and `[C, D]`, the parent batch's passing units remain in
   `proved/<parent_batch>/<leg>` and are passed in the child batch's lookup bases.
   Likewise, when a `ci:urgent` PR `U` preempts an in-flight batch, completed
   unit proofs survive in `proved/` and are reused when the normal batch rebuilds
   on `main + U`.
3. **One forge-neutral engine across GitHub, GitLab, and Gitea.** Synthetic batch
   trees are built with pure-git object synthesis (`git merge-tree` +
   `git commit-tree`) inside Tier 1 isolation, pushed to `refs/heads/livery-queue/*`
   (the namespace every forge triggers CI on), and landed via each forge's own
   `repo.pr.merge_now`.

## Forge facts this plan relies on

Each fact must hold across all three forges and be backed by a deterministic test
or cassette before later phases depend on it.

| Fact | Forge | Source | Verified in |
| --- | --- | --- | --- |
| `on: push` triggers only on `refs/heads/*` matching `branches:`, never arbitrary `refs/workshop/*` refs | GitHub, Gitea, GitLab | Forge CI docs / existing workflows | Phase 1 |
| Pushing `refs/heads/livery-queue/*` with `FORGE_TOKEN` (PAT or GitHub App token, not `GITHUB_TOKEN`) triggers `ci.yml` on `push` | GitHub, Gitea, GitLab | GitHub Actions docs; local Gitea/GitLab containers | Phase 1 / Phase 4 |
| `pull_request_target` combined with a protected-branch `environment` fails with `startup_failure` on GitHub | GitHub | `packages/forge/docs/quirks.md` (2026-12-07) | Existing (`queue.yml` omits `pull_request_target`) |
| Under `strict = true` (`block_on_outdated = True`) + `enforce_admins = true`, `merge_now(B)` is refused with 405/409 as soon as `A` advances `main`, even when `B` already carries a green `gate` status | GitHub, Gitea | `_github.py:_protect_default_branch`, `_gitea.py:_protect_default_branch` | Existing (`queue` tests) |
| Under `strict = false` + `required_contexts = ("gate",)` (GitHub/Gitea) or `only_allow_merge_if_pipeline_succeeds = true` (GitLab), sequential `merge_now(A)`, `merge_now(B)`, `merge_now(C)` with `expected_head` succeeds back-to-back without `update_branch` when each PR head already has a green `gate` | GitHub, Gitea, GitLab | `_github.py:merge_now`, `_gitea.py:merge_now`, `_gitlab.py:merge_now` | Phase 1 / Phase 4 |
| Gitea Actions has no branch-scoped secrets (`scoped_secrets` unsupported); any push to a same-repo branch can read repository Actions secrets | Gitea | `notes/20261205-fork-pr-workflow.md`; `_security.py` | Existing (`test_workshop_security.py`) |
| `[skip ci]` in a squash commit body skips creating `on: push` workflow runs natively across GitHub Actions, GitLab CI, and Gitea Actions | GitHub, Gitea, GitLab | Forge CI docs; local Gitea/GitLab containers | Phase 1 / Phase 4 |
| `git merge-tree --write-tree --merge-base=<mb> <tip> <head>` + `git commit-tree` synthesizes a squash commit purely in `.git/objects` without touching the working tree, index, or hooks | Git >= 2.38 | `livery.git._ops.merge_tree` | Phase 1 |

## Ground-truth contracts (do not violate)

1. **Tier 1 isolation is never weakened.** `queue.yml` runs on `main` under
   `uv run --isolated --no-project` + `python3 -I` with `environment: automation`
   and **never** checks out PR files into a working tree, executes PR code, runs
   `setup.sh` or `tasks.py`, or runs git hooks on untrusted commits. Batch
   commits are synthesized strictly in `.git/objects` via `git merge-tree` and
   `git commit-tree`.
2. **Synthetic queue branches receive untrusted `minimal` access only.** A push
   to `refs/heads/livery-queue/**` runs only the `pull-request` verification jobs
   (`legs`, `check`, `docs`, `gate`). It **never** triggers `govern`, `pages`,
   release dispatch, janitor sweeps, `main` promotion, or any deployment
   `environment` (`govern`, `automation`, `pypi`) or protected CI variable.
   `fm security.check --offline` enforces this invariant statically on every
   rendered workflow.
3. **Fork PRs never touch upstream branches.** Fork PRs (`pr.is_fork`) always
   fall back to serial landing on all forges (never pushed onto a same-repo
   `livery-queue/**` branch), guaranteeing zero upstream token, secret, or
   cache exposure on every forge including Gitea.
4. **Main stays linear, forge-signed, and every landed PR reads Merged.** Each
   member of a green batch lands through `repo.pr.merge_now(..., expected_head=...)`
   in priority/FIFO order, preserving the PR's title as subject and body intact
   for `git-cliff` and `Changelog-At:`. Intermediate commits `M_1..M_{K-1}` append
   `[skip ci]` to the squash body so only the batch tip `M_K` runs `main` CI
   (with `govern --if-changed` diffing across all preceding `[skip ci]` commits
   in the batch, and partial-landing abort dispatching `ci.yml` on `main`). No
   bot push rewrites `main`, and the mechanism works identically with
   `[owners] approvals >= 1` and `enforce_admins = true`.
5. **Every commit on `main` is covered by `proved/trees` — with batch provenance
   explicit.** Under batched mode, the batch tip tree `T_K` is stamped as
   `kind = "direct"` and intermediate batch squash trees `T_1..T_{K-1}` (when not
   already directly proved) are stamped as `kind = "batch-member"` referencing
   `batch_tree = T_K`. On `push` to `main`:
   - `batch-member` trees (if run without `[skip ci]`) verify `batch_tree` is
     proved `direct` across all legs (`<0.1s`), skip `check`, and when already
     superseded on `origin/main` fast-exit `docs`/`pages`/`coverage`/`release`/
     `janitor` without premature promotion.
   - `direct` `T_K` verifies narrowing (`<0.1s`), promotes the batch's proved
     rows and `proved-parts` to `main` in one OID-preserving `git.merge_refs`
     push, and runs `docs`/`pages`/`govern`/`release`/`janitor` once for the
     whole batch.
   - Any commit landing on `main` with neither a direct nor valid batch-member
     stamp (for example a stale manual UI merge or `--bypass-queue`) fails
     `verify_queue_main_narrowing` loudly in `gate` (`<0.1s`, always on when
     `queue` is enabled).
6. **Zero forge-specific branching in `packages/extensions/queue/`.** Every forge
   operation goes through `livery.forge` (`Repository`, `PullRequests`, `Checks`)
   with `FakeForge` parity and recorded cassettes across GitHub, GitLab, and
   Gitea. Pure-git batch construction sits behind a `BatchBuilder` protocol so
   queue engine tests run in milliseconds with zero network or git subprocesses.
7. **Governance contributions stay pure static data.** Mode-conditional `strict`
   protection is resolved at `fm sync` time into `.workshop-governance.toml`;
   isolated `govern` never imports extension Python.
8. **Deterministic, idempotent, bounded recovery.** All batch state persists in
   `refs/workshop/queue/state` and on the forge — never in runner memory.
   Re-running `queue_tick` twice with no external change is a no-op. Flaky
   retries are capped at 1 rerun per batch `tip_sha`. Cross-PR textual conflicts
   cut the batch without falsely evicting a PR that merges cleanly onto `main`
   alone.
9. **Fallbacks and refusals are tested first.** Every refusal, security guard,
   conflict split, mid-landing race, stale head, flaky retry cap, bisect, and
   urgent preemption path is written and tested before the green path.

## Architecture and design

### Batch lifecycle (combined batch + prefix-first bisect)

1. **Eligibility & ordering:** Open PRs targeting `main` carrying `urgent-label`
   or `label`, ordered urgent-first, then `label_applied_at` ascending, then
   `created_at`, then `pr.number` (identical to serial mode).
   - Batch admission preserves strict FIFO order so earlier PRs are never
     starved or reordered: collect the longest ready prefix of up to
     `max-batch-size` PRs in the same priority tier (urgent PRs never share a
     batch with normal PRs so a bad normal PR cannot delay an urgent fix or
     release PR). Every PR must always pass its own narrowed PR `gate` before
     joining a batch (pre-check is always on), carry no review or governance
     hold (`_review_hold`), not be a draft, and not be a fork PR (fork PRs
     fall back to serial landing). Any PR with a merge conflict against `main`
     is evicted immediately so it does not block PRs behind it.
   - If the prefix has length 1 and PR #1 is already up-to-date with `main` and
     green, **fast-path land immediately via `merge_now`** — zero settle wait
     and zero synthetic batch branch needed!
   - Otherwise, when starting a fresh non-urgent, non-bisect batch with fewer
     than `max-batch-size` ready PRs and `batch-window-seconds > 0` (default
     `10`, bounded `0..60`), wait `batch-window-seconds` inside the already-booted
     `queue.yml` runner and re-read open queued PRs once to coalesce bursts
     submitted seconds apart (zero extra billed minutes on 1-minute billing,
     zero timer/cron dependency).
   - A lone behind-`main` PR runs as a 1-PR batch on `livery-queue/batch-<id>`
     (reusing its proved units, never mutating the author's PR branch or
     dismissing approvals).
2. **Pure-git batch synthesis (`_batch.py`):**
   - Fetch `main` and each member PR's `head_sha` (via `repo.pr.head_ref(n)`).
   - Starting from `tip = main_sha`, for each PR `k` in the candidate prefix:
     - Compute `mb = merge_base(main_sha, pr_k.head_sha)`.
     - Verify `merge_tree(main_sha, pr_k.head_sha, merge_base=mb)` first if
       `merge_tree(tip, pr_k.head_sha, merge_base=mb)` conflicts:
       - If PR `k` conflicts against `main` alone -> evict PR `k` immediately as
         `evicted-conflict` and continue with PR `k + 1`.
       - If PR `k` merges cleanly onto `main` alone, but conflicts against `tip`
         (a cross-PR textual conflict with an earlier batch member) -> **stop
         growing the batch at `k - 1`** and leave PR `k` queued for the next batch!
     - Otherwise synthesize commit `M_k = commit_tree(T_k, parent=tip, message=pr_k.title)`
       purely in `.git/objects`, recording `expected_tree = T_k`.
   - Compute deterministic `batch_id = sha256(base_sha + [(pr.number, pr.head_sha)...])[:12]`
     and push `tip` to `refs/heads/livery-queue/batch-<batch_id>` using
     `FORGE_TOKEN`.
   - Write the batch manifest to `refs/workshop/queue/batches/<batch_id>.json`
     (containing `base_sha`, `branch`, `members`, `member_bases`, `parent_batch`,
     `expected_trees`) and active slot state to `refs/workshop/queue/state`.
3. **Narrowed batch CI execution (`ci.yml` on `push` to `livery-queue/**`):**
   - `ci.yml` runs `legs`, `check`, `docs`, `gate` with `pull-request`-equivalent
     access (no `govern`, no `pages`, no release dispatch, no protected
     environments).
   - `plan_legs`, `decide_units`, and `shadow_select_items` read the batch
     manifest for `refs/heads/livery-queue/batch-<id>` and pass
     `extra_bases = (*member_branch_slugs, *(parent_batch_slug,))` alongside
     `batch_slug` and `main`.
   - Every step unit and test item whose fingerprint / `ItemReadSet` already
     proved green on `main`, on any member PR branch, or on the parent batch
     skips automatically; `plan_legs` shrinks shards to match the remaining
     selected items.
   - When `gate` finishes green, `_stamp_green_tree` stamps:
     - `T_K` as `ProvedTree(kind="direct", branch=batch_slug, ...)`, and
     - each intermediate `T_1..T_{K-1}` (not already present as `direct` in
       `proved/trees`) as `ProvedTree(kind="batch-member", batch_tree=T_K, ...)`.
4. **Landing (mode-aware static `strict = false` + `[skip ci]` on `M_1..M_{K-1}`):**
   - `queue.yml` wakes via `workflow_run` (`ci` completed), sees the batch's
     `tip_sha` is green, transitions state to `"landing"`, and merges each member
     in order (`i = 1..K`):
     - Verify `repo.branch_sha(base)` equals the expected `main` tip (initially
       `base_sha`, then each previous merge's `merged_sha`). If `main` moved
       out-of-band, stop landing the remaining members, dispatch `ci.yml` on
       `main` if `>= 1` intermediate `[skip ci]` commit already landed, clean up
       the batch branch, and let the next tick re-batch the remaining PRs on new
       `main`.
     - Append `[skip ci]` to the squash body for intermediate commits
       `i < K` (omitting it on the batch tip `i == K`) and call
       `repo.pr.merge_now(pr.number, title=pr.title, message=body,
       expected_head=pr.head_sha)`.
     - If `merge_now` returns 409 (PR head moved since batch started), stop
       landing from this PR onward, dispatch `ci.yml` on `main` if `>= 1`
       intermediate commit already landed, clean up, and re-batch.
   - Delete `refs/heads/livery-queue/batch-<id>` and clear the active slot in
     `refs/workshop/queue/state`.
   - On `main`: `M_1..M_{K-1}` boot zero runners; `M_K` hits `direct` `T_K`
     (verifies `<0.1s` narrowing, promotes proved rows + `proved-parts` from
     `batch_slug` to `main`, builds/deploys `docs` + `pages`, runs `govern`
     diffing `M_0..M_K` across the skipped commits, checks `release`, and sweeps
     `janitor` once for the entire batch). If any `batch-member` commit ever
     runs `ci.yml` without `[skip ci]`, it verifies `batch_tree` and fast-exits
     when already superseded on `origin/main`.
5. **Failure isolation (flaky check -> prefix-first binary bisect):**
   - If the batch's `tip_sha` is `red`:
     1. Check `flaky_failing_units(root, batch.tip_sha, branch=batch.branch,
        extra_bases=batch.member_bases)`.
        If every failing unit is already flagged flaky (`green > 0` and
        `red > 0` on the exact same fingerprint across batch, member, and `main`
        refs) and `not batch.flaky_retried` (and `attempts <= 1`), trigger 1
        `repo.checks.rerun`, set `flaky_retried = True`, and return `waiting`.
     2. If `len(members) == 1`: evict that PR as `evicted-red` (comment naming
        the failing check/units, strip queue labels), delete batch branch, clear
        state, and advance to remaining PRs.
     3. If `len(members) >= 2`: split at `mid = len(members) // 2` into
        `left = members[:mid]` and `right = members[mid:]`. Delete parent batch
        branch, keep `parent_batch = batch.branch` in the child's provenance
        manifest (its `proved/<parent_batch>/<leg>` rows linger 24h), and launch
        `left` immediately:
        - If `left` is green -> land `left` immediately, then re-batch `right`
          (plus any newly queued PRs) on the new `main`!
        - If `left` is red -> bisect `left` again until the single culprit is
          isolated and evicted, landing innocent earlier PRs first!
        - **Mutual interaction failures** (`A` green alone, `B` green alone,
          `A + B` red): `left = [A]` passes and lands, advancing `main` to
          `main + A`; next batch `[B]` runs on `main + A`, fails as size 1, and
          evicts `B` with a clear explanation. Strict FIFO fairness with zero
          special cases.
6. **`ci:urgent` preemption:**
   - If an urgent PR arrives while a normal batch is `"landing"`, let landing
     complete (~2–5s).
   - If an urgent PR arrives while a normal batch is `"running"` (CI in flight),
     call `repo.checks.cancel_run` on the batch's active run(s), delete the batch
     branch, and start an urgent-only batch immediately. Completed legs of the
     cancelled batch remain in `proved/` and are reused when the normal batch
     rebuilds after the urgent PR lands.
7. **Speculative parallel trains (Phase 5, layered on top):**
   - Activates `slots` in `refs/workshop/queue/state` (already stored as
     `slots: list[BatchState]` from Phase 3 with `max_slots = 1` in `"batched"`
     mode!) up to `max-speculative` slots (default `2`, configurable; sized for
     multi-engineer + AI teams where 6+ engineers and their agents keep queue
     depth continuously above `max-batch-size`, while respecting macOS runner
     queue contention measured on 2026-11-22).
   - Slot 1 builds `train-1 = main + B_1`; slot 2 builds `train-2 = train-1 + B_2`
     (inheriting `train-1` in `extra_bases` for proved-unit reuse) and runs CI
     in parallel with slot 1.
   - When `train-1` lands cleanly, `train-2`'s base equals `main` and `train-2`
     lands immediately with zero extra wait; if `train-1` fails or bisects,
     `train-2` cancels and rebuilds on `main` reusing unaffected proved units.

## Phases

Each phase lands alone, gate-green, in a day or two. Refusal and security tests
are written before happy-path tests in every phase.

### Phase 1: Forge & git primitives, `livery-queue/**` workflow isolation, and `fm security.check` guard

**Deliverables:**
- `packages/forge`:
  - Add `is_fork: bool = False` to `PullRequest` (`_types.py`), populated from
    head/base repo identity across `_github.py`, `_gitea.py`, `_gitlab.py`, and
    `testing/_fake.py`.
  - Add `Repository.branch_sha(branch: str) -> str | None` and
    `PullRequests.head_ref(number: int) -> str` (`refs/pull/{n}/head` on
    GitHub/Gitea, `refs/merge-requests/{n}/head` on GitLab) to `_protocol.py`,
    all three backends, and `FakeForge`, with conformance tests and cassettes.
- `packages/git`:
  - Extend `merge_tree(root, base, head, *, merge_base="")` to pass
    `--merge-base=<merge_base>` when given.
  - Add `commit_tree(root, tree, *, parents=(), message, author=None, committer=None)`
    synthesizing a commit object purely in `.git/objects` without touching the
    index or working tree.
- `packages/forge` (`_ci_actions.py`, `_ci_gitlab.py`, `_ci_types.py`) &
  `packages/workshop` (`_ci_generate.py`, `_points.py`, `_fold.py`, `_legs.py`,
  `_governance.py`, `_security.py`):
  - Tighten every merge-only / privileged condition in rendered workflows from
    bare `github.event_name == 'push'` to
    `github.event_name == 'push' && github.ref == 'refs/heads/main'` (and
    `$CI_COMMIT_BRANCH == "main" && $CI_PIPELINE_SOURCE == "push"` on GitLab)
    across `govern`, `pages`, `docs` site upload, `gate` merge-trigger
    promotion/release dispatch/janitor, and `main-check` early-out.
  - Add `queue_batch_branches: bool` to `CIWorkspaceSpec` (true when `[queue]
    mode` is `"batched"` or `"speculative"`), admitting `'livery-queue/**'` on
    `ci.yml` `on: push: branches:` (and `$CI_COMMIT_BRANCH =~ /^livery-queue\//`
    with `FORGE_WORKFLOW: ci.yml` in `.gitlab-ci.yml`) while strictly excluding
    every `environment:` / merge-only job from firing on `livery-queue/**`.
  - Support data-only conditional `strict` protection in `_governance.py` and
    `.workshop-governance.toml` (`strict-when-mode = ["serial"]` or equivalent
    pure-data rule resolved during `fm sync`, so isolated `govern` never imports
    extension Python).
  - Bump `govern`'s checkout `fetch-depth` (to `max_batch_size + 2`, min `20`)
    when `queue_batch_branches` is active, and teach `contract_changed(root)`
    in `_governance.py` (used by `_govern_entry --if-changed`) to walk back
    past any immediately preceding commits whose body carries `[skip ci]`
    (`M_{K-1}..M_1` to `M_0`) and diff `M_0..HEAD`, so governance edits in any
    batch member reconcile on `M_K` with pure git history.
  - Add an offline security check in `packages/workshop/src/livery/workshop/_security.py`
    that fails if any job carrying `environment:`, `FORGE_ADMIN_TOKEN`,
    `FORGE_TOKEN`, `PYPI_TOKEN`, or `pages` deploy can trigger on
    `livery-queue/**`.

**What this phase does not cover:**
- Batch state machine, batch branch pushing, or cross-branch proved-unit lookup
  (serial queue behaviour is unchanged).

**Acceptance:**
- [x] `fm test.pytest -- packages/forge/tests packages/git/tests packages/workshop/tests/test_workshop_security.py packages/workshop/tests/test_workshop_ci_model.py packages/workshop/tests/test_workshop_governance.py packages/workshop/tests/test_workshop_templates.py` exits 0 (762 tests: 498 forge, 172 git, 92 workshop), including refusal/security tests written first:
  - [x] `test_security_check_refuses_privileged_job_reachable_from_queue_branch` (`packages/workshop/tests/test_workshop_security.py`)
  - [x] `test_queue_branch_push_never_promotes_to_merge_trigger_or_govern` (`packages/workshop/tests/test_workshop_ci_model.py`)
  - [x] `test_contract_changed_walks_back_over_skip_ci_batch_commits` (`packages/workshop/tests/test_workshop_governance.py`)
  - [x] `test_commit_tree_and_merge_tree_never_modify_working_tree_or_index` (`packages/git/tests/test_git_ops.py`)
  - [x] `test_branch_sha_is_fork_and_head_ref_conformance` (`packages/forge/tests/test_pr_queue_primitives.py`, fake + cassettes for GitHub, GitLab, Gitea)
- [x] `fm sync --offline && fm drift.check && fm security.check --offline` exits 0 (`sync` 2.8s, `drift.check` 1.3s, `security.check --offline` 0.2s).
- [x] `fm check` exits 0 (`ok check (2m34s)`, all 327 units green across ruff, basedpyright, typecomplete, mypy, pyrefly, ty, layering, docstrings, drift, and full pytest suite).

---

### Phase 2: Cross-branch proved-unit reuse and batch-aware `proved/trees`

**Deliverables:**
- `packages/workshop/src/livery/workshop/_proved.py`:
  - Define public `BatchProvenance` record and `QUEUE_BATCHES: git.Series`
    (`refs/workshop/queue/batches`, `window=200`) with `write_batch_provenance`
    and `read_batch_provenance(root, branch, *, store=None)` exposed in
    `livery.workshop` so `packages/extensions/queue/` and CI jobs share one
    public schema with zero `private-reaches`.
  - Extend `lookup_proved_rows` and `lookup_proved_item_rows` to accept
    `extra_bases: Sequence[str] = ()` (and automatically resolve
    `extra_bases = (*prov.member_bases, *(prov.parent_base,))` when running on a
    `refs/heads/livery-queue/*` branch). Verify exact platform matching and
    flaky-unit refusal hold across all loaded bases (`green > 0 and red > 0`
    across any loaded ref still marks the unit flaky and refuses to skip it!).
  - Extend `flaky_failing_units` to accept `extra_bases: Sequence[str] = ()` so
    cross-branch proofs from member PR branches count toward flaky detection on
    a batch branch.
  - Add top-level **`fm ci.flaky`** (`--all`, `--json`) in `_ci_tasks.py` /
    `_proved.py`: aggregates green/red counts across refs (matching
    `flaky_failing_units`) and filters by default to **active** flakes whose
    flaky fingerprint/read-set still matches the current checkout (so fixing a
    flaky test clears it automatically once its fingerprint changes; `--all`
    shows historical resolved entries too).
  - Extend `ProvedTree` with backwards-compatible optional fields
    `kind: Literal["direct", "batch-member"] = "direct"` and
    `batch_tree: str = ""` (existing `proved/trees` rows without `kind` parse as
    `"direct"`).
  - Add `stamp_batch_proved_trees(root, *, tip_tree, member_trees, branch, run_id, sha, legs, store=None)`
    writing `tip_tree` as `"direct"` and each intermediate `member_trees` entry
    not already `"direct"` in `proved/trees` as `"batch-member"` pointing to
    `batch_tree = tip_tree`.
- `packages/workshop/src/livery/workshop/_legs.py`, `_fold.py`, `_ci_tasks.py`,
  `packages/extensions/coverage/` (`_union.py`), `packages/extensions/docs/`:
  - Prefetch `extra_bases` refs in `_prefetch_prefixes` during `plan_legs` so
    disjoint PRs shrink shards proportionally on `livery-queue/**` runs.
  - Teach `_stamp_green_tree` (`_ci_tasks.py`) to call `stamp_batch_proved_trees`
    when running on a `livery-queue/**` branch whose `BatchProvenance` lists
    `expected_trees`.
  - Teach `verify_queue_main_narrowing`, `_try_verified_main_early_out`, and
    `promote_main_from_proved_tree` (`_legs.py`) plus `gate` / `coverage.union` /
    `docs`:
    - On a `kind == "batch-member"` tree (safety net if an intermediate commit
      runs without `[skip ci]`): verify its referenced `batch_tree` exists in
      `proved/trees` with `kind == "direct"` across all `expected_legs`
      (failing loudly if missing or incomplete!), emit `skip_check=true`, skip
      `promote_proved_tree_to_main`, and when `HEAD` is already superseded by a
      newer commit on `origin/main` fast-exit `docs`/`pages`/`coverage.union`/
      `release`/`janitor` cleanly.
    - On a `kind == "direct"` tree: verify narrowing (`<0.1s`), promote proved
      rows and `proved-parts` to `main`, and run `docs`/`pages`/`coverage`/
      `release`/`janitor` once as today.

**What this phase does not cover:**
- Creating, landing, or bisecting batches in `packages/extensions/queue/`.

**Acceptance:**
- [x] `fm test.pytest -- packages/workshop/tests/test_workshop_proved.py packages/workshop/tests/test_workshop_proved_trees.py packages/workshop/tests/test_workshop_legs.py packages/workshop/tests/test_workshop_ci_diagnostics.py packages/extensions/coverage/tests` exits 0 (359 tests: 36 workshop + 323 coverage; `packages/extensions/docs/tests/test_docs.py` also 84/84 green), including refusal tests written first:
  - [x] `test_batch_member_without_proved_batch_tree_fails_queue_narrowing_loudly` (`packages/workshop/tests/test_workshop_proved_trees.py`)
  - [x] `test_flaky_unit_on_member_branch_is_never_skipped_on_batch_run` (`packages/workshop/tests/test_workshop_proved.py`)
  - [x] `test_disjoint_member_branches_narrow_batch_run_to_cross_cutting_units_only` (`packages/workshop/tests/test_workshop_legs.py`)
  - [x] `test_overlapping_member_branches_reselect_affected_items_on_batch_run` (`packages/workshop/tests/test_workshop_legs.py`)
  - [x] `test_batch_member_main_push_skips_check_without_premature_promotion_and_tip_promotes` (`packages/workshop/tests/test_workshop_proved_trees.py`)
  - [x] `test_ci_flaky_filters_to_active_checkout_and_clears_when_fingerprint_changes` (`packages/workshop/tests/test_workshop_ci_diagnostics.py`)
- [x] `fm sync --offline && fm drift.check && fm security.check --offline` exits 0 (`sync` 2.4s, `drift.check` 1.4s, `security.check --offline` 0.2s).
- [x] `fm check` exits 0 (verified after plan update).

---

### Phase 3: Batched queue engine (`mode = "batched"`), pure-git synthesis, landing, preemption, and bisect-on-red

**Deliverables:**
- `packages/extensions/queue/src/livery/extensions/queue/extension.toml`:
  - Expand `[contract.root.queue.mode]` `values = ["serial", "batched"]`.
  - Add `[contract.root.queue.max-batch-size]` (int, default `5`, min `1`) and
    `[contract.root.queue.batch-window-seconds]` (int, default `10`, bounded
    `0..60`). Pre-check is always on (no `pre-check = false` knob) and fork PRs
    always fall back to serial landing (no `batch-forks` knob).
  - Update `[governance.protection]` to use Phase 1's data-only conditional
    `strict` declaration (`strict = true` in `"serial"`, `false` in `"batched"`).
- `packages/extensions/queue/src/livery/extensions/queue/_batch.py`:
  - Define `BatchState`, `BatchMember`, `QueueState(slots: tuple[BatchState, ...])`
    (storing `slots` as a list from Phase 3 with `max_slots = 1` in `"batched"`
    mode — zero schema migration for Phase 5 and immediately ready for a future
    queue web UI!), `QUEUE_STATE: git.Series` (`refs/workshop/queue/state`,
    `window=50`), and `BatchBuilder` protocol
    (`synthesize(base_sha, members) -> SynthesizedBatch | ConflictResult`,
    `push_branch(branch, tip_sha)`, `delete_branch(branch)`).
  - Implement `GitBatchBuilder` using `livery.git` (`fetch`, `merge_tree`,
    `commit_tree`, `push_refspec` — zero working-tree checkout, zero hooks) and
    `FakeBatchBuilder` for millisecond deterministic unit tests.
- `packages/extensions/queue/src/livery/extensions/queue/_engine.py`, `_entry.py`,
  `_tasks.py`, `_hooks.py`:
  - Route `queue_tick` by `cfg.mode` (`"serial"` unchanged; `"batched"` invokes
    the batched state machine).
  - Implement batched tick transitions:
    - **Reconcile & stale cleanup:** detect moved `main`, moved PR head SHA,
      removed label, closed/draft PR, or newly acquired review hold -> cancel
      stale batch run, delete `livery-queue/*` branch, rebuild.
    - **Fork fallback:** route fork PRs (`pr.is_fork`) serially on all forges
      (never pushed onto `livery-queue/*`).
    - **Single-PR fast-path & in-runner settle window:** if only 1 PR is ready
      and already up-to-date with `main` and green, call `merge_now` directly
      without sleeping or pushing a batch branch. Otherwise, before launching a
      fresh non-urgent, non-bisect batch with `< max_batch_size` ready PRs and
      `batch_window_seconds > 0`, sleep `batch_window_seconds` inside the
      already-booted runner and re-list open queued PRs once to coalesce bursts.
      A lone behind-`main` PR runs as a 1-PR `livery-queue/batch-<id>` branch.
    - **Conflict classification during synthesis:** evict a PR that conflicts
      against `main` alone (`evicted-conflict`); cut the batch cleanly before a
      PR that conflicts only against an earlier batch member (leaving it queued
      without eviction).
    - **Consumer-repo Tier 1 `.workshop-rendered` healing:** on consumer
      repositories (where `livery-workshop` is installed as a pinned wheel
      rather than an editable checkout), when `git merge-tree` detects a
      cross-PR or base conflict strictly confined to `.workshop-rendered` files
      (and `workshop.toml` itself merged cleanly), Tier 1 `queue.yml` can safely
      regenerate those `.workshop-rendered` files purely from the merged TOML
      contracts using `main`'s isolated `python3 -I` `livery-workshop` (zero PR
      code execution), saving a batch split or eviction. `uv.lock` conflicts and
      editable-workshop repositories remain desk-side via `fm rebase` (preserving
      Tier 1 isolation).
    - **Sequential landing with `main` tip verification & `[skip ci]`:** verify
      `branch_sha(base)` matches expected tip before each
      `merge_now(..., expected_head=...)`; append `[skip ci]` to the squash body
      of `M_1..M_{K-1}` and omit it on `M_K`. If `main` moved out-of-band or a
      PR head raced mid-landing after `>= 1` merge, dispatch `ci.yml` on `main`,
      stop landing, and re-batch remaining members.
    - **Flaky-first red handling & prefix-first binary bisect:** check
      `flaky_failing_units(root, batch.tip_sha, branch=batch.branch,
      extra_bases=batch.member_bases)` first (bounded 1 rerun per `tip_sha`),
      evict size-1 culprit, or split `left = members[:mid]` /
      `right = members[mid:]` carrying `parent_batch = batch.branch` in
      `BatchProvenance`.
    - **`ci:urgent` preemption:** cancel `"running"` normal batch, run urgent
      PR(s) isolated from normal PRs, never interrupt `"landing"`.
    - **Observability & live follow:** extend `QueueStatusEntry`, `fm queue.status`,
      and `status.verdict` (`_hooks.py`) to display active batch id, batch role
      (`batch #1 [3 PRs, running]`, `bisecting`, `landing`), and position; add an
      optional `watch_sha: str = ""` field to `livery.workshop.Verdict` (defaulting
      to `pr.head_sha` in `follow_pull_request`) so `fm status --follow` and
      `fm submit --armed` seamlessly stream live batch/bisect CI job progress from
      the active `livery-queue/*` tip while a PR is inside a batch.

**What this phase does not cover:**
- Speculative parallel trains (Phase 5) or live-container e2e rehearsal (Phase 4).

**Acceptance:**
- [x] `fm test.pytest -- packages/extensions/queue/tests` exits 0 with coverage >= 90% (67 passed, 95.4% coverage on `packages/extensions/queue`), including refusal/fallback tests written first:
  - [x] `test_batched_cross_pr_conflict_cuts_batch_without_evicting_second_pr`
  - [x] `test_batched_base_conflict_evicts_conflicting_pr_and_continues`
  - [x] `test_batched_mid_landing_main_move_stops_dispatches_main_ci_and_rebatches`
  - [x] `test_batched_landing_appends_skip_ci_to_intermediates_only`
  - [x] `test_batched_settle_window_coalesces_burst_and_skips_on_fast_path_or_urgent`
  - [x] `test_batched_red_checks_flaky_units_once_before_bisecting`
  - [x] `test_batched_prefix_first_bisect_isolates_single_and_mutual_culprits`
  - [x] `test_batched_urgent_preempts_running_batch_but_not_landing_batch`
  - [x] `test_batched_fork_pr_always_falls_back_to_serial_on_all_forges`
  - [x] `test_batched_tick_is_idempotent_across_restarts`
- [x] `fm sync --offline && fm drift.check && fm security.check --offline` exits 0.
- [x] `fm check` exits 0.

---

### Phase 4: Local-forge e2e rehearsal (`--scenario=queue-batched`), docs, and dogfooding on `livery`

**Deliverables:**
- `packages/workshop-e2e/src/livery/workshop_e2e/_e2e.py`:
  - Add `--scenario=queue-batched`:
    1. Opens 4 PRs on the seeded repository: 2 disjoint healthy PRs, 1 PR with
       a cross-PR semantic failure (passes on its own branch, fails when
       combined with the first PR), and 1 `ci:urgent` PR queued mid-flight.
    2. Drives `queue.tick` end-to-end and asserts:
       - Urgent PR preempts and lands first.
       - Batch bisects cleanly, evicts only the semantic culprit with a clear
         comment and stripped labels, and lands both innocent PRs as linear
         squashes reading Merged.
       - Every `livery-queue/*` branch is deleted after settlement.
       - `proved/trees` carries direct + `batch-member` stamps and `main`'s
         post-merge runs execute zero check legs.
  - Offline `FakeForge` + real-git + real `queue_tick` rehearsal for both
    `gitea` and `gitlab`, plus live container verification against
    `fm forge.dev.up --with-docker`.
- `workshop.toml` (dogfooding on `livery`):
  - Enable `[queue] mode = "batched"` (inheriting `queue`'s default
    `[ci] main-check = "never"`, where `gate` still runs `<0.1s` loud
    `verify_queue_main_narrowing` on every push to `main`).
  - Run `fm sync` to regenerate `.github/workflows/ci.yml`,
    `.workshop-governance.toml`, and `CODEOWNERS`.
- Docs:
  - Update `packages/extensions/queue/docs/index.md` (batched queue flow,
    `[skip ci]` landing, settle window, bisect-on-red, urgent preemption, fork
    serial fallback, `fm ci.flaky`), `packages/workshop/docs/development-patterns.md`,
    and `packages/workshop/docs/security.md` (`livery-queue/**` minimal-access
    boundary).

**Acceptance:**
- [x] `fm test.pytest -- packages/workshop-e2e/tests` exits 0 (159 passed, 76.8% coverage on `packages/workshop-e2e`, including offline `queue-batched` rehearsals on `gitea` and `gitlab`).
- [ ] `fm ci.e2e --scenario=queue-batched` exits 0 on live local Gitea and
  GitLab containers (`fm forge.dev.up --with-docker`) *(pending live Docker
  container verification)*.
- [x] `fm docs.build` exits 0 with zero broken links or orphan pages (`No issues found`, 1038 pages).
- [x] `fm sync --offline && fm drift.check && fm security.check --offline && fm check`
  exits 0.
- [x] Post-merge live verification on `liveryhq/livery`: 3-PR wave (`#2106`,
  `#2107`, `#2108`) landed in 1 narrowed batch run (`48423346910` on
  `livery-queue/batch-0cfef079097a`: Ubuntu `3m19s`, Windows `3m27s`, macOS
  `7m25s`, `gate` `2m33s`) with zero HTTP 403s, `[skip ci]` on intermediates
  `5519b41805`/`c9caf96078`, 1 `main` push run (`48425378092`) executing zero
  check legs (`check` and `legs` skipped), and `livery-queue/*` deleted on
  `origin`.

---

### Phase 5 (after Phase 4 proves batched mechanics): Speculative parallel trains (`mode = "speculative"`)

Sequenced after Phase 4 proves single-slot batched mechanics cleanly on
`liveryhq/livery` and local-forge containers. Built specifically for larger
multi-engineer + AI teams (e.g. 6+ engineers and their AI agents keeping queue
depth continuously above `max-batch-size`), not gated solely on `livery`'s own
single-maintainer queue depth (`livery` may stay on `"batched"` or opt into
`"speculative"` based on macOS runner headroom).

**Deliverables:**
- `packages/extensions/queue/`:
  - Add `"speculative"` to `[contract.root.queue.mode]` and
    `[contract.root.queue.max-speculative]` (int, default `2`).
  - Activate multi-slot pipelining on Phase 3's `QueueState.slots` up to
    `max-speculative` slots (`slots[0] = main + B_1`,
    `slots[1] = slots[0].tip + B_2`, passing `slots[0].branch` in
    `slots[1]`'s `BatchProvenance.extra_bases`).
  - On `slots[0]` green landing: promote `slots[1]` to `slots[0]` (its base now
    equals `main`; if already green, land in the same tick!).
  - On `slots[0]` red / bisect / eviction / preemption: cancel downstream slots
    (`repo.checks.cancel_run`), delete their branches, and rebuild on new `main`
    reusing completed unit proofs in `proved/`.
  - Update `fm queue.status` and `status.verdict` to show slot numbers
    (`train #1 [3 PRs, running]`, `train #2 [2 PRs, speculative]`).
- `packages/workshop-e2e/`:
  - Add offline + live speculative-train coverage proving overlap landing on
    green and cascade-cancel + rebuild on slot-1 failure.

**Acceptance:**
- [x] `fm test.pytest -- packages/extensions/queue/tests packages/workshop-e2e/tests`
  exits 0 (82 queue tests at 95.9% coverage + 159 workshop-e2e tests at 76.0%
  coverage, including refusal/failure-mode tests written first for slot-1 red
  cancelling slot-2, slot-1 green immediately landing already-green slot-2,
  `max-speculative` cap enforcement, urgent preemption, mid-landing abort, and
  offline `gitea` + `gitlab` real-git rehearsals).
- [x] `fm check` exits 0.

## Temporary, replaced by

None — `main-check = "never"` already runs `<0.1s` loud narrowing verification
in `gate` (PR #2082), and `QueueState.slots` uses the multi-slot list shape
from Phase 3 with zero migration debt.

## Decision record

- **2026-11-21 (Willem, in `notes/20261009-merge-queue-plan.md`):** Main is
  linear with one squash commit per PR (title as subject), every landed PR reads
  Merged on its forge page, and the forge creates and signs the commit.
- **2026-12-06 (Willem, in `notes/20261206-merge-queue-and-core-vocabulary-plan.md`):**
  Build a forge-neutral merge queue as `packages/extensions/queue/` running in
  Tier 1 isolation (`uv run --isolated --no-project` + `python3 -I`,
  `environment: automation`), with pure static data governance contributions.
- **2026-12-07 (Willem, in `notes/20261206-merge-queue-and-core-vocabulary-plan.md`):**
  `[ci] main-check` defaults to `"never"` when `queue` is enabled, and explicit
  `main-check` in queue mode fails loudly if `proved/trees` narrowing does not
  hold on `main`. (Extended 2026-12-08 in PR #2082 so `gate` always runs `<0.1s`
  loud narrowing verification even under `main-check = "never"`.)
- **2026-12-07 (Willem, in `notes/20261207-queue-operations-and-loop-plan.md`):**
  Default labels are `ci:queued` and `ci:urgent`; automatic flaky reruns in
  `queue_tick` are capped at 1 per `head_sha`; `fm submit.merge` refuses without
  `--bypass-queue` when `queue` is listed.
- **2026-12-08 (Willem, design review):**
  1. **Landing under branch protection:** Mode-aware static `strict = false` in
     `.workshop-governance.toml` for batched/speculative modes (uniform 2–5s
     landing across GitHub, GitLab, Gitea). Follow-up: once the private GitHub
     App + App Manifest flow ships, add GitHub Repository Ruleset support so
     Web-UI `strict = true` stays enforced for humans with the private App as
     bypass actor.
  2. **Pre-check & lone behind-`main` PR:** Pre-check is always on (no
     `pre-check = false` knob — PRs must be green on their own before entering
     a batch). A lone behind-`main` PR runs as a 1-PR synthetic
     `livery-queue/batch-<id>` branch (never mutates author branches or
     dismisses approvals); an up-to-date lone PR fast-paths straight to
     `merge_now`.
  3. **Batch sizing, settle window, bisect & flaky visibility:** Default
     `max-batch-size = 5` and configurable `batch-window-seconds = 10`
     (in-runner settle bounded `0..60`, skipped on up-to-date fast-path / full
     batch / bisect / urgent), both tunable later via `ci.balance`
     (`BALANCE_PROPOSALS`). Prefix-first binary bisect + 1 bounded proof-based
     flaky rerun (`extra_bases=member_bases`), plus top-level `fm ci.flaky`
     listing active flakes matching the current checkout (clears automatically
     when fixed).
  4. **Intermediate `main` commits:** Append `[skip ci]` to the squash body of
     `M_1..M_{K-1}` and omit it on `M_K` (zero intermediate runners booted);
     bump `govern`'s checkout depth and walk `contract_changed` back over
     preceding `[skip ci]` commits (`M_0..HEAD`); dispatch `ci.yml` on `main`
     if landing aborts mid-batch; retain `batch-member` fast-exit as safety net.
  5. **Fork PRs:** Always fall back to serial landing on all forges (no
     `batch-forks` knob — external contributions stay off upstream branches).
  6. **State schema & Phase 5:** Store `slots: list[BatchState]` from Phase 3
     (`max_slots = 1` in `"batched"`). Ship Phases 1–4 first (dogfooding
     `"batched"` on `livery`), then build Phase 5 (`"speculative"`) for
     multi-engineer + AI team workloads (6+ engineers + agents).
  7. **Consumer-repo Tier 1 `.workshop-rendered` healing vs desk-side `fm rebase`:**
     On consumer repositories (pinned `livery-workshop` wheel, non-editable),
     Phase 3's Tier 1 `queue.yml` may heal cross-PR or base `git merge-tree`
     conflicts strictly confined to `.workshop-rendered` files (with a clean
     `workshop.toml` merge) purely from merged TOML contracts via `main`'s
     isolated `python3 -I` `livery-workshop` (zero PR code execution), avoiding
     unnecessary batch splits or evictions. `uv.lock` conflicts and
     editable-workshop repositories stay desk-side via `fm rebase` so Tier 1
     isolation is never weakened.
- **2026-12-09 (Phase 1 implementation notes):**
  - Data-only conditional `strict` protection is spelled
    `[governance.protection.strict-when]` (`key`, `default`, `values`) in
    `extension.toml` / `contract.toml`, resolved purely via `tomllib` at
    `fm sync` time into plain `strict = true` or `strict = false` in
    `.workshop-governance.toml`.
  - The Actions non-main-push guard is spelled
    `(github.event_name != 'push' || github.ref != 'refs/heads/main')`
    (De Morgan equivalent of `!(...)`) because a leading `!` starts a YAML tag.
- **2026-12-09 (Phase 2 implementation notes):**
  - `fm ci.flaky` (`collect_flaky_records` / `flaky_flow` / `ci_flaky`) already
    landed ahead of Phase 2 in PR #2096 (`c585c1985c`); Phase 2 verified its
    contract against the plan and added the named acceptance test
    `test_ci_flaky_filters_to_active_checkout_and_clears_when_fingerprint_changes`
    covering both item-level and unit-level clearing.
  - `BatchProvenance` stores `parent_batch` (with a normalized `parent_base`
    property) alongside `member_bases`, `extra_bases` (ready for Phase 5
    speculative trains), and `expected_trees` on `QUEUE_BATCHES`
    (`refs/workshop/queue/batches`, `window=200`, registered in `_series.BASE`),
    exported publicly from `livery.workshop`.
  - Coverage (`_record.py`, `_leg.py`, `_union.py`, `_tasks.py`) also resolves
    `BatchProvenance` on `livery-queue/**` pushes so disjoint batch runs carry
    member coverage parts without re-measuring or writing to `main`, and
    fast-exits on `batch-member` main pushes.
  - Superseded `batch-member` commits on `main` (`is_superseded_on_main`,
    failing closed on shallow clones) emit `skip_check=true` and
    `skip_docs=true`, skip promotion in both `promote_main_from_proved_tree`
    and defensively inside `promote_proved_tree_to_main`, and fast-exit
    `docs.build`, `docs.publish`, `coverage.union`, and merge-only `gate`
    entries (`docs.publish`, `workflow.release.dispatch`, `janitor`) via
    `run_point`.
- **2026-12-09 (Phase 3 implementation notes):**
  - Named the persistent multi-slot state dataclass `BatchQueueState(slots: tuple[BatchState, ...])`
    in `_batch.py` (serialized as `{"slots": [...]}` on `QUEUE_STATE` /
    `refs/workshop/queue/state`, registered via `store.series` query) to avoid
    colliding with the existing public `QueueState: TypeAlias` in `_engine.py`.
  - Consumer-repo Tier 1 `.workshop-rendered` conflict healing operates purely
    on `.git/objects` JSON blobs via key-level 3-way JSON merge + scratch
    `GIT_INDEX_FILE` (`git hash-object -w` + `read-tree` / `update-index` /
    `write-tree`), never executing PR code or touching the working tree, and
    refuses on editable-workshop repos, non-`.workshop-rendered` paths, or
    same-key conflicts.
  - Added `Verdict.watch_sha: str = ""` in `livery.workshop._verdict` and wired
    `follow_pull_request` (`packages/extensions/workflow/_verdict.py`) to stream
    live CI jobs from `verdict.watch_sha or pr.head_sha`.
- **2026-12-09 (Phase 4 implementation notes):**
  - Updated prefix-first binary bisect midpoint in `_batched.py` from
    `len(members) // 2` to `(len(members) + 1) // 2` (`ceil(n/2)`): keeps
    `n=2 -> 1` and `n=4 -> 2` identical and preserves strict `O(log n)`
    reduction while allowing odd-sized batches such as `[ok1, ok2, culprit]`
    (`n=3`) to bisect to `[ok1, ok2]` and land both innocent PRs together in
    one 2-PR green batch (`direct` + `batch-member` stamps in `proved/trees`,
    `[skip ci]` on `M_1`) before isolating and evicting `[culprit]`.
  - Implemented `--scenario=queue-batched` in `packages/workshop-e2e/_e2e.py`
    wiring `[queue] mode = "batched"` and `batch-window-seconds = 0` for the
    loop contract, using a cross-PR file-existence assertion in PR 3 so it
    passes alone and merges cleanly in git while failing semantically when
    combined with PR 1, and excluding `queue-batched` from `SETS["all"]` and
    combined serial+batched passes.
  - Dogfooded `[queue] mode = "batched"` in `workshop.toml`, regenerating
    `.github/workflows/ci.yml` (`branches: [main, 'livery-queue/**']`, `govern`
    `fetch-depth: 20`) and `.workshop-governance.toml` (`strict = false`). Live
    local-forge container (`fm ci.e2e --scenario=queue-batched`) and post-merge
    `liveryhq/livery` acceptance items remain open until Docker container and
    post-merge runs complete.
- **2026-12-09 (Phase 5 implementation notes):**
  - Extended `BatchState` with optional `extra_bases: tuple[str, ...] = ()`
    (persisted in `refs/workshop/queue/state` and propagated into
    `BatchProvenance.extra_bases`), populating each speculative slot with all
    upstream slot branches and their `member_bases` so parallel speculative
    trains immediately reuse both upstream PR proofs and upstream train proofs.
  - Extended `BatchBuilder.synthesize` with optional `main_sha`, `main_branch`,
    and `upstream_members` so speculative trains distinguish true `main` base
    conflicts (evict) from cross-PR conflicts against upstream slots (cut
    speculative tail without evicting or skipping FIFO order).
  - Preserved downstream speculative slots across the single bounded flaky
    rerun on slot 1 (cancelling them immediately if the rerun fails red and
    triggers bisect or eviction), and preserved single-slot `batched` role
    formatting (`batch #1 [...]`) while formatting multi-slot or
    `mode = "speculative"` slots as `train #1 [N PRs, running]` /
    `train #2 [M PRs, speculative]` with `QueueStatusEntry.slot`.
- **2026-12-09 (Live `liveryhq/livery` hardening & 3-PR wave verification):**
  - First live `mode = "batched"` ticks (`48392838395`, `48397761602`) caught
    three production issues fixed in PR `#2105` (`086e5fb34f`): `[ci.jobs.queue.queue]`
    declares `pushes = true` (so `actions/checkout` uses `FORGE_TOKEN` and
    GitHub Actions triggers `ci.yml` on `livery-queue/**` pushes) and
    `fetch = "full"` (`fetch-depth: 0` for exact `git merge-base` on behind-base
    PRs), `GitBatchBuilder.is_up_to_date` fetches missing PR heads on
    single-branch checkouts, and `_collect_ready_prefix` evaluates
    `_check_verdict` before `_review_hold` so GitHub's `mergeable_state = "blocked"`
    does not block pending/cancelled/red handling.
  - Verified live multi-PR wave (`#2106`, `#2107`, `#2108`) end-to-end on
    `liveryhq/livery` (`queue.yml` `48423216761` → `ci.yml` `48423346910` on
    `livery-queue/batch-0cfef079097a` → landing `48425276836` → `main`
    `48425378092` with zero check legs and zero leftover `livery-queue/*`
    branches).

## Follow-ups (after this plan)

- **GitHub App Manifest (`POST /settings/apps/new`) in `fm credential.setup` +
  GitHub Repository Ruleset bypass actor:** 2-click private GitHub App creation
  owned by the user's org, enabling Web-UI `strict = true` for humans in
  batched/speculative mode with the private App as ruleset bypass actor.
- **`ci.balance` queue tuning (`BALANCE_PROPOSALS`):** Read historical batch
  telemetry from `refs/workshop/queue/batches` to propose optimal per-repo
  `[queue] max-batch-size` and `[queue] batch-window-seconds`.
- **Per-repo queue web UI (`fm queue.ui` / static Pages dashboard / viewer-OAuth
  SPA):** Pure visual view + forge-API action layer reading `QueueState.slots`
  from `refs/workshop/queue/state`.

## Open

None — all design decisions resolved on 2026-12-08 (see `## Decision record`).
