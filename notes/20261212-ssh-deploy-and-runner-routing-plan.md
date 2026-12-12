# SSH static-site deploy extension and portable runner-tier routing

Status: Phase 2 complete 2026-12-12 (Phases 1–2 done; Phase 3 pending). Adds `livery-extensions-ssh` on the unified
`[[destinations.site]]` seam for internal docs deployment (modelled on
`docs.humain-studios.com`) and adds `[ci.platform-runners]`, root
`[ci] optional-runners`, and per-package `[ci] runners` plus sub-package
`[[ci.test-routes]]` so repositories can declare portable abstract
platforms (`linux`, `macos`, `windows`) and specialized runner tiers
(`linux-gpu`, `macos-coreml`) resolved per forge via `workshop-config`.

## Ground-truth contracts (do not violate)

1. **Zero concrete destination providers in core.**
   `livery-workshop` owns only the neutral `[[destinations.<kind>]]`
   envelope, `[deploy]` policy, and universal local folder sink. All SSH
   transport, key handling, metadata emission, and remote swap logic
   lives in `packages/extensions/ssh` (`livery-extensions-ssh`).
2. **Lodge deployments stay fail-closed and offline-safe.**
   Under `[enforced.deploy] mode = "local"` (as enforced by
   `livery-lodge`), `provider = "ssh"` targets automatically route to
   core's built-in `local-folder` sink, ignoring SSH `options` and
   requiring zero SSH credentials or network access.
3. **Cross-platform SSH transport with zero secret leakage.**
   `livery-extensions-ssh` streams local archives via Python's stdlib
   `tarfile` into `ssh` stdin (`tar -xf -`), requiring neither `rsync`
   nor platform-specific `tar` flags on Linux, macOS, or Windows. Private
   keys from `key-env` (raw OpenSSH/PEM or base64-encoded) are written
   `0o600` inside a per-run `TemporaryDirectory`, cleaned up on exit,
   never touch `~/.ssh`, and are redacted from all output and errors.
4. **Backwards compatibility for literal runner labels.**
   Existing workspaces declaring literal labels (`ubuntu-latest`,
   `macos-latest`, `windows-latest`, or custom literal strings) in
   `[ci] runners`, `[ci] pull-request-runners`, `[ci.shards]`,
   `[ci.runner-env]`, `[[ci.tasks]]`, or `[[ci.trigger]]` behave
   identically with zero config changes.
5. **Logical runner identity stays stable across forges.**
   `[ci.shards]`, `[ci.pull-request-shards]`, `[ci.runner-env]`,
   `proved` leg keys, `ci.timings`, `ci.balance`, and `ci.degrade` key
   by the logical runner name (e.g. `linux`, `linux-gpu`,
   `ubuntu-latest`). `[ci.platform-runners]` translates logical names
   only at workflow emission / runner dispatch time (`runs-on` on
   GitHub/Gitea Actions, `tags` on GitLab CI).
6. **Every forge behaves the same.**
   Both single-string labels and multi-label arrays (`["self-hosted",
   "linux", "gpu"]`) render cleanly across GitHub Actions, Gitea
   Actions, and GitLab CI, and `livery.forge` keeps its stdlib-only
   import boundary.
7. **Fallbacks and refusals are tested first.**
   Every contract refusal, host-key refusal, path-traversal refusal, and
   non-zero remote exit path is written and tested before the happy path.

## Phases

Each phase lands alone, gate-green, in a day or two.

### Phase 1: `livery-extensions-ssh` (`ssh` provider for `[[destinations.site]]`)

Status: done 2026-12-12.

