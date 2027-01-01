//! Same-filesystem atomic file and directory staging, durability policies, and Windows
//! transient-lock retry helpers.

use std::fs::{self, File, OpenOptions};
use std::io::{self, Read, Write};
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicU64, Ordering};
#[cfg(any(windows, test))]
use std::thread;
#[cfg(any(windows, test))]
use std::time::Duration;

use crate::error::{OsError, Result, map_io, map_io_pair};
use crate::io::open_readonly_shared;

#[cfg(windows)]
const DEFAULT_RETRY_ATTEMPTS: u32 = 60;
pub(crate) const DEFAULT_RETRY_BASE_US: u64 = 2_000;
pub(crate) const DEFAULT_RETRY_MAX_US: u64 = 50_000;
pub(crate) const MAX_FILENAME_BYTES: usize = 255;

static STAGING_SEQ: AtomicU64 = AtomicU64::new(1);

/// Storage durability level applied before atomic publication.
#[derive(Copy, Clone, Debug, Default, PartialEq, Eq, Hash)]
pub enum Durability {
    /// OS page-cache visibility only; skips file and parent-directory `fsync`.
    #[default]
    Os,
    /// Flushes file data and metadata to stable media (`F_FULLFSYNC` on macOS with plain
    /// `fsync` fallback, `sync_all` elsewhere) and syncs staged directory contents and
    /// parent directories.
    Full,
}

/// Compute one `1.5x` exponential backoff step from `cur` clamped to `max_us`.
#[inline]
pub(crate) const fn next_retry_delay_us(cur: u64, max_us: u64) -> u64 {
    if cur >= max_us {
        return max_us;
    }
    let half = cur >> 1;
    let inc = if half == 0 { 1 } else { half };
    let next = cur.saturating_add(inc);
    if next > max_us { max_us } else { next }
}

/// Compute the overflow-free `1.5x` exponential backoff delay in microseconds for
/// `attempt` (`0`-indexed), clamped to `max_us`.
///
/// When `base_us == 0`, returns `0`. When `base_us >= max_us`, returns `max_us`.
/// Otherwise starts at `base_us` on `attempt == 0` and multiplies by `1.5` per attempt
/// until reaching `max_us` (terminating in at most 112 steps for any `u32` attempt).
#[inline]
pub(crate) const fn retry_delay_us(attempt: u32, base_us: u64, max_us: u64) -> u64 {
    if base_us == 0 {
        return 0;
    }
    if base_us >= max_us {
        return max_us;
    }
    let mut cur = base_us;
    let mut step = 0u32;
    while step < attempt && cur < max_us {
        cur = next_retry_delay_us(cur, max_us);
        step += 1;
    }
    cur
}

/// Return the largest UTF-8 code-point boundary `<= max_bytes` inside `bytes`.
///
/// Assumes `bytes` is valid UTF-8 (any continuation byte satisfies `(b & 0xc0) == 0x80`).
#[inline]
pub(crate) const fn truncate_utf8_bound(bytes: &[u8], max_bytes: usize) -> usize {
    if bytes.len() <= max_bytes {
        return bytes.len();
    }
    let mut end = max_bytes;
    while end > 0 && (bytes[end] & 0b1100_0000) == 0b1000_0000 {
        end -= 1;
    }
    end
}

/// Return `true` when a raw Windows OS error code represents a transient sharing or
/// antivirus/indexer lock (`ERROR_ACCESS_DENIED = 5`, `ERROR_SHARING_VIOLATION = 32`,
/// `ERROR_LOCK_VIOLATION = 33`).
#[cfg(any(windows, test))]
#[inline]
pub(crate) const fn is_windows_transient_lock_code(raw_os_error: i32) -> bool {
    matches!(raw_os_error, 5 | 32 | 33)
}

pub(crate) fn retry_transient_io<T>(
    attempts: u32,
    is_transient: impl Fn(&io::Error) -> bool,
    mut sleep_us: impl FnMut(u64),
    mut op: impl FnMut() -> io::Result<T>,
) -> io::Result<T> {
    let limit = if attempts == 0 { 1 } else { attempts };
    let mut attempt = 0u32;
    loop {
        match op() {
            Ok(val) => return Ok(val),
            Err(err) => {
                if attempt + 1 >= limit || !is_transient(&err) {
                    return Err(err);
                }
                let delay = retry_delay_us(attempt, DEFAULT_RETRY_BASE_US, DEFAULT_RETRY_MAX_US);
                sleep_us(delay);
                attempt += 1;
            }
        }
    }
}

