//! Cross-process token lockfiles and PID-reuse-safe process liveness (`#1200`).
//!
//! - [`process_alive`] and [`process_start_time`] probe process liveness paired with an
//!   incarnation-specific start timestamp across macOS (`proc_pidinfo` `PROC_PIDTBSDINFO`),
//!   Linux (`/proc/<pid>/stat` field 22 `starttime` after the last `')'`), and Windows
//!   (`OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION)` + `GetExitCodeProcess` +
//!   `GetProcessTimes`).
//! - [`LockFile`] acquires a lock atomically via sibling temp-file + `hard_link`, embeds
//!   `(pid, process_start_time, at_ms, token)` in a self-contained `LIVERY-LOCK-1` record,
//!   recovers locks abandoned by dead or PID-reused processes (or past `stale_after`)
//!   with compare-and-break safety, and verifies the owner token before unlinking on
//!   [`LockFile::release`] or [`Drop`].

use std::fs::{self, OpenOptions};
use std::io::{self, Write};
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicU64, Ordering};
use std::thread;
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

use crate::atomic::{
    create_unique_staging, effective_parent, is_already_exists_link_err, next_staging_path,
    read_bytes_retry, retry_delay_us, run_platform_retry, unlink_retry, validate_target_name,
};
use crate::error::{OsError, Result, map_io};

/// Maximum length in bytes of a [`LockFile`] owner token.
pub const MAX_LOCK_TOKEN_LEN: usize = 256;

const LOCK_HEADER_MAGIC: &[u8] = b"LIVERY-LOCK-1\n";
static TOKEN_SEQ: AtomicU64 = AtomicU64::new(1);

/// Convert a `u32` PID into a strictly positive POSIX `pid_t` (`1..=i32::MAX`).
///
/// Rejecting `0` and values above `i32::MAX` ensures callers never pass `0` or negative
/// process-group IDs to `libc::kill`.
#[inline]
pub const fn valid_posix_pid(pid: u32) -> Option<i32> {
    if pid == 0 || pid > (i32::MAX as u32) {
        None
    } else {
        Some(pid as i32)
    }
}

/// Parse field 22 (`starttime` in clock ticks since boot) from Linux `/proc/<pid>/stat`
/// bytes strictly after the last `')'` of the `(comm)` field.
///
/// Handles executable names containing arbitrary spaces, digits, and nested parentheses.
pub fn parse_linux_proc_stat_start_time(stat: &str) -> Option<u64> {
    parse_linux_proc_stat_bytes(stat.as_bytes()).map(|(_, start)| start)
}

pub(crate) fn parse_linux_proc_stat_bytes(bytes: &[u8]) -> Option<(u8, u64)> {
    let mut open_idx = None;
    let mut i = 0usize;
    while i < bytes.len() {
        if bytes[i] == b'(' {
            open_idx = Some(i);
            break;
        }
        i += 1;
    }
    let open = open_idx?;
    if open < 2 || bytes[open - 1] != b' ' {
        return None;
    }
    let pid = parse_u64_decimal(&bytes[..open - 1])?;
    if pid == 0 || pid > (i32::MAX as u64) {
        return None;
    }

    let mut close_idx = None;
    let mut j = bytes.len();
    while j > open + 1 {
        j -= 1;
        if bytes[j] == b')' {
            close_idx = Some(j);
            break;
        }
    }
    let close = close_idx?;
    if close + 2 >= bytes.len() || bytes[close + 1] != b' ' {
        return None;
    }

    let rest = &bytes[close + 2..];
    let mut pos = 0usize;
    let mut in_token = false;
    let mut tok_start = 0usize;
    let mut token_idx = 0usize;
    let mut state_byte = 0u8;
    let mut start_span: Option<(usize, usize)> = None;

    while pos <= rest.len() {
        let is_eol = pos == rest.len() || rest[pos] == b'\n' || rest[pos] == b'\r';
        let is_delim = is_eol || rest[pos] == b' ';
        if !in_token {
            if !is_delim {
                tok_start = pos;
                in_token = true;
            }
        } else if is_delim {
            if token_idx == 0 {
                if pos - tok_start != 1 {
                    return None;
                }
                state_byte = rest[tok_start];
            } else if token_idx == 19 {
                start_span = Some((tok_start, pos));
                break;
            }
            token_idx += 1;
            in_token = false;
        }
        if is_eol {
            break;
        }
        pos += 1;
    }
    let (s, e) = start_span?;
    let starttime = parse_u64_decimal(&rest[s..e])?;
    Some((state_byte, starttime))
}

