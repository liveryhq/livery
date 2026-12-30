# livery-cbor

Deterministic RFC 8949 section 4.2.1 CBOR codec for Python, compiled in Rust via PyO3
and `maturin` (`abi3-py311` and free-threaded Python with `gil_used = false`).

The canonical wire specification and golden vectors live with the underlying Rust crate
at `packages/rust/cbor/spec/cbor.md` and `packages/rust/cbor/spec/vectors/cbor.json`.

## One-shot API

Use [livery.cbor.encode][], [livery.cbor.decode][], [livery.cbor.encoded_len][],
[livery.cbor.encode_into][], and [livery.cbor.validate][] for standard serialization
and validation:

```python
import livery.cbor as cbor

payload = cbor.encode({"z": 1, "aa": [True, b"\x00", -0.0]})
assert cbor.encoded_len(cbor.decode(payload)) == len(payload)
cbor.validate(payload)
```

Exact Python types are enforced on encode (subclasses and mutable buffers are refused),
while [livery.cbor.decode][] and [livery.cbor.validate][] accept `bytes`, `bytearray`,
and `memoryview`.

## Pre-validated fragments and canonical key helpers

- [livery.cbor.Raw][] wraps a validated canonical CBOR item slice for safe splicing into
  [livery.cbor.encode][] or [livery.cbor.Writer][].
- [livery.cbor.canonical_key_cmp][], [livery.cbor.is_canonical_key_order][], and
  [livery.cbor.canonical_sort_keys][] expose RFC 8949 section 4.2.1 text-key ordering
  (UTF-8 byte length first, then lexicographic UTF-8 bytes).

## Streaming cursors

- [livery.cbor.Reader][], [livery.cbor.ArrayReader][], and [livery.cbor.MapReader][]
  stream and validate items incrementally, including exact-length byte reads via
  `read_bytes_exact(length)`.
- [livery.cbor.Writer][], [livery.cbor.ArrayWriter][], and [livery.cbor.MapWriter][]
  build canonical CBOR transactionally, validating map key order before mutating the
  output buffer and rolling back on count mismatch or exceptions.
