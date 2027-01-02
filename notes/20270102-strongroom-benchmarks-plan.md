# Benchmarks for the Rust strongroom

Status: active

Before our tools move from the pure Python strongroom to the Rust one, we measure
whether the Rust one is good enough. If it has a bad regression in time or memory,
we find it here and not in CI.

There are two sets of benchmarks, with different jobs:

- **The comparison** times a few whole events, such as placing the Rust compiler in
  a new folder, with the pure Python strongroom and with the Rust one. It answers one
  question: can our tools move? Willem decides that from the numbers. It stays small,
  because the two have diverged and details cannot be compared.
- **The crate's benchmarks** measure the Rust strongroom in detail. They find where
  time and memory go, and they show later changes that make it slower.

## Order

1. Comparison on this Mac and on Linux. This gives the first answer.
2. The crate's benchmarks.
3. The benchmark extensions: one command for one package, and a CI run on demand.
   This also gives the Windows numbers.
4. Fix what Willem picks from the results of phases 1 to 3.
5. Diagrams in the observatory.

Publishing the wrapper and moving our tools over wait for phase 4. They do not wait
for phase 5.

## Ground-truth contracts (do not violate)

1. The Rust strongroom is the reference, with `layout = 1`. Nothing is changed in the
   pure Python strongroom to make a comparison easier or fairer.
2. Every measured event checks its result: the files that come out have the bytes that
   went in. A fast wrong answer is a failure.
3. Time and peak memory are both measured, in separate runs, because counting
   allocations makes the code slower.
4. Two things that are compared run on the same machine, one after the other and
   alternating. Numbers from different machines are never compared.
5. Benchmarks never run as part of `fm check`, on a pull request, or in the merge
   queue. In CI they run on demand and alone. The gate only checks that they compile.
6. No pytest test asserts a duration.
7. Every result names its commit, operating system, processor, and file system.
8. A way of placing files is measured on a real volume of that kind, never on a
   stand-in.

## Phases

### Phase 1: the comparison

- Status: landed
- Depends on: none
- Deliverables: `fm ci.fitness` in `packages/workshop-e2e`, beside `fm ci.scale`, with
  these events. Each side writes and reads its own store.

| Event | What it stands for |
|---|---|
| Save the Rust compiler into an empty store (236 files, 569 MB) | installing a tool |
| Place it in a new folder from a store that has it | entering a new worktree |
| Check a folder that already has it | making sure that an installed tool is unchanged |
| Read the tool index from a local HTTP server into an empty store | the first tool lookup on a new machine |
| Save 5,000 small proof records, 50 at a time | the end of an `fm check`, a hundred times |
| Look up each of them | the start of an `fm check`, which skips proved work |
| Delete half of those records and clean the store up | the periodic clean-up |

- The comparison uses the two libraries directly. It does not change toolroom or the
  workshop, which move over later.
- Each event runs in a new process, at least ten times per side, alternating. The
  report gives the median, the spread and the peak memory.
- There is no pass rule in the code. The command reports, and Willem judges. It exits
  with an error only when an event fails or returns wrong bytes.
- **Acceptance:**
  - `fm ci.fitness` prints both sides of every event on this Mac (APFS) and in a Linux
    container.
  - `fm test packages/workshop-e2e` passes. It has a test in which one side returns
    wrong bytes, and the comparison refuses the result.

- **Results on this Mac** (14-core Apple processor, APFS, `d42304ae14`, median of ten
  runs, memory is what the event added to the process):

| Event | Python | Rust | Rust / Python | Memory, Python | Memory, Rust |
|---|---|---|---|---|---|
| Save the Rust compiler in a new store | 1718 ms | 2105 ms | 1.22 | 10.8 MB | 7.2 MB |
| Place it in a new folder | 63 ms | 997 ms | 15.84 | 6.7 MB | 5.7 MB |
| Check the folder that has it | 43 ms | 1273 ms | 29.91 | 5.3 MB | 4.4 MB |
| Read the tool index over HTTP | 692 ms | 1426 ms | 2.06 | 11.6 MB | 10.3 MB |
| Save 5,000 proof records, 50 at a time | 5637 ms | 5963 ms | 1.06 | 35.1 MB | 22.9 MB |
| Look up 5,000 proof records | 1599 ms | 320 ms | 0.20 | 28.9 MB | 8.2 MB |
| Delete half of them and clean up | 210 ms | 239 ms | 1.14 | 24.7 MB | 26.7 MB |

