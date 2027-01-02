# Hermetic Execution, Compact CBOR Proofs, and Continuous Narrowing

Status: active

Companion to [20261229-toolroom-architecture-and-spec-freeze-plan.md](20261229-toolroom-architecture-and-spec-freeze-plan.md), [20261223-repository-dependency-graph.md](20261223-repository-dependency-graph.md), [20261224-local-strongroom-and-watch-daemon.md](20261224-local-strongroom-and-watch-daemon.md), and [20261229-rust-architecture-and-performance.md](20261229-rust-architecture-and-performance.md).

## Ground-truth contracts (do not violate)

1. **Package boundary and upward-import ban:** Never create `livery/__init__.py`. `livery.workshop` imports zero `livery.extensions.*` modules (`layering.base-imports-no-extension`). Piecewise config observation crosses package boundaries solely through Python stdlib `sys.audit("livery.piece.*", ...)` events so `livery.workshop`, `livery.footman`, and `livery.toolroom` carry zero upward dependencies.
2. **Deterministic CBOR and uniform raw `bstr(32)` digests:** Every binary proof row, `Footprint` v2 blob, and `HermeticDescriptor` record in `.workshop/strongroom/` and `refs/workshop/proved/*` uses `livery.strongroom.cbor` (RFC 8949 Section 4.2.1 length-first canonical map keys, integer-safe, no floats/NaN). Every SHA-256 digest inside CBOR (`input_fp`, `hermetic_fp`, `toolroom_fp`) is a raw 32-byte `bstr(32)`, and every timestamp uses the 20-byte ASCII UTC form `YYYY-MM-DDTHH:MM:SSZ`. TOML keys use `kebab-case`. JSON and CBOR keys use `snake_case`.
3. **Minimal per-unit rows via `(input_fp, hermetic_fp)` and a bounded 100-entry `HermeticDescriptor` ring:** Per-unit entries store `input_fp: bstr(32)` and `hermetic_fp: bstr(32)` as two separate fields, never hashed irreversibly into one opaque digest, and never embed `Platform`, `{dist: version}` maps, or `{tool: version}` strings on unit rows or item footprints. A shared ring bounded to the 100 most recently referenced `HermeticDescriptor` blobs (`HERMETIC_RING_LIMIT = 100`, stored at `hermetic/<hex>.cbor` on proved refs and in the `hermetic` `ProllyMap` locally) records what each `hermetic_fp` means. Same-environment lookups short-circuit in `O(1)` when `entry.hermetic_fp == current_hermetic_fp`. Cross-environment lookups (desk reading CI proofs) decode `HermeticDescriptor` once per distinct `hermetic_fp` and memoize compatibility across all units. Evicted unmatched `hermetic_fp` entries (>100 generations old) fail closed and re-run.
4. **Hermetic verdict execution (`VERDICT_PHASES`):** Steps in `VERDICT_PHASES` (`format`, `lint`, `typecheck`, `typecomplete`, `test`) and per-item test subprocesses run with `--isolated` `PATH` (`[venv_bin, *toolroom_paths, *system_base_paths(host)]`), an allowlisted base environment (`LC_ALL=C.UTF-8`, `LANG=C.UTF-8`, `TZ=UTC`, `GIT_CONFIG_NOSYSTEM=1`, `GIT_CONFIG_GLOBAL=/dev/null`, zero ambient `PYTHONPATH` or tool override variables, and zero `.repo.env.local` or `.repo.shared.env` folding in unit tests), scratch-isolated `HOME` / `USERPROFILE` / `XDG_*` directories in per-item test runs, and fail-closed refusal on undeclared `native_tools`. Interactive `fm shell` (and `fm env.emit` without `--isolated`) keeps the caller's host `PATH` tail and user dotfiles intact.
5. **Sound-by-construction piecewise TOML reads:** Every TOML file read in `livery.workshop` and `livery.extensions.*` goes through `livery.workshop._toml` (`open_toml`, `read_toml_section`, `parse_toml_text`), enforced by `[phases.lint.toml-reads]` (and Clippy `disallowed_methods` in Rust crates). Subtree traversal emits `sys.audit("livery.piece.read", resolved_path, dotted_piece)`. Full-table materialisation (`to_dict()`, root iteration) or opening a file with zero `piece.read` events falls back to whole-file `files` recording so piecewise narrowing can never under-record.
6. **Uniform `toolroom-fs` VFS model (`WinFsp` on Windows, `ProjFS` retired):** Dynamic filesystem tracing, per-worker reach isolation (`/slot-<k>/...` virtual sub-views rather than racy PID-to-parent inspection), and per-slot virtual TOML projections target one uniform VFS architecture across Linux FUSE, macOS FSKit / NFSv3 loopback, and Windows `WinFsp` (paired with `strongroom` hardlink and ReFS block-clone views when no virtual mount is active). Windows `ProjFS` is retired from `toolroom-fs` design because NTFS hydration blinds warm-read and `absent` tracing and refuses `exFAT`.
7. **Standalone bare `fm` execution:** Every gate and task invocation runs as standalone bare `fm ...` or `fm -C=<worktree> ...` (never chained with `&&`, `;`, `||`, or wrapped in `cd`, `env`, `uv run`, or `.venv/bin/fm`).

