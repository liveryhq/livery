# livery

Typed Python tasks, typed CLI tool handles with pinned binaries, and a
composable workspace devkit. Start with one package and stop there, or
adopt the full stack.

## Start where you need

| Package | Distribution | Status | What it does |
| --- | --- | --- | --- |
| [`packages/footman`](packages/footman/) | `livery-footman` | Beta | Typed Python task runner with 20 ms cached-manifest shell completion, default parallelism, and zero runtime dependencies |
| [`packages/toolroom`](packages/toolroom/) | `livery-toolroom` | Alpha | Typed Python handles for CLI tools generated from `--help`, with mechanical flag translation and zero runtime dependencies |
| [`packages/toolroom-env`](packages/toolroom-env/) | `livery-toolroom-env` | Alpha | Pinned binary tool store over content-addressed storage, verified by SHA-256 and shared across checkouts |
| [`packages/workshop`](packages/workshop/) | `livery-workshop` | Pre-Alpha | Composable repo devkit: one `fm check` gate, pinned tools, CI, releases, docs, and coding-agent workflow across forges |

### Foundations

Each lower package works on its own and imports only what sits beneath
it:

| Package | Distribution | What it does |
| --- | --- | --- |
| [`packages/forge`](packages/forge/) | `livery-forge` | One stdlib-only interface to GitHub, Gitea, and GitLab with capability probing and a verified fake |
| [`packages/strongroom`](packages/strongroom/) | `livery-strongroom` | Stdlib-only content-addressed storage with a language-neutral specification and golden vectors |
| [`packages/git`](packages/git/) | `livery-git` | Repository-root-relative git access routed through the pinned tool store |
| [`packages/toolroom-registry`](packages/toolroom-registry/) | `livery-toolroom-registry` | Tool records, stub generation, and scheduled surface refreshes for toolroom |
| [`packages/extensions/`](packages/extensions/) | `livery-extensions-*` | Opt-in workshop extensions for Python, C++, CMake, Conan, nanobind, linters, type checkers, coverage, docs, and agents |

Read [docs/ethos.md](docs/ethos.md) for the design principles behind
these packages.

## Working in this repository

A fresh machine enters with `source setup.sh`, which installs the pinned
`uv`, syncs the virtual environment against `uv.lock`, and leaves bare
`fm` working.

The gate is `fm check`: format, lint, four type checkers, drift,
layering, and tests in parallel. CI runs the same command on Linux,
macOS, and Windows. The working record lives in [notes/](notes/).
