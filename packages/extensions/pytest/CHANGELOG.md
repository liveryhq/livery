<!-- Seeded from the changelog extension's seeds at birth; this
     file is the workspace's own. Each release records its entry at
     the top, and an edit stays.
-->
# Changelog

All notable changes to livery-extensions-pytest are documented here. The
format follows [Keep a Changelog](https://keepachangelog.com/), the
project adheres to [Semantic Versioning](https://semver.org/), and
while it is pre-1.0 a minor version may include breaking changes.

## [0.10.0] - 2027-01-01

### Added

- Narrow CI root attribution and provider reach, add Windows ReFS zero-copy, and fast-path pages by @willemkokke
- Add piecewise TOML gateway, hermetic verdict execution, and CBOR UnitRow by @willemkokke
- Give unit steps one engine and proofs one backend interface by @willemkokke
- Run CI as one matrix of planned legs, and name what a step varies over by @willemkokke
- Build test repositories once per process, and look up a commit without git by @willemkokke

### Fixed

- Stop tests and generation repeating work and waiting on DNS by @willemkokke
- Keep every step's files in a shard's record by @willemkokke
- Record what a run inside a test reads, and read each declaration once in a walk by @willemkokke
- Read the state store in one trip, parse each source once, and stop tests waiting on dead ports by @willemkokke
- Work out shared answers once per run, end observed processes at once, and retry a refused ref write on Windows by @willemkokke

## [0.9.0] - 2026-12-31

### Added

- Add inheritable workspace license and rust-version settings by @willemkokke
- Replace JSON state files with atomic state.cbor, delete legacy shims, and add arm64 PE trampoline by @willemkokke
- Declare LLVM_PROFILE_FILE={devnull} in maturin extension by @willemkokke

### Fixed

- Unlock sealed read-only directories when cleaning scratch trees by @willemkokke

## [0.8.2] - 2026-12-28

### Changed

- Retire Toolenv for Env and migrate .toolenv to .toolroom by @willemkokke

## [0.8.1] - 2026-12-25

### Added

- Share LLVM coverage reducer and add Rust coverage by @willemkokke
- Add event-agnostic _plan, retire PR runner model, and fix skipped-check dedupe by @willemkokke
- Extract native manifest edges and stamp manifests only by @willemkokke
- Sub-file piece digesters, interface narrowing, and test-harness isolation by @willemkokke
- Enforce hermetic read-reach and zero checkout writes by @willemkokke
- Add maturin extension for Rust Python modules by @willemkokke
- Support optional package contracts, mutating verbs, and root-extension births by @willemkokke
- Retire per-package extensions and prune member contracts by @willemkokke

### Fixed

- Speed up container wheel test and isolate session flake attribution by @willemkokke

## [0.8.0] - 2026-12-21

### Added

- Add extension tags, extensions.livery.sh, and split-pane tools-site by @willemkokke
- Speed up coverage.leg reduction, flat loading, and top-up scoping by @willemkokke
- CI speed Wave 1 (P1, P3, P5) by @willemkokke
- CI speed Wave 2 (P2, P4, P6, P7) by @willemkokke
- Narrow post-merge main CI jobs and fix scheduled test flakes by @willemkokke
- Compile workflows via livery-ci, add dynamic plan/static/test, and raise forge to 100% coverage by @willemkokke
- Adopt 0.1.0 baseline, Cargo pre-1.0 bumps, and SemVer caret bounds by @willemkokke
- Add multi-archive toolroom overlays, sealed views, and rust toolchain by @willemkokke

### Fixed

- Align unit keys, path narrowing, enabled=false, and drift.check by @willemkokke
- Input-driven CI narrowing, honest stamping, and verdict attribution by @willemkokke
- Harden observer read-sets and unify dir_listing_digest by @willemkokke
- Paginate GitHub reads, verify gate verdict, and harden coverage honesty by @willemkokke
- Isolate nested run_items on active workspace and exclude workspace_suite from fallback digest by @willemkokke
- Support audit trigger in check and spool read-only audit suite observations by @willemkokke

### Changed

- Retire _pytest_speed and speed-marks machinery by @willemkokke
- Replace _pytest_triggers with standard pytest markers and fix PP1 by @willemkokke
- Move layout and opt-in examples plugins to livery-extensions-pytest and delete console/common by @willemkokke
- Keep footman, workshop, and git __init__.py out of unrelated test ItemReadSets by @willemkokke

## [0.7.0] - 2026-12-17

### Added

- Speed up coverage hot paths and balance selective CI by @willemkokke

## [0.6.0] - 2026-12-17

### Fixed

- Replace lstrip('./') calls with prefix-safe relative path normalisation by @willemkokke

### Changed

- Finish point to trigger rename and retire seeds by @willemkokke

## [0.5.0] - 2026-12-15

### Added

- Fail guaranteed 100%-floor misses locally and scrub CI env by @willemkokke

## [0.4.0] - 2026-12-15

### Added

- Scale monorepo state store, configs, multi-root layouts, and sparse checkouts by @willemkokke
- Bound state-store parts, auto-prune cruft when idle, and streamline submit and queue by @willemkokke

## [0.3.1] - 2026-12-14

### Fixed

- Skip waker scans on mount, scope owned queries, and omit deleted narrowing rows by @willemkokke

## [0.3.0] - 2026-12-13

### Added

- Record item-level shadow selection in measures series by @willemkokke
- Support declared test reads, runner configs, and transitive dist invalidation by @willemkokke
- Repeat changed test items with distinct hash seeds and flag flaky units by @willemkokke
- Add per-package test selection switch and scheduled escape audit by @willemkokke
- Size CI shards to selected test items (Phase C7) by @willemkokke
- Store and union per-item coverage parts for test selection by @willemkokke
- Enable per-item test selection on forge and workshop by @willemkokke
- Add [ci] auto-balance, rebalance shards, and schedule ci.balance weekly by @willemkokke
- Enable per-item test selection across remaining packages by @willemkokke
- Replace check-to-gate RUNS refs with ephemeral leg artifacts by @willemkokke
- Rename nightly to scheduled, ci.schedule to ci.tasks, and points to triggers by @willemkokke
- Unify seeds and templates into written-once fragments and presets by @willemkokke
- Harden merge queue, pin expected_head, settle mergeability, and clean up Wave 3 debt ([#2069](https://github.com/liveryhq/livery/pull/2069)) by @willemkokke
- Auto-discover 1Password SSH agent in index.delegate and add lint.path-sort guard by @willemkokke
- Lead with attachment hint, narrow pytest path targets, and add --pr worktree selector by @willemkokke
- Add worker cap, cgroup quota, BLAS pinning, and selection=off CI path by @willemkokke
- Add scikit-build-core extension and python-cmake-library preset by @willemkokke
- Add closure-scoped fallback for unrecorded proved pytest items by @willemkokke
- Add sub-package ci.test-routes per-test-file runner routing by @willemkokke

### Fixed

- Cut observer hook overhead and consolidate per-item Perfetto tracks by @willemkokke
- Pass os.environ to git diff in _changed_test_items by @willemkokke
- Refresh published snapshots and carry main item coverage parts by @willemkokke
- Skip already-proved units and unrecorded items on main by @willemkokke
- Eliminate provenance O(N) re-reads, fix shard balance, and batch ci.legs by @willemkokke
- Ignore importlib.metadata probes and skip existing git blobs by @willemkokke
- Batch OID-preserving proved-tree promotion, defer footman scratch_dir, and guard runner temp cleanup by @willemkokke
- Eliminate spurious dir and extension.toml narrowing reads by @willemkokke
- Scrub TRIGGER_VARIABLE in test guard and unhardcode workshop module count by @willemkokke
- Scope extension.toml scans and cascade root tests/coverage defaults by @willemkokke

### Changed

- Cut 100% read-set fan-out in footman, workshop plugins, and FileFinder probes by @willemkokke
- Split test_git_store and test_pytest_observer into focused files by @willemkokke

## [0.2.0] - 2026-12-03

### Added

- A change to a pytest plugin reruns every suite pytest runs by @willemkokke
- The first shard's slice starts at the head its unsplit steps hold back by @willemkokke
- Pytest refuses direct runs without --as-livery and configures VS Code by @willemkokke
- Unify step inputs over named sets, categories, and channels by @willemkokke
- Record per-item test reads with .pth observer hook and per-file runner by @willemkokke

### Fixed

- The repository moves to the liveryhq organization, and its site and tool index to livery.willem.net ([#1861](https://github.com/liveryhq/livery/pull/1861)) by @willemkokke

### Changed

- The durations row and the shard record name items by @willemkokke
- Diff sys.modules across strongroom import to ignore startup .pth hooks by @willemkokke

## [0.1.0] - 2026-10-17

### Added

- A check names the package-level extensions whose packages it judges instead of package kinds, and a kind stands for what a package that lists none holds by @willemkokke
- [coverage] replaces [qa]: the coverage extension declares a package's floor, epsilon and required, a package with tests and no floor is judged at 100, and new projects list coverage by @willemkokke
- The coverage extension draws every language's pages from parts in the line format with a renderer of its own, and pytest reduces coverage.py's arcs to those parts by @willemkokke
- The coverage machinery leaves the base for the coverage extension, so a workspace that does not list coverage runs no coverage leg by @willemkokke
- Pytest and cmake measure for coverage through their [for.coverage] tables, so a workspace without coverage runs its tests unmetered, and coverage with nothing that measures is dormant and named by @willemkokke
- The coverage record stores parts in the line format with each file's fixed facts once, the union merges them without coverage.py's commands, and llvm-cov's counted ranges reach the pages by @willemkokke
- Every coverage row names the tests that reached each line, numbered once so a test keeps its index across runs and legs by @willemkokke
- The docs extension declares a docs phase and a deploy phase, and the task reference, the package generators and coverage's pages become their steps by @willemkokke
- The python extension judges each source's imports against its package's declared dependencies, and holds the terminal rule by @willemkokke
- Every package lists its extensions, a contract's kind refuses naming the list to write, and the kind fallbacks, the backend protocol and the kind guards go by @willemkokke
- Package.kind goes, public_modules and compile_commands leave the workshop's public names, and a step's kinds refuses naming extensions by @willemkokke
- The agent's guidance gives each installed extension a block read from its declaration, and the kit holds every declaration to its docs by @willemkokke
- A shard runs its share of the tests by @willemkokke

### Fixed

- The rendered pytest.toml keeps only a failed test's tmp_path, so a session ends at its last test instead of deleting an older session's whole temp tree by @willemkokke
- A catalogue, a contract and the task tree are read once per process, a locked sync judges the tool lock once, and coverage omits pytest's temp trees by @willemkokke
- Coverage writes each set of test indexes as digits and commas, in version 3 of the line format, so no store push holds a token shape GitHub's push protection refuses by @willemkokke
- The shard record names its suites by @willemkokke
- A file has one shard whatever run of the test step reaches it by @willemkokke

### Changed

- The tool extensions sit inside the workshop's entry of the site's Packages tree, and five contracts state their description by @willemkokke
- Every extension declares its steps as [phases.<phase>.<step>] with main, fix and safe-fix placing their paths and arguments, the lifecycle phases name their extension, listed-with is enabled at the step's address, and the package option tables follow by @willemkokke
- The check tables refuse naming the step spelling: the transition reader goes with placed, narrowing, transport, threshold, roles, listed-with, options, judge, run and arguments as keys, the transports and the further roles, and [for.<target>] carries every table by @willemkokke
- Slots, contributions, editor-extension and release-notes are declared queries with a combine rule, declared by the base in its contract file and by extensions, answered by the listed extensions in list order; the slots module and the release-notes registration go by @willemkokke
- The lifecycle phases and the gate share one walk: every step is a footman step inside parallel(), a package step once per package, ordered by after and by provides and reads; pre and post go, every step reads into the one record and DeclaredPhase goes, and GateContext folds into PhaseContext by @willemkokke
- The train takes isolated and configuration: a step serves the side of its phase it declares, the test phase's isolated side runs once per resolution [release] prove lists, replay is verify, and a bare fm build and fm run build debug while the gate instruments by @willemkokke
- The names: StepRecord, _steps.py, register_step and the public step_option say step and phase, PhaseContext.step names the running step, and role is gone by @willemkokke
- This repository's packages list their extensions by @willemkokke
- Pytest runs the suites and examples through runners the python extension answers, and run_suites and kind_examples leave the public names by @willemkokke
- The in-wheel extensions call the workshop's public names where one exists by @willemkokke
- Every extension is one kind: an extension declares no levels, either list takes any extension, and the installed set is the root's set and every package's set by @willemkokke
- The workspace's own tests hold the root's set, so a root whose set holds no python runs none of them and says why, and fm new.project's stock list names python by @willemkokke
- A root entry's without names the targets its extension contributes nothing to, in place of for, so cooperation stays greedy and fm extensions prints what each entry leaves out by @willemkokke
- Remove what the redesigns left behind: the register-and-withdraw functions, dead definitions, leftover sweeps, empty stylesheets and the text naming kinds and seeds by @willemkokke
- The cmake extension leaves the workshop's wheel for livery-extensions-cmake, and a test edge renders into the package's test extra by @willemkokke
- The docs extension leaves the workshop's wheel for livery-extensions-docs by @willemkokke
- The coverage extension leaves the workshop wheel for its own distribution, livery-extensions-coverage, taking Pygments with it by @willemkokke
- Python reads public names alone: the source records, the reference map, the graph widening, a venv's paths and the example and speed names join the workshop's API, python's upload moves into python, and the dev act publishes through each member's publish phase by @willemkokke
- Python leaves the workshop wheel, which now ships the base alone by @willemkokke

## [0.0.0] - 2026-10-07

### Added

- Pytest runs as its own extension, configured by the root pytest.toml and .coveragerc, and the python kind's test runner collects only the packages it is handed by @willemkokke
- A check's own verb hands the tool it wraps the words after --, and fm check and the role verbs refuse them, naming the verbs that take them by @willemkokke
- Every distribution root declares its public names in its __init__.py and serves what need not load on first use, and the api modules go by @willemkokke
- Every extension declares itself in extension.toml, read at mount without importing it, and the check records leave the public names by @willemkokke

### Changed

- Footman's internal modules are private, every public module under a root is its api or declared there, and other packages' sources reach footman through its api by @willemkokke
