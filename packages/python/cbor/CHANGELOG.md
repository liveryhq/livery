<!-- Seeded from the changelog extension's seeds at birth; this
     file is the workspace's own. Each release records its entry at
     the top, and an edit stays.
-->
# Changelog

All notable changes to livery-cbor are documented here. The
format follows [Keep a Changelog](https://keepachangelog.com/), the
project adheres to [Semantic Versioning](https://semver.org/), and
while it is pre-1.0 a minor version may include breaking changes.

## [0.1.0] - 2026-12-31

### Added

- Add maturin Python wrapper at packages/python/cbor by @willemkokke
- Shrink public API and align naming conventions by @willemkokke

### Fixed

- Quote memoryview[int] TypeAlias values for Python 3.11 runtime compatibility by @willemkokke
- Bound nested container allocations, fuse WalkReader, and add Value move extractors by @willemkokke

### Changed

- Unwrap max-depth CBOR fixtures iteratively for Python 3.11 by @willemkokke
