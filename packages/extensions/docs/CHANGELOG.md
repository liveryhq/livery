# Changelog

## [0.1.0] - 2026-12-03

### Added

- Replace claude extension with configurable agents extension by @willemkokke
- Unify step inputs over named sets, categories, and channels by @willemkokke

### Fixed

- The repository moves to the liveryhq organization, and its site and tool index to livery.willem.net ([#1861](https://github.com/liveryhq/livery/pull/1861)) by @willemkokke

### Changed

- The moved extensions' coverage floors go back to 100 by @willemkokke
- Pin each root's public surface once in its own package tests by @willemkokke
- Guard monorepo zensical_config test when workspace extensions are absent by @willemkokke

## [0.0.0] - 2026-10-17

### Fixed

- The extensions' entry modules carry their version, and rehearsals check it by @willemkokke

### Changed

- The docs extension leaves the workshop's wheel for livery-extensions-docs by @willemkokke
- The coverage extension leaves the workshop wheel for its own distribution, livery-extensions-coverage, taking Pygments with it by @willemkokke
- The nanobind extension leaves the workshop wheel for its own distribution, livery-extensions-nanobind by @willemkokke
- The conan extension leaves the workshop wheel for its own distribution, livery-extensions-conan by @willemkokke
- The cpp extension leaves the workshop wheel for its own distribution, livery-extensions-cpp by @willemkokke
- Python leaves the workshop wheel, which now ships the base alone by @willemkokke

