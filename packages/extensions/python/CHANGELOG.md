# Changelog

## [0.9.0] - 2027-01-01

### Added

- Narrow CI root attribution and provider reach, add Windows ReFS zero-copy, and fast-path pages by @willemkokke
- Add piecewise TOML gateway, hermetic verdict execution, and CBOR UnitRow by @willemkokke
- Add livery-strongroom crate, wasm32 target stdlib, and toolroom extends overlays by @willemkokke
- Run CI as one matrix of planned legs, and name what a step varies over by @willemkokke
- Build test repositories once per process, and look up a commit without git by @willemkokke
- Build maturin wheels with zig instead of cibuildwheel by @willemkokke

### Fixed

- Read trees, conflicts and commits once, and count a moved privileged file by @willemkokke
- Record what a run inside a test reads, and read each declaration once in a walk by @willemkokke
- Read the state store in one trip, parse each source once, and stop tests waiting on dead ports by @willemkokke
- Work out shared answers once per run, end observed processes at once, and retry a refused ref write on Windows by @willemkokke

## [0.8.0] - 2026-12-31

### Added

- Tighten test-dependent narrowing, glob cooldown discovery, and verdict 429 wait by @willemkokke
- Add inheritable workspace license and rust-version settings by @willemkokke
- Switch signed index envelopes to pointer.cbor and keys.cbor by @willemkokke
- Adopt 8-host ABI taxonomy, ELF inspection, and unified Requirement by @willemkokke
- Freeze snake_case record and surface IR, 5-kind taxonomy, and hermetic runtimes by @willemkokke
- Replace JSON state files with atomic state.cbor, delete legacy shims, and add arm64 PE trampoline by @willemkokke
- Add maturin Python wrapper at packages/python/cbor by @willemkokke
- Pin manylinux_2_28 floor and use host maturin builds on local macOS desks by @willemkokke

### Fixed

- Honour PEP 735 dependency-groups in sparse and fix-mode test requirements by @willemkokke

## [0.7.3] - 2026-12-28

### Added

- Split livery-tools and consolidate livery-toolroom by @willemkokke
- Add multi-target toolroom stubs and spec vectors by @willemkokke

### Changed

- Retire Toolenv for Env and migrate .toolenv to .toolroom by @willemkokke

## [0.7.2] - 2026-12-27

### Fixed

- Fix Python 3.11 audit wheel planning and AST tests by @willemkokke
- Destination FORGE_TOKEN, Gitea tag protection PATCH, and maintenance trigger by @willemkokke

## [0.7.1] - 2026-12-25

### Added

- Add wheel ABI modes, abi3audit, free-threaded check, and stubtest by @willemkokke
- Extract native manifest edges and stamp manifests only by @willemkokke
- Sub-file piece digesters, interface narrowing, and test-harness isolation by @willemkokke
- Enforce hermetic read-reach and zero checkout writes by @willemkokke
- Polyglot sub-targets, piece splitter, and mtime cache by @willemkokke
- Add maturin extension for Rust Python modules by @willemkokke
- Add manifest markers, package.detect, and package.identity by @willemkokke
- Support optional package contracts, mutating verbs, and root-extension births by @willemkokke
- Mirror inheritable package policy keys into subtrees by @willemkokke
- Strongroom v2 CBOR engine, ProllyMap, local ProofStore/CoverageStore, and layout 1 freeze by @willemkokke
- Retire per-package extensions and prune member contracts by @willemkokke

### Fixed

- Enforce strict toolenv receipts and minimal toolroom requires by @willemkokke
- Speed up container wheel test and isolate session flake attribution by @willemkokke
- Bundle conformance specs, clear sealed tool views, and harden isolated wheel tests by @willemkokke

## [0.7.0] - 2026-12-21

### Added

- Add extension tags, extensions.livery.sh, and split-pane tools-site by @willemkokke
- Fix fail-fast cancellation, pytest patch restore, and Windows kill-zero probes by @willemkokke
- Add platform-independent step scheduling and cross-OS desk proof reuse by @willemkokke
- CI speed Wave 2 (P2, P4, P6, P7) by @willemkokke
- Add livery-ci compiler, platform-neutral scoping, and typed GitLab inputs by @willemkokke
- Compile workflows via livery-ci, add dynamic plan/static/test, and raise forge to 100% coverage by @willemkokke
- Adopt 0.1.0 baseline, Cargo pre-1.0 bumps, and SemVer caret bounds by @willemkokke

### Fixed

- Replace hand-rolled Ed25519 and RS256 with PyCA pynacl and cryptography by @willemkokke
- Input-driven CI narrowing, honest stamping, and verdict attribution by @willemkokke
- Support audit trigger in check and spool read-only audit suite observations by @willemkokke
- Include [[depends]] test dirs in isolated wheel and verify runs by @willemkokke

