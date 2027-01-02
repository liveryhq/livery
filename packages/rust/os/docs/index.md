# livery-os

File and process operations for Rust that behave the same on Linux, macOS and Windows.
It is meant for tools that manage files on someone's machine: build systems, package
managers, caches and command-line programs.

## The problems it solves

**Half-written files.** A program that stops during a write leaves a broken file. The
atomic functions write to a temporary file beside the target and rename it into place
when it is complete.

**Slow copies.** Some filesystems can copy a file by sharing its disk blocks until one
side changes. `clone_file` and `clone_tree` try that first, then a hard link where that
is safe, then an ordinary copy.

**Stale locks.** A lock that is only a file on disk survives a crash and blocks the next
run. `LockFile` uses a lock that the operating system releases when the process ends.

**Accidental edits.** `seal_readonly` makes a tree read-only, and `remove_sealed_all`
deletes such a tree, which an ordinary recursive delete cannot do on every system.

It also finds user directories, names the current platform, lowers the priority of
background work and formats UTC timestamps.

The [crate documentation](https://docs.rs/livery-os) has the installation steps,
examples and the full reference. [Benchmarks](benchmarks.md) and
[Verification](verification.md) are for people changing the crate.
