# Changelog

All notable changes to livery-extensions-queue are documented here.

## [0.5.0] - 2027-01-01

### Added

- Pool forge HTTP connections, reuse git StateStore tree OIDs, and harden queue batching by @willemkokke
- Add piecewise TOML gateway, hermetic verdict execution, and CBOR UnitRow by @willemkokke
- Run CI as one matrix of planned legs, and name what a step varies over by @willemkokke
- Build test repositories once per process, and look up a commit without git by @willemkokke

### Fixed

- Read trees, conflicts and commits once, and count a moved privileged file by @willemkokke
- Record what a run inside a test reads, and read each declaration once in a walk by @willemkokke
- Read pack indexes whole on macOS, ask fewer git processes, and keep tests off the network by @willemkokke
- Read the state store in one trip, parse each source once, and stop tests waiting on dead ports by @willemkokke

## [0.4.3] - 2026-12-31

### Added

- Tighten test-dependent narrowing, glob cooldown discovery, and verdict 429 wait by @willemkokke
- Add inheritable workspace license and rust-version settings by @willemkokke

## [0.4.2] - 2026-12-28

## [0.4.1] - 2026-12-25

### Added

- Add event-agnostic _plan, retire PR runner model, and fix skipped-check dedupe by @willemkokke
- Extract native manifest edges and stamp manifests only by @willemkokke
- Retire per-package extensions and prune member contracts by @willemkokke

### Fixed

- Strip security banner on squash and ignore non-runtime Tier-1 files by @willemkokke

## [0.4.0] - 2026-12-21

### Added

- Enforce single global run-mode spelling and annotate task effects by @willemkokke
- Add extension tags, extensions.livery.sh, and split-pane tools-site by @willemkokke
- Handle generated workflow drift in queue and rebase by @willemkokke
- CI speed Wave 1 (P1, P3, P5) by @willemkokke
- Add livery-ci compiler, platform-neutral scoping, and typed GitLab inputs by @willemkokke
- Compile workflows via livery-ci, add dynamic plan/static/test, and raise forge to 100% coverage by @willemkokke
- Adopt 0.1.0 baseline, Cargo pre-1.0 bumps, and SemVer caret bounds by @willemkokke

### Fixed

- Auto-heal .workshop-rendered conflicts in self-hosting queue and fm submit self-heal by @willemkokke
- Paginate GitHub reads, verify gate verdict, and harden coverage honesty by @willemkokke
- Heal main proved promotion, narrow governance paths, guard shell, and raise queue to 100% by @willemkokke
- Skip redundant queue dispatches on pending PRs and gate idle queue runs behind zero-checkout precheck by @willemkokke
- Resolve GitHub App checkout/whoami/queue auth, PR shard/static narrowing, and clean canary updates by @willemkokke

## [0.3.1] - 2026-12-17

### Fixed

- Hash-pin Tier 1 jobs and harden isolated runtimes by @willemkokke

## [0.3.0] - 2026-12-17

### Changed

- Finish point to trigger rename and retire seeds by @willemkokke
- Remove dead names and fix stale shipped text and docs by @willemkokke

## [0.2.0] - 2026-12-15

### Added

- Scale monorepo state store, configs, multi-root layouts, and sparse checkouts by @willemkokke
- Bound state-store parts, auto-prune cruft when idle, and streamline submit and queue by @willemkokke

## [0.1.0] - 2026-12-14

### Added

- State-store-deletable main-check, clean queue birth, and plain generated headers by @willemkokke

### Fixed

- Read installed version via importlib.metadata in test_queue by @willemkokke

## [0.0.1] - 2026-12-13

### Added

- Add PR queue primitives and local merge queue extension by @willemkokke
- Unify seeds and templates into written-once fragments and presets by @willemkokke
- Add static governance, submit arming, status verdict, and balance proposal seams by @willemkokke
- Isolated CI merge queue, [ci] main-check, and loud narrowing check ([#2061](https://github.com/liveryhq/livery/pull/2061)) by @willemkokke
- Extract ci.e2e loop and trunk+PR workflow extension ([#2064](https://github.com/liveryhq/livery/pull/2064)) by @willemkokke
- Harden merge queue, pin expected_head, settle mergeability, and clean up Wave 3 debt ([#2069](https://github.com/liveryhq/livery/pull/2069)) by @willemkokke
- Add urgent queue priority, label-time FIFO, and bypass-queue recovery merge ([#2076](https://github.com/liveryhq/livery/pull/2076)) by @willemkokke
- Retry flagged flaky units once in merge queue ([#2077](https://github.com/liveryhq/livery/pull/2077)) by @willemkokke
- Always-on gate narrowing verify, retire bot fallback, hourly queue cron, expand queue docs by @willemkokke
- Pin sharded leg scopes in plan/<run_id> and align queue.add/drop to --pr by @willemkokke
- Add GitHub App Manifest setup and --local-toolroom-index for ci.e2e by @willemkokke
- Add time-bounded fm ci.degrade runner outage valve by @willemkokke
- Implement batched merge queue Phase 3 engine, synthesis, landing, preemption, and bisect by @willemkokke
- Add queue-batched e2e scenario, docs, and dogfood batched mode by @willemkokke
- Add speculative parallel trains (mode = speculative) by @willemkokke
- Skip cross-PR conflicting PRs instead of cutting batch prefix by @willemkokke
- Annotate batch squash commits with position and neutralize tip skip-ci by @willemkokke
- Add disposable lodges, workshop-config, and Forge.admin by @willemkokke
- Add lodge DX verbs and fix live dogfooding issues by @willemkokke
- Add live queue-speculative scenario and harden multi-PR batch landing by @willemkokke

### Fixed

- Enforce strict up-to-date branch protection and behind-base queue check by @willemkokke
- Detect cancelled shards under gate and add 4-tier PR CI narrowing by @willemkokke
- Fix batched queue push token, full fetch, fast-path, and pre-check order by @willemkokke
- Resolve Windows lodge conformance, launchers, Git Bash PATH, and CI runner issues by @willemkokke
- Scope extension.toml scans and cascade root tests/coverage defaults by @willemkokke