## Phases

### Phase 1: Piecewise TOML gateway (`livery.workshop._toml`), `sys.audit` observer protocol, and `[phases.lint.toml-reads]`

Status: landed
Depends on: none

#### Deliverables
- Add `packages/workshop/src/livery/workshop/_toml.py` (re-exported in `livery.workshop.__all__`):
  - Per-process `(realpath, st_size, st_mtime_ns)` parsed-TOML cache avoiding repeated disk reads and `tomllib.loads` parses across a command or test process.
  - `TomlView` read-only mapping wrapper that fires `sys.audit("livery.piece.read", resolved_path, dotted_key)` when indexing or calling `.section(dotted_key)` and fires `sys.audit("livery.piece.whole", resolved_path)` when materialising the root mapping (`.to_dict()`, root iteration).
  - `open_toml(path)` bracketing raw file opens with thread-local `sys.audit("livery.piece.begin", resolved_path)` and `sys.audit("livery.piece.end", resolved_path)` in a `finally` block, `read_toml_section(path, dotted_key, default=None)`, and `parse_toml_text(text)` for in-memory TOML payloads.
- Add 3-line stdlib `sys.audit("livery.piece.*", ...)` brackets in lower-layer standalone config readers (`packages/footman/src/livery/footman/_config.py` for `pyproject.toml#tool.footman` and `packages/toolroom/src/livery/toolroom/_table.py` for `workshop.toml#toolroom`) with zero cross-package imports.
- Update `packages/extensions/pytest/src/livery/extensions/pytest/_observer.py`, `_runner.py`, and `_layout.py`:
  - Handle `livery.piece.begin`, `livery.piece.end`, `livery.piece.read`, and `livery.piece.whole` in `_ProcessObserver.audit`: suppress whole-file `self.files` insertion while `livery.piece.begin` is active on the current thread, record `file_stats` for mid-test mutation detection, collect `(rel_path, piece)` pairs, and promote any `piece.begin` file that recorded zero `piece.read` events (or fired `piece.whole`) to whole-file `self.files`.
  - Add `pieces: dict[tuple[str, str], str]` to `RawReads`, digested via `digest_piece(root, rel, piece, digesters=digesters)`, and merge with `runner_config_pieces` in `_merge_extra_reads`.
  - Replace `_layout.py`'s manual `with _observer.paused():` + `tomllib.loads` block with `read_toml_section(contract, "workspace.package-roots")`, removing the manual sync hazard between `_layout.py` and `_runner.py`.
- Migrate `tomllib` call sites across `packages/workshop/src` and `packages/extensions/*/src` to `livery.workshop._toml`.
- Add `packages/extensions/python/src/livery/extensions/python/_toml_reads.py` and register `[phases.lint.toml-reads]` (`platform-independent = true`) in `packages/extensions/python/src/livery/extensions/python/extension.toml` over `parsed_modules`: refuse `import tomllib` and `from tomllib import ...` in `src/` and root `tasks.py` across `livery.workshop` and `livery.extensions.*` outside `livery.workshop._toml`.

#### Acceptance
- [x] `fm check` passes green, including `lint.toml-reads`.
- [x] `fm test packages/workshop packages/extensions/pytest packages/extensions/python` passes unit tests proving: reading `open_toml(wt)["workspace"]["package-roots"]` records only `("workshop.toml", "workspace.package-roots")` so editing `[forge]` keeps the footprint valid; calling `.to_dict()` or opening a TOML file without reading any section promotes the file to whole-file `files`; a raw `Path("workshop.toml").read_text()` beside `open_toml` retains whole-file `files`; mid-test file mutation still marks `unrecorded = True`; and `lint.toml-reads` refuses raw `tomllib` imports in `workshop` and extension sources.
- [x] `fm layering.base-imports-no-extension` passes green.
- [x] `fm layering.graph` passes green.
- [x] `fm docs.build` passes green.

