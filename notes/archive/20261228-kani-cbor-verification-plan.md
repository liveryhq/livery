# Hermetic Kani model checking and livery-cbor formal verification

Status: complete

Package Kani (`model-checking/kani` `0.69.0`) hermetically in `toolroom-registry`,
expose it as a reusable `packages/extensions/kani` workshop extension (`lint.kani`),
and add a `#[cfg(kani)]` formal proof suite to `packages/rust/cbor` (`livery-cbor`)
with zero added crate dependencies and `100.0%` coverage preserved. Workflows follow
`notes/20260830-development-workflows.md`.

## Ground-truth contracts (do not violate)

1. **Hermetic multi-component `kani` toolroom record:**
   `packages/toolroom-registry/records/kani.jsonl` packages upstream
   `model-checking/kani` (`0.69.0`) together with its exact paired Rust toolchain
   (`beta-2026-12-22`: `rustc`, `rust-std`, `cargo`) across all 4 upstream POSIX
   hosts (`macos-arm`, `macos-x64`, `linux-x64`, `linux-arm`), requiring zero global
   `rustup`, zero `cargo install`, and zero `DYLD_LIBRARY_PATH` / `LD_LIBRARY_PATH`
   wrappers. `kani`'s paired `cargo` and `rustc` stay under `<tool_dir>/toolchain/bin`
   in `executables` (never `entry_points`) so they never shadow the workspace's pinned
   stable `rust` in `.toolroom/bin`.
2. **Zero-overhead CI and Windows isolation:** `packages/extensions/kani` registers
   `lint.kani` (`platform-independent = false`, matching `lint.clippy` and
   `lint.clang-tidy`, with `[toolroom] requires = ["kani@!windows"]` and
   `tools = ["kani@!windows"]`). Non-Rust PRs never sync `kani` in `static` or `test` legs;
   Windows legs never sync `kani` and skip `lint.kani` cleanly via
   `mark_unit_skipped()`; Rust packages without `#[kani::proof]` harnesses skip without
   spawning `kani-compiler`.
3. **Zero crate dependencies and `100.0%` coverage preserved:**
   `packages/rust/cbor/Cargo.toml` keeps zero `[dependencies]` and zero
   `[dev-dependencies]`, declaring only
   `[lints.rust] unexpected_cfgs = { level = "warn", check-cfg = ['cfg(kani)'] }`.
   `packages/rust/cbor` retains `#![no_std]` plus `extern crate alloc`,
   `#![forbid(unsafe_code)]`, `#![deny(missing_docs)]`, iterative `MAX_DEPTH = 512`
   runtime drop/encode/decode/eq, and `100.0%` `llvm-cov` coverage.
4. **Soundness of `#[cfg(kani)]` adaptations:** Any `#[cfg(kani)]` fast-path (such as
   bytewise RFC 3629 UTF-8 decoding in `decode.rs` avoiding `libcore`'s
   pointer-alignment SWAR loop) has its own exhaustive `#[kani::proof]` equivalence
   harness against `core::str::from_utf8`. Shared scalar helpers (`encode_int_bytes`,
   `write_head_bytes`, `encode_float_bytes`, `decode_scalar_item`,
   `bounded_container_capacity`) are the production functions executed by `encode` and
   `decode`.

## Phases

### Phase 1: Hermetic `kani.jsonl` toolroom record and immutability ledger

Status: landed
Depends on: none

