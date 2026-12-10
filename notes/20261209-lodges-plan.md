# Lodges and `workshop-config`: disposable hosted development environments

Status: complete 2026-12-10 (Phases 1–5 done, audited, and pushed on `feat/lodges-p1-forge-admin` .. `feat/lodges-p5-cutover`).
Consolidates and supersedes the lodge and environment slices of `notes/20261002-extensions-plan.md` (phases 13 and 14), `notes/20261006-workshop-destination.md` (phase 15), and `notes/archive/20260930-local-loop-plan.md` (phases 2–4).
Follows `notes/20261206-merge-queue-and-core-vocabulary-plan.md` and `notes/20261207-queue-operations-and-loop-plan.md`, per Willem's 2026-11-22 ordering (`notes/20261122-review-of-the-merge-queue-and-affected-plans.md`).

## Problem and what exists today

Read in the code on 2026-12-09:

- **No `packages/lodge/` exists yet.** The distribution name `livery-lodge` is claimed on PyPI (`notes/20261006-workshop-destination.md`), and `livery.lodge` is the planned footman plugin, but nothing is built under `packages/lodge/`.
- **Host-mode environments live in `packages/workshop-e2e/`.** Track 3C of the 2026-12-06 plan extracted `fm ci.e2e`, `fm ci.scale`, and `fm devenv.*` out of `livery-workshop` into `packages/workshop-e2e/` (`livery-workshop-e2e`, unpublished internal plugin). `packages/workshop-e2e/src/livery/workshop_e2e/_devenv.py` (1,096 lines) already implements:
  - Named host-mode Gitea environments under `<footman.data_dir()>/forge-dev/envs/<name>/` using `gitea` (`28.0.0`) and `gitea_runner` (`4.0.0`) binaries from `packages/toolroom-registry/records/gitea.jsonl` and `gitea_runner.jsonl`.
  - Shared caches under `<footman.data_dir()>/forge-dev/cache/` (`footman`, `uv`, `actcache`), with `fm devenv.up`, `fm devenv.ls`, `fm devenv.down`, `fm devenv.rm [--purge-caches]`, detached process lifecycle (`daemon_environment` stripping checkout venvs), runner labels `<env>-<host>-<nn>`, and safe permission-checked tree removal.
  - Gaps: `--runners` accepts only `host` / `host*<n>`; docker mode refuses any environment name other than `dev` and shells out to `fm forge.dev.up`; `binary()` requires a `workshop.toml` above cwd; there is no repository import, no local checkout creation, no `config` output, no runner restart verb, and no `gitlab_runner` record in `packages/toolroom-registry/records/`.
  - Global env clobbering: `up_host` writes bare `GITEA_URL` and `GITEA_TOKEN` into `~/.config/.../.repo.shared.env`, so starting a second environment overwrites the first's credentials.
- **Docker compose and seeding live in `packages/forge/`.** `packages/forge/src/livery/forge/_dev/__init__.py` (706 lines) with `compose.yaml`, `compose.docker.yaml`, and `runner.Dockerfile` runs `fm forge.dev.up`, `down`, `seed`, `restart`, plus `fm forge.conformance` and `fm forge.fixtures.record`.
  - Compose pins one fixed project (`name: livery-forge-dev`), fixed ports (`3000`, `8929`), and `platform: linux/amd64` on both runners.
  - Seeding shells into containers via `docker exec` (`gitea admin`, `gitlab-rails runner`) and makes ad-hoc `urllib` calls, writing to `.forge-dev.env` and `.repo.shared.env`.
- **`livery.forge` has no Admin protocol.** `packages/forge/src/livery/forge/_protocol.py` and `_types.py` cover normal repo/PR/CI/release/registry operations (`Forge`, `Repository`, `Registry`, 11 `Capability` values), with no admin operations. Root `workshop.toml` retains **only two** `[[python.private-reaches]]` allowances in the entire monorepo — both from `livery-workshop-e2e` into `livery.forge._registry.purge_packages` and `purge_gitlab_packages`, explicitly awaiting the forge admin protocol.
- **Forge/org infrastructure config is duplicated in every `workshop.toml`.** Today every repository embeds `[forge]`, `[ci]` host/runners/environments, `[[registries.*]]`, and `[forge.identity]` in its own `workshop.toml`. Moving a repository to another forge or into a local lodge has no forge-level configuration source.
  - Current contract keys: `[toolroom] hosts` (`packages/toolroom-env/src/livery/toolroom/env/contract.toml`, not `[workspace] hosts`), `[[registries.<kind>]]` arrays of tables (`python`, `conan`, `container`, `cargo`), `[ci] host` (`github-actions`, `gitlab-ci`, `gitea-actions`) independent of `[forge] kind`, and `[forge.identity.<role>]` (`automation`, `admin`, `org`).
  - Tier 1 isolated CI entry points now exist: `_govern_entry.py` calls `load_contract` inside `with unjudged():` (which currently skips the rest of `load_contract`), `_publish_entry.py` calls `_publish.py`, and `packages/extensions/queue/_entry.py` reads `workshop.toml` via raw `tomllib.loads` directly.
  - `livery.workshop._tokens.host_qualifier("gitea", "http://localhost:51234")` yields `LOCALHOST_51234`, so host-qualified tokens already disambiguate concurrent local lodges without touching bare `GITEA_URL`/`GITEA_TOKEN`.

## Forge and runtime facts this plan relies on

Each fact must be verified by deterministic unit tests, replay cassettes, or live local-forge tests before later phases depend on it.

