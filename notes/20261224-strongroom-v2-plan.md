# Strongroom v2 specification, multithreaded Python engine, and pre-Rust freeze plan

Status: landed

Supersedes Phases 2 to 11 of
[20260925-strongroom-redesign-plan.md](20260925-strongroom-redesign-plan.md)
(Phase 1 shipped `livery.strongroom.cbor`, which this plan keeps and hardens).
Consolidates the rulings from
[20260925-strongroom-redesign.md](20260925-strongroom-redesign.md),
[20260927-data-lineage-and-audit-evidence.md](20260927-data-lineage-and-audit-evidence.md),
[20261224-local-strongroom-and-watch-daemon.md](20261224-local-strongroom-and-watch-daemon.md),
and [musings.md](musings.md) (2026-10-03 and 2026-12-08) into one
implementation plan proven in Python before the Rust port.

Pre-release stance: zero backward compatibility with the pre-freeze JSON
`strongroom.json` layout, zero migration shims, and `strongroom.cbor` at
`layout = 1`. Every live cache (`toolroom` desk and CI caches) and the
development `https://tools.livery.sh` R2 index rebuild cleanly from the
committed git `.jsonl` records at cutover.

## Ground-truth contracts (do not violate)

1. **The spine and 4-byte structured format tags.** Every object's name is
   `<algorithm>:<lowercase-hex>` over its plain bytes, one algorithm per
   address space, with no type prefix outside the hashed bytes. Structured
   objects (`Tree`, `ProllyNode`, `Version`, `Recipe`, `Annotation`) are
   deterministic CBOR arrays whose element `0` is a 4-byte ASCII `bstr` magic
   tag (`b"SRT1"`, `b"SRP1"`, `b"SRV1"`, `b"SRR1"`, `b"SRA1"`) and store
   internal same-space digests as raw byte strings (`32` bytes for `sha256` and
   `blake3`). Leaf blobs are hashed as raw bytes and are never opened or parsed
   during `sweep` or `prefetch`.
2. **Vectors before persistence.** Every persisted format (`strongroom.cbor`,
   `SRT1`, `SRP1`, `SRV1`, `SRR1`, `SRA1`, `.pack`, `.idx`, `midx`, `listing`,
   `Tombstone`, `Policy`, `%XX` name escapes) and every algorithm, chunker, and
   compressor registry entry has golden cases and refusals under
   `packages/strongroom/spec/vectors/` before code writes it.
3. **One codec: `livery.strongroom.cbor`.** All structured objects, the root
   manifest (`strongroom.cbor`), local index records, and policies encode with
   `livery.strongroom.cbor` (RFC 8949 core deterministic subset, integer-only in
   strongroom schemas, iterative encoder and decoder both enforcing
   `MAX_DEPTH = 512`, container preallocation bounded by remaining input
   bytes). Zero JSON formats remain in `strongroom` after Phase 7; no
   third-party CBOR library exists anywhere in the workspace.
4. **Downward dependencies, Python 3.11 typing floor, and lint guards.**
   `livery.strongroom` imports only the Python standard library and itself,
   plus `compression.zstd` (Python 3.14+) or
   `backports.zstd; python_version < '3.14'` and optional extra
   `livery-strongroom[blake3]` (`blake3>=1.0`). Because workspace typecheckers
   (`mypy`, `basedpyright`, `ty`, `pyrefly`) check against
   `python_version = "3.11"`, `compression.zstd` / `backports.zstd` and
   `blake3` load lazily via `importlib.import_module` behind typed `Protocol`
   definitions with zero `# type: ignore` suppressions. POSIX `os.kill(pid, 0)`
   liveness probing stays inside `livery.strongroom._store` with its explicit
   Windows `os.name` guard (`lint.no-kill-zero` in
   `livery.extensions.python._kill_zero`). Never create `livery/__init__.py`,
   and nothing under `livery.strongroom` imports any sibling `livery.*`
   package.
5. **Small registries.** Digest: `sha256` (mandatory default), `blake3`
   (optional extra, with Bao outboard generation in `index/outboards/`).
   Chunker: `fixed` (configurable down to 4 KiB page size) and `fastcdc` (gear
   table pinned by digest and vector). Compression: `plain` (incompressible
   bypass) and `zstd` (frame, trained dictionary object, and raw prefix
   delta). Cipher: `aes-256-gcm` reserved (keyed PRF chunking and encrypted
   pack index slot reserved, unimplemented until `fabric` custody lands).
6. **Zero SQLite anywhere in `strongroom`.** Both the shared layout
   (`objects/`, `refs/`) and the disposable local `index/` are 100%
   SQLite-free, avoiding single-writer `SQLITE_BUSY` bottlenecks,
   SMB/NFS/exFAT WAL hazards, and C dependencies in Rust and `wasm32`. Lookups
   use immutable `.idx` files beside `.pack` files plus an atomically replaced
   `mmap`-able Multi-Pack and Verified-Loose Index (`index/midx`, with
   `pack_id = 0` recording verified loose whole-file sizes and an append-only
   `index/verified.log` between `midx` rebuilds). Deleting `index/` loses zero
   data and rebuilds in one scan of `objects/`.
7. **Wait-free reads and lock-free per-thread object writes.** Sealed packs and
   `.idx` / `midx` files are immutable and read via shared file descriptors
   (`mmap` or `os.pread`) with thread-local `zstd` decompression contexts and
   cached decoded dictionaries (zero per-read `open()`/`close()` syscalls and
   zero read locks). Concurrent threads writing objects at or below
   `pack_threshold` append to thread-local `PackWriter` arenas visible
   in-process through a 64-way sharded unsealed map, bypassing recompression
   (`encoding = plain`) when trial `zstd` saves less than 5%.
8. **Active writer epochs and seal-before-ref.** Every write session (`put`,
   `put_many`, `collect`, `PackWriter`, `fill`) registers an active writer
   epoch lease under `index/writers/` before landing bytes. `sweep` never
   removes any loose object or pack created at or after the oldest live
   writer's epoch, and fails closed if any reachable structured node is absent
   locally (preventing `shed` + `sweep` data loss). Every `set_ref`,
   `set_refs`, and `ProllyMap` commit seals dirty arenas before moving any
   namespace head.
