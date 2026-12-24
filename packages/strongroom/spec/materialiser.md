# Materialiser

`view()` stages files into a sibling directory (`<at>.<id>.part`) in parallel
using cached native copy-on-write syscalls (`clonefile` on macOS, `FICLONE` on
Linux), falling back through hardlink, symlink, and copy.

- Real filesystem paths (`Path.resolve()`) block chained symlink escapes.
- Each view stores `.strongroom-view` (`ViewMarker`); `drop_view` verifies the
  view identity before deleting any directory.
- `writable=False` views seal POSIX directories to `0o555`.
- `collect()` walks the view in parallel, restores `%XX` escaped names, and
  accelerates unchanged files via flat `index/stat/<root>.cbor` snapshots.
