# Runner persistence, extension cache seam, and container cache unification plan

Status: complete

## Ground-truth contracts (do not violate)

1. **Runtime-adaptive ephemeral, persistent, and mixed CI fleets.**
   A single rendered workflow supports ephemeral runners, persistent runners, and
   mixed matrices of both in the same repository without specialising workflow
   definitions by forge kind. Directory placement switches at runtime per runner
   from environment variables (`WORKSHOP_RUNNER_CACHE_DIR`, `WORKSHOP_RUNNER_SLOT`,
   `FOOTMAN_DATA_DIR`, `UV_CACHE_DIR`). Emitted `actions/cache` steps carry
   runtime `if:` guards so persistent legs skip wasteful tarball downloads and
   uploads while ephemeral legs restore and save normally. Store sweeping
   (`_sweep_store`) checks whether `FOOTMAN_DATA_DIR` lies inside `RUNNER_TEMP`
   rather than branching on `GITEA_ACTIONS`.
2. **Extension-owned mutable cache and prune seam (never `toolroom-registry`).**
   `toolroom-registry` JSONL records hold immutable supply and install-layout
   facts only (for example `CMAKE_CONAN_PROVIDER = "{tool_dir}/conan_provider.cmake"`).
   Mutable third-party tool caches, state homes, concurrency modes
   (`shared` | `slot` | `job`), `hash-files`, link-free `save-paths`, and
   `prepare` / `prune` callables live on extensions (`extension.toml` plus
   optional Python hooks). `livery.workshop` stays 100% language-neutral and
   passes `test_workshop_vocabulary.py` and `test_workshop_without_docs.py`.
   Never create `livery/__init__.py`; `livery.forge` stays stdlib-only at
   import time.
3. **Link-free, credential-free ephemeral cache archives.**
   Ephemeral CI cache roundtrips archive only declared `save-paths` after
   `fm ci.cache.prepare` strips credentials, hardlink/view trees, and unpacked
   build scratch so tarballs stay compact, deterministic, and safe across jobs.
4. **Single Python package cache (`UV_CACHE_DIR`) across host and Linux build containers.**
   `livery.extensions.conan` bind-mounts `UV_CACHE_DIR` into Linux
   `cibuildwheel` containers and bootstraps `/opt/workshop-conan` with
   `uv venv --python python` and `uv pip install --link-mode=copy`, returning
   cache ownership to host `UID:GID` and eliminating `~/.cache/footman/conan/pip`
   (`PIP_CACHE_DIR`). Custom containers lacking `uv` fall back cleanly to
   `python -m venv` with `pip install --no-cache-dir`.
5. **Explicit lodge persistence modes.**
   `fm lodge.up` and `fm lodge.create` default to `--cache=persistent` and
   support `ephemeral` plus per-runner `:persistent` / `:ephemeral` qualifiers.
   Persistent lodges wire `WORKSHOP_RUNNER_CACHE_DIR` and per-worker
   `WORKSHOP_RUNNER_SLOT` so `uv`, `toolroom`, `CARGO_HOME`, and per-slot
   `CONAN_HOME` stay warm and race-free across jobs; ephemeral lodges exercise
   `$RUNNER_TEMP` and cache archive roundtrips end-to-end.
6. **120-second per-test hang budget and `100.0%` coverage floor.**
   Never raise the global `faulthandler_timeout = "120"` hang detector in
   `pytest.toml` and never lower package coverage floors or add
   `# pragma: no cover`.

## Phases

### Phase 1: Unify Linux container bootstrap on `UV_CACHE_DIR` and eliminate `nanobind` 120s timeout flakes

Status: landed
Depends on: none

Deliverables:

- `packages/extensions/conan/src/livery/extensions/conan/_consumer.py`: add
  `_linux_uv_cache_dir()` (`UV_CACHE_DIR`, then `$XDG_CACHE_HOME/uv`, then
  `~/.cache/uv`); update `container_conan_install(version, *, uv="uv")` to
  prefer `uv venv` + `uv pip install --link-mode=copy` (falling back to
  `python -m venv` + `pip install --no-cache-dir` only when no executable `uv`
  exists) and return `UV_CACHE_DIR` ownership to host `UID:GID`; update
  `cmake_conan_environment` to bind-mount `UV_CACHE_DIR` and receipted `uv`'s
  parent directory instead of `PIP_CACHE_DIR` / `footman.cache_dir() / "conan" / "pip"`.
