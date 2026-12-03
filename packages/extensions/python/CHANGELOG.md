# Changelog

## [0.1.0] - 2026-12-03

### Added

- A change to a pytest plugin reruns every suite pytest runs by @willemkokke
- Pytest refuses direct runs without --as-livery and configures VS Code by @willemkokke
- Unify step inputs over named sets, categories, and channels by @willemkokke
- Record per-item test reads with .pth observer hook and per-file runner by @willemkokke

### Fixed

- The repository moves to the liveryhq organization, and its site and tool index to livery.willem.net ([#1861](https://github.com/liveryhq/livery/pull/1861)) by @willemkokke
- Omit default test directories when pytest arguments name explicit targets by @willemkokke

### Changed

- The base's last conan code moves to conan's declaration by @willemkokke
- The moved extensions' coverage floors go back to 100 by @willemkokke
- Pin each root's public surface once in its own package tests by @willemkokke

## [0.0.0] - 2026-10-17

### Fixed

- The release rehearsal passes and leaves its tree as it found it by @willemkokke
- The extensions' entry modules carry their version, and rehearsals check it by @willemkokke

### Changed

- Python leaves the workshop wheel, which now ships the base alone by @willemkokke

