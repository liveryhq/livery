# Commit-Graph and Path-Bloom Index (`index/dag`)

`index/dag` (`SRDAG\x00\x00\x01`) is a disposable, atomically replaced binary table
indexing `SRV1` commit topology, topological generation numbers, root tree
digests, and first-parent changed-path Bloom filters. Like `index/midx`,
deleting `index/dag` (and its companion L0 delta `index/dag.log`) loses zero
data; `index/dag` verifies its 32-byte trailer digest on open, rebuilds
automatically via iterative post-order DFS if absent or corrupt, updates
synchronously under `index/seal.lock` whenever `SRV1` objects land (appending to
`index/dag.log` up to `1,024` commits before folding into `index/dag`), drops
removed entries during `sweep()` and `erase()`, and is queried via `RandomAccess`
(`livery_os::open_readonly_shared` + `read_exact_at` on `LocalTier`,
`Tier::get_range` on non-`fs` tiers) with zero `unsafe` `mmap`.

## Binary Layout (`SRDAG\x00\x00\x01`)

1. **Header (`16` bytes, big-endian):**
   - `magic`: `b"SRDAG\x00\x00\x01"` (`8` bytes)
   - `flags`: `u16` (`0`)
   - `reserved`: `u16` (`0`)
   - `entry_count`: `u32` (`N`)
2. **Fanout table (`1,024` bytes):**
   - `256` monotonic big-endian `u32` cumulative counts keyed by `digest[0]`
     (`fanout[255] == N`).
3. **Sorted digest lookup table (`N * 36` bytes):**
   - Strictly sorted unique `(digest: [u8; 32], row_id: u32)` entries
     (`row_id < N`, each `row_id` `0..N` referenced once). Decoupling sorted
     digest position from append-only `row_id` rows allows incremental commits
     to rewrite Section 3 sequentially while appending to Sections 4-6 without
     remapping existing parent `row_id`s or `bloom_offset` values.
4. **Per-`row_id` commit rows (`N * 52` bytes, big-endian):**
   - `tree`: `[u8; 32]` (root `SRT1` or `SRP1` digest of the `SRV1` version)
   - `p0`: `u32` (`u32::MAX` when parentless or when parent 0 is an unindexed
     shallow cut)
   - `p1`: `u32` (`u32::MAX` when `<= 1` indexed parent; `row_id` of parent 1
     when `2` parents and `< 0x8000_0000`; when high bit `0x8000_0000` is set,
     `p1 & 0x7FFF_FFFF` indexes `start` in Section 5, where `extra[start]` holds
     `extra_len` followed by `extra_len` parent `row_id`s for `p1, p2, ...`)
   - `generation`: `u32`:
     - `0` when `DAG_FLAG_SHALLOW_BOUNDARY` (`0x0002`) is set (because at least
       one `SRV1` parent is a `PrunedCut` or missing shallow boundary) or when
       any parent has `generation == 0`.
     - `1` for true root commits (`parents.is_empty()`).
     - `max(parent.generation) + 1` when all parents have `generation > 0`.
   - `bloom_offset`: `u32` (byte offset into Section 6)
   - `bloom_len`: `u16` (byte length of this row's Bloom slice in Section 6; `0`
     when `DAG_FLAG_BLOOM_ALL` is set or zero paths changed)
   - `flags`: `u16`:
     - `0x0001 = DAG_FLAG_BLOOM_ALL` (set when `p0 == u32::MAX`, when first-parent
       changed paths + ancestor prefixes exceed `512`, or when the first-parent
       diff fails or reads more than `4,096` blocks or `64 MiB`)
     - `0x0002 = DAG_FLAG_SHALLOW_BOUNDARY` (set when one or more declared
       `SRV1` parents sit on a `PrunedCut` shallow horizon)
5. **Octopus extra-parent `u32` table (`4 + 4 * M` bytes, big-endian):**
   - `u32` element count `M`, followed by `M` big-endian `u32` values encoding
     length-prefixed runs `[len, p1_row_id, p2_row_id, ...]`.
6. **First-parent changed-path Bloom filter slab (`B` bytes):**
   - Computed strictly over first-parent `diff_trees(p0.tree, v.tree)` (never
     setting `DAG_FLAG_BLOOM_ALL` merely because `>= 2` merge parents exist).
   - Collects every changed relative path (for example `"a/b/c.rs"`) together
     with every ancestor directory prefix (`"a"`, `"a/b"`).
   - Collects every directory whose digest differs between the two trees or that
     exists in one of them only. An added or removed empty directory is
     therefore a key, although `diff_trees` reports no entry for it.
   - Stops at the 513th key, so an import does not pay for the rest of a large
     change.
   - Allocates `ceil((10 * key_count) / 8)` bytes (minimum `8` bytes when
     `1 <= key_count <= 512`; `0` bytes when `key_count == 0` with empty diff)
     and sets `k = 7` bits per UTF-8 key using double hashing
     `bit_i = (h1.wrapping_add(i.wrapping_mul(h2))) % bit_count` extracted from
     `crc32c(key)` and `crc32_ieee(key)` (with odd `h2`).
7. **Trailer (`32` bytes):**
   - Address-space digest (`sha256` or `blake3` matching `strongroom.cbor`) over
     all preceding bytes.

## Query Semantics

- **Priority-queue ancestry (`merge_base` and `monotone`):** Walks a max-heap
  ordered by `(generation, row_id)` without opening `.pack` files. Whenever any
  active frontier node carries `generation == 0`, generation-floor cutoffs are
  disabled and `DAG_FLAG_SHALLOW_BOUNDARY` nodes consult `index/pruned/*.cbor` /
  `SRV1` parents cleanly.
- **`Store::first_parent_may_touch(version, rel_path) -> Result<bool>`:**
  Normalizes `rel_path` (returning `Ok(true)` for empty/root queries, root
  commits, `DAG_FLAG_BLOOM_ALL`, or unindexed versions) and tests all `k = 7`
  Bloom bits in `O(1)` (`Ok(false)` guarantees `diff_trees(p0.tree, v.tree)` did
  not touch `rel_path` or any descendant under `rel_path`, and that no empty
  directory was added or removed at or under `rel_path`).
