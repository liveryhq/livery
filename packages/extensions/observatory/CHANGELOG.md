<!-- Seeded from the changelog extension's seeds at birth; this
     file is the workspace's own. Each release records its entry at
     the top, and an edit stays.
-->
# Changelog

All notable changes to livery-extensions-observatory are documented here. The
format follows [Keep a Changelog](https://keepachangelog.com/), the
project adheres to [Semantic Versioning](https://semver.org/), and
while it is pre-1.0 a minor version may include breaking changes.

## [0.2.0] - 2027-01-01

### Added

- Add piecewise TOML gateway, hermetic verdict execution, and CBOR UnitRow by @willemkokke
- Wire SDK host bindings and migrate 16 extensions by @willemkokke
- Run CI as one matrix of planned legs, and name what a step varies over by @willemkokke

### Fixed

- Stop tests and generation repeating work and waiting on DNS by @willemkokke
- Read pack indexes whole on macOS, ask fewer git processes, and keep tests off the network by @willemkokke

## [0.1.3] - 2026-12-31

### Added

- Add inheritable workspace license and rust-version settings by @willemkokke

## [0.1.2] - 2026-12-28

### Added

- Add Traces tab with embedded Perfetto UI viewer in Observatory by @willemkokke
- Add Run overview track, auto-expand, and fullscreen toggle to Perfetto viewer by @willemkokke
- Persist and share Observatory tab, run, and trace view state in URL hash by @willemkokke

### Fixed

- Remount embedded Perfetto iframe on each trace load by @willemkokke

## [0.1.1] - 2026-12-25

### Added

- Show degraded CI status and degrade/restore runners from Observatory UI by @willemkokke
- Support browser-native PKCE OAuth for GitLab and Gitea in Observatory by @willemkokke
- Extract native manifest edges and stamp manifests only by @willemkokke
- Make Observatory build stateless with authenticated live fetch and error states by @willemkokke
- Support optional package contracts, mutating verbs, and root-extension births by @willemkokke
- Mirror inheritable package policy keys into subtrees by @willemkokke
- Retire per-package extensions and prune member contracts by @willemkokke

### Fixed

- Bundle conformance specs, clear sealed tool views, and harden isolated wheel tests by @willemkokke

## [0.1.0] - 2026-12-21

### Added

- Add CI & queue observatory, interactive docs flowchart, and observatory.livery.sh target by @willemkokke
- External uv cache key, build-task narrowing, PR titles, docked inspector, and anchored header by @willemkokke
- Enable GitHub App automation and Observatory OAuth Worker by @willemkokke
- Adopt 0.1.0 baseline, Cargo pre-1.0 bumps, and SemVer caret bounds by @willemkokke

### Fixed

- Include [[depends]] test dirs in isolated wheel and verify runs by @willemkokke

## [0.0.0]

### Added

- Package born from the workshop template.
