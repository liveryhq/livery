# Security and secret isolation

How the workshop isolates administrative and publishing credentials from
contributing developers across GitHub, GitLab, and Gitea.

## Threat model

The workshop separates three roles:

- **Fork contributors** open pull requests from a separate repository and
  cannot push branches to the main repository.
- **Write contributors** can push branches and open pull requests in the
  main repository, and can merge changes into packages they own once
  required reviews pass.
- **Repository administrators** own the root `[owners]` paths in
  `CODEOWNERS` and control repository settings, protected environments,
  and administrative tokens.

The goal is to prevent a Write contributor from reading administrative or
publishing credentials (`FORGE_ADMIN_TOKEN`, `PYPI_TOKEN`, or OIDC
publishing tokens), both from an unmerged branch and through code merged
into `packages/*/`.

## Three-tier secret exposure model

Every CI credential falls into one of three tiers. `fm security.check`
prints this classification for the active repository.

| Tier | Credentials | Scope | Runtime | Exposure |
| --- | --- | --- | --- | --- |
| Tier 1 | `FORGE_ADMIN_TOKEN`, publishing credentials (`PYPI_TOKEN` / OIDC, `[[registries.<kind>]]` `token-env`, `RELEASE_SIGNING_KEY`), artifact-only publish jobs | Protected branches only (`govern`, `publish`, or `protected: true` variables) | Isolated `python -I` via hash-pinned `.workshop-pins/` + `--no-config` (no `setup.sh`, no `packages/*/`, no `tasks.py`, no `.repo.env`) | Protected from unmerged PRs and from merged `packages/*/` code |
| Tier 2 | `FORGE_TOKEN` (`scheduled`), extension jobs that enter the workspace on `main` | Protected branches only (`automation`, or `protected: true` variables) | Normal workspace environment (`setup.sh` + `fm ci.run`) | Protected from unmerged PRs; **readable by any contributor who can merge into `packages/*/`** |
| Tier 3 | Any secret in a `pull_request` job, or any repository-level secret on GitHub | Unscoped | Pull request or any branch | Exfiltrable without merging; disallowed and flagged as a failure by `fm security.check` |

Tier 2 has an explicit boundary. Any job that runs `setup.sh` or imports
workspace code can execute code from any package in `packages/*/`.
Scoping a credential to `main` stops unmerged pull requests from reading
it, not code that has already merged into a package. Any contributor who
can merge package code can exfiltrate Tier 2 secrets. Only Tier 1 jobs
withhold workspace code from the process that holds the credential.

## Privilege boundary

A single list (`privileged_paths` in `livery.workshop._governance`) names
every path guarded by root `[owners]`:

- `/workshop.toml`, `/toolroom.toml` (when present), and the forge's
  `CODEOWNERS` file (`/.github/CODEOWNERS`, `/.gitea/CODEOWNERS`, or
  `/.gitlab/CODEOWNERS`)
- `/.github/workflows/`, `/.gitea/workflows/`, `/.gitlab-ci.yml`,
  `/.gitlab/`
- `/setup.sh`, `/tasks.py`, `/pyproject.toml`, `/uv.lock`, `/uv.toml`,
  `/toolroom.lock`, `/.repo.env`, `/.workshop-governance.toml`,
  `/.workshop-pins/`, plus any local directory named by
  `[toolroom] records` or `[toolroom] index`
- Every local workspace package whose `extension.toml` declares
  `[governance]`
- When the workspace builds any isolated job package as an editable
  member (such as `livery-workshop` in a self-hosting workspace), that
  package and every workspace member it transitively depends on

### Why per-package `workshop.toml` files stay outside root `CODEOWNERS`

Leaving `packages/*/workshop.toml` outside root `CODEOWNERS` lets package
owners make routine package edits without root review. Three guards close
the indirect paths:

1. **Drift check.** Changing a package's extensions, dependencies, name,
   or CI triggers changes guarded root files (`pyproject.toml`, `uv.lock`,
   `toolroom.lock`, or workflows), so `fm drift.check` fails until those
   guarded files are updated under root review.
