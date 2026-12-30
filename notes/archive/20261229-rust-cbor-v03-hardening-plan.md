# `livery-cbor` pure-`core` split, hardening, and `maturin`/PyO3 fast paths

Status: complete

Harden `livery-cbor` (`packages/rust/cbor`) ahead of `livery-os`,
`livery-strongroom`, and `livery-toolroom` (and their `maturin`/PyO3 bindings):
add a real pure-`core` / `alloc` / `std` feature hierarchy, mark `CodecError`
`#[non_exhaustive]`, remove hot-path stack-zeroing and heap allocations, add
slice-backed encoding, `WalkReader`, `CborInt`, and Strongroom/Toolroom
ergonomics, extend Kani formal verification, and record the integration playbook
in [20261229-rust-architecture-and-performance.md](../20261229-rust-architecture-and-performance.md).
Workflows follow
[20260830-development-workflows.md](../20260830-development-workflows.md).

## Ground-truth contracts (do not violate)

1. **Pure `#![no_std]`, zero `unsafe`, zero dependencies:** `livery-cbor` builds
   with `#![no_std]`, `#![forbid(unsafe_code)]`, `#![deny(missing_docs)]`, zero
   runtime `[dependencies]`, and zero `[dev-dependencies]`. With
   `default-features = false`, the crate compiles on pure `core` with zero
   allocator requirement (`alloc` enables `Value`, `Map`, `Vec`-backed encoding,
   and `decode`; `std` enables `alloc` plus stdlib integration).
2. **Single golden vector source of truth:** `packages/strongroom/spec/cbor.md`
   and `packages/strongroom/spec/vectors/cbor.json` remain the sole spec and
   vector corpus. `packages/rust/cbor` never duplicates `cbor.json`, and this
   plan does not touch `packages/strongroom/**`, `packages/toolroom/**`, or the
   sibling spec-freeze plan notes.
3. **Strict RFC 8949 section 4.2.1 fidelity and structured errors:** Canonical
   encoding, decoding, 65-bit integers (`-2^64 ..= 2^64 - 1`), shortest IEEE 754
   floats, signed zeros, canonical `NaN` (`f97e00`), length-first UTF-8 map-key
   ordering, duplicate rejection, and iterative `MAX_DEPTH = 512` bounds stay
   intact. `CodecError` is `#[non_exhaustive]` while `CodecError::code()` stays
   the closed `snake_case` machine-readable contract paired with rich
   data-tailored English `Display` diagnostics.
4. **Overflow-safe, zero-alloc hot paths, and `100.0%` coverage:** All length
   calculations accumulate in `u64` and check against `isize::MAX`. Depth `<= 16`
   traversals use inline stack arrays (`SMALL_DEPTH = 16`) with `#[cold]`
   `MAX_DEPTH = 512` fallback, zero heap allocations. All lines and branches
   stay at `100.0%` `llvm-cov` coverage and `fm lint.kani` stays green.
5. **Standalone bare `fm` and ASCII punctuation:** Every gate runs as standalone
   bare `fm -C=<worktree> ...`. Repository files use ASCII `-` (no em-dashes).

## Phases

### Phase 1: Pure-`core` / `alloc` split, hardening, fast paths, and Kani proofs

Status: landed
Depends on: none

#### Deliverables
- `packages/rust/cbor/Cargo.toml`: split features into `default = ["std"]`,
  `std = ["alloc"]`, `alloc = []`.
- `packages/rust/cbor/src/error.rs`: mark `CodecError` `#[non_exhaustive]`, add
  `LengthOverflow`, `BufferTooSmall`, and `UnexpectedByteLength` variants (with
  `code()`, `offset()`, and data-tailored `Display`), and add `CborInt`
  (`Uint(u64)` / `Nint(u64)` with `const` `as_i128`, `as_u64`, `as_i64`).
- `packages/rust/cbor/src/lib.rs`: add pure-`core` `const fn`
  `canonical_key_cmp_bytes`, `canonical_key_cmp`, and
  `is_canonical_key_order`, `SMALL_DEPTH = 16`, compile-time `Send + Sync`
  assertions, and gate `alloc`-dependent re-exports. Update Kani proofs to use
  production `Writer::new_slice` and add proofs for `canonical_key_cmp_bytes`,
  `is_canonical_key_order`, `CborInt`, `finalize_encoded_len`, `Writer::new_slice`
  bounds/rollback, `WalkReader::<3>`, and `Reader::read_byte_array::<2>`.
