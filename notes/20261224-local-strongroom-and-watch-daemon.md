# Local `strongroom` proof/coverage store and `fm watch` daemon

Status: ruled design record, 2026-12-24. Companion to Stage 5 and Stage 6 of
[20261217-workshop-roadmap.md](20261217-workshop-roadmap.md), building on the
repository dependency-graph and `Footprint` v2 rework
([20261223-repository-dependency-graph-plan.md](20261223-repository-dependency-graph-plan.md))
and tracked initially by issue `#2381`.

## Context

Today, local desk proof caching (`LOCAL` / `proved-local` in
`livery.workshop._proved`) is declared as a `git.Series(..., local=True)` on
`livery.git.StateStore`. Even though it never pushes to `origin`, every local
`fm test` or `fm check` writes loose blob, tree, and commit objects into
`.git/objects/` and updates `refs/workshop/proved-local` inside `.git/`.

That bootstrap scaffold breaks down in three ways:

1. **Read-only `.git/` sandboxes:** coding-agent sandboxes commonly protect
   `.git/` even inside an allowed workspace, so local runs drop `proved-local`
   writes with `EPERM` and wastefully re-run already-passed suites (`#2381`).
2. **Parallel worktree contention and GC churn:** linked worktrees share one
   `.git/objects/` pool and common ref namespace, causing lock contention and
   ephemeral desk commits that bloat `.git/`.
3. **High-frequency watcher writes:** a continuous background file watcher
   cannot commit trees into `.git/objects/` on every save cycle.

The dependency-graph rework
([20261223-repository-dependency-graph-plan.md](20261223-repository-dependency-graph-plan.md))
removes the remaining barriers to continuous background execution: one
`RepositoryGraph` with `locate(path)`, sub-file piece digesters,
`dep:interface` typecheck narrowing, compact path-interned `Footprint` v2, and
Phase 5's hermetic zero-checkout-write test enforcement.

## Rulings

### 1. Separate derivation caches from forge coordination state

Split `workshop`'s persistence boundary into two distinct classes:

- **Derivation facts** (unit proofs, `Footprint` v2 blobs, coverage line-format
  v3 parts, and Stage 6 `livery-fabric` build derivations): high-volume,
  immutable, content-addressed payloads accessed through a narrow
  `ProofStore` / `CoverageStore` interface.
- **Governance and coordination state** (`queue/*` leases, `workflows/*`):
  low-frequency state tied to branch and pull-request lifecycles, which stays
  on `livery.git.StateStore` (`refs/workshop/*`).

### 2. Rust `strongroom` replaces `StateStore` locally for proofs and coverage

On developer desks and agents, proofs, `Footprint` v2 payloads, and per-item /
reduced coverage parts move off `.git/objects/` into native Rust `strongroom`
under `.workshop/strongroom/`:

- **Shared object pool, isolated ref namespaces:** linked worktrees share one
  deduplicated CBOR/zstd content-addressed object pool (small-object slabs
  avoid loose-file explosion) while writing per-worktree ref namespaces with
  compare-and-swap `RefRecord`s and atomic ref `Group`s. Once strongroom's
  prolly-tree versioned sorted map lands ([musings.md](musings.md)), updating
  one test item becomes an `O(log N)` node-path write instead of rewriting a
  flat tree.
- **Warm seeding:** local `strongroom` seeds automatically from fetched
  `proved/main/*` and `coverage/*` baselines so a fresh checkout or worktree
  starts warm.
- **Unified Stage 5/6 engine:** the same local `strongroom` store later backs
  Stage 6 `livery-fabric` build derivations and lineage receipts without
  introducing a second cache daemon.
- **Sandbox and worktree safe:** living under gitignored `.workshop/` solves
  `#2381` natively — writable inside standard sandboxes, zero `.git/objects/`
  churn, and zero cross-worktree ref lock contention.

### 3. Keep `git` refs remotely by default; optional `strongroom` remote tiers

- **Zero-infrastructure default preserved:** remote CI sharing of proofs,
  coverage baselines, `ci.balance` measures, and escape tracking stays on
  compact `refs/workshop/*` git refs across GitHub, Gitea, and GitLab.
- **Opt-in accelerator:** workspaces that configure an HTTP/R2/S3 `strongroom`
  remote tier upgrade behind the exact same `ProofStore` / `CoverageStore`
  seam, sharing proofs, coverage parts, and `fabric` build outputs across desks
  and CI runners.

### 4. Continuous workspace watcher (`fm watch`) for near-instant `fm check`

A native background watcher daemon (`notify` over FSEvents, inotify, or
`ReadDirectoryChangesW`) keeps the checkout continuously checked:

- **Inverted footprint index:** holds `RepositoryGraph` (`locate(path)`),
  registered piece digesters (`digest_piece`), `dep:interface` digests, and an
  in-memory inverted index `(path_id | (path_id, piece_id)) -> {units, items}`
  built from `Footprint` v2.
- **Hermetic by construction:** depends on Phase 5's zero-checkout-write rule
  (no writes under the checkout root outside `.pytest_cache` and `.workshop/`)
  and `inside(footprint, unit_reach)` so background runs never trigger watch
  loops or race with edits.
- **Debounce, cancel, and land:** coalesces rapid saves, cancels superseded
  runs when newer edits arrive, and writes green/red proofs and per-item
  coverage parts into local `strongroom` continuously.
- **Instant `fm check`:** when invoked, `fm check` hashes current inputs
  against already-landed proofs in local `strongroom` and returns in tens of
  milliseconds when warm, executing only any unproved or still-in-flight delta.

## Staged path

1. **Issue `#2381` (immediate seam):** introduce the narrow local-desk
   `ProofStore` / `CoverageStore` boundary storing `proved-local` under
   worktree-local `.workshop/` instead of `.git/objects/` — unblocking agent
   sandboxes and parallel worktrees without locking in an ad-hoc permanent file
   format.
2. **Roadmap Stage 5:** back that seam with native Rust `strongroom`, Rust
   coverage/footprint hot paths, and the `fm watch` daemon.
3. **Roadmap Stage 6:** layer `livery-fabric` build derivations and optional
   HTTP/R2/S3 `strongroom` remote tiers onto the same store.