#[inline]
pub(crate) const fn parse_u64_decimal(bytes: &[u8]) -> Option<u64> {
    if bytes.is_empty() {
        return None;
    }
    let mut acc = 0u64;
    let mut idx = 0usize;
    while idx < bytes.len() {
        let b = bytes[idx];
        if b < b'0' || b > b'9' {
            return None;
        }
        let Some(mul) = acc.checked_mul(10) else {
            return None;
        };
        let Some(next) = mul.checked_add((b - b'0') as u64) else {
            return None;
        };
        acc = next;
        idx += 1;
    }
    Some(acc)
}

struct SliceWriter<'a> {
    out: &'a mut [u8],
    pos: usize,
    overflowed: bool,
}

impl<'a> SliceWriter<'a> {
    fn new(out: &'a mut [u8]) -> Self {
        Self {
            out,
            pos: 0,
            overflowed: false,
        }
    }

    fn push_bytes(&mut self, src: &[u8]) {
        if self.overflowed || self.pos + src.len() > self.out.len() {
            self.overflowed = true;
            return;
        }
        let mut i = 0usize;
        while i < src.len() {
            self.out[self.pos + i] = src[i];
            i += 1;
        }
        self.pos += src.len();
    }

    fn push_u64_decimal(&mut self, mut val: u64) {
        let mut rev = [0u8; 20];
        let mut len = 0usize;
        if val == 0 {
            rev[0] = b'0';
            len = 1;
        } else {
            while val > 0 {
                rev[len] = b'0' + ((val % 10) as u8);
                val /= 10;
                len += 1;
            }
        }
        if self.overflowed || self.pos + len > self.out.len() {
            self.overflowed = true;
            return;
        }
        let mut k = 0usize;
        while k < len {
            self.out[self.pos + k] = rev[len - 1 - k];
            k += 1;
        }
        self.pos += len;
    }

    fn finish(self) -> Option<usize> {
        if self.overflowed {
            None
        } else {
            Some(self.pos)
        }
    }
}

/// Encode a `LIVERY-LOCK-1` record into `out`, returning the number of bytes written.
pub(crate) fn encode_lock_record_slice(
    pid: u32,
    start_time: Option<u64>,
    at_ms: u64,
    token: &[u8],
    out: &mut [u8],
) -> Option<usize> {
    if pid == 0 || token.is_empty() || token.len() > MAX_LOCK_TOKEN_LEN {
        return None;
    }
    let mut w = SliceWriter::new(out);
    w.push_bytes(LOCK_HEADER_MAGIC);
    w.push_bytes(b"pid=");
    w.push_u64_decimal(u64::from(pid));
    w.push_bytes(b"\nstart=");
    match start_time {
        Some(st) => w.push_u64_decimal(st),
        None => w.push_bytes(b"none"),
    }
    w.push_bytes(b"\nat_ms=");
    w.push_u64_decimal(at_ms);
    w.push_bytes(b"\ntoken_len=");
    w.push_u64_decimal(token.len() as u64);
    w.push_bytes(b"\ntoken=");
    w.push_bytes(token);
    w.push_bytes(b"\n");
    w.finish()
}

#[derive(Copy, Clone, Debug, PartialEq, Eq)]
pub(crate) struct DecodedLockRecord<'a> {
    pub pid: u32,
    pub start_time: Option<u64>,
    pub at_ms: u64,
    pub token: &'a [u8],
}

fn strip_prefix_bytes<'a>(input: &'a [u8], prefix: &[u8]) -> Option<&'a [u8]> {
    if input.len() < prefix.len() {
        return None;
    }
    let mut i = 0usize;
    while i < prefix.len() {
        if input[i] != prefix[i] {
            return None;
        }
        i += 1;
    }
    Some(&input[prefix.len()..])
}

