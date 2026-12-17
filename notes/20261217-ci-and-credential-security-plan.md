# CI, forge, desk, and lodge credential security

Status: in progress 2026-12-17 (Phases S1 to S4 complete and audited; Phase S5 pending; derived from `../livery-review/REVIEW.md`, `ci-and-root.md`, `workshop-governance.md`, `forge-github.md`, `forge-parity.md`, `registry-publish.md`, `workshop-sync-env.md`, and `lodge-e2e.md` against `c4de4dc080`).

## Design principles

- **Security lives in the platform, not in extensions:** Extension authors declare intent in `extension.toml` (`[credentials.*]`, `[governance]`, `[ci.triggers.*]`, `[ci.jobs.*]`, `[destinations.providers.*]`) and call core workshop, forge, and git primitives. Core enforces trust boundaries, hash pinning, `CODEOWNERS` guarding, token scoping, path-traversal checks, file permissions, and audit checks automatically so extensions never write security boilerplate.
- **Derive, never hardcode:** No security check, secret list, PR-job list, or daemon scrubber relies on a hand-maintained list that rots when a new extension, credential, or workflow job is added. Every check derives its expectations from `emitted_triggers(root)`, `all_credentials(root)`, `privileged_paths(root)`, and `uv.lock`, and uses allowlists where possible.
- **Gate-enforced by default:** Offline security verification runs automatically inside `fm check`, so no PR can merge a workflow, `CODEOWNERS`, lock, or extension change that breaks a security invariant.

## Ground-truth contracts (do not violate)

1. **Unsafe CI shapes are impossible by construction:** `_triggers.py` refuses `dispatches=True`, write/admin `credentials`, `oidc_audiences`, and privileged `host_permissions` (`actions: write`, `id-token: write`, `packages: write`, `pages: write`, `security-events: write`) on any untrusted (`pull-request`) trigger at registration time. `_ci_actions.py` always passes dispatch `inputs.*` through step `env:` (never inside `run:`), emits explicit `permissions: contents: read` + `persist-credentials: false` on every non-write job, parenthesises joined `if:` clauses, and emits default-branch ancestry checks on privileged `workflow_dispatch` jobs carrying `ref`. `gate` remains the single required branch-protection context.
2. **Hash-verified, config-isolated Tier 1 execution for every isolated job (core or extension):** `_isolated.py` automatically derives `.workshop-pins/<closure>.txt` from `uv.lock` for every job with `isolated = ...` in `emitted_triggers(root)`. Every Tier 1 job runs with `--no-config`, installs locked third-party/registry deps via `uv pip install --no-config --default-index <locked-index> --require-hashes --no-deps -r .workshop-pins/<closure>.txt` (plus `--no-deps --no-index` for self-hosting editable closure packages), and refuses corrupt or non-registry lock entries when `uv.lock` exists.
3. **One self-maintaining `CODEOWNERS` guard:** `privileged_paths(root)` in `livery.workshop._governance` derives every path that can alter CI execution, credentials, governance, or isolated runtimes from declarations and `uv.lock`: `/uv.toml`, `/.workshop-governance.toml`, `/.workshop-pins/`, workflows, root contracts/locks, every isolated job's editable closure, and every local workspace package whose `extension.toml` declares `[governance]`. `GOVERNED_PATHS` includes `.gitlab/CODEOWNERS`.
4. **One token per host, centralised in `livery.forge` and `livery.git`:** `livery.forge` enforces same-origin credentials on `JsonClient.download` and `SimpleRegistry` redirects, isolates GitHub Enterprise tokens from `GITHUB_TOKEN`, and refreshes GitHub App tokens automatically inside `JsonClient`. `livery.git.auth_env()` provides the one origin-scoped `GIT_CONFIG_*` `http.<origin>.extraHeader` helper (no raw tokens in git argv, `.git/config`, or generated CI shell steps, deleting all ad-hoc `_auth_clone_url` / `auth_http_url` builders). Core destination/publish plumbing (`_destinations.py`, `_publish.py`, `_ci_generate.py`) enforces path-traversal guards, ecosystem-neutral `publish` environment scoping for all `[[registries.<kind>]]` credentials, and per-target token isolation before any provider runs.
5. **Allowlists for child processes and zero-maintenance desk hygiene:** Subprocess spawns that cross a privilege boundary (lodge runner daemons in `livery.lodge._proc.daemon_environment`, and isolated child helpers like `_publish_entry.py` spawning `cloudflare._entry`) construct their child environment from an explicit OS/required-var allowlist rather than `{**os.environ}` minus a denylist. `_envfile.py` writes all non-committed env files atomically with `0o600` on POSIX, and `_credentials.py` handles host-qualified desk names and multi-line App PEM files centrally.
6. **Zero hardcoded lists in `fm security.check`, failing loud and running in `fm check`:** `spent()` runs before `none_on` and `403` raises on `secret_names()` / `environments()`. `fm security.check` derives privileged secrets and environment roles from `all_credentials(root)`, derives expected Tier 1 jobs and environments from `emitted_triggers(root)`, scans every PR-reachable job across every workflow file for any `secrets.*` syntax (including `||` and brackets), `${{ inputs.` in `run:`, and `actions: write`, and fails on missing Tier 1 jobs or live `403` refusals. Offline `security.check` runs as a gate step in `fm check`.
7. **Local lodges stay local and isolated by default:** Docker forges publish on `127.0.0.1` only, each lodge generates a unique random admin password stored in `0o600` `env`, mirrored repos default to `private=True` with `REQUIRE_SIGNIN_VIEW = true`, `daemon_environment` uses an OS-plumbing allowlist, and `credential_helper` refuses empty stdin.
8. **Package boundaries and test-first proof stay intact:** `livery.forge` imports only the Python standard library at import time, `livery.git` stays free of `livery.footman` runtime dependencies, `livery.lodge` stays free of `livery.workshop` runtime dependencies, no `livery/__init__.py` is created, every exploit path and refusal gets a test before or beside the fix, and every phase lands gate-green (`fm check`).

