# Refs and MVCC Namespaces

Each namespace stores one mutable head file, `refs/<namespace>`, containing
the exact 32 raw digest bytes of its current `SRV1` `Version` object (never
hex text). Files of any other length fail with `FormatError(code="invalid_digest")`.

The `SRV1` `Version.tree` points at an `SRP1` `MapKind::Refs` (`map_kind = 2`)
root mapping validated ref keys to uniform candidate lists:

```text
[+ [digest: bstr(32), ?meta: non_empty_map]]
```

Candidates are strictly sorted in canonical CBOR byte order with no duplicates
(`len == 1` is a clean ref; `len >= 2` is an unresolved conflict preserving
per-candidate metadata). Commit provenance (`receipt`, `headers`, `parents`)
lives directly on `SRV1` without a separate `ref_meta` attachment.

## Mutation and Merge Rules over `(digest, meta)`

- `mutation = "write-once"`: freezes `(digest, meta)`; any digest change,
  metadata change, or deletion fails with `WriteOnceRefused`.
- `mutation = "monotone"`: requires `SRV1` fast-forward ancestry against the
  actual current head target both before and after any `base_version` 3-way
  merge (`cur` is an ancestor of `new`, including `new == cur` for metadata-only
  updates); refuses non-descendants with `NotFastForward` and deletions with
  `RefProtected`. Every staged ref target, attachment, and receipt must exist
  locally or in the committing `WriteBatch` (failing with `MissingObject` when
  absent).
- `merge = "lww"`: incoming `(digest, meta)` wins, including metadata-only
  updates.
- `merge = "conflict"`: equal `(digest, meta)` collapses to one candidate;
  differing `digest` or differing `meta` produces sorted unique candidates
  (`len >= 2`), resolved via `WriteBatch::resolve_ref`.
- `merge = "map-union"`: requires empty `meta` on all sides (refusing non-empty
  `meta` with `FormatError(code="invalid_policy")`) and recursively merges
  pointed-to `SRP1` `ProllyMap`s.

`RefExpect` supports `Any`, `Absent`, `Target(Digest)`, and
`Exact { target: Digest, meta: BTreeMap<String, Value> }` for compare-and-swap
on metadata-carrying refs.

## Single-Namespace Atomicity and Concurrency

- Atomicity is strictly single-namespace (one `refs/<namespace>` head file per
  namespace), enforced by `WriteBatch::commit_refs(self, namespace, opts)`.
- Readers read `refs/<namespace>` wait-free in one read with no lock.
- Cross-process writers acquire `refs/<namespace>.lock` via
  `livery_os::LockFile` (mapping timeouts to `StoreError::LockTimeout` with
  `.code() == "lock_timeout"`), seal all staged batch objects and update
  `index/dag` before moving the head, and merge against `RefCommitOptions::base_version`
  when concurrent commits advance the head.

## Operation Log, `index/dag`, and Undo

- `Store::namespace_history(namespace, limit)` walks backwards from
  `refs/<namespace>` over `Version.parents` in deduplicated BFS order, stopping
  cleanly at missing parents and `index/pruned/*.cbor` cut digests.
- Forward-committing undo writes a new `SRV1` `Version` reusing the target
  `Version.tree` and `attachments` with `parents = [current_head]` (or `[]` when
  empty) under `refs/<namespace>.lock`.
- `Store::merge_base(v1, v2)` and `monotone` fast-forward checks traverse
  `index/dag` (`SRDAG\x00\x00\x01`, [dag.md](dag.md)) via a `(generation, row_id)`
  max-heap priority queue (disabling generation-floor cutoffs whenever a
  `generation == 0` `DAG_FLAG_SHALLOW_BOUNDARY` node sits on the active frontier
  and respecting `index/pruned/*.cbor` cuts, falling back to `SRV1` CBOR reads
  only for unindexed or pruned-boundary nodes).
- `Store::first_parent_may_touch(version, rel_path)` queries the first-parent
  changed-path Bloom filter in `index/dag` in `O(1)`.
