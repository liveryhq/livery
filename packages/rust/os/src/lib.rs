//! Cross-platform OS and filesystem foundation primitives for the Livery ecosystem.
//!
//! `livery-os` sits alongside `livery-cbor` as a narrow foundation crate with minimal
//! platform syscall bindings (`libc` on POSIX, `windows-sys` on Windows) and zero
//! crypto, HTTP, serialization, or async runtime dependencies.
//!
//! # Modules
//!
//! - [`atomic`]: Same-filesystem `.part` staging ([`AtomicFile`], [`AtomicDir`],
//!   [`atomic_write`], [`atomic_write_if_absent`]), [`Durability`] policies (`Os` and
//!   `Full` with macOS `F_FULLFSYNC`), and Windows transient sharing-lock retries
//!   ([`replace_atomic`], [`read_bytes_retry`], [`unlink_retry`]).
//! - [`io`]: Shared read-only file handles ([`open_readonly_shared`]) and lock-free
//!   random-offset reads ([`read_at`], [`read_exact_at`]) that never block concurrent
//!   atomic renames or sweeps on Unix or Windows.
//! - [`clone`]: Four-tier copy-on-write, hardlink, and byte-copy materialisation
//!   ([`clone_file`], [`clone_tree`], [`CloneOptions`], [`MadeRung`]) with a lock-free
//!   per-mount capability cache ([`CloneCache`]).
//! - [`seal`]: Recursive read-only sealing ([`seal_readonly`]) and top-down
//!   permission-restoring teardown ([`remove_sealed_all`], `#2429`).
//! - [`lock`]: PID-reuse-safe process liveness ([`process_alive`],
//!   [`process_start_time`]) and token-verified cross-process lockfiles ([`LockFile`],
//!   [`LockOptions`], `#1200`).
//! - [`host`]: Canonical Livery 8-host classification and runtime discovery ([`Host`],
//!   [`Platform`], [`Arch`], [`LinuxLibc`]) plus `<PREFIX>_DATA_DIR` / platform and XDG
//!   directory resolution ([`resolve_platform_data_dir`], [`resolve_xdg_data_dir`]).
//! - [`qos`]: Polite background worker thread and process priority
//!   ([`set_background_qos`]).
//!
//! # Examples
//!
//! ```
//! use livery_os::{
//!     CloneOptions, Durability, Host, LockFile, LockOptions, atomic_write, clone_file,
//!     open_readonly_shared, read_exact_at, remove_sealed_all, seal_readonly,
//! };
//!
//! let host = Host::detect().unwrap();
//! assert_eq!(Host::parse(host.as_str()).unwrap(), host);
//!
//! let dir = std::env::temp_dir().join(format!("livery-os-doc-{}", std::process::id()));
//! let _ = remove_sealed_all(&dir);
//! let lock = LockFile::acquire(dir.join("repo.lock"), &LockOptions::default()).unwrap();
//!
//! let src = dir.join("blob.bin");
//! let dst = dir.join("view").join("blob.bin");
//! atomic_write(&src, b"header-payload", Durability::Os).unwrap();
//! seal_readonly(&src).unwrap();
//! let _rung = clone_file(&src, &dst, CloneOptions::READONLY).unwrap();
//! seal_readonly(dir.join("view")).unwrap();
//!
//! let file = open_readonly_shared(&dst).unwrap();
//! let mut slice = [0u8; 7];
//! read_exact_at(&file, 7, &mut slice).unwrap();
//! assert_eq!(&slice, b"payload");
//! drop(file);
//!
//! assert!(lock.release().unwrap());
//! remove_sealed_all(&dir).unwrap();
//! ```

#![deny(missing_docs)]

pub mod atomic;
pub mod clone;
mod error;
pub mod host;
pub mod io;
pub mod lock;
pub mod qos;
pub mod seal;

pub use atomic::{
    AtomicDir, AtomicFile, DEFAULT_RETRY_ATTEMPTS, DEFAULT_RETRY_BASE_US, DEFAULT_RETRY_MAX_US,
    Durability, atomic_write, atomic_write_if_absent, is_windows_transient_lock_code,
    next_retry_delay_us, read_bytes_retry, replace_atomic, retry_delay_us, sync_file, unlink_retry,
};
pub use clone::{
    CloneCache, CloneOptions, MadeRung, REFS_MAX_CHUNK_BYTES, align_up_cluster, clone_file,
    clone_file_with_cache, clone_tree, clone_tree_with_cache,
};
pub use error::{OsError, Result};
pub use host::{
    ALL_HOSTS, Arch, DEFAULT_HOSTS, Host, LinuxLibc, Platform, resolve_platform_data_dir,
    resolve_xdg_cache_dir, resolve_xdg_config_dir, resolve_xdg_data_dir,
};
pub use io::{open_readonly_shared, read_at, read_exact_at};
pub use lock::{
    LockFile, LockOptions, MAX_LOCK_TOKEN_LEN, parse_linux_proc_stat_start_time, process_alive,
    process_start_time, valid_posix_pid,
};
pub use qos::set_background_qos;
pub use seal::{remove_sealed_all, seal_readonly, sealed_posix_file_mode, unsealed_posix_dir_mode};

