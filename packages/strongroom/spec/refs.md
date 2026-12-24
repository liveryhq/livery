# Refs and MVCC Namespaces

Each namespace stores one mutable head file, `refs/<namespace>`, holding a
single `SRV1` `RefVersion` digest pointing at a `Tree` or `SRP1`
`schema_id = 2` map of ref keys to target digests (or `KIND_CONFLICT` lists).

- Readers read the head file wait-free in one read with no lock.
- Cross-process writers acquire `refs/<namespace>.lock` using atomic temp file
  creation and hard link (never empty `O_EXCL` files), verify the owner token
  before unlink, and retry with 3-way merge when the head advances.
- In-process writers on the same namespace coalesce through a group commit
  batcher into one merged `RefVersion` and one flush barrier.
- Dirty pack arenas seal before any head swap moves a ref.
