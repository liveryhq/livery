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
livery-cbor = "0.1"
```

Disable default features for `no_std` targets such as `wasm32-wasip2`:

```toml
[dependencies]
livery-cbor = { version = "0.1", default-features = false }
```

```rust
use livery_cbor::{Map, Value, decode, encode};

let mut map = Map::new();
map.insert("z", Value::from(1));
map.insert("aa", Value::from(2));

let bytes = encode(&Value::Map(map.clone())).unwrap();
assert_eq!(bytes, [0xa2, 0x61, 0x7a, 0x01, 0x62, 0x61, 0x61, 0x02]);
assert_eq!(decode(&bytes).unwrap(), Value::Map(map));
```

## Limits and errors

Encoding, decoding, equality, and drop run iteratively with explicit heap stacks so
containers near `MAX_DEPTH` (`512`) use constant call-stack space. Decoding caps
upfront byte, text, array, and map allocations by remaining unconsumed input bytes so
truncated 64-bit length prefixes fail immediately in constant memory.