## Scope and deferred items

This plan closes the CI workflow, Tier 1 isolation, `fm security.check`, forge credential/permission, desk credential hygiene, and local lodge isolation security findings from `livery-review`, making every boundary self-maintaining and transparent to extensions.

Explicitly deferred to the follow-up **Toolroom Supply-Chain and Crypto Hardening** plan (Plan 1B):
- Enforcing `locked.hosts[host]` deployment digests on `Toolenv.create` and wiring `[toolroom] index-key` through `fm` (`toolroom-env.md` findings 1 and 3).
- Hardening tool record layout validation (`root`, `file`, `shims`, `env`) and keying views by deployment digest (`toolroom-env.md` findings 2 and 4; `registry-publish.md` finding 6).
- Removing the unsigned offline `attestation` bypass and passing `--signer-workflow`, running `_ingest.verify` on every fresh version, allowlist-scrubbing `toolroom.refresh` child binaries + release-age cooldown, verifying existing `keys.json` in `index.delegate --append`, and gate-checking immutability (`registry-publish.md` findings 1, 2, 3, 5, 7, 8).
- Signing monotonic `version` and `expires` into `pointer.json` and `keys.json` for rollback/revocation protection (`toolroom-env.md` finding 8; `registry-publish.md` finding 9).
- Replacing hand-rolled Ed25519 (`toolroom-env/_signing.py`) and RS256 (`forge/_github_app.py`) with a vetted cryptographic library or `ssh-keygen`.

Also out of scope here (handled in dedicated follow-up plans):
- Global `--dry-run` safety and `fm --dry-run check` proof suppression (Plan 2).
- Gate soundness, unit keys, and `checks.status` pagination beyond security reads (Plan 3).
- Partial upload recovery and receipt tag ordering in `_publish.py` (Plan 4).

## Phases

Each phase is small enough to land gate-green and merge alone.

### Phase S1: Enforce CI trust boundaries by construction and close the `release.yml` + `gate` exploit chain

**Deliverables:**
- `packages/workshop/src/livery/workshop/_triggers.py` and `packages/extensions/workflow/src/livery/extensions/workflow/extension.toml`:
  - Harden `verify_access` / `contribute_job` / `register_trigger` so untrusted (`pull-request`) triggers refuse `dispatches=True`, write/admin `credentials`, `oidc_audiences`, and privileged `host_permissions` (`actions: write`, `id-token: write`, `packages: write`, `pages: write`, `security-events: write`) at registration time. No core or extension job can accidentally attach write permissions or secrets to a PR trigger.
  - Remove `dispatches=True` from `pull-request.gate` (`_triggers.py:441`), add a `merge`-only `release-dispatch` job (`needs=("gate",)`, `if: github.event_name == 'push' && github.ref == 'refs/heads/main'`, `dispatches=True`, `permissions: contents: read, actions: write`), and move `workflow.release.dispatch` in `packages/extensions/workflow/extension.toml` from `[ci.jobs.merge.gate]` to `[ci.jobs.merge.release-dispatch]`.
