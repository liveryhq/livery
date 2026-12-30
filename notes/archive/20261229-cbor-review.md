# CBOR review (`livery-cbor` and `livery.strongroom.cbor`)

Status: complete (`CBOR-1..3` landed in `76cb59b784`; `CBOR-4` superseded by replacing Python `livery.strongroom.cbor` with the `livery-cbor` maturin extension)

Verified against `main` at `3e0251fce2` (2026-12-29), after `livery-cbor 0.3.0`
(`c64e5d82ff`), Strongroom `layout = 1` spec freeze (`30b5f0b882`), and
Toolroom Phase 3 CBOR `Deployment.digest()` migration (`cbef7803d7`).

Scope:
- `packages/rust/cbor/` (`livery-cbor 0.3.0`: `#![no_std]`, `core`/`alloc`/`std`
  split, `Reader`, `WalkReader`, `Writer`, 19 Kani proofs, `100.0%` coverage)
- `packages/strongroom/src/livery/strongroom/cbor/` (Python reference codec)
- `packages/strongroom/spec/cbor.md`, `packages/strongroom/spec/errors.md`,
  `packages/strongroom/spec/vectors/cbor.json`, and
  `packages/strongroom/docs/cbor.md`

Both implementations pass 100% of the shared golden corpus and agree 1:1 on all
15 wire refusal codes. No RFC 8949 section 4.2.1 bijection or memory-safety
defects remain. Four spec, vector, and Python parity cleanups are still valid on
`main`.

---

## Still-valid findings

### 1. Temporary `"reason"` field still carried in `cbor.json` and asserted by Python vector tests (`CBOR-1`, Low)

- **Where:**
  - `packages/strongroom/spec/vectors/cbor.json` (all refusal entries)
  - `packages/strongroom/tests/test_strongroom_cbor_vectors.py:106`
  - `packages/rust/cbor/tests/vectors.rs:366-387`
  - `packages/strongroom/docs/cbor.md:96-97`
- **Verified state on `main`:**
  `notes/20261229-strongroom-architecture-and-spec-freeze-plan.md:380` listed
  `"reason"` in `Temporary, replaced by`, scheduled for removal once
  `packages/rust/cbor/tests/vectors.rs` asserted `CodecError::code()`.
  `vectors.rs:546, 553, 565, 575, 585, 590` now asserts `err.code()` across
  `decode`, `Reader`, `WalkReader`, `Writer`, and `encoded_len`, while keeping a
  fallback `expected_refusal_code` mapper (`:366-387`). Meanwhile,
  `test_strongroom_cbor_vectors.py:106` still enforces `assert "reason" in case`
  alongside `err.code == case["code"]`.
- **Fix:**
  Drop `"reason"` from every refusal entry in `cbor.json`, require `"code"`
  directly in `vectors.rs` and `test_strongroom_cbor_vectors.py` (retaining
  non-empty `str(err)` / `err.to_string()` assertions), and remove the temporary
  compatibility parenthetical in `packages/strongroom/docs/cbor.md:97`.

### 2. Interior whitespace in `cbor.json` hex literal and formatting glitches in `spec/cbor.md` (`CBOR-2`, Low)

- **Where:**
  - `packages/strongroom/spec/vectors/cbor.json:491`
  - `packages/strongroom/spec/cbor.md:106, 111-112`
- **Verified state on `main`:**
  Refusal vector `"id": "map-key-order-prefix"` (`cbor.json:491`) still carries
  `"hex": "a361610162616103626162 02"` with an interior space (`binascii.unhexlify`
  rejects it unless callers pre-strip whitespace, as `vectors.rs:238` and
  `test_strongroom_cbor_vectors.py:33` work around). `spec/cbor.md` also has
  interior spaces in `a26162016161 02` (`:111`) and `a26161016161 02` (`:112`),
  a non-ASCII ellipsis character on line 106, and its `Refusals` table
  (`:101-119`) lists only `Input | Rule` without the canonical `Code` column
  from `spec/errors.md`.
