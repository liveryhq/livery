# Rust crate architecture, OS primitives, and performance discipline

Status: ruled design record, 2026-12-29. Companion to Stage 5 of
[20261217-workshop-roadmap.md](20261217-workshop-roadmap.md), Stage 5 of
[20261217-toolroom-roadmap.md](20261217-toolroom-roadmap.md),
[20261224-local-strongroom-and-watch-daemon.md](20261224-local-strongroom-and-watch-daemon.md),
and
[20261229-strongroom-architecture-and-spec-freeze-plan.md](20261229-strongroom-architecture-and-spec-freeze-plan.md).

Captures the crate dependency DAG, specification ownership, `uv` and `ruff`
systems-performance discipline, and verification/docs standards that govern
every Rust crate under `packages/rust/` as `strongroom`, `toolroom`, `footman`,
`tally`, and `paddock` land in Rust.

## 1. Crate layering and dependency DAG (`packages/rust/<name>`)

Pure Rust crates live under `packages/rust/<name>` with minimal, acyclic
dependencies. Avoid a kitchen-sink `livery-core` crate: shared OS and filesystem
logic belongs in a narrow foundation crate so unrelated consumers never
recompile on domain changes.

- **`livery-cbor` (`packages/rust/cbor`):** Pure-`core` `#![no_std]` (optional
  `alloc` and `std` features), `#![forbid(unsafe_code)]`, `#![deny(missing_docs)]`,
  zero runtime `[dependencies]`, and zero `[dev-dependencies]`. Implements
  deterministic RFC 8949 section 4.2.1 CBOR with `#[non_exhaustive]` `CodecError`
  (closed `snake_case` `.code()`), overflow-safe `u64` length measurement with
  two-tier `16 -> 512` inline stacks, slice-backed `Writer::new_slice` and
  `encode_into_slice`, zero-allocation `Reader<'a>` (`offset`, `read_cbor_int`,
  `read_byte_array::<N>`, `bounded_capacity`, `read_value`), flat single-pass
  `WalkReader<'a>` yielding `Token<'a>` / `CborInt`, typed `MapWriter` helpers,
  `const fn is_canonical_key_order`, and 19 Kani proofs (`fm lint.kani`).
- **`livery-os` (`packages/rust/os`):** Narrow cross-platform OS and filesystem
  foundation crate (never a generic `livery-core`). Depends only on minimal
  platform syscall bindings (`rustix`/`libc` on POSIX, `windows-sys` on
  Windows; zero crypto, HTTP, serialization, or async runtime). Owns five shared
  primitives once across `strongroom`, `toolroom`, `footman`, `tally`, and
  `paddock` (closing the Rust equivalents of `#1200` and `#2429`):
  1. **Atomic file and directory replacement (`atomic_write`, `AtomicDir`):**
     Same-filesystem temp staging, explicit `fsync` policy, Windows
     `MoveFileExW(..., MOVEFILE_REPLACE_EXISTING)` retry/backoff against
     transient Defender and indexer locks, `open_readonly_shared` and lock-free
     random-offset `read_at` (`FileExt::read_exact_at` on Unix,
     `FileExt::seek_read` with `FILE_SHARE_READ | FILE_SHARE_WRITE |
     FILE_SHARE_DELETE` on Windows), and wait-free read-and-close helpers so
     multi-threaded pack readers and VFS `read(offset, len)` or FUSE
     passthrough handles never block atomic renames or `sweep`. Never hold a
     persistent `mmap` handle on atomically replaced state files such as
     `.toolroom/state.cbor`.
  2. **Four-tier CoW and hardlink materialisation (`clone_file`, `clone_tree`):**
     macOS APFS `clonefile` (file and whole-directory) -> Linux `FICLONE` and
     Windows ReFS block-clone -> hardlinks to sealed read-only store blobs
     (avoiding byte copies on Linux `ext4` and Windows `NTFS` runners) -> byte
     copy, caching `EOPNOTSUPP` once per mount point.
  3. **Sealed read-only directories (`seal_readonly`, `remove_sealed_all`):**
     Seals POSIX directories to `0o555` (Windows read-only attribute) and
     restores writable permissions before recursive teardown (`#2429`).
  4. **Cross-process locks and process liveness (`LockFile`):** Token-verified
     temp-plus-hardlink lockfiles paired with PID-reuse-safe
     `(pid, process_start_time)` checks across macOS, Linux, and Windows
     (`#1200`).
  5. **Host and directory discovery plus background QoS:** Canonical Livery
     8-host and `<PREFIX>_DATA_DIR` resolution alongside polite background
     worker priority (`QOS_CLASS_UTILITY`, `nice`/`ionice`,
     `BELOW_NORMAL_PRIORITY_CLASS`).