2. **Approval header.** `CODEOWNERS` renders `# approvals: <max>` on all
   three forges. Lowering or raising `[owners] approvals` in any package's
   `workshop.toml` changes `CODEOWNERS`, which requires root review.
3. **Rule ordering.** Package rules render before root governance rules on
   GitHub and Gitea (last-match-wins), so a package entry can never shadow
   a guarded path beneath `packages/`. On GitLab, root governance rules
   render in a dedicated additive `[governance]` section (with
   `[governance][N]` when `approvals >= 2`), which requires approval
   independently of package sections.

### Stale review dismissal

Whenever `approvals >= 1`, `fm workflow.configure` enables stale approval
dismissal on the default branch (`dismiss_stale_reviews` on GitHub,
`dismiss_stale_approvals` on Gitea, and `reset_approvals_on_push` on
licensed GitLab instances). Pushing a new commit after a reviewer approves
invalidates the prior approval and requires re-review before merge.

### Non-secret `.repo.env` wiring in CI

Committed `.repo.env` files hold non-secret defaults and variable names
(personal values stay local in `.repo.env.local` and `.repo.shared.env`).
Generated CI workflows wire keys declared in root `.repo.env` from
non-secret Actions variables (`RUNG_<KEY>: ${{ vars.<KEY> }}`), never from
`secrets.*`. Adding a key name to `.repo.env` cannot pull a CI secret into
a pull request job. Tier 1 isolated jobs do not read `.repo.env` at all.

## Tier 1 isolation

### Isolated `govern`

The `govern` job on `main` does not run `setup.sh`, does not install
non-closure workspace members from `packages/*/`, does not load `tasks.py`,
and does not fold `.repo.env`. Instead, `fm sync` generates a hash-pinned
requirements file under `.workshop-pins/` from `uv.lock` (guarded by root
`CODEOWNERS` and verified by `fm drift.check`), and the job installs it
with `uv --no-config` before launching `python -I`:

```console
_t1=$(mktemp -d)
uv venv --no-config "$_t1"
uv pip install --no-config --default-index https://pypi.org/simple --require-hashes --no-deps --python "$_t1" -r .workshop-pins/livery-workshop.txt
uv run --no-config --no-project --python "$_t1" -- python -I -m livery.workshop._govern_entry --if-changed
```

The entry reads `workshop.toml`, `packages/*/workshop.toml`, and
`CODEOWNERS` strictly as data and reconciles repository settings through
`livery.forge`. In CI it requires either `FORGE_ADMIN_TOKEN` or a declared
admin GitHub App (`FORGE_ADMIN_APP_KEY`), and refuses to fall back to
`FORGE_TOKEN`.

### Split release `build`, isolated `publish`, and conditional `receipts`

The release workflow separates building distributions from uploading them:

1. **Ref ancestry check.** `build`, `publish`, and `receipts` verify
   `git merge-base --is-ancestor` against `origin/<default-branch>` before
   entering the workspace or reading credentials. Dispatching `release.yml`
   with an unmerged branch commit fails immediately.
2. **Unprivileged `build` (and platform `wheels`).** The `build` job runs
   with no publishing credentials, no `environment:`, and no `id-token:
   write`. It enters the workspace, builds release distributions, records
   each file's SHA-256 digest in `packages/.release-dists.json`, and
   uploads them as the short-lived `dists` artifact (1-day retention),
   alongside any platform wheel artifacts.
3. **Isolated `publish`.** The `publish` job runs in the protected
   `publish` environment with declared publishing credentials (`PYPI_TOKEN`
   / OIDC for Python index targets, any `[[registries.<kind>]]`
   `token-env` secrets, plus `RELEASE_SIGNING_KEY` when `[release] sign`
   includes `"ssh"`, or `id-token: write` and the `livery-workshop[sigstore]`
   extra when `[release] sign` includes `"sigstore"`). On GitHub Actions,
   `publish` uses only `GITHUB_TOKEN` with `contents: write` and never
   receives `FORGE_TOKEN`, so a `workflows: write` token never sits beside
   publishing credentials. Without running `setup.sh`, loading `tasks.py`,
   or installing non-closure workspace members, it installs its hash-pinned
   closure from `.workshop-pins/` with `uv --no-config` and runs
   `python -I -m livery.workshop._publish_entry`, verifying every SHA-256
   digest against `packages/.release-dists.json` and the dispatched ref,
   uploading distributions to every configured HTTP index and
   `store = "releases"` target (isolating each target's token so ambient
   `UV_PUBLISH_*` never leaks across registries), waiting until every
   target serves each version, and cutting receipt tags.
