# Changelog

## [0.4.1] - 2027-01-01

### Added

- Narrow CI root attribution and provider reach, add Windows ReFS zero-copy, and fast-path pages by @willemkokke
- Wire SDK host bindings and migrate 16 extensions by @willemkokke

### Fixed

- Read the state store in one trip, parse each source once, and stop tests waiting on dead ports by @willemkokke

## [0.4.0] - 2026-12-31

### Added

- Tighten test-dependent narrowing, glob cooldown discovery, and verdict 429 wait by @willemkokke
- Add inheritable workspace license and rust-version settings by @willemkokke
- Adopt 8-host ABI taxonomy, ELF inspection, and unified Requirement by @willemkokke
- Replace JSON state files with atomic state.cbor, delete legacy shims, and add arm64 PE trampoline by @willemkokke

## [0.3.6] - 2026-12-28

### Added

- Split livery-tools and consolidate livery-toolroom by @willemkokke

### Changed

- Retire Toolenv for Env and migrate .toolenv to .toolroom by @willemkokke

## [0.3.5] - 2026-12-26

### Added

- Migrate cargo, conan, and uv onto extension cache seam by @willemkokke

### Fixed

- Unify container bootstrap on UV_CACHE_DIR and eliminate 120s test timeouts by @willemkokke

## [0.3.4] - 2026-12-26

### Fixed

- Include top-up suites in 1-shard tool subsets and isolate conan release by @willemkokke

## [0.3.3] - 2026-12-25

### Fixed

- Serialize consumer installs and order Cargo cooldown downgrades by @willemkokke

## [0.3.2] - 2026-12-25

### Fixed

- Move Linux container pip cache out of toolroom Home by @willemkokke

## [0.3.1] - 2026-12-25

### Added

- Share Conan consumer helper and support Rust calling C/C++ via Conan by @willemkokke
- Extract native manifest edges and stamp manifests only by @willemkokke
- Sub-file piece digesters, interface narrowing, and test-harness isolation by @willemkokke
- Enforce hermetic read-reach and zero checkout writes by @willemkokke
- Polyglot sub-targets, piece splitter, and mtime cache by @willemkokke
- Add rust-c-library preset, Conan cargo rustc packaging, and dual-staticlib refusal by @willemkokke
- Add manifest markers, package.detect, and package.identity by @willemkokke
- Support optional package contracts, mutating verbs, and root-extension births by @willemkokke
- Retire per-package extensions and prune member contracts by @willemkokke

### Fixed

- Enforce strict toolenv receipts and minimal toolroom requires by @willemkokke
- Speed up container wheel test and isolate session flake attribution by @willemkokke

## [0.3.0] - 2026-12-21

### Added

- Add extension tags, extensions.livery.sh, and split-pane tools-site by @willemkokke
- CI speed Wave 1 (P1, P3, P5) by @willemkokke
- Add livery-ci compiler, platform-neutral scoping, and typed GitLab inputs by @willemkokke
- Compile workflows via livery-ci, add dynamic plan/static/test, and raise forge to 100% coverage by @willemkokke
- Adopt 0.1.0 baseline, Cargo pre-1.0 bumps, and SemVer caret bounds by @willemkokke

## [0.2.0] - 2026-12-17

### Changed

- Finish point to trigger rename and retire seeds by @willemkokke

## [0.1.1] - 2026-12-14

### Fixed

- Skip source AST scans for queries, composition, and install checks by @willemkokke

## [0.1.0] - 2026-12-13

### Added

- Enable per-item test selection across remaining packages by @willemkokke
- Replace step/file replaces/deletes with typed outputs by @willemkokke
- Unify seeds and templates into written-once fragments and presets by @willemkokke
- Extract ci.e2e loop and trunk+PR workflow extension ([#2064](https://github.com/liveryhq/livery/pull/2064)) by @willemkokke
- Harden merge queue, pin expected_head, settle mergeability, and clean up Wave 3 debt ([#2069](https://github.com/liveryhq/livery/pull/2069)) by @willemkokke
- Make registry kinds extension-declared and protocol-open by @willemkokke
- Add verified release-asset manifests and multi-target release waves by @willemkokke

### Fixed

- Scope extension.toml scans and cascade root tests/coverage defaults by @willemkokke

### Changed

- Rename toolroom-store to toolroom-env and toolroom-bench to toolroom-registry by @willemkokke
- Tighten narrowing read-sets and complete Phase 5 audit by @willemkokke

## [0.0.1] - 2026-12-03

### Fixed

- Each conan call runs in a temp directory of its own by @willemkokke
- The repository moves to the liveryhq organization, and its site and tool index to livery.willem.net ([#1861](https://github.com/liveryhq/livery/pull/1861)) by @willemkokke

### Changed

- The base's last conan code moves to conan's declaration by @willemkokke

## [0.0.0] - 2026-10-17

### Fixed

- The release rehearsal passes and leaves its tree as it found it by @willemkokke
- The extensions' entry modules carry their version, and rehearsals check it by @willemkokke
- A dispatch test runs as a CI run, and real-conan tests keep short homes by @willemkokke

### Changed

- The conan extension leaves the workshop wheel for its own distribution, livery-extensions-conan by @willemkokke
- The cpp extension leaves the workshop wheel for its own distribution, livery-extensions-cpp by @willemkokke