- **`livery-strongroom` (`packages/rust/strongroom`):** Depends on `livery-cbor`,
  `livery-os`, hashing (`sha2` or `libcrux-sha2`, plus optional `blake3`),
  `zstd` (dictionary and delta frames), and Ed25519 verification
  (`ed25519-dalek` or `libcrux-ed25519`). Keeps HTTP/TLS behind a Cargo feature
  (`default = ["http"]`). Python `livery-strongroom` transitions to a `maturin`
  native extension wheel wrapping this crate.
- **`livery-strongroom-vfs` and `strongroom-fs` adapters (deferred past
  `livery-strongroom`):** Layer one OS-agnostic VFS state machine strictly above
  `livery-strongroom` rather than splitting out a separate `strongroom-core`,
  because a mounted filesystem reuses formats, packs, `midx`, zstd dict/delta,
  `SRR1` recipes, Bao slices, `RefEngine`, and remote tiers alike. Three thin
  per-OS user-space drivers adapt that shared crate (see section 6).
- **`livery-toolroom` (`packages/rust/toolroom`):** Depends on `livery-cbor`,
  `livery-os`, `livery-strongroom`, `ed25519-dalek`, and synchronous
  `ureq`/`rustls` (zero OpenSSL, zero `tokio`, sub-20 ms cold startup).
  Distributed as a standalone static binary and wrapped as a `maturin` (`bin`)
  PyPI wheel.
- **`livery-footman`, `workshop` Stage 5, `tally`, and `paddock`:** Build on
  `livery-cbor` and `livery-os` (adding `livery-strongroom` only where
  content-addressed stores are used), keeping `footman` decoupled from
  `strongroom` when only OS primitives are needed.

## 2. Specification and golden-vector ownership

As each Python reference engine retires in favour of its Rust crate, canonical
specifications and golden vectors move into the owning Rust crate so dependency
arrows point downward and standalone `.crate` tarballs run their own suites:

- `packages/rust/cbor/spec/` owns `cbor.md` and `vectors/cbor.json`.
- `packages/rust/strongroom/spec/` takes over `packages/strongroom/spec/` once
  `livery-strongroom` switches to a `maturin` wheel (with Python binding tests
  declaring `[tests] reads = ["//packages/rust/strongroom/spec/**"]`).
- `packages/rust/toolroom/spec/` takes over `packages/toolroom/spec/` once
  `livery-toolroom` switches to a `maturin` (`bin`) wheel.

## 3. `uv` and `ruff` performance and allocation checklist

- **One-open warm fast paths vs. multi-blob stores:** Use a single atomic
  deterministic-CBOR snapshot (`.toolroom/state.cbor`, read-and-close in one
  syscall with pre-merged `paths` and `env` sorted ahead of `receipts`) for
  small per-checkout metadata with zero content blobs. Use a full `strongroom`
  store (`.workshop/strongroom/` with packs, `midx`, `SRP1` prolly maps,
  cross-worktree read-through tiers, and automatic compaction once small pack
  count reaches roughly 8 to 16) for multi-thousand-blob derivation caches.
- **Zero-copy reads and preallocated writes:** Parse wire formats (`SRT1`,
  `SRP1`, `SRV1`, `midx`, `state.cbor`) in-place through
  `livery_cbor::Reader<'a>` and `mmap`ped binary tables borrowing `&'a str` and
  `&'a [u8]` directly from the buffer with zero per-entry heap allocations.
  Encode through `Writer<'a>` or `encoded_len` into a single preallocated
  buffer. Prefer contiguous sorted `Vec` tables, `u32` interned IDs, bump
  arenas, and inline small strings (`<= 24` bytes) on hot paths. Prove
  zero-allocation hot paths with a `#[global_allocator]` counting-allocator
  integration test (`allocations == 0`).