#[cfg(any(windows, test))]
pub(crate) fn is_windows_transient_io_err(err: &io::Error) -> bool {
    err.raw_os_error()
        .is_some_and(is_windows_transient_lock_code)
}

#[cfg(any(windows, test))]
pub(crate) fn sleep_micros(us: u64) {
    thread::sleep(Duration::from_micros(us));
}

#[cfg(unix)]
pub(crate) fn run_platform_retry<T>(op: impl FnMut() -> io::Result<T>) -> io::Result<T> {
    retry_transient_io(1, |_| false, drop, op)
}

#[cfg(windows)]
pub(crate) fn run_platform_retry<T>(op: impl FnMut() -> io::Result<T>) -> io::Result<T> {
    retry_transient_io(
        DEFAULT_RETRY_ATTEMPTS,
        is_windows_transient_io_err,
        sleep_micros,
        op,
    )
}

/// Flush `file` according to `durability`.
pub fn sync_file(file: &File, durability: Durability) -> Result<()> {
    if durability == Durability::Os {
        return Ok(());
    }
    map_io(sys_full_sync(file), "sync_file", Path::new("<file>"))
}

pub(crate) fn finish_fullfsync_rc(
    rc: i32,
    fallback: impl FnOnce() -> io::Result<()>,
) -> io::Result<()> {
    if rc == 0 { Ok(()) } else { fallback() }
}

#[cfg(unix)]
pub(crate) fn sys_posix_fsync_fd(fd: std::os::fd::RawFd) -> io::Result<()> {
    // SAFETY: `fd` is passed to POSIX `fsync`, which validates the descriptor in the kernel
    // and flushes buffered kernel data without dereferencing user pointers.
    #[expect(unsafe_code)]
    let rc = unsafe { libc::fsync(fd) };
    if rc == 0 {
        Ok(())
    } else {
        Err(io::Error::last_os_error())
    }
}

#[cfg(target_os = "macos")]
fn sys_full_sync(file: &File) -> io::Result<()> {
    use std::os::fd::AsRawFd;
    let fd = file.as_raw_fd();
    // SAFETY: `fd` is a valid open file descriptor for the lifetime of `file`, and
    // `F_FULLFSYNC` takes no pointer argument (`0`).
    #[expect(unsafe_code)]
    let rc = unsafe { libc::fcntl(fd, libc::F_FULLFSYNC, 0) };
    // Fall back to plain `libc::fsync` rather than `file.sync_all()` because on macOS
    // `std::fs::File::sync_all` itself calls `fcntl(F_FULLFSYNC)`.
    finish_fullfsync_rc(rc, || sys_posix_fsync_fd(fd))
}

#[cfg(not(target_os = "macos"))]
fn sys_full_sync(file: &File) -> io::Result<()> {
    finish_fullfsync_rc(-1, || file.sync_all())
}

pub(crate) fn sync_parent_dir(target: &Path, durability: Durability) -> Result<()> {
    if durability == Durability::Os {
        return Ok(());
    }
    sync_dir_path(effective_parent(target))
}

pub(crate) fn sync_dir_path(dir_path: &Path) -> Result<()> {
    #[cfg(unix)]
    {
        let dir = map_io(File::open(dir_path), "open_dir_for_sync", dir_path)?;
        let res = sys_posix_fsync_fd(std::os::fd::AsRawFd::as_raw_fd(&dir));
        finish_dir_fsync_result(dir_path, res)?;
    }
    #[cfg(windows)]
    {
        let _ = dir_path;
    }
    Ok(())
}

#[cfg(any(unix, test))]
pub(crate) fn finish_dir_fsync_result(dir_path: &Path, res: io::Result<()>) -> Result<()> {
    match res {
        Ok(()) => Ok(()),
        Err(err)
            if is_noreplace_unsupported_err(&err) || err.kind() == io::ErrorKind::InvalidInput =>
        {
            Ok(())
        }
        Err(err) => Err(OsError::io("sync_dir", dir_path, err)),
    }
}

/// Recursively flush all regular files (and directories on Unix) inside `root` when
/// `durability` is [`Durability::Full`], without following symlinks.
pub(crate) fn sync_tree_contents(root: &Path, durability: Durability) -> Result<()> {
    if durability == Durability::Os {
        return Ok(());
    }
    let mut stack = vec![root.to_path_buf()];
    let mut dirs = Vec::new();
    while let Some(dir) = stack.pop() {
        let iter = map_io(fs::read_dir(&dir), "sync_tree::read_dir", &dir)?;
        dirs.push(dir.clone());
        for entry_res in iter {
            let entry = map_io(entry_res, "sync_tree::entry", &dir)?;
            let child = entry.path();
            let meta = map_io(fs::symlink_metadata(&child), "sync_tree::lstat", &child)?;
            let ft = meta.file_type();
            if ft.is_symlink() {
                continue;
            }
            if ft.is_dir() {
                stack.push(child);
            } else {
                sync_existing_file(&child)?;
            }
        }
    }
    #[cfg(unix)]
    for dir in dirs.iter().rev() {
        sync_dir_path(dir)?;
    }
    Ok(())
}