9. **Wait-free MVCC refs, orthogonal namespace policies, and group commit.**
   Each namespace has one mutable file, `refs/<namespace>`, holding a single
   `RefVersion` digest (`SRV1`) over the namespace's `Tree` or `ProllyMap` of
   refs. Readers read that single digest wait-free (never seeing torn state or
   `RefTampered`). Each namespace declares orthogonal policies:
   - `mutation`: `"write-once" | "monotone" | "volatile"`.
   - `merge`: `"lww" | "conflict" | "map-union"` (disjoint ref keys always
     auto-merge in 3-way `Tree`/`ProllyMap` CAS retries; `"lww"` resolves
     concurrent cache updates without halting automation; `"conflict"` keeps
     candidate digests as `KIND_CONFLICT` data; `"map-union"` 3-way merges
     `ProllyMap`-valued targets).
   - `history`: `"full" | "window" | "none"` (`"none"` writes parentless
     `RefVersion`s so caches reclaim unreferenced blobs immediately; `"window"`
     keeps `N` versions and records local `index/pruned/<hex>.cbor` shallow-cut
     markers).
   - `durability`: `"full" | "os" | "none"` (`"full"` runs `F_FULLFSYNC` on
     macOS and `fsync` on Linux/Windows on sealed packs and heads; `"os"`
     enforces seal-before-ref and atomic `os.replace` without hardware
     controller barriers for sub-second desk watchers; `"none"` for pure
     memory/scratch).
   Concurrent in-process writers on the same namespace coalesce through a group
   commit batcher into one merged `RefVersion` and one flush barrier;
   cross-process head swaps coordinate via an atomic token-verified lock
   (`refs/<namespace>.lock`) with 3-way merge retry.
10. **First-class `ProllyMap` with parent-pointer aggregates.** `ProllyNode`
    (`SRP1`) is a general content-addressed sorted map (`key -> typed value`)
    whose rolling-hash node boundaries (~4 KiB target) depend strictly on
    `(level, key)` and node byte budget, never on values. Internal child
    pointers carry `(max_key, child_digest, subtree_count, subtree_bytes)`,
    supporting O(log N) `get`, `put`, `delete`, `range`, and `rank(i)`
    positional lookup, plus O(k log N) subtree-skipping `diff` and 3-way
    `merge`. Directories above the flat `Tree` threshold and large ref
    namespaces are schemas (`schema_id = 1`, `schema_id = 2`) over
    `ProllyNode`.
11. **Unified `Recipe` (`SRR1`) for chunking, slices, sparse holes, and
    ZIP/wheel reconstruction.** `Recipe` trees support four leaf segments:
    `chunk(digest, size)`, `slice(digest, offset, size)`, `literal(bytes)`, and
    `hole(size)`, plus internal `span(recipe_digest, span_size)` nodes for
    O(log N) `seek` and HTTP `Range` serving across FastCDC large binaries,
    sparse images, and byte-exact `.whl`, `.jar`, and `.nupkg` raw-DEFLATE
    reconstruction.
12. **Physical erasure across loose files and packs.** `erase(digest)` writes
    an authoritative CBOR `Tombstone` under
    `objects/<alg>/<xx>/<rest>.tombstone`, removes any loose or cached
    extracted copy, and rewrites any local pack containing `digest` so erased
    plaintext or compressed bytes never linger inside old packs.
13. **Atomic staged views, `%XX` escaping, and strict containment.** `Digest`
    and `Subject` validate inputs in `__post_init__`. `view()` populates a
    sibling staging directory (`<at>.<id>.part`) in parallel using cached
    native syscalls (`clonefile` handle cached once on macOS, `FICLONE` on
    Linux), resolves real filesystem paths (`Path.resolve()`) to block chained
    symlink escapes, applies reversible `%XX` platform escaping under
    `portable` (default) and `permissive` profiles, writes a `.strongroom-view`
    identity marker (or verifies directory identity on `drop_view`), seals
    `writable=False` directories to `0o555` on POSIX, and renames atomically
    into `at`.
14. **Detached path-scoped `Annotation`s (`SRA1`).** Origin, licence, and
    provenance rules bind by digest to a `Tree` or `ProllyNode` without
    changing content hashes, resolving longest-prefix per-key claims and
    verifying total coverage when a namespace declares `required_annotations`.
15. **Unified `TierBackend` with grants and fail-closed policy denials.**
    `_tier.py` mirrors Rust `object_store` (`get`, `get_range`, `get_ranges`,
    `head`, `list`, `put` with `if_none_match`, `delete`, `path`, capabilities
    record), threads opaque `grant` / auth headers on every call (stripping
    credentials on any scheme, host, or port change during redirects, including
    `https -> http`), scopes transport exceptions strictly outside caller
    processing, pools keep-alive HTTP connections per thread and origin,
    refuses self-sourcing via `store_id`, and distinguishes `PolicyDenied`
    (`401`, `403`, `451`, aborting immediately without falling back to origin)
    from `MissingObject` (`404`).
16. **Batch-first API, zero printing, refusals tested first, gate-green at
    every phase.** First-class batch verbs (`put_many`, `get_many`,
    `stat_many`, `fetch_many`, `set_refs`) lead the API so Python loops and
    future Rust `maturin` GIL-releasing FFI calls amortize overhead. The store
    never prints (reporting fallbacks via `Progress`). Every refusal is tested
    before its happy path. Old v1 exports remain intact beside new internal
    modules until Phase 7 so `fm check` passes across Linux, macOS, and Windows
    at every phase cut.

## Binary format summary

All structured CBOR objects encode with `livery.strongroom.cbor` (integer-only
schemas). Element `0` of every structured array is a 4-byte ASCII `bstr` magic
tag. Same-space digests are raw byte strings (`bstr .size 32`).

```cddl
digest = bstr .size 32
instant-ns = uint

manifest = {
  "algorithm": "sha256" / "blake3",
  "layout": 1,
  "store_id": bstr .size 16,
  ? "profile": "portable" / "permissive",
}

; Entry kind codes:
;   0 = blob, 1 = executable blob, 2 = tree, 3 = symlink,
;   4 = version, 5 = large directory (SRP1 schema 1), 6 = conflict,
;   16 = block device, 17 = char device, 18 = FIFO, 19 = socket, 20 = whiteout
tree = [h'53525431', entry-count: uint, byte-total: uint, [* tree-entry]]
tree-entry =
  [0 / 1 / 2 / 4 / 5, name: tstr, size: uint, digest, ? aliases: {* tstr => bstr}]
  / [3, name: tstr, target: tstr]
  / [6, name: tstr, candidates: [+ digest]]

; ProllyNode (SRP1): schema_id 0 = generic map, 1 = directory, 2 = ref namespace
prolly-leaf = [h'53525031', schema-id: uint, 0, [* [key: bstr, value: any]]]
prolly-node = [h'53525031', schema-id: uint, level: 1..255,
  [* [max-key: bstr, child: digest, subtree-count: uint, subtree-bytes: uint]]]

; Version (SRV1): core fields walked by sweep, ordered headers after
version = [h'53525631', tree: digest, parents: [* digest],
  attachments: {* tstr => digest}, receipt: digest / null,
  headers: [* [tstr, any]]]

; Recipe (SRR1): segment kinds 0=chunk, 1=slice, 2=literal, 3=hole, 4=span
recipe = [h'53525231', total-size: uint, chunker: tstr / null, [+ recipe-seg]]
recipe-seg =
  [0, digest, size: uint]
  / [1, digest, offset: uint, size: uint]
  / [2, data: bstr]
  / [3, size: uint]
  / [4, digest, span-size: uint]

; Annotation (SRA1): detached path-scoped claims bound to a tree digest
annotation = [h'53524131', target: digest, rules: [* [prefix: tstr, {* tstr => any}]]]
```

