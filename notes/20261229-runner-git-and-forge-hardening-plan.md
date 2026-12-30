# Footman runner, git, forge, and agent-hook hardening

Status: active

Supersedes Phase W4 of the retired
`20261221-work-loss-and-library-safety-plan.md` and folds in the remaining core
library and runner findings from the 2026-12-15 repository review across
`livery.git` (`G1`, `G4`-`G11`), `livery.forge` (`P2`, `P5`, `P6`, `P10`, `M3`,
`M4`, `M14`, `FG11`, `FG12`), `livery.extensions.agents` (`DA1`, `DA3`, `DA4`),
and `livery.footman` (`X3`-`X7`, `X9`-`X12`, `_progress.py` corrupt store, `F6`,
`F8`-`F12`, `FC4`-`FC9`, `FD3`, `FD4`, `FD6`-`FD10`). Checkout, workflow, sync,
render, env, and lodge items live in
`notes/20261229-work-loss-and-checkout-safety-plan.md`. Workflows follow
`notes/20260830-development-workflows.md`.

## Ground-truth contracts (do not violate)

1. **`livery.forge` stdlib-only import invariant:** Never create
   `livery/__init__.py`. `livery.forge` imports only the Python standard library
   at module import time; PyNaCl (`github-secrets`) and PyCA `cryptography`
   (`github-app`) load lazily inside the capability paths that need them, and
   `livery.forge._dev` remains the sole module allowed to import `livery.footman`.
2. **Deterministic forge quirk reproduction:** Every forge bug or quirk (`P2`,
   `P5`, `M14`, `FG11`, `FG12`) lands with a deterministic fault mode or cassette,
   a `FakeForge` conformance parity test, and an entry in
   `packages/forge/docs/quirks.md` where forge-specific behaviour is involved.
3. **Fail-open Claude/agent hook resilience (`DA1`):** A broken workspace
   environment (`pyproject.toml` syntax error, missing `.venv`, `uv` failure)
   must never wedge the host agent's Bash tool: `fm-hook.sh` blocks only on
   Workshop's explicit policy-refusal sentinel/exit code and fails open (`exit 0`)
   on runner or bootstrap crashes.
4. **No `os.kill(pid, 0)` and clean process-group teardown:** Process management
   in `livery.footman` respects `lint.no-kill-zero`, reaps entire POSIX process
   groups (`SIGTERM` escalating to `SIGKILL` even after the group leader exits),
   and never mutates process-wide `os.chdir` concurrently with parallel
   in-process tasks.
5. **Standalone bare `fm` execution:** Every task and gate runs as standalone
   bare `fm ...` or `fm -C=<worktree> ...`.

## Phases

### Phase 1: `livery.git` config resolution, SSH environment, NUL-delimited path parsing, and SHA-256 / shallow-clone safety

- Status: pending
- Depends on: none
- Deliverables:
  - **Accurate `config_get` and `git_environment` (`G1`):** Update
    `packages/git/src/livery/git/_ops.py` and `_plugin.py` so `config_get`
    honours `[includeIf]` rules and `GIT_CONFIG_COUNT`/`GIT_CONFIG_KEY_*`
    overrides (caching clean `git config --get` lookups by repo + env signature)
    instead of relying solely on Dulwich's static parser, and respect existing
    `GIT_AUTHOR_EMAIL` / `GIT_COMMITTER_EMAIL` when `GIT_AUTHOR_NAME` is unset.
  - **SSH wrapper preservation and private socket permissions (`G7`):** In
    `packages/git/src/livery/git/_ssh.py`, honour `GIT_SSH` alongside
    `GIT_SSH_COMMAND` and create `socket_dir` with mode `0o700`.
  - **NUL-delimited `-z` path parsing (`G9`):** Switch `unmerged_paths`,
    `clean`, `dirty_paths`, and `changed_paths` in
    `packages/git/src/livery/git/_ops.py` to `-z` NUL-delimited git output so
    filenames containing spaces, quotes, backslashes, or non-ASCII characters
    are never mangled by git's C-quoting.
  - **SHA-256 object format and ref/shallow edge cases (`G6`, `G11`):** Derive
    zero-OID length and hex width from `repo.object_format` in `_objects.py` and
    `_ops.py` so SHA-256 repositories (`64`-hex OIDs) work cleanly; check
    `refs/tags/` before `refs/heads/` in `name_of` (matching `_ops.py`), fall
    back to `rev-parse` for abbreviated OIDs and tag/stash refs in `file_at` and
    `tracks`, and handle shallow commit grafts cleanly without raw `KeyError`s.