**Deliverables:**
- New workspace package `packages/extensions/ssh` (`livery-extensions-ssh`,
  extension name `ssh`, registered in `pyproject.toml`, root workspace
  members, `workshop.toml` test/coverage floors, and `docs/`):
  - `src/livery/extensions/ssh/extension.toml`:
    - Declares `[destinations.kinds.site]` (matching `pages` and
      `cloudflare` structurally) and `[destinations.providers.ssh]`
      (`kind = "site"`, `main = "livery.extensions.ssh._entry:deploy_destination"`,
      `isolated = "livery.extensions.ssh._entry"`,
      `isolated-package = "livery-extensions-ssh"`,
      `environment = "ssh-deploy"`, `credentials = ["ssh-deploy"]`).
    - Declares `[contract.root.ssh]` defaults (`enabled`, `host`, `user`,
      `port`, `remote-root`, `environment`, `key-env`, `known-hosts`,
      `known-hosts-env`, `host-key-checking`, `atomic`, `post-command`,
      `metadata`) so an organisation's `<org>/workshop-config` can set
      shared internal docs defaults once (`[defaults.ssh]`).
    - Declares per-target `[destinations.providers.ssh.options.*]`:
      `host`, `user`, `port`, `remote-path` (relative joins
      `ssh.remote-root`, omitted defaults to `<remote-root>/<workspace-name>`,
      absolute stands alone), `key-env` (default `"SSH_DEPLOY_KEY"`),
      `known-hosts`, `known-hosts-env`, `host-key-checking`
      (`"strict"` | `"accept-new"`), `atomic` (default `true`),
      `post-command`, `metadata` (default `false`).
    - Declares `[credentials.ssh-deploy]` (`access = "write"`,
      `reads-as = "SSH_DEPLOY_KEY"`, `secret = "SSH_DEPLOY_KEY"`), plus
      `[[governance.environments]]` (`name = "ssh-deploy"`,
      `name-from = "ssh.environment"`).
  - `src/livery/extensions/ssh/_contract.py`:
    - Parses and validates `SshConfig` and `SshSiteTarget` from merged
      root `[ssh]` + `[[destinations.site]]` (`provider = "ssh"`).
    - Refuses missing `host`/`user`/resolved `remote-path`, `..` path
      traversal or shell-unsafe control characters, invalid `port`
      (outside `1..65535`), invalid `host-key-checking` values, and
      strict mode without `known-hosts` / `known-hosts-env` when
      materialising a CI key.
  - `src/livery/extensions/ssh/_transport.py`:
    - Materialises private key from `key-env` (auto-detecting raw
      OpenSSH/PEM vs base64-encoded key) into a `0o600` temp file inside
      a `TemporaryDirectory` (cleaned on exit; falls back to ambient
      `ssh` locally when `key-env` is unset and not in CI).
    - Builds temp `known_hosts` from `known-hosts` / `known-hosts-env`,
      or runs `ssh-keyscan -H [-p <port>] <host>` when
      `host-key-checking = "accept-new"`.
    - Streams the local site directory via stdlib `tarfile` into `ssh`
      stdin (`tar -xf - -C <dest>`).
    - Atomic swap (`atomic = true`): unpacks into a sibling staging dir
      `<remote-path>.staging-<token>`, swaps cleanly into
      `<remote-path>`, and removes the old dir; `atomic = false` cleans
      and unpacks in place.
    - Optional `metadata = true`: writes `metadata.json` (`name`,
      `description`, `version`, `commit_url`, `last_updated`) into the
      streamed archive (in-memory without mutating the source tree).
    - Optional `post-command`: runs on the remote host after the swap
      succeeds (with `{remote_path}` and `{remote_root}` placeholders).
    - Redacts key material from all errors and supports `--dry-run`.
  - `src/livery/extensions/ssh/_entry.py` & `_tasks.py`:
    - Implements `deploy_destination(root, target, ...)` for `fm deploy`
      and Tier-1 isolated CLI entry `python -I -m livery.extensions.ssh._entry`.
    - Exposes `fm ssh.deploy` (`--target`, `--dry-run`) verb.
    - Ensures isolated merge deploy jobs on `merge` receive/build the
      target site artifact consistently with `cloudflare-workers` /
      `cloudflare-pages`.
  - Tests (`packages/extensions/ssh/tests/`) achieving 100% coverage:
    - Contract parsing & refusal tests (missing host/user/path, `..`
      traversal, bad port, strict mode without known-hosts, relative vs
      absolute `remote-path` + `remote-root` inheritance from
      `workshop-config`).
    - Key materialisation tests (raw PEM, base64-encoded key like
      `DOCS_SSH_KEY`, `0o600` permissions, cleanup on error, ambient
      local fallback vs CI refusal, secret redaction).
    - Transport tests with a fake `ssh` / `ssh-keyscan` harness proving
      tar streaming, in-memory `metadata.json` injection, atomic swap
      command ordering, `atomic = false` ordering, `post-command`
      execution, failure abort before swap, and `--dry-run`.
    - End-to-end `fm deploy` + `[enforced.deploy] mode = "local"` lodge
      local-folder sink takeover test and CI workflow generation test.