fn split_line_bytes(input: &[u8]) -> Option<(&[u8], &[u8])> {
    let mut i = 0usize;
    while i < input.len() {
        if input[i] == b'\n' {
            return Some((&input[..i], &input[i + 1..]));
        }
        i += 1;
    }
    None
}

/// Decode a `LIVERY-LOCK-1` record from `raw` with zero heap allocations.
pub(crate) fn decode_lock_record_slice(raw: &[u8]) -> Option<DecodedLockRecord<'_>> {
    let rest = strip_prefix_bytes(raw, LOCK_HEADER_MAGIC)?;

    let (pid_line, rest) = split_line_bytes(rest)?;
    let pid_digits = strip_prefix_bytes(pid_line, b"pid=")?;
    let pid_u64 = parse_u64_decimal(pid_digits)?;
    if pid_u64 == 0 || pid_u64 > u64::from(u32::MAX) {
        return None;
    }
    let pid = pid_u64 as u32;

    let (start_line, rest) = split_line_bytes(rest)?;
    let start_raw = strip_prefix_bytes(start_line, b"start=")?;
    let start_time = if start_raw.len() == 4
        && start_raw[0] == b'n'
        && start_raw[1] == b'o'
        && start_raw[2] == b'n'
        && start_raw[3] == b'e'
    {
        None
    } else {
        Some(parse_u64_decimal(start_raw)?)
    };

    let (at_line, rest) = split_line_bytes(rest)?;
    let at_digits = strip_prefix_bytes(at_line, b"at_ms=")?;
    let at_ms = parse_u64_decimal(at_digits)?;

    let (len_line, rest) = split_line_bytes(rest)?;
    let len_digits = strip_prefix_bytes(len_line, b"token_len=")?;
    let tok_len_u64 = parse_u64_decimal(len_digits)?;
    if tok_len_u64 == 0 || tok_len_u64 > (MAX_LOCK_TOKEN_LEN as u64) {
        return None;
    }
    let tok_len = tok_len_u64 as usize;

    let rest = strip_prefix_bytes(rest, b"token=")?;
    if rest.len() != tok_len + 1 || rest[tok_len] != b'\n' {
        return None;
    }
    Some(DecodedLockRecord {
        pid,
        start_time,
        at_ms,
        token: &rest[..tok_len],
    })
}

/// Return `true` if the OS process `pid` currently exists and has not terminated.
///
/// Returns `false` for `pid == 0`.
pub fn process_alive(pid: u32) -> bool {
    sys_process_alive(pid)
}

/// Return an incarnation-specific start timestamp for `pid`, or `None` if `pid` is not
/// running or cannot be queried.
///
/// - **macOS:** microseconds since the Unix epoch (`pbi_start_tvsec * 1_000_000 + pbi_start_tvusec`).
/// - **Linux:** clock ticks since system boot (`/proc/<pid>/stat` field 22 `starttime`).
/// - **Windows:** 100-nanosecond intervals since 1601-01-01 UTC (`GetProcessTimes` creation time).
pub fn process_start_time(pid: u32) -> Option<u64> {
    sys_process_start_time(pid)
}

#[cfg(any(unix, test))]
pub(crate) fn classify_posix_kill(
    rc: i32,
    errno: Option<i32>,
    eperm: i32,
    is_zombie: bool,
) -> bool {
    if rc == 0 {
        !is_zombie
    } else {
        errno == Some(eperm)
    }
}

#[cfg(any(windows, test))]
pub(crate) const fn classify_win_open_null(raw_err: Option<i32>) -> bool {
    matches!(raw_err, Some(5))
}

#[cfg(any(windows, test))]
pub(crate) const fn classify_win_exit_code(ok: i32, code: u32) -> bool {
    if ok == 0 { true } else { code == 259 }
}

#[cfg(any(windows, test))]
pub(crate) const fn finish_win_times(ok: i32, low: u32, high: u32) -> Option<u64> {
    if ok != 0 {
        Some(((high as u64) << 32) | (low as u64))
    } else {
        None
    }
}

