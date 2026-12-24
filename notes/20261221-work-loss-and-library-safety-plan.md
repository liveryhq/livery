# Work-loss paths and remaining runner and library safety (Plan 4)

Status: active

Plan derived from `../livery-review/REVIEW.md` (*Work lost on an ordinary path* and *The runner and the libraries*) and `../livery-review/main/ledger.md` against `main` (`39d101996`, 2026-12-21). Five review items in these sections were already closed in Plans 1A, 1B, and 2 (`self.uninstall` uv failure handling, Footman `_pytest_plugin._restore_copies`, deployment-keyed `toolroom-env` views, `.repo.shared.env` `0o600` permissions, and `credential.setup --scope=desk` multiline App PEMs) and are omitted here.

## Ground-truth contracts (do not violate)

1. **One shared lost-work guard across destructive branch verbs:** Every verb that deletes a worktree, local branch, or remote branch (`fm abandon`, `fm issue.stop`, `fm issue.close`, post-merge `_tidy_tree`, and worktree `sweep`) judges uncommitted changes, untracked files, unpushed local commits, and remote-ahead commits through the same shared helpers in `livery.extensions.workflow` (`only_local_work` and `remote_ahead_work`). Destructive overrides share `--discard`; no verb silently destroys unpushed work or unmerged PRs with exit 0.
2. **No silent conflict resolution, empty-commit drop, or lockfile regression:** `fm rebase --continue` and `fm commit` (`prepare_merge_commit`) auto-stage only non-binary both-modified (`UU`) text conflicts whose markers were removed; binary and modify/delete (`DU`, `UD`, `AA`, `AU`, `UA`) conflicts stay unmerged until staged explicitly. `_checkout_clean_base` selects the base stage for the active operation (`--theirs` during a merge, `--ours` during a rebase). `_drive_rebase_loop` never invokes `git rebase --skip` while unstaged working-tree edits exist.
3. **Working-tree, sparse-cone, fragment-region, and cache hygiene never delete user files:** `fm clean` resets both index and working tree to `HEAD`, reports only actual removals, and never lists all-ignored directories it will not remove. `fm sync` never writes outside the active sparse cone, refuses corrupt `.workshop-rendered` manifests instead of overwriting them, and never deletes user-authored region content when a file is withdrawn, renamed, or skipped by a failed mount. `sweep_residue` never removes directories containing ignored `.env` files or newly created empty directories during unrelated commands. `docs.build` never moves or deletes non-Zensical entries inside `<root>/.cache/`.
4. **Env files parse and round-trip losslessly; `fm env.set` never deletes:** `_envfile.py` parses without null-byte sentinels, handles UTF-8 BOM and `export KEY=val`, quotes special characters (`#`, `$`, quotes, backslashes, leading `~`, whitespace) on write so values round-trip identically, and surfaces malformed/non-UTF-8 env files by name without breaking `fm env.*`. `fm env.set KEY [--value=...] [--scope=...]` always sets (prompting securely via `getpass` on a tty for secrets or reading piped stdin when `--value` is omitted); deletion lives exclusively on `fm env.unset KEY [--scope=...]`.
5. **Local lodge creation never mutates its source checkout or overwrites an existing lodge by default:** `fm lodge.create` refuses when the destination checkout resolves to or inside the source checkout, and refuses to force-push or cancel runs on an existing populated lodge repository unless `--reset` is passed explicitly.
6. **Strongroom locks and lifecycle operations are concurrency-safe and contained:** Strongroom ref locks publish lock metadata atomically and verify lock ownership before unlinking in `finally`. `sweep` never deletes objects referenced by concurrent writes or unique blobs left after `shed`; part-filled views and empty verified marks recover cleanly; `fetch_url` never recasts caller-body `OSError` as `Unreachable`; view links enforce resolved-path containment; view deletion keys on view identity rather than path alone; `Digest` and `Subject` constructors validate inputs on construction.
7. **Core libraries preserve user configuration, forge scope, typed CLI handles, and runner invariants:** `livery.git` respects `[includeIf]`, `GIT_CONFIG_COUNT`, `core.sshCommand`, and `GIT_SSH`, parses paths NUL-delimited, tolerates vanished refs mid-snapshot, uses per-writer scratch refs with backoff, and enforces `offline`/`ci_only` on drops. `livery.forge` stays stdlib-only at import time and scopes `find_by_head` to same-repo PRs when `head_repo` is omitted. `livery.toolroom` places keyword flags ahead of `--`/positionals where required, types valued help options accurately, scopes negations per subcommand, matches test answers colour-agnostically, and redacts secrets across error and verbose paths. Footman escalates process-group kills, detects `parallel()` cycles, waits on single-task stops, returns `int` values cleanly from `parallel()`, enforces `exclusive=True` and global `-j` bounds, isolates serial-lane `chdir`, and survives corrupt timing stores.
8. **Package boundaries and gate discipline stay intact:** `livery.forge` remains stdlib-only at import time, `livery.git` stays free of `livery.footman` runtime dependencies, `livery.lodge` stays free of `livery.workshop` runtime dependencies, no `livery/__init__.py` is created, every bug fix lands with regression tests, and every phase passes full `fm check`.

