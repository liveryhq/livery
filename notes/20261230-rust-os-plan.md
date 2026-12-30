# Rust OS and filesystem foundation crate (`livery-os`)

Status: complete

Build `livery-os` (`0.1.0`) at `packages/rust/os` as the narrow cross-platform OS and
filesystem foundation crate sitting alongside `livery-cbor` (`packages/rust/cbor`) and
strictly below `livery-strongroom`, `livery-toolroom`, `livery-footman`, `tally`, and
`paddock`. Implements the five shared primitives ruled in
[20261229-rust-architecture-and-performance.md](20261229-rust-architecture-and-performance.md)
(closing the Rust equivalents of `#1200` and `#2429`). Workflows follow
[20260830-development-workflows.md](20260830-development-workflows.md).

## Ground-truth contracts (do not violate)

1. **Narrow OS foundation crate, independent of `livery-cbor`:** `livery-os`
   (`packages/rust/os`) depends only on minimal platform syscall bindings (`libc` on
   `cfg(unix)` and `windows-sys` on `cfg(windows)`) with zero crypto, HTTP,
   serialization, async runtime, or `[dev-dependencies]`. `livery-os` never depends on
   `livery-cbor` so both foundation crates compile independently in parallel.
2. **Edition, MSRV, license, lints, and unsafe discipline:** `packages/rust/os` uses
   Edition `2024`, `rust-version = "1.100"`, `license = "MIT OR Apache-2.0"`,
   `[lints] workspace = true` (`unsafe_code = "deny"`, `unsafe_op_in_unsafe_fn = "deny"`,
   `clippy::undocumented_unsafe_blocks = "deny"`), and `#![deny(missing_docs)]` in
   `src/lib.rs`. Every `unsafe` syscall sits inside a narrow item-scoped
   `#[expect(unsafe_code)]` wrapper with an explicit `// SAFETY:` invariant proof. Never
   set a `#[global_allocator]` or `panic = "abort"` in `livery-os`.
3. **Structured `#[non_exhaustive]` `OsError` with closed `snake_case` `.code()`:**
   `OsError` is marked `#[non_exhaustive]`, exposes
   `pub const fn code(&self) -> &'static str` mapping 1:1 to every variant, preserves
   underlying `std::io::Error` causes via `std::error::Error::source()` and
   `OsError::io_error()`, and formats descriptive path and syscall context in `Display`.
4. **Windows sharing, lock-free offset reads, and bounded Kani proofs:** Shared read
   handles on Windows open with
   `FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE` and read via
   `FileExt::seek_read` (`FileExt::read_at` on Unix) so concurrent pack and random-offset
   readers never block atomic renames or `sweep`. Pure integer math, state, framing, and
   parsing logic carry `#[cfg(kani)]` `#[kani::proof]` harnesses verified by
   `fm lint.kani` with explicit documented bounds.
5. **Parallel-session isolation, standalone `fm`, and formatting:** Do not touch
   `packages/strongroom/**`, `packages/rust/cbor/**`, `packages/toolroom/**`, or sibling
   plan and review notes. Run every task as standalone bare `fm` or
   `fm -C=<worktree> ...`, keep zero em-dashes in all files and commit messages, and keep
   every phase gate-green at the `100%` coverage floor.

## Phases

### Phase 1: Scaffold `packages/rust/os` (`livery-os`), structured `OsError`, and `io`, `atomic`, `host`, and `qos` primitives

