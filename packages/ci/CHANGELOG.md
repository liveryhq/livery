<!-- Seeded from the changelog extension's seeds at birth; this
     file is the workspace's own. Each release records its entry at
     the top, and an edit stays.
-->
# Changelog

All notable changes to livery-ci are documented here. The
format follows [Keep a Changelog](https://keepachangelog.com/), the
project adheres to [Semantic Versioning](https://semver.org/), and
while it is pre-1.0 a minor version may include breaking changes.

## [0.1.5] - 2026-12-31

### Added

- Add inheritable workspace license and rust-version settings by @willemkokke

## [0.1.4] - 2026-12-28

### Fixed

- Name gitlab push pipelines and strip runner API URL env in git-cliff by @willemkokke

## [0.1.3] - 2026-12-26

### Fixed

- Cap GitLab job caches at 4 and harden Gitea uv and toolroom teardown by @willemkokke

## [0.1.2] - 2026-12-26

### Added

- Add extension cache seam and runtime mixed-fleet persistence by @willemkokke

## [0.1.1] - 2026-12-25

### Added

- Add event-agnostic _plan, retire PR runner model, and fix skipped-check dedupe by @willemkokke
- Extract native manifest edges and stamp manifests only by @willemkokke
- Retire per-package extensions and prune member contracts by @willemkokke

## [0.1.0] - 2026-12-21

### Added

- Add livery-ci compiler, platform-neutral scoping, and typed GitLab inputs by @willemkokke
- Compile workflows via livery-ci, add dynamic plan/static/test, and raise forge to 100% coverage by @willemkokke
- Adopt 0.1.0 baseline, Cargo pre-1.0 bumps, and SemVer caret bounds by @willemkokke

### Fixed

- Skip redundant queue dispatches on pending PRs and gate idle queue runs behind zero-checkout precheck by @willemkokke

### Changed

- Assert built-in CI backend capability invariants by @willemkokke

## [0.0.0]

### Added

- Package born from the workshop template.