#[cfg(unix)]
fn sync_existing_file(path: &Path) -> Result<()> {
    let file = open_readonly_shared(path)?;
    sync_file(&file, Durability::Full)
}

#[cfg(windows)]
fn sync_existing_file(path: &Path) -> Result<()> {
    use std::os::windows::fs::OpenOptionsExt;
    use windows_sys::Win32::Storage::FileSystem::{
        FILE_SHARE_DELETE, FILE_SHARE_READ, FILE_SHARE_WRITE,
    };

    if let Ok(file) = OpenOptions::new()
        .write(true)
        .share_mode(FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE)
        .open(path)
    {
        sync_file(&file, Durability::Full)?;
    }
    Ok(())
}

pub(crate) fn effective_parent(path: &Path) -> &Path {
    match path.parent() {
        Some(p) if !p.as_os_str().is_empty() => p,
        _ => Path::new("."),
    }
}

pub(crate) fn validate_target_name<'a>(op: &'static str, target: &'a Path) -> Result<&'a str> {
    let Some(name) = target.file_name() else {
        return Err(OsError::InvalidPath {
            op,
            path: target.to_path_buf(),
            reason: "path has no terminal file or directory name",
        });
    };
    Ok(name.to_str().unwrap_or("target"))
}

/// Format a sibling staging filename guaranteed not to exceed [`MAX_FILENAME_BYTES`] (`255`).
pub(crate) fn format_staging_filename(leaf: &str, pid: u32, seq: u64, suffix: &str) -> String {
    let tail = format!(".{pid}.{seq:x}.{suffix}");
    let max_leaf = MAX_FILENAME_BYTES.saturating_sub(1 + tail.len());
    let bound = truncate_utf8_bound(leaf.as_bytes(), max_leaf);
    let prefix = &leaf[..bound];
    format!(".{prefix}{tail}")
}

pub(crate) fn next_staging_path(parent: &Path, leaf: &str, suffix: &str) -> PathBuf {
    let pid = std::process::id();
    let seq = STAGING_SEQ.fetch_add(1, Ordering::Relaxed);
    parent.join(format_staging_filename(leaf, pid, seq, suffix))
}

pub(crate) fn create_unique_staging<T>(
    op: &'static str,
    mut next_candidate: impl FnMut() -> PathBuf,
    mut create_fn: impl FnMut(&Path) -> io::Result<T>,
) -> Result<(PathBuf, T)> {
    loop {
        let candidate = next_candidate();
        match create_fn(&candidate) {
            Ok(item) => return Ok((candidate, item)),
            Err(err) if err.kind() == io::ErrorKind::AlreadyExists => continue,
            Err(err) => return Err(OsError::io(op, candidate, err)),
        }
    }
}

/// Atomically replace `dst` with `src` on the same filesystem.
///
/// A read-only `dst` is replaced on every platform.
///
/// Uses `std::fs::rename` (`rename` on Unix; `SetFileInformationByHandle` with
/// `FileRenameInfoEx` and `FILE_RENAME_REPLACE_IF_EXISTS | FILE_RENAME_POSIX_SEMANTICS`
/// plus `MoveFileExW` fallback on Windows so open `FILE_SHARE_DELETE` readers never block
/// replacement), wrapped in bounded exponential retry backoff against transient sharing
/// locks on Windows.
pub fn replace_atomic(src: impl AsRef<Path>, dst: impl AsRef<Path>) -> Result<()> {
    let src = src.as_ref();
    let dst = dst.as_ref();
    map_io_pair(rename_over(src, dst), "replace_atomic", src, dst)
}

#[cfg(unix)]
fn rename_over(src: &Path, dst: &Path) -> io::Result<()> {
    run_platform_retry(|| fs::rename(src, dst))
}

