# livery-cbor

A CBOR encoder and decoder for Rust where every value has exactly one encoding. Use it
for data you hash, sign or compare by its bytes.

Ordinary CBOR allows several encodings of the same value, so two programs can hold
equal data and compute different hashes. `livery-cbor` always writes the one encoding
that RFC 8949 section 4.2.1 defines, and its decoder refuses all others. If decoding
succeeds, encoding the result gives back the same bytes.

The strictness has a cost: tags, indefinite lengths and map keys that aren't text are
errors, so the crate cannot read arbitrary CBOR from other software.

## Choosing an interface

- **`Value`** holds a whole document in memory. Start here.
- **`Writer` and `Reader`** handle one field at a time on a slice you own, without
  allocating. Use them for fixed record types and large inputs.
- **`WalkReader`** turns any document into a flat list of tokens. Use it to convert to
  another representation.
- **`ConstWriter`** builds the bytes of a constant at compile time.

The [crate documentation](https://docs.rs/livery-cbor) has the installation steps,
examples and the full reference. [Verification](verification.md) is for people changing
the crate.
