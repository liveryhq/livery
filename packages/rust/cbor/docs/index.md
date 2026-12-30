# livery-cbor

Deterministic RFC 8949 section 4.2.1 CBOR codec for the Livery ecosystem.

## Value model

`Value` (enabled by `alloc`) models the strict CBOR subset without losing boundary
distinctions:

- `Value::Int(i128)` covers `-2^64 ..= 2^64 - 1` (`INT_MIN` through `INT_MAX`).
  Streaming APIs also expose `CborInt::Uint(u64)` and `CborInt::Nint(u64)` so callers
  and FFI bindings stay in native 64-bit registers on the hot path.
- `Value::Float(f64)` keeps floats distinct from integers (`1` vs `1.0`), preserves
  `-0.0` (`f98000`) versus `+0.0` (`f90000`), encodes any `NaN` as `f97e00`, and
  refuses every other `NaN` bit pattern on decode.
- `Map` stores unique text keys sorted bytewise by encoded CBOR bytes (UTF-8 byte
  length first, then lexicographic UTF-8 bytes) using `canonical_key_cmp` (slice
  `memcmp` at runtime; `const_canonical_key_cmp` and `is_canonical_key_order` for
  `const` contexts). `Value` and `Map` expose zero-copy `into_bytes`, `into_text`,
  `into_array`, `into_map`, `TryFrom<Value>`, and `Map::into_entries` move extractors.
  `Map::from_iter` collects and sorts once in `O(n log n)` with last-wins deduplication.

Structural equality (`Value::eq`) treats `-0.0` and `+0.0` as unequal, treats `NaN`
values as equal to one another, keeps integers unequal to floats, and uses an inline
`16`-frame stack before spilling to a heap `Vec` for deeper trees.

## Features and dependencies

The crate enables `#![no_std]`, forbids `unsafe`, inherits workspace lints, enforces
`Send + Sync` on all public types at compile time, and has zero runtime dependencies:

- `default = ["std"]`
- `std = ["alloc"]`
- `alloc = []`: enables `Value`, `Map`, `Vec`-backed `Writer::new`, `encoded_len`,
  `encode`, `encode_into`, `encode_into_slice`, `decode`, and `Reader::read_value`.
- `default-features = false`: compiles on pure `core` with no global allocator
  (`Reader`, `ArrayReader`, `MapReader`, `WalkReader`, `Token`, `Writer::new_slice`,
  `ConstWriter`, `head_len`, `CborInt`, `CodecError`, `canonical_key_cmp`,
  `canonical_key_cmp_bytes`, and `is_canonical_key_order`).

```toml
[dependencies]
livery-cbor = { version = "0.3", default-features = false, features = ["alloc"] }
```

## Streaming cursors, slice buffers, and exact preallocation

- `encoded_len` measures any `Value` iteratively with a `16`-frame inline stack
  (spilling to `#[cold]` `MAX_DEPTH` when deeper), saturating `u64` accumulation checked
  against `isize::MAX`, and zero heap allocations.
- `encode` computes `encoded_len` once and allocates the output `Vec<u8>` with exact
  capacity (one allocation, zero reallocations). `encode_into_slice` writes directly
  into a caller-owned slice with zero heap allocations.
- `Reader<'a>`, `ArrayReader`, and `MapReader` parse and validate CBOR in place over
  `&'a [u8]` with zero heap allocations, borrowing `&'a [u8]`, `&'a [u8; N]`, and
  `&'a str` slices directly and exposing `offset()`, `read_cbor_int()`,
  `read_byte_array::<N>()`, `bounded_capacity()`, and (with `alloc`) `read_value()`.
- `WalkReader<'a, const CAP: usize = MAX_DEPTH>` emits flat `Token<'a>` events in a
  single non-recursive pass (using a `16`-frame inline stack and spilling only past depth
  `16`), implementing `Iterator` and `FusedIterator`.
- `Writer<'a>`, `ArrayWriter`, and `MapWriter` write canonical CBOR into either a
  caller-owned `Vec<u8>` (`Writer::new`) or fixed `&mut [u8]` (`Writer::new_slice`).
  `MapWriter` checks canonical key order before writing bytes and provides typed entry
  helpers (`write_u64`, `write_str`, `write_bytes`, `write_raw_entry`, `write_array`,
  `write_map`, etc.).
