<!-- Seeded from the changelog extension's seeds at birth; this
     file is the workspace's own. Each release records its entry at
     the top, and an edit stays.
-->
# Changelog

All notable changes to livery-os are documented here. The
format follows [Keep a Changelog](https://keepachangelog.com/), the
project adheres to [Semantic Versioning](https://semver.org/), and
while it is pre-1.0 a minor version may include breaking changes.

## [0.1.0] - 2026-12-31

### Added

- Add maturin Python wrapper at packages/python/os by @willemkokke
- Harden OS primitives, add UtcTimestamp, and align public API by @willemkokke

### Fixed

- Quote memoryview[int] TypeAlias values for Python 3.11 runtime compatibility by @willemkokke
