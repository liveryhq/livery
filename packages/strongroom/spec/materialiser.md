# Materialiser

`view()` stages files into a sibling directory (`<at>.<id>.part`) in parallel
using cached native copy-on-write syscalls (`clonefile` on macOS, `FICLONE` on
Linux), falling back through hardlink, symlink, and copy, and records actual
per-entry `MadeRung` outcomes in `index/views/<id>.cbor`.

- Real filesystem paths (`Path.resolve()`) block chained symlink escapes.
- Each view stores `.strongroom-view` (`ViewMarker`); `drop_view` verifies the
  view identity before deleting any directory.
- `writable=False` views seal POSIX directories to `0o555`.
- Optional `paths` on `view()` and `prefetch()` restricts materialisation and
  fetching to normalized relative prefixes persisted in `ViewMarker.paths` and
  `ViewRecord.paths`.
- `collect()` walks the view in parallel with `unescape="auto"` (restoring
  `%XX` names when `.strongroom-view` is present while preserving literal `%`
  in external directories), splices sparse views back onto `ViewMarker.root`
  so unmaterialised siblings stay intact, honors `ignore` globs/predicates,
  automatically chunks files at or above opt-in `StoragePolicy.chunk_threshold`
  (or per-call `chunk_threshold`; `DEFAULT_CHUNK_THRESHOLD = 4 MiB` is provided
  as a recommended opt-in value) into FastCDC `SRR1` recipes, streams un-chunked
  files above `pack_threshold` via `put_stream()`, and accelerates unchanged
  files via racy-clean `index/stat/<sha256(resolved_at)>.cbor` snapshots.
- `view()` and `update_view()` pre-seed `index/stat/<sha256(resolved_at)>.cbor`
  with `synced_at_ns` so the first read-only `status()` call skips untouched
  files while re-hashing any file with `mtime_ns >= synced_at_ns` or a
  `(ctime_ns, ino)` mismatch. `status()` never mutates the store.
- `KIND_CONFLICT` checkout writes deterministic `diff3` text markers (UTF-8
  add/add or modify/modify), materialises the surviving entry (modify/delete),
  or leaves binary and kind collisions safely in the store (with optional
  `materialize_sides=True` sidecars). `collect()` fails closed with
  `unresolved_conflict` unless `allow_conflicts=True`, which round-trips
  unedited conflicts back to `KIND_CONFLICT`. `resolve_conflict()` picks a side
  index, `"base"`, `"delete"`, or `"working"` and clears the conflict metadata.
- `update_view()` diffs `(ViewMarker.root, ViewMarker.paths)` against the target
  tree and sparse scope, refuses dirty deltas with `dirty_view` unless
  `force=True`, unseals/re-seals read-only views on POSIX, and applies only
  changed paths in place.
- `ingest_chunked_stream()` provides bounded-memory streaming FastCDC `SRR1`
  recipe ingestion for large artifacts.