- **Results on Linux** (the same machine in a container, `aarch64`, ext4, median of ten
  runs; the compiler has 153 files and 505 MB there):

| Event | Python | Rust | Rust / Python | Memory, Python | Memory, Rust |
|---|---|---|---|---|---|
| Save the Rust compiler in a new store | 770 ms | 1577 ms | 2.05 | 7.6 MB | 6.7 MB |
| Place it in a new folder | 68 ms | 142 ms | 2.07 | 6.5 MB | 6.7 MB |
| Check the folder that has it | 205 ms | 1135 ms | 5.54 | 7.4 MB | 5.5 MB |
| Read the tool index over HTTP | 162 ms | 317 ms | 1.95 | 11.7 MB | 11.1 MB |
| Save 5,000 proof records, 50 at a time | 3420 ms | 1912 ms | 0.56 | 32.4 MB | 16.7 MB |
| Look up 5,000 proof records | 1749 ms | 221 ms | 0.13 | 28.3 MB | 9.0 MB |
| Delete half of them and clean up | 210 ms | 146 ms | 0.70 | 23.0 MB | 21.8 MB |

- The clean-up passes `live_digests` of the sweep to the compaction. With
  `kept_digests`, which also has the dead records that share a pack with a live one, the
  store keeps 15.3 MB instead of 1.3 MB and the clean-up takes ten times as long.
  `_sweep_and_compact` in `_local_strongroom.py` passes `kept_digests`.

- **Causes, each found with a profiler.** The last column is from a trial copy of the
  crate, without Python. Phase 4 says what is fixed.

| Cause | Where | Slow event | With a trial fix |
|---|---|---|---|
| `sha2` 0.10 does not use the hash instructions of ARM processors: 489 MB/s, and Python has 3,010 MB/s. Version 0.11 uses them, with no change in our code | `packages/rust/strongroom/Cargo.toml` | Save, check | Save: 1,580 ms |
| Placing a folder flushes every new file to the disk, 5 ms each. The Python one does not. The files can be placed again from the store | `create_view_at` in `views.rs` | Place | 65 ms |
| Making the folders read-only also changes every file, after the details of the files were recorded. The record never matches, so every check hashes all files | `seal_dirs_readonly_recursive` in `views.rs` | Check | 3 to 8 ms, with the next one |
| A file that was written less than 2 s before the folder was ready counts as unproved forever, and a fast placement is ready in less | `STAT_MARGIN_NS` in `views.rs` | Check | 3 to 8 ms, with the one above |
| A fetched object is flushed to the disk about three times, one object after the other | `persist_fetched_object` in `objects.rs` | Index | not tried |

- The Rust strongroom refuses to save a folder that the Python one has placed, because
  the marker file has another form. Our tools need new stores and folders at the switch.
- On Windows the Rust strongroom records the path of a placed folder in its long form,
  `\\?\D:\...`. Code that compares `ViewRecord.at` with a path as text finds nothing.

### Phase 2: the crate's benchmarks

- Status: landed
- Depends on: none
- Deliverables: `packages/rust/strongroom/benches/`, one file per area, written with
  Criterion. A second binary measures peak memory and the number of allocations with a
  counting allocator.

| Area | What is varied |
|---|---|
| Reading and writing objects | 100 bytes to 1 GB; whole, streamed, and part of a file; packed and loose |
| Finding an object | 1,000 to 1,000,000 objects; present and absent |
| Chunking, hashing, compression | each algorithm; text, program files, random bytes; a small edit in a large file |
| Saving and placing directories | many small files, few large ones, deep trees; clone, hard link and copy; unchanged and one changed |
| Maps and refs | 100 to 1,000,000 keys; one change, many changes, listing, comparing |
| Merges and history | size of the change; length of the history |
| Clean-up and compaction | share of the store that is garbage |
| Remote stores | many small objects, one large one; added delay per request |
| Several at once | 1, 2, 4, 8 and 16 threads, and separate processes |