#[cfg(target_os = "macos")]
fn macos_bsdinfo(raw_pid: i32) -> Option<libc::proc_bsdinfo> {
    use std::mem::MaybeUninit;
    let mut info = MaybeUninit::<libc::proc_bsdinfo>::zeroed();
    let expected = size_of::<libc::proc_bsdinfo>() as libc::c_int;
    // SAFETY: `info` points to writable `proc_bsdinfo` stack memory of size `expected`.
    #[expect(unsafe_code)]
    let got = unsafe {
        libc::proc_pidinfo(
            raw_pid,
            libc::PROC_PIDTBSDINFO,
            0,
            info.as_mut_ptr().cast(),
            expected,
        )
    };
    if got == expected {
        // SAFETY: `proc_pidinfo` returned `expected`, confirming `info` was populated.
        #[expect(unsafe_code)]
        Some(unsafe { info.assume_init() })
    } else {
        None
    }
}

#[cfg(target_os = "macos")]
fn sys_process_alive(pid: u32) -> bool {
    const SZOMB: u32 = 5;
    let Some(raw_pid) = valid_posix_pid(pid) else {
        return false;
    };
    // SAFETY: `raw_pid >= 1` and signal `0` performs an existence check without sending a signal.
    #[expect(unsafe_code)]
    let rc = unsafe { libc::kill(raw_pid, 0) };
    let errno = io::Error::last_os_error().raw_os_error();
    let is_zombie = rc == 0 && macos_bsdinfo(raw_pid).is_some_and(|b| b.pbi_status == SZOMB);
    classify_posix_kill(rc, errno, libc::EPERM, is_zombie)
}

#[cfg(target_os = "macos")]
fn sys_process_start_time(pid: u32) -> Option<u64> {
    let raw_pid = valid_posix_pid(pid)?;
    let info = macos_bsdinfo(raw_pid)?;
    Some(
        info.pbi_start_tvsec
            .saturating_mul(1_000_000)
            .saturating_add(info.pbi_start_tvusec),
    )
}

#[cfg(target_os = "linux")]
fn sys_process_alive(pid: u32) -> bool {
    let Some(raw_pid) = valid_posix_pid(pid) else {
        return false;
    };
    // SAFETY: `raw_pid >= 1` and signal `0` performs an existence check without sending a signal.
    #[expect(unsafe_code)]
    let rc = unsafe { libc::kill(raw_pid, 0) };
    let errno = io::Error::last_os_error().raw_os_error();
    let is_zombie = rc == 0
        && fs::read(format!("/proc/{pid}/stat"))
            .ok()
            .and_then(|b| parse_linux_proc_stat_bytes(&b))
            .is_some_and(|(state, _)| state == b'Z' || state == b'X');
    classify_posix_kill(rc, errno, libc::EPERM, is_zombie)
}

#[cfg(target_os = "linux")]
fn sys_process_start_time(pid: u32) -> Option<u64> {
    let _ = valid_posix_pid(pid)?;
    let raw = fs::read(format!("/proc/{pid}/stat")).ok()?;
    parse_linux_proc_stat_bytes(&raw).map(|(_, start)| start)
}

#[cfg(windows)]
struct WinProcHandle(windows_sys::Win32::Foundation::HANDLE);

#[cfg(windows)]
impl Drop for WinProcHandle {
    fn drop(&mut self) {
        // SAFETY: `self.0` is a non-null handle returned by `OpenProcess`.
        #[expect(unsafe_code)]
        unsafe {
            let _ = windows_sys::Win32::Foundation::CloseHandle(self.0);
        }
    }
}

#[cfg(windows)]
fn open_query_process(pid: u32) -> std::result::Result<WinProcHandle, Option<i32>> {
    use windows_sys::Win32::System::Threading::{OpenProcess, PROCESS_QUERY_LIMITED_INFORMATION};
    // SAFETY: `OpenProcess` takes integer access flags, `0` (`FALSE`), and `pid`.
    #[expect(unsafe_code)]
    let h = unsafe { OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, 0, pid) };
    if h.is_null() {
        Err(io::Error::last_os_error().raw_os_error())
    } else {
        Ok(WinProcHandle(h))
    }
}

