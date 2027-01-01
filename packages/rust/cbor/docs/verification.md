# Verification

This page is for people changing `livery-cbor`. It lists what the test suite and the
model checker already establish, so a change that weakens one of these is visible.

## Specification and vectors

`spec/cbor.md` defines the format, and `spec/vectors/cbor.json` holds example values
with their expected bytes, plus byte sequences a decoder must refuse. Any
implementation of the format can run them.

`tests/zero_alloc.rs` counts heap allocations with its own global allocator, and
`tests/core_only.rs` uses only what is available without an allocator.

## Model-checking proofs

`src/lib.rs` contains 20 proofs for the [Kani](https://model-checking.github.io/kani/)
model checker. `fm lint.kani` runs them. A proof covers every input within the bounds
it names, and says nothing about larger inputs:

- Exhaustive integer range and shortest-head bijection over `i128` and 1..=9-byte
  major 0 and major 1 frames, including `TrailingBytes` rejection.
- Exhaustive IEEE 754 shortest-width, signed-zero, and canonical-`NaN` bijection over
  all `2^64` `f64` bit patterns and `0xf9..=0xfb` frames.
- Canonical map-key comparator strict total order, CBOR major-3 frame equivalence,
  header monotonicity across all `u64` byte lengths, `canonical_key_cmp` equivalence on
  0..=2-byte slices, and `is_canonical_key_order` equivalence across bounded 0..=2-byte
  ASCII keys.
- `finalize_encoded_len` overflow boundary checks across all `u64` magnitudes.
- Equivalence between the `#[cfg(kani)]` bytewise Unicode Table 3-7 UTF-8 validator and
  `core::str::from_utf8` over 1..=4-byte sequences.
- Constant-memory rejection of truncated 64-bit length headers (`0x5b`, `0x7b`, `0x9b`,
  `0xbb`), 0..=5-byte single-step canonical bijection, consecutive map-key strict
  ordering and duplicate refusal, and 0..=3-byte nested container framing and
  truncation safety.
- Equivalence between `encoded_len` and `write_head_bytes`, `encode_int_bytes`, and
  `encode_float_bytes` across `u64`, `i128`, all `2^64` `f64` bit patterns, booleans,
  and `null`.
- Production `Writer::new_slice` equivalence across `null`, booleans, `u64`, `i64`,
  `i128`, and all `2^64` `f64` bit patterns, `BufferTooSmall` boundary/rollback safety
  on 0..=6-byte slices, and `Writer` to `Reader` round-trips over 0..=3-byte byte
  strings.
- Canonical validation of 0..=4-byte non-float `Reader::read_raw`,
  `Reader::read_byte_array::<2>`, and non-float/non-text 0..=3-byte single-step
  `WalkReader::<3>` progression, plus 2-entry
  `MapWriter` canonical ordering, rollback on duplicate or unsorted 0..=2-byte ASCII
  keys, and exact canonical map-frame output.
- `ConstWriter` equivalence against integer headers, all `2^64` `f64` bit patterns,
  `BufferTooSmall` atomicity, and 2-entry canonical map-key ordering/rollback.
