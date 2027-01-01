<!-- Seeded from the changelog extension's seeds at birth; this
     file is the workspace's own. Each release records its entry at
     the top, and an edit stays.
-->
# Changelog

All notable changes to livery-strongroom are documented here. The
format follows [Keep a Changelog](https://keepachangelog.com/), the
project adheres to [Semantic Versioning](https://semver.org/), and
while it is pre-1.0 a minor version may include breaking changes.

## [0.6.6] - 2027-01-01

### Added

- Narrow CI root attribution and provider reach, add Windows ReFS zero-copy, and fast-path pages by @willemkokke

### Fixed

- Stop tests and generation repeating work and waiting on DNS by @willemkokke
- Support Python 3.11 in the store's size count, zstd refusal and three tests by @willemkokke
- Read the state store in one trip, parse each source once, and stop tests waiting on dead ports by @willemkokke

## [0.6.5] - 2026-12-31

### Added

- Tighten test-dependent narrowing, glob cooldown discovery, and verdict 429 wait by @willemkokke
- Add inheritable workspace license and rust-version settings by @willemkokke
- Switch strongroom layout 1 to compact binary indexes and raw bstr digests by @willemkokke
- Deduplicate strongroom engine, add error codes, and make compact crash-safe by @willemkokke
- Add casefold escaping, GC extra roots, sparse views, and streaming ingest by @willemkokke
- Add algebraic KIND_CONFLICT, diff_trees, and merge_trees by @willemkokke
- Move cbor spec to rust crate and add ConstWriter by @willemkokke
- Add namespace operation log, merge_base, and delta-pack exchange by @willemkokke
- Add racy-clean status, update_view, conflict resolution, and auto-SRR1 collect by @willemkokke

### Fixed

- Harden writer leases, sweep/compact concurrency, view records, and error codes by @willemkokke

### Changed

- Document why deterministic CBOR was chosen by @willemkokke
- Freeze layout 1 spec, error codes, and golden vectors by @willemkokke

## [0.6.4] - 2026-12-26

### Added

- Add blob-map prolly schema and auto-delta compaction by @willemkokke

## [0.6.3] - 2026-12-25

### Fixed

- Cache remote pack indices and HEAD sizes lazily by @willemkokke

## [0.6.2] - 2026-12-25

### Added

- Extract native manifest edges and stamp manifests only by @willemkokke
- Strongroom v2 CBOR engine, ProllyMap, local ProofStore/CoverageStore, and layout 1 freeze by @willemkokke
- Retire per-package extensions and prune member contracts by @willemkokke
- Add Store.drop, toolroom drop, and fm toolroom.drop by @willemkokke

### Fixed

- Bundle conformance specs, clear sealed tool views, and harden isolated wheel tests by @willemkokke

## [0.6.1] - 2026-12-21

### Added

- CI speed Wave 1 (P1, P3, P5) by @willemkokke
- CI speed Wave 2 (P2, P4, P6, P7) by @willemkokke
- Adopt 0.1.0 baseline, Cargo pre-1.0 bumps, and SemVer caret bounds by @willemkokke
- Add multi-archive toolroom overlays, sealed views, and rust toolchain by @willemkokke

## [0.6.0] - 2026-12-13

### Added

- Enable per-item test selection across remaining packages by @willemkokke
- Unify seeds and templates into written-once fragments and presets by @willemkokke
- Harden merge queue, pin expected_head, settle mergeability, and clean up Wave 3 debt ([#2069](https://github.com/liveryhq/livery/pull/2069)) by @willemkokke
- Auto-discover 1Password SSH agent in index.delegate and add lint.path-sort guard by @willemkokke

### Fixed

- Scope extension.toml scans and cascade root tests/coverage defaults by @willemkokke

## [0.5.1] - 2026-12-03

### Fixed

- The repository moves to the liveryhq organization, and its site and tool index to livery.willem.net ([#1861](https://github.com/liveryhq/livery/pull/1861)) by @willemkokke

### Changed

- Diff sys.modules across strongroom import to ignore startup .pth hooks by @willemkokke

## [0.5.0] - 2026-10-17

### Added

- [coverage] replaces [qa]: the coverage extension declares a package's floor, epsilon and required, a package with tests and no floor is judged at 100, and new projects list coverage by @willemkokke
- Every package lists its extensions, a contract's kind refuses naming the list to write, and the kind fallbacks, the backend protocol and the kind guards go by @willemkokke

### Changed

- The tool extensions sit inside the workshop's entry of the site's Packages tree, and five contracts state their description by @willemkokke
- This repository's packages list their extensions by @willemkokke
- Remove what the redesigns left behind: the register-and-withdraw functions, dead definitions, leftover sweeps, empty stylesheets and the text naming kinds and seeds by @willemkokke

## [0.4.0] - 2026-10-07

### Added

- Ruff runs as its own extension, a birth finishes in the newborn's own fm, and the local loop tests an extension before its release by @willemkokke
- Every distribution root declares its public names in its __init__.py and serves what need not load on first use, and the api modules go by @willemkokke

### Fixed

- One process at a time supplies a tool version: a second supply waits for the first and finds it present, and a view record retired mid-read is left out instead of crashing the probe by @willemkokke
- The lock_stale docstring says what the code does: a lock older than the bound is broken even when its holder looks alive by @willemkokke

### Changed

- Footman's internal modules are private, every public module under a root is its api or declared there, and other packages' sources reach footman through its api by @willemkokke

## [0.3.0] - 2026-10-04

### Added

- Strongroom's conformance kit is livery.strongroom.testing, and importing the store no longer loads it by @willemkokke
- The deterministic CBOR codec is livery.strongroom.cbor, reached by its own path, and the livery-cbor distribution retires by @willemkokke
- Every distribution root is a namespace whose public names live in its api module, and the docs layer moves to livery.extensions.docs by @willemkokke
- The copier answers move into workshop.toml: identity in [workspace], members from discovery with their own description, dev-extras and template, and the answers files go by @willemkokke
- Tasks.py and each package's cliff.toml are composed by the fragment engine, so copier only births by @willemkokke

### Changed

- A verb that reaches no forge and no tool store loads neither: the forge, store and strongroom roots serve their names on first use, and the workshop and the bench import the store where they use it by @willemkokke

## [0.2.0] - 2026-09-29

### Added

- The release act, the points by hand and the clock on GitLab: the loop is whole on both lanes by @willemkokke
- Cmake and ninja come from their own releases, and the asset picker learns universal and arch-less builds by @willemkokke
- The sidebar's machine sections are marker blocks the author may place, and land in a fixed order otherwise by @willemkokke
- The store owns download, unpack and the host table; the bench reads through it and runs a release binary in its own tree by @willemkokke
- A managed file carries the regions the repository owns by @willemkokke

### Fixed

- The test HTTP servers stop on a short poll by @willemkokke
- Fetch_url follows a bounded redirect chain, so a release asset lands by @willemkokke
- A landing refused by its twin on Windows settles on the twin's file, for the object and for its mark by @willemkokke

### Changed

- The contract key type becomes kind by @willemkokke

## [0.1.0] - 2026-09-12

### Added

- A group of ref moves lands as a whole or not at all by @willemkokke

### Fixed

- Dropping a view and evicting an object clear the read-only mark Windows refuses on by @willemkokke

### Changed

- Strongroom's first release, the debrief by @willemkokke
- Windows is in the gate, and the four places that said otherwise say so by @willemkokke

## [0.0.0] - 2026-09-11

### Added

- The package is born, and the formats have vectors
- The local store, objects and refs
- Sources and tiers, fill and offline
- The lifecycle, the pending publish, the sweep, tombstones
- The materialiser, the whole ladder, prefetch and shed
- The conformance harness in the package, the docs pages

### Fixed

- Give the lifecycle tests a basename no other package uses

### Changed

- The first release is v0.0.0, per the newborn ruling
