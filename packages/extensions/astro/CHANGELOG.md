<!-- Seeded from the changelog extension's seeds at birth; this
     file is the workspace's own. Each release records its entry at
     the top, and an edit stays.
-->
# Changelog

All notable changes to livery-extensions-astro are documented here. The
format follows [Keep a Changelog](https://keepachangelog.com/), the
project adheres to [Semantic Versioning](https://semver.org/), and
while it is pre-1.0 a minor version may include breaking changes.

## [0.4.0] - 2027-01-01

### Added

- Wire SDK host bindings and migrate 16 extensions by @willemkokke
- Run CI as one matrix of planned legs, and name what a step varies over by @willemkokke

## [0.3.0] - 2026-12-31

### Added

- Add inheritable workspace license and rust-version settings by @willemkokke
- Replace JSON state files with atomic state.cbor, delete legacy shims, and add arm64 PE trampoline by @willemkokke

## [0.2.2] - 2026-12-28

### Added

- Add blob-map prolly schema and auto-delta compaction by @willemkokke
- Split livery-tools and consolidate livery-toolroom by @willemkokke

### Changed

- Retire Toolenv for Env and migrate .toolenv to .toolroom by @willemkokke

## [0.2.1] - 2026-12-25

### Added

- Extract native manifest edges and stamp manifests only by @willemkokke
- Sub-file piece digesters, interface narrowing, and test-harness isolation by @willemkokke
- Add manifest markers, package.detect, and package.identity by @willemkokke
- Retire per-package extensions and prune member contracts by @willemkokke

### Fixed

- Enforce strict toolenv receipts and minimal toolroom requires by @willemkokke

## [0.2.0] - 2026-12-21

### Added

- Add extension tags, extensions.livery.sh, and split-pane tools-site by @willemkokke
- Add livery-ci compiler, platform-neutral scoping, and typed GitLab inputs by @willemkokke
- Adopt 0.1.0 baseline, Cargo pre-1.0 bumps, and SemVer caret bounds by @willemkokke

### Fixed

- Input-driven CI narrowing, honest stamping, and verdict attribution by @willemkokke

## [0.1.2] - 2026-12-16

### Fixed

- Declare source inputs on astro steps so targeted fm build <pkg> runs by @willemkokke

## [0.1.1] - 2026-12-15

### Fixed

- Lodge auth/worktree env, changelog+rumdl, astro/clang-tidy/skbuild presets by @willemkokke

## [0.1.0] - 2026-12-15

### Added

- Add scalability notes, examples plan, gitea SSH workshop-config fix, and unified dependencies cooldown by @willemkokke

## [0.0.0] - 2026-12-13

### Added

- Add livery-extensions-astro workshop extension by @willemkokke
- Add packages/website Astro landing page for livery.sh by @willemkokke
- Extract Toolenv to .toolenv/ and move Python stubs to toolroom by @willemkokke
- Unify seeds and templates into written-once fragments and presets by @willemkokke
- Harden merge queue, pin expected_head, settle mergeability, and clean up Wave 3 debt ([#2069](https://github.com/liveryhq/livery/pull/2069)) by @willemkokke
- Auto-discover 1Password SSH agent in index.delegate and add lint.path-sort guard by @willemkokke

### Fixed

- Serialize build.astro after typecheck.astro and resolve node from toolroom receipt by @willemkokke
- Detect cancelled shards under gate and add 4-tier PR CI narrowing by @willemkokke
- Scope extension.toml scans and cascade root tests/coverage defaults by @willemkokke

### Changed

- Rename toolroom-store to toolroom-env and toolroom-bench to toolroom-registry by @willemkokke