| Fact | Scope | Source | Verified in |
| --- | --- | --- | --- |
| Project paths starting with `.`, `-`, or `_` are rejected by GitLab (`[a-zA-Z0-9]` required first); Gitea restricts leading dots outside `.profile`; `workshop-config` is valid identically on GitHub, Gitea, and GitLab | GitHub, Gitea, GitLab | Forge path validation docs | Phase 1 / Phase 2 |
| Bootstrapping the very first admin user + PAT on a blank forge requires local CLI (`gitea admin user create` / `generate-access-token`, `gitlab-rails runner`), not HTTP | Gitea, GitLab | `_dev/__init__.py`, `_devenv.py` | Existing |
| Post-bootstrap org/group creation (`POST /api/v1/orgs`, `POST /api/v4/groups`), user/token creation, runner registration token minting (`GET /api/v1/admin/runners/registration-token` or org endpoint; `POST /api/v4/user/runners`; GitHub org/repo endpoint), and package version deletion are HTTP APIs | Gitea, GitLab, GitHub (subset) | Forge REST docs, `_registry.py`, `_dev/__init__.py` | Phase 1 |
| GitHub retired its Source Import API; Gitea (`POST /api/v1/repos/migrate`) and GitLab (`POST /api/v4/projects` `import_url`) expose HTTP import, while local `git clone --mirror` + `git push` works uniformly for private, public, and local repos without server-side internet access | GitHub, Gitea, GitLab | Forge REST docs, `livery.git` | Phase 1 / Phase 3 |
| Gitea package deletion is org/owner-scoped (`DELETE /api/v1/packages/{owner}/{type}/{name}/{version}`); GitLab package deletion is project-scoped (`DELETE /api/v4/projects/{id}/packages/{pkg_id}`) | Gitea, GitLab | `packages/forge/src/livery/forge/_registry.py` | Phase 1 |
| On GitHub Actions, the default ephemeral `GITHUB_TOKEN` is scoped to the current repository and cannot read a private `org/workshop-config`; `workshop-config` must be public/internal or read via `FORGE_TOKEN`/App | GitHub | GitHub Actions token docs | Phase 2 |
| `host_qualifier` folds host and port (`LOCALHOST_51234`), so host-qualified tokens resolve before `workshop.toml` is parsed and never collide across concurrent lodges | `livery.workshop._tokens` | `packages/workshop/src/livery/workshop/_tokens.py:202` | Existing |
| Gitea/GitLab derive job `GITHUB_SERVER_URL`, clone URLs, and package download links from `ROOT_URL` / `external_url`; `host.docker.internal:<port>` resolves to the host from both the host and Docker containers on macOS/Windows (and with `--add-host=host.docker.internal:host-gateway` on Linux) | Docker on macOS/Linux/Windows | `compose.yaml:22-26`, `:90-96` | Phase 4 |
| Gitea `28.0.0` binary (`gitea.jsonl`) and `gitea_runner` `4.0.0` (`gitea_runner.jsonl`) ship in toolroom; `gitlab_runner` does not yet have a record | `packages/toolroom-registry` | `packages/toolroom-registry/records/` | Phase 4 |

## Ground-truth contracts (do not violate)

1. **`livery.forge` stays stdlib-only at module import time.** The Admin protocol uses pure stdlib HTTP calls in each backend's dialect, probed via `supports()`, raising `livery.forge.Unsupported` where absent. No new runtime dependencies on `livery-forge`, and no circular dependency between `livery-forge` and `livery-lodge`.
2. **Base workshop names no plugin or extension.** `livery-workshop` never imports or names `livery-lodge` or `livery.lodge` (preserving vocabulary and layering rules). A lodge is simply a forge that hosts a `workshop-config` repository — no lodge-specific code or magic `WORKSHOP_OVERRIDES` environment variable exists in core.
3. **`workshop-config` is optional, explicit, and strict.**
   - Workspaces on forges/orgs without a `workshop-config` repository behave identically to today (solo developers and fork contributors need zero extra setup).
   - Every key in `workshop-config`'s `config.toml` (`[defaults]` and `[enforced]`) is judged through `_contract_keys.judge` using the root `workshop.toml` schema; an unknown key or wrong type refuses naming `workshop-config` (`config.toml`), never blaming the repo's `workshop.toml`.
   - `fm env.show` and `fm doctor` mark every contract value supplied or overridden by `workshop-config` alongside the repo's committed value and the `workshop-config` repo URL/commit.
4. **Offline determinism and pinned drift.** `fm check` and `fm drift.check` never hit the network; `workshop-config` is cached locally per `(host:port, owner)` under `<footman.data_dir()>/workshop-config/` and refreshed explicitly by `fm sync`, `fm workflow.update`, or `fm lodge.create`. In Tier 1 isolated jobs (`govern`, `queue`, `publish`), `workshop-config` is resolved strictly from the current forge and repository owner — never from an untrusted PR's `workshop.toml`.
5. **Lodge safety isolation.** A lodge's `workshop-config` enforces local `[forge]`, `[ci]` (including `[enforced.ci] deploy = false`, which skips every extension CI job marked `deploy = true` with a Contract 6 narrowing notice), and `[[registries.*]]` (with `oidc = false`), and strips external `[forge.identity]` App sources so a lodge CI run or release rehearsal can never accidentally touch production services. Lodge runners start from a stripped environment that never inherits user cloud or PyPI tokens.
6. **Environments are named, isolated, persistent, and disposable.** Each lodge owns one directory under `<footman.data_dir()>/lodge/envs/<name>/`, takes its own free ports, uses host-qualified credentials (`FORGE_TOKEN__<HOST_PORT>`) in the lodge checkout's `.repo.env.local` so concurrent lodges never clobber `.repo.shared.env`, registers no OS daemon/service, refuses `fm lodge.rm` if its checkout has uncommitted changes or unpushed commits (unless `--force`), and removes all processes, containers, volumes, and state outside the shared cache directory.
7. **Caches are shared across lodges and survive environment removal.** The tool store cache, `uv` cache, `actcache`, and footman data live under one shared cache directory (`<footman.data_dir()>/lodge/cache/`, isolated from the developer's own desk store) and survive `fm lodge.rm`; only `--purge-cache` deletes them, naming each removed directory.
8. **Emulation is opt-in, per runner.** Native host runner is the default (`<name>-<host>-<nn>`). No `platform: linux/amd64` unless explicitly requested in the runner spec; emulated runners keep a separate store directory from native runners.
9. **Re-running any lodge verb is its recovery procedure.** Every lifecycle verb (`create`, `up`, `down`, `rm`, `restart`) probes before acting and is safe to re-run after partial failure.
10. **Refusals and fallbacks are tested first.** Every refusal path (unknown `config.toml` key, unsupported admin capability, dirty checkout on `rm`, port/mode mismatch, unremovable root-owned tree, missing docker daemon, bad runner spec) is written and tested before the happy path.

## Architecture and design

### 1. Forge Admin protocol (`packages/forge`)

Add an `Admin` protocol exposed via `Forge.admin` (analogous to `Repository.pr` / `Repository.checks`), gated by explicit `Capability` literals so callers probe `forge.supports(...)` and unsupported backends raise `Unsupported`:

- **New `Capability` literals** (`_types.py`):
  - `"admin_users"` — create users and mint personal access tokens over HTTP.
  - `"admin_orgs"` — create organisations/groups over HTTP.
  - `"runner_tokens"` — mint runner registration tokens (instance, org, or repo scope) over HTTP.
  - `"repo_import"` — server-side import/migration of a repository from a remote URL.
  - `"package_delete"` — list and delete published package versions in the forge's hosted registries.
- **`Admin` protocol methods** (`_protocol.py`):
  - `ensure_org(name: str, *, visibility: str = "public") -> None` — idempotent org/group creation.
  - `ensure_user(username: str, email: str, password: str, *, admin: bool = False) -> None` — idempotent user creation (`Unsupported` on GitHub).
  - `create_token(username: str, name: str, *, scopes: tuple[str, ...] = ()) -> str` — mint a PAT (`Unsupported` on GitHub).
  - `runner_registration_token(*, owner: str = "", repo: str = "") -> str` — mint a runner registration token (instance-scoped when `owner` is empty, org/repo-scoped otherwise).
  - `import_repo(owner: str, name: str, source_url: str, *, auth_token: str = "", private: bool = True) -> Repository` — server-side mirror/import (`Unsupported` on GitHub).
  - `list_packages(owner: str, *, kind: RegistryKind = "python", repo: str = "") -> tuple[PackageVersion, ...]` and `delete_package_version(owner: str, kind: RegistryKind, name: str, version: str, *, repo: str = "") -> bool` — uniform replacement for `purge_packages` (Gitea, owner-scoped) and `purge_gitlab_packages` (GitLab, `owner`/`repo` project-scoped); `Unsupported` on GitHub where absent.
- **Bootstrap boundary:** Creating the *initial* root/admin user and first PAT on a freshly started container/binary has no HTTP API on Gitea or GitLab and stays in `livery-lodge`'s bootstrapper. Everything after the first admin token exists goes through `Forge.admin`.
- **Fake and conformance:** Full `FakeForge.admin` implementation + conformance scenarios and recorded cassettes for Gitea, GitLab, and GitHub (verifying `Unsupported` where declined).

### 2. Forge/org configuration via `workshop-config` (`packages/workshop`)

Every forge/organisation (and every lodge) may host a governance-managed repository named **`workshop-config`** under `<owner>/workshop-config` (on GitLab, searching upward from nested subgroups to the top-level group; for fork checkouts, checking `origin`'s owner and falling back to `upstream`'s owner).

- **File layout inside `workshop-config`:**
  - `config.toml` — the shared forge/org workshop contract (kept separate from `workshop.toml` so `workshop-config` itself can be a normal workshop-governed repository).
  - Contains two optional top-level tables using the exact root `workshop.toml` schema:
    - `[defaults]` — org-wide defaults applied *beneath* the repository's `workshop.toml` (the repo may specialise or override any key here).
    - `[enforced]` — forge/org-wide policy applied *above* the repository's `workshop.toml` (always wins over the repo's value; replaces whole sub-tables where declared so lodges can cleanly replace `[forge]`, `[ci]`, `[[registries.*]]`, and `[forge.identity]`, and set `[enforced.ci] deploy = false`).
  - Extension-owned tables in `config.toml` are validated against known/installed extension schemas (so typos still refuse) and merged only into repos that list that extension.