- `packages/rust/os/benches/` measures a clone, a hard link and a copy of one file, for
  #2622.
- Benchmarks use public names. They reach the hidden `internals` module only for
  chunking, hashing and compression.
- **Acceptance:**
  - `cargo bench` for the crate finishes in 15 minutes or less on this Mac. A `--quick`
    run finishes in about three minutes.
  - The report says how much two runs of the same commit differ, per benchmark.
  - The note gets a table of the first results, and a list of the results that look
    wrong with a cause for each.

- **Two full runs on this Mac** took 12 minutes each, and a `--quick` run about three.
  Half of the 185 results differed by 1.4% or less, and nine in ten by about 10% or less. The largest
  differences are in plain writes of 5 and 60 MB, which the disk decides. Other programs
  used the machine: an earlier pair of runs, with the same benchmarks for most areas,
  differed by more than 10% in 52 of 183 results. The memory and the number of
  allocations were the same each time. A comparison of two commits needs a machine that
  does nothing else.

| What | Result |
|---|---|
| SHA-256, BLAKE3, cutting into chunks | 0.49, 2.3 and 3.3 GB/s |
| Write one object of 10 KB, 1 MiB, 64 MiB | 0.81, 5.5 and 292 ms |
| The same 10 KB, flushed to the disk | 22 ms |
| Read one object of 10 KB from a pack | 5.7 µs |
| Find an object among 1,000, 100,000 and 1,000,000 | 7, 10 and 11 µs |
| Open a store of 100,000 and 1,000,000 objects and read one | 24 and 131 ms |
| Save 2,000 small files, new and unchanged | 113 and 158 ms |
| Place them, read-only and writable | 142 and 99 ms |
| Read one key of 10,000 and 1,000,000 | 50 and 147 µs |
| Change 1 and 100 keys of 1,000,000 | 2.3 and 330 ms |
| Merge two trees of 5,000 files with 100 changes each | 91 ms |
| Save 200 objects from 1 and 16 threads each | 12 and 130 ms |
| Fetch a folder of 201 files, with 0, 5 and 50 ms of wait per request | 0.12, 0.6 and 4.0 s |
| Peak memory to save a file of 1 GiB, whole and in chunks | 1.2 and 69 MiB |
| Peak memory to compact 50,000 objects | 68 MiB |

- **What looks wrong, beside the causes of phase 1.** Each cause was found with a
  profiler or by counting. Phase 4 says what is fixed.

| Result | Cause |
|---|---|
| 16 threads read 220,000 objects a second, and one thread 184,000. Changing 100 keys of 10,000 takes 73 ms, and building the whole map takes 79 ms | Each look-up asks the operating system three times whether the index files changed, and once for a deletion mark (`refresh_midx_view`, `is_erased`). That is most of the time in both |
| Saving an unchanged folder of small files takes longer than saving it the first time | Each file takes and releases the lock of the whole store, and writes the owner's record into it (`record_and_verify_existing_local`) |
| Writing 1 MiB that the store already has takes 7.7 ms, and new data 5.5 ms | The bytes are hashed three times, and new data twice (`put_raw`, `put_unchunked_stream`) |
| Fetching a folder makes one request per file, though its small files are in one pack | No step asks for the parts of a pack together. `Store::prefetch` fetches only the lists of files |
| Placing 40 nested folders takes 56 ms read-only, and 7 ms writable | Making a folder read-only goes through everything below it, for each level (`seal_dirs_readonly_recursive`, as in phase 1) |
| Compressing with a dictionary takes 19 µs for 1 KiB, and 4 µs without | The dictionary is hashed at each call to find its prepared form |
| Opening a store of 1,000,000 objects takes 131 ms | The index files are hashed whole. SHA-256 with the processor's instructions would take a sixth of that |

