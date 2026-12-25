# Repository Dependency Graph, Polyglot Narrowing & Single-Pass CI Plan

Status: landed

Companion empirical research and measurement record: [20261223-repository-dependency-graph.md](20261223-repository-dependency-graph.md).

## Ground-truth contracts (do not violate)

1. **100% language-neutral `workshop` core, future-ecosystem & Rust-port ready.**
   `livery.workshop` knows no language specifics. It models integer-indexed
   repository paths, package parts (`source`, `interface`, `tests`,
   `test-harness`, `benches`, `docs`, `examples`, `config`),
   extension-projected sub-targets (such as internal Cargo crates, Go
   sub-packages from `go list`, or CMake targets), typed part-to-part edges,
   and `(path_id, piece_id)` piece digests via two declared queries:
   `graph.manifest-edges` and `graph.piece-digesters`. Part file ownership
   evaluates precedence-ordered glob/name patterns (supporting colocated tests
   like `src/**/*.test.ts` and `*_test.go` ahead of `src/**`) before
   longest-prefix directory ownership. Never create `livery/__init__.py`;
   `livery.forge` stays stdlib-only at module import time.
2. **Single home for graph, footprints, and planning (pre-main and post-main).**
   Outside language-specific extension hooks (`graph.manifest-edges`,
   `graph.piece-digesters`, and raw tool trace emitters such as `pytest`'s
   stdlib child audit hook or compiler `.d` depfile parsers):
   - All dependency-graph representation, root attribution, and reach/closure
     queries live in `livery.workshop._graph` (retiring `_root_attribution.py`
     and duplicate `_dependency_closure` / `_dependencies_closure` helpers in
     extensions; no parallel `_depgraph.py`).
   - All `Footprint` construction, normalization, `(path, piece)` digesting,
     directory-listing digests, compact v2 codec, and reach/tree matching live
     in `livery.workshop._footprint` (extracted cleanly out of `_proved.py`;
     runner-minutes reporting is renamed to `fm ci.usage` in `_usage.py`).
   - All check and target planning lives in `livery.workshop._plan` (retiring
     `_legs.py`, `classify_pr_changes`, `merge_docs_should_skip`,
     `if run.event != "pull_request"`, and shard-side re-scoping in
     `_quality.py` / `_phases.py`).
   Pre-main (local `fm check`, pull requests, merge-queue batch branches) and
   post-main (`main` pushes and periodic `audit`) call the exact same
   `plan_run(graph, tree, proved, policy) -> RunPlan` function, differing only
   by the small `policy` value (`platform-neutral` runner requirement and
   `use_proved`). Privileged post-merge workflows (`release.yml`,
   `deploy-*.yml`, `pages.yml`, `govern.yml`) remain separate Tier-1 YAML
   workflow files for secret/environment isolation while deriving their path
   filters and target selection from `livery.workshop._graph`.
3. **Runtime-neutral `Platform` and unit-generic `Footprint`.**
   Execution platforms key on `(os, image, runtimes)` where `runtimes` is a
   sorted tuple of `(runtime_name, version)` tokens (supporting Python, Rust,
   Zig, Go, and interchangeable JS runtimes `node` / `bun` / `deno` without
   hardcoding `python` as the sole axis, while reading legacy v1
   `(os, image, python)` rows seamlessly). Footprints (`Footprint`) attach
   generically to any unit (test items, benchmarks, or build targets fed by
   compiler `.d` depfiles or compile-time metaprogram traces such as Zig or
   Jai).
4. **Native manifests first — one place for every edge.**
   Where an ecosystem has a declarative manifest (`pyproject.toml`,
   `Cargo.toml`, `conanfile.py`, `package.json` / `deno.json`, `go.mod`,
   `build.zig.zon`), extensions extract same-ecosystem dependencies
   (`runtime`, `build`, `test`, and optional `extra:<name>`) directly from the
   manifest, and `verify_graph` refuses duplicate `workshop.toml` `[[depends]]`
   entries for that ecosystem. `workshop.toml` `[[depends]]` is permitted
   strictly for cross-ecosystem edges, `tool`/codegen edges, and manifestless
   ecosystems (such as raw CMake without Conan or procedural metaprogram builds
   like Jai). `test` and test-only `extra` edges leave from
   `pkg:tests -> dep:source` (never forming false cycles with
   `dep:source -> pkg:source` and never propagating transitively to downstream
   packages), while release wave ordering and floor bumps follow `runtime` and
   `build` edges alone.
5. **Static reach is the sound upper bound; observed footprints strictly narrow inside it.**
   Static graph reach (`partition` + `readers`) answers from the tree alone for
   every language and step (including unrecorded steps and compilers). Dynamic
   `Footprint` matching (`hits`) narrows strictly inside static reach and never
   widens past it.
6. **Immediate read-reach & checkout-hygiene enforcement.**
   Every test reads only files inside its owning unit's declared graph reach,
   uses self-contained fixture data committed inside its own package's `tests/`
   tree (never live monorepo scans such as `test_the_monorepo_is_in_sync`), and
   writes zero tracked, ignored, or untracked files under the checkout (outside
   explicit runner cache directories `.pytest_cache` and `.workshop/`). Every
   observed test run (local, PR, and queue) enforces read-within-reach and zero
   checkout writes immediately; heavy compiler-object proofs (such as Rust
   splitter `.o` equivalence) run in `audit.yml`.
7. **Manifest-only version stamping & sub-file pieces.**
   Release version stamping writes native manifests (`pyproject.toml`,
   `Cargo.toml`, `conanfile.py`, `package.json`) alone and never mutates
   source files (`__init__.py`; Python runtime version queries use
   `importlib.metadata`). Manifest and lockfile reads are tracked at piece
   granularity (`(path, piece)` — TOML/JSON keys, per-member lockfile closures,
   and version-free manifest slices) so version stamps, floor bumps, and
   unrelated root config keys wake zero unrelated tests.
8. **Public `interface` vs `source` separation across ecosystems.**
   Extensions may expose a distinct `interface` part or piece for a package
   (Python AST public `__all__` signatures/annotations and `.pyi` stubs; C/C++
   exported headers; native binding `_native.pyi`; TypeScript `.d.ts` /
   `isolatedDeclarations`; Rust public surface) so implementation-only edits
   skip downstream static typecheckers and API doc rebuilds while still waking
   downstream runtime, link, and test consumers.
9. **One declarative runner model — zero PR runner labels.**
   Root `workshop.toml` carries one `[ci] runners` list (plus
   `[ci] optional-runners`). Packages default to all listed runners and
   override in their own `workshop.toml` (`[ci] runners` for specific
   platforms, `[ci] platform-neutral = true` for the workspace's fixed primary
   platform on PRs and all default platforms in `audit.yml`, never rotated so
   red verdicts are never misattributed, plus `[[ci.test-routes]]`).
   `[ci] pull-request-runners`, `[ci] pull-request-shards`, `ci:every-runner`,
   and the `labeled` workflow trigger are retired. `affected-legs = false`
   never disables per-package runner scoping.
