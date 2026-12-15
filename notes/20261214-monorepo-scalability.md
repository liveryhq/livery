# Monorepo Scalability at 50–500 Packages

Status: complete 2026-12-15 (Phases S1–S6 done). Follow-up configurable package layout and horizontal sparse-checkout phases live in `notes/20261215-package-layout-and-sparse-checkouts-plan.md`.

## Ground-truth contracts (do not violate)

1. **Zero drift ambiguity:** Every root config remains deterministically derived from `workshop.toml` and package manifests via `fm sync`, with `fm drift.check` proving byte-for-byte match.
2. **Sound narrowing and `proved` reuse:** Removing explicit package lists from root configs and scoping `proved` fingerprints to per-package lock closures must never let an affected or unrecorded unit skip when its inputs, tool versions, or resolved dependency closure changed.
3. **One model across sibling tools:** All four Python type checkers (`basedpyright`, `mypy`, `ty`, `pyrefly`) share identical step semantics: `{paths}` narrowing, identical `options.check-tests = { type = "bool", default = true }`, and root `[phases.<phase>]` / `[phases.<phase>.<step>]` option cascading into root config templates and per-package defaults.
4. **State store remains 100% deletable:** Every cache and state ref (`refs/workshop/*`, `refs/workshop-local/*`, `.workshop/.cache/*`) falls back cleanly to a full green build when wiped.
5. **Sparse-cone and layout seam discipline:** Use `package.path` (never `f"packages/{package.member}"`) and `<root>/**/src` globs derived from a single `package_roots(root)` helper, and never read disk files outside `dependencies_closure(target)` + root configs when fingerprinting a package unit, so Phases S1–S6 stay forward-compatible with multi-root folder layouts (S7) and `git sparse-checkout` cones (S8).
6. **Fallbacks and refusals are tested first:** Every refusal, conflict stop, and cache-miss fallback is tested before the happy path.

## Baseline measurements (`livery`, 42 packages: 40 Python + 2 Astro, 2026-12-14)

