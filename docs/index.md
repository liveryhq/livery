# livery

Typed Python tasks, typed CLI tool handles with pinned binaries, and a
composable workspace devkit. Each layer works standalone, so you can
take one package or adopt the whole stack.

## Start here

| Component | What it does | Entry points |
| --- | --- | --- |
| [footman](packages/footman/index.md) | Typed Python task runner with 20 ms cached-manifest shell completion, default parallelism, and zero runtime dependencies | [Getting started](packages/footman/getting-started.md) · [Browser playground](packages/footman/playground.md) · [Comparison](packages/footman/comparison.md) |
| [tools](packages/tools/index.md) | Typed Python handles for CLI programs with mechanical flag translation and zero runtime dependencies | [Using the tools](packages/tools/usage.md) · [Browser playground](packages/tools/playground.md) |
| [toolroom](packages/toolroom/index.md) | SHA-256 pinned binary tool store over content-addressed storage, with the `toolroom` CLI and stub generators | [Index](packages/toolroom/index.md) |
| [workshop](packages/workshop/index.md) | Composable repo devkit: one `fm check` gate, pinned tools, CI across forges, releases, docs, and coding-agent workflow | [Getting started](packages/workshop/getting-started.md) · [Development patterns](packages/workshop/development-patterns.md) · [Reference](packages/workshop/reference.md) |

## Foundations

Lower layers carry zero third-party runtime dependencies where possible
and know nothing about the packages above them:

- [forge](packages/forge/index.md): one stdlib-only interface to GitHub,
  Gitea, and GitLab.
- [strongroom](packages/strongroom/index.md): stdlib-only
  content-addressed storage with golden vectors.
- [git](packages/git/index.md): repository-root-relative git calls
  through the pinned tool store.
- [toolroom-registry](packages/toolroom-registry/index.md): tool records, stub
  generation, and scheduled surface refreshes.

## Values and security

- [Ethos](ethos.md): the principles that govern livery's design
  decisions.
- [Security](security.md): credential isolation, `CODEOWNERS`
  boundaries, and `fm security.check`.

## Developing this repository

Layout: one package per `packages/<name>/`, discovered by its
`workshop.toml`. Dependencies point only downward, enforced by the
workspace contracts test.

The gate is `fm check`: format, lint, typecheck, drift, layering, and
tests in parallel. CI runs the same command. Nothing on the merge path
waits on a person.
