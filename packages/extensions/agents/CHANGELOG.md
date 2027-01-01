<!-- Seeded from the changelog extension's seeds at birth; this
     file is the workspace's own. Each release records its entry at
     the top, and an edit stays.
-->
# Changelog

All notable changes to livery-extensions-agents are documented here. The
format follows [Keep a Changelog](https://keepachangelog.com/), the
project adheres to [Semantic Versioning](https://semver.org/), and
while it is pre-1.0 a minor version may include breaking changes.

## [0.2.5] - 2027-01-01

### Added

- Wire SDK host bindings and migrate 16 extensions by @willemkokke

### Fixed

- Read the state store in one trip, parse each source once, and stop tests waiting on dead ports by @willemkokke

## [0.2.4] - 2026-12-31

### Added

- Add inheritable workspace license and rust-version settings by @willemkokke

## [0.2.3] - 2026-12-28

## [0.2.2] - 2026-12-25

### Added

- Extract native manifest edges and stamp manifests only by @willemkokke
- Retire per-package extensions and prune member contracts by @willemkokke

## [0.2.1] - 2026-12-21

### Added

- Add extension tags, extensions.livery.sh, and split-pane tools-site by @willemkokke
- Adopt 0.1.0 baseline, Cargo pre-1.0 bumps, and SemVer caret bounds by @willemkokke

### Changed

- Record plan phase status and audits per phase to avoid queue conflicts by @willemkokke

## [0.2.0] - 2026-12-17

### Changed

- Finish point to trigger rename and retire seeds by @willemkokke
- Remove dead names and fix stale shipped text and docs by @willemkokke

## [0.1.0] - 2026-12-13

### Added

- Enable per-item test selection across remaining packages by @willemkokke
- Unify seeds and templates into written-once fragments and presets by @willemkokke
- Enforce global fm -C handoff in agent docs and PreToolUse hook by @willemkokke
- Harden merge queue, pin expected_head, settle mergeability, and clean up Wave 3 debt ([#2069](https://github.com/liveryhq/livery/pull/2069)) by @willemkokke

### Fixed

- Scope extension.toml scans and cascade root tests/coverage defaults by @willemkokke

## [0.0.0] - 2026-12-03

### Added

- Replace claude extension with configurable agents extension by @willemkokke
