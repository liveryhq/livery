# Changelog

## [0.6.1] - 2026-12-17

### Fixed

- Harden forge credentials and gate-enforce security.check (Phase S3) by @willemkokke

## [0.6.0] - 2026-12-17

### Changed

- Finish point to trigger rename and retire seeds by @willemkokke

## [0.5.0] - 2026-12-15

### Added

- Fail guaranteed 100%-floor misses locally and scrub CI env by @willemkokke

## [0.4.0] - 2026-12-15

### Added

- Scale monorepo state store, configs, multi-root layouts, and sparse checkouts by @willemkokke

### Fixed

- Honour test-routes in isolated wheel tests and handle non-runtime packages in Tier-1 publish by @willemkokke

## [0.3.0] - 2026-12-15

### Added

- Add scalability notes, examples plan, gitea SSH workshop-config fix, and unified dependencies cooldown by @willemkokke

## [0.2.2] - 2026-12-14

### Fixed

- Filter dist dotfiles, pin host wheel Python, refresh release driver, set toolroom User-Agent, and clarify birth queue diagnostic by @willemkokke

## [0.2.1] - 2026-12-14

### Fixed

- Skip source AST scans for queries, composition, and install checks by @willemkokke

## [0.2.0] - 2026-12-13

### Added

- Add per-package test selection switch and scheduled escape audit by @willemkokke
- Enable per-item test selection across remaining packages by @willemkokke
- Extract Toolenv to .toolenv/ and move Python stubs to toolroom by @willemkokke
- Rename nightly to scheduled, ci.schedule to ci.tasks, and points to triggers by @willemkokke
- Freeze split index format, immutability, rename, and Ed25519 signing by @willemkokke
- Replace step/file replaces/deletes with typed outputs by @willemkokke
- Unify seeds and templates into written-once fragments and presets by @willemkokke
- Add forge identities, credential verbs, pages extension, and unified registries ([#2062](https://github.com/liveryhq/livery/pull/2062)) by @willemkokke
- Extract ci.e2e loop and trunk+PR workflow extension ([#2064](https://github.com/liveryhq/livery/pull/2064)) by @willemkokke
- Harden merge queue, pin expected_head, settle mergeability, and clean up Wave 3 debt ([#2069](https://github.com/liveryhq/livery/pull/2069)) by @willemkokke
- Auto-discover 1Password SSH agent in index.delegate and add lint.path-sort guard by @willemkokke
- Add worker cap, cgroup quota, BLAS pinning, and selection=off CI path by @willemkokke
- Make registry kinds extension-declared and protocol-open by @willemkokke
- Add verified release-asset manifests and multi-target release waves by @willemkokke

### Fixed

- Support named uv index auth and basic credentials for private PyPI by @willemkokke
- Resolve Windows lodge conformance, launchers, Git Bash PATH, and CI runner issues by @willemkokke
- Declare base python bootstrap registry and fix isolated wheel test guards by @willemkokke
- Fix Tier-1 isolated publish and isolated wheel tests by @willemkokke
- Scope extension.toml scans and cascade root tests/coverage defaults by @willemkokke

### Changed

- Split checkout-wide invariant tests to shrink narrowing blast radius by @willemkokke
- Inject synthetic installed metadata in declared-imports unit tests by @willemkokke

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
