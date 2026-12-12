# Workflow verb tightening and closure-scoped unrecorded test narrowing

Status: in progress 2026-12-12 (Phase 1 done). Consolidates the branch/worktree/PR verb
surface from `livery-extensions-workflow`, `livery-extensions-issues`,
and `livery-workshop`, and eliminates redundant re-runs of `unrecorded`
pytest items when nothing in their dependency closure changed.

## Ground-truth contracts (do not violate)

1. **`fm start` never silently diverges from an open remote PR.**
   Naming a branch `<kind>/<slug>` that already exists unmerged on
   `origin`, or naming an open PR (`pr/<N>`, `!N`, or `#<N>` when `<N>`
   is a PR), checks out and tracks that remote head in a linked worktree
   rather than cutting a fresh branch from `origin/main`.
2. **`fm status` is read-only and works offline for local state.**
   `fm status --all` (and `fm status` on `main`) never mutates git refs,
   worktrees, or forge state. When the forge is unreachable or no token
   is configured, it still prints every local worktree and branch with a
   clear note that forge state was skipped.
3. **Destructive cleanup stays explicitly separated from safe sweep.**
   `fm finish` never removes dirty, unpushed, or unmerged work; only
   `fm abandon` closes an open PR and deletes unmerged branches.
4. **Unrecorded fallback fails closed.**
   An `unrecorded` proved pytest item may skip only when its recorded
   coarse fallback fingerprint (package dependency closure for package
   tests, full tree for root `tests/`, plus lock/config and installed
   distributions) matches the current checkout byte for byte. Legacy
   records lacking a fallback fingerprint, or checkouts with
   `[tests] unrecorded-fallback = "never"`, always re-run.
5. **Every forge behaves the same.**
   PR lookup, owner resolution (`Issue.assignees` -> `PullRequest.author`),
   and remote checkout work identically across GitHub, Gitea, GitLab, and
   `FakeForge`.
6. **Fallbacks and refusals are tested first.**
   Every refusal and offline/fallback path is written and tested before
   the happy path.

## Phases

Each phase lands alone, gate-green, in a day or two.

### Phase 1: Remote PR/branch continuation in `fm start` and unified `fm status` board

Status: done 2026-12-12.

**Deliverables:**
- `packages/extensions/workflow/_start.py`, `packages/extensions/issues/_tasks.py`, and `packages/workshop/contract.toml`:
  - Support configurable worktree placement in `worktree_home(root)`:
    honour `WORKSHOP_WORKTREE_HOME` env var first, then optional
    `[workspace] worktrees-dir` in root `workshop.toml` (relative paths
    resolved against the main checkout root, absolute paths used as-is),
    falling back to `<footman.data_dir()>/worktrees/<repo>`.
  - Update `start_branch` / `start_here` so `fm start <kind>/<slug>` checks
    `origin/<kind>/<slug>` after `fetch_base`: when an unmerged remote
    branch exists (and no local branch holds it yet), create a tracking
    branch from `origin/<kind>/<slug>` into the worktree instead of
    branching from `origin/main`.
  - Accept open PR references in `fm start`: explicit `pr/<N>` and `!<N>`
    on every forge (GitHub, Gitea, GitLab), plus bare `<N>` / `#<N>` on
    GitHub and Gitea when `repo.pr.get(N)` finds an open PR (falling
    through to issue `#<N>` otherwise). Fetch the PR's head branch
    (supporting both same-repo and fork PRs via `refs/pull/<N>/head` or
    `refs/merge-requests/<N>/head`), create or re-enter its linked
    worktree, and provision it.
- `packages/workshop/_pr_worktree.py`:
  - When `fm --pr=<N>` finds no local worktree for PR `#<N>`, point its
    refusal message directly to `fm start pr/<N>`.
