# Versions (`SRV1`)

A version object records an immutable snapshot and ordered metadata:

```text
[b"SRV1", tree: digest, parents: [* digest], attachments: {* tstr => digest},
 receipt: digest / null, headers: [* [tstr, any]]]
```

- Core fields (`tree`, `parents`, `attachments`, `receipt`) sit first so
  garbage collection traverses dependencies without parsing arbitrary headers.
- `parents` contains unique 32-byte digests.
- `attachments` keys are validated entry names mapped to 32-byte digests.
- `headers` preserves ordered `[key, value]` pairs with non-empty string keys.