**Acceptance:**
- `fm test.pytest -- packages/extensions/ssh/tests` passes with 100.0%
  coverage on `packages/extensions/ssh`.
- `fm check` and `fm drift.check` pass green across the full workspace.

### Phase 2: Abstract platforms, `[ci] optional-runners`, and per-package `[ci] runners`

Status: done 2026-12-12.

**Deliverables:**
- `packages/workshop/src/livery/workshop/contract.toml` & `_points.py` / `_ci_generate.py` / `_legs.py` / `_quality.py` / `_governance.py`:
  - Add `[ci.platform-runners]` table in root contract: maps any logical
    runner name (built-in `linux`, `macos`, `windows`, or custom tiers
    such as `linux-gpu`, `linux-large`, `macos-coreml`) to either a
    single forge runner label (`str`) or a list of forge runner labels
    (`strs`, e.g. `["self-hosted", "linux", "gpu"]`).
  - Built-in defaults when unconfigured:
    `linux -> ("ubuntu-latest",)`, `macos -> ("macos-latest",)`,
    `windows -> ("windows-latest",)`. Any unmapped logical name passes
    through literally (`name -> (name,)`).
  - Support `[ci.platform-runners]` in both `[defaults]` and `[enforced]`
    layers of `<org>/workshop-config/config.toml` so an org or lodge can
    remap abstract platforms and custom tiers without touching any
    repository's `workshop.toml`.
  - Add root `[ci] optional-runners` (`strs`): specialized logical
    runners that packages are permitted to target (never spawned on a
    check run unless at least one package targeting them is affected or
    unproved).
  - Add per-package `[ci] runners` (`strs`) in `[contract.package.ci]`:
    - When absent, the package inherits root `[ci] runners`.
    - When set, every listed runner must appear in root `[ci] runners`
      or root `[ci] optional-runners` (refusing undeclared or arbitrary
      runner names so packages cannot hijack unauthorized self-hosted
      runners).
    - Examples: `runners = ["linux-gpu", "windows", "macos"]` (runs CUDA
      + Linux CPU tests on `linux-gpu` and CPU tests on Windows/macOS,
      skipping plain CPU `linux`); `runners = ["macos"]` (macOS-only
      CoreML package); `runners = ["linux-gpu"]` (GPU-only Linux
      package).
  - Keep logical runner names as the canonical keys for `[ci.shards]`,
    `[ci.pull-request-shards]`, `[ci.runner-env]`, `proved` leg keys,
    `ci.timings`, `ci.balance`, and `ci.degrade`; expose the active
    logical runner name to CI entries and pass resolved
    `platform_runners` into `CIWorkspaceSpec` and `ci.legs` dynamic
    matrix output (`runs_on` alongside logical `os`).
  - Dynamic leg planning & per-runner package scoping:
    - `ci.legs` includes an `optional-runners` leg only when at least
      one package targeting that runner needs to run (affected/unproved),
      keeping scarce GPU servers idle on ordinary PRs.
    - On any CI leg, `fm check` (and `coverage.leg` / `coverage.union` /
      `ci.fold`) scopes each package strictly to legs whose logical
      runner name appears in that package's effective runner set (so
      `linux-gpu` runs only packages that target `linux-gpu`, and plain
      `linux`/`windows`/`macos` skip packages that exclude them).
    - On local `fm check` (outside CI), filter packages by **OS family**
      derived from their effective runner set (`linux-gpu` -> `linux`,
      `macos` -> `macos`, `windows` -> `windows`): a `runners =
      ["linux-gpu", "windows", "macos"]` package still runs its local
      CPU gate on Linux/Windows/macOS (leaving heavy GPU tests to skip
      via CUDA availability / runner env), while a `runners = ["macos"]`
      CoreML package skips cleanly on local Linux/Windows with a clear
      notice.
  - Governance protection (`_governance.py` / CODEOWNERS):
    - Automatically include any `packages/<pkg>/workshop.toml` that
      declares `[ci] runners` in generated CODEOWNERS (governed by the
      workspace/governance owners) alongside root `workshop.toml`, so
      neither routing a package onto an optional GPU server nor dropping
      a platform can happen without review.
