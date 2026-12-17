# Changelog

All notable changes to livery-extensions-issues are documented here.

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
