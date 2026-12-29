# livery-cbor

Deterministic RFC 8949 section 4.2.1 CBOR codec for the Livery ecosystem.

## Value model

`Value` models the strict CBOR subset without losing boundary distinctions:

- `Value::Int(i128)` covers `-2^64 ..= 2^64 - 1` (`INT_MIN` through `INT_MAX`).
- `Value::Float(f64)` keeps floats distinct from integers (`1` vs `1.0`), preserves
  `-0.0` (`f98000`) versus `+0.0` (`f90000`), encodes any `NaN` as `f97e00`, and
  refuses every other `NaN` bit pattern on decode.
- `Map` stores unique text keys sorted bytewise by encoded CBOR bytes (UTF-8 byte
  length first, then lexicographic UTF-8 bytes) using `canonical_key_cmp`.

Structural equality (`Value::eq`) treats `-0.0` and `+0.0` as unequal, treats `NaN`
values as equal to one another, and keeps integers unequal to floats.

## `no_std` and dependencies

The crate enables `#![no_std]` with `extern crate alloc`, forbids `unsafe`, and has
zero runtime dependencies. The default `std` feature gates `std::error::Error` for
`CodecError`.

```toml
[dependencies]
livery-cbor = { version = "0.1", default-features = false }
```

## Iteration and bounds

`encode`, `encode_into`, `decode`, `Value` equality, and `Value` drop run iteratively
with explicit heap stacks. Both encoding and decoding enforce `MAX_DEPTH` (`512`).
Decoding bounds upfront buffer and container allocations by remaining input length so
truncated 64-bit length headers fail immediately in constant memory.

## Formal verification

`src/lib.rs` defines 11 inline `#[cfg(kani)]` proofs executed by `fm lint.kani` with
zero extra crate dependencies:

- Integer range and shortest-head bijection across all `i128` values and 1..=9-byte
  major 0 and major 1 frames, including `TrailingBytes` rejection.
- IEEE 754 float shortest-width, signed-zero, and canonical-`NaN` bijection across all
  `2^64` `f64` bit patterns and `0xf9..=0xfb` frames.
- Strict total order of `canonical_key_cmp`, major-3 header monotonicity over `u64`
  lengths, and encoded text-frame ordering equivalence.
- Equivalence between the `#[cfg(kani)]` bytewise Unicode Table 3-7 UTF-8 validator and
  `core::str::from_utf8` on 1..=4-byte sequences.
- Constant-memory capacity clamping and rejection of truncated 64-bit length prefixes
  (`0x5b`, `0x7b`, `0x9b`, `0xbb`), 0..=5-byte single-step canonical bijection,
  consecutive map-key strict ordering and duplicate refusal, and 0..=3-byte nested
  container framing and truncation safety.
