# Configurable package layout and sparse checkouts

Status: complete 2026-12-15 (Phases L1–L3 and P1–P3 done) — extracted from `notes/20261214-monorepo-scalability.md` after Phases S1–S6 completed.

## Ground-truth contracts (do not violate)

1. **Default layout compatibility and uniform release tags:** Omitting `[workspace] package-roots` defaults to `["packages"]`, existing single-root 1- and 2-level workspaces keep identical rendered files, helper prefixes, and docs URLs without migration edits, and release tags uniformly follow `<package.path>/v<semver>` (`apps/billing/v0.1.0`, `libs/core/v0.1.0`) across all configured package roots.
2. **Folder path and Python namespace independence:** A package's directory path (`apps/billing/invoices/api`) never dictates its Python import path (`MODULE_ROOTS` continues to read each package's `pyproject.toml`), and a package's Python namespace never dictates its folder depth.
3. **Stop-at-contract package boundaries:** Package discovery stops descending into a directory the moment it finds `workshop.toml`. Nested packages inside another package directory are refused by `layering.graph`, so `src/`, `tests/`, `docs/`, `node_modules/`, and `build/` subtrees are never walked during discovery.
4. **Full-graph truth inside a sparse cone:** Active `git sparse-checkout` cones change which package trees exist on disk, never what the workspace graph contains. `discover_packages`, `installed_set`, `outputs()`, `fm drift.check`, and `layering.graph` read unmaterialized sibling contracts from `HEAD`'s git tree so root configs never drift inside a partial checkout.
5. **Explicit cone scope on whole-workspace verbs:** Running `fm check`, `fm test`, `fm lint`, or `fm typecheck` with no path arguments inside an active sparse cone scopes to the materialized cone packages and prints a notice (`sparse cone active: N/M packages materialized`). Operations requiring the full tree (`fm check --full`, `fm workflow.release`, full `fm docs.build`) refuse naming `fm sparse.reset`.
6. **Refusals and fallbacks tested first:** Overlapping `package-roots`, nested `workshop.toml` packages, helper-module prefix collisions across roots, malformed git-tree contracts, and full-tree refusals inside a sparse cone are tested before happy paths.

## Baseline and seams already in place (2026-12-15)

`notes/20261214-monorepo-scalability.md` (Phases S1–S6) already established four seams that this plan builds on:

- `package_roots(root)` exists in `packages/workshop/src/livery/workshop/_packages.py` (currently returning `("packages",)`), and `ruff.toml`, `ty.toml`, `pyrefly.toml`, and `pyrightconfig.json` already render `<root>/**/src` (and `<root>/**/tests`) globs over `package_roots(root)`.
- `pytest.toml` no longer enumerates per-package `tests/` directories; `_pytest_layout.py` injects `tests/` paths onto `sys.path` at session configure time for targeted packages and their `[[depends]]` closures.
- `step_fingerprint` and `unrecorded_fallback_fingerprint` (`_proved.py`) read on-disk package files strictly within `dependencies_closure(target)` + root configs (enforced by `test_sparse_cone_never_reads_unrelated_sibling_contents`), and `lookup_proved_item_rows` reads only targeted unit rows and their referenced `reads/<digest>.json` blobs.
- Generated full-history CI checkouts already pass `filter: blob:none` (vertical partial clone).

### Remaining concrete coupling to `packages/` and full working trees

1. **Hardcoded `packages/` and 2-level depth caps (45 call sites):**
   - `packages/workshop/src/livery/workshop/_packages.py` (`PACKAGES_DIR = "packages"`, `package_directories` fixed 2-level walk), `_pytest_common.py`, `_pytest_layout.py` (`_PACKAGES_DIR = "packages"`), and `_root_attribution.py` assume a single `packages/` root and at most one group directory (`packages/<group>/<name>`).
   - `.coveragerc` (`packages = packages/`) and `packages/forge/src/livery/forge/_ci_actions.py` (`packages/*/conanfile.py`, `packages/*/*/conanfile.py` in `_conan_cache_step`) hardcode `packages/` and 2-level Conan recipe paths.
   - Call sites across `packages/workshop`, `packages/extensions/{python,pytest,docs,workflow,conan}`, and `packages/workshop-e2e` construct `f"packages/{package.member}"` or `root / "packages"` instead of addressing `package.path` and `package_roots(root)`.
