# Optional package contracts, root-only extensions, and subtree inheritance plan

Status: landed

Executes after `notes/20261223-repository-dependency-graph-plan.md` completes (requires
its Phase 3 native-manifest edges and Phase 5 self-contained test fixtures).

## Ground-truth contracts (do not violate)

1. **Optional `<package>/workshop.toml` across all ecosystems.**
   A package under `[workspace] package-roots` needs no `workshop.toml` when its native
   manifest and inherited workspace or subtree defaults describe it completely. A
   `<package>/workshop.toml` file exists only when a package sets a workshop policy
   override or has no declarative native manifest (such as a Conan-free CMake package
   or a procedural metaprogram build like Jai). Mutating verbs create
   `<package>/workshop.toml` when writing a non-default override and delete the file
   when its last key is removed.
2. **Extensions are declared only in root `workshop.toml`.**
   `[contract.package.extensions]` is retired. `[workspace] extensions` in the root
   `workshop.toml` (plus its transitive `requires` closure) is the single list of
   extensions mounted by the workspace (`installed_set` equals `root_set`). Each
   package's active extension subset is derived from the root set via extension
   `package.detect` hooks and reduced to its minimal canonical list through `requires`.
   `fm new.package.<preset>` ensures the preset's required extensions are present in
   root `[workspace] extensions` and writes no per-package `extensions` key.
3. **100% language-neutral `livery.workshop` core.**
   `livery.workshop` continues to pass `test_workshop_vocabulary.py` without naming
   ecosystem manifests (`Cargo.toml`, `conanfile.py`, `package.json`) or extension
   names (`rust`, `cmake`, `conan`, `nanobind`, `scikit-build-core`, `astro`).
   Package-composing extensions declare `[extension] manifests = [...]` plus
   `package.detect` and `package.identity` queries in their `extension.toml` files.
   Never create `livery/__init__.py`; `livery.forge` stays stdlib-only at import time.
4. **One place for every package identity fact.**
   When an active extension answers `package.identity` from a native manifest
   (`pyproject.toml`, `Cargo.toml`, `package.json`, or a publishing `conanfile.py`),
   `name` and `description` come exclusively from that manifest, and
   `verify_workspace` refuses `name` or `description` in `<package>/workshop.toml`.
   Only manifestless packages may set `name` and `description` in
   `<package>/workshop.toml`. Native private flags (`publish = false` in `Cargo.toml`,
   `"private": true` in `package.json`, and `Private :: Do Not Upload` in
   `pyproject.toml`) imply `[release] publish = false`, and standard `test` or `dev`
   optional-dependency extras populate root dev-group entries when `dev-extras` is
   unset.
5. **Stop-at-outermost package discovery and contractless sparse checkouts.**
   Package discovery under `[workspace] package-roots` never descends into
   `PACKAGE_TREES` (`src`, `tests`, `docs`, `crates`, `benches`, `examples`) and stops
   descent at the outermost directory holding either `workshop.toml` or a non-virtual
   declared native manifest (a virtual `[workspace]`-only `Cargo.toml` without
   `[package]` is a group directory, not a package). Sparse-checkout materialization
   (`materialized_packages` and `sparse_head_snapshot`) checks for `workshop.toml` or
   any declared native manifest rather than assuming `<package>/workshop.toml` exists
   on disk.
