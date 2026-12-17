# Security

How this monorepo isolates administrative and publishing credentials from
package contributors.

The full reference covering the threat model, privilege boundaries,
cross-forge guarantees, and setup steps lives in the workshop guide:
[Security and secret isolation](packages/workshop/security.md).

## How this repository isolates credentials

`livery` self-hosts `livery-workshop`, so its CI uses the same isolation
model as every consumer repository:

- **Tier 1 (isolated privileged):** `FORGE_ADMIN_TOKEN` (in the protected
  `govern` environment) and publishing credentials such as `PYPI_TOKEN` /
  OIDC or registry `token-env` secrets (in the protected `publish`
  environment, configured as `pypi` in this repository's `workshop.toml`
  for now) run inside isolated `python -I` jobs. Each isolated job creates
  a fresh virtual environment with `uv venv --no-config`, installs its
  locked registry dependencies from a committed hash-pinned requirements
  file under `.workshop-pins/` via
  `uv pip install --no-config --require-hashes --no-deps`, and (in a
  self-hosting workspace) installs only its editable workspace closure
  with `--no-deps --no-index`. Isolated jobs never run `setup.sh`, never
  load `tasks.py`, never fold `.repo.env`, and never install non-closure
  packages under `packages/*/`.
- **Tier 2 (trusted-branch workspace):** `FORGE_TOKEN` (in the protected
  `automation` environment for `scheduled.yml`) is protected from unmerged pull
  requests, not from code merged into `packages/*/`. Any contributor who
  can merge package code can read Tier 2 credentials.
- **Tier 3 (PR-reachable / repo-scoped):** Disallowed. Root `.repo.env`
  maps to non-secret `vars.*` in CI, and `fm security.check` flags any
  repository-level secret on GitHub or PR-wired secret as a failure.

Root `[owners]` in `workshop.toml` guards every workflow file, lockfile,
`/uv.toml`, `/.workshop-governance.toml`, `/.workshop-pins/`, root script,
`.repo.env`, every local `[governance]` extension package, and every
member of every isolated job's transitive workspace dependency closure in
`.github/CODEOWNERS`.

## Contributing from a fork

External contributors fork `liveryhq/livery`, clone the fork as `origin`, add
the canonical repository as `upstream`, and submit with `fm submit`:

```console
git clone https://github.com/<you>/livery.git
cd livery
git remote add upstream https://github.com/liveryhq/livery.git
git fetch upstream
git switch -c feat/my-change upstream/main
fm submit
```

`fm submit` pushes to `origin` (the fork), compares against `upstream/main`,
and opens a cross-repository pull request on `liveryhq/livery` without arming
auto-merge. Fork CI runs `check` and `gate` read-only using 1-day leg artifacts
and enforces floors against `main`'s coverage record without writing state refs
to `liveryhq/livery`.

## Verifying the repository

Run `fm security.check` (or `fm doctor`) to verify `CODEOWNERS` coverage,
workflow isolation, branch protection, protected environments, and secret
placement. Place credentials into their protected environments with
`fm workflow.secret.set <NAME>`.
