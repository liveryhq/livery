# Adding Rust support

Status: landed

Timing: Phase 1b (workspace-wide `0.1.0` default baseline, Cargo-style
pre-1.0 version bumps, SemVer caret sibling bounds, and breaking-bump
wave widening) and Phase 2 (Toolroom multi-archive overlays,
`executables`, sealed read-only view directories, 6-host Rust records,
and `[toolchain.rust]`) depend only on `main` and can execute
immediately; Phase 9 (wheel ABI modes and `stubtest` for `nanobind`)
needs only `abi3audit` from Phase 2 and zero Rust compiler. Phases 2
onward pair with Stage 3 of `notes/20261217-toolroom-roadmap.md` and
Stage 4 of `notes/20261217-workshop-roadmap.md`, directly unblocking
Stage 5's native Rust hot-path ports (`strongroom`, `toolroom`,
`livery-cbor`, and `coverage` v3 union).

## The prompt (Willem)

> I'm definitely going to want to support rust and go, and I would
> not want to rule out c / zig / jai if it ever comes out / swift.
> Willem, 2026-10-01

> Rust must be supported. Willem, 2026-10-06

> b, add that to a new plan note "Adding rust support". other things
> we'd need to look into for that is C linkage compatibily and
> interpackage dependencies (do we export rust crates with c
> compatibility to conan?), python extensions in rust, cargo locking
> integration. Willem, 2026-10-13

The intent: a Rust package is a member like a Python or a C++ one.
The gate formats, lints, builds, tests and measures it. The release
train versions, proves and publishes it. It links with the other kinds
in both directions: Rust calls C and C++ from Conan, C and C++ call Rust
through a C interface in Conan, and Python imports Rust through an
extension module built by `maturin`.

The first consumers named in the monorepo are the Stage 5 Rust
performance core (`notes/20261217-workshop-roadmap.md`,
`notes/20261217-toolroom-roadmap.md`): `livery-cbor`, native
`strongroom`, the native `toolroom` binary, and `coverage` line-format
v3 union/renumbering.

## What exists that this builds on

Measured on `main` (`2173216cd`), 2026-12-21:

- **The coverage line format (version 3, Phase 1 complete).**
  `packages/extensions/coverage/src/livery/extensions/coverage/_format.py`
  is at `FORMAT = 3` and carries sub-line counted `ranges`
  (`[start_line, start_col, end_line, end_col, count]`). The `llvm-cov`
  JSON reader (`from_llvm_json`) and `Reading` reducer are implemented
  and proved, but currently sit inside `livery-extensions-cmake`
  (`packages/extensions/cmake/src/livery/extensions/cmake/_readings.py`);
  Phase 5 lifts them into `livery-extensions-coverage` so `cmake`,
  `rust`, and `maturin` share one reducer without `rust` depending on
  `cmake`.
- **Compiled-first CI (`livery-ci`, `2026-12-20`).**
  `packages/ci/` compiles declarative extension metadata into the
  Dynamic Gate (`plan -> [static (+docs), test[0..N]] -> gate`),
  per-target `Build -> Publish` workflows, and standalone task workflows
  (`notes/20261219-ci-compiled-architecture-and-cross-forge-redesign-plan.md`).
  Steps marked `platform-independent = true` run once in `static` on
  `primary_ci_runner`; `plan.json` computes dynamic per-leg `sync_tools`
  subsets from each step's declared `tools = [...]` and active packages
  (so unaffected or pure-Python legs download 0 MB of Rust tools);
  extensions declare job caches via `[ci.cache]` in `extension.toml`
  (as `conan` does) and pre-venv sync hooks via `before-venv = true`;
  and workspace packages enforce `floor = 100` (100% union coverage).
- **Toolroom (`livery-toolroom-env`, `livery-toolroom-registry`,
  `https://tools.livery.sh`).** 61 pure-data records (`download`,
  `pypi`, `python`, `npm`, `dotnet`, `system-check`) for six hosts
  (`macos-arm`, `macos-x64`, `linux-x64`, `linux-arm`, `windows-x64`,
  `windows-arm`), pinned in one `toolroom.lock` with inline `pylock` and
  `npm-lock` graphs and verified against a two-level offline Ed25519
  root key hierarchy (`notes/20261217-toolroom-roadmap.md`). Tool views
  materialise over `livery-strongroom` with `writable=False` (marking
  files `0o444`/`0o555`). Today each `download` deployment unpacks a
  single archive, `shutil.move`s `rename` entries, links every
  `entry_point` into `.toolenv/bin/` (moving to `.toolroom/bin/` in
  Toolroom Stage 2), and strips `+x` (`0o111`) from every file not in
  `entry_points`, while directories inside `writable=False` views remain
  `0o755`. Phase 2 adds declarative multi-archive overlays, an
  `executables` layout field for internal sysroot helpers, and sealed
  `0o555` view directories.
- **The toolchain engine.** Planned for Workshop Stage 4
  (`notes/20261217-workshop-roadmap.md`): `[toolchain.<language>]`
  supporting host allowance, minimum floor, or exact pinned toolchains
  backed by `toolroom` runtime records, receipts under
  `.workshop/receipts/toolchain/`, and isolated ecosystem caches. For
  Rust, the gate uses only the pinned `toolroom` stable toolchain
  (never ambient `PATH` or `rustup`).
- **Workspace locks, multi-root layouts, sparse checkouts, rebase
  healing, and supply-chain cooldown.** Core workshop currently wires
  `uv.lock` directly in `_sync.py` (`stale_locks`, `match_lock`),
  `_root_attribution.py` (`lock_affected`), `_rebase.py` (generated-file
  conflict auto-heal), and `_sparse.py` (`fm sparse` cone checkouts).
  `[workspace] package-roots` supports multi-root layouts
  (`notes/20261215-package-layout-and-sparse-checkouts-plan.md`),
  rendered native configs preserve `# -- workshop: region ...` blocks
  (`_regions.py`), and `[dependencies] exclude-newer` /
  `exclude-newer-allow` (`_dependencies.py`) cascades supply-chain
  cooldowns across `toolroom`, `uv`, and `astro`/`npm`.
- **Native extensions (`cpp`, `cmake`, `conan`, `nanobind`,
  `scikit-build-core`).** Extracted into standalone distributions under
  `packages/extensions/` (at 100% test coverage). `conan`
  (`packages/extensions/conan/`) owns `conanws.yml`, `[registries.conan]`,
  `[ci.cache]`, `before-venv = true` on `sync.conan`, `stamp.conan`,
  `build.conan`, and `publish.conan`. `nanobind`
  (`packages/extensions/nanobind/`) builds multi-platform wheels under
  `cibuildwheel` (`_build.py`, `_container.py`, `_ci.py`), sets
  `conanws.yml` aside during release legs (`conan.workspace_aside`), and
  proves declared Conan sibling floors with single-interpreter
  `one_host_wheel=True` builds (`floor_legs`). `scikit-build-core`
  (`packages/extensions/scikit-build-core/`) establishes the workspace
  pattern for native Python extensions: `job-built-members` deferred
  installs (`WORKSHOP_SKIP_NATIVE_SYNC=1` in `_entry.py`), tree-side
  editable freshness checking and auto-rebuild (`_editable.py`), and
  `[for.pytest.queries] "python.test.extra-reads"` feeding native source
  closures into per-item `ItemReadSet` test selection.
- **Extensible registries, local lodges, and Tier-1 isolated
  publishing.** Extensions declaratively own `[registries.<kind>]` in
  `extension.toml` (`notes/20261210-extensible-registries-and-destinations-plan.md`).
  `GiteaForge.registry_url("cargo", owner)` is already implemented in
  `livery-forge`, and `livery-lodge` emits `[enforced.registries]
  source = "forge"` + `oidc = false` so local Gitea lodges provide a
  read-write Cargo registry automatically. CI release publishing runs in
  Tier-1 isolation (`python -I -m livery.workshop._publish_entry`,
  `notes/20261217-ci-and-credential-security-plan.md`), verifying
  SHA-256 digests from `.release-dists.json` built by the unprivileged
  `release.build` / `wheels` jobs; `isolated_publish_wave` in
  `_publish.py` currently hardcodes `_PYTHON_REGISTRY` and needs an
  ecosystem-open prebuilt uploader seam for `.crate` archives.

## Ground-truth contracts (do not violate)

1. **The core knows no language.** Everything Rust lives in opt-in
   extensions; `livery-workshop` and `livery-ci` gain zero Rust or Cargo
   names (`test_workshop_vocabulary.py`). Lockfile freshness, closure
   attribution, rebase auto-healing, sparse-checkout projection, CI
   caching (`[ci.cache]`), per-leg tool subsetting (`tools = [...]`),
   and Tier-1 isolated publishing plug in through ecosystem-neutral
   seams.
2. **Toolroom is the one pure-data installer, and tool views are
   strictly immutable.** `rustc`, `cargo`, `rust-std`, `rustfmt`,
   `clippy`, `llvm-tools`, `cargo-nextest`, `pkgconf`, and `abi3audit`
   come from declarative prebuilt `download` or `pypi` records in
   `toolroom.lock` — zero post-install scripts, zero `cargo install`
   source-compiling record kind, zero `rustup`, and zero reliance on
   developer `PATH` (`rust-toolchain.toml` is refused by name). No tool
   may modify existing files or create new files inside its own
   `tool_dir` view (sealed `0o444`/`0o555` files and `0o555`
   directories).
3. **Native tool files are truth, with preserved `# -- workshop: region`
   blocks and one root `Cargo.lock`.** Rendered root `Cargo.toml`
   (derived from `[workspace] package-roots`), `.cargo/config.toml`,
   `rustfmt.toml`, and `clippy.toml` preserve `# -- workshop: region ...`
   blocks (`_regions.py`). Every Cargo command passes `--locked`, and
   `[dependencies] exclude-newer` / `exclude-newer-allow` cascades to
   Cargo dependency updates.
4. **Unified `0.1.0` baseline, Cargo-style pre-1.0 bumps, and SemVer
   caret sibling bounds across Workshop.** Untagged packages start at
   `0.1.0`. Pre-`1.0` (`0.y.z`, `y >= 1`), compatible `feat:` and `fix:`
   commits bump `0.y.(z+1)` while only `!:` / `BREAKING CHANGE:` bumps
   `0.(y+1).0`; from `1.0.0` onward, standard SemVer applies. First-party
   `[[depends]]` sibling edges carry SemVer caret bounds in every native
   manifest (`"0.3.1"` in `Cargo.toml`, `requires("pkg/[^0.3.1]")` in
   Conan 2, `"pkg>=0.3.1,<0.4.0a0"` / `"pkg>=1.2.3,<2.0.0a0"` in
   `pyproject.toml`), and any breaking bump automatically widens
   `workflow.release` to co-release published workspace dependents.
5. **Stable toolchain only on the gate, and v3 coverage carries the most
   detail stable gives.** The merge path uses a pinned stable Rust
   toolchain with zero `-Z` flags. Coverage parts populate lines,
   demangled functions, and counted column `ranges` through one shared
   `from_llvm_json` reducer in `livery-extensions-coverage`. Every new
   extension ships with `[coverage] floor = 100`.
6. **Bidirectional Conan linkage without duplication or `cargo-c`.**
   Rust consumes Conan C/C++ packages through `PkgConfigDeps` via one
   consumer helper shared with `nanobind` (using `pkgconf` from
   `toolroom.lock`). Explicit C-ABI Rust crates (`rust` + `conan`) build
   `staticlib`/`cdylib` packages directly via `cargo rustc` +
   `[build-dependencies]` `cbindgen` + `rustc --print
   native-static-libs`, and a C/C++ link closure containing two Rust
   `staticlib` archives refuses up front by name.
7. **Tier-1 credential isolation is never weakened.** `cargo package
   --locked` produces `<name>-<version>.crate` and publish metadata in
   the unprivileged `release.build` job (recorded with SHA-256 digests
   in `.release-dists.json`), and Tier-1 `python3 -I` `release.publish`
   verifies digests and uploads directly over Cargo's HTTP
   `PUT /api/v1/crates/new` protocol across all configured
   `[[registries.cargo]]` targets without running `cargo` or `build.rs`.