6. **Principled `[subtrees."<prefix>"]` inheritance cascade.**
   Inheritable package policy tables mirror automatically into `[contract.root.subtrees."*"]`
   in `_contract_keys.py` (with `x-owner` schema gating) and resolve in order:
   `root defaults -> shallowest-to-deepest enclosing [subtrees."<prefix>"] -> <package>/workshop.toml`.
   - **Inherited via `[subtrees."<prefix>"]`:** `[owners]` (`users`, `teams`,
     `approvals`), `[ci]` (`runners`, `platform-neutral`), `[tests] selection`,
     `[coverage]` (`floor`, `epsilon`, `required`), `[release]` (`publish`, `prove`),
     `[docs]` (`prefix`, `api`), `[phases.<phase>.<step>]`, `[categories]`, `[wheels] abi`,
     `[nanobind]` (`wheel-platforms`, `wheel-builder`), `[scikit-build-core]`
     (`wheel-platforms`, `wheel-builder`, `allow-pure-fallback`), and `[maturin]`
     (`wheel-platforms`, `wheel-builder`), alongside the
     subtree-only keys `forbid-imports-from` and `platform-runners`.
   - **Never inherited via `[subtrees."<prefix>"]` (per-package only):** `name`,
     `description`, `[[depends]]`, `[toolroom] requires`, `[release] baseline`,
     `[release] exclude`, `[[ci.trigger]]`, `[[ci.test-routes]]`, `[tests] reads`,
     `dev-extras`, `[scikit-build-core] kind`, and `[docs]` (`name`, `generators`,
     `coverage`, `extra-css`, `extra-javascript`).

## Phases

### Phase 1: Extension-declared manifest markers, root-only extension detection, and native identity

Status: landed
Depends on: `notes/20261223-repository-dependency-graph-plan.md` (Phase 7)

Deliverables:

- Declare `[contract.extension.extension.manifests]` (`strs`), plus workspace/package
  queries `package.detect` and `package.identity` (`ManifestIdentity(name, description,
  publish)`), in `packages/workshop/src/livery/workshop/contract.toml` and
  `packages/workshop/src/livery/workshop/_queries.py`.
- Implement `[extension] manifests`, `package.detect`, and `package.identity` in:
  - `packages/extensions/python`: `pyproject.toml` (`[project] name`, `description`,
    `Private :: Do Not Upload` classifier).
  - `packages/extensions/nanobind`: `pyproject.toml` whose `[build-system] requires`
    names `nanobind` (winning over `scikit-build-core` and standalone `cmake` via
    `requires = ["python", "cpp", "conan"]`).
  - `packages/extensions/scikit-build-core`: `pyproject.toml` whose
    `[build-system] requires` names `scikit-build-core` (or `build-backend`
    starting with `scikit_build_core`) without `nanobind`.
  - `packages/extensions/maturin`: `pyproject.toml` whose `[build-system]`
    names `maturin` (in `requires` or `build-backend`), reducing via
    `requires = ["python", "rust"]`, with `package.identity` delegating to
    `pyproject_identity`.
  - `packages/extensions/rust`: non-virtual `Cargo.toml` carrying `[package]`
    (`name`, `description`, `publish = false`).
  - `packages/extensions/conan`: `conanfile.py` (`name`, `description` when the recipe
    publishes a Conan reference; returns `None` for consumer-only recipes).
    On dual-manifest `("conan", "rust")` packages, `combine_identity` accepts
    both answers when linked by `[for.<other>]` (as `rust` declares `[for.conan]`),
    names agree, and at most one manifest publishes (`publish = True` from the
    publishing Conan recipe on `rust-c-library`), refusing name mismatches or
    dual publishers.
  - `packages/extensions/cmake`: `CMakeLists.txt` when no `pyproject.toml` is present,
    or when `[scikit-build-core] kind = "library"` is declared.
  - `packages/extensions/cpp`: `CMakeLists.txt` when neither `pyproject.toml`
    nor `Cargo.toml` is present (so Conan-free `cmake-package` reduces to
    `("cmake", "cpp")` while `cpp-package` reduces via `conan` `requires = ["cpp"]`
    to `("cmake", "conan")`).
  - `packages/extensions/astro`: `package.json` naming `astro` in dependencies or
    paired with `astro.config.*` (`name`, `description`, `"private": true`).
