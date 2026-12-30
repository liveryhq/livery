# livery-cbor

Deterministic RFC 8949 section 4.2.1 CBOR codec for the Livery ecosystem.

`livery-cbor` encodes and decodes the strict CBOR subset where every value has one byte
sequence and every non-canonical encoding is refused:

- Integers from `-2^64` through `2^64 - 1` (major types 0 and 1, modeled as `i128` via
  `Value::Int(i128)` and `Token::Int(i128)`, with `read_u64`, `read_i64`, and
  `read_i128` on `Reader`).
- Byte strings (major type 2) and valid UTF-8 text strings (major type 3).
- Definite-length arrays (major type 4).
- Definite-length maps with unique, canonically sorted text keys (major type 5).
- `false`, `true`, and `null` (heads `0xf4`, `0xf5`, and `0xf6`).
- IEEE 754 floats in the shortest exact width of 16, 32, or 64 bits.

The crate is `#![no_std]`, sets `#![forbid(unsafe_code)]`, sets `#![deny(missing_docs)]`,
and has zero runtime dependencies.

## Features

- `default = ["std"]`
- `std = ["alloc"]`
- `alloc = []`: enables owned `Value`, `Map`, `Vec`-backed `Writer::new`,
  `encoded_len`, `encode`, `encode_into`, `encode_into_slice`, `decode`, and
  `Reader::read_value`.
- `default-features = false`: compiles on pure `core` with no allocator at all
  (`Reader`, `ArrayReader`, `MapReader`, `WalkReader`, `Token`, `Writer::new_slice`,
  `ConstWriter`, `head_len`, `CodecError`, `canonical_key_cmp`, and
  `is_canonical_key_order`).

```toml
[dependencies]
livery-cbor = "0.3"
```

Disable default features for bare-metal or allocator-free targets:

```toml
[dependencies]
livery-cbor = { version = "0.3", default-features = false }
```

Enable `alloc` without `std` for targets such as `wasm32-wasip2`:

```toml
[dependencies]
livery-cbor = { version = "0.3", default-features = false, features = ["alloc"] }
```

```rust
use livery_cbor::{Map, Value, decode, encode, encoded_len, is_canonical_key_order};

const _: () = assert!(is_canonical_key_order(&["z", "aa"]));

let mut map = Map::new();
map.insert("z", Value::from(1));
map.insert("aa", Value::from(2));

let value = Value::Map(map.clone());
let len = encoded_len(&value).unwrap();
let bytes = encode(&value).unwrap();
assert_eq!(bytes.len(), len);
assert_eq!(bytes, [0xa2, 0x61, 0x7a, 0x01, 0x62, 0x61, 0x61, 0x02]);
assert_eq!(decode(&bytes).unwrap(), Value::Map(map));
```

## Zero-allocation streaming and slice encoding

- `Reader<'a>` decodes directly from a borrowed byte slice with zero heap allocations,
  exposing `offset()`, `remaining_bytes()`, `read_u64()`, `read_i64()`, `read_i128()`,
  `read_byte_array::<N>()`, `read_raw()`, `skip()`, and (with `alloc`) `read_value()`.
  `ArrayReader` exposes `item()` and `next_item()`, `MapReader` exposes `next_entry()`,
  and both add `remaining()` and `bounded_capacity()` to cap caller-side
  `Vec::with_capacity` hints by remaining bytes.
- `WalkReader<'a, const CAP: usize = MAX_DEPTH>` emits flat `Token<'a>` events in a
  single non-recursive pass (using a `16`-frame inline stack and spilling only past depth
  `16`), exposes `remaining_bytes()`, implements `Iterator` and `FusedIterator` (stopping
  permanently after clean EOF or the first error), and avoids intermediate DOM allocation
  for FFI/Python decoders.
- `Writer<'a>` targets either a caller-owned `Vec<u8>` (`Writer::new`, with `alloc`) or
  a fixed `&mut [u8]` slice (`Writer::new_slice`, pure `core`), exposing
  `bytes_written()`, `finish() -> Result<usize, CodecError>`, `write_raw()`, and typed
  `MapWriter` entry helpers (`write_u64`, `write_str`, `write_bytes`,
  `write_raw_entry`, `write_array`, `write_map`, etc.). `MapWriter` checks canonical key
  order *before* writing into the destination buffer. Validation errors from
  `Writer::write_raw(raw)` report `CodecError::offset()` relative to `raw`, while
  `MapWriter` key-order errors report offsets within the destination buffer.
- `ConstWriter<const CAP: usize, const DEPTH: usize = 16>` builds deterministic CBOR
  frames at compile time inside `const` contexts (using `const fn head_len` and shared
  `const fn` primitives) with chainable builders finalized by `finish()` or
  `finish_array()`.
- `encode_into_slice(&value, &mut buf)` (with `alloc`) measures once and encodes
  directly into a caller-supplied slice with zero heap allocations.

## Limits, two-tier stacks, and errors

Encoding, length measurement, decoding, raw skipping, equality, and drop run iteratively
so containers near `MAX_DEPTH` (`512`) use constant call-stack space. `measure_at_depth`,
`encode_valid_into_buf`, `scan_raw_container`, `WalkReader`, and `Value::eq` use small
inline `16`-frame stacks (`SMALL_DEPTH`) and spill only for deeper nesting, avoiding
multi-kilobyte stack zeroing on shallow payloads. Container decoders track cumulative
unconsumed items owed across all open ancestor containers so nested truncated container
headers fail immediately and total reserved container capacity stays strictly linear in
the input length. `Value` provides zero-copy `into_bytes`, `into_text`, `into_array`,
`into_map`, and `TryFrom<Value>` move extractors alongside `Map::into_entries`. Length
accumulation saturates in `u64` and checks against `isize::MAX`. Dropping flat
`Value::Map` instances performs zero heap allocations. `Map::from_iter` sorts once in
`O(n log n)` with last-wins deduplication.

`CodecError` is `#[non_exhaustive]` while `CodecError::code()` provides a closed
`snake_case` machine-readable contract mapping 1:1 to every variant (including
`length_overflow`, `buffer_too_small`, and `unexpected_byte_length`).
`CodecError::offset()` reports the offending byte offset when applicable, and `Display`
formats a descriptive English diagnostic tailored to the offending input data.

## Formal verification

The crate owns the canonical specification (`spec/cbor.md`) and golden vector corpus
(`spec/vectors/cbor.json`) and embeds 20 `#[cfg(kani)]` bounded model-checking proofs
in `src/lib.rs`, run by `fm lint.kani`:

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