#### Audit
- **2026-12-31:** Verified `fm -C=<worktree> check` passed green across all phases including `lint.toml-reads`, `fm -C=<worktree> test packages/workshop packages/extensions/pytest packages/extensions/python` passed all piecewise TOML gateway, observer, and AST lint tests, `fm -C=<worktree> layering.base-imports-no-extension` passed green, `fm -C=<worktree> layering.graph` passed green, and `fm -C=<worktree> docs.build` built 927 pages with zero issues. Across 445 recorded workspace test items (151 in `packages/workshop`), `0` record whole-file `workshop.toml` and `445` (`151` in `packages/workshop`) record `pieces`-only reads.

---

### Phase 2: Hermetic verdict execution (`--isolated` `PATH`, allowlisted `env`, `$HOME` scratch sandbox, and strict `native_tools`)

Status: landed
Depends on: `notes/20261229-toolroom-architecture-and-spec-freeze-plan.md`

#### Deliverables
- Isolated verdict environment in `packages/workshop/src/livery/workshop/_env_tasks.py`, `_words.py`, `_phases.py`, and `_proved.py`:
  - Build `hermetic_step_env(root, base_env, *, record)` for all steps in `VERDICT_PHASES` (`format`, `lint`, `typecheck`, `typecomplete`, `test`): set `PATH` to `[venv_bin(root), *Env.for_project(root).emission()[0], *system_base_paths(host, base_env)]`, relying on `.toolroom/bin/` links and PE32+ trampolines for `system` and `host` tools while dropping mutable userland `PATH` entries (`/opt/homebrew/bin`, `/usr/local/bin`, `~/.cargo/bin`, `C:\Program Files\Git\cmd`).
  - Scrub ambient override variables (`PYTHONPATH`, `PYTHONSTARTUP`, `PYTHONWARNINGS`, `MYPYPATH`, `RUFF_*`, `CARGO_BUILD_*`, `RUSTFLAGS` outside extension-computed flags, `CFLAGS`, `CXXFLAGS`, `LDFLAGS`, `CMAKE_*`, `NODE_OPTIONS`, `NPM_CONFIG_*`) and pin `LC_ALL=C.UTF-8`, `LANG=C.UTF-8`, `TZ=UTC`, `GIT_CONFIG_NOSYSTEM=1`, and `GIT_CONFIG_GLOBAL=/dev/null`.
  - Add `--isolated` to `fm env.emit` while keeping bare `fm env.emit` and `fm shell` preserving the user's host `PATH` tail and dotfiles.
  - Feed resolved `words.env` and non-`{place}` extension `[env.*]` values into `step_fingerprint` in `_proved.py`, and exclude `.repo.env` from `FingerprintContext.root_config_files()` unless matched by a step's declared `inputs`.
- Per-item test sandboxing and `native_tools` enforcement in `packages/extensions/pytest/src/livery/extensions/pytest/_runner.py`, `_observer.py`, and `packages/workshop/src/livery/workshop/contract.toml`:
  - Point `HOME`, `USERPROFILE`, `APPDATA`, `LOCALAPPDATA`, `XDG_CONFIG_HOME`, `XDG_CACHE_HOME`, and `XDG_DATA_HOME` to a fresh empty `item_scratch / "home"` directory per test item, and omit `.repo.env.local` and `.repo.shared.env` keys unless opt-in `[tests] env = [...]` declares them on the package's `workshop.toml`.
  - Wrap `os._Environ` in `_observer.py` (`__getitem__`, `get`, `__contains__`) to record declared `[tests] env` keys read during item execution.
  - Enforce declared `native_tools` reach in `_runner.py`: verify every spawned non-Python executable resolves to `.venv/bin`, `.toolroom/state.cbor` `entry_points` within the package's tool reach (including `system` and `host` receipts), or a closed OS coreutils allowlist; fail undeclared host binaries immediately as a hermeticity violation naming `[toolroom] requires`.
  - Include `receipt.answered` (or deployment/graph `digest`) from `Env.for_project(root).receipts()` in tool version resolution for `system` and `host` tools.