- Update `packages/workshop/src/livery/workshop/_roots.py`, `_packages.py`,
  `_sparse.py`, and `_extensions.py`:
  - Implement `package_identity_problems(root, packages)` (refusing `extensions`
    in `<package>/workshop.toml`, and refusing `name` or `description` when
    `package.identity` answers non-`None`, while accepting `name` and
    `description` for manifestless packages such as Conan-free `cmake`).
    Legacy `<package>/workshop.toml` `extensions` fallback stays tolerated in
    `contract.toml` / `installed_set()`, and global `graph_problems` activation
    of `package_identity_problems` flips atomically in Phase 4 once Phase 2
    updates `fm new.package.*`, Phase 3 lands `[subtrees]` inheritance, and
    Phase 4 prunes all 50 `packages/**/workshop.toml` files.
  - Update `package_directories()`, `is_group()`, `materialized_packages()`,
    `sparse_head_snapshot()`, and `sparse_head_packages()` to recognize both
    `workshop.toml` and the active root extensions' declared `manifests`,
    stopping descent at the outermost package root and skipping
    `PACKAGE_TREES` (`src`, `tests`, `docs`, `crates`, `benches`, `examples`)
    and virtual `[workspace]`-only manifests.
  - Derive each package's canonical `extensions` tuple from `package.detect` claims
    reduced by `requires`; refuse ambiguous unreduced claims with an actionable error.
  - Populate `Package.name`, `description`, and `publish` from `package.identity` when
    answered.

#### Acceptance

- [x] `fm -C=.claude/worktrees/opt-contracts-p1 test packages/workshop packages/extensions/python packages/extensions/rust packages/extensions/conan packages/extensions/cmake packages/extensions/cpp packages/extensions/nanobind packages/extensions/scikit-build-core packages/extensions/maturin packages/extensions/astro`
  exits 0 with tests proving: contractless discovery across all ten package shapes
  (including `nanobind-module`, `scikit-build-module`, `python-cmake-library`,
  `maturin-module`, `rust-c-library`, `cmake-package`, nested `crates/*`
  sub-crates, and virtual Cargo workspaces); sparse-checkout discovery and
  materialization without `<package>/workshop.toml`; refusal of `extensions` in
  package `workshop.toml`; refusal of `name` or `description` in package
  `workshop.toml` when a native manifest exists; and acceptance of `name` and
  `description` in `workshop.toml` for a Conan-free `cmake` package.
- [x] `fm -C=.claude/worktrees/opt-contracts-p1 test packages/workshop/tests/test_workshop_vocabulary.py`
  and `fm -C=.claude/worktrees/opt-contracts-p1 check --role=static` exit 0.

**Audit (2026-12-24):**

- `fm -C=.claude/worktrees/opt-contracts-p1 test packages/workshop/tests/test_workshop_vocabulary.py` exited 0 (`17s`).
- `fm -C=.claude/worktrees/opt-contracts-p1 check --role=static` exited 0 (`379/379` static units green in `1m47s`, including `drift.check`, `layering.graph`, `basedpyright`, `mypy`, `pyrefly`, `ty`, `ruff`, `doclinks`, `docrefs`, and all 3 Astro sites).
- `fm -C=.claude/worktrees/opt-contracts-p1 test` across `packages/workshop` and all 9 touched extensions passed all `packages/workshop` suites (including `test_workshop_optional_contracts.py` covering all 10 contractless shapes, virtual Cargo workspaces, nested `crates/*`, dual-manifest `("conan", "rust")` reconciliation and refusals, ambiguous unreduced claims, `package_identity_problems`, sparse-checkout discovery/materialization, and malformed manifests) and `713/713` extension tests (`test_rust_conan.py` updated to keep co-located non-Rust build tools like `ninja` on `PATH` when isolating `rustc`/`cargo`).
- `fm -C=.claude/worktrees/opt-contracts-p1 coverage.report` verified `100.0%` on `cmake` (`550/550`), `conan` (`1426/1426`), `cpp` (`240/240`), `maturin` (`1574/1574`), `nanobind` (`365/365`), and `scikit-build-core` (`505/505`), with follow-up unit tests in `test_rust_detect_identity.py` and `test_astro_detect_identity.py` passing (`15s`) to cover every added branch in `rust/_answers.py` and `astro/_answers.py`.
- Legacy `<package>/workshop.toml` `extensions` tolerance and global `graph_problems` activation of `package_identity_problems` remain deferred atomically to Phase 4 per the decision record below.

