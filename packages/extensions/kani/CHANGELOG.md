<!-- Seeded from the changelog extension's seeds at birth; this
     file is the workspace's own. Each release records its entry at
     the top, and an edit stays.
-->
# Changelog

All notable changes to livery-extensions-kani are documented here. The
format follows [Keep a Changelog](https://keepachangelog.com/), the
project adheres to [Semantic Versioning](https://semver.org/), and
while it is pre-1.0 a minor version may include breaking changes.

## [0.2.0] - 2027-01-01

### Added

- Wire SDK host bindings and migrate 16 extensions by @willemkokke
- Keep a step out of CI with ci = false, and set it for lint.kani by @willemkokke
- Run CI as one matrix of planned legs, and name what a step varies over by @willemkokke

## [0.1.0] - 2026-12-31

### Added

- Add hermetic Kani verifier extension and livery-cbor formal proofs by @willemkokke
- Replace JSON state files with atomic state.cbor, delete legacy shims, and add arm64 PE trampoline by @willemkokke

### Fixed

- Skip kani on non-linux CI legs and unaffected rust diffs by @willemkokke