- **Single-pass streaming archive ingestion:** Stream
  `HTTP body -> Tee(SHA-256) -> zstd/gzip/xz decoder -> tar unpacker` directly
  into a staging directory on the target store filesystem, atomically renaming
  into the final store slot only after the stream's final SHA-256 verifies
  (deleting staging on mismatch). Avoid `/tmp` intermediate tarball writes and
  cross-device copies.
- **Binary release profile and global allocator boundary:** Configure `mimalloc`
  (or `tikv-jemallocator`) and `panic = "abort"` strictly in top-level CLI
  binary crates (`toolroom`, `footman`, `tally`, `paddock`), never in library
  crates (`livery-cbor`, `livery-os`, `livery-strongroom`). Root `Cargo.toml`
  renders `lto = "thin"`, `codegen-units = 1`, and `strip = "symbols"` for
  `release`, plus `debug = "line-tables-only"` (with `debug = false` on
  dependencies) for `dev`.

## 4. Verification, safety, and API documentation standards

- `rust-version = "1.100"` (Edition 2024) and `license = "MIT OR Apache-2.0"`
  cascade from root `workshop.toml`; `clippy.toml` mirrors `msrv` automatically.
- Pure crates set `#![forbid(unsafe_code)]`; OS and FFI crates (`livery-os`)
  inherit `[lints] workspace = true` (root `Cargo.toml` emits
  `[workspace.lints.rust]` and `[workspace.lints.clippy]` automatically once
  any member opts in, avoiding `cargo::missing_lints_inheritance` warnings on
  unmigrated crates): `unsafe_code = "deny"`, `unsafe_op_in_unsafe_fn = "deny"`,
  and `clippy::undocumented_unsafe_blocks = "deny"`, with narrow
  `#[expect(unsafe_code)]` and `// SAFETY:` proofs on individual syscalls.
  Published library crates set `#![deny(missing_docs)]`.
- Model-check pure codecs, binary framing parsers, and bit/integer math with
  Kani (`fm lint.kani`), stating exact proved properties and input bounds in
  documentation rather than claiming unbounded verification where loops are
  bounded.
- Render Rust API docs into native Zensical Markdown from compiler-resolved
  `rustdoc` JSON (`RUSTC_BOOTSTRAP=1` paired with `-Zallow-features=` scoped
  strictly to `docs.rustdoc`, tracked in `#2500`), while `lint.rustdoc` and
  `test.nextest` enforce intra-doc links and doctests on stable Rust.

## 5. `livery-cbor` and `maturin` / PyO3 integration playbook

Use these patterns when implementing `livery-strongroom` and `livery-toolroom`
(and their `maturin` `abi3` Python extension modules) on top of `livery-cbor`.

### 5.1 Compile-time canonical key-order assertions

Verify every fixed map schema at compile time with
`livery_cbor::is_canonical_key_order` so out-of-order optional fields fail
compilation instead of failing at runtime inside `MapWriter`:

```rust
const STATE_KEYS: &[&str] = &[
    "fp",
    "env",
    "host",
    "links",
    "paths",
    "stubs",
    "schema",
    "lock_sha",
    "receipts",
    "lock_path",
    "config_path",
];
const _: () = assert!(livery_cbor::is_canonical_key_order(STATE_KEYS));
```

Apply the same `const _: () = assert!(is_canonical_key_order(...));` pattern to:

- **Strongroom (`layout = 1`):** `strongroom.cbor`, `SRT1`, `SRP1`, `SRV1`,
  `SRR1`, `SRA1`, `ViewMarker`, `ViewRecord`, `WriterLease`, and `TierListing`.
- **Toolroom (`schema = 1`):** `.toolroom/state.cbor` (stopping the warm
  `toolroom run` / `toolroom env` reader strictly before `"receipts"`),
  `ToolReceipt`, `Stamp`, `pointer.cbor`, `keys.cbor`, and `<home>/roots/*.cbor`.

### 5.2 Zero-copy reads, safe preallocation, and stack-buffer control writes

- Use `Reader::read_byte_array::<32>()` for raw `bstr(32)` digests and
  `Reader::read_byte_array::<64>()` for raw Ed25519 signatures (borrowing
  `&'a [u8; N]` directly with `UnexpectedByteLength` + offset on mismatch).
- Call `ArrayReader::bounded_capacity()` or `MapReader::bounded_capacity()`
  before `Vec::with_capacity` so malformed headers can never trigger oversized
  allocations.
- Pass `Reader::offset()` into `FormatError` / `ToolroomError` diagnostics when
  domain validation fails after parsing a field.
