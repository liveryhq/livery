# Changelog

All notable changes to this package will be documented in this file.

## [0.3.1] - 2027-01-01

### Added

- Narrow CI root attribution and provider reach, add Windows ReFS zero-copy, and fast-path pages by @willemkokke

### Fixed

- Stop tests and generation repeating work and waiting on DNS by @willemkokke
- Read pack indexes whole on macOS, ask fewer git processes, and keep tests off the network by @willemkokke
- Read the state store in one trip, parse each source once, and stop tests waiting on dead ports by @willemkokke

## [0.3.0] - 2026-12-31

### Added

- Add inheritable workspace license and rust-version settings by @willemkokke
- Adopt 8-host ABI taxonomy, ELF inspection, and unified Requirement by @willemkokke
- Replace JSON state files with atomic state.cbor, delete legacy shims, and add arm64 PE trampoline by @willemkokke

## [0.2.3] - 2026-12-28

### Added

- Split livery-tools and consolidate livery-toolroom by @willemkokke

### Changed

- Retire Toolenv for Env and migrate .toolenv to .toolroom by @willemkokke

## [0.2.2] - 2026-12-26

### Added

- Add persistent, ephemeral, and mixed runner cache modes by @willemkokke

## [0.2.1] - 2026-12-25

### Added

- Add event-agnostic _plan, retire PR runner model, and fix skipped-check dedupe by @willemkokke
- Extract native manifest edges and stamp manifests only by @willemkokke
- Retire per-package extensions and prune member contracts by @willemkokke

## [0.2.0] - 2026-12-21

### Added

- Enforce single global run-mode spelling and annotate task effects by @willemkokke
- Compile workflows via livery-ci, add dynamic plan/static/test, and raise forge to 100% coverage by @willemkokke
- Adopt 0.1.0 baseline, Cargo pre-1.0 bumps, and SemVer caret bounds by @willemkokke

### Changed

- Raise toolroom and lodge coverage to 100% by @willemkokke

## [0.1.1] - 2026-12-17

### Fixed

- Isolate local lodges with allowlist env, random passwords, and loopback binds (Phase S5) by @willemkokke

## [0.1.0] - 2026-12-17

### Changed

- Delete 6 leftover verbs and collapse redundant update and pages wrappers by @willemkokke

## [0.0.4] - 2026-12-15

### Fixed

- Mirror Git LFS objects when populating a lodge by @willemkokke

## [0.0.3] - 2026-12-15

### Fixed

- Lodge URL mirror refspecs + LFS server, and fresh-clone venv extension discovery by @willemkokke

## [0.0.2] - 2026-12-15

### Fixed

- Lodge auth/worktree env, changelog+rumdl, astro/clang-tidy/skbuild presets by @willemkokke

## [0.0.1] - 2026-12-13

### Added

- Add disposable lodges, workshop-config, and Forge.admin by @willemkokke
- Add lodge DX verbs and fix live dogfooding issues by @willemkokke
- Make registry kinds extension-declared and protocol-open by @willemkokke
- Add local deploy folder sink wiring and static preview server by @willemkokke
- Add platform-runners mapping, optional-runners, and per-package runner routing by @willemkokke

### Fixed

- Whitelist GitLab monitoring probes and fall back to /users/sign_in by @willemkokke
- Resolve Windows lodge conformance, launchers, Git Bash PATH, and CI runner issues by @willemkokke
- Scope extension.toml scans and cascade root tests/coverage defaults by @willemkokke

### Changed

- Eliminate lodge test narrowing inefficiencies ([#2118](https://github.com/liveryhq/livery/pull/2118)) by @willemkokke