## Phases

Each phase is self-contained, gate-green, and mergeable alone.

### Phase W1: Workflow, worktree, and `git.is_clean` work-loss paths

Status: pending
Depends on: none

**Deliverables:**
- `packages/git/src/livery/git/_ops.py`:
  - Pass `--untracked-files=normal` in `is_clean()` and `dirty_paths()` (`G3`) so `status.showUntrackedFiles=no` never hides untracked work before destructive worktree operations.
- `packages/extensions/workflow/src/livery/extensions/workflow/_submit.py`, `_verdict.py`, `__init__.py`:
  - Fix `W1`: return the terminal `Verdict` from `follow` and call `_tidy_after_merge` only when `verdict.state == "merged"`; inside `_tidy_tree`, verify `pr is not None and pr.merged` before calling `teardown_branch` so an `awaiting-approvals` PR is never closed or deleted with exit 0.
  - Fix `W4`: refuse `fm submit --fix` when the working tree already has uncommitted or untracked changes before running `_gate(fix=True)` so `_fold_fixes` commits only fixer-authored changes and never sweeps unrelated dirty/untracked files into `"chore: apply gate fixes"`.
  - Fix `M12` + shared guard: update `only_local_work` to check `git.is_clean(Path(tree))` (picking up `--untracked-files=normal`) and add `remote_ahead_work(root, branch)` checking whether `origin/<branch>` holds commits absent from local `branch`. Reuse `only_local_work` and `remote_ahead_work` in `abandon_flow`, adding `--discard: bool = False` on `fm abandon` (refusing dirty trees, unpushed commits, or remote-ahead commits unless `--discard` is passed, matching `issue.stop` and `issue.close`).
- `packages/extensions/workflow/src/livery/extensions/workflow/_sweep.py`:
  - Fix `W2`: resolve relative `gitdir:` entries against `tree` (never process `cwd`). When `gitdir` does not exist (moved, renamed, or unmounted main checkout), never call `shutil.rmtree` automatically during `sweep_worktrees`; keep the directory and print a clear line naming the missing main checkout path so the user can inspect or remove it manually.
- `packages/extensions/issues/src/livery/extensions/issues/_tasks.py`:
  - Fix `W3` and `W5`: in `issue_stop` and `issue_close`, run all local worktree/dirty/unpushed/remote-ahead guards (reusing `only_local_work` and `remote_ahead_work` from `livery.extensions.workflow`) before mutating forge state (unassigning or closing). When invoked inside the issue's own linked worktree, step out (`os.chdir(main_root)`) and invoke `git worktree remove` from `main_root` instead of failing on `git switch main`. In `issue_close`, refuse deleting a remote branch that is ahead of local unless `--discard` is passed, and record the actual deleted remote tip SHA in the close comment.

