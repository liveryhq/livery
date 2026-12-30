# Work-loss prevention and checkout, sync, env, and lodge safety

Status: active

Supersedes Phases W1, W2, W3, W5, and W7 of the retired
`20261221-work-loss-and-library-safety-plan.md` and folds in all remaining
checkout, sync, fragment-render, env-file, and lodge safety items from the
2026-12-15 repository review (`G3`, `W1`-`W9`, `M12`, `WD9`, `SE1`-`SE5`,
`SE7`-`SE11`, `RD2`, `RD3`, `RD5`, `RD7`, `RD9`-`RD11`, `D5`, `D8`, `DC3`,
`DA8`, `FC10`, `LG2`, `LG3`, `LG5`-`LG12`). Core library and runner internals
(`livery.git`, `livery.forge`, `extensions/agents`, `livery.footman`) are
planned in `notes/20261229-runner-git-and-forge-hardening-plan.md`. Workflows
follow `notes/20260830-development-workflows.md`.

## Ground-truth contracts (do not violate)

1. **No silent loss of local or remote-ahead work:** No workflow, sync, janitor,
   clean, or lodge verb may delete a branch, worktree, remote ref, untracked
   directory, or user-authored file region containing unmerged or uncommitted
   work without an explicit opt-in flag (`--discard` or `--reset`). Every refusal
   names the exact dirty path, local-only commit count, or remote-ahead SHA and
   the recovery or override command.
2. **One shared lost-work guard across workflow and issues (`1a-1`):**
   `fm abandon`, `fm issue.stop`, `fm issue.close`, post-merge `_tidy_tree`, and
   `fm janitor` (`workflow._sweep`) share one implementation of
   `only_local_work` and `remote_ahead_work` in `livery.extensions.workflow` and
   perform all local/remote checks before mutating forge state (closing/unassigning
   issues) or deleting git refs.
3. **Conservative conflict auto-staging (`2a`):** Automatic conflict resolution
   stages strictly non-binary both-modified (`UU`) text files whose conflict
   markers have been completely removed. Binary files and tree-level conflicts
   (`DU`, `UD`, `AA`, `AU`, `UA`) remain unmerged until explicitly resolved by
   the user.
4. **Explicit `fm env.set` vs `fm env.unset` split (`3a`):** `fm env.set` always
   sets a variable (via `--value`, non-TTY stdin, `getpass` on TTY for secrets or
   `local`/`shared`/`ci` scopes, or visible prompt for non-secret `repo` scope)
   and never deletes on omitted `--value`. Deletion lives exclusively on
   `fm env.unset`. Env-file round-tripping never corrupts NUL escapes, `#`, `$`,
   quotes, backslashes, or `export KEY=val` lines.
5. **Non-destructive `fm lodge.create` by default (`4a`):** Re-running
   `fm lodge.create` against an already populated lodge refreshes local checkout
   metadata without force-pushing `main` or cancelling active CI runs unless
   `--reset` is explicitly passed, and refuses when `--into` overlaps a local
   source repository.
6. **Standalone bare `fm` execution and PEP 420 invariant:** Never create
   `livery/__init__.py`. Every task and gate runs as standalone bare `fm ...` or
   `fm -C=<worktree> ...`.

## Phases

### Phase 1: Shared lost-work guard across `submit`, `abandon`, `issue.stop`, `issue.close`, `janitor`, and `git.is_clean`