- `packages/forge/src/livery/forge/_ci_actions.py`, `packages/workshop/src/livery/workshop/_isolated.py`, and `packages/extensions/workflow/src/livery/extensions/workflow/_release.py`:
  - Pass `inputs.workshop` to the `release.yml` `build` job via step `env:` (`WORKSHOP_DRIVER: ${{ inputs.workshop }}`) and invoke `fm release.driver --workshop="$WORKSHOP_DRIVER"`, so zero workflows expand `${{ inputs.* }}` inside `run:`.
  - Strictly validate `workshop` against a single bare version regex (`^[0-9]+(\.[0-9]+)*([a-z0-9.+-]*)?$` with no commas, spaces, quotes, semicolons, or shell metacharacters) in both `release_driver` (`_release.py`) and the `publish` override shell guard (`_isolated.py`) before invoking `uv`.
  - Fix `Verify ref is on default branch` (`_ci_actions.py:557-565`) to check ancestry against `origin/<default-branch>` (default `main`) rather than `${GITHUB_REF_NAME:-main}`.
  - Emit explicit `permissions: contents: read` on every GitHub Actions job without a write grant (`_ci_actions.py:633-657`, `_legs_job`, `_due_job`) and `persist-credentials: false` on isolated non-push/non-fetch checkouts (`govern`, `tools-publish`, `queue`, `deploy-cloudflare-workers`, etc.) while keeping read-only `contents: read` checkout credentials on jobs that run `git ls-remote`/`git fetch` against `origin` (`check`, `docs`, `due`, `build`) so private repositories and private local lodges keep working.
  - Fix `_ci_actions.py:276-301, 1000` so run-only steps emit `- ` on their first key (preventing `if:` and `env:` from leaking onto the preceding step) and joined job `if:` conditions wrap each clause in parentheses.
- Run `fm sync` to regenerate `.github/workflows/*.yml`, and update rendered workflow tests in `packages/forge/tests/` and `packages/workshop/tests/test_workshop_render.py`.

**Acceptance:**
- [x] `git grep -n 'inputs\.' .github/workflows/` shows zero `${{ inputs.` inside any `run:` line.
- [x] `.github/workflows/ci.yml` confirms `gate` has no `actions: write`, `release-dispatch` runs only on `push` to `refs/heads/main`, and every job across `.github/workflows/*.yml` declares an explicit `permissions:` block.
- [x] Unit tests in `packages/forge/tests/`, `packages/workshop/tests/`, and `packages/extensions/workflow/tests/` verify: untrusted trigger refuses `dispatches=True` and privileged `host_permissions`; comma-separated `1.0,evil-pkg` and shell payloads in `WORKSHOP_DRIVER` are refused; run-only steps keep their own `if:`/`env:`; parenthesised `if:` clauses preserve precedence.
- [x] `fm check` exits 0 (including `drift.check`).

### Phase S2: Self-maintaining Tier 1 hash pinning, `CODEOWNERS` derivation, and isolated runtime hardening

**Deliverables:**
- `packages/workshop/src/livery/workshop/_governance.py`:
  - Derive `privileged_paths(root)` automatically to include `/uv.toml`, `/.workshop-governance.toml`, `/.workshop-pins/`, every isolated job's editable closure, and every local workspace package whose `extension.toml` declares `[governance]`.
  - Add `.gitlab/CODEOWNERS` to `GOVERNED_PATHS`.
- `packages/extensions/cloudflare/pyproject.toml` and `packages/extensions/ssh/pyproject.toml`:
  - Align build-backend floor to `uv_build>=0.11,<0.14` (matching the other 38 packages) so `uv 0.13.12` uses its built-in backend without fetching `uv_build` from PyPI inside isolated jobs.
- `packages/workshop/src/livery/workshop/_isolated.py` and `packages/workshop/src/livery/workshop/_templates.py`:
  - Note: empirical check on `uv 0.13.12` proved `uv run --with-requirements` ignores `--hash=sha256:...`, whereas `uv pip install --no-config --require-hashes --no-deps` strictly rejects mismatched hashes.
  - Automatically render hash-pinned third-party/registry requirements from `uv.lock` into `.workshop-pins/<closure>.txt` for every distinct isolated job closure declared in `emitted_triggers(root)` (core or extension), drift-checked by `drift.check` and guarded by `CODEOWNERS`.
  - Render Tier 1 commands uniformly for core and extension isolated jobs: `uv venv --no-config`, `uv pip install --no-config --default-index <locked-index> --require-hashes --no-deps -r .workshop-pins/<closure>.txt` (plus `uv pip install --no-config --no-deps --no-index ./packages/...` for self-hosting editable closures), then `"$VENV/bin/python" -I -m <module> ...`.
  - Pass `--no-config --default-index <locked-index>` on the validated `--workshop` recovery override command.
  - Refuse corrupt or non-registry `uv.lock` entries in `static_isolated_command` whenever `uv.lock` exists rather than silently falling back to unpinned `--with`.
