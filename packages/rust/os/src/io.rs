//! Shared read-only file handles and lock-free random-offset reads.
//!
//! On Windows, [`open_readonly_shared`] sets
//! `FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE` so open pack or snapshot
//! readers never block concurrent atomic renames (`MoveFileExW`) or unlinks (`sweep`).
//! On both Unix (`pread`) and Windows (`OVERLAPPED` `ReadFile` via `FileExt::seek_read`),
//! [`read_at`] and [`read_exact_at`] take a shared `&File` reference and require no
//! user-space mutex.
//!
//! Note on Windows handle cursors: synchronous Windows handles still update their
//! internal file pointer after an `OVERLAPPED` read, so callers sharing a `&File` across
//! threads must perform all reads through [`read_at`] or [`read_exact_at`] rather than
//! mixing unpositioned `std::io::Read` calls.

use std::fs::{File, OpenOptions};
use std::io;
use std::path::Path;

use crate::atomic::run_platform_retry;
use crate::error::{OsError, Result, map_io};

/// Open `path` read-only with full concurrent read, write, and delete sharing.
///
/// On Windows, opens with `FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE` and
/// retries transient sharing or antivirus `PermissionDenied` errors with bounded
/// exponential backoff.
pub fn open_readonly_shared(path: impl AsRef<Path>) -> Result<File> {
    let path = path.as_ref();
    map_io(
        run_platform_retry(|| open_shared_once(path)),
        "open_readonly_shared",
        path,
    )
}

#[cfg(unix)]
fn open_shared_once(path: &Path) -> io::Result<File> {
    OpenOptions::new().read(true).open(path)
}

#[cfg(windows)]
fn open_shared_once(path: &Path) -> io::Result<File> {
    use std::os::windows::fs::OpenOptionsExt;
    use windows_sys::Win32::Storage::FileSystem::{
        FILE_SHARE_DELETE, FILE_SHARE_READ, FILE_SHARE_WRITE,
    };

    OpenOptions::new()
        .read(true)
        .share_mode(FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE)
        .open(path)
}

/// Read bytes from `file` starting at `offset` into `buf` without mutating caller state.
///
/// Returns the number of bytes read (`0` at or past EOF when `buf` is non-empty).
/// Automatically retries `ErrorKind::Interrupted`.
pub fn read_at(file: &File, offset: u64, buf: &mut [u8]) -> Result<usize> {
    if buf.is_empty() {
        return Ok(0);
    }
    map_io(
        retry_interrupted(|| sys_read_at(file, offset, buf)),
        "read_at",
        Path::new("<file>"),
    )
}

pub(crate) fn retry_interrupted<T>(mut op: impl FnMut() -> io::Result<T>) -> io::Result<T> {
    loop {
        match op() {
            Err(ref err) if err.kind() == io::ErrorKind::Interrupted => continue,
            other => return other,
        }
    }
}

#[cfg(unix)]
fn sys_read_at(file: &File, offset: u64, buf: &mut [u8]) -> io::Result<usize> {
    use std::os::unix::fs::FileExt;
    file.read_at(buf, offset)
}

#[cfg(windows)]
fn sys_read_at(file: &File, offset: u64, buf: &mut [u8]) -> io::Result<usize> {
    use std::os::windows::fs::FileExt;
    file.seek_read(buf, offset)
}

/// Fill `buf` completely by reading from `file` starting at `offset`.
///
/// Loops across short reads and returns [`OsError::ShortRead`] if EOF is reached before
/// `buf` is filled, or [`OsError::OffsetOverflow`] if `offset + buf.len()` overflows
/// `u64`.
pub fn read_exact_at(file: &File, offset: u64, buf: &mut [u8]) -> Result<()> {
    read_exact_at_with(offset, buf, |off, dst| read_at(file, off, dst))
}

pub(crate) fn read_exact_at_with(
    offset: u64,
    buf: &mut [u8],
    mut reader: impl FnMut(u64, &mut [u8]) -> Result<usize>,
) -> Result<()> {
    if !buf.is_empty() && offset.checked_add((buf.len() - 1) as u64).is_none() {
        return Err(OsError::OffsetOverflow {
            offset,
            len: buf.len(),
        });
    }
    let expected = buf.len();
    let mut filled = 0usize;
    while filled < expected {
        let cur_offset = offset + (filled as u64);
        let n = reader(cur_offset, &mut buf[filled..])?;
        if n == 0 {
            return Err(OsError::ShortRead {
                offset,
                expected,
                actual: filled,
            });
        }
        filled += n;
    }
    Ok(())
}