#[cfg(windows)]
fn sys_process_alive(pid: u32) -> bool {
    use windows_sys::Win32::System::Threading::GetExitCodeProcess;
    if pid == 0 {
        return false;
    }
    let handle = match open_query_process(pid) {
        Ok(h) => h,
        Err(raw_err) => return classify_win_open_null(raw_err),
    };
    let mut code = 0u32;
    // SAFETY: `handle.0` is a valid open process handle and `code` is initialized stack storage.
    #[expect(unsafe_code)]
    let ok = unsafe { GetExitCodeProcess(handle.0, &raw mut code) };
    classify_win_exit_code(ok, code)
}

#[cfg(windows)]
fn sys_process_start_time(pid: u32) -> Option<u64> {
    use windows_sys::Win32::Foundation::FILETIME;
    use windows_sys::Win32::System::Threading::{GetExitCodeProcess, GetProcessTimes};
    if pid == 0 {
        return None;
    }
    let handle = open_query_process(pid).ok()?;
    let mut code = 0u32;
    // SAFETY: `handle.0` is a valid open process handle and `code` is initialized stack storage.
    #[expect(unsafe_code)]
    let exit_ok = unsafe { GetExitCodeProcess(handle.0, &raw mut code) };
    if !classify_win_exit_code(exit_ok, code) {
        return None;
    }
    let mut creation = FILETIME {
        dwLowDateTime: 0,
        dwHighDateTime: 0,
    };
    let mut exit = creation;
    let mut kernel = creation;
    let mut user = creation;
    // SAFETY: `handle.0` is a valid open handle and all four `FILETIME` pointers are valid.
    #[expect(unsafe_code)]
    let ok = unsafe {
        GetProcessTimes(
            handle.0,
            &raw mut creation,
            &raw mut exit,
            &raw mut kernel,
            &raw mut user,
        )
    };
    finish_win_times(ok, creation.dwLowDateTime, creation.dwHighDateTime)
}

/// Configuration for [`LockFile::acquire`] and [`LockFile::acquire_with_token`].
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct LockOptions {
    /// Maximum time to wait for a contended live lock before returning [`OsError::LockTimeout`].
    pub timeout: Duration,
    /// Optional age threshold after which an unrefreshed lockfile may be recovered even if
    /// its PID still appears alive (`None` disables age-based breaking).
    pub stale_after: Option<Duration>,
    /// Initial retry sleep duration on contention.
    pub initial_backoff: Duration,
    /// Maximum retry sleep duration on contention.
    pub max_backoff: Duration,
}

impl Default for LockOptions {
    fn default() -> Self {
        Self {
            timeout: Duration::from_secs(5),
            stale_after: Some(Duration::from_secs(30)),
            initial_backoff: Duration::from_millis(2),
            max_backoff: Duration::from_millis(50),
        }
    }
}

/// Cross-process token-verified lockfile acquired via temp-file + `hard_link`.
///
/// Releases the lockfile on [`LockFile::release`] or [`Drop`] strictly when the on-disk
/// record still carries this guard's owner token.
#[derive(Debug)]
pub struct LockFile {
    path: PathBuf,
    token: Vec<u8>,
    released: bool,
}

impl LockFile {
    /// Acquire `path` using a freshly generated 32-byte ASCII hex owner token.
    pub fn acquire(path: impl AsRef<Path>, options: &LockOptions) -> Result<Self> {
        let tok = generate_owner_token();
        Self::acquire_with_token(path, &tok, options)
    }

    /// Acquire `path` using explicit caller-supplied owner `token` bytes (`1..=256` bytes).
    pub fn acquire_with_token(
        path: impl AsRef<Path>,
        token: &[u8],
        options: &LockOptions,
    ) -> Result<Self> {
        acquire_lock_with_probes(
            path.as_ref(),
            token,
            options,
            process_alive,
            process_start_time,
        )
    }

    /// Return the locked file path.
    #[inline]
    pub fn path(&self) -> &Path {
        &self.path
    }

    /// Return the owner token bytes associated with this lock guard.
    #[inline]
    pub fn token(&self) -> &[u8] {
        &self.token
    }

    /// Explicitly release the lockfile if it still holds this guard's owner token.
    ///
    /// Returns `Ok(true)` if the lockfile was unlinked by this guard and `Ok(false)` if
    /// the lockfile was already absent or owned by a different token.
    pub fn release(mut self) -> Result<bool> {
        self.released = true;
        release_if_owner(&self.path, &self.token)
    }
}

