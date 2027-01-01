<!-- Seeded from the changelog extension's seeds at birth; this
     file is the workspace's own. Each release records its entry at
     the top, and an edit stays.
-->
# Changelog

All notable changes to livery-extensions-clippy are documented here. The
format follows [Keep a Changelog](https://keepachangelog.com/), the
project adheres to [Semantic Versioning](https://semver.org/), and
while it is pre-1.0 a minor version may include breaking changes.

## [0.3.0] - 2027-01-01

### Added

- Retire _fragments.py and convert 7 extensions to zero-LOC config-only by @willemkokke
- Add livery-strongroom crate, wasm32 target stdlib, and toolroom extends overlays by @willemkokke
- Run CI as one matrix of planned legs, and name what a step varies over by @willemkokke

## [0.2.0] - 2026-12-31

### Added

- Replace JSON state files with atomic state.cbor, delete legacy shims, and add arm64 PE trampoline by @willemkokke

## [0.1.2] - 2026-12-29

### Added

- Add inheritable workspace license and rust-version settings by @willemkokke
- Add Rust architecture note, agent rules, and pipeline speed defaults by @willemkokke

### Fixed

- Scope rust_env to target packages and parse uv.lock in _locked_workshop by @willemkokke

## [0.1.1] - 2026-12-28

### Added

- Split livery-tools and consolidate livery-toolroom by @willemkokke

### Changed

- Retire Toolenv for Env and migrate .toolenv to .toolroom by @willemkokke

## [0.1.0] - 2026-12-25

### Added

- Add rustfmt, clippy, nextest, build.cargo, and lint.rustdoc gate steps by @willemkokke
- Share LLVM coverage reducer and add Rust coverage by @willemkokke
- Extract native manifest edges and stamp manifests only by @willemkokke
- Enforce hermetic read-reach and zero checkout writes by @willemkokke
- Polyglot sub-targets, piece splitter, and mtime cache by @willemkokke
- Retire per-package extensions and prune member contracts by @willemkokke