4. **Conditional `receipts` fallback (GitHub Actions only).** In the rare
   case where GitHub rejects `GITHUB_TOKEN` pushing a receipt tag because
   the commit range carries a workflow-file diff, `publish` marks
   `pending_receipts=true` after verifying the registry uploads and exits
   cleanly. A separate Tier 1 `receipts` job (`needs: [build, publish]`,
   `environment: automation`) then runs `--receipts-only`, independently
   re-verifies that every package version is served on its configured
   index, pushes the missing receipt tags (and attaches any
   `store = "releases"` assets from `dists*`), or fails with exact local
   `git tag` and `git push` recovery commands when no `workflows`-scoped
   `FORGE_TOKEN` is configured. On normal releases this job is skipped.

### Release manifest signing and transparency-log privacy

- **`RELEASE_SIGNING_KEY` is Tier 1.** `fm security.check` treats
  `RELEASE_SIGNING_KEY` as a privileged publishing secret scoped to the
  protected `publish` environment (or protected CI variable on GitLab). It
  is never mapped into `pull_request` jobs, queue batch branches, or the
  unprivileged release `build` job.
- **Consumer trust anchors stay local.** Consumer verification under
  `verify-scheme = "ssh"` reads `allowed_signers` strictly from consumer
  configuration (`verify-signers` or `gpg.ssh.allowedSignersFile`),
  never from release assets, and verifies the signature before parsing
  `livery-release-manifest.json`.
- **Keyless Sigstore Rekor disclosure.** Enabling
  `[release] sign = "sigstore"` or `"both"` publishes an entry to the
  public Rekor transparency log naming the repository, tag ref, and
  workflow path. Keyless signing is strictly opt-in and never enabled by
  default so private repositories do not leak metadata unintentionally.
  On releases-only workspaces (`store = "releases"` with no HTTP index),
  `id-token: write` is omitted unless `[release] sign` includes
  `"sigstore"`.

Future publishing destinations (static sites, SSH targets, registries, and
other package indices) follow the same split: build artifacts in an
unprivileged job, pass them as a short-lived artifact with digests, and
upload from an isolated job.

### Synthetic `livery-queue/**` minimal-access boundary

When `[queue] mode = "batched"` is enabled, `queue.yml` pushes synthetic
batch commits to `refs/heads/livery-queue/batch-<id>` so `ci.yml` can
verify combined pull-request trees before landing. Those branches are
strictly untrusted:

- **Minimal verification access only.** A push to `refs/heads/livery-queue/**`
  runs only the unprivileged verification jobs (`legs`, `check`, `docs`,
  `gate`) — identical in privilege to a `pull_request` run.
- **Hard `main`-only gate on every privileged job.** Every merge-only or
  credential-bearing job (`govern`, `pages`, `docs` site publish,
  `release` dispatch, `main` proof promotion, `janitor`, and any job
  declaring `environment:` or referencing `FORGE_ADMIN_TOKEN`,
  `FORGE_TOKEN`, or `PYPI_TOKEN`) requires an exact push to the default
  branch (`github.event_name == 'push' && github.ref == 'refs/heads/main'`
  on GitHub/Gitea Actions;
  `$CI_COMMIT_BRANCH == "main" && $CI_PIPELINE_SOURCE == "push"` on
  GitLab). `fm security.check --offline` enforces this invariant
  statically on every rendered workflow and fails if any privileged job
  is reachable from `livery-queue/**`.
- **Fork PRs never touch upstream branches.** Pull requests from forks
  (`pr.is_fork`) always fall back to serial landing on every forge and
  are never pushed onto `livery-queue/**`, guaranteeing zero upstream
  secret or cache exposure (including on Gitea, where Actions has no
  branch-scoped secrets).

