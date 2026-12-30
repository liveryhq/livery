# Releases, merge queue, deploys, and CI operational hardening

Status: active

Consolidates the remaining operational bugs across CI compilation and scheduling,
release trains, destination deployments, native/JS extensions, the batched merge
queue, and gate/CLI diagnostics from the 2026-12-15 repository review (`CI4`-`CI7`,
`CI11`, `CI12`, `PP6`, `PP10`, `PF5`, `PF9`/`M2`, `D9`-`D11`, `RT1`-`RT8`,
`RT11`, `RT12`, `GV5`, `GV7`, `GV12`, `ND2`, `ND4`-`ND7`, `ND9`-`ND12`, `DA5`-`DA7`,
`DA9`, `Q2`, `Q3`, `Q5`, `Q6`, `Q8`, `Q10`, `Q12`, `V9`, `WS4`, `WS5`, `WS8`,
`WS10`, `WS12`, `CM3`-`CM6`, `C10a`, `C10c`, `DC1`, `DC2`, `PV12`, `TG2`, `TG7`,
`TG9`). Non-urgent cross-repo ergonomics and prose sweeps are parked until after
Stage 5 Rust in `notes/20261229-ergonomics-and-prose-backlog.md`. Workflows
follow `notes/20260830-development-workflows.md`.

## Ground-truth contracts (do not violate)

1. **Bounded CI runtime and hung-test isolation:** Every compiled CI job emits an
   explicit `timeout-minutes` ceiling from `[ci] timeout-minutes` (default `30`),
   and per-item `pytest` subprocess workers enforce a per-test-unit timeout while
   streaming progress as futures complete so a single wedged test or shard never
   burns a multi-hour runner limit silently.
2. **Release receipts follow verified publication (`GV5`, `GV7`):** A package
   version is marked served / receipt-tagged only *after* every expected artifact
   filename (wheel + sdist, or release asset) is verified present on the target
   registry or forge release, and `workflow.release.prune` never lets dev or
   pre-release tags evict final production releases.
3. **Fail-safe destination deployments (`ND2`, `ND4`, `ND6`):** Disabled
   destinations (`enabled = false`) are honoured across every entry point; R2
   deploys with `delete-stale = true` abort before deleting remote objects if the
   local build directory is empty or missing expected roots; and SSH symlink
   cutovers swap atomically (`ln -sfn` + `mv -Tf`) without leaving a missing
   `current` window.
4. **Stale-proof merge queue landing (`Q2`, `Q3`, `Q6`):** Resumed `landing`
   batches re-verify trunk freshness and `merge-queue` label presence before
   merging remaining PRs, check `git fetch` exit codes before running
   `merge-tree` conflict eviction, and expire batches whose CI run never starts.
5. **Standalone bare `fm` execution:** Every task and gate runs as standalone
   bare `fm ...` or `fm -C=<worktree> ...`.

## Phases

### Phase 1: CI schedule cadence, job/test timeouts, `extension.toml` stat caching, and `CI` env parsing