/// Windows refuses to replace a read-only file, where Unix asks only for a writable
/// directory. Clear the attribute first, and put it back if the rename fails. A hard
/// link shares the attribute with its other names, so they get it back either way.
#[cfg(windows)]
fn rename_over(src: &Path, dst: &Path) -> io::Result<()> {
    let sealed = fs::symlink_metadata(dst)
        .ok()
        .filter(|meta| meta.is_file() && meta.permissions().readonly())
        .map(|meta| meta.permissions());
    let mut other_links = None;
    if let Some(perms) = &sealed {
        other_links = crate::seal::open_shared_link_guard(dst);
        let mut writable = perms.clone();
        #[allow(clippy::permissions_set_readonly_false)]
        writable.set_readonly(false);
        fs::set_permissions(dst, writable)?;
    }
    let renamed = run_platform_retry(|| fs::rename(src, dst));
    if let Some(perms) = sealed {
        if let Some(file) = other_links {
            let _ = file.set_permissions(perms);
        } else if renamed.is_err() {
            let _ = fs::set_permissions(dst, perms);
        }
    }
    renamed
}

/// Unlink `path`, treating `NotFound` as `Ok(false)` and retrying transient Windows
/// sharing errors.
///
/// Returns `Ok(true)` if the file was removed and `Ok(false)` if it was already absent.
pub fn unlink_retry(path: impl AsRef<Path>) -> Result<bool> {
    let path = path.as_ref();
    finish_unlink_result(path, run_platform_retry(|| fs::remove_file(path)))
}

pub(crate) fn finish_unlink_result(path: &Path, res: io::Result<()>) -> Result<bool> {
    match res {
        Ok(()) => Ok(true),
        Err(err) if err.kind() == io::ErrorKind::NotFound => Ok(false),
        Err(err) => Err(OsError::io("unlink_retry", path, err)),
    }
}

/// Read the entire contents of `path` into a preallocated `Vec<u8>` using a shared
/// read-only handle and Windows transient-lock retries.
pub fn read_bytes_retry(path: impl AsRef<Path>) -> Result<Vec<u8>> {
    let path = path.as_ref();
    let mut file = open_readonly_shared(path)?;
    let hint = file.metadata().map(|m| m.len() as usize).unwrap_or(0);
    let mut out = Vec::with_capacity(hint);
    map_io(file.read_to_end(&mut out), "read_bytes_retry", path)?;
    Ok(out)
}

/// Write `bytes` to a same-filesystem sibling `.part` file, preserving existing regular
/// file permissions when `path` already exists, flush according to `durability`, and
/// atomically replace `path`.
pub fn atomic_write(path: impl AsRef<Path>, bytes: &[u8], durability: Durability) -> Result<()> {
    let mut staged = AtomicFile::new(path, durability)?;
    let staging_path = staged.staging_path().to_path_buf();
    map_io(staged.write_all(bytes), "atomic_write", &staging_path)?;
    staged.commit()
}

/// Write `bytes` to `path` atomically only when `path` does not already exist.
///
/// Uses native atomic non-overwriting rename (`renamex_np(..., RENAME_EXCL)` on macOS,
/// `renameat2(..., RENAME_NOREPLACE)` on Linux, `MoveFileExW(..., 0)` on Windows, with
/// `hard_link` fallback) so filesystems without hardlinks (such as exFAT and FAT32) work
/// out of the box and an existing `path` is never overwritten. Returns `Ok(true)` if
/// `path` was created and `Ok(false)` if `path` already existed.
pub fn atomic_write_if_absent(
    path: impl AsRef<Path>,
    bytes: &[u8],
    durability: Durability,
) -> Result<bool> {
    let target = path.as_ref();
    if fs::symlink_metadata(target).is_ok() {
        return Ok(false);
    }
    let mut staged = AtomicFile::new(target, durability)?;
    let staging_path = staged.staging_path().to_path_buf();
    map_io(
        staged.write_all(bytes),
        "atomic_write_if_absent",
        &staging_path,
    )?;
    staged.commit_if_absent()
}

/// Same-filesystem staged `.part` file that publishes atomically on [`AtomicFile::commit`]
/// and unlinks itself automatically on [`Drop`] if uncommitted.
#[derive(Debug)]
pub struct AtomicFile {
    target: PathBuf,
    staging: PathBuf,
    pub(crate) file: Option<File>,
    existing_perms: Option<fs::Permissions>,
    durability: Durability,
    committed: bool,
}

impl AtomicFile {
    /// Create a new exclusively opened sibling `.part` staging file in `target`'s parent
    /// directory (creating missing parent directories first).
    ///
    /// When `target` already exists as a regular file, its permission bits (for example
    /// `0o600` credential files) are preserved on the staged replacement.
    pub fn new(target: impl AsRef<Path>, durability: Durability) -> Result<Self> {
        let target = target.as_ref().to_path_buf();
        let leaf = validate_target_name("AtomicFile::new", &target)?.to_owned();
        let parent = effective_parent(&target).to_path_buf();
        map_io(fs::create_dir_all(&parent), "create_dir_all", &parent)?;

        let existing_perms = fs::symlink_metadata(&target)
            .ok()
            .filter(|m| m.is_file())
            .map(|m| m.permissions());

        let staged_res = create_unique_staging(
            "AtomicFile::new",
            || next_staging_path(&parent, &leaf, "part"),
            |candidate| open_new_staging_file(candidate, existing_perms.as_ref()),
        );
        let (staging, file) = staged_res?;

        Ok(Self {
            target,
            staging,
            file: Some(file),
            existing_perms,
            durability,
            committed: false,
        })
    }

