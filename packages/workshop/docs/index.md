# livery.workshop

The development kit that runs a workspace end to end. Declare what a
repository contains in `workshop.toml`, and the workshop supplies the
gate, pinned tools, CI workflows, release pipeline, documentation site,
and coding-agent guidance as a footman plugin.

Updates arrive through a package bump and `fm sync`, never by copying
workflow files across repositories. The repository keeps its own name,
its own packages, and its own files.

## What a workspace gets

- **One gate locally and in CI:** `fm check` runs every check your
  listed extensions register in parallel. On your machine it checks only
  what changed since the nearest proved tree; CI runs the same command
  on Linux, macOS, and Windows.
- **Pinned tools:** `toolroom.lock` pins every CLI tool by version and
  digest across all six host targets, installed once per machine.
- **Composable extensions:** list only what the workspace uses in
  `workshop.toml` (`python`, `cpp`, `cmake`, `conan`, `nanobind`,
  `ruff`, `pytest`, `basedpyright`, `mypy`, `pyrefly`, `ty`, `coverage`,
  `docs`, `mkdocstrings`, `changelog`, `agents`, `lfs`). An unlisted
  extension is never imported and adds zero cost.
- **Every forge:** the same verbs (`fm start`, `fm check`,
  `fm submit --armed`, `fm ci.status`, `fm workflow.release`) run on
  GitHub, Gitea, and GitLab through
  [livery-forge](https://pypi.org/project/livery-forge/).
- **Built for people and coding agents equally:** every built-in
  workflow verb is safe to run twice, refusals state what failed and
  print the next command, and nothing on the merge path waits on a
  person.

## Try it in 5 minutes

Install the runner and add the workshop beside it, then create a local
workspace that touches no remote forge:

```sh
uv tool install "livery-footman[uv]"
fm self.add livery-workshop
fm new.project my-project --local
cd my-project
fm new.package.python-library core
fm check
```

See [Getting started](getting-started.md) for the full walkthrough, what
`workshop.toml` looks like, and how to connect a forge.

## Where to read next

- [Getting started](getting-started.md): create a workspace, add a
  package, pick extensions, and run the gate.
- [Development patterns](development-patterns.md): worktrees, stacked
  branches, `fm submit --armed`, and driving several changes at once.
- [Releases](releases.md): the release train, isolated build proofs, and
  verification.
- [CI profiles](ci-profiles.md): timing traces and shard balancing.
- [Security](security.md): credential isolation, `CODEOWNERS`
  boundaries, and `fm security.check`.
- [Reference](reference.md): the extension model, lifecycle phases,
  queries, templates, tool locks, task verbs, and state store.