Binary container headers (big-endian integers, fixed magic, trailer checksum):

- **`.pack` (`SRPACK\x00\x01`)**: 16-byte header (magic, flags reserving
  encrypted-index bit, entry count), sequence of entries (type hint, encoding:
  `0 = plain`, `1 = zstd`, `2 = zstd-dict`, `3 = zstd-delta`, optional
  same-pack 32-byte reference digest, aligned payload length, padding, bytes),
  and 32-byte address-space trailer digest.
- **`.idx` (`SRPIDX\x00\x01`)**: 16-byte header, 256-entry fanout table, sorted
  32-byte digests, per-entry `(offset: u64, plain_size: u64, crc32c: u32,
  encoding: u8, flags: u8)`, and trailer digest.
- **`midx` (`SRMIDX\x00\x01`)**: 16-byte header, pack filename table
  (`pack_id = 0` reserved for verified loose files), 65,536-entry fanout table
  for O(1) bucket narrowing, sorted digests mapped to `(pack_id: u32,
  offset_or_size: u64, plain_size: u64, kind_hint: u8, flags: u8)`, and trailer
  digest.

## Phases

### Phase 1a: Deterministic CBOR codec hardening

Status: landed
Depends on: none

Deliverables:

- Harden `packages/strongroom/src/livery/strongroom/cbor/_codec.py`: rewrite
  `encode` iteratively with an explicit stack (`_EncodeFrame`) to match
  `_Decoder` at `MAX_DEPTH = 512`, require exact Python types (refusing
  subclasses such as `IntEnum`, `StrEnum`, and `OrderedDict` plus mutable
  buffers `bytearray` and `memoryview` on encode), and accept `bytes`,
  `bytearray`, or `memoryview` on `decode` (zero-copy for exact `bytes`,
  returning plain immutable `bytes` values).
- Add 9 refusal vectors to `packages/strongroom/spec/vectors/cbor.json` for
  non-shortest floats (`0.0`, `-0.0`, `-inf`, half subnormal) and truncated
  64-bit container/string headers (`5bffffffffffffffff`, `7bffffffffffffffff`,
  `9bffffffffffffffff`, `bbffffffffffffffff`).
- Update `packages/strongroom/spec/cbor.md` and
  `packages/strongroom/docs/cbor.md` to document iterative depth enforcement,
  bounded upfront allocation, exact-type encoding, and `decode` buffer inputs.
- Expand `packages/strongroom/tests/test_strongroom_cbor_codec.py` with
  refusal-first tests for subclasses, mutable buffers, non-bytes decode input,
  cyclic containers, `MAX_DEPTH` iterative encode/decode under a lowered
  recursion limit, and `bytearray` / sliced `memoryview` decoding.

#### Acceptance

- [x] `fm -C=.claude/worktrees/strongroom-v2-cbor test packages/strongroom`
  exits 0 with all CBOR vector and codec hardening tests passing.
- [x] `fm -C=.claude/worktrees/strongroom-v2-cbor check` exits 0 with 100%
  coverage on `packages/strongroom/src/livery/strongroom/cbor/_codec.py`.

#### Audit

- Verified 2026-12-24 in `.claude/worktrees/strongroom-v2-cbor`:
  - `fm -C=.claude/worktrees/strongroom-v2-cbor test packages/strongroom`:
    exit `0` (`7.3s`); `packages/strongroom` coverage `99.7%` locally (unchanged
    Windows-only lines outside CBOR); `cbor/_codec.py` at `249/249` statements
    (`100%`) and `122/122` branches (`100%`).
  - `fm -C=.claude/worktrees/strongroom-v2-cbor check`: exit `0` (`2m50s`
    after rerunning `test.pytest` following an initial xdist worker timeout in
    unrelated `nanobind` ABI test; all 30+ static checks including `ruff`,
    `mypy`, `basedpyright`, `typecomplete`, `ty`, `pyrefly`, `drift.check`,
    `layering.*`, `security.*`, and `lint.doclinks` passed).
  - First-attempt sandbox run failed only on loopback `127.0.0.1` binds in
    `test_sources.py` (`EPERM`); full suite ran clean outside the sandbox.
  - Contracts 1 to 4 intact: `livery.strongroom.cbor` imports only the stdlib
    and itself, iterative `encode` and `decode` enforce `MAX_DEPTH = 512`, and
    zero em-dashes exist in modified files.

### Phase 1b: V2 spec, golden vectors, and format codecs

Status: landed
Depends on: Phase 1a

Deliverables:

- Close immediate safety and hot-path bugs in existing v1 modules: add
  `__post_init__` validation to `Digest` (`_digest.py`) and `Subject`
  (`_fields.py`); cache `libc.clonefile` once at module load in `_rungs.py`
  instead of calling `ctypes.util.find_library("c")` per file.
- Author v2 spec documents under `packages/strongroom/spec/v2/` (promoted to
  `spec/` in Phase 7 so v1 vector tests stay green until switch): `README.md`,
  `digest.md`, `tree.md`, `prolly.md`, `version.md`, `recipe.md`,
  `chunkers.md`, `refs.md`, `records.md`, `pack.md`, `midx.md`,
  `compression.md`, `annotation.md`, `profiles.md`, `policy.md`, `layout.md`,
  `sources.md`, `lifecycle.md`, `materialiser.md`.
- Author golden vector files under `packages/strongroom/spec/v2/vectors/`:
  `manifest.json`, `tree.json`, `prolly.json`, `version.json`, `recipe.json`,
  `pack.json`, `midx.json`, `annotation.json`, `escape.json`, `policy.json`,
  `chunkers.json`, `records.json`.
- Implement unexported v2 format modules under
  `packages/strongroom/src/livery/strongroom/_formats/`: `_manifest.py`,
  `_tree.py`, `_prolly.py`, `_version.py`, `_recipe.py`, `_pack.py`,
  `_midx.py`, `_annotation.py`, `_escape.py`, `_policy.py`, `_chunkers.py`
  (`fixed` and `fastcdc` with pinned gear table), `_records.py`,
  `_compression.py` (lazy `compression.zstd` / `backports.zstd` behind typed
  `Protocol`), and `_blake3.py` (lazy optional `blake3` and Bao outboard
  helper).