- Status: landed
- Depends on: none
- Deliverables:
  - Scaffold `packages/rust/os` via `fm new.package.rust-library rust/os`, configure
    `[package] name = "livery-os"` (`0.1.0`, Edition `2024`, `rust-version = "1.100"`,
    `license = "MIT OR Apache-2.0"`, `[lints] workspace = true`) with
    `[target.'cfg(unix)'.dependencies] libc` and
    `[target.'cfg(windows)'.dependencies] windows-sys`, register `packages/rust/os` in
    root `Cargo.toml` and `Cargo.lock` via `fm sync`, and add `"rust/os": "rust.os"` to
    `tests/test_docs_workspace_invariants.py`.
  - `src/error.rs`: `#[non_exhaustive]` `OsError` enum and `Result<T>` alias with closed
    `const fn code(&self) -> &'static str`, `io_error()`, `std::error::Error`, and
    path/syscall-contextual `Display`.
  - `src/io.rs`: `open_readonly_shared(path)`, lock-free `read_at(file, offset, buf)`,
    and `read_exact_at(file, offset, buf)`.
  - `src/atomic.rs`: `Durability` (`Os`, `Full` with macOS `F_FULLFSYNC` + `fsync`
    fallback and Unix parent-directory sync), overflow-free exponential backoff
    `retry_delay_us` and Windows transient sharing retry (`ERROR_ACCESS_DENIED`,
    `ERROR_SHARING_VIOLATION`, `ERROR_LOCK_VIOLATION`), `replace_atomic`
    (`MoveFileExW(..., MOVEFILE_REPLACE_EXISTING)` on Windows, `rename` on Unix),
    `unlink_retry`, `read_bytes_retry`, `atomic_write`, `atomic_write_if_absent`,
    `AtomicFile`, and `AtomicDir`.
  - `src/host.rs`: canonical Livery 8-host classification and runtime discovery (`Host`,
    `Platform`, `Arch`, `LinuxLibc`, `ALL_HOSTS`, `DEFAULT_HOSTS`, `glibc_loaders`
    runtime probe for static-musl binaries on glibc hosts, `<PREFIX>_HOST` override) and
    `<PREFIX>_DATA_DIR` / platform native (`toolroom`) and XDG (`footman`) directory
    resolution (`resolve_platform_data_dir`, `resolve_xdg_data_dir`,
    `resolve_xdg_cache_dir`, `resolve_xdg_config_dir`).
  - `src/qos.rs`: `set_background_qos()` (`pthread_set_qos_class_self_np` with
    `QOS_CLASS_UTILITY` on macOS, `nice` + best-effort `ioprio_set` on Linux,
    `SetPriorityClass(BELOW_NORMAL_PRIORITY_CLASS)` on Windows).
  - Unit tests, integration tests, initial `README.md` and `docs/index.md`, and Kani
    proofs (`proof_retry_backoff_bounds_and_monotonicity`,
    `proof_host_classification_bijection`).
- Acceptance:
  - [x] `fm -C=<worktree> lint.clippy` exits 0 (`1.2s`).
  - [x] `fm -C=<worktree> lint.rustdoc` exits 0 (`2.5s`).
  - [x] `fm -C=<worktree> lint.kani` exits 0 (`1m10s` across all 21 workspace proofs;
    `1m43s` cold solo `-p livery-os`).
  - [x] `fm -C=<worktree> test packages/rust/os` exits 0 (`3.0s`) and
    `fm -C=<worktree> coverage.report packages/rust/os` meets the `100%` floor
    (`100.0% (1418/1418) - no missing lines or branches`).
  - [x] `fm -C=<worktree> docs.build` (`2m56s`, 910 pages, `rustdoc API pages for
    rust/cbor, rust/os`, no issues) and `fm -C=<worktree> check` (`5m31s`) exit 0.

**Audit (2026-12-30):**
- Verified fresh in `/Users/willem/.local/share/footman/worktrees/livery/feat-rust-os-foundation`:
  - `fm -C=... lint.clippy`: exit 0 (`0.9s`).
  - `fm -C=... lint.rustdoc`: exit 0 (`2.5s`).
  - `fm -C=... lint.kani`: exit 0 (`1m10s` across 21 workspace harnesses).
  - `fm -C=... test packages/rust/os`: exit 0 (`3.2s`).
  - `fm -C=... coverage.report packages/rust/os`: `100.0% (1418/1418) - no missing lines or branches`.
  - `fm -C=... drift.check`: exit 0 (`3.7s`).
  - `fm -C=... docs.build`: exit 0 (`2m56s`, 910 pages, zero issues).
  - `fm -C=... check`: exit 0 (`5m31s`).
- Contracts checked: `Cargo.lock` locks only `livery-cbor`, `livery-os`, `libc` (`0.2.192`), and `windows-sys` (`0.59.0`); `[lints] workspace = true` and `#![deny(missing_docs)]` active with narrow item-scoped `#[expect(unsafe_code)]` and `// SAFETY:` comments; `OsError` is `#[non_exhaustive]` with closed `snake_case` `.code()`; sibling packages and plan notes untouched.

