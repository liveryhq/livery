# Rust deterministic CBOR codec (livery-cbor) and Cargo workspace onboarding

Status: complete

Build `livery-cbor` (`0.1.0`) under `packages/rust/cbor` as the first Rust crate in the
`livery` monorepo. It implements the deterministic RFC 8949 section 4.2.1 subset defined
in `packages/strongroom/spec/cbor.md` and matches every golden case and refusal phrase
in `packages/strongroom/spec/vectors/cbor.json`. Workflows follow
`notes/20260830-development-workflows.md`.

## Ground-truth contracts (do not violate)

1. **Single vector source of truth:** `packages/strongroom/spec/cbor.md` and
   `packages/strongroom/spec/vectors/cbor.json` remain the sole specification and golden
   vector corpus. `packages/rust/cbor` never duplicates `cbor.json`.
   `packages/rust/cbor/workshop.toml` declares
   `[tests] reads = ["//packages/strongroom/spec/vectors/cbor.json"]` so workspace
   change narrowing tracks the cross-package native test dependency.
2. **`no_std`, zero `unsafe`, zero dependencies:** `livery-cbor` compiles with
   `#![no_std]` plus `extern crate alloc`, `#![forbid(unsafe_code)]`, zero runtime
   `[dependencies]`, and zero `[dev-dependencies]`. The default `std` feature
   (`default = ["std"]`) gates `impl std::error::Error for CodecError`.
3. **Exact RFC 8949 section 4.2.1 value and refusal fidelity:** The full 65-bit integer
   range (`-2^64 ..= 2^64 - 1`) stays distinct from floats (`1` vs `1.0`). Pure bitwise
   IEEE 754 `f16` / `f32` / `f64` shortest-width encoding and decoding preserves `-0.0`
   (`f98000`) vs `+0.0` (`f90000`), encodes any `NaN` as `f97e00`, and refuses every
   other `NaN` bit pattern on decode. Structural `Value` equality satisfies
   `v1 == v2` iff `encode(&v1) == encode(&v2)`. Canonical map keys sort bytewise by
   encoded CBOR bytes (UTF-8 byte length first, then lexicographic UTF-8 bytes).
   `CodecError` display strings include the exact refusal substrings in `cbor.json`.
4. **Iterative `MAX_DEPTH = 512` and constant-memory truncation bounds:** `encode`,
   `decode`, `Value` equality, and `Value` drop run iteratively with explicit heap
   stacks and zero container recursion. Both `encode` and `decode` enforce
   `pub const MAX_DEPTH: usize = 512`. `decode` caps upfront byte, text, array, and map
   capacity reservations by the remaining unconsumed input bytes so truncated 64-bit
   lengths (`5bffffffffffffffff`, `9bffffffffffffffff`, `bbffffffffffffffff`) fail
   immediately in constant memory.
5. **Workspace onboarding, extension tidy, and gate invariants:** Root `workshop.toml`
   mounts `"clippy"`, `"nextest"`, and `"rustfmt"` (pulling in `"rust"` and `"cpp"`),
   removes unused `"clang-format"` and `"clang-tidy"` from `[workspace] extensions`
   while keeping `"clang_format@!windows-arm"` and `"clang_tidy@!windows-arm"` in
   `[toolroom] requires` for `tests/test_native_seeds.py`, declares
   `[[registries.cargo]]` targeting `crates.io` with `oidc = true`, and groups pure
   Rust crates under `packages/rust/<name>` with
   `[subtrees."packages/rust".docs] prefix = "rust"`. Never create `livery/__init__.py`.
   Every phase lands gate-green at the `100%` coverage floor.

## Phases

### Phase 1: Onboard Cargo workspace, tidy root `workshop.toml`, and scaffold `packages/rust/cbor`

Status: landed
Depends on: none

Deliverables:
- Update root `workshop.toml`:
  - Remove `"clang-format"` and `"clang-tidy"` from `[workspace] extensions` while
    retaining `"clang_format@!windows-arm"` and `"clang_tidy@!windows-arm"` in
    `[toolroom] requires`.
  - Add `"clippy"`, `"nextest"`, and `"rustfmt"` to `[workspace] extensions`.
  - Declare `[[registries.cargo]]` targeting `https://index.crates.io/` and
    `https://crates.io` with `oidc = true`.
  - Add `[subtrees."packages/rust".docs]` with `prefix = "rust"`.