| Surface | Measured on `livery` (42 pkgs) | Projected (200 pkgs) | Failure mode at scale |
|---|---|---|---|
| `refs/workshop-local/proved-local` | **1,047.6 MB** (54,391 files; 53,439 `reads/` blobs, up to 573 KB/blob) | Multi-GB unbounded | `_sweep.py` never runs `sweep_proved_store` on `proved-local`, and `LOCAL.put()` reads, decodes, and re-hashes the entire 1 GB tree in memory on every local write. |
| `refs/workshop/proved/main/<leg>` | **21.1–21.5 MB/leg** (64.0 MB across 3 OS legs; 2,465 files, 1,513 `reads/` blobs up to 121 KB/blob) | 150–400 MB/leg (`O(items × read_set_size)`) | `lookup_proved_item_rows` calls `series.rows()` with no `only=` filter (decompressing every blob on every lookup), and `write_observations` uses full-tree `series.put()` instead of OID-preserving `root_commit_from_entries`. |
| `refs/workshop/metrics` | **41.2 MB** (836 rows, up to 174 KB/row in `jobs`, `window = 1000`) | 250–800 MB | Mirrored into every checkout by `fm sync` and parsed whole by `_balance_readings` on every `ci.legs` run. |
| `step_fingerprint` & `unrecorded_fallback_fingerprint` (`_proved.py`) | Hashes raw `pyproject.toml` (7.3 KB) and raw `uv.lock` (428 KB) into every package step | 100% `proved` miss across all 200 pkgs | Any new package, release version stamp, or single-package dependency bump mutates `uv.lock` (and `pyproject.toml`), invalidating `proved` across every unrelated package. |
| Root tool configs (`ruff.toml` 4.5 KB, `mypy.ini` 7.8 KB, `pytest.toml` 2.8 KB, `pyrefly.toml` 2.5 KB, `ty.toml` 1.9 KB) + single-line `pyproject.toml` `members` | 5 tool configs + 4 `pyproject.toml` sections list every Python package; `members` and `exclude-newer-package` sit on single lines | 10–40 KB each; constant merge/queue collisions | Adding or removing 1 package mutates 6 root files; single-line arrays force git 3-way merge conflicts even for alphabetically distant packages. |
| `fm sync` / `outputs()` + `FingerprintContext` CPU | **3.40s** (`discover_packages` 0.33s, `outputs()` 1.66s, `FingerprintContext` 1.43s; 9.4M calls, 22,564 `installed_entry_points()` calls, 728 `tomllib.loads()`) | 16–35s per `fm sync`, `fm drift.check`, or `fm rebase` | Entry points, parsed TOML contracts, and category regexes are recomputed tens of thousands of times per walk instead of cached per invocation. |
| Rebase & merge queue lock/config healing | `_rebase.py` auto-relocks `uv.lock` only on unmerged conflict; `GitBatchBuilder` heals only `.workshop-rendered` | Frequent queue evictions & stale-lock CI failures | Non-conflicting `uv.lock` merges after `pyproject.toml` regeneration leave stale locks; concurrent package/dependency PRs cannot batch in `queue`. |
| `docs` CI job (`zensical` + `git-cliff`) | `zensical.toml` 73.6 KB (gitignored, build-time); `docs` takes **2m42s–3m55s** | 12–20+ min + forge HTTP 429 rate limits | `ci.yml` `restore-keys` includes `hashFiles('uv.lock')` with no fallback (100% cold miss on any lock change), and `generate_changelog_pages` spawns `N` sequential `git-cliff` processes (with live forge API lookups when a token is present) on every build. |
| `typecheck.ty` & `typecheck.pyrefly` narrowing | `ty`: **217 ms** whole vs **48–56 ms** 1-pkg; `pyrefly`: **317 ms** whole vs **99–105 ms** 1-pkg | ~1.5–6.5s whole vs ~0.1s narrowed | Neither `extension.toml` passes `{paths}`, and both list `test` / `test-support` in `inputs.reads` even though their configs check only `src/` (`pyrefly check <tests>` exits 1). |
| CI environment bootstrap, matrix cap & release train | `setup-uv` `enable-cache: false`; `setup.sh` installs all packages; single `release.yml` `build` job; 1 `.release-manifest.json` | Cold wheel downloads + all native C++ builds on every shard; >256 matrix jobs fail; serialized release trains | Every shard builds the full workspace (including unreached native packages); `_legs.py` has no 256-job GitHub matrix guard; concurrent release PRs contend on `.release-manifest.json` and `uv.lock`. |

### Empirical tool config findings (tested on pinned `toolroom.lock` binaries, 2026-12-14)

