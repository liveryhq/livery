<!-- Seeded from the changelog extension's seeds at birth; this
     file is the workspace's own. Each release records its entry at
     the top, and an edit stays.
-->
# Changelog

All notable changes to livery-rust-os are documented here. The
format follows [Keep a Changelog](https://keepachangelog.com/), the
project adheres to [Semantic Versioning](https://semver.org/), and
while it is pre-1.0 a minor version may include breaking changes.

## [0.1.1] - 2027-01-01

### Added

- Add livery-strongroom crate, wasm32 target stdlib, and toolroom extends overlays by @willemkokke

### Changed

- Explain what livery-cbor and livery-os are for by @willemkokke

## [0.1.0] - 2026-12-31

### Added

- Add livery-os foundation crate with atomic, io, host, and qos primitives by @willemkokke
- Add clone, seal, and PID-reuse-safe lock primitives to livery-os by @willemkokke
- Harden OS primitives, add UtcTimestamp, and align public API by @willemkokke