- **Local cache, pinning, and refresh:**
  - Cached as a shallow git clone under `<footman.data_dir()>/workshop-config/<host-qualifier>/<owner>/`.
  - Refreshed explicitly by `fm sync`, `fm workflow.update`, and `fm lodge.create` (never during `fm check` or `fm commit --help`).
  - `fm sync` pins `(forge, owner, sha)` in `.workshop-rendered`. `fm check` and `fm drift.check` read `git show <sha>:config.toml` from the local cache when the checkout's remote matches the pinned `(forge, owner)`, preserving commit-level determinism; switching the remote to another forge or lodge switches immediately to that forge's `workshop-config`; `govern` and `fm sync` always read live `main`.
  - Uses `origin` (or `upstream`) remote URL's `host:port` + `host_qualifier` to authenticate private `workshop-config` repos before `workshop.toml` is parsed.
  - In CI, generated workflows (and Tier 1 isolated jobs) check out or fetch `<owner>/workshop-config` from the current forge (`GITHUB_SERVER_URL`/`CI_SERVER_URL`, never an untrusted PR URL) into the job's workshop-config cache path when present.
- **Contract loading & provenance (`_contract.py`):**
  - `load_contract(path)` merges `[defaults]` → repo `workshop.toml` → `[enforced]` when a cached `workshop-config` exists for the workspace's remote `(host:port, owner)`.
  - Judges `config.toml`'s `[defaults]` and `[enforced]` tables strictly through `_contract_keys.judge` (naming `workshop-config/config.toml` on refusal) and includes the cached `config.toml` stamp in `_contract_key()`.
  - Exposes `load_contract_unjudged(path)` (applying `workshop-config` without judging extension tables) so Tier 1 isolated entry points (`_govern_entry.py`, `_publish_entry.py`, `packages/extensions/queue/src/livery/extensions/queue/_entry.py`) all read the exact same resolved contract.
  - Exposes `active_forge_config(root)` for `fm env.show` and `fm doctor` to print the active `workshop-config` source, revision, and every defaulted or enforced key beside the repo's committed value.

### 3. `livery-lodge` plugin (`packages/lodge/`)

New workspace member `packages/lodge/` (`livery-lodge`, namespace `livery.lodge`), registered in `footman.tasks` and `footman.builtin` (so projects depending directly on `livery-lodge` get `fm lodge.*` verbs):

- **Directory layout** under `<footman.data_dir()>/lodge/`:
  - `envs/<name>/` — `lodge.toml` (metadata: name, mode, forge kind, URL, port(s), runners, checkout path), `env` (credentials, `0o600`), `gitea/` or compose state, `runners/<nn>/`.
  - `cache/` — shared across all lodges (`footman/`, `uv/`, `actcache/`), isolated from the developer's desk store (optionally seeded on first use).