### Phase 2: Four-tier CoW/hardlink `clone`, `seal` (`#2429`), PID-reuse-safe `lock` (`#1200`), full Kani suite, and complete docs

- Status: landed
- Depends on: Phase 1
- Deliverables:
  - `src/seal.rs`: `seal_readonly(path)` (sealing regular files to `0o444`/`0o555` and
    directories bottom-up to `0o555` on POSIX without following symlinks;
    `FILE_ATTRIBUTE_READONLY` on Windows) and `remove_sealed_all(path)` (restoring
    owner-write directory bits top-down before unlinking, preserving shared POSIX
    hardlink blob modes unless unlink fails with permission denial, clearing Windows
    `FILE_ATTRIBUTE_READONLY`, and removing directory symlinks/junctions cleanly, closing
    the Rust equivalent of `#2429`), wired into `AtomicDir` cleanup and replacement.
  - `src/clone.rs`: `MadeRung` (`Clone`, `Hardlink`, `Copy`), `CloneOptions`
    (`READONLY`, `WRITABLE`, `for_writable`), lock-free `[AtomicU64; 64]` per-device
    CoW-unsupported cache (`CloneCache`), `clone_file`, and staged `clone_tree` across
    macOS APFS `clonefile` (single file and whole directory), Linux `ioctl(FICLONE)`,
    Windows ReFS `FSCTL_DUPLICATE_EXTENTS_TO_FILE` (cluster-aligned chunked
    `DUPLICATE_EXTENTS_DATA`), `std::fs::hard_link`, and buffered byte copy.
  - `src/lock.rs`: PID-reuse-safe `process_alive(pid)` and
    `process_start_time(pid) -> Option<u64>` across macOS
    (`proc_pidinfo(PROC_PIDTBSDINFO)` with `sysctl(KERN_PROC_PID)` fallback), Linux
    (`/proc/<pid>/stat` field 22 `starttime` parsed strictly after the last `')'`), and
    Windows (`OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION)` + `GetExitCodeProcess` +
    `GetProcessTimes`), plus `LockOptions` and `LockFile` (temp-file + `hard_link`
    atomic acquisition with caller/owner token bytes, `(pid, process_start_time)`
    dead-holder and stale-timeout compare-and-break recovery, exponential retry backoff,
    and token-verified release closing the Rust equivalent of `#1200`).
  - Expand `#[cfg(kani)]` harnesses in `livery-os` with `proof_linux_proc_stat_parser`,
    `proof_lock_record_roundtrip_and_validation`, `proof_clone_cache_soundness`, and
    `proof_posix_pid_guard`, and complete `packages/rust/os/README.md` and
    `packages/rust/os/docs/index.md`.
- Acceptance:
  - [x] `fm -C=<worktree> lint.clippy` (`0.8s`) and `fm -C=<worktree> lint.rustdoc`
    (`2.3s`) exit 0.
  - [x] `fm -C=<worktree> lint.kani` exits 0 across all 6 `livery-os` proofs (`2m18s`
    solo `packages/rust/os`; `2m11s` across all 25 workspace harnesses; `1m15s` warm in
    `fm check`).
  - [x] `fm -C=<worktree> test packages/rust/os` exits 0 (`3.3s`) and
    `fm -C=<worktree> coverage.report packages/rust/os` meets the `100%` floor
    (`100.0% (3070/3070) - no missing lines or branches`).
  - [x] `fm -C=<worktree> docs.build` (`2m22s`, 910 pages, zero issues),
    `fm -C=<worktree> drift.check` (`3.5s`), `fm -C=<worktree> layering.graph` (`1.0s`),
    and `fm -C=<worktree> check` (`1m41s`) exit 0.

**Audit (2026-12-30):**
- Verified fresh in `/Users/willem/.local/share/footman/worktrees/livery/feat-rust-os-clone-seal-lock`:
  - `fm -C=... lint.clippy`: exit 0 (`0.8s`).
  - `fm -C=... lint.rustdoc`: exit 0 (`2.3s`).
  - `fm -C=... lint.kani packages/rust/os`: exit 0 (`2m18s` across all 6 `livery-os` harnesses); workspace `fm -C=... lint.kani`: exit 0 (`2m11s` across all 25 workspace harnesses).
  - `fm -C=... test packages/rust/os`: exit 0 (`3.3s`, 12 tests across 3 binaries).
  - `fm -C=... coverage.report packages/rust/os`: `100.0% (3070/3070) - no missing lines or branches`.
  - `fm -C=... drift.check`: exit 0 (`3.5s`).
  - `fm -C=... layering.graph`: exit 0 (`1.0s`).
  - `fm -C=... docs.build`: exit 0 (`2m22s`, 910 pages, `rustdoc API pages for rust/cbor, rust/os`, zero issues).
  - `fm -C=... check`: exit 0 (`1m41s`).