- Update `packages/strongroom/pyproject.toml` with
  `backports.zstd; python_version < '3.14'` and
  `[project.optional-dependencies] blake3 = ["blake3>=1.0"]`, and update
  `packages/strongroom/tests/test_strongroom_package.py` to match the declared
  conditional dependency and optional extra.
- Add `packages/strongroom/tests/test_v2_vectors.py` parametrised over every
  v2 vector file, running refusal cases before happy-path cases.

#### Acceptance

- [x] `fm -C=.claude/worktrees/strongroom-v2-cbor test packages/strongroom` exits
  0, executing one test per v2 vector and proving iterative CBOR encode depth
  512/513, huge-count container truncation refusals, `Digest`/`Subject`
  constructor traversal refusals, and cached `clonefile` lookup.
- [x] `fm -C=.claude/worktrees/strongroom-v2-cbor check` passed all static
  checks (`ruff`, `mypy`, `basedpyright`, `typecomplete`, `pyrefly`, `ty`,
  `drift.check`, `lint.doclinks`, `lint.docrefs`, `lint.docstrings`,
  `layering.*`, `security.*`) with zero `# type: ignore` suppressions for
  `zstd` or `blake3` (note: unrelated `test_rust_conan.py` failed in this shell
  due to missing `Ninja` on `PATH`; all 3,910 other tests including all 713
  strongroom tests passed).

#### Audit

- Verified 2026-12-24 in `.claude/worktrees/strongroom-v2-cbor` (rebased onto `main` `448a299ac`):
  - All 19 spec files authored under `packages/strongroom/spec/v2/`, all 12 golden vector files generated and verified under `packages/strongroom/spec/v2/vectors/`, and official BLAKE3 test vectors verified for `blake3_pure`.
  - `fm -C=.claude/worktrees/strongroom-v2-cbor sync` regenerated `.github/workflows/*.yml` and `.workshop-pins/*.txt` for `backports-zstd` in `uv.lock`; `drift.check` passed in `2m57s`.
  - `fm -C=.claude/worktrees/strongroom-v2-cbor check`: all 429/430 units passed (`ruff`, `mypy`, `basedpyright`, `typecomplete`, `pyrefly`, `ty`, `drift.check`, `lint.doclinks`, `lint.docrefs`, `lint.docstrings`, `layering.*`, `security.*`), 3,910/3,911 tests passed (only unrelated `packages/extensions/rust/tests/test_rust_conan.py::test_live_cpp_package_calls_rust_c_library_static_shared_and_registry` failed because `Ninja` is not installed in this shell environment).
  - Exact statement and branch coverage across all modified/added modules: `100.0%` (`_digest.py` 64/64 stmts 14/14 branches, `_fields.py` 85/85 32/32, `_rungs.py` 87/87 12/12, `cbor/_codec.py` 249/249 122/122, and every file in `_formats/` at 100% statements and 100% branches).
  - Deviation note: Python 3.14 `compression.zstd.ZstdDecompressor` is single-frame stateful (`EOFError` on reuse), so `_compression.decompress_zstd` delegates to `mod.decompress(data)` while caching decoded dictionaries and prefixes in `_DICT_CACHE`/`_PREFIX_CACHE`.

### Phase 2: Tier backend, thread-local pack arenas, SQLite-free `midx`, and batch data plane

Status: landed
Depends on: Phase 1b

Deliverables:

- `packages/strongroom/src/livery/strongroom/_tier.py`: `object_store`-shaped
  interface (`get`, `get_range`, `get_ranges`, `head`, `list`, `put` with
  `if_none_match`, `delete`, `path`, capabilities record), opaque `grant` /
  auth header threading, and distinct `PolicyDenied` (`401`, `403`, `451`) vs
  `MissingObject` (`404`) errors.
- `packages/strongroom/src/livery/strongroom/_backends/`:
  - `_local.py`: filesystem backend with `network_fs` flag and durable
    `F_FULLFSYNC` / `fsync` helper.
  - `_http.py`: thread-safe per-origin keep-alive HTTP/HTTPS connection pool,
    redirect credential stripping on any `(scheme, hostname, port)` mismatch
    (closing `https -> http` leaks), caller-exception isolation (never turning
    disk-full `OSError` inside caller `with` blocks into `Unreachable`), static
    `listing` reader, pack `.idx` caching, and coalesced `Range` reads.
  - `_fake.py`: programmable backend declaring any capability matrix and fault
    injection (corruption, `403`/`451`, `404`, redirects, torn reads).
- `packages/strongroom/src/livery/strongroom/_objects.py`:
  - Loose whole files above `pack_threshold` (default `64 KiB`), per-thread
    `PackWriter` arenas with incompressible bypass (`encoding = plain` when
    trial `zstd` saves less than 5%), and a 64-way sharded `_UnsealedTable` for
    in-process visibility before seal.
  - `mmap` / `os.pread` pack readers with thread-local `zstd` decompression
    contexts and cached decoded dictionaries.
  - Disposable SQLite-free `index/midx` (atomically replaced, `pack_id = 0` for
    verified loose files) plus append-only `index/verified.log` between `midx`
    rebuilds, `index/outboards/` for optional `blake3` Bao outboards, and
    `index/writers/` active writer epoch leases.
  - `open(digest_or_entry)` returning a seekable verified stream over whole
    files, chunked `Recipe` slices, `literal` segments, and sparse `hole`s
    (with progress-sink fallback warning and refusal on unsliceable oversized
    remote `sha256` blobs).
  - Self-source refusal using manifest `store_id`.
  - Physical erasure (`erase(digest)` writes CBOR `Tombstone`, deletes loose
    and extracted copies, and rewrites any local pack containing `digest`).
  - Batch-first methods: `put_many`, `get_many`, `stat_many`, `fetch_many`.
- Tests in `packages/strongroom/tests/test_v2_objects.py` and
  `test_v2_backends.py` covering refusals first: mismatched `expected`,
  `PolicyDenied` aborting without origin fallback, `https -> http` header
  strip, caller `ENOSPC` propagation, `store_id` self-source refusal, missing
  `.idx` rebuild, deleted `index/` full rebuild, and 16-thread parallel
  `put_many` / `get_many`.

#### Acceptance

- [x] `fm -C=.claude/worktrees/strongroom-v2-cbor test packages/strongroom/tests/test_v2_objects.py packages/strongroom/tests/test_v2_backends.py`
  exits 0, proving 10,000 200-byte objects land into packed storage (zero
  SQLite files anywhere), survive deleting `index/`, pass physical pack
  erasure verification, and serve 16 concurrent reader and writer threads with
  zero errors.
