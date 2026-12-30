# livery-cbor

Deterministic RFC 8949 section 4.2.1 CBOR codec for Python, compiled in Rust on top of
the `livery-cbor` crate with PyO3 (`abi3-py311` and free-threaded `gil_used = false`).

Every value in the deterministic subset has one canonical byte sequence, and decoding
refuses every non-canonical encoding.

```python
import livery.cbor as cbor

data = cbor.encode({"z": 1, "aa": [True, b"\x01\x02", -0.0]})
assert cbor.decode(data) == {"z": 1, "aa": [True, b"\x01\x02", -0.0]}

with cbor.Writer() as w:
    with w.write_map(2) as m:
        m.write_entry("z", 1)
        m.write_entry("aa", 2)
    raw = w.finish_raw()

with cbor.Reader(bytes(raw)) as r:
    with r.read_map() as m:
        assert list(m) == [("z", 1), ("aa", 2)]
```
