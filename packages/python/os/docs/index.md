# livery-os

Cross-platform OS and filesystem primitives for Python, compiled in Rust via PyO3 and
`maturin` (`abi3-py311` and free-threaded Python with `gil_used = false`).

Wraps the pure-Rust `livery-os` crate at `packages/rust/os` with `pathlib.Path`
ergonomics, `OSError` integration ([livery.os.OsError][]), deterministic context
managers, and GIL-released filesystem and lock syscalls.

## Atomic staging and shared random-offset I/O

Use [livery.os.atomic_write][], [livery.os.atomic_write_if_absent][],
[livery.os.AtomicFile][], [livery.os.AtomicDir][], and [livery.os.SharedFile][] for
crash-safe file/directory updates paired with lock-free concurrent readers:

```python
from pathlib import Path
import livery.os as los

state = Path("state.bin")
with los.AtomicFile(state, durability="full") as af:
    af.write(b"magic-payload")

with los.open_readonly_shared(state) as sf:
    assert sf.read_exact_at(6, 7) == b"payload"
```

## Four-tier CoW/hardlink materialisation and read-only sealing

- [livery.os.clone_file][] and [livery.os.clone_tree][] walk APFS `clonefile`, Linux
  `FICLONE` / Windows ReFS extent cloning, `hard_link`, and staged byte copy, returning
  the achieved rung (`"clone"`, `"hardlink"`, or `"copy"`) and caching unsupported mount
  device IDs in [livery.os.CloneCache][].
- [livery.os.seal_readonly][] seals files and directories read-only without following
  symlinks, and [livery.os.remove_sealed_all][] restores directory write bits top-down
  before unlinking while preserving sealed permissions on surviving store-blob hardlinks.

## Token lockfiles, canonical 8-host discovery, and background QoS

- [livery.os.LockFile][] acquires cross-process locks via temp-file + `hard_link`,
  recovers dead or PID-reused holders using [livery.os.process_alive][] and
  [livery.os.process_start_time][], and verifies its owner token on release.
- [livery.os.Host][], [livery.os.current_host][],
  [livery.os.resolve_platform_data_dir][], [livery.os.resolve_xdg_data_dir][],
  [livery.os.resolve_xdg_cache_dir][], and [livery.os.resolve_xdg_config_dir][] resolve
  canonical Livery hosts and data directories as `pathlib.Path` objects.
- [livery.os.set_background_qos][] lowers worker scheduling priority politely across
  macOS, Linux, and Windows.
