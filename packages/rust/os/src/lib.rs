//! Cross-platform OS and filesystem foundation primitives for the Livery ecosystem.
//!
//! `livery-os` sits alongside `livery-cbor` as a narrow foundation crate with minimal
//! platform syscall bindings (`libc` on POSIX, `windows-sys` on Windows) and zero
//! crypto, HTTP, serialization, or async runtime dependencies.
//!
//! # Capabilities
//!
//! - **Atomic staging and retries:** [`AtomicFile`], [`AtomicDir`], [`atomic_write`],
//!   [`atomic_write_if_absent`], [`Durability`], [`sync_file`], [`replace_atomic`],
//!   [`read_bytes_retry`], and [`unlink_retry`].
//! - **Shared random-offset I/O:** [`open_readonly_shared`], [`read_at`], and
//!   [`read_exact_at`].
//! - **Change detection without reading:** [`FileStamp`].
//! - **Four-tier CoW and hardlink materialisation:** [`clone_file`], [`clone_tree`],
//!   [`CloneMode`], and [`MadeRung`].
//! - **Read-only sealing and safe teardown:** [`seal_readonly`] and [`remove_sealed_all`].
//! - **Kernel lockfiles and process liveness:** [`LockFile`], [`LockOptions`],
//!   [`process_alive`], and [`process_start_time`].
//! - **Canonical 8-host and user-dir discovery:** [`Host`], [`Platform`], [`Arch`],
//!   [`LinuxLibc`], [`ALL_HOSTS`], [`DEFAULT_HOSTS`], [`DirKind`], [`DirLayout`], and
//!   [`user_dir`].
//! - **Background QoS and UTC timestamps:** [`set_background_qos`] and [`UtcTimestamp`].
//!
//! # Examples
//!
//! ```
//! use livery_os::{
//!     CloneMode, Durability, Host, LockFile, LockOptions, UtcTimestamp, atomic_write,
//!     clone_file, open_readonly_shared, read_exact_at, remove_sealed_all, seal_readonly,
//! };
//!
//! let host = Host::detect().unwrap();
//! assert_eq!(Host::parse(host.as_str()).unwrap(), host);
//! assert_eq!(UtcTimestamp::parse("1970-01-01T00:00:00Z").unwrap().to_unix_secs(), 0);
//!
//! let dir = std::env::temp_dir().join(format!("livery-os-doc-{}", std::process::id()));
//! let _ = remove_sealed_all(&dir);
//! let lock = LockFile::acquire(dir.join("repo.lock"), &LockOptions::default()).unwrap();
//!
//! let src = dir.join("blob.bin");
//! let dst = dir.join("view").join("blob.bin");
//! atomic_write(&src, b"header-payload", Durability::Os).unwrap();
//! seal_readonly(&src).unwrap();
//! let _rung = clone_file(&src, &dst, CloneMode::ReadOnly).unwrap();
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

mod atomic;
mod clone;
mod error;
mod host;
mod io;
mod lock;
mod qos;
mod seal;
mod stamp;
mod time;

pub use atomic::{
    AtomicDir, AtomicFile, Durability, atomic_write, atomic_write_if_absent, read_bytes_retry,
    replace_atomic, sync_file, unlink_retry,
};
pub use clone::{CloneMode, MadeRung, clone_file, clone_tree};
pub use error::{OsError, Result};
pub use host::{
    ALL_HOSTS, Arch, DEFAULT_HOSTS, DirKind, DirLayout, Host, LinuxLibc, Platform, user_dir,
};
pub use io::{open_readonly_shared, read_at, read_exact_at};
pub use lock::{LockFile, LockOptions, process_alive, process_start_time};
pub use seal::{remove_sealed_all, seal_readonly};
pub use stamp::FileStamp;
pub use time::UtcTimestamp;

/// Lower priority for background maintenance, compaction, or watch worker threads.
///
/// Platform behavior:
/// - **macOS:** `pthread_set_qos_class_self_np(QOS_CLASS_UTILITY, 0)` on the calling
///   thread.
/// - **Linux:** `setpriority(PRIO_PROCESS, 0, 10)` (`nice = 10`) paired with best-effort
///   `ioprio_set` (`IOPRIO_CLASS_BE`, level `7`) on the calling thread (`TID`).
/// - **Windows:** `SetPriorityClass(GetCurrentProcess(), BELOW_NORMAL_PRIORITY_CLASS)`.
pub fn set_background_qos() -> Result<()> {
    qos::apply_background_qos()
}