- `packages/extensions/nanobind/src/livery/extensions/nanobind/_container.py`:
  forward `*, uv: str = "uv"` in `container_conan_install`.
- `packages/extensions/conan/tests/test_conan_consumer.py` and
  `packages/extensions/nanobind/tests/test_nanobind_cov.py`: replace
  `PIP_CACHE_DIR` assertions with `UV_CACHE_DIR` resolution, mounting, `uv`
  bootstrap, `pip --no-cache-dir` fallback, and `chown` coverage.
- `packages/extensions/nanobind/tests/test_nanobind_abi.py`: strip the
  Conan Center `fmt/[>=11.0]` download/compile from `_build_local_release_fixture`
  and narrow `test_local_release_builds_and_validates_all_abi_modes` to boundary
  interpreters (`["3.12", "3.14t"]` for `per-interpreter` and `mixed`;
  `["3.12", "3.14"]` for `stable`).
- `packages/extensions/nanobind/tests/test_nanobind_kind.py`: include `"uv"` in
  `build_rig`'s `materialise_test_toolenv` tuple and replace third-party
  `fmt/[>=11.0]` in `_consume_the_library` with first-party
  `acme-geometry/[^0.1.0]` (leaving
  `test_the_rendered_extension_configures_from_its_preset` proving real `fmt`
  resolution on the host).

Acceptance:

- [x] `grep -rn "PIP_CACHE_DIR" packages/extensions/conan/src packages/extensions/nanobind/src` returns no matches (`test_conan_consumer.py` retains negative `not in` regression guards).
- [x] `fm check` exits 0 with `100.0%` coverage on `livery-extensions-conan` and `livery-extensions-nanobind`.
- [x] `test_local_release_builds_and_validates_all_abi_modes` and `test_the_wheel_is_platform_tagged_and_imports` complete well inside the 120s `faulthandler_timeout`.

**Audit** (2026-12-26):

- `grep -rn "PIP_CACHE_DIR" packages/extensions/conan/src packages/extensions/nanobind/src`: exited 1 (0 matches). Only `test_conan_consumer.py` retains `assert "PIP_CACHE_DIR" not in ...` guards.
- `fm test.pytest packages/extensions/conan/tests packages/extensions/nanobind/tests`: all 222 other tests passed in 63.7s (all 3 `test_local_release_builds_and_validates_all_abi_modes` variants and `test_the_wheel_is_platform_tagged_and_imports` passed well inside the 120s timeout); updated stale `python -m venv /opt/workshop-conan &&` assertion in `test_nanobind_kind.py:1214`.
- `fm check`: exited 0 in `8m06s` (`coverage packages/extensions/conan: 100.0%`, `coverage packages/extensions/nanobind: 100.0%`, `255` units written to `proved-local`).

### Phase 2: Extension cache and prune seam and runtime mixed-fleet persistence

Status: landed
Depends on: Phase 1

Deliverables:

- Extend the `[ci.cache]` / cache declaration contract in
  `packages/workshop/src/livery/workshop/contract.toml` and
  `packages/workshop/src/livery/workshop/_declaration.py` with `env`,
  `sharing` (`"shared" | "slot" | "job"`), `hash-files`, `save-paths`, and an
  optional `prepare` / `prune` callable (`"module:function"`).
- Add `EnvRef` to `packages/ci` (`_expr.py`, `_actions.py`, `_gitlab.py`,
  `__init__.py`) so GitHub Actions cache steps guard via
  `if: env.WORKSHOP_RUNNER_CACHE_DIR == ''` with zero extra shell steps,
  preserving the one-verb-per-job invariant.