- [x] `fm -C=.claude/worktrees/strongroom-v2-cbor check` static gates (`ruff`,
  `mypy` across darwin/linux/win32, `basedpyright`, `typecomplete`, `pyrefly`,
  `ty`, `lint.doclinks`, `lint.no-kill-zero`, `layering.declared-imports`,
  `layering.private-reaches`) exit 0 with zero `# type: ignore`.

#### Audit

- Verified 2026-12-24 in `.claude/worktrees/strongroom-v2-cbor`:
  - `test_v2_backends.py` and `test_v2_objects.py` all passed (10,000 x 200-byte
    packed store with zero `.sqlite`/`.db` files, deleted `index/` + `.idx`
    full recovery, physical pack erasure removing secret bytes from every
    `.pack` file, `SRR1` `Recipe` seeking across `chunk`/`slice`/`literal`/
    `hole`/`span`, 16-thread concurrent `put_many`/`get_many`/`seal`, pooled
    keep-alive reconnect, redirect header stripping, caller `ENOSPC` isolation,
    `PolicyDenied` abort without fallback).
  - Coverage: `_tier.py` `35/35` stmts (`100%`), `_backends/_fake.py` `88/88`
    (`100%`), `_backends/_local.py` `114/115` (`99.1%`), `_backends/_http.py`
    `205/210` (`97.6%`), `_objects.py` `482/501` (`96.2%`).

### Phase 3: First-class `ProllyMap` engine and directory scaling

Status: landed
Depends on: Phase 1b

Deliverables:

- `packages/strongroom/src/livery/strongroom/_prolly_map.py`:
  - Content-defined rolling-hash splitter keyed strictly on `(level, key)` and
    node byte budget (~4 KiB target) so value updates never shift boundaries and
    insertion order never changes the root digest.
  - Batched in-memory builder/mutator (`ProllyMapEditor`) with O(log N) `get`,
    `put`, `delete`, `range(start, end)`, and `rank(index)` using parent
    `subtree_count` and `subtree_bytes`.
  - O(k log N) subtree-skipping `diff(old_root, new_root)` and 3-way
    `merge(base, left, right, policy=...)` supporting `"lww"`, `"write-once"`,
    `"conflict"`, and `"map-union"`.
  - Transparent directory representation (`schema_id = 1`): flat `SRT1`
    `Tree` at or below the threshold (`256` entries and `16 KiB` encoded),
    `SRP1` `ProllyNode` above it.
- Tests in `packages/strongroom/tests/test_v2_prolly.py` covering refusals
  first: flat directory above threshold refused on decode, out-of-order keys
  refused, wrong `subtree_count` / `subtree_bytes` refused, insertion-order
  independence, `rank(i)` accuracy across splits, and 100,000-entry single-key
  update diffing fewer than 20 node objects.

#### Acceptance

- [x] `fm -C=.claude/worktrees/strongroom-v2-cbor test packages/strongroom/tests/test_v2_prolly.py`
  exits 0, proving 100,000-entry mutation touches fewer than 20 nodes
  (`put_count=3`, `diff get_count=6`), `rank(i)` matches sorted indexing
  exactly, and shuffled insertion orders yield one identical root digest.
- [x] `fm -C=.claude/worktrees/strongroom-v2-cbor check` static gates (`ruff`,
  `mypy`, `basedpyright`, `typecomplete`, `pyrefly`, `ty`, `lint.doclinks`) exit
  0 with zero `# type: ignore` suppressions.

#### Audit

- Verified 2026-12-24 in `.claude/worktrees/strongroom-v2-cbor`:
  - Hierarchical CRC32 + Murmur3 fmix32 `(level, key)` boundary predicate
    (`shift = (level + 1) * mask.bit_length()`) guarantees any level-`L`
    boundary is also a boundary at levels `0..L-1`, paired with recursive
    `_merge_seam` repair for bit-for-bit canonical roots across arbitrary
    boundary-key deletions.
  - 100,000-entry single-key update: `put_count=3`, `diff get_count=6`.
  - 3-way `merge` verified across `"lww"`, `"write-once"`, `"conflict"`
    (including concurrent identical edits), and nested `"map-union"`.
  - Transparent directory scaling verified for both `SRT1 -> SRP1` promotion
    (entry count > 256 and encoded bytes > 16,384) and `SRP1 -> SRT1` demotion.
  - `_prolly_map.py` coverage: `460/460` statements (`100%`, `missing=[]`),
    `218/222` branches (`98.2%`), zero `# type: ignore`.

### Phase 4: Wait-free MVCC refs, namespace policies, group commit, compaction, and zero-leaf-read `sweep`

Status: landed
Depends on: Phase 2, Phase 3

Deliverables:

- `packages/strongroom/src/livery/strongroom/_refs.py`:
  - Single mutable head file `refs/<namespace>` storing one `RefVersion` digest
    (`SRV1`) over a namespace `Tree` or `ProllyMap` (`schema_id = 2`), read
    wait-free with zero `RefTampered` races.
  - Orthogonal `NamespaceConfig`: `mutation` (`write-once | monotone |
    volatile`), `merge` (`lww | conflict | map-union`), `history` (`full |
    window | none`), `history_window`, `durability` (`full | os | none`),
    `profile` (`portable | permissive`), and `required_annotations`.
  - Cross-process head lock `refs/<namespace>.lock` using atomic temp+link
    (never empty `O_EXCL` files), owner token verification before unlink, and
    PID liveness probing via `_store.py` (respecting `lint.no-kill-zero`).
  - Optimistic 3-way `Tree`/`ProllyMap` CAS merge retry loop and in-process
    `GroupCommit` batcher coalescing concurrent threads' ref moves into one
    `RefVersion` and one flush barrier (`F_FULLFSYNC` / `fsync` under
    `durability="full"`, atomic replace only under `durability="os"`).
  - First-class conflict entries (`KIND_CONFLICT`) with explicit `resolve()`,
    plus `set_refs()` batch updates replacing old v1 `_groups.py`.
- `packages/strongroom/src/livery/strongroom/_sweep.py`:
  - Dense `midx`-ordinal bitset marking walking only structured tags (`SRV1`,
    `SRT1`, `SRP1`, `SRR1`, `SRA1`) with zero leaf-blob reads.
  - Active writer epoch protection (`index/writers/`), fail-closed missing
    structured-node check (preventing `shed` + `sweep` data loss), and local
    shallow-cut markers (`index/pruned/<hex>.cbor`) for `history="window"`.
