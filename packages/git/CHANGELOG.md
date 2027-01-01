<!-- Seeded from the changelog extension's seeds at birth; this
     file is the workspace's own. Each release records its entry at
     the top, and an edit stays.
-->
# Changelog

All notable changes to livery-git are documented here. The
format follows [Keep a Changelog](https://keepachangelog.com/), the
project adheres to [Semantic Versioning](https://semver.org/), and
while it is pre-1.0 a minor version may include breaking changes.

## [0.7.5] - 2027-01-01

### Added

- Pool forge HTTP connections, reuse git StateStore tree OIDs, and harden queue batching by @willemkokke
- Add piecewise TOML gateway, hermetic verdict execution, and CBOR UnitRow by @willemkokke
- Build test repositories once per process, and look up a commit without git by @willemkokke

### Fixed

- Stop tests and generation repeating work and waiting on DNS by @willemkokke
- Stop plans, generation and queue ticks repeating discovery and file reads by @willemkokke
- Read trees, conflicts and commits once, and count a moved privileged file by @willemkokke
- Read pack indexes whole on macOS, ask fewer git processes, and keep tests off the network by @willemkokke
- Read the state store in one trip, parse each source once, and stop tests waiting on dead ports by @willemkokke
- Work out shared answers once per run, end observed processes at once, and retry a refused ref write on Windows by @willemkokke

## [0.7.4] - 2026-12-31

### Added

- Add inheritable workspace license and rust-version settings by @willemkokke

## [0.7.3] - 2026-12-28

### Added

- Split livery-tools and consolidate livery-toolroom by @willemkokke

## [0.7.2] - 2026-12-25

### Added

- Extract native manifest edges and stamp manifests only by @willemkokke
- Retire per-package extensions and prune member contracts by @willemkokke

## [0.7.1] - 2026-12-21

### Added

- Add dry-run write fences, SSH footman.run routing, and offline AST task-effect disprover by @willemkokke
- Fix fail-fast cancellation, pytest patch restore, and Windows kill-zero probes by @willemkokke
- Memoise coverage carry diffs and batch stale blob fetches by @willemkokke
- CI speed Wave 2 (P2, P4, P6, P7) by @willemkokke
- Adopt 0.1.0 baseline, Cargo pre-1.0 bumps, and SemVer caret bounds by @willemkokke

### Changed

- Keep footman, workshop, and git __init__.py out of unrelated test ItemReadSets by @willemkokke

## [0.7.0] - 2026-12-17

### Added

- Speed up coverage hot paths and balance selective CI by @willemkokke

### Fixed

- Eliminate O(N^2) fingerprinting hotspots and slow test subprocess/sleep overhead by @willemkokke
- Centralise git auth_env and harden desk credentials (Phase S4) by @willemkokke

## [0.6.0] - 2026-12-15

### Added

- Scale monorepo state store, configs, multi-root layouts, and sparse checkouts by @willemkokke
- Bound state-store parts, auto-prune cruft when idle, and streamline submit and queue by @willemkokke

## [0.5.0] - 2026-12-13

### Added

- Enable per-item test selection across remaining packages by @willemkokke
- Add hybrid proved-tree early-out for main, batch read-set lookup and ref drops by @willemkokke
- Add fork-aware pull requests and fm submit by @willemkokke
- Unify seeds and templates into written-once fragments and presets by @willemkokke
- Harden merge queue, pin expected_head, settle mergeability, and clean up Wave 3 debt ([#2069](https://github.com/liveryhq/livery/pull/2069)) by @willemkokke
- Batched merge queue Phase 1 — forge/git primitives and livery-queue/** isolation by @willemkokke

### Fixed

- Refresh published snapshots and carry main item coverage parts by @willemkokke
- Ignore importlib.metadata probes and skip existing git blobs by @willemkokke
- Batch OID-preserving proved-tree promotion, defer footman scratch_dir, and guard runner temp cleanup by @willemkokke
- Remove O(N^2) intermediate Tree.id hashing in root_commit_from_entries by @willemkokke
- Spool check traces through run-legs for batched push in gate by @willemkokke
- Avoid redundant coverage top-ups and under-sharded legs by @willemkokke
- Scope extension.toml scans and cascade root tests/coverage defaults by @willemkokke

### Changed

- Make livery.git package imports lazy by @willemkokke
- Split test_git_store and test_pytest_observer into focused files by @willemkokke
- Scale macOS to 4 shards and split slow tests by @willemkokke

## [0.4.0] - 2026-12-03

### Added

- Each package's pytest plugin guards its own state, and the workshop's isolation plugin goes by @willemkokke
- A test's git repositories start from an empty template directory, so they carry no sample hooks by @willemkokke
- Target PRs in status/ci verbs and narrow sharded ci.rerun by @willemkokke
- Write proved step rows beside existing records and add store.show proved by @willemkokke

### Fixed

- A ref write waits for a held lock, and an unwritten gate record leaves the gate green by @willemkokke
- The repository moves to the liveryhq organization, and its site and tool index to livery.willem.net ([#1861](https://github.com/liveryhq/livery/pull/1861)) by @willemkokke
- Force GIT_EDITOR=true on automated receipt rebase continuation by @willemkokke

### Changed

- A store test's read fails with its reason, never as an absent ref by @willemkokke

## [0.3.0] - 2026-10-17

### Added

- The coverage union carries a reading at a file's earlier content across the change, keeping it at the lines the change left in place and dropping the rest by name, and livery.git reads a blob by its id by @willemkokke
- Fm sync mirrors the store's row series alone, and a read outside the mirror names the scope by @willemkokke

### Changed

- No extension list's order means anything: composition order decides, the root list is written in its canonical form, and fm new.project takes --extensions in place of --stack by @willemkokke
- Remove what the redesigns left behind: the register-and-withdraw functions, dead definitions, leftover sweeps, empty stylesheets and the text naming kinds and seeds by @willemkokke

## [0.2.0] - 2026-10-14

### Added

- [coverage] replaces [qa]: the coverage extension declares a package's floor, epsilon and required, a package with tests and no floor is judged at 100, and new projects list coverage by @willemkokke
- The coverage record stores parts in the line format with each file's fixed facts once, the union merges them without coverage.py's commands, and llvm-cov's counted ranges reach the pages by @willemkokke
- Every package lists its extensions, a contract's kind refuses naming the list to write, and the kind fallbacks, the backend protocol and the kind guards go by @willemkokke

### Fixed

- Credentials in command lines reach a profile trace as ***, and a test's mounts and environment writes are undone before the next test by @willemkokke

## [0.1.0] - 2026-10-12

### Added

- The package is born and every git call the workshop makes is a function of the root through livery.git by @willemkokke
- The plugin gives every git spawn under footman one ssh connection per host, the tools' identity, an editor that never opens, and a task's own marks by @willemkokke
- The state store moves to livery.git as a StateStore built with the workshop's policy, and _state goes by @willemkokke
- Every direct git call in the workshop converges on livery.git, and a one-door test refuses a call of the handle by @willemkokke
- Reads and the store's local writes go in-process through dulwich by @willemkokke

### Changed

- The isolated release leg skips the checkout-only tests and scans the workshop's own trees by @willemkokke

## [0.0.0]

### Added

- Package born from the workshop template.