- Status: pending
- Depends on: none
- Deliverables:
  - **Untracked-directory visibility in `livery.git` (`G3`):** Pass
    `--untracked-files=normal` (instead of `--untracked-files=no`) in
    `git.is_clean` and `git.dirty_paths` in
    `packages/git/src/livery/git/_ops.py` so brand-new untracked directories
    (`new_pkg/foo.py`) register as dirty work everywhere.
  - **Verified merge before `_tidy_tree` and clean-tree check on `submit --fix`
    (`W1`, `W4`):** In
    `packages/extensions/workflow/src/livery/extensions/workflow/_submit.py`,
    gate `_tidy_tree()` after `follow_pull_request()` on
    `verdict.outcome == "merged"` and `pr.merged` inside `_tidy_tree()` so closed
    unmerged PRs, red CI, or `--wait` timeouts never delete the local branch or
    switch away. Refuse `fm submit --fix` up front when the working tree has
    pre-existing uncommitted or untracked changes before running `check --fix`,
    preventing unrelated edits from being swept into `git add -A`.
  - **Unified `only_local_work` + `remote_ahead_work` + `--discard` across
    `abandon`, `issue.stop`, and `issue.close` (`M12`, `W3`, `W5`):** Extract
    shared `only_local_work` and `remote_ahead_work` helpers in
    `livery.extensions.workflow` (`_abandon.py` / shared helper) and route
    `fm abandon`, `fm issue.stop`, and `fm issue.close`
    (`packages/extensions/issues/src/livery/extensions/issues/_tasks.py`)
    through them:
    1. Run all dirty-tree, local-ahead, and remote-ahead checks *before*
       unassigning or closing the forge issue (`W3`).
    2. Use `--force-with-lease=<branch>:<expected_sha>` when deleting remote
       branches and record the remote tip SHA in the close state record (`W5`).
    3. When invoked from inside the linked worktree being stopped or closed,
       `os.chdir(main_root)` before calling `git.worktree_remove` so removal does
       not fail mid-operation (`W3`).
  - **Safe orphan worktree sweeping (`W2`):** In
    `packages/extensions/workflow/src/livery/extensions/workflow/_sweep.py`,
    resolve relative `gitdir:` pointers against `tree` `(tree / raw).resolve()`
    and skip directory deletion whenever `gitdir` is missing or unreadable
    (standalone repository or damaged pointer) instead of calling
    `shutil.rmtree(tree)`.
- Acceptance:
  - `fm test --select=livery-git --select=livery-extensions-workflow --select=livery-extensions-issues`
    passes with regression tests covering untracked-only directories in
    `git.is_clean`, unmerged/timed-out `submit --wait`, `submit --fix` on a dirty
    tree, `issue.stop`/`issue.close` with dirty/unpushed/remote-ahead commits and
    `--discard`, CWD inside the removed worktree, and relative/missing `.git` in
    `_sweep.py`.
  - `fm check` passes.

### Phase 2: Workflow `start`, `follow`, `--no-close`, and `janitor` mount-gating hardening

- Status: pending
- Depends on: Phase 1
- Deliverables:
  - **Collision-free `worktree_home` and `_started_at` validation (`W6`):** In
    `packages/extensions/workflow/src/livery/extensions/workflow/_start.py`,
    disambiguate `worktree_home(root)` with a short canonical path hash suffix
    (or verified parent metadata) so two checkouts sharing `root.name` cannot
    collide under `<data_dir>/worktrees/`, and check `worktree_for(root, branch)`
    inside `_started_at` before reusing a matching directory name.
  - **Pre-flight checks before `issue.create`, retitled-issue branch reuse, and
    shell-safe hints (`W7`):** In `packages/extensions/issues/src/livery/extensions/issues/_tasks.py`,
    validate clean tree (when `not worktree`) and refuse closed target issues
    before creating a forge issue or mutating labels/assignees; look up existing
    branches by issue number (`_find_branch(root, work.number)`) before deriving
    a new slug so retitled issues resume their existing branch; and quote
    `display_ref` with `shlex.quote` in printed follow-up commands.
  - **Clean `follow` behaviour on `no-pr` and ahead local `HEAD` (`W8`):** In
    `packages/extensions/workflow/src/livery/extensions/workflow/_verdict.py`,
    exit cleanly with a clear message on `no-pr` instead of polling until
    timeout, and surface red remote CI runs even when local `HEAD` has unpushed
    commits ahead of `pr.head_sha` (reporting both the unpushed local commit and
    the failing remote check).
  - **`--no-close` updates on existing PRs and mounted-only workflow sweep
    (`W9`, `WD9`):** Pass `body_given` cleanly when `fm submit --no-close` runs
    on an already open PR so `Closes #N` can be removed on update, and return an
    empty `SweepReport` in `workflow._sweep.sweep` when `workflow` is not mounted
    in `[workspace] extensions`.