- `packages/extensions/workflow/_submit.py` (and `_verdict.py` / `_sweep.py`):
  - Add `--all` to `fm status`, and make bare `fm status` on `main` (with
    no `--pr`) render the workspace board instead of refusing "no open
    pull request for main".
  - Render one aligned table covering every local worktree, every local
    unmerged branch, and every open forge PR not yet checked out locally:
    - `REF / WORKTREE`: branch name and worktree path (or `(remote only)`).
    - `PR`: `#<N>` or `-`.
    - `OWNER`: linked issue assignee(s) when present (parsed from
      `<kind>/<issue>-<slug>` or `Closes #<issue>`), else `PullRequest.author`,
      else `(unassigned)`.
    - `TREE`: `clean`/`dirty`, ahead/behind `main`, ahead/behind `origin`.
    - `STATE`: `merged`, `queued (#pos)`, `CI running`, `CI red`, `CI green`,
      `conflict`, `local only`.
    - `NEXT`: concrete `fm` verb (`fm finish`, `fm start pr/<N>`,
      `fm rebase`, `fm ci.logs --pr=<N>`, `fm submit --armed`).
  - Keep `fm status --pr=<N>` and `fm status` on a feature branch
    unchanged (single-PR exit codes preserved).

**Acceptance:**
- [x] `fm test packages/extensions/workflow packages/extensions/issues packages/workshop` exits 0, including tests written first for:
  - [x] `test_start_tracks_existing_remote_branch_instead_of_diverging_from_main`
  - [x] `test_start_pr_ref_checks_out_remote_pr_into_worktree_across_forges`
  - [x] `test_start_number_resolves_open_pr_before_issue_and_refuses_closed_pr`
  - [x] `test_status_all_and_status_on_main_list_worktrees_branches_prs_and_owners`
  - [x] `test_status_all_works_offline_when_forge_is_unavailable`
- [x] `fm check` exits 0.

### Phase 2: Consolidate branch-update verbs, add `commit --amend`, and polish `submit`

Status: proposed 2026-12-11.

**Deliverables:**
- `packages/workshop/_rebase.py` and `packages/workshop/_sync.py`:
  - Add `--merge`, `--continue`, and `--abort` to `fm rebase`:
    - `--merge` performs the merge-based bring-current path (formerly
      `fm integrate`) with receipt/generated-file auto-heal.
    - `--continue` re-runs generated-file auto-heal on the current rebase
      stop before invoking `git rebase --continue`, so multi-commit
      rebases stay inside `fm`.
    - `--abort` aborts an in-progress rebase cleanly.
  - Retire top-level `fm integrate` cleanly in favor of `fm rebase --merge`,
    updating every error hint, doc reference, and test that named `integrate`.
- `packages/extensions/workflow/_commit.py`:
  - Add `--amend` to `fm commit`, refusing when `HEAD`'s commit has
    already landed in a merged PR on the forge or on `main`.
- `packages/extensions/workflow/_submit.py`:
  - When reusing an existing open PR and `--title`, `--body`, or
    `--sync-pr` is passed, update the PR's title/body on the forge
    (`repo.pr.update(...)` / `edit`) instead of silently ignoring them.
  - Default `fm submit`'s watch `--timeout` to `3600` when the `queue`
    extension is active (`1800` otherwise) so batched PRs do not time out
    mid-batch.
  - When post-merge worktree cleanup succeeds and the primary checkout is
    clean on `main`, fast-forward `main` to `origin/main` automatically
    (printing one status line; never touching a dirty `main`).

**Acceptance:**
- [ ] `fm test packages/workshop packages/extensions/workflow packages/forge` exits 0, including tests written first for:
  - [ ] `test_rebase_merge_continue_and_abort_heal_generated_files`
  - [ ] `test_commit_amend_updates_head_and_refuses_merged_commit`
  - [ ] `test_submit_updates_existing_pr_metadata_and_defaults_queue_timeout_to_3600`
  - [ ] `test_submit_post_merge_cleanup_fast_forwards_clean_main`
- [ ] `fm check` exits 0.

### Phase 3: Closure-scoped fallback for `unrecorded` proved pytest items

Status: proposed 2026-12-11.

