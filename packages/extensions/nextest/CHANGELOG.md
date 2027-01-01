<!-- Seeded from the changelog extension's seeds at birth; this
     file is the workspace's own. Each release records its entry at
     the top, and an edit stays.
-->
# Changelog

All notable changes to livery-extensions-nextest are documented here. The
format follows [Keep a Changelog](https://keepachangelog.com/), the
project adheres to [Semantic Versioning](https://semver.org/), and
while it is pre-1.0 a minor version may include breaking changes.

## [0.3.0] - 2027-01-01

### Added

- Wire SDK host bindings and migrate 16 extensions by @willemkokke
- Give unit steps one engine and proofs one backend interface by @willemkokke
- Run CI as one matrix of planned legs, and name what a step varies over by @willemkokke

### Changed

- List the state store's remote, the files and the diff once per CI plan, and read a coverage record at one commit by @willemkokke

## [0.2.0] - 2026-12-31

### Added

- Replace JSON state files with atomic state.cbor, delete legacy shims, and add arm64 PE trampoline by @willemkokke

### Changed

- Move PyO3 pymethods coverage stub filter from coverage to maturin by @willemkokke

## [0.1.2] - 2026-12-29

### Added

- Add livery-cbor crate and onboard Cargo workspace by @willemkokke
- Add inheritable workspace license and rust-version settings by @willemkokke
- Add Rust architecture note, agent rules, and pipeline speed defaults by @willemkokke

### Fixed

- Scope rust_env to target packages and parse uv.lock in _locked_workshop by @willemkokke

## [0.1.1] - 2026-12-28

### Added

- Split livery-tools and consolidate livery-toolroom by @willemkokke

### Fixed

- Include unskipped leg packages and dependency closure build tools in leg_tool_subset by @willemkokke
- Declare livery-extensions-docs in test dependency group by @willemkokke
- Declare livery-extensions-docs in wheel test extra by @willemkokke

### Changed

- Retire Toolenv for Env and migrate .toolenv to .toolroom by @willemkokke

## [0.1.0] - 2026-12-25

### Added

- Add rustfmt, clippy, nextest, build.cargo, and lint.rustdoc gate steps by @willemkokke
- Share LLVM coverage reducer and add Rust coverage by @willemkokke
- Add event-agnostic _plan, retire PR runner model, and fix skipped-check dedupe by @willemkokke
- Extract native manifest edges and stamp manifests only by @willemkokke
- Enforce hermetic read-reach and zero checkout writes by @willemkokke
- Polyglot sub-targets, piece splitter, and mtime cache by @willemkokke
- Support optional package contracts, mutating verbs, and root-extension births by @willemkokke
- Retire per-package extensions and prune member contracts by @willemkokke
- Add Store.drop, toolroom drop, and fm toolroom.drop by @willemkokke

### Fixed

- Enforce strict toolenv receipts and minimal toolroom requires by @willemkokke