- Acceptance:
  - `fm test --select=livery-extensions-workflow --select=livery-extensions-issues`
    passes with tests for same-basename repo `worktree_home`, retitled issue
    resume, dirty-tree refusal before `issue.create`, `follow` `no-pr` and
    local-ahead red CI, `submit --no-close` PR body updates, and unmounted
    `workflow` sweep skip.
  - `fm check` passes.

### Phase 3: Rebase/merge conflict healing, `fm clean`, and `fm sync --offline` / post-rebase discipline

- Status: pending
- Depends on: Phase 1
- Deliverables:
  - **Merge-vs-rebase stage selection and safe `--skip` (`SE3`, `SE4`):** In
    `packages/workshop/src/livery/workshop/_rebase.py`, teach
    `_checkout_clean_base` to select index stage `2` (`--ours`, upstream target)
    during rebase and stage `3` (`--theirs`, incoming upstream target) during
    merge so `pyproject.toml`, `uv.lock`, `Cargo.lock`, and rendered files heal
    against upstream rather than discarding incoming dependencies on merge.
    Verify both `git diff --cached --quiet` and `git diff --quiet` before issuing
    `git rebase --skip` so unstaged working-tree edits are never dropped.
  - **Text-only `UU` conflict auto-staging (`SE2`, Ruling `2a`):** Restrict
    `_auto_stage_resolved_unmerged` in `_rebase.py` to non-binary both-modified
    (`UU`) index entries (`\x00` / git binary check) whose conflict markers have
    been removed; leave binary files and `DU`/`UD`/`AA`/`AU`/`UA` entries
    unmerged with an explicit message.
  - **`fm clean` index reset and exact removal accounting (`SE1`):** Update
    `packages/workshop/src/livery/workshop/_clean.py` to reset staged index and
    tracked working-tree modifications (`git checkout --` / `git reset --hard HEAD`
    after dirty-work confirmation semantics), pass `--no-empty-directory` or
    filter ignored-only directories from `git clean` previews, and count only
    paths actually removed rather than failing `unlink` attempts.
  - **Post-rebase `bring_current` and `sync --offline` (`SE9`, `SE10`):** In
    `packages/workshop/src/livery/workshop/_sync.py`, prevent `bring_current`
    from rebasing an already rebased feature branch back onto its stale
    pre-rebase `origin/<branch>` tracking ref, gate `ls-remote` and `push_force`
    behind `not offline`, and pass `--offline` to `uv lock --check` when
    `fm sync --offline` runs.
- Acceptance:
  - `fm test --select=livery-workshop` passes with dedicated tests for merge vs
    rebase stage selection, dirty working-tree `rebase --skip` refusal, binary
    and `DU`/`UD` unmerged preservation, `fm clean` staged-change reset and
    locked-file count accuracy, post-rebase `bring_current`, and zero network/git
    remote invocations under `fm sync --offline`.
  - `fm check` passes.

### Phase 4: Sparse-cone `fm sync`, fragment region preservation, residue safety, docs `.cache`, and lossless TOML/JSON rendering

