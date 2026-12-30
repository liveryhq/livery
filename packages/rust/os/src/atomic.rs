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

/// Default retry attempt count for transient Windows sharing and antivirus locks.
pub const DEFAULT_RETRY_ATTEMPTS: u32 = 60;

/// Default initial retry backoff delay in microseconds (`2 ms`).
pub const DEFAULT_RETRY_BASE_US: u64 = 2_000;

/// Default maximum retry backoff delay in microseconds (`50 ms`).
pub const DEFAULT_RETRY_MAX_US: u64 = 50_000;

static STAGING_SEQ: AtomicU64 = AtomicU64::new(1);

/// Storage durability level applied before atomic publication.
#[derive(Copy, Clone, Debug, Default, PartialEq, Eq, Hash)]
pub enum Durability {
    /// OS page-cache visibility only; skips file and parent-directory `fsync`.
    #[default]
    Os,
    /// Flushes file data and metadata to stable media (`F_FULLFSYNC` on macOS with
    /// `fsync` fallback, `sync_all` elsewhere) and syncs the parent directory on Unix.
    Full,
}

/// Compute one `1.5x` exponential backoff step from `cur` clamped to `max_us`.
#[inline]
pub const fn next_retry_delay_us(cur: u64, max_us: u64) -> u64 {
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
pub const fn retry_delay_us(attempt: u32, base_us: u64, max_us: u64) -> u64 {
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

/// Return `true` when a raw Windows OS error code represents a transient sharing or
/// antivirus/indexer lock (`ERROR_ACCESS_DENIED = 5`, `ERROR_SHARING_VIOLATION = 32`,
/// `ERROR_LOCK_VIOLATION = 33`).
#[inline]
pub const fn is_windows_transient_lock_code(raw_os_error: i32) -> bool {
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

pub(crate) fn finish_fullfsync_rc(rc: i32, file: &File) -> io::Result<()> {
    if rc == 0 { Ok(()) } else { file.sync_all() }
}

#[cfg(target_os = "macos")]
fn sys_full_sync(file: &File) -> io::Result<()> {
    use std::os::fd::AsRawFd;
    // SAFETY: `file.as_raw_fd()` is a valid open file descriptor for the lifetime of
    // `file`, and `F_FULLFSYNC` takes no pointer argument (`0`).
    #[expect(unsafe_code)]
    let rc = unsafe { libc::fcntl(file.as_raw_fd(), libc::F_FULLFSYNC, 0) };
    finish_fullfsync_rc(rc, file)
}

#[cfg(not(target_os = "macos"))]
fn sys_full_sync(file: &File) -> io::Result<()> {
    finish_fullfsync_rc(-1, file)
}

pub(crate) fn sync_parent_dir(target: &Path, durability: Durability) -> Result<()> {
    if durability == Durability::Os {
        return Ok(());
    }
    sys_sync_parent_dir(target)
}

#[cfg(unix)]
fn sys_sync_parent_dir(target: &Path) -> Result<()> {
    let parent = effective_parent(target);
    let dir = map_io(File::open(parent), "open_parent_dir", parent)?;
    map_io(dir.sync_all(), "sync_parent_dir", parent)
}

#[cfg(windows)]
fn sys_sync_parent_dir(_target: &Path) -> Result<()> {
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

pub(crate) fn next_staging_path(parent: &Path, leaf: &str, suffix: &str) -> PathBuf {
    let pid = std::process::id();
    let seq = STAGING_SEQ.fetch_add(1, Ordering::Relaxed);
    parent.join(format!(".{leaf}.{pid}.{seq:x}.{suffix}"))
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
/// Uses `rename` on Unix and `MoveFileExW(..., MOVEFILE_REPLACE_EXISTING)` with
/// bounded exponential retry backoff against transient sharing locks on Windows.
pub fn replace_atomic(src: impl AsRef<Path>, dst: impl AsRef<Path>) -> Result<()> {
    let src = src.as_ref();
    let dst = dst.as_ref();
    map_io_pair(sys_replace_atomic(src, dst), "replace_atomic", src, dst)
}

#[cfg(unix)]
fn sys_replace_atomic(src: &Path, dst: &Path) -> io::Result<()> {
    fs::rename(src, dst)
}

#[cfg(windows)]
pub(crate) fn encode_wide_nul(path: &Path) -> io::Result<Vec<u16>> {
    use std::os::windows::ffi::OsStrExt;
    let mut wide: Vec<u16> = Vec::with_capacity(path.as_os_str().len() + 1);
    for unit in path.as_os_str().encode_wide() {
        if unit == 0 {
            return Err(io::Error::new(
                io::ErrorKind::InvalidInput,
                "path contains interior NUL character",
            ));
        }
        wide.push(unit);
    }
    wide.push(0);
    Ok(wide)
}

#[cfg(windows)]
fn sys_replace_atomic(src: &Path, dst: &Path) -> io::Result<()> {
    use windows_sys::Win32::Storage::FileSystem::{MOVEFILE_REPLACE_EXISTING, MoveFileExW};

    let src_w = encode_wide_nul(src)?;
    let dst_w = encode_wide_nul(dst)?;
    run_platform_retry(|| {
        // SAFETY: `src_w` and `dst_w` are valid NUL-terminated UTF-16 buffers that outlive
        // the `MoveFileExW` call.
        #[expect(unsafe_code)]
        let ok = unsafe { MoveFileExW(src_w.as_ptr(), dst_w.as_ptr(), MOVEFILE_REPLACE_EXISTING) };
        if ok != 0 {
            Ok(())
        } else {
            Err(io::Error::last_os_error())
        }
    })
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

/// Write `bytes` to a same-filesystem sibling `.part` file, flush according to
/// `durability`, and atomically replace `path`.
pub fn atomic_write(path: impl AsRef<Path>, bytes: &[u8], durability: Durability) -> Result<()> {
    let mut staged = AtomicFile::new(path, durability)?;
    let staging_path = staged.staging_path().to_path_buf();
    map_io(staged.write_all(bytes), "atomic_write", &staging_path)?;
    staged.commit()
}

/// Write `bytes` to `path` atomically only when `path` does not already exist.
///
/// Uses `hard_link` from a synced sibling `.part` file so an existing `path` is never
/// overwritten. Returns `Ok(true)` if `path` was created and `Ok(false)` if `path`
/// already existed.
pub fn atomic_write_if_absent(
    path: impl AsRef<Path>,
    bytes: &[u8],
    durability: Durability,
) -> Result<bool> {
    let target = path.as_ref();
    if target.is_file() {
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
    durability: Durability,
    committed: bool,
}

impl AtomicFile {
    /// Create a new exclusively opened sibling `.part` staging file in `target`'s parent
    /// directory (creating missing parent directories first).
    pub fn new(target: impl AsRef<Path>, durability: Durability) -> Result<Self> {
        let target = target.as_ref().to_path_buf();
        let leaf = validate_target_name("AtomicFile::new", &target)?.to_owned();
        let parent = effective_parent(&target).to_path_buf();
        map_io(fs::create_dir_all(&parent), "create_dir_all", &parent)?;

        let staged_res = create_unique_staging(
            "AtomicFile::new",
            || next_staging_path(&parent, &leaf, "part"),
            |candidate| {
                OpenOptions::new()
                    .write(true)
                    .create_new(true)
                    .open(candidate)
            },
        );
        let (staging, file) = staged_res?;

        Ok(Self {
            target,
            staging,
            file: Some(file),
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
        if let Some(ref file) = self.file {
            sync_file(file, self.durability)?;
        }
        self.file = None;
        replace_atomic(&self.staging, &self.target)?;
        self.committed = true;
        sync_parent_dir(&self.target, self.durability)?;
        Ok(())
    }

    /// Flush, close, and publish via `hard_link` only if [`target_path`](Self::target_path)
    /// does not already exist.
    ///
    /// Returns `Ok(true)` if published or `Ok(false)` if the destination already existed.
    pub fn commit_if_absent(mut self) -> Result<bool> {
        if let Some(ref file) = self.file {
            sync_file(file, self.durability)?;
        }
        self.file = None;
        let res = publish_hardlink_if_absent(&self.staging, &self.target);
        let _ = unlink_retry(&self.staging);
        self.committed = true;
        let created = res?;
        if created {
            sync_parent_dir(&self.target, self.durability)?;
        }
        Ok(created)
    }
}

pub(crate) fn publish_hardlink_if_absent(staging: &Path, target: &Path) -> Result<bool> {
    if target.is_file() {
        return Ok(false);
    }
    match fs::hard_link(staging, target) {
        Ok(()) => Ok(true),
        Err(err) if is_already_exists_link_err(&err, target) => Ok(false),
        Err(err) => Err(OsError::io_pair("hard_link", staging, target, err)),
    }
}

pub(crate) fn is_already_exists_link_err(err: &io::Error, target: &Path) -> bool {
    err.kind() == io::ErrorKind::AlreadyExists
        || (err.kind() == io::ErrorKind::PermissionDenied && target.is_file())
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
        let rename_res = run_platform_retry(|| fs::rename(&self.staging, &self.target));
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
        let _ = remove_path_best_effort(&backup);
        sync_parent_dir(&self.target, self.durability)?;
        Ok(())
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

fn remove_path_best_effort(path: &Path) -> io::Result<()> {
    let meta = fs::symlink_metadata(path)?;
    if meta.is_dir() {
        fs::remove_dir_all(path)
    } else {
        fs::remove_file(path)
    }
}

impl Drop for AtomicDir {
    fn drop(&mut self) {
        if !self.committed {
            let _ = remove_path_best_effort(&self.staging);
        }
    }
}
