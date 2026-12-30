# Workshop roadmap

Status: active roadmap created 2026-12-17 against `main` (`8bc97d79a7`).
Consolidates workshop's medium- and long-term direction across
`livery-workshop`, `livery-extensions-*`, `livery-forge`, `livery-git`,
`livery-lodge`, `livery-strongroom`, and the planned `livery-fabric`
layer. Detailed execution plans live beside this roadmap:

- Core vocabulary, Tier-1 CI isolation, and workflow extraction
  (complete): `notes/20261206-merge-queue-and-core-vocabulary-plan.md`
- Batched speculative merge queue (complete):
  `notes/20261208-batched-merge-queue-plan.md`
- Local lodges (complete): `notes/20261209-lodges-plan.md`
- Extensible registries and unified destinations seam (complete):
  `notes/20261210-extensible-registries-and-destinations-plan.md`
- Verified release assets and SSH/runner routing (complete):
  `notes/20261212-verified-release-assets-plan.md`,
  `notes/20261212-ssh-deploy-and-runner-routing-plan.md`
- Monorepo scalability, multi-root layout, sparse checkouts, and
  state-store bounds (complete):
  `notes/20261214-monorepo-scalability.md`,
  `notes/20261215-package-layout-and-sparse-checkouts-plan.md`,
  `notes/20261215-state-store-bounds-and-workflow-ergonomics-plan.md`
- CI, forge, desk, and lodge credential security (complete):
  `notes/20261217-ci-and-credential-security-plan.md`
- Python coverage speedups and `ci.balance` selective-CI tuning
  (complete): `notes/20261217-coverage-speedups-and-ci-balance-plan.md`
- Live example repositories and unified supply-chain cooldown (in
  progress; Track A Phases 1 to 4 complete, Phases 5 to 7 pending):
  `notes/20261214-example-repos-and-supply-chain-cooldown.md`
- Rust support (designed and re-validated 2026-12-17, zero open items;
  Phases 1b and 9 unblocked now, Phases 2+ paired with toolchain engine):
  `notes/20261013-adding-rust-support.md`
- Strongroom redesign and data lineage / fabric design (active v2 plan,
  pre-implementation): `notes/20260925-strongroom-redesign.md`,
  `notes/20261224-strongroom-v2-plan.md` (superseding Phases 2 to 11 of
  `notes/20260925-strongroom-redesign-plan.md`),
  `notes/archive/20261229-strongroom-architecture-and-spec-freeze-plan.md`,
  `notes/archive/20261229-strongroom-pre-rust-plan.md`,
  `notes/20260927-data-lineage-and-audit-evidence.md`
- Repository dependency graph and `Footprint` v2 rework (in progress;
  Phases 1 to 3 landed, Phases 4 to 7 remaining):
  `notes/20261223-repository-dependency-graph.md`,
  `notes/20261223-repository-dependency-graph-plan.md`
- Local Rust `strongroom` proof/coverage store and `fm watch` daemon
  (ruled design, 2026-12-24):
  `notes/20261224-local-strongroom-and-watch-daemon.md`
- Rust crate layering, `livery-os` OS primitives, `spec/` ownership, and
  `uv`/`ruff` performance discipline (ruled design, 2026-12-29):
  `notes/20261229-rust-architecture-and-performance.md`
- Companion toolroom direction: `notes/20261217-toolroom-roadmap.md`

## Where workshop stands (2026-12-17)

- **Packages:** `livery-workshop` (`0.21.0`, Pre-Alpha),
  `livery-footman` (`0.66.0`), `livery-forge` (`0.15.2`), `livery-git`
  (`0.7.0`), `livery-lodge` (`0.1.1`), `livery-strongroom` (`0.6.0`),
  `livery-workshop-e2e` (`0.0.1`), and 30 opt-in extensions under
  `packages/extensions/` shipping 8 package presets (`python-library`,
  `workshop-extension`, `cpp-package`, `cmake-package`,
  `python-cmake-library`, `nanobind-module`, `scikit-build-module`,
  `astro-site`).