### Phase 2: Contract-optional readers, mutating verbs, and `fm new.package.*` scaffolding

Status: landed
Depends on: Phase 1

Deliverables:

- Audit and update all direct `<package>/workshop.toml` readers and existence checks so
  an absent package `workshop.toml` reads cleanly as `{}` and materialization checks
  call `is_package_materialized(package)`:
  - `packages/workshop/src/livery/workshop/`: `_contract.py` (`read_contract`,
    `load_contract`), `_identity.py` (`roster`, `package_facts`), `_governance.py`
    (CODEOWNERS, `.workshop-governance.toml`), `_ci_generate.py`, `_footprint.py` /
    `_proved.py`, `_quality.py`, `_sync.py`, `_shipped_files.py`, `_templates.py`,
    `_tools.py`, `_triggers.py`, `_versions.py`, `_rebase.py`, and
    `testing/_conformance.py`.
  - `packages/extensions/`: `pytest` (`_layout.py`, `_runner.py`), `coverage`
    (`_parts.py`, `_floors.py`, `_tasks.py`), `docs` (`_contract.py`,
    `_packages_page.py`, `_site.py`), `nanobind` (`_ci.py`), `scikit-build-core`
    (`_ci.py`), `maturin` (`_ci.py`), `python` (`_backend.py`, `_wheels.py`), `observatory`
    (`_snapshot.py`), and `workflow` (`_release_driver.py`, `_dev_release.py`,
    `_update.py`).
- Default `dev-extras` in `livery.workshop._identity.roster()` from `test` / `dev`
  entries in `[project.optional-dependencies]` when `dev-extras` is unset in
  `<package>/workshop.toml`.
- Update mutating verbs (`fm ci.balance` in `_balance.py`, `fm coverage.ratchet` in
  `coverage/_tasks.py`, and `declare_edge` in `_packages.py`) to create
  `<package>/workshop.toml` on demand when writing an override and unlink the file when
  its last key is cleared.
- Update `fm new.package.*` (`_scaffolding.py`, `_new_project.py`) to ensure the
  chosen preset's required extensions are added to root `[workspace] extensions` and
  omit `<package>/workshop.toml` unless the preset renders non-empty `contract` keys
  (such as `[nanobind] wheel-platforms`, `[maturin] wheel-platforms`, or
  `[scikit-build-core]`). `fm new.package.{rust-library,rust-binary,rust-c-library}`
  write zero member `workshop.toml` files; `fm new.package.maturin-module` writes only
  `[maturin] wheel-platforms`.

#### Acceptance

- [x] `fm -C=.claude/worktrees/opt-contracts-p2 test packages/workshop packages/extensions/pytest packages/extensions/coverage packages/extensions/docs packages/extensions/observatory packages/extensions/workflow`
  exits 0 with tests proving: `fm sync`, `fm check`, `fm docs.build`,
  `fm ci.balance`, `fm coverage.ratchet`, and `fm workflow.release` succeed in a
  workspace whose member packages have no `workshop.toml`; `fm new.package.python-library`
  and `fm new.package.rust-library` write no member `workshop.toml` while updating root
  `[workspace] extensions`; and clearing an override deletes an empty member
  `workshop.toml`.
- [x] `fm -C=.claude/worktrees/opt-contracts-p2 check` exits 0.

**Audit (2026-12-24):**