const _: () = {
    struct AssertSendSync<T: Send + Sync>(core::marker::PhantomData<T>);
    let _ = (
        AssertSendSync::<OsError>(core::marker::PhantomData),
        AssertSendSync::<Durability>(core::marker::PhantomData),
        AssertSendSync::<AtomicFile>(core::marker::PhantomData),
        AssertSendSync::<AtomicDir>(core::marker::PhantomData),
        AssertSendSync::<MadeRung>(core::marker::PhantomData),
        AssertSendSync::<CloneMode>(core::marker::PhantomData),
        AssertSendSync::<LockOptions>(core::marker::PhantomData),
        AssertSendSync::<LockFile>(core::marker::PhantomData),
        AssertSendSync::<Host>(core::marker::PhantomData),
        AssertSendSync::<Platform>(core::marker::PhantomData),
        AssertSendSync::<Arch>(core::marker::PhantomData),
        AssertSendSync::<LinuxLibc>(core::marker::PhantomData),
        AssertSendSync::<DirKind>(core::marker::PhantomData),
        AssertSendSync::<DirLayout>(core::marker::PhantomData),
        AssertSendSync::<UtcTimestamp>(core::marker::PhantomData),
    );
};

#[cfg(test)]
mod tests;

#[cfg(kani)]
mod kani_proofs {
    use super::*;
    use crate::atomic::{next_retry_delay_us, retry_delay_us, truncate_utf8_bound};
    use crate::clone::CloneCache;
    use crate::lock::{
        decode_lock_record_slice, encode_lock_record_slice, parse_linux_proc_stat_bytes,
        valid_posix_pid,
    };
    use crate::time::{
        ERA_DAYS, ERA_SHIFT_DAYS, MAX_DAYS_SINCE_0000, MAX_UNIX_SECS, MIN_UNIX_SECS,
        UTC_TIMESTAMP_LEN, civil_from_era_doe, days_in_month, div_675_u21, era_doe_from_civil,
        format_components, hms_from_sod, join_unix_secs, sod_from_hms, split_era_0000,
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

    const fn lex_lt_20(lhs: &[u8; 20], rhs: &[u8; 20]) -> bool {
        let l_hi = u128::from_be_bytes([
            lhs[0], lhs[1], lhs[2], lhs[3], lhs[4], lhs[5], lhs[6], lhs[7], lhs[8], lhs[9],
            lhs[10], lhs[11], lhs[12], lhs[13], lhs[14], lhs[15],
        ]);
        let r_hi = u128::from_be_bytes([
            rhs[0], rhs[1], rhs[2], rhs[3], rhs[4], rhs[5], rhs[6], rhs[7], rhs[8], rhs[9],
            rhs[10], rhs[11], rhs[12], rhs[13], rhs[14], rhs[15],
        ]);
        if l_hi != r_hi {
            return l_hi < r_hi;
        }
        let l_lo = u32::from_be_bytes([lhs[16], lhs[17], lhs[18], lhs[19]]);
        let r_lo = u32::from_be_bytes([rhs[16], rhs[17], rhs[18], rhs[19]]);
        l_lo < r_lo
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

    const fn encode_cp_utf8(cp: u32, out: &mut [u8], pos: usize) -> usize {
        if cp <= 0x7f {
            out[pos] = cp as u8;
            1
        } else if cp <= 0x7ff {
            out[pos] = 0xc0 | ((cp >> 6) as u8);
            out[pos + 1] = 0x80 | ((cp & 0x3f) as u8);
            2
        } else if cp <= 0xffff {
            out[pos] = 0xe0 | ((cp >> 12) as u8);
            out[pos + 1] = 0x80 | (((cp >> 6) & 0x3f) as u8);
            out[pos + 2] = 0x80 | ((cp & 0x3f) as u8);
            3
        } else {
            out[pos] = 0xf0 | ((cp >> 18) as u8);
            out[pos + 1] = 0x80 | (((cp >> 12) & 0x3f) as u8);
            out[pos + 2] = 0x80 | (((cp >> 6) & 0x3f) as u8);
            out[pos + 3] = 0x80 | ((cp & 0x3f) as u8);
            4
        }
    }

    /// Prove that `truncate_utf8_bound` never exceeds `max_bytes` or `s.len()` and always
    /// lands on a valid UTF-8 character boundary across symbolic 1- and 2-codepoint strings.
    #[kani::proof]
    #[kani::unwind(6)]
    fn proof_truncate_utf8_bound_char_boundary() {
        let cp1: u32 = kani::any();
        let cp2: u32 = kani::any();
        kani::assume(cp1 <= 0x10_ffff && !(0xd800..=0xdfff).contains(&cp1));
        kani::assume(cp2 <= 0x10_ffff && !(0xd800..=0xdfff).contains(&cp2));
        let mut buf = [0u8; 8];
        let n1 = encode_cp_utf8(cp1, &mut buf, 0);
        let n2 = encode_cp_utf8(cp2, &mut buf, n1);
        let total = n1 + n2;
        let max_bytes: usize = kani::any();
        kani::assume(max_bytes <= 10);
        let bound = truncate_utf8_bound(&buf[..total], max_bytes);
        assert!(bound <= max_bytes && bound <= total);
        assert!(bound == 0 || bound == n1 || bound == total);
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

    /// Prove exhaustively over all `x < 1_382_400` (`675 * 2048`) that `div_675_u21`
    /// computes exact Euclidean `(x / 675, x % 675)`.
    #[kani::proof]
    fn proof_utc_timestamp_div_675_u21() {
        let x: u32 = kani::any();
        kani::assume(x < 1_382_400);
        let q = div_675_u21(x);
        let r = x - q * 675;
        assert!(q < 2048 && r < 675);
        assert!(q * 675 + r == x);
    }

    /// Prove exhaustively over all 11-bit two-stage quotients `(q_hi, r_hi, q_lo, r_lo)`
    /// and low bits that `split_unix_secs`'s two-stage composition and `join_unix_secs`
    /// form an exact Euclidean bijection over `MIN_UNIX_SECS ..= MAX_UNIX_SECS`.
    #[kani::proof]
    fn proof_utc_timestamp_unix_secs_bijection() {
        let q_hi: u32 = kani::any();
        let r_hi: u32 = kani::any();
        let q_lo: u32 = kani::any();
        let r_lo: u32 = kani::any();
        let low11: u32 = kani::any();
        let low7: u32 = kani::any();
        kani::assume(q_hi <= 1783 && r_hi < 675 && q_lo < 2048 && r_lo < 675);
        kani::assume(low11 < 2048 && low7 < 128);
        let rem_hi = (r_hi << 11) | low11;
        assert!(rem_hi < 1_382_400);
        kani::assume(q_lo * 675 + r_lo == rem_hi);

        let top = q_hi * 675 + r_hi;
        let q7 = (top << 11) | low11;
        kani::assume(q7 <= 2_465_386_874);

        let d = (q_hi << 11) | q_lo;
        let sod = (r_lo << 7) | low7;
        assert!(d <= MAX_DAYS_SINCE_0000);
        assert!(sod < 86_400);

        let offset_secs = ((q7 as u64) << 7) | (low7 as u64);
        let s = MIN_UNIX_SECS + (offset_secs as i64);
        assert!((MIN_UNIX_SECS..=MAX_UNIX_SECS).contains(&s));
        assert!(join_unix_secs(d, sod) == s);
    }

    /// Prove exhaustively over all `3,652,425` days in `0000..=9999` that
    /// `split_era_0000` decomposes `days + ERA_SHIFT_DAYS` into `(era, doe)` uniquely.
    #[kani::proof]
    fn proof_utc_timestamp_era_split() {
        let days: u32 = kani::any();
        kani::assume(days <= MAX_DAYS_SINCE_0000);
        let (era_split, doe_split) = split_era_0000(days);
        assert!(doe_split < ERA_DAYS);
        assert!(era_split * ERA_DAYS + doe_split == days + ERA_SHIFT_DAYS);
    }

    /// Prove exhaustively over all `(era_plus_1, doe)` in `0000..=9999` that Howard
    /// Hinnant's civil-date conversion forms an exact 1:1 bijection.
    #[kani::proof]
    fn proof_utc_timestamp_civil_bijection() {
        let era: u32 = kani::any();
        let doe: u32 = kani::any();
        kani::assume(era <= 26 && doe < ERA_DAYS);
        let z = era * ERA_DAYS + doe;
        kani::assume(z >= ERA_SHIFT_DAYS && z <= MAX_DAYS_SINCE_0000 + ERA_SHIFT_DAYS);
        let (year, month, day) = civil_from_era_doe(era, doe);
        assert!(year <= 9999 && (1..=12).contains(&month));
        assert!(day >= 1 && day <= days_in_month(year, month));
        assert!(era_doe_from_civil(year, month, day) == (era, doe));
    }

    /// Prove exhaustively over all `86,400` seconds-of-day that `hms_from_sod` and
    /// `sod_from_hms` form an exact 1:1 bijection and that each `+1` second step within
    /// a day strictly increases the formatted `HH:MM:SS` bytes lexicographically.
    #[kani::proof]
    fn proof_utc_timestamp_hms_bijection_and_step_order() {
        let sod: u32 = kani::any();
        kani::assume(sod < 86_400);
        let (hh, mm, ss) = hms_from_sod(sod);
        assert!(hh <= 23 && mm <= 59 && ss <= 59);
        assert!(sod_from_hms(hh, mm, ss) == sod);
        if sod + 1 < 86_400 {
            let (hh2, mm2, ss2) = hms_from_sod(sod + 1);
            let ts1 = format_components(1970, 1, 1, hh, mm, ss);
            let ts2 = format_components(1970, 1, 1, hh2, mm2, ss2);
            assert!(lex_lt_20(ts1.as_bytes(), ts2.as_bytes()));
        }
    }

    /// Prove exhaustively over all adjacent civil days in `0000-01-01 ..= 9999-12-31`
    /// that each `+1` day step strictly increases both the day count and the formatted
    /// `YYYY-MM-DD` prefix lexicographically (establishing full order isomorphism between
    /// `[u8; 20]` and `i64` Unix epoch seconds by induction with intra-day `HH:MM:SS`
    /// monotonicity).
    #[kani::proof]
    fn proof_utc_timestamp_civil_step_order_isomorphism() {
        let y1: u16 = kani::any();
        let m1: u8 = kani::any();
        let d1: u8 = kani::any();
        kani::assume(y1 <= 9999 && (1..=12).contains(&m1));
        let max_d = days_in_month(y1, m1);
        kani::assume(d1 >= 1 && d1 <= max_d);
        kani::assume(!(y1 == 9999 && m1 == 12 && d1 == 31));

        let (y2, m2, d2) = if d1 < max_d {
            (y1, m1, d1 + 1)
        } else if m1 < 12 {
            (y1, m1 + 1, 1)
        } else {
            (y1 + 1, 1, 1)
        };

        let (era1, doe1) = era_doe_from_civil(y1, m1, d1);
        let (era2, doe2) = era_doe_from_civil(y2, m2, d2);
        if era2 == era1 {
            assert!(doe2 == doe1 + 1);
        } else {
            assert!(era2 == era1 + 1 && doe1 + 1 == ERA_DAYS && doe2 == 0);
        }

        let end_of_day = format_components(y1, m1, d1, 23, 59, 59);
        let start_of_next = format_components(y2, m2, d2, 0, 0, 0);
        assert!(lex_lt_20(end_of_day.as_bytes(), start_of_next.as_bytes()));
    }

    /// Prove over all `0..=22`-byte slices that `UtcTimestamp::parse_bytes_const` never
    /// panics and rejects every length `!= 20`.
    #[kani::proof]
    fn proof_utc_timestamp_rejects_non_20_len() {
        let buf: [u8; 22] = kani::any();
        let len: usize = kani::any();
        kani::assume(len <= 22 && len != UTC_TIMESTAMP_LEN);
        assert!(UtcTimestamp::parse_bytes_const(&buf[..len]).is_err());
    }

    /// Prove exhaustively over all `2^160` 20-byte arrays that
    /// `UtcTimestamp::parse_bytes_const` never panics and forms an exact 1:1 bijection
    /// with `format_components`, `era_doe_from_civil`, `sod_from_hms`, and
    /// `MIN_UNIX_SECS ..= MAX_UNIX_SECS`.
    #[kani::proof]
    fn proof_utc_timestamp_parse_bijection_and_no_panic() {
        let raw: [u8; UTC_TIMESTAMP_LEN] = kani::any();
        if let Ok(ts) = UtcTimestamp::parse_bytes_const(&raw) {
            assert!(*ts.as_bytes() == raw);
            let (y, m, d) = (ts.year(), ts.month(), ts.day());
            let (hh, mm, ss) = (ts.hour(), ts.minute(), ts.second());
            assert!(format_components(y, m, d, hh, mm, ss) == ts);
            let (era, doe) = era_doe_from_civil(y, m, d);
            assert!(doe < ERA_DAYS);
            assert!(era <= 26);
            let sod = sod_from_hms(hh, mm, ss);
            assert!(sod < 86_400);
            let secs = ts.to_unix_secs();
            assert!((MIN_UNIX_SECS..=MAX_UNIX_SECS).contains(&secs));
        }
    }
}