    /// Return the temporary sibling `.part` path currently being written.
    #[inline]
    pub fn staging_path(&self) -> &Path {
        &self.staging
    }

    /// Return the final destination path that [`commit`](Self::commit) will replace.
    #[inline]
    pub fn target_path(&self) -> &Path {
        &self.target
    }

    /// Flush according to the configured [`Durability`], close the handle, and
    /// atomically replace [`target_path`](Self::target_path).
    pub fn commit(mut self) -> Result<()> {
        if let Some(ref perms) = self.existing_perms {
            apply_existing_file_perms(&self.staging, perms.clone())?;
        }
        if let Some(ref file) = self.file {
            sync_file(file, self.durability)?;
        }
        self.file = None;
        replace_atomic(&self.staging, &self.target)?;
        self.committed = true;
        sync_parent_dir(&self.target, self.durability)?;
        Ok(())
    }

    /// Flush, close, and publish atomically only if [`target_path`](Self::target_path)
    /// does not already exist.
    ///
    /// Returns `Ok(true)` if published or `Ok(false)` if the destination already existed.
    pub fn commit_if_absent(mut self) -> Result<bool> {
        if let Some(ref file) = self.file {
            sync_file(file, self.durability)?;
        }
        self.file = None;
        let res = publish_if_absent(&self.staging, &self.target);
        let _ = unlink_retry(&self.staging);
        self.committed = true;
        let created = res?;
        if created {
            sync_parent_dir(&self.target, self.durability)?;
        }
        Ok(created)
    }
}

#[cfg(unix)]
fn open_new_staging_file(
    candidate: &Path,
    existing_perms: Option<&fs::Permissions>,
) -> io::Result<File> {
    use std::os::unix::fs::{OpenOptionsExt, PermissionsExt};
    let mut opts = OpenOptions::new();
    opts.write(true).create_new(true);
    if let Some(perms) = existing_perms {
        // Ensure owner-write while staging without widening restrictive group/other bits
        // (`0o600` stays `0o600` from creation; `0o400` stages at `0o600` and restores
        // `0o400` in `commit`).
        opts.mode((perms.mode() & 0o7777) | 0o200);
    }
    opts.open(candidate)
}

#[cfg(windows)]
fn open_new_staging_file(
    candidate: &Path,
    _existing_perms: Option<&fs::Permissions>,
) -> io::Result<File> {
    OpenOptions::new()
        .write(true)
        .create_new(true)
        .open(candidate)
}

fn apply_existing_file_perms(staging: &Path, perms: fs::Permissions) -> Result<()> {
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        let exact = fs::Permissions::from_mode(perms.mode() & 0o7777);
        map_io(
            fs::set_permissions(staging, exact),
            "AtomicFile::chmod",
            staging,
        )?;
    }
    #[cfg(windows)]
    if perms.readonly() {
        map_io(
            fs::set_permissions(staging, perms),
            "AtomicFile::chmod",
            staging,
        )?;
    }
    Ok(())
}

/// Publish `staging` to `target` without overwriting an existing `target`.
///
/// Tries native no-overwrite rename first (`renamex_np(RENAME_EXCL)` on macOS,
/// `renameat2(RENAME_NOREPLACE)` on Linux, `MoveFileExW(..., 0)` on Windows), falling back
/// to `hard_link` only if the kernel reports no-overwrite rename as unsupported.
pub(crate) fn publish_if_absent(staging: &Path, target: &Path) -> Result<bool> {
    if fs::symlink_metadata(target).is_ok() {
        return Ok(false);
    }
    let rename_res = sys_rename_noreplace(staging, target);
    finish_noreplace_publish(rename_res, staging, target, || {
        publish_hardlink_if_absent(staging, target)
    })
}

pub(crate) fn finish_noreplace_publish(
    res: io::Result<()>,
    staging: &Path,
    target: &Path,
    fallback: impl FnOnce() -> Result<bool>,
) -> Result<bool> {
    match res {
        Ok(()) => Ok(true),
        Err(err) if is_already_exists_link_err(&err, target) => Ok(false),
        Err(err) if is_noreplace_unsupported_err(&err) => fallback(),
        Err(err) => Err(OsError::io_pair("rename_noreplace", staging, target, err)),
    }
}

