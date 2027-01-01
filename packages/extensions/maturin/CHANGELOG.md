<!-- Seeded from the changelog extension's seeds at birth; this
     file is the workspace's own. Each release records its entry at
     the top, and an edit stays.
-->
# Changelog

All notable changes to livery-extensions-maturin are documented here. The
format follows [Keep a Changelog](https://keepachangelog.com/), the
project adheres to [Semantic Versioning](https://semver.org/), and
while it is pre-1.0 a minor version may include breaking changes.

## [0.3.0] - 2027-01-01

### Added

- Narrow CI root attribution and provider reach, add Windows ReFS zero-copy, and fast-path pages by @willemkokke
- Add piecewise TOML gateway, hermetic verdict execution, and CBOR UnitRow by @willemkokke
- Wire SDK host bindings and migrate 16 extensions by @willemkokke
- Build maturin wheels with zig instead of cibuildwheel by @willemkokke

### Fixed

- Read the state store in one trip, parse each source once, and stop tests waiting on dead ports by @willemkokke

### Changed

- Run each platform's wheel build test on that platform by @willemkokke

## [0.2.0] - 2026-12-31

### Added

- Adopt 8-host ABI taxonomy, ELF inspection, and unified Requirement by @willemkokke
- Replace JSON state files with atomic state.cbor, delete legacy shims, and add arm64 PE trampoline by @willemkokke
- Add maturin Python wrapper at packages/python/cbor by @willemkokke
- Declare LLVM_PROFILE_FILE={devnull} in maturin extension by @willemkokke
- Pin manylinux_2_28 floor and use host maturin builds on local macOS desks by @willemkokke

### Fixed

- Inline standalone workspace lints and isolate concurrent stubtest caches by @willemkokke
- Preserve musllinux skip default in maturin.wheels by @willemkokke

### Changed

- Move PyO3 pymethods coverage stub filter from coverage to maturin by @willemkokke

## [0.1.6] - 2026-12-29

### Added

- Tighten test-dependent narrowing, glob cooldown discovery, and verdict 429 wait by @willemkokke
- Add inheritable workspace license and rust-version settings by @willemkokke

### Fixed

- Scope rust_env to target packages and parse uv.lock in _locked_workshop by @willemkokke

## [0.1.5] - 2026-12-28

### Added

- Split livery-tools and consolidate livery-toolroom by @willemkokke

### Changed

- Retire Toolenv for Env and migrate .toolenv to .toolroom by @willemkokke

## [0.1.4] - 2026-12-26

### Fixed

- Exclude lockfile in cargo package and prune workspace Cargo.lock in isolated builds by @willemkokke

## [0.1.3] - 2026-12-25

### Fixed

- Hash editable binaries in stamp and silence build-script profraw leaks by @willemkokke

## [0.1.2] - 2026-12-25

### Fixed

- Order editable builds before pytest and exclude build.rs from coverage by @willemkokke

## [0.1.1] - 2026-12-25

### Fixed

- Align live test crate identity and run 3.14 live legs on CI by @willemkokke
- Support contractless Tier-1 publish and forge sparse prove by @willemkokke

## [0.1.0] - 2026-12-25

### Added

- Add maturin extension for Rust Python modules by @willemkokke
- Add manifest markers, package.detect, and package.identity by @willemkokke
- Support optional package contracts, mutating verbs, and root-extension births by @willemkokke
- Mirror inheritable package policy keys into subtrees by @willemkokke
- Retire per-package extensions and prune member contracts by @willemkokke

### Fixed

- Enforce strict toolenv receipts and minimal toolroom requires by @willemkokke