/// Detect and return the canonical Livery [`Host`] for the running machine.
#[inline]
pub fn current_host() -> Result<Host> {
    Host::detect()
}

const _: () = {
    struct AssertSendSync<T: Send + Sync>(core::marker::PhantomData<T>);
    let _ = (
        AssertSendSync::<OsError>(core::marker::PhantomData),
        AssertSendSync::<Durability>(core::marker::PhantomData),
        AssertSendSync::<AtomicFile>(core::marker::PhantomData),
        AssertSendSync::<AtomicDir>(core::marker::PhantomData),
        AssertSendSync::<MadeRung>(core::marker::PhantomData),
        AssertSendSync::<CloneOptions>(core::marker::PhantomData),
        AssertSendSync::<CloneCache>(core::marker::PhantomData),
        AssertSendSync::<LockOptions>(core::marker::PhantomData),
        AssertSendSync::<LockFile>(core::marker::PhantomData),
        AssertSendSync::<Host>(core::marker::PhantomData),
        AssertSendSync::<Platform>(core::marker::PhantomData),
        AssertSendSync::<Arch>(core::marker::PhantomData),
        AssertSendSync::<LinuxLibc>(core::marker::PhantomData),
    );
};

#[cfg(test)]
mod tests;

#[cfg(kani)]
mod kani_proofs {
    use super::*;
    use crate::lock::{
        decode_lock_record_slice, encode_lock_record_slice, parse_linux_proc_stat_bytes,
    };

    const fn lex_lt(lhs: &[u8], rhs: &[u8]) -> bool {
        let mut i = 0usize;
        while i < lhs.len() && i < rhs.len() {
            if lhs[i] < rhs[i] {
                return true;
            }
            if lhs[i] > rhs[i] {
                return false;
            }
            i += 1;
        }
        lhs.len() < rhs.len()
    }

    /// Prove that one `1.5x` backoff step never overflows, stays monotonic, and clamps
    /// to `max_us` across all `u64` inputs, and that `retry_delay_us` preserves bounds
    /// and monotonicity across bounded `0..=8` attempt steps.
    #[kani::proof]
    #[kani::unwind(10)]
    fn proof_retry_backoff_bounds_and_monotonicity() {
        let cur: u64 = kani::any();
        let max_us: u64 = kani::any();
        let stepped = next_retry_delay_us(cur, max_us);
        if cur >= max_us {
            assert!(stepped == max_us);
        } else {
            assert!(stepped > cur);
            assert!(stepped <= max_us);
        }

        let a1: u32 = kani::any();
        let a2: u32 = kani::any();
        kani::assume(a1 <= 8 && a2 <= 8);
        let base_us: u64 = kani::any();

        let d1 = retry_delay_us(a1, base_us, max_us);
        if base_us == 0 {
            assert!(d1 == 0);
        } else if base_us >= max_us {
            assert!(d1 == max_us);
        } else {
            assert!(d1 >= base_us);
            assert!(d1 <= max_us);
        }

        if a1 <= a2 {
            let d2 = retry_delay_us(a2, base_us, max_us);
            assert!(d1 <= d2);
        }
    }

    /// Prove that `ALL_HOSTS` is strictly sorted in canonical ASCII order and that
    /// `Host::parse_opt` and `Host::classify_parts` form an exact bijection over all 8
    /// hosts.
    #[kani::proof]
    #[kani::unwind(20)]
    fn proof_host_classification_bijection() {
        let idx: usize = kani::any();
        kani::assume(idx < ALL_HOSTS.len());

        if idx > 0 {
            let prev = ALL_HOSTS[idx - 1].as_str().as_bytes();
            let curr = ALL_HOSTS[idx].as_str().as_bytes();
            assert!(lex_lt(prev, curr));
        }

        let host = ALL_HOSTS[idx];
        assert!(matches!(Host::parse_opt(host.as_str()), Some(h) if h == host));
        assert!(matches!(
            Host::classify_parts(
                host.platform().as_str(),
                host.arch().as_str(),
                host.linux_libc(),
            ),
            Ok(h) if h == host
        ));

        if matches!(host.platform(), Platform::Linux) {
            assert!(host.linux_libc().is_some());
            assert!(host.is_musl() == matches!(host.linux_libc(), Some(LinuxLibc::Musl)));
        } else {
            assert!(host.linux_libc().is_none());
            assert!(!host.is_musl());
        }
    }

    /// Prove that `valid_posix_pid` accepts strictly `1..=i32::MAX as u32` and never
    /// produces `0` or a negative process-group `pid_t`.
    #[kani::proof]
    fn proof_posix_pid_guard() {
        let pid: u32 = kani::any();
        match valid_posix_pid(pid) {
            Some(raw) => {
                assert!(pid >= 1 && pid <= (i32::MAX as u32));
                assert!(raw >= 1);
                assert!((raw as u32) == pid);
            }
            None => {
                assert!(pid == 0 || pid > (i32::MAX as u32));
            }
        }
    }