pub(crate) fn is_noreplace_unsupported_err(err: &io::Error) -> bool {
    matches!(err.kind(), io::ErrorKind::Unsupported)
        || matches!(err.raw_os_error(), Some(38 | 45 | 95))
}

#[cfg(target_os = "macos")]
fn sys_rename_noreplace(src: &Path, dst: &Path) -> io::Result<()> {
    use std::os::unix::ffi::OsStrExt;
    let src_c = crate::clone::bytes_to_cstring(src.as_os_str().as_bytes())?;
    let dst_c = crate::clone::bytes_to_cstring(dst.as_os_str().as_bytes())?;
    // SAFETY: `src_c` and `dst_c` are valid NUL-terminated C strings that outlive the
    // `renamex_np` syscall, and `RENAME_EXCL` refuses to overwrite an existing target.
    #[expect(unsafe_code)]
    let rc = unsafe { libc::renamex_np(src_c.as_ptr(), dst_c.as_ptr(), libc::RENAME_EXCL) };
    crate::clone::check_zero_syscall(rc, io::Error::last_os_error())
}

#[cfg(any(target_os = "linux", test))]
pub(crate) fn finish_linux_renameat2(rc: i64, err: io::Error, einval: i32) -> io::Result<()> {
    let rc_i32 = if rc == 0 { 0 } else { -1 };
    if rc_i32 != 0 && err.raw_os_error() == Some(einval) {
        return Err(io::Error::from(io::ErrorKind::Unsupported));
    }
    crate::clone::check_zero_syscall(rc_i32, err)
}

#[cfg(target_os = "linux")]
fn sys_rename_noreplace(src: &Path, dst: &Path) -> io::Result<()> {
    use std::os::unix::ffi::OsStrExt;
    let src_c = crate::clone::bytes_to_cstring(src.as_os_str().as_bytes())?;
    let dst_c = crate::clone::bytes_to_cstring(dst.as_os_str().as_bytes())?;
    // SAFETY: `src_c` and `dst_c` are valid NUL-terminated C strings and `SYS_renameat2`
    // with `AT_FDCWD` and `RENAME_NOREPLACE` atomically publishes without overwriting.
    #[expect(unsafe_code)]
    let rc = unsafe {
        libc::syscall(
            libc::SYS_renameat2,
            libc::AT_FDCWD,
            src_c.as_ptr(),
            libc::AT_FDCWD,
            dst_c.as_ptr(),
            libc::RENAME_NOREPLACE,
        )
    };
    finish_linux_renameat2(rc, io::Error::last_os_error(), libc::EINVAL)
}

#[cfg(all(unix, not(any(target_os = "macos", target_os = "linux"))))]
fn sys_rename_noreplace(_src: &Path, _dst: &Path) -> io::Result<()> {
    Err(io::Error::from(io::ErrorKind::Unsupported))
}

/// Prefix an absolute UTF-16 Windows path with `\\?\` (or `\\?\UNC\` for `\\server\share`)
/// so raw Win32 calls such as `MoveFileExW` and `GetVolumePathNameW` bypass the legacy
/// 260-character `MAX_PATH` ceiling. Returns a NUL-terminated UTF-16 buffer.
#[cfg(any(windows, test))]
pub(crate) fn win32_verbatim_wide(abs_wide: &[u16]) -> Vec<u16> {
    const BSLASH: u16 = b'\\' as u16;
    const QMARK: u16 = b'?' as u16;
    const DOT: u16 = b'.' as u16;

    let mut out = Vec::with_capacity(abs_wide.len() + 9);
    if abs_wide.starts_with(&[BSLASH, BSLASH, QMARK, BSLASH])
        || abs_wide.starts_with(&[BSLASH, BSLASH, DOT, BSLASH])
    {
        out.extend_from_slice(abs_wide);
    } else if let Some(unc_tail) = abs_wide.strip_prefix(&[BSLASH, BSLASH]) {
        out.extend_from_slice(&[
            BSLASH,
            BSLASH,
            QMARK,
            BSLASH,
            b'U' as u16,
            b'N' as u16,
            b'C' as u16,
            BSLASH,
        ]);
        out.extend_from_slice(unc_tail);
    } else {
        out.extend_from_slice(&[BSLASH, BSLASH, QMARK, BSLASH]);
        out.extend_from_slice(abs_wide);
    }
    out.push(0);
    out
}