**Acceptance:**
- [ ] `fm test packages/git packages/extensions/workflow packages/extensions/issues` exits 0 with regression tests proving: `git.is_clean` reports untracked files even under `status.showUntrackedFiles=no`; armed `fm submit` on an `awaiting-approvals` PR leaves the PR open, branch intact, and worktree untouched; `sweep_worktrees` resolves relative `gitdir` against `tree` and never deletes a worktree whose main checkout is missing; `fm submit --fix` refuses a pre-existing dirty/untracked tree; `fm abandon` refuses unpushed commits without `--discard` using `only_local_work`; `fm issue.stop` and `fm issue.close` succeed from inside the issue's linked worktree without leaving partial unassignment on failure; `fm issue.close` refuses deleting a remote branch ahead of local without `--discard` and records the remote tip SHA.
- [ ] `fm check` exits 0.

### Phase W2: Rebase, merge-heal, `fm clean`, sparse `fm sync`, fragment regions, residue, and docs `.cache`

Status: pending
Depends on: none

**Deliverables:**
- `packages/workshop/src/livery/workshop/_rebase.py`:
  - Fix `SE3`: pass operation context (or inspect `_merge_in_progress(root)`) in `_checkout_clean_base` so merge conflict healing checks out stage 3 (`--theirs` = `origin/<base>`) while rebase conflict healing checks out stage 2 (`--ours` = `origin/<base>`), preventing `uv.lock` from reverting `main`'s locked upgrades during merges.
  - Fix `SE4`: in `_drive_rebase_loop`, check both staged (`git diff --cached --quiet`) and unstaged (`git diff --quiet`) cleanliness before running `git rebase --skip`; refuse with a clear message if unstaged working-tree edits remain when the index matches `HEAD`.
  - Fix `SE2`: restrict `_auto_stage_resolved_unmerged` to text both-modified (`UU`) conflicts (stages 1, 2, and 3 all present in `git ls-files -u` and file is non-binary) whose working-tree bytes contain no conflict markers; leave binary conflicts and modify/delete or add/add (`DU`, `UD`, `AA`, `AU`, `UA`) conflicts unmerged so the user must stage or remove them explicitly.
- `packages/workshop/src/livery/workshop/_clean.py`:
  - Fix `SE1`: restore both the index and working tree to `HEAD` (`git reset --quiet HEAD -- .` followed by `git checkout -- .`, or `git checkout HEAD -- .` with staged additions unstaged/removed) so staged adds, edits, and deletes are genuinely discarded; track and print only removals that exited 0 (failing non-zero if any planned removal fails); exclude all-ignored directories from `plan.untracked` when `everything=False` so `fm clean` reaches `"Nothing to clean"`.
- `packages/workshop/src/livery/workshop/_shipped_files.py`, `_fragment_engine.py`, `_sync.py`:
  - Fix `RD2`: filter `deliver()` and `drift.check` per-package homes in a sparse checkout so packages outside the active sparse cone (whose directory is absent on disk) never receive starter files or have committed `README.md`/`__init__.py` overwritten.
  - Fix `RD3`: before unlinking a withdrawn rendered file or replacing a file whose region set changed, check whether any named user region contains non-default content (or whether the owning extension failed to mount); preserve the file (with a clear kept/migrated notice) instead of deleting user-authored region content.
  - Fix `RD9`: when `.workshop-rendered` exists on disk but fails JSON parsing (for example, merge conflict markers), refuse cleanly naming `.workshop-rendered` instead of silently treating it as an empty receipt book and overwriting starter files or dropping answers.
  - Fix `SE11`: tighten `sweep_residue` so it runs only when explicitly invoked by `fm sync` / `fm janitor` (not silently inside the per-command pre-task hook on unrelated verbs), never deletes a directory containing any `.env*` secret file even when gitignored, and skips empty directories younger than a safety window (or newly created directories with no prior tracked history).