#### Acceptance
- [x] `fm check` passes green across all packages under isolated `PATH`, scrubbed `env`, and `$HOME` scratch sandboxing.
- [x] `fm test packages/extensions/pytest packages/workshop` passes negative hermeticity tests proving: a decoy executable on outer `PATH` is unreachable; a poisoned `~/.gitconfig` in outer `HOME` is ignored; ambient `PYTHONPATH`, `TZ`, and `.repo.env.local` values do not leak into unit test items; and spawning an undeclared host binary fails red with a hermeticity diagnostic.
- [x] `fm layering.graph` passes green.
- [x] `fm docs.build` passes green.

#### Audit
- **2026-12-31:** Verified `fm -C=<worktree> check` passed green across all packages under isolated `PATH`, scrubbed ambient overrides, pinned `LC_ALL=C.UTF-8` / `LANG=C.UTF-8` / `TZ=UTC` / `GIT_CONFIG_NOSYSTEM=1` / `GIT_CONFIG_GLOBAL=/dev/null`, per-item `$HOME` / `$XDG_*` scratch sandboxing, and strict `native_tools` reach verification; `fm -C=<worktree> test packages/extensions/pytest packages/workshop` passed all negative hermeticity tests (`test_pytest_hermetic.py` and `test_workshop_hermetic_cbor.py`); `fm -C=<worktree> layering.graph` passed green; and `fm -C=<worktree> docs.build` built 927 pages with zero issues.

---

### Phase 3: Compact CBOR `UnitRow`, `(input_fp, hermetic_fp)` split, and bounded 100-entry `HermeticDescriptor` ring

Status: landed
Depends on: Phase 2

#### Deliverables
- `HermeticDescriptor` and bounded 100-entry ring (`HERMETIC_RING_LIMIT = 100`) in `packages/workshop/src/livery/workshop/_proved.py` and `_local_strongroom.py`:
  - Deterministic-CBOR `HermeticDescriptor` (`schema = 1`) holding `platform` (`os`, `image`, `libc`, `min_glibc`, `runtimes`), `toolroom_fp: bstr(32)` (read directly from `.toolroom/state.cbor["fp"]` via `Env.fingerprint()`), `tools: {name: {version, answered?, digest?}}`, `dists: {norm_name: version}`, and `env: {key: value}`, keyed by `hermetic_fp = sha256(cbor.encode(descriptor))` (`bstr(32)`).
  - Persist `hermetic/<hex>.cbor` on git `proved/*` refs and in a `hermetic` `ProllyMap` (`_HERMETIC_REF = "hermetic"`) in `ProofStore`, retaining the 100 most recently referenced `hermetic_fp` descriptors on write and `sweep_proved_store` / `ProofStore.prune`.
- Compact CBOR `UnitRow` and `Footprint` v2 (`_footprint.py`, `_proved.py`, `_local_strongroom.py`):
  - Bump proved row schema and encode `UnitRow` and `ReadSetEntry` in deterministic CBOR (`input_fp: bstr(32)`, `hermetic_fp: bstr(32)`, `verdict: tstr`, `counts: [uint, uint, uint, uint]`, `sha: bstr(20)`, `run: tstr`, `branch: tstr`, `trigger: tstr`, `when: tstr`, `since: tstr`), removing `Platform` from both `UnitRow` and `ReadSetEntry`.
  - Compact `Footprint` v2 (`reads/<hex>.cbor`): replace `{dist: version}` and `{tool: version}` maps with sorted `dists: [tstr]` and `native_tools: [tstr]` name lists (and optional `env_keys: [tstr]`), keeping version strings once in `HermeticDescriptor`.
  - Two-tier `hermetic_matches` evaluator:
    1. Warm fast path: compute `current_hermetic_fp` once per walk; when `entry.hermetic_fp == current_hermetic_fp`, skip `HermeticDescriptor` decoding and skip `dists` and `native_tools` version checks completely.
    2. Cross-tier path (`entry.hermetic_fp != current_hermetic_fp`, such as desk reading CI `proved/main/*`): decode `HermeticDescriptor` from the 100-entry ring once per distinct `hermetic_fp`, check `Platform.matches(exact_image=..., ignore_os=...)`, memoize the descriptor pair, and verify only the `dists`, `native_tools`, and `env_keys` referenced by that unit or `Footprint`; fail closed when an unmatched `hermetic_fp` has been evicted past the 100-entry ring.
  - Extend `item_read_details` / `fm ci.narrowing` diff explanations to diff two `HermeticDescriptor` blobs and report the specific tool, distribution, env variable, or platform field that caused a miss.