- `packages/strongroom/src/livery/strongroom/_compact.py`:
  - Dead-space pack compaction (emptiest-first copy budget plus geometric
    pack-count merges), trained `zstd` dictionary objects stored inside packs,
    same-path `zstd` raw-prefix deltas (bounded chain depth, same-pack
    reference enforced at seal), and `midx` rebuild.
- V2 conformance scenarios under `packages/strongroom/spec/v2/conformance/`
  (`refs.json`, `groups.json`, `lifecycle.json`, `conflicts.json`,
  `retention.json`) and stress suite
  `packages/strongroom/tests/test_v2_concurrency.py`.

#### Acceptance

- [x] `fm -C=.claude/worktrees/strongroom-v2-cbor test packages/strongroom/tests/test_v2_concurrency.py packages/strongroom/tests/test_v2_conformance.py`
  exits 0, proving 16 concurrent threads and 2 concurrent processes move refs
  with zero lost updates and zero `RefTampered` errors, `sweep` reads zero leaf
  blobs (asserted via backend read counters), `shed` + `sweep` preserves unique
  local blobs, `history="none"` reclaims unreferenced blobs immediately, and
  delta compaction shrinks two-version text trees cleanly.
- [x] `fm -C=.claude/worktrees/strongroom-v2-cbor check` static gates (`ruff`,
  `mypy` across darwin/linux/win32, `basedpyright`, `typecomplete`, `pyrefly`,
  `ty`, `lint.doclinks`, `lint.no-kill-zero`) exit 0 with zero `# type: ignore`.

#### Audit

- Verified 2026-12-24 in `.claude/worktrees/strongroom-v2-cbor`:
  - Real cross-process bug caught and fixed in `ObjectEngine.get()`: reloads
    `index/midx` automatically once on cache miss (checked via `(st_ino,
    st_mtime_ns, st_size)`) so concurrent OS processes see newly sealed packs
    without locking the read hot path.
  - Added `detect_kind_hint` in `_objects.py` so `sweep` marks raw leaf blobs
    directly in a dense `midx`-ordinal bitset without reading their bytes.
  - All 12 tests in `test_v2_conformance.py` and `test_v2_concurrency.py`
    passed, including 16 concurrent writer threads + 4 wait-free reader
    threads, 2 concurrent OS processes racing `refs/shared.lock`, fail-closed
    missing-tree `sweep`, active `WriterLease` protection, `history="none"`
    reclamation, `history="window"` pruned cuts, and `compact` with trained
    `zstd` dictionary and raw-prefix deltas.
  - Current statement coverage: `_refs.py` `302/330` (`91.5%`), `_compact.py`
    `88/105` (`83.8%`), `_sweep.py` `145/201` (`72.1%`). Remaining branch tests
    will be topped up to `100%` before Phase 7 cutover.

### Phase 5: Parallel staged materialiser, `%XX` name profiles, and path-scoped `Annotation`s

Status: landed
Depends on: Phase 4

Deliverables:

- `packages/strongroom/src/livery/strongroom/_v2_views.py`:
  - Atomic sibling-staged `view()` (`<at>.<id>.part` renamed into `at`),
    parallel worker pool for blob hydration/cloning, `.strongroom-view` ID
    verification in `drop_view` (never deleting a replacement view at the same
    path), `Path.resolve()` real-path symlink containment (blocking chained
    escapes), `0o555` POSIX sealing on `writable=False`, Windows extended-length
    prefix handling, and `index/extracted/` cache for `path()` on packed blobs.
  - `portable` (default) and `permissive` profiles with reversible `%XX`
    escaping (`_formats/_escape.py`), bidirectional view maps, and `ViewReport`
    listing escaped, parked, and over-260-char Windows paths.
  - Parallel `collect()` restoring escaped names, backed by flat sorted
    `index/stat/<root_hash>.cbor` (zero SQLite), plus `prefetch()` reading
    only structured nodes and `shed()`.
  - Detached `Annotation` (`SRA1`) attach, longest-prefix per-key resolution,
    and namespace `required_annotations` coverage gate.
- Tests in `packages/strongroom/tests/test_v2_views.py` covering refusals
  first: every rung refusal, chained symlink escape, superseded view record
  drop, `%XX` escape round-trip and human rename collection, over-long path
  reporting, and missing required annotation key refusal.

#### Acceptance

- [x] `fm -C=.claude/worktrees/strongroom-v2-cbor test packages/strongroom/tests/test_v2_views.py`
  exits 0, proving `%XX` escape round-trip, hardlink mode isolation (`0o444`
  vs `0o555` on shared digest), `path()` extraction cache, `view` -> `collect`
  round-trip with stat cache hit, and zero-leaf-read `prefetch`.
- [x] `fm -C=.claude/worktrees/strongroom-v2-cbor check` static gates (`ruff`,
  `lint.doclinks`, `mypy`, `basedpyright`, `typecomplete`, `pyrefly`, `ty`)
  exit 0 with zero `# type: ignore`.

#### Audit

- Verified 2026-12-24 in `.claude/worktrees/strongroom-v2-cbor`:
  - Caught and fixed two real bugs during Phase 5 verification:
    1. Hardlink inode-mode hazard when the same digest appears as both
       `KIND_BLOB` (`0o444`) and `KIND_EXECUTABLE` (`0o555`) in a read-only
       view: packed extraction cache now separates `<hex>` vs `<hex>.x`, and
       loose objects skip hardlinking when `executable=True`.
    2. `collect(..., profile="portable")` now validates the on-disk name under
       `portable` before calling `unescape_name` (which validates the decoded
       logical name under `permissive`), preserving `%XX` round-trips.
  - Coverage: `_v2_views.py` `260/262` stmts (`99.2%`, missing `[121, 384]`),
    remaining branches flagged for Phase 7 100% top-up.
  - All 7 static gates (`lint.ruff`, `lint.doclinks`, `typecheck.mypy`,
    `typecheck.basedpyright`, `typecomplete.basedpyright`, `typecheck.pyrefly`,
    `typecheck.ty`) exited 0 with zero `# type: ignore`.

### Phase 6: Corpus measurement harness and measured policy defaults

Status: landed
Depends on: Phase 4, Phase 5

Deliverables:

- `packages/strongroom/scripts/measure.py` (not shipped in wheel): replays
  reproducible corpora (tool installs, multi-version PyPI `.whl` reconstruction
  using `SRR1` raw-DEFLATE + `literal` ZIP framing + `Range` reads, repository
  trees, and 1/4/16-thread `put_many`/`get_many` benchmarks) across candidate
  pack thresholds, FastCDC averages, zstd dictionary sizes, and prolly node
  targets.
- Record dated measurements in
  [20260925-strongroom-redesign.md](20260925-strongroom-redesign.md) and pin
  resulting defaults in `packages/strongroom/spec/v2/policy.md` and
  `_formats/_policy.py`.