- Status: pending
- Depends on: none
- Deliverables:
  - **Epoch-week `due("2w")` parity (`CI11`):** Replace `today.isocalendar().week % 2`
    in `packages/workshop/src/livery/workshop/_triggers.py` with epoch-week
    parity (`(today - date(1970, 1, 5)).days // 7 % 2 == 0`) so ISO 53-week year
    boundaries (`2026-W53` -> `2027-W01`) never create a 21-day gap between
    biweekly scheduled runs. Also use explicit UTC dates for schedule headers and
    enforce degrade TTL expiry during live CI degradation (`CI12`).
  - **Compiled `timeout-minutes` and per-unit pytest timeouts (`PP6`):** Add
    `[ci] timeout-minutes` (default `30`) to the Workshop CI contract and emit
    `timeout-minutes` on every compiled workflow job (`fm sync` regenerating
    `.github/workflows/*.yml`). In
    `packages/extensions/pytest/src/livery/extensions/pytest/_runner.py`, enforce
    a configurable per-item subprocess timeout and stream unit outcomes via
    `as_completed` as workers finish instead of blocking in submission order.
  - **Stat-keyed `extension.toml` declaration cache (`PF5`):** Key `_load_cached`
    in `packages/workshop/src/livery/workshop/_declaration.py` on
    `(resolved_path, st_mtime_ns, st_size)` before reading and hashing file bytes
    so warm `fm` startup avoids 30+ redundant file reads.
  - **Boolean `CI` environment parsing and `ci.*` CLI fixes (`D11`, `CI4`-`CI7`):**
    Parse `os.environ.get("CI")` through one shared boolean helper (`""`, `"0"`,
    `"false"`, `"no"` -> `False`) across `_quality.py`, `_sync.py`, `_tools.py`,
    and `lfs/_hooks.py`. Honour `--branch` when `ci.status --trigger` is passed
    (`CI4`), scope `ci.rerun` to the current branch unless `--all-branches` or
    `--run` is given (`CI5`), and quiet intermediate poll cycles in `ci.watch`
    unless `--verbose` (`CI6`, `CI7`).
- Acceptance:
  - `fm test --select=livery-workshop --select=livery-extensions-pytest --select=livery-extensions-lfs`
    passes with tests covering `2026-12-28` (`W53`) -> `2027-01-04` (`W01`)
    `due("2w")` parity, compiled `timeout-minutes`, timed-out per-item pytest
    subprocesses, stat-cache hit count on `_load_cached`, `CI=false` / `CI=0`,
    and `ci.status` / `ci.rerun` branch scoping.
  - `fm sync` and `fm check` pass.

### Phase 2: Release train and artifact registry safety

- Status: pending
- Depends on: none
- Deliverables:
  - **Manifest-aware floor bumping across Python and Rust (`RT1`):** Update
    `packages/extensions/workflow/src/livery/extensions/workflow/_release_train.py`
    to bump dependency floors across both `pyproject.toml` and workspace/crate
    `Cargo.toml` manifests using structural/section-scoped edits, never lowering
    an existing `>=` floor when `edge.floor > newest`, and writing atomically.
  - **Multi-wave dispatch, author/failure guards, and final-vs-prerelease prune
    (`RT2`-`RT4`):**
    1. Dispatch all ready waves or verify `run.head_sha == merge_sha` in
       `await_wave` (`RT2`).
    2. Refuse to auto-close or delete an existing `release/*` PR opened by
       another actor or holding a `FAILED` marker without explicit override
       (`RT3`).
    3. Partition final releases separately from pre-release / dev builds in
       `packages/extensions/workflow/src/livery/extensions/workflow/_prune.py`
       so `--keep=N` never prunes production releases when N dev tags land
       (`RT4`).
  - **Freshness, member scoping, digest branch names, and post-upload receipts
    (`RT5`-`RT8`, `RT11`, `RT12`, `GV5`, `GV7`, `GV12`):**
    1. Return `REPREPARE` on stale `check-fresh` (`RT5`), scope `_manifest_at` to
       the target member (`RT6`), honour `[release] exclude` in `movement_check`
       (`RT7`), resolve `members_of` accurately for digest-shortened
       `release/N-packages-<hash>` branches (`RT8`), write `prepare()` markers
       atomically (`RT11`), and read `git.tags(root)` once per pass (`RT12`).
    2. In `packages/workshop/src/livery/workshop/_publish.py`, verify every
       expected wheel/sdist filename on `SimpleRegistry` before treating a
       release as served (`GV5`), create receipt tags only *after*
       `upload_release_assets` succeeds (`GV7`), and bound tag probing in
       `ReleaseRegistry.versions` (`GV12`).
- Acceptance:
  - `fm test --select=livery-extensions-workflow --select=livery-workshop` passes
    with regression tests for `Cargo.toml` + `pyproject.toml` floor bumps,
    `await_wave` SHA matching, dev-tag `release.prune` preservation,
    `release/N-packages-<hash>` member recovery, partial wheel/sdist refusal on
    `SimpleRegistry`, and failed asset upload leaving zero receipt tag.
  - `fm check` passes.