### Tier 1 batch synthesis and consumer `.workshop-rendered` healing

The `queue.yml` workflow runs on the default branch in Tier 1 isolation
(hash-pinned `.workshop-pins/` via `uv --no-config` + `python -I` under
`environment: automation`) and synthesizes batch commits strictly inside
`.git/objects` via `git merge-tree --write-tree` and `git commit-tree`.
It never checks out pull-request files into a working tree, never runs
`setup.sh` or `tasks.py`, and never executes git hooks on untrusted
commits.

On consumer repositories (where `livery-workshop` is installed as a
pinned wheel rather than an editable checkout), if `git merge-tree`
reports a conflict strictly confined to `.workshop-rendered` JSON
receipt files (with `workshop.toml` merged cleanly), Tier 1 batch
synthesis may heal those files purely from their three JSON blobs in
`.git/objects` via key-level 3-way merge and a scratch `GIT_INDEX_FILE`
— executing zero pull-request code. Conflicts touching any other path
(such as `uv.lock`), same-key `.workshop-rendered` conflicts, and
editable-workshop repositories refuse Tier 1 healing and remain
desk-side via `fm rebase`.

## Consumer repositories and self-hosting

Consumer repositories depend on `livery-workshop` (and any isolated
extension packages) as versioned packages in `uv.lock`. `fm sync` renders
a hash-pinned requirements file under `.workshop-pins/` containing every
locked transitive registry wheel and its SHA-256 digests. Tier 1 jobs
install strictly from that file using
`uv pip install --no-config --require-hashes --no-deps` and never install
any package under `packages/*/`.

A self-hosting workspace that builds `livery-workshop` or an isolated
extension as an editable member (such as `livery` itself) uses the same
mechanism: `.workshop-pins/` pins every external registry dependency with
hashes, the editable workspace closure installs afterward with
`--no-config --no-deps --no-index`, and `privileged_paths` guards every
member of every isolated job's closure plus `/.workshop-pins/` under root
`[owners]` in `CODEOWNERS`. Non-closure packages under `packages/*/` are
never installed in Tier 1 jobs.

## Forge matrix

| Protection | GitHub | GitLab Premium/Ultimate | GitLab Free/CE | Gitea |
| --- | --- | --- | --- | --- |
| Branch-scoped secrets | Environments (`govern`, `automation`, `publish`) with `protected_branches_only` | `protected: true` CI variables | `protected: true` CI variables | Unsupported (no branch-scoped Actions secrets) |
| `CODEOWNERS` enforcement | Enforced on `main` (last-match-wins) | Enforced on `main` (`[governance]` section) | Advisory only (licence-gated) | Enforced via official reviewers (last-match-wins) |
| Stale approval dismissal | `dismiss_stale_reviews` | `reset_approvals_on_push` | Advisory only (licence-gated) | `dismiss_stale_approvals` |
| Tier 1 isolated `govern` and `publish` | Yes | Yes | Yes | Yes |
| Fork PR read-only CI gate | Yes | Yes | Yes | Yes (maintainer approves first-time fork runs) |
| Operational fallback | None required once configured | None required once configured | Restrict merge on `main` to Maintainers only | Restrict contributors to fork PRs, or keep `FORGE_ADMIN_TOKEN` off CI and run `fm workflow.configure` from a maintainer's desk |

Default GitHub environment names are `govern`, `automation`, and `publish`.
Forge identity roles are `default` (ephemeral job token in CI, everyday
token at the desk), `automation` (`FORGE_TOKEN` in the `automation`
environment), `admin` (`FORGE_ADMIN_TOKEN` in `govern`), and `org`.
Override environment names under `[ci.environments]` in `workshop.toml`:

```toml
[ci.environments]
govern = "govern"
automation = "automation"
publish = "publish"
```

## Fork contributor workflow

Contributors without push access to the canonical repository work from a fork.
The local CLI and the CI gate support fork pull requests across GitHub, GitLab,
and Gitea.