- Status: pending
- Depends on: Phase 3
- Deliverables:
  - **Sparse-checkout package boundary in `deliver()` and `drift.check`
    (`RD2`):** In `packages/workshop/src/livery/workshop/_shipped_files.py`, skip
    out-of-cone unmaterialised package homes during `deliver()` and
    `drift.check` instead of `mkdir`-recreating directories excluded by git
    sparse-checkout.
  - **User region and corrupt receipt protection (`RD3`, `RD9`):** In
    `packages/workshop/src/livery/workshop/_fragment_engine.py`, preserve
    rendered files on disk (converting or leaving them unowned with a clear
    warning) whenever a withdrawn file or removed/renamed region contains
    non-default user content, and fail loudly on corrupt or conflict-marked
    `.workshop-rendered` JSON instead of returning empty `Receipts()`.
  - **Explicit-only `sweep_residue` and sibling `.cache` preservation (`SE11`,
    `DA8`):** Run `sweep_residue` only on explicit `fm sync` and `fm janitor`
    (never inside the implicit `@pre_tasks` `_ensure_synced` fast path), never
    treat `.env*` files as sweepable residue, and guard empty-directory pruning.
    In `packages/extensions/docs/src/livery/extensions/docs/_site.py`, stage and
    clean only Zensical's own cache subdirectory (`<root>/.cache/zensical` or
    per-plugin subpaths) so sibling caches like `<root>/.cache/clangd` survive
    `fm docs.build` and `fm docs.serve`.
  - **Provenance, `new.project`, JSON relocation, and TOML escaping (`RD5`,
    `RD7`, `RD10`, `RD11`, `D8`):**
    1. Restrict `_content_trees` / `extension-content` provenance classification
       in `_provenance.py` to packages containing `extension.toml`.
    2. Make `fm new.project` (`_new_project.py`) recover cleanly on an
       interrupted birth directory and wire or delete dead `_add_extension`.
    3. Place relocated JSON list items inside their target array rather than
       appending trailing lines outside JSON syntax in `_shipped_files.py`.
    4. Replace `json.dumps` in `toml_string` (`_contract.py` and `_sparse.py`)
       with an RFC-compliant TOML basic-string encoder emitting `\UXXXXXXXX` for
       non-BMP code points, escape project descriptions/names in starter
       `.jinja` templates, and validate `--namespace` as a Python identifier.
- Acceptance:
  - `fm test --select=livery-workshop --select=livery-extensions-docs` passes
    with tests covering sparse-cone `sync`/`drift.check`, edited fragment region
    withdrawal, corrupt `.workshop-rendered`, `@pre_tasks` skipping
    `sweep_residue`, `<root>/.cache/clangd` survival across `docs.build`, and
    emoji/quote TOML round-tripping via `tomllib.loads`.
  - `fm check` passes.

### Phase 5: Lossless `.env` parsing/writing, `fm env.set` vs `fm env.unset`, and Footman env-file alignment

- Status: pending
- Depends on: none
- Deliverables:
  - **Lossless env-file parser and writer (`SE5`, `SE8`, `D5`, `FC10`):** In
    `packages/workshop/src/livery/workshop/_envfile.py` and
    `packages/footman/src/livery/footman/_env_files.py`:
    1. Remove the `\x00literal\x00` sentinel replacement so `\0` escapes never
       produce corrupt NUL markers, and catch `UnicodeDecodeError` with a clear
       diagnostic naming the path.
    2. Strip leading UTF-8 BOM (`\ufeff`), accept `export KEY=VALUE` and spaces
       around `=`, and round-trip values containing `#`, `$`, `"`, `'`, `\`,
       whitespace, and leading `~` without truncation or corruption across both
       Workshop and Footman env loaders.
  - **Split `fm env.set` and `fm env.unset` (`SE7`, `DC3`, Ruling `3a`):** In
    `packages/workshop/src/livery/workshop/_env.py`:
    1. Make `fm env.set KEY [--value=...] [--scope=...]` always set `KEY`: use
       `--value` when passed, read piped stdin when stdin is not a TTY, prompt
       via `getpass.getpass` on a TTY for secret keys or `local`/`shared`/`ci`
       scopes (and visible `input` for non-secret `repo` scope), and refuse when
       neither `--value` nor interactive/piped input is available.
    2. Add `fm env.unset KEY [--scope=...]` as the sole deletion command.
    3. Update `docs/releases.md`,
       `packages/extensions/agents/src/livery/extensions/agents/content/rules.workshop.md`,
       and delivered agent rules via `fm sync` so every doc and rule uses
       `fm env.set` / `fm env.unset` accurately (retiring any nonexistent
       `--stdin` flag references).
- Acceptance:
  - `fm test --select=livery-workshop --select=livery-footman` passes with
    round-trip property tests for `\0`, `#`, `$`, quotes, backslashes, BOM, and
    `export KEY=val`, plus CLI tests for `fm env.set` (flag, piped stdin, TTY
    `getpass`) and `fm env.unset`.
  - `fm drift.check` and `fm check` pass.

