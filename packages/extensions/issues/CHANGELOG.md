# Changelog

All notable changes to livery-extensions-issues are documented here.

## [0.2.4] - 2027-01-01

## [0.2.3] - 2026-12-31

### Added

- Add inheritable workspace license and rust-version settings by @willemkokke

## [0.2.2] - 2026-12-28

### Added

- Split livery-tools and consolidate livery-toolroom by @willemkokke

## [0.2.1] - 2026-12-25

### Added

- Add event-agnostic _plan, retire PR runner model, and fix skipped-check dedupe by @willemkokke
- Extract native manifest edges and stamp manifests only by @willemkokke
- Retire per-package extensions and prune member contracts by @willemkokke

## [0.2.0] - 2026-12-21

### Added

- Enforce single global run-mode spelling and annotate task effects by @willemkokke
- Add extension tags, extensions.livery.sh, and split-pane tools-site by @willemkokke
- Add livery-ci compiler, platform-neutral scoping, and typed GitLab inputs by @willemkokke
- External uv cache key, build-task narrowing, PR titles, docked inspector, and anchored header by @willemkokke
- Adopt 0.1.0 baseline, Cargo pre-1.0 bumps, and SemVer caret bounds by @willemkokke

### Changed

- Raise issues coverage to 100% by @willemkokke

## [0.1.1] - 2026-12-17

### Fixed

- Hash-pin Tier 1 jobs and harden isolated runtimes by @willemkokke
- Clear leaked lazy _EXPORTS entries after monkeypatch teardown by @willemkokke

## [0.1.0] - 2026-12-17

### Changed

- Finish point to trigger rename and retire seeds by @willemkokke

## [0.0.0] - 2026-12-13

### Added

- Extract optional work-tracking into packages/extensions/issues by @willemkokke
- Extract ci.e2e loop and trunk+PR workflow extension ([#2064](https://github.com/liveryhq/livery/pull/2064)) by @willemkokke
- Harden merge queue, pin expected_head, settle mergeability, and clean up Wave 3 debt ([#2069](https://github.com/liveryhq/livery/pull/2069)) by @willemkokke
- Add urgent queue priority, label-time FIFO, and bypass-queue recovery merge ([#2076](https://github.com/liveryhq/livery/pull/2076)) by @willemkokke
- Add remote PR start, configurable worktree home, and status board by @willemkokke
- Consolidate rebase modes, add commit --amend, and polish submit by @willemkokke

### Fixed

- Mark start serial for chdir and pass worktree root to launch_shell by @willemkokke
- Scope extension.toml scans and cascade root tests/coverage defaults by @willemkokke
