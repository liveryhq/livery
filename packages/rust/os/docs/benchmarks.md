# Benchmarks

`benches/copies.rs` measures what it takes to have a file a second time: with
`clone_file` in each mode, with a hard link, and with a plain copy, for a file of 70 KB,
5 MB and 60 MB. It only reports. No number makes it fail.

```sh
fm bench packages/rust/os
```

`cargo bench -p livery-os` runs it too, in the shell that `fm shell` opens.

The name of a result says what the file system made. `clone_file-readonly-clone` is a
clone, and `clone_file-readonly-copy` means that the disk has no clones. A clone takes
the same time whatever the size of the file.

The files are in the temporary folder of the system. Set `LIVERY_OS_BENCH_DIR` to a
folder on another disk to measure that disk.