### Phase 6: Idempotent `fm lodge.create` and lodge lifecycle/runner safety

- Status: pending
- Depends on: none
- Deliverables:
  - **Source-overlap refusal and non-destructive `fm lodge.create` (`LG2`,
    `LG3`, Ruling `4a`):** In
    `packages/lodge/src/livery/lodge/_lifecycle.py` and `_populate.py`, refuse
    when `into_path.resolve()` equals or overlaps a local `source` checkout. When
    the target lodge repository already exists, refresh local checkout metadata
    (`.repo.env.local`, remotes) without force-pushing `main` or cancelling
    in-flight runs unless `--reset` is passed.
  - **`lodge.up`, `lodge.rm`, naming, runner arch, logs, and PID safety (`LG5`,
    `LG6`, `LG9`-`LG12`, `#1200`):**
    1. Load existing `lodge.toml` settings (`mode`, `forge`, `runners`, `port`,
       `RunnerSpec` arch/emulation) in `lodge.up` and `restart_runners_host`
       unless explicitly overridden on the CLI (`LG5`, `LG9`).
    2. Require an explicit lodge name for `fm lodge.rm` when outside a lodge
       checkout, sweep `footman-<arch>` binary caches only when no other lodge is
       running, and enforce ASCII `[a-z0-9-]` slugs across `infer_repo_name` and
       `validate_name` (`LG6`, `LG11`).
    3. Stream `fm lodge.logs --follow` uncaptured (`capture=False`) and dispatch
       host-forge vs docker-runner log sources accurately (`LG10`).
    4. Record process start time alongside PIDs (and treat `PermissionError` on
       `os.kill` / process probes as alive rather than dead) in
       `lodge/_proc.py`, and verify runner binary/image digests (`LG12`).
  - **E2E harness runner names and bounded setup wait (`LG7`, `LG8`):** Align
    `packages/workshop-e2e/src/livery/workshop_e2e/_e2e.py` with `runner-01`
    naming and bound `_merge_setup`'s check-appearing wait under a hard deadline.
- Acceptance:
  - `fm test --select=livery-lodge --select=livery-workshop-e2e` passes with
    unit tests for `--into == source` refusal, idempotent `lodge.create` vs
    `lodge.create --reset`, `lodge.toml` preservation on `lodge.up`, `lodge.rm`
    outside a lodge checkout, `lodge.logs --follow` streaming mode, and PID
    reuse / `PermissionError` handling.
  - `fm check` passes.

## Temporary, replaced by

| Scaffold | Replaced by | Status |
| --- | --- | --- |
| None | - | - |

## Decision record

- **2026-12-21 (Ruling `1a-1`):** Unify all lost-work protection (`fm abandon`,
  `fm issue.stop`, `fm issue.close`, `_tidy_tree`, and `sweep`) onto shared code
  with `--discard`.
- **2026-12-21 (Ruling `2a`):** Auto-stage only non-binary both-modified (`UU`)
  text conflicts whose conflict markers were removed; leave binary and
  delete/modify or add/add conflicts unmerged.
- **2026-12-21 (Ruling `3a`):** `fm env.set` always sets (via `--value`, piped
  stdin, or interactive `getpass`); deletion lives exclusively on
  `fm env.unset`.
- **2026-12-21 (Ruling `4a`):** Make `fm lodge.create` idempotent by default on
  existing lodges and gate destructive re-seeding behind `--reset`.
- **2026-12-29 (Decision `4A`):** Replace
  `20261221-work-loss-and-library-safety-plan.md` with two cohesive domain plans:
  this checkout/workflow/sync/render/env/lodge safety plan and
  `notes/20261229-runner-git-and-forge-hardening-plan.md`.

## Open

None.
