# Changelog

## [0.3.4] - 2027-01-01

### Added

- Wire SDK host bindings and migrate 16 extensions by @willemkokke

## [0.3.3] - 2026-12-31

### Added

- Add inheritable workspace license and rust-version settings by @willemkokke

## [0.3.2] - 2026-12-28

### Added

- Split livery-tools and consolidate livery-toolroom by @willemkokke

## [0.3.1] - 2026-12-25

### Added

- Extract native manifest edges and stamp manifests only by @willemkokke
- Retire per-package extensions and prune member contracts by @willemkokke

### Fixed

- Enforce strict toolenv receipts and minimal toolroom requires by @willemkokke

## [0.3.0] - 2026-12-21

### Added

- Add extension tags, extensions.livery.sh, and split-pane tools-site by @willemkokke
- Add livery-ci compiler, platform-neutral scoping, and typed GitLab inputs by @willemkokke
- Adopt 0.1.0 baseline, Cargo pre-1.0 bumps, and SemVer caret bounds by @willemkokke

## [0.2.0] - 2026-12-17

### Fixed

- Pull unsmudged LFS pointers in sync.lfs via pinned git_lfs by @willemkokke

### Changed

- Finish point to trigger rename and retire seeds by @willemkokke

## [0.1.0] - 2026-12-13

### Added

- Enable per-item test selection across remaining packages by @willemkokke
- Unify seeds and templates into written-once fragments and presets by @willemkokke
- Harden merge queue, pin expected_head, settle mergeability, and clean up Wave 3 debt ([#2069](https://github.com/liveryhq/livery/pull/2069)) by @willemkokke

### Fixed

- Scope extension.toml scans and cascade root tests/coverage defaults by @willemkokke

## [0.0.1] - 2026-12-03

### Fixed

- The repository moves to the liveryhq organization, and its site and tool index to livery.willem.net ([#1861](https://github.com/liveryhq/livery/pull/1861)) by @willemkokke

## [0.0.0] - 2026-10-17

### Changed

- Git LFS becomes the lfs extension in its own distribution, the CI checkout takes inputs extensions answer, and the sync phase runs over the workspace by @willemkokke