- `ConstWriter<const CAP: usize, const DEPTH: usize = 16>` and `const fn head_len`
  enable compile-time deterministic CBOR frame generation in `const` contexts with
  both atomic `try_*` APIs and chainable `finish_len` / `finish_array` builders.

`tests/zero_alloc.rs` asserts allocation counts using a `#[global_allocator]` wrapper,
and `tests/core_only.rs` exercises the allocator-free `core` surface.

## Iteration, bounds, and errors

`encode`, `encode_into`, `encode_into_slice`, `encoded_len`, `decode`, `read_raw_item`,
`skip_item`, `WalkReader`, `Value` equality, and `Value` drop run iteratively.
Encoding and decoding enforce `MAX_DEPTH` (`512`). Decoding tracks cumulative items owed
across all open containers so truncated length headers fail immediately and total
reserved container capacity stays strictly linear in the input length. Dropping flat
`Value::Map` instances allocates nothing.

`CodecError` is `#[non_exhaustive]`. `CodecError::code()` returns a closed
`snake_case` machine-readable code mapping 1:1 to each variant (including
`length_overflow`, `buffer_too_small`, and `unexpected_byte_length`),
`CodecError::offset()` reports the offending byte offset when applicable, and `Display`
renders a descriptive diagnostic tailored to the offending input data. On
`Writer::write_raw_item(raw)`, validation error offsets are relative to `raw` rather
than the destination buffer.

## Formal verification

The crate owns `spec/cbor.md` and `spec/vectors/cbor.json`. `src/lib.rs` defines 20
inline `#[cfg(kani)]` proofs executed by `fm lint.kani` with zero extra crate
dependencies:

- Integer range and shortest-head bijection across all `i128` values and 1..=9-byte
  major 0 and major 1 frames, including `TrailingBytes` rejection.
- IEEE 754 float shortest-width, signed-zero, and canonical-`NaN` bijection across all
  `2^64` `f64` bit patterns and `0xf9..=0xfb` frames.
- Strict total order of `canonical_key_cmp`, major-3 header monotonicity over `u64`
  lengths, encoded text-frame ordering equivalence, `canonical_key_cmp_bytes`
  equivalence on 0..=2-byte slices, and `is_canonical_key_order` equivalence over
  bounded 0..=2-byte ASCII keys.
- `CborInt` conversion parity (`as_i128`, `as_u64`, `as_i64`) across all `u64` values
  and `finalize_encoded_len` overflow boundary checks over all `u64` values.
- Equivalence between the `#[cfg(kani)]` bytewise Unicode Table 3-7 UTF-8 validator and
  `core::str::from_utf8` on 1..=4-byte sequences.
- Constant-memory capacity clamping and rejection of truncated 64-bit length prefixes
  (`0x5b`, `0x7b`, `0x9b`, `0xbb`), 0..=5-byte single-step canonical bijection,
  consecutive map-key strict ordering and duplicate refusal, and 0..=3-byte nested
  container framing and truncation safety.
- Equivalence between `encoded_len` and `write_head_bytes`, `encode_int_bytes`, and
  `encode_float_bytes` across `u64`, `i128`, all `2^64` `f64` bit patterns, booleans,
  and `null`.
- Production `Writer::new_slice` equivalence across `null`, booleans, `u64`, `i64`,
  `i128`, and all `2^64` `f64` bit patterns, `BufferTooSmall` bounds/rollback checks on
  0..=6-byte slices, and `Writer` to `Reader` round-trips over 0..=3-byte byte strings.
- Canonical validation of 0..=4-byte non-float `Reader::read_raw_item`,
  `Reader::read_byte_array::<2>`, and non-float/non-text 0..=3-byte single-step
  `WalkReader::<3>` progression, plus 2-entry
  `MapWriter` canonical ordering, rollback on duplicate or unsorted 0..=2-byte ASCII
  keys, and exact canonical map-frame output.
- `ConstWriter` equivalence across integer headers, all `2^64` `f64` bit patterns,
  `BufferTooSmall` atomicity, and 2-entry canonical map-key ordering/rollback.
