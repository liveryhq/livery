# livery

The monorepo of the livery ecosystem. Current intent lives in
`notes/`: the workshop plan, judged against the development workflows
note.

## This repository's own facts

- Author identity: Willem Kokke <mail@willem.net>, SSH-signed.
- One tag class beyond releases exists: the annotated `archive/setup`
  tag cut at graduation, freezing the setup history the squash merge
  collapsed.
- A forge quirk without a deterministic reproduction is a debt:
  same-day fault mode or cassette, regression test, and a line in
  `packages/forge/docs/quirks.md`.
- `livery.forge` imports only the standard library at module import
  time; its two declared optional extras (PyNaCl behind
  `livery-forge[github-secrets]` and PyCA `cryptography` behind
  `livery-forge[github-app]`) load lazily inside the capability paths
  that need them. The one module exempt is the dev
  plugin `livery.forge._dev`, which may also import footman: it loads
  only through footman's own `plugin()`. Never create
  `livery/__init__.py`.
- Local development forges (lodges): `fm lodge.up` and
  `fm lodge.create <url_or_path>` (shipped by `livery-lodge`, host-mode
  Gitea by default, `--mode=docker` for Docker Gitea or GitLab,
  `--with-docker` when runners need the host docker socket). Each lodge
  lives under `<footman.data_dir()>/lodge/envs/<name>/` with `lodge.toml`
  metadata, a `0o600` `env` credential file, an enforced
  `<org>/workshop-config` repository, and host-qualified credentials in
  its checkout's `.repo.env.local` (never overwriting `.repo.shared.env`).
  `fm forge.conformance --live` reads lodge records directly via
  `livery.forge.testing.lodge_credentials` without adding a dependency
  from `livery-forge` to `livery-lodge`. The e2e accounts and their
  runbook are `notes/20260831-e2e-accounts-runbook.md`.
- Always invoke bare global `fm` inside a checkout or worktree, and
  `fm -C=<worktree>` when targeting another worktree or directory
  (never `cd <worktree> && fm`, `uv run fm`, or `.venv/bin/fm`).
  `.venv/bin/fm` is an escape hatch only: if bare `fm -C=<worktree>`
  fails to hand off into the target worktree's environment, report
  the exact command and failure details rather than silently working
  around it.
- Rust crates live under `packages/rust/<name>` following the layering
  DAG (`livery-cbor` -> `livery-os` -> `livery-strongroom` ->
  `livery-toolroom` / `livery-footman`), `spec/` ownership migration,
  Kani verification rules, and `uv`/`ruff` allocation and I/O discipline
  in `notes/20261229-rust-architecture-and-performance.md`.
