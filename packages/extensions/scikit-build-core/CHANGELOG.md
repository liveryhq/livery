# Changelog

All notable changes to livery-extensions-scikit-build-core are documented here.
The format follows [Keep a Changelog](https://keepachangelog.com/), the project
adheres to [Semantic Versioning](https://semver.org/), and while it is pre-1.0 a
minor version may include breaking changes.

## [0.1.6] - 2027-01-01

### Added

- Add piecewise TOML gateway, hermetic verdict execution, and CBOR UnitRow by @willemkokke
- Wire SDK host bindings and migrate 16 extensions by @willemkokke

## [0.1.5] - 2026-12-31

### Added

- Add inheritable workspace license and rust-version settings by @willemkokke

## [0.1.4] - 2026-12-28

### Added

- Split livery-tools and consolidate livery-toolroom by @willemkokke

### Fixed

- Fix Python 3.11 audit wheel planning and AST tests by @willemkokke

## [0.1.3] - 2026-12-25

### Fixed

- Order editable builds before pytest and exclude build.rs from coverage by @willemkokke

## [0.1.2] - 2026-12-25

### Added

- Add wheel ABI modes, abi3audit, free-threaded check, and stubtest by @willemkokke
- Extract native manifest edges and stamp manifests only by @willemkokke
- Polyglot sub-targets, piece splitter, and mtime cache by @willemkokke
- Add manifest markers, package.detect, and package.identity by @willemkokke
- Support optional package contracts, mutating verbs, and root-extension births by @willemkokke
- Mirror inheritable package policy keys into subtrees by @willemkokke
- Retire per-package extensions and prune member contracts by @willemkokke

### Fixed

- Enforce strict toolenv receipts and minimal toolroom requires by @willemkokke

## [0.1.1] - 2026-12-21

### Added

- Add extension tags, extensions.livery.sh, and split-pane tools-site by @willemkokke
- CI speed Wave 1 (P1, P3, P5) by @willemkokke
- Adopt 0.1.0 baseline, Cargo pre-1.0 bumps, and SemVer caret bounds by @willemkokke

### Changed

- Raise nanobind and scikit-build-core coverage to 100% by @willemkokke

## [0.1.0] - 2026-12-17

### Changed

- Finish point to trigger rename and retire seeds by @willemkokke

## [0.0.2] - 2026-12-15

### Fixed

- Lodge auth/worktree env, changelog+rumdl, astro/clang-tidy/skbuild presets by @willemkokke

## [0.0.1] - 2026-12-14

### Fixed

- Filter dist dotfiles, pin host wheel Python, refresh release driver, set toolroom User-Agent, and clarify birth queue diagnostic by @willemkokke

## [0.0.0] - 2026-12-13

### Added

- Add scikit-build-core extension and python-cmake-library preset by @willemkokke
- Add cmake-package preset, C++-first python-cmake-library, and scikit-build-core compile-commands by @willemkokke

### Fixed

- Declare cmake test dependency for scikit-build-core preset tests by @willemkokke
- Scope extension.toml scans and cascade root tests/coverage defaults by @willemkokke