- `packages/extensions/docs/src/livery/extensions/docs/_site.py`:
  - Fix `DA8`: scope Zensical cache staging to Zensical's own subdirectory/files inside `<root>/.cache/` (or run Zensical in an isolated cache staging path) instead of moving and `shutil.rmtree`-ing all of `<root>/.cache/` (preserving sibling caches like `<root>/.cache/clangd`).

**Acceptance:**
- [ ] `fm test packages/workshop packages/extensions/docs` exits 0 with regression tests proving: merge conflict heal on `uv.lock` checks out `main`'s stage 3 (`--theirs`); `fm rebase --continue` refuses to `--skip` when unstaged edits exist and leaves binary and modify/delete conflicts unmerged while still auto-staging resolved text `UU` conflicts; `fm clean` discards staged additions/edits/deletions, does not over-count failed removals, and reaches `"Nothing to clean"` beside all-ignored directories; `fm sync` inside a sparse cone leaves out-of-cone packages untouched; withdrawing a file with non-empty user region content or encountering a corrupt `.workshop-rendered` preserves user files and refuses cleanly; `sweep_residue` preserves ignored `.env` files and does not fire on read-only commands; `fm docs.build` leaves `<root>/.cache/clangd` intact.
- [ ] `fm check` exits 0.

### Phase W3: Env files (`fm env.set` / `fm env.unset`, `_envfile.py`) and `fm lodge.create` safety

Status: pending
Depends on: none

**Deliverables:**
- `packages/workshop/src/livery/workshop/_envfile.py`:
  - Fix `SE5`: replace the `\x00literal\x00` sentinel with a structured parsed-value representation `(raw_value, expand: bool)` so single-quoted values referenced by earlier/later lines never inject null bytes into `os.environ` or crash `fm`.
  - Fix `SE8` and `D5`: strip UTF-8 BOM on read; support leading `export KEY=value`; catch `UnicodeDecodeError` and raise a typed error naming the offending env file so `fm` pre-task hooks warn cleanly and never brick `fm env.show` / `fm env.set` / `fm env.unset`; quote values in `set_value` whenever they contain `#`, `$`, quotes, backslashes, leading/trailing whitespace, or leading `~` so every written value round-trips identically through `parse_env_file`; handle whitespace around `=` (`KEY = val`) and `export KEY=...` when deleting or updating a key.
- `packages/workshop/src/livery/workshop/_env_tasks.py`, `packages/workshop/docs/releases.md`, `packages/extensions/agents/` rule template (`04-rules.workshop.md` source):
  - Fix `SE7` / `DC3`: change `fm env.set KEY [--value=...] [--scope=...]` so it always sets. When `--value` is omitted: if stdin is not a tty, read the value from stdin (stripping a single trailing newline); if on a tty, prompt via `getpass.getpass` when `is_secret_name(key)` or `scope in ("local", "shared", "ci")` (plain input for non-secret `repo` values); otherwise fail naming `--value=` or piped stdin.
  - Add `fm env.unset KEY [--scope=...]` (confirming interactively unless `-y`/`--yes`, matching `KEY = ...` and `export KEY=...`, and deleting CI secrets when `scope == "ci"`).
  - Update the `--help` docstring/examples and any console messages mentioning valueless `fm env.set` for deletion to point to `fm env.unset`.
- `packages/lodge/src/livery/lodge/_lifecycle.py`, `_populate.py`:
  - Fix `LG2`: resolve `source` (when local path) and `into_path` before populating and refuse if `into_path` equals or lies inside `source` (or vice versa), preventing `fm lodge.create <path>` from adopting and committing a developer's dirty source checkout.
  - Fix `LG3`: add `--reset: bool = False` to `fm lodge.create`. When the lodge repository already exists (`existing=True`) and `--reset` is False, skip force-pushing and skip `_cancel_active_runs`, refreshing only local checkout metadata (`.repo.env.local`, credential helper, missing checkout clone) and printing that the existing lodge repository was preserved (pass `--reset` to overwrite).