- **What is working well:**
  - One `fm check` gate locally and across Linux, macOS, and Windows CI.
  - Closure-scoped `step_fingerprint` and observed `ItemReadSet` proofs
    stored in git refs (`refs/workshop/proved/*`) with zero external
    cache servers, cross-branch proof reuse in the batched speculative
    merge queue, and `fm ci.balance` auto-tuning shard counts, `[ci]
    affected-legs`, and per-package `[tests] selection = "on"`
    (currently active on 7 of 40 Python suites in `livery`).
  - Native tool configs as truth (`pyproject.toml`, `ruff.toml`,
    `mypy.ini`, `pyrightconfig.json`, `ty.toml`, `pyrefly.toml`,
    `pytest.toml`, `.coveragerc`, `cliff.toml`, `.rumdl.toml`,
    `typos.toml`, `.gitignore`, `tasks.py`, `.taplo.toml`,
    `.vscode/*.json`), each with a preserved `# -- workshop: region ...`
    block for repository-specific customisations, plus stacked
    `.repo.env`, `.repo.shared.env`, and `.repo.env.local` files.
  - Cross-forge parity across GitHub, Gitea, and GitLab with
    `<org>/workshop-config` enforcement, 3-tier CI secret isolation
    (`fm security.check`), verified release assets, declarative
    `[[registries.<kind>]]` and `[[destinations.<kind>]]` seams,
    multi-root package layouts, subtree policy inheritance, `fm sparse`
    cone checkouts, and local dev forges (`fm lodge.up`,
    `fm lodge.create`).
  - Measured at 42 live packages and 200 to 300 synthetic packages
    (`0%` unrelated invalidation on sibling package add or leaf
    dependency bump; `0.46s` warm control-plane walk at 42 packages and
    `1.63s` at 200 packages).
- **Main gaps versus Pants v2 and similar monorepo systems:**
  - Single `uv.lock` Python workspace (no multiple named resolves for
    conflicting dependency graphs inside one monorepo).
  - No container or service-delivery extension yet (OCI app images,
    lock-built minimal CI runner images, or declarative test service
    containers such as Postgres and Redis).
  - Build outputs and codegen are not yet cached across desks,
    merge-queue batches, and releases (no `fabric` derivation cache over
    `strongroom` remote tiers yet).
  - Narrow language and codegen catalogue beyond Python,
    C++/CMake/Conan/nanobind, and Astro (no `[toolchain.<language>]`
    engine, Rust, TypeScript/JS, Go, or `generate` codegen phase yet).
  - Python hot paths in coverage union, proved-row serialisation, and
    desk proof lookups keep the `ci.balance` break-even threshold at
    `20.0s + 0.35s` per test item, limiting how many suites win from
    per-item selection.
  - No one-shot brownfield importer (`fm adopt`) for converting
    existing repositories, and Pre-Alpha contracts intentionally stay
    unfrozen until the core settles for `1.0`.

## Ground-truth contracts (do not violate)

1. **Native tool files are truth.** Workshop renders and drift-checks
   each tool's own configuration, never replacing native tools with a
   proprietary sandbox or IDE-incompatible virtualenv layer. Repository
   overrides live in preserved `# -- workshop: region ...` blocks and
   stacked `.repo.env` files.
2. **One way to do each thing, no half-adopted runtime modes.**
   Workshop does not add partial-ownership toggles that create a
   combinatorial test matrix of half-managed repositories. Teams that
   want individual pieces adopt the standalone lower packages
   (`livery-footman`, `livery-toolroom`, `livery-forge`,
   `livery-strongroom`). Existing repositories enter workshop through a
   one-shot converter (`fm adopt`) into the standard contract.
3. **The core knows no language, ecosystem, or product.** Languages,
   toolchains, containers, registries, destinations, workflows, and
   release strategies live in opt-in extensions. An unlisted extension
   is never imported and adds zero cost.