- `packages/toolroom-registry/src/livery/toolroom/registry/_publish_entry.py`:
  - Build the `livery.extensions.cloudflare._entry` child environment from an explicit allowlist (`PATH`, `HOME`, `TMPDIR`/`TEMP`/`TMP`, `SYSTEMROOT`, `SSL_CERT_*`, `HTTP_PROXY`/`HTTPS_PROXY`/`NO_PROXY`, `CLOUDFLARE_*`, `PYTHONUTF8`), so `TOOLROOM_SIGNING_SEED` (and any unrelated parent secret) can never reach the child process.
- `packages/workshop/src/livery/workshop/_govern_entry.py`, `_publish.py`, `_destinations.py`, `_credentials.py`, `_governance.py`, `_triggers.py`, `_ci_generate.py`, `contract.toml`, and root `workshop.toml`:
  - Update `_govern_entry.py` to accept a declared GitHub App admin identity (`FORGE_ADMIN_APP_KEY`) via `admin_forge(root)` while still refusing fallback to everyday `FORGE_TOKEN`, using `_tokens.in_ci`.
  - Rename the default release-publishing environment role from `pypi` to ecosystem-neutral `publish` (`DEFAULT_ENVIRONMENTS["publish"] = "publish"`, `[ci.environments] publish = "..."`, `_triggers.py` `publish` job `environment="publish"`), keeping `[ci.environments] publish = "pypi"` in `livery`'s root `workshop.toml` for now so `livery`'s live GitHub `pypi` environment keeps working until migrated.
  - Drop `secrets.FORGE_TOKEN` from `release.yml`'s `publish` job (`token="job"` / `GITHUB_TOKEN` with `contents: write` alone so `publish` never holds a `workflows: write` token beside publishing credentials), and add a conditional Tier 1 fallback job `receipts` (`needs: [publish]`, `if: needs.publish.outputs.pending_receipts == 'true'`, `environment: automation`) that runs only when GitHub refuses a receipt tag push over a workflow-file diff, independently verifies each package version is served on the index, pushes the missing receipt tags (and uploads `store = "releases"` assets from the existing `dists*` artifact if any), or prints the exact local `git tag` / `git push` recovery command when no `workflows`-scoped `FORGE_TOKEN` is configured.
  - Route all `[[registries.<kind>]]` `token-env` credentials (Conan, private indexes, etc.) into `envs["publish"]` in `_credentials.py`, wire declared `token-env` secrets automatically into `publish`'s `env:` block in `_ci_generate.py`, and omit `PYPI_TOKEN` / `UV_PUBLISH_TOKEN` and PyPI OIDC when a workspace has no Python index target.
  - Update `isolated_publish_release` (`_publish.py:987-990, 1080-1084`) so `UV_PUBLISH_TOKEN` applies only to a lone token target and never overwrites `token-env` on secondary HTTP registries or `oidc = true` entries.
  - Enforce destination `name` and `prefix` containment checks centrally in `_destinations.py` before dispatching to any provider (`local`, `cloudflare`, `ssh`, `pages`, or future extensions), so `name = "../../outside"` is refused regardless of provider.
- `docs/security.md` and `packages/workshop/docs/security.md`:
  - Update the isolated execution and self-hosting description to match the hash-verified `--require-hashes --no-deps` design accurately.
- Run `fm sync` to regenerate `.github/CODEOWNERS`, `.workshop-pins/`, and `.github/workflows/*.yml`.

**Acceptance:**
- [x] Regression tests in `packages/workshop/tests/` prove: a root `uv.toml` pointing at an attacker index is ignored (`--no-config`); tampering with any hash in `.workshop-pins/*.txt` causes `uv pip install --require-hashes` to fail; `privileged_paths(root)` automatically includes `/uv.toml`, `/.workshop-governance.toml`, `/.workshop-pins/`, and every `[governance]` extension package; `run_govern(root, in_ci=True)` succeeds with `source = "app"` + `FORGE_ADMIN_APP_KEY`; `publish` uses `GITHUB_TOKEN` alone (no `secrets.FORGE_TOKEN`), defers workflow-diff tag refusals to the conditional `receipts` fallback job in `automation` (which verifies the index before tagging and handles `store = "releases"` from `dists*`), routes non-PyPI `[[registries.<kind>]]` `token-env` credentials into the `publish` environment and job `env:`, and omits `PYPI_TOKEN` on non-Python workspaces; `isolated_publish_release` never leaks `UV_PUBLISH_TOKEN` to a second registry or `oidc = true` entry; `_destinations.py` refuses `name = "../../outside"`.
- [x] Regression test in `packages/toolroom-registry/tests/test_publish_entry.py` proves the Cloudflare child environment is allowlisted and never receives `TOOLROOM_SIGNING_SEED` or arbitrary parent tokens.
- [x] `fm check` exits 0 (including `drift.check` and `lint.doclinks`).

