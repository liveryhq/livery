# livery-cbor

A CBOR encoder and decoder where every value has exactly one encoding. Equal values
always produce the same bytes, and the decoder refuses any other spelling of them.

[CBOR](https://cbor.io) is a compact binary format with a data model close to JSON's,
plus byte strings. Ordinary CBOR lets a writer choose: the number 1 can take one byte
or nine, and map keys can come in any order. That is a problem when you hash or sign
the result, because the same data can then have many hashes. This crate removes the
choice, following the deterministic encoding rules of
[RFC 8949, section 4.2.1](https://www.rfc-editor.org/rfc/rfc8949.html#section-4.2.1).

## When to use it

It fits when you need to:

- **hash or sign structured data**, or use it as a cache key
- **compare two values by comparing their bytes**
- **decode input you don't trust**, with limits on nesting and memory use
- **encode or decode without an allocator**, on embedded targets or in hot code

It is the wrong tool for reading CBOR that other software produced without these
rules. It refuses tags, indefinite lengths and map keys that aren't text, so it cannot
read formats that need them, such as COSE. It also has no `serde` support: you build
values or write fields yourself.

## Install

```toml
[dependencies]
livery-cbor = "0.4"
```

## Example

Build a value, encode it and decode it again:

```rust
use livery_cbor::{Map, Value, decode, encode};

fn main() -> Result<(), livery_cbor::CodecError> {
    let mut package = Map::new();
    package.insert("version", Value::from(3));
    package.insert("name", Value::from("demo"));
    let package = Value::Map(package);

    // The order of the inserts makes no difference to the bytes.
    let bytes = encode(&package)?;
    assert_eq!(decode(&bytes)?, package);

    // The number 1 spelled in two bytes instead of one is refused.
    let error = decode(&[0x18, 0x01]).unwrap_err();
    assert_eq!(error.code(), "not_shortest_form");
    assert_eq!(error.offset(), Some(0));
    Ok(())
}
```

## Encoding without building a value first

`Value` is the easy way in. When you know the shape of your data, `Writer` and `Reader`
skip the intermediate tree. They work on byte slices you own and never allocate:

```rust
use livery_cbor::{CodecError, Reader, Writer};

fn main() -> Result<(), CodecError> {
    let mut buffer = [0_u8; 64];
    let mut writer = Writer::new_slice(&mut buffer);
    writer.write_map(2, |map| {
        map.write_str("name", "demo")?;
        map.write_u64("version", 3)
    })?;
    let length = writer.finish()?;

    let mut reader = Reader::new(&buffer[..length]);
    let mut map = reader.read_map()?;
    while let Some((key, value)) = map.next_entry()? {
        match key {
            "name" => assert_eq!(value.read_str()?, "demo"),
            "version" => assert_eq!(value.read_u64()?, 3),
            _ => value.skip()?,
        }
    }
    map.finish()?;
    reader.finish()
}
```

Write map keys in canonical order: shorter keys first, and keys of the same length in
byte order. The writer returns an error if they are out of order.
`is_canonical_key_order` checks a list of keys at compile time.

## Which type to use

| You want to | Use |
| --- | --- |
| Build or inspect a value in memory | `Value` and `Map`, with `encode` and `decode` |
| Write fields one by one | `Writer` |
| Read fields one by one, borrowing text and bytes from the input | `Reader` |
| Visit any document as a flat list of tokens | `WalkReader` |
| Produce the bytes of a constant at compile time | `ConstWriter` |

## What it can represent

- integers from -2^64 to 2^64 - 1
- floats, byte strings and UTF-8 text
- arrays, and maps with text keys that are unique
- `true`, `false` and `null`

Integers and floats are different values, so `1` and `1.0` have different bytes, and so
do `0.0` and `-0.0`. Every NaN is written as the same three bytes.

## Features

| Feature | What it adds | Turn it off when |
| --- | --- | --- |
| `std` (default) | Turns on `alloc` | You build for a target without the standard library |
| `alloc` | `Value`, `Map`, `encode`, `decode`, and writing to a `Vec` | There is no allocator |

With `default-features = false`, `Reader`, `WalkReader`, `Writer::new_slice` and
`ConstWriter` still work.

## Good to know

- Containers can be nested 512 deep. Anything deeper is an error, never a stack
  overflow.
- A length in the input that is larger than the input itself is refused before any
  memory is reserved for it.
- `CodecError::code` returns a fixed name for each kind of error, which is safe to
  match on or log. `CodecError::offset` says where in the input it happened.
- The crate has no dependencies and no `unsafe` code. Parts of the encoder and decoder
  are checked with the [Kani](https://model-checking.github.io/kani/) model checker.
- The format has a
  [specification](https://github.com/liveryhq/livery/tree/main/packages/rust/cbor/spec)
  with test vectors for other implementations.

## License

MIT or Apache-2.0, at your option.