4. **One behaviour on every forge.** GitHub, Gitea, and GitLab share the
   same verbs, promises, and security invariants through `livery-forge`.
   Forge-specific infrastructure comes from `<org>/workshop-config`,
   never hardcoded into repository contracts.
5. **Zero external infrastructure by default.** Small and medium
   repositories run on git refs (`refs/workshop/*`) and the forge alone.
   Remote `strongroom` / `fabric` object tiers (S3, R2, HTTP) and custom
   CI runner images are opt-in accelerators, never prerequisites.
6. **Soundness without silent narrowing.** Every narrowed step, skipped
   test item, or carried coverage arc is proved by closure fingerprint,
   observed `ItemReadSet`, or signed `fabric` derivation receipt, with
   explicit printed notices and scheduled auditing. State refs and
   caches stay 100% deletable with clean full-build fallback.
7. **Tier-1 credential isolation is never weakened.** Administrative
   governance, merge-queue synthesis, artifact publishing, and
   production deploys run in isolated `python3 -I` jobs that never
   execute untrusted pull-request or package code.
8. **Measure, then decide.** Performance settings (`shards`,
   `affected-legs`, per-package `[tests] selection`, Rust rewrites) move
   from measured data, never guesses.
9. **Intentional non-goals (the 5% left to Pants, Bazel, and Buck2):**
   REAPI v2 distributed remote execution farms fanning out individual
   compile and test actions across hundreds of workers, mandatory
   per-test chroot/PEX sandboxing at runtime, and mutually incompatible
   dependency versions entangled inside shared internal libraries.

## Stages

Each stage maps to one or more small, gate-green execution plans in
`notes/`.

### Stage 1: Multi-forge proof, example fleet, and toolroom split integration (in progress)

Closes the live multi-forge verification loop and lands the companion
toolroom package split cleanly across workshop.

**Deliverables:**
- **Example fleet across all three forges:** complete Phases 5 to 7 of
  `notes/20261214-example-repos-and-supply-chain-cooldown.md` (work
  Gitea `livery-examples`, public GitLab `gitlab.com/livery-examples`,
  live `0.18.1+` canary proof, and `/status/latest.json` plus
  `/status/history.jsonl` version-verification feed on
  `examples.livery.sh`).
- **Toolroom Stage 2 integration:** follow Stage 2 of
  `notes/20261217-toolroom-roadmap.md` across `livery-workshop` and its
  extensions: migrate handles to `livery-tools`, migrate `.toolenv/` to
  `.toolroom/`, and delegate `fm sync` / `fm toolroom.restub` stub
  rendering in `livery-extensions-python` to `toolroom stubs`.
- **Remaining live e2e proofs:** complete the dockerised `queue-batched`
  lodge rehearsal (`notes/20261208-batched-merge-queue-plan.md`) and
  live GitHub conformance cassettes for admin secret isolation
  (`notes/20261205-admin-secret-isolation.md`).

**Acceptance:**
- All 4 `livery-examples` repositories pass green from birth through
  release on GitHub, work Gitea, and GitLab.com with identical repo
  `workshop.toml` files.
- `fm check`, `fm security.check --offline`, and `fm ci.e2e` exit 0
  after the Stage 2 toolroom split.

### Stage 2: Multi-resolve Python workspaces

Closes Pants v2's primary Python monorepo advantage (incompatible
dependency graphs or Python versions in one repository) while keeping
native `uv` workspaces and standard `.venv` IDE support with zero PEX
machinery.

**Deliverables:**
- **Named resolves in `workshop.toml`:** allow a monorepo to declare
  additional Python resolves (each with its own Python constraint,
  `uv.lock`, and `.venv`) alongside the default workspace resolve,
  assignable per subtree (`[subtrees."<prefix>"]`) or per package. A
  workspace that declares no extra resolves keeps today's single root
  `uv.lock` byte-identical.