#[cfg(windows)]
pub(crate) fn encode_win32_verbatim_path(path: &Path) -> io::Result<Vec<u16>> {
    use std::os::windows::ffi::OsStrExt;
    let abs = std::path::absolute(path)?;
    let raw: Vec<u16> = abs.as_os_str().encode_wide().collect();
    Ok(win32_verbatim_wide(&raw))
}

#[cfg(windows)]
fn sys_rename_noreplace(src: &Path, dst: &Path) -> io::Result<()> {
    use windows_sys::Win32::Storage::FileSystem::MoveFileExW;

    let src_w = encode_win32_verbatim_path(src)?;
    let dst_w = encode_win32_verbatim_path(dst)?;
    run_platform_retry(|| {
        // SAFETY: `src_w` and `dst_w` are NUL-terminated UTF-16 buffers outliving the call,
        // and `dwFlags = 0` omits `MOVEFILE_REPLACE_EXISTING` so existing targets fail
        // with `ERROR_ALREADY_EXISTS` / `ERROR_FILE_EXISTS` (`ErrorKind::AlreadyExists`).
        #[expect(unsafe_code)]
        let ok = unsafe { MoveFileExW(src_w.as_ptr(), dst_w.as_ptr(), 0) };
        crate::qos::check_win_bool(ok, io::Error::last_os_error())
    })
}

pub(crate) fn publish_hardlink_if_absent(staging: &Path, target: &Path) -> Result<bool> {
    if fs::symlink_metadata(target).is_ok() {
        return Ok(false);
    }
    match fs::hard_link(staging, target) {
        Ok(()) => Ok(true),
        Err(err) if is_already_exists_link_err(&err, target) => Ok(false),
        Err(err) if is_hardlink_unsupported_err(&err, target) => {
            publish_claim_and_rename_if_absent(staging, target)
        }
        Err(err) => Err(OsError::io_pair("hard_link", staging, target, err)),
    }
}

pub(crate) fn is_hardlink_unsupported_err(err: &io::Error, target: &Path) -> bool {
    is_noreplace_unsupported_err(err)
        || (err.kind() == io::ErrorKind::PermissionDenied && fs::symlink_metadata(target).is_err())
}

pub(crate) fn publish_claim_and_rename_if_absent(staging: &Path, target: &Path) -> Result<bool> {
    let claim = OpenOptions::new().write(true).create_new(true).open(target);
    finish_claim_and_rename(claim.map(drop), staging, target, || {
        run_platform_retry(|| fs::rename(staging, target))
    })
}

pub(crate) fn finish_claim_and_rename(
    claim_res: io::Result<()>,
    staging: &Path,
    target: &Path,
    rename_fn: impl FnOnce() -> io::Result<()>,
) -> Result<bool> {
    match claim_res {
        Ok(()) => match rename_fn() {
            Ok(()) => Ok(true),
            Err(err) => {
                let _ = unlink_retry(target);
                Err(OsError::io_pair("claim_rename", staging, target, err))
            }
        },
        Err(err) if is_already_exists_link_err(&err, target) => Ok(false),
        Err(err) => Err(OsError::io_pair("claim_create_new", staging, target, err)),
    }
}

pub(crate) fn is_already_exists_link_err(err: &io::Error, target: &Path) -> bool {
    err.kind() == io::ErrorKind::AlreadyExists
        || (err.kind() == io::ErrorKind::PermissionDenied && fs::symlink_metadata(target).is_ok())
}

impl Write for AtomicFile {
    fn write(&mut self, buf: &[u8]) -> io::Result<usize> {
        match self.file.as_mut() {
            Some(f) => f.write(buf),
            None => Err(io::Error::other("AtomicFile already closed")),
        }
    }

    fn flush(&mut self) -> io::Result<()> {
        match self.file.as_mut() {
            Some(f) => f.flush(),
            None => Err(io::Error::other("AtomicFile already closed")),
        }
    }
}

impl Drop for AtomicFile {
    fn drop(&mut self) {
        self.file.take();
        if !self.committed {
            let _ = unlink_retry(&self.staging);
        }
    }
}

/// Same-filesystem staged `.part` directory that publishes into its target path on commit
/// and removes itself automatically on [`Drop`] if uncommitted.
#[derive(Debug)]
pub struct AtomicDir {
    target: PathBuf,
    staging: PathBuf,
    durability: Durability,
    committed: bool,
}