- `fm -C=.claude/worktrees/opt-contracts-p2 check --role=static` exited 0 (`1m03s`, `407` proved static units green, including `drift.check`, `ruff`, `mypy`, `basedpyright`, `pyrefly`, `ty`, `layering.*`, `doclinks`, `docrefs`, and all 3 Astro sites).
- `fm -C=.claude/worktrees/opt-contracts-p2 test packages/workshop packages/extensions/pytest packages/extensions/coverage packages/extensions/docs packages/extensions/observatory packages/extensions/workflow` exited 0 (`3m22s`, `213` items recorded), with added contractless tests in `test_workshop_optional_contracts_p2.py`, `test_coverage_ratchet_verb.py`, `test_docs_contractless.py`, `test_pytest_contractless.py`, `test_observatory_contractless.py`, and `test_workflow_contractless.py`.
- `fm -C=.claude/worktrees/opt-contracts-p2 check packages/extensions/nanobind` exited 0 (`1m50s`, `100.0%` coverage).
- `fm -C=.claude/worktrees/opt-contracts-p2 check` exited 0 (`3m48s`, `test.pytest` `3m34s`, `139` units proved green; `100.0%` on `cmake`, `conan`, `cpp`, `docs`, `maturin`, `nanobind`, `observatory`, `scikit-build-core`, `rustfmt`, `nextest`, and zero changed-line coverage hints).
- `fm -C=.claude/worktrees/opt-contracts-p2 sync` populated root `pyproject.toml` and `uv.lock` with `[test]` extras for workspace members that declare `[project.optional-dependencies] test` and leave `dev-extras` unset (Contract 4), and updated `.workshop-rendered`.
- Updated `tests/test_seed_pins.py` (removed 9 obsolete `workshop.toml.golden` fixtures and trimmed `tests/fixtures/templates/nanobind-module/workshop.toml.golden` to `[nanobind]` only), `tests/test_born_project.py`, and `packages/workshop-e2e` (`_e2e.py`, `_scale.py`, `test_e2e_loop.py`) for contractless member births.
- Translated `ToolenvError` to `livery.footman.Failed` inside `livery.workshop.testing.materialise_test_toolenv` (covered by unit test) and switched `maturin` and `nextest` live test provisioning helpers to offline `.toolenv` materialisation so tests skip cleanly instead of downloading multi-GB toolchains when offline.

### Phase 3: Schema-mirrored `[subtrees."<prefix>"]` policy inheritance

Status: landed
Depends on: Phase 1, Phase 2

Deliverables:

- Add `inheritable = true` mirroring in
  `packages/workshop/src/livery/workshop/_contract_keys.py` and `_schema.py` so every
  inheritable `[contract.package.*]` key (base and extension-owned, preserving
  `x-owner` validation) is automatically valid under `[contract.root.subtrees."*"]`:
  - Base keys: `owners.*`, `ci.runners`, `ci.platform-neutral`, `tests.selection`,
    `release.publish`, `release.prove`, `phases.*`, `categories.*` (migrating flat
    `subtrees.*.runners` to `subtrees.*.ci.runners` so subtree and package tables share
    one shape, while retaining subtree-only `forbid-imports-from` and
    `platform-runners`).
  - Extension keys: `coverage.{floor,epsilon,required}`, `docs.api` plus subtree-only
    `docs.prefix` (prepending `<prefix>.<directory_name>` when per-package `docs.name`
    is unset), `wheels.abi`, `nanobind.{wheel-platforms,wheel-builder}`,
    `scikit-build-core.{wheel-platforms,wheel-builder,allow-pure-fallback}`, and
    `maturin.{wheel-platforms,wheel-builder}`.
- Implement one canonical `effective_package_contract(root, package)` merge in
  `livery.workshop._contract` (`root defaults -> shallowest-to-deepest enclosing
  subtrees -> <package>/workshop.toml`) and route package policy readers (`_runners.py`,
  `_packages.py`, `coverage/_floors.py`, `docs/_packages_page.py`, `docs/_contract.py`,
  `python/_wheels.py`, `nanobind/_ci.py`, `scikit-build-core/_ci.py`, `maturin/_ci.py`)
  through it.
- Verify non-inheritable per-package keys (`name`, `description`, `depends`,
  `toolroom.requires`, `release.baseline`, `release.exclude`, `ci.trigger`,
  `ci.test-routes`, `tests.reads`, `dev-extras`, `scikit-build-core.kind`, `docs.name`,
  `docs.generators`, `docs.coverage`, `docs.extra-css`, `docs.extra-javascript`) are
  rejected by the contract schema under `[subtrees."<prefix>"]`.

#### Acceptance

