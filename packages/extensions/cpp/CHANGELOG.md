# Changelog

## [0.2.4] - 2027-01-01

### Added

- Retire _fragments.py and convert 7 extensions to zero-LOC config-only by @willemkokke
- Wire SDK host bindings and migrate 16 extensions by @willemkokke

## [0.2.3] - 2026-12-31

### Added

- Add inheritable workspace license and rust-version settings by @willemkokke

## [0.2.2] - 2026-12-28

## [0.2.1] - 2026-12-25

### Added

- Share Conan consumer helper and support Rust calling C/C++ via Conan by @willemkokke
- Extract native manifest edges and stamp manifests only by @willemkokke
- Enforce hermetic read-reach and zero checkout writes by @willemkokke
- Polyglot sub-targets, piece splitter, and mtime cache by @willemkokke
- Add manifest markers, package.detect, and package.identity by @willemkokke
- Retire per-package extensions and prune member contracts by @willemkokke

### Fixed

- Bundle conformance specs, clear sealed tool views, and harden isolated wheel tests by @willemkokke

## [0.2.0] - 2026-12-21

### Added

- Add extension tags, extensions.livery.sh, and split-pane tools-site by @willemkokke
- Add livery-ci compiler, platform-neutral scoping, and typed GitLab inputs by @willemkokke
- Adopt 0.1.0 baseline, Cargo pre-1.0 bumps, and SemVer caret bounds by @willemkokke
- Add multi-archive toolroom overlays, sealed views, and rust toolchain by @willemkokke

## [0.1.1] - 2026-12-14

### Fixed

- Skip source AST scans for queries, composition, and install checks by @willemkokke

## [0.1.0] - 2026-12-13

### Added

- Enable per-item test selection across remaining packages by @willemkokke
- Unify seeds and templates into written-once fragments and presets by @willemkokke
- Extract ci.e2e loop and trunk+PR workflow extension ([#2064](https://github.com/liveryhq/livery/pull/2064)) by @willemkokke
- Harden merge queue, pin expected_head, settle mergeability, and clean up Wave 3 debt ([#2069](https://github.com/liveryhq/livery/pull/2069)) by @willemkokke

### Fixed

- Scope extension.toml scans and cascade root tests/coverage defaults by @willemkokke

## [0.0.1] - 2026-12-03

### Fixed

- The repository moves to the liveryhq organization, and its site and tool index to livery.willem.net ([#1861](https://github.com/liveryhq/livery/pull/1861)) by @willemkokke

## [0.0.0] - 2026-10-17

### Fixed

- The release rehearsal passes and leaves its tree as it found it by @willemkokke

### Changed

- The cpp extension leaves the workshop wheel for its own distribution, livery-extensions-cpp by @willemkokke
- Python leaves the workshop wheel, which now ships the base alone by @willemkokke