**Acceptance:**
- [ ] `fm test packages/workshop packages/lodge packages/extensions/agents` exits 0 with regression tests proving: single-quoted env values referenced by another key load with zero null-byte errors; UTF-16/invalid-UTF-8 env files report the filename without crashing `fm env.show`; values containing `#`, `$`, `"`, `'`, `\`, spaces, and leading `~` round-trip losslessly through `set_value` + `parse_env_file`; `export FOO=bar` and UTF-8 BOM parse cleanly; `fm env.set KEY --scope=shared` reads piped stdin or hidden prompt and never deletes; `fm env.unset KEY` removes `KEY=v`, `KEY = v`, and `export KEY=v`; `fm lodge.create <path>` from the parent directory refuses adopting the source checkout; a second `fm lodge.create` without `--reset` preserves existing lodge commits and active runs, while `--reset` explicitly overwrites.
- [ ] `fm check` exits 0 (including `drift.check` for regenerated agent rule files).

### Phase W4: Strongroom ref-lock race and store/view data-loss fixes

Status: pending
Depends on: none

**Deliverables:**
- `packages/strongroom/src/livery/strongroom/_store.py`:
  - Fix `S1`: create ref lock payloads atomically (write unique owner token `{pid, at, token}` to a sibling temp file and acquire via `os.link` or write a single atomic `os.write` payload on `O_CREAT | O_EXCL` with a short grace window before empty-file staleness applies), never treating a freshly created lock as stale on transient `ValueError`/`OSError`, and verify the caller's own `token` before unlinking in `finally`. Make `_SCRATCH_COUNT` thread-safe (`itertools.count()`).
  - Fix `S5`: treat an empty or truncated verified mark file as unverified (re-verifying the object and rewriting the mark atomically) instead of raising `ValueError` on every read/view/sweep.
  - Fix `S12`: validate `Digest` (algorithm allowlist, exact hex length/charset, zero path separators or `..`) and `Subject` (non-empty value, valid charset) inside `__post_init__` so malformed values can never escape the store directory on `erase()` or write unreadable records.
- `packages/strongroom/src/livery/strongroom/_lifecycle.py`:
  - Fix `S2`: protect concurrent publishes/collects during `sweep` using a minimum object age grace window (and re-reading refs before erasing newly written objects) so objects written while marking runs are never deleted.
  - Fix `S3`: during `sweep` mark traversal, fail closed (or preserve unreachable blobs when an absent/shed tree is encountered rather than treating a shed tree as an empty leaf) so `shed` followed by `sweep` never deletes blobs that exist nowhere else.
- `packages/strongroom/src/livery/strongroom/_views.py`:
  - Fix `S4`, `S7`, `S8`: stage new views in a sibling scratch directory with an intent marker and rename into place (cleaning abandoned partial views on retry); resolve real paths (`Path.resolve()`) when checking view link targets so symlinks can never escape the view root; associate each view directory with a stored view id marker so dropping an older view record never deletes a newer view created at the same path.
- `packages/strongroom/src/livery/strongroom/_sources.py`:
  - Fix `S6` and minor: narrow the `except` around `fetch_url` so exceptions raised inside the caller's `with` body (such as disk-full `OSError`) propagate directly instead of turning into `Unreachable`; require matching scheme as well as host when forwarding `Authorization` on redirects.

**Acceptance:**
- [ ] `fm test packages/strongroom` exits 0 with regression tests proving: concurrent multi-process ref lock contention produces zero duplicate creations and zero `RefTampered` errors; `sweep` preserves objects from concurrent ref writes and never deletes unique blobs after `shed`; empty verified mark files self-heal; `fetch_url` propagates caller `with`-body `OSError`; symlink traversal out of a view is refused; dropping a superseded view record leaves a replacement view at the same path intact; malformed `Digest("sha256", "ab/../../x")` and empty `Subject` raise `ValueError` on construction.
- [ ] `fm check` exits 0.

### Phase W5: High-severity `git`, `forge`, `issues`, and `agents` library bugs

Status: pending
Depends on: W1

**Deliverables:**
- `packages/git/src/livery/git/_ops.py`, `_plugin.py`, `_ssh.py`, `_store.py`:
  - Fix `G1` and `G7`: resolve effective git config in `config_get` (honoring `[includeIf "gitdir:..."]` and `GIT_CONFIG_COUNT`/`GIT_CONFIG_KEY_*`/`GIT_CONFIG_VALUE_*`, via `git config --get` against the repo/cwd with per-process caching or full git-config evaluation) so `livery.git._plugin.git_environment` sees the user's real `user.email` and `core.sshCommand`, and preserve an existing `GIT_SSH` environment variable in `_ssh.py` alongside `GIT_SSH_COMMAND`.
  - Fix `G4`: in `_store.py` `remote_snapshot`, tolerate a ref that vanished between `ls-remote` and `fetch` (retrying the batch without vanished refs or fetching per-prefix resiliently) so another CI run finishing mid-snapshot does not fail a gate job's plan reads.
  - Fix `G5`: replace the single shared scratch ref `refs/workshop-import/head` in `_store.py` with a per-writer unique scratch ref (cleaned up in `finally`) and add jittered exponential backoff on CAS retry loops so concurrent local puts stop failing spuriously.
  - Fix `G9` and `G10`: switch path-listing parsers (`dirty_paths`, `changed_paths`, `unmerged_paths`, and `clean` helpers) to `-z` NUL-delimited output so quoted/escaped/unicode paths parse accurately; enforce `offline` and `ci_only` guards on `StateStore.drop` and `drop_many` matching `put`/`put_many`.
- `packages/forge/src/livery/forge/_gitea.py`, `_gitlab.py`, `_github.py`:
  - Fix `P2`: when `find_by_head(branch)` is called with `head_repo=""` on Gitea and GitLab, match only pull/merge requests whose head repository is the target repository itself (matching GitHub's `owner:branch` scoping), so `fm submit` never reuses, retitles, or arms a fork's PR with the same branch name.
  - Fix `M14` (forge side): call `refuse_unknown_labels` consistently in GitHub and GitLab `issue.create` (matching Gitea and the protocol docstring) and raise a distinct `UnknownLabelError` (subclass of `ForgeError`) so callers can distinguish label rejections from transport/timeout failures.
- `packages/extensions/issues/src/livery/extensions/issues/_tasks.py`:
  - Fix `M14` (issues side): in `_issue_for` and `issue_create`, catch only `UnknownLabelError` (never bare `ForgeError`) before retrying without the `kind/` label, eliminating duplicate issues on post-write timeouts.
- `packages/extensions/agents/src/livery/extensions/agents/content/hooks/fm-hook.sh` and `packages/extensions/agents/src/livery/extensions/agents/_hooks.py`:
  - Fix `DA1`: distinguish a genuine policy refusal from `fm hooks.*` (using a dedicated exit code such as `12` or an explicit refusal sentinel before translating to Claude Code's exit `2` in `fm-hook.sh`) so `uv`'s own exit code `2` on a conflict-marked `pyproject.toml` fails open (`exit 0`) instead of blocking every Bash call and Stop hook. Run `fm sync` to update delivered `.claude/hooks/fm-hook.sh`.

**Acceptance:**
- [ ] `fm test packages/git packages/forge packages/extensions/issues packages/extensions/agents` exits 0 with regression tests proving: `git.config_get` reads `[includeIf]` and `GIT_CONFIG_COUNT` values and `_plugin.git_environment` preserves user identity and `GIT_SSH`; `remote_snapshot` survives a ref deleted between listing and fetch; concurrent local `StateStore.put` calls succeed without scratch-ref contention; quoted/space/unicode paths parse identically under `-z`; `drop`/`drop_many` respect `offline` and `ci_only`; Gitea and GitLab `find_by_head(branch)` ignore fork PRs unless `head_repo` is given; `fm issue.create` / `fm start "<title>"` do not retry on transport/timeout `ForgeError` and still fall back cleanly on `UnknownLabelError`; `fm-hook.sh` exits `2` only on an actual hook policy refusal and exits `0` when `uv` exits `2`.
- [ ] `fm check` exits 0 (including `drift.check` and `livery.forge` stdlib-only import check).

### Phase W6: `toolroom` typed handles, stub generation, colour-agnostic test matching, and secret redaction

Status: pending
Depends on: none

**Deliverables:**
- `packages/toolroom/src/livery/toolroom/tools/__init__.py` and `_negate.py` / wrapper rules:
  - Fix `TH1`: place keyword flags before `--` and before wrapper/script positionals (for example `git.log("--", "README.md", oneline=True)` -> `git log --oneline -- README.md`; `bash("echo hi", norc=True)` -> `bash --norc -c "echo hi"`), and preserve wrapper-verb detection when `.flags(...)` prepends short valued options (such as `docker -H tcp://x run ...`).
  - Fix `TH5`: key the negation table by `(tool, subcommand)` rather than tool alone so `git add`'s `--ignore-removal` negation never applies to `git.commit(all=off)`; align `ty`'s `exclude_scripts` runtime emission with its stub and add missing wrappers (`dotnet_coverage`, `tea`).
  - Fix `TH6`: preserve exact flag spelling metadata from generated stubs/surfaces so keyword-to-flag translation round-trips dotted/single-dash/uppercase flags (`--tls-min-v1.2`, `-Werror`, `-OO`) and never emits invalid Python identifiers in generated stubs.
  - Fix `TH7`: redact `Secret` (and custom secret wrappers whose type cannot be reconstructed) across `Result.command`, `ToolError`, and `footman --verbose` output so secrets never leak into logs or tracebacks.
