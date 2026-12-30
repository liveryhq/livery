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
- **Four-tier CoW and hardlink materialisation (`clone`):** `clone_file` and
  `clone_tree` returning the `MadeRung` achieved (`Clone`, `Hardlink`, `Copy`) across
  macOS APFS `clonefile` (single file and whole directory), Linux `ioctl(FICLONE)`,
  Windows ReFS `FSCTL_DUPLICATE_EXTENTS_TO_FILE`, `std::fs::hard_link`, and staged
  buffered byte copy, backed by a lock-free `[AtomicU64; 64]` per-mount capability cache
  (`CloneCache`).
- **Sealed read-only trees and safe teardown (`seal`, `#2429`):** `seal_readonly`
  (`0o444`/`0o555` files and bottom-up `0o555` directories on POSIX;
  `FILE_ATTRIBUTE_READONLY` on Windows) and `remove_sealed_all` (restoring directory
  owner-write permissions top-down before unlinking while preserving sealed permissions
  on surviving store-blob hardlinks across both POSIX and Windows NTFS).
- **Cross-process token locks and PID-reuse-safe liveness (`lock`, `#1200`):**
  `process_alive` and `process_start_time` across macOS (`proc_pidinfo`
  `PROC_PIDTBSDINFO`), Linux (`/proc/<pid>/stat` field 22 `starttime` after the last
  `')'`), and Windows (`OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION)` +
  `GetExitCodeProcess` + `GetProcessTimes`), paired with `LockFile` and `LockOptions`
  (temp-file + `hard_link` atomic acquisition, dead-holder and PID-reuse compare-and-break
  recovery, exponential backoff, and token-verified release).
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

`src/lib.rs` embeds six `#[cfg(kani)]` bounded model-checking proofs verified by
`fm lint.kani`:

- `proof_retry_backoff_bounds_and_monotonicity`: overflow-free monotonicity and clamping
  of `next_retry_delay_us` across all `u64` inputs, plus `retry_delay_us` bounds
  (`base_us..=max_us`) and monotonicity across bounded `0..=8` attempt steps
  (`#[kani::unwind(10)]`).
- `proof_host_classification_bijection`: canonical ASCII ordering of `ALL_HOSTS` and
  exact `Host::parse_opt` / `Host::classify_parts` bijection across all eight Livery
  hosts (`#[kani::unwind(20)]`).
- `proof_posix_pid_guard`: `valid_posix_pid` accepts strictly `1..=i32::MAX as u32` and
  never emits `0` or a negative process-group `pid_t` across all `u32` inputs.
- `proof_clone_cache_soundness`: `CloneCache`'s probe-window table starts empty for
  every `u64` device ID (including `0` and `u64::MAX`), records two insertions (including
  hash collisions) losslessly, and never aliases any third distinct device ID
  (`#[kani::unwind(6)]`).
- `proof_linux_proc_stat_parser`: `parse_linux_proc_stat_bytes` never panics on
  arbitrary symbolic 6-byte slices and recovers the exact symbolic 2-digit `starttime`
  across arbitrary 3-byte adversarial `(comm)` names containing `'('`, `')'`, `' '`,
  `'\n'`, or `'\0'` (`#[kani::unwind(52)]`).
- `proof_lock_record_roundtrip_and_validation`: `encode_lock_record_slice` and
  `decode_lock_record_slice` reject `pid == 0` and empty tokens, never panic on
  arbitrary symbolic 8-byte slices, and round-trip `u8`-widened numeric fields
  (`0..=255`) and arbitrary binary owner tokens (`0..=3` bytes) losslessly
  (`#[kani::unwind(16)]`).