2. **Scaffolding path-to-module coupling:**
   - `fm new.package.python-library` (and sibling Python templates) derives default Python module paths under `src/` from the package's relative folder path, forcing deep organizational folders (`domains/payments/settlement/worker`) into deep Python import paths unless an explicit `--module` option decouples them.
3. **Strict `git sparse-checkout --cone` vs `uv` workspace members:**
   - Git's fast `--cone` mode (`O(depth)` hash prefix matching, required for `--sparse-index`) materializes only root-level files and whole named directory cones; it cannot cherry-pick `packages/*/pyproject.toml` for unmaterialized siblings without dropping back to non-cone regex mode.
   - `uv sync` against root `pyproject.toml` requires every directory listed in `[tool.uv.workspace] members` to exist on disk with a valid `pyproject.toml`. Supporting `fm sparse` in `--cone` mode therefore requires projecting a cone-scoped `uv` workspace under `.workshop/sparse/` (or stubbing unmaterialized member manifests cleanly) while sharing the root `uv.lock`.

## Phases

### Phase L1 — `[workspace] package-roots`, arbitrary folder depth & `package.path` migration

**Deliverables:**
- `packages/workshop/src/livery/workshop/contract.toml` and `packages/workshop/src/livery/workshop/_packages.py`:
  - Declare `[workspace] package-roots` (`strs`, default `["packages"]`; e.g. `["apps", "libs", "services", "tools"]`). Refuse empty lists, absolute paths, `..` traversal, overlapping roots (`["libs", "libs/python"]`), and reserved workspace directories (`.git`, `.workshop`, `tests`, `docs`, `notes`, `typings`).
  - Replace the 2-level `package_directories(root)` walk with stop-at-`workshop.toml` descent across `package_roots(root)` (using `git ls-files` for `**/workshop.toml` when inside a git checkout, falling back to `os.scandir` stop-at-`workshop.toml` for uncommitted or non-git trees).
  - Add a `layering.graph` check refusing any `workshop.toml` nested inside an ancestor directory that already carries `workshop.toml`.