### Phase 3: the benchmark extensions and CI

- Status: active. Two pull requests: `fm bench` with both extensions, then CI, the
  history and Windows. Both are on `main`. `packages/rust/os` and `packages/rust/strongroom`
  ran in CI on Linux, on Windows with NTFS and on a Dev Drive, and their results are in
  the history. Open are the first runs on macOS, which wait until macOS runs in CI again,
  and with them the end of the temporary coverage floor of `packages/extensions/benchmarks`.
- Depends on: phase 2
- Deliverables:
  - Two extensions, split like `coverage` and `nextest`, so that another language can
    be added without changing the first one. They need no new name on PyPI until we
    decide to publish them.
    - `packages/extensions/benchmarks` has `fm bench <package>`, the form in which every
      benchmark tool hands over its results, the CI run, the saved history and the
      comparison of two commits. It knows no language and no benchmark tool.
    - `packages/extensions/criterion` runs a crate's Criterion benchmarks and hands over
      the results.
  - A short set in `packages/python/strongroom` that measures the cost of calling Rust
    from Python: many small reads, a large read, and a listing. It is the second tool
    that hands over results in the shared form.
  - The numbers come from the files that Criterion saves. Criterion calls them private,
    but their form is the same in 0.3.6, 0.5.1 and 0.8.2, and `Cargo.lock` fixes the
    version. A file with another form stops the run.
  - `fm bench <package> --base=<commit>` measures two commits on one machine and says
    which benchmarks changed.
  - A CI workflow started by hand, for one package, on Linux, macOS or Windows. Nothing
    else runs in it.
  - Results saved as a series on a git ref, next to the `metrics` series.
  - Windows runs on NTFS and on a real Dev Drive, for #2622: how long a clone takes, how
    much the virtual disk grows per clone, how long setting the final file size takes,
    and a copy that is flushed to disk.
  - The comparison of phase 1 in the same workflow.
- **How the CI run is built:**
  - `fm ci.dispatch --trigger=benchmarks --inputs=package=<path>,runner=<runner>` starts
    it. One job measures without write access. A second job, which runs none of the
    measured code, saves the results to `benchmarks/results`, for runs of `main` only.
  - `drive=dev` makes a real Dev Drive. `packages/rust/os` then reports how much its disk
    file grows per clone, and how long clones take with and without growth. It also
    measures a file of a whole number of clusters against one that is 4 bytes longer.
  - `fm bench packages/workshop-e2e` is the comparison of phase 1.
- **Found on the way:** since 2027-01-01 no command could write a series of its extension,
  because the workshop did not recognise which extension a command belongs to. The index
  of the observatory was last written on 2026-12-31. It is fixed with this phase.
- **Acceptance:**
  - One CI run per operating system for `packages/rust/strongroom` finishes green, and
    its rows are on the ref.
  - `fm bench packages/rust/strongroom --base=<commit without an added delay>` reports the
    change. A run against the same commit reports none.
  - `fm test packages/extensions/benchmarks packages/extensions/criterion` passes,
    including a benchmark that crashes, output that cannot be read, and a second,
    made-up benchmark tool that hands over results without Criterion.

### Phase 4: fix what was found

- Status: active. The fixes below are made and measured on all three systems. Open is
  Willem's answer.
- Depends on: phase 1. The Windows numbers need phase 3.
- Deliverables: each cause of phases 1 and 2 is fixed in the crate, and the comparison is
  measured again.
- **Fixed:**
  - `sha2` 0.11 hashes with the instructions of ARM processors.
  - Placing a folder flushes nothing. The files can be placed again from the store.
  - Making a placed folder read-only leaves files alone that are read-only already, and
    how long a new file stays in doubt depends on how exact its time is. A check reads
    only changed files.
  - The stat cache and the list of a writer's objects are not flushed.
  - Bytes that are written to the store are hashed once.
  - The small files of a folder are fetched together: 8 requests for 201 files, where it
    was 216.
  - A look-up asks the operating system less often whether the index changed.
