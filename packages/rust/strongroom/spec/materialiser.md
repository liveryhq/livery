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
minimal `ViewRecord` (`{id, at, tree, writable, profile, materialize_sides, ?paths,
?conflicts}`).

- A symlink target is resolved one component at a time, as the kernel does it:
  a component that is a symlink of the view is followed before a later `..`
  applies to where it leads. A missing component counts as a plain directory. A
  target that leaves the view root at any step is refused with `symlink_escape`.
  The check runs when every symlink is on disk, and an update that adds, moves
  or removes a symlink checks all symlinks of the tree again.
- Each view stores `.strongroom-view` (`ViewMarker`). The marker is a regular
  file: it is created exclusively or replaced by rename, and a symlink with its
  name is no marker. `View::remove(self)` verifies that the path is a real
  directory and that the marker has the identity of the view before deleting it
  via `livery_os::remove_sealed_all`.
- A tree whose root has an entry that case-folds to `.strongroom-view`, or to a
  name that starts with `.strongroom-view-stage-`, is refused with
  `reserved_name` by `Store::view()` and `View::update()`.
- The `permissive` profile stores names as they are. On a file system that
  ignores case, two siblings that differ only by case are refused with
  `duplicate_entry`.
- `Store::open_view(path)` compares the path of the marker with `ViewRecord.at`.
  When the directory at `at` still has the same view identity, `path` is a copy
  and is refused with `view_mismatch`. Otherwise the view was moved, and the
  record takes the new path.
- A view that is made where another one was does not delete the record of the other
  one, because its directory may have been moved. Only a view with the same `id` at the
  same path replaces the record.
- A marker without a record gets a record when it is opened by path. This needs the same
  writer lease as making the view, and every object that the view shows has to be stored
  here or in a source. Otherwise it fails with `object_missing` and writes nothing.
- `View::update()` writes the marker before the record. When `Store::open_view(path)`
  finds that the two name different trees, paths or conflicts, the record takes those of
  the marker.
- `writable`, `profile` and `materialize_sides` are set when the view is made and never
  change. Every operation takes them from the marker. An operation through a `View`
  refuses a marker that differs from the record in one of them, or that is the marker of
  another view, with `view_mismatch`. `collect()` refuses a `profile` option that differs
  from the one in the marker in the same way.
- A view that belongs to another store can be collected. Its names are read under its
  own profile. Names of a `permissive` view have to be names that the profile of the
  collecting store allows.
- `collect()` of a view with `paths` needs the tree of the view for the entries that the
  view leaves out, and fails with `object_missing` when the tree is not stored.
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
   (`%XX` restored in `auto` mode when a `portable` view is there) to logical
   UTF-8 entry names and sorted by logical UTF-8 bytes before advancing the
   base-tree cursor so `%XX`-escaped names never desynchronize cursor order.
2. **Tracked entries always win over ignore rules:** If a path exists as a
   tracked non-directory entry in the base tree, `WalkFilter` is never
   consulted; `index/stat/<sha256(resolved_at)>.cbor` is checked directly.
3. **Names that cannot be stored:** The name on disk of an untracked entry cannot
   be stored when it does not decode (`100%.txt` in a view), when the profile
   forbids it (`aux.c`, `what?.md`), when it is not UTF-8, when it is a second
   spelling of a sibling's logical name, or when the view reserves it. The filter
   classifies such an entry first, under its name on disk. When the filter neither
   ignores nor quarantines it, `status()` reports it in `quarantined` with the
   reason, and `collect()` fails with `invalid_name`. The message names the paths,
   and the batch gets no tree. With `skip_unstorable = true`, `collect()` leaves the
   entries out and reports them in `quarantined` as `status()` does. `collect()` with `UnescapeMode::Always`
   on a directory without a marker refuses a second spelling with
   `duplicate_entry`, because neither file is the tracked one.
4. **Empty directories:** `status()` lists a directory itself in `added` or
   `removed` when nothing inside it is listed there, because a tree holds empty
   directories and `collect()` records them.
5. **Directory-scoped `WalkFilter` and `O(1)` directory pruning:**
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

- `Store::view()`, `View::update()` and `collect()` write
  `index/stat/<sha256(resolved_at)>.cbor`. Its `synced_at_ns` is the modification
  time of a file created on the volume of the view, never the host clock: a file
  system may round its timestamps down or have a clock of its own. `collect()`
  and `View::update()` take it before they walk the directory. `Store::view()`
  takes it after the last write and before the view is published, when nobody
  else can have edited a file. It waits there for the next step of the clock, for
  at most 20 ms, when more than 16 MiB of files were placed in the current one.
  It is `0`, which proves nothing, when no file can be created.
- An entry proves a file unchanged only when its `mtime_ns` and `ctime_ns` are
  both older than `synced_at_ns`. Every other file is hashed again, because a
  second edit inside one timestamp step changes no timestamp. A timestamp in
  whole seconds can come from a file system that counts in steps of 1 s or 2 s,
  and must be more than 2 s older. One in whole hundredths of a second must be
  more than 10 ms older.
  `View::update()` keeps only entries of files it found unchanged in the same
  call. `View::status()` never mutates the store.
- `KIND_CONFLICT` checkout writes deterministic `diff3` text markers,
  materialises the surviving entry on modify/delete, or leaves binary and kind
  collisions in the store (with optional `materialize_sides = true` sidecars).
  `collect()` fails closed with `unresolved_conflict` unless
  `allow_conflicts = true`, which round-trips unedited conflicts back to
  `KIND_CONFLICT`. `View::resolve_conflict()` selects a side index, base, delete,
  or working tree file and clears conflict metadata.
- `View::update()` diffs `(ViewMarker.root, ViewMarker.paths)` against the
  target tree and sparse scope, including empty directories, and refuses dirty
  deltas with `dirty_view` unless `force = true`. A dirty path whose content on
  disk already equals its target entry is neither refused nor written.
- With `materialize_sides`, a conflict that has no form on disk gets one untracked
  file per side that is a file: `<name>.conflict-<N>`, with `N` from 1. An entry of
  the tree keeps its name: a side whose file name equals the name of a sibling under
  case folding is not written. A file that already has the name and not the content of
  the side is refused with `dirty_view` before the view changes, unless `force = true`.
  `View::materialize_conflict_sides()` has no `force` and refuses the same way.
- With `force = true`, modified and removed paths are written again even when
  both trees agree on them, so every path of the target tree ends up as the tree
  has it. Untracked entries that are not in the way stay.
- Names are looked up in one listing per directory, never by path, because a
  file system that ignores case answers a lookup of `foo` with `Foo`. Every
  directory with a changed entry gets the names `escape_siblings` gives to the
  target directory, so tracked siblings are renamed when a case collision begins
  or ends. Other directories keep the names they have, and any spelling that decodes
  to a name stands for it. An untracked entry that stands in the way of a new name is refused
  with `dirty_view`. With `force` it is renamed to its escaped form.
- An update reads and stages every object in `.strongroom-view-stage-<hex>` inside
  the view before it changes a file, then moves replaced files there and new
  files into place. A failure moves everything back. After a crash the directory
  stays, `status()` reports it in `quarantined`, and an update with `force`
  deletes it. Read-only views are unsealed first and sealed again on POSIX.
- A view nests at most 128 directories. `view`, `update`, `status` and `collect` refuse a
  deeper tree or directory with `max_depth`.