- Contracts checked: `Cargo.lock` unchanged (`libc 0.2.192` on `cfg(unix)` and `windows-sys 0.59.0` on `cfg(windows)` only, zero dependency on `livery-cbor`); `[lints] workspace = true` and `#![deny(missing_docs)]` active with narrow item-scoped `#[expect(unsafe_code)]` and `// SAFETY:` proofs; `AtomicDir` temporary `remove_dir_all` cleanup replaced with `seal::remove_sealed_all`; sibling packages and plan notes untouched.

## Temporary, replaced by

| File | Temporary contents | Replaced by | Status |
| --- | --- | --- | --- |
| `packages/rust/os/src/atomic.rs` | `std::fs::remove_dir_all` staging cleanup in `AtomicDir` during Phase 1 | `seal::remove_sealed_all` in Phase 2 so sealed staging or replaced directories tear down cleanly | Replaced in Phase 2 |

## Decision record

- **2026-12-30:** Split `livery-os` delivery into two small, independently gate-green
  phases: Phase 1 establishes the Cargo workspace member (`libc` on Unix, `windows-sys`
  on Windows), `OsError`, `io`, `atomic`, `host`, and `qos` across Linux and Windows CI
  plus local macOS arm64; Phase 2 lands `seal` (`#2429`), four-tier `clone` with a
  lock-free `[AtomicU64; 64]` mount-point cache, and PID-reuse-safe `lock` (`#1200`)
  with complete Kani proofs and documentation.
- **2026-12-30:** Keep `LockFile` framing self-contained (explicit `token_len=<N>`
  length-prefixed byte framing in `LIVERY-LOCK-1`) rather than CBOR so `livery-os` has
  zero dependency on `livery-cbor` while supporting arbitrary binary caller/owner token
  bytes safely.
- **2026-12-30:** Provide both platform-native data-dir resolution (`toolroom` style:
  `%LOCALAPPDATA%` on Windows, `~/Library/Application Support` on macOS,
  `$XDG_DATA_HOME` / `~/.local/share` on Linux) and XDG-everywhere resolution (`footman`
  style: `$XDG_DATA_HOME` / `~/.local/share` on all platforms), each honoring
  `<PREFIX>_DATA_DIR` first.
- **2026-12-30:** Route Windows `replace_atomic` through `std::fs::rename` wrapped in
  bounded exponential retry backoff rather than bare `MoveFileExW(...,
  MOVEFILE_REPLACE_EXISTING)`: on Windows NTFS, bare `MoveFileExW` omits
  `FILE_RENAME_POSIX_SEMANTICS` and fails with `ERROR_ACCESS_DENIED` whenever a reader
  holds the destination open with `FILE_SHARE_DELETE`, whereas `std::fs::rename` uses
  `SetFileInformationByHandle(FileRenameInfoEx, FILE_RENAME_REPLACE_IF_EXISTS |
  FILE_RENAME_POSIX_SEMANTICS)` (with `MoveFileExW` fallback) so concurrent
  `open_readonly_shared` readers never block atomic replacement.
- **2026-12-30:** Preserve `FILE_ATTRIBUTE_READONLY` on surviving Windows NTFS hardlinks
  during `remove_sealed_all`: because `FILE_ATTRIBUTE_READONLY` lives on the shared NTFS
  MFT record and blocks unlinking, Windows `remove_regular_file` probes
  `GetFileInformationByHandle` (`nNumberOfLinks > 1`) via a `FILE_SHARE_DELETE` attribute
  handle before clearing `FILE_ATTRIBUTE_READONLY` and restores `FILE_ATTRIBUTE_READONLY`
  through that handle immediately after unlinking so hardlinked store blobs remain sealed.

## Open

None.