- **Sync, lock, and rebase healing per resolve:** extend `fm sync`,
  `fm lock`, `fm rebase`, `queue`'s batch healer, and `fm sparse`
  projection so changes inside one resolve relock, sync, and heal only
  that resolve's lockfile and environment.
- **Per-resolve tool routing:** route `pytest` and all four Python type
  checkers (`basedpyright`, `mypy`, `ty`, `pyrefly`) to each package's
  resolve interpreter and `.venv`, keeping `step_fingerprint` closure
  slicing scoped to that resolve's lockfile.
- **Layering enforcement:** extend `layering.graph` to allow a shared
  compatible library to participate in multiple resolves while refusing
  `[[depends]]` edges across incompatible resolves.

**Acceptance:**
- `fm test packages/workshop packages/extensions/python packages/extensions/pytest packages/extensions/mypy packages/extensions/basedpyright packages/extensions/ty packages/extensions/pyrefly`
  exits 0, including tests written first refusing cross-resolve edges to
  incompatible packages.
- Integration test proves a monorepo with two conflicting resolves
  (incompatible dependency major pins or Python versions) passes
  `fm sync`, `fm drift.check`, `fm typecheck`, `fm test`, and narrowed
  `fm check`, with zero change to single-resolve rendered files.

### Stage 3: Containers, minimal CI runner images, and application packaging

Expands workshop from libraries and static sites to full backend
services, applications, and project-tailored CI execution environments.

**Deliverables:**
- **OCI container extension (`livery-extensions-container`):**
  - Build reproducible, layered OCI images from a package's dependency
    closure (separating third-party lock layers from first-party source
    for fast layer reuse).
  - Publish to GHCR, Gitea Packages, GitLab Container Registry, or
    custom registries via the existing `[[registries.container]]` and
    `[[destinations.*]]` seams, with digest verification and local
    rehearsal inside `livery-lodge`.
- **Lock-built minimal CI runner images:**
  - Generate minimal, digest-pinned CI job images tailored to what the
    workspace actually runs from `workshop.toml` and `toolroom.lock`
    (paired with `linux-*-musl` / static records from
    `notes/20261217-toolroom-roadmap.md` Stage 3), eliminating per-job
    `apt-get` and tool bootstrap overhead on self-hosted and container
    runners (`notes/musings.md`, `notes/20261209-lodges-plan.md`).
- **Declarative test service containers (`[services]`):**
  - Declare pinned test sidecars (Postgres, Redis, object stores) once
    in `workshop.toml` so `fm test` starts them locally and in lodges,
    and rendered CI workflows emit native `services:` blocks across
    GitHub Actions, Gitea Actions, and GitLab CI.
- **Application presets:** add standalone service and CLI-application
  presets beside the existing library presets.

**Acceptance:**
- Local lodge e2e run builds, verifies, and publishes an OCI app image
  and runs a test suite against a declared service container.
- Generated minimal CI runner image runs `fm check` green with zero
  runtime `apt-get` calls.
- `fm security.check --offline` and `fm check` exit 0.

### Stage 4: Toolchain engine, polyglot language extensions, and codegen

Unblocks Rust support (needed for Stage 5) and covers the mainstream
polyglot monorepo stack using workshop's existing extension grammar.

**Deliverables:**
- **Toolchain engine (`[toolchain.<language>]`):** support host
  allowance, minimum floor, or exact pinned toolchains backed by
  `toolroom` prebuilt runtime records (`notes/20261217-toolroom-roadmap.md`
  Stage 3), receipts under `.workshop/receipts/toolchain/`, and
  isolated ecosystem caches.