#### Acceptance
- [x] `fm check` passes green.
- [x] `fm test packages/workshop` passes unit tests proving: a 3-entry CBOR `UnitRow` encodes in `<= 250` bytes; warm matching with `entry.hermetic_fp == current_hermetic_fp` performs zero `HermeticDescriptor` reads; cross-tier CI-to-desk matching succeeds across runner image and Python patch differences when touched `dists` and `tools` match; bumping an untouched distribution in `.venv` changes `hermetic_fp` while still matching items whose `Footprint.dists` excluded that distribution; and an evicted unmatched `hermetic_fp` (>100 descriptors) fails closed and re-runs.
- [x] `fm docs.build` passes green.

#### Audit
- **2026-12-31:** Verified `fm -C=<worktree> check` passed green, `fm -C=<worktree> test packages/workshop packages/git packages/footman packages/extensions/pytest packages/extensions/python` passed all CBOR `UnitRow`, `Footprint` v2, `HermeticDescriptor` 100-entry ring, warm fast-path, cross-tier CI-to-desk matching, dual-read `.cbor`/`.json` migration, and diagnostic diff tests (with a 3-entry CBOR `UnitRow` encoding in `245` bytes, `<= 250` bytes), and `fm -C=<worktree> docs.build` built 927 pages with zero issues.

---

### Phase 4: Continuous hermeticity and narrowing ratchet (perturbed scheduled audit + wall-time `fm ci.narrowing --replay` + budgets)

Status: pending
Depends on: Phase 1, Phase 2, Phase 3

#### Deliverables
- Adversarial perturbed audit mode (`packages/workshop/src/livery/workshop/_ci_tasks.py`, `packages/extensions/pytest/src/livery/extensions/pytest/_runner.py`):
  - Under `WORKSHOP_TRIGGER in ("audit", "scheduled")` and local `fm test --audit-hermetic`, execute test items inside a perturbed outer environment: relocated workspace symlink/path prefix, honey-binaries on outer `PATH` (exiting `99` if reached), honey-configs in outer `HOME` and `XDG_CONFIG_HOME`, outer `TZ=Pacific/Kiritimati`, fresh `PYTHONHASHSEED`, and a `socket.connect` non-loopback network guard (unless marked `@pytest.mark.live` or `@pytest.mark.network`).
  - Record any proved-green unit that fails under perturbation as a hermeticity `Escape` in `ESCAPES` (putting the package back to whole runs) and open or update a deduplicated forge issue in `ci.audit-verdict` via `livery.forge`.
- Wall-time-weighted commit replay scoreboard (`packages/workshop/src/livery/workshop/_narrowing_report.py`, `fm ci.narrowing --replay=<N> [--json]`):
  - Replay the last `N` (default `200`) first-parent commits on `main` against recorded `Footprint` v2, `step_fingerprint`, and `HermeticDescriptor` entries weighted by `DURATIONS` wall-clock seconds.
  - Report: (1) mean selected CI wall-seconds per commit (% of full gate), (2) top 15 bottleneck artifacts ranked by `touch_frequency * invalidated_wall_seconds` classified into `whole_file_toml`, `barrel_module`, `unrecorded_fallback`, and `hermetic_churn`, and (3) candidate manifests for `read_toml_section` or future `toolroom-fs` per-slot TOML projections.
- Monotonic workspace narrowing ratchets (`tests/test_workshop_workspace_invariants.py` and `fm ci.narrowing --check`):
  - Assert `0` recorded item footprints carry a whole-file `files` entry on root `workshop.toml`, root `pyproject.toml`, `uv.lock`, or `toolroom.lock` (`pieces`-only).
  - Assert `0` unallowlisted `unrecorded = True` items across `[tests] selection = "on"` packages.

#### Acceptance
- [ ] `fm check` passes green, including the monotonic manifest-piece and `unrecorded` ratchets.
- [ ] `fm test --audit-hermetic packages/footman packages/git packages/extensions/pytest` passes green under perturbed outer `PATH`, `HOME`, `TZ`, and loopback-only network guard, with negative tests proving a deliberate leak logs an `Escape`.
- [ ] `fm ci.narrowing --replay=50` exits 0 and prints wall-time-weighted bottleneck rankings.
- [ ] `fm ci.narrowing --replay=50 --json` exits 0 and emits valid structured JSON metrics.
- [ ] `fm docs.build` passes green.