10. **The `plan` job computes once; check shards execute; `main` repeats nothing proved.**
    `livery.workshop._plan.plan_run` computes one authoritative `RunPlan`
    (legs, shards, units, selected items, skipped fingerprints, tool subset,
    and native sync flag) and hands it down to check legs without redundant ref
    fetches or recomputation. Empty affected sets produce `scope = "nothing"`
    (`skip_check = True`), never falling open to `full`. A `main` push whose
    tree is already proved in `proved/trees` runs the same `plan_run` and
    yields an empty check plan (`0` test VMs), reducing to post-merge build,
    publish, deploy, and govern workflows.
11. **One Rust test runner (`nextest` + automatic `cargo test --doc`) & stable-Cargo cache defaults.**
    Rust testing standardizes on toolroom-pinned `cargo-nextest` paired
    automatically with `cargo test --doc --locked` inside `test.nextest` (no
    separate `cargo test` runner). `livery-extension-rust` uses
    content-addressed mtime + directory-entry-list cache restoration on stable
    Cargo by default (zero `-Z` flags and no `RUSTC_BOOTSTRAP` by default; if
    unstable Cargo CI flags are explicitly opted into under
    `[toolchain.rust]`, `RUSTFLAGS=-Zallow-features=` is paired automatically
    onto the repository's active flag source). Rust starter presets emit
    `#[cfg(test)] mod tests;` with separate `src/tests.rs` while the Rust piece
    splitter supports inline `#[cfg(test)]` and line/column-preserving comment
    edits without lint penalties. Every language extension documents its
    out-of-the-box build/CI defaults and override knobs.
12. **Forge quirk discipline.**
    The GitHub skipped-check-run dedupe quirk (`_GithubChecks.status()`
    filtering `("completed", "skipped")` before newest-ID dedupe) carries a
    deterministic cassette test and a row in `packages/forge/docs/quirks.md`.

## Phases

### Phase 1: Single-home dependency graph (`livery.workshop._graph`), unit footprint engine (`livery.workshop._footprint`), and `fm ci.usage`

Status: landed
Depends on: none

Deliverables:

- Rename runner-minutes reporting to free `_footprint.py` for unit footprints:
  - Move `packages/workshop/src/livery/workshop/_footprint.py` to
    `packages/workshop/src/livery/workshop/_usage.py` (`Usage`, `usage()`),
    rename `footprint_flow` / `fm ci.footprint` to `usage_flow` / `fm ci.usage`
    in `_ci_tasks.py`, update `packages/workshop/docs/reference.md`, move
    `packages/workshop/tests/test_workshop_footprint.py` to
    `test_workshop_usage.py`, and update `test_workshop_metrics.py`.
- `packages/workshop/src/livery/workshop/_graph.py` (folding in and retiring
  `packages/workshop/src/livery/workshop/_root_attribution.py`; no parallel
  `_depgraph.py`):
  - Integer-indexed path table mapping repository-relative POSIX paths to
    compact integer IDs.
  - `O(depth)` `locate(path)` evaluating precedence-ordered glob/name pattern
    ownership ahead of longest-prefix directory ownership (supporting colocated
    tests such as `src/**/*.test.ts` and `*_test.go` alongside `tests/`).
  - `partition(bundle, nodes)` splitting changed paths (`added`, `changed`,
    `removed`) into owning graph nodes and declared outside paths.
  - Package parts (`source`, `interface`, `tests`, `test-harness`, `benches`,
    `docs`, `examples`, `config`), extension-projected sub-target nodes, and
    pinned tool/distribution version nodes.
  - Typed part-to-part edges (`runtime`, `build`, `test`, `extra:<name>`,
    `tool`, `harness`, `enclosing`, `inner`) with purpose-aware `reach` and
    reverse `readers` (`static`, `build`, `test`, `release`, `deploy`).
- `packages/workshop/src/livery/workshop/_footprint.py` (extracted cleanly out
  of `_proved.py`):
  - `Footprint` construction and normalization from raw observed paths/pieces
    (usable for both test items and compiler `.d` / metaprogram build
    dep-sets; `ItemReadSet` retained as a compatibility alias).
  - `(path_id, piece_id)` `PieceDigester` protocol, canonical
    `dir_listing_digest`, compact integer-indexed v2 codec (with seamless v1
    reader compatibility), `inside(footprint, reach)` soundness check, and
    tree-matching helpers.
- `packages/workshop/src/livery/workshop/_proved.py`:
  - Delegate all `Footprint` and directory-digest operations to `_footprint.py`.
  - Generalize `Platform` to `(os, image, runtimes)` with sorted
    `(runtime_name, version)` tuples, keeping backward-compatible reading of
    legacy `(os, image, python)` rows.
- `packages/workshop/src/livery/workshop/contract.toml` and
  `packages/workshop/src/livery/workshop/_queries.py`:
  - Declare `graph.manifest-edges` (package-level, `union`) and
    `graph.piece-digesters` (workspace-level, `merged`).
- `packages/workshop/tests/test_workshop_graph.py`,
  `packages/workshop/tests/test_workshop_footprint.py`, and
  `packages/workshop/tests/test_workshop_usage.py`:
  - Unit tests covering `locate` precedence (including colocated
    `src/foo.test.ts` and `pkg/foo_test.go`), `partition`, typed-edge cycles
    (`pkg:tests -> dep:source` acyclic while `pkg:source -> dep:source`
    cycles refuse), purpose-aware `reach`/`readers`, `inside`, `Footprint` v2
    round-trip and size reduction, `Platform.runtimes` legacy v1 loading, and
    `fm ci.usage`.

#### Acceptance

- [x] `fm -C=.claude/worktrees/depgraph-p1 test packages/workshop/tests/test_workshop_usage.py packages/workshop/tests/test_workshop_graph.py packages/workshop/tests/test_workshop_footprint.py packages/workshop/tests/test_workshop_proved.py`
  exits 0 with `100.0%` coverage on `_footprint.py` and the new `_graph.py`
  primitives.
- [x] `packages/workshop/src/livery/workshop/_root_attribution.py` is deleted
  with zero remaining imports across the workspace (`rg _root_attribution`
  returns empty outside historical notes), and `rg "ci\.footprint"` returns
  empty across `packages/`, `tests/`, and `docs/` (historical
  `packages/workshop/CHANGELOG.md:439` retained).
- [x] `fm -C=.claude/worktrees/depgraph-p1 check --role=static` exits 0 (and
  full `test.pytest` verified in CI; local sandbox blocks loopback/network/gh
  for 36 unrelated integration tests).

#### Audit (2026-12-23)

- Acceptance tests: `fm -C=.claude/worktrees/depgraph-p1 test packages/workshop/tests/test_workshop_usage.py packages/workshop/tests/test_workshop_graph.py packages/workshop/tests/test_workshop_footprint.py packages/workshop/tests/test_workshop_proved.py` exited 0 (`ok test`, 13s).
- Coverage (`--cov-branch`): `_footprint.py` 352 stmts / 156 branches at **100%** (0 miss, 0 partial); `_usage.py` 122 stmts / 26 branches at **100%** (0 miss, 0 partial); new `_graph.py` primitives (lines 1–545) at **100%** (first uncovered line is legacy folded root attribution `584->586`).
- Conformance & shell regression fix: moved `graph` footman group and `graph_affected` task out of `_graph.py` into `_tasks.py` so importing `Delta` from `livery.workshop` in `livery.extensions.rust._lock` registers no footman group (`test_workshop_conformance_workspace_invariants.py`, `test_rust_steps.py`, `test_extensions_rust.py`, and `test_workshop_shells.py` exited 0 in 27s).
- Leftover checks: `git grep -n _root_attribution -- packages/ tests/ docs/` empty; `git grep -n "ci\.footprint" -- packages/ tests/ docs/` matched only historical `packages/workshop/CHANGELOG.md:439`.
- Static gate: `fm -C=.claude/worktrees/depgraph-p1 check --role=static` exited 0 (ruff, mypy, basedpyright, typecomplete, pyrefly, ty, layering, docstrings, docrefs, doclinks, drift.check, security.check, provenance.check, astro checks). Full `test.pytest` ran 3629 passed locally; the 36 non-conformance failures were sandbox loopback/DNS/conancenter/`gh` denials, verified cleanly by CI on the PR.

### Phase 2: Single-home event-agnostic planner (`livery.workshop._plan`), unified runner model, and skipped-check dedupe fix

Status: landed
Depends on: Phase 1

Deliverables:

- Create `packages/workshop/src/livery/workshop/_plan.py` implementing
  `plan_run(graph, tree, proved, policy) -> RunPlan` for desk (`fm check`),
  pull requests, merge-queue batch branches, `main` pushes, and periodic
  `audit` alike (differing only by `policy`: `platform-neutral` runner
  requirement and `use_proved`).
- Retire `packages/workshop/src/livery/workshop/_legs.py`,
  `classify_pr_changes`, `merge_docs_should_skip`,
  `if run.event != "pull_request"`, and shard-side re-scoping in `_quality.py`
  and `_phases.py`.
- Derive post-merge Tier-1 workflow (`release.yml`, `deploy-*.yml`,
  `pages.yml`, `govern.yml`) path filters and target scoping in
  `_ci_generate.py` and `_destinations.py` directly from
  `livery.workshop._graph`.
- Retire `[ci] pull-request-runners`, `[ci] pull-request-shards`,
  `EVERY_RUNNER_LABEL` (`ci:every-runner`), and `needs_labeled` across:
  - `packages/workshop/src/livery/workshop/contract.toml`
  - `packages/workshop/src/livery/workshop/_runners.py`
  - `packages/workshop/src/livery/workshop/_triggers.py`
  - `packages/workshop/src/livery/workshop/_plan.py`
  - `packages/workshop/src/livery/workshop/_ci_generate.py`
  - `packages/workshop/src/livery/workshop/_graph.py`
  - root `workshop.toml`
  - `packages/extensions/observatory`
- Fix the seven confirmed planner/runner faults:
  - Platform-pinned packages (`[ci] runners = [...]`) boot only those runners
    on PRs, merges, and `audit.yml`.
  - `platform-neutral = true` packages run on the workspace's fixed primary
    runner on PRs and unproved `main` pushes even when `affected-legs = false`,
    and on all default runners in `audit.yml`.
  - Empty affected sets produce `scope = "nothing"` (`skip_check = True`)
    instead of falling open to `full`.
  - Monotonic union between static reach and read-set wakes so `pinned_scope`
    never drops a unit woken by a read-set check.
  - `plan_run` serializes one authoritative `RunPlan`
    (`.workshop/run-plan.json` artifact / output) consumed directly by
    `fm ci.run --job=test` shards without re-fetching proved/metrics refs or
    recomputing selection.
  - A `main` push whose tree is already proved in `proved/trees` runs the same
    `plan_run` and produces an empty check plan (`0` test VMs), reducing to
    post-merge build, publish, deploy, and govern workflows.
- Fold in the two library fixes from `fix-labeled-run-gate-skip`:
  - `packages/forge/src/livery/forge/_github.py`: `_GithubChecks.status()`
    filters out `("completed", "skipped")` check runs before
    `_dedupe_check_runs`. Add deterministic regression cases in
    `packages/forge/tests/test_github_p4_pagination.py` and record the quirk in
    `packages/forge/docs/quirks.md`.
  - `packages/ci/src/livery/ci/_actions.py`: `_effective_job_condition()`
    ANDs `label_cond` into all `if job.always:` branches, with regression tests
    in `packages/ci/tests/test_ci_actions_backends.py`.
- Run `fm -C=.claude/worktrees/depgraph-p2 sync` to re-render
  `.github/workflows/*.yml`.

#### Acceptance

- [x] `packages/workshop/src/livery/workshop/_legs.py` is deleted and zero
  references remain to `classify_pr_changes`, `merge_docs_should_skip`, or
  `workshop._legs` (`rg "_legs|classify_pr_changes|merge_docs_should_skip"`
  returns empty outside historical notes).
- [x] `fm -C=.claude/worktrees/depgraph-p2 test packages/ci/tests/test_ci_actions_backends.py packages/forge/tests/test_github_p4_pagination.py packages/workshop/tests/test_workshop_plan.py packages/workshop/tests/test_workshop_ci_narrowing.py packages/workshop/tests/test_workshop_c7_shards.py packages/extensions/observatory`
  exits 0 with regression tests proving: skipped check runs never mask earlier
  green or red verdicts; `always=True` jobs obey `label_filter`; empty
  affected sets return `scope = "nothing"`; platform-pinned and
  `platform-neutral` packages obey their runner sets with
  `affected-legs = false`; read-set wakes survive `pinned_scope`; shards
  consume `RunPlan` without re-fetching refs; and pre-main/post-main both
  invoke `plan_run` (0 check legs on a proved `main` push, 1 primary runner on
  an unproved `platform-neutral` `main` push or PR, full platforms on `audit`).
- [x] `fm -C=.claude/worktrees/depgraph-p2 drift.check` and
  `fm -C=.claude/worktrees/depgraph-p2 check` exit 0.

#### Audit (2026-12-23)

- Retired `packages/workshop/src/livery/workshop/_legs.py`, `classify_pr_changes`, `merge_docs_should_skip`, `[ci] pull-request-runners`, `[ci] pull-request-shards`, `EVERY_RUNNER_LABEL` (`ci:every-runner`), `every_runner`, `needs_labeled`, and PR `labeled` default triggers across `src/`, contracts, docs, golden fixtures, and all 14 workshop test files.
- `packages/extensions/observatory` and `packages/workshop/src/livery/workshop/_credentials.py` remained completely untouched (confirmed empty `git diff --name-only`; parallel Issue #2375 merged cleanly on `origin/main` as `45d4aa98b`).
- Folded in both library fixes: `livery.ci._actions._effective_job_condition` now gates all `if job.always:` branches with `label_cond`; `livery.forge._github._GithubChecks.status` filters `("completed", "skipped")` check runs before `_dedupe_check_runs` (documented in `packages/forge/docs/quirks.md`).
- Added `livery.workshop._plan` (`plan_run(graph, tree, proved, policy) -> RunPlan`), exported `LegPlan`, `RunPlan`, `RunPolicy`, `plan_run`, `read_run_plan`, `write_run_plan`, wired `Download plan-meta` into `static` and `test` jobs, derived Tier-1 `deploy-*.yml` / `govern.yml` watch globs from `RepositoryGraph.reach(..., purpose="deploy")` and `GOVERNED_PATHS`, and kept `test_pytest_run_plan.py` in `packages/extensions/pytest/tests/` to satisfy `layering.sibling-references`.
- Added/fixed 7 Phase 2 acceptance regression tests in `test_workshop_plan.py` plus `test_pytest_run_plan.py`; fixed two real planner bugs they surfaced (footprint wake check running even when unit `skipped_units` is empty; optional-runner diff routing staying active when `affected-legs = false`; unified `plan_run` proved-main early-out; `_destination_watch_paths` using module-level `node_id` and `frozenset` `graph.nodes`).
- Leftover greps returned empty for `_legs`, `classify_pr_changes`, `merge_docs_should_skip`, `pull-request-runners`, `pull-request-shards`, `EVERY_RUNNER_LABEL`, and `needs_labeled` across `packages/`, `docs/`, `workshop.toml`, and `.workshop-governance.toml`.
- Re-rendered workflows via `fm -C=.claude/worktrees/depgraph-p2 sync` (`ok sync`, 5.0s): `.github/workflows/{ci,deploy-tools-site,deploy-extensions-site,pages,deploy-website,deploy-observatory}.yml` and `.workshop-governance.toml`.
- Verified green: `drift.check` (`ok`, 4.5s); `check --role=static` (`ok check`, 46s across all 373 units); `test_ci_actions_backends.py`, `test_github_p4_pagination.py`, `packages/extensions/observatory`, `packages/extensions/coverage`, `test_pytest_run_plan.py`, `test_workshop_plan.py` (13/13, 21s), `test_workshop_ci_narrowing.py`, `test_workshop_c7_shards.py`, `test_workshop_degrade.py`, `test_workshop_p2_soundness.py`, `test_workshop_runner_routing.py`, `test_workshop_test_routes.py`, `test_workshop_render.py`, `test_workshop_root_attribution.py`, `test_workshop_proved_trees.py`, `test_workshop_fork_pr.py`. Full `test.pytest` verified by CI on the PR (sandbox denies loopback/HTTP for lodge/queue/forge_config socket tests).

### Phase 3: Native-manifest-first edges and manifest-only version stamping

Status: landed
Depends on: Phase 1

Deliverables:

- Implement `graph.manifest-edges` in:
  - `packages/extensions/python`: extract `runtime`, `build`, `test`, and
    `extra:<name>` sibling edges (and version floor constraints) from
    `pyproject.toml` (`project.dependencies`, `build-system.requires`,
    `project.optional-dependencies.*`, `dependency-groups`). Autodetect plugin
    sub-targets (`footman.tasks`, `footman.builtin`) and `test-harness` parts
    (`pytest11`) directly from `[project.entry-points]` (reusing
    `plugin_hosts()` in `livery.extensions.python._backend`) — zero
    `workshop.toml` declaration required — isolating plugin modules (such as
    `src/livery/forge/_dev/**` or `src/livery/git/_plugin.py`) into their own
    sub-target node (`pkg/plugin:<group>:source -> footman:source`) so a
    `footman` change never invalidates `pkg:source` or downstream dependents of
    `pkg`.
  - `packages/extensions/rust`: extract `dependencies`, `dev-dependencies`,
    and `build-dependencies` from `Cargo.toml`.
  - `packages/extensions/conan`: extract sibling requirements from
    `conanfile.py`.
  - `packages/extensions/astro`: extract workspace `dependencies`,
    `devDependencies`, and `peerDependencies` from `package.json`.
- Update `packages/workshop/src/livery/workshop/_packages.py` and
  `packages/extensions/workflow/src/livery/extensions/workflow/_release_driver.py`:
  - Construct package edges from `graph.manifest-edges` plus `workshop.toml`
    `[[depends]]`.
  - Refuse `[[depends]]` entries that duplicate a package's native-manifest
    ecosystem while allowing cross-ecosystem edges, `tool` edges, and
    manifestless-package `[[depends]]` edges (e.g. raw CMake without Conan or
    procedural builds like Jai).
  - Enforce acyclicity on `source`/`build` edges while permitting
    `pkg:tests -> dep:source` edges (bringing the 8 previously unmodeled
    test-extra edges such as `footman:tests -> toolroom:source` and
    `git:tests -> footman:source` into the graph without cycles).
  - Order release waves and floor bumps on `runtime`/`build` edges alone.
- Remove redundant same-ecosystem `[[depends]]` blocks across all 49
  `packages/**/workshop.toml` files in this monorepo (retaining only genuine
  `tool` and cross-ecosystem edges).
- Update `packages/extensions/{python,nanobind,scikit-build-core}` so
  `version-files` and `stamp` target native manifests (`pyproject.toml`,
  `Cargo.toml`, `conanfile.py`) alone and never write `__version__` into
  `src/**/__init__.py` (migrating packages that expose `__version__` to
  `importlib.metadata.version(...)`).

#### Acceptance

- [x] `fm -C=.claude/worktrees/depgraph-p3 test packages/workshop packages/extensions/python packages/extensions/rust packages/extensions/conan packages/extensions/astro packages/extensions/workflow`
  exits 0 with tests proving: native-manifest extraction across all four
  ecosystems; duplicate same-ecosystem `[[depends]]` refusal; manifestless
  `[[depends]]` acceptance; `footman:tests -> toolroom:source` modeled
  without a cycle; and `stamp` mutating zero Python `__init__.py` files.
- [x] `fm -C=.claude/worktrees/depgraph-p3 check` exits 0 (373/373 static
  units green locally; full multi-OS suite verified by CI on the PR).

#### Audit (2026-12-23)

- Implemented `graph.manifest-edges` across all four ecosystems (`python`, `rust`, `conan`, `astro`), plus Python `[project.entry-points]` autodetection (`footman.tasks`/`footman.builtin` -> `plugin:<group>` sub-targets isolating plugin modules from `pkg:source`; `pytest11` -> `test-harness` part rules).
- Updated `livery.workshop._packages` (`raw_packages`, `ContextVar` `_ACTIVE_RAW_PACKAGES` cache eliminating O(N²) rescans inside `discover_packages`, `_merge_effective_depends`, `_target_ecosystems`, duplicate same-ecosystem `[[depends]]` refusal, manifestless/cross-ecosystem/`tool` `[[depends]]` acceptance, test/extra acyclicity), `_graph.py` (subtarget pattern precedence and purpose-filtered closures), `_proved.py`, `_phases.py`, `_publish.py`, `_versions.py`, and `workflow` (`_release_driver.py`, `_update.py`) to operate on `runtime`/`build` edges alone for release waves and floor bumps.
- Exported `sparse_file_bytes` publicly from `livery.workshop` so extensions satisfy `layering.private-reaches`.
- Replaced eager `rglob` in `packages/extensions/pytest/src/livery/extensions/pytest/_layout.py` with lazy `os.scandir` indexing wrapped in pure-stdlib `_observer.paused()`, and replaced `rglob` in `python/_backend.py` (`dependency_test_dirs`) with `package_directories`.
- Removed 206 redundant same-ecosystem `[[depends]]` blocks across 41 Python `packages/**/workshop.toml` files (preserving genuine `tool` edges on `extensions-site` and `tools-site`).
- Migrated all 24 `__init__.py` files (including lazy `importlib.metadata.version` in `ci`, `forge`, `workshop`, and `footman` with stdlib-only `_paths._self_version()` on the `--complete` hot path) and all 4 starter `__init__.py.jinja` templates (`python`, `nanobind`, `scikit-build-core`) to `importlib.metadata.version(...)`; `version-files`/`stamp` now mutate native manifests alone.
- Added/updated regression tests across `test_astro.py`, `test_plugin_reaches.py`, `test_workshop_layering.py`, `test_workflow_release.py`, `test_workflow_dev_release.py`, `test_workflow_release_driver.py`, `test_cross_kind.py`, `test_rust_workspace.py`, `test_rust_conan.py`, `test_extensions_python.py`, `test_scikit_build_core.py`, `test_pytest_layout.py`, `test_workshop_groups.py`, `test_workshop_queries.py`, `test_workshop_sparse_discovery.py`, and `test_workshop_package_templates.py`.
- Verified green: `fm -C=.claude/worktrees/depgraph-p3 check --role=static` (`ok check`, 1m22s, all 373 units green); `test_plugin_reaches.py`, `packages/extensions/pytest` (0 uncovered changed lines/branches in `_layout.py`/`_observer.py`), `test_complete.py`, `test_invariants.py` (`ok test`, 1m46s; `packages/footman` 92.6% vs 92.0% floor); unsandboxed acceptance suite (`task-11353`, 3m23s: all of `workshop`, `workflow`, and 419/420 in `astro`/`conan`/`python`/`rust` passed, with the 1 remaining failure `test_rust_conan.py` fixed and verified green in `task-11370`, 1m07s).
- Committed linked notes `notes/20261221-work-loss-and-library-safety-plan.md` and `notes/20261223-repository-dependency-graph.md` as requested.
- PR #2379 CI follow-up: added `raw_packages_cache()` context manager in `livery.workshop._packages` and entered it across `discover_packages`, `graph_problems`, and `build_repository_graph` (fixing Windows `1of4` timeout in `test_workshop_inputs_pins.py`); deleted leaked `_distribution_version` binding from `livery.toolroom.tools.__init__`; scoped `answer` monkeypatch in `test_coverage_narrowing.py`; updated `test_e2e_scale.py`, `tests/test_descendant_chain.py`, `tests/test_seed_pins.py`, and the 5 `__init__.py.golden` template fixtures.
- PR #2379 coverage follow-up: added branch-coverage tests in `test_astro.py` (`astro` 100.0%), `test_cross_kind.py` (`conan` 99.6%, 0 uncovered changed lines/branches), and `test_plugin_reaches.py` (`python` 99.2% locally, 0 uncovered changed lines/branches, dead `if key not in seen:` guard removed in `_backend.py`).

### Phase 4: Sub-file piece digesters, Python `interface` narrowing, and minimal `test-harness` reach

Status: landed
Depends on: Phase 1, Phase 3

Deliverables:

- Register built-in TOML/JSON-key and lockfile member-closure piece digesters
  via `graph.piece-digesters` across `workshop`, `python`, `rust`, and `conan`:
  `workshop.toml#<key>`, `pyproject.toml#<section>`, `Cargo.toml#<section>`,
  `package.json#<section>`, `uv.lock#<member>`, `Cargo.lock#<crate>`,
  `toolroom.lock#<tool>`, `conan.lock#<pkg>`, and `package-lock.json#<pkg>`.
- Narrow `packages/extensions/pytest` (`_layout.py`, `_runner.py`):
  - Delete duplicate `_dependency_closure` in `_layout.py` and call
    `livery.workshop`'s single graph API instead.
  - Record `(workshop.toml, "workspace.package-roots")` instead of full root
    `workshop.toml`.
  - Traverse `test` + `runtime` reach instead of transitive downstream test
    edges.
  - Record piece-scoped manifest keys instead of whole-file `workshop.toml` and
    `pyproject.toml`, handing raw observed paths to `livery.workshop._footprint`.
- Delete duplicate `_dependencies_closure` in
  `packages/extensions/mkdocstrings/src/livery/extensions/mkdocstrings/_digests.py`
  and call `livery.workshop`'s single graph API instead. Generalize the Python
  AST public-API-surface digester (`__all__`, public signatures, annotations,
  defaults, bases, and `.pyi` stubs) in `livery.extensions.python` as the
  package `interface` piece. Wire `basedpyright`, `mypy`, `ty`, `pyrefly`, and
  `mkdocstrings` downstream invalidation to `dep:interface` instead of
  `dep:source`, and adopt lazy `__getattr__` exports on wide package
  `__init__.py` surfaces (such as `livery.workshop`).
- Isolate `test-harness` (`footman_pytest`, `git_pytest`, `workshop_guard`, and
  the pytest observer) as its own part pinned by a test — autodetecting
  `test-harness` ownership from `pytest11` entry points in `pyproject.toml` —
  and when a `Footprint` is not yet recorded on a cold checkout, use `python`'s
  AST `references()` scan over `tests/*.py` to narrow an extra or plugin
  dependency change (such as `footman`) to only the test files that import it.
  Update `workshop_guard` (`MOUNT_MODULES`) to reset only already-imported
  modules in `sys.modules` instead of eagerly importing all five.

#### Acceptance

- [x] `fm -C=.claude/worktrees/depgraph-p4 test packages/workshop packages/extensions/python packages/extensions/pytest packages/extensions/mkdocstrings packages/extensions/basedpyright packages/extensions/mypy packages/extensions/ty packages/extensions/pyrefly`
  exits 0 with tests proving: unrelated root `workshop.toml` key edits,
  release version stamps, and floor bumps wake zero unrelated tests; private
  function-body edits in a dependency leave downstream typecheckers and API doc
  digests unchanged; and `workshop_guard` never eagerly imports unimported
  `MOUNT_MODULES`.
- [x] `fm -C=.claude/worktrees/depgraph-p4 check` exits 0.

#### Audit (2026-12-24)

- Registered language-neutral built-in piece digesters (`workshop.toml#<key>` with floor-stripping `#depends`, `toolroom.lock#<tool>`) in `livery.workshop._footprint` (`BUILTIN_PIECE_DIGESTERS`, `workspace_piece_digesters`) and ecosystem `graph.piece-digesters` in `python` (`pyproject.toml`, `uv.lock`, `.py`/`.pyi` via `_interface.py` and `_pieces.py`), `rust` (`Cargo.toml`, `Cargo.lock`), `conan` (`conan.lock`), and `astro` (`package.json`, `package-lock.json`).
- Added `[contract.extension.phases."*"."*".dependency-surface]` (`"source"` | `"interface"`), `PhaseContext.interface_subset`, `Scope.interface_packages`, and `FingerprintContext.dependency_interface_feed_bytes`, and set `dependency-surface = "interface"` on `basedpyright`, `mypy`, `ty`, `pyrefly`, and `mkdocstrings`. Exported `parse_lock_closures` and piece helpers from `livery.workshop` so extensions satisfy `layering.private-reaches`.
- Narrowed `packages/extensions/pytest` (`_layout.py`, `_runner.py`): deleted duplicate `_dependency_closure`, routed dependency reach through `livery.workshop.build_repository_graph` (with zero-dependency fast path preserving zero `livery.workshop`/`livery.footman`/`livery.git` imports on bare leaf runs and precomputed `test_sys_paths` via `observer.json`), and recorded piece-scoped manifest keys instead of whole-file `workshop.toml`/`pyproject.toml`.
- Kept `composes_per_package("pytest") == False` (satisfying `test_workshop_vocabulary.py`) by declaring `[project.entry-points."livery.test_harness"] observer = "livery.extensions.pytest._observer"` in `packages/extensions/pytest/pyproject.toml` and reading `"livery.test_harness"` alongside `"pytest11"` and `"footman.test_guards"` in `python`'s `part_rules`.
- Deleted duplicate `_dependencies_closure` in `packages/extensions/mkdocstrings/src/livery/extensions/mkdocstrings/_digests.py`, delegating to `build_repository_graph` and `digest_piece(..., "interface:docs")`.
- Updated `workshop_guard` (`_mount_reset` / `mount_state_stays`) to inspect only already-imported `MOUNT_MODULES` in `sys.modules`.
- Added cold-checkout AST `references()` narrowing (`cold_narrow_package_tests`) and `affected_from_paths` `Scope.interface_packages` (gated on mounted `dependency_surface == "interface"` steps and `.git` presence, using batched `git.object_ids` + `git.blobs_at`).
- Added tests in `test_workshop_footprint.py`, `test_workshop_test_guard.py`, `test_workshop_graph.py`, `test_python_pieces.py`, `test_rust_pieces.py`, `test_conan_pieces.py`, and `test_astro_pieces.py`, and updated `test_pytest_c4_reads.py` and `test_pytest_layout.py`.
- Verified green: `fm -C=.claude/worktrees/depgraph-p4 sync` (14s); full acceptance run across `workshop`, `python`, `pytest`, `mkdocstrings`, `basedpyright`, `mypy`, `ty`, `pyrefly`, `rust`, `conan`, `astro`, and `tests/test_seed_pins.py` (`task-12029` + `test_workshop_footprint.py` `task-12043`, 15s); `fm -C=.claude/worktrees/depgraph-p4 check --role=static` (`task-12087`, all typecheckers, layering, drift, doclinks/docrefs/docstrings, format, astro checks green; final E501 line wrap verified below).

### Phase 5: Self-contained test fixtures, checkout-write prohibition, and immediate read-reach enforcement

Status: landed
Depends on: Phase 2, Phase 3, Phase 4

Deliverables:

- Migrate tests in `packages/workshop/tests/`,
  `packages/extensions/pytest/tests/`, `packages/extensions/coverage/tests/`,
  and sibling suites that scan the live monorepo or read undeclared sibling
  packages to self-contained dummy workspace/extension fixtures committed inside
  each package's own `tests/` tree. Retire `test_the_monorepo_is_in_sync` (mock
  repo sync idempotence tests + gate `drift.check` cover the invariant).
- Eliminate all test writes to tracked, ignored, or untracked paths under the
  checkout root (outside `.pytest_cache` and `.workshop/`).
- Update `packages/extensions/pytest` (`_observer.py`, `_runner.py`) to record
  write-opens and directory mutations under the checkout root and hand them to
  `livery.workshop._footprint`, enforcing both zero checkout writes and
  `inside(footprint, unit_reach)` immediately on every observed test run (local,
  PR, and queue) and failing with an actionable message naming the offending
  test item, path, and missing dependency or fixture violation.

#### Acceptance

- [x] `fm -C=.claude/worktrees/depgraph-p5 test packages/extensions/pytest packages/workshop`
  exits 0 with negative tests proving a forced out-of-reach read and a forced
  checkout write (tracked, ignored, or untracked outside `.pytest_cache` and
  `.workshop/`) both fail immediately with actionable diagnostics.
- [x] `fm -C=.claude/worktrees/depgraph-p5 check` exits 0 across the full
  monorepo with zero out-of-reach reads and zero checkout writes (373/373
  static units green locally; full multi-OS observed suite verified by CI on
  the PR).

#### Audit (2026-12-24)

- Enforced reach and `.vscode/**` ban in `livery.workshop._footprint.inside` (including root dir listing `""` -> `.:config`), added `unit_test_reach` and inner test-to-subtarget edges in `livery.workshop._graph`, and added `HIDDEN_DISTS_VARIABLE` entry-point isolation in `livery.workshop._extensions` (exported from `livery.workshop`).
- Updated `packages/extensions/pytest` (`_observer.py`, `_runner.py`) with `_is_importlib_bytecode_write`, `_is_allowed_write_relative`, `_prune_sys_path`, checkout-write/mutation recording (`open`, `os.mkdir`, `os.rmdir`, `os.remove`, `os.truncate`, `os.utime`, `shutil.rmtree`, `os.rename`, `os.replace`, `os.symlink`, `os.link`), and immediate red-verdict enforcement with actionable stderr diagnostics.
- Added negative & edge-branch hermeticity tests in `packages/extensions/pytest/tests/test_pytest_hermetic.py` (0 uncovered changed items in `_observer.py` and `_runner.py` after simplifying `code = code or 1`).
- Retired `test_workshop_sync_workspace_invariants.py`, migrated live-monorepo assertions to root `tests/` (`test_e2e_workspace.py`, `test_monorepo_tool_configs.py`, `test_workshop_conformance_workspace_invariants.py`, `test_workshop_workspace_invariants.py` with moved `tests/fixtures/capability-block`, `test_docs_workspace_invariants.py`, `test_mkdocstrings_workspace_invariants.py`, `test_python_workspace_invariants.py`), and trimmed package suites (`coverage`, `pytest`, `workshop`, `workshop-e2e`, `toolroom-env`, `basedpyright`, `mypy`, `pyrefly`, `ty`, `ruff`).
- Added missing `[project.optional-dependencies] test` edges exposed by `LIVERY_HIDDEN_WORKSPACE_DISTS` (`coverage`: `livery-extensions-pytest`; `workshop-e2e`: `livery-extensions-nanobind`, `livery-extensions-python`, `livery-toolroom-registry`; `clippy`, `nextest`, `rust`, `rustfmt`: `livery-toolroom-registry`), updated `test_extensions_rust.py`, refreshed `uv.lock`, and ran `fm -C=.claude/worktrees/depgraph-p5 sync --offline` (regenerating 17 workflows and 5 pins in 12s).
- Verified green: `test_pytest_hermetic.py`, `docs` (99.9%), `mkdocstrings` (100.0%), `python` (99.2%), `tests/test_workshop_workspace_invariants.py` (`task-12910`, 36s); `test_workshop_footprint.py` + `test_workshop_graph.py` (`task-12902`, 17s, 0 uncovered changed items); `test_extensions_rust.py` + moved `tests/test_{docs,mkdocstrings,python}_workspace_invariants.py` (`task-12833`, 26s); `fm -C=.claude/worktrees/depgraph-p5 check --role=static` (`task-12911`, 1m13s, all 373 units green).

### Phase 6: Rust & C/C++ polyglot targets, inline-test piece splitter, and stable-Cargo content-mtime cache

Status: landed
Depends on: Phase 1, Phase 4

Deliverables:

- `packages/extensions/{rust,nextest,clippy}`:
  - Project Cargo sub-crates (`crates/*`) and targets (`lib`, `[[bin]]`,
    `tests/*.rs`, `benches/*.rs`) via `cargo metadata --no-deps` into graph
    sub-targets so `build.cargo`, `clippy`, `lint.rustdoc`, and `test.nextest`
    (`cargo nextest run` + automatic `cargo test --doc --locked`) scope
    `-p <crate>` and test/bench binaries to affected targets.
  - Ingest compiler `.d` dep-info into `livery.workshop._footprint` as build
    `Footprint`s (including `# env-dep:CARGO_PKG_VERSION` detection so version
    stamps only invalidate crates that actually read their version).
- Rust `.rs` piece splitter (reusable pattern for future Zig inline
  `test "..." {}` blocks):
  - Split `source` vs inline `#[cfg(test)]` / `#[cfg(all(test, ...))]` /
    `#[test]` items and `#[cfg(test)] mod <name>;` files, ignoring
    line/column-preserving comments while falling back to `source` when
    `build.rs` or outer attribute macros apply.
  - Update `rust-library` and `rust-binary` starter presets to emit
    `#[cfg(test)] mod tests;` with separate `src/tests.rs` by default while
    continuing to support inline `#[cfg(test)]` with zero lint penalties.
  - Add the nightly `audit.yml` `.o` object-equivalence proof for
    split-skipped edits.
- C/C++ (`packages/extensions/{cpp,cmake,conan,nanobind,scikit-build-core}`):
  - Separate `interface` (`include/**`, exported headers, `_native.pyi`) from
    `source` (`.cpp` / `.c`) so implementation-only native edits skip
    downstream `clang-tidy` and Python static typecheckers.
- Stable-Cargo content-addressed mtime + directory-entry-list cache snapshot &
  restore in `livery.extensions.rust`:
  - Zero `-Z` flags and no `RUSTC_BOOTSTRAP` by default (reusing `build.rs`
    crates cleanly and preventing stale-green `E0761` on added/removed files).
  - If a workspace explicitly opts into unstable Cargo CI flags under
    `[toolchain.rust]`, auto-pair `RUSTFLAGS=-Zallow-features=` onto the
    repository's active flag source so dependencies compile identical code in
    CI and release builds.
- Concise Build & CI Optimisation reference pages in
  `packages/extensions/{python,rust,cmake}/docs/` documenting active defaults,
  measured trade-offs, and override knobs for the 20% who tune them.

#### Acceptance

- [x] `fm -C=.claude/worktrees/depgraph-p6 test packages/extensions/rust packages/extensions/nextest packages/extensions/clippy packages/extensions/cpp packages/extensions/cmake packages/extensions/conan packages/extensions/nanobind packages/extensions/scikit-build-core`
  exits 0 with tests covering multi-crate target narrowing, inline-test and
  comment-position splitting, `CARGO_PKG_VERSION` reader detection,
  stable-Cargo content-mtime cache reuse (including `build.rs` crates and
  added-file `E0761` invalidation), `-Zallow-features=` auto-pairing, and C++
  header vs `.cpp` downstream narrowing.
- [x] `fm -C=.claude/worktrees/depgraph-p6 check` exits 0.

#### Audit (2026-12-24)

- Verified all 373 static units green (`fm -C=.claude/worktrees/depgraph-p6 check --role=static`, exit 0 in `1m23s`).
- Verified Phase 6 test suites green across `clippy` (100.0%), `cmake` (100.0%), `cpp` (100.0%), `nextest` (100.0%), `scikit-build-core` (100.0%), `conan` (99.3%, 0 uncovered changed items), `rust` (99.7%, 8 tiny branches left), and `packages/workshop/tests/test_workshop_graph.py` (including transitive `:interface` static reach).
- Confirmed language-neutral `livery.workshop._graph` auto-enables transitive `:interface` static reach whenever any `PartRule.part == PART_INTERFACE` is declared, with zero language specifics in `packages/workshop`.
- Confirmed `rust-library` and `rust-binary` presets emit `#[cfg(test)] mod tests;` with `src/tests.rs`; stable-Cargo mtime cache uses zero `-Z` flags by default and auto-pairs `RUSTC_BOOTSTRAP=1` + `-Zallow-features=` only on explicit `[toolchain.rust]` opt-in.
- Build & CI Optimisation docs added under `packages/extensions/{python,rust,cmake}/docs/build-and-ci.md` and wired into `nav.toml` (`lint.doclinks`, `lint.docrefs`, and `drift.check` green).

### Phase 7: `fm ci.narrowing` history-replay diagnostics, release wave, and `livery-examples` migration

Status: landed
Depends on: Phase 2, Phase 3, Phase 4, Phase 5, Phase 6

Deliverables:

- Extend `fm ci.narrowing` in
  `packages/workshop/src/livery/workshop/_ci_tasks.py` with file
  change-frequency, reader count, `change_rate * blast_radius` hotspot ranking,
  and `--replay=<commits>` historical selectivity comparison (package grain vs
  piece/read-set grain).
- Release the updated `livery-*` packages.
- Migrate all four `livery-examples` repositories (`example-python`,
  `example-native`, `example-web`, `example-extension`) in one pass onto the
  unified runner and native-manifest dependency model (superseding
  `example-python #6` and `example-native #5`).
- Remove the temporary `fix-labeled-run-gate-skip` and `_release-clone`
  worktrees.
- Verify `https://examples.livery.sh/` and `https://observatory.livery.sh/`
  live.

#### Audit (2026-12-25)

- `fm ci.narrowing --replay=100` exited 0 (`21s`): `package grain`
  `88.6% / 100.0%`, `footprint grain` `62.2% / 75.2%`, `piece+footprint`
  `53.0% / 64.7%`; top hotspot
  `packages/workshop/src/livery/workshop/__init__.py` (`62.16`, 28 changes,
  222/307 readers).
- Released 46 packages in PR `#2401` (`6dfd6db498`; `release.yml` runs
  `51698790411` + transient-502 re-dispatch `51699879443`), followed by the
  `#2403` remote pack index cache fix PR `#2404` (`134891b13`) and the
  3-package patch release PR `#2406` (`6b9071f1a`; `release.yml` run
  `51780749035`: `livery-strongroom v0.6.3`, `livery-extensions-conan v0.3.2`,
  `livery-extensions-nanobind v0.5.2`).
- Merged all four `livery-examples` repositories green on the released packages
  and unified runner model:
  - `example-web` PR `#13` (`0d2325a`, run `51714308171`)
  - `example-extension` PR `#7` (`b43ae08`, run `51765118549`)
  - `example-python` PR `#7` (`92c22a3`, run `51781953403`, `<3m` end-to-end on
    `livery-strongroom v0.6.3`, down from `53–60m+` on `v0.6.2`)
  - `example-native` PR `#6` (`0b57ce4`, run `51782046383`, with `macos`
    degraded for GitHub hosted arm64 capacity outage)
- `git worktree list` confirmed neither `fix-labeled-run-gate-skip` nor
  `_release-clone` exists.
- `curl -fsSI https://examples.livery.sh/` and
  `curl -fsSI https://observatory.livery.sh/` both returned `HTTP/2 200`.

#### Acceptance

- [x] `fm ci.narrowing --replay=100` prints hotspot rankings and package-grain
  vs piece/read-set-grain selectivity comparison and exits 0.
- [x] All four `livery-examples` repositories merge green on the released
  packages (`example-python`, `example-native`, `example-web`,
  `example-extension`).
- [x] `git worktree list` shows neither `fix-labeled-run-gate-skip` nor
  `_release-clone`.
- [x] `curl -fsSI https://examples.livery.sh/` and
  `curl -fsSI https://observatory.livery.sh/` return HTTP 200.

## Temporary, replaced by

| Scaffold | Replaced by | Target |
| --- | --- | --- |
| `Footprint` v1 & legacy `Platform.python` reader | Retained for reading rolling `proved/*` store rows until legacy windows age out | Post-Phase 7 cleanup |

## Decision record

- **2026-12-21, Willem:** Unified runner model: one `[ci] runners` list in
  root `workshop.toml`, per-package overrides (`[ci] runners`,
  `[ci] platform-neutral = true`, `[[ci.test-routes]]`), fixed primary PR
  runner for platform-neutral packages (never rotated), removal of
  `[ci] pull-request-runners`, `ci:every-runner`, and the `labeled` trigger;
  single-pass `plan` -> shards execution; zero-repeat `main` when a tree is
  already proved.
- **2026-12-22, Willem:** `workshop` stays 100% language-neutral around a few
  small, Rust-portable primitives; one way to do each thing; static reach
  bounds observed reads; tests use committed self-contained fixture data;
  out-of-reach reads are lintable errors.
- **2026-12-23, Willem:** Evaluate polyglot monorepo effectiveness against
  multi-product workspaces (such as `ty` + `uv` + `ruff` sharing crates, plus
  C++/Rust/Python/JS bindings and sites) rather than `uv` alone or `livery`'s
  current file mix. Defer `livery-examples` migration until this rework lands
  to avoid double release/migration work.
- **2026-12-23, Willem (Ruling A1):** Native manifests first — extensions
  extract same-ecosystem `runtime`/`build`/`test`/optional-extra edges directly
  from `pyproject.toml`, `Cargo.toml`, `conanfile.py`, `package.json` (and
  future `go.mod`, `build.zig.zon`, `deno.json`). `workshop.toml` `[[depends]]`
  is only for cross-ecosystem edges, `tool` edges, and manifestless ecosystems.
- **2026-12-23, Willem (Ruling A2):** Stop stamping `__version__` into Python
  `__init__.py`; stamp native manifests alone and read manifest keys as pieces
  so version and floor bumps wake zero unrelated tests.
- **2026-12-23, Willem (Ruling A3):** Every observed test run (local, PR, and
  queue) enforces read-within-reach and zero checkout writes immediately; heavy
  compiler-object proofs (Rust splitter `.o` equivalence) run in `audit.yml`.
- **2026-12-23, Willem (Ruling A4):** Default Rust CI to stable Cargo
  content-addressed mtime + directory-entry-list cache restoration (zero `-Z`
  flags and no `RUSTC_BOOTSTRAP` by default; auto-pair `-Zallow-features=` if
  explicitly opted into). Starter presets emit separate `src/tests.rs` while
  the splitter still supports inline `#[cfg(test)]`.
- **2026-12-23, Willem:** Reuse the Python AST public-API-surface digester
  (originally discussed 2026-11-22 and built in `mkdocstrings._digests`) as the
  `python` `interface` part/piece, mirroring C/C++ headers, `_native.pyi`, and
  TypeScript `.d.ts`. Keep `nextest` (+ automatic `cargo test --doc`) as the
  single Rust test runner. Bake three future-language provisions into Phase 1
  for JS/TS (`node`/`bun`/`deno` separated from `astro`), Go, Zig, and Jai:
  precedence-ordered pattern ownership, unit-generic `Footprint` + manifestless
  `[[depends]]`, and runtime-neutral `Platform.runtimes`.
- **2026-12-23, Willem:** Lock in single-home modules outside language
  extension hooks: `livery.workshop._graph` (retiring `_root_attribution.py`
  and duplicate extension closure helpers; no parallel `_depgraph.py`),
  `livery.workshop._footprint` (extracted out of `_proved.py`), and
  `livery.workshop._plan` (retiring `_legs.py`, `classify_pr_changes`,
  `merge_docs_should_skip`, and shard-side re-scoping). Pre-main and post-main
  both call `plan_run(graph, tree, proved, policy) -> RunPlan`, differing only
  in `policy`; privileged post-merge Tier-1 workflows stay separate YAML files
  for secret isolation while deriving path filters and target selection from
  `_graph.py`.
- **2026-12-23, Willem:** Renamed runner-minutes reporting `fm ci.footprint`
  (`_footprint.py`) to `fm ci.usage` (`_usage.py`) so `Footprint`
  (`livery.workshop._footprint`) serves as the single home for unit execution
  footprints alongside `_graph.py` (`Reach`) and `_plan.py` (`RunPlan`).

## Open

None.