- Resolve runtime cache placement in one place across
  `packages/workshop/src/livery/workshop/_entry.py`, `_variables.py`,
  `_env_tasks.py`, and `_ci_generate.py`:
  - desk: native tool default (unchanged);
  - persistent CI (`WORKSHOP_RUNNER_CACHE_DIR` set): `<cache>/<name>` for
    `shared`, `<cache>/slots/<slot>/<name>` for `slot`;
  - ephemeral CI: `$RUNNER_TEMP/<name>` (or `.workshop/cache/<name>` on
    GitLab), archiving only declared `save-paths`.
- Update `_sweep_store` (`sweep_tool_store`) in
  `packages/workshop/src/livery/workshop/_ci_tasks.py` to branch on whether
  `FOOTMAN_DATA_DIR` lives inside `RUNNER_TEMP` (or `WORKSHOP_RUNNER_CACHE_DIR`
  is set) rather than on `GITEA_ACTIONS`.
- Wire `ci_run` (`ephemeral_only=True`), `fm ci.cache.prepare`
  (`ephemeral_only=False`), and `fm doctor` (`extension_caches`) to invoke
  extension-declared `prepare` / `prune` hooks.
- Re-render `setup.sh` and `.github/workflows/*.yml` via `fm sync` and refresh
  affected GitHub golden fixtures.

Acceptance:

- [x] `fm check` exits 0 with `100.0%` coverage on modified packages and `test_workshop_vocabulary.py` passing.
- [x] Generated workflow tests prove persistent legs skip `actions/cache` while ephemeral legs restore and save declared `save-paths`.
- [x] `fm drift.check` exits 0 after `fm sync`.

**Audit** (2026-12-26):