- **Already `O(1)` today:**
  - Root `workshop.toml` (11.4 KB), `.workshop-rendered` (1.4 KB), `.workshop-governance.toml` (1.1 KB), `.github/workflows/*.yml`, and `.coveragerc` (2.0 KB; uses `packages = packages/` and `packages\`).
  - `pyrightconfig.json` (2.1 KB) uses `"include": ["packages", "tests", "tasks.py"]` (`O(1)` for Python members; only non-Python members appear in `"exclude"`).
  - `refs/workshop/proved/trees` (77.5 KB, 240 rows) and `.github/CODEOWNERS` (814 B, linear in `[owners]` entries and auto-regenerated on `fm rebase`).
- **Tool glob probes:**
  - `ruff@0.17.6` (`src`), `ty@1.0.0` (`[src].include`), and `pyrefly@1.5.2` (`project-includes`) expand recursive `<root>/**/src` natively across multiple top-level roots (`["libs/**/src", "apps/**/src"]`) and arbitrary subfolder depths (`apps/web/billing/api/src`).
  - `pytest@9.2.0` (`pythonpath`) **does not expand globs**: `_pytest.config` inserts literal strings onto `sys.path`, failing helper imports with `ModuleNotFoundError`.
  - `mypy@2.4.1` (`mypy_path` and `files`): `mypy_path` **does not expand globs** (`import-not-found`), and directory globs in `files` (`packages/*/src`) exit with code `2` whenever any package directory holds zero `.py`/`.pyi` files (C++, Astro, or data-only extensions). `files` accepts `**/*.py` globs; `mypy_path` requires explicit paths or step-supplied `MYPYPATH`.
- **Package directory layout & namespace decoupling:** Python import roots already come from each package's `pyproject.toml` (`MODULE_ROOTS`), not its directory path (`packages/toolroom-env` ships `livery.toolroom.env` at depth 1). However, 45 modules currently reference `PACKAGES_DIR = "packages"` or `f"packages/{package.member}"`, and `_pytest_common.py` + `_root_attribution.py` cap depth at 2 levels. Routing globs through `package_roots(root)` (default `("packages",)`) and `<root>/**/src` in Phase S1 prepares cleanly for configurable `[workspace] package-roots` and arbitrary subfolder depth in Phase S7.

## Phases

Each phase lands alone, gate-green, in a day or two.

### Phase S1 — Closure-scoped `proved` fingerprints & `O(1)` / merge-clean root configs

**Deliverables:**
- `packages/workshop/src/livery/workshop/_proved.py` and `packages/workshop/src/livery/workshop/_root_attribution.py`:
  - Replace raw whole-file hashing of `pyproject.toml` and `uv.lock` in `step_fingerprint` (both `lock:uv.lock` and `root_config_files()`) and `unrecorded_fallback_fingerprint` (`_FALLBACK_ROOT_PINS`) with **per-package closure digests**: hash the target package's own resolved dependency closure in `uv.lock` (reusing `_root_attribution._closures`) plus root `[tool.uv]` resolution settings and the target's own member/dev entries in `pyproject.toml`.
  - Read on-disk package files strictly within `dependencies_closure(target)` + root configs (never walking sibling package trees outside the closure, keeping fingerprinting sparse-cone safe), and address packages by `package.path` (never `f"packages/{package.member}"`). Unrelated package additions, version bumps, or sibling dependency updates leave unaffected packages' `proved` fingerprints unchanged.
- `packages/workshop/src/livery/workshop/_packages.py` (`package_roots(root)` seam, default `("packages",)`), `packages/extensions/ruff/src/livery/extensions/ruff/content/root/ruff.toml.jinja`, `packages/extensions/ty/src/livery/extensions/ty/content/root/ty.toml.jinja`, and `packages/extensions/pyrefly/src/livery/extensions/pyrefly/content/root/pyrefly.toml.jinja`:
  - Replace per-package path lists with recursive `<root>/**/src` (and `<root>/**/tests` where applicable) globs derived from `package_roots(root)` — invariant to both package count and subfolder depth — excluding non-Python packages (`native` / Astro) where needed so non-venv `.py` scripts are never swept in.
- `packages/extensions/pytest/src/livery/extensions/pytest/content/root/pytest.toml.jinja` and `packages/workshop/src/livery/workshop/_pytest_layout.py`:
  - Remove per-package `packages/<dir>/tests` enumeration from `pytest.toml` (`pythonpath = ["tests"]` when root `tests/` exists, else `[]`).
  - Inject `tests/` helper paths dynamically in `livery-workshop-layout` (`pytest_configure`), scoped to `_scoped_packages` when pytest targets specific packages/files so narrow runs do not place 200+ sibling `tests/` directories onto `sys.path`.
- `packages/workshop/src/livery/workshop/content/root/pyproject.toml.jinja` and `packages/extensions/mypy/src/livery/extensions/mypy/content/root/mypy.ini.jinja`:
  - Render `[tool.uv.workspace] members` and `[tool.uv] exclude-newer-package` one entry per line (sorted) so git 3-way merges non-adjacent additions cleanly while preserving explicit non-Python member exclusion.
  - Keep `mypy.ini` multi-line (one entry per line) and exclude `mypy.ini` per-package path additions for unrelated packages from `step_fingerprint` on non-`mypy` steps (and hash only the target closure's `mypy` config slice for `typecheck.mypy`).

**Acceptance:**
- [x] `fm test packages/workshop packages/extensions/pytest packages/extensions/ruff packages/extensions/ty packages/extensions/pyrefly packages/extensions/mypy` exits 0, including tests written first for:
  - [x] Adding a sibling Python package and running `fm sync` + `uv lock` leaves `ruff.toml`, `pytest.toml`, `ty.toml`, `pyrefly.toml`, `pyrightconfig.json`, and `.coveragerc` byte-identical, and leaves `step_fingerprint` and `unrecorded_fallback_fingerprint` of every existing untouched package unchanged.
  - [x] Bumping one leaf package's version or third-party dependency in `uv.lock` invalidates `step_fingerprint` only for that package and its `[[depends]]` consumers, never unrelated packages.
  - [x] Scoped and unscoped pytest runs still resolve `<pkg>_*` helper modules under `--import-mode=importlib` without globs in `pytest.toml`.
- [x] `fm check` exits 0 across all 42 packages.

### Phase S2 — State-store pruning, lazy blob loading & compact `metrics` (`1.05 GB -> <30 MB`)

**Deliverables:**
- `packages/workshop/src/livery/workshop/_sweep.py` and `packages/workshop/src/livery/workshop/_proved.py`:
  - Extend `sweep_proved_store` (and `sweep_store` when `remote=False`) to prune unreferenced `reads/<digest>.json` blobs from `LOCAL` (`refs/workshop-local/proved-local`) using OID-preserving tree rewrites, reclaiming orphaned local read-set blobs on `fm janitor` and local sweeps.
  - Change `lookup_proved_item_rows` to a two-pass read: first call `series.rows(target_store, only=...)` reading only `UnitRow` files (or exact `row_name` matches for `target_units`, skipping `reads/*`), then read only the `reads/<digest>.json` blobs referenced by matched `UnitRow` entries.
  - Switch `write_observations` (both `LOCAL` and remote `FAMILY`) from full-tree `series.put()` to OID-preserving `git.merge_refs` / `root_commit_from_entries` so writing 1–10 unit observations never decompresses, decodes, or re-hashes thousands of untouched `reads/` blobs.
- `packages/workshop/src/livery/workshop/_metrics.py` and `packages/workshop/src/livery/workshop/_legs.py`:
  - Slim `refs/workshop/metrics` rows so `SERIES` carries compact job/leg/package summary timings (moving verbose per-item/step breakdown payloads or capping `jobs` detail) and read only the tail window `_balance_readings` needs (`only=` over recent run IDs), cutting `refs/workshop/metrics` from 41 MB (~50–174 KB/row) to `< 5 MB` at 42 packages (`< 20 MB` at 200 packages).

**Acceptance:**
- [x] `fm test packages/git packages/workshop` exits 0, including tests written first for:
  - [x] Local `fm janitor` / `sweep_proved_store` pruning unreferenced `reads/` blobs on `refs/workshop-local/proved-local` while keeping all live `UnitRow`-referenced blobs intact.
  - [x] `lookup_proved_item_rows` for 1 target unit decompressing only that unit's row and its referenced `reads/<digest>.json` blobs (verified via spy/counter on `_objects.tree_files` / `read_blob`).
  - [x] `write_observations` preserving existing `reads/` blob OIDs without reading untouched blobs.
- [x] Running `fm janitor` on this repository reduces `refs/workshop-local/proved-local` from `1,047.6 MB` (`54,391` files) to `< 30 MB` (`21.90 MB`, `2,481` files, `52,377` unreferenced blobs dropped), verified by `git ls-tree -r -l refs/workshop-local/proved-local`.
- [x] `fm check` exits 0.

### Phase S3 — Sub-second `fm sync` / `drift.check` caching & rebase/queue lock healing

**Deliverables:**
- `packages/footman/src/livery/footman/_entries.py` and `packages/workshop/src/livery/workshop/` (`_contract.py`, `_packages.py`, `_categories.py`, `_shipped_files.py`, `_proved.py`):
  - Cache `installed_entry_points(group)` in-process (invalidated only when `sys.path` changes or via explicit test-guard reset in `_test_guard.py`), eliminating the 22,564 repeated `importlib.metadata` scans per walk.
  - Cache parsed `workshop.toml` / `pyproject.toml` / `extension.toml` tables by `(resolved_path, mtime_ns, size)` and precompile category path regexes, cutting `discover_packages` + `outputs()` + `FingerprintContext` from `3.40s` at 42 packages to `< 0.6s` (`< 2.5s` at 200 packages).
- `packages/workshop/src/livery/workshop/_rebase.py`:
  - Run `uv lock` (and stage `uv.lock`) during `resolve_generated_conflicts` whenever `pyproject.toml` or any member `pyproject.toml` was regenerated or differed across the merge base — even when `uv.lock` itself had no git conflict markers — while still refusing to touch `uv.lock` if any `pyproject.toml` or `workshop.toml` has an unresolved authored conflict.
- `packages/extensions/queue/src/livery/extensions/queue/_batch.py`:
  - Extend pure-git tree healing beyond `.workshop-rendered` to deterministic key/line-disjoint generated root manifests where safe without running untrusted PR code (or classify generated-only root collisions cleanly for rebase refresh).

**Acceptance:**
- [x] `fm test packages/footman packages/workshop packages/extensions/queue` exits 0, including tests written first for:
  - [x] Concurrent branches adding alphabetically distant packages (`packages/alpha` and `packages/omega`): `pyproject.toml` merges cleanly on multi-line `members`, and `fm rebase` refreshes `uv.lock` so `uv lock --check` exits 0 after rebase even when `uv.lock` had no conflict markers.
  - [x] Cache invalidation when a test modifies `workshop.toml` or `sys.path` in-place within the same Python process.
- [x] Benchmark check on `livery` (42 packages) confirms `discover_packages` + `outputs()` + `FingerprintContext` completes in `< 0.8s` (`0.462s` warm / `0.633s` benchmark / `0.790s` cold, down from `3.40s`).
- [x] `fm check` exits 0.

### Phase S4 — Incremental `docs` (`zensical` cache fallback + cached offline `git-cliff`) & unified 4-checker `typecheck` options/narrowing

**Deliverables:**
- `packages/workshop/src/livery/workshop/_ci_generate.py`:
  - Add `docs-${{ runner.os }}-${{ runner.arch }}-` as a second fallback line under `restore-keys` for `.workshop/.cache/zensical` so a `uv.lock` change still restores the warm content-addressed Zensical cache from `main` instead of rebuilding all API pages cold.
- `packages/extensions/docs/src/livery/extensions/docs/_site.py` and `packages/extensions/changelog/src/livery/extensions/changelog/_cliff.py`:
  - Pass `offline=True` (`git-cliff --offline`) when rendering unreleased preview sections during `docs.build` / `docs.serve` so site builds never issue `N` live forge REST API queries or hit HTTP 429 limits (release PR preparation keeps online author resolution).
  - Cache each package's rendered `changelog.md` under `.workshop/.cache/docs/changelogs/` keyed by `(package_changelog_blob_sha, package_cliff_toml_sha, package_latest_tag, package_commit_list_sha)` so untouched packages spawn zero `git-cliff` subprocesses during `docs.build`.
- `packages/workshop/src/livery/workshop/` (`contract.toml`, `_steps.py`, `_extensions.py`, `_templates.py`), `packages/extensions/{basedpyright,mypy,ty,pyrefly}/`, and root `workshop.toml`:
  - Allow root `workshop.toml` `[phases.<phase>]` and `[phases.<phase>.<step>]` tables to set any declared step option as the workspace default (validated against registered step options, exposed to root config templates, and cascaded into `option_value(record, package, name)` when a package does not override it).
  - Make `scoped_paths` (`_steps.py`) filter `package_paths` by the categories the step actually checks (`src/` for `source`; `tests/` only when `test` / `test-support` is active and `check-tests` is `true`).
  - Unify all four Python type checkers (`basedpyright`, `mypy`, `ty`, `pyrefly`): all four take `"{arguments}", "{paths}"` in `main`, declare `options.check-tests = { type = "bool", default = true }`, and include/exclude `tests/` in their root templates (`pyrightconfig.json.jinja`, `mypy.ini.jinja`, `ty.toml.jinja`, `pyrefly.toml.jinja`) and `scoped_paths` / `proved` read categories from that option.
  - Set `[phases.typecheck.ty] check-tests = false` and `[phases.typecheck.pyrefly] check-tests = false` in `livery`'s own root `workshop.toml` (where four checkers coexist over tests carrying mypy/pyright ignore codes), so a single-checker consumer workspace gets identical `src/` + `tests/` checking out of the box regardless of which checker it lists.

**Acceptance:**
- [x] `fm test packages/workshop packages/extensions/docs packages/extensions/changelog packages/extensions/basedpyright packages/extensions/mypy packages/extensions/ty packages/extensions/pyrefly` exits 0, including tests written first for:
  - [x] Unknown or ill-typed option under root `[phases.<phase>]` / `[phases.<phase>.<step>]` refused by `layering.graph` naming the declared options.
  - [x] Root `[phases.typecheck]` and `[phases.typecheck.<checker>]` `check-tests` toggling `tests/` inclusion across all four rendered root configs (`pyrightconfig.json`, `mypy.ini`, `ty.toml`, `pyrefly.toml`) and `scoped_paths`, with per-package override winning over root default.
  - [x] With `check-tests = false` (as on `ty` and `pyrefly` in `livery`), a test-only edit narrows `typecheck.ty` and `typecheck.pyrefly` to 0 files (skipped cleanly), while a 1-package `src/` edit passes only that package's `src` path to `ty check` and `pyrefly check`.
  - [x] Second `fm docs.build` after editing 1 package spawns `git-cliff` at most once (for the edited package), and deleting `.workshop/.cache/` falls back to a full green `fm docs.build`.
  - [x] Rendered `ci.yml` carries the fallback `docs-${{ runner.os }}-${{ runner.arch }}-` restore key.
- [x] `fm sync` and `fm check` exit 0.

### Phase S5 — Large-monorepo CI bootstrap, matrix bounds & concurrent release waves (100–500 packages)

**Deliverables:**
- `packages/workshop/src/livery/workshop/_ci_generate.py`, `packages/workshop/src/livery/workshop/_templates.py` (`setup.sh`), and `packages/workshop/src/livery/workshop/_legs.py`:
  - Add `filter: blob:none` to full-history (`fetch-depth: 0`) `actions/checkout` steps for vertical partial checkouts (keeping the full commit/tree graph for `merge-base` and `git-cliff` while avoiding historic blob downloads across shards).
  - Skip building unreached native (`nanobind` / `scikit-build-core`) members via `WORKSHOP_SKIP_NATIVE_SYNC="1"` in control-plane and non-native CI jobs (`legs`, `due`, `docs`, `gate`), while keeping #725's omission of cross-run `actions/cache` archiving on `${{ runner.temp }}/uv-cache`.
  - Cap total emitted `check` matrix entries in `plan_legs` below GitHub Actions' 256-job hard limit (scaling back per-runner shard counts proportionally with a printed notice when `runners × pythons × shards > 256`).
- `packages/extensions/workflow/src/livery/extensions/workflow/_release_driver.py` and `packages/workshop/src/livery/workshop/_publish.py`:
  - Allow disjoint package sets to fly concurrent release PRs without colliding on a single root `.release-manifest.json` (recording wave membership in a non-colliding tracked location or squash commit trailer with legacy `.release-manifest.json` read compatibility) paired with Phase S3 `uv.lock` healing.

**Acceptance:**
- [x] `fm test packages/workshop packages/extensions/workflow` exits 0, including tests written first for:
  - [x] `plan_legs` clamping matrix size `<= 256` when configured runners, Python versions, and shard counts exceed 256.
  - [x] Two disjoint package sets preparing and rebasing concurrent release branches without manifest conflicts.
- [x] `fm check` exits 0.

### Phase S6 — End-to-end measurement & storage audit (42-package live + 200/300-package synthetic benchmark)

**Deliverables:**
- `packages/workshop-e2e/src/livery/workshop_e2e/_scale.py` (`fm ci.scale`, 300 generated members: `240` `python-library`, `40` `cpp-package`, `20` `nanobind-module`), `packages/workshop/tests/test_workshop_scale_benchmark.py`, and updated measurement table in `notes/20261214-monorepo-scalability.md`:
  - Extend `fm ci.scale` and add a fast deterministic unit benchmark test measuring both `livery` (42 packages) and a 200–300 package synthetic workspace across:
    1. **State-store footprint & I/O:** byte size and blob count of `proved-local`, `proved/main/<leg>`, and `metrics`; wall time and decompressed bytes of 1-package `lookup_proved_item_rows` and `write_observations`.
    2. **Control-plane latency:** cold/warm `discover_packages`, `outputs()`, `FingerprintContext`, and `fm drift.check`.
    3. **Incremental gate invalidation:** `proved` hit rate and wall time of `fm check` after (a) 1-file leaf edit (including narrowed `ty` / `pyrefly`), (b) adding a 201st sibling package, and (c) bumping 1 leaf package's version in `uv.lock`.
    4. **Incremental `docs` build:** warm `fm docs.build` wall time and `git-cliff` subprocess count after a 1-package edit and across a `uv.lock` hash change.
  - Record before/after numbers in the target table below and assert regression ceilings in tests.

**Measured speed and storage improvements (verified in Phase S6, 2026-12-15):**

| Metric | Baseline (2026-12-14, 42 pkgs) | Target (42 pkgs) | Measured (42 pkgs) | Target (200 pkgs) | Measured (200 pkgs synthetic) |
|---|---|---|---|---|---|
| `refs/workshop-local/proved-local` size | `1,047.6 MB` (`54,391` files) | `< 30 MB` | **`21.90 MB`** live (`2,481` files after `fm janitor`; `14.70 MB` synthetic 453-item × 3 read-sets, `0` orphans) | `< 120 MB` | **`19.47 MB`** (`2,400` files, `0` orphans) |
| `refs/workshop/metrics` size (`836` runs) | `41.2 MB` (`836` rows) | `< 5 MB` | **`2.68 MB`** (`50/836` tail blobs read by `_balance_readings`) | `< 20 MB` | **`3.95 MB`** (`50/836` tail blobs read) |
| 1-package `lookup_proved_item_rows` decompressed data | `21.5 MB` (`1,513` blobs read) | `< 0.5 MB` | **`0.097 MB`** (`12` blobs; `write_observations` reads `0` untouched) | `< 2 MB` | **`0.097 MB`** (`12` blobs; `write_observations` reads `0` untouched) |
| Unrelated `proved` units invalidated by adding 1 package | `100%` (all 42 packages) | `0%` | **`0%`** (`0/42`; `6/6` `O(1)` root configs byte-identical; leaf bump: `0` non-dep) | `0%` | **`0%`** (`0/200`; `6/6` `O(1)` root configs byte-identical; leaf bump: `0` non-dep) |
| `discover_packages` + `outputs()` + `FingerprintContext` | `3.40s` (`9.4M` calls) | `< 0.8s` | **`0.462s` warm / `0.633s` bench** (`0.790s` cold) | `< 2.5s` | **`1.632s`** |
| `typecheck.ty` + `typecheck.pyrefly` on 1-pkg `src/` edit (`test`-only edit) | `535 ms` (`535 ms` on test-only) | `~155 ms` (`0 ms` skipped on test-only) | **`138.1 ms`** (`36.7 + 101.4 ms`; **`0 ms`** skipped on test-only) | `< 250 ms` (`0 ms` skipped on test-only) | **`79.0 ms`** (`21.4 + 57.5 ms`; **`0 ms`** skipped on test-only) |
| Warm `fm docs.build` `git-cliff` spawns on 1-pkg edit | `40` subprocesses | `1` subprocess (`0` on untouched rebuild) | **`1` subprocess** (`0` untouched; `offline=True`) | `1` subprocess (`0` on untouched rebuild) | **`1` subprocess** (`0` untouched; `offline=True`) |

**Acceptance:**
- [x] `fm test packages/workshop/tests/test_workshop_scale_benchmark.py packages/workshop-e2e` exits 0 and prints the 42-package and 200/300-package measurement table.
- [x] Recorded post-S1..S6 measurements in `notes/20261214-monorepo-scalability.md` meet every target cell above.
- [x] `fm check` exits 0.

## Follow-up plan

Configurable `[workspace] package-roots`, arbitrary subfolder depth decoupled from Python namespaces, subtree policy inheritance (`CODEOWNERS`, runner routing, layering), and horizontal partial checkouts (`fm sparse` cone mode) were extracted into `notes/20261215-package-layout-and-sparse-checkouts-plan.md`.

## Temporary, replaced by

None (all Phases S1–S6 temporary items retired).

## Decision record

- 2026-12-14, Willem: Record shared-file scalability bottlenecks in a dedicated note so high-impact fixes (especially root config invalidation, `uv.lock` rebase conflicts, and monolithic `docs`) can be prioritized ahead of large-monorepo scaling, without blocking the small live example repositories.
- 2026-12-14, Willem: Audit against live 42-package `livery` measurements showed `_rebase.py` already auto-relocks conflicted `uv.lock`, `.coveragerc` and `pyrightconfig.json` are already `O(1)`, `pytest.toml` `pythonpath` and `mypy.ini` `mypy_path` reject globs, `_proved.py` hashes raw `pyproject.toml`/`uv.lock` into every package, `proved-local` leaked to 1.05 GB (`metrics` 41.2 MB, `proved/main/<leg>` 21.5 MB/leg), and `outputs()` + `FingerprintContext` already cost 3.40s. Restructured plan into Phases S1–S6, unified `ty`/`pyrefly` onto `{paths}` narrowing ("one way to do things"), and added Phase S6 end-to-end speed and storage benchmarks.
- 2026-12-14, Willem: Unify all four Python type checkers (`basedpyright`, `mypy`, `ty`, `pyrefly`) on `{paths}` narrowing and a shared `check-tests = true` option cascading from root `[phases.typecheck]` / `[phases.typecheck.<checker>]` down to packages; set `check-tests = false` for `ty` and `pyrefly` in `livery`'s own root `workshop.toml`.
- 2026-12-14, Willem: Route Phase S1 globs through recursive `<root>/**/src` over `package_roots(root)`, keep `proved` disk reads strictly inside `dependencies_closure(target)` + root configs, add `filter: blob:none` in Phase S5, reuse `fm ci.scale` (`packages/workshop-e2e/src/livery/workshop_e2e/_scale.py`) in Phase S6, and record follow-up multi-root layout and sparse-cone phases.
- 2026-12-15, Willem: Executed Phases S1–S6 across parallel Neon workers coordinated on Carbon. Preserved the #725 CI cache contract (omitting cross-run `actions/cache` archiving of `${{ runner.temp }}/uv-cache`, which bloated archives or saved less than step overhead, while keeping `filter: blob:none`, two-line Zensical `restore-keys`, and `WORKSHOP_SKIP_NATIVE_SYNC="1"` on control-plane jobs), generalized root `.ini` closure fingerprinting in `_proved.py` so the base workshop names zero extension tools, and verified all 42-package live and 200-package synthetic targets in `packages/workshop/tests/test_workshop_scale_benchmark.py`.
- 2026-12-15, Willem: Closed this plan note upon completion of Phases S1–S6 and extracted configurable package layout and sparse checkouts into `notes/20261215-package-layout-and-sparse-checkouts-plan.md`.

## Open

None.
