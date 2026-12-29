# The CBOR codec

Deterministic CBOR: one value, one encoding, one name.

`livery.strongroom.cbor` encodes a value to the one byte sequence RFC
8949's core deterministic encoding requirements allow, over a
restricted subset, and decodes only that byte sequence. Everything the
store hashes and everything the fabric hashes goes through it, so an
object has exactly one name and a call has exactly one key. The codec
imports only the standard library, and importing the store does not
load it: reach it by its own path.

## Why CBOR

Content-addressed objects and signed envelopes need a strict two-way
bijection between canonical values and accepted byte sequences:

- `decode(encode(v)) == v` ensures two distinct values (such as `1` and
  `1.0`, or `-0.0` and `0.0`) never share a digest.
- `encode(decode(b)) == b` rejects every alternate encoding of the same
  value (such as non-shortest integer heads, widened floats, unsorted or
  duplicate map keys, or trailing bytes), preventing malleable signed
  envelopes and split-brain Merkle roots.

Other common formats fall short on one or more of those requirements:

| Format | Strength | Why it does not fit |
| --- | --- | --- |
| Canonical JSON (RFC 8785 JCS) | Human-readable | No raw byte strings (digests, keys, and signatures bloat to hex or base64); JavaScript loses precision past `2^53 - 1`; float canonicalization requires complex decimal-formatting tables |
| Protobuf | Fixed-schema RPC | Non-canonical on the wire (field order, unknown fields, default omission); requires pre-compiled schemas and cannot canonically hash open-ended maps |
| Postcard / Bincode | Pure-Rust IPC | Not self-describing; long-lived archives and polyglot tools cannot decode records without the exact compiled type definition |
| Cap'n Proto / FlatBuffers | Zero-copy `mmap` | Pointer offsets and alignment padding permit multiple byte layouts per value without a separate canonicalization pass |
| MessagePack | Compact JSON-like binary | No IETF deterministic encoding standard or canonical half-precision float rule |
| ASN.1 DER | Legacy X.509 / PKI | Canonical, but carries a large parser surface and fits map-and-list data poorly |

This restricted RFC 8949 section 4.2.1 subset fits four practical
constraints at once:

1. **First-class raw bytes and 65-bit integers:** a 32-byte digest
   encodes in 34 raw bytes (`58 20` plus the digest) alongside full
   `-2^64` to `2^64 - 1` integers and open-ended text-keyed maps across
   Python, Rust, TypeScript, and WebAssembly.
2. **Small enough to prove:** at roughly four hundred lines with zero
   external dependencies, both Python and `#![no_std]` Rust
   implementations can be audited line by line and checked with
   property tests, differential fuzzing, and bounded symbolic bijection
   proofs.
3. **Shared with hardware keys:** CTAP2, FIDO2, WebAuthn, and COSE
   speak canonical CBOR natively, so hardware-key verification shares
   the same wire family instead of pulling in another parser.
4. **Scoped to structured records:** CBOR encodes manifests, tree nodes,
   recipes, grants, and receipts. Bulk blob payloads and memory-mapped
   lookup tables (`pack` and `midx`) use fixed-stride binary layouts so
   neither layer pays for the other's job.

## Using it

```python
from livery.strongroom.cbor import CodecError, decode, encode

data = encode({"name": "bun", "size": 41_943_040, "parts": [b"\x00", 1.5]})
value = decode(data)
try:
    decode(b"\x18\x01")  # the integer 1 in two bytes
except CodecError as error:
    print(error.code, error)  # not_shortest_form not the shortest form: 1 in 1 bytes at offset 0
```

`encode` takes an exact `int` within 64 bits, `float`, `bytes`, `str`,
`list`, `dict` with exact `str` keys, `bool`, or `None`, nested at most
`MAX_DEPTH` deep. It uses an explicit stack and raises `CodecError` for
anything else, including subclasses and mutable buffers (`bytearray`,
`memoryview`). `decode` accepts `bytes`, `bytearray`, or `memoryview`,
returns plain immutable Python values, and raises `CodecError` (carrying a
closed `snake_case` `.code` attribute matching `livery_cbor::CodecError::code()`)
for any input that is not a deterministic encoding, naming the rule and, where
it helps, the offset.

## The subset

| Value | Encoded as |
| --- | --- |
| integer, -2^64 to 2^64 - 1 | major type 0 or 1, shortest argument |
| bytes | major type 2, definite length |
| text, valid UTF-8 | major type 3, definite length |
| list | major type 4, definite count |
| dict with text keys | major type 5, keys sorted by their encoded bytes |
| `False`, `True`, `None` | `f4`, `f5`, `f6` |
| float | the shortest of half, single and double that is exact; one NaN, `f97e00` |

No tags, no indefinite lengths, no other simple values. The full rules
and the refusals are in `spec/cbor.md` beside the package in the
repository, and its vectors in `spec/vectors/cbor.json`. A vector
case pins the one encoding of a value, with a `diagnostic` string in
RFC 8949's notation and, where JSON can carry it, the `value`; a
refusal pins an input or a value that must be refused, by its closed `.code`
(and temporarily `"reason"` for compatibility). A second implementation needs
about two hundred lines and that file; a general CBOR library's canonical mode
is not a substitute until the vectors check it.

## Three hazards at the boundary

The encoding is deterministic; these are the places where two values
that look equal have two names, and a producer decides at its edge:

- `1` and `1.0` are different names. A language with one number type
  must say which it meant.
- `-0.0` and `0.0` are different names.
- Every NaN encodes to the one canonical NaN; a payload has nowhere to
  go.

The store's own formats carry integers only, so none of the three
reaches them.
