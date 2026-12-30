# livery-os

Narrow cross-platform OS and filesystem foundation primitives for the Livery ecosystem.

`livery-os` sits alongside `livery-cbor` and strictly below `livery-strongroom`,
`livery-toolroom`, `livery-footman`, `tally`, and `paddock`. It depends only on minimal
platform syscall bindings (`libc` on POSIX and `windows-sys` on Windows) with zero
crypto, HTTP, serialization, or async runtime dependencies.

## Capabilities

- **Atomic file and directory replacement:** Same-filesystem sibling `.part` staging
  (`AtomicFile`, `AtomicDir`, `atomic_write`, `atomic_write_if_absent` using native
  non-overwriting rename with `hard_link` and `O_EXCL` fallback), permission
  preservation, 255-byte-safe staging names, explicit durability (`Durability::Os` vs
  `Durability::Full` with macOS `F_FULLFSYNC` + plain `fsync` fallback, recursive
  staged-tree sync, and Unix parent-directory sync), `sync_file`, and Windows
  POSIX-semantics atomic replacement (`replace_atomic`, `read_bytes_retry`,
  `unlink_retry`).
- **Shared handles and lock-free random-offset reads:** `open_readonly_shared`
  (`FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE` on Windows) paired with
  `read_at` and `read_exact_at` (`FileExt::read_at` on Unix, `FileExt::seek_read` on
  Windows) so multi-threaded pack readers never block atomic renames or store sweeps.
- **Four-tier CoW and hardlink materialisation:** `clone_file` and `clone_tree`
  accepting `CloneMode` (`ReadOnly`, `ReadOnlyExecutable`, `Writable`) and returning the
  `MadeRung` achieved (`Clone`, `Hardlink`, `Copy`) across macOS APFS `clonefile`
  (single file and whole directory), Linux `ioctl(FICLONE)`, Windows ReFS
  `FSCTL_DUPLICATE_EXTENTS_TO_FILE`, `std::fs::hard_link`, and staged buffered byte copy,
  backed by a process-wide lock-free per-mount capability cache.
- **Sealed read-only trees and safe teardown (`#2429`):** `seal_readonly` (`0o444`/`0o555`
  files and bottom-up `0o555` directories on POSIX; `FILE_ATTRIBUTE_READONLY` on Windows)
  and `remove_sealed_all` (restoring directory owner-write permissions top-down before
  unlinking while preserving sealed permissions on surviving store-blob hardlinks across
  both POSIX and Windows NTFS).
- **Kernel lockfiles and PID-reuse-safe liveness (`#1200`):** `process_alive` and
  `process_start_time` across macOS (`proc_pidinfo` `PROC_PIDTBSDINFO` detecting unreaped
  zombies), Linux (`/proc/<pid>/stat` field 22 `starttime` after the last `')'`), and
  Windows (`OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION)` + `GetExitCodeProcess` +
  `GetProcessTimes`), paired with `LockFile` and `LockOptions` (`std::fs::File::try_lock`
  exclusive kernel file locks with Unix inode-identity verification, diagnostic
  `LIVERY-LOCK-1` owner records, and automatic kernel release on process exit).
- **Canonical 8-host and user-dir discovery:** Closed Livery 8-host detection (`Host`,
  `Platform`, `Arch`, `LinuxLibc`, `ALL_HOSTS`, `DEFAULT_HOSTS`, including runtime `glibc`
  loader probing for static-`musl` binaries on `glibc` Linux hosts) and `user_dir`
  (`DirKind::Data | Cache | Config`, `DirLayout::Platform | Xdg`) honoring `<PREFIX>_*_DIR`
  overrides across `toolroom` and `footman`.
- **Polite background worker priority:** `set_background_qos()` using macOS
  `QOS_CLASS_UTILITY`, Linux `setpriority` + best-effort `ioprio_set`, and Windows
  `BELOW_NORMAL_PRIORITY_CLASS`.
- **Kani-verified 20-byte RFC 3339 UTC timestamps:** `UtcTimestamp` validating and
  converting exact 20-byte `YYYY-MM-DDTHH:MM:SSZ` timestamps across `0000..=9999` with an
  order-preserving bijection onto Unix epoch seconds
  (`UtcTimestamp::MIN_UNIX_SECS ..= UtcTimestamp::MAX_UNIX_SECS`).

## Structured errors and formal verification

`OsError` is `#[non_exhaustive]` with a closed `snake_case` `OsError::code()` contract
and `OsError::io_error()` preserving the underlying `std::io::Error`.

`src/lib.rs` embeds eleven `#[cfg(kani)]` bounded model-checking proofs verified by
`fm lint.kani`:

- `proof_retry_backoff_bounds_and_monotonicity`: overflow-free monotonicity and clamping
  of the `1.5x` retry backoff across all `u64` inputs and bounded `0..=8` attempt steps
  (`#[kani::unwind(10)]`).
- `proof_truncate_utf8_bound_char_boundary`: UTF-8 staging filename truncation never
  exceeds `max_bytes` or `s.len()` and always lands on a valid character boundary across
  symbolic multi-byte strings (`#[kani::unwind(6)]`).
- `proof_host_classification_bijection`: canonical ASCII ordering of `ALL_HOSTS` and
  exact host string / parts classification bijection across all eight Livery hosts
  (`#[kani::unwind(20)]`).
- `proof_posix_pid_guard`: POSIX PID validation accepts strictly `1..=i32::MAX as u32` and
  never emits `0` or a negative process-group `pid_t` across all `u32` inputs.
- `proof_clone_cache_soundness`: per-mount CoW capability cache starts empty for every
  `u64` device ID (including `0` and `u64::MAX`), records two insertions (including hash
  collisions) losslessly, and never aliases any third distinct device ID
  (`#[kani::unwind(6)]`).
- `proof_linux_proc_stat_parser`: `/proc/<pid>/stat` parser never panics on arbitrary
  symbolic 6-byte slices and recovers the exact symbolic 2-digit `starttime` across
  arbitrary 3-byte adversarial `(comm)` names (`#[kani::unwind(52)]`).
- `proof_lock_record_roundtrip_and_validation`: `LIVERY-LOCK-1` diagnostic record codec
  rejects `pid == 0` and empty tokens, never panics on arbitrary symbolic 8-byte slices,
  and round-trips `u8`-widened numeric fields (`0..=255`) and arbitrary binary owner
  tokens (`0..=3` bytes) losslessly (`#[kani::unwind(16)]`).
- `proof_utc_timestamp_unix_secs_and_era_split`: Euclidean `(days_since_0000, sod)` and
  `(era, doe)` splits form exact bijections over `MIN_UNIX_SECS ..= MAX_UNIX_SECS` across
  all `2^64` `i64` inputs.
- `proof_utc_timestamp_civil_and_hms_bijection`: Howard Hinnant civil-date and `HH:MM:SS`
  conversions form exact 1:1 bijections across `0000..=9999` and `0..86,400`.
- `proof_utc_timestamp_order_isomorphism`: bytewise lexicographic order on `[u8; 20]` is
  identical to chronological order on `i64` Unix epoch seconds (`#[kani::unwind(22)]`).
- `proof_utc_timestamp_parse_bijection_and_no_panic`: `UtcTimestamp::from_bytes` rejects
  every non-20-byte slice, never panics across all `2^160` 20-byte inputs, and round-trips
  1:1 through `UtcTimestamp` formatting and `to_unix_secs`.