- **Fix:**
  Remove the interior spaces in `cbor.json:491` and `spec/cbor.md:111-112`,
  replace the non-ASCII ellipsis in `spec/cbor.md:106` with ASCII `...`, and add
  the closed `Code` column to `spec/cbor.md`'s refusal table.

### 3. Depth-513 (`max_depth_exceeded`) refusal missing from shared `cbor.json` vectors (`CBOR-3`, Low)

- **Where:**
  - `packages/strongroom/spec/cbor.md:63-65, 119`
  - `packages/strongroom/spec/vectors/cbor.json`
- **Verified state on `main`:**
  Rule 9 of `spec/cbor.md` mandates `MAX_DEPTH = 512` (`max_depth_exceeded` on
  depth 513). Both Python (`test_strongroom_cbor_codec.py`) and Rust (`packages/rust/cbor/tests/`)
  test depth 512 vs 513 in unit tests, but `cbor.json` has zero
  `max_depth_exceeded` refusal vector (even though 513 nested 1-element arrays
  plus `00` is a 514-byte hex string `("81" * 513) + "00"` that any conforming
  decoder must reject with `code == "max_depth_exceeded"`).
- **Fix:**
  Add a `depth-512` positive case (`("81" * 512) + "00"`) and a `depth-513`
  refusal case (`("81" * 513) + "00"`, `"code": "max_depth_exceeded"`) to
  `packages/strongroom/spec/vectors/cbor.json`.

### 4. Python `CodecError.__init__` does not validate `code` against a closed `CODES` tuple (`CBOR-4`, Low)

- **Where:**
  - `packages/strongroom/src/livery/strongroom/cbor/_codec.py:28-38`
  - `packages/rust/cbor/src/error.rs:193-239`
- **Verified state on `main`:**
  Rust `CodecError::code(&self) -> &'static str` is an exhaustive `match` over a
  closed enum (15 wire codes + 6 streaming/slice API codes), and Toolroom's
  `ToolroomError` subclasses validate `code in self.CODES` on construction.
  Python `cbor.CodecError.__init__(self, message: str, *, code: str = "invalid_cbor")`
  accepts any arbitrary string without checking membership in a closed
  `CBOR_ERROR_CODES` tuple (and `"invalid_cbor"` itself is a `FormatError` code
  in `spec/errors.md`, not a `cbor.CodecError` variant).
- **Resolution (2026-12-30):**
  No standalone Python edit needed: Python `livery.strongroom.cbor` is being
  replaced by the `maturin`/PyO3 extension backed by `livery-cbor`, whose
  `CodecError::code()` is already an exhaustive match over a closed enum.

---

## Resolved / superseded items verified on `main`

| Original Finding | Status on `main` (`3e0251fce2`) | Verification |
| --- | --- | --- |
| `docs/cbor.md` claiming everything in Strongroom hashes CBOR while objects hashed canonical JSON | **Fixed** | `_canonical.py` and `spec/canonical.md` deleted in Strongroom `layout = 1` (`30b5f0b882`); `SRT1`, `SRP1`, `SRV1`, `SRR1`, `SRA1`, and all control records encode deterministic CBOR. |
| Toolroom `Deployment.digest()` and `_components_digest()` still hashing canonical JSON | **Fixed** | Switched to `digest_of(cbor.encode(...))` and deleted `_canonical_json` in `cbef7803d7` (`packages/toolroom/src/livery/toolroom/_record.py`). |
| `livery-cbor 0.3.0` pure-`core` split, `WalkReader`, slice `Writer`, `#[non_exhaustive]` `CodecError`, and release tag | **Fixed** | Landed in `be2c8e81e9` and tagged/released at `c64e5d82ff` (`packages/rust/cbor/Cargo.toml` is `0.3.0`). |