- **Rust extensions (`rust`, `rustfmt`, `clippy`, `nextest`,
  `maturin`):** execute `notes/20261013-adding-rust-support.md`
  (preceded by Phase 1b's workspace-wide `0.1.0` baseline, Cargo-style
  pre-1.0 bumps, and SemVer caret sibling bounds; Cargo workspace
  integration over neutral lockfile seams, `rustfmt`, `clippy`,
  `nextest` + doctests, shared `llvm-cov` v3 coverage, bidirectional
  C/Conan linkage without `cargo-c`, `maturin` Python wheels in `mixed`,
  `stable`, and `per-interpreter` modes with `mypy.stubtest`, multi-target
  `[[registries.cargo]]` Tier-1 isolated `.crate` HTTP publishing,
  first-class `wasm32-*` sysroot target overlays for `fabric`, and a live
  `example-rust` repository added to `livery-examples` across local
  lodges, GitHub, work Gitea, GitLab.com, and `examples.livery.sh`).
- **TypeScript / JavaScript extension:** full workspace support
  (`pnpm` / `bun`, `tsc`, formatter/linter, unit tests) generalising
  what `livery-extensions-astro` already exercises.
- **Go extension:** Go workspace/module formatting, linting, testing,
  coverage, and binary/container packaging.
- **Codegen phase (`generate`):** first-class phase for schema-driven
  generation (Protobuf/gRPC, OpenAPI, SQLC) wired into the affected
  engine so editing a schema regenerates downstream bindings across
  languages and invalidates only affected consumers.

**Acceptance:**
- `fm layering.graph` proves `livery-workshop` core names zero new
  languages or toolchains.
- End-to-end tests prove mixed Python + Rust (`maturin` + C/Conan) +
  TypeScript + Go + schema-codegen workspaces pass `fm sync`,
  `fm check`, narrowed PR checks, and `fm workflow.release.rehearse`, and
  `example-rust` passes green from birth through release across local
  lodges, GitHub, work Gitea, and GitLab.com with identical
  `workshop.toml`.

### Stage 5: Rust performance core

Ships once Stage 4's Rust and `maturin` support lands, beside Stage 5
of `notes/20261217-toolroom-roadmap.md` and following
`notes/20261229-rust-architecture-and-performance.md`. Targets the measured Python
bottlenecks so `fm ci.balance` wins per-item test selection on far more
suites and local desk gates feel instant at 500+ packages.

**Deliverables:**
- **Native coverage and proved hot paths:** rewrite coverage line-format
  v3 decoding/union/renumbering (`livery-extensions-coverage`) and
  proved read-set fingerprinting/hashing in Rust behind frozen specs and
  golden vectors, exposed to Python via `maturin`.
- **Local `strongroom` proof and coverage store:** replace desk
  `proved-local` git-tree writes in `.git/objects/` with native Rust
  `strongroom` under `.workshop/strongroom/` behind a narrow
  `ProofStore` / `CoverageStore` seam (shared deduplicated CBOR/zstd
  object pool across linked worktrees, per-worktree ref namespaces,
  automatic seeding from `proved/main/*` baselines; see
  `notes/20261224-local-strongroom-and-watch-daemon.md` and `#2381`).
  Keep `refs/workshop/*` git refs as the zero-server remote CI default
  and for `queue/*` and `workflows/*` coordination, with optional
  HTTP/R2/S3 `strongroom` remote tiers.
- **`fm watch` continuous workspace reflex daemon:** native file watcher
  (`notify` over FSEvents, inotify, or `ReadDirectoryChangesW`) holding
  `RepositoryGraph` (`locate(path)`), piece digesters, `dep:interface`
  digests, and an in-memory inverted
  `(path_id | (path_id, piece_id)) -> {units, items}` index over
  `Footprint` v2. Debounces saves, cancels superseded runs under Phase
  5's zero-checkout-write hermetic test rule, and lands proofs and
  per-item coverage parts into local `strongroom` so warm `fm check`
  returns near-instantly.
- **Native `strongroom` core:** Rust `livery-cbor` deterministic codec,
  BLAKE3/SHA-256 hashing, zstd dictionary packs, and native
  APFS/FICLONE/ReFS cloning shared with the native `toolroom` binary.