- `packages/toolroom/src/livery/toolroom/testing.py` and `_host.py`:
  - Fix `TH4`: match canned test answers against the colour-free logical `argv` (before forced-colour flag injection) and respect `NO_COLOR` / captured-stream rules so `FORCE_COLOR=1` or `CLICOLOR=1` never breaks `answers(...)` matching.
- `packages/toolroom-registry/src/livery/toolroom/registry/_help.py` / `_stubs.py` (and regenerate affected stubs):
  - Fix `TH3`: parse `{a,b,c}` choice specs and `...` value placeholders in help output as valued options (`str` / `Sequence[str]`) instead of `Flag`/`bool` (fixing `pytest` options such as `import_mode` and `node` valued options) and regenerate the affected typed stubs.

**Acceptance:**
- [ ] `fm test packages/toolroom packages/toolroom-registry` exits 0 with regression tests proving: `tools.git.log.argv("--", "README.md", oneline=True)` places `--oneline` before `--`; `tools.bash.argv("echo hi", norc=True)` places `--norc` before `-c`; `tools.docker.flags(H="tcp://x").run.argv(...)` preserves wrapper ordering; `tools.git.commit.argv(all=off)` does not emit `--ignore-removal`; `--tls-min-v1.2`, `-Werror`, and `-OO` round-trip cleanly; `pytest(import_mode="importlib")` type-checks under `basedpyright`/`mypy`/`pyrefly`/`ty`; `answers({("git", "push"): 1})` matches under `FORCE_COLOR=1`; secrets are redacted in `Result.command`, `ToolError`, and `--verbose`.
- [ ] `fm check` exits 0.

