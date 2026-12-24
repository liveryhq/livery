# Getting started

Create a working workspace on your machine in five minutes without
touching a remote forge, then connect it to GitHub, Gitea, or GitLab
when you are ready.

## Prerequisites

- Python 3.11 or newer
- `git` on your `PATH`
- `uv` (or install `livery-footman[uv]`, which bundles `uv` beside `fm`)

## 1. Install `fm` and mount the workshop

```sh
uv tool install "livery-footman[uv]"
fm self.add livery-workshop
```

`fm self.add` installs `livery-workshop` into the global runner
environment so `fm new.project` works from any directory. Inside a
workspace, `fm` automatically hands off to the pinned version locked in
that workspace's own `.venv`.

## 2. Create a local workspace

Run `fm new.project` with `--local` to keep everything on your machine:

```sh
fm new.project my-project --local
cd my-project
```

This creates the root `workshop.toml`, writes the rendered project files
and `tasks.py`, resolves `uv.lock` and `toolroom.lock`, installs the
pinned tools, and initialises git. Because `fm new.project` is
idempotent, re-running `fm new.project --resume` inside `my-project`
picks up from where a stopped run left off.

By default, a new workspace lists the stock Python extension set:
`basedpyright`, `changelog`, `coverage`, `mkdocstrings`, `pytest`,
`python`, and `ruff`. Pass `--extensions=python,ruff,pytest` to start
with a smaller set.

## 3. Inspect `workshop.toml`

`workshop.toml` at the repository root is the workspace contract:

```toml
[workspace]
name = "my-project"
description = "My workspace."
namespace = "my_project"
authors = [{ name = "Your Name", email = "you@example.com" }]
copyright-year = "2026"
extensions = [
    "basedpyright",
    "changelog",
    "coverage",
    "mkdocstrings",
    "pytest",
    "python",
    "ruff",
]
```

Every key is validated against the schemas of your listed extensions.
`fm sync` writes those JSON Schemas under `.workshop/schema/` and wires
`.taplo.toml` so your editor completes and checks `workshop.toml` as you
type.

## 4. Add a package and run the gate

Create a package from an installed template and gate the workspace:

```sh
fm new.package.python-library core
fm check
```

`fm new.package.python-library core` creates `packages/core/` with
`pyproject.toml`, source tree, tests, and docs stub (no member
`workshop.toml` is needed until a package-specific override is set).
Run `fm new.package --help` to see every template your listed
extensions offer (for example `cpp-package` once you list `cmake` and
`conan`, or `nanobind-module` once you list `nanobind`).

`fm check` runs every check registered by your extensions in parallel
(format, lint, typecheck, drift, layering, and tests) and records the
proved tree. Run `fm check --fix` to apply automatic rewrites before
re-checking.

## 5. Add or remove an extension

Edit `[workspace] extensions` in `workshop.toml` and run:

```sh
fm sync
```

`fm sync` installs newly listed extension distributions, updates
`uv.lock` and `toolroom.lock`, delivers extension content, and re-renders
configuration and CI files. Run `fm extensions` to inspect every mounted
extension, its tools, and which packages use it.

## 6. Connect a forge

Drop `--local` when creating a repository directly on GitHub, Gitea, or
GitLab:

```sh
fm new.project my-project --forge=github --owner=your-handle
```

Once connected, the daily loop uses the same verbs on every forge:

```sh
fm start "add parser"        # file an issue and open a fresh worktree
fm check                     # run the local gate
fm submit --armed            # gate, push, open PR, and arm auto-merge
```

See [Development patterns](development-patterns.md) for worktrees,
stacked pull requests, and running several changes at once, and
[Reference](reference.md) for the complete specification.
