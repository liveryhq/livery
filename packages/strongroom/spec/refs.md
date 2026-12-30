# Refs and MVCC Namespaces

Each namespace stores one mutable head file, `refs/<namespace>`, containing
the exact 32 raw digest bytes of its current `SRV1` `Version` object (never
hex text). Files of any other length fail with `FormatError(code="invalid_digest")`.

The `SRV1` `Version` points at a `Tree` or `SRP1` `schema_id = 2` map of ref
keys to raw 32-byte target digests (or `KIND_CONFLICT` candidate lists).
Per-ref metadata lives in `Version.attachments["ref_meta"]`, backed by an
`SRP1` `schema_id = 0` `ProllyMap` keyed by ref name with raw `bstr(32)`
`digest` and optional `previous` fields so updates are `O(log N)`.

- Readers read the head file wait-free in one read with no lock.
- Cross-process writers acquire `refs/<namespace>.lock` via `TokenLock`
  (atomic temp file creation and hard link, optional `proc_start` for
  PID-reuse safety, owner-token verification before unlink) and retry with
  3-way merge when the head advances.
- In-process writers on the same namespace coalesce through a group commit
  batcher into one merged `Version` and one flush barrier.
- Dirty pack arenas seal before any head swap moves a ref.

## Operation log and forward-committing undo

- `RefEngine.namespace_history(namespace, *, limit=None)` and
  `Store.namespace_history(namespace, *, limit=None)` walk backwards from
  `refs/<namespace>` over `Version.parents` in deduplicated BFS order.
- Traversal stops cleanly at missing parents and at `index/pruned/*.cbor` cut
  digests without loading pruned objects. A negative `limit` fails with
  `FormatError(code="out_of_range")`.
- `RefEngine.restore_namespace(namespace, op_digest, *, headers=(), receipt=None)`
  and `Store.restore_namespace(...)` perform forward-committing undo: under
  `refs/<namespace>.lock`, they verify `op_digest` decodes as an `SRV1`
  `Version`, seal the object engine, write a new `SRV1` `Version` reusing the
  target's `tree` and `attachments` (including `ref_meta`) with
  `parents = (current_head,)` (or `()` when the namespace has no head), seal
  again, and atomically replace `refs/<namespace>`.
- `merge_base(engine, v1, v2)` and `Store.merge_base(v1, v2)` return the sorted
  maximal common ancestors of two `SRV1` versions, stopping cleanly at pruned
  cuts and missing parents. Criss-cross merges return all maximal common
  ancestors.
