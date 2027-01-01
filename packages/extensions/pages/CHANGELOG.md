<!-- Seeded from the changelog extension's seeds at birth; this
     file is the workspace's own. Each release records its entry at
     the top, and an edit stays.
-->
# Changelog

All notable changes to livery-extensions-pages are documented here. The
format follows [Keep a Changelog](https://keepachangelog.com/), the
project adheres to [Semantic Versioning](https://semver.org/), and
while it is pre-1.0 a minor version may include breaking changes.

## [0.2.4] - 2027-01-01

### Added

- Retire _fragments.py and convert 7 extensions to zero-LOC config-only by @willemkokke

## [0.2.3] - 2026-12-31

### Added

- Add inheritable workspace license and rust-version settings by @willemkokke

## [0.2.2] - 2026-12-28

## [0.2.1] - 2026-12-25

### Added

- Extract native manifest edges and stamp manifests only by @willemkokke
- Retire per-package extensions and prune member contracts by @willemkokke

## [0.2.0] - 2026-12-21

### Added

- Enforce single global run-mode spelling and annotate task effects by @willemkokke
- Add extension tags, extensions.livery.sh, and split-pane tools-site by @willemkokke
- Add livery-ci compiler, platform-neutral scoping, and typed GitLab inputs by @willemkokke
- Compile workflows via livery-ci, add dynamic plan/static/test, and raise forge to 100% coverage by @willemkokke
- Adopt 0.1.0 baseline, Cargo pre-1.0 bumps, and SemVer caret bounds by @willemkokke

### Changed

- Raise pages coverage floor to 100% by @willemkokke

## [0.1.1] - 2026-12-17

### Fixed

- Guard gate-dependent merge jobs and decouple selective CI from main-check by @willemkokke

## [0.1.0] - 2026-12-17

### Changed

- Finish point to trigger rename and retire seeds by @willemkokke
- Remove legacy config refusals, compat wrappers, and root release manifest by @willemkokke
- Remove dead names and fix stale shipped text and docs by @willemkokke
- Drop duplicate [docs] publish assertion that fails in isolated wheel tests by @willemkokke

## [0.0.2] - 2026-12-16

### Fixed

- Honor extension enabled=false and deploy.providers on destinations by @willemkokke

## [0.0.1] - 2026-12-16

### Fixed

- Bump Pages GitHub Actions pins to Node 24 (v5) by @willemkokke

## [0.0.0] - 2026-12-13

### Added

- Add forge identities, credential verbs, pages extension, and unified registries ([#2062](https://github.com/liveryhq/livery/pull/2062)) by @willemkokke
- Harden merge queue, pin expected_head, settle mergeability, and clean up Wave 3 debt ([#2069](https://github.com/liveryhq/livery/pull/2069)) by @willemkokke
- Batched merge queue Phase 1 — forge/git primitives and livery-queue/** isolation by @willemkokke
- Add disposable lodges, workshop-config, and Forge.admin by @willemkokke
- Migrate deploy extensions onto destinations seam by @willemkokke
- Govern extension environments with stale cleanup, rename ci.trigger, add push-paths/retention-days and dynamic trigger completion by @willemkokke

### Fixed

- Scope extension.toml scans and cascade root tests/coverage defaults by @willemkokke

### Changed

- Tighten narrowing read-sets and complete Phase 5 audit by @willemkokke