### Phase S3: Declaration-driven, gate-enforced `fm security.check` and forge credential/permission fixes

**Deliverables:**
- `packages/forge/src/livery/forge/_http.py`, `_github.py`, `_gitea.py`, `_gitlab.py`, `_registry.py`, `_github_app.py`:
  - Test `spent()` before `none_on` in `_http.py:389-392` so rate-limited `403` responses always raise `RateLimited`.
  - Remove `403` from `none_on` in `secret_names()` on GitHub, Gitea, and GitLab and in GitHub `environments()`.
  - Restrict `JsonClient.download` (`_http.py:324-339`) to attach credential headers only when scheme and host match the configured API base (closing foreign-host leaks in GitLab and Gitea `download_asset`).
  - Update `SimpleRegistry` (`_registry.py`) with a redirect handler that strips `Authorization` on cross-host hops, PEP 503 name normalisation (`re.sub(r"[-_.]+", "-", name).lower()`), PEP 691 v1.0 `files` fallback, and `(urllib.error.URLError, OSError, http.client.HTTPException)` mapped to `ForgeError`.
  - Fix GitHub Enterprise token resolution (`_github.py:115-135, 245-255`) so non-`github.com` hosts read `GITHUB_ENTERPRISE_TOKEN` and `gh auth token --hostname <host>` and never send `GITHUB_TOKEN`.
  - Fix GitHub `configure()` (`_github.py:857-869`) so `required_pull_request_reviews` is preserved whenever `current.block_on_rejected` is True (including 0-approval PR rules).
  - Add `checks: read` and `statuses: read` to `ROLE_PERMISSIONS["automation"]` (`_github_app.py`) and wire a callable token header provider into `JsonClient` so long-running verbs (`fm queue.watch` or future extensions) refresh App tokens automatically across the 1-hour boundary.
- `packages/workshop/src/livery/workshop/_security.py` and `_steps.py`:
  - Remove hardcoded `PRIVILEGED_SECRETS`, `_QUEUE_PRIVILEGED_SECRETS`, `SECRET_ROLES`, `_PR_JOBS`, and per-job hardcoded checks; derive privileged secret names and target environments from `all_credentials(root)`, derive expected Tier 1 isolated jobs, environments, and ancestry checks from `emitted_triggers(root)`, and derive PR-reachable jobs from every workflow file triggered by `pull_request` / `pull_request_target`.
  - Match all `secrets.*` syntaxes (`secrets.FOO`, `secrets.A || secrets.B`, `secrets['FOO']`), refuse `${{ inputs.` inside any `run:` block, refuse `actions: write` on any PR-reachable job, refuse missing expected Tier 1 jobs or missing `--no-config` / `--require-hashes --no-deps`, and flag workspace `pyproject.toml` `uv_build` ranges unsatisfied by the pinned `uv` version in `toolroom.lock`.
  - Report live `403` / unreadable secret or environment reads as failing security findings instead of `(secrets: none)` or green `WARN`, and check repository default workflow permissions on GitHub where readable.
  - Register offline `security.check` (structural violations only, keeping solo-mode `approvals = 0` advisory) as an automatic gate step in `fm check` so every PR proves every offline security invariant automatically.

**Acceptance:**
- [x] `fm test packages/forge` exits 0 with new tests pinning: foreign-host `download_asset` sends zero credential headers on GitLab and Gitea; `SimpleRegistry` drops `Authorization` on cross-host redirect; GHE never receives `GITHUB_TOKEN`; `403` raises on `secret_names()` and rate limits raise `RateLimited` before `none_on`; `configure()` preserves 0-approval PR rules; `automation` App token includes `checks`/`statuses` read and refreshes past expiry.
- [x] `fm test packages/workshop/tests/test_workshop_security.py` exits 0 with new tests proving `fm security.check` automatically catches extension-declared credentials, `${{ secrets.A || secrets.B }}`, `${{ secrets['X'] }}`, arbitrary PR job names, `${{ inputs.x }}` in `run:`, `actions: write` on a PR job, missing Tier 1 jobs, `uv_build` cap drift, and `403` on live `secret_names()`.
- [x] `fm check` exits 0 with the new offline `security.check` gate step passing.

### Phase S4: Centralised git auth and desk credential hygiene

**Deliverables:**
- `packages/git/src/livery/git/_ops.py` and `packages/git/src/livery/git/__init__.py`:
  - Add one stdlib-only helper `auth_env(url, token, *, username="oauth2", base_env=None) -> dict[str, str]` that appends origin-scoped `http.<scheme>://<host>[:port].extraHeader=AUTHORIZATION: Basic ...` via `GIT_CONFIG_COUNT`/`GIT_CONFIG_KEY_N`/`GIT_CONFIG_VALUE_N` (preserving existing `GIT_CONFIG_*` entries and never putting tokens on argv or `.git/config`).