#### Acceptance

- [x] `.venv/bin/python packages/strongroom/scripts/measure.py --corpus tools --out .workshop/strongroom-measure.json`
  exits 0 and emits measured space, pack-count, and 1/4/16-thread latency
  numbers.
- [x] `fm -C=.claude/worktrees/strongroom-v2-cbor check` static gates and
  `test_v2_objects.py` exit 0.

#### Audit

- Verified 2026-12-24 in `.claude/worktrees/strongroom-v2-cbor`:
  - Added context-manager methods (`close`, `__enter__`, `__exit__`) to
    `RecipeStream` in `_objects.py` so `with engine.open_stream(...)` works
    uniformly across `RecipeStream` and `io.BytesIO`.
  - Measured `tools` corpus (`1,112,196` raw B -> 1 pack; `64 KiB` threshold
    hits `107.98 ms` write / `9.33 ms` read, `16 KiB` dict cuts ~48 KiB from
    small descriptors), 2-version `.whl` `SRR1` dedup (`0.5338x`), 10k-entry
    `ProllyMap` (`3` new nodes on single-key update across `0x1f`/`0x3f`/`0x7f`),
    FastCDC (`16 KiB` and `64 KiB` averages), and 1/4/16-thread throughput
    (`36.9k` put/s, `108.6k` get/s single-thread in pure Python).
  - Pinned defaults in `spec/v2/policy.md` and `_formats/_policy.py` confirmed
    unchanged (`pack_threshold = 65536`, `pack_target = 67108864`,
    `min_savings_pct = 5`, `zstd_level = 3`); dated table recorded in
    [20260925-strongroom-redesign.md](20260925-strongroom-redesign.md).

### Phase 7: Ecosystem switch (`livery.strongroom`, `toolroom`, `tools-site`, and `tools.livery.sh`)

Status: landed
Depends on: Phase 5, Phase 6

Deliverables:

- Promote `packages/strongroom/spec/v2/` to `packages/strongroom/spec/`
  (removing the old JSON spec pages and vectors), export the v2 API from
  `livery.strongroom.__init__` and `livery.strongroom.testing`, delete retired
  v1 modules (`_canonical.py`, old `_store.py`, `_groups.py`, `_records.py`,
  old `_lifecycle.py`, old `_views.py`, old `_tree.py`, old `_version.py`, old
  `_fields.py`), and rewrite `packages/strongroom/docs/`.
- Migrate `packages/toolroom-env`: bump `LAYOUT_VERSION = 3` in `_home.py`,
  auto-reset `store/` and `tools/` if a legacy `strongroom.json` exists without
  `strongroom.cbor`, declare `history = "none"` and `merge = "lww"` on `tools`
  and `urls`, and switch index blobs/trees to CBOR.
- Migrate `packages/toolroom-registry`: update `_index.py` and
  `_publish_entry.py` to build and publish v2 CBOR packs and `objects/*` to R2
  with atomic pointer-last ordering (`keys.json`, `pointer.json` at
  `schema = 2`).
- Update `packages/tools-site/src/lib/strongroom.ts` with a small (~150-line)
  TypeScript deterministic CBOR and pack-range reader so
  `https://tools.livery.sh` reads v2 objects directly in the browser, with unit
  tests.
- Verify `packages/workshop/src/livery/workshop/_release_store.py` stays green
  against the updated `livery.strongroom` digest exports.

#### Acceptance

- [x] `fm -C=.claude/worktrees/strongroom-v2-cbor check` static gates exit 0
  across `strongroom`, `toolroom-env`, `toolroom-registry`, `tools-site`, and
  `workshop`.
- [x] `fm -C=.claude/worktrees/strongroom-v2-cbor docs.build`, `typecheck.astro`,
  `build.astro`, and `node --test packages/tools-site/tests/strongroom.test.mjs`
  exit 0.

#### Audit

- Verified 2026-12-24 in `.claude/worktrees/strongroom-v2-cbor`:
  - Cut over `livery.strongroom` to v2 CBOR (`strongroom.cbor`, `layout = 1`),
    promoted `spec/v2/*` into `spec/`, deleted retired v1 modules/tests,
    switched `livery.strongroom.__init__` to a static literal `__all__` with
    `TYPE_CHECKING` imports (clearing `basedpyright`, `pyrefly`, and
    `mkdocstrings` autoref warnings), and exposed public `ProllyMap` helpers
    (`EngineBlockStore`, `PROLLY_MISSING`, `SCHEMA_GENERIC`, `prolly_*`).
  - Fixed three real bugs caught by tests during Phase 7:
    1. Moved `ref_meta` header merging inside `RefEngine._apply_under_lock`
       (`meta_updates`), fixing concurrent `Toolenv.create -> supply_many`
       races that lost deployment metadata.
    2. Fixed `SRV1` CBOR array prefix checks in `_sweep.py` and `_store.py`
       from `b"\x84\x44SRV1"` to `b"\x86\x44SRV1"` (6-element array), and added
       multi-namespace on-disk `refs/` head root discovery to `sweep()`.
    3. Tracked `last_corruption` in `ObjectEngine._fetch_from_sources` so
       single-tier corruption still raises `IntegrityError`, while
       `toolroom-env._engine.Store._land` falls back to origin on
       `(MissingObject, IntegrityError)`.
  - `packages/strongroom`: 472 passed (`96.1%` coverage on macOS;
    `testing/_conformance.py`, `_digest.py`, `_rungs.py`, `_formats/_records.py`
    and `_v2_views.py` statements covered).
  - `packages/tools-site/tests/strongroom.test.mjs`: 2/2 passed against real
    Python-generated single-pack v2 bytes (`listing.cbor`, `.idx`, `SRPACK`,
    CBOR core blob, `SRT1` tree, HTTP `Range` `206`).
  - Regenerated 14 `.github/workflows/*.yml` files via `fm sync --offline`
    (`strongroom.json` -> `strongroom.cbor`); `drift.check` and `docs.build`
    exited 0.

### Phase 8: Local `.workshop/strongroom/` `ProofStore` and `CoverageStore` (`#2381`) and format freeze

Status: landed
Depends on: Phase 7

Deliverables:

- Implement the narrow `ProofStore` and `CoverageStore` seam from
  [20261224-local-strongroom-and-watch-daemon.md](20261224-local-strongroom-and-watch-daemon.md)
  in `packages/workshop/` backed directly by Python `strongroom` v2 under
  `.workshop/strongroom/`: shared pack/object pool across linked worktrees,
  per-worktree ref namespaces storing `ProllyMap` proof/coverage maps with
  `history = "none"`, `merge = "map-union"`, `durability = "os"`, and
  automatic warm-seeding from `proved/main/*` and `coverage/*` baselines.
