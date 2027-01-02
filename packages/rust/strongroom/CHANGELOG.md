<!-- Seeded from the changelog extension's seeds at birth; this
     file is the workspace's own. Each release records its entry at
     the top, and an edit stays.
-->
# Changelog

All notable changes to livery-strongroom are documented here. The
format follows [Keep a Changelog](https://keepachangelog.com/), the
project adheres to [Semantic Versioning](https://semver.org/), and
while it is pre-1.0 a minor version may include breaking changes.

## [0.2.0] - 2027-01-02

### Added

- Cut large files like FastCDC 2020, nest their recipes and pack their chunks by @willemkokke
- Describe the strongroom's CBOR formats in CDDL by @willemkokke

### Fixed

- Fetch the chunks of a file together and save them in packs by @willemkokke
- Merge versions of one batch from their common ancestor by @willemkokke

### Changed

- Keep only the names that a user of the crate needs public by @willemkokke

## [0.1.0] - 2027-01-01

### Added

- Add livery-strongroom crate, wasm32 target stdlib, and toolroom extends overlays by @willemkokke
