# Digests

Every object is addressed by the hash of its plain bytes under one algorithm
per store address space. Textual references use `<algorithm>:<lowercase-hex>`.
Structured CBOR objects embed same-space digests as raw 32-byte `bstr` values.

## Registry

- `sha256` (default, mandatory): 32-byte SHA-256 digest (`64` lowercase hex chars).
- `blake3` (optional extra `livery-strongroom[blake3]`): 32-byte BLAKE3 digest
  with 1024-byte chunk Bao outboards under `index/outboards/`.

Unknown algorithms, uppercase hex, truncated strings, and path-traversal
characters are refused at construction and parse time.