## Temporary, replaced by

| Scaffold | Introduced in | Replaced by | Retired in |
|---|---|---|---|
| Python `.pth` `sys.addaudithook`, `os.stat` wrappers, `os._Environ` wrapper, and `sys.audit("livery.piece.*")` in-process observer | Existing / Phases 1 & 2 | Native `toolroom-fs` VFS mount views (`/slot-<k>/...` per-worker reach projections and virtual sliced TOML projections) across Linux FUSE, macOS FSKit / NFSv3 loopback, and Windows `WinFsp` | `toolroom-fs` stage |

## Decision record

- **2026-12-29:** Split unit proof identity into `(input_fp: bstr(32), hermetic_fp: bstr(32))` in deterministic CBOR and store the newest 100 `HermeticDescriptor` records in a shared lookup ring so per-unit rows stay minimal (~150 to 180 bytes) while preserving `O(1)` warm hits, cross-tier CI-to-desk matching, and human-readable invalidation diffs.
- **2026-12-29:** Route all first-party TOML reads in `livery.workshop` and `livery.extensions.*` through `livery.workshop._toml` (`TomlView` / `read_toml_section`), enforced by `[phases.lint.toml-reads]` and paired with stdlib `sys.audit("livery.piece.*", ...)` events so piecewise TOML narrowing is automatic and later slots into `toolroom-fs` per-slot virtual TOML projections for third-party native binaries.
- **2026-12-29:** Run `VERDICT_PHASES` and per-item pytest subprocesses under `--isolated` `PATH` (`system_base_paths` + `.toolroom/bin` linked `system`/`host` tools), an allowlisted `env` (`TZ=UTC`, `LC_ALL=C.UTF-8`, no `PYTHONPATH` or `.repo.env.local`), scratch-isolated `$HOME`/`XDG_*`, and fail-closed `native_tools` verification, while keeping `fm shell` ergonomic.
- **2026-12-29:** Structure hermeticity and narrowing as a continuous two-loop ratchet: an adversarially perturbed scheduled audit loop catching escapes automatically, and a wall-time-weighted `fm ci.narrowing --replay` leaderboard paired with monotonic zero-whole-manifest-read and zero-`unrecorded` ratchets.
- **2026-12-29:** Standardize Windows `toolroom-fs` planning on `WinFsp` (alongside existing `strongroom` NTFS hardlink and ReFS block-clone views) and retire `ProjFS` from `toolroom-fs` design because NTFS placeholder hydration blinds warm-read and `absent` tracing and refuses `exFAT`.
- **2026-12-31:** Keep `livery.extensions.pytest._layout` stdlib-only during early `pytest11` plugin bootstrap by emitting `sys.audit("livery.piece.*", ...)` directly around `tomllib` (enforced by `lint.toml-reads` verifying `livery.piece.*` audit emission) so scoped pytest sessions continue loading zero `livery.workshop` modules.
- **2027-01-01:** A stored result must match in every job that works on the same checkout, so nothing in its identity comes from what one job installed. CI selected 251 Ubuntu test files (1,272 s) for a pull request of two Rust lines, and one of them (5 s) had a real reason. Three causes, each now pinned by a test:
  - A host tool's answer (`git`) was compared although the job that plans the tests installs no tool and has no answer. It is compared only by a job that has one (155 files with `git` alone, 454 s).
  - A test that looked at `.toolroom/state.cbor` recorded it as an input. The recorder leaves `.toolroom/` out (41 files, 415 s).
  - The fallback fingerprint of an item without a complete record named the installed distributions: 114 in a test job, 132 in the plan. It names what `uv.lock` pins for the package and for the workspace root, and an installed distribution only where it differs from the lock (19 files, 282 s).

## Open

1. **Toolroom spec freeze prerequisite for Phase 2 (Owner: Willem):** Land [20261229-toolroom-architecture-and-spec-freeze-plan.md](20261229-toolroom-architecture-and-spec-freeze-plan.md) (`state.cbor["fp"]`, `Env.fingerprint()`, `system`/`host` `.toolroom/bin` linking, and `system_base_paths()`) on `main` before starting Phase 2. Phase 1 (`Depends on: none`) can proceed immediately in parallel.