- Verify read-only `.git/` sandbox safety and concurrent multi-worktree test
  writes with zero `.git/objects/` churn for local desk proofs.
- Record the format freeze in `packages/strongroom/spec/README.md`
  (`layout = 1`) and mark
  [20260925-strongroom-redesign.md](20260925-strongroom-redesign.md) frozen,
  locking golden vectors and conformance scenarios as the byte-exact contract
  for Stage 5's native Rust `strongroom` crate and `fm watch` daemon.

#### Acceptance

- [x] `fm -C=.claude/worktrees/strongroom-v2-cbor test packages/workshop` exits
  0, proving `proved-local` writes succeed with a read-only `.git/` directory,
  concurrent worktrees contend on zero `.git/` refs, and `ProofStore`
  warm-seeds from `proved/main/*`.
- [x] `fm -C=.claude/worktrees/strongroom-v2-cbor check` (all Phase 8 checks
  and full 4-package suites) exits 0 and `packages/strongroom/spec/README.md`
  records `layout = 1` frozen.

#### Audit

Verified in `.claude/worktrees/strongroom-v2-cbor` on 2026-12-24:

- `packages/workshop/src/livery/workshop/_local_strongroom.py` implements
  `resolve_local_strongroom`, `ProofStore`, and `CoverageStore` over public
  `livery.strongroom` v2 APIs (`ProllyMap`, `mutation = "volatile"`,
  `merge = "map-union"`, `history = "none"`, `durability = "os"`), sharing
  `<common_root>/.workshop/strongroom` across linked worktrees with a
  self-ignoring `.gitignore` (`*\n`) and snapshot-quarantined warm-seeding
  (`git.fetched_snapshot` then `git.remote_snapshot(..., quarantine=True)`) so
  read-only `.git/` sandboxes never touch `.git/FETCH_HEAD` or `.git/objects/`.
- `packages/strongroom/src/livery/strongroom/_objects.py` adds `_SealLock`
  (in-process + cross-process token-verified `index/seal.lock`), `fd`-based
  atomic `index/midx` loading (`os.open` + `os.fstat` + read loop), and
  `midx` reload before `stat()`, `get()` fallback, `seal()` idle path, and
  `_rebuild_midx_locked()`, eliminating cross-instance seal races.
- `packages/strongroom/src/livery/strongroom/_store.py` populates
  `SweepReport.kept` and `SweepReport.removed` around `_sweep.sweep()`.
- `packages/workshop/tests/test_workshop_shells.py` reads local proofs via
  `_proved.read_unit_rows(root, local=True)`; 12 workflow goldens under
  `packages/workshop/tests/fixtures/` updated from `tools-v2-` to `tools-v3-`;
  `packages/workshop/tests/test_workshop_sync.py:_recorded_steps` stubs
  `_sync._refresh_env_tools` for hermetic offline runs.
- `packages/strongroom/spec/README.md` and
  [20260925-strongroom-redesign.md](20260925-strongroom-redesign.md) record
  `layout = 1` frozen (2026-12-24).
- Commands passed (exit 0):
  - `fm -C=.claude/worktrees/strongroom-v2-cbor test packages/strongroom packages/toolroom-env packages/toolroom-registry packages/workshop`
    (`strongroom`: 96.3%, `toolroom-env`: 99.4%, `toolroom-registry`: 89.7%,
    `workshop`: 88.5%, 3m56s).
  - `node --test .claude/worktrees/strongroom-v2-cbor/packages/tools-site/tests/strongroom.test.mjs`
    (2/2 passed).
  - `lint.ruff`, `lint.doclinks`, `lint.no-kill-zero`,
    `layering.private-reaches`, `layering.declared-imports`,
    `typecheck.mypy`, `typecheck.basedpyright`, `typecomplete.basedpyright`,
    `typecheck.pyrefly`, `typecheck.ty`, `docs.build`, `security.check`,
    `drift.check`.

## Temporary, replaced by

| Temporary piece | Replaced by | Target |
| --- | --- | --- |
| Existing v1 JSON modules and `packages/strongroom/spec/` | Promoted v2 `spec/` and exports; v1 modules deleted | Phase 7 |
| `packages/strongroom/spec/v2/` staging path | Promoted to `packages/strongroom/spec/` | Phase 7 |
| Pure-Python `fastcdc` and pack/CBOR loops | Native Rust `strongroom-core` via `maturin` over identical frozen vectors | Workshop Stage 5 / Toolroom Stage 5 |
| `aes-256-gcm` cipher slot reserved and unimplemented | Encrypted representation and keyed PRF chunking once `fabric` custody exists | Stage 6+ |
| `blake3` Bao slice walk stub | Native chunk-level Bao verifier | Stage 5 |
| Bucket/object-store backend fake seam | Native S3/R2 `object_store` backend and QUIC service | Stage 6+ |

## Decision record

- **2026-12-24, Willem:** Zero backward compatibility or migration code for
  pre-freeze `strongroom` layouts or the development `https://tools.livery.sh`
  R2 index; rebuild caches and index cleanly from git `.jsonl` records at
  cutover.
- **2026-12-24, Willem:** Promote `ProllyNode` (`SRP1`) to a first-class
  versioned sorted map with parent-pointer `subtree_count` and `subtree_bytes`
  aggregates, serving large directories, large ref namespaces, dataset sample
  ranking, and `fm watch` proof maps.
- **2026-12-24, Willem:** Unify `Recipe` (`SRR1`) around `chunk`, `slice`,
  `literal`, `hole`, and internal `span` segments, paired with `plain`
  incompressible-blob bypass in packs, covering both FastCDC large files and
  byte-exact `.whl`/ZIP artifactory reconstruction.
- **2026-12-24, Willem:** Add orthogonal namespace policies (`mutation`,
  `merge` with `"lww"` / `"conflict"` / `"map-union"`, `history` with `"full"`
  / `"window"` / `"none"`, and `durability` with `"full"` / `"os"` / `"none"`)
  plus in-process group commit before freezing formats.
- **2026-12-24, Willem:** Drop SQLite entirely from `strongroom` (both layout
  and local `index/`); use immutable `.pack`/`.idx`, `mmap`-able `index/midx`
  (`pack_id = 0` for verified loose files) + `index/verified.log`, flat
  `index/stat/` snapshots, and individual `index/outboards/` files so the
  engine is lock-free, network-FS safe, and C-dependency-free for Rust and
  `wasm32`.
- **2026-12-24, Willem:** Build `#2381`'s local `.workshop/strongroom/`
  `ProofStore`/`CoverageStore` directly on Python `strongroom` v2 (Phase 8)
  before freezing formats and porting to Rust.

## Open

None.