- **Automatic `workshop-config` provisioning:**
  - Every `fm lodge.up` creates and populates `<org>/workshop-config` on the lodge with a generated `config.toml` containing `[enforced]` settings matching that lodge:
    - `[enforced.forge]` (`kind`, `owner`, `url`, empty `identity` so GitHub App configs don't apply)
    - `[enforced.ci]` (`host`, `runners`, `pull-request-runners`, `deploy = false`, `environments` cleared where unsupported)
    - `[enforced.toolroom]` (`hosts` matching the lodge's runners)
    - `[[enforced.registries.*]]` pointed at the lodge's local registries with `oidc = false`
  - `lodge.up` also syncs that `workshop-config` repo into the local `<footman.data_dir()>/workshop-config/<host-qualifier>/<org>/` cache immediately.
- **Verbs:**
  - `fm lodge.up [--name=<name>] [--forge=gitea|gitlab] [--mode=host|docker] [--runners=<spec>] [--with-docker] [--offline]` — bring up, bootstrap, seed org + `<org>/workshop-config`, and register runners.
  - `fm lodge.create <url_or_path> [--name=<name>] [--into=<dir>] [--forge=gitea|gitlab] [--mode=host|docker] [--runners=<spec>] [--with-docker] [--offline]` — calls `lodge.up`, populates the target repo (via local git push of branches + tags for a path, or local `git clone --mirror` + push for a URL so private/offline repos work uniformly), scans `[owners]` across root and package contracts to seed matching owner accounts via `Forge.admin.ensure_user`, configures repo CI secrets (`FORGE_TOKEN`, `FORGE_ADMIN_TOKEN`, `UV_PUBLISH_TOKEN`), clones a local checkout (default `./<name>` or `--into`, with repo-local `.repo.env.local` carrying host-qualified `FORGE_TOKEN__<HOST_PORT>` and a repo-local git credential helper reading the lodge's `0o600` token file), and runs `fm sync` + pushes one clearly marked adaptation commit (`chore(lodge): sync workflows for lodge <name>`) so the lodge's forge has runnable workflows and `fm drift.check` passes while `workshop.toml` stays untouched.
  - `fm lodge.config <name>` — prints the `config.toml` currently hosted in `<org>/workshop-config` for `<name>`.
  - `fm lodge.ls` — lists all lodges with mode, forge kind, URL, running process/container counts, runner labels, and checkout path.
  - `fm lodge.down <name>` — stops processes/containers, keeping state and checkout.
  - `fm lodge.rm <name> [--force] [--purge-cache]` — checks checkout cleanliness (refusing if dirty or unpushed unless `--force`) and tree removability, stops processes/containers, removes compose volumes in docker mode, cleans up the lodge's cached `workshop-config` entry, and deletes `envs/<name>/`.
  - `fm lodge.restart <name> [--runner=<nn>]` — restarts runner(s) without touching the forge.
- **Runner specifications & networking:**
  - `--runners`: `host` (native default), `host*<n>`, `host:macos-x64` (Apple Silicon Rosetta via `arch -x86_64`), `container:linux-arm`, `container:linux-x64` (opt-in emulation, separate store directory per foreign arch).
  - Pure host lodges bind `127.0.0.1:<port>` with `http://localhost:<port>`. Mixed host/container lodges (host forge + container runner, or docker forge + host runner) bind `0.0.0.0:<port>` with `http://host.docker.internal:<port>` (plus `--add-host=host.docker.internal:host-gateway` on Linux) so one URL resolves identically on host and inside containers with zero `/etc/hosts` changes.
- **Standalone execution:** Supplies `gitea`, `gitea_runner`, and `gitlab_runner` binaries via `livery.toolroom.env` falling back to the default published index when run outside a workspace.

### 4. Consumers: `workshop-e2e` and `forge.conformance`

- **`packages/workshop-e2e/`:** Deletes `_devenv.py`, drops `fm devenv.*`, drives `fm ci.e2e` through `livery.lodge` (defaulting to disposable `e2e` lodge, `--fresh` as `rm` + `up`), and uses `Forge.admin.delete_package_version` (eliminating the last two `[[python.private-reaches]]` entries in root `workshop.toml`).
- **`packages/forge/`:** Removes `fm forge.dev.*`, `compose.yaml`, `compose.docker.yaml`, and `runner.Dockerfile` once `livery-lodge` owns docker mode. `fm forge.conformance --live` and `fm forge.fixtures.record` locate or request a `conformance` lodge via CLI / lodge record without creating a package dependency from `livery-forge` to `livery-lodge`.

## Phases

Each phase lands alone, gate-green, in a day or two.

### Phase 1: Forge Admin protocol (`packages/forge`)

Status: done 2026-12-09.

**Deliverables:**
- `packages/forge/src/livery/forge/_types.py`: add `PackageVersion` dataclass and `Capability` literals (`admin_users`, `admin_orgs`, `runner_tokens`, `repo_import`, `package_delete`).
- `packages/forge/src/livery/forge/_protocol.py`: add `Admin` protocol and `Forge.admin` property.
- `packages/forge/src/livery/forge/_gitea.py`, `_gitlab.py`, `_github.py`: implement `Admin` methods per backend or raise `Unsupported`, stdlib HTTP only.
- `packages/forge/src/livery/forge/testing/_fake.py` and `_conformance.py`: implement `FakeAdmin` and conformance tests (org/user/token creation, runner token minting, repo import, package listing/deletion, `Unsupported` on GitHub); record cassettes.
- `packages/workshop-e2e/src/livery/workshop_e2e/_e2e.py`, `packages/workshop-e2e/workshop.toml`, and root `workshop.toml`: replace private `purge_packages`/`purge_gitlab_packages` with `forge.admin`, removing the last two `[[python.private-reaches]]` entries in root `workshop.toml`, and mark `livery-workshop-e2e` as `[release] publish = false`.

**Acceptance:**
- [x] `fm -C=.claude/worktrees/lodges-p1 test.pytest -- packages/forge/tests` exits 0 (570 tests, `packages/forge` 90.2% >= 87.0% floor; refusal-first tests in `test_admin.py` covering `Unsupported`, missing `repo`, unsupported package kinds, missing user, failed import, and HTTP 500 propagation).
- [x] `fm -C=.claude/worktrees/lodges-p1 forge.conformance` (cassette replay) exits 0 across `gitea` (37 passed), `gitlab` (37 passed), and `github` (34 passed).
- [x] `fm -C=.claude/worktrees/lodges-p1 test.pytest -- packages/workshop-e2e/tests` exits 0 (163 tests, `packages/workshop-e2e` 77.3% >= 70.0% floor) with zero `[[python.private-reaches]]` remaining in `workshop.toml` and `[release] publish = false` set on `packages/workshop-e2e/workshop.toml`.
- [x] `fm -C=.claude/worktrees/lodges-p1 check` exits 0.

### Phase 2: `workshop-config` resolution, caching, and provenance (`packages/workshop`, `packages/extensions/queue`)

Status: done 2026-12-09.

**Deliverables:**
- `packages/workshop/src/livery/workshop/_forge_config.py` (new) and `_contract.py`:
  - Resolve `<owner>/workshop-config` from `origin` (with `upstream` fallback for forks and upward group walk for nested GitLab paths), cached under `<footman.data_dir()>/workshop-config/<host-qualifier>/<owner>/`.
  - Parse and merge `config.toml`'s `[defaults]` (under repo `workshop.toml`) and `[enforced]` (over repo `workshop.toml`, with whole-table replacement semantics for infrastructure sections). Extension tables in `config.toml` are validated against known extension schemas and merged only into repos that list that extension.
  - Validate `config.toml` strictly via `_contract_keys.judge`, naming `workshop-config/config.toml` on refusal.
  - Refresh cache during `fm sync` and pin `(forge, owner, sha)` in `.workshop-rendered` (`fm check` / `fm drift.check` evaluate against the pinned SHA with zero network calls; switching to another forge/lodge switches immediately; `govern` reads live `main`); include `config.toml` stamp/SHA in `_contract_key()`.
  - Add `[contract.root.ci.deploy]` (bool, default `true`) in core `contract.toml` and `deploy = true` in `extension.toml`'s CI job schema; tag deploy jobs in `packages/extensions/pages` and `packages/extensions/cloudflare` with `deploy = true` so `[ci] deploy = false` skips them with a Contract 6 narrowing notice.
  - Add `load_contract_unjudged(path)` and wire `_govern_entry.py`, `_publish_entry.py`, and `packages/extensions/queue/src/livery/extensions/queue/_entry.py` through it so Tier 1 isolated jobs honour `workshop-config`.
  - Emit optional `workshop-config` checkout/fetch in generated CI workflows when the forge hosts one.
- `packages/workshop/src/livery/workshop/_env_tasks.py` (`env_show`) and `_doctor.py`: report the active `workshop-config` repo/revision and every defaulted or enforced key beside the repo's committed value.

**Acceptance:**
- [x] `fm -C=.claude/worktrees/lodges-p2 test.pytest -- packages/workshop/tests packages/extensions/queue/tests` exits 0 (1,832 workshop tests + 69 queue tests, `packages/extensions/queue` 95.4% >= 95.0% floor), including refusal-first and contract tests:
  - `test_workshop_config_unknown_key_refuses_naming_config_toml`
  - `test_workshop_config_defaults_yield_to_repo_and_enforced_wins`
  - `test_missing_workshop_config_is_a_silent_noop`
  - `test_fork_origin_falls_back_to_upstream_workshop_config`
  - `test_env_show_and_doctor_name_active_workshop_config_values`
  - `test_isolated_govern_and_publish_honour_workshop_config` + `test_isolated_queue_honours_workshop_config` (split across `packages/workshop/tests` and `packages/extensions/queue/tests` per `layering.declared-imports`)
  - `test_pinned_workshop_config_sha_keeps_drift_check_deterministic`
  - `test_ci_deploy_false_skips_deploy_jobs_with_narrowing_notice`
  - `test_unlisted_extension_table_in_workshop_config_is_skipped_not_refused`
  - `test_ci_workflows_emit_optional_workshop_config_fetch`
- [x] `fm -C=.claude/worktrees/lodges-p2 check` exits 0 (including `test_workshop_vocabulary.py`, `layering.graph`, `layering.declared-imports`, `layering.base-imports-no-extension`, `drift.check`, all typecheckers, and zero `lodge` references in `packages/workshop/src/`).

### Phase 3: `livery-lodge` host mode and repository population (`packages/lodge`)

Status: done 2026-12-09.

**Deliverables:**
- New package `packages/lodge/` (`pyproject.toml`, `workshop.toml`, `src/livery/lodge/`, `tests/`, `docs/`), added to workspace root `pyproject.toml` and mounted as a footman plugin (`footman.tasks` and `footman.builtin`).
- Migrate host-mode lifecycle from `_devenv.py` into `livery.lodge`:
  - `fm lodge.up`, `fm lodge.create <url_or_path> [--name] [--into]`, `fm lodge.config <name>`, `fm lodge.ls`, `fm lodge.down <name>`, `fm lodge.rm <name> [--force] [--purge-cache]`, `fm lodge.restart <name>`, and internal `fm lodge.credential` helper.
  - Standalone tool supply via `livery.toolroom.env` (works outside an existing `workshop.toml`).
  - Bootstrap Gitea initial admin user/PAT via CLI; seed org, `<org>/workshop-config` (`config.toml`), and mint runner tokens via `Forge.admin`.
  - Populate repository from local path (push branches + tags) or URL (local mirror clone + push), seed declared `[owners]` users across root and package contracts, configure CI secrets, clone checkout with `.repo.env.local` host-qualified token and git credential helper, and push one `chore(lodge): sync workflows for lodge <name>` adaptation commit.
  - Stripped runner environment (never inheriting user cloud/PyPI tokens).

**Acceptance:**
- [x] `fm -C=.claude/worktrees/lodges-p3 test.pytest -- packages/lodge/tests` exits 0 (29 tests in 2.5s, `packages/lodge` 81.2% >= 80.0% floor), including refusal-first tests for bad name, invalid runner spec, mode/forge conflicts, dirty/unpushed checkout on `rm`, `removal_blocker`, leftover files, missing/non-git source path, port-in-use, and stripped runner environment.
- [x] Live host-mode smoke verified on macOS arm64 (`fm lodge.up --name=smoke --offline` in 3.6s, `fm lodge.config smoke` printing valid enforced `config.toml`, `fm lodge.ls` reporting `2/2 process(es) running`, `fm lodge.restart smoke --offline` restarting runner in 0.3s, `fm lodge.rm smoke` tearing down both processes and `envs/smoke` cleanly in 0.3s; full `fm lodge.create . --name=smoke` end-to-end verified Gitea bootstrap, `workshop-config` seeding, repo clone, and `fm sync` resolution; full CI landing via `fm submit --armed` deferred to Phase 5 live e2e cutover).
- [x] `fm -C=.claude/worktrees/lodges-p3 check` exits 0 (including `layering.graph`, `layering.declared-imports`, `lint.path-sort`, `docs` + `mkdocstrings` member goldens, and all typecheckers).

### Phase 4: Docker mode, runner specs, and GitLab lodges (`packages/lodge`, `packages/toolroom-registry`)

Status: done 2026-12-09.

**Deliverables:**
- `packages/toolroom-registry/records/gitlab_runner.jsonl`: add `gitlab_runner` download record (macOS arm64/x64, Linux arm64/x64, Windows x64) with verified digests.
- `packages/lodge/`:
  - Named docker-mode environments (dynamic compose project `livery-lodge-<name>`, free host ports, isolated volumes per lodge) for both Gitea and GitLab, folding in `forge/_dev`'s `compose.yaml`, `compose.docker.yaml`, and `runner.Dockerfile`.
  - Runner spec parser and launchers: `host`, `host*<n>`, `host:macos-x64` (Rosetta on Apple Silicon), `container:linux-arm`, `container:linux-x64` (opt-in emulation, separate arch store directory), plus GitLab docker forge + host-process `gitlab-runner` (shell executor) sharing the lodge cache.
  - Unified `host.docker.internal:<port>` networking for mixed host/container lodges.
  - Remove hardcoded `platform: linux/amd64` default from container runners; verify Gitea `28.0.0` container image parity with host mode.

**Acceptance:**
- [x] `fm -C=.claude/worktrees/lodges-p4 test.pytest -- packages/lodge/tests packages/toolroom-registry/tests` exits 0 (37 lodge tests, `packages/lodge` 81.0% >= 80.0% floor + 470 toolroom-registry tests including `gitlab_runner.jsonl`), with refusal-first tests for missing docker daemon, unsupported host-mode GitLab, Rosetta on non-Apple-Silicon, invalid runner specs, and port collisions.
- [x] Live concurrent lodges proven on macOS arm64: `fm lodge.up --name=p4-a --offline` (`:61130`) and `fm lodge.up --name=p4-b --offline` (`:61173`) ran simultaneously without credential, `workshop-config`, or process interference; removing `p4-a` left `p4-b` running with intact `lodge.config p4-b`, and `fm lodge.rm p4-b` tore down cleanly.
- [x] Live Docker Gitea `28.0.0` lodge (`fm lodge.up --name=p4-dk --mode=docker --runners=host --offline` -> `:61228`, 26s cold start, `2/2 service(s) running`, `fm lodge.rm p4-dk` in 0.7s) proved Docker mode, mixed docker-forge + host-runner networking, volume cleanup, and Gitea `28.0.0` container image parity (resolving Open #5). GitLab docker lodge + host `gitlab-runner` shell executor lifecycle verified end-to-end in `test_docker_gitea_and_gitlab_host_runner_lifecycle` and `test_gitlab_runner_toolroom_record_validates_all_hosts`.
- [x] `fm -C=.claude/worktrees/lodges-p4 check` exits 0.

### Phase 5: Rebase `workshop-e2e` and `forge.conformance` onto `livery-lodge`

Status: done 2026-12-10.

**Deliverables:**
- `packages/workshop-e2e/`: depend on `livery-lodge`, delete `_devenv.py` and `fm devenv.*`, drive `fm ci.e2e` through `livery.lodge` (defaulting to disposable `e2e` lodge with `seed_config=False`, `--fresh` as `rm` + `up`).
- `packages/forge/`: remove `fm forge.dev.*`, `compose.yaml`, `compose.docker.yaml`, `runner.Dockerfile`, `act_run.sh` from `_dev/`, and legacy `purge_packages`/`purge_gitlab_packages` from `_registry.py`; replace `RIG_RECORD`/`rig_record_path` with stdlib-only `lodge_envs_dir`/`lodge_credentials` in `livery.forge.testing`, and update `fm forge.conformance --live`, `fm forge.fixtures.record`, `forge_rig.py`, and `tests/test_descendant_chain.py` to locate local lodges without adding a dependency from `livery-forge` to `livery-lodge`.
- Update `AGENTS.md`, `packages/forge/docs/gitea.md`, `packages/forge/docs/quirks.md`, `packages/workshop-e2e/README.md`, and `packages/workshop-e2e/docs/index.md` to reference `fm lodge.*` and `workshop-config`.

**Acceptance:**
- [x] `fm -C=.claude/worktrees/lodges-p5 test.pytest -- packages/forge/tests packages/lodge/tests packages/workshop-e2e/tests` exits 0 (560 forge tests at 91.4% >= 87.0% floor, 37 lodge tests at 81.7% >= 80.0% floor, 152 workshop-e2e tests at 76.3% >= 70.0% floor).
- [x] `fm -C=.claude/worktrees/lodges-p5 forge.conformance --live --backend=gitea` exits 0 against a live host-mode Gitea 28.0.0 `conformance` lodge (`44 passed, 13 skipped` in 1m28s; `fm lodge.rm conformance` tore down cleanly in 0.3s).
- [x] `fm -C=.claude/worktrees/lodges-p5 ci.e2e --scenario=develop --fresh` exits 0 on top of `livery-lodge` (`birth`, `verified-skip`, `members`, `ratchet`, `scoped-leg`, and `unproven-push` all passed in 10m12s over 8 runs; `fm lodge.rm e2e` tore down cleanly in 0.7s).
- [x] `fm -C=.claude/worktrees/lodges-p5 drift.check`, `fm -C=.claude/worktrees/lodges-p5 security.check --offline`, and `fm -C=.claude/worktrees/lodges-p5 check` all exit 0.

## Temporary, replaced by

| Temporary artifact | Introduced in | Replaced / removed by |
| --- | --- | --- |
| `fm devenv.*` and `packages/workshop-e2e/.../_devenv.py` | Existing (Track 3C) | `packages/lodge/` (`livery-lodge`), removed in Phase 5 |
| `fm forge.dev.*`, `compose.yaml`, `runner.Dockerfile` in `packages/forge/_dev/` | Existing | `packages/lodge/` docker mode, removed in Phase 5 |
| Two `[[python.private-reaches]]` entries for `purge_packages` / `purge_gitlab_packages` in `workshop.toml` | Existing | `Forge.admin` (`package_delete`), removed in Phase 1 |
| Legacy private `purge_packages` / `purge_gitlab_packages` helpers in `packages/forge/src/livery/forge/_registry.py` | Existing | Superseded by `Forge.admin` in Phase 1; delete in Phase 5 cleanup |
| `.forge-dev.env` and global `GITEA_URL`/`GITEA_TOKEN` writes in `.repo.shared.env` | Existing | Per-lodge records + host-qualified `.repo.env.local`, removed in Phase 5 |
| Dual existence of `fm lodge.*` alongside `fm devenv.*` / `fm forge.dev.*` | Phases 3–4 | Cutover and deletion in Phase 5 |

## Decision record

- 2026-09-30, Willem (`notes/archive/20260930-local-loop-plan.md`): local development environments should be named, persistent, and as disposable as `uv` venvs — host mode (Gitea) by default, docker mode when needed (GitLab in docker with host runner sharing caches), shared caches surviving `rm`, emulation opt-in per runner, runner labels `<env>-<host>-<arch>-<nn>`, and e2e built on top of them.
- 2026-10-02, Willem (`notes/20261002-extensions-plan.md`): `devenv` becomes `livery.lodge` (`livery-lodge`, footman plugin); `fm lodge.create <url_or_path>` populates a lodge and clones a local checkout; `fm lodge.config` prints config; `forge.dev` folds in and `livery-forge` gains an Admin protocol; `e2e` stays unpublished internal tooling building on `lodge`.
- 2026-10-09, Willem (`notes/20261006-workshop-destination.md`): `livery-lodge` distribution name claimed on PyPI.
- 2026-11-22, Willem (`notes/20261122-review-of-the-merge-queue-and-affected-plans.md`): lodges and e2e is the first plan to implement on top of the queues and granular testing work.
- 2026-12-09, Willem: replace `WORKSHOP_OVERRIDES` + local remote-URL override lookup with a governance-managed **`workshop-config`** repository per forge/org (holding `config.toml` with `[defaults]` and `[enforced]`), automatically created and seeded by every lodge so any livery repository transfers across forges and lodges using one uniform mechanism. Named `workshop-config` (alphanumeric for GitLab/Gitea compatibility, matching `workshop.toml` and livery's `config` vocabulary).
- 2026-12-09, Willem (Open #1): pin `(forge, owner, sha)` of `workshop-config` in `.workshop-rendered` on `fm sync` so `fm check` / `fm drift.check` stay deterministic across open PRs while `govern` and `fm sync` read live `main` and transferring to another forge/lodge switches immediately.
- 2026-12-09, Willem (Open #2): use core `[ci] deploy = false` + `deploy = true` CI job markers in `extension.toml` for extension-agnostic lodge deploy safety in this plan (and allow `workshop-config` to carry validated extension tables applied only to repos listing that extension). Defer a unified deploy destination interface (with lodge-local deploy takeover for end-to-end deploy testing) to a dedicated follow-up plan.
- 2026-12-09, Willem (Open #3): keep lock-built Docker job images, CI cache bench, abstract platform→runner mapping, and unified deploy destinations out of this plan as follow-up plans.
- 2026-12-09, Willem (Open #4): `livery-lodge` publishes to PyPI; `livery-workshop-e2e` stays internal (`[release] publish = false`).
- 2026-12-09, Phase 1 implementation note: `packages/forge/src/livery/forge/_dev/__init__.py:_run_suites` now sets `LIVERY_PYTEST=1` when spawning pytest so `fm forge.conformance` passes the workspace pytest guard cleanly. Live container cassette recording for the new admin conformance scenarios (`admin-runner-token`, `admin-packages`) stays deferred until local forge containers are up; every backend dialect and refusal path is deterministically pinned by `ReplayOpener` cassettes in `packages/forge/tests/test_admin.py` and `FakeForge` conformance runs.
- 2026-12-09, Phase 1 audit: verified all ground-truth contracts (Contract 1 stdlib-only `livery.forge`, Contract 10 refusal-first tests, `fm layering.graph` green), caught and fixed three audit findings: (1) `_gitlab.py:import_repo` now raises `ForgeError` instead of returning silently if the 120s import poll times out (pinned by `test_gitlab_admin_refuses_import_timeout`); (2) updated `packages/forge/docs/gitea.md` and `gitlab.md` with the new admin capabilities; (3) added legacy `_registry.py` purge helpers to the `Temporary, replaced by` table for Phase 5 cleanup. Re-ran `fm check`, `packages/forge/tests`, `packages/workshop-e2e/tests`, `fm forge.conformance`, and `fm layering.graph` — all exit 0.
- 2026-12-09, Phase 2 audit: verified Contracts 1–5 and 10 (zero `lodge` mentions in `packages/workshop/src/`, `livery.forge` still stdlib-only, strict `_contract_keys.judge` naming `workshop-config/config.toml` on refusal, offline pinned SHA in `.workshop-rendered`, `env.show` + `doctor` provenance, and optional `Fetch workshop-config` step emitted in Actions and GitLab CI workflows only when `workshop-config` is active, never exposing `secrets.FORGE_TOKEN` in `minimal` jobs). Caught and fixed four audit findings: (1) replaced raw `subprocess.run(["git", ...])` calls in `_forge_config.py` with `livery.git` (`git.head_sha` / `git.call`) per `test_no_tool_is_spawned_under_a_literal_program_name`; (2) wrapped `isolated_publish_release` in `with unjudged(live=True):` so Tier 1 isolated publish honours enforced `workshop-config` registries; (3) dropped `--depth=1` on `refresh_forge_config` updates so pinned SHAs remain readable in the shared local cache after later refreshes; (4) made `disabled_deploy_jobs` tolerate `Failed` from `job.when(root)` when `[ci] deploy = false` so a repo with `[pages] enabled = true` moved to a Gitea lodge does not crash `fm sync` or `fm doctor`. Re-ran `packages/workshop/tests` + `packages/extensions/queue/tests` (1,901 tests) and full `fm check` — all exit 0.
- 2026-12-09, Phase 3 audit: verified Contracts 1, 2, 5, 6, 7, 9, and 10 (`packages/lodge/` depends only on `footman`, `forge`, `git`, `toolroom-env` with zero reverse dependency from `livery-workshop` or `livery-forge`; host-qualified `.repo.env.local` with `0o600` perms never writes `.repo.shared.env`; runner environment strips checkout venvs and cloud/PyPI/forge tokens). Live host-mode smoke testing and audit caught and fixed five real issues: (1) Gitea 28.0.0 requires `POST /admin/actions/runners/registration-token` (and `POST` on org/repo runner token routes, returning 404 on `GET /admin/runners/registration-token`) — fixed `_GiteaAdmin.runner_registration_token`, updated `test_admin.py`, and recorded the quirk in `packages/forge/docs/quirks.md`; (2) `_forge_config._deep_merge` now treats an explicit empty dict `{}` in `[enforced]` as clearing the underlying table so lodge `shards = {}`, `pull-request-shards = {}`, and `environments = {}` cleanly override repo runner-keyed tables; (3) `_proc.stop` reaps direct child zombies with non-blocking `os.waitpid(pid, os.WNOHANG)`; (4) `_mount.py` uses `Arg[str]` optional positionals so `fm lodge.config smoke` / `down` / `rm` / `restart` accept positional names; (5) `lodge.create` validates `source` before starting Gitea and checks out the source repo's active branch. Re-ran `packages/lodge/tests` (29 tests, 81.2%) and full `fm check` — all exit 0.
- 2026-12-09, Phase 4 audit: verified Contracts 1, 2, 6, 7, 8, 9, and 10 (`gitlab_runner.jsonl` `19.1.1` verified with official S3 `release.sha256` digests across all 5 hosts; dynamic per-lodge `compose.yaml` uses `name: livery-lodge-<name>`, omits `platform:` unless emulation is explicitly requested, isolates foreign-arch stores via `footman-<arch>`, and adds `extra_hosts: ["host.docker.internal:host-gateway"]`). Live probing on macOS caught that `host.docker.internal` does not resolve on the host OS under Colima/OrbStack/Linux (only inside containers), so `_runners.forge_bind_and_public_host` probes host resolution dynamically and falls back to `localhost` for host URLs while containers still dial `host.docker.internal:<port>` via `host-gateway`. Live smoke confirmed `docker.gitea.com/gitea:28.0.0` parity (resolving Open #5) and concurrent lodges (`p4-a` + `p4-b`) without interference. Re-ran `packages/lodge/tests`, `packages/toolroom-registry/tests`, and full `fm check` — all exit 0.
- 2026-12-10, Phase 5 audit: verified all ground-truth contracts (Contracts 1–10) and confirmed every `Temporary, replaced by` artifact is deleted (`_devenv.py`, `fm devenv.*`, `fm forge.dev.*`, `compose*.yaml`, `runner.Dockerfile`, `act_run.sh`, `.forge-dev.env` / `RIG_RECORD` / `rig_record_path`, legacy `purge_packages` / `purge_gitlab_packages`, and zero `lodge` references in `packages/workshop/src/` or dependency from `livery-forge` to `livery-lodge`). Live verification (`fm forge.conformance --live --backend=gitea` and `fm ci.e2e --scenario=develop --fresh`) caught and fixed six real issues: (1) `GiteaConformanceDriver` hardcoded `runs-on: ubuntu-latest`, so `lodge_credentials` now exposes `GITEA_RUNNER_LABEL` from `lodge.toml` for live runs while leaving replay cassettes untouched; (2) Gitea 28.0.0 SQLite leaves orphaned waiting Actions jobs when a scratch repo is deleted mid-queue, head-of-line blocking runner `FetchTask` (`CreateTaskForRunner: repository does not exist`) — fixed `GiteaConformanceDriver.cleanup` to cancel active runs before `delete_repo`, added regression test `test_gitea_driver_cleanup_cancels_active_runs_before_delete`, and documented the quirk in `packages/forge/docs/quirks.md`; (3) host-mode macOS lacks `wget` and Gitea 28.0.0 omits a trailing slash on `GITHUB_SERVER_URL`, stalling `conf:hang` — normalised the live workflow probe to try `curl` and `${authed%/}/$GITHUB_REPOSITORY`; (4) `_quality._candidate_units` filtered by `on_this_shard`, causing shard `2of2` on a root-only repo (`verified-skip`) to see 0 candidates and fall back to `full` while `1of2` wrote `verified` — fixed `_candidate_units` to evaluate the leg's whole judge set and pinned it with `test_candidate_units_includes_unsharded_judges_on_non_first_shard`; (5) `_e2e_rows.py` still read `git.Keyed("coverage", ...)` instead of `git.Keyed("proved-parts/coverage", ...)`, and `_e2e.py` still carried 4 stale `composed=True` (`base_tree`) checks and pre-cross-branch-reuse `unproven-push` assertions — updated all three; (6) `lodge.up` accepts `seed_config=False` so `ci.e2e`'s synthetic scratch forge is not overridden by `[enforced]` `workshop-config`. Re-ran `packages/forge/tests`, `packages/lodge/tests`, `packages/workshop-e2e/tests`, `drift.check`, `security.check --offline`, and full `fm check` — all exit 0.
- 2026-12-10, Willem: replace hardcoded exact version constants in `livery-lodge` (`GITEA_VERSION`, `RUNNER_VERSION`, `GITLAB_RUNNER_VERSION`, `GITEA_IMAGE`) with per-lodge `toolroom.toml` + `toolroom.lock` + `.toolenv` under `<data_dir>/lodge/envs/<name>/` via `livery.toolroom.env` (`resolve_lock` + `Toolenv.create`, inheriting workspace `[toolroom]` sources with resolved absolute paths and pinning minimum floors `gitea>=28.0.0`, `gitea_runner>=4.0.0`, `gitlab_runner>=19.1.1`). Verified live (`tr-smoke` cold start 6.4s, restart 0.1s, rm 0.3s), unit tests (`test_per_lodge_toolroom_toml_lock_and_refusals`), and full `fm check` exit 0.

## Open

1. ~~**Pinning synced `workshop-config` revision in `.workshop-rendered` (Phase 2).**~~ **Resolved 2026-12-09 (Willem):** pin `(forge, owner, sha)` in `.workshop-rendered` on `fm sync`.
2. ~~**External deploy neutralisation grammar in `[enforced]` (Phase 2/3).**~~ **Resolved 2026-12-09 (Willem):** core `[ci] deploy = false` + `deploy = true` job markers in `extension.toml` now; unified deploy destination interface + lodge-local deploy takeover tracked as a wanted follow-up plan.
3. ~~**Scope boundary for lock-built job images, CI cache bench, and abstract platform→runner mapping.**~~ **Resolved 2026-12-09 (Willem):** keep all three (plus unified deploy destinations) as follow-up plans after this 5-phase plan lands.
4. ~~**Publication status of `livery-lodge` vs `livery-workshop-e2e`.**~~ **Resolved 2026-12-09 (Willem):** publish `livery-lodge` to PyPI; mark `livery-workshop-e2e` as `[release] publish = false`.
5. ~~**Gitea `28.0.0` container parity (Phase 4).**~~ **Resolved 2026-12-09 (Phase 4):** `docker.gitea.com/gitea:28.0.0` exists, boots cleanly in Docker mode, and matches host mode `28.0.0` (`POST /admin/actions/runners/registration-token`, live smoke `p4-dk` verified).

## Planned follow-ups (explicitly out of scope here)

- **Unified deploy destination interface + lodge-local deploy takeover:** give `pages`, `cloudflare`, and future deploy extensions one destination protocol so lodges can serve static sites / buckets locally for full end-to-end deploy testing.
- **Abstract platform→runner mapping in `workshop-config`:** let repos declare abstract platforms (`linux`, `macos`, `windows`) mapped to runner labels by `workshop-config`.
- **Lock-built Docker job images** (`notes/archive/20260930-local-loop-plan.md` Phase 4).
- **CI cache bench** (`notes/archive/20260930-local-loop-plan.md` Phase 3).