### Phase W7: Footman runner execution leftovers

Status: pending
Depends on: none

**Deliverables:**
- `packages/footman/src/livery/footman/_context.py`:
  - Fix `X3` and `X5`: escalate `SIGTERM` -> `SIGKILL` against the entire process group (`os.killpg` on POSIX, job object on Windows) rather than probing only the group leader PID, and wait for child process exit on the single-task stop path before returning.
  - Fix `X6`: treat an `int` returned from a Python callable inside `parallel(item)` as its return value (matching direct task calls), never as a subprocess exit code.
  - Fix `X10`: enforce `-j` as a shared run-wide concurrency semaphore across nested `parallel()` fan-outs instead of capping each pool independently.
  - Fix `X11`: avoid mutating process-wide `os.chdir` on the serial lane while parallel in-process tasks run concurrently (or serialize cwd-changing tasks against in-process siblings / pass explicit `cwd` without mutating process cwd).
- `packages/footman/src/livery/footman/_futures.py`:
  - Fix `X4`: detect call cycles through `parallel()` (tracking active call stacks across spawned threads) and raise a clear `CycleError` / `Failed` immediately instead of deadlocking forever.
- `packages/footman/src/livery/footman/_globals.py` and `_schedule.py`:
  - Fix `X7`: prevent an `exclusive=True` task from starting while any sibling is parked waiting inside a fan-out.
  - Fix `X12`: suppress noisy `FAIL` lines for siblings cancelled after an earlier failure, print a traceback once at its origin rather than duplicating per ancestor call frame, and preserve a second genuine failure's own reason instead of overwriting it with `"cancelled"`.
