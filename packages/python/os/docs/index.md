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
  `FICLONE` / Windows ReFS extent cloning, `hard_link`, and staged byte copy under
  [livery.os.CloneMode][] (`"readonly"`, `"readonly_executable"`, or `"writable"`),
  returning the achieved rung (`"clone"`, `"hardlink"`, or `"copy"`).
- [livery.os.seal_readonly][] seals files and directories read-only without following
  symlinks, and [livery.os.remove_sealed_all][] restores directory write bits top-down
  before unlinking while preserving sealed permissions on surviving store-blob hardlinks.

## Kernel lockfiles, canonical 8-host discovery, background QoS, and UTC timestamps

- [livery.os.LockFile][] acquires cross-process OS kernel file locks (`flock` on Unix,
  `LockFileEx` on Windows) that release automatically if the owning process crashes, and
  [livery.os.process_alive][] and [livery.os.process_start_time][] probe PID-reuse-safe
  process liveness (detecting unreaped zombies).
- [livery.os.Host][] and [livery.os.user_dir][] resolve canonical Livery hosts and
  `"platform"` or `"xdg"` data, cache, and config directories as `pathlib.Path` objects.
- [livery.os.set_background_qos][] lowers worker scheduling priority politely across
  macOS, Linux, and Windows.
- [livery.os.UtcTimestamp][] parses, formats, and converts Kani-verified 20-byte
  RFC 3339 UTC timestamps (`YYYY-MM-DDTHH:MM:SSZ`) across `0000..=9999` with an
  order-preserving bijection onto Unix epoch seconds.
