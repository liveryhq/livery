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
  so unmaterialised siblings stay intact, streams files above `pack_threshold`
  in `1 MiB` chunks via `put_stream()`, and accelerates unchanged files via
  flat `index/stat/<root>.cbor` snapshots.
- `ingest_chunked_stream()` provides bounded-memory streaming FastCDC `SRR1`
  recipe ingestion for large artifacts.
