# Dynamic Variant Matrix, Unit-Level Sharding, and WASM-Ready Workshop Extension SDK

Status: active

Companion to [20261223-repository-dependency-graph.md](20261223-repository-dependency-graph.md), [20261229-rust-architecture-and-performance.md](20261229-rust-architecture-and-performance.md), [20261229-toolroom-architecture-and-spec-freeze-plan.md](20261229-toolroom-architecture-and-spec-freeze-plan.md), and [20261229-hermeticity-and-narrowing-plan.md](20261229-hermeticity-and-narrowing-plan.md).

## Ground-truth contracts (do not violate)

1. **Downward-only DAG and zero-dependency `livery-workshop-sdk`:** Never create `livery/__init__.py`. `livery-workshop-sdk` (`packages/workshop-sdk`, module `livery.workshop_sdk`) depends solely on the Python standard library (`dependencies = []`), importing zero modules from `livery.workshop`, `livery.strongroom`, `livery.forge`, `livery.git`, `livery.ci`, `livery.toolroom`, `livery.tools`, or `livery.extensions.*`. Extensions that also register Footman CLI task groups (`plugin = ...`) may depend on `livery-footman` for CLI task registration alongside `livery-workshop-sdk`.
2. **WASM-ready value-in/value-out ABI and one way per capability:** Every input and output across `livery.workshop_sdk` is CBOR/WIT-serializable data (scalars, `bytes`, tuples/lists, dicts, and frozen value records: `PackageInfo`, `StepInput`, `UnitResult`, `ExecRequest`, `ExecResult`, `DirEntry`, `ActionRequest`, `ActionResult`, `DeployTarget`, `DeployOutcome`). No `Path` objects, `Repository` sockets, `livery.git.Series` handles, `ProofStore` or `CoverageStore` instances, or Python callables cross the host-guest boundary. Each capability has one path:
   - **Configuration:** pre-resolved judged `config` map scoped to `[contract]` sections and `[phases.*.*.options]` declared by the extension (automatically recording section-level TOML digests into `Footprint`), retiring `read_contract`, `read_package_contract`, `effective_package_contract`, `load_contract`, `load_contract_unjudged`, and `step_option` from extension code.
   - **Workspace files:** sparse-transparent read-only VFS (`read_file(relpath) -> bytes | None`, `list_dir(relpath) -> tuple[DirEntry, ...]`) recording file, piece, and directory-listing digests into `Footprint`, retiring `package_file_bytes`, `sparse_file_bytes`, `sparse_head_blobs`, `is_sparse_checkout`, and direct filesystem walks in steps and queries.
   - **Tool execution:** single `exec(ExecRequest) -> ExecResult` host call resolving binaries on the step's hermetic toolroom `PATH`, enforcing declared `tools = [...]` and `host-tools`, and recording invoked `ToolReceipt` digests into `Footprint`, retiring `deployed_tool`, `try_deployed_tool`, `undeployed`, `tool_receipts`, `store_home`, and guest `livery.tools.*` calls.
   - **Fragments:** single engine (`_fragment_engine.py` + `_shipped_files.py`), retiring `_fragments.py` and `generated_header` from extension code.
   - **Target scoping:** pre-narrowed `StepInput(target, units, files, config, fix_mode)` supplied by the host, retiring `workspace_root`, `discover_packages`, `raw_packages`, `scoped_packages`, `scoped_files`, and `selected_files` from steps.
   - **Queries and ecosystem hooks:** pure declarative rules in `extension.toml` (`package.detect`, `graph.part-rules`, `ci.fold` merge strategies, `when`-guarded `[queries]` and `[toolroom]` literals) or named guest exports (`answer_query`, `discover_units`, `run_step`, `render_tree`, `ecosystem_action`), retiring callable-returning queries across the SDK boundary.