- Acceptance:
  - `fm test --select=livery-git` passes with regression tests covering
    `[includeIf]` + `GIT_CONFIG_COUNT`, `GIT_SSH` + `0o700` socket dirs, quoted
    and Unicode filenames across `dirty_paths`/`unmerged_paths`/`changed_paths`/`clean`,
    `git init --object-format=sha256` repositories, tag-vs-branch ambiguity, and
    shallow clones.
  - `fm check` passes.

### Phase 2: `livery.git` `StateStore` concurrency, vanished-ref resilience, tree-OID reuse, and `drop` guards

- Status: pending
- Depends on: Phase 1
- Deliverables:
  - **Vanished-ref retry in `_fetch_group` (`G4`):** In
    `packages/git/src/livery/git/_store.py`, catch missing-remote-ref failures
    when a ref listed by `ls-remote` (`refs/workshop/queue/*`, `proved/*`) is
    deleted by another runner before `git fetch`, relisting once and succeeding
    with the surviving refs instead of failing `fm check` or `queue`.
  - **Per-writer scratch refs and jittered CAS retry (`G5`):** Replace the shared
    `refs/workshop-import/head` scratch ref in `StateStore` with a unique
    per-attempt temporary ref (`refs/workshop-import/<pid>-<tid>-<nonce>`)
    cleaned up in `finally`, and add bounded jittered backoff on CAS push
    contention across concurrent worktrees or threads.
  - **O(changed-keys) `StateStore.put` via existing tree entry OIDs (`G8`):**
    Reuse untouched Dulwich `Tree` entry `(mode, sha)` pairs during
    `StateStore.put` instead of reading and re-hashing every unchanged blob on a
    ref on each single-key write.
  - **`offline` and `ci_only` enforcement on `drop` / `drop_many` (`G10`):**
    Enforce the `StateStore`'s `offline` and `ci_only` guards on `drop` and
    `drop_many` symmetrically with `put`.
- Acceptance:
  - `fm test --select=livery-git` passes with multi-thread / multi-writer
    `StateStore.put` contention tests, vanished-ref simulation during
    `_fetch_group`, tree-OID reuse assertions (untouched blobs not re-read), and
    `offline` / `ci_only` refusal tests on `drop` and `drop_many`.
  - `fm check` passes.

### Phase 3: `livery.forge` fork-PR scoping, `UnknownLabelError`, HTTP keep-alive pooling, pagination, and `FakeForge` conformance

- Status: pending
- Depends on: none
- Deliverables:
  - **Same-repo scoping on Gitea and GitLab `find_by_head` (`P2`):** Filter PRs
    and MRs in `packages/forge/src/livery/forge/_gitea.py` and `_gitlab.py` so
    `head_repo == ""` matches only branches originating from the target
    repository (`head.repo.full_name` on Gitea; `source_project_id == target_project_id`
    on GitLab), matching GitHub and `FakeForge`, and document the behaviour in
    `packages/forge/docs/quirks.md`.
  - **`UnknownLabelError` and cross-forge `refuse_unknown_labels` (`M14`):** Add
    `UnknownLabelError(ValidationError)` to `livery.forge`, enforce consistent
    unknown-label refusal across GitHub, Gitea, GitLab, and `FakeForge`
    `issue.create`, and narrow `packages/extensions/issues/src/livery/extensions/issues/_tasks.py`
    to catch `UnknownLabelError` rather than every `ValidationError` (`422`).
  - **Thread-safe stdlib HTTP keep-alive pool and optional timing hook (`M3`,
    `M4`):** Add a thread-safe per-`(scheme, host, port)` `http.client`
    keep-alive connection pool behind `Opener` in
    `packages/forge/src/livery/forge/_http.py` (retrying once on stale closed
    keep-alive sockets for idempotent requests and closing deterministically on
    `Forge.close()`), plus an optional stdlib callable hook that
    `livery.forge._dev` bridges into Footman `--profile` spans.
  - **Pagination, streaming prune, and `FakeForge` / cassette parity (`P5`, `P6`,
    `P10`, `FG11`, `FG12`):** Paginate Gitea PR reviews and release assets and
    GitLab release asset links; allow `release.prune` to iterate past the first
    page cap and reuse the fetched release ID in GitHub `upload_asset`; enforce
    live branch head SHA, required checks, and review state in
    `FakeForge.merge_now`; and record `pr-update-branch` and `pr-remove-label`
    conformance cassettes across GitHub, Gitea, and GitLab.