### Changed

- Retire _pytest_speed and speed-marks machinery by @willemkokke
- Replace _pytest_triggers with standard pytest markers and fix PP1 by @willemkokke
- Move layout and opt-in examples plugins to livery-extensions-pytest and delete console/common by @willemkokke

## [0.6.1] - 2026-12-17

### Fixed

- Harden forge credentials and gate-enforce security.check (Phase S3) by @willemkokke

## [0.6.0] - 2026-12-17

### Changed

- Finish point to trigger rename and retire seeds by @willemkokke

## [0.5.0] - 2026-12-15

### Added

- Fail guaranteed 100%-floor misses locally and scrub CI env by @willemkokke

## [0.4.0] - 2026-12-15

### Added

- Scale monorepo state store, configs, multi-root layouts, and sparse checkouts by @willemkokke

### Fixed

- Honour test-routes in isolated wheel tests and handle non-runtime packages in Tier-1 publish by @willemkokke

## [0.3.0] - 2026-12-15

### Added

- Add scalability notes, examples plan, gitea SSH workshop-config fix, and unified dependencies cooldown by @willemkokke

## [0.2.2] - 2026-12-14

### Fixed

- Filter dist dotfiles, pin host wheel Python, refresh release driver, set toolroom User-Agent, and clarify birth queue diagnostic by @willemkokke

## [0.2.1] - 2026-12-14

### Fixed

- Skip source AST scans for queries, composition, and install checks by @willemkokke

## [0.2.0] - 2026-12-13

### Added

- Add per-package test selection switch and scheduled escape audit by @willemkokke
- Enable per-item test selection across remaining packages by @willemkokke
- Extract Toolenv to .toolenv/ and move Python stubs to toolroom by @willemkokke
- Rename nightly to scheduled, ci.schedule to ci.tasks, and points to triggers by @willemkokke
- Freeze split index format, immutability, rename, and Ed25519 signing by @willemkokke
- Replace step/file replaces/deletes with typed outputs by @willemkokke
- Unify seeds and templates into written-once fragments and presets by @willemkokke
- Add forge identities, credential verbs, pages extension, and unified registries ([#2062](https://github.com/liveryhq/livery/pull/2062)) by @willemkokke
- Extract ci.e2e loop and trunk+PR workflow extension ([#2064](https://github.com/liveryhq/livery/pull/2064)) by @willemkokke
- Harden merge queue, pin expected_head, settle mergeability, and clean up Wave 3 debt ([#2069](https://github.com/liveryhq/livery/pull/2069)) by @willemkokke
- Auto-discover 1Password SSH agent in index.delegate and add lint.path-sort guard by @willemkokke
- Add worker cap, cgroup quota, BLAS pinning, and selection=off CI path by @willemkokke
- Make registry kinds extension-declared and protocol-open by @willemkokke
- Add verified release-asset manifests and multi-target release waves by @willemkokke

### Fixed

- Support named uv index auth and basic credentials for private PyPI by @willemkokke
- Resolve Windows lodge conformance, launchers, Git Bash PATH, and CI runner issues by @willemkokke
- Declare base python bootstrap registry and fix isolated wheel test guards by @willemkokke
- Fix Tier-1 isolated publish and isolated wheel tests by @willemkokke
- Scope extension.toml scans and cascade root tests/coverage defaults by @willemkokke

### Changed

- Split checkout-wide invariant tests to shrink narrowing blast radius by @willemkokke
- Inject synthetic installed metadata in declared-imports unit tests by @willemkokke

## [0.1.0] - 2026-12-03

### Added

- A change to a pytest plugin reruns every suite pytest runs by @willemkokke
- Pytest refuses direct runs without --as-livery and configures VS Code by @willemkokke
- Unify step inputs over named sets, categories, and channels by @willemkokke
- Record per-item test reads with .pth observer hook and per-file runner by @willemkokke

### Fixed

- The repository moves to the liveryhq organization, and its site and tool index to livery.willem.net ([#1861](https://github.com/liveryhq/livery/pull/1861)) by @willemkokke
- Omit default test directories when pytest arguments name explicit targets by @willemkokke

### Changed

- The base's last conan code moves to conan's declaration by @willemkokke
- The moved extensions' coverage floors go back to 100 by @willemkokke
- Pin each root's public surface once in its own package tests by @willemkokke

## [0.0.0] - 2026-10-17

### Fixed

- The release rehearsal passes and leaves its tree as it found it by @willemkokke
- The extensions' entry modules carry their version, and rehearsals check it by @willemkokke

### Changed

- Python leaves the workshop wheel, which now ships the base alone by @willemkokke
