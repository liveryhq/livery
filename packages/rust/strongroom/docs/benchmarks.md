# Benchmarks

`benches/` measures how long the crate's work takes and how much memory it needs. Run it
before and after a change that is meant to make something faster, or that might make
something slower. The benchmarks only report. No number makes them fail.

`fm shell` opens a shell that has the workspace's Rust tools. In it:

```sh
# Everything. This takes about ten minutes.
cargo bench -p livery-strongroom

# One area, and in it only the results whose name has "place-folder".
cargo bench -p livery-strongroom --bench folders -- place-folder

# A rough answer in about three minutes.
cargo bench -p livery-strongroom -- --quick
```

| Name | What it measures |
|---|---|
| `bytes` | Hashing, cutting into chunks and compressing, without a store |
| `objects` | Writing and reading objects of 100 bytes to 64 MiB, and finding one among up to a million |
| `folders` | Saving a folder, placing it, checking it and changing it to another tree |
| `maps` | Maps of up to a million keys, and up to 10,000 refs |
| `history` | Comparing and merging trees, and finding the common ancestor of two versions |
| `cleanup` | Sweeping and compacting a store of which 0, 50 or 90 percent is garbage |
| `remote` | Fetching from a web server that waits 0, 5 or 50 ms before each answer |
| `parallel` | 1 to 16 threads, and 1 to 16 programs, on one store |
| `memory` | The peak memory and the number of allocations of 17 larger pieces of work |

To compare two commits, run the first with `-- --save-baseline before`, and the second
with `-- --baseline before`. `memory` has no such comparison.

The stores and folders are in the temporary folder of the system. Set
`STRONGROOM_BENCH_DIR` to a folder on another disk to measure that disk. Most benchmarks
do not flush to the disk, because a flush takes the same time whatever the crate does.
