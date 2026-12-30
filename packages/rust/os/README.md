# livery-os

Narrow cross-platform OS and filesystem foundation primitives for the Livery ecosystem.

`livery-os` sits alongside `livery-cbor` and strictly below `livery-strongroom`,
`livery-toolroom`, `livery-footman`, `tally`, and `paddock`. It depends only on minimal
platform syscall bindings (`libc` on POSIX and `windows-sys` on Windows) with zero
crypto, HTTP, serialization, or async runtime dependencies.

## Capabilities

- **Atomic file and directory replacement (`atomic`):** Same-filesystem sibling `.part`
  staging (`AtomicFile`, `AtomicDir`, `atomic_write`, `atomic_write_if_absent`),
  explicit durability (`Durability::Os` vs `Durability::Full` with macOS `F_FULLFSYNC`
  and Unix parent-directory sync), and Windows POSIX-semantics atomic replacement
  (`FileRenameInfoEx` with `FILE_RENAME_POSIX_SEMANTICS` and `MoveFileExW` fallback)
  with exponential retry backoff against transient sharing and antivirus locks
  (`replace_atomic`, `read_bytes_retry`, `unlink_retry`).
- **Shared handles and lock-free random-offset reads (`io`):** `open_readonly_shared`
  (`FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE` on Windows) paired with
  `read_at` and `read_exact_at` (`FileExt::read_at` on Unix, `FileExt::seek_read` on
  Windows) so multi-threaded pack readers never block atomic renames or store sweeps.
- **Canonical 8-host and data-dir discovery (`host`):** Closed Livery 8-host detection
  (`linux-arm64`, `linux-arm64-musl`, `linux-x64`, `linux-x64-musl`, `macos-arm64`,
  `macos-x64`, `windows-arm64`, `windows-x64`, including runtime `glibc` loader probing
  for static-`musl` binaries on `glibc` Linux hosts) and `<PREFIX>_DATA_DIR` / platform
  (`toolroom`) and XDG (`footman`) directory resolution.
- **Polite background worker priority (`qos`):** `set_background_qos()` using macOS
  `QOS_CLASS_UTILITY`, Linux `setpriority` + best-effort `ioprio_set`, and Windows
  `BELOW_NORMAL_PRIORITY_CLASS`.

## Structured errors and formal verification

`OsError` is `#[non_exhaustive]` with a closed `snake_case` `OsError::code()` contract
and `OsError::io_error()` preserving the underlying `std::io::Error`.

`src/lib.rs` embeds `#[cfg(kani)]` bounded model-checking proofs verified by
`fm lint.kani`:

- Overflow-free monotonicity and clamping of `next_retry_delay_us` across all `u64`
  inputs, plus `retry_delay_us` bounds (`base_us..=max_us`) and monotonicity across
  bounded `0..=8` attempt steps (`#[kani::unwind(10)]`).
- Canonical ASCII ordering of `ALL_HOSTS` and exact `Host::parse_opt` /
  `Host::classify_parts` bijection across all eight Livery hosts
  (`#[kani::unwind(20)]`).
