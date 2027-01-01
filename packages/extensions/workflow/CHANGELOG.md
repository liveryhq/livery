# Changelog

All notable changes to this package will be documented in this file.

## [0.7.9] - 2027-01-01

### Added

- Narrow CI root attribution and provider reach, add Windows ReFS zero-copy, and fast-path pages by @willemkokke
- Add piecewise TOML gateway, hermetic verdict execution, and CBOR UnitRow by @willemkokke
- Build test repositories once per process, and look up a commit without git by @willemkokke

### Fixed

- Read trees, conflicts and commits once, and count a moved privileged file by @willemkokke
- Read pack indexes whole on macOS, ask fewer git processes, and keep tests off the network by @willemkokke

## [0.7.8] - 2026-12-31

### Fixed

- Gate mixed-repo release wheel matrices and resync after base integration by @willemkokke
- Key publish waves by package path and skip unchanged legs on abandon by @willemkokke

## [0.7.7] - 2026-12-29

### Fixed

- Scope rust_env to target packages and parse uv.lock in _locked_workshop by @willemkokke

## [0.7.6] - 2026-12-29

### Added

- Add inheritable workspace license and rust-version settings by @willemkokke

### Fixed

- Discover Tier-1 installed extensions when wrapper extensions are unmounted by @willemkokke
- Handle unit-skipped selection items in coverage.leg and 2-parent merge cycles in submit by @willemkokke

## [0.7.5] - 2026-12-28

### Added

- Tighten test-dependent narrowing, glob cooldown discovery, and verdict 429 wait by @willemkokke

## [0.7.4] - 2026-12-28

### Added

- Self-heal stuck update PRs, guard ci.rerun, and degrade main pushes by @willemkokke
- Refresh stale desk store mirrors and narrow feature-branch checks by @willemkokke
- Split livery-tools and consolidate livery-toolroom by @willemkokke

### Fixed

- Re-lock when apply_project rewrites pyproject.toml by @willemkokke

## [0.7.3] - 2026-12-27

### Fixed

- Skip native builds without tools and track started wave by @willemkokke

## [0.7.2] - 2026-12-27

### Added

- Self-healing diagnostic update PRs and rehearsal receipt reuse by @willemkokke

### Fixed

- Mount workspace extensions and refresh toolroom.lock in UpdateDriver by @willemkokke

## [0.7.1] - 2026-12-25

### Added

- Add multi-registry Cargo publishing in Tier-1 isolation by @willemkokke
- Add event-agnostic _plan, retire PR runner model, and fix skipped-check dedupe by @willemkokke
- Extract native manifest edges and stamp manifests only by @willemkokke
- Enforce hermetic read-reach and zero checkout writes by @willemkokke
- Add maturin extension for Rust Python modules by @willemkokke
- Support optional package contracts, mutating verbs, and root-extension births by @willemkokke
- Mirror inheritable package policy keys into subtrees by @willemkokke
- Retire per-package extensions and prune member contracts by @willemkokke

### Fixed

- Skip never-released packages in widen_breaking_members by @willemkokke
- Bundle conformance specs, clear sealed tool views, and harden isolated wheel tests by @willemkokke

## [0.7.0] - 2026-12-21

### Added

- Enforce single global run-mode spelling and annotate task effects by @willemkokke
- Add extension tags, extensions.livery.sh, and split-pane tools-site by @willemkokke
- Add livery-ci compiler, platform-neutral scoping, and typed GitLab inputs by @willemkokke
- Compile workflows via livery-ci, add dynamic plan/static/test, and raise forge to 100% coverage by @willemkokke
- Adopt 0.1.0 baseline, Cargo pre-1.0 bumps, and SemVer caret bounds by @willemkokke
- Add neutral lockfile seam and Cargo workspace support by @willemkokke

### Fixed

- Auto-heal .workshop-rendered conflicts in self-hosting queue and fm submit self-heal by @willemkokke
- Heal main proved promotion, narrow governance paths, guard shell, and raise queue to 100% by @willemkokke
- Resolve GitHub App checkout/whoami/queue auth, PR shard/static narrowing, and clean canary updates by @willemkokke

## [0.6.1] - 2026-12-17

### Fixed

- Run apply_project in freshly synced venv after uv sync by @willemkokke

