# Directory Diff, Algebraic Conflicts, and `diff3` Text Merge

`Store::diff_trees`, `Store::merge_trees`, and `Store::merge_versions` operate
uniformly across flat `SRT1` ([tree.md](tree.md)) and large `SRP1`
`MapKind::Directory` ([prolly.md](prolly.md)) nodes, automatically promoting
merged directories above `256` entries or `16,384` encoded bytes to `SRP1` and
demoting smaller directories back to `SRT1`.

## Size of a Diff

A directory object can be named many times, so `n` small objects can describe
`2^n` paths. A diff visits a pair of directories that reports nothing once, but
reports every changed path. `DiffOptions::max_entries` ends a diff with
`FormatError(code="too_many_entries")` at the first change above the limit. There
is no limit by default.

## Algebraic 3-Way Entry Merge (`KIND_CONFLICT`)

Every directory entry `E` corresponds to an algebraic multiset difference
`(removes, adds)` of nameless non-conflict entry tails:

- An absent path has `(removes = [], adds = [])`.
- A clean entry `t` has `(removes = [], adds = [t])`.
- A conflict entry `[6, name, R, A]` has `(removes = R, adds = A)`.

Given `(base, ours, theirs)` at a path:

1. Form combined multisets `adds = ours.adds + theirs.adds + base.removes` and
   `removes = ours.removes + theirs.removes + base.adds`.
2. Cancel matching terms pairwise between `adds` and `removes`, deduplicate
   identical surviving `adds` terms when `removes` is empty (idempotent
   convergent edits), and sort each surviving multiset in canonical CBOR byte
   order (`simplify_conflict_terms`).
3. Outcome:
   - `adds == []`: entry is deleted from the merged directory.
   - `removes == []` and `len(adds) == 1`: clean resolved entry `adds[0]`.
   - All remaining terms are directories (`Tree` or `LargeDir`): recurse
     3-way into the subdirectories.
   - Otherwise: if `text_merge` is enabled and the conflict is a 2-side UTF-8
     text blob edit (`len(removes) == 1` and `len(adds) == 2`, all `Blob` or
     `Executable`, each `<= 16 MiB`, valid UTF-8 containing no NUL byte), attempt deterministic line-level `diff3` below. The
     result is executable as on the side that changed the bit, else as in `base`. If
     `diff3` conflicts (or `text_merge` does not apply), emit `[6, name, removes,
     adds]` and record the relative path in `MergeResult::conflicts`.

## Deterministic Line-Level `diff3`

1. **Line splitting (`split_lines_keepends`):** Split `base`, `ours`, and
   `theirs` into slices preserving line terminators (`\n`, `\r\n`, or bare `\r`).
2. **Myers shortest-edit-script matching:** For `(base, ours)` and
   `(base, theirs)`, strip identical leading and trailing line prefixes/suffixes,
   then run linear-space Myers divide-and-conquer (`O((N + M) D)` time,
   `O(N + M)` space) to obtain canonical monotonically increasing matching line
   index pairs `(base_i, side_j)`. One merge spends at most `2^25` steps on both
   matchings together. Each search for a middle snake between `n` and `m` lines
   spends `2 * (ceil((n + m) / 2) + 1) + 1` steps to clear its rows, then one
   step for each diagonal it extends and one for each line it matches on that
   diagonal. A merge that passes the limit is a line conflict.
3. **Edit hunk extraction and coalescence:** Maximal contiguous unmatched spans
   `[start..end)` in `base` paired with `[side_start..side_end)` in `ours` /
   `theirs` form edit hunks `(start, end, replacement)`. Zero-op spans are
   discarded.
4. **3-way hunk walk:** Walk `base` from line `0` to `len(base)` advancing
   `ours` and `theirs` hunk cursors:
   - Non-overlapping hunks (`ours.end <= theirs.start` without zero-width tie at
     the same insertion offset, or symmetric) apply cleanly in order.
   - Identical overlapping hunks (`ours.start == theirs.start`,
     `ours.end == theirs.end`, `ours.replacement == theirs.replacement`)
     coalesce cleanly once.
   - Any other overlap or distinct insertion at the same `base` line offset is a
     line conflict: abort text merge and preserve the exact algebraic
     `KIND_CONFLICT` entry `[6, name, removes, adds]` in the tree.