- `packages/workshop/src/livery/workshop/_new_project.py`, `_forge_config.py`, and `packages/forge/src/livery/forge/_ci_actions.py`:
  - Replace `-u <token URL>` (`_new_project.py:646-654`) and `_auth_clone_url` (`_forge_config.py:541-603`) with `git.auth_env(...)` + clean `origin` URLs (`-u origin main`), and surface non-zero `git fetch` failures in `_forge_config.py` instead of silently re-pinning a stale SHA.
  - Replace the `oauth2:${_WC_TOKEN}@` clone URL interpolation in `_ci_actions.py:_workshop_config_step` with origin-scoped `GIT_CONFIG_*` `http.<origin>.extraHeader` so CI logs and `.git/config` in cached `workshop-config` clones never hold raw tokens.
- `packages/workshop/src/livery/workshop/_envfile.py` and `_env_tasks.py`:
  - Create and write all non-committed env files (`.repo.shared.env`, `.repo.env.local`, CI rung file) atomically via a `0o600` temp file + `os.replace` on POSIX.
  - Extend `is_secret_name` / display masking to also consult `all_credentials(root)` where a workspace root is available so custom-named extension credentials mask automatically.
- `packages/workshop/src/livery/workshop/_credentials.py` and `_tokens.py`:
  - Store `--scope=desk` forge credentials under collision-free host-qualified names (`NAME__<QUALIFIER>`), fixing `host_qualifier` collisions across `.`, `-`, and `_`.
  - Read GitHub App PEM private keys from `--key-file` or stdin EOF (never single-line `getpass`), and support `--scope=desk` for App keys cleanly (storing the PEM in a `0o600` file beside `.repo.shared.env` and recording its path, or validating before opening the GitHub App manifest flow so keys are never lost).

**Acceptance:**
- [x] `fm test packages/git packages/workshop` exits 0 with new tests proving: `git.auth_env` scopes auth to the exact origin and composes with existing `GIT_CONFIG_*` entries; `fm new.project` and `refresh_forge_config` leave zero tokens in `.git/config` or git argv; `set_value` writes secret env files with `0o600` mode on POSIX; `credential.setup --scope=desk` writes collision-free host-qualified names and handles multi-line App PEMs without truncating or losing keys.
- [x] `fm check` exits 0.

### Phase S5: Self-maintaining local lodge isolation (allowlist daemon env, per-lodge passwords, loopback binds)

**Deliverables:**
- `packages/lodge/src/livery/lodge/_proc.py`:
  - Replace the denylist (`_SENSITIVE_EXACT`, `_SENSITIVE_PREFIXES`) in `daemon_environment` with an explicit OS/runtime plumbing allowlist (POSIX: `PATH` minus `VIRTUAL_ENV`, `HOME`, `USER`, `LOGNAME`, `SHELL`, `TERM`, `TMPDIR`, `LANG`, `LC_*`, `XDG_*`, `TZ`, TLS CA / proxy vars, plus `DOCKER_HOST` only when requested; Windows: `PATH` with Git Bash, `SYSTEMROOT`, `SYSTEMDRIVE`, `WINDIR`, `COMSPEC`, `TEMP`, `TMP`, `USERPROFILE`, `HOMEDRIVE`, `HOMEPATH`, `APPDATA`, `LOCALAPPDATA`, `PROGRAMDATA`, `PROGRAMFILES`, `PROGRAMFILES(X86)`, `COMMONPROGRAMFILES`, `COMMONPROGRAMFILES(X86)`, `OS`, `PATHEXT`, `NUMBER_OF_PROCESSORS`, `PROCESSOR_ARCHITECTURE`, `USERNAME`, `USERDOMAIN`, `COMPUTERNAME`, plus the `GIT_CONFIG_*` `core.longpaths` block). Every other variable (every developer secret, extension credential, `SSH_AUTH_SOCK`, and CI marker) is dropped automatically with zero hardcoded secret names and zero dependency on `livery-workshop`.
- `packages/lodge/src/livery/lodge/_paths.py`, `_host.py`, `_docker.py`, `_populate.py`, `_runners.py`, `_config.py`, `_lifecycle.py`:
  - Generate a unique random admin password (`secrets.token_urlsafe(24)`) per lodge stored in its `0o600` `env` file (dropping constant `livery-lodge-password`), and read it in `fm lodge.open`.
  - Create mirrored repos with `private=True` and set `REQUIRE_SIGNIN_VIEW = true` in Gitea `app.ini`.
  - Publish Docker Gitea and GitLab ports on `127.0.0.1:{port}:...` instead of all interfaces; for host forges with container runners, bind to the Docker bridge IP when discoverable rather than `0.0.0.0`, keeping pure host mode on `127.0.0.1`.
  - Delete `auth_http_url` token interpolation in `_config.py` / `_populate.py` and call `git.auth_env(...)` from `livery.git` instead, so zero admin tokens appear in git argv.
  - Make `_lifecycle.credential_helper` refuse empty stdin instead of echoing the admin token unconditionally.
