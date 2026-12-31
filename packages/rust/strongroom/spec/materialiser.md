# Materialiser and Lockstep View Walk

`Store::view()` stages files into a sibling directory via `livery_os::AtomicDir`
using `livery_os::clone_file` for loose objects (`clonefile` on macOS, `FICLONE`
on Linux, ReFS `FSCTL_DUPLICATE_EXTENTS_TO_FILE` on Windows, falling back
through hardlink and copy; hardlink is skipped on loose executables only on Unix
where `chmod` mutates the shared `0o444` inode mode) and decompressing packed
entries directly from `.pack` into the destination (`MadeRung::Copy`, without
writing `index/extracted/`). Explicit `Store::path(digest)` calls on packed
objects extract read-only `index/extracted/<hex>` files (with zero `.x` suffix
on any platform). Per-rung counts are returned directly as `ViewStats` from
`Store::view()` and `View::update()`; `index/views/<id>.cbor` stores only the
minimal `ViewRecord` (`{id, at, tree, writable, ?paths, ?conflicts}`).

- Canonical real filesystem paths block chained symlink escapes.
- Each view stores `.strongroom-view` (`ViewMarker`); `View::remove(self)`
  verifies the view identity before deleting any directory via
  `livery_os::remove_sealed_all`.
- `writable = false` views seal POSIX directories to `0o555`.
- Optional `paths` on `view()` and `prefetch()` restricts materialisation and
  fetching to normalized relative prefixes persisted in `ViewMarker.paths` and
  `ViewRecord.paths`.

## Lockstep Base-Tree Cursor, `WalkFilter`, and Untracked Quarantine

`View::status(&mut StatusOptions)` and `WriteBatch::collect(&CollectOptions)`
walk on-disk directories in canonical logical UTF-8 byte order in lockstep with
a zero-copy `TreeRef<'a>` / `ProllyNodeRef<'a>` cursor over the view's base tree
(`ViewMarker.root`, when present):

1. **Logical UTF-8 sorting:** Each directory's `readdir` batch is unescaped
   (`%XX` restored when `.strongroom-view` is present in `auto` mode) to logical
   UTF-8 entry names and sorted by logical UTF-8 bytes before advancing the
   base-tree cursor so `%XX`-escaped names never desynchronize cursor order.
2. **Tracked entries always win over ignore rules:** If a path exists as a
   tracked non-directory entry in the base tree, `WalkFilter` is never
   consulted; `index/stat/<sha256(resolved_at)>.cbor` is checked directly.
3. **Directory-scoped `WalkFilter` and `O(1)` directory pruning:**
   - `WalkFilter` supports lexical directory stacking (`enter_dir` /
     `leave_dir`) and `classify(rel_path, name, kind, size) -> FilterDecision`
     (`Include`, `Ignore`, or `Quarantine { reason }`) using metadata from the
     existing `symlink_metadata` call with zero extra `stat` syscalls.
   - If an on-disk directory is classified as `Ignore` and is absent from the
     base tree, it is pruned immediately before `readdir()` (zero syscalls
     inside ignored untracked trees). If present as a directory in the base
     tree, the walker descends in tracked-only mode so tracked descendants stay
     visible while untracked siblings remain ignored.
   - If an untracked entry is classified as `Quarantine { reason }`, both
     `status()` and `collect()` skip reading, hashing, or ingesting the path,
     leave it untouched on disk, and record `QuarantinedPath { path, reason }`
     on `ViewStatus::quarantined` and `CollectedTree::quarantined`.

## `StatCache` Alias and Parked-Entry Preservation

- On a `StatCache` hit during `collect()`, `aliases` on the matching base-tree
  entry are copied forward strictly when `base_entry.digest == cached.digest` so
  unchanged entries retain tenant aliases while edited files never inherit stale
  aliases.
- Non-materialised ("parked") base-tree entries (`Version`, `Fifo`, `BlockDev`,
  `CharDev`, `Socket`, `Whiteout`) not replaced on disk are carried forward by
  `collect()`.
- `Store::view()` and `Store::open_view()` canonicalize `at` to an absolute path
  before persisting `ViewRecord.at` and `index/stat/<sha256(resolved_at)>.cbor`.
- `View::update()` checks ancestor and descendant path-prefix overlaps against
  dirty and quarantined paths when `!force`, and refuses writing through
  intermediate symlink components inside the checkout.

## Stat Cache, Conflicts, and Incremental `View::update`

- `Store::view()` and `View::update()` pre-seed
  `index/stat/<sha256(resolved_at)>.cbor` with `synced_at_ns` so `View::status()`
  skips untouched files while re-hashing any file with `mtime_ns >= synced_at_ns`
  or a `(ctime_ns, ino)` mismatch. `View::status()` never mutates the store.
- `KIND_CONFLICT` checkout writes deterministic `diff3` text markers,
  materialises the surviving entry on modify/delete, or leaves binary and kind
  collisions in the store (with optional `materialize_sides = true` sidecars).
  `collect()` fails closed with `unresolved_conflict` unless
  `allow_conflicts = true`, which round-trips unedited conflicts back to
  `KIND_CONFLICT`. `View::resolve_conflict()` selects a side index, base, delete,
  or working tree file and clears conflict metadata.
- `View::update()` diffs `(ViewMarker.root, ViewMarker.paths)` against the
  target tree and sparse scope, refuses dirty deltas with `dirty_view` unless
  `force = true`, unseals/re-seals read-only views on POSIX, and applies only
  changed paths in place.
