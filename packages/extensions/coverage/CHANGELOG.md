# Changelog

## [0.8.0] - 2027-01-01

### Added

- Narrow CI root attribution and provider reach, add Windows ReFS zero-copy, and fast-path pages by @willemkokke
- Add piecewise TOML gateway, hermetic verdict execution, and CBOR UnitRow by @willemkokke
- Give unit steps one engine and proofs one backend interface by @willemkokke
- Run CI as one matrix of planned legs, and name what a step varies over by @willemkokke
- Build test repositories once per process, and look up a commit without git by @willemkokke

### Changed

- List the state store's remote, the files and the diff once per CI plan, and read a coverage record at one commit by @willemkokke

## [0.7.6] - 2026-12-31

### Added

- Add maturin Python wrapper at packages/python/cbor by @willemkokke

### Changed

- Move PyO3 pymethods coverage stub filter from coverage to maturin by @willemkokke

## [0.7.5] - 2026-12-29

### Added

- Add livery-cbor crate and onboard Cargo workspace by @willemkokke
- Add inheritable workspace license and rust-version settings by @willemkokke

### Fixed

- Handle unit-skipped selection items in coverage.leg and 2-parent merge cycles in submit by @willemkokke
- Preserve whole-unit skip keys in gather_leg and guard isolated license tests by @willemkokke

### Changed

- Set CI run context before seeding ci_only coverage record by @willemkokke

## [0.7.4] - 2026-12-28

### Added

- Self-heal stuck update PRs, guard ci.rerun, and degrade main pushes by @willemkokke

### Fixed

- Keep whole-package tests atomic and re-exec sync on wheel upgrades by @willemkokke
- Skip coverage union when test legs are skipped on static-only PRs by @willemkokke

## [0.7.3] - 2026-12-26

### Fixed

- Include top-up suites in 1-shard tool subsets and isolate conan release by @willemkokke

## [0.7.2] - 2026-12-25

### Fixed

- Order editable builds before pytest and exclude build.rs from coverage by @willemkokke

## [0.7.1] - 2026-12-25

### Added

- Share LLVM coverage reducer and add Rust coverage by @willemkokke
- Add single-home dependency graph, unit footprint, and ci.usage by @willemkokke
- Add event-agnostic _plan, retire PR runner model, and fix skipped-check dedupe by @willemkokke
- Extract native manifest edges and stamp manifests only by @willemkokke
- Enforce hermetic read-reach and zero checkout writes by @willemkokke
- Add maturin extension for Rust Python modules by @willemkokke
- Support optional package contracts, mutating verbs, and root-extension births by @willemkokke
- Mirror inheritable package policy keys into subtrees by @willemkokke
- Strongroom v2 CBOR engine, ProllyMap, local ProofStore/CoverageStore, and layout 1 freeze by @willemkokke
- Retire per-package extensions and prune member contracts by @willemkokke

### Fixed

- Enforce strict toolenv receipts and minimal toolroom requires by @willemkokke
- Bundle conformance specs, clear sealed tool views, and harden isolated wheel tests by @willemkokke

## [0.7.0] - 2026-12-21

### Added

- Enforce single global run-mode spelling and annotate task effects by @willemkokke
- Add extension tags, extensions.livery.sh, and split-pane tools-site by @willemkokke
- Memoise coverage carry diffs and batch stale blob fetches by @willemkokke
- Speed up coverage.leg reduction, flat loading, and top-up scoping by @willemkokke
- CI speed Wave 1 (P1, P3, P5) by @willemkokke
- CI speed Wave 2 (P2, P4, P6, P7) by @willemkokke
- Add livery-ci compiler, platform-neutral scoping, and typed GitLab inputs by @willemkokke
- Compile workflows via livery-ci, add dynamic plan/static/test, and raise forge to 100% coverage by @willemkokke
- Adopt 0.1.0 baseline, Cargo pre-1.0 bumps, and SemVer caret bounds by @willemkokke

### Fixed

- Input-driven CI narrowing, honest stamping, and verdict attribution by @willemkokke
- Paginate GitHub reads, verify gate verdict, and harden coverage honesty by @willemkokke
- Include [[depends]] test dirs in isolated wheel and verify runs by @willemkokke

### Changed

- Replace _pytest_triggers with standard pytest markers and fix PP1 by @willemkokke

## [0.6.0] - 2026-12-17

### Added

- Speed up coverage hot paths and balance selective CI by @willemkokke

### Fixed

- Guard gate-dependent merge jobs and decouple selective CI from main-check by @willemkokke

## [0.5.0] - 2026-12-17

### Fixed

- Replace lstrip('./') calls with prefix-safe relative path normalisation by @willemkokke
- Prune stale and duplicate proved-parts and tolerate absent files in docs.publish by @willemkokke

### Changed

- Finish point to trigger rename and retire seeds by @willemkokke
- Remove age-out state store, coverage, and gc fallbacks by @willemkokke

## [0.4.0] - 2026-12-15

### Added

- Fail guaranteed 100%-floor misses locally and scrub CI env by @willemkokke
- Build package destination artifacts on merge and honour degraded runners on queue batches by @willemkokke