- **The comparison on this Mac again** (median of ten runs, commit `8751d7b826`):

| Event | Python | Rust | Rust / Python | Memory, Python | Memory, Rust |
|---|---|---|---|---|---|
| Save the Rust compiler in a new store | 1701 ms | 1036 ms | 0.61 | 10.4 MB | 7.4 MB |
| Place it in a new folder | 60 ms | 34 ms | 0.57 | 6.5 MB | 5.9 MB |
| Check the folder that has it | 42 ms | 5 ms | 0.11 | 5.2 MB | 3.4 MB |
| Read the tool index over HTTP | 661 ms | 1636 ms | 2.47 | 11.4 MB | 10.3 MB |
| Save 5,000 proof records, 50 at a time | 5606 ms | 4187 ms | 0.75 | 35.2 MB | 23.2 MB |
| Look up 5,000 proof records | 1597 ms | 258 ms | 0.16 | 29.0 MB | 8.4 MB |
| Delete half of them and clean up | 220 ms | 225 ms | 1.02 | 24.7 MB | 26.8 MB |

- **And on Linux** (the same container as in phase 1):

| Event | Python | Rust | Rust / Python | Memory, Python | Memory, Rust |
|---|---|---|---|---|---|
| Save the Rust compiler in a new store | 716 ms | 652 ms | 0.91 | 7.7 MB | 6.5 MB |
| Place it in a new folder | 68 ms | 12 ms | 0.18 | 6.5 MB | 6.7 MB |
| Check the folder that has it | 206 ms | 177 ms | 0.86 | 7.4 MB | 5.6 MB |
| Read the tool index over HTTP | 167 ms | 308 ms | 1.84 | 11.7 MB | 11.0 MB |
| Save 5,000 proof records, 50 at a time | 3555 ms | 1330 ms | 0.37 | 32.4 MB | 16.7 MB |
| Look up 5,000 proof records | 1719 ms | 186 ms | 0.11 | 28.3 MB | 9.2 MB |
| Delete half of them and clean up | 211 ms | 122 ms | 0.58 | 23.1 MB | 21.9 MB |

- **The tool index after that.** The event fetched 70 separate documents, one after the
  other, and each was saved and flushed on its own. `Store::fetch_many`, in Python
  `Store.fetch_many`, fetches a list of objects together, in 5 requests for 50 small ones
  where it was 54. The event uses it on the Rust side:

| Event | Python | Rust | Rust / Python | Memory, Python | Memory, Rust |
|---|---|---|---|---|---|
| Read the tool index over HTTP, this Mac | 697 ms | 390 ms | 0.56 | 11.7 MB | 11.4 MB |
| Read the tool index over HTTP, Linux | 162 ms | 80 ms | 0.49 | 11.7 MB | 15.5 MB |

- Our tools read these documents one at a time, when they need one. They gain from
  `fetch_many` only once they ask for several together.
- **Windows showed what Linux hid.** In the first run there, cleaning up took 727 ms with
  the Rust one and 514 ms with the Python one. The Rust one asked the file system about
  every object, several times, and a save into a map recorded and checked every value of
  the changed nodes. Counted with `strace` on Linux:

| Calls to the operating system | Before | After | Python |
|---|---|---|---|
| Delete half of 5,000 records and clean up | 83,758 | 21,722 | 2,017 |
| Save 5,000 records, 50 at a time | 1,289,206 | 146,432 | 84,027 |

- **Windows after that** (CI runner, 4 processors, NTFS, `8f0ca16f89`, median of ten runs):

| Event | Python | Rust | Rust / Python | Memory, Python | Memory, Rust |
|---|---|---|---|---|---|
| Save the Rust compiler in a new store | 1840 ms | 1610 ms | 0.88 | 8.0 MiB | 4.1 MiB |
| Place it in a new folder | 805 ms | 116 ms | 0.14 | 6.7 MiB | 3.9 MiB |
| Check the folder that has it | 124 ms | 15 ms | 0.12 | 5.7 MiB | 1.8 MiB |
| Read the tool index over HTTP | 428 ms | 130 ms | 0.30 | 11.4 MiB | 11.8 MiB |
| Save 5,000 proof records, 50 at a time | 9220 ms | 3160 ms | 0.34 | 33.6 MiB | 16.7 MiB |
| Look up 5,000 proof records | 5370 ms | 789 ms | 0.15 | 27.3 MiB | 6.9 MiB |
| Delete half of them and clean up | 537 ms | 302 ms | 0.56 | 22.5 MiB | 18.8 MiB |