- [x] `fm -C=.claude/worktrees/opt-contracts-p3 test packages/workshop/tests/test_workshop_subtrees.py packages/workshop/tests/test_workshop_contract.py packages/extensions/coverage packages/extensions/docs packages/extensions/nanobind packages/extensions/scikit-build-core`
  exits 0 with tests proving: shallowest-to-deepest subtree cascade and per-package
  override precedence across base and extension keys; `docs.prefix` placement without
  per-package `docs.name`; `x-owner` refusal when an unlisted extension's key appears
  in `[subtrees]`; and schema refusal for every non-inheritable key under `[subtrees]`.
- [x] `fm -C=.claude/worktrees/opt-contracts-p3 check` exits 0.

**Audit (2026-12-24):**

- Added `inheritable = true` key metadata in `_declaration.py` (rejecting non-bool or
  non-`[contract.package]` declarations) and `_subtree_mirrored()` in
  `_contract_keys.py` mirroring base and extension inheritable keys under
  `[contract.root.subtrees."*"]` while preserving `x-owner` gating.
- Removed duplicate `subtrees.*.owners` and flat `subtrees.*.runners` from
  `contract.toml` (migrated to `subtrees.*.ci.runners`), added `docs.prefix` under
  `[contract.root.subtrees."*".docs.prefix]` in `docs/extension.toml`, and marked
  inheritable keys across `contract.toml`, `coverage`, `docs`, `python`, `nanobind`,
  `scikit-build-core` (leaving `kind` per-package only), and `maturin`.
- Implemented `effective_package_contract(root, package)` in
  `livery.workshop._contract` (exported in `livery.workshop`) and routed `_packages.py`,
  `_runners.py`, `_steps.py`, `coverage/_floors.py`, `docs/_contract.py`,
  `docs/_packages_page.py`, `docs/_digest.py`, `mkdocstrings/_pages.py`,
  `rust/_docs.py`, `python/_wheels.py`, `nanobind/_ci.py`, `scikit-build-core/_ci.py`,
  `maturin/_ci.py`, `workflow/_release_driver.py`, and `observatory/_snapshot.py`
  through it.
- `fm -C=.claude/worktrees/opt-contracts-p3 sync` exited 0 (`6.5s`), updating
  `.workshop/schema/workshop.json` with zero owner collisions.
- `fm -C=.claude/worktrees/opt-contracts-p3 check` exited 0 (`6m43s`, `503` proved
  units green), followed by a follow-up `fm -C=.claude/worktrees/opt-contracts-p3 check`
  exiting 0 (`1m19s`) with zero changed-line coverage hints and `100.0%` coverage on
  `docs`, `maturin`, `mkdocstrings`, `nanobind`, `observatory`, and
  `scikit-build-core` (`99.6%` on `coverage`, `99.9%` on `python`, `99.7%` on `rust`).
- Added Phase 3 tests in `test_workshop_subtree_inheritance.py`,
  `test_coverage_subtrees.py`, `test_docs_subtrees.py`, `test_nanobind_subtrees.py`,
  `test_scikit_build_core_subtrees.py`, `test_maturin_subtrees.py`,
  `test_mkdocstrings_subtrees.py`, `test_rust_docs.py`, `test_workflow_contractless.py`,
  and `test_observatory_contractless.py`.

### Phase 4: Monorepo contract pruning, documentation update, release, and `livery-examples` cleanup

Status: landed
Depends on: Phase 1, Phase 2, Phase 3

Deliverables:

- Reconcile drifted package descriptions into their native manifests before
  removing `description` from `workshop.toml`:
  - `packages/workshop/pyproject.toml` vs `packages/workshop/workshop.toml`
  - `packages/extensions/lfs/pyproject.toml` vs `packages/extensions/lfs/workshop.toml`
  - `packages/{extensions-site,tools-site,website}/package.json` vs their `workshop.toml`
- Add `[subtrees."packages/extensions".docs] prefix = "workshop.extensions"` to root
  `workshop.toml` (leaving `ci.platform-neutral` per-extension so the 20 multi-OS
  extensions under `packages/extensions/` continue running on all default platforms).
