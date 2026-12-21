# Changelog

## [0.3.0] - 2026-12-21

### Added

- Add extension tags, extensions.livery.sh, and split-pane tools-site by @willemkokke
- CI speed Wave 1 (P1, P3, P5) by @willemkokke
- Add livery-ci compiler, platform-neutral scoping, and typed GitLab inputs by @willemkokke
- Compile workflows via livery-ci, add dynamic plan/static/test, and raise forge to 100% coverage by @willemkokke
- Adopt 0.1.0 baseline, Cargo pre-1.0 bumps, and SemVer caret bounds by @willemkokke

## [0.2.0] - 2026-12-17

### Changed

- Finish point to trigger rename and retire seeds by @willemkokke

## [0.1.1] - 2026-12-14

### Fixed

- Skip source AST scans for queries, composition, and install checks by @willemkokke

## [0.1.0] - 2026-12-13

### Added

- Enable per-item test selection across remaining packages by @willemkokke
- Replace step/file replaces/deletes with typed outputs by @willemkokke
- Unify seeds and templates into written-once fragments and presets by @willemkokke
- Extract ci.e2e loop and trunk+PR workflow extension ([#2064](https://github.com/liveryhq/livery/pull/2064)) by @willemkokke
- Harden merge queue, pin expected_head, settle mergeability, and clean up Wave 3 debt ([#2069](https://github.com/liveryhq/livery/pull/2069)) by @willemkokke
- Make registry kinds extension-declared and protocol-open by @willemkokke
- Add verified release-asset manifests and multi-target release waves by @willemkokke

### Fixed

- Scope extension.toml scans and cascade root tests/coverage defaults by @willemkokke

### Changed

- Rename toolroom-store to toolroom-env and toolroom-bench to toolroom-registry by @willemkokke
- Tighten narrowing read-sets and complete Phase 5 audit by @willemkokke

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
