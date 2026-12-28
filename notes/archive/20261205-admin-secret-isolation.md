# Admin secret isolation: preventing exfiltration by contributing developers

Status: approved 2026-12-05. Phase 1 merged (`0c66d5e4a`); Phase 2 merged (`98671c3f8`, live Gitea and GitLab CE conformance proven and cassettes recorded in Phase 3); Phase 3 merged (`f4ff1bec0`, live Gitea and GitLab CE conformance proven and cassettes recorded; live GitHub e2e recording stays in Open); Phase 4 merged (`1e64b32d8`; isolated `govern` and split `build` -> `dists` -> isolated `publish`, live `fm ci.e2e` loop stays in Open); Phase 5 merged (`fca515509`; `fm security.check`, `fm doctor` security section, and `fm workflow.secret.set`); Phase 6 complete (2026-12-05; `packages/workshop/docs/security.md` and `docs/security.md`, wired into nav and `fm docs.build` verified).

## The problem

A contributing developer with Write access to a repository using livery can currently exfiltrate `FORGE_ADMIN_TOKEN`, `FORGE_TOKEN`, and `PYPI_TOKEN`, both without merging a pull request and through a merged pull request.

### Current state (audited 2026-12-05)

- **Repository-scoped secrets on GitHub and Gitea.** `govern` (`.github/workflows/ci.yml`) and `nightly` (`.github/workflows/nightly.yml`) declare no deployment `environment:`. On GitHub Actions, a `pull_request` from a same-repo branch or a `workflow_dispatch` on a feature branch executes that branch's workflow YAML with access to every repository-level secret. A Write contributor can edit `.github/workflows/ci.yml` on an unmerged branch and read `secrets.FORGE_ADMIN_TOKEN`.
- **Unverified `inputs.ref` on `release.yml`.** `publish` (`.github/workflows/release.yml`) runs in `environment: pypi` with `FORGE_TOKEN`, `PYPI_TOKEN`, and `id-token: write`, checks out `${{ inputs.ref }}`, and executes `bash setup.sh github` and `fm ci.run` from that checkout. Any Write contributor can dispatch `release.yml` on `main` with `inputs.ref` pointing at an unreviewed branch unless `inputs.ref` is verified to be on `main`.
- **`.repo.env` key injection and execution steering.** `.repo.env` commits non-secret defaults and key names (personal values live locally in `.repo.env.local` and `.repo.shared.env`), but `_secret_lines` (`packages/workshop/src/livery/workshop/_ci_generate.py`) currently maps every key name in root `.repo.env` to `RUNG_<KEY>: ${{ secrets.<KEY> }}` on every CI job including `check` on `pull_request`, and `apply_cascade` (`packages/workshop/src/livery/workshop/_env_tasks.py`) folds `.repo.env` into `os.environ` before tasks run (allowing execution-steering variables such as `PYTHONPATH` or `GIT_SSH_COMMAND`).
- **Incomplete `CODEOWNERS` guard and inverted ordering.** `governance_entries` (`packages/workshop/src/livery/workshop/_governance.py`) currently emits only `/workshop.toml` and `/<CODEOWNERS>` under root `[owners]`, and emits root guards *before* per-package `/packages/<pkg>/` entries. On GitHub and Gitea (last-match-wins), any privileged path inside `packages/` would be overridden by the package entry below it. Workflows, `setup.sh`, `tasks.py`, `pyproject.toml`, `uv.lock`, `toolroom.lock`, `records/`, and root `/.repo.env` are not guarded. Neither GitHub nor Gitea `CODEOWNERS` renders `min_approvals` (and GitLab renders sections only for `min_approvals > 1`), so lowering `approvals` in `packages/*/workshop.toml` does not force a `CODEOWNERS` diff.
- **Workspace code executes beside `FORGE_ADMIN_TOKEN` and `PYPI_TOKEN`.** Both `govern` and `publish` run `bash setup.sh github` (`uv sync --frozen` + `fm sync --locked`) and `fm ci.run`, installing every member in `packages/*/` into `.venv` and loading `tasks.py` and `.repo.env` right beside `FORGE_ADMIN_TOKEN` / `PYPI_TOKEN`. A developer who can merge into `packages/*/` with peer review can execute code beside those credentials via a build hook, `.pth` file, or `footman.plugins` entry point.
- **Stale approvals are not dismissed.** `GithubRepository._protect_default_branch` (`packages/forge/src/livery/forge/_github.py`) and `GiteaRepository._protect_default_branch` (`packages/forge/src/livery/forge/_gitea.py`) do not enable `dismiss_stale_reviews` / `dismiss_stale_approvals`; `GitlabRepository` does not set `reset_approvals_on_push` on licensed instances. A contributor can obtain approval on a benign PR, push a second commit, and merge without re-review.
- **No verification or user-facing guide.** Neither `fm doctor` nor `docs/development/` verifies or documents the privilege boundary.