## [0.6.0] - 2026-12-17

### Added

- Speed up coverage hot paths and balance selective CI by @willemkokke

### Fixed

- Enforce CI trust boundaries and harden release and gate workflows by @willemkokke
- Eliminate O(N^2) fingerprinting hotspots and slow test subprocess/sleep overhead by @willemkokke
- Centralise git auth_env and harden desk credentials (Phase S4) by @willemkokke

## [0.5.0] - 2026-12-17

### Fixed

- Skip pre-migration release squashes in pending_release_waves by @willemkokke

### Changed

- Finish point to trigger rename and retire seeds by @willemkokke
- Remove legacy config refusals, compat wrappers, and root release manifest by @willemkokke
- Remove dead names and fix stale shipped text and docs by @willemkokke
- Delete 6 leftover verbs and collapse redundant update and pages wrappers by @willemkokke

## [0.4.1] - 2026-12-16

### Fixed

- Allow workflow.update --fix in CI and make missing optional grants informational by @willemkokke

## [0.4.0] - 2026-12-15

### Added

- Scale monorepo state store, configs, multi-root layouts, and sparse checkouts by @willemkokke
- Bound state-store parts, auto-prune cruft when idle, and streamline submit and queue by @willemkokke

### Fixed

- Patch _extensions.workspace_root in test_workflow_subtrees to avoid __getattr__ leak by @willemkokke

## [0.3.0] - 2026-12-15

### Added

- Add forge release list/delete, workflow.release.prune, --no-wait, and workflow.canary by @willemkokke

### Fixed

- Patch defining modules instead of lazy facades in test_workflow_canary_and_prune by @willemkokke

## [0.2.0] - 2026-12-14

### Added

- State-store-deletable main-check, clean queue birth, and plain generated headers by @willemkokke

### Fixed

- Filter dist dotfiles, pin host wheel Python, refresh release driver, set toolroom User-Agent, and clarify birth queue diagnostic by @willemkokke

## [0.1.1] - 2026-12-14

### Fixed

- Fix Tier-1 isolated version lookup, Gitea SSH remotes, cliff token precedence, and await_wave filter by @willemkokke

## [0.1.0] - 2026-12-14

### Added

- Add release driver ergonomics, git-cliff retries, secret delete, and weekly rehearsal by @willemkokke

### Fixed

- Avoid source scans during composition and scope phase, query, and test reads by @willemkokke
- Enable navigation.prune and omit private API pages under public docs.members by @willemkokke
- Ensure Git Bash on Windows CI PATH and add --repo to workflow.secret.set by @willemkokke

## [0.0.1] - 2026-12-13

### Added

- Extract ci.e2e loop and trunk+PR workflow extension ([#2064](https://github.com/liveryhq/livery/pull/2064)) by @willemkokke
- Harden merge queue, pin expected_head, settle mergeability, and clean up Wave 3 debt ([#2069](https://github.com/liveryhq/livery/pull/2069)) by @willemkokke
- Rename release trailer Mined-At to Changelog-At with legacy read fallback ([#2075](https://github.com/liveryhq/livery/pull/2075)) by @willemkokke
- Add urgent queue priority, label-time FIFO, and bypass-queue recovery merge ([#2076](https://github.com/liveryhq/livery/pull/2076)) by @willemkokke
- Implement batched merge queue Phase 3 engine, synthesis, landing, preemption, and bisect by @willemkokke
- Add lodge DX verbs and fix live dogfooding issues by @willemkokke
- Add remote PR start, configurable worktree home, and status board by @willemkokke
- Consolidate rebase modes, add commit --amend, and polish submit by @willemkokke
- Add verified release-asset manifests and multi-target release waves by @willemkokke

### Fixed

- Mark start serial for chdir and pass worktree root to launch_shell by @willemkokke
- Pass --pr flag to queue.add, submit.arm, and submit.merge by @willemkokke
- Fix Tier-1 isolated publish and isolated wheel tests by @willemkokke
- Guard isolated wheel tests in ssh and workflow by @willemkokke
- Fix serial test isolation and cwd assumptions in workflow and toolroom-registry by @willemkokke
- Scope extension.toml scans and cascade root tests/coverage defaults by @willemkokke
