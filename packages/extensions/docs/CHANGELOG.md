# Changelog

## [0.8.0] - 2027-01-01

### Added

- Add piecewise TOML gateway, hermetic verdict execution, and CBOR UnitRow by @willemkokke
- Run CI as one matrix of planned legs, and name what a step varies over by @willemkokke

### Fixed

- Stop plans, generation and queue ticks repeating discovery and file reads by @willemkokke

## [0.7.1] - 2026-12-31

### Added

- Tighten test-dependent narrowing, glob cooldown discovery, and verdict 429 wait by @willemkokke
- Add inheritable workspace license and rust-version settings by @willemkokke

## [0.7.0] - 2026-12-28

### Added

- Split livery-tools and consolidate livery-toolroom by @willemkokke

### Changed

- Move module to livery.toolroom_registry by @willemkokke

## [0.6.1] - 2026-12-25

### Added

- Add rustfmt, clippy, nextest, build.cargo, and lint.rustdoc gate steps by @willemkokke
- Mount themed rustdoc API pages in docs by @willemkokke
- Extract native manifest edges and stamp manifests only by @willemkokke
- Enforce hermetic read-reach and zero checkout writes by @willemkokke
- Support optional package contracts, mutating verbs, and root-extension births by @willemkokke
- Mirror inheritable package policy keys into subtrees by @willemkokke
- Retire per-package extensions and prune member contracts by @willemkokke

## [0.6.0] - 2026-12-21

### Added

- Add extension tags, extensions.livery.sh, and split-pane tools-site by @willemkokke
- Add platform-independent step scheduling and cross-OS desk proof reuse by @willemkokke
- Narrow post-merge main CI jobs and fix scheduled test flakes by @willemkokke
- Add livery-ci compiler, platform-neutral scoping, and typed GitLab inputs by @willemkokke
- Compile workflows via livery-ci, add dynamic plan/static/test, and raise forge to 100% coverage by @willemkokke
- Add CI & queue observatory, interactive docs flowchart, and observatory.livery.sh target by @willemkokke
- Adopt 0.1.0 baseline, Cargo pre-1.0 bumps, and SemVer caret bounds by @willemkokke
- Add multi-archive toolroom overlays, sealed views, and rust toolchain by @willemkokke

## [0.5.0] - 2026-12-17

### Added

- Unify site chrome and shared tristate theme across livery.sh by @willemkokke

### Changed

- Finish point to trigger rename and retire seeds by @willemkokke
- Remove legacy config refusals, compat wrappers, and root release manifest by @willemkokke

## [0.4.0] - 2026-12-15

### Added

- Scale monorepo state store, configs, multi-root layouts, and sparse checkouts by @willemkokke

## [0.3.0] - 2026-12-14

### Added

- State-store-deletable main-check, clean queue birth, and plain generated headers by @willemkokke

## [0.2.1] - 2026-12-14

### Fixed

- Skip source AST scans for queries, composition, and install checks by @willemkokke
- Enable navigation.prune and omit private API pages under public docs.members by @willemkokke

## [0.2.0] - 2026-12-13

### Added

- Enable per-item test selection across remaining packages by @willemkokke
- Persist content-addressed Zensical cache per package by @willemkokke
- Add livery-extensions-astro workshop extension by @willemkokke
- Add packages/website Astro landing page for livery.sh by @willemkokke
- Rename nightly to scheduled, ci.schedule to ci.tasks, and points to triggers by @willemkokke
- Add PR queue primitives and local merge queue extension by @willemkokke
- Unify seeds and templates into written-once fragments and presets by @willemkokke
- Extract optional work-tracking into packages/extensions/issues by @willemkokke
- Add forge identities, credential verbs, pages extension, and unified registries ([#2062](https://github.com/liveryhq/livery/pull/2062)) by @willemkokke
- Extract ci.e2e loop and trunk+PR workflow extension ([#2064](https://github.com/liveryhq/livery/pull/2064)) by @willemkokke
- Harden merge queue, pin expected_head, settle mergeability, and clean up Wave 3 debt ([#2069](https://github.com/liveryhq/livery/pull/2069)) by @willemkokke
- Add pure-stdlib Cloudflare R2 destination extension by @willemkokke
- Add tools.livery.sh Astro static index UI by @willemkokke
- Auto-discover 1Password SSH agent in index.delegate and add lint.path-sort guard by @willemkokke
- Batched merge queue Phase 2 — cross-branch proof reuse and batch-aware proved/trees by @willemkokke
- Add disposable lodges, workshop-config, and Forge.admin by @willemkokke
- Add rumdl and typos toolroom records and extensions by @willemkokke
- Add cross-platform launchers extension and executable fragment support by @willemkokke
- Make registry kinds extension-declared and protocol-open by @willemkokke
- Add scikit-build-core extension and python-cmake-library preset by @willemkokke
- Migrate deploy extensions onto destinations seam by @willemkokke
- Add SSH static-site deploy destination extension by @willemkokke

### Fixed

- Stage ssh site publish, retry propagating 404 index reads, and fail closed on unreadable stubs by @willemkokke
- Capitalise unlabelled docs nav labels by @willemkokke
- Fix Tier-1 isolated publish and isolated wheel tests by @willemkokke
- Guard pages extension test in docs isolated wheel suite by @willemkokke
- Scope extension.toml scans and cascade root tests/coverage defaults by @willemkokke

### Changed

- Move tool graphs and docs build state under .workshop and clean root caches by @willemkokke
- Rename toolroom-store to toolroom-env and toolroom-bench to toolroom-registry by @willemkokke
- Split checkout-wide invariant tests to shrink narrowing blast radius by @willemkokke

## [0.1.0] - 2026-12-03

### Added

- Replace claude extension with configurable agents extension by @willemkokke
- Unify step inputs over named sets, categories, and channels by @willemkokke

### Fixed

- The repository moves to the liveryhq organization, and its site and tool index to livery.willem.net ([#1861](https://github.com/liveryhq/livery/pull/1861)) by @willemkokke

### Changed

- The moved extensions' coverage floors go back to 100 by @willemkokke
- Pin each root's public surface once in its own package tests by @willemkokke
- Guard monorepo zensical_config test when workspace extensions are absent by @willemkokke

## [0.0.0] - 2026-10-17

### Fixed

- The extensions' entry modules carry their version, and rehearsals check it by @willemkokke

### Changed

- The docs extension leaves the workshop's wheel for livery-extensions-docs by @willemkokke
- The coverage extension leaves the workshop wheel for its own distribution, livery-extensions-coverage, taking Pygments with it by @willemkokke
- The nanobind extension leaves the workshop wheel for its own distribution, livery-extensions-nanobind by @willemkokke
- The conan extension leaves the workshop wheel for its own distribution, livery-extensions-conan by @willemkokke
- The cpp extension leaves the workshop wheel for its own distribution, livery-extensions-cpp by @willemkokke
- Python leaves the workshop wheel, which now ships the base alone by @willemkokke