- Use `Reader::read_value()` when an envelope parser needs to materialize a
  single extensible attachment map without double-scanning via `decode`.
- Use typed `MapWriter` helpers (`write_u64`, `write_str`, `write_bytes`,
  `write_raw_entry`, `write_array`, `write_map`) to keep encoders concise; keys
  are validated *before* mutating the output buffer.
- Use `Writer::new_slice(&mut [u8; N])` (pure `core`, zero heap allocations)
  for small bounded control files such as `WriterLease`, `ViewMarker`, and root
  leases. When `Writer::write_raw_item(raw)` fails, remember its error offset is
  relative to `raw` (`0..raw.len()`), whereas `MapWriter` errors are relative to
  the destination buffer.

### 5.3 High-throughput `maturin` / PyO3 (`abi3`) boundary patterns

- **Python `cbor.decode(data)` via `WalkReader<'a>`:** Drive
  `WalkReader::new(data)` in a flat non-recursive loop (zero intermediate Rust
  `Value`, `String`, or `Vec<u8>`, and zero double-peeking):
  - Dispatch `Token::Int(ci)` through `ci.as_i64()` -> `PyLong_FromLongLong` and
    `ci.as_u64()` -> `PyLong_FromUnsignedLongLong`, falling back to `i128` only
    for `-2^64 ..< -2^63`.
  - Preallocate Python lists with `bounded_cap` from `Token::Array`.
  - Keep a tiny per-call short-ASCII key cache (`PyString::intern` or direct
    slice lookup) for repeated record field names (`"name"`, `"digest"`,
    `"mode"`, `"version"`, etc.) to skip repeated UTF-8 Python string
    allocation across large `SRT1` trees and `receipts` maps.
- **Python `cbor.encode(obj)` without needless copying or sorting:**
  - Borrow UTF-8 slices directly from `PyString::to_str()` without allocating
    Rust `String`s.
  - Reuse a thread-local scratch `Vec<(&str, Bound<'py, PyAny>)>` for dict
    entries; scan linearly with `canonical_key_cmp` first and skip sorting when
    keys are already in canonical order.
  - Encode into a reusable thread-local `Vec<u8>` via `Writer::new` (copying
    once into `PyBytes::new`), or directly into `PyBytes::new_with` via
    `Writer::new_slice` / `encode_into_slice` when the exact output length is
    known upfront.
- **GIL-free Rust execution and lazy `#[pyclass(frozen)]` handles:**
  - Wrap pure-Rust store, pack, zstd, hash, and CBOR work in
    `py.detach(|| ...)` so multi-threaded Python callers run in parallel
    (`livery-cbor` enforces `Send + Sync` on all public types at compile time).
  - Return lazy `#[pyclass(frozen)]` wrappers over Rust structs (converting
    fields on attribute access rather than eagerly building nested Python dicts
    for fields a caller never reads).
  - Map `CodecError::code()` 1:1 to Python `CodecError(..., code=err.code())`
    while preserving `err.to_string()` verbatim as the data-tailored diagnostic
    message.

## 6. Virtual filesystem (`strongroom-fs`) readiness and VFS layering

Virtual filesystem mounts are deferred until after `livery-os` and
`livery-strongroom` land, but four small API choices belong in those two crates
from day one so `strongroom-fs` plugs straight in without refactoring.

### 6.1 Crate topology (`livery-strongroom` -> `livery-strongroom-vfs` -> OS drivers)

Do not split `livery-strongroom` into `strongroom-core` and `strongroom`: a
mounted filesystem uses almost all of `livery-strongroom` (trees, `ProllyMap`,
`SRV1` versions, `SRR1` recipes, packs, `midx`, Bao outboards, `RefEngine`, and
remote `Range` tiers). Reuse happens one layer up in `livery-strongroom-vfs`,
keeping roughly 85 to 90 percent of the filesystem logic in one pure, testable
Rust crate:

- **`livery-strongroom-vfs` (OS-agnostic state machine):**
  - synthetic `u64` inode and generation table plus `path <-> ino` cache,
  - `readdir` cursor cookies and `%XX` / private-use name mapping,
  - open-file handle table and decoded small-pack / `SRR1` chunk LRU cache,
  - single-flight lazy remote fetch and 1 KiB BLAKE3 Bao slice verification,
  - writable CoW upper overlay with whiteouts and side-table metadata (`mtime`,
    owner, and xattrs kept strictly outside content hashes), and
  - `.snapshots` virtual directory plus explicit `collect` -> `SRV1` commit.