- Acceptance:
  - `fm test --select=livery-forge --select=livery-extensions-issues` passes
    (including `fm forge.conformance` offline suite) with fork-PR `find_by_head`
    tests, `UnknownLabelError` vs generic `422` tests, keep-alive socket-reuse
    and stale-socket retry tests, multi-page review/asset tests, and
    `FakeForge.merge_now` parity tests.
  - `fm check` passes.

### Phase 4: Agent hook exit-code protocol, quote-aware Bash parser, and turn-scoped transcript nudges

- Status: pending
- Depends on: none
- Deliverables:
  - **Distinct refusal protocol in `fm-hook.sh` and `hooks.*` (`DA1`, Ruling
    `5a`):** Update
    `packages/extensions/agents/src/livery/extensions/agents/content/fm-hook.sh`
    and `packages/extensions/agents/src/livery/extensions/agents/_tasks.py` so
    intentional policy refusals emit an explicit refusal exit code + sentinel
    (never colliding with `uv` / argparse / Python exit `2`), while any
    unexpected bootstrap or runner crash fails open (`exit 0` with diagnostic on
    stderr) instead of deadlocking Claude Code's Bash tool. Deliver updated
    `.claude/hooks/fm-hook.sh` via `fm sync`.
  - **Quote- and wrapper-aware `_pre_bash_refusal` (`DA3`):** Tokenize / strip
    quoted strings and heredocs *before* splitting compound shell operators
    (`;`, `&&`, `||`, `|`, `\n`) so `git commit -m "fix: a; pytest"` is not
    misread as invoking raw `pytest`, while unwrapping `env`, `command`, `time`,
    subshells `(...)`, leading redirections, and `cd <dir> && fm` / `git -C`
    forms accurately.
  - **Turn-scoped `_last_bash_result` and dynamic runner names (`DA4`):** Scope
    transcript inspection in `agents/_tasks.py` to tool results occurring after
    the latest user message (ignoring older turns) and format hints with
    `_runner_names()` instead of hardcoded `"fm"`.
- Acceptance:
  - `fm test --select=livery-extensions-agents` passes with tests simulating a
    broken `pyproject.toml` (`uv` exit `2` -> `fm-hook.sh` exits `0`), explicit
    policy refusal (`fm-hook.sh` blocks), semicolons inside commit messages,
    `env FOO=1 pytest` / `(pytest)` refusal, and multi-turn transcript scoping.
  - `fm drift.check` and `fm check` pass.

### Phase 5: `livery.footman` process-group reaping, `parallel()` safety, `exclusive`, `cwd` isolation, and Windows `.cmd` escaping

- Status: pending
- Depends on: none
- Deliverables:
  - **Process-group escalation and bounded stop reaping (`X3`, `X5`):** In
    `packages/footman/src/livery/footman/_context.py` and `_signals.py`,
    escalate `SIGTERM` -> `SIGKILL` against `-pgid` whenever descendant processes
    hold pipes or remain alive even if the direct leader process already exited;
    bound post-kill `communicate()` timeouts; wait up to the grace window in
    single-task `run()` just like `parallel()`; and latch `SIGINT`/`SIGTERM`
    cleanly without losing second-signal escalation.
  - **`parallel()` cycle detection, `int` return values, shared `-j` semaphore,
    and multi-failure reporting (`X4`, `X6`, `X10`, `X12`):**
    1. Detect dependency cycles in `packages/footman/src/livery/footman/_futures.py`
       (including cyclic `parallel()` DAGs) and fail immediately with a cycle
       diagnostic instead of hanging forever (`X4`).
    2. Preserve Python `int` return values from `parallel(item)` callables rather
       than misinterpreting non-zero integer results as subprocess exit-code
       failures (`X6`).
    3. Share one run-wide `-j` concurrency semaphore across nested `parallel()`
       pools while freeing the parent slot while parked (`X10`).
    4. Print tracebacks once at origin, report cancelled siblings cleanly as
       cancelled rather than failed, and preserve secondary failure exceptions on
       `TaskFailed` (`X12`).
  - **Deadlock-free `exclusive=True`, parallel-safe `cwd`, Windows `.cmd`
    escaping, and corrupt timing store recovery (`X7`, `X9`, `X11`,
    `_progress.py`):**
    1. Coordinate `_excl_holder` and `parked()` in
       `packages/footman/src/livery/footman/_globals.py` so `exclusive=True`
       waits for parked fan-out children and never deadlocks (`X7`).
    2. Pass explicit `cwd=` to subprocesses and context-local paths instead of
       mutating process-wide `real_chdir` while sibling in-process tasks run
       (`X11`).
    3. Escape `cmd.exe` metacharacters (`&|<>^()%!`) when launching `.cmd`/`.bat`
       files on Windows and bound `CTRL_BREAK_EVENT` wait before `kill()` (`X9`).
    4. Catch corrupt JSON/UTF-8 in `packages/footman/src/livery/footman/_progress.py`
       timing history files and recover cleanly instead of crashing every task.
