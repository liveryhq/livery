# Changelog

## [0.0.1] - 2026-12-03

### Fixed

- Each conan call runs in a temp directory of its own by @willemkokke
- The repository moves to the liveryhq organization, and its site and tool index to livery.willem.net ([#1861](https://github.com/liveryhq/livery/pull/1861)) by @willemkokke

### Changed

- The base's last conan code moves to conan's declaration by @willemkokke

## [0.0.0] - 2026-10-17

### Fixed

- The release rehearsal passes and leaves its tree as it found it by @willemkokke
- The extensions' entry modules carry their version, and rehearsals check it by @willemkokke
- A dispatch test runs as a CI run, and real-conan tests keep short homes by @willemkokke

### Changed

- The conan extension leaves the workshop wheel for its own distribution, livery-extensions-conan by @willemkokke
- The cpp extension leaves the workshop wheel for its own distribution, livery-extensions-cpp by @willemkokke