- **Thin per-OS user-space adapters (roughly 600 to 900 lines each):**
  - **Linux (`strongroom-fs-linux`):** `/dev/fuse` wire protocol with
    `FUSE_PASSTHROUGH` (`FUSE_DEV_IOC_BACKING_OPEN` handing the kernel the loose
    backing `fd` after recording `FUSE_OPEN`), plus daemonless `composefs` /
    EROFS emission for static read-only views.
  - **Windows (`strongroom-fs-windows`):** `WinFsp`
    (`FILE_DEVICE_DISK_FILE_SYSTEM`) as primary driver rather than `ProjFS`.
    `ProjFS` hydrates placeholders onto NTFS on first read and stops notifying
    user space on subsequent opens, whereas `WinFsp` observes every `Open`
    (`CreateFile`, `LoadLibrary`, `CreateProcess`) for exact compiled-binary
    `ReadSet` provenance while Windows Cache Manager and Memory Manager
    (`SEC_IMAGE`) keep data pages and `.exe`/`.dll` mappings at kernel speed
    (and works on portable exFAT drives). Unmounted `livery-os` `Store::view()`
    remains the zero-driver baseline.
  - **macOS (`strongroom-fs-macos`):** `FSKit` user-space `.appex` linking
    `livery-strongroom-vfs` as a C-FFI `staticlib` (never deprecated kernel
    `macFUSE`), with a pure-Rust localhost `NFSv3` loopback server as the
    zero-entitlement CLI fallback.

### 6.2 Single-mount `<view_id>` virtual roots and compiled-binary `ReadSet` capture

Rather than mounting and unmounting an OS volume per build or test unit, one
persistent `strongroom-fs` mount exposes virtual subtrees:

```text
<mount>/views/<view_id>/...
```

- Creating a view for a build or test unit is an in-memory table insertion
  (`view_id -> root_digest`) taking microseconds.
- Every `Open` under `<mount>/views/<view_id>/...` attributes `ReadSet`
  dependencies to `<view_id>` by path construction, immune to detached compiler
  worker daemons, PID reuse, unrelated OS scanners outside the subtree, and
  `NFSv3` RPCs that carry no caller PID.
- Read-only test views enforce hermeticity at the kernel boundary (`EROFS` /
  `ERROR_WRITE_PROTECT`), while build steps write into the view's CoW upper
  overlay and `collect` outputs straight back into `strongroom` / `fabric`.

### 6.3 Four API invariants required in `livery-os` and `livery-strongroom` now

1. **`livery-os` shared handles and offset reads:** provide
   `open_readonly_shared` and lock-free `read_at(offset, &mut [u8])` on shared
   `&File` handles across Unix and Windows (`FILE_SHARE_READ | FILE_SHARE_WRITE
   | FILE_SHARE_DELETE`).
2. **`livery-strongroom` zero-copy borrowed directory views (`TreeRef<'a>`,
   `ProllyNodeRef<'a>`):** expose O(log N) binary-search
   `lookup(name: &str) -> Option<EntryRef<'a>>` directly over `&'a [u8]` bytes
   via `livery_cbor::Reader<'a>` with zero heap allocation, returning inline
   `kind` and `size` so VFS `lookup()` and `getattr()`/`stat()` never open packs
   or fetch child blobs.
3. **`livery-strongroom` random-access `read_at` and `backing_file` on
   `ObjectEngine`:** alongside whole-object `get(digest) -> Vec<u8>`, expose
   `read_at(digest, offset, &mut [u8])` and `backing_file(digest)` so loose
   objects return a backing `File` handle or `pread` slice, `SRR1` recipes
   binary-search segment offsets and fetch/verify only overlapped chunks (or
   1 KiB BLAKE3 Bao slices), and small packed blobs decompress into bounded
   cache pages.
4. **`livery-strongroom` feature-gated HTTP tier (`default = ["http"]`) behind
   `TierBackend: Send + Sync`:** keep TLS/HTTP optional so sandboxed `FSKit`
   `.appex` `staticlib` builds and offline embedded consumers compile
   `livery-strongroom` with `default-features = false` and zero HTTP/TLS stack.
