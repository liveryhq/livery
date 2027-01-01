# Verification

This page is for people changing `livery-os`. It lists what the model checker already
establishes, so a change that weakens one of these is visible.

`src/lib.rs` contains eleven proofs for the
[Kani](https://model-checking.github.io/kani/) model checker. `fm lint.kani` runs them.
A proof covers every input within the bounds it names, and says nothing about larger
inputs. The proofs cover the crate's own logic, not the operating system calls:

- `proof_retry_backoff_bounds_and_monotonicity`: overflow-free monotonicity and clamping
  of the `1.5x` retry backoff across all `u64` inputs and bounded `0..=8` attempt steps
  (`#[kani::unwind(10)]`).
- `proof_truncate_utf8_bound_char_boundary`: UTF-8 staging filename truncation never
  exceeds `max_bytes` or `s.len()` and always lands on a valid character boundary across
  symbolic multi-byte strings (`#[kani::unwind(6)]`).
- `proof_host_classification_bijection`: canonical ASCII ordering of `ALL_HOSTS` and
  exact host string / parts classification bijection across all eight hosts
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
- `proof_lock_record_roundtrip_and_validation`: the lock file's owner record codec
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
