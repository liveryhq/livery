# Strongroom chunking: FastCDC 2020 cuts, nested recipes, packed chunks

Status: complete

Makes large files practical in `packages/rust/strongroom`. Three faults in
`livery-strongroom` `0.1.0` are measured and fixed here:

1. The `fastcdc` masks test only the lowest 17 and 15 bits of the hash, so a cut depends
   on the last 15 to 17 bytes. FastCDC (2016 and 2020) spreads the mask bits so that it
   depends on 48. Two versions of our source tar store at 98.2% of their combined size
   with our cuts and at 81.9% with the cuts of the `fastcdc` crate at level 2.
2. `put_chunked_stream` writes one flat recipe of 41 bytes per chunk. A 1 TiB file has
   about 13.5 million chunks, so its recipe is about 550 MB, read whole for any read and
   written whole after any edit.
3. Chunks above `pack_threshold` (64 KiB) become loose files. That is 69% of the chunks
   of random data at the default sizes, about 9 million files for 1 TiB.

Not covered: layers for `index/midx`, `if_match` on `Tier::put`, deltas between matching
chunks of two large files, and `packages/strongroom` (Python), which keeps its own chunker
until it is retired.

## Ground-truth contracts (do not violate)

1. **The spec owns the cuts.** `spec/chunkers.md` states the table, the masks, the scan
   and the cut position completely. Another implementation reproduces every cut from it
   without reading our source. Vectors contain real cuts.
2. **No new runtime dependency.** The cut function is ours, written from the paper's
   algorithm and our existing function. The `fastcdc` crate is a dev-dependency only, and
   none of its code is copied. Only its mask constants are used, and the spec names their
   source.
3. **Cuts match `fastcdc::v2020` at `Normalization::Level2`** for every size the crate
   accepts and we accept.
4. **Reading never runs the chunker.** A reader accepts any nesting of recipes that
   `spec/recipe.md` allows, whatever rule grouped them. No store with files chunked by
   `0.1.0` exists, so nothing is kept for one.
5. **One file, one digest.** The same bytes at the same chunk sizes give the same root
   recipe, whatever the read size of the stream, the state of the store or the platform.
6. **Memory stays bounded.** Ingest of one file uses memory that does not grow with the
   size of the file, apart from the digests of its chunks.
7. **Crash safety and garbage collection are unchanged.** Staged bytes are private until
   commit, and a dropped batch leaves nothing in `objects/`.
8. `#![forbid(unsafe_code)]` and a green `fm check` hold at the end of every phase, and
   no line of a source file that a phase changes is left uncovered by that phase.

## Phases

### Phase 1: Own FastCDC 2020 cut function

Status: landed
Depends on: none

#### Deliverables

- `src/chunkers.rs`:
  - The gear table as 256 constants: entry `b` is the first 8 bytes, big-endian, of the
    MD5 of byte `b` repeated 64 times. This replaces the SHA-256 table.
  - Spread masks at normalization level 2, for `avg_size` from 8 KiB to 4 MiB.
  - A scan that hashes two bytes per step. The byte that completes a match starts the next
    chunk, where `0.1.0` ended the previous chunk with it.
  - `invalid_chunk_size` for an odd `min_size` or `max_size` and for `avg_size` above
    4 MiB, in every build.
- `spec/chunkers.md`: the full algorithm, constants and refusals.
- `spec/vectors/chunkers.json`: cases generated with the `fastcdc` crate whose input is
  defined in the spec and gives many cuts of every kind: strict mask, loose mask, and
  `max_size`.
- Tests: the one-byte-per-step form as a reference, compared on random inputs, and the
  `fastcdc` crate compared on random inputs, sizes and lengths.

#### Acceptance

- [x] `fm -C=<worktree> test packages/rust/strongroom` exits 0 with the new vectors, the
      reference comparison and the crate comparison.
- [x] `cargo tree -e normal` for the crate lists no `fastcdc`.
- [x] `fm -C=<worktree> coverage.report packages/rust/strongroom` lists no uncovered line
      that this phase added or changed.
- [x] `fm -C=<worktree> check` exits 0.

#### Audit

2027-01-01, macOS arm64, worktree `feat/strongroom-chunking`:

- `test.nextest` exits 0. Our cuts equal those of `fastcdc` `5.0.0` and of the one-byte
  form in the spec on 31 inputs at four size settings. The table and the masks for all
  ten average sizes equal the crate's.
- `cargo tree -e normal --all-features` lists no `fastcdc`.
- `coverage.report` lists no line of `chunkers.rs`. The crate measures `99.5%`.
- `lint.kani` exits 0 with the added proof that one two-byte step equals two one-byte
  steps.
- `fm check` exits 0.

### Phase 2: Nested recipes cut by content