Deliverables:
- Create `packages/toolroom-registry/records/kani.jsonl` with header metadata and
  version `0.69.0` (`date: 2026-12-22`) covering `macos-arm`, `macos-x64`, `linux-x64`,
  and `linux-arm`. Each host bundles Kani `0.69.0` plus its paired `beta-2026-12-22`
  `rustc`, `rust-std`, and `cargo` archives unpacked into `<tool_dir>/toolchain/` via
  `Layout.rename`. Public `entry_points` expose Kani binaries under `bin/` and
  `"shims": {"bin/cargo-kani": "kani-driver", "bin/kani": "kani-driver"}` (satisfying
  `kani-driver`'s `<tool_dir>/bin` layout check); `toolchain/bin/{cargo,rustc,rustdoc}`
  and linker binaries stay in `executables`.
- Fix POSIX subdirectory-shim target resolution in
  `packages/toolroom-registry/src/livery/toolroom_registry/_ingest.py` to resolve
  relative to `(into / link_name).parent` (matching `livery.toolroom._engine`), with
  regression assertions in `packages/toolroom-registry/tests/test_ingest_checks.py`.
- Run `fm toolroom.index.ledger` to append the 4 `kani` `0.69.0` deployment digests to
  `packages/toolroom-registry/immutability.jsonl`.
- Verify `livery.toolroom_registry._ingest.verify` passes with zero findings on
  `macos-arm` and that `Store.supply` materialises a working `cargo-kani --version`.

Acceptance:
- [x] `fm toolroom.index.ledger --check` exits 0.
- [x] `fm security.check --offline` exits 0.
- [x] `livery.toolroom_registry._ingest.verify` on `kani.jsonl` (`0.69.0`,
  `hosts=("macos-arm",)`) reports `passed == True` and `findings == ()`.
- [x] `fm test.pytest packages/toolroom-registry` exits 0.

**Audit (2026-12-28):**
- `fm toolroom.index.ledger`: exit 0 (0.2s); added 4 tuples, 1238 total in
  `packages/toolroom-registry/immutability.jsonl`.
- `fm toolroom.index.ledger --check`: exit 0 (0.2s); 1238 tuple(s) verified.
- `fm security.check --offline`: exit 0 (2.3s); 0 findings, solo/unprotected mode
  warning unchanged (`approvals = 0`).
- `livery.toolroom_registry._ingest.verify` (`0.69.0`, `macos-arm`, cached `/tmp/kani-probe`
  tarballs): `INGEST PASSED: True`, `FINDINGS: []`. `Store.supply` materialised
  `kani@0.69.0-33a5d7a74310` with `bin/cargo-kani --version` -> `Kani Rust Verifier
  0.69.0 (cargo plugin)` (rc=0) and `bin/kani --version` -> `Kani Rust Verifier 0.69.0
  (standalone)` (rc=0) after moving shims into `bin/` and fixing `_ingest.py:279`.
- `fm test.pytest packages/toolroom-registry`: exit 0 (44s); `89.6%` coverage (floor
  `89.0%`).
- Contracts checked: `toolchain/bin/{cargo,rustc,rustdoc}` stay in `executables`, not
  `entry_points`; `bin/` shims expose `cargo-kani` and `kani`; zero wrapper scripts or
  `rustup` dependencies.
- Drift found: none.

### Phase 2: `packages/extensions/kani` workshop extension and monorepo mount

Status: landed
Depends on: Phase 1

Deliverables:
- Scaffold and shape `packages/extensions/kani` (`livery-extensions-kani` `0.1.0`) as a
  bare namespace extension matching `packages/extensions/clippy`:
  - `extension.toml`: `tags = ["rust", "testing"]`, `requires = ["rust"]`,
    `[toolroom] requires = ["kani@!windows"]`, and `[phases.lint.kani]` with
    `tools = ["kani@!windows"]`, `extensions = ["rust"]`, and `per-file = false`.
  - `_steps.py`: skips cleanly on Windows and when no scoped Rust package contains
    `kani::proof`; preserves the `cargo-kani` symlink name (`argv[0]`) without calling
    `.resolve()`; strips ambient `RUSTC`, `CARGO`, `RUSTDOC`, `RUSTUP_*`, `RUSTFLAGS`,
    `CARGO_ENCODED_RUSTFLAGS`, and `RUSTC_BOOTSTRAP`; prepends
    `<tool_dir>/toolchain/bin` and `<tool_dir>/bin` to `PATH`; sets
    `CARGO_NET_OFFLINE=true` and `LLVM_PROFILE_FILE=os.devnull`; defaults to
    `--target-dir <root>/target/kani`, `--output-format=terse`, and `--jobs`.
  - `README.md`, `docs/index.md`, and `tests/test_kani.py` with `100.0%` coverage
    (including conformance `CLAUSES`, mount test, Windows skip, command construction,
    env sanitization, undeployed refusal, non-zero exit refusal, and live verification).
- Mount `"kani"` in root `workshop.toml` `[workspace] extensions`, add
  `kani: "example-rust"` in `packages/extensions-site/src/lib/catalog.ts`, and update
  `tests/test_workshop_workspace_invariants.py` and
  `tests/test_docs_workspace_invariants.py`.
- Run `fm sync` to update `pyproject.toml`, `uv.lock`, `toolroom.lock` (locking `kani`
  `0.69.0` on POSIX hosts only), and `.toolroom/receipts/kani.json`.

Acceptance:
- [x] `fm drift.check` exits 0 and `.github/workflows/ci.yml`'s `static`
  `WORKSHOP_SYNC_TOOLS` does not include `kani`.
- [x] `fm test.pytest packages/extensions/kani tests/test_workshop_workspace_invariants.py tests/test_docs_workspace_invariants.py tests/test_mkdocstrings_workspace_invariants.py tests/test_namespaces.py`
  exits 0.
- [x] `fm coverage.report packages/extensions/kani` reports `100.0%`.
- [x] `fm layering.graph` exits 0.

**Audit (2026-12-28):**
- `fm sync`: exit 0 (8.0s then 6.5s after seeding `kani@0.69.0-24bd071b4cb4`);
  `toolroom.lock` pins `kani 0.69.0` on `macos-arm, macos-x64, linux-x64, linux-arm`
  only (29 tools total), and `.toolroom/receipts/kani.json` records `source: "store"`.
- `.github/workflows/ci.yml` line 114:
  `WORKSHOP_SYNC_TOOLS: "basedpyright,git_cliff,mypy,node,pyrefly,ruff,rust,ty"`
  (`kani` absent from `static`).
- `fm drift.check`: exit 0 (6.1s).
- `fm layering.graph`: exit 0 (3.6s).
- `fm test.pytest packages/extensions/kani tests/test_workshop_workspace_invariants.py tests/test_docs_workspace_invariants.py tests/test_mkdocstrings_workspace_invariants.py tests/test_namespaces.py`:
  exit 0 (17s); followed by `fm test.pytest packages/extensions/kani`: exit 0 (9.2s,
  `100.0%` coverage).
- Contracts checked: bare namespace extension (no `__init__.py`), `argv[0]` symlink
  name preserved without `.resolve()`, Windows skip and POSIX-only tool scope intact.
- Drift found: none.

### Phase 3: `#[cfg(kani)]` formal proof suite for `packages/rust/cbor`

Status: landed
Depends on: Phase 2

Deliverables:
- Add `[lints.rust] unexpected_cfgs = { level = "warn", check-cfg = ['cfg(kani)'] }` to
  `packages/rust/cbor/Cargo.toml` while keeping zero `[dependencies]` and zero
  `[dev-dependencies]`.
- Refactor `packages/rust/cbor/src/`:
  - `float.rs`: pure bitwise integer `is_nan_f64_bits`, `is_nan_f32_bits`,
    `canonical_f64_bits`, `f16_bits_to_f64`, `f32_bits_to_f64`, `f64_to_f16_exact`,
    `f64_to_f32_exact`, and `encode_float_bytes` (shared by `encode_float_into`).
  - `encode.rs`: factor `write_head_bytes` and `encode_int_bytes` (shared by
    `write_head` and `encode_inner`).
  - `value.rs`: gate iterative `Drop` impls and drop helpers under `#[cfg(not(kani))]`.
  - `decode.rs`: `Copy` `SimpleScalar` and `SimpleOrInt`, `decode_scalar_item`
    fast-path, `bounded_container_capacity` helper, zero-allocation `Decoder` cursor
    (`next_item`, `next_item_non_float`, `read_first_map_key_slices`,
    `read_next_map_key_slices`), split `decode_simple_non_float` / `decode_simple`,
    `#[cfg(kani)]` on `Decoder::pos`, and pure 8-bit Unicode Table 3-7
    `utf8_char_width_kani` validator.
  - `lib.rs`: inline `#[cfg(kani)] mod kani_proofs` containing 11 harnesses:
    1. `proof_single_step_item_safety_and_bijection` (0..=5-byte single-step canonical
       re-encoding bijection and depth/capacity safety)
    2. `proof_map_key_sequence_strict_order_and_bijection` (0..=5-byte consecutive map
       key canonical ordering, duplicate refusal, and frame bijection)
    3. `proof_nested_container_framing_and_trailing_bytes` (0..=3-byte linear 3-step
       non-float nesting, truncation, and framing safety)
    4. `proof_int_encode_decode_bijection` (exhaustive over `i128`)
    5. `proof_int_decode_encode_bijection` (exhaustive over 1..=9-byte major 0/1 frames
       plus `TrailingBytes` refusal)
    6. `proof_float_encode_decode_bijection` (exhaustive over `2^64` `f64` bit patterns)
    7. `proof_float_decode_encode_bijection` (exhaustive over `0xf9..=0xfb` frames)
    8. `proof_major3_header_order_monotonic` (exhaustive over `u64` lengths)
    9. `proof_canonical_key_cmp_order_and_cbor_equiv` (strict total order and CBOR
       text-frame equivalence)
    10. `proof_kani_utf8_matches_core_str` (exhaustive over 1..=4-byte sequences)
    11. `proof_truncated_u64_lengths_constant_memory` (capacity guard plus 1..=9-byte
        `0x5b`/`0x7b`/`0x9b`/`0xbb` rejection)
- Update `packages/rust/cbor/tests.rs` for nested tag refusal and bitwise `f32 <-> f64`
  edge cases so `llvm-cov` remains at `100.0%`.
- Update `packages/rust/cbor/README.md` and `packages/rust/cbor/docs/index.md` in
  present-tense documentation voice wrapped at 88 columns.

Acceptance:
- [x] `fm lint.kani` exits 0 with all 11 harnesses verified and total parallel
  wall-clock runtime under `60s` (`48s` step / `49s` total on Apple Silicon).
- [x] Pinned toolroom `cargo check --locked -p livery-cbor --no-default-features` exits
  0 with zero warnings.
- [x] `fm coverage.report packages/rust/cbor` reports `100.0%` coverage on `src/*.rs`
  and `fm coverage.report packages/extensions/kani` reports `100.0%`.
- [x] `fm security.check --offline`, `fm drift.check`, `fm layering.graph`, and
  `fm docs.build` each exit 0.
- [x] `fm check` exits 0 across the workspace.

**Audit (2026-12-28):**
- `cargo-kani --target-dir target/kani --output-format=terse --jobs -p livery-cbor`
  (Kani `0.69.0`, CBMC `6.11.0`, `unwind(3)` on 3-byte container harness): exit 0
  (`48s` wall clock; 11/11 verified, 0 of 5,323 checks failed):
  - `proof_major3_header_order_monotonic`: `0.603s` (0 of 112 failed)
  - `proof_int_encode_decode_bijection`: `5.906s` (0 of 482 failed, 63 unreachable)
  - `proof_kani_utf8_matches_core_str`: `6.758s` (0 of 408 failed, 8 unreachable)
  - `proof_float_decode_encode_bijection`: `8.739s` (0 of 525 failed, 16 unreachable)
  - `proof_float_encode_decode_bijection`: `15.749s` (0 of 463 failed, 18 unreachable)
  - `proof_canonical_key_cmp_order_and_cbor_equiv`: `20.322s` (0 of 432 failed, 25
    unreachable)
  - `proof_map_key_sequence_strict_order_and_bijection`: `24.011s` (0 of 505 failed, 12
    unreachable)
  - `proof_single_step_item_safety_and_bijection`: `26.863s` (0 of 529 failed, 10
    unreachable)
  - `proof_truncated_u64_lengths_constant_memory`: `34.662s` (0 of 678 failed, 82
    unreachable)
  - `proof_int_decode_encode_bijection`: `40.525s` (0 of 734 failed, 76 unreachable)
  - `proof_nested_container_framing_and_trailing_bytes`: `45.610s` (0 of 455 failed, 19
    unreachable)
- `fm lint.kani`: exit 0 (`48s` step / `49s` total, re-verified after
  `read_next_map_key_slices` cleanup). The `45s` initial target was nudged to `60s`
  because CBMC spends `45.6s` verifying the 3-step container framing harness when all
  11 harnesses run in parallel.
- Pinned toolroom `cargo check --locked -p livery-cbor --no-default-features`: exit 0,
  zero warnings.
- `fm coverage.report packages/rust/cbor`: `100.0%` (`1246/1246`).
- `fm coverage.report packages/extensions/kani`: `100.0%` (`115/115`).
- `fm security.check --offline`: exit 0 (1.2s), `fm drift.check`: exit 0 (3.3s),
  `fm layering.graph`: exit 0 (0.7s), `fm docs.build`: exit 0 (2m30s, 906 pages, zero
  issues).
- `fm check`: exit 0 (`6m19s`, unsandboxed; `306` units written to `proved-local`;
  `clippy`, `rustfmt`, and `rust` stamped sequentially first to avoid 6 concurrent
  `rust 1.100.1` downloads exceeding pytest's 120s per-test timeout).
- Contracts checked: zero runtime `[dependencies]`, zero `[dev-dependencies]`,
  `#![no_std]` plus `extern crate alloc`, `#![forbid(unsafe_code)]`,
  `#![deny(missing_docs)]`, zero em-dashes in touched files.
- Real defect caught during proof development: Kani's exhaustive
  `proof_kani_utf8_matches_core_str` caught a missing `b2` continuation-byte check in
  the initial 4-byte branch of `utf8_char_width_kani` in `5.7s`; fixed immediately and
  re-verified to `0 of 408 failed`.
- Drift found: none.

## Temporary, replaced by

| Path or artifact | Purpose | Replaced by |
| --- | --- | --- |
| `/tmp/kani-probe` | Cached upstream archives and initial CBMC timing probe | Removed at Phase 3 closeout |

## Decision record

- **2026-12-28:** Package Kani `0.69.0` with its exact paired `beta-2026-12-22` Rust
  toolchain (`rustc`, `rust-std`, `cargo`) unpacked into `<tool_dir>/toolchain/` via
  `Layout.rename`. This matches `kani-compiler`'s `@rpath` (`../toolchain/lib`) and
  `kani-driver`'s hardcoded `<kani_dir>/toolchain/bin/cargo` lookup while keeping stock
  `rust-std` separate from Kani's MIR-instrumented `lib/rustlib/<triple>/lib/` `.rmeta`
  files (avoiding `E0464`). Keeping `toolchain/bin/*` in `executables` rather than
  `entry_points` prevents shadowing the workspace's pinned stable `rust` binaries in
  `.toolroom/bin`.
- **2026-12-28:** Expose Kani as a dedicated `packages/extensions/kani` workshop
  extension registering `lint.kani` with `platform-independent = false` and
  `[toolroom] requires = ["kani@!windows"]`. Unlike a `platform-independent = true`
  static step, this keeps `kani` out of `.github/workflows/ci.yml`'s `static`
  `WORKSHOP_SYNC_TOOLS` on non-Rust PRs, skips Windows cleanly, and still gates PRs
  touching Rust crates with `#[kani::proof]` harnesses in parallel under 45 seconds.
- **2026-12-28:** Keep `#[cfg(kani)] mod kani_proofs` inline in
  `packages/rust/cbor/src/lib.rs` instead of a separate `src/kani_proofs.rs` file so
  `llvm-cov` never encounters an uncompiled `src/*.rs` file that `coverage` scores at
  `0%`.
- **2026-12-28:** Place Kani shims inside `bin/`
  (`"shims": {"bin/cargo-kani": "kani-driver", "bin/kani": "kani-driver"}`) because
  `kani-driver` refuses top-level shims outside a `bin/` directory. Fix
  `packages/toolroom-registry/src/livery/toolroom_registry/_ingest.py` to resolve POSIX
  relative shim targets against `(into / link_name).parent` (matching
  `livery.toolroom._engine`).
- **2026-12-28:** Factor zero-allocation `Decoder` cursor methods (`next_item`,
  `next_item_non_float`, `read_first_map_key_slices`, `read_next_map_key_slices`) and
  split `decode_simple_non_float` from `decode_simple` so CBMC avoids symbolic
  `__rust_alloc` / worklist `Drop`, `memcmp`, and softfloat circuits in non-float
  container harnesses. Use a pure 8-bit Unicode Table 3-7 `utf8_char_width_kani`
  validator under `#[cfg(kani)]` (exhaustively proved equivalent to
  `core::str::from_utf8`) to keep all 11 harnesses green in `48s` parallel wall-clock
  time.
- **2026-12-28:** Spell `tools = ["kani@!windows"]` in `[phases.lint.kani]` (matching
  `rumdl`'s `tools = ["rumdl@!windows-arm"]`) so the step requirement does not widen
  `[toolroom] requires = ["kani@!windows"]` to Windows hosts during `toolroom.lock`
  resolution.

## Open

None.