- Add a structural test in `tests/` asserting zero `https://...token...@` URL interpolation helpers remain across `packages/` (enforcing `git.auth_env` repo-wide).

**Acceptance:**
- [ ] `fm test packages/lodge tests/` exits 0 with new tests proving: `daemon_environment` drops arbitrary unknown secrets, `SSH_AUTH_SOCK`, `CONAN_PASSWORD`, `FORGE_*`, `UV_PUBLISH_*`, `RELEASE_SIGNING_KEY`, and CI markers while keeping required OS/runtime plumbing; two new lodges get distinct random admin passwords in `0o600` `env`; Docker compose binds `127.0.0.1:<port>`; mirrored repos are `private=True` with `REQUIRE_SIGNIN_VIEW = true`; `credential_helper` outputs nothing on empty stdin; zero raw tokens appear in git argv.
- [ ] `fm check` exits 0.

## Temporary, replaced by

None planned.

## Decision record

- **2026-12-17 (drafting):** Split `livery-review` Track 1 into two focused plans: this plan covers CI workflows, Tier 1 isolation, `fm security.check`, forge token/permission safety, desk credentials, and local lodges (Phases S1 to S5); Toolroom supply-chain verification, `pointer.json`/`keys.json` rollback protection, and replacing hand-rolled Ed25519/RS256 go into a dedicated follow-up plan (Plan 1B).
- **2026-12-17 (empirical check on `uv 0.13.12`):** `uv run --no-config --isolated --no-project --with-requirements` exits 0 even with a mismatched `--hash=sha256:...` on a cached wheel, whereas `uv pip install --no-config --require-hashes --no-deps` exits 1 with `Hash mismatch`. Phase S2 therefore uses rendered `.workshop-pins/<closure>.txt` files installed via `uv pip install --no-config --require-hashes --no-deps`.
- **2026-12-17 (Willem):** Make the security architecture self-maintaining and keep extensions security-oblivious: use OS/required-var allowlists for privileged child processes (`daemon_environment`, `_publish_entry.py`), derive all security checks and `CODEOWNERS` paths dynamically from `all_credentials(root)`, `emitted_triggers(root)`, and `extension.toml` metadata, centralise git/HTTP/destination security primitives in core (`livery.git`, `livery.forge`, `livery.workshop`), and run offline `security.check` automatically in `fm check`.

- **2026-12-17 (Willem):** Confirmed scope split (keep Toolroom supply-chain hardening and Ed25519/RS256 replacement in follow-up Plan 1B), confirmed committing `.workshop-pins/<closure>.txt` installed via static 3-line `uv venv --no-config` + `uv pip install --no-config --require-hashes --no-deps` commands in Tier 1 jobs, confirmed dropping `secrets.FORGE_TOKEN` from `release.yml`'s `publish` job (using `GITHUB_TOKEN` alone, with a conditional Tier 1 `receipts` fallback job in `environment: automation` that spins up only on workflow-diff tag push refusals), and confirmed renaming the default release-publishing environment role to ecosystem-neutral `publish` while routing all `[[registries.<kind>]]` `token-env` secrets into `publish` and keeping `[ci.environments] publish = "pypi"` in `livery`'s root `workshop.toml` for now.

- **2026-12-17 (Phase S1 implementation):** Scoped `persist-credentials: false` to isolated non-push/non-fetch jobs (`govern`, `tools-publish`, `queue`, `deploy-cloudflare-workers`, etc.) rather than `check`/`docs`/`legs`/`build`, because `fm ci.run` (`remote_snapshot`), `filter: blob:none` promisor fault-in, and `Verify ref is on default branch` run `git ls-remote`/`git fetch` against `origin` and need read-only checkout auth on private repositories and private local lodges; explicit `permissions: contents: read` enforces read-only token scope on every non-write GitHub Actions job regardless of repository default workflow permissions.

