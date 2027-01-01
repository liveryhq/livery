<!-- Seeded from the changelog extension's seeds at birth; this
     file is the workspace's own. Each release records its entry at
     the top, and an edit stays.
-->
# Changelog

All notable changes to livery-rust-cbor are documented here. The
format follows [Keep a Changelog](https://keepachangelog.com/), the
project adheres to [Semantic Versioning](https://semver.org/), and
while it is pre-1.0 a minor version may include breaking changes.

## [0.4.1] - 2027-01-01

### Changed

- Explain what livery-cbor and livery-os are for by @willemkokke

## [0.4.0] - 2026-12-31

### Added

- Move cbor spec to rust crate and add ConstWriter by @willemkokke
- Shrink public API and align naming conventions by @willemkokke

### Fixed

- Bound nested container allocations, fuse WalkReader, and add Value move extractors by @willemkokke

## [0.3.1] - 2026-12-30

### Added

- Move cbor spec to rust crate and add ConstWriter by @willemkokke

### Fixed

- Bound nested container allocations, fuse WalkReader, and add Value move extractors by @willemkokke

## [0.3.0] - 2026-12-29

### Added

- Add pure-core split, slice writer, WalkReader, and maturin playbook by @willemkokke

## [0.2.0] - 2026-12-29

### Added

- Add inheritable workspace license and rust-version settings by @willemkokke
- Add hermetic Kani verifier extension and livery-cbor formal proofs by @willemkokke
- Add zero-allocation Reader, Writer, and encoded_len by @willemkokke

### Fixed

- Isolate thread-local allocation counters in zero_alloc test by @willemkokke

## [0.1.0] - 2026-12-28

### Added

- Add livery-cbor crate and onboard Cargo workspace by @willemkokke