- **`ci.balance` recalibration:** re-measure `SELECTION_BASE_COST` and
  `SELECTION_ITEM_COST` in `_balance.py` against the Rust hot paths so
  `fm ci.balance` promotes more suites to `[tests] selection = "on"`
  automatically.

**Acceptance:**
- Rust modules pass 100% of golden vectors and parity tests against the
  Python reference implementations.
- Benchmark on `livery` (42 packages) and the 200-package scale fixture
  confirms measured reductions in `coverage.union`, local `proved`
  lookup/write latency, and increased `ci.balance` per-item selection
  adoption.
- `fm check` exits 0 across Linux, macOS, and Windows wheels.

### Stage 6: `strongroom` freeze and `fabric` derivation and artifact cache

Implements `livery.fabric` over `livery.strongroom`
(`livery.footman -> livery.fabric -> livery.strongroom`), uniting
cross-machine build-artifact caching, "build once" from merge queue to
release, and cryptographic audit/ML lineage under one layer
(`notes/20260925-strongroom-redesign.md`,
`notes/20260927-data-lineage-and-audit-evidence.md`).

**Deliverables:**
- **Strongroom format freeze:** execute
  `notes/20261224-strongroom-v2-plan.md` (deterministic CBOR codec, 4-byte
  structured format tags, SHA-256 default and BLAKE3 sliceable address
  spaces, SQLite-free packs and `midx`, first-class `ProllyMap`, unified
  `Recipe`, retention/merge/durability policies, and optional HTTP/S3/R2 remote
  tiers).
- **`livery-fabric` call evaluator and derivation store:**
  - `derivations/<call key>` mapping content-addressed input closures
    to cached outputs and signable receipts (naming inputs with roles
    and multiple outputs, exportable as in-toto / SLSA attestations and
    CycloneDX SBOM / ML-BOM documents).
  - Non-deterministic call support (recording inputs and outputs for
    lineage without claiming replayable cache hits).
- **Workshop integration (opt-in accelerator):**
  - Wire `build`, `generate`, `docs`, and container build phases onto
    `fabric` so compiled C++/Rust/nanobind/wheel/codegen/docs artifacts
    cache locally and optionally pull from an S3, R2, or HTTP
    `strongroom` tier across desks and CI runners (delivering remote
    artifact caching without a REAPI cluster).
  - **Build once:** reuse artifacts produced by a green merge-queue
    candidate tree directly during release and deploy jobs.
  - **Data and ML workloads:** reuse the same call/receipt model
    for datasets, model checkpoints, Unreal DDC/IoStore containers, and
    compliance evidence.

**Acceptance:**
- Frozen strongroom vectors pass in Python and Rust.
- Integration test proves a green merge-queue build followed by release
  or deploy reuses cached `fabric` artifacts with zero rebuilds.
- Fresh CI runner configured with an S3/R2/HTTP `strongroom` tier hits
  cached native C++/Rust build outputs, and wiping all cache tiers falls
  back cleanly to a full green build.
- Exported in-toto / CycloneDX lineage document verifies end-to-end
  against a pinned test artifact.

### Stage 7: Brownfield onboarding (`fm adopt`), workflow refinements, and 1.0 stability

Makes workshop safe to adopt on existing repositories and production
monorepos without adding runtime complexity.

**Deliverables:**
- **One-shot brownfield importer (`fm adopt`):** inspect an existing
  repository (`pyproject.toml`, `uv.lock`, `ruff.toml`, `mypy.ini`,
  `CMakeLists.txt`, `Cargo.toml`, `package.json`, git remote) and
  convert it in one command into a standard `workshop.toml` workspace,
  moving existing tool customisations into `# -- workshop: region ...`
  blocks and environment settings into `.repo.env`. Keeps zero
  half-adopted runtime flags inside workshop.
- **Release strategy split (postponed 2026-12-07):** split
  `packages/extensions/release/` (`conventional-release`, plus future
  `tag-release`, `changeset-release`, and `continuous-release`
  strategies) out of `packages/extensions/workflow/`.