- `packages/rust/cbor/src/float.rs`: remove unused `encode_float_into` so
  `float.rs` compiles unconditionally on pure `core`.
- `packages/rust/cbor/src/encode.rs`: saturate `u64` length accumulation with
  `finalize_encoded_len`, two-tier `16 -> 512` stacks in `measure_at_depth` and
  `encode_valid_into_buf`, `encode_into_slice`, and `encode_valid_into_slice`.
- `packages/rust/cbor/src/decode.rs`: preserve `CborInt` inside `SimpleOrInt`,
  compare map keys via `canonical_key_cmp_bytes` on UTF-8 bytes after full
  RFC validation, and factor `decode_item_at_depth` under `feature = "alloc"`.
- `packages/rust/cbor/src/reader.rs`: two-tier `16 -> 512` stack in
  `scan_raw_container`, add `Reader::offset`, `Reader::read_cbor_int`,
  `Reader::read_byte_array<const N: usize>`, `Reader::read_value` (`alloc`),
  matching `ArrayReader` helpers, `bounded_capacity` on `ArrayReader` and
  `MapReader`, and flat pure-`core` `WalkReader<'a, const CAP: usize = MAX_DEPTH>`
  yielding `Token<'a>`.
- `packages/rust/cbor/src/writer.rs`: replace Kani-only `Sink` with production
  `Sink::Slice` + `#[cfg(all(feature = "alloc", not(kani)))] Sink::Vec`, add
  `Writer::new_slice`, `bytes_written`, and `finish_len`, compare map keys via
  `canonical_key_cmp_bytes` before writing to `out`, document `write_raw_item`
  relative error offsets, and add typed entry helpers on `MapWriter`.
- `packages/rust/cbor/src/value.rs`: allocate `Value::drop` worklist lazily for
  flat maps, rewrite `Value::eq` / `Map::eq` iteratively with an inline `16`-frame
  stack (spilling to `Vec` above depth 16), and make `Map::from_iter`
  `O(n log n)` with last-wins deduplication.
- Tests: feature-gate `tests/vectors.rs`, `tests/differential_python.rs`,
  `tests/zero_alloc.rs`, and `tests/properties.rs`; expand `vectors.rs` and
  `zero_alloc.rs` for `WalkReader`, `Writer::new_slice`, `encode_into_slice`,
  `MapWriter` typed helpers, `Value::eq`, and flat `Value::Map` drop; add
  `tests/core_only.rs`; update `src/tests.rs` for pure-`core` and deep
  (`> 16`) coverage.

#### Acceptance
- [x] `fm -C=/Users/willem/.local/share/footman/worktrees/livery/feat-cbor-v03-hardening build.cargo -- --no-default-features` exits 0 (`1.0s`).
- [x] `fm -C=/Users/willem/.local/share/footman/worktrees/livery/feat-cbor-v03-hardening build.cargo -- --no-default-features --features alloc` exits 0 (`1.3s`).
- [x] `fm -C=/Users/willem/.local/share/footman/worktrees/livery/feat-cbor-v03-hardening test.nextest -- --no-default-features` exits 0 (`3.9s`).
- [x] `fm -C=/Users/willem/.local/share/footman/worktrees/livery/feat-cbor-v03-hardening lint.clippy` exits 0 (`0.9s`).
- [x] `fm -C=/Users/willem/.local/share/footman/worktrees/livery/feat-cbor-v03-hardening lint.rustdoc` exits 0 (`0.3s`).
- [x] `fm -C=/Users/willem/.local/share/footman/worktrees/livery/feat-cbor-v03-hardening lint.kani` exits 0 (19/19 proofs pass in `1m18s` solo warm).
- [x] `fm -C=/Users/willem/.local/share/footman/worktrees/livery/feat-cbor-v03-hardening coverage.report packages/rust/cbor` reports `100.0% (3480/3480) - no missing lines or branches`.

**Audit (2026-12-29):**
- Verified fresh in `/Users/willem/.local/share/footman/worktrees/livery/feat-cbor-v03-hardening`:
  - `build.cargo -- --no-default-features`: exit 0 (`1.0s`).
  - `build.cargo -- --no-default-features --features alloc`: exit 0 (`1.3s`).
  - `test.nextest -- --no-default-features`: exit 0 (`3.9s`).
  - `test.nextest`: exit 0 (`4.4s`, 18/18 passed across 6 binaries including `zero_alloc`, `vectors`, `properties`, `differential_python`, and `core_only`).
  - `coverage.report packages/rust/cbor`: `100.0% (3480/3480) - no missing lines or branches` (`0.4s`).
  - `lint.clippy`: exit 0 (`0.9s`); `lint.rustdoc`: exit 0 (`0.3s`); `format.rustfmt --fix`: exit 0 (`0.1s`).
  - `lint.kani`: exit 0 (`1m18s` solo warm, 19/19 proofs passing; tightened `proof_walk_reader_non_float_small` to single-step non-float/non-text `WalkReader::<3>` down from `5m03s` two-step).