    /// Prove that `CloneCache`'s probe-window table starts empty for every `u64` device
    /// ID (including sentinel `0` and `u64::MAX`), records two insertions (even under an
    /// arbitrary hash collision `slot1 == slot2`) losslessly, and never aliases any
    /// distinct `dev3`.
    #[kani::proof]
    #[kani::unwind(6)]
    fn proof_clone_cache_soundness() {
        let dev1: u64 = kani::any();
        let dev2: u64 = kani::any();
        let dev3: u64 = kani::any();
        let slot1: usize = kani::any();
        let slot2: usize = kani::any();
        let slot3: usize = kani::any();

        let cache = CloneCache::new();
        assert!(!cache.is_unsupported_at(dev1, slot1));
        cache.mark_unsupported_at(dev1, slot1);
        assert!(cache.is_unsupported_at(dev1, slot1));

        cache.mark_unsupported_at(dev2, slot2);
        assert!(cache.is_unsupported_at(dev1, slot1));
        assert!(cache.is_unsupported_at(dev2, slot2));

        if dev3 != dev1 && dev3 != dev2 {
            assert!(!cache.is_unsupported_at(dev3, slot3));
        }
    }

    /// Prove that `parse_linux_proc_stat_bytes` never panics on arbitrary symbolic byte
    /// slices up to 6 bytes and recovers the exact symbolic `starttime` even when
    /// `(comm)` contains arbitrary adversarial bytes (`'('`, `')'`, `' '`, `'\n'`, `'\0'`).
    #[kani::proof]
    #[kani::unwind(52)]
    fn proof_linux_proc_stat_parser() {
        let raw: [u8; 6] = kani::any();
        let len: usize = kani::any();
        kani::assume(len <= 6);
        let _ = parse_linux_proc_stat_bytes(&raw[..len]);

        let comm: [u8; 3] = kani::any();
        let d0: u8 = kani::any();
        let d1: u8 = kani::any();
        kani::assume(d0 <= 9 && d1 <= 9);
        let expected_start = (d0 as u64) * 10 + (d1 as u64);

        let line: [u8; 50] = [
            b'4',
            b'2',
            b' ',
            b'(',
            comm[0],
            comm[1],
            comm[2],
            b')',
            b' ',
            b'S',
            b' ',
            b'1',
            b' ',
            b'2',
            b' ',
            b'3',
            b' ',
            b'4',
            b' ',
            b'5',
            b' ',
            b'6',
            b' ',
            b'7',
            b' ',
            b'8',
            b' ',
            b'9',
            b' ',
            b'0',
            b' ',
            b'1',
            b' ',
            b'2',
            b' ',
            b'3',
            b' ',
            b'4',
            b' ',
            b'5',
            b' ',
            b'6',
            b' ',
            b'7',
            b' ',
            b'8',
            b' ',
            b'0' + d0,
            b'0' + d1,
            b'\n',
        ];

        let parsed = parse_linux_proc_stat_bytes(&line);
        assert!(matches!(parsed, Some((b'S', s)) if s == expected_start));
    }

    /// Prove that `encode_lock_record_slice` and `decode_lock_record_slice` reject
    /// invalid `pid == 0` and empty tokens, never panic on arbitrary symbolic 8-byte
    /// slices, and form an exact round-trip bijection for `u8`-widened numeric fields
    /// (`0..=255`) and arbitrary binary token bytes (`0..=3` bytes).
    #[kani::proof]
    #[kani::unwind(16)]
    fn proof_lock_record_roundtrip_and_validation() {
        let fuzz: [u8; 8] = kani::any();
        let flen: usize = kani::any();
        kani::assume(flen <= 8);
        let _ = decode_lock_record_slice(&fuzz[..flen]);

        let pid_b: u8 = kani::any();
        let pid = u32::from(pid_b);
        let has_start: bool = kani::any();
        let start_b: u8 = kani::any();
        let start_time = if has_start {
            Some(u64::from(start_b))
        } else {
            None
        };
        let at_b: u8 = kani::any();
        let at_ms = u64::from(at_b);
        let tok_buf: [u8; 3] = kani::any();
        let tok_len: usize = kani::any();
        kani::assume(tok_len <= 3);

        let mut out = [0u8; 96];
        let enc = encode_lock_record_slice(pid, start_time, at_ms, &tok_buf[..tok_len], &mut out);
        if pid == 0 || tok_len == 0 {
            assert!(enc.is_none());
        } else {
            let Some(written) = enc else {
                panic!("valid lock record must encode into 96-byte buffer");
            };
            let Some(dec) = decode_lock_record_slice(&out[..written]) else {
                panic!("encoded lock record must decode");
            };
            assert!(dec.pid == pid);
            assert!(dec.start_time == start_time);
            assert!(dec.at_ms == at_ms);
            assert!(dec.token.len() == tok_len);
            let mut idx = 0usize;
            while idx < tok_len {
                assert!(dec.token[idx] == tok_buf[idx]);
                idx += 1;
            }
        }
    }
}