- **Formalised multi-session and shared-resource primitives:** revisit
  `notes/20261122-sessions.md` and forge-backed request/grant records
  (`notes/20261122-review-of-the-merge-queue-and-affected-plans.md`) for
  coordinating human and agent sessions over shared hardware or lab
  resources.
- **1.0 contract freeze, migrations, and public benchmarks:**
  - Freeze `workshop.toml` and `extension.toml` `api-version = 1`
    schemas with a written stability promise (matching
    `packages/footman/ROADMAP.md`), automated `fm migrate` upgrades for
    future schema changes, and a bake cycle with zero breaking changes.
  - Publish reproducible polyglot monorepo benchmarks (Python +
    TypeScript + Rust/C++ + OCI containers + service containers across
    GitHub, Gitea, and GitLab) comparing cold, warm, incremental, and
    merge-queue wall times against Pants v2.
  - Cut `1.0.0` across `livery-workshop`, `livery-forge`, `livery-git`,
    `livery-lodge`, `livery-fabric`, and core extensions.

**Acceptance:**
- `fm adopt` converts representative brownfield Python and polyglot
  fixtures into gate-green workshop workspaces in one command with zero
  hand edits.
- Stability page is published and bake cycle finishes with zero schema
  breaks.
- Public benchmark suite runs reproducibly and `fm check` exits 0.

## Temporary, replaced by

| Scaffold | Replaced by | Target |
| --- | --- | --- |
| `.toolenv/` and `livery-extensions-python` stub writer | `.toolroom/` and `toolroom stubs` (`notes/20261217-toolroom-roadmap.md` Stage 2) | Stage 1 |
| Single root `uv.lock` workspace assumption | Named multi-resolve `uv.lock` workspaces (single lock remains default) | Stage 2 |
| Generic CI runner images installing OS/tool packages per job | Lock-built minimal CI runner images from `workshop.toml` and `toolroom.lock` | Stage 3 |
| Host-allowance-only toolchain probes | `[toolchain.<language>]` engine backed by `toolroom` runtimes | Stage 4 |
| Python coverage union and git-tree desk `proved-local` hot paths | Native Rust coverage/proved modules, local `strongroom` proof & coverage store, and `fm watch` daemon (`notes/20261224-local-strongroom-and-watch-daemon.md`) | Stage 5 |
| Ad-hoc per-tool caches (Conan, Zensical) and rebuild-on-release | `livery-fabric` derivation cache over `livery-strongroom` with optional S3/R2/HTTP remote tiers | Stage 6 |
| `conventional-release` bundled inside `livery-extensions-workflow` | Swappable `livery-extensions-release` strategies | Stage 7 |
| Pre-Alpha zero-compatibility stance on `workshop.toml` and `extension.toml` | Frozen `api-version = 1` stability promise and `fm migrate` | Stage 7 |

## Decision record

- **2026-09-25, Willem:** strongroom redesign spine: plain-byte digests
  with no type prefix, SHA-256 default plus BLAKE3 sliceable option,
  deterministic CBOR codec shared with `fabric`, reachability pins, and
  untrusted-tier verification (`notes/20260925-strongroom-redesign.md`).
- **2026-09-27, Willem:** derivation and lineage belong to `fabric`,
  origin annotations and storage belong to `strongroom`
  (`notes/20260927-data-lineage-and-audit-evidence.md`).
- **2026-10-13, Willem:** Rust support design ruled (`llvm-cov` v3
  counted ranges, shared Conan consumer helper, three wheel ABI modes,
  `maturin` for Python extensions), parked until the toolchain engine
  lands (`notes/20261013-adding-rust-support.md`).
- **2026-12-06, Willem:** core vocabulary (`pull-request`, `merge`,
  `scheduled`, `release`), Tier-1 `python3 -I` isolation, forge-neutral
  merge queue, park formalised sessions (`notes/20261122-sessions.md`)
  until workshop settles
  (`notes/20261206-merge-queue-and-core-vocabulary-plan.md`).
