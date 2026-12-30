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
//!     Durability, Host, atomic_write, open_readonly_shared, read_exact_at, unlink_retry,
//! };
//!
//! let host = Host::detect().unwrap();
//! assert_eq!(Host::parse(host.as_str()).unwrap(), host);
//!
//! let dir = std::env::temp_dir().join(format!("livery-os-doc-{}", std::process::id()));
//! let path = dir.join("snapshot.bin");
//! atomic_write(&path, b"header-payload", Durability::Os).unwrap();
//!
//! let file = open_readonly_shared(&path).unwrap();
//! let mut slice = [0u8; 7];
//! read_exact_at(&file, 7, &mut slice).unwrap();
//! assert_eq!(&slice, b"payload");
//! drop(file);
//!
//! assert!(unlink_retry(&path).unwrap());
//! let _ = std::fs::remove_dir_all(&dir);
//! ```

#![deny(missing_docs)]

pub mod atomic;
mod error;
pub mod host;
pub mod io;
pub mod qos;

pub use atomic::{
    AtomicDir, AtomicFile, DEFAULT_RETRY_ATTEMPTS, DEFAULT_RETRY_BASE_US, DEFAULT_RETRY_MAX_US,
    Durability, atomic_write, atomic_write_if_absent, is_windows_transient_lock_code,
    next_retry_delay_us, read_bytes_retry, replace_atomic, retry_delay_us, sync_file, unlink_retry,
};
pub use error::{OsError, Result};
pub use host::{
    ALL_HOSTS, Arch, DEFAULT_HOSTS, Host, LinuxLibc, Platform, resolve_platform_data_dir,
    resolve_xdg_cache_dir, resolve_xdg_config_dir, resolve_xdg_data_dir,
};
pub use io::{open_readonly_shared, read_at, read_exact_at};
pub use qos::set_background_qos;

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
}