## The design

### Extension split (five extensions, ruled 2026-12-17)

Paralleling `python` (which owns `uv`, `[registries.python]`, `stamp`,
`build`, and `publish` in one extension while linters, test runner, and
native wheel builders stay composable):

1. **`rust` (`livery-extensions-rust`):** language categories,
   `[toolchain.rust]`, `[env.CARGO_HOME]` + declarative `[ci.cache]`,
   rendered root `Cargo.toml` and `.cargo/config.toml`, `Cargo.lock`
   lifecycle and closure attribution, `build.cargo`, `lint.rustdoc`,
   `docs` API mounting, `[registries.cargo]`, `stamp.rust`, isolated
   `.crate` build + `[release] prove` (`floor` and `latest`), Tier-1
   `.crate` HTTP publishing, `[for.conan]` C-ABI consume/export
   integration, and presets `rust-library`, `rust-binary`, and
   `rust-c-library`.
2. **`rustfmt` (`livery-extensions-rustfmt`, `requires = ["rust"]`):**
   `format.rustfmt` (`cargo fmt --check` / `cargo fmt`,
   `platform-independent = true`, `tools = ["rust"]`), rendered
   `rustfmt.toml` with `# -- workshop: region ...`.
3. **`clippy` (`livery-extensions-clippy`, `requires = ["rust"]`):**
   `lint.clippy` (`cargo clippy --locked --all-targets -- -D warnings` /
   `cargo clippy --fix --locked --all-targets`, `tools = ["rust"]`),
   rendered `clippy.toml` with `# -- workshop: region ...`.
4. **`nextest` (`livery-extensions-nextest`, `requires = ["rust"]`):**
   the single Rust test runner extension (`[toolroom] requires =
   ["cargo_nextest"]`, `tools = ["rust", "cargo_nextest"]`), running
   `cargo nextest run --locked` (with `--partition` sharding and JUnit
   timing output for `[ci] speed-marks` and `fm ci.balance`), followed
   by `cargo test --doc --locked` on crates with a library target, plus
   `[for.coverage]` instrumentation and reduction
   (`[for.coverage.toolroom] requires = ["llvm_tools"]`). `rust` carries
   no fallback `test.cargo` step.
5. **`maturin` (`livery-extensions-maturin`, `requires = ["python",
   "rust"]`):** PyO3 Python extension wheels and sdist, two-crate
   `maturin-module` preset, `job-built-members`, tree-side
   `build.maturin-editable` freshness & auto-rebuild,
   `python.test.extra-reads` for `pytest` `ItemReadSet` selection,
   author-owned `_native.pyi` verified by `mypy.stubtest`, three wheel
   ABI modes (`mixed` default), and Rust coverage under `pytest`.

### Coverage: v3 counted ranges and shared LLVM reducer (ruled)

`rustc` measures with LLVM source-based coverage (`-C
instrument-coverage`), the same JSON format as `clang`.

- **Phase 1 is complete at format v3** (`_format.py`, `FORMAT = 3`).
  Phase 5 moves `Reading`, `from_llvm_json`, and `demangle` out of
  `livery.extensions.cmake._readings` into `livery.extensions.coverage`
  so `cmake`, `rust`/`nextest`, and `maturin` call one implementation.
- **Stable Rust fills lines, demangled functions, and column `ranges`.**
  Condition/branch regions remain nightly-only (`-Zcoverage-options=branch`,
  `rust-lang/rust#79649`) and stay empty (`branches = "none"`) on stable;
  the day `rustc` stabilises branch region emission, `from_llvm_json`'s
  existing `_conditions()` parser picks them up with zero format change.
- **Generic instantiations and `#[coverage(off)]`.** Generic functions
  merge by source position (or show per instantiation where distinct),
  unused generic functions count at zero as `rustc` emits them, and
  `#[coverage(off)]` functions (stable since Rust 1.84) are unmapped
  rather than excluded.
- **Contexts and `llvm-tools` pairing.** `llvm-cov` and `llvm-profdata`
  come from the `llvm_tools` `toolroom` record locked at the exact
  pinned `rust` version (a profile format version mismatch refuses
  naming both). Integration test binaries under `tests/` naturally emit
  one `.profraw` per binary via `%p` in `LLVM_PROFILE_FILE`; under
  `nextest`, Phase 5 benchmarks per-binary vs. per-test export so suites
  with hundreds of unit tests do not pay `O(N)` `llvm-cov export`
  invocations unless per-test contexts are active.

### The toolchain from `toolroom` (pure data, multi-archive overlays, WASM-ready)

Upstream publishes per-component archives in
`static.rust-lang.org/dist/channel-rust-<version>.toml`.

- **Declarative multi-archive overlays and `executables` in
  `spec/record.md`.** Extending `toolroom`'s `download` deployment
  schema with:
  1. Ordered multi-archive component overlays (`components`: list of
     `{url, sha256, root}` unpacked and directory-merged into one
     deterministic strongroom tree), assembling `rustc` +
     `rust-std-<host>` + `cargo` + `rustfmt` + `clippy` into one
     sysroot (`clippy-driver` dynamically links `librustc_driver` from
     `<sysroot>/lib`, so it must reside in the sysroot) without running
     `install.sh` and without downloading ~80–100 MB of `rust-docs`
     bundled in the monolithic tarball.
  2. An `executables` layout field preserving `+x` (`0o111`) on internal
     sysroot helper binaries (`lib/rustlib/<target>/bin/rust-lld`,
     `lib/rustlib/<target>/bin/gcc-ld/ld.lld`) without symlinking them
     onto `.toolroom/bin/`.
  3. **`llvm_tools` as a separate `download` record** (`llvm-cov`,
     `llvm-profdata`, `llvm-cxxfilt`), required only under
     `[for.coverage.toolroom]` so non-coverage check jobs skip
     downloading it.
  4. **First-class WebAssembly readiness (for `fabric`):** the same
     multi-archive component overlay design allows overlaying
     target-only stdlib archives (`rust-std-<ver>-wasm32-wasip2`,
     `wasm32-wasip1`, `wasm32-unknown-unknown`) directly into
     `<sysroot>/lib/rustlib/<wasm-target>/lib` when `[toolchain.rust]`
     declares extra targets, requiring zero `rustup target add` scripts.
- **Sealed immutable tool views (`strongroom` + `toolroom`).** Formalise
  in `spec/` that no tool may modify files or create new files inside
  its `tool_dir` view (critical across hardlink and CoW tiers and for
  clean `drop_view` / `toolroom gc`): `writable=False` views seal
  directory permissions to `0o555` (restoring `0o700` inside `drop_view`
  right before `rmdir`), and `toolroom-registry` surface checks assert
  zero stray files in `tool_dir`.
- **No `rustup`, no source-build record kind.** `rust-toolchain.toml` /
  `rust-toolchain` in a workspace refuses by name. `cargo_nextest` is a
  6-host prebuilt `download` record; `pkgconf` and `abi3audit` are
  6-host prebuilt `pypi` records with inline `pylock` graphs; `maturin`
  rides `pyproject.toml` `build-system.requires`; `cbindgen` rides
  `Cargo.toml` `[build-dependencies]`.
- **Linker from `cpp`.** `rustc` links through the platform C toolchain
  (`cc` on Linux/macOS, MSVC `link.exe` on Windows, entering MSVC's
  environment on Windows the way `cmake` does today).

### Cargo workspace, neutral lockfile seam, and unified SemVer sibling bounds

- **One root Cargo workspace honouring multi-root layouts.** `fm sync`
  renders a root `Cargo.toml` whose `[workspace] members` lists all
  discovered Rust packages across `[workspace] package-roots` (including
  `maturin` binding crates), preserving a `# -- workshop: region ...`
  block for `[profile.*]`, `[workspace.lints]`, or `[patch]` overrides,
  with one committed root `Cargo.lock` and gitignored `target/`.
- **Declarative CI caching and tool subsetting (`livery-ci`).**
  `rust/extension.toml` declares `[env.CARGO_HOME]` (`value =
  "{place}/cargo"`) and `[ci.cache]` (`key-prefix = "cargo"`,
  `path = "{place}/cargo"`, `hash-files = ["Cargo.lock"]`) so CI legs
  cache Cargo's registry/git caches without hardcoding Cargo in
  `livery-workshop` or `livery-ci`, and declares `tools = ["rust"]` on
  Rust steps so `plan.json` only downloads `rust` on legs that actually
  execute Rust steps.
- **Ecosystem-neutral lockfile seam in `livery-workshop`.** Rather than
  naming `Cargo.lock` in core `_sync.py`, `_root_attribution.py`,
  `_rebase.py`, or `_sparse.py`, core declares neutral lockfile queries
  answered by `python` (`uv.lock`) and `rust` (`Cargo.lock`):
  - `fm sync` / `fm lock`: `cargo generate-lockfile` (honouring
    `[dependencies] exclude-newer` and `exclude-newer-allow`).
  - `stale_locks` (`fm sync --locked`, `fm submit`): `cargo metadata
    --locked --format-version=1` (skipped or projected cleanly under
    `fm sparse` cone checkouts).
  - `lock_affected`: per-member resolved closure attribution from
    `Cargo.lock` / `cargo metadata` resolve graph so bumping a leaf crate
    narrows to affected Rust/Python dependents alone.
  - `fm rebase` and `queue` batch healing: classify `Cargo.lock` as
    regenerable so lockfile rebase conflicts auto-heal offline/locked
    alongside `uv.lock` and `.workshop-rendered`.
  - `fm workflow.update`: runs `cargo update` (filtering candidates by
    `[dependencies] exclude-newer` and `exclude-newer-allow`).
- **Unified `0.1.0` baseline, Cargo-style pre-1.0 bumps, and SemVer
  caret sibling bounds (Phase 1b, workspace-wide):**
  - Default `baseline()` in `_versions.py` and starter templates across
    Python, Conan, CMake, and Rust move from `0.0.0` to **`0.1.0`**.
  - Pre-`1.0` (`0.y.z`, `y >= 1`), `_versions.py:bump` bumps `0.y.(z+1)`
    for compatible `feat:` and `fix:` commits, and `0.(y+1).0` **only**
    for `!:` / `BREAKING CHANGE:` commits.
  - First-party `[[depends]]` sibling edges write native SemVer caret
    ranges in all three ecosystems:
    - `Cargo.toml`: `foo = { path = "../foo", version = "0.3.1" }`
    - `conanfile.py`: `requires("foo/[^0.3.1]")`
    - `pyproject.toml`: `"foo>=0.3.1,<0.4.0a0"` (pre-1.0) /
      `"foo>=1.2.3,<2.0.0a0"` (post-1.0)
  - When a package makes a breaking bump (`0.y -> 0.(y+1)` or `x ->
    x+1`), `workflow.release` automatically widens the wave to include
    its published workspace dependents with raised floors so
    latest-to-latest across all siblings is always solvable and consumer
    partial upgrades never resolve incompatible cross-major pairs.
- **Isolated `[release] prove` (`floor`, `latest`, `head`) on `.crate`
  archives.** During release builds, `rust` unpacks the built `.crate`
  into a scratch directory (patching in only co-released siblings'
  unpacked `.crate` trees):
  - `latest`: `cargo generate-lockfile` + `nextest` (+ `--doc`).
  - `floor`: **one combined floor build** per released crate pinning all
    direct `Cargo.toml` dependencies simultaneously via `cargo update -p
    <dep> --precise <lowest_non_yanked_matching_patch>` + `nextest` (+
    `--doc`), proving both sibling floors and third-party direct floors
    in one compile.

### Rust calling C and C++ through Conan

- **One shared consumer helper** (extracted from
  `packages/extensions/nanobind/` and shared by `nanobind` and `rust`
  when `conan` is listed): runs `conan install` with `PkgConfigDeps` (or
  `CMakeDeps` for `nanobind`), derives and validates Conan's `os`,
  `arch`, and Windows `compiler.runtime` against the `rust` receipt's
  target triple (refusing a CRT mismatch by name), puts generated `.pc`
  files on `PKG_CONFIG_PATH` with `pkgconf` from `toolroom.lock`, and
  supplies the C++ standard library (`libc++` / `libstdc++`) from the
  `cpp` receipt when linking static C++ libraries.