### Fixed

- Allow queue batch push runs to write coverage records and fail loud on refusals by @willemkokke

## [0.3.0] - 2026-12-15

### Added

- Bound state-store parts, auto-prune cruft when idle, and streamline submit and queue by @willemkokke

## [0.2.1] - 2026-12-14

### Fixed

- Skip source AST scans for queries, composition, and install checks by @willemkokke

## [0.2.0] - 2026-12-13

### Added

- Store unit coverage parts on proved-parts refs under row keys (Phase B6) by @willemkokke
- Store and union per-item coverage parts for test selection by @willemkokke
- Enable per-item test selection across remaining packages by @willemkokke
- Add hybrid proved-tree early-out for main, batch read-set lookup and ref drops by @willemkokke
- Replace check-to-gate RUNS refs with ephemeral leg artifacts by @willemkokke
- Add read-only fork-PR mode across check and gate by @willemkokke
- Add Forge.fork_repo and live Gitea/GitLab fork-PR conformance by @willemkokke
- Rename nightly to scheduled, ci.schedule to ci.tasks, and points to triggers by @willemkokke
- Unify seeds and templates into written-once fragments and presets by @willemkokke
- Isolated CI merge queue, [ci] main-check, and loud narrowing check ([#2061](https://github.com/liveryhq/livery/pull/2061)) by @willemkokke
- Harden merge queue, pin expected_head, settle mergeability, and clean up Wave 3 debt ([#2069](https://github.com/liveryhq/livery/pull/2069)) by @willemkokke
- Add language-agnostic fm coverage.report verb by @willemkokke
- Add time-bounded fm ci.degrade runner outage valve by @willemkokke
- Batched merge queue Phase 2 — cross-branch proof reuse and batch-aware proved/trees by @willemkokke
- Add platform-runners mapping, optional-runners, and per-package runner routing by @willemkokke
- Add sub-package ci.test-routes per-test-file runner routing by @willemkokke

### Fixed

- Refresh published snapshots and carry main item coverage parts by @willemkokke
- Skip already-proved units and unrecorded items on main by @willemkokke
- Prune orphan proved reads and expired parts, batch fold drops, and fix coverage top-up by @willemkokke
- Omit labeled trigger when all runners run and reuse proved-owner item coverage by @willemkokke
- Detect cancelled shards under gate and add 4-tier PR CI narrowing by @willemkokke
- Avoid redundant coverage top-ups and under-sharded legs by @willemkokke
- Prevent mid-run proved drift across sharded coverage top-ups and pin root test units by @willemkokke
- Fix Tier-1 isolated publish and isolated wheel tests by @willemkokke
- Scope extension.toml scans and cascade root tests/coverage defaults by @willemkokke

### Changed

- Delete legacy gate record, verified series, stamp, and leg_plan (Phase B5) by @willemkokke
- Skip facts loading on closure lookups and unchanged partial writes by @willemkokke

## [0.1.0] - 2026-12-03

### Added

- Unify step inputs over named sets, categories, and channels by @willemkokke

### Fixed

- A sharded leg reads CI's record under its checkout's committer time by @willemkokke
- The repository moves to the liveryhq organization, and its site and tool index to livery.willem.net ([#1861](https://github.com/liveryhq/livery/pull/1861)) by @willemkokke
- Bound sharded coverage.leg record reads by checkout_time by @willemkokke

### Changed

- The durations row and the shard record name items by @willemkokke
- The moved extensions' coverage floors go back to 100 by @willemkokke
- A store test's read fails with its reason, never as an absent ref by @willemkokke
- Pin gate record, verified record, stamp, leg_plan and coverage union properties by @willemkokke
- Isolate CI env in test_coverage_union_pins for release venvs by @willemkokke

## [0.0.0] - 2026-10-17

### Added

- Fm submit --every-runner labels a pull request ci:every-runner so the gate runs every runner for it, the forge adds labels to a pull request on every backend and refuses an unknown one by name, the gate workflow runs on labeled and its legs job picks the full matrix while the label is there, the repository configuration creates the label, and the coverage union expects every leg from a labelled pull request by @willemkokke
- The coverage union carries a reading at a file's earlier content across the change, keeping it at the lines the change left in place and dropping the rest by name, and livery.git reads a blob by its id by @willemkokke
- A shard runs its share of the tests by @willemkokke
- The gate job folds a platform's shards by @willemkokke
- A pull request's check legs default to the first runner the contract names by @willemkokke
- Every job of a point without a gate job records the run's row by @willemkokke
- The loop runs its check leg as two shards by @willemkokke

### Fixed

- Read the verified record per platform leg: a check leg skips only on a full row naming its own leg, and the stamp names the legs' labels by @willemkokke
- A check leg and the gate job fetch the coverage records of the bases they read by @willemkokke
- The shard record names its suites by @willemkokke

### Changed

- The coverage extension leaves the workshop wheel for its own distribution, livery-extensions-coverage, taking Pygments with it by @willemkokke
- The conan extension leaves the workshop wheel for its own distribution, livery-extensions-conan by @willemkokke
- Python leaves the workshop wheel, which now ships the base alone by @willemkokke