- **2026-12-07, Willem:** postpone (not forget) splitting
  `packages/extensions/release/` out of `packages/extensions/workflow/`
  (`notes/20261206-merge-queue-and-core-vocabulary-plan.md`).
- **2026-12-09 and 2026-12-10, Willem:** ship local lodges
  (`livery-lodge`) with per-lodge `toolroom.lock`, keep lock-built
  minimal CI Docker images as a follow-up plan, and unify extensible
  `[[registries.<kind>]]` and `[[destinations.<kind>]]` seams
  (`notes/20261209-lodges-plan.md`,
  `notes/20261210-extensible-registries-and-destinations-plan.md`).
- **2026-12-14 and 2026-12-15, Willem:** build 4 forge-agnostic
  example repositories (`livery-examples`) and complete 50 to 500
  package scalability, multi-root package layouts, subtree inheritance,
  and `fm sparse` cone checkouts
  (`notes/20261214-example-repos-and-supply-chain-cooldown.md`,
  `notes/20261214-monorepo-scalability.md`,
  `notes/20261215-package-layout-and-sparse-checkouts-plan.md`).
- **2026-12-17, Willem:** `fm ci.balance` tunes `[ci] affected-legs` and
  per-package `[tests] selection = "on"` automatically from measured
  timings with 10% hysteresis
  (`notes/20261217-coverage-speedups-and-ci-balance-plan.md`).
- **2026-12-17, Willem:** consolidate workshop's medium- and long-term
  direction into this roadmap (matching
  `notes/20261217-toolroom-roadmap.md`): keep native configs with
  `# -- workshop: region ...` blocks and stacked `.repo.env` files
  instead of half-adopted runtime modes (avoiding combinatorial edge
  cases); include multi-resolve Python workspaces, lock-built minimal CI
  runner images and container/service packaging, `fabric` over
  `strongroom` for build-artifact caching and lineage, Rust hot-path
  rewrites to broaden `ci.balance` per-item selection wins, polyglot
  language and codegen extensions, one-shot `fm adopt` brownfield
  onboarding, and intentional Pre-Alpha status until 1.0 freeze.
- **2026-12-24, Willem:** replace `proved-local` git-tree writes
  inside `.git/objects/` with native Rust `strongroom` under
  `.workshop/strongroom/` behind a narrow `ProofStore` / `CoverageStore`
  seam (shared object pool + per-worktree ref namespaces, seeded from
  `proved/main/*`), separating derivation caches (proofs, `Footprint` v2,
  coverage parts, Stage 6 `fabric` outputs) from forge coordination
  state (`queue/*`, `workflows/*`) which stays on `refs/workshop/*`.
  Keep `refs/workshop/*` as the zero-server remote CI default with
  optional HTTP/R2/S3 `strongroom` tiers, and add the `fm watch`
  continuous workspace watcher over `RepositoryGraph` + piece-scoped
  `Footprint` v2 so warm `fm check` returns near-instantly
  (`notes/20261224-local-strongroom-and-watch-daemon.md`, `#2381`).

## Open

1. **Multi-resolve contract placement (Stage 2, Owner: Willem):**
   whether extra Python resolves declare under root
   `[python.resolves.<name>]` plus subtree/package references or live
   directly under `[subtrees."<prefix>"]`, and where secondary `uv.lock`
   files sit on disk.
2. **Rust port sequencing (Stage 5, Owner: Willem):** whether to land
   the native `strongroom` and `toolroom` binary first
   (`notes/20261217-toolroom-roadmap.md` Stage 5) before porting
   workshop's coverage and proved hot paths, or bundle `livery-cbor`
   and coverage line-format v3 in the first Rust crate wave.
3. **Initial `fm adopt` ecosystem scope (Stage 7, Owner: Willem):**
   whether the first one-shot importer targets Python/`uv` repositories
   alone or includes CMake/Conan and TypeScript/Rust from the start.