- **Linux after that** (CI runner, 4 processors, ext4, the same commit):

| Event | Python | Rust | Rust / Python | Memory, Python | Memory, Rust |
|---|---|---|---|---|---|
| Save the Rust compiler in a new store | 4210 ms | 4050 ms | 0.96 | 7.9 MiB | 9.1 MiB |
| Place it in a new folder | 111 ms | 22 ms | 0.20 | 6.9 MiB | 9.8 MiB |
| Check the folder that has it | 496 ms | 409 ms | 0.82 | 7.7 MiB | 8.2 MiB |
| Read the tool index over HTTP | 195 ms | 61 ms | 0.31 | 11.4 MiB | 17.3 MiB |
| Save 5,000 proof records, 50 at a time | 4610 ms | 1030 ms | 0.22 | 30.8 MiB | 18.4 MiB |
| Look up 5,000 proof records | 2380 ms | 341 ms | 0.14 | 27.2 MiB | 11.8 MiB |
| Delete half of them and clean up | 302 ms | 168 ms | 0.56 | 22.3 MiB | 23.1 MiB |

- **A Dev Drive has no comparison.** The Python strongroom cannot save a folder on ReFS,
  because the file numbers there are longer than 64 bits (#2652). `fm ci.fitness` measures
  the Rust side alone on such a disk and says so.
- **Known limits:** on Linux a placed file that is a hard link gets a new change time when
  another link to it is made or removed, so a check reads it again. A placed file that a
  power loss damaged is not reported by a check that trusts the recorded details.
- **Acceptance:** Willem reads the report for macOS, Linux and Windows and says that the
  wrapper can be published and our tools can move.

### Phase 5: diagrams in the observatory

- Status: pending
- Depends on: phase 3
- Deliverables: a page per package with time and memory per benchmark over commits. Each
  line has results from one kind of processor only, because CI machines differ.
- **Acceptance:** `fm observatory.build` makes the page from the saved series, and
  `fm test packages/extensions/observatory` passes.

## Temporary, replaced by

| Temporary | Replaced by |
|---|---|
| The pure Python side of `fm ci.fitness` | Removed with the pure Python strongroom. The events stay, with the Rust side alone. |

## Decision record

- 2026-12-31: benchmarks cover time and memory, can run for a single package, run in CI
  on demand and alone, and keep their history on refs for the observatory.
- 2027-01-02: fitness is tested before the wrapper is published, because a bad
  regression found after the switch would slow every CI run that should fix it.
- 2027-01-02: the Python comparison is limited to whole events. The two implementations
  have diverged and that is not fixed. The crate's benchmarks are the detailed ones.
- 2027-01-02: the benchmarks report and Willem judges the numbers. No limit is built in.
- 2027-01-02: the structure and the display of benchmarks are shared by all languages,
  as they are for coverage and proofs. `benchmarks` has the shared part, and one
  extension per benchmark tool feeds it, `criterion` first.
- 2027-01-02: #2622 is part of the Windows measurements.
- 2027-01-02: `cargo-criterion` is not used. Its last release is from 2021, it has no
  programs to download for our platforms from its authors, and it only translates what
  Criterion saves anyway. `cargo bench` runs the benchmarks.
- 2027-01-02: phase 3 is two pull requests, because more would cost more than they give.
- 2027-01-02: a package can list a plain program as a benchmark. The program writes its
  results to a file in the shared form. Calls from Python to Rust are measured this way.
- 2027-01-02: the short set for calling Rust from Python moves from phase 2 to phase 3.
  It needs the shared form for results, which phase 3 makes.

## Open

None.