- `packages/footman/src/livery/footman/_progress.py`:
  - Handle corrupt or wrong-typed timing store JSON cleanly (ignoring/resetting corrupt rows with a one-line note) instead of raising `AttributeError` out of every run.

**Acceptance:**
- [ ] `fm test packages/footman` exits 0 with regression tests proving: a grandchild ignoring `SIGTERM` is killed via process-group `SIGKILL` without stalling; single-task stop waits until the child exits; a `parallel()` cycle raises immediately instead of hanging; `parallel()` preserves integer return values (`return 1` returns `1`, not exit-code failure); `exclusive=True` waits for parked fan-out siblings; nested `parallel()` under `-j=2` never exceeds 2 concurrent leaf tasks; serial-lane `cwd` does not race parallel in-process tasks; failure output prints one root reason without marking cancelled siblings as unrelated failures; corrupt timing store files never crash a run.
- [ ] `fm check` exits 0.

## Temporary, replaced by

| Scaffold | Replaced by | Target |
| --- | --- | --- |
| None | Every phase fixes the broken path directly with no compatibility shims | N/A |

## Decision record

- **2026-12-21, Willem (Decision 1, shared lost-work guard across destructive branch verbs):** Unify `fm abandon`, `fm issue.stop`, and `fm issue.close` onto the same shared lost-work guard (`only_local_work` + `remote_ahead_work` in `livery.extensions.workflow`) with `--discard` so `fm abandon` guards unpushed commits and untracked files using the exact same code path as `issue.stop` and `issue.close`. Refuse `fm submit --fix` on a pre-existing dirty/untracked tree so unrelated files are never folded into gate-fix commits.
- **2026-12-21, Willem (Decision 2, rebase/merge auto-staging boundary):** Keep auto-staging on `fm rebase --continue` and `fm commit` (`prepare_merge_commit`), restricted strictly to non-binary both-modified (`UU`) text conflicts with conflict markers removed; leave binary and modify/delete (`DU`, `UD`, `AA`, `AU`, `UA`) conflicts unmerged for explicit staging.
- **2026-12-21, Willem (Decision 3, `fm env.set` vs `fm env.unset`):** Make `fm env.set KEY [--value=...] [--scope=...]` always set (prompting via hidden `getpass` for secrets on a tty or reading piped stdin when `--value` is omitted) and add a dedicated `fm env.unset KEY [--scope=...]` verb for deletion.
- **2026-12-21, Willem (Decision 4, idempotent `fm lodge.create`):** Make re-running `fm lodge.create` on an existing lodge non-destructive by default (refreshing local checkout config/credentials without force-pushing or cancelling runs) and require explicit `--reset` to overwrite the lodge repository.
- **2026-12-21, Willem (Decision 5, Plan 4 scope):** Include `toolroom` handles/stubs (Phase W6) and Footman runner execution leftovers (Phase W7) in Plan 4 alongside Phases W1 to W5 so both *Work lost on an ordinary path* and *The runner and the libraries* from `REVIEW.md` close completely in one 7-phase plan.

## Open

None.
