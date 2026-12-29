# livery-cbor

Deterministic RFC 8949 section 4.2.1 CBOR codec for the Livery ecosystem.

`livery-cbor` encodes and decodes the strict CBOR subset where every value has one byte
sequence and every non-canonical encoding is refused:

- Integers from `-2^64` through `2^64 - 1` (major types 0 and 1).
- Byte strings (major type 2) and valid UTF-8 text strings (major type 3).
- Definite-length arrays (major type 4).
- Definite-length maps with unique, canonically sorted text keys (major type 5).
- `false`, `true`, and `null` (heads `0xf4`, `0xf5`, and `0xf6`).
- IEEE 754 floats in the shortest exact width of 16, 32, or 64 bits.

The crate uses `#![no_std]` with `alloc`, sets `#![forbid(unsafe_code)]`, and has zero
runtime dependencies.

## Usage

```toml
[dependencies]
livery-cbor = "0.2"
```

Disable default features for `no_std` targets such as `wasm32-wasip2`:

```toml
[dependencies]
livery-cbor = { version = "0.2", default-features = false }
```

```rust
use livery_cbor::{Map, Value, decode, encode, encoded_len};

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

## Zero-allocation streaming

`Reader<'a>` decodes directly from a borrowed byte slice with zero heap allocations,
returning `&'a [u8]` and `&'a str` slices in place. `ArrayReader` and `MapReader`
validate definite counts, canonical map-key ordering, duplicate keys, and `MAX_DEPTH`
without allocating. `read_raw_item` and `skip_item` validate arbitrary nested items
using a fixed stack array.

`Writer<'a>` streams deterministic CBOR into a caller-owned `Vec<u8>` with zero heap
allocations when preallocated, enforces canonical map-key ordering by tracking byte
offsets inside the output buffer, validates raw splices via `Reader`, and truncates
back to its checkpoint on any error.

## Limits and errors

Encoding, length measurement, decoding, equality, and drop run iteratively with explicit
stacks so containers near `MAX_DEPTH` (`512`) use constant call-stack space.
`encoded_len` performs zero heap allocations, and `encode` allocates the output buffer
once with exact capacity. Decoding caps upfront byte, text, array, and map allocations
by remaining unconsumed input bytes so truncated 64-bit length prefixes fail immediately
in constant memory.

`CodecError::code()` returns a closed `snake_case` machine-readable code mapping 1:1 to
each variant, `CodecError::offset()` reports the offending byte offset when applicable,
and `Display` formats a descriptive diagnostic tailored to the offending input data.

## Formal verification

The crate embeds 16 `#[cfg(kani)]` bounded model-checking proofs in `src/lib.rs`, run
by `fm lint.kani`:

- Exhaustive integer range and shortest-head bijection over `i128` and 1..=9-byte
  major 0 and major 1 frames, including `TrailingBytes` rejection.
- Exhaustive IEEE 754 shortest-width, signed-zero, and canonical-`NaN` bijection over
  all `2^64` `f64` bit patterns and `0xf9..=0xfb` frames.
- Canonical map-key comparator strict total order and CBOR major-3 frame equivalence,
  including header monotonicity across all `u64` byte lengths.
- Equivalence between the `#[cfg(kani)]` bytewise Unicode Table 3-7 UTF-8 validator and
  `core::str::from_utf8` over 1..=4-byte sequences.
- Constant-memory rejection of truncated 64-bit length headers (`0x5b`, `0x7b`, `0x9b`,
  `0xbb`), 0..=5-byte single-step canonical bijection, consecutive map-key strict
  ordering and duplicate refusal, and 0..=3-byte nested container framing and
  truncation safety.
- Equivalence between `encoded_len` and `write_head_bytes`, `encode_int_bytes`, and
  `encode_float_bytes` across `u64`, `i128`, all `2^64` `f64` bit patterns, booleans,
  and `null`.
- `Writer` (using a stack-backed `#[cfg(kani)]` sink) equivalence across `null`,
  booleans, `u64`, `i64`, `i128`, and all `2^64` `f64` bit patterns, plus `Writer` to
  `Reader` round-trips over 0..=3-byte byte strings.
- Canonical validation of 0..=4-byte non-float `Reader::read_raw_item` slices and
  2-entry `MapWriter` canonical ordering, rollback on duplicate or unsorted 0..=2-byte
  ASCII keys, and exact canonical map-frame output.
