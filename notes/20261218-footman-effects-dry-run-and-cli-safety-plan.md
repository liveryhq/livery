# Footman effects, `--plan`, safe `--dry-run`, and CLI execution safety

Status: complete (Phases D1 to D5 complete and audited 2026-12-18; Plan 2 derived from `../livery-review/REVIEW.md`, `footman-cli.md`, `footman-exec.md`, `footman-cache.md`, `footman-docs.md`, `cli-ux.md`, `git-library.md`, and `ext-native-deploy.md`, aligned with `../livery-planning/docs/20260817-typed-call-fabric.md`).

## Design principles

- **Undeclared defaults to `action` (safe by construction):** Every `@task` defaults to `effect="action"` and `rehearse=False` unless declared otherwise (or inherited from an explicit `Group` setting). Missing an annotation costs convenience under `--dry-run`, never safety.
- **One job per switch:** `--plan` validates a command line and prints the resolved DAG and bound arguments with zero body execution; `--dry-run` (`-n`) rehearses only `effect="query"` tasks and tasks that explicitly opt into `rehearse=True`; `Runner.invoke(..., answers=...)` scripts subprocess answers in tests without injecting `--dry-run`.
- **One concept, one spelling:** Run-mode globals (`--dry-run`, `--yes`, `--keep-going`, `--json`, `--plan`, etc.) have one global position before the first task. Tasks may not declare shadowing CLI options, and bare mentions of value-taking options are opt-in via `bare()`.
- **Defense in depth across layers:** Explicit task capability (`effect`, `rehearse`), runtime write fences (Footman's `_globals` Popen hook, `livery.git`, `livery.forge`, `cloudflare`, and `workshop._proved`), and an offline AST disprover in `fm check` guard against leaked mutations from three independent angles.

## Ground-truth contracts (do not violate)

1. **Fabric-compatible effect vocabulary in Footman:** Every task carries `effect: Literal["action", "query", "derivation"]` (default `"action"`) and `rehearse: bool` (default `False`), both inheritable from `Group` when explicitly set on that group. Both fields appear in the manifest, `--describe`, `--json --list`, and `--json` task rows (`effect` always; `rehearse` when true). `shared` remains a separate intra-run deduplication axis.
2. **Zero unverified body execution under `--plan` or `--dry-run`:** `--plan` never runs any task body or `@task(confirm=...)` prompt. `--dry-run` executes bodies only when `effect == "query"` or `rehearse is True`; every other task parses and validates CLI arguments first (typos still exit 64) and then refuses before executing the body or assuming `confirm=` is yes, naming `--plan`.
3. **One global spelling for run-mode options and opt-in `bare()`:** Footman refuses registration of task options shadowing run-mode globals (`dry-run`, `yes`, `no-input`, `keep-going`, `fail-fast`, `quiet`, `verbose`, `sequential`, `jobs`, `plan`, `json`), while allowing domain-distinct names (`all`, `version`). Value-taking task options require `=` unless annotated with `bare()`, while `footman.given()` keeps its exact presence semantics for both explicit values and `bare()` options.
4. **Hard write fences and proof honesty under `--dry-run`:** Under `footman.dry_run()`, `Result.dry_run` is `True` on faked steps; `workshop` `walk_steps` never marks faked units `"green"` and `_flush_proved` writes nothing; Footman's `_globals` Popen hook refuses raw unguarded subprocess spawns; `livery.git` refuses `StateStore` writes and mutating git subcommands via a stdlib `ContextVar` fence; `livery.forge` and `cloudflare` refuse non-GET/HEAD HTTP mutations via stdlib `ContextVar` / `dry_run` fences.
5. **CLI parsing never silently executes unintended work:** `--list`, `-l`, and `--tree` with a task name never execute a task; short globals after a task (`-n`, `-y`, `-k`, `-q`, `-s`) never bind as positionals or variadics (negative numbers still bind); empty attached values for `-C=`, `-f=`, `--config=`, and `--where=` refuse; misspelled double-dash globals never act during lenient pre-parse; `ask()`, `@task(confirm=)`, `prompt()`, `confirm()`, and `select()` share one `attended()` + `not machine_read` predicate and never block under `--json` or `--dry-run`.
6. **Fail-fast, pytest isolation, and Windows liveness stay sound:** Fail-fast never starts queued tasks, lane-waiting tasks, or pending retries; cancelled generator steps raise instead of returning `None` with code `0`; `_pytest_plugin._restore_copies` restores only genuine copies of patched attributes and never mutates unrelated modules; zero unguarded `os.kill(pid, 0)` calls exist in production code, enforced by a Python AST lint step in `fm check`.
7. **Package boundaries stay intact:** `livery.forge` remains stdlib-only at module import time; `livery.git` stays free of `livery.footman` runtime dependencies (wired only through `livery.git._plugin`); no `livery/__init__.py` is created; every fix lands with regression tests written first and `fm check` green.

## Phases

Each phase is small enough to land gate-green and merge alone.

### Phase D1: Footman `effect`, `rehearse`, `--plan`, safe `--dry-run`, decoupled `answers=`, and hardened built-ins

**Deliverables:**
- `packages/footman/src/livery/footman/_registry.py`, `_manifest.py`, `_describe.py`, `_app.py`, `_split.py`, `_schedule.py`, `_context.py`, `_globals.py`, `testing.py`, `__init__.py`:
  - Add `effect: Literal["action", "query", "derivation"] | None = None` and `rehearse: bool | None = None` on `Group` and `@task` (inherited down the group tree like `hidden` and `expose`, defaulting at root to `effect="action"`, `rehearse=False`). Surface `"effect"` and `"rehearse"` in the manifest, `--describe`, `--json --list`, and `--json` result rows.
  - Export `footman.dry_run() -> bool` and `footman.keep_going() -> bool` alongside `attended()` and `given()`.
  - Add `dry_run: bool = False` on `Result` so callers can distinguish faked exit-0 results from live runs.
  - Add the `--plan` global option: parses CLI, validates types/choices/positionals/env/gates, resolves the full `pre` DAG and bound arguments, prints the plan (text or `--json` envelope with `effect` and `rehearse`), and executes zero task bodies.
  - Enforce safe `--dry-run` (`-n`): run bodies only when `effect == "query"` or `rehearse is True`; otherwise parse/validate arguments first (typos still exit 64) and refuse cleanly before running the body or auto-approving `@task(confirm=...)`, pointing to `--plan`.
  - Update `_globals._install_popen` so raw unguarded `subprocess.Popen` calls (outside `_globals.internal()` and stdlib probes) refuse with a clear error when `ctx.dry_run` is True.
  - Decouple `Runner.invoke(..., answers=...)` in `testing.py` and `_context.py` from CLI `--dry-run` so scripted answers intercept matching commands directly without prepending `--dry-run` to `argv` (fixing `test -- -n 4`, `FD2`).
- `packages/footman/src/livery/footman/_tasks/self_.py`, `janitor.py`, `doctor.py`:
  - Mark `self.path` as `effect="query"`.
  - Mark `self.uninstall` as `rehearse=True` (honouring `footman.dry_run()` without touching uv, hooks, cache, data, or config), pre-import `_shellcomp` and clean hooks/cache/data before running `uv tool uninstall`, drop `nofail=True` on uv so uninstall failure stops loudly, verify each path is gone before printing `removed`, and require `confirm()` before deleting the shared `data_dir()` (`footman-cache.md` #1 and #2).
  - Mark `janitor` as `rehearse=True`, drop its task-level `--dry-run` option, and read `footman.dry_run()` (keeping `dry_run` kwarg on `run_sweepers()`).
  - Mark `doctor` as `rehearse=True` so `fm --dry-run doctor --fix` reports repairable findings without calling `finding.repair()`.
- Update `packages/footman/docs/` (`agents.md`, `getting-started.md`, `design.md`, `json.md`, `testing.md`) and existing Footman dry-run tests to the new `effect` / `rehearse` / `--plan` / `--dry-run` model.

**Acceptance:**
- [x] `fm test packages/footman` exits 0 with new tests proving: plain `@task` defaults to `effect="action", rehearse=False` and refuses under `--dry-run` without executing or bypassing `confirm=`; `--plan` validates and prints bound args + DAG + `effect` with zero body execution (text and `--json`); `effect="query"` and `rehearse=True` tasks run under `--dry-run` with `Result.dry_run is True`; raw `subprocess.Popen` refuses under `--dry-run`; `Runner().invoke("test -- -n 4", answers={"git": ""})` intercepts without running real commands; `fm --dry-run self.uninstall`, `fm --dry-run janitor`, and `fm --dry-run doctor --fix` mutate nothing; `self.uninstall` fails loudly when uv fails and does not hit `ImportError`.
- [x] `fm check` exits 0.

**Audit (2026-12-18):**
- Re-ran `fm -C=.claude/worktrees/plan2-d1 test packages/footman` -> exit 0 (2,480 tests passed, 93.2% coverage >= 92.0% floor).
- Re-ran `fm -C=.claude/worktrees/plan2-d1 check` -> exit 0 (378/378 units green, including `format`, `lint`, `typecheck` across mypy/basedpyright/pyrefly/ty, `layering.*`, `security.check`, `drift.check`, `docs.*`, and all workspace pytest suites).
- Verified Ground-Truth Contracts #1, #2, and #7 hold with new contract suite `packages/footman/tests/test_effects_plan_dry_run.py` (13 tests).

### Phase D2: Footman CLI parsing hazards, `bare()` opt-in, interactivity under `--json`/`--dry-run`, Enum tokens, and soft completers

**Deliverables:**
- `packages/footman/src/livery/footman/_params.py`, `_manifest.py`, `_split.py`, `_app.py`, `_coerce.py`, `_executor.py`, `_schedule.py`, `_context.py`, `_describe.py`, `__init__.py`:
  - Add `bare()` parameter marker exported from `livery.footman` (emits `"bare": true` in manifest and `--describe`). Refuse bare mentions of value-taking task options lacking `bare()` (exit 64 with `did you mean --opt=<next>?`), eliminating `fm lodge.up --name test`, `fm toolroom.list --show extensions`, `fm start --open none`, and `fm commit ... --body check` while keeping `footman.given()` intact.
  - Fix `--list`, `-l`, and `--tree` with a task name (`_app.py:2686-2698`): refuse with exit 64 naming `fm --help <task>` (or list a group subtree without executing anything) (`footman-cli.md` #1).
  - Run `_misplaced_global(tok)` on single-dash tokens in the positional/variadic path (`_split.py:1316-1339`) so `fm check -n`, `fm start -n`, `fm abandon -y`, and `fm finish -n` refuse as misplaced globals while negative numbers still bind (`footman-cli.md` #2).
  - Refuse empty attached values for `-C=`, `-f=`, `--config=`, and `--where=` in `_parse_globals` (`footman-cli.md` #3).
  - Harden lenient pre-parse (`_app.py:153-180`, `:2623-2636`) so misspelled double-dash options (`--install_completion=zsh`, `---version=1`) never act before strict parsing, unknown globals beside `--where`/`--describe`/`--plugins`/`--help` refuse, and `--where`/`--describe` refusals emit the JSON error envelope under `--json` (`footman-cli.md` #10 and #1699).
  - Unify `ask()`, `@task(confirm=)`, `prompt()`, `confirm()`, and `select()` on one `attended()` + `not machine_read` predicate so none block on stdin under `--json` or `--dry-run` (`footman-exec.md` #8).
  - Fix Enum token comparison in `_executor._validate_value` (`token_of(value)`) and Enum resolution inside unions in `_coerce._coerce_union` (`enum_member_for`) (`footman-cli.md` #4 and #5).
  - Drop live-evaluated `"default"` on `computed` parameters in `--describe` (`footman-cli.md` #8).
  - Skip calling `strict=False` completers during run-line validation (`_split.py:1516`), avoid running unbounded live completers inside `--help`, and catch `CompleterError` around `_print_help` (`footman-cache.md` #3).
- `packages/toolroom-registry/src/livery/toolroom/registry/_tasks.py`:
  - Fix the `--show installed` typo in `toolroom.list` help text to `--show=installed`.

**Acceptance:**
- [x] `fm test packages/footman` exits 0 with new tests pinning: bare value-taking options refuse without `bare()` and work with `bare()` + `given()`; `fm --list <task>` and `fm --tree <task>` refuse without executing; `fm check -n` / `fm start -n` / `fm abandon -y` refuse while negative numbers bind; `fm -C=`, `-f=`, `--config=`, `--where=` refuse; `--install_completion=zsh` and `---version=1` refuse; `--json --where=nope` emits a JSON error envelope; `ask()`, `confirm=`, and `prompt()` never block on a pty under `--json` or `--dry-run`; value-carrying Enums bind via token in variadics, env fallbacks, `GlobalOption`, config, and unions; `strict=False` completers are called 0 times on `split_chain` and `--help` handles `CompleterError` cleanly.
- [x] `fm check` exits 0.

**Audit (2026-12-18):**
- Re-ran `fm -C=.claude/worktrees/plan2-d2 test packages/footman` -> exit 0 (2,491 tests passed, 93.1% coverage >= 92.0% floor).
- Re-ran `fm -C=.claude/worktrees/plan2-d2 check` -> exit 0 (378/378 units green in 4m32s, including `format`, `lint`, `typecheck` across mypy/basedpyright/pyrefly/ty, `layering.*`, `security.check`, `drift.check`, `docs.*`, and all workspace pytest suites).
- Verified Ground-Truth Contracts #3 (opt-in `bare()`), #5, and #7 hold with new contract suite `packages/footman/tests/test_cli_parsing_safety.py` (11 tests) and `toolroom.list` `--show=installed` check in `packages/toolroom-registry/tests/test_toolroom_registry_package.py`.

### Phase D3: Remove shadowed run-mode task options across Livery, annotate `effect="query"` / `rehearse=True`, and enforce Footman's shadowing refusal

**Deliverables:**
- Remove shadowed task-level run-mode CLI flags across the monorepo (keeping `dry_run` / `keep_going` / `as_json` kwargs on underlying Python helpers):
  - 10 task-level `--dry-run` options: `deploy` (`workshop/_deploy_tasks.py`), `credential.setup` (`workshop/_credentials.py`), `ssh.deploy` (`extensions/ssh/_tasks.py`), `cloudflare.r2.deploy`, `cloudflare.workers.deploy`, `cloudflare.pages.deploy` (`extensions/cloudflare/_tasks.py`), `finish` (`extensions/workflow/_start.py`), `workflow.canary` (`extensions/workflow/_canary.py`), `workflow.release.prune` (`extensions/workflow/_prune.py`), and `toolroom.convert` (`toolroom-registry/_tasks.py`) -> each reads `footman.dry_run()` and declares `rehearse=True`.
  - `clean --yes` (`workshop/_clean.py`) -> reads global `-y`/`--yes` (`footman.current().assume_yes` / `confirm()`).
  - `workflow.release --keep-going` (`extensions/workflow/_release_driver.py`) -> reads `footman.keep_going()` when `--local` is passed (and keeps `keep_going: bool = False` on `local_release()`).
  - 4 bare-`--json` verbs (`ci.flaky`, `ci.narrowing`, `ci.degrade` in `workshop/_ci_tasks.py`; `store.show` in `workshop/_store_tasks.py`) -> remove task-level `json: bool = False` and return structured JSON-serialisable payloads so global `fm --json <verb>` puts them in `items[0]["returned"]` while plain `fm <verb>` prints human text.
- `packages/footman/src/livery/footman/_registry.py`:
  - Refuse at task registration (`RegistrationError`) when a task parameter's CLI name shadows a Footman run-mode global (`dry-run`, `yes`, `no-input`, `keep-going`, `fail-fast`, `quiet`, `verbose`, `sequential`, `jobs`, `plan`, `json`), while allowing domain-distinct names (`all`, `version`).
- Annotate workspace/extension/lodge/toolroom verbs:
  - Mark pure inspection verbs with `effect="query"` (read-only status, list, show, explain, audit, logs, timings, footprint, drift/security/layering check queries).
  - Mark `check` (`workshop/_quality.py`), `toolroom.refresh` (`toolroom-registry/_tasks.py`), and the 10 rehearsal verbs above with `rehearse=True`.
  - Leave all other mutating verbs on the safe default (`effect="action", rehearse=False`).

**Acceptance:**
- [x] `fm test packages/footman packages/workshop packages/extensions/workflow packages/extensions/ssh packages/extensions/cloudflare packages/toolroom-registry packages/lodge` exits 0, including tests proving: registering a task with `dry_run`, `yes`, `keep_going`, or `json` raises `RegistrationError`; global `fm --dry-run <verb>` rehearses all 11 rehearsal verbs cleanly; global `fm --json ci.flaky` / `ci.narrowing` / `ci.degrade` / `store.show` return structured data in `returned`; `fm -k workflow.release --local` validates every member; `fm --dry-run abandon` and `fm --dry-run queue.tick` refuse before running their bodies.
- [x] `fm check` exits 0.

**Audit (2026-12-18):**
- Re-ran `fm -C=.claude/worktrees/plan2-d3 test packages/footman packages/workshop packages/extensions/workflow packages/extensions/ssh packages/extensions/cloudflare packages/toolroom-registry packages/lodge` -> exit 0 (5,688+ tests passed across all 7 packages; footman 93.2% >= 92.0%, cloudflare/ssh 100.0%, workflow 86.3% >= 85.0%, lodge 84.7% >= 80.0%, toolroom-registry 89.5% >= 89.0%).
- Re-ran `fm -C=.claude/worktrees/plan2-d3 check` -> exit 0 (all workspace units green, including `format`, `lint`, `typecheck` across mypy/basedpyright/pyrefly/ty/astro, `layering.*`, `security.check`, `drift.check`, `docs.*`, `examples.pytest`, and full workspace `test.pytest` with workshop coverage 90.1% >= 90.0%).
- Verified Ground-Truth Contracts #1, #2, #3, and #7 hold with new contract suites `packages/footman/tests/test_run_mode_shadowing.py` (13 tests), `packages/workshop/tests/test_workshop_run_mode_and_effects.py` (3 tests), and `tests/test_run_mode_and_effects.py` (4 tests).

### Phase D4: Runtime write fences (`workshop`, `git`, `forge`, `cloudflare`), SSH via `footman.run`, and offline AST disprover

**Deliverables:**
- `packages/workshop/src/livery/workshop/_quality.py` and `_phases.py`:
  - Under `footman.dry_run()`, `walk` / `walk_steps` prints the planned phases and units without executing checks or setting `unit.verdict = "green"`, and `_flush_proved` returns early as a hard no-op (closing `REVIEW.md` Gate #1 / `cli-ux.md` #1).
- `packages/git/src/livery/git/_ops.py`, `_store.py`, `_plugin.py`, `__init__.py`:
  - Add a stdlib `ContextVar[bool]` dry-run write fence (`dry_run_guard()`) in `livery.git` (zero footman dependency in core `livery.git`), armed/disarmed per task by `livery.git._plugin` when `footman.dry_run()` is True.
  - When armed, refuse every `StateStore` write (`put`, `put_many`, `merge_refs`, `drop`, `drop_many`) and every mutating git command in `call()` (anything outside an explicit read-only subcommand allowlist).
- `packages/forge/src/livery/forge/_http.py`, `_registry.py`, `__init__.py`, and `packages/workshop/src/livery/workshop/_tasks.py` (hook):
  - Add a stdlib `ContextVar[bool]` dry-run write fence in `livery.forge` (preserving stdlib-only module import!), armed per task when `footman.dry_run()` is True; refuse any non-GET/HEAD HTTP request (`POST`, `PUT`, `PATCH`, `DELETE`, including GraphQL mutations) in `JsonClient` and `SimpleRegistry`.
- `packages/extensions/ssh/src/livery/extensions/ssh/_transport.py` and `packages/extensions/cloudflare/src/livery/extensions/cloudflare/_api.py`:
  - Route SSH subprocess execution through `footman.run` when inside an active footman context (eliminating the raw-subprocess warning and placing SSH behind Footman's dry-run fence); refuse non-GET/HEAD Cloudflare API calls when dry-run is active.
- `packages/workshop/src/livery/workshop/_security.py` (offline `security.check` gate step):
  - Add an AST disprover over registered workspace tasks that flags `effect="query"` tasks directly invoking mutators (`shutil.rmtree`/`move`/`copy*`, `os.remove`/`unlink`/`rmdir`/`rename`, `Path.write_text`/`write_bytes`/`unlink`/`mkdir`, `open(..., "w"/"a"/"x")`, raw `subprocess.*`) and flags `rehearse=True` tasks directly invoking those non-Footman mutators without referencing `dry_run`.

**Acceptance:**
- [x] `fm test packages/git packages/forge packages/workshop packages/extensions/ssh packages/extensions/cloudflare` exits 0 with new tests proving: `fm --dry-run check` writes 0 proved records and prints planned units; `livery.git` refuses `git.delete_branch`, `git.commit`, `git.push`, and `StateStore.put`/`drop` under dry-run while permitting read-only queries (`rev-parse`, `status`, `log`, `ls-remote`); `livery.forge` refuses `POST`/`PUT`/`PATCH`/`DELETE` and GraphQL mutations under dry-run while permitting `GET`; `cloudflare._api` refuses non-GET writes under dry-run; `ssh.deploy` runs without raw-subprocess warnings; the AST disprover catches a synthetic `effect="query"` task calling `shutil.rmtree` and an unguarded `rehearse=True` task calling `Path.write_text`.
- [x] `fm check` exits 0 (including offline `security.check`).

**Audit (2026-12-18):**
- Re-ran `fm -C=.claude/worktrees/plan2-d4 test packages/git packages/forge packages/workshop packages/extensions/ssh packages/extensions/cloudflare` -> exit 0 (2,994+ tests passed across all 5 packages; cloudflare 100.0%, ssh 100.0%, git 99.7% local with 0 uncovered changed lines, forge 93.1% >= 87.0%).
- Re-ran `fm -C=.claude/worktrees/plan2-d4 security.check --offline` -> exit 0 (`security: task-effects: verified 59 query/rehearsal task(s)`).
- Re-ran `fm -C=.claude/worktrees/plan2-d4 check` -> exit 0 (all workspace units green, including `format`, `lint`, `typecheck` across mypy/basedpyright/pyrefly/ty/astro, `layering.*`, `security.check`, `drift.check`, `docs.*`, `examples.pytest`, and full workspace `test.pytest`).
- Verified Ground-Truth Contracts #4 and #7 hold (preserving `livery.forge` stdlib-only imports and `livery.git` zero-footman core) with new suites `packages/git/tests/test_git_dry_run_fence.py`, `packages/forge/tests/test_forge_dry_run_fence.py`, `packages/extensions/cloudflare/tests/test_cloudflare_dry_run_fence.py`, `packages/extensions/ssh/tests/test_ssh_dry_run_and_footman.py`, and `packages/workshop/tests/test_workshop_dry_run_fences_and_ast.py`.

### Phase D5: Fail-fast scheduler/step cancellation, `_pytest_plugin._restore_copies`, and Windows `os.kill(pid, 0)` lease-probe fix

**Deliverables:**
- `packages/footman/src/livery/footman/_schedule.py`, `_executor.py`, `_step.py`:
  - Check `context.abort_reaches(keep_going)` at the top of `run_node`, after waiting on a lane in `run_task`, and before each retry in `_run_attempts`, sealing unstarted nodes/retries as skipped instead of running them; cap pool submissions to `jobs` ready nodes at a time (`footman-exec.md` #1).
  - In `_step.py`, check `_context.abort_reaches(ctx.keep_going)` at generator checkpoints (so Ctrl-C cancels even under `-k`), mark cancelled steps explicitly, and raise instead of sealing code `0` and returning `None` (`footman-exec.md` #2).
- `packages/footman/src/livery/footman/_pytest_plugin.py`:
  - Fix `_restore_copies` (`footman-docs.md` #1) so teardown restores only attributes that are provably copies of a patched owner's attribute, skipping the stand-in's defining module and unrelated stdlib/third-party modules that merely share object identity (`csv.StringIO`, `fakes.FakeClient`, `net.fetch_offline`, `PurePosixPath`).
- `packages/git/src/livery/git/_ops.py`, `_plugin.py`, and `packages/workshop/src/livery/workshop/_sweep.py`:
  - Fix the Windows `os.kill(pid, 0)` (`CTRL_C_EVENT`) liveness-probe regression (`git-library.md` #2): keep one active-lease reader in `livery.git._ops` taking an injectable `alive` probe (using Win32 `OpenProcess`/`GetExitCodeProcess` on Windows, never `os.kill(pid, 0)` on `win32`), pass `footman.alive` from `workshop._sweep`, and delete workshop's duplicate `_lease_prefix`, `_pid_alive`, and `_other_live_leases`.
- `packages/extensions/python/src/livery/extensions/python/_kill_zero.py` and `extension.toml`:
  - Add a `[phases.lint.no-kill-zero]` AST lint step (alongside `[phases.lint.path-sort]`, scanning `source` and `tasks` across every workspace using `livery-extensions-python`) that forbids `os.kill(..., 0)` (including `from os import kill` and `sig=0`) anywhere outside an explicit `sys.platform == "win32"`-guarded POSIX liveness helper (`livery.footman._gc`, `livery.strongroom._store`, `livery.git._ops`), pointing authors at `livery.footman.alive(pid)`.

**Acceptance:**
- [x] `fm test packages/footman packages/git packages/workshop packages/extensions/python` exits 0 with new regression tests proving: `fm -j=1 test publish` skips `publish` when `test` fails; lane-waiting siblings and pending retries do not start after fail-fast; a generator step cancelled by fail-fast or Ctrl-C (including under `-k`) raises and never returns `None` with code `0`; `_restore_copies` leaves `csv.StringIO`, `fakes.FakeClient`, `net.fetch_offline`, and `PurePosixPath` intact while still restoring true imported copies; `livery.git` and `workshop._sweep` contain zero unguarded `os.kill(pid, 0)` calls on Windows; and `lint.no-kill-zero` refuses `os.kill(pid, 0)` / `from os import kill; kill(pid, 0)` while accepting `livery.footman.alive(pid)` and `os.kill(pid, signal.SIGTERM)`.
- [x] `fm check` exits 0 (including `lint.no-kill-zero`).

**Audit (2026-12-18):**
- Re-ran `fm -C=.claude/worktrees/plan2-d5 test packages/footman packages/git packages/workshop packages/extensions/python` -> exit 0 (4,981 tests passed across all 4 packages: footman 2,510 at 93.1% >= 92.0%, git 198 at 99.7% local with 0 uncovered changed lines, extensions/python 150 at 99.6% local with `_kill_zero.py` at 100.0% line and branch coverage, workshop 2,123).
- Re-ran `fm -C=.claude/worktrees/plan2-d5 check` -> exit 0 (all workspace units green, including `format`, `lint` with `lint.no-kill-zero`, `typecheck` across mypy/basedpyright/pyrefly/ty/astro, `layering.*`, `security.check`, `drift.check`, `docs.*`, `examples.pytest`, and full workspace `test.pytest`).
- Verified Ground-Truth Contracts #6 and #7 hold (preserving `livery.git` zero-footman core and zero unguarded `os.kill(pid, 0)` calls) with new suites `packages/footman/tests/test_failfast_and_cancel.py` (5 tests), `packages/extensions/python/tests/test_kill_zero.py` (3 tests), expanded `packages/footman/tests/test_pytest_plugin.py`, `packages/git/tests/test_git_snapshot_quarantine.py`, and updated `packages/workshop/tests/test_workshop_store_ergonomics.py` + `python` capability-block goldens.

## Temporary, replaced by

| Scaffold | Replaced by | Target |
| --- | --- | --- |
| None | All changes replace broken paths directly with no compatibility shims | N/A |

## Decision record

- **2026-12-17, Willem (Decision 1, Footman `effect` + `rehearse` + `--plan` + `--dry-run`):** Fix `--dry-run` at the Footman architecture layer rather than patching Workshop around it. Adopt Fabric's job effect vocabulary (`effect="action" | "query" | "derivation"`, defaulting to `"action"` so undeclared tasks are maximally gated) paired with explicit `rehearse: bool = False`, separate `--plan` (zero body execution) from `--dry-run` (rehearsal for `effect="query"` and `rehearse=True` tasks only), decouple `Runner.invoke(answers=...)` from `--dry-run`, add runtime write fences (`_globals` Popen, `git`, `forge`, `cloudflare`, `workshop._proved`), and add an offline AST disprover in `fm check`.
- **2026-12-17, Willem (Decision 2, single global spelling for run-mode options including `--json`):** Remove all task-level shadowing run-mode options (`--dry-run` on 11 verbs, `clean --yes`, `workflow.release --keep-going`, and bare `--json` on `ci.flaky`, `ci.narrowing`, `ci.degrade`, `store.show`) so there is one global spelling everywhere, returning structured JSON data on the 4 JSON verbs for global `fm --json`, and refusing run-mode global shadowing at Footman task registration.
- **2026-12-17, Willem (Decision 3, opt-in `bare()` marker):** Revise the 2026-08-09 bare-mention ruling: require an explicit `bare()` marker for value-taking options that may be passed without `=`, refusing bare value-taking options by default with a `did you mean --opt=<next>?` hint while keeping `footman.given()` and Fabric's callee-default + `given-set` model intact.
- **2026-12-18, Willem (Decision 4, include fail-fast/generator cancel, `_pytest_plugin`, and Windows `CTRL_C_EVENT` lease-probe check):** Include fail-fast / cancelled generator step fixes (`footman-exec.md` #1, #2) and `_pytest_plugin._restore_copies` (`footman-docs.md` #1) in Plan 2. Investigation confirmed the earlier stray Windows Ctrl-C test flakes were caused by Windows `os.kill(pid, 0)` sending `CTRL_C_EVENT` (not by fail-fast), and uncovered two regressed unguarded `os.kill(pid, 0)` lease probes in `livery.git._ops` and `livery.workshop._sweep` (`git-library.md` #2); include fixing those and forbidding raw `os.kill(..., 0)` via a `[phases.lint.no-kill-zero]` AST lint step in `livery-extensions-python` in Phase D5.

## Open

None.
