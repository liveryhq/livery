# livery-os

File and process operations that behave the same on Linux, macOS and Windows: replacing
files safely, copying trees cheaply, locking between processes, and finding the right
directory for your application's data.

The standard library gives you the basic calls. Using them correctly on three systems
is the hard part: a crash halfway through a write leaves a broken file, Windows refuses
to replace a file that a virus scanner has open, and a lock file left by a dead process
blocks everyone. This crate handles those cases.

## When to use it

It fits command-line tools, build systems, package managers and caches that need to:

- **replace a file without readers ever seeing half of it**
- **copy large directories quickly**, sharing disk space where the filesystem allows it
- **let only one process at a time do something**, even if that process crashes
- **protect files from accidental edits**, and still be able to delete them later

It is the wrong tool for async file access, for watching files, or for platforms other
than the three above. It doesn't build for WebAssembly.

## Install

```toml
[dependencies]
livery-os = "0.1"
```

## Example

Take a lock, write a file safely and make a cheap copy of it:

```rust,no_run
use livery_os::{
    CloneMode, Durability, LockFile, LockOptions, atomic_write, clone_file,
};

fn main() -> livery_os::Result<()> {
    // Waits up to five seconds if another process has the lock.
    let lock = LockFile::acquire("cache/.lock", &LockOptions::default())?;

    // Readers see the old file or the new one, never a partial write.
    atomic_write("cache/data.bin", b"contents", Durability::Os)?;

    // Shares disk blocks if the filesystem can, and copies the bytes if not.
    let how = clone_file("cache/data.bin", "work/data.bin", CloneMode::Writable)?;
    println!("made the copy by {how}");

    lock.release()?;
    Ok(())
}
```

## What is in it

| You want to | Use |
| --- | --- |
| Replace a file in one step | `atomic_write`, or `AtomicFile` to write it in pieces |
| Create a file only if it isn't there | `atomic_write_if_absent` |
| Fill a directory, then publish it | `AtomicDir` |
| Copy a file or directory tree cheaply | `clone_file`, `clone_tree` |
| Make files read-only, and delete them later | `seal_readonly`, `remove_sealed_all` |
| Allow one process at a time | `LockFile` |
| Check whether a process is still the same one | `process_alive`, `process_start_time` |
| Tell whether a file changed without reading it | `FileStamp` |
| Read parts of a file from several threads | `open_readonly_shared`, `read_exact_at` |
| Find the data, cache or config directory | `user_dir` |
| Name the current platform, such as `linux-x64` | `Host` |
| Run background work at low priority | `set_background_qos` |
| Store UTC times as text that sorts by time | `UtcTimestamp` |

## Choosing the options

**Durability.** `Durability::Os` protects against your program crashing. After a power
cut, recent writes may be missing or damaged. `Durability::Full` also waits until the data is
on the disk, which is much slower. Use it for data you cannot recreate.

**Copies.** `CloneMode::Writable` gives you a file you can edit without affecting the
original. `CloneMode::ReadOnly` may use a hard link, where both names are the same file
on disk, so only use it for files nobody will change. The returned `MadeRung` says
which method was used.

**Directories.** `DirLayout::Platform` follows each system's own convention, such as
`~/Library/Application Support` on macOS. `DirLayout::Xdg` uses `~/.local/share`,
`~/.cache` and `~/.config` everywhere.

## Good to know

- Replacing a file is one step. Replacing an existing directory with
  `AtomicDir::commit_replace` takes two, so for a moment the directory is missing.
- `atomic_write` creates missing parent directories, and keeps the permissions of the
  file it replaces. If the path is a symbolic link, the link itself is replaced.
- The operating system releases a lock when its process ends, however it ends. The lock
  file stays on disk, and that is normal: don't delete it.
- `clone_file` and `clone_tree` refuse a destination that already exists.
- `set_background_qos` affects the current thread on Linux and macOS, and the whole
  process on Windows.
- `OsError::code` returns a fixed name for each kind of error, and `OsError::io_error`
  gives the original `std::io::Error` if there is one.
- The only dependencies are `libc` on Unix and `windows-sys` on Windows. The crate uses
  `unsafe` for system calls, and each use has a comment saying why it is sound.

## License

MIT or Apache-2.0, at your option.