impl AtomicDir {
    /// Create a new sibling `.part` staging directory in `target`'s parent directory
    /// (creating missing parent directories first).
    pub fn new(target: impl AsRef<Path>, durability: Durability) -> Result<Self> {
        let target = target.as_ref().to_path_buf();
        let leaf = validate_target_name("AtomicDir::new", &target)?.to_owned();
        let parent = effective_parent(&target).to_path_buf();
        map_io(fs::create_dir_all(&parent), "create_dir_all", &parent)?;

        let staged_res = create_unique_staging(
            "AtomicDir::new",
            || next_staging_path(&parent, &leaf, "part"),
            |candidate| fs::create_dir(candidate),
        );
        let (staging, ()) = staged_res?;

        Ok(Self {
            target,
            staging,
            durability,
            committed: false,
        })
    }

    /// Return the temporary sibling `.part` staging directory path.
    #[inline]
    pub fn staging_path(&self) -> &Path {
        &self.staging
    }

    /// Return the final destination directory path.
    #[inline]
    pub fn target_path(&self) -> &Path {
        &self.target
    }

    /// Publish the staging directory into [`target_path`](Self::target_path), refusing
    /// with [`OsError::DestinationExists`] if the destination already exists.
    pub fn commit_new(mut self) -> Result<()> {
        if fs::symlink_metadata(&self.target).is_ok() {
            return Err(OsError::DestinationExists {
                path: self.target.clone(),
            });
        }
        sync_tree_contents(&self.staging, self.durability)?;
        let rename_res =
            finish_noreplace_dir_rename(sys_rename_noreplace(&self.staging, &self.target), || {
                run_platform_retry(|| fs::rename(&self.staging, &self.target))
            });
        finish_dir_commit_new(&self.staging, &self.target, rename_res)?;
        self.committed = true;
        sync_parent_dir(&self.target, self.durability)?;
        Ok(())
    }

    /// Publish the staging directory into [`target_path`](Self::target_path), replacing
    /// any existing file or directory at the destination.
    ///
    /// When the destination already exists, moves it aside to a sibling `.old` backup
    /// path, moves the staging directory into place, removes the backup, and restores the
    /// backup if placing the staging directory fails.
    pub fn commit_replace(mut self) -> Result<()> {
        sync_tree_contents(&self.staging, self.durability)?;
        if fs::symlink_metadata(&self.target).is_err() {
            let rename_res = run_platform_retry(|| fs::rename(&self.staging, &self.target));
            map_io_pair(
                rename_res,
                "AtomicDir::commit_replace",
                &self.staging,
                &self.target,
            )?;
            self.committed = true;
            sync_parent_dir(&self.target, self.durability)?;
            return Ok(());
        }

        let leaf = validate_target_name("AtomicDir::commit_replace", &self.target)?.to_owned();
        let parent = effective_parent(&self.target).to_path_buf();
        let backup = next_staging_path(&parent, &leaf, "old");

        replace_existing_via_backup(&self.staging, &self.target, &backup, |from, to| {
            run_platform_retry(|| fs::rename(from, to))
        })?;
        self.committed = true;
        let _ = crate::seal::remove_sealed_all(&backup);
        sync_parent_dir(&self.target, self.durability)?;
        Ok(())
    }
}

pub(crate) fn finish_noreplace_dir_rename(
    res: io::Result<()>,
    fallback: impl FnOnce() -> io::Result<()>,
) -> io::Result<()> {
    match res {
        Ok(()) => Ok(()),
        Err(err) if is_noreplace_unsupported_err(&err) => fallback(),
        Err(err) => Err(err),
    }
}

pub(crate) fn finish_dir_commit_new(
    staging: &Path,
    target: &Path,
    res: io::Result<()>,
) -> Result<()> {
    match res {
        Ok(()) => Ok(()),
        Err(err)
            if err.kind() == io::ErrorKind::AlreadyExists
                || fs::symlink_metadata(target).is_ok() =>
        {
            Err(OsError::DestinationExists {
                path: target.to_path_buf(),
            })
        }
        Err(err) => Err(OsError::io_pair(
            "AtomicDir::commit_new",
            staging,
            target,
            err,
        )),
    }
}

pub(crate) fn replace_existing_via_backup(
    staging: &Path,
    target: &Path,
    backup: &Path,
    mut rename_fn: impl FnMut(&Path, &Path) -> io::Result<()>,
) -> Result<()> {
    map_io_pair(
        rename_fn(target, backup),
        "AtomicDir::backup_existing",
        target,
        backup,
    )?;
    if let Err(err) = rename_fn(staging, target) {
        let _ = rename_fn(backup, target);
        return Err(OsError::io_pair(
            "AtomicDir::commit_replace",
            staging,
            target,
            err,
        ));
    }
    Ok(())
}

impl Drop for AtomicDir {
    fn drop(&mut self) {
        if !self.committed {
            let _ = crate::seal::remove_sealed_all(&self.staging);
        }
    }
}