3. **Unified `ProvedBackend` (Git + Strongroom) and single proof-and-parts validity:** Workshop core owns `Footprint` storage, escape detection, duration-balanced shard packing, and compact CBOR generic namespaced `parts` (`"coverage"`, etc.) behind one internal `ProvedBackend` protocol with two concrete implementations: `GitProvedBackend` (`refs/workshop/proved/*` and `proved-parts/*`) and `StrongroomProvedBackend` (`ProllyMap` CBOR in `.workshop/strongroom/`, warm-seeded from Git and ready for remote Strongroom backing), retiring the coverage-specific `CoverageStore` split and all `74` `proved`/shard exports from `livery.workshop.__all__`. Both backends share one validity rule: a unit `(unit_id, variant)` is skipped if and only if `ProvedBackend` holds a green verdict at `(input_fp, hermetic_fp)` (across current and kept entries) **and** holds every required active `part` (such as `"coverage"` when coverage is enabled). Missing-proof or missing-part units are scheduled once in `RunPlan` and executed once in `check`; `coverage.leg` `top_up()` re-execution and shard-side `git fetch refs/workshop/*` are retired.
4. **WIT-style capability tiers across all `37` extensions:**
   - `13` config-only extensions (`basedpyright`, `clang-format`, `clang-tidy`, `clippy`, `launchers`, `mypy`, `pages`, `pyrefly`, `ruff`, `rumdl`, `rustfmt`, `ty`, `typos`) ship `0` lines of Python and `0` runtime dependencies on `livery-workshop` or `livery-workshop-sdk`.
   - `20` hermetic code-bearing extensions (`agents`, `astro`, `changelog`, `cloudflare`, `cmake`, `conan`, `coverage`, `cpp`, `docs`, `kani`, `lfs`, `maturin`, `mkdocstrings`, `nanobind`, `nextest`, `pytest`, `python`, `rust`, `scikit-build-core`, `ssh`) use only the `5` base hermetic host calls (`read_file`, `list_dir`, `answer`, `exec`, `log`).
   - `1` telemetry extension (`observatory`) declares `[capabilities] store-read = ["metrics", "queue/state", "proved/batches"]` and `store-write = ["observatory/index"]` in `extension.toml` to access data-only `read_series` / `write_series` on `livery.workshop_sdk` with zero `livery.git` or `livery.workshop` imports.
   - `3` forge/control-plane extensions (`issues`, `queue`, `workflow`) remain external extensions on `livery-workshop` until their control-plane capability world is specified (`Open` #1).
5. **Single unit-graph narrowing engine, per-step root attribution, and module-reach provider invalidation:** Collapse the four separate selection mechanisms (`_graph.py` `affected_from_paths`, `_influence.py` `Inputs`, `_proved.py` package `decide_units` vs item `unrecorded_fallback_fingerprint`, and `coverage/_leg.py` `top_up`) into one unit-graph decision engine over `(unit_id, variant)`. Retire global `_attribute -> None` ("outside the packages; everything runs") blowups for tool configs and tool locks: root files rendered by an extension's `[fragments]` (`ruff.toml`, `rustfmt.toml`, `clippy.toml`, `mypy.ini`, `pytest.toml`, `.config/nextest.toml`, `pyrefly.toml`, `rumdl.toml`, `.typos.toml`) widen only that extension's steps (narrowed further by piece-level TOML section digests via `_toml.py`); `toolroom.lock` `[tools.<name>]` diffs wake only steps declaring `<name>` in `tools = [...]`; `uv.lock` and `Cargo.lock` diffs wake only packages whose resolved closure moved (deriving cross-OS Python distribution digests in `ci.plan` from `uv.lock` target-platform markers rather than the Linux planner host's `.venv` `installed_dists`); dynamic `Footprint` readers wake automatically via the read-set index; and only CI bootstrap or workflow definitions (`setup.sh`, `.github/workflows/ci.yml`, `workshop.toml` `[ci]`) widen the whole pipeline. `FingerprintContext.provider_code_digest` hashes the transitive Python module import reach of each step's declared callables plus its `extension.toml` (resolving `livery.workshop.__init__._EXPORTS` lazy re-exports to their defining submodules) rather than whole-package `runtime_dependency_paths`. In `_evaluate_leg_plan`, `decide_units` wakes on pull requests and `livery-queue/*` batches never schedule target packages outside `affected_from_paths` + `affected_recorded_items` unless one of the step's reachable provider modules, governing `extension.toml` files, tool pins, or `[toolchain.<ext>]` settings moved. Cold graph reach and unrecorded-unit fallback share one `RepositoryGraph.reach` rule (honoring `dependency-surface = "interface"` uniformly so package-level and unit-level validity cannot disagree).
6. **Orthogonal `scope = "workspace" | "package" | "unit"` and single `variants = [...]` dynamic matrix:** Every step decomposes along `scope` (`workspace`, `package`, or `unit`, where `units` is either `units = "module:function"` or declarative `units = { query = "<name>" }`). `variants` (`strs`, e.g. `[]`, `["os"]`, `["os", "python"]`, extensible via `[ci.variants]` or extension declarations such as `"gpu"`, `"arch"`, `"browser"`, `"forge"`, `"sanitizer"`) is the sole expansion mechanism, retiring `platform-independent`, `[phases.*.*.matrix]` (`_words.py`), `ci.test-items`, `flags = ["shard"]`, `pytest/_slice.py`, and hardcoded `static`/`docs`/`test` CI jobs. Every leg between `plan` and `gate` is a `(variant, shard)` entry in one auto-sharded dynamic matrix (`base` for `variants = []` with `skip_native_sync = true`; `["os"]` co-scheduled onto `{os, primary_py}` when active). Per-shard `sync_tools`, `skip_native_sync`, and workflow cache restore gates for `toolroom` and `cargo` are derived strictly from the unproved units assigned to that individual `(variant, shard)`.
7. **Windows ReFS / Dev Drive placement and zero-copy Strongroom materialization:** On CI jobs with `RUNNER_TEMP` (on `D:\`, which is NTFS on GitHub-hosted `windows-latest`: `actions/runner-images#15315` made it ReFS on 2026-11-30 and was reverted on 2026-12-02) or `WORKSHOP_RUNNER_CACHE_DIR` (persistent ReFS Dev Drive on self-hosted Windows runners), `setup.sh` and job-placed extension env declarations place `TMP`, `TEMP`, `TMPDIR`, `UV_CACHE_DIR`, `FOOTMAN_DATA_DIR`, `CARGO_HOME`, and `CONAN_HOME` on the runner's `D:\` / cache volume rather than `C:\` NTFS (`C:\Users\runneradmin\AppData\Local\Temp` or `\.conan2`). `packages/strongroom/src/livery/strongroom/_views.py` only skips `hardlink` for `is_loose and executable` when `os.name == "posix"` (since `_chmod_file` does not mutate inode modes on Windows), and `packages/strongroom/src/livery/strongroom/_rungs.py` wires `clone_windows` via `FSCTL_DUPLICATE_EXTENTS_TO_FILE` ReFS block-cloning (falling back cleanly to `hardlink` when the volume does not support block-cloning).
8. **Standalone bare `fm` execution:** Every gate and task invocation runs as standalone bare `fm ...` or `fm -C=<worktree> ...` (never chained with `&&`, `;`, `||`, or wrapped in `cd`, `env`, `uv run`, or `.venv/bin/fm`).

## Phases

### Phase 1: First-principles narrowing relief, per-step root attribution, Windows Strongroom zero-copy & ReFS temp placement, module-reach `provider_code_digest`, pruning unused `livery-workshop` dependencies and `168` unused `__all__` exports, and Issue `#2536` fixes

Status: landed
Depends on: none

#### Deliverables
- Replace global `_attribute -> None` blowups in `packages/workshop/src/livery/workshop/_graph.py` and `packages/workshop/src/livery/workshop/_plan.py` for extension-rendered root `[fragments]` destinations (`ruff.toml`, `rustfmt.toml`, `clippy.toml`, `mypy.ini`, `pytest.toml`, `.config/nextest.toml`, `pyrefly.toml`, `rumdl.toml`, `.typos.toml`) and `toolroom.lock` with per-step widening (waking only steps owned by the fragment's extension or steps declaring a changed `toolroom.lock` `[tools.<name>]` pin in `tools = [...]`).
- Derive target-platform Python package digests during `ci.plan` from `uv.lock` markers for the target leg's OS/Python instead of passing the Linux planner host's `installed_dists` to Windows/macOS leg evaluations.
- Align `unrecorded_fallback_fingerprint` in `packages/workshop/src/livery/workshop/_proved.py` with `decide_units` `interface` dependency-surface rules, and update `_missing_states` in `packages/extensions/coverage/src/livery/extensions/coverage/_leg.py` to check `record.at(path, key)` (covering both `record.units` and `record.kept`) so `coverage.leg` never triggers a false second `pytest` pass while `top_up` awaits retirement in Phase 2.
- Fix Strongroom Windows toolchain materialization: restrict the `is_loose and executable` hardlink bypass in `packages/strongroom/src/livery/strongroom/_views.py` to `os.name == "posix"`, implement `clone_windows` (`FSCTL_DUPLICATE_EXTENTS_TO_FILE` ReFS block-cloning, falling back to `RungUnavailable` -> `hardlink` on non-ReFS volumes) in `packages/strongroom/src/livery/strongroom/_rungs.py`, and avoid caching duplicate `store/index/extracted` copies beside `store/objects/pack` when loose/unpacked thresholds or cache paths apply.
- Keep all Windows CI temp and package traffic off `C:\` and on `D:\`: export `TMP`, `TEMP`, and `TMPDIR` under `$RUNNER_TEMP/tmp` (or `$_cache_base/tmp`) in `packages/workshop/src/livery/workshop/_entry.py` (`setup.sh`), report each drive's filesystem in the job's log and trust a ReFS Dev Drive this machine does not trust (`_windows_drive.py`, called by the sync `setup.sh` starts), declare job-placed `CONAN_HOME` in `packages/extensions/conan/src/livery/extensions/conan/extension.toml`, and add a Windows ReFS / Dev Drive check to `fm doctor`.
- Drop unused `livery-workshop` runtime dependencies from `pyproject.toml` on existing declaration-only packages (`ruff`, `rumdl`, `pyrefly`, `ty`, `typos`, and `toolroom-registry`).
- Prune the `168` symbols from `packages/workshop/src/livery/workshop/__init__.py` (`__all__` and `_EXPORTS`) that zero extension `src/` modules reference, updating internal `workshop` tests or `lodge` callers to import their narrow defining modules or `livery.workshop.testing`.
- Narrow `FingerprintContext.provider_code_digest` in `packages/workshop/src/livery/workshop/_proved.py` to transitive AST module-import reach seeded from each step's declared callables (`module:function`) and `extension.toml`, resolving `livery.workshop.__init__._EXPORTS` entries to concrete submodules while keeping `packages/workshop/tests/test_workshop_p1_soundness.py` green when any actually imported provider or runtime-dependency module changes.
- Intersect `_evaluate_leg_plan` in `packages/workshop/src/livery/workshop/_plan.py` on `pull_request` and `livery-queue/*` batch runs with static graph reach + read-set wakes + provider-moved step reach so edits to `strongroom`, `toolroom`, `forge`, `footman`, or `workshop` planner modules never schedule unrelated packages (`packages/rust/cbor`, `packages/rust/os`, `packages/website`, `packages/tools-site`, `packages/extensions-site`, `packages/ci`, `packages/tools`).
- Fix `dir_listing_digest` in `packages/workshop/src/livery/workshop/_footprint.py` by adding `"target"` to `_IGNORED_ENTRIES` and supporting root-anchored `/<dir>/` entries in `_gitignore_dir_names(root)` when `norm_rel == ""`, and stamp promoted `proved-parts` rows with the promotion timestamp as `since` on `main` so `recorded(..., before=checkout_time)` isolates in-flight sharded runs from mid-run queue promotions (closing Issue `#2536`).

#### Acceptance
- [x] `fm check` passes green.
- [x] `fm test packages/workshop packages/strongroom packages/extensions/coverage packages/extensions/conan` passes unit tests proving: editing `ruff.toml` schedules only `lint.ruff` and `format.ruff` (zero `pytest`, `nextest`, or `kani` units, and zero Windows legs); editing one `[tools.<name>]` pin in `toolroom.lock` wakes only steps declaring `<name>` in `tools = [...]`; cross-OS `ci.plan` on Linux produces identical Python distribution digests to a Windows runner (`colorama` marker agreement); editing a private module (`_tools.py`) whose public `interface` digest is unchanged does not wake downstream `unrecorded_fallback_fingerprint` items or trigger a second `pytest` run in `coverage.leg`, and `_missing_states` hits `record.kept` ring entries via `record.at(path, key)`; on Windows (`os.name == "nt"`), `_materialize_blob` uses `clone` (on ReFS) or `hardlink` (never `copy`) for read-only loose executables, and `setup.sh github` exports `TMP`/`TEMP`/`TMPDIR` and `CONAN_HOME` under `RUNNER_TEMP`; editing a `strongroom` or `toolroom` module unreachable from `lint.kani` leaves `step_fingerprint` for `lint.kani` unchanged; editing an imported module or `extension.toml` moves the key; `_evaluate_leg_plan` on a `pull_request` or `livery-queue/*` batch run touching only `packages/strongroom/src/` does not schedule `packages/rust/cbor` or `packages/rust/os`; `dir_listing_digest(root, ".")` is invariant to untracked `<root>/target/` and root-anchored `/<dir>/` `.gitignore` directories across shards; and `recorded(..., before=checkout_time)` ignores a `proved-parts` promotion whose source measurement `since` predates `checkout_time`.
- [x] `fm workflow.release.rehearse` passes green.
- [x] `fm layering` passes green.
- [x] `fm docs.build` passes green.

#### Audit

**Audit (2026-12-31):**
- **Items verified:** Per-step root attribution (`root_fragment_owners`, `toolroom_lock_changed_tools`, `step_widened_by_scope`) in `_graph.py`, `_plan.py`, and `_quality.py`; cross-OS `uv.lock` PEP 508 target-platform distribution resolution (`uv_lock_distributions_for_platform`) in `_proved.py` and `_plan.py`; `interface`-aligned `unrecorded_fallback_fingerprint` and `record.at(path, key)` `kept`-ring hits in `coverage/_leg.py`; Windows ReFS `clone_windows` (`FSCTL_DUPLICATE_EXTENTS_TO_FILE`), POSIX-only `is_loose and executable` hardlink bypass, and direct packed-blob decompression in `packages/strongroom`; Windows ReFS / Dev Drive `TMP`/`TEMP`/`TMPDIR` placement + non-fatal `fsutil devdrv trust` in `setup.sh` (`_entry.py`), `with_runner_temp` (`_env_tasks.py`), job-placed `CONAN_HOME`, and `fm doctor`; `livery-workshop` runtime dependency removal on `ruff`, `rumdl`, `pyrefly`, `ty`, and `typos` (`packages/toolroom-registry/pyproject.toml` landed in the parallel registry PR); `livery.workshop.__all__` pruned from `492` to `331` exports (`161` pruned from `__all__`, `164` from `_EXPORTS`, retaining `apply_project` for `workflow/_update_driver.py` plus `Caused` and `extension_governance` for the parallel `queue` test suite and routing internal e2e harness imports through `livery.workshop.testing.harness`); AST module-reach `provider_code_digest` in `_proved.py` and PR/`livery-queue/*` diff-reach intersection in `_plan.py`; `dir_listing_digest` `"target"` + root-anchored `/<dir>/` `.gitignore` invariance and promotion-stamped `proved-parts` `since` (Issue `#2536`); stat-keyed `_declaration.read` cache (`PF5`, `47.9 ms -> 13.0 ms` across 50 warm passes); default `timeout-minutes = 30` and `pytest` per-item timeout + `as_completed` streaming (`PP6`); and `pages.yml` `**/tests/**` trigger exclusion + cache-hit tool/native sync bypass.
- **Command evidence:** `fm sync` (0 drift), `fm test packages/workshop packages/strongroom packages/extensions/coverage packages/extensions/conan packages/extensions/pytest` (green), `fm layering` (green across all 6 layering steps), `fm docs.build` (green, 924 pages, 0 warnings), `fm check` (green), and `fm workflow.release.rehearse` (green).
- **Contracts checked:** Ground-truth contracts 1, 5, 7, and 8 verified intact (`fm layering.graph`, `fm layering.private-reaches`, `fm layering.declared-imports`, `test_workshop_vocabulary.py`, and `test_workshop_p1_soundness.py` all green; no `livery/__init__.py`).

---

### Phase 2: Unified `ProvedBackend` (`GitProvedBackend` + `StrongroomProvedBackend`), single unit-graph proof-and-parts validity retiring `coverage.leg` `top_up`, `scope = "unit"` engine decomposition, `UnitResult` parts protocol, and Kani per-proof sharding

Status: landed, except per-proof Kani units (open below)
Depends on: Phase 1

#### Deliverables
- Introduce `ProvedBackend` in `packages/workshop/src/livery/workshop/_proved_backend.py` with `GitProvedBackend` (`refs/workshop/proved/*` and `proved-parts/*`) and `StrongroomProvedBackend` (`ProllyMap` CBOR in `.workshop/strongroom/`, generalizing `ProofStore` and `CoverageStore` in `_local_strongroom.py` into generic unit rows, `Footprint` blobs, durations, and compact CBOR namespaced `parts` with Git warm-seeding).
- Collapse `_graph.py`, `_influence.py`, `_proved.py`, and `coverage/_leg.py` unit selection into one `decide_units` pass over `(unit_id, variant)` requiring both a green verdict and all active required `parts` (such as `"coverage"`) at `(input_fp, hermetic_fp)`.
- Add `scope = "unit"`, `units` (`"module:function"` or `{ query = "<name>" }`), and `UnitResult(unit, status, duration_ms, message, reads, parts)` to `contract.toml`, `_declaration.py`, `_steps.py`, `_plan.py`, `_phases.py`, `_shard.py`, and `_fold.py`. The engine owns `Footprint` persistence, escape detection, duration-balanced shard packing, `SHARD_FILE` completeness proofs, and compact CBOR `parts` storage/unioning across both backends.
- Delete `coverage.leg` `top_up()` re-execution and shard-side `git fetch refs/workshop/*`: `plan` hands each shard its final `RunPlan` unit list, `check` runs every unproved or missing-part unit once and records compact CBOR `UnitResult.parts["coverage"]`, and `ci.fold` unions compact CBOR coverage parts in `gate` (eliminating the `82s` JSON tree re-parse in `coverage.union`).
- Migrate `pytest`, `nextest`, and `coverage` onto `UnitResult(..., parts={"coverage": ...})` and host-supplied merged `parts`, deleting `packages/extensions/pytest/src/livery/extensions/pytest/_slice.py`, `SETS_FILE`, `ci.test-items`, `flags = ["shard"]`, extension-side `CoverageStore` / `PROVED_PARTS` calls, and all `74` `proved`/shard symbols from `livery.workshop.__all__`.
- Migrate `packages/extensions/kani` (`[phases.lint.kani]`) to `scope = "unit"` enumerating `#[kani::proof]` harnesses (`<crate>::<harness_fqn>`), narrowing to affected proofs by Rust symbol/module reach and per-proof `Footprint` read-sets, and running assigned shard units in one compile per crate (`--exact --harness <fqn>`).

#### Acceptance
- [x] `fm check` passes green.
- [x] `fm test packages/workshop packages/extensions/pytest packages/extensions/nextest packages/extensions/coverage packages/extensions/kani` passes green proving: both backends pass the same conformance tests (`test_workshop_proved_backend.py`); a green verdict missing a required `"coverage"` part is scheduled once in `RunPlan` without `top_up()` or a shard-side `git fetch refs/workshop/*`; a stored part in a format the workshop no longer reads counts as missing, so its unit runs again; `ci.fold` unions CBOR coverage parts without reparsing JSON trees; and `CoverageStore`, `_slice.py`, `SETS_FILE` and `ci.test-items` are gone.
- [x] Every `proved`/shard symbol that no extension's source imports is absent from `livery.workshop.__all__` (`37` removed).
- [x] The `33` exports left from `_proved.py`, `_shard.py` and `_footprint.py` leave `livery.workshop.__all__` as their last importers move to `livery-workshop-sdk` (Phase 6), apart from those `issues`, `queue` and `workflow` still read; the allowlist in `tests/test_extension_imports.py` names them.
- [ ] Editing one Rust module narrows `lint.kani` to reachable `#[kani::proof]` harnesses, and multiple harnesses of one crate split across shards and compile once per shard with repeated `--exact --harness` flags. Kani runs in no CI run for now, so this speeds up a desk gate alone. A shard's record now holds every step that divides its items, so `lint.kani` can add to it beside `test.pytest`.
- [x] `fm docs.build` passes green.

---

### Phase 3: Single fragment engine (retiring `_fragments.py`), declarative config-only primitives, and converting `7` extensions to `0 LOC` (`6 -> 13` config-only)

Status: landed
Depends on: Phase 2

#### Deliverables
- Delete `packages/workshop/src/livery/workshop/_fragments.py` and route `[phases.<phase>.<step>.fragments]` directly into `_fragment_engine.py` `Fragment` records gated by `when = "step_enabled['<phase>.<step>']"`.
- Support `when` expression guards (reusing `_evaluate_when` from `_fragment_engine.py`) on `[queries]` and `[toolroom]` contributions in `_declaration.py` and `_queries.py`.
- Expose judged `contract` (scoped to declared keys) and locked `tool_versions` in `_shipped_files.py` Jinja render data.
- Update `_words.py` `run_tool` to resolve `argv[0]` against the step's hermetic toolroom `PATH` (recording invoked `ToolReceipt` digests), support `{unit}`, `{package-name}`, and query-backed extra-arg placeholders (`cpp.clang-extra-args` answered by `packages/extensions/cpp/src/livery/extensions/cpp/_toolchain.py`), and add generic `fm deploy.status` in `_deploy_tasks.py`.
- Convert `mypy` (`26` LOC), `basedpyright` (`46` LOC), `rustfmt` (`81` LOC), `clang-tidy` (`101` LOC), `clippy` (`109` LOC), `pages` (`175` LOC), and `launchers` (`484` LOC) to `0 LOC` (`extension.toml` + `content/` Jinja templates only, removing `1,022` non-comment LOC of Python and dropping `livery-workshop` from their `[project] dependencies`).

#### Acceptance
- [x] `fm sync` produces zero drift.
- [x] `fm check` passes green.
- [x] `fm test packages/workshop packages/extensions/mypy packages/extensions/basedpyright packages/extensions/rustfmt packages/extensions/clang-tidy packages/extensions/clippy packages/extensions/pages packages/extensions/launchers` passes green, asserting `_fragments.py` is deleted and all `13` config-only extensions contain zero `.py` files under `src/` and zero `livery-workshop` runtime dependencies.
- [x] `fm workflow.release.rehearse` passes green.
- [x] `fm docs.build` passes green.

---

### Phase 4: Zero-dependency WASM-ready `packages/workshop-sdk` (`livery-workshop-sdk`), automatic VFS/config/exec `Footprint` recording, and declarative query data rules

Status: done
Depends on: Phase 2, Phase 3

#### Deliverables
- Add `packages/workshop-sdk` (`pyproject.toml` with `dependencies = []`, `workshop.toml`, `src/livery/workshop_sdk/`, `tests/`, `docs/`) at 100% line/branch coverage and 100% type-completeness.
- Define the CBOR/WIT-aligned value types (`PackageInfo`, `StepInput`, `UnitResult`, `ExecRequest`, `ExecResult`, `DirEntry`, `ActionRequest`, `ActionResult`, `DeployTarget`, `DeployOutcome`) and `contextvars`-bound host capabilities: `read_file`, `list_dir`, `answer`, `exec`, `log`, plus `[capabilities]`-gated `read_series` / `write_series`.
- Wire host bindings in `livery-workshop` so `config` delivery records TOML section digests, `read_file` / `list_dir` serve working-tree or `fm sparse` git blobs transparently while recording file/piece/listing digests into `Footprint`, and `exec` enforces declared `tools` / `host-tools` while recording `ToolReceipt` digests into `Footprint`.
- Add declarative `extension.toml` schemas for `package.detect`, `graph.part-rules`, `ci.fold` built-in merge strategies, `[capabilities] store-read` / `store-write`, `render_tree`, and `ecosystem_action` (lockfile sync/affected, requirement writes, release notes, isolated publish), retiring callable-returning queries across the SDK boundary.
- Enforce `livery-workshop-sdk` downward-only layering in `layering.base-imports-no-extension` and `layering.graph`.

#### Acceptance
- [x] `fm check` passes green.
- [x] `fm test packages/workshop-sdk packages/workshop` passes green with 100% coverage on `packages/workshop-sdk`.
- [x] `fm layering` passes green.
- [x] `fm docs.build` passes green.

---

### Phase 5: Migrate `16` tool, build, deploy, and observability extensions to `livery-workshop-sdk`

Status: done
Depends on: Phase 4

#### Deliverables
- Migrate `agents`, `astro`, `changelog`, `cloudflare`, `cmake`, `conan`, `cpp`, `kani`, `lfs`, `maturin`, `mkdocstrings`, `nanobind`, `nextest`, `observatory` (declaring `[capabilities] store-read = ["metrics", "queue/state", "proved/batches"]` and `store-write = ["observatory/index"]`), `scikit-build-core`, and `ssh` onto `livery-workshop-sdk`, replacing all direct contract, disk/sparse file, and toolroom helper calls with `config`, `read_file` / `list_dir`, and `exec`, and dropping `livery-workshop` from `[project] dependencies` (moving `livery-workshop` to `[project.optional-dependencies] test` only where integration tests mount the engine).
- Pin in `tests/test_extension_imports.py` that all `13` config-only extensions plus these `16` migrated extensions (`29` of `37`) have zero `[project] dependencies` on `livery-workshop` and zero `livery.workshop` imports under `src/`.

#### Acceptance
- [x] `fm check` passes green.
- [x] `fm test tests/test_extension_imports.py` passes green asserting zero `livery-workshop` runtime dependencies and zero `livery.workshop` imports across those `29` extensions.
- [x] `fm workflow.release.rehearse` passes green.
- [x] `fm docs.build` passes green.

---

### Phase 6: Migrate `python`, `rust`, `pytest`, `coverage`, and `docs` to `livery-workshop-sdk` (`34` of `37` decoupled) and lock down `livery.workshop.__all__`

Status: landed, except the package count of a strongroom edit (open question 4)
Depends on: Phase 5

#### Deliverables
- Migrate `python`, `rust`, `pytest`, `coverage`, and `docs` onto `livery-workshop-sdk` (`ecosystem_action`, `render_tree`, `StepInput` / `UnitResult`, VFS, and `exec`), dropping `livery-workshop` from `[project] dependencies` across all `5` packages (`34` of `37` extensions free of `livery-workshop` at runtime, leaving only `issues`, `queue`, and `workflow`).
- Delete all retired Tier-1 duplicate exports (`read_contract`, `effective_package_contract`, `read_package_contract`, `load_contract`, `deployed_tool`, `try_deployed_tool`, `undeployed`, `tool_receipts`, `store_home`, `package_file_bytes`, `sparse_file_bytes`, `sparse_head_blobs`, `is_sparse_checkout`, `scoped_packages`, `scoped_files`, `selected_files`, `generated_header`, and any other symbol unused by `{issues, queue, workflow}`) from `livery.workshop.__all__`, and pin the remaining `__all__` allowlist in `tests/test_extension_imports.py`.
- Verify `affected_from_paths` on a `packages/strongroom/src/` edit selects `<= 12` packages (down from `44`).

#### What it is now
- **One definition of each shared type and helper.** The value types and pure helpers live in `packages/workshop-sdk`. `livery.workshop` imports the same objects, so `isinstance` and `==` hold across both.
- **Questions to the host.** What needs workspace state is asked with `answer("workshop.<question>", payload=...)`, through one guest function per question in the SDK. `packages/workshop/src/livery/workshop/_sdk_questions.py` answers each with the workshop's own function.
- **The host is bound in three places:** the verb and query dispatch of the workshop, each call of a function an extension's declaration names (`_declaration.Reference`), and `open_host(root)` for a child process. A question with no host raises `SdkError(code="unbound_host")`.
- **A bound host discovers the packages once,** and again only when the files they came from change (names, sizes and modification times of the root, the group directories and the package directories). A landed test requires that a package added between two answers is seen. In a sparse checkout, a commit made while a host is bound is not seen for packages that are not on disk.
- **`livery.workshop.__all__` has `173` exports, from `314`.** A test pins the list, and that each export has a reader outside the package. `PhaseContext`, `run_phase_over` and `apply_project` are read only by program text, an example script or a repository outside this one; the test lists them separately.
- **The native extensions use the SDK's `Package` and `Edge`.** `maturin`, `nanobind`, `scikit-build-core` and `cmake` had their own look-alike records, which a question to the host refuses.
- **What differs from contract 2.** Frozen SDK value records cross `answer` as they are, not as CBOR. `ask(subject, query)` can return an object or a callable of the extension that answers. Both need their own change before a WASM guest can run.

#### What a source edit reaches, of `56` packages
| Edit under `src/` of | Packages before | Through source before | Packages now | Through source now |
|---|---|---|---|---|
| `packages/strongroom` | `44` | `23` | `44` | `9` |
| `packages/workshop` | `40` | `19` | `40` | `5` |
| `packages/workshop-sdk` | `42` | `29` | `42` | `29` |

The total does not fall: the tests of `34` extensions still mount the workshop, so their suites run on a workshop edit. `<= 12` holds for the packages reached through source and not for the total, so the acceptance line stays open (`Open` #4). Reaching it for the total means extension suites that run against `livery.workshop_sdk.testing` instead of the workshop.

#### Acceptance
- [x] `fm check` passes green.
- [ ] `fm test tests/test_extension_imports.py packages/workshop packages/extensions/python packages/extensions/rust packages/extensions/pytest packages/extensions/coverage packages/extensions/docs` passes green asserting `34` of `37` extensions have zero `livery-workshop` runtime dependencies, the `__all__` allowlist holds, and `affected_from_paths` selects `<= 12` packages on a `packages/strongroom/src/` edit. Every suite named here passes and the allowlist holds; the package count does not (`Open` #4).
- [x] `fm workflow.release.rehearse` passes green (`53` of `53` packages).
- [x] `fm docs.build` passes green.

---

### Phase 7: Unified `variants = [...]` dynamic matrix and per-shard tool/cache isolation (retiring `platform-independent`, step `matrix`, fixed `static`/`docs` jobs, and PR `#2535` temporary filter)

Status: done, except `typecheck.mypy` on each OS and its `matrix` (open question 3)
Depends on: Phase 2, Phase 3

#### Deliverables
- Add `variants: tuple[str, ...]` and an extensible variant dimension registry (`os` and `python` built in, extensible via root `[ci.variants]` or extension declarations for dimensions such as `gpu`, `arch`, `browser`, `forge`, `sanitizer`) to `contract.toml`, `_declaration.py`, `_steps.py`, and `_proved.py` (generalizing `Platform` to `dict[str, str]` bindings matched strictly over `step.variants`).
- Migrate `typecheck.mypy` (`0 LOC` in `mypy/extension.toml`) to `variants = ["os"]` (running one pass per active OS leg against that OS's real `.venv`) and delete `[phases.*.*.matrix]` from `contract.toml`, `_declaration.py`, and `_words.py`.
- Migrate all `platform-independent = true` steps (`ruff`, `basedpyright`, `pyrefly`, `ty`, `rumdl`, `typos`, `clang-format`, `rustfmt`, `astro`, `docs`, builtin checks, and `kani` locked as `kani@linux`) to `variants = []`, native OS-only steps (`nextest`, `clippy`, `rustdoc`, `cmake`, `clang-tidy`) to `variants = ["os"]`, and Python+OS steps (`pytest`, `maturin`, `nanobind`, `scikit-build-core`) to `variants = ["os", "python"]`; delete `platform-independent` from `contract.toml` and `_steps.py`.
- Collapse `static`, `docs`, and `test` in `_plan.py`, `_ci_generate.py`, and `_ci_tasks.py` (`ci.fold` / `ci.verdict`) into a single dynamic CI matrix (`plan` -> `legs` -> `gate`) where `base` (`variants = []`, `skip_native_sync = true`) and active platform/capability variants (co-scheduling `["os"]` onto `{os, primary_py}` when active) auto-shard `1ofN .. NofN` via `shards_for_selection` + `partition`, compute both `sync_tools` and `skip_native_sync` per individual `(variant, shard)` from that shard's assigned units (caching `.workshop/.cache/kani` only on shards syncing `kani`), gate `.github/workflows/ci.yml` to skip `Cache toolroom` when `matrix.sync_tools == ''` and skip `Cache cargo` when `'rust'` is not in `matrix.sync_tools`, and retire `run_static`, `run_docs`, `run_test`, `docs_folded`, and the temporary CI filter in `packages/extensions/kani/src/livery/extensions/kani/_steps.py`. Refresh `toolroom.lock` (`fm lock`) and re-render `.github/workflows/ci.yml` (`fm sync`).

#### Acceptance
- [x] `fm lock` and `fm sync` produce clean lock and workflow files with zero drift.
- [x] `fm check` passes green.
- [x] `fm test packages/workshop packages/extensions/nextest packages/extensions/observatory` passes unit tests proving: `platform-independent` is gone; a custom dimension (such as `gpu`) expands and routes cleanly (`test_workshop_variants.py`); the `base` steps and the docs build split across `base (1ofN .. NofN)` by recorded seconds with per-shard `sync_tools`, a proved step brings no tool, and linked steps share a leg (`test_workshop_one_matrix.py`); `Cache toolroom` is skipped when `matrix.sync_tools == ''` and `Cache cargo` when `rust` is absent from it; `ci.fold` folds `base` and the platform legs through one codepath; and the verdict is red when a planned leg never started.
- [ ] `typecheck.mypy` expands across `variants = ["os"]` and `[phases.*.*.matrix]` is gone. Open question 3 decides it.
- [x] `fm docs.build` passes green.

## Temporary, replaced by

Nothing temporary is left.

## Decision record

- **2026-12-30:** Cut workshop-to-extension coupling in stages: narrow `provider_code_digest` to AST module-import reach and prune `168` unused `__all__` exports in Phase 1, then extract a zero-dependency (`stdlib`-only) CBOR/WIT-ready `livery-workshop-sdk` (`packages/workshop-sdk`) in Phases 4 to 6 so `34` of `37` extensions drop their runtime dependency on `livery-workshop`.
- **2026-12-30:** Keep three distinct decomposition scopes (`scope = "workspace" | "package" | "unit"`) with `units = "module:function"` or `units = { query = "<name>" }` on `scope = "unit"` steps so `lint.kani` narrows and shards at individual `#[kani::proof]` harness granularity (compiling once per shard via repeated `--exact --harness` flags) through the same engine-owned sharder as `test.pytest` and `test.nextest`, retiring `ci.test-items`, `flags = ["shard"]`, and `pytest/_slice.py`.
- **2026-12-30:** Unify environment expansion and `proved` platform matching around `variants = [...]` (open dimension names such as `os`, `python`, `gpu`, `arch`, `browser`, `forge`, `sanitizer`) as the single way to expand work: retire `platform-independent`, delete `[phases.*.*.matrix]` (`_words.py`) by moving `typecheck.mypy` to `variants = ["os"]` against each OS's real `.venv`, and collapse `static`, `docs`, and `test` into one auto-sharded dynamic CI matrix (`base` for `variants = []` with `kani@linux`, co-scheduling `["os"]` onto `{os, primary_py}`) with per-shard `sync_tools`.
- **2026-12-30:** Unify `Footprint`, durations, shard packing, and generic namespaced `parts` behind one internal `ProvedBackend` protocol with `GitProvedBackend` and `StrongroomProvedBackend` implementations inside Workshop core, retiring `CoverageStore` special-casing and all `74` `proved`/shard exports from `livery.workshop.__all__`.
- **2026-12-30:** Maximize config-only (`0 LOC`) extensions from `6` to `13` (`+ mypy`, `basedpyright`, `rustfmt`, `clang-tidy`, `clippy`, `pages`, `launchers`, removing `1,022` non-comment LOC of Python) and collapse `_fragments.py` into `_fragment_engine.py`.
- **2026-12-30:** Distill `livery-workshop-sdk` to a zero-dependency (`stdlib`-only), value-in/value-out CBOR/WIT-serializable boundary with one mechanism per concern (scoped `config`, sparse-transparent `read_file`/`list_dir`, toolroom-`PATH` `exec`, `answer`, `log`) plus opt-in `[capabilities] store-read` / `store-write` so `observatory` stays an independent WASM-ready extension outside core while `issues`, `queue`, and `workflow` remain external extensions pending a separate control-plane capability design.
- **2026-12-30:** Collapse the four narrowing/selection engines (`_graph.py`, `_influence.py`, `_proved.py` package vs item fallback, and `coverage/_leg.py` `top_up`) into one `(unit_id, variant)` decision engine at `(input_fp, hermetic_fp)` with joint verdict + required `parts` validity, retiring `coverage.leg` `top_up` re-execution, global `_attribute -> None` blowups for root tool configs and `toolroom.lock`, and Linux-host `installed_dists` leakage into cross-OS `ci.plan` evaluations.
- **2026-12-30:** Leverage GitHub-hosted `windows-latest` `D:\` ReFS (`actions/runner-images#15315`) without `.vhdx` mount overhead by moving `TMP`/`TEMP`/`TMPDIR` and `CONAN_HOME` onto `RUNNER_TEMP` (`D:\`), advising persistent ReFS Dev Drives (`Format-Volume -FileSystem ReFS -DevDrive`) for self-hosted Windows runners and local Windows checkouts via `fm doctor`, fixing Strongroom `_views.py` to hardlink loose executables on Windows, and wiring `FSCTL_DUPLICATE_EXTENTS_TO_FILE` ReFS block-cloning in `_rungs.py`.
- **2027-01-01:** Kani runs in no CI run for now, `audit` included, because its proofs took 5 to 12 minutes on the legs that ran them (`fm ci.timings`). The root contract sets `[phases.lint.kani] ci = false`, an option every step carries; `fm check` still proves at a desk. This overrides the CI side of the Kani deliverables in Phases 2 and 7 until the open question below is answered.
- **2027-01-01:** A host operation takes its arguments as `payload` on `livery.workshop_sdk.answer`, apart from `target`. A target is a path, so it is normalized and a refusal repeats it; a payload can carry a process environment, so it passes unchanged and no refusal repeats its values.
- **2027-01-01:** A stored part the workshop cannot read counts as missing (query `ci.proved-parts.readable`), so a change of a part's format makes its units run again instead of refusing every pull request.
- **2027-01-01:** The plan names the proved keys of the packages a leg leaves out, and not only of those it runs, because the coverage union finds each test file's stored part by that key. When a left-out package has no measurement at its closure, a branch's union uses the record's last one: the run of the merge before may still be measuring it, and a pull request must not go red for that. A line the change touched is dropped from an older measurement, so it still goes red. `main` refuses as before.
- **2027-01-01:** One CI job, `legs`, runs every leg the plan names. The steps with `variants = []` run on `base` legs, and the gate job compares the legs the forge lists with the plan's names. A split of `base` moves whole steps, never one step's files, and adds a leg only when the recorded seconds say it saves at least 60.
- **2027-01-01:** A wheel tested alone runs in a venv that belongs to no workspace. A step there keeps the `PATH` entries inside the machine's own tool store and no others. Without this, the steps of Phase 1's isolated environment found neither `uv` nor `ruff`, and the release legs of `python` and `ruff` failed. The conformance kit judges a step's binary only where the tool records are present.
- **2027-01-01:** A CI job's first sync prints each Windows drive's filesystem and trusts a ReFS Dev Drive this machine does not trust (`_windows_drive.py`), without fsutil's `/f`, which takes the volume offline while files on it are open. This replaces the reading of 2026-12-30 that `D:\` is ReFS: on `windows-latest` it is NTFS, block cloning is refused there, and the tool store links instead. Windows filesystem code is tested on real drives, the runner's NTFS one and a Dev Drive the test creates, and not against a fake Windows API.
- **2027-01-01:** In a leg's bundle each unit and each fact is one byte string, JSON where JSON can hold it, and an extension's own file is not repeated in `proved-parts.cbor`. The gate job folds the shards without opening a unit unless two shards measured it. Before this, Phase 2's gate job decoded 18 to 29 MB of CBOR per shard in Python up to four times, and its recorded time went from a median of 107 s to 417 s.

- **2027-01-01:** All seven phases are on `main`. The times below come from the forge's job records. "Before" is the median and the 90th percentile in the store at `166c3d5659`, over runs of every size. "After" is three full runs on 2027-01-01 that tested every package (`53184762399`, `53193029589`, `53197515148`), so the two columns do not compare like with like.

  | Job | Before, p50 / p90 | After, three full runs |
  | --- | --- | --- |
  | `plan` | 58 s / 86 s | 93 s, 117 s, 98 s |
  | `static`, now `base` in two legs: the slower leg | 295 s / 447 s | 312 s, 284 s, 221 s |
  | `gate` | 107 s / 217 s | 576 s, 405 s, then 181 s with the sealed parts |

  The gate job is still slower than its old median. A replay of 60 commits against the recorded reads of the Ubuntu leg gives the share of test seconds a commit selects, on average: 86.8% by package, 64.1% by file, 60.4% by file and piece.

- **2027-01-01:** The plan job reads CI's step names from one place (`LEG_STEP`, `CHECK_STEP`, `AUDIT_STEP` in `_shard.py`). Phase 7 renamed the test step and the setup measurement did not know the new name, so it counted a macOS job's tests as 698 s of setup, where the setup is 179 s, and gave a narrowed macOS leg one job. The plan also decodes a stored footprint only when its bytes hold a changed path, checks a stored part without copying it, and plans the legs one after another, because three threads took 91 s where three turns took 52 s. On one machine the plan of a change to two files went from 97 s to 18 s.
- **2027-01-02:** A leg's bundle holds each unit and each fact as its own CBOR, no longer as JSON: the released `livery-cbor` reads as fast as the standard library reads JSON, and the bundles are 25% smaller. The coverage union runs with Python's garbage collector off, since it holds tens of millions of small objects until the end and a pass of the collector frees none of them. A replay of one run's gate job took 53 s before and 26 s after, with the same union and the same rows written.
- **2027-01-02:** Every CI run records which stored test results it looked up, found, missed and stored, one file per run on `refs/workshop/lookups/<day>`, kept 30 days (Owner: Willem). Nothing so far said whether a test ran because its result was new or because the store had dropped it, so the keeping times (one day for a replaced proof or coverage part) had no figures behind them. A run records the planner's reason and the keys alone. The reader, `fm ci.lookups`, decides why a result was missing by comparing those keys with every earlier write, so a better rule needs no new data. It covers test units, and not the steps judged per package. A proof and its coverage share one key, so one record serves both.

## Open

1. **Control-plane capability world for `workflow`, `queue`, and `issues` (Owner: Willem):** Decide what WIT/SDK capability surface (git branch/rebase, forge PR/release/issue operations, state-store coordination) `workflow`, `queue`, and `issues` should declare once the `34` hermetic and telemetry extensions are decoupled on `livery-workshop-sdk`.
2. **Whether `audit` proves with Kani (Owner: Willem):** `ci = false` keeps the step out of every CI run. Decide later whether the scheduled `audit` runs it.
3. **Whether `typecheck.mypy` runs on each OS (Owner: Willem):** the decision of 2026-12-30 moves it to `variants = ["os"]`. Today it checks all three platforms on Linux. On each OS it would start a macOS and a Windows leg for a change that needs Linux alone. It keeps `variants = []` and its `matrix` until this is answered.
4. **What the `<= 12` packages of Phase 6 count (Owner: Willem):** A `packages/strongroom/src/` edit reaches `9` packages through source and `35` more through their tests alone, `44` in all, so the acceptance line as written is not met. Decide whether the limit counts source alone, or whether extension suites move off the workshop onto `livery.workshop_sdk.testing`.
5. **Test the filesystem code on NTFS and on a real Dev Drive (Owner: Willem):** run Strongroom's `_rungs.py` and `_views.py` tests, and those of `packages/rust/os`, on both, in place of the fake `kernel32` in `packages/strongroom/tests/test_views.py`. `test_workshop_windows_drive.py` has the fixture. Measured on `windows-latest` on 2027-01-01 with other tests running: creating and formatting a dynamic 25 GB or 60 GB drive took 7 to 10 s, of which the format was about 3 s, and the file took 373 MB. `clone_windows` gave the right bytes at every size from 0 to 60 MB, but 60 MB took 420 to 460 ms, where a copy took 40 to 80 ms and a hardlink 0.1 ms (Issue `#2622`). Writing 2,000 small files took 0.4 to 0.5 s on the Dev Drive and 0.9 to 9 s on `D:\`. Measure a whole Windows leg on a Dev Drive before deciding whether CI should make one.