Status: landed
Depends on: Phase 1

#### Deliverables

- A recipe builder that groups segments as they arrive. A group ends after a segment whose
  digest ends in a zero byte, once the group has at least 64 segments, and always at 1,024
  segments. Each group is stored as an `SRR1` recipe, and the level above lists the groups
  as `[4, digest, span_size]` segments, grouped by the same rule. The first level with one
  group is the root.
- So a file of at most 64 chunks keeps one flat recipe, a group averages about 320
  segments and 13 KB, and no recipe of chunks exceeds 48 KiB. A 1 TiB file has three
  levels.
- `spec/recipe.md`: the rule, and that a reader accepts any nesting within the depth limit.
- `spec/vectors/recipe.json`: a list of segments with the expected root digest at one, two
  and three levels.
- A bounded cache of decoded child recipes in `ObjectReader`, so a sequential read decodes
  each child once.

#### Acceptance

- [x] `fm -C=<worktree> test packages/rust/strongroom` exits 0 with tests that: insert one
      chunk in a large file and count the new recipe objects (at most two groups per
      level), read one range and count the recipe objects fetched (one per level), and
      read a flat recipe written by `0.1.0`.
- [x] `fm -C=<worktree> coverage.report packages/rust/strongroom` lists no uncovered line
      that this phase added or changed.
- [x] `fm -C=<worktree> check` exits 0.

#### Audit

2027-01-01, macOS arm64, worktree `feat/strongroom-chunking`:

- `test.nextest` exits 0. The roots of seven files with one, two and three levels equal
  those of a separate Python program written from `spec/recipe.md`. The largest has
  150,000 chunks.
- One chunk inserted at six places in a file of 20,000 chunks makes two or three new
  recipes, the root included.
- A read of 100 bytes in a two-level file opens one recipe below the root. A read from
  start to end opens each recipe once. The same file checks out, survives a sweep and
  imports into another store.
- A recipe that lists every chunk in one level, the form `0.1.0` writes, still reads. The
  test builds that recipe itself and does not use a store that `0.1.0` wrote.
- `coverage.report` lists no line that this phase added or changed. The crate measures
  `99.5%`.
- `fm check` exits 0.

### Phase 3: Chunks always go in packs

Status: landed
Depends on: Phase 2

#### Deliverables

- `put_chunked_stream` stages every chunk and recipe for a pack, whatever its size.
  `pack_threshold` decides only for objects stored whole, because a checkout can clone a
  whole file and never a chunk.
- `WriteBatch` holds packed objects in memory until commit today. It writes a staged pack
  under `index/writers/` each time the staged bytes reach `policy.pack_target`, and commit
  moves the staged packs into `objects/pack/`. Reads inside the batch find staged objects
  in those files, and a dropped batch removes them.
- The batch keeps the bytes of objects that were already stored up to the same limit, so
  that storing a large file again does not fill memory either.
- `compact` and `import_pack` keep chunks packed: neither writes a chunk as a loose file.
- `compact` reads one pack at a time and writes each new pack when it is full, unless a
  dictionary or deltas are asked for.
- `crc32c` takes eight bytes per step, because it now covers all file data.
- `spec/layout.md` and `spec/pack.md`: what is packed and what is loose.

#### Acceptance

- [x] `fm -C=<worktree> test packages/rust/strongroom` exits 0 with tests that: store a
      chunked file and count zero loose files, bound the heap with a counting allocator by
      `pack_target` plus 3 MiB for storing and by two packs plus 3 MiB for compacting,
      drop a batch after a staged pack and find nothing left, and fail a commit between
      two packs and recover.
- [x] `fm -C=<worktree> coverage.report packages/rust/strongroom` lists no uncovered line
      that this phase added or changed.
- [x] `fm -C=<worktree> check` exits 0.

#### Audit

2027-01-01, macOS arm64, worktree `feat/strongroom-chunking`:

- `test.nextest` exits 0. `src/tests/staging.rs` has the tests for dropped, failed and
  repeated commits, erasure, labels, imports and the heal of a loose chunk.
  `tests/bounded_memory.rs` counts heap bytes with a 32 MiB file and 2 MiB packs.
- A release build of the commit before this phase against this one, with 1 GiB that does
  not compress and the default durability:

  | | Before | After |
  | --- | --- | --- |
  | Store the file | 67 s | 12 to 13 s |
  | Store it again | 75 to 104 s | 4 to 6 s |
  | Peak heap while storing | 320 MiB | 69 MiB |
  | Files in `objects/` | 11,860 | 34 |

- With 512 MiB and durability `os`, the best of five alternating runs is 6.6 s before and
  3.2 s after for storing, and 1.8 s and 1.9 s for a checkout. The machine was busy, and
  single runs differ by a factor of three.