- Run `fm sync` to render root `Cargo.toml`, `.cargo/config.toml`, `clippy.toml`,
  `rustfmt.toml`, `.config/nextest.toml`, and lock `rust`, `cargo_nextest`, and
  `llvm_tools` in `toolroom.lock`.
- Scaffold `packages/rust/cbor` with `fm new.package.rust-library rust/cbor`, set
  `[package] name = "livery-cbor"` and `version = "0.1.0"` with `default = ["std"]` and
  `std = []` features, and add `packages/rust/cbor/workshop.toml` declaring
  `[tests] reads = ["//packages/strongroom/spec/vectors/cbor.json"]`.
- Update `tests/test_workshop_workspace_invariants.py` (extension tuple and
  `Cache cargo` assertion in `ci.yml`) and `tests/test_docs_workspace_invariants.py`
  (`"rust/cbor": "rust.cbor"` Packages tree entry).

Acceptance:
- [x] Root `Cargo.toml`, `.cargo/config.toml`, `clippy.toml`, `rustfmt.toml`,
  `.config/nextest.toml`, and `Cargo.lock` exist and match `fm drift.check`.
- [x] `fm layering.graph` exits 0 with no dependency cycles.
- [x] `fm security.check --offline` exits 0 with zero findings.
- [x] `fm check` exits 0 with the scaffolded `livery-cbor` crate and updated invariant
  tests.

**Audit (2026-12-28):**
- Commands re-run fresh on `/Users/willem/.local/share/footman/worktrees/livery/feat-rust-cbor`:
  - `fm drift.check`: exit 0 (2.8s).
  - `fm layering.graph`: exit 0 (0.7s).
  - `fm security.check --offline`: exit 0 (1.0s); 0 findings, solo/unprotected mode
    warning unchanged (`approvals = 0`).
  - `fm check`: exit 0 (4m45s); 46/46 unproved units green after 392/438 proved reuse,
    including `lint.clippy`, `format.rustfmt`, `test.nextest`, and `test.pytest`.
    An earlier retry hit a transient xdist worker timeout in
    `packages/extensions/maturin/tests/test_maturin_abi_and_live.py` which cleared on
    the re-run.
- Contracts checked: root `workshop.toml` keeps `clang_format@!windows-arm` and
  `clang_tidy@!windows-arm` in `[toolroom] requires`; `packages/rust/cbor/workshop.toml`
  declares only `[tests] reads`; no `livery/__init__.py` exists; `Cargo.lock` exists.
- Drift found: none.

### Phase 2: Implement `livery-cbor` `0.1.0`, golden vector and differential suites, and package documentation

Status: landed
Depends on: Phase 1

Deliverables:
- Implement `packages/rust/cbor/src/`:
  - `lib.rs`: `#![no_std]`, `#![forbid(unsafe_code)]`, `#![deny(missing_docs)]`, crate
    docs with runnable doctests, `MAX_DEPTH = 512`, `INT_MIN`, `INT_MAX`, and public
    re-exports.
  - `error.rs`: `CodecError` enum with exact refusal substrings and `std`-gated
    `std::error::Error`.
  - `float.rs`: pure bitwise IEEE 754 `f16` / `f32` / `f64` shortest-width encoding,
    decoding, signed-zero preservation, and canonical `NaN` (`f97e00`).
  - `value.rs`: `Value`, sorted-vec canonical `Map`, `canonical_key_cmp`, iterative
    `PartialEq`/`Eq` and `Drop`, ergonomic accessors, and `From` conversions.
  - `encode.rs`: iterative `encode` and rollback-safe `encode_into`.
  - `decode.rs`: iterative `decode` with constant-memory capacity bounds and strict
    canonical validation.
  - `tests.rs`: unit tests covering public API, error display, all 65,536 `f16` bit
    patterns, deep iterative equality and drop, and `encode_into` rollback.
- Add integration test suites under `packages/rust/cbor/tests/`:
  - `vectors.rs`: inline strict JSON parser reading
    `packages/strongroom/spec/vectors/cbor.json` directly (with standalone `.crate`
    unpack guard) verifying all `cases` and `refusals`.
  - `properties.rs`: deterministic SplitMix64 bijection, byte mutation, depth 512/513,
    and truncated 64-bit length DoS tests.
  - `differential_python.rs`: cross-checks nested corpus values and refusals against
    `livery.strongroom.cbor` in the workspace `.venv`.
- Write `packages/rust/cbor/README.md` and `packages/rust/cbor/docs/index.md` in
  present-tense documentation voice wrapped at 88 columns.

