# Changelog

All notable changes to livery-extensions-rust are documented here. The
format follows [Keep a Changelog](https://keepachangelog.com/), and the
project adheres to [Semantic Versioning](https://semver.org/).

## [0.3.0] - 2027-01-01

### Added

- Narrow CI root attribution and provider reach, add Windows ReFS zero-copy, and fast-path pages by @willemkokke
- Retire _fragments.py and convert 7 extensions to zero-LOC config-only by @willemkokke
- Add piecewise TOML gateway, hermetic verdict execution, and CBOR UnitRow by @willemkokke
- Wire SDK host bindings and migrate 16 extensions by @willemkokke
- Add livery-strongroom crate, wasm32 target stdlib, and toolroom extends overlays by @willemkokke
- Run CI as one matrix of planned legs, and name what a step varies over by @willemkokke
- Build test repositories once per process, and look up a commit without git by @willemkokke

### Fixed

- Read trees, conflicts and commits once, and count a moved privileged file by @willemkokke

## [0.2.0] - 2026-12-31

### Added

- Adopt 8-host ABI taxonomy, ELF inspection, and unified Requirement by @willemkokke
- Replace JSON state files with atomic state.cbor, delete legacy shims, and add arm64 PE trampoline by @willemkokke
- Add maturin Python wrapper at packages/python/cbor by @willemkokke

## [0.1.12] - 2026-12-29

### Added

- Add Rust architecture note, agent rules, and pipeline speed defaults by @willemkokke

## [0.1.11] - 2026-12-28

### Added

- Add inheritable workspace license and rust-version settings by @willemkokke

### Fixed

- Scope docs.rustdoc Conan env to documented crates and ignore verified gate marker by @willemkokke

## [0.1.10] - 2026-12-28

### Fixed

- Scope Conan consumer env to active closure and skip cdylib doctests by @willemkokke

## [0.1.9] - 2026-12-28

### Added

- Split livery-tools and consolidate livery-toolroom by @willemkokke

### Changed

- Retire Toolenv for Env and migrate .toolenv to .toolroom by @willemkokke

## [0.1.8] - 2026-12-26

### Fixed

- Support 2-parent release merge commits and .workshop Conan builds by @willemkokke

## [0.1.7] - 2026-12-26

### Added

- Add blob-map prolly schema and auto-delta compaction by @willemkokke

### Fixed

- Support quoted GitLab jobs, 429 cliff fallback, and Cargo sparse auth fallback by @willemkokke

## [0.1.6] - 2026-12-26

### Added

- Migrate cargo, conan, and uv onto extension cache seam by @willemkokke

### Fixed

- Defer Cargo.lock refresh across multi-crate floor stamps by @willemkokke

## [0.1.5] - 2026-12-26

### Fixed

- Exclude lockfile in cargo package and prune workspace Cargo.lock in isolated builds by @willemkokke

## [0.1.4] - 2026-12-25

### Fixed

- Hash editable binaries in stamp and silence build-script profraw leaks by @willemkokke

## [0.1.3] - 2026-12-25

### Fixed

- Serialize consumer installs and order Cargo cooldown downgrades by @willemkokke

## [0.1.2] - 2026-12-25

### Fixed

- Support contractless Tier-1 publish and forge sparse prove by @willemkokke

## [0.1.1] - 2026-12-25

### Added

- Add rustfmt, clippy, nextest, build.cargo, and lint.rustdoc gate steps by @willemkokke
- Mount themed rustdoc API pages in docs by @willemkokke
- Share Conan consumer helper and support Rust calling C/C++ via Conan by @willemkokke
- Share LLVM coverage reducer and add Rust coverage by @willemkokke
- Add multi-registry Cargo publishing in Tier-1 isolation by @willemkokke
- Extract native manifest edges and stamp manifests only by @willemkokke
- Sub-file piece digesters, interface narrowing, and test-harness isolation by @willemkokke
- Enforce hermetic read-reach and zero checkout writes by @willemkokke
- Polyglot sub-targets, piece splitter, and mtime cache by @willemkokke
- Add rust-c-library preset, Conan cargo rustc packaging, and dual-staticlib refusal by @willemkokke
- Add maturin extension for Rust Python modules by @willemkokke
- Add manifest markers, package.detect, and package.identity by @willemkokke
- Support optional package contracts, mutating verbs, and root-extension births by @willemkokke
- Mirror inheritable package policy keys into subtrees by @willemkokke
- Retire per-package extensions and prune member contracts by @willemkokke

### Fixed

- Enforce strict toolenv receipts and minimal toolroom requires by @willemkokke
- Bundle conformance specs, clear sealed tool views, and harden isolated wheel tests by @willemkokke

## [0.1.0] - 2026-12-21

### Added

- Add multi-archive toolroom overlays, sealed views, and rust toolchain by @willemkokke
- Add neutral lockfile seam and Cargo workspace support by @willemkokke

## [Unreleased]