- Compacting the 1 GiB store peaks at 135 MiB. It peaked at 3,085 MiB when chunks were in
  packs and `compact` still loaded everything it rewrites.
- `coverage.report` lists no line that this phase added or changed.
- `fm check` exits 0.

### Phase 4: Fetched chunks saved together

Status: landed
Depends on: Phase 3

#### Deliverables

- `src/fetched_parts.rs`: before a checkout writes a chunked file, it fetches the chunks and
  recipes that are missing here and saves them in packs, one pack at a time. A recipe is
  saved no later than what it names, so a sweep in between keeps the chunks.
- When saving fails, the checkout goes on and reads each chunk from the source, as before.
- `spec/layout.md`: the rule.

Not covered: chunks are still requested one after another, and a read of a chunked file
through `ObjectReader` still saves each chunk that it fetches alone.

#### Acceptance

- [x] `fm -C=<worktree> test packages/rust/strongroom` exits 0 with tests that: count no
      loose file and few packs after a checkout through a source, keep what was fetched
      before a failure, check out while the store cannot save, and leave an erased chunk
      erased.
- [x] `fm -C=<worktree> coverage.report packages/rust/strongroom` lists no uncovered line
      that this phase added or changed.
- [x] `fm -C=<worktree> check` exits 0.

#### Audit

2027-01-01, macOS arm64, worktree `fix/strongroom-fetch-chunks-together`:

- A 64 MiB file checked out through a folder source takes 0.49 s and leaves 8 files in
  `objects/` at the default durability. It took 18.6 s and left 1,035 files before, of which
  `compact` kept 743.

## Temporary, replaced by

| Scaffold | Replaced by | Status |
| --- | --- | --- |
| None | | |

## Decision record

- **2027-01-01, Willem:** Write our own cut function instead of taking a runtime
  dependency for something this central, and make its cuts match the `fastcdc` crate.
- **2027-01-01, Willem:** This is its own plan, because the Rust strongroom plan is done
  and `0.1.0` is released.
- **2027-01-01, Willem:** Work proceeds in a worktree. Nothing merges to `main` until
  Willem says so.
- **2027-01-01:** The chunker keeps the label `fastcdc`. `0.1.0` was released on the same
  day, no crate in this workspace depends on it, and no package outside strongroom turns
  chunking on, so files chunked by `0.1.0` are not expected to exist.
- **2027-01-01:** Level 2 is the default because the FastCDC paper measures its best
  deduplication there. It also did best on the two of our three file pairs that
  deduplicate at all.

- **2027-01-01:** Coverage is judged on the lines a phase changes. The crate
  measures `99.5%` on macOS with Phase 1, every uncovered line is in a file that Phase 1
  leaves alone, and the floor judges the union of the CI legs.
- **2027-01-01:** Phase 3 also changes `compact`. With file data in packs, loading every
  rewritten object would take more memory than the store has data.
- **2027-01-01:** A commit gives the files it moves the time of the commit. Compaction takes
  the modification time of a pack for the time at which it was stored, and a batch can
  have written it hours before.
- **2027-01-01:** The space of single chunks comes back with `compact`. A sweep alone freed
  the loose ones before. `spec/layout.md` states it.
- **2027-01-01, Willem:** No store written by `0.1.0` exists, so reading one is not a
  requirement and needs no test.
- **2027-01-01:** The default sizes stay 16, 64 and 256 KiB. Eight series of public files
  were measured at average sizes from 8 KiB to 1 MiB, always with a quarter of the average
  as minimum and four times the average as maximum: 20 versions of kernel source, Node,
  Rust stable and nightly, torch, uv, a SQLite file edited in place, and Wikipedia text.
  Stored size counts zstd level 3, recipes and index rows. The table gives it relative to
  64 KiB, as a geometric mean over the series.

  | Average size | 16 KiB | 32 KiB | 64 KiB | 128 KiB | 256 KiB |
  | --- | --- | --- | --- | --- | --- |
  | All versions | 106.6% | 102.3% | 100% | 97.5% | 96.9% |
  | Versions after the first | 92.8% | 95.7% | 100% | 103.3% | 107.3% |
  | SQLite, versions after the first | 71% | 80% | 100% | 132% | 177% |
  | torch, versions after the first | 132% | 115% | 100% | 89% | 83% |

  Small chunks find more repeats, and large chunks compress better. No size wins both, and
  the neighbours of 64 KiB are within 5% of it on average. Other ratios of minimum and
  maximum to the average were not measured.
- **2027-01-01, Willem:** The three phases land through the merge queue. The fetch of
  missing chunks (Open, item 1) is a pull request of its own.
- **2027-01-01, Willem:** The fetch of missing chunks is fixed in a pull request of its own,
  as Phase 4.

## Open

None.