impl Drop for LockFile {
    fn drop(&mut self) {
        if !self.released {
            let _ = release_if_owner(&self.path, &self.token);
        }
    }
}

fn current_epoch_ms() -> u64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_millis() as u64)
        .unwrap_or(0)
}

fn generate_owner_token() -> [u8; 32] {
    const HEX: &[u8; 16] = b"0123456789abcdef";
    let pid = u64::from(std::process::id());
    let seq = TOKEN_SEQ.fetch_add(1, Ordering::Relaxed);
    let nanos = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_nanos() as u64)
        .unwrap_or(0);
    let hi = pid
        .wrapping_mul(0x9e37_79b9_7f4a_7c15)
        .wrapping_add(nanos ^ seq.rotate_left(17));
    let lo = seq
        .wrapping_mul(0xbf58_476d_1ce4_e5b9)
        .wrapping_add(nanos.rotate_right(23) ^ pid);

    let mut raw = [0u8; 16];
    raw[..8].copy_from_slice(&hi.to_le_bytes());
    raw[8..].copy_from_slice(&lo.to_le_bytes());

    let mut out = [0u8; 32];
    let mut i = 0usize;
    while i < 16 {
        out[i * 2] = HEX[(raw[i] >> 4) as usize];
        out[i * 2 + 1] = HEX[(raw[i] & 0x0f) as usize];
        i += 1;
    }
    out
}

pub(crate) fn validate_lock_token(token: &[u8]) -> Result<()> {
    if token.is_empty() {
        return Err(OsError::InvalidLockToken {
            reason: "lock token must not be empty",
        });
    }
    if token.len() > MAX_LOCK_TOKEN_LEN {
        return Err(OsError::InvalidLockToken {
            reason: "lock token exceeds maximum length of 256 bytes",
        });
    }
    Ok(())
}

pub(crate) fn is_lock_breakable(
    raw: &[u8],
    file_age: Option<Duration>,
    stale_after: Option<Duration>,
    now_ms: u64,
    alive_fn: impl Fn(u32) -> bool,
    start_fn: impl Fn(u32) -> Option<u64>,
) -> bool {
    let Some(rec) = decode_lock_record_slice(raw) else {
        return match (stale_after, file_age) {
            (Some(limit), Some(age)) => age > limit,
            _ => false,
        };
    };

    if !alive_fn(rec.pid) {
        return true;
    }
    if let (Some(recorded_start), Some(actual_start)) = (rec.start_time, start_fn(rec.pid))
        && recorded_start != actual_start
    {
        return true;
    }
    stale_after.is_some_and(|limit| now_ms.saturating_sub(rec.at_ms) > (limit.as_millis() as u64))
}

pub(crate) fn acquire_lock_with_probes(
    lock_path: &Path,
    token: &[u8],
    options: &LockOptions,
    alive_fn: impl Fn(u32) -> bool,
    start_fn: impl Fn(u32) -> Option<u64>,
) -> Result<LockFile> {
    validate_lock_token(token)?;
    let leaf = validate_target_name("LockFile::acquire", lock_path)?.to_owned();
    let parent = effective_parent(lock_path).to_path_buf();
    map_io(fs::create_dir_all(&parent), "LockFile::mkdir", &parent)?;

    let my_pid = std::process::id();
    let my_start = start_fn(my_pid);
    let mut frame_buf = [0u8; 512];

    let started = Instant::now();
    let deadline = started + options.timeout;
    let base_us = options.initial_backoff.as_micros() as u64;
    let max_us = options.max_backoff.as_micros() as u64;
    let mut attempt = 0u32;

    loop {
        let now_ms = current_epoch_ms();
        let frame_len = encode_lock_record_slice(my_pid, my_start, now_ms, token, &mut frame_buf)
            .expect("validated pid and token fit in 512-byte lock buffer");
        let payload = &frame_buf[..frame_len];

        let staged_res = create_unique_staging(
            "LockFile::stage",
            || next_staging_path(&parent, &leaf, "lock.tmp"),
            |candidate| write_new_staging_file(candidate, payload),
        );
        let (tmp_path, ()) = staged_res?;

        let link_res = fs::hard_link(&tmp_path, lock_path);
        let _ = unlink_retry(&tmp_path);
        if classify_lock_link_result(link_res, &tmp_path, lock_path)? {
            return Ok(LockFile {
                path: lock_path.to_path_buf(),
                token: token.to_vec(),
                released: false,
            });
        }

        if try_recover_contended_lock(
            lock_path,
            &parent,
            &leaf,
            options.stale_after,
            now_ms,
            &alive_fn,
            &start_fn,
        ) {
            continue;
        }

        let now = Instant::now();
        if now >= deadline {
            return Err(OsError::LockTimeout {
                path: lock_path.to_path_buf(),
                waited: options.timeout,
            });
        }
        let rem = deadline - now;
        let sleep_dur = Duration::from_micros(retry_delay_us(attempt, base_us, max_us)).min(rem);
        thread::sleep(sleep_dur);
        attempt = attempt.saturating_add(1);
    }
}

