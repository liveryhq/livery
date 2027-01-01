<!-- Seeded from the changelog extension's seeds at birth; this
     file is the workspace's own. Each release records its entry at
     the top, and an edit stays.
-->
# Changelog

All notable changes to livery-toolroom-bench are documented here. The
format follows [Keep a Changelog](https://keepachangelog.com/), the
project adheres to [Semantic Versioning](https://semver.org/), and
while it is pre-1.0 a minor version may include breaking changes.

## [0.10.0] - 2027-01-01

### Added

- Seal compact core pack and per-tool surface packs and filter R2 control files by @willemkokke
- Add livery-strongroom crate, wasm32 target stdlib, and toolroom extends overlays by @willemkokke
- Run CI as one matrix of planned legs, and name what a step varies over by @willemkokke
- Build maturin wheels with zig instead of cibuildwheel by @willemkokke

### Fixed

- Stop plans, generation and queue ticks repeating discovery and file reads by @willemkokke
- Record what a run inside a test reads, and read each declaration once in a walk by @willemkokke
- Read pack indexes whole on macOS, ask fewer git processes, and keep tests off the network by @willemkokke
- Read the state store in one trip, parse each source once, and stop tests waiting on dead ports by @willemkokke

## [0.9.0] - 2026-12-31

### Added

- Tighten test-dependent narrowing, glob cooldown discovery, and verdict 429 wait by @willemkokke
- Add inheritable workspace license and rust-version settings by @willemkokke
- Add hermetic Kani verifier extension and livery-cbor formal proofs by @willemkokke
- Switch signed index envelopes to pointer.cbor and keys.cbor by @willemkokke
- Adopt 8-host ABI taxonomy, ELF inspection, and unified Requirement by @willemkokke
- Freeze snake_case record and surface IR, 5-kind taxonomy, and hermetic runtimes by @willemkokke
- Replace JSON state files with atomic state.cbor, delete legacy shims, and add arm64 PE trampoline by @willemkokke
- Complete pre-release review hardening, bun-lock supply, unified Home, and Surface IR freeze by @willemkokke

## [0.8.0] - 2026-12-28

### Added

- Split livery-tools and consolidate livery-toolroom by @willemkokke
- Enforce signed-index version floor and version_key constraints by @willemkokke

### Changed

- Move module to livery.toolroom_registry by @willemkokke

## [0.7.1] - 2026-12-25

### Added

- Extract native manifest edges and stamp manifests only by @willemkokke
- Strongroom v2 CBOR engine, ProllyMap, local ProofStore/CoverageStore, and layout 1 freeze by @willemkokke
- Retire per-package extensions and prune member contracts by @willemkokke

## [0.7.0] - 2026-12-21

### Added

- Harden CLI parsing, require bare() opt-in, and fix Enum and completer handling by @willemkokke
- Enforce single global run-mode spelling and annotate task effects by @willemkokke
- Add platform-independent step scheduling and cross-OS desk proof reuse by @willemkokke
- CI speed Wave 1 (P1, P3, P5) by @willemkokke
- Compile workflows via livery-ci, add dynamic plan/static/test, and raise forge to 100% coverage by @willemkokke
- Adopt 0.1.0 baseline, Cargo pre-1.0 bumps, and SemVer caret bounds by @willemkokke
- Add multi-archive toolroom overlays, sealed views, and rust toolchain by @willemkokke

### Fixed

- Add signed index rollback protection, offline cache, safe delegate, and key-expiry gate by @willemkokke
- Harden attestation verification, refresh isolation, and gated immutability by @willemkokke

### Changed

- Version keys.json at v1 for rollback protection by @willemkokke

## [0.6.1] - 2026-12-17

### Fixed

- Hash-pin Tier 1 jobs and harden isolated runtimes by @willemkokke
- Enforce lock digests, deployment views, index-key, and layout containment by @willemkokke

## [0.6.0] - 2026-12-17

### Fixed

- Replace lstrip('./') calls with prefix-safe relative path normalisation by @willemkokke

### Changed

- Finish point to trigger rename and retire seeds by @willemkokke
- Remove dead names and fix stale shipped text and docs by @willemkokke
- Delete 6 leftover verbs and collapse redundant update and pages wrappers by @willemkokke

## [0.5.2] - 2026-12-14

### Fixed

- Filter dist dotfiles, pin host wheel Python, refresh release driver, set toolroom User-Agent, and clarify birth queue diagnostic by @willemkokke

## [0.5.1] - 2026-12-14

### Fixed

- Enable navigation.prune and omit private API pages under public docs.members by @willemkokke

## [0.5.0] - 2026-12-13

### Added

- Extract Toolenv to .toolenv/ and move Python stubs to toolroom by @willemkokke
- Freeze split index format, immutability, rename, and Ed25519 signing by @willemkokke
- Add registry vendor verification, upstream polling, surface parsers, and audit by @willemkokke
- Unify seeds and templates into written-once fragments and presets by @willemkokke
- Add mise and aqua download-only converter and third-party licenses by @willemkokke
- Harden merge queue, pin expected_head, settle mergeability, and clean up Wave 3 debt ([#2069](https://github.com/liveryhq/livery/pull/2069)) by @willemkokke
- Add FIDO2 sk-ssh-ed25519 root verification, multi-root anchors, keygen/delegate, and Tier-1 publish entry by @willemkokke
- Anchor tools.livery.sh root key and wire Tier-1 R2 publish by @willemkokke
- Auto-discover 1Password SSH agent in index.delegate and add lint.path-sort guard by @willemkokke
- Add GitHub App Manifest setup and --local-toolroom-index for ci.e2e by @willemkokke
- Add rumdl and typos toolroom records and extensions by @willemkokke
- Migrate deploy extensions onto destinations seam by @willemkokke
- Harden converter and import top 10 mise download tools by @willemkokke
- Govern extension environments with stale cleanup, rename ci.trigger, add push-paths/retention-days and dynamic trigger completion by @willemkokke
- Generate tools-publish.yml via toolroom-registry extension by @willemkokke

### Fixed

- Resolve Windows lodge conformance, launchers, Git Bash PATH, and CI runner issues by @willemkokke
- Respect workspace depends floors for untagged derive_version and anchor renamed toolroom baselines by @willemkokke
- Fix isolated wheel validation failures by @willemkokke
- Fix serial test isolation and cwd assumptions in workflow and toolroom-registry by @willemkokke
- Scope extension.toml scans and cascade root tests/coverage defaults by @willemkokke

### Changed

- Rename toolroom-store to toolroom-env and toolroom-bench to toolroom-registry by @willemkokke
- Record phase audits and fix audit drift by @willemkokke
- Eliminate lodge test narrowing inefficiencies ([#2118](https://github.com/liveryhq/livery/pull/2118)) by @willemkokke

## [0.4.0] - 2026-10-17

### Added

- Footman.scratch_dir makes a process's scratch under the cache, named for its owner, and the collector removes what a gone process left; the replay, the shell, the two isolation plugins and the playground cache use it by @willemkokke
- A dispatched nightly runs only the scheduled tasks --only names, so a rehearsal runs the loop alone, and the tool refresh observes nothing off the default branch by @willemkokke
- [coverage] replaces [qa]: the coverage extension declares a package's floor, epsilon and required, a package with tests and no floor is judged at 100, and new projects list coverage by @willemkokke
- A package's [docs] table is the docs extension's, every docs build removes what earlier builds generated, and the base's docs contract goes by @willemkokke
- Every package lists its extensions, a contract's kind refuses naming the list to write, and the kind fallbacks, the backend protocol and the kind guards go by @willemkokke

### Fixed

- The tool refresh reads and deletes only what it installed, so the run's own venv survives to start the submit; a refresh whose day's branch origin already holds builds on it or says the day's refresh is already submitted; the nightly refreshes once, on the first leg by @willemkokke
- The tool refresh never moves the checkout onto origin's day branch; it compares, says the day's refresh is already submitted, or stops for a person by @willemkokke
- The tool refresh submits only from the history of origin's default branch, so a nightly dispatched on a feature branch cuts no refresh branch from it by @willemkokke

### Changed

- The lifecycle phases and the gate share one walk: every step is a footman step inside parallel(), a package step once per package, ordered by after and by provides and reads; pre and post go, every step reads into the one record and DeclaredPhase goes, and GateContext folds into PhaseContext by @willemkokke
- Raise toolroom's coverage floor to 95 and toolroom-bench's to 89, just under the 95.8% and 89.1% the CI union measures by @willemkokke
- This repository's packages list their extensions by @willemkokke
- Remove what the redesigns left behind: the register-and-withdraw functions, dead definitions, leftover sweeps, empty stylesheets and the text naming kinds and seeds by @willemkokke
- Mkdocstrings reads public names alone: extension_set, step_extensions and step_enabled join the workshop's API, step_option answers from the installed declaration, and the docs extension gets an entry module by @willemkokke
- Docs reads public names alone, its override template is a fragment, and a docs step declares the outputs a build clears once it stops running by @willemkokke

## [0.3.0] - 2026-10-08

### Added

- The docs extension's own public API serves the nav block helpers and the generated tree's name, rewrite_nav_block leaves the workshop, and toolroom-bench writes its block through the extension by @willemkokke
- No package reaches another's privates: footman exports host, CommandView, styled and its brand's names, toolroom its colour and stub tables by @willemkokke

### Fixed

- Nobody imports an extension but the workshop's mount: toolroom-bench writes its tools nav block as data, the docs extension's public names go, and a test holds the rule by @willemkokke

### Changed

- The tool extensions sit inside the workshop's entry of the site's Packages tree, and five contracts state their description by @willemkokke
- The tool store's table, lock and verbs take toolroom's name, and the store ships the table's schema and its own reader by @willemkokke

## [0.2.0] - 2026-10-07

### Added

- Examples are files: a package's examples live under docs/examples/ as python files a page includes by snippet, and one harness runs each through the kind's runner, replacing footman's page-as-session harness and its three markers by @willemkokke
- The docs layer: the site's assembly, verbs and slots move to livery.workshop.layers.docs, the base keeps the docs contract, the nav blocks and a registry of layer-rendered files, and the layers namespace spans distributions by @willemkokke
- Every distribution root is a namespace whose public names live in its api module, and the docs layer moves to livery.extensions.docs by @willemkokke
- Extensions replace layers: each declares itself in the workshop.extensions entry point group, and a workspace lists them by name in [workspace] extensions by @willemkokke
- Plugins mount through the project builtin rung: the workshop mounts the listed extensions from its own entry module, and the rendered tasks.py keeps only its comment by @willemkokke
- Clang-format and clang-tidy install from PyPI, the ssciwr wheels of LLVM's own binaries, on every host but windows-arm by @willemkokke
- Git LFS is a workspace setting: extensions ship LFS rules, composed while [workspace] lfs is on and named while it is off, with a git_lfs record, its hooks and LFS checkouts in CI by @willemkokke
- The copier answers move into workshop.toml: identity in [workspace], members from discovery with their own description, dev-extras and template, and the answers files go by @willemkokke
- Tasks.py and each package's cliff.toml are composed by the fragment engine, so copier only births by @willemkokke
- Ruff runs as its own extension, a birth finishes in the newborn's own fm, and the local loop tests an extension before its release by @willemkokke
- Every distribution root declares its public names in its __init__.py and serves what need not load on first use, and the api modules go by @willemkokke

### Fixed

- Tools.artifacts refuses a record that does not load in one line naming the file, and the layout refusal says to list the host first by @willemkokke
- The abort reconcile spawns the runner by its real module, two footman invariant tests scan the real tree again, the push guard tests the branch a push names, and the review's smaller faults go by @willemkokke

### Changed

- A verb that reaches no forge and no tool store loads neither: the forge, store and strongroom roots serve their names on first use, and the workshop and the bench import the store where they use it by @willemkokke
- Footman's internal modules are private, every public module under a root is its api or declared there, and other packages' sources reach footman through its api by @willemkokke

## [0.1.0] - 2026-09-29

### Added

- The release act, the points by hand and the clock on GitLab: the loop is whole on both lanes by @willemkokke
- The surface rides in the record, and the histories are absorbed by @willemkokke
- The index: every record materialised, and the pointer that names it by @willemkokke
- Stubs in the index, the renderer's identity, and the golden render by @willemkokke
- The three declaration sites, the catalogue, and the lock by @willemkokke
- Receipts, materialisation on sync, and the modes by @willemkokke
- The stubs live in typings/, written from the index, and the toolroom wheel ships none by @willemkokke
- Stubs for the locked tools only, with sorted imports and a noqa header, declared by a handles module beside them by @willemkokke
- The steady state costs the stats: a nothing-moved gate, records digested once, a lazy catalogue by @willemkokke
- The store renders stubs from surfaces, and the index holds none by @willemkokke
- Pyrefly has a record, a stub and a place in the python kind's lock by @willemkokke
- The record is one file per tool with one line per option by @willemkokke
- Ingest verification, the nine structural checks over every host by @willemkokke
- The six-host verification point, every downloaded tool installs, runs and reads on its host by @willemkokke
- The refresh records each new version's artifacts per host, and an archive root may carry the version by @willemkokke
- Git-cliff comes from its own release, required by the base kind every package kind derives from by @willemkokke
- Ruff and pyrefly come from their own releases, and ty, uv and prek list from theirs by @willemkokke
- Cmake and ninja come from their own releases, and the asset picker learns universal and arch-less builds by @willemkokke
- Basedpyright comes through bun: the store supplies bun-install, and bun is its locked dependency by @willemkokke
- The site's URL scheme: packages, tasks, releases and tools, with _generated in no published path by @willemkokke
- A package's docs section is the package's, and the site assembles its config at build time by @willemkokke
- A tool's own switches live in its record's env, and gh's update check leaves the code for the record by @willemkokke
- Conan is a tool store record from its own releases, and the cpp backend's refusal names the store by @willemkokke
- The store owns download, unpack and the host table; the bench reads through it and runs a release binary in its own tree by @willemkokke
- An npm kind names its runtime, node has a record from nodejs.org, and basedpyright runs on node by @willemkokke
- The extension compiles against the library at HEAD and a third-party package through the store's cmake-conan provider, and the store's downloaded kinds are one download by @willemkokke
- The pypi and python kinds name their source; uv is the installer, not the kind by @willemkokke
- The native kinds format and lint their sources, with the two clang tools in the store by @willemkokke
- The layering lint reads what the sources use, and each kind answers for its own by @willemkokke
- The tools lock and sync in uv's shape, and a newborn locks its own by @willemkokke
- A managed file carries the regions the repository owns by @willemkokke
- The dotnet kind: .NET as a runtime record on every host, NuGet tools through it, pwsh as a download by @willemkokke

### Fixed

- The stubs and handles live beside the tools package, never inside its directory by @willemkokke
- A stalled version read is tried again alone with a longer budget before it fails the check by @willemkokke
- A bun global install gets its own project under the tool's directory, where bun's walk up for one stops by @willemkokke
- The bench's suite runs in a release leg: the records from its own position, the runner's directories isolated by @willemkokke
- The bench's suite isolates through a pytest plugin and a named helper, never a conftest by @willemkokke

### Changed

- The chain proves one first-party and one third-party symbol in the child's extension by @willemkokke
- The contract key type becomes kind by @willemkokke

## [0.0.0] - 2026-09-13

### Added

- The stub machinery is livery.toolroom.bench, its own distribution by @willemkokke

### Changed

- The checkout tests resolve the repository from their own path by @willemkokke