- Contracts checked: pure `core` builds cleanly without `alloc`, `#![forbid(unsafe_code)]`, zero `[dependencies]` / `[dev-dependencies]`, `CodecError` `#[non_exhaustive]` with closed `.code()` contract, and single vector corpus `packages/strongroom/spec/vectors/cbor.json` untouched. No undeclared temporaries or drift found.

### Phase 2: Crate documentation and Strongroom/Toolroom + `maturin`/PyO3 playbook

Status: landed
Depends on: Phase 1

#### Deliverables
- `packages/rust/cbor/README.md` and `packages/rust/cbor/docs/index.md`: document
  the `std` / `alloc` / pure-`core` feature split, new streaming and
  slice-backed APIs, `#[non_exhaustive]` `CodecError` codes, two-tier stacks,
  `0.3` version examples, and updated 19-proof Kani inventory with exact bounds.
- `notes/20261229-rust-architecture-and-performance.md`: update Section 1's
  `livery-cbor` description and add Section 5 covering compile-time canonical
  key-order guards for Strongroom and Toolroom schemas, zero-copy digest/signature
  reads and stack-buffer control writes, and `maturin`/PyO3 (`abi3`) boundary
  patterns (`WalkReader` + `CborInt` decode fast paths, zero-copy `encode`
  scratch buffers, `py.detach` + `Send + Sync`, and `CodecError::code()` mapping).

#### Acceptance
- [x] `fm -C=/Users/willem/.local/share/footman/worktrees/livery/feat-cbor-v03-hardening docs.build` exits 0 (`2m39s`, 906 pages, No issues found).
- [x] `fm -C=/Users/willem/.local/share/footman/worktrees/livery/feat-cbor-v03-hardening layering.graph` exits 0 (`0.7s`).
- [x] `fm -C=/Users/willem/.local/share/footman/worktrees/livery/feat-cbor-v03-hardening drift.check` exits 0 (`4.2s`).
- [x] `fm -C=/Users/willem/.local/share/footman/worktrees/livery/feat-cbor-v03-hardening security.check --offline` exits 0 (`1.8s`, 0 findings).
- [x] `fm commit` affected gate exits 0 (including `lint.rumdl`, `lint.doclinks`, `lint.typos`, and `lint.kani`).
- [x] `git grep '—'` over touched files returns no matches.

**Audit (2026-12-29):**
- Verified `docs.build` (`2m39s`, 906 pages, `docs.rustdoc` API pages for `rust/cbor` rebuilt, No issues found), `layering.graph` (`0.7s`), `drift.check` (`4.2s`), `security.check --offline` (`1.8s`, 0 findings, solo/unprotected mode warning unchanged), and `git grep '—'` (exit 1, 0 matches).
- Sibling worktrees and `packages/strongroom/**`, `packages/toolroom/**`, and the two sibling spec-freeze plan notes remain untouched.

## Temporary, replaced by

None.

## Decision record

- **2026-12-29, Willem:** Approved all longevity, usefulness, accuracy,
  performance, and correctness improvements for `livery-cbor`, plus `maturin`/PyO3
  efficiency and integration notes for the upcoming `livery-strongroom` and
  `livery-toolroom` Rust crates.
- **2026-12-29:** Keep Strongroom/Toolroom + `maturin`/PyO3 guidance in
  [20261229-rust-architecture-and-performance.md](../20261229-rust-architecture-and-performance.md)
  to avoid conflicting with active sibling worktrees editing
  `notes/20261229-strongroom-architecture-and-spec-freeze-plan.md`,
  `notes/20261229-toolroom-architecture-and-spec-freeze-plan.md`,
  `packages/strongroom/**`, and `packages/toolroom/**`.
- **2026-12-29:** Record warm solo `fm lint.kani` at `1m18s` across 19 proofs
  (expanded from 16 proofs in `0.2.0`) after tightening
  `proof_walk_reader_non_float_small` to single-step non-float/non-text
  `WalkReader::<3>` (down from `5m03s`); Willem approved proceeding to commit,
  merge, and release `livery-cbor 0.3.0`.

## Open

None.