Acceptance:
- [x] `cargo check --locked -p livery-cbor --no-default-features` (using the pinned
  toolroom `cargo`) exits 0 with zero warnings.
- [x] `fm check --full` exits 0 across formatting, clippy, rustdoc, build, nextest,
  doctests, pytest, typecheckers, doclinks, provenance, and coverage floor.
- [x] `fm coverage.report packages/rust/cbor` reports 100.0% coverage on `src/*.rs`.
- [x] `fm security.check --offline`, `fm drift.check`, `fm layering.graph`, and
  `fm docs.build` each exit 0.

**Audit (2026-12-28):**
- Commands run fresh on `/Users/willem/.local/share/footman/worktrees/livery/feat-rust-cbor`:
  - Pinned toolroom `cargo check --locked -p livery-cbor --no-default-features --target-dir .workshop/.cache/nostd-target`: exit 0 (0.06s), zero warnings.
  - Pinned toolroom `cargo package --locked --list --allow-dirty -p livery-cbor`: exit 0, expected crate files listed with zero warnings.
  - `fm check --full`: exit 0 (6m42s); 514 unit(s) proved green.
  - `fm coverage.report packages/rust/cbor`: exit 0 (18s); `100.0% (1052/1052) - no missing lines or branches`.
  - `fm security.check --offline`: exit 0 (2.0s); 0 findings, solo/unprotected mode warning unchanged (`approvals = 0`).
  - `fm drift.check`: exit 0 (5.9s).
  - `fm layering.graph`: exit 0 (1.5s).
  - `fm docs.build`: exit 0 (52s); `rustdoc API pages for rust/cbor`, 902 pages, Zensical build finished in 2.12s with no issues.
- Contracts checked: single vector corpus at `packages/strongroom/spec/vectors/cbor.json` (not duplicated); `#![no_std]` plus `extern crate alloc`, `#![forbid(unsafe_code)]`, zero runtime `[dependencies]`, zero `[dev-dependencies]`; `std` feature gates `std::error::Error`; `MAX_DEPTH = 512` enforced iteratively in `encode` and `decode` with constant-memory truncation bounds; `Value::eq` and `Drop` run iteratively.
- Drift found: none. Note: `cargo package --list --allow-dirty` includes local generated `docs/_generated/api/` files present in a dirty worktree after `fm docs.build`; clean release checkouts do not contain them.

## Temporary, replaced by

| File | Temporary contents | Replaced by | Status |
| --- | --- | --- | --- |
| `packages/rust/cbor/src/lib.rs`, `packages/rust/cbor/src/tests.rs` | Starter `greeting()` scaffold from `fm new.package.rust-library` | Phase 2 `livery-cbor` codec modules and unit tests | replaced in Phase 2 |

## Decision record

- 2026-12-28: Keep `[dev-dependencies]` empty and use an inline strict JSON parser in
  `tests/vectors.rs` so `Cargo.lock` contains only `livery-cbor` and preserves exact
  65-bit integer tokens and signed zeros.
- 2026-12-28: Represent CBOR integers as `Value::Int(i128)` spanning `-2^64 ..= 2^64 - 1`
  so `encode` directly enforces and tests `"integer past 64 bits"` refusals.
- 2026-12-28: Back `Map` with a canonically sorted unique `Vec<(String, Value)>` ordered
  by `canonical_key_cmp` (UTF-8 byte length first, then UTF-8 bytes) so `&str` lookups
  stay O(log n) and zero-allocation under `#![forbid(unsafe_code)]`, avoiding the
  `Borrow<str>` `Ord` mismatch inherent to `BTreeMap`.
- 2026-12-28: Keep extension-declared `[ci.cache]` steps (`Cache cargo`) in
  `restore-save` mode (`actions/cache@`) on `ci.yml`'s `test` job and update
  `test_repo_ci_yml_satisfies_phase_p5_contracts_and_subset_hash_invariance` in
  `tests/test_workshop_workspace_invariants.py` to assert `("test", "Cache cargo", ...)`
  is the sole `actions/cache@` step while `uv` and `toolroom` remain `restore` only.
  Do not modify `_ci_generate.py` or `release-native` golden fixtures.
- 2026-12-28: Guard cross-package monorepo paths (`vectors/cbor.json` and `.venv`
  Python) in `tests/vectors.rs` and `tests/differential_python.rs` on the presence of
  `../../../workshop.toml` so isolated `.crate` verification in `[release] prove` passes
  outside the monorepo while in-tree runs assert unconditionally.

## Open

None.
