<!-- Seeded from the changelog extension's seeds at birth; this
     file is the workspace's own. Each release records its entry at
     the top, and an edit stays.
-->
# Changelog

All notable changes to livery-extensions-ssh are documented here. The
format follows [Keep a Changelog](https://keepachangelog.com/), the
project adheres to [Semantic Versioning](https://semver.org/), and
while it is pre-1.0 a minor version may include breaking changes.

## [0.3.4] - 2027-01-01

### Added

- Narrow CI root attribution and provider reach, add Windows ReFS zero-copy, and fast-path pages by @willemkokke
- Add piecewise TOML gateway, hermetic verdict execution, and CBOR UnitRow by @willemkokke
- Wire SDK host bindings and migrate 16 extensions by @willemkokke

## [0.3.3] - 2026-12-31

### Added

- Add inheritable workspace license and rust-version settings by @willemkokke

## [0.3.2] - 2026-12-28

## [0.3.1] - 2026-12-25

### Added

- Extract native manifest edges and stamp manifests only by @willemkokke
- Retire per-package extensions and prune member contracts by @willemkokke

## [0.3.0] - 2026-12-21

### Added

- Enforce single global run-mode spelling and annotate task effects by @willemkokke
- Add dry-run write fences, SSH footman.run routing, and offline AST task-effect disprover by @willemkokke
- Add extension tags, extensions.livery.sh, and split-pane tools-site by @willemkokke
- Compile workflows via livery-ci, add dynamic plan/static/test, and raise forge to 100% coverage by @willemkokke
- Adopt 0.1.0 baseline, Cargo pre-1.0 bumps, and SemVer caret bounds by @willemkokke

## [0.2.0] - 2026-12-17

### Added

- Support scheduled destinations with build-task and host filters by @willemkokke

### Fixed

- Hash-pin Tier 1 jobs and harden isolated runtimes by @willemkokke

## [0.1.1] - 2026-12-16

### Fixed

- Honor extension enabled=false and deploy.providers on destinations by @willemkokke

## [0.1.0] - 2026-12-15

### Added

- Build package destination artifacts on merge and honour degraded runners on queue batches by @willemkokke

## [0.0.1] - 2026-12-14

### Fixed

- Skip source AST scans for queries, composition, and install checks by @willemkokke

## [0.0.0] - 2026-12-13

### Added

- Add SSH static-site deploy destination extension by @willemkokke

### Fixed

- Fix Tier-1 isolated publish and isolated wheel tests by @willemkokke
- Guard isolated wheel tests in ssh and workflow by @willemkokke
- Scope extension.toml scans and cascade root tests/coverage defaults by @willemkokke