- Acceptance:
  - `fm test --select=livery-footman` passes with deterministic tests for
    grandchild pipe-holder reaping after leader exit, `parallel()` cycle refusal,
    `parallel()` returning `int` `42`, nested `parallel()` respecting `-j`,
    `exclusive=True` under parked fan-out, concurrent `cwd` isolation, Windows
    `.cmd` escaping unit tests, and corrupt timing-store recovery.
  - `fm check` passes.

### Phase 6: `livery.footman` manifest, coercion, mount atomicity, shell completion, `fetch`, docstrings, and coverage floor

- Status: pending
- Depends on: Phase 5
- Deliverables:
  - **Manifest, discovery cache, `--json --plugins`, coercion, and atomic mounts
    (`F6`, `F8`-`F12`):**
    1. Keep `_describe.py` formatting faithful on multiline summaries (`F6`).
    2. Align positional `required` schema emission in `_manifest.py` with
       `docs/json.md` (`F8`).
    3. Preserve `_SCANS_BY_PATH` cache across `plugin()` calls in `_discover.py`
       (`F9`).
    4. Emit valid JSON when `--json` and `--plugins` are combined in `_app.py`
       (`F10`).
    5. Support `collections.abc.Sequence`, `Mapping`, and `Set` annotations in
       `_coerce.py` (`F11`).
    6. Make `_mount` / `_merge_group` transactional on name clashes and record
       provenance in `_vivify_into` (`_compose.py`, `F12`).
  - **Shell completion, `footman.fetch`, and docstring/docs rendering (`FC4`-`FC9`,
    `FD3`, `FD4`, `FD6`-`FD10`):**
    1. Mount builtin plugins and honour `-C` / `--config` and cold-TAB cache
       stamping during dynamic shell completion (`_suggest.py`, `_complete.py`),
       support `VAR_POSITIONAL` `suggest()`, escape `:` in zsh/bash and
       `$cursorPosition` / quotes in PowerShell, and quote rc `source` paths with
       atomic CRLF-preserving `_remove_once` (`_shellcomp.py`).
    2. Enforce socket timeouts and verify-before-publish staging in
       `footman/_fetch.py` (`FC6`).
    3. Guard branded runner `RunnerSession` nested entry, write trace output
       atomically (`FD3`, `FD4`), fix `docs.page` / `docs.site` group trees,
       stale page cleanup, and `<n>` escaping (`FD6`-`FD9`), and restrict
       `docstrings.py` section headers to recognized headings (`Args`, `Returns`,
       `Raises`, `Examples`, `Notes`, etc.) so prose lines ending in `:` no
       longer truncate `fm --help` output (`FD10`).
  - **Coverage floor:** Raise `[coverage] floor` in
    `packages/footman/workshop.toml` from `92` toward `100` (minimum `98`+).
- Acceptance:
  - `fm test --select=livery-footman --coverage` passes at the raised coverage
    floor with unit tests covering every `F*`, `FC*`, and `FD*` item above
    (including `fm --help toolroom.index.delegate` rendering prose after
    colon-ending lines in full).
  - `fm check` passes.

## Temporary, replaced by

| Scaffold | Replaced by | Status |
| --- | --- | --- |
| `[coverage] floor = 92` in `packages/footman/workshop.toml` | Raised floor (`98`-`100`) in Phase 6 | Active until Phase 6 |

## Decision record

- **2026-12-21 (Ruling `5a`):** Use an explicit refusal exit-code/sentinel
  contract between `fm hooks.*` and `fm-hook.sh` so environment or `uv` errors
  fail open (`exit 0`) instead of blocking the agent's Bash tool.
- **2026-12-29 (Decision `4A`):** Group core library and runner hardening
  (`livery.git`, `livery.forge`, `extensions/agents`, `livery.footman`) into one
  dedicated plan paired with
  `notes/20261229-work-loss-and-checkout-safety-plan.md`.

## Open

None.