### Phase 3: Destination deployments and native / JS extension hardening

- Status: pending
- Depends on: Phase 1
- Deliverables:
  - **Cloudflare R2 & Pages guards and custom deploy secrets (`ND2`, `ND4`,
    `ND5`, `ND12`):**
    1. Honour `cfg.enabled` across every entry point in
       `packages/extensions/cloudflare/src/livery/extensions/cloudflare/_entry.py`
       and deduplicate destination table parsing with `extensions/ssh` (`ND4`).
    2. Refuse `delete-stale = true` R2 syncs when the local source directory is
       empty or missing required entry artifacts, and skip re-uploading unchanged
       mutable objects when remote MD5/ETag matches (`ND2`, `ND12`).
    3. Wire custom `key-env`, `known-hosts-env`, and `token-env` names into
       compiled CI deploy secret bindings in `workshop/_triggers.py` (`ND5`).
  - **Atomic SSH symlink cutover (`ND6`):** Replace `rm -rf current && ln -s` in
    `packages/extensions/ssh/src/livery/extensions/ssh/_transport.py` with staging
    a temporary symlink and swapping atomically via `mv -Tf` (cleaning up failed
    release staging directories on upload failure).
  - **Native, LFS, and Astro fixes (`ND7`, `ND9`-`ND11`, `DA7`, `DA9`):**
    1. Ignore `#` comments when checking/inserting Conan requirements (`ND7`).
    2. Chain or preserve pre-existing non-LFS `.git/hooks/pre-push` scripts in
       `sync.lfs` (`ND9`).
    3. Wire `compile-commands` for `nanobind` packages in `lint.clang-tidy`
       (`ND10`) and include `.ipp`/`.inl`/`.pyx` headers plus hoisted
       `discover_packages` in `scikit-build-core` freshness checks (`ND11`).
    4. Honour Astro `base` path prefixes in `lint.astro-links` (`DA7`) and pass
       `--ignore-scripts`, sanitized env, and `npm_cooldown_args` with a tracked
       lockfile in the `astro` preset (`DA9`).
- Acceptance:
  - `fm test --select=livery-extensions-cloudflare --select=livery-extensions-ssh --select=livery-extensions-conan --select=livery-extensions-lfs --select=livery-extensions-nanobind --select=livery-extensions-scikit-build-core --select=livery-extensions-astro --select=livery-workshop`
    passes covering each item above.
  - `fm check` passes.

### Phase 4: Merge queue landing resilience and `fm status` board speed

- Status: pending
- Depends on: none
- Deliverables:
  - **Landing-batch freshness, `git fetch` verification, and stuck-batch expiry
    (`Q2`, `Q3`, `Q5`, `Q6`):** In
    `packages/extensions/queue/src/livery/extensions/queue/_batched.py` and
    `_batch.py`:
    1. Re-check `_is_batch_stale` and per-PR `merge-queue` label presence before
       merging remaining PRs in a resumed `landing` batch (`Q2`).
    2. Check `git fetch` exit status before running `git merge-tree` so transient
       network failures never misclassify healthy PRs as merge conflicts (`Q3`).
    3. Distinguish `StateStore` read/fetch errors from an empty queue and log CAS
       push refusal reasons (`Q5`).
    4. Expire batches whose CI workflow run never appears within the startup
       deadline using `BatchState.created_at` (`Q6`).
  - **Queue admission guards and single-fetch `fm status` (`Q8`, `Q10`, `Q12`,
    `PF9`/`M2`):** Refuse draft PRs and non-trunk base branches in `queue.add`,
    bound held head PR waits, mark `queue.status` `rehearse=True` with a
    structured return (`Q8`, `Q12`), compute `queue_status()` once per `fm status`
    board render instead of once per queued PR row (`Q10`), and parallelize
    independent worktree/forge reads in `workflow/_board.py` (`PF9`/`M2`).