### Three-tier secret exposure model

Every CI credential in a livery repository falls into one of three tiers, documented plainly and reported by `fm security.check`:

1. **Tier 1: Isolated privileged secrets (`govern`, `pypi` upload, and future artifact-only destination extensions).**
   - Scoped to `main` (GitHub `environment:` locked to protected branches; GitLab `protected: true` CI variables).
   - Runs in an isolated runtime that does **not** run `setup.sh`, does **not** install workspace packages (except `livery-workshop`'s own `CODEOWNERS`-guarded dependency closure when dogfooding), does **not** load `tasks.py`, and does **not** fold `.repo.env`.
   - Protected against both **unmerged PRs** and **merged contributor code in `packages/*/`**.
2. **Tier 2: Trusted-branch workspace secrets (`bot` / `nightly`, and any extension job that enters the workspace on `main`).**
   - Scoped to `main` (GitHub `environment: bot` or extension environment; GitLab `protected: true` CI variables).
   - Protected against **unmerged PRs**.
   - **Not protected against merged contributor code in `packages/*/`.** Narrow-mounting extensions stops unrelated extensions from seeing a credential, not workspace code that the task itself imports or executes. Docs and `fm security.check` must state plainly that any contributor who can merge package code can exfiltrate Tier 2 secrets.
3. **Tier 3: PR-reachable secrets (disallowed by default).**
   - Any secret wired into `pull_request` jobs, or any repository-level secret on GitHub or Gitea.
   - Exfiltrable by any collaborator with push access without merging. `fm security.check` flags any repository-level secret on GitHub and any PR-wired secret as a failure.

### Consumer repositories vs. `livery` itself

In a **consumer repository** using livery, `livery-workshop` and `livery-forge` are external pinned dependencies in `uv.lock`, never workspace members. Tier 1 jobs (`govern` and isolated `publish`) run pinned `livery-workshop` alone against contracts and built artifacts; zero developer package code ever executes beside `FORGE_ADMIN_TOKEN` or `PYPI_TOKEN`.

In **`livery` itself** (dogfooding), `livery-workshop` and its transitive workspace dependencies (`livery-workshop`, `livery-forge`, `livery-footman`, `livery-git`, `livery-strongroom`, `livery-toolroom`, `livery-toolroom-store`) are workspace members. `privileged_paths(root)` detects this closure from workspace sources and guards every member directory under root `[owners]` in `CODEOWNERS`, so one mechanism covers both consumers and self-hosting.

## Forge facts and cross-forge matrix

Each fact a phase builds on must be proved by a conformance scenario before code depends on it. Facts from documentation alone are marked.

| Fact | Forge | Source | Proved in |
| --- | --- | --- | --- |
| An Environment with `deployment_branch_policy: {protected_branches: true, custom_branch_policies: false}` exposes its secrets only to runs on protected branches (such as `main`), never to unmerged PR branches or feature-branch dispatches | GitHub | GitHub REST API docs | Phase 3 |
| `PUT /repos/{owner}/{repo}/environments/{name}` creates or updates an environment and its `deployment_branch_policy`; `PUT .../environments/{name}/secrets/{secret_name}` writes a sealed-box secret; `GET .../actions/secrets` lists repository secret names | GitHub | GitHub REST API docs | Phase 3 |
| Branch protection `required_pull_request_reviews.dismiss_stale_reviews: true` invalidates approvals on any new push to the PR branch | GitHub | GitHub REST API docs | Phase 2 |
| `CODEOWNERS` is last-match-wins on GitHub and Gitea, and last-match-wins within a section / additive across `[section][N]` sections on GitLab; `#` starts a comment on all three | GitHub / Gitea / GitLab | Forge docs | Phase 1 |
| Project CI/CD variables with `protected: true` are exposed only to pipelines running on protected branches or protected tags (available on GitLab Free/CE) | GitLab | GitLab REST API docs | Phase 3 (local CE) |
| `code_owner_approval_required`, `min_approvals`, and `reset_approvals_on_push` are licence-gated to GitLab Premium/Ultimate; on Free/CE `CODEOWNERS` is advisory only and isolation relies on branch merge permissions | GitLab | Local CE / `livery.forge` | Existing (`min_approvals`) + Phase 2 |
| Branch protection `dismiss_stale_approvals: true` invalidates approvals on new pushes; `block_on_official_review_requests: true` is the closest substitute for codeowner review | Gitea | Gitea API docs / local container | Phase 2 (local Gitea) |
| Gitea Actions has repository and organisation secrets only, with no branch-scoped environment secrets; a user who can push branches to the repository can read any repository Actions secret via a modified workflow on an unmerged branch | Gitea | Gitea docs / local container | Phase 3 (documented limit and refusal) |
| `${{ vars.<KEY> }}` reads repository Actions Variables (non-secret) on GitHub and Gitea without accessing `secrets.*` | GitHub / Gitea | Forge docs / local container | Phase 1 |

## Ground-truth contracts (do not violate)

1. **No privileged secret at repository scope on forges that support scoped secrets.** On GitHub, `FORGE_ADMIN_TOKEN` lives in Environment `govern`, `FORGE_TOKEN` in `bot` (and `pypi` where needed for release receipt pushes), and `PYPI_TOKEN` in `pypi`, all locked to protected branches, never in repository secrets. On GitLab, privileged CI variables are `protected: true`. On Gitea, where scoped secrets do not exist, `fm security.check` and `fm doctor` state the limit plainly (fork-only contributions or desk-only `FORGE_ADMIN_TOKEN`) and refuse to report isolation for direct-push contributors.
2. **One authoritative list of privileged paths.** Every path that can alter CI execution, CI credentials, tool resolution, root environment defaults, or governance rules is derived from one function (`privileged_paths(root)` in `livery.workshop._governance`). `CODEOWNERS` generation, drift checking, and `fm security.check` all read that one function.
3. **Privileged `CODEOWNERS` entries cannot be shadowed.** On GitHub and Gitea (last-match-wins), per-package entries are emitted *first* and privileged entries *last*. On GitLab, privileged entries render in a dedicated `[governance][N]` section (additive with package sections). Every forge renders `# approvals: <n>` in `CODEOWNERS` so any edit to `[owners] approvals` in `packages/*/workshop.toml` forces a `CODEOWNERS` diff caught by `drift.check`.
4. **No unguarded workspace code executes in Tier 1 jobs (`govern` and isolated `publish`).** Tier 1 jobs do not run `setup.sh`, do not install non-privileged `packages/*/` members, do not load `tasks.py`, and do not fold `.repo.env`. `release.yml` splits unprivileged `build` (produces sdists/wheels + release manifest artifact with no secrets) from isolated `publish` (consumes artifacts, uploads with `PYPI_TOKEN` / OIDC, and cuts receipt tags).
5. **No unreviewed ref runs in a privileged dispatch.** Any `workflow_dispatch` job that holds privileged credentials and accepts a `ref` input verifies `git merge-base --is-ancestor "$REF" origin/main` (from the trusted `main` workflow shell) before checking out or acting on that ref.
6. **`.repo.env` never wires `${{ secrets.* }}`.** The local cascade (`.repo.env` -> `.repo.shared.env` -> `.repo.env.local` -> process env) stays unchanged. In CI, `_secret_lines` (renamed `_var_lines`) wires `RUNG_<KEY>: ${{ vars.<KEY> }}` for non-secret Actions Variables only; CI secrets enter workflows strictly through explicit declarations.
7. **Stale approvals are always dismissed when approvals are required.** Whenever branch protection requires approvals or codeowner review, pushing a new commit dismisses existing approvals (on every forge whose capability supports it; reported honestly where a licence tier lacks it).
8. **Easy to turn on right, honest where a forge cannot enforce.** Protecting a repository requires one `[owners]` block in root `workshop.toml`, `fm sync`, `fm workflow.configure`, and placing secrets via the setup command. A forge or licence tier that lacks a control states what is missing and what operational fallback applies, never silently passes `fm security.check`.

## Phases

Each phase lands gate-green and mergeable alone. Exceptional paths and refusals are tested before happy paths.

### Phase 1: Privileged path classification, cross-forge `CODEOWNERS`, and `.repo.env` -> `vars.*`

**Deliverables:**
- `packages/workshop/src/livery/workshop/_governance.py`:
  - Add `privileged_paths(root: Path) -> tuple[str, ...]` returning the canonical root-relative patterns guarded by root `[owners]`:
    - Governance and root contract: `/workshop.toml`, `/<rendered CODEOWNERS>` (never `packages/*/workshop.toml`: `[owners]` edits force a `CODEOWNERS` diff, and `extensions`/`[[depends]]`/`name`/`dev-extras`/new `[[ci.point]]` edits force diffs in guarded `pyproject.toml`, `uv.lock`, or workflow files via `drift.check`)
    - CI workflows: `/.github/workflows/`, `/.gitea/workflows/`, `/.gitlab-ci.yml`, `/.gitlab/`
    - Entry, tasks, and locks: `/setup.sh`, `/tasks.py`, `/pyproject.toml`, `/uv.lock`, `/toolroom.lock`, `/records/`
    - Root committed environment file: `/.repo.env` (not `packages/*/.repo.env`: Tier 1 jobs never load `.repo.env`, and Tier 2 jobs already run code from `packages/*/`)
    - Dogfooding closure: when `livery-workshop` is itself a workspace member, compute its transitive workspace dependency closure from workspace package metadata and include `/<member.path>/` for every member in that closure.
  - Update `governance_entries(root)` to emit **per-package entries first** and **root privileged entries last** (marking root guard entries with a `section="governance"` or equivalent flag so GitLab renders them in `[governance][N]` while GitHub and Gitea enforce them via last-match-wins).
- `packages/forge/src/livery/forge/_types.py`, `_github.py`, `_gitea.py`, `_gitlab.py`, `testing/_fake.py`:
  - Support optional section grouping on `CodeownersEntry` (used by GitLab for `[governance]`) and render a deterministic `# approvals: <max>` header (plus per-entry `# approvals: <n>` where helpful) in `CODEOWNERS` on all three forges so any change to `[owners] approvals` (including `1 -> 0`) forces a `CODEOWNERS` diff caught by `drift.check`.
- `packages/workshop/src/livery/workshop/_ci_generate.py`:
  - Switch `_secret_lines` to `_var_lines`, emitting `RUNG_<KEY>: ${{ vars.<KEY> }}` instead of `${{ secrets.<KEY> }}` (Option B1). Update docstrings and `_env_tasks.py::rung_file` wording to reflect Actions Variables rather than secrets.
- `packages/workshop/tests/test_workshop_governance.py`, `packages/workshop/tests/test_workshop_entry.py`, and `packages/forge/tests/test_codeowners.py`:
  - Refusal and edge tests: package entry for a dogfooded package (e.g. `packages/workshop/`) does not shadow the root guard on GitHub/Gitea (root guard is last) and is additive on GitLab (`[governance]`); changing `packages/foo/workshop.toml` `[owners] approvals` from `1` to `0` changes rendered `CODEOWNERS` on GitHub, Gitea, and GitLab; root `.repo.env` keys render `${{ vars.<KEY> }}` and never `${{ secrets.<KEY> }}`.
  - Happy-path tests: `privileged_paths(root)` covers consumer repos (no package dirs) and self-hosting `livery` (transitive workshop closure); `fm sync` regenerates `.github/CODEOWNERS` cleanly.

**Acceptance:**
- `.venv/bin/pytest --as-livery packages/forge/tests packages/workshop/tests/test_workshop_governance.py packages/workshop/tests/test_workshop_entry.py` exits 0.
- `.venv/bin/fm check` exits 0.

### Phase 2: Dismiss stale reviews in `livery.forge` and `workflow.configure`

**Deliverables:**
- `packages/forge/src/livery/forge/_types.py` and `_protocol.py`:
  - Add `dismiss_stale_reviews: bool | None = None` to `RepoConfig` and `Protection`.
  - Add capability `"dismiss_stale_reviews"` to `Capability`.
- `packages/forge/src/livery/forge/_github.py`:
  - Write `"dismiss_stale_reviews": dismiss` inside `required_pull_request_reviews` in `_protect_default_branch` and read it back in `protection()`.
- `packages/forge/src/livery/forge/_gitea.py`:
  - Write `"dismiss_stale_approvals": dismiss` in `_protect_default_branch` and read it back in `protection()`.
- `packages/forge/src/livery/forge/_gitlab.py`:
  - On instances supporting `min_approvals` (Premium/Ultimate), set `reset_approvals_on_push` via project settings and read it back; without `min_approvals` (Free/CE), report capability absent and refuse if requested explicitly.
- `packages/forge/src/livery/forge/testing/_fake.py` and `_conformance.py`:
  - Implement and add conformance test `test_dismiss_stale_reviews_applies_and_reads_back`.
- `packages/workshop/src/livery/workshop/_governance.py` and `_workflow_tasks.py`:
  - Set `dismiss_stale_reviews=True` in `governance_config(root)` whenever `highest > 0`.

**Acceptance:**
- `.venv/bin/pytest --as-livery packages/forge/tests packages/workshop/tests/test_workshop_governance.py` exits 0.
- `fm forge.dev.up` followed by live conformance against local Gitea and GitLab passes `test_dismiss_stale_reviews_applies_and_reads_back`.
- `.venv/bin/fm check` exits 0.

### Phase 3: Protected secret scopes, environments (`govern`, `bot`, `pypi`), and `release.yml` ref ancestry check

**Deliverables:**
- `packages/forge/src/livery/forge/_types.py`, `_protocol.py`, `_github.py`, `_gitlab.py`, `_gitea.py`, `testing/`:
  - Add `EnvironmentConfig(name: str, protected_branches_only: bool = True)` and `EnvironmentInfo` types.
  - Add `environments: tuple[EnvironmentConfig, ...] | None = None` and `environment_secrets: Mapping[str, Mapping[str, str]] | None = None` / `protected_secrets: Mapping[str, str] | None = None` to `RepoConfig`.
  - Add read methods `repo.environments() -> tuple[EnvironmentInfo, ...]` and `repo.secret_names(*, environment: str = "") -> tuple[str, ...]` (names and protection flags only, never values).
  - Add capability `"scoped_secrets"`:
    - GitHub: creates/updates Environments with `deployment_branch_policy: {protected_branches: true, custom_branch_policies: false}`, stores sealed-box secrets in the Environment, lists repo and environment secret names.
    - GitLab: stores `protected_secrets` via `_put_variable(..., protected=True)`, lists variable names with their `protected` flag.
    - Gitea: declares `"scoped_secrets"` unsupported; raises `Unsupported` naming Gitea's lack of branch-scoped Actions secrets.
- `packages/workshop/src/livery/workshop/_points.py` and `_ci_generate.py`:
  - Assign default environments `govern` (holding `FORGE_ADMIN_TOKEN`), `bot` (holding `FORGE_TOKEN` on `nightly`), and `pypi` (holding `PYPI_TOKEN` / `id-token: write` on `publish`), with optional name overrides under `[ci.environments]` in `workshop.toml`.
  - In `release.yml` (on `build` and `publish`), add a pre-checkout verification step running on `main` that fetches `main` and `inputs.ref` and refuses with exit 1 if `git merge-base --is-ancestor "${{ inputs.ref }}" origin/main` fails.
- `packages/workshop/src/livery/workshop/_workflow_tasks.py`:
  - Include `govern`, `bot`, and `pypi` (when publishing is enabled) in `contract_config(root).environments` so `workflow.configure` creates and locks them to protected branches automatically on GitHub.

**Acceptance:**
- `.venv/bin/pytest --as-livery packages/forge/tests packages/workshop/tests/test_ci_generate.py packages/workshop/tests/test_workshop_governance.py` exits 0.
- Live GitHub conformance confirms Environment creation with `protected_branches: true`, environment secret write, and `secret_names()` distinguishing repo-scoped vs. environment-scoped secrets.
- Local GitLab CE conformance confirms `protected=True` CI variables round-trip and report `protected=True`.
- `release.yml` refusal test confirms a non-ancestor `inputs.ref` fails before checkout or workspace entry.
- `.venv/bin/fm check` exits 0.

### Phase 4: Isolate Tier 1 jobs (`govern` and `release.yml` `build` -> `publish` split)

**Deliverables:**
- **Isolate `govern` (`packages/workshop/src/livery/workshop/_ci_generate.py`, `govern.py`):**
  - Replace `govern`'s `Enter the workspace` (`bash setup.sh`) + `fm ci.run` with a minimal isolated invocation that never installs non-privileged `packages/*/`, never loads `tasks.py`, and never folds `.repo.env`:
    - Consumer repo: read pinned `livery-workshop` version from `uv.lock` with stdlib `tomllib`, run `uvx --from "livery-workshop==<version>" python -I -m livery.workshop.govern --if-changed`.
    - Self-hosting (`livery` itself, where `livery-workshop` is editable in `uv.lock`): install only the `CODEOWNERS`-guarded `livery-workshop` package (and its transitive closure) into an isolated venv with `--no-project`, then run `python -I -m livery.workshop.govern --if-changed`.
  - Dedicated `livery.workshop.govern` entry reads `workshop.toml`, `packages/*/workshop.toml`, and `CODEOWNERS` strictly as data, requires `FORGE_ADMIN_TOKEN` (never falling back to `FORGE_TOKEN` in CI), and runs `assert_configuration(root)`.
- **Split `release.yml` into unprivileged `build` -> isolated `publish` (`packages/workshop/src/livery/workshop/_points.py`, `_ci_generate.py`, `publish.py`):**
  - Add an unprivileged `build` job to the `release` point (runs with `token=""`, no `environment:`, no `PYPI_TOKEN`, no `FORGE_TOKEN`, no `id-token: write`), which runs `setup.sh`, builds pure-Python sdists/wheels and writes a release wave manifest (package versions, filenames, SHA-256 digests, expected receipt tags), and uploads them as the `"dists"` artifact (alongside `nanobind`'s existing `"wheels"` artifact).
  - Isolate `publish` (`needs=("build",)` plus any extension build jobs such as `nanobind`'s `wheels`, `environment="pypi"`, `publishes_index=True`, `token="repository"`, `pushes=True`): downloads `"dists"` (and `"wheels"` if present), verifies SHA-256 digests against the manifest and checks ref ancestry, then runs pinned `livery-workshop`'s isolated `python -I -m livery.workshop.publish` (no `setup.sh`, no workspace package install, no `tasks.py`, no `.repo.env`) to upload distributions with `uv publish`, confirm index availability, and cut receipt tags.
  - This `build -> artifact -> isolated upload` contract is designed to be reused directly by `core-vocabulary` destination extensions (`pages`, `ssh`, registries, package indices).
- **Tests (`packages/workshop/tests/test_workshop_governance.py`, `test_ci_generate.py`, `test_release.py`):**
  - Refusal tests: a malicious `tasks.py`, malicious `.repo.env` (`PYTHONPATH`), and malicious `packages/evil/pyproject.toml` with a `footman.plugins` entry point are never imported or executed during isolated `govern` or isolated `publish`.
  - Golden workflow tests updated for GitHub, Gitea, and GitLab (including `nanobind` `wheels` + `build` -> `publish`).

**Acceptance:**
- `.venv/bin/pytest --as-livery packages/workshop/tests/test_workshop_governance.py packages/workshop/tests/test_ci_generate.py` exits 0.
- `fm ci.e2e` (govern and release wave scenarios) runs green with isolated `govern` and split `build` -> `publish`.
- `.venv/bin/fm check` exits 0.

### Phase 5: Automated verification (`fm security.check` and `fm doctor`) and ergonomic setup

**Deliverables:**
- `packages/workshop/src/livery/workshop/_security.py` (mounted as `fm security.check` and run as a section of `fm doctor`):
  - Offline checks (always run):
    - Root `[owners]` declares at least one owner and `approvals >= 1` (reports "solo/unprotected mode" cleanly when `approvals == 0` instead of false-greening).
    - Every path in `privileged_paths(root)` is matched by root owners in rendered `CODEOWNERS` with ordering verified (last-match-wins on GitHub/Gitea; `[governance]` section on GitLab).
    - Generated workflows use `vars.*` (never `secrets.*`) for `.repo.env`, place `govern` / `bot` / `pypi` in their protected environments, guard `release.yml` `inputs.ref`, and run `govern` and `publish` isolated.
    - Prints a clear Tier 1 / Tier 2 / Tier 3 summary of every declared CI credential and explicitly notes which credentials are readable by merged `packages/*/` contributors (Tier 2).
  - Live forge checks (when authenticated):
    - Default branch protection has `enforce_admins=True`, `require_codeowner_review=True`, `dismiss_stale_reviews=True`, and `required_contexts` containing the gate context.
    - GitHub: `govern`, `bot`, and `pypi` environments exist with `protected_branches_only=True`; privileged secrets live in their environments and are **absent** from repository-level secrets (fails loudly if `FORGE_ADMIN_TOKEN`, `FORGE_TOKEN`, or `PYPI_TOKEN` is still at repository scope).
    - GitLab: privileged CI variables have `protected=True`; on Free/CE, warns plainly that `CODEOWNERS` and `reset_approvals_on_push` are licence-gated and isolation relies on Maintainer-only merge to `main`.
    - Gitea: warns explicitly that Gitea Actions lacks branch-scoped secrets and names the required mitigation (fork-only contributions or keeping `FORGE_ADMIN_TOKEN` off CI and running `fm forge.configure` from a maintainer's desk).
- `packages/workshop/src/livery/workshop/_workflow_tasks.py`:
  - Add ergonomic secret placement (`fm workflow.secret set <NAME>`, wired into `fm new.project` guidance) that writes each role secret directly into its protected environment (GitHub) or protected CI variable (GitLab) rather than repository scope.

**Acceptance:**
- `.venv/bin/pytest --as-livery packages/workshop/tests/test_workshop_security.py` covers every refusal and warning case (repo-scoped `FORGE_ADMIN_TOKEN`, missing `dismiss_stale_reviews`, shadowed privileged path, `approvals = 0`, GitLab Free advisory warning, Gitea unscoped-secrets warning) and exits 0.
- `.venv/bin/fm security.check` and `.venv/bin/fm doctor` run cleanly against this repository and report exact pass/fail items.
- `.venv/bin/fm check` exits 0.

### Phase 6: Documentation

**Deliverables:**
- `packages/workshop/docs/security.md` and `docs/development/security.md` (wired into `nav.toml` and linked from `packages/workshop/docs/index.md` and `docs/development/index.md`):
  - **Threat model & three-tier secret classification:** clearly distinguishes fork contributors, same-repo Write contributors, and repository admins, and states bluntly that Tier 2 secrets (including any extension job that enters the workspace) are exfiltrable by any contributor who can merge package code.
  - **Privilege boundary:** documents `privileged_paths(root)`, why `packages/*/workshop.toml` is guarded indirectly via `drift.check` + `CODEOWNERS`, and why `CODEOWNERS` ordering matters across forges.
  - **Tier 1 isolation:** documents isolated `govern`, the `build -> artifact -> isolated publish` split, `inputs.ref` ancestry verification, and how future destination extensions reuse the same Tier 1 pattern.
  - **Forge matrix:** exact guarantees and operational fallbacks on GitHub, GitLab (Free vs. Premium/Ultimate), and Gitea (fork-only vs. desk-only admin).
  - **Consumer repo vs. self-hosting `livery`:** explains why consumer repos isolate `packages/*/` completely while `livery` guards its transitive workshop closure.
  - **Quickstart recipe:** minimal root `[owners]` block + `fm sync` + `fm workflow.configure` + `fm workflow.secret set` + `fm security.check`.

**Acceptance:**
- `.venv/bin/fm docs.build` exits 0 with zero broken links or orphan pages.
- `.venv/bin/fm check` exits 0.

## Temporary, replaced by

| Scaffold | Replaced by | Trigger |
| --- | --- | --- |
| Dedicated isolated `govern` and `publish` entries (`python -I -m livery.workshop.{govern,publish}`) in Phase 4 | The stdlib CI manifest entry and narrow mount (`notes/20261023-core-vocabulary.md`) | When the core vocabulary CI manifest phase lands; both jobs keep their Tier 1 no-workspace-code guarantee and the `build -> artifact -> upload` split becomes the destination-extension contract |
| `workflow.secret set` helper in Phase 5 | `fm credential.setup <name>` (`notes/20261023-core-vocabulary.md`, `notes/20261021-forge-identities.md`) | When extension-declared credentials land |

## Decision record

- **2026-12-05 (Willem):** `.repo.env` is committed and never holds secret values; personal values live in `.repo.env.local` and `.repo.shared.env`.
- **2026-12-05 (Willem):** Formalise admin-secret isolation early as a first-class, documented, easy-to-configure feature.
- **2026-12-05 (Willem):** One mechanism for `livery` itself and consumers: dogfooding with `CODEOWNERS` guarding `livery-workshop` and its transitive workspace dependency closure when `livery-workshop` is a workspace member.
- **2026-12-05 (Willem):** Default GitHub Environment names are `govern`, `bot`, and `pypi` (with optional overrides in `workshop.toml`).
- **2026-12-05 (Willem):** Keep `packages/*/workshop.toml` out of root `CODEOWNERS` so non-governance package edits flow through without root review; close the indirect gaps by fixing `CODEOWNERS` ordering (privileged entries last on GitHub/Gitea, `[governance][N]` section on GitLab) and rendering `# approvals: N` on all three forges so `[owners] approvals` edits always trigger a `CODEOWNERS` diff.
- **2026-12-05 (Willem):** Option B1 for `.repo.env` in CI: switch `RUNG_<KEY>` from `${{ secrets.<KEY> }}` to `${{ vars.<KEY> }}` so non-secret Actions Variables still populate the CI `shared` rung while `.repo.env` can never wire CI secrets. Guard root `/.repo.env` in `CODEOWNERS`; leave `packages/*/.repo.env` unguarded (Tier 1 jobs ignore `.repo.env`; Tier 2 jobs already run package code).
- **2026-12-05 (Willem):** Split `release.yml` into unprivileged `build` -> artifact -> isolated `publish` in Phase 4 so `PYPI_TOKEN` / OIDC is Tier 1 immediately and the split is reused directly by `core-vocabulary` destination extensions.

## Open

1. **Deferred live GitHub conformance recording (Phases 2 and 3):** Local Gitea and GitLab CE live conformance passed and recorded cassettes (`dismiss-stale-reviews`, `dismiss-stale-reviews-declined`, `scoped-secrets`, `scoped-secrets-declined`). Live GitHub recording against the `livery-forge-e2e` account remains to be run on the e2e lane (`ReplayOpener` unit wire tests and `FakeForge` conformance are green).
2. **Deferred live `fm ci.e2e` loop (Phase 4):** Isolated `govern` and split `build` -> `dists` -> isolated `publish` are verified by unit/subprocess isolation tests (`test_workshop_isolated.py`), golden workflow pins across GitHub/Gitea/GitLab, and `fm check`; running the full dockerized `fm ci.e2e` loop (`fm forge.dev.up --with-docker`) against the new `govern` and `build -> publish` workflows remains to be run on the e2e lane.

Fork-based contribution support (read-only fork-PR `check`/`gate` transport and fork-aware `fm submit`, needed for GitHub external contributors and Gitea CI-hosted admin secrets) is tracked in its own companion plan: `notes/20261205-fork-pr-workflow.md`.
