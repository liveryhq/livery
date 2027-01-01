# Changelog

## [0.6.1] - 2027-01-01

### Added

- Narrow CI root attribution and provider reach, add Windows ReFS zero-copy, and fast-path pages by @willemkokke
- Add piecewise TOML gateway, hermetic verdict execution, and CBOR UnitRow by @willemkokke
- Wire SDK host bindings and migrate 16 extensions by @willemkokke
- Build test repositories once per process, and look up a commit without git by @willemkokke

### Fixed

- Split the nanobind wheel test and compute one step key on every machine by @willemkokke
- Record what a run inside a test reads, and read each declaration once in a walk by @willemkokke
- Read the state store in one trip, parse each source once, and stop tests waiting on dead ports by @willemkokke

## [0.6.0] - 2026-12-31

### Added

- Tighten test-dependent narrowing, glob cooldown discovery, and verdict 429 wait by @willemkokke
- Add inheritable workspace license and rust-version settings by @willemkokke
- Adopt 8-host ABI taxonomy, ELF inspection, and unified Requirement by @willemkokke
- Replace JSON state files with atomic state.cbor, delete legacy shims, and add arm64 PE trampoline by @willemkokke

## [0.5.3] - 2026-12-28

### Added

- Split livery-tools and consolidate livery-toolroom by @willemkokke

### Fixed

- Include top-up suites in 1-shard tool subsets and isolate conan release by @willemkokke
- Unify container bootstrap on UV_CACHE_DIR and eliminate 120s test timeouts by @willemkokke

### Changed

- Retire Toolenv for Env and migrate .toolenv to .toolroom by @willemkokke

## [0.5.2] - 2026-12-25

### Fixed

- Move Linux container pip cache out of toolroom Home by @willemkokke

## [0.5.1] - 2026-12-25

### Added

- Add wheel ABI modes, abi3audit, free-threaded check, and stubtest by @willemkokke
- Share Conan consumer helper and support Rust calling C/C++ via Conan by @willemkokke
- Extract native manifest edges and stamp manifests only by @willemkokke
- Enforce hermetic read-reach and zero checkout writes by @willemkokke
- Add rust-c-library preset, Conan cargo rustc packaging, and dual-staticlib refusal by @willemkokke
- Add manifest markers, package.detect, and package.identity by @willemkokke
- Support optional package contracts, mutating verbs, and root-extension births by @willemkokke
- Mirror inheritable package policy keys into subtrees by @willemkokke
- Retire per-package extensions and prune member contracts by @willemkokke

### Fixed

- Enforce strict toolenv receipts and minimal toolroom requires by @willemkokke
- Speed up container wheel test and isolate session flake attribution by @willemkokke
- Bundle conformance specs, clear sealed tool views, and harden isolated wheel tests by @willemkokke

## [0.5.0] - 2026-12-21

### Added

- Add extension tags, extensions.livery.sh, and split-pane tools-site by @willemkokke
- Add livery-ci compiler, platform-neutral scoping, and typed GitLab inputs by @willemkokke
- Compile workflows via livery-ci, add dynamic plan/static/test, and raise forge to 100% coverage by @willemkokke
- Adopt 0.1.0 baseline, Cargo pre-1.0 bumps, and SemVer caret bounds by @willemkokke

### Changed

- Raise nanobind and scikit-build-core coverage to 100% by @willemkokke

## [0.4.1] - 2026-12-17

### Fixed

- Hash-pin Tier 1 jobs and harden isolated runtimes by @willemkokke

## [0.4.0] - 2026-12-17

### Changed

- Finish point to trigger rename and retire seeds by @willemkokke
- Remove legacy config refusals, compat wrappers, and root release manifest by @willemkokke

## [0.3.0] - 2026-12-15

### Added

- Scale monorepo state store, configs, multi-root layouts, and sparse checkouts by @willemkokke

## [0.2.1] - 2026-12-14

### Fixed

- Skip source AST scans for queries, composition, and install checks by @willemkokke

## [0.2.0] - 2026-12-13

### Added

- Enable per-item test selection across remaining packages by @willemkokke
- Isolate govern and split release build from isolated publish by @willemkokke
- Rename nightly to scheduled, ci.schedule to ci.tasks, and points to triggers by @willemkokke
- Replace step/file replaces/deletes with typed outputs by @willemkokke
- Unify seeds and templates into written-once fragments and presets by @willemkokke
- Add forge identities, credential verbs, pages extension, and unified registries ([#2062](https://github.com/liveryhq/livery/pull/2062)) by @willemkokke
- Extract ci.e2e loop and trunk+PR workflow extension ([#2064](https://github.com/liveryhq/livery/pull/2064)) by @willemkokke
- Harden merge queue, pin expected_head, settle mergeability, and clean up Wave 3 debt ([#2069](https://github.com/liveryhq/livery/pull/2069)) by @willemkokke
- Rename release trailer Mined-At to Changelog-At with legacy read fallback ([#2075](https://github.com/liveryhq/livery/pull/2075)) by @willemkokke
- Add verified release-asset manifests and multi-target release waves by @willemkokke

### Fixed

- Scope extension.toml scans and cascade root tests/coverage defaults by @willemkokke

### Changed

- Rename toolroom-store to toolroom-env and toolroom-bench to toolroom-registry by @willemkokke

## [0.1.0] - 2026-12-03

### Added

- Unify step inputs over named sets, categories, and channels by @willemkokke

### Fixed

- The repository moves to the liveryhq organization, and its site and tool index to livery.willem.net ([#1861](https://github.com/liveryhq/livery/pull/1861)) by @willemkokke

### Changed

- The base's last conan code moves to conan's declaration by @willemkokke
- The moved extensions' coverage floors go back to 100 by @willemkokke

## [0.0.0] - 2026-10-17

### Fixed

- The release rehearsal passes and leaves its tree as it found it by @willemkokke

### Changed

- The nanobind extension leaves the workshop wheel for its own distribution, livery-extensions-nanobind by @willemkokke
- The conan extension leaves the workshop wheel for its own distribution, livery-extensions-conan by @willemkokke
- The cpp extension leaves the workshop wheel for its own distribution, livery-extensions-cpp by @willemkokke
- Python reads public names alone: the source records, the reference map, the graph widening, a venv's paths and the example and speed names join the workshop's API, python's upload moves into python, and the dev act publishes through each member's publish phase by @willemkokke
- Python leaves the workshop wheel, which now ships the base alone by @willemkokke