- **2026-12-17 (Phase S1 audit):** Verified all 4 acceptance items fresh: `git grep -n 'inputs\.' .github/workflows/` shows only `with: ref:` and `env:` lines (zero `${{ inputs.` in `run:`); all 6 generated `.github/workflows/*.yml` files declare explicit `permissions:` on every job, `gate` has `contents: write` only (no `actions: write`), and `release-dispatch` runs only on `push` to `refs/heads/main` with `contents: read` + `actions: write`; new regression tests pass in `test_ci_hosts.py`, `test_workshop_triggers.py`, `test_workshop_isolated.py`, `test_workshop_governance.py`, and `test_workflow_dispatch.py`; `fm layering.graph` exits 0; full `fm check` (including `drift.check`) exits 0; zero undeclared temporaries or contract drift found.

- **2026-12-17 (Phase S2 audit):** Verified all 3 acceptance items fresh: `fm sync --offline` generated all 4 `.workshop-pins/*.txt` files, updated `.github/CODEOWNERS` with all 30 privileged paths (`/uv.toml`, `/.workshop-governance.toml`, `/.workshop-pins/`, every isolated closure, and every local `[governance]` extension package), and updated `.github/workflows/*.yml` with `--no-config --require-hashes --no-deps`, GitHub `publish` using `GITHUB_TOKEN` alone, and the conditional Tier 1 `receipts` job (mirroring enabled `publish` artifact joins such as `wheels*`); `fm security.check --offline`, `fm drift.check`, and `fm layering.graph` all exit 0; new regression tests pass in `test_workshop_isolated.py` (live `uv` subprocess proving poisoned root `uv.toml` is ignored and tampered `.workshop-pins/*.txt` hash fails, plus CI `FORGE_ADMIN_APP_KEY`), `test_workshop_governance.py`, `test_workshop_publish.py`, `test_workshop_credentials.py`, `test_workshop_destinations.py`, and `packages/toolroom-registry/tests/test_publish_entry.py`; full `fm check` exits 0 with all coverage floors met; zero em-dashes, zero `file://` links, and zero contract drift found.

- **2026-12-17 (Phase S3 audit):** Verified all 3 acceptance items fresh: `fm test.pytest packages/forge` passed all 599 tests (93.4% coverage vs 87.0% floor) including new tests for cross-origin `SimpleRegistry` redirect auth stripping, PEP 503 normalisation + PEP 691 v1.0 `files` fallback + transport error mapping, rate-limited `403` raising `RateLimited` before `none_on`, `403` raising on `secret_names()`/`environments()`, same-origin-only `download_asset` on GitLab and Gitea, GHE token isolation from `GITHUB_TOKEN`, GitHub 0-approval PR review preservation + `default_workflow_permissions()`, and GitHub App `checks`/`statuses` read permissions + automatic token refresh past expiry; `fm test.pytest packages/workshop/tests/test_workshop_security.py` passed all 27 tests proving dynamic derivation from `all_credentials(root)` and `emitted_triggers(root)`, `||`/bracket `secrets` + arbitrary PR job names + `${{ inputs.* }}` in `run:` + `actions: write` detection, missing Tier 1 jobs/flags, `uv_build` cap drift, live `403` and `default_workflow_permissions == "write"` failures, and `security.check` gate step registration; `fm layering.graph`, `fm security.check --offline`, and full `fm check` (including the new `security.check` gate step) all exit 0; zero em-dashes, zero `file://` links, zero undeclared temporaries, and zero contract drift found.

- **2026-12-17 (Phase S4 audit):** Verified both acceptance items fresh: added `livery.git.auth_env` (stdlib-only, reusing `config_environment`, exported in `livery.git.__all__`) and deleted `_push_target` (`_new_project.py`) and `_auth_clone_url` (`_forge_config.py`), migrating `_new_project.py`, `ChangeRequest.push_env` + `_hooks.py`, `_forge_config.py` (also surfacing non-zero `git fetch origin` failures and scrubbing legacy `@` cache URLs), `_ci_actions.py`, and `_ci_gitlab.py` to origin-scoped `GIT_CONFIG_*` `http.<origin>.extraHeader`; added atomic `0o600` temp+`os.replace` writes in `_envfile.py` (`set_value`, `write_private_text`) and `_env_tasks.py` (`rung_file`, `env_set` delete) plus `all_credentials(root)` + host-qualified secret masking; made `host_qualifier` collision-free across `.`, `-`, and `_` (`_` -> `__U`, `-` -> `__H`) identically in Python and CI bash steps, host-qualified `--scope=desk` forge credentials, and added `--key-file`, multi-line stdin EOF reading (never `getpass` for App PEMs), and `0o600` PEM file storage beside `.repo.shared.env` with transparent `load_pem_value` resolution; `fm test.pytest packages/git packages/workshop` passed all 193 git tests and 2109 workshop tests; `fm layering.graph`, `fm layering.runner-terminal`, and full `fm check` all exit 0; zero em-dashes, zero local file URI links, zero undeclared temporaries, and zero contract drift found.

## Open

None.