fn write_new_staging_file(candidate: &Path, payload: &[u8]) -> io::Result<()> {
    let mut f = OpenOptions::new()
        .write(true)
        .create_new(true)
        .open(candidate)?;
    f.write_all(payload)
}

pub(crate) fn classify_lock_link_result(
    res: io::Result<()>,
    tmp_path: &Path,
    lock_path: &Path,
) -> Result<bool> {
    match res {
        Ok(()) => Ok(true),
        Err(err) if is_already_exists_link_err(&err, lock_path) => Ok(false),
        Err(err) => Err(OsError::io_pair(
            "LockFile::hard_link",
            tmp_path,
            lock_path,
            err,
        )),
    }
}

pub(crate) fn try_recover_contended_lock(
    lock_path: &Path,
    parent: &Path,
    leaf: &str,
    stale_after: Option<Duration>,
    now_ms: u64,
    alive_fn: impl Fn(u32) -> bool,
    start_fn: impl Fn(u32) -> Option<u64>,
) -> bool {
    let Ok(existing_raw) = read_bytes_retry(lock_path) else {
        return true;
    };
    let file_age = fs::metadata(lock_path)
        .ok()
        .and_then(|m| m.modified().ok())
        .and_then(|mtime| SystemTime::now().duration_since(mtime).ok());
    is_lock_breakable(
        &existing_raw,
        file_age,
        stale_after,
        now_ms,
        alive_fn,
        start_fn,
    ) && try_break_stale_lock(lock_path, parent, leaf, &existing_raw)
}

pub(crate) fn try_break_stale_lock(
    lock_path: &Path,
    parent: &Path,
    leaf: &str,
    expected_raw: &[u8],
) -> bool {
    let Ok(recheck) = read_bytes_retry(lock_path) else {
        return true;
    };
    if recheck != expected_raw {
        return false;
    }
    let break_path = next_staging_path(parent, leaf, "lock.break");
    if run_platform_retry(|| fs::rename(lock_path, &break_path)).is_err() {
        return false;
    }
    finalize_broken_lock(&break_path, lock_path, expected_raw)
}

pub(crate) fn finalize_broken_lock(
    break_path: &Path,
    lock_path: &Path,
    expected_raw: &[u8],
) -> bool {
    let broke_expected = match read_bytes_retry(break_path) {
        Ok(moved_raw) if moved_raw != expected_raw => {
            let _ = fs::hard_link(break_path, lock_path);
            false
        }
        _ => true,
    };
    let _ = unlink_retry(break_path);
    broke_expected
}

pub(crate) fn release_if_owner(lock_path: &Path, owner_token: &[u8]) -> Result<bool> {
    let raw = match read_bytes_retry(lock_path) {
        Ok(bytes) => bytes,
        Err(OsError::Io { ref source, .. }) if source.kind() == io::ErrorKind::NotFound => {
            return Ok(false);
        }
        Err(err) => return Err(err),
    };
    let Some(rec) = decode_lock_record_slice(&raw) else {
        return Ok(false);
    };
    if rec.token != owner_token {
        return Ok(false);
    }
    unlink_retry(lock_path)
}