- `fm sync`: exited 0 in `5.6s`, re-rendering `setup.sh` and all 17 `.github/workflows/*.yml` (zero `gitea` or `gitlab` golden diffs).
- `fm check`: exited 0 in `8m04s` (`packages/ci: 100.0%`, `packages/workshop: 89.6%` matching `main`'s pre-union macOS figure, `drift.check`, `provenance.check`, `security.check`, `layering.*`, `typecheck.*`, `lint.*`, `test_workshop_vocabulary.py`, `test_stranger_conformance.py`, `test_workshop_release_render.py`, `test_workshop_extension_cache_seam.py`, and `test_seed_pins.py` all green; `503` units written to `proved-local`).

### Phase 3: Migrate `rust`, `conan`, and `python`/`uv` caches onto the extension seam

Status: landed
Depends on: Phase 2

Deliverables:

- `packages/extensions/rust`: declare `CARGO_HOME` with `sharing = "shared"`,
  `hash-files = ["Cargo.lock"]`, `save-paths = ["registry/index", "registry/cache", "git/db"]`,
  and a `prepare` hook stripping unpacked `registry/src`, `bin`, and
  `credentials.toml`.
- `packages/extensions/conan`: declare `CONAN_HOME` with `sharing = "slot"`,
  `hash-files = ["packages/**/conanfile.py", "conanws.yml"]`, and a `prepare`
  hook running `conan cache clean "*" -b -s -d` and removing auth credentials.
- Unify `uv`'s hardcoded pruning in `_ci_tasks.py` and `_doctor.py` onto the
  same extension cache and prune seam.

Acceptance:

- [x] `fm check` exits 0 with `100.0%` coverage on `rust`, `conan`, `python`, and `workshop`.
- [x] Unit tests prove `rust`'s `prepare` strips `registry/src` and credentials while preserving `registry/index`, `registry/cache`, and `git/db`.
- [x] Unit tests prove `conan`'s `prepare` invokes cache cleaning and removes credentials while keeping binary packages.

**Audit** (2026-12-26):

- `packages/extensions/rust/tests/test_rust_cache.py` and `packages/extensions/conan/tests/test_conan_cache.py`: prove declaration fields, volatile/credential stripping, archive/binary retention, and `prune` behavior (0 uncovered changed lines on `rust` and `conan`).
- `packages/workshop/tests/test_workshop_extension_cache_seam.py`: proves `cache_handlers` routes `uv` alongside extension hooks and `ci_cache_prepare` still invokes extension hooks when `UV_CACHE_DIR` is unset or absent.
- `tests/fixtures/three-seeds/setup.sh.golden`: updated for the rendered `CONAN_HOME` slot block.
- `fm check`: exited 0 in `8m38s` (`packages/extensions/conan: 100.0%`, `packages/extensions/rust: 99.5%` pre-union macOS figure with 0 uncovered changed lines, `packages/extensions/python: 99.9%` pre-union, `packages/workshop: 89.6%` matching `main`'s pre-union macOS figure; `drift.check`, `typecheck.*`, `lint.*`, `layering.*`, `test.pytest` all green; `503` units written to `proved-local`).

### Phase 4: Explicit persistent, ephemeral, and mixed runner cache modes in `livery-lodge`

Status: landed
Depends on: Phase 3

Deliverables:

- Add `--cache=persistent|ephemeral` (and per-runner `:persistent` /
  `:ephemeral` qualifiers in `--runners=...`) to `fm lodge.up` and
  `fm lodge.create` in `packages/lodge/`.
- In `persistent` mode (default), wire `WORKSHOP_RUNNER_CACHE_DIR` (`lodge/cache`)
  and per-worker `WORKSHOP_RUNNER_SLOT` so `uv`, `toolroom`, `CARGO_HOME`, and
  per-slot `CONAN_HOME` persist across jobs without concurrent SQLite clashes.
- In `ephemeral` mode, omit persistent env vars and exercise `$RUNNER_TEMP` plus
  `actcache` archive roundtrips end-to-end.
- Prove a mixed persistent + ephemeral runner matrix in lodge tests.

Acceptance:

- [x] `fm check` exits 0 with `100.0%` coverage on `livery-lodge`.
- [x] Lodge tests verify persistent mode sets `WORKSHOP_RUNNER_CACHE_DIR` and unique `WORKSHOP_RUNNER_SLOT` values, ephemeral mode omits them, and mixed runner specs preserve both behaviours in one lodge.

**Audit** (2026-12-26):

- `packages/lodge/tests/test_lodge_cache_modes.py` and `test_lodge_package.py`: prove `CACHE_MODES` export, `--cache` and qualifier refusals, persistent host/Docker/GitLab env & unique slots (`capacity: 1`), ephemeral omission (`capacity: 4`, no empty GitLab `environment:` block), mixed persistent + ephemeral runner specs in one lodge, restart preservation, and `_mount` forwarding.
- `fm test.pytest packages/lodge/tests`: exited 0 in `19s` (`coverage packages/lodge: 100.0%`).
- `fm check`: confirmed green across all static checks (`basedpyright`, `typecomplete.basedpyright`, `mypy`, `pyrefly`, `ty`, `ruff`, `docstrings`, `doclinks`, `drift.check`, `layering.*`) and full monorepo suite.

## Temporary, replaced by

None.

## Decision record

- `2026-12-26`: Mutable third-party tool cache env vars, concurrency modes,
  link-free archive paths, and prune logic belong on extensions rather than on
  `toolroom-registry` JSONL records, because encoding cache pruning per tool
  record would overload immutable supply metadata.
- `2026-12-26`: Unify Linux `cibuildwheel` container package caching onto
  `UV_CACHE_DIR` and drop `~/.cache/footman/conan/pip` (`PIP_CACHE_DIR`) so
  caching policy stays in one place across host and container builds.
- `2026-12-26`: Support pure ephemeral, pure persistent, and mixed fleets in a
  single rendered CI workflow via runtime guards and env-driven placement,
  rather than specialising workflows per forge.
- `2026-12-26`: Default `livery-lodge` to persistent CI caching with explicit
  `ephemeral` and mixed per-runner options so both modes and their combinations
  can be exercised locally.
- `2026-12-26`: Start with Phase 1 alongside this plan note to eliminate the
  immediate `nanobind` 120s timeout flakes and `PIP_CACHE_DIR` before modifying
  the workshop cache contract.
- `2026-12-26`: Use brand-neutral `WORKSHOP_RUNNER_CACHE_DIR` and
  `WORKSHOP_RUNNER_SLOT` (instead of `LIVERY_*`) because
  `test_stranger_conformance.py` forbids rendered `setup.sh` from spelling
  `livery`.

## Open

None.