- `packages/workshop/`, `packages/forge/`, `packages/extensions/{python,pytest,coverage,mypy,conan,docs,workflow}/`, and `packages/workshop-e2e/`:
  - Migrate the remaining `PACKAGES_DIR` / `f"packages/{package.member}"` sites to `package.path` and `package_roots(root)`.
  - Remove the 2-level depth cap in `_pytest_common.py`, `_pytest_layout.py`, and `_root_attribution.py`.
  - Render multi-root `[paths]` entries in `.coveragerc` (`<root>/` and `<root>\` per configured root) and pass root-derived `**/conanfile.py` patterns to `hashFiles(...)` in `_ci_actions.py:_conan_cache_step`.

**Acceptance:**
- [x] `fm test packages/workshop packages/forge packages/extensions/python packages/extensions/pytest packages/extensions/coverage` exits 0, including tests written first for:
  - [x] Refusing overlapping `[workspace] package-roots`, reserved root names, and nested `workshop.toml` inside an existing package directory.
  - [x] Discovering, syncing, drift-checking, testing, and fingerprinting a workspace with `package-roots = ["apps", "libs", "services"]` and 4-level package paths (`apps/billing/invoices/api`) with zero drift across all rendered root configs.
  - [x] Byte-for-byte unchanged rendered files on a default single-root `packages/` workspace.
- [x] `fm check` exits 0.

### Phase L2 — Namespace-decoupled scaffolding (`--module`) & multi-root test helper collision rules

**Deliverables:**
- `packages/extensions/python/`, `packages/extensions/nanobind/`, and `packages/workshop/` (`new.package.*` templates):
  - Allow target paths under any configured `package-roots` entry (defaulting bare `<name>` to `package_roots(root)[0] / <name>`, and accepting explicit `<root>/<subpath>` when it starts with a configured package root).
  - Add `--module` (e.g. `--module=acme.invoices_api` or `--module=invoices_api`) and optional `--dist-name` to Python package templates so deep organizational folder trees never force matching Python namespace depth under `src/`.
- `packages/workshop/src/livery/workshop/_pytest_layout.py`:
  - Keep the existing `<member_with_underscores>_` helper prefix rule when `package_roots(root) == ("packages",)` so existing workspaces need zero test-helper renames.
  - When multiple `package-roots` are configured, require `<root>_<member>_` (or refuse colliding helper module names across roots in `offenders(root)` before collection, naming both packages and the disambiguated prefix).

**Acceptance:**
- [x] `fm test packages/workshop packages/extensions/python packages/extensions/nanobind` exits 0, including tests written first for:
  - [x] Refusing `fm new.package.python-library unknown-root/foo` when `unknown-root` is not in `[workspace] package-roots`, and refusing colliding test-helper module names across `apps/auth/tests/` and `libs/auth/tests/`.
  - [x] Creating `apps/web/checkout/api` with `--module=acme.checkout_api`, running `fm sync`, `fm drift.check`, `fm typecheck`, and `fm test` green.
- [x] `fm check` exits 0.

### Phase L3 — Subtree prefix inheritance (`CODEOWNERS`, runner routing, layering & subtree CLI targets)

**Deliverables:**
- `packages/workshop/src/livery/workshop/` (`contract.toml`, `_codeowners.py`, `_legs.py`, `_scope.py`) and `packages/extensions/{python,workflow}/`:
  - Support `[subtrees."<prefix>"]` in root `workshop.toml` (where `<prefix>` lies under a configured package root, e.g. `apps/billing` or `libs`) providing inheritable defaults for:
    - `owners` (`users`, `teams`, `approvals`) — emitting a single `<prefix>/**` rule in `.github/CODEOWNERS` for packages that do not override `[owners]`, keeping `CODEOWNERS` `O(domains)` instead of `O(packages)`.
    - `runners` / `platform-runners` — default CI runner routing inherited by packages under `<prefix>` unless overridden in the package's own `workshop.toml`.
    - `forbid-imports-from` (`strs` of subtree globs, enforced by `layering.declared-imports` / `layering.graph`, e.g. `libs` forbidding dependencies on `apps/**` or `services/**`).
  - Allow directory-prefix arguments on `fm check <subtree>`, `fm test <subtree>`, `fm lint <subtree>`, `fm typecheck <subtree>`, and `fm workflow.release <subtree>` to expand to all discovered packages under `<subtree>`.

**Acceptance:**
- [x] `fm test packages/workshop packages/extensions/python packages/extensions/workflow` exits 0, including tests written first for:
  - [x] `layering.graph` refusing a `[[depends]]` edge or Python import from `libs/core` into `apps/web` when `[subtrees."libs"] forbid-imports-from = ["apps/**"]` is set.
  - [x] `.github/CODEOWNERS` emitting one `<prefix>/**` rule for 50 packages sharing `[subtrees."domains/billing".owners]`, plus an override line only for the 1 package with its own `[owners]`.
  - [x] `fm test apps/billing` selecting every package under `apps/billing/**` and nothing outside it.
- [x] `fm check` exits 0.

### Phase P1 — Git-tree contract discovery (`dulwich` fallback) for sparse working trees

**Deliverables:**
- `packages/git/src/livery/git/` and `packages/workshop/src/livery/workshop/` (`_packages.py`, `_contract.py`, `_extensions.py`):
  - Add `git.is_sparse_checkout(root)` and `git.tree_glob_blobs(root, ref="HEAD", suffix="/workshop.toml")` reading `HEAD`'s tree via `dulwich` in memory (`< 10 ms` at 2,000 packages) without spawning per-file `git show` subprocesses.
  - When `git.is_sparse_checkout(root)` is true, merge on-disk materialized packages with unmaterialized package paths and `workshop.toml` / `pyproject.toml` contents from `HEAD` (on-disk files always win for materialized directories so uncommitted edits are respected; deleted packages staged in the index are respected via index inspection).
  - Ensure `outputs(root)`, `fm drift.check`, `installed_set(root)`, and `layering.graph` produce identical results whether 3 packages or all 200 packages are materialized on disk.

**Acceptance:**
- [x] `fm test packages/git packages/workshop` exits 0, including tests written first for:
  - [x] Malformed `workshop.toml` in an unmaterialized git-tree sibling still refused by `layering.graph` naming the package path.
  - [x] With `git sparse-checkout set --cone packages/workshop` active on a 50-package test repo (49 sibling directories absent from disk), `discover_packages(root)` returns all 50 packages and `outputs(root)` / `fm drift.check` match the full checkout byte-for-byte.
- [x] `fm check` exits 0.

### Phase P2 — Cone-scoped `uv` workspace projection & `mypy` cone narrowing

**Deliverables:**
- `packages/workshop/src/livery/workshop/` (`_sync.py`, `_uv.py`, `_reconcile.py`, `_lock.py` / `lock` task) and `packages/extensions/mypy/`:
  - When `git.is_sparse_checkout(root)` is active, project a cone-scoped virtual workspace under `.workshop/sparse/` (symlinking/copying root `uv.lock` and listing only materialized closure members in `.workshop/sparse/pyproject.toml`, or materializing minimal read-only manifest stubs tracked in `.workshop/sparse/`) so `fm sync` installs `.venv` over the materialized `dependencies_closure(targets)` without downloading or building unmaterialized workspace members.
  - Refuse `fm lock` inside an active sparse cone with a clear message naming `fm sparse.reset` so root `uv.lock` never drops unmaterialized workspace members.
  - Teach `typecheck.mypy` (`packages/extensions/mypy/`) to pass explicit closure `MYPYPATH` / target paths when running inside a sparse cone so missing unmaterialized `mypy_path` directories in root `mypy.ini` never emit warnings or errors.

**Acceptance:**
- [x] `fm test packages/workshop packages/extensions/mypy` exits 0, including tests written first for:
  - [x] `fm lock` refusing inside an active sparse cone naming `fm sparse.reset`.
  - [x] Inside a 100-package workspace with a 4-package cone materialized, `fm sync --offline`, `fm typecheck`, and `fm test` over the cone exit 0 in `< 5s`.
- [x] `fm check` exits 0.

### Phase P3 — `fm sparse.{enter,add,status,reset}` verbs & whole-workspace guardrails

**Deliverables:**
- `packages/workshop/src/livery/workshop/_sparse.py` (new) and `packages/workshop/src/livery/workshop/_phases.py`:
  - Add `fm sparse.enter <targets...>` (`--dependents` flag to include reverse dependents), `fm sparse.add <targets...>`, `fm sparse.status` (listing requested targets, materialized closure count vs total workspace packages, and disk footprint), and `fm sparse.reset` (disabling `git sparse-checkout` and syncing the full workspace).
  - Configure `git sparse-checkout set --cone --sparse-index` over `dependencies_closure(targets)` (plus root files and any required root test directory when `--root-tests` is requested).
  - Add cone guardrails: bare `fm check`, `fm test`, `fm lint`, and `fm typecheck` inside an active cone default to the materialized cone packages and print `sparse cone active: checking N/M materialized packages (run 'fm sparse.reset' for full workspace)`; `fm check --full`, `fm workflow.release`, and full `fm docs.build` refuse cleanly naming `fm sparse.reset`.

**Acceptance:**
- [x] `fm test packages/workshop packages/workshop-e2e` exits 0, including tests written first for:
  - [x] `fm sparse.enter` refusing unknown package/subtree targets and refusing dirty unmaterialized worktree changes before shrinking a cone (`git sparse-checkout` safety check).
  - [x] `fm check --full` and `fm workflow.release` refusing inside an active cone with a message naming `fm sparse.reset`.
  - [x] End-to-end 200-package synthetic test: `fm sparse.enter packages/pkg-199` materializes only `pkg-199` + its ~8 binary-tree ancestors (`< 15` directories out of 200), runs `fm check` green over the cone, and `fm sparse.reset` restores all 200 packages cleanly.
- [x] `fm check` exits 0.

## Temporary, replaced by

None.

## Decision record

- 2026-12-14, Willem: Requested analysis of (1) flexible package organization across multiple top-level folders and arbitrary subfolders decoupled from Python namespace depth — including whether folder hierarchy hurts scalability or can be exploited — and (2) horizontal partial checkouts at large scale, laying non-regressive seams in `notes/20261214-monorepo-scalability.md` first.
- 2026-12-15, Willem: Closed `notes/20261214-monorepo-scalability.md` after Phases S1–S6 completed and extracted configurable package layout (Phases L1–L3) and horizontal partial checkouts (Phases P1–P3) into this standalone plan note.
- 2026-12-15, Willem: Ruled (1) release tags keep `<package.path>/v<semver>` uniformly across all configured `package-roots`, and (2) `fm lock` inside an active sparse cone refuses for now (naming `fm sparse.reset`).

## Open

None.