- Crate authors choose their own FFI bridge (`extern "C"`, `cxx`, or
  `bindgen` once Stage 4's `llvm` libclang record lands).

### C and C++ calling Rust, and Rust in Conan (no `cargo-c`)

- **Explicit C-ABI crates only:** a package listing `rust` and `conan`
  (scaffolded by `fm new.package.rust-c-library`) carries `Cargo.toml`,
  `cbindgen.toml`, `build.rs` (running `cbindgen` from
  `[build-dependencies]`, locked in `Cargo.lock`, to emit
  `include/<crate>.h`), and `conanfile.py` with `options = {"shared":
  [True, False]}` (`default_options = {"shared": False}`).
- **Direct `cargo rustc` Conan build:** Conan's `build()` invokes
  `cargo rustc --release --locked --lib --crate-type=staticlib` (when
  `shared=False`) or `--crate-type=cdylib` (when `shared=True`, setting
  Linux `SONAME`, macOS `@rpath` `install_name`, and packaging Windows
  `.dll` + `.dll.lib` import library), and `package_info()` populates
  `cpp_info.system_libs` and Apple frameworks dynamically from
  `rustc --print native-static-libs` (while Conan's own `CMakeDeps` and
  `PkgConfigDeps` generate consumer configs without `cargo-c`).
- **Dual-`staticlib` graph refusal:** because multiple Rust `staticlib`
  archives in one C/C++ link closure still collide on unmangled `libstd`
  runtime symbols (`__rdl_alloc`, `rust_eh_personality`,
  `rust-lang/rust#73632`), a pre-build graph check refuses any C/C++ or
  `nanobind` target linking two Rust `staticlib` Conan packages, naming
  both packages and both remedies (`shared=True` or a single C-ABI
  facade crate).
- **In-workspace and release parity:** C++ siblings resolve the crate at
  `HEAD` through `conanws.yml` and at release through
  `[[registries.conan]]` (including `store = "releases"` on GitHub).

### Python extensions in Rust (`maturin`)

- **Two-crate shape (`maturin-module` preset):** pure-Rust logic lives in
  a standard `rust-library` member (`publish = true` or `publish =
  false`, tested by `nextest`); the Python member holds `["python",
  "maturin"]` with a thin `publish = false` PyO3 `cdylib` binding crate
  (tested by `pytest`), `[tool.maturin]` placing the native module inside
  the PEP 420 namespace (`livery.<pkg>._native` with **zero**
  `livery/__init__.py`), and the single package version in
  `pyproject.toml`.
- **Workspace editable lifecycle & per-item `pytest` selection (matching
  `scikit-build-core`):**
  1. Answers `job-built-members` so `setup.sh` defers building `maturin`
     members until after `toolroom` supplies `rust`, and skips them when
     `WORKSHOP_SKIP_NATIVE_SYNC=1`.
  2. Renders `tool.uv.cache-keys` from the binding crate's transitive
     workspace Cargo closure **and** registers tree-side
     `phases.build.maturin-editable` (`auto-rebuild = true`) before
     `test.pytest` so editing `.rs` files in either the binding crate or
     core crate rebuilds automatically on `fm test` / `fm check` without
     manual `fm sync`.
  3. Sets `PYO3_PYTHON` to the workspace `.venv` interpreter across
     Cargo/Clippy commands.
  4. Answers `[for.pytest.queries] "python.test.extra-reads"` with
     `//`-prefixed `.rs`, `Cargo.toml`, and `Cargo.lock` closure inputs
     so `pytest` `ItemReadSet` selection (`[tests] selection = "on"`,
     tuned by `fm ci.balance`) invalidates affected Python tests
     whenever underlying Rust sources change.
- **Stubs (`_native.pyi` + `mypy.stubtest`, ruled 2026-12-17):**
  `src/<pkg>/_native.pyi` is a committed, author-owned source file (so
  `WORKSHOP_SKIP_NATIVE_SYNC=1`, IDEs, all four type checkers,
  `basedpyright --verifytypes`, `lint.docstrings`, and `lint.docrefs`
  keep full `Literal` / `@overload` / `Buffer` / generic expressiveness
  without `PyAny -> Any` degradation or `experimental-inspect` drift),
  and the gate runs `python -m mypy.stubtest` against the compiled
  extension so `_native.pyi` cannot drift from the Rust exports.
- **Release dependency split (ruled 2026-12-17):**
  - When a Rust dependency crate is **`publish = true`**: release wheel
    and sdist builds set workspace `path` aside (resolving co-released
    siblings from the wave's `.crate` and non-coreleased siblings from
    `[[registries.cargo]]`), and prove older floors with a single
    `one_host_wheel=True` `floor` build + `python.run_isolated_test`.
  - When a Rust dependency crate is **`publish = false`**: `maturin`
    packs the `path` crate into the `.tar.gz` sdist and builds wheels
    from `HEAD`, while `workflow.release` co-tags the `publish = false`
    sibling so tag receipts and `movement_check` cover its commits.
- **Wheels and ABI modes (`[wheels] abi`, ruled for `nanobind`,
  `scikit-build-core`, and `maturin`):**
  - Modes: `per-interpreter`, `stable`, and `mixed` (default).
  - Minimums: GIL `abi3` from `3.12` on `nanobind` and `3.8` on PyO3;
    free-threaded `abi3t` from `3.15` where supported (`3.14t` always
    gets its own per-interpreter wheel). `stable` below a flavour's
    minimum refuses naming `mixed`.
  - Every stable-ABI wheel runs `abi3audit` (from `toolroom.lock`) and
    is installed and tested across every matrix interpreter it claims;
    free-threaded tests assert `sys._is_gil_enabled() is False` after
    import (`#[pymodule(gil_used = false)]` / `NB_MOD_IMPL(...,
    nb::mod_gil_not_used())`).
  - On Linux, `cibuildwheel` mounts the host store's `rust` toolchain
    into `manylinux` containers (`musllinux` wheels build only when a
    matching `musl` target/toolchain is configured, skipped by default
    matching `nanobind._build`).

### Gate steps and API documentation

| Step | Extension | CI Scheduling | Command | Under `--fix` |
| --- | --- | --- | --- | --- |
| `format.rustfmt` | `rustfmt` | `platform-independent = true` (`static`), `tools = ["rust"]` | `cargo fmt --check` | `cargo fmt` |
| `lint.clippy` | `clippy` | per-leg, `tools = ["rust"]` | `cargo clippy --locked --all-targets -- -D warnings` | `cargo clippy --fix --locked --all-targets` |
| `build.cargo` | `rust` | per-leg, `tools = ["rust"]` | `cargo build --locked` | |
| `test.nextest` | `nextest` | per-leg, `tools = ["rust", "cargo_nextest"]` | `cargo nextest run --locked`, then `cargo test --doc --locked` (when `lib` target exists) | |
| `lint.rustdoc` | `rust` | per-leg, `tools = ["rust"]` | `RUSTDOCFLAGS="-D warnings" cargo doc --no-deps --locked` (with `missing_docs`) | |

- **API pages (Phase 6):** `docs` mounts `rustdoc`'s generated HTML tree
  under the package's site section, passing `--extend-css` /
  `--html-in-header` so typography, palette variables, and back-links
  bridge cleanly with the Zensical site.

### Multi-registry Cargo publishing in Tier-1 isolation

- **Declarative `[registries.cargo]` in `rust/extension.toml`:**
  `protocol = "cargo"`, `releases-fallback = false` (so unconfigured
  public repositories on GitHub fall through to `crates.io`, matching
  `python` -> PyPI), ecosystem default `https://index.crates.io/`
  (`publish = "https://crates.io"`), `oidc-audience = "crates.io"`, plus
  explicit `store = "releases"` support via `_release_store.py` (attaching
  verified `.crate` + `.cargo-publish.json` + `livery-release-manifest.json`
  assets to forge releases and restoring them into a local Cargo
  `local-registry` directory for `[release] prove`, `maturin` `path`-aside
  builds, and `repository = "owner/repo"` consumers — enabling
  forge-agnostic GitHub repositories such as `livery-examples/example-rust`
  to run full `publish = true` releases without touching `crates.io`).
- **Publishing to multiple Cargo registries simultaneously (`crates.io` +
  forge + custom registries such as Artifactory / Cloudsmith / Kellnr):**
  - `[[registries.cargo]]` is an ordered array-of-tables in
    `workshop.toml` (or `<org>/workshop-config`). A workspace can
    publish simultaneously to `crates.io` (`oidc = true`), an enterprise
    Artifactory sparse Cargo registry (`url =
    "https://artifactory.example.com/artifactory/api/cargo/<repo>/index/"`,
    `publish = "https://artifactory.example.com/artifactory/api/cargo/<repo>"`,
    `token-env = "ARTIFACTORY_CARGO_TOKEN"`), and/or the active forge's
    hosted Gitea/GitLab Cargo registry via **`store = "forge"`** (added
    to `_registries.py` alongside `store = "releases"` so dual
    `forge + crates.io` publishing needs zero hardcoded forge URLs; in a
    local lodge, `[enforced.registries] source = "forge"` still
    redirects all entries safely to the lodge's local Gitea Cargo
    registry).
  - **Cargo `"registry"` metadata rule across dual vs. private-only
    targets:** `crates.io` rejects any `.crate` upload whose dependency
    entries specify a non-`crates.io` `"registry"` URL. When
    `[[registries.cargo]]` includes `crates.io` alongside secondary
    targets (Artifactory or forge), `cargo package --locked` packages
    once with default-registry sibling metadata (`"registry": null`),
    and Tier-1 `publish` uploads that identical SHA-256-verified `.crate`
    to every writable target (compatible with Artifactory virtual/mirror
    Cargo repos and `[source.crates-io] replace-with`). When
    `[[registries.cargo]]` targets *only* private registries (no
    `crates.io`), `.cargo/config.toml` renders the named
    `[registries.*]` index so private sibling crates resolve directly
    without touching `crates.io`.
- **Tier-1 `python3 -I` isolated upload & sparse-index probing:**
  - Unprivileged `release.build` runs `cargo package --locked`, writing
    `<pkg>/dist/<name>-<ver>.crate` and `<name>-<ver>.cargo-publish.json`
    into `.release-dists.json` with SHA-256 digests.
  - Privileged Tier-1 `release.publish` (`_publish_entry.py` /
    `_publish.py`, generalised from hardcoded `_PYTHON_REGISTRY` to
    ecosystem-keyed prebuilt uploaders) verifies `.release-dists.json`
    digests, performs `POST
    https://crates.io/api/v1/trusted_publishing/tokens` OIDC token
    exchange when `oidc = true`, uploads via pure-stdlib HTTPS
    `PUT <publish_url>/api/v1/crates/new` (`<u32_le json_len><json><u32_le
    crate_len><.crate bytes>`), and polls every target's HTTP sparse
    index (`<index_url>/<prefix>/<lower_name>`) via `CompositeRegistry`
    before cutting the git receipt tag.
  - **`crates.io` `0.1.0` OIDC bootstrap:** because `crates.io` RFC 3691
    requires a crate to exist before a Trusted Publisher can be linked,
    when `oidc = true` targets `crates.io` and the pre-wave sparse-index
    probe finds `versions(name) == ()`, `publish` falls back to
    `CARGO_REGISTRY_TOKEN` if supplied in the `publish` environment for
    that initial `0.1.0` upload, and otherwise refuses **before** any
    wave upload — naming the uncreated crate(s) and teaching the
    one-time token bootstrap step.

### What it does not cover (and post-v1 future polish)

- **Targets beyond the six hosts in v1 phases** (`no_std`, mobile,
  embedded), except that Phase 2's multi-archive `toolroom` sysroot
  schema is explicitly built so **WebAssembly targets
  (`wasm32-wasip2`, `wasm32-wasip1`, `wasm32-unknown-unknown`)** drop in
  as pure-data `rust-std-<wasm-target>` component overlays in the near
  term as a first-class citizen for `livery-fabric`.
- **Post-v1 documentation polish (`mkdocstrings-rust` + Zensical
  upstream):** build a standalone pure-Rust `syn` AST API collector
  crate wrapped in a thin PyO3 `abi3` package (`mkdocstrings-rust`,
  exposing `mkdocstrings_handlers.rust` with Material templates and
  Sphinx `objects.inv` output). This plugs directly into Zensical's
  existing `[project.plugins.mkdocstrings.handlers.rust]` seam today
  (`zensical/compat/mkdocstrings.py` + `autorefs` + our `lint.docrefs`)
  for 100% consistent Zensical API pages on stable Rust without nightly
  `rustdoc` JSON (while `lint.rustdoc` continues running `rustc` link
  and doctest checks). Pair with an upstream ~20-line PR to
  `zensical/config.py:_list_sources` so `zensical serve` watches `.rs`
  paths for live reload, and offer the pure-Rust `syn` collector crate
  upstream as Zensical migrates `compat/mkdocstrings.py` to native Rust
  collectors.
- **`build.rs` runtime sandboxing and `sccache`:** cross-machine build
  artifact caching is covered in Workshop Stage 6 via `livery-fabric`
  over `livery-strongroom`.

## Phases

Each phase lands gate-green (`floor = 100` on every new extension) and
mergeable alone. Refusals and edge cases are written and tested before
happy paths. Update only the target phase's own section per PR so
concurrent phase PRs do not conflict.

---

### Phase 1: counted ranges in the coverage line format

Status: landed (`#1583`)
Depends on: none

Completed on 2026-10-13 in format v2 and carried into format v3
(`packages/extensions/coverage/src/livery/extensions/coverage/_format.py`,
`packages/extensions/cmake/src/livery/extensions/cmake/_readings.py`).

---

### Phase 1b: unified `0.1.0` baseline, Cargo-style pre-1.0 bumps, and SemVer caret sibling bounds

Status: landed
Depends on: none

**Deliverables:**
- `packages/workshop/src/livery/workshop/_versions.py`, `contract.toml`,
  and starter templates (`workshop-extension`, `python`, `conan`,
  `cmake`): change default `baseline()` and template initial versions
  from `0.0.0` to `0.1.0`; update pre-`1.0` `bump()` so `0.y.z` (`y >=
  1`) bumps `0.y.(z+1)` on compatible `feat:` / `fix:` commits and
  `0.(y+1).0` only on `!:` / `BREAKING CHANGE:` commits.
- `packages/workshop/src/livery/workshop/_packages.py` (`graph_problems`),
  `packages/extensions/python/` (`_backend.py`), and
  `packages/extensions/conan/` (`_package.py`): write SemVer caret
  bounds on first-party `[[depends]]` sibling edges
  (`"pkg>=0.3.1,<0.4.0a0"` / `"pkg>=1.2.3,<2.0.0a0"` in
  `pyproject.toml`, `requires("pkg/[^0.3.1]")` in `conanfile.py`),
  validate SemVer caret bounds alongside floors in `layering.graph`, and
  align `livery`'s own workspace `[[depends]]` floors and
  `pyproject.toml` sibling constraints to current released `0.y` series
  ceilings.
- `packages/extensions/workflow/` (`_release_driver.py`): automatically
  widen a release wave to co-release published workspace dependents (and
  raise their sibling bounds) whenever a released package crosses a
  breaking SemVer ceiling.

**Acceptance:**
- [x] `fm test packages/workshop packages/extensions/python packages/extensions/conan packages/extensions/workflow` exits 0, with refusal/edge-case tests first (unbounded or stale ceiling on a sibling edge refused by `layering.graph`; partial breaking release automatically widens dependents).
- [x] `fm layering.graph`, `fm drift.check`, and `fm check` exit 0 across `livery`.

**Audit (2026-12-21):**
- Refusal and edge-case tests proved first in `test_workshop_versions.py`, `test_workshop_layering.py`, `test_python_layering.py`, `test_conan_kind.py`, and `test_workflow_release_driver.py` (`test_all_unreleased_and_keep_going_cli_validation` proving automatic wave widening and raised `publish = false` sibling bounds on breaking `0.2.0 -> 0.3.0` bump).
- `fm -C=.claude/worktrees/rust-p1b layering.graph` -> `ok layering.graph (1.0s)`.
- `fm -C=.claude/worktrees/rust-p1b drift.check` -> `ok drift.check (41s)`.
- `fm -C=.claude/worktrees/rust-p1b check` -> `ok check (3m06s)` (all 45 packages gate-green).

---

### Phase 2: Toolroom multi-archive overlays, sealed views, and `[toolchain.rust]`

Status: landed
Depends on: none

**Deliverables:**
- `packages/strongroom/` (`_views.py`) and `packages/toolroom-env/`
  (`spec/record.md`, `spec/vectors/record.json`, `_record.py`,
  `_engine.py`):
  - Seal `writable=False` view directories to `0o555` (restoring `0o700`
    in `drop_view` before `rmdir`) and assert zero stray files in
    `tool_dir` during registry surface ingestion.
  - Add declarative multi-archive `components` overlays (ordered
    `{url, sha256, root}` directory-merged into one tree) and
    `executables` (internal binaries preserving `+x` without linking
    into `.toolenv/bin/`).
- `packages/toolroom-registry/records/`: add verified 6-host records for
  `rust` (overlaying `rustc`, `rust-std-<host>`, `cargo`, `rustfmt`,
  `clippy` from `channel-rust-<ver>.toml`, structured so extra
  `rust-std-wasm32-*` targets overlay cleanly), `llvm_tools`
  (`llvm-cov`, `llvm-profdata`, plus internal `executables`),
  `cargo_nextest` (`download`), `pkgconf` (`pypi`), and `abi3audit`
  (`pypi`).
- `packages/workshop/` and `packages/extensions/rust/`: `[toolchain.rust]`
  receipt under `.workshop/receipts/toolchain/`, `[env.CARGO_HOME]` +
  `[ci.cache]` placement, linker discovery via `cpp`, and refusal of
  `rust-toolchain.toml` / `rust-toolchain`.

**Acceptance:**
- [x] `fm test packages/strongroom packages/toolroom-env packages/toolroom-registry` exits 0, testing first: a tool writing a stray file into its `writable=False` view fails with `PermissionError`; an undeclared helper loses `+x` while a declared `executables` helper keeps `+x` and stays absent from `.toolenv/bin/`; a `rust-toolchain.toml` in a workspace refuses by name.
- [x] `fm sync` on a fresh workspace declaring `extensions = ["rust"]` materialises `rust` from `toolroom.lock` and `rustc -vV` prints the pinned stable version.
- [x] `fm check` exits 0 with 100% coverage maintained across touched packages.

**Audit (2026-12-21):**
- Sealed `writable=False` view directories to `0o555` in `packages/strongroom/src/livery/strongroom/_views.py` (restoring `0o700` inside `drop_view`), added `writable` support in `spec/conformance/views.json`, added stray-file assertions in `packages/toolroom-registry/src/livery/toolroom/registry/_tasks.py`, and implemented multi-archive `components` overlays + internal `executables` across `packages/toolroom-env` (`spec/record.md`, `spec/vectors/record.json`, `_record.py`, `_engine.py`) and `packages/toolroom-registry` (`_ingest.py`, `_convert.py`, `records/record.schema.json`).
- Added 6-host ledger-synced records for `rust` (`1.100.1`), `llvm_tools` (`1.100.1`), `cargo_nextest` (`0.9.154`), `pkgconf` (`3.0.7.post0`), and `abi3audit` (`0.0.26`), added shared `[contract.root.toolchain]` in `packages/workshop`, shared `toolchain_env` / `vswhere_path` in `packages/extensions/cpp`, and scaffolded `packages/extensions/rust` (`livery-extensions-rust` `0.1.0`, 100.0% line + branch coverage).
- Live fresh-workspace `fm toolroom.lock` + `fm sync` materialised `rust` `1.100.1` (`sha256:0739c175a9cf...`) into `.toolenv/` and wrote `.workshop/receipts/toolchain/rust.json` (`rustc` `1.100.1`, `commit-hash` `20ddd01716a87c0fcf06ae4752d85a4abc15bcdf`, LLVM `23.1.5`); `fm -C=.claude/worktrees/rust-p2 check` exited 0.

---

### Phase 3: neutral lockfile seam and the Cargo workspace (`livery-extensions-rust`)

Status: landed
Depends on: Phase 1b, Phase 2

**Deliverables:**
- `packages/workshop/` (`_queries.py`, `_sync.py`,
  `_root_attribution.py`, `_rebase.py`, `_sparse.py`): neutral
  extension-answered lockfile queries for lock generation, `--locked`
  freshness checking, per-member closure attribution, `fm rebase` /
  `queue` conflict auto-regeneration, and sparse-checkout cone handling
  (zero `Cargo.lock` strings in `packages/workshop/src/`).
- `packages/extensions/rust/`:
  - Rendered root `Cargo.toml` across `[workspace] package-roots` and
    `.cargo/config.toml`, both preserving `# -- workshop: region ...`
    blocks.
  - `Cargo.lock` generation, `--locked` check (`cargo metadata
    --locked`), closure attribution, `[dependencies] exclude-newer` /
    `exclude-newer-allow` cascade in `fm workflow.update`, `Cargo.toml`
    caret sibling `RequirementWriter` and `layering.graph` reader, and
    `rust-library` / `rust-binary` presets (`version = "0.1.0"`).

**Acceptance:**
- [x] `fm test packages/workshop/tests/test_workshop_vocabulary.py packages/extensions/rust` exits 0, testing first: stale `Cargo.lock` refuses at `fm sync --locked` and `fm submit`; path dependency without `[[depends]]` refuses; upward Cargo edge refuses; `Cargo.lock` conflict auto-heals under `fm rebase`.
- [x] `test_a_cargo_lock_change_affects_only_members_whose_closure_moved` passes.
- [x] `fm check` and `fm drift.check` exit 0.

**Audit (2026-12-21):**
- Added neutral `WORKSPACE_LOCKS` (`WorkspaceLock`) seam across `packages/workshop` (`contract.toml`, `_queries.py`, `_sync.py`, `_graph.py`, `_steps.py`, `_packages.py`, `_rebase.py`, `_sparse.py`, `_shipped_files.py`) and `packages/extensions/workflow` (`_update_driver.py`) with zero Rust/Cargo vocabulary in `packages/workshop/src/` (`test_workshop_vocabulary.py` passed with zero new `ALLOWANCE` entries).
- Implemented root `Cargo.toml` and `.cargo/config.toml` region-preserving rendering, sparse cone projection, `Cargo.lock` generation / `--locked` freshness checking / per-member closure attribution / `[dependencies] exclude-newer` cooldown cascade, `Cargo.toml` sibling `RequirementWriter`s and `layering.graph` native dependency reader, `run.rust`, and `rust-library` / `rust-binary` `0.1.0` presets in `packages/extensions/rust` (100.0% line + branch coverage).
- `fm -C=.claude/worktrees/feat-rust-p3-cargo-workspace test packages/workshop/tests/test_workshop_vocabulary.py packages/extensions/rust` -> `ok test (16s)` (refusal tests proved first, including `test_stale_or_missing_cargo_lock_refuses_at_sync_locked_and_submit`, `test_path_dependency_without_depends_and_upward_cargo_edge_refuse`, `test_rendered_cargo_files_preserve_regions_and_cargo_lock_auto_heals_on_rebase`, and `test_a_cargo_lock_change_affects_only_members_whose_closure_moved`).
- `fm -C=.claude/worktrees/feat-rust-p3-cargo-workspace drift.check` and `fm -C=.claude/worktrees/feat-rust-p3-cargo-workspace check` exited 0.

---

### Phase 4: the gate's steps (`rustfmt`, `clippy`, `nextest`, `build.cargo`, `lint.rustdoc`)

Status: landed
Depends on: Phase 3

**Deliverables:**
- `packages/extensions/rustfmt/` (`format.rustfmt` with
  `platform-independent = true` and `tools = ["rust"]`, `rustfmt.toml`
  with preserved region), `packages/extensions/clippy/` (`lint.clippy`
  with `tools = ["rust"]`, `clippy.toml` with preserved region),
  `packages/extensions/nextest/` (`test.nextest` with `tools = ["rust",
  "cargo_nextest"]` running `cargo nextest run --locked` with
  `--partition` shard support and JUnit timing emission + `cargo test
  --doc --locked` on crates with a `lib` target), and `build.cargo` +
  `lint.rustdoc` in `packages/extensions/rust/`.

**Acceptance:**
- [x] `fm test packages/extensions/rust packages/extensions/rustfmt packages/extensions/clippy packages/extensions/nextest` exits 0, testing first: unformatted `.rs` fails `format.rustfmt` and `--fix` rewrites it; Clippy warning fails `lint.clippy`; failing doctest fails `test.nextest`; binary-only crate skips `--doc` cleanly; broken intra-doc link or missing public rustdoc fails `lint.rustdoc`.
- [x] `fm check` on a multi-crate test workspace runs all five steps green, and `plan.json` schedules `format.rustfmt` in `static` with dynamic `sync_tools` excluding `rust`/`cargo_nextest` on pure-Python legs.

**Audit (2026-12-21):**
- Implemented `[phases.build.cargo]` and `[phases.lint.rustdoc]` in `packages/extensions/rust` (`_steps.py`, `extension.toml`) and exported `resolve_rust_tool`, `has_lib_target`, and `crate_names_of` in `livery.extensions.rust` (`__init__.py`).
- Added PEP 420 step-only extensions `packages/extensions/rustfmt` (`livery-extensions-rustfmt` `0.1.0`), `packages/extensions/clippy` (`livery-extensions-clippy` `0.1.0`), and `packages/extensions/nextest` (`livery-extensions-nextest` `0.1.0`) with region-preserving `rustfmt.toml`, `clippy.toml`, and `.config/nextest.toml` renderers, JUnit XML timings (`.workshop/nextest/timings.json` + `ci.fold` over `nextest-timings.json`), and library-target doctests (`has_lib_target`), plus updated `packages/extensions/docs/tests/test_docs_workspace_invariants.py` and `packages/workshop/tests/test_workshop_composition.py`.
- `fm -C=.claude/worktrees/feat-rust-p4-gate-steps test.pytest packages/extensions/rust packages/extensions/rustfmt packages/extensions/clippy packages/extensions/nextest -- -rs` exited 0 with live `rust` `1.100.1` + `cargo_nextest` `0.9.154` execution (0 skipped) and 100.0% line + branch coverage across all four packages (`clippy`, `nextest`, `rust`, `rustfmt`), covering all conformance `CLAUSES`, `format.rustfmt` failure + `--fix`, `lint.clippy` warning refusal, `test.nextest` doctest failure, binary-only skipping `--doc`, `lint.rustdoc` broken intra-doc link / `missing_docs` refusal, multi-crate `walk`, and `plan_ci` `plan.json`/`static`/`sync_tools` subsetting.
- `fm -C=.claude/worktrees/feat-rust-p4-gate-steps check` exited 0 (`ok check (46s)`).

---

### Phase 5: shared LLVM reducer in `coverage` and Rust coverage

Status: landed
Depends on: Phase 4

**Deliverables:**
- `packages/extensions/coverage/` and `packages/extensions/cmake/`: move
  `Reading`, `from_llvm_json`, and `demangle` from
  `livery.extensions.cmake._readings` into `livery.extensions.coverage`
  (keeping `cmake` green against it with zero `rust -> cmake`
  dependency).
- `packages/extensions/nextest/` and `packages/extensions/rust/`:
  `[for.coverage]` instrumentation (`-C instrument-coverage`,
  `[for.coverage.toolroom] requires = ["llvm_tools"]`), LLVM version
  mismatch check, generic instantiation merging, per-integration-binary
  contexts, and benchmarked per-test vs. per-binary unit-test export.

**Acceptance:**
- [x] `fm test packages/extensions/coverage packages/extensions/cmake packages/extensions/nextest packages/extensions/rust` exits 0, testing first: `.profraw` from a mismatched LLVM version refuses naming both; `#[coverage(off)]` function is unmapped rather than counted; two instantiations of a generic function merge cleanly; each `tests/*.rs` integration binary records its own context.
- [x] `fm layering.graph` confirms `livery-extensions-rust` and `livery-extensions-nextest` do not depend on `livery-extensions-cmake`.
- [x] `fm check` judges a Rust package's coverage floor and renders column `ranges` on its coverage HTML page.

**Audit (2026-12-21):**
- Moved native reading and LLVM JSON reduction primitives (`Reading`, `from_llvm_json`, `from_gcov_json`, `from_cobertura`, `demangle`, `line_counts`, `relativise`, `within`, `write_part`, `remove_parts`, `PARTS`, `FORMAT`, `MEASURERS`, `THROW`, `CODE_REGION`, `EXPANSION_REGION`, `SKIPPED_REGION`) from `livery.extensions.cmake._readings` into `livery.extensions.coverage._readings` with lazy public exports on `livery.extensions.coverage` (`__init__.py`), pure-Python Rust legacy (`_ZN...E`) and v0 (`_R...`) demangling (`demangle_rust_symbol`, stripping `::h<16-hex>`), `Reading.add_context` / `reached` context encoding, generic instantiation count/range merging, and unmapped-region preservation. Updated `packages/extensions/cmake` (`workshop.toml`, `pyproject.toml`, `_readings.py`, `_build.py`) to depend at runtime on `livery-extensions-coverage>=0.6.0` and re-export/delegate without altering `cmake` behavior, and updated `packages/extensions/mkdocstrings/tests/test_mkdocstrings_workspace_invariants.py` for `packages/extensions/coverage/src`.
- Extended `packages/extensions/coverage` (`_parts.py`, `_floors.py`, `_leg.py`) with `is_rust_package`, `.rs` unreached source scanning, and Cargo crate suite discovery.
- Wired `[for.coverage]` and `[for.coverage.toolroom] requires = ["llvm_tools"]` in `packages/extensions/nextest` (`extension.toml`), shared `-C instrument-coverage` `RUSTFLAGS` between `build.cargo` (`packages/extensions/rust/_steps.py`) and `test.nextest` (`packages/extensions/nextest/_steps.py`), Rust/LLVM version & `llvm-profdata merge` mismatch refusals naming both `rust` and `llvm_tools`, `O(1)` per-binary `.profraw` merging + `llvm-cov export -format=text`, per-`tests/*.rs` integration binary contexts (`tests/<name>`), and stable-Rust `RUSTDOCFLAGS="-C instrument-coverage"` doctests with zero `-Z` flags. In `rustc 1.100.1`, `#[coverage(off)]` remains gated by `#![feature(coverage_attribute)]` (`E0658`), so production code stays pure stable Rust while unit tests and `test_live_rust_coverage_off_attribute_unmapped` (scoped to `#![feature(coverage_attribute)]` + `RUSTC_BOOTSTRAP=1` in the test fixture) verify unmapped `#[coverage(off)]` lines against live `rustc 1.100.1` + `llvm_tools 1.100.1`.
- `fm -C=.claude/worktrees/feat-rust-p5-coverage layering.graph` exited 0 confirming `livery-extensions-rust` and `livery-extensions-nextest` have zero dependency on `livery-extensions-cmake`.
- `fm -C=.claude/worktrees/feat-rust-p5-coverage test.pytest packages/extensions/nextest -- -rs` (with live `rust 1.100.1`, `cargo_nextest 0.9.154`, and `llvm_tools 1.100.1`) exited 0 with 100.0% coverage on `nextest`; `fm -C=.claude/worktrees/feat-rust-p5-coverage test packages/extensions/coverage packages/extensions/cmake packages/extensions/nextest packages/extensions/rust` exited 0 with 100.0% coverage on `cmake`, `nextest`, `rust`, and 99.8% (0 uncovered items on changed lines) on `coverage`.

---

### Phase 6: Rust API pages in `docs`

Status: landed
Depends on: Phase 4

**Deliverables:**
- `packages/extensions/rust/` (`[for.docs]`): mount `cargo doc --no-deps
  --locked` HTML output into the package's docs site section with a
  Zensical-matched `--extend-css` / `--html-in-header` theme bridge and
  `nav.api.toml` entry (honouring `[docs] api = false`).

**Acceptance:**
- [x] `fm test packages/extensions/rust packages/extensions/docs` exits 0; `fm docs.build` on a workspace with a `rust-library` package renders its themed `rustdoc` API tree linked from the package's navigation, and `[docs] api = false` omits it.
- [x] `fm check` exits 0.

**Audit (2026-12-21):**
- Implemented `[for.docs.phases.docs.rustdoc]` (`tools = ["rust"]`, `platform-independent = true`) and `[for.docs.queries] "docs.package-digests"` in `packages/extensions/rust` (`_docs.py`, `extension.toml`) to run `cargo doc --no-deps --locked --target-dir .workshop/.cache/rustdoc/target` with Zensical/Livery Paper & Slate `--extend-css` (`zensical-bridge.css`) and `--html-in-header` (`zensical-header.html` theme sync + breadcrumb bar), mounting per-package `rustdoc` HTML trees into `docs/_generated/api/`, emitting `docs/_generated/api/index.md` and `docs/_generated/nav.api.toml`, and omitting opted-out `[docs] api = false` packages.
- Added language-agnostic `docs.package-digests` query (`extension.toml`, `_config.py`, `_digest.py`) in `packages/extensions/docs` so `docs_input_digest` invalidates deterministically when non-Markdown package API sources change while preserving `test_the_docs_extension_names_no_language`.
- `fm -C=.claude/worktrees/feat-rust-p6-docs test.pytest packages/extensions/rust packages/extensions/docs -- -rs` exited 0 with 100.0% line + branch coverage on both `packages/extensions/rust` and `packages/extensions/docs`, covering conformance `CLAUSES`, `[docs] api = false` omission, `cargo doc` refusal, `static_tool_subset` inclusion of `rust`, `docs.package-digests`, and a live `rust` `1.100.1` + strict `zensical` `docs.build` (full site + single-package preview).
- `fm -C=.claude/worktrees/feat-rust-p6-docs check` exited 0.

---

### Phase 7: Rust calls C and C++ through Conan

Status: landed
Depends on: Phase 4

**Deliverables:**
- Shared Conan consumer helper (extracted so `nanobind` and `rust` call
  one implementation), `PkgConfigDeps` + `pkgconf` (`[for.conan.toolroom]
  requires = ["pkgconf"]`), Conan profile derived and validated against
  the `rust` receipt's target triple and Windows CRT, and C++ standard
  library linkage from the `cpp` receipt.

**Acceptance:**
- [x] `fm test packages/extensions/conan packages/extensions/nanobind packages/extensions/rust` exits 0, testing first: Conan profile / CRT mismatch against the Rust target refuses by name; missing `.pc` file refuses naming the requirement.
- [x] Workspace test proves a `rust-library` crate calls a `cpp-package` function through Conan and `nanobind` builds unchanged through the shared helper; `fm check` exits 0.

**Audit (2026-12-21):**
- Extracted shared Conan tool/home/version/workspace/consumer install logic into `packages/extensions/conan/src/livery/extensions/conan/_consumer.py` (lazily exported from `livery.extensions.conan` `__init__.py`), migrated `packages/extensions/nanobind/src/livery/extensions/nanobind/_container.py` onto it while preserving existing helper names and behavior, extended `conan.declare_requirement` (`_package.py`) to scaffold/update consumer `conanfile.py` recipes (`_new_consumer_recipe`), and added `packages/extensions/conan` (`>=0.3.0`) to `packages/extensions/rust` (`workshop.toml`, `pyproject.toml`, `uv.lock`).
- Implemented Conan `os` / `arch` / Windows `compiler` + `compiler.runtime` derivation and validation against Rust target triples and CRT mode (`derive_conan_settings`, `rust_crt_mode`, `validate_rust_profile`) plus generated `.pc` completeness verification (`verify_pkgconfig_outputs`) refusing mismatches and missing `.pc` requirements by name.
- Added `[for.conan]` and `[for.conan.toolroom] requires = ["pkgconf"]` to `packages/extensions/rust/src/livery/extensions/rust/extension.toml`, exported `cxx_stdlib` from `livery.extensions.cpp`, and implemented `packages/extensions/rust/src/livery/extensions/rust/_conan.py` + `rust_env` to resolve `pkgconf` from `toolroom.lock` (`PKG_CONFIG`), install `PkgConfigDeps` consumers into `.workshop/.cache/conan/pkgconf/packages/<member>/`, augment `.pc` `Libs:` with `-l<stdlib>` (`-lc++` / `-lstdc++`, omitted on Windows MSVC), expose `PKG_CONFIG_PATH` and `WORKSHOP_CXX_STDLIB`, and split `rust_toolchain_env` (for `rustfmt`, lock queries, and receipt creation) from `rust_env` (for `build.cargo`, `lint.rustdoc`, `run.rust`, `nextest`, and `clippy`).
- `fm -C=.claude/worktrees/feat-rust-p7-conan-consume test.pytest packages/extensions/conan packages/extensions/nanobind packages/extensions/cpp packages/extensions/rust -- -rs` exited 0 (`conan` 100.0%, `cpp` 100.0%, `nanobind` 100.0%, `rust` `_conan.py` 100.0%), proving Conan OS/arch/CRT mismatch refusals, missing `.pc` refusals, `nanobind` consumer builds, and live end-to-end `test_live_rust_library_calls_cpp_package_stdlib_function_via_conan` (`rust-library` calling a `std::string`-backed `cpp-package` function via Conan + `pkgconf`).

---

### Phase 8: C and C++ call Rust through Conan (no `cargo-c`)

Status: landed
Depends on: Phase 7

**Deliverables:**
- `packages/extensions/rust/` (`[for.conan]`) and `rust-c-library`
  preset: `[build-dependencies]` `cbindgen` in `build.rs` emitting
  `include/<crate>.h`, Conan `build()` driving `cargo rustc --release
  --locked --lib --crate-type=staticlib|cdylib` (Linux `SONAME`, macOS
  `@rpath`, Windows `.dll` + `.dll.lib`), `package_info()` populated
  from `rustc --print native-static-libs`, `conanws.yml` workspace
  participation, `[[registries.conan]]` publishing, and the pre-build
  graph refusal when two Rust `staticlib` packages enter one C/C++ or
  `nanobind` binary closure.

**Acceptance:**
- [x] `fm test packages/extensions/rust packages/extensions/conan` exits 0, testing first: a C++ or `nanobind` target linking two Rust `staticlib` Conan packages refuses by name before compilation and teaches `shared=True` and facade-crate remedies.
- [x] Workspace test proves a `cpp-package` calls a `rust-c-library` `extern "C"` function (returning an error code without unwinding across FFI) both statically (`shared=False`) and dynamically (`shared=True`); `fm check` exits 0.

**Audit (2026-12-24):**
- Added `[presets.rust-c-library]` (`extensions = ["rust", "conan"]`) in `packages/extensions/rust/src/livery/extensions/rust/extension.toml` and preset templates under `packages/extensions/rust/src/livery/extensions/rust/content/presets/rust-c-library/` (`Cargo.toml.jinja` with `publish = false` so the package releases solely to Conan, `cbindgen.toml.jinja`, `build.rs`, `src/lib.rs.jinja` with `#[unsafe(no_mangle)] pub unsafe extern "C" fn ... -> i32`, `std::panic::catch_unwind`, and `#[cfg(test)] mod tests;`, `src/tests.rs.jinja`, `conanfile.py.jinja`, `README.md.jinja`, `LICENSE.jinja`, `.gitignore`), plus `packages/workshop/tests/test_workshop_package_templates.py` coverage.
- Implemented direct `cargo rustc --release --locked --lib --crate-type=staticlib|cdylib` Conan packaging in `rust-c-library/conanfile.py.jinja` (Linux `SONAME`, macOS `@rpath` `install_name`, Windows `.dll` + `.dll.lib`, `configure()` removing `compiler.libcxx` / `compiler.cppstd`, `package_info()` loading persisted `native-static-libs.json` or querying `rustc --print native-static-libs`), dropped `conan.stamp-writers` so `_lifecycle.stamp()` unions `stamp.conan` and `stamp.rust` directly (using `main`'s Phase 11 `rust._manifest.stamp`), added `CMakeDeps` alongside `CMakeToolchain` in `cpp-package/conanfile.py.jinja`, and injected `rust_build_env` into `conan` builds (`_consumer.py`, `_package.py`) and `CMakeDeps`/`CMakeToolchain` + runtime `*_BIN_DIRS_*` handling into `cmake/_build.py`.
- Implemented pre-build dual-`staticlib` graph refusal (`check_rust_staticlib_closure` in `packages/extensions/conan/src/livery/extensions/conan/_consumer.py`), wired into `conan.install_consumer`, `conan._package.build`, `cmake._build.configure`, and `nanobind._build.build_wheels`, refusing before compilation with both colliding Rust package names, `rust-lang/rust#73632`, and both `shared=True` and single C-ABI facade crate remedies.
- Also fixed `packages/workshop/tests/test_workshop_footprint.py::test_affected_recorded_items_and_dependency_surface_interface` to construct `git.StateStore(store_root, in_ci=True)` so `livery-workshop` isolated wheel proof passes outside CI runner env vars.
- `fm -C=.claude/worktrees/feat-rust-p8-rust-c-library test packages/extensions/conan packages/extensions/rust packages/extensions/cmake packages/workshop/tests/test_workshop_package_templates.py` exited 0 (`cmake` 100.0%, `conan` 99.7%, `rust` 99.7%), `test_workshop_footprint.py` passed uncached with `-o addopts=`, and `check --role=static` exited 0 across all 373 units.

---

### Phase 9: wheel ABI modes (`mixed` default), `abi3audit`, and `stubtest` for `nanobind`

Status: landed
Depends on: Phase 2 (`abi3audit` record)

**Deliverables:**
- `[wheels] abi` (`per-interpreter`, `stable`, `mixed` default) shared
  contract for native Python wheel builders, wired into
  `packages/extensions/nanobind/` (and `scikit-build-core` where
  applicable): floor validation per flavour (`abi3` >= 3.12 for
  `nanobind`, `abi3t` >= 3.15 where supported, `3.14t` per-interpreter),
  `abi3audit` from `toolroom.lock`, multi-interpreter test fan-out for
  every interpreter a stable wheel claims, free-threaded
  `sys._is_gil_enabled() is False` import check, and `python -m
  mypy.stubtest` verification of `_native.pyi`.

**Acceptance:**
- [x] `fm test packages/extensions/nanobind` exits 0, testing first: `stable` with `requires-python` below the flavour minimum refuses naming `mixed`; a stable-ABI wheel referencing a non-limited symbol fails `abi3audit`; a free-threaded import that re-enables the GIL fails; a `_native.pyi` signature mismatch fails `stubtest`.
- [x] `fm workflow.release --local` builds a `nanobind-module` fixture in all three ABI modes and runs the stable wheel's tests across every claimed matrix interpreter; `fm check` exits 0.

**Audit (2026-12-21):**
- Added shared `[contract.package.wheels]` / `[contract.package.wheels.abi]` (`per-interpreter`, `stable`, `mixed` default) and `packages/extensions/python/src/livery/extensions/python/_wheels.py` (`declared_wheel_abi`, `plan_wheel_passes`, `run_wheel_passes`, `audit_stable_wheels`, `match_wheel_interpreters`, `stubtest_modules`, `verify_free_threaded_import`, `verify_native_stubs`), refusing `[wheels]` on pure-Python packages in `python._backend.build` and fanning out `python._backend.run_isolated_test` over matched matrix interpreters with free-threaded `sys._is_gil_enabled() is False` and `mypy.stubtest` verification.
- Wired `abi3audit` into `[toolroom] requires`, `plan_wheel_passes` (`abi3_min=(3, 12)` for `nanobind` and `(3, 8)` for `scikit-build-core`), `audit_stable_wheels`, `[contract.package.nanobind.wheel-builder]` (`cibuildwheel` / `host`), `CMakeLists.txt.jinja` (`OPTIONAL_COMPONENTS Development.SABIModule`, `LIVERY_STABLE_ABI`, `FREE_THREADED`), `mypy>=1.14` in `nanobind` `python.dev-group`, and `[phases.typecheck.stubtest]` (`nanobind._stubtest:stubtest`).
- Refusal and live acceptance suites in `test_wheels.py` and `test_nanobind_abi.py` prove: `stable` below floor or with `3.14t` refuses naming `mixed`, real non-limited `PyRun_SimpleString` `cp312-abi3` fails `abi3audit --strict`, real `3.14t` import without `Py_MOD_GIL_NOT_USED` fails GIL check, mismatched `_native.pyi` fails `mypy.stubtest`, and `local_release` on `nanobind-module` builds and validates `per-interpreter`, `stable` (`3.12`/`3.13`/`3.14`), and `mixed` (`3.12`/`3.13`/`3.14` + `3.14t`) with 100.0% changed-line coverage across `python`, `nanobind`, and `scikit-build-core`.

---

### Phase 10: Python extensions in Rust (`livery-extensions-maturin`)

Status: landed
Depends on: Phase 5, Phase 9

**Deliverables:**
- `packages/extensions/maturin/`:
  - `maturin-module` preset (two-crate split, PEP 420 namespace
    placement with zero `livery/__init__.py`, single version in
    `pyproject.toml`, committed `src/<pkg>/_native.pyi`).
  - `job-built-members` (`WORKSHOP_SKIP_NATIVE_SYNC=1`), rendered
    `tool.uv.cache-keys` from the Cargo path closure, tree-side
    `phases.build.maturin-editable` auto-rebuild, `PYO3_PYTHON`,
    `[for.pytest.queries] "python.test.extra-reads"`, and `mypy.stubtest`
    gate verification.
  - Release wheel and sdist builds under `cibuildwheel` (mounting the
    store's `rust` toolchain on Linux `manylinux`) across all three
    `[wheels] abi` modes (`mixed` default), `publish = true` sibling
    `path`-aside + `one_host_wheel=True` floor proof vs. `publish =
    false` bundled sdist + co-tagging, free-threaded `gil_used = false`
    test, and `[for.coverage]` reducing Rust `.profraw` profiles collected
    under `pytest`.

**Acceptance:**
- [x] `fm test packages/extensions/maturin` exits 0, testing first: wheel containing `livery/__init__.py` refuses; editing the core `.rs` crate triggers `build.maturin-editable` rebuild on `fm test` and invalidates proved `pytest` `ItemReadSet` items; `_native.pyi` drift fails `stubtest`; free-threaded import enabling the GIL fails; `publish = true` core crate resolves from registry/wave `.crate` rather than untagged `HEAD`.
- [x] Local lodge release run builds and verifies `maturin-module` wheels in all three ABI modes and renders combined Python + Rust coverage on one package page; `fm check` exits 0.

**Audit (2026-12-21):**
- Implemented `packages/extensions/maturin/` (`livery-extensions-maturin` `0.1.0`, `[coverage] floor = 100`) with `[extension] requires = ["python", "rust"]`, `[toolroom] requires = ["abi3audit"]`, `[for.coverage]` (`llvm_tools`, `coverage.measurers`, `python.test.env`), `[for.pytest.queries] "python.test.extra-reads"`, `[queries] job-built-members` & `version-files`, `[phases.sync.maturin]`, `[phases.stamp.maturin]`, `[phases.build.maturin-editable]` (`auto-rebuild = true`), `[phases.build.maturin]`, `[phases.typecheck.maturin-stubtest]`, `[ci.jobs.release.maturin-wheels]` / `maturin-floor`, and the `maturin-module` two-crate preset (`extension-module = ["pyo3/extension-module"]` feature split so `cargo`/`nextest`/`clippy` link `libpython` cleanly on macOS while `[tool.maturin]` passes `features = ["extension-module"]`, zero `livery/__init__.py`, and author-owned `_native.pyi` exporting `__all__`).
- Wired cross-extension seams across `packages/workshop` (`resolve_cargo_siblings`), `packages/extensions/python` (`abi3` >= `3.8`, `abi3t` >= `3.15`, `3.14t` per-interpreter, `abi3audit`, multi-interpreter verification, `stubtest`, `gil_used = false`), `packages/extensions/coverage` (`from_llvm_json` and combined Python + Rust rendering), `packages/extensions/rust` (`rust_toolchain_env` & manifest helpers), and `packages/extensions/workflow` (`stamp_if_served` / `build_if_served` skipping unserved `publish = false` co-tagged siblings cleanly).
- Verified with `fm test.pytest packages/extensions/maturin -- -rs` (100.0% coverage including live PyO3/Cargo/LLVM/sparse-registry integration proofs), a disposable local lodge release rehearsal (`workflow.release demo-ext --local` building `cp311-abi3` + `cp314-cp314t` across `floor`/`latest` legs and rendering combined Python + Rust HTML coverage on one page, removed via `fm lodge.rm --force`), `fm lock` / `fm sync --offline`, and full workspace `fm check`.

**Audit (2026-12-24, post-Depgraph adaptation):**
- Rebased onto post-Phase-11 + post-Depgraph `main` (`fd4244c3a`), keeping both Phase 11 (`stamp`, `_splitter`, `_targets`) and Phase 10 (`primary_cargo_dir`, `raise_floors`) exports in `livery.extensions.rust`.
- Added `[phases.test.maturin]` (`isolated = true`, `provides = { resolved = "table" }`) delegating to `python.run_isolated_test` to supersede both `test.python` and `test.rust`, and added `when = "livery.extensions.maturin._ci:has_wheel_runners"` on `[ci.jobs.release.publish]`.
- Removed 15 duplicate Python `[[depends]]` blocks from `packages/extensions/maturin/workshop.toml`, switched `__version__` to `importlib.metadata.version(...)` in `maturin/__init__.py` and `maturin-module/__init__.py.jinja` (manifest-only stamping), switched `maturin/_editable.py:dependency_closure` to `livery.workshop.dependencies_closure`, moved `livery-extensions-docs` to PEP 735 `[dependency-groups] test`, and added `livery-toolroom-registry>=0.7.0,<0.8.0a0` to `[project.optional-dependencies] test` for hermetic test reach.

---

### Phase 11: multi-registry Cargo publishing in Tier-1 isolation

Status: landed
Depends on: Phase 5

**Deliverables:**
- `packages/workshop/src/livery/workshop/_registries.py`: support
  `store = "forge"` on individual `[[registries.<kind>]]` entries so a
  workspace can declare multi-target publishing combining the active
  forge's Cargo registry with `crates.io` and/or custom sparse Cargo
  registries (such as Artifactory) without hardcoding forge URLs.
- `packages/workshop/src/livery/workshop/_publish.py` and
  `packages/extensions/rust/`:
  - Generalise `isolated_publish_wave` from hardcoded `_PYTHON_REGISTRY`
    to ecosystem-keyed prebuilt artifact verification and upload.
  - Unprivileged `release.build`: `cargo package --locked` into
    `<pkg>/dist/<name>-<ver>.crate` + publish metadata JSON in
    `.release-dists.json`, plus `[release] prove` running `latest` and
    one combined `floor` (`cargo update --precise` across all direct
    dependencies to their lowest non-yanked matching patch) on the
    unpacked `.crate`.
  - Tier-1 `python3 -I` `release.publish`: SHA-256 verification, pure
    stdlib `PUT <publish_url>/api/v1/crates/new` uploader (and
    `_release_store.py` release-asset upload + Cargo `local-registry`
    verified restore when `store = "releases"` is explicitly configured),
    sparse-index `CompositeRegistry` probing across all configured
    `[[registries.cargo]]` targets, `crates.io` OIDC token exchange, and
    `0.1.0` first-release `CARGO_REGISTRY_TOKEN` fallback / pre-wave
    taught refusal.

**Acceptance:**
- [x] `fm test packages/workshop/tests/test_workshop_registries.py packages/workshop/tests/test_workshop_publish.py packages/extensions/rust` exits 0, testing first: `.crate` SHA-256 mismatch in `.release-dists.json` refuses before upload; brand-new `0.1.0` crate on `crates.io` with `oidc = true` and no `CARGO_REGISTRY_TOKEN` refuses pre-wave with taught bootstrap instructions; stale third-party direct floor in `Cargo.toml` fails `[release] prove`'s combined `floor` leg; `[registries] source = "forge"` on GitHub refuses `publish = true` Cargo crates cleanly instead of leaking to `crates.io`.
- [x] `fm security.check --offline` exits 0 confirming Tier-1 `python3 -I` isolation of `release.publish`.
- [x] End-to-end local Gitea lodge rehearsal (`fm lodge.create`) publishes a multi-crate Rust wave (and tests dual-target `[[registries.cargo]]` fan-out against two sparse Cargo endpoints plus explicit `store = "releases"` verified restore), verifies index serving, cuts receipt tags, and resolves the published crates in a consumer workspace; `fm check` exits 0.

**Audit (2026-12-21):**
- Added `store = "forge"` entry resolution and `[registries] source = "forge"` fail-closed refusal in `packages/workshop` (`_declaration.py`, `_registries.py`), ecosystem-open `ISOLATED_PUBLISH` (`IsolatedPublisher`) and `isolated_publish_wave` across `_queries.py`, `contract.toml`, `_publish.py`, `_triggers.py`, `_isolated.py`, `_ci_generate.py`, and `_credentials.py` with zero Rust/Cargo vocabulary in `packages/workshop/src/`.
- Implemented `[registries.cargo]`, `[credentials.cargo-registry]`, `[queries]` (`distributions`, `registry`, `"publish.isolated"`), private vs. dual `crates.io` `.cargo/config.toml` rendering, `stamp.rust`, `build.rust` (`cargo package --locked` + `.cargo-publish.json`), `[release] prove` (`test.rust`: `latest`, `head`, combined `floor` across direct deps), pure-stdlib Cargo sparse-index prober + `PUT /api/v1/crates/new` uploader, OIDC + `0.1.0` `CARGO_REGISTRY_TOKEN` pre-wave refusal/bootstrap, and explicit `store = "releases"` Cargo `local-registry` materialiser/restorer in `packages/extensions/rust` (100.0% line + branch coverage).
- Live local Gitea lodge rehearsal (`rust-p11-e2e` on host Gitea) verified `build_release_dists`, Tier-1 `python -I -m livery.workshop._publish_entry` publishing `core-rs` (`0.1.0`) and `app-rs` (`0.2.0`), Gitea sparse-index serving, remote git receipt tags, `store = "releases"` upload + verified restore, and fresh consumer `cargo test` resolution against Gitea's sparse index before tearing down `rust-p11-e2e`.
- Verified `fm security.check --offline`, `fm test.pytest packages/workshop/tests/test_workshop_vocabulary.py packages/workshop/tests/test_workshop_registries.py packages/workshop/tests/test_workshop_publish.py packages/extensions/rust -- -rs`, and `fm check` exit 0.

---

### Phase 12: `example-rust` live multi-forge example repository (`livery-examples`)

Status: landed
Depends on: Phase 6, Phase 8, Phase 10, Phase 11

Follows the `livery-examples` contracts in
`notes/20261214-example-repos-and-supply-chain-cooldown.md` (local lodge
first, zero red birth CI, identical `workshop.toml` across all forges
via `<org>/workshop-config`, 30-day supply-chain cooldown exempting
`livery-*`, scheduled `workflow.canary`, and `examples.livery.sh`
version-verification feed).

**Deliverables:**
- Author `example-rust` with one forge-agnostic `workshop.toml` and an
  acyclic 5-package graph exercising all 5 new extensions (`rust`,
  `rustfmt`, `clippy`, `nextest`, `maturin`), all 4 new presets
  (`rust-library`, `rust-binary`, `rust-c-library`, `maturin-module`),
  bidirectional C++/Conan linkage, mixed-ABI PyO3 wheels, combined
  Python + Rust + C++ v3 coverage union, and docs site deployment:
  1. `packages/cpp-codec` (`cpp-package`): C++ Conan library consumed by
     `core-rs` through `PkgConfigDeps` (Rust calling C++).
  2. `packages/core-rs` (`rust-library`, `publish = true`): pure-Rust
     library calling `cpp-codec`, with generics, unit/integration/doc
     tests, counted-range coverage, themed `rustdoc` API pages,
     `[release] prove` (`floor` + `latest`), and Cargo publishing.
  3. `packages/cli-rs` (`rust-binary`, `publish = true`): Rust CLI
     binary over `core-rs`.
  4. `packages/ffi-rs` (`rust-c-library`, `publish = true`) +
     `packages/cpp-consumer` (`cpp-package`): C-ABI Rust crate (`extern
     "C"`, `[build-dependencies]` `cbindgen`, Conan `staticlib`/`cdylib`)
     called and tested from C++ `ctest` (C++ calling Rust).
  5. `packages/py-rs` (`maturin-module`, `publish = true`): PyO3 binding
     crate (`gil_used = false`, PEP 420 namespace, `[wheels] abi =
     "mixed"`, `abi3audit`, committed `_native.pyi` + `mypy.stubtest`,
     `build.maturin-editable`, `python.test.extra-reads` `ItemReadSet`
     selection, and combined Python + Rust coverage page).
- Update `<org>/workshop-config` across the `livery-examples` fleet
  (`[[defaults.registries.cargo]] store = "releases"` and
  `[[defaults.registries.python]] store = "releases"` on
  `github.com/livery-examples` and `gitlab.com/livery-examples`; native
  `[enforced.registries] source = "forge"` hosted registries on local
  Gitea lodges and `gitea.humain-studios.com/livery-examples`) and
  enroll `example-rust` in `examples.livery.sh`.

**Acceptance:**
- [x] **Local lodge proof first:** `fm lodge.create` on `example-rust` passes birth CI -> setup PR `#1` -> feature PR through merge queue -> `fm workflow.release --all-unreleased --armed` -> `fm lodge.create <url>` clone into a second fresh lodge -> fresh `v0.1.1` release green with zero workarounds.
- [x] **Multi-forge fleet parity:** `example-rust` runs green from birth through initial release and `workflow.canary --dry-run` on `github.com/livery-examples/example-rust`, `gitea.humain-studios.com/livery-examples/example-rust`, and `gitlab.com/livery-examples/example-rust` with **zero** repo-level `workshop.toml` edits across forges, and reports green on `examples.livery.sh` (GitHub and GitLab live `ci: "pass", release: "pass"`; Gitea shard refresh tracked in `#2454`).

**Audit (2026-12-27):**
- **Local lodge proofs (torn down after verification):** Lodge #1 (`rust-e2e-1`) passed birth CI -> setup PR `#1` -> feature PR -> `v0.1.0` (`release.yml` run `30`, 6 receipt tags); cloned via `fm lodge.create <url>` into Lodge #2 (`rust-e2e-2`), which passed `v0.1.1` (`release.yml` run `30`, 12 receipt tags).
- **Polyglot & multi-forge fixes landed and released during Phase 12:** PRs `#2444`/`#2445` (`livery-ci 0.1.3`, `livery-strongroom 0.6.4`, `livery-workshop 0.22.11`), `#2447`/`#2448` (`livery-workshop 0.22.12`, `livery-extensions-changelog 0.5.2`, `livery-extensions-rust 0.1.7`), and `#2449`/`#2451` (`livery-workshop 0.22.13`, `livery-extensions-rust 0.1.8`).
- **Multi-forge fleet parity (`workshop.toml` byte-for-byte identical via `cmp`, exit `0`):**
  - `github.com/livery-examples/example-rust`: `main` `5d6caa195e`, `release.yml #51934072993` green, all 6 `packages/{cli-rs,core-rs,cpp-codec,cpp-consumer,ffi-rs,py-rs}/v0.1.0` receipt tags, `fm --dry-run workflow.canary` exit `0`.
  - `gitea.humain-studios.com/livery-examples/example-rust`: `workshop-config` `55aeac4a79dd`, release `d9282e7b61` (`release.yml #33587` green in `2m52s` after adding `gitea` uid `1` and `Owners` to `tag_protections` `19`/`20`), `main` `92b9800177` (`ci.yml #33601` green in `4m43s`), all 6 `packages/*/v0.1.0` receipt tags, `fm --dry-run workflow.canary --keep-releases=0` exit `0`.
  - `gitlab.com/livery-examples/example-rust`: `workshop-config` `1a4cb83` (`store = "releases"` defaults), `main` `02aa632b5a` (push-triggered release pipeline `#3250813865` green), all 6 `packages/*/v0.1.0` receipt tags, `fm --dry-run workflow.canary` exit `0`.
- **`examples.livery.sh` & status feed:** Enrolled `example-rust`, renamed `"presets"` -> `"package types"`, and fixed GitLab push-triggered release detection in `scripts/status_collector.py` (`example-web` GitHub `0b5116b`, Work Gitea `a0a9220`, GitLab `bc7b8e3`). Sequential `deploy-examples-status` refreshes (`#33603` `48s`, `#3251128853` `2m09s`, `#52041269175` `57s`) updated `latest.json` (`37` rows): `example-rust` reports `ci: "pass", release: "pass"` on `github` (`#51934072993`, `0.22.10`) and `gitlab` (`#3250813865`, `0.22.13`).
- **Drift & follow-up issues filed (never silently patched here):** `#2441`, `#2443`, `#2446`, `#2452` (`GiteaRepository._protect_tags` does not reconcile `whitelist_usernames` across `admin` and `automation` identities), `#2453` (`python._backend._resolve_trigger` rejects `WORKSHOP_CI_TRIGGER=maintenance` when `workflow.canary` runs `fm check` inside `maintenance.yml`, observed on Work Gitea `#33588` and `#33600`), and `#2454` (destination `build` jobs like `deploy-examples-status.yml` do not export ephemeral `GITHUB_TOKEN`, leaving `gitea` shard rows frozen at `2026-12-23` / `0.21.1` on `REQUIRE_SIGNIN_VIEW` Gitea).
- **Contracts & undeclared-temporaries sweep:** `fm layering.graph` and `fm check` exit `0` in `/tmp/livery-close-rust-plan`; zero `livery/__init__.py`; stdlib-only `livery.forge` imports; zero undeclared temporaries.

## Temporary, replaced by

| Temporary | Replaced by | When |
| --- | --- | --- |
| `0.0.0` default baseline, pre-1.0 `feat -> 0.(y+1).0` bumps, and open `>=` sibling bounds in Python/Conan | `0.1.0` baseline, Cargo-style pre-1.0 bumps (`0.y.(z+1)` for additive `feat`/`fix`), SemVer caret sibling bounds, and breaking-bump wave widening | Phase 1b |
| Writable `0o755` directories inside `writable=False` `strongroom` views and single-archive `toolroom` downloads | Sealed `0o555` view directories, multi-archive `components` overlays, and `executables` layout key | Phase 2 |
| `uv.lock` hardcoded in `_sync.py`, `_root_attribution.py`, `_rebase.py`, and `_sparse.py` | Ecosystem-neutral lockfile queries answered by `python` and `rust` | Phase 3 |
| `from_llvm_json` and `Reading` inside `livery.extensions.cmake._readings` | Shared LLVM coverage reducer in `livery.extensions.coverage` | Phase 5 |
| `nanobind`-only Conan consumer setup in `packages/extensions/nanobind/` | Shared Conan consumer helper used by `nanobind` and `rust` | Phase 7 |
| `nanobind` per-interpreter-only wheel builds | Shared `[wheels] abi` (`mixed` default) + `abi3audit` + `mypy.stubtest` | Phase 9 |
| `_PYTHON_REGISTRY` hardcoded in `_publish.py:isolated_publish_wave` | Ecosystem-open prebuilt `.release-dists.json` verification and Tier-1 uploader seam | Phase 11 |
| Mounted `rustdoc` HTML API tree with `--extend-css` Zensical theme bridge | `mkdocstrings-rust` (`syn` pure-Rust collector + PyO3 `abi3` handler + Zensical live-reload/collector upstream contributions) | Post-v1 polish |

## Decision record

- 2026-09-26, Willem (`notes/20260904-kind-hierarchy-plan.md`): a
  Rust kind consumes conan packages through `PkgConfigDeps`, so the
  consumer helper is shared. In the workspace an extension builds
  against its library at HEAD, and in the isolated legs against the
  released floor.
- 2026-10-01, Willem: Rust and Go are wanted; the toolchain
  generalises beyond C and C++.
- 2026-10-02, the extensions plan: a language extension owns its
  toolchain families, probes and store records, owns its ecosystem's
  caches, and switches off every installer its ecosystem brings,
  rustup's toolchain file included.
- 2026-10-06, Willem: Rust must be supported.
- 2026-10-12, Willem: the line format carries the most detail a
  measurer gives.
- 2026-10-13, Willem: the line format carries llvm-cov's regions, each
  a start line and column, an end line and column, and a count.
  llvm-cov fills them for clang and rustc; coverage.py and gcov leave
  them empty. An extension of the 2026-10-12 ruling. The floors do
  not change.
- 2026-10-13, the agent: the field is `ranges`, since PR #1569's
  format names functions and classes `regions`.
- 2026-10-13, the agent: the topics Willem named (C linkage and the
  dependencies between packages, Python extensions in Rust, the cargo
  lock) are the plan's core. The toolchain, the gate's steps, the API
  pages and the releases are added because a Rust member cannot
  exist without them.
- 2026-10-13, Willem: the consumer helper stays one copy shared by
  nanobind and Rust; no duplication.
- 2026-10-13, Willem: both native kinds build wheels in any of three
  modes: one per interpreter; the stable ABI only, when the
  interpreter floor allows it; or mixed, per interpreter below the
  floor the stable ABI needs and stable from it.
- 2026-10-13, Willem: the default wheel mode is `mixed`, because it
  saves build time. A nanobind member that never chose a mode moves
  from one wheel per interpreter to `mixed` with phase 9.
- 2026-10-13, Willem: maturin is the build for Python extensions in
  Rust, and the plan gives it its own design.
- 2026-10-13, the agent, in that design: a member is two crates, the
  logic and a PyO3 binding that is never published; the version lives
  in `pyproject.toml`; the cache keys come from the cargo closure,
  never a hand list.
- 2026-10-13, Willem: "Fold it in": phase 1, counted ranges in the line
  format, is built inside 12e's P4 (#1583), which already moved the
  llvm reading to the JSON export and the record to a new schema, so
  the format changes and every unit is measured afresh once, not twice.
  Ranges are LLVM's, so clang's C and C++ fill them as rustc will.
  Proved by a desk pass on macOS (loop series pass 20261013T133429Z):
  loop-cpp's stored parts carry llvm-cov's columns and its ranges with
  their counts.
- 2026-12-17, Willem (Open 1 -> A, plus future docs polish): the gate
  and merge path use a pinned stable Rust toolchain only, with zero `-Z`
  flags. Phase 6 starts with mounted `rustdoc` HTML; post-v1 polish adds
  a stable `syn`-based Markdown API extractor (`mkdocstrings-rust`, a
  pure-Rust `syn` collector crate + PyO3 `abi3` handler plugging into
  Zensical's `[project.plugins.mkdocstrings.handlers.rust]` seam, paired
  with upstream Zensical `.rs` live-reload and native collector
  contributions).
- 2026-12-17, Willem (Open 2 -> A1): five extensions (`rust`, `rustfmt`,
  `clippy`, `nextest`, `maturin`), matching `python` by having `rust`
  own the language, `[toolchain.rust]`, Cargo workspace/`Cargo.lock`,
  `build.cargo`, `lint.rustdoc`, `[registries.cargo]`, `stamp`, and
  `publish` without separate `cargo` or `crates` ceremony extensions.
- 2026-12-17, Willem (Open 3 -> A): `nextest` (`cargo nextest run
  --locked`, plus `cargo test --doc --locked` on crates with a library
  target) is the one Rust test runner extension; `rust` carries no
  fallback `test.cargo` step.
- 2026-12-17, Willem (Open 4 -> A2, unified across Workshop):
  standardise default initial package baseline on `0.1.0` across
  Workshop; adopt Cargo's pre-1.0 version derivation (`0.y.(z+1)` for
  compatible `feat:`/`fix:`, `0.(y+1).0` only for `!:` / `BREAKING
  CHANGE:`); write SemVer caret bounds on all first-party `[[depends]]`
  sibling edges across Cargo (`"0.3.1"`), Conan 2 (`[^0.3.1]`), and
  Python (`>=0.3.1,<0.4.0a0` / `>=1.2.3,<2.0.0a0`); and automatically
  widen `workflow.release` waves to co-release published workspace
  dependents on breaking bumps.
- 2026-12-17, Willem (Open 5 -> A1): `[release] prove` tests unpacked
  `.crate` archives at `latest` and in one combined `floor` build
  pinning all direct `Cargo.toml` dependencies simultaneously via `cargo
  update --precise` (resolved to the lowest non-yanked matching patch).
- 2026-12-17, Willem (Opens 6 & 7 -> A, and C-ABI build -> A): only
  explicit C-interface crates (`rust` + `conan`) export to Conan,
  supporting both `staticlib` (`shared=False` default) and `cdylib`
  (`shared=True`) with an up-front graph refusal when two Rust
  `staticlib`s enter one C/C++ link closure. Drop `cargo-c` and keep
  `toolroom` 100% pure-data prebuilt: Conan drives `cargo rustc` +
  `rustc --print native-static-libs` directly, `cbindgen` runs from
  `[build-dependencies]` in `build.rs`, and `pkgconf` comes from a
  6-host `pypi` record.
- 2026-12-17, Willem (Open 9 -> A): `maturin` release builds follow
  whether a Rust sibling crate is `publish = true` (setting `path` aside
  to resolve against the wave's `.crate` or `[[registries.cargo]]` and
  proving older floors via `one_host_wheel=True`) or `publish = false`
  (bundling by `path` into the sdist from `HEAD` and co-tagging in the
  release wave).
- 2026-12-17, Willem (Open 10 -> B): `maturin` modules keep committed,
  author-owned `src/<pkg>/_native.pyi` files verified against the
  compiled PyO3 binary in the gate by `mypy.stubtest`, preserving full
  Python typing and docstring expressiveness across all four type
  checkers and `basedpyright --verifytypes`.
- 2026-12-17, Willem (Toolroom sysroot, immutable views, and WASM -> A):
  extend declarative `toolroom` `download` records (`spec/record.md`)
  with multi-archive `components` overlays and `executables` (with
  `llvm_tools` as a separate `[for.coverage.toolroom]` record),
  formalise and enforce read-only immutability on `tool_dir` directories
  (`0o555`) as well as files so tools never write into their own views
  across hardlink or CoW tiers, and design the sysroot overlay so
  WebAssembly targets (`wasm32-wasip2` / `wasm32-wasip1` /
  `wasm32-unknown-unknown`) drop in as a first-class citizen for
  `livery-fabric`.
- 2026-12-17, Willem (Open 11 & Tier-1 publishing -> A, with
  multi-registry support): `release.build` packages `.crate` archives
  into `.release-dists.json` via `cargo package --locked`, and Tier-1
  `python3 -I` `release.publish` verifies SHA-256 digests and uploads
  directly over Cargo's HTTP `PUT /api/v1/crates/new` endpoint across
  all configured `[[registries.cargo]]` targets (supporting simultaneous
  publishing to `crates.io` via OIDC + `0.1.0` token bootstrap, the
  active forge via `store = "forge"`, and custom sparse registries such
  as Artifactory).
- 2026-12-18, Willem: add a dedicated `example-rust` repository to the
  `livery-examples` fleet exercising all Rust extensions, presets,
  bidirectional C++/Conan linkage, `maturin` mixed-ABI wheels, coverage,
  docs, and releases end-to-end (proved on local lodges first, then
  deployed with identical `workshop.toml` across GitHub via explicit
  `store = "releases"` Cargo `local-registry` restore, work Gitea, and
  GitLab.com, and tracked on `examples.livery.sh`).

## Open

None.
