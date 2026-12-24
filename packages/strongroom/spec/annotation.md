# Annotations (`SRA1`)

An annotation binds path-scoped provenance, origin, or licence claims to a
tree or prolly root digest without changing the content digest:

```text
[b"SRA1", target: digest, rules: [* [prefix: tstr, claims: {* tstr => any}]]]
```

- `prefix` is `""` (root) or canonical relative segments separated by `/`, in
  Unicode NFC, with no leading/trailing `/`, `.`, `..`, or NUL.
- `rules` are strictly sorted by UTF-8 bytes of `prefix`.
- Each claim map is non-empty with non-empty string keys.

Resolution applies rules whose prefix equals `rel_path` or precedes it at a
`/` boundary, in sorted order, so the longest matching prefix wins per key.
