# strongroom

Content-addressed storage built on deterministic CBOR, aligned binary pack
files (`.pack` / `.idx`), a SQLite-free `index/midx`, wait-free MVCC
`ProllyMap` ref namespaces (`SRV1` / `SRP1` / `SRT1`), unified `Recipe`
streams (`SRR1`), and path-scoped `Annotation`s (`SRA1`).

## Quick start

```python
from pathlib import Path
from livery.strongroom import Namespace, Store, Subject

store = Store.create(
    Path("my-store"),
    namespaces=[Namespace("tools", "volatile", merge="lww", history="none")],
)
digest = store.put(b"hello strongroom")
store.set_ref("tools", "greeting", digest, by=Subject("person", "dev"))
assert store.get(store.ref("tools", "greeting")) == b"hello strongroom"
```

## Guides

- [Standard](standard.md): the binary and CBOR object formats in `spec/`.
- [Store](store.md): `Store`, `ObjectEngine`, `RefEngine`, packs, and views.
- [CBOR](cbor.md): deterministic RFC 8949 core CBOR codec.
- [Platforms](platforms.md): durability, symlinks, `%XX` escaping, and clones.