- Atomically retire `[contract.package.extensions]` from `contract.toml`, collapse
  `installed_set()` to `root_set()`, and wire `package_identity_problems` into
  `graph_problems` / `verify_workspace`.
- Remove `name`, `description`, `extensions`, redundant `[coverage] floor = 100`
  entries (already set at root `[coverage] floor = 100`), standard `test`/`dev`
  `dev-extras`, redundant `[docs] name = "workshop.extensions.<slug>"` /
  `[docs] name = "lodge"`, Astro no-op `[docs] api = false`, and default
  `[release] baseline = "0.1.0"` across all 50 `packages/**/workshop.toml` files
  (including `packages/extensions/{rust,rustfmt,clippy,nextest,maturin}/workshop.toml`),
  deleting the 13 member `workshop.toml` files that become empty (`37` remain;
  7 native extension test suites retain `[toolroom] requires` added in PR #2392).
- Run `fm sync` to update `.taplo.toml`, `.workshop-governance.toml`, `CODEOWNERS`,
  and delivered agent rules/docs (`packages/workshop/content/`,
  `packages/workshop/docs/`, `.claude/rules/04-rules.workshop.md`).
- Release the updated `livery-*` packages and prune empty member `workshop.toml` files
  across `example-python`, `example-native`, `example-web`, and `example-extension`.

#### Milestone 4A Audit (monorepo migration)

- Reconciled `packages/workshop/pyproject.toml` and
  `packages/{extensions-site,tools-site,website}/package.json` descriptions (`lfs`
  and `maturin` already carried authoritative descriptions in `pyproject.toml`).
- Added `[subtrees."packages/extensions".docs] prefix = "workshop.extensions"` to
  root `workshop.toml`.
- Retired `[contract.package.extensions]` from `contract.toml`, collapsed
  `installed_set()` to `root_set()`, removed `_package_lists` / `_LISTS` /
  `_composable` / `_why` from `_extensions.py`, wired `package_identity_problems`
  into `graph_problems`, updated `_contract.py`, `_contract_keys.py`, `_schema.py`,
  `_doctor.py`, `_governance.py` (`_raw_listed_extensions` and `governance_entries`
  scanning existing member `workshop.toml` files directly), and added Tier-1
  isolated `_RUNTIME_MANIFEST` detection/identity fallback in `_packages.py` (with
  `tests/test_tier1_isolation_smoke.py` exercising both a contractless `core` member
  and an uninstalled-extension `demo` member).
- Updated `rules.workshop.md`, `packages/workshop/docs/getting-started.md`, and
  `packages/workshop/docs/reference.md`; pruned all 50 `packages/**/workshop.toml`
  files (`13` deleted: `agents`, `astro`, `clang-tidy`, `clippy`, `cpp`, `launchers`,
  `mypy`, `python`, `rustfmt`, `ssh`, `lodge`, `strongroom`, `website`; `37` kept with
  zero `extensions`, `name`, or `description` keys).
- Migrated `tests/test_package_extensions.py`, `tests/test_release_receipts.py`,
  `workshop_seeds.py`, `extensions_python_workspace.py`, and all workspace/extension
  test fixtures across the monorepo.
- Rebased onto `origin/main` (`fb25c971c`, `strongroom` v2), fixed hybrid v1+v2
  `Home.open_store()` reset detection in `packages/toolroom-env` (issue #2396) so
  parallel pre-cutover worktrees cannot leave `refs/<namespace>/` directories beside
  `strongroom.cbor`, verified `fm -C=.claude/worktrees/opt-contracts-p4 drift.check`
  exited 0 (`4.3s`), and verified `fm -C=.claude/worktrees/opt-contracts-p4 check`
  exited 0 (`6m36s`, zero changed-line coverage hints).

#### Milestone 4B Audit (release wave & `livery-examples` migration)

- Released 46 packages in PR `#2401` (`6dfd6db498`; `release.yml` runs
  `51698790411` + `51699879443`), including `livery-workshop v0.22.3`,
  `livery-strongroom v0.6.2`, `livery-extensions-rust v0.1.1`, and
  `livery-extensions-{rustfmt,clippy,nextest,maturin} v0.1.0`.
- Fixed `#2403` (remote pack index cache thrash and eager `.pack` `HEAD`
  requests slowing cold `tools.livery.sh` fetches to `53–60m+` on CI) in PR
  `#2404` (`134891b13`) and released PR `#2406` (`6b9071f1a`; `release.yml` run
  `51780749035`: `livery-strongroom v0.6.3`, `livery-extensions-conan v0.3.2`,
  `livery-extensions-nanobind v0.5.2`).
- Pruned member `workshop.toml` files across all four `livery-examples`
  repositories (`5` deleted: `example-web/packages/site`,
  `example-extension/packages/spdx-headers`,
  `example-python/packages/{core,cli}`, `example-native/packages/mathlib`;
  `4` non-default override files retained in `example-native` with zero
  `extensions` keys and `name` only on Conan-free `geomlib`).
- All four `livery-examples` repositories merged green onto `main`:
  - `example-web` PR `#13` (`0d2325a`, run `51714308171`)
  - `example-extension` PR `#7` (`b43ae08`, run `51765118549`)
  - `example-python` PR `#7` (`92c22a3`, run `51781953403`)
  - `example-native` PR `#6` (`0b57ce4`, run `51782046383`)

#### Acceptance

- [x] `git status --short` shows `13` `packages/**/workshop.toml` files deleted
  in this repository (`37` remaining), and zero remaining `packages/**/workshop.toml`
  files contain `extensions`, `name`, or `description`.
- [x] `fm -C=.claude/worktrees/opt-contracts-p4 drift.check` and
  `fm -C=.claude/worktrees/opt-contracts-p4 check --full` exit 0.
- [x] All four `livery-examples` repositories pass CI green after removing their
  redundant member `workshop.toml` files and moving member extensions into root
  `[workspace] extensions`.

## Temporary, replaced by

None.

## Decision record

- **2026-12-24, Willem:** Make `<package>/workshop.toml` optional (approach 2: never
  scatter workshop overrides into `[tool.workshop]` or `[package.metadata.workshop]`).
  Native manifests own `name` and `description`; repeating them in
  `<package>/workshop.toml` when a native manifest exists is refused rather than
  allowed to override.
- **2026-12-24, Willem:** Declare extensions only in root `workshop.toml`
  (`[workspace] extensions`) and retire per-package `extensions` completely, deriving
  each package's extension subset from the active root set and the package's files.
- **2026-12-24, Willem:** Execute this plan as a separate note after
  `notes/20261223-repository-dependency-graph-plan.md` lands, and inherit package
  settings from `[subtrees."<prefix>"]` wherever inheritance makes sense.
- **2026-12-24, Plan adaptation (Stage 2):** Include the newly landed Rust stack
  (`rust`, `rustfmt`, `clippy`, `nextest`, `maturin`), `cpp` (`CMakeLists.txt`
  detection for Conan-free `cmake-package`), and dual-manifest `("conan", "rust")`
  identity reconciliation (`[for.conan]` compatibility on `rust-c-library`).
  Keep `[contract.package.extensions]` tolerated in `contract.toml` /
  `installed_set()` and defer global `graph_problems` wiring of
  `package_identity_problems` until Phase 4 (while unit-testing it directly in
  Phase 1) so Phases 1–3 each stay `fm check` green against the unpruned
  monorepo and existing fixtures until Phase 4 atomically removes the legacy
  fallback and prunes all 50 `packages/**/workshop.toml` files.
- **2026-12-24, Phase 4A count update:** PR #2392 (`32471af26`, strict `.toolenv`
  receipts) added `[toolroom] requires` to 7 native extension `workshop.toml` files
  (`cmake`, `conan`, `maturin`, `nanobind`, `nextest`, `rust`, `scikit-build-core`)
  after this plan was written, so pruning deletes `13` member `workshop.toml` files
  (`37` remaining) rather than the pre-PR-#2392 estimate of `14+`.

## Open

None.
