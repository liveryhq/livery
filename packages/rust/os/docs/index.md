# livery-os

Cross-platform OS and filesystem foundation primitives for the Livery ecosystem.

## Design scope

`livery-os` provides shared low-level OS and filesystem building blocks once across
`livery-strongroom`, `livery-toolroom`, `livery-footman`, `tally`, and `paddock` without
growing into a generic `livery-core` crate:

- Minimal platform bindings (`libc` on `cfg(unix)`, `windows-sys` on `cfg(windows)`).
- Independent of `livery-cbor`, crypto, HTTP, and async runtimes so foundation crates
  compile in parallel.
- Inherits workspace lints (`unsafe_code = "deny"`, `unsafe_op_in_unsafe_fn = "deny"`,
  `clippy::undocumented_unsafe_blocks = "deny"`) with narrow item-scoped
  `#[expect(unsafe_code)]` and `// SAFETY:` proofs on individual syscalls, plus
  `#![deny(missing_docs)]`.

## Primitives

- **Atomic staging and retries:** `Durability` (`Os` and `Full`), `AtomicFile`,
  `AtomicDir`, `atomic_write`, `atomic_write_if_absent`, `sync_file`, `replace_atomic`,
  `read_bytes_retry`, and `unlink_retry`.
- **Shared random-offset I/O:** `open_readonly_shared`, `read_at`, and `read_exact_at`
  using `pread` on Unix and `FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE` +
  `seek_read` on Windows.
- **CoW and hardlink materialisation:** `clone_file`, `clone_tree`, `CloneMode`
  (`ReadOnly`, `ReadOnlyExecutable`, `Writable`), and `MadeRung` (`Clone`, `Hardlink`,
  `Copy`) across macOS APFS `clonefile`, Linux `ioctl(FICLONE)`, Windows ReFS
  `FSCTL_DUPLICATE_EXTENTS_TO_FILE`, `std::fs::hard_link`, and staged buffered copy.
- **Read-only sealing (`#2429`):** `seal_readonly` and `remove_sealed_all` for immutable
  store objects and sealed views/tools across macOS, Linux, and Windows.
- **Kernel lockfiles (`#1200`):** `process_alive`, `process_start_time`, `LockOptions`,
  and `LockFile` backed by OS kernel file locks (`std::fs::File::try_lock`) with Unix
  inode-identity verification and diagnostic `LIVERY-LOCK-1` owner records.
- **Host and user directories:** `Host`, `Platform`, `Arch`, `LinuxLibc`, `ALL_HOSTS`,
  `DEFAULT_HOSTS`, `DirKind`, `DirLayout`, and `user_dir`.
- **Background QoS and UTC timestamps:** `set_background_qos()` and `UtcTimestamp`
  (`UtcTimestamp::LEN = 20`, `YYYY-MM-DDTHH:MM:SSZ` across `0000..=9999`).

## Errors and Kani proofs

`OsError` is `#[non_exhaustive]` and exposes `pub const fn code(&self) -> &'static str`
mapping 1:1 to every variant while preserving `std::io::Error` sources and path context.

`src/lib.rs` defines eleven inline `#[cfg(kani)]` proofs executed by `fm lint.kani`:

- `proof_retry_backoff_bounds_and_monotonicity`: proves `1.5x` retry backoff never
  overflows, increases strictly below `max_us`, clamps to `max_us`, and stays monotonic
  across bounded `0..=8` attempt steps (`#[kani::unwind(10)]`).
- `proof_truncate_utf8_bound_char_boundary`: proves UTF-8 filename truncation never
  exceeds `max_bytes` or `s.len()` and always lands on a UTF-8 code-point boundary
  (`#[kani::unwind(6)]`).
- `proof_host_classification_bijection`: proves `ALL_HOSTS` is strictly ASCII-sorted and
  host string / parts classification forms an exact bijection across all 8 hosts
  (`#[kani::unwind(20)]`).
- `proof_posix_pid_guard`: proves POSIX PID validation accepts strictly `1..=i32::MAX as
  u32` and never produces `0` or a negative `pid_t`.
- `proof_clone_cache_soundness`: proves the CoW capability cache starts empty for every
  `u64` device ID (including `0` and `u64::MAX`), records two insertions (including hash
  collisions) losslessly, and never aliases any third distinct device ID
  (`#[kani::unwind(6)]`).
- `proof_linux_proc_stat_parser`: proves the `/proc/<pid>/stat` parser is panic-free on
  arbitrary symbolic 6-byte slices and recovers exact symbolic 2-digit `starttime` values
  across arbitrary 3-byte adversarial `(comm)` names (`#[kani::unwind(52)]`).
- `proof_lock_record_roundtrip_and_validation`: proves the `LIVERY-LOCK-1` diagnostic
  codec rejects invalid PIDs and empty tokens, is panic-free on arbitrary symbolic 8-byte
  slices, and round-trips `u8`-widened numeric fields (`0..=255`) and arbitrary binary
  owner tokens (`0..=3` bytes, `#[kani::unwind(16)]`).
- `proof_utc_timestamp_unix_secs_and_era_split`: proves Euclidean `(days_since_0000, sod)`
  and `(era, doe)` splits over `MIN_UNIX_SECS ..= MAX_UNIX_SECS` across all `i64` inputs.
- `proof_utc_timestamp_civil_and_hms_bijection`: proves Howard Hinnant civil-date and
  `HH:MM:SS` bijections across `0000..=9999` and `0..86,400`.
- `proof_utc_timestamp_order_isomorphism`: proves bytewise lexicographic order on
  `[u8; 20]` equals chronological order on `i64` (`#[kani::unwind(22)]`).
- `proof_utc_timestamp_parse_bijection_and_no_panic`: proves `UtcTimestamp::from_bytes` never panics on
  arbitrary byte arrays and forms a 1:1 bijection with `UtcTimestamp` formatting.
