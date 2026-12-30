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

- **`atomic`:** `Durability` (`Os` and `Full`), `AtomicFile`, `AtomicDir`,
  `atomic_write`, `atomic_write_if_absent`, `replace_atomic`, `read_bytes_retry`,
  `unlink_retry`, and `retry_delay_us`.
- **`io`:** `open_readonly_shared`, `read_at`, and `read_exact_at` using `pread` on
  Unix and `FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE` + `seek_read` on
  Windows.
- **`clone`:** `clone_file`, `clone_tree`, `CloneOptions` (`READONLY`, `WRITABLE`),
  `MadeRung` (`Clone`, `Hardlink`, `Copy`), and lock-free `CloneCache` across macOS APFS
  `clonefile`, Linux `ioctl(FICLONE)`, Windows ReFS `FSCTL_DUPLICATE_EXTENTS_TO_FILE`,
  `std::fs::hard_link`, and staged buffered copy.
- **`seal` (`#2429`):** `seal_readonly` and `remove_sealed_all` for immutable store
  objects and sealed views/tools across macOS, Linux, and Windows.
- **`lock` (`#1200`):** `process_alive`, `process_start_time`, `LockOptions`, and
  `LockFile` with `(pid, process_start_time)` PID-reuse-safe dead-holder recovery and
  token-verified release.
- **`host`:** `Host`, `Platform`, `Arch`, `LinuxLibc`, `ALL_HOSTS`, `DEFAULT_HOSTS`,
  `resolve_platform_data_dir`, `resolve_xdg_data_dir`, `resolve_xdg_cache_dir`, and
  `resolve_xdg_config_dir`.
- **`qos`:** `set_background_qos()` lowering background worker scheduling priority across
  macOS, Linux, and Windows.

## Errors and Kani proofs

`OsError` is `#[non_exhaustive]` and exposes `pub const fn code(&self) -> &'static str`
mapping 1:1 to every variant while preserving `std::io::Error` sources and path context.

`src/lib.rs` defines six inline `#[cfg(kani)]` proofs executed by `fm lint.kani`:

- `proof_retry_backoff_bounds_and_monotonicity`: proves `next_retry_delay_us` never
  overflows, increases strictly below `max_us`, and clamps to `max_us` across all `u64`
  inputs, and proves `retry_delay_us` stays within `base_us..=max_us` and is
  monotonically non-decreasing across bounded `0..=8` attempt steps
  (`#[kani::unwind(10)]`).
- `proof_host_classification_bijection`: proves `ALL_HOSTS` is strictly ASCII-sorted and
  `Host::parse_opt` and `Host::classify_parts` form an exact bijection across all 8
  hosts (`#[kani::unwind(20)]`).
- `proof_posix_pid_guard`: proves `valid_posix_pid` accepts strictly `1..=i32::MAX as
  u32` and never produces `0` or a negative `pid_t`.
- `proof_clone_cache_soundness`: proves `CloneCache`'s probe-window table starts empty
  for every `u64` device ID (including `0` and `u64::MAX`), records two insertions
  (including hash collisions) losslessly, and never aliases any third distinct device ID
  (`#[kani::unwind(6)]`).
- `proof_linux_proc_stat_parser`: proves `parse_linux_proc_stat_bytes` is panic-free on
  arbitrary symbolic 6-byte slices and recovers exact symbolic 2-digit `starttime`
  values across arbitrary 3-byte adversarial `(comm)` names (`#[kani::unwind(52)]`).
- `proof_lock_record_roundtrip_and_validation`: proves `encode_lock_record_slice` and
  `decode_lock_record_slice` reject invalid PIDs and empty tokens, are panic-free on
  arbitrary symbolic 8-byte slices, and round-trip `u8`-widened numeric fields
  (`0..=255`) and arbitrary binary owner tokens (`0..=3` bytes, `#[kani::unwind(16)]`).