- `packages/forge/src/livery/forge/_ci_types.py`, `_ci_actions.py`, `_ci_gitlab.py`:
  - Add `runner_labels: Mapping[str, tuple[str, ...]]` on
    `CIWorkspaceSpec`.
  - Render `runs-on: <label>` for 1-element tuples and
    `runs-on: [label1, label2]` for multi-label tuples on GitHub Actions
    and Gitea Actions (for static jobs, static matrices, and dynamic
    `legs` matrices using `runs-on: ${{ matrix.runs_on }}` while
    preserving `matrix.os` as the logical runner key).
  - Render mapped labels cleanly into `tags: [...]` on GitLab CI.
- `packages/lodge/src/livery/lodge/_config.py`:
  - Map `linux`/`macos`/`windows` (matching the lodge's active runner
    OS/label) in the lodge's generated `<org>/workshop-config` under
    `[enforced.ci.platform-runners]` so repos declaring abstract
    platforms work in local lodges out of the box.
- Tests:
  - Unit & snapshot tests in `packages/forge/tests/`,
    `packages/workshop/tests/`, `packages/extensions/coverage/tests/`,
    and `packages/lodge/tests/` covering: built-in abstract platform
    defaults, `[ci] optional-runners` + per-package `[ci] runners`
    allow-list refusals, `ci.legs` skipping idle `optional-runners` and
    spawning them when affected, per-leg package filtering in `fm check`
    and `coverage.union` / `ci.fold`, OS-family local `fm check`
    filtering, CODEOWNERS governance protection on packages declaring
    `[ci] runners`, `<org>/workshop-config` `[defaults]` and
    `[enforced]` overrides, multi-label `runs-on` / `tags` rendering,
    and backwards compatibility for literal `ubuntu-latest` configs.

**Acceptance:**
- `fm test.pytest -- packages/forge/tests packages/workshop/tests packages/extensions/coverage/tests packages/lodge/tests`
  passes green.
- `fm check` and `fm drift.check` pass green across the full workspace.

### Phase 3: Sub-package `[[ci.test-routes]]` (per-test-file runner routing)

Status: pending.

**Deliverables:**
- `packages/workshop/src/livery/workshop/contract.toml` & `_points.py` / `_legs.py` / `_quality.py` / `_governance.py`:
  - Add `[[ci.test-routes]]` under `[contract.package.ci]` with `paths`
    (`strs`: package-relative glob patterns such as `"tests/gpu/**"`,
    `"tests/test_*_gpu.py"`, `"tests/coreml/**"`) and `runners`
    (`strs`: logical runner names allow-listed in root `[ci] runners` or
    `[ci] optional-runners`).
  - Refuse overlapping/ambiguous `[[ci.test-routes]]` globs that assign
    one test file to conflicting runner sets (or define deterministic
    first-match / explicit refusal), and refuse undeclared runners.
  - Extend `_governance.py` CODEOWNERS generation so any
    `packages/<pkg>/workshop.toml` declaring `[[ci.test-routes]]` is
    guarded identically to `[ci] runners`.
  - Integrate `[[ci.test-routes]]` into `packages/extensions/pytest`
    (`_slice.py` / `_steps.py` / `_runner.py`), `ci.legs`, and
    `packages/extensions/coverage` (`_leg.py` / `_union.py`):
    - On any CI leg, each test file matching a route runs **only** on
      legs whose logical runner is in that route's `runners` (excluded
      automatically from all other legs).
    - `ci.legs` inspects per-test-file narrowing (`proved` read-sets)
      and spawns an `optional-runners` leg (e.g. `linux-gpu`) **only**
      when at least one routed test file targeting that runner is
      unproved/affected — keeping GPU servers completely idle on pure
      CPU edits inside the same cross-platform package.
    - `coverage.leg` and `coverage.union` scope expected per-test-file
      coverage items per leg according to each file's effective runner
      set, unioning CPU + GPU + CoreML test-file parts into one package
      coverage report.
    - Local `fm check` (outside CI) automatically skips routes whose
      runners are in root `optional-runners` (unless opted in via
      `FM_RUNNER=<name>` or explicit test path argument) and filters
      default-runner routes by host OS family (`macos` routes run on
      macOS and skip cleanly on Linux/Windows).
