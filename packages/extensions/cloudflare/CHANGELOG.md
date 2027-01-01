<!-- Seeded from the changelog extension's seeds at birth; this
     file is the workspace's own. Each release records its entry at
     the top, and an edit stays.
-->
# Changelog

All notable changes to livery-extensions-cloudflare are documented here. The
format follows [Keep a Changelog](https://keepachangelog.com/), the
project adheres to [Semantic Versioning](https://semver.org/), and
while it is pre-1.0 a minor version may include breaking changes.

## [0.5.1] - 2027-01-01

### Added

- Seal compact core pack and per-tool surface packs and filter R2 control files by @willemkokke
- Wire SDK host bindings and migrate 16 extensions by @willemkokke

### Fixed

- Stop tests and generation repeating work and waiting on DNS by @willemkokke
- Read the state store in one trip, parse each source once, and stop tests waiting on dead ports by @willemkokke

## [0.5.0] - 2026-12-31

### Added

- Tighten test-dependent narrowing, glob cooldown discovery, and verdict 429 wait by @willemkokke
- Add inheritable workspace license and rust-version settings by @willemkokke
- Switch signed index envelopes to pointer.cbor and keys.cbor by @willemkokke

## [0.4.2] - 2026-12-28

## [0.4.1] - 2026-12-25

### Added

- Extract native manifest edges and stamp manifests only by @willemkokke
- Retire per-package extensions and prune member contracts by @willemkokke

## [0.4.0] - 2026-12-21

### Added

- Enforce single global run-mode spelling and annotate task effects by @willemkokke
- Add dry-run write fences, SSH footman.run routing, and offline AST task-effect disprover by @willemkokke
- Add extension tags, extensions.livery.sh, and split-pane tools-site by @willemkokke
- Add livery-ci compiler, platform-neutral scoping, and typed GitLab inputs by @willemkokke
- Compile workflows via livery-ci, add dynamic plan/static/test, and raise forge to 100% coverage by @willemkokke
- Enable GitHub App automation and Observatory OAuth Worker by @willemkokke
- Adopt 0.1.0 baseline, Cargo pre-1.0 bumps, and SemVer caret bounds by @willemkokke

## [0.3.0] - 2026-12-17

### Added

- Support scheduled destinations with build-task and host filters by @willemkokke

### Fixed

- Hash-pin Tier 1 jobs and harden isolated runtimes by @willemkokke

## [0.2.0] - 2026-12-17

### Changed

- Finish point to trigger rename and retire seeds by @willemkokke
- Remove legacy config refusals, compat wrappers, and root release manifest by @willemkokke

## [0.1.0] - 2026-12-15

### Added

- Build package destination artifacts on merge and honour degraded runners on queue batches by @willemkokke

## [0.0.0] - 2026-12-13

### Added

- Add pure-stdlib Cloudflare R2 destination extension by @willemkokke
- Add Workers Static Assets and Pages Direct Upload destinations by @willemkokke
- Add disposable lodges, workshop-config, and Forge.admin by @willemkokke
- Migrate deploy extensions onto destinations seam by @willemkokke
- Govern extension environments with stale cleanup, rename ci.trigger, add push-paths/retention-days and dynamic trigger completion by @willemkokke
- Add concurrent R2 uploads, keep-alive pooling, and transient retries by @willemkokke

### Fixed

- Resolve Windows lodge conformance, launchers, Git Bash PATH, and CI runner issues by @willemkokke
- Scope extension.toml scans and cascade root tests/coverage defaults by @willemkokke

### Changed

- Tighten narrowing read-sets and complete Phase 5 audit by @willemkokke