**Deliverables:**
- `packages/workshop/src/livery/workshop/_proved.py` and `contract.toml`:
  - Extend `ItemReadSet` with optional `fallback_fingerprint: str = ""`
    (serialized only when non-empty, preserving full backward
    compatibility with existing `proved` / `proved-local` records).
  - Add `[tests] unrecorded-fallback` contract key in root `workshop.toml`
    with values `"closure"` (default), `"tree"`, and `"never"`.
  - Add `unrecorded_fallback_fingerprint(root, item, *, mode="closure")`
    that computes:
    - For an item belonging to a workspace package `P` under `"closure"`:
      SHA-256 over `P`'s full directory tree, each transitive
      `[[depends]]` package's directory tree excluding `tests/` and
      `docs/` (mirroring `coverage`'s `closure_id` from PR #2142), root
      config/lock files (`pyproject.toml`, `uv.lock`, `pytest.toml`,
      `workshop.toml`), and the item's recorded `dists` / installed
      environment digest.
    - For an item outside any package (root `tests/`) or under `"tree"`:
      SHA-256 over the full tracked workspace tree plus dirty working
      files and lock/config files (still skips whenever the tree is
      unchanged, such as `fm check` -> `fm commit` -> `fm submit`).
  - Update `_item_read_set_matches_cached` so when `read_set.unrecorded`
    is True, mode != `"never"`, and `read_set.fallback_fingerprint`
    matches the current computed fingerprint, the item is treated as
    proved green; otherwise it re-runs with the existing mismatch reason.
- `packages/extensions/pytest/src/livery/extensions/pytest/_runner.py`:
  - Populate `fallback_fingerprint` whenever `raw.unrecorded` is True and
    pass the workspace's configured `unrecorded-fallback` mode into
    selection.
- Repo test audit (targeted cleanup, separate or same phase):
  - Audit the ~15 currently-unrecorded test files (`packages/footman`,
    `packages/toolroom`, `packages/toolroom-env`,
    `packages/extensions/pytest`, `packages/extensions/python`) and
    preserve `LIVERY_OBSERVER` in tests that stripped `env` only
    incidentally, leaving `unrecorded` strictly for tests that
    intentionally exercise `python -I`, clean environments, or `SIGKILL`.

**Acceptance:**
- [ ] `fm test packages/workshop packages/extensions/pytest` exits 0, including tests written first for:
  - [ ] `test_unrecorded_item_skips_when_package_closure_is_unchanged`
  - [ ] `test_unrecorded_item_reruns_when_own_package_or_dependency_changes`
  - [ ] `test_unrecorded_item_in_root_tests_skips_only_on_identical_tree`
  - [ ] `test_unrecorded_fallback_never_and_legacy_records_always_rerun`
- [ ] Re-running `fm check` immediately after a green `fm check` (or running
  `fm submit` right after `fm check` + `fm commit`) reports 0 unrecorded
  items re-run.
- [ ] `fm check` exits 0.

## Temporary, replaced by

None.

## Decision record

- 2026-12-11, Willem: tighten the worktree/PR/branch verb surface, show
  issue/PR owner on the workspace status overview, and investigate
  eliminating redundant re-runs of `unrecorded` proved pytest items.
- 2026-12-12, Willem: retire top-level `fm integrate` cleanly in favor of
  `fm rebase --merge` (no deprecated alias), resolving Open #1.
- 2026-12-12, Willem: make worktree root placement configurable
  (`WORKSHOP_WORKTREE_HOME` / `[workspace] worktrees-dir`, defaulting to
  `<footman.data_dir()>/worktrees/<repo>`), resolving Open #2.
- 2026-12-12, Willem: default `[tests] unrecorded-fallback` to `"closure"`
  so `unrecorded` package tests only re-run when their own package,
  declared `[[depends]]` closure, or root lock/config changes, resolving
  Open #3.

## Open

1. ~~**Retire `fm integrate` cleanly vs keep a hidden alias?**~~ **Resolved
   2026-12-12 (Willem):** retire cleanly now; no hidden alias.
2. ~~**Worktree root location:**~~ **Resolved 2026-12-12 (Willem):**
   configurable via `WORKSHOP_WORKTREE_HOME` and `[workspace] worktrees-dir`,
   defaulting to `<footman.data_dir()>/worktrees/<repo>`.
3. ~~**Default `unrecorded-fallback` mode:**~~ **Resolved 2026-12-12
   (Willem):** default `"closure"` (package + declared `[[depends]]`
   closure; `"tree"` for root `tests/`; `"never"` as opt-out).