- Tests:
  - Unit and integration tests in `packages/workshop/tests/`,
    `packages/extensions/pytest/tests/`, and
    `packages/extensions/coverage/tests/` covering: contract validation
    and allow-list refusals, per-file route matching and exclusion on
    other legs, `ci.legs` skipping `linux-gpu` on CPU-only edits and
    spawning it on GPU-affecting edits, `coverage.union` across
    disjoint CPU/GPU/CoreML leg items, local `fm check` OS-family +
    `optional-runners` skipping + `FM_RUNNER` opt-in, and CODEOWNERS
    protection.

**Acceptance:**
- `fm test.pytest -- packages/workshop/tests packages/extensions/pytest/tests packages/extensions/coverage/tests`
  passes green.
- `fm check` and `fm drift.check` pass green across the full workspace.

### Phase 4: Follow-on migration & onboarding (tracked after Phases 1–3)

Status: planned next milestone.

- Cut a release wave (dogfooding verified release assets) and validate
  on Windows.
- Stand up `<org>/workshop-config` and a dummy project on
  `gitea.humain-studios.com` passing full CI (including custom runners /
  GPU routing, internal PyPI proxy, and SSH docs deploy to
  `docs.humain-studios.com`).
- Author the new-environment onboarding documentation from the live
  rehearsal findings.

## Temporary, replaced by

| Temporary scaffold | Replaced by | Removed in |
| --- | --- | --- |
| None | — | — |

## Decision record

- **2026-12-12 — `tarfile`-over-`ssh` transport modelled on `humain-scanner`:**
  Willem pointed to `humain-scanner/src/hse/shared/duties/docs.py`
  (`docs.humain-studios.com`). Using stdlib `tarfile` piped into `ssh`
  avoids any `rsync` dependency on Windows runners or NAS hosts, while
  adding atomic staging swap by default, raw or base64 private key
  support, optional `metadata.json` emission, and `post-command` for
  `generate-index.py`.
- **2026-12-12 — Per-package `[ci] runners` + root `[ci] optional-runners` + `[ci.platform-runners]` (replacing `[[ci.tasks]]` workaround):**
  Willem ruled that runner requirements belong per package in
  `packages/<pkg>/workshop.toml`, protected by governance, and generic
  across capabilities (e.g. cross-platform packages with optional CUDA
  running `["linux-gpu", "windows", "macos"]` where `linux-gpu` covers
  both Linux CPU and GPU tests, or macOS-only CoreML packages running
  `["macos"]`). Local `fm check` filters by OS family so a
  `["linux-gpu", "windows", "macos"]` package still runs its local Linux
  CPU gate while heavy GPU tests skip on non-GPU dev hosts, and
  `ci.legs` only spawns `optional-runners` when an affected package
  needs them.
- **2026-12-12 — Add Phase 3 (`[[ci.test-routes]]`) to avoid artificial package splitting:**
  Willem asked whether splitting cross-platform packages into separate
  interface + platform packages was avoidable when only specific heavy
  tests (e.g. GPU/CUDA or macOS CoreML) need a specialized runner.
  Added Phase 3 (`[[ci.test-routes]]` in `packages/<pkg>/workshop.toml`)
  so per-test-file routing plugs directly into livery's existing
  per-file `proved` narrowing, `ci.legs`, and `coverage.union` on top of
  Phase 2's `[ci.platform-runners]` + `[ci] optional-runners` foundation.

## Open

None — executing Phases 1–3.