### Cloning and submitting from a fork

1. Fork the repository on the forge and clone the fork as `origin`.
2. Add the canonical repository as `upstream` and cut a feature branch from
   `upstream/main`:

```console
git clone https://github.com/<you>/<repo>.git
cd <repo>
git remote add upstream https://github.com/<owner>/<repo>.git
git fetch upstream
git switch -c feat/my-change upstream/main
```

3. Commit changes and submit:

```console
fm submit
```

`fm submit` compares `origin`'s owner with `[forge] owner` in `workshop.toml`.
When they differ, `fm submit`:

- pushes the branch to `origin` (the fork),
- computes the diff, conflict checks, and base merges against `upstream/main`
  (falling back to `origin/main` when no `upstream` remote is configured),
- opens or reuses a cross-repository pull request on the canonical repository
  (`<fork_owner>:<branch>` on GitHub and Gitea; `target_project_id` on GitLab),
- turns off repository-level `[ci] automerge` on fork checkouts, and refuses an
  explicit `--armed` flag before pushing because fork contributors lack merge
  permission on the canonical repository.

### Read-only CI gate on fork pull requests

On a fork pull request or merge request, CI detects the fork context from the
forge event (`pull_request.head.repo.full_name != pull_request.base.repo.full_name`
on GitHub and Gitea; `CI_MERGE_REQUEST_SOURCE_PROJECT_PATH != CI_MERGE_REQUEST_PROJECT_PATH`
on GitLab) and runs in read-only mode:

- **Full verdict and coverage union.** `check` and `gate` still fetch `main`'s
  persistent coverage record and proved-unit record read-only from the canonical
  repository, run affected-mode narrowing, union changed-suite coverage parts,
  and enforce every coverage floor and quality check.
- **Ephemeral artifact handoff.** Each `check` leg runs without `contents: write`
  and uploads its leg bundle (`.workshop/run-legs/<leg>/`) as a 1-day workflow
  artifact (`retention-days: 1` on GitHub and Gitea; `expire_in: 1 day` on
  GitLab) with `if: always()` / `when: always` so red legs still deliver
  diagnostics to `gate`.
- **Zero state-store writes.** Neither `check` nor `gate` pushes any ref
  (`verified`, branch coverage record, `metrics`, `traces`, or `about`) to the
  canonical repository on a fork pull request. Once the pull request merges, the
  trusted post-merge run on `main` updates persistent records normally.

### Why Gitea projects using CI-hosted secrets require forks

Gitea Actions has no branch-scoped or environment-scoped secrets, so repository
Actions secrets are readable by any same-repo branch. On fork pull requests,
Gitea withholds Actions secrets and holds first-time fork workflow runs until a
maintainer approves them (in the Gitea web interface or via
`POST /api/v1/repos/{owner}/{repo}/actions/runs/{run}/approve`).

Projects hosted on Gitea therefore have two choices for administrative and
publishing credentials:

- **Restrict contributors to fork pull requests** so no unprivileged contributor
  can push branches to the canonical repository while CI-hosted secrets stay
  available on `main`.
- **Keep `FORGE_ADMIN_TOKEN` off CI** and run `fm workflow.configure` from a
  maintainer's workstation.

## Quickstart

1. Declare root owners and at least one required approval in
   `workshop.toml`:

```toml
[owners]
users = ["alice"]
approvals = 1
```

Setting `approvals = 0` keeps a solo-maintainer repository usable without
deadlocking self-approval; `fm security.check` reports it explicitly as
`solo/unprotected mode`.

2. Regenerate `CODEOWNERS` and workflows:

```console
fm sync
```

3. Assert branch protection, stale review dismissal, and protected
   environments on the forge:

```console
fm workflow.configure
```

4. Place each CI credential directly in its protected scope (never at
   repository scope on GitHub):

```console
fm workflow.secret.set FORGE_ADMIN_TOKEN
fm workflow.secret.set FORGE_TOKEN
fm workflow.secret.set PYPI_TOKEN
```

5. Verify both local files and live forge settings:

```console
fm security.check
fm doctor
```
