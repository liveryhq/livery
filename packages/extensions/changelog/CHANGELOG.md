<!-- Seeded from the changelog extension's seeds at birth; this
     file is the workspace's own. Each release records its entry at
     the top, and an edit stays.
-->
# Changelog

All notable changes to livery-extensions-changelog are documented here. The
format follows [Keep a Changelog](https://keepachangelog.com/), the
project adheres to [Semantic Versioning](https://semver.org/), and
while it is pre-1.0 a minor version may include breaking changes.

## [0.5.6] - 2027-01-01

### Added

- Wire SDK host bindings and migrate 16 extensions by @willemkokke

## [0.5.5] - 2026-12-31

### Added

- Add inheritable workspace license and rust-version settings by @willemkokke

## [0.5.4] - 2026-12-28

### Fixed

- Name gitlab push pipelines and strip runner API URL env in git-cliff by @willemkokke

## [0.5.3] - 2026-12-28

### Added

- Split livery-tools and consolidate livery-toolroom by @willemkokke

### Changed

- Retire Toolenv for Env and migrate .toolenv to .toolroom by @willemkokke

## [0.5.2] - 2026-12-26

### Fixed

- Support quoted GitLab jobs, 429 cliff fallback, and Cargo sparse auth fallback by @willemkokke

## [0.5.1] - 2026-12-25

### Added

- Extract native manifest edges and stamp manifests only by @willemkokke
- Retire per-package extensions and prune member contracts by @willemkokke

### Fixed

- Enforce strict toolenv receipts and minimal toolroom requires by @willemkokke

## [0.5.0] - 2026-12-21

### Added

- Add extension tags, extensions.livery.sh, and split-pane tools-site by @willemkokke
- Add livery-ci compiler, platform-neutral scoping, and typed GitLab inputs by @willemkokke
- Compile workflows via livery-ci, add dynamic plan/static/test, and raise forge to 100% coverage by @willemkokke
- Adopt 0.1.0 baseline, Cargo pre-1.0 bumps, and SemVer caret bounds by @willemkokke

## [0.4.0] - 2026-12-15

### Added

- Scale monorepo state store, configs, multi-root layouts, and sparse checkouts by @willemkokke

## [0.3.2] - 2026-12-15

### Fixed

- Lodge auth/worktree env, changelog+rumdl, astro/clang-tidy/skbuild presets by @willemkokke

## [0.3.1] - 2026-12-14

### Fixed

- Fix Tier-1 isolated version lookup, Gitea SSH remotes, cliff token precedence, and await_wave filter by @willemkokke

## [0.3.0] - 2026-12-14

### Added

- Add release driver ergonomics, git-cliff retries, secret delete, and weekly rehearsal by @willemkokke

## [0.2.0] - 2026-12-13

### Added

- Move tool records under toolroom-bench, add release exclude, and layer local records over default index by @willemkokke
- Enable per-item test selection across remaining packages by @willemkokke
- Unify seeds and templates into written-once fragments and presets by @willemkokke
- Harden merge queue, pin expected_head, settle mergeability, and clean up Wave 3 debt ([#2069](https://github.com/liveryhq/livery/pull/2069)) by @willemkokke

### Fixed

- Scope extension.toml scans and cascade root tests/coverage defaults by @willemkokke

## [0.1.1] - 2026-12-03

### Fixed

- The repository moves to the liveryhq organization, and its site and tool index to livery.willem.net ([#1861](https://github.com/liveryhq/livery/pull/1861)) by @willemkokke

## [0.1.0] - 2026-10-17

### Added

- Nanobind declares the release's wheels job with its runner labels at [nanobind] wheel-platforms, and the mount takes what a package holds through its kind by @willemkokke
- [coverage] replaces [qa]: the coverage extension declares a package's floor, epsilon and required, a package with tests and no floor is judged at 100, and new projects list coverage by @willemkokke
- A package holds nanobind by listing it, nanobind's build step and its deletions replace the kind's backend, and the python-nanobind kind refuses naming the list to write by @willemkokke
- Every package lists its extensions, a contract's kind refuses naming the list to write, and the kind fallbacks, the backend protocol and the kind guards go by @willemkokke
- Package.kind goes, public_modules and compile_commands leave the workshop's public names, and a step's kinds refuses naming extensions by @willemkokke
- An extension declares the templates fm new.package creates a package from, the seed trees become the first templates, and python's scripts are what fm run starts by @willemkokke
- The agent's guidance gives each installed extension a block read from its declaration, and the kit holds every declaration to its docs by @willemkokke

### Changed

- Slots, contributions, editor-extension and release-notes are declared queries with a combine rule, declared by the base in its contract file and by extensions, answered by the listed extensions in list order; the slots module and the release-notes registration go by @willemkokke
- The names: StepRecord, _steps.py, register_step and the public step_option say step and phase, PhaseContext.step names the running step, and role is gone by @willemkokke
- This repository's packages list their extensions by @willemkokke
- Every extension is one kind: an extension declares no levels, either list takes any extension, and the installed set is the root's set and every package's set by @willemkokke
- No extension list's order means anything: composition order decides, the root list is written in its canonical form, and fm new.project takes --extensions in place of --stack by @willemkokke
- Fm new.package offers the installed set's templates, a template needing an extension the workspace does not have refuses naming it, and a creation installs nothing by @willemkokke
- Remove what the redesigns left behind: the register-and-withdraw functions, dead definitions, leftover sweeps, empty stylesheets and the text naming kinds and seeds by @willemkokke
- The cmake extension leaves the workshop's wheel for livery-extensions-cmake, and a test edge renders into the package's test extra by @willemkokke
- The conan extension leaves the workshop wheel for its own distribution, livery-extensions-conan by @willemkokke
- Python leaves the workshop wheel, which now ships the base alone by @willemkokke

## [0.0.0] - 2026-10-09

### Added

- The changelog ships apart: livery-extensions-changelog writes each package's CHANGELOG.md with git-cliff, and the base keeps the release notes' protocol by @willemkokke