- Acceptance:
  - `fm test --select=livery-extensions-queue --select=livery-extensions-workflow`
    passes with unit tests for stale resumed `landing` batches, failed `git fetch`
    in conflict isolation, missing-CI batch expiry, draft PR refusal in
    `queue.add`, and `queue_status()` call-count = 1 on multi-PR `fm status`.
  - `fm check` passes.

### Phase 5: Gate diagnostics, metrics, doc/import linters, conformance CI wiring, and raising coverage floors

- Status: pending
- Depends on: Phases 1-4
- Deliverables:
  - **Gate, coverage floor, and metrics accuracy (`V9`, `WS4`, `WS5`, `WS8`,
    `WS10`, `WS12`, `CM3`-`CM6`):**
    1. Report unrounded deficit, top uncovered files, and the exact next command
       when a coverage floor fails (`coverage/_floors.py`, `V9`), avoiding
       misleading `"99.9% < 99.9%"` messages.
    2. Order `lint` before `format` in single-pass `check --fix` and always
       re-judge after `--fix`, summarize all failing steps in multi-step runs,
       replace raw `ValueError` in `layering.graph` with `ctx.fail`, and register
       `provenance.check` alias (`WS4`, `WS5`, `WS8`, `WS10`, `WS12`).
    3. Deduplicate rerun billing in `ci.usage` and clamp negative clock-skew
       `wall_ms`, bound default `ci.timings` history and require `--since > 0`,
       and align `ci.balance` docstrings (`CM3`-`CM6`).
  - **Import graph, docstrings, doclinks, CLI validation, and reference docs
    (`PP10`, `DA5`, `DA6`, `C10a`, `C10c`, `D9`, `D10`, `DC1`, `DC2`, `PV12`):**
    1. Resolve relative imports (`from . import _foo`) and literal
       `importlib.import_module("...")` in `python/_parse.py` and declare
       `zensical` in `extensions/docs` (`PP10`).
    2. Check module and attribute own docstrings (not `type(obj).__doc__` such as
       `int.__doc__`) in `lint.docstrings` (`DA5`).
    3. Skip fenced code blocks and support GitHub `-1`/`-2` duplicate heading
       slugs in `lint.doclinks` (`DA6`).
    4. Refuse unknown `--kind` in `deploy.status`, validate task/topic existence
       in `fm explain`, and share one PEP 503 normalizer and branch regex helper
       (`C10a`, `C10c`, `D9`, `D10`).
    5. Fix `deletes` / proved-cache wording in `docs/reference.md` and `issues` /
       `--resume` guidance in `docs/getting-started.md` (`DC1`, `DC2`, `PV12`).
  - **Scheduled conformance/shell CI and coverage floors (`TG2`, `TG7`, `TG9`):**
    Wire `WORKSHOP_CONFORMANCE_DRIVE` and `FOOTMAN_REQUIRE_SHELLS` into scheduled
    audit CI, enable Windows native C++/CMake tests when toolchain binaries are
    present, and raise `[coverage] floor` in
    `packages/extensions/workflow/workshop.toml` (from `85`) and
    `packages/workshop/workshop.toml` (from `90`) toward `100`.
- Acceptance:
  - `fm test --select=livery-workshop --select=livery-extensions-coverage --select=livery-extensions-python --select=livery-extensions-docs --select=livery-extensions-workflow --coverage`
    passes at the raised floors.
  - `fm check` passes.

## Temporary, replaced by

| Scaffold | Replaced by | Status |
| --- | --- | --- |
| `[coverage] floor = 85` in `extensions/workflow` and `floor = 90` in `workshop` | Raised floors in Phase 5 | Active until Phase 5 |

## Decision record

- **2026-12-29 (Decision `5A`):** Group all remaining operational bugs in CI,
  releases, deploys, merge queue, and gate/linter correctness into this active
  plan, while parking broad non-urgent ergonomics and prose sweeps (`M8`, `M5`,
  `C3`/`C6`/`C8`/`C9`/`C11`, `DC12`) in
  `notes/20261229-ergonomics-and-prose-backlog.md` until after Stage 5 Rust
  lands.

## Open

None.
