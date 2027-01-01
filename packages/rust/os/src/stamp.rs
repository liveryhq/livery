//! Tell whether a file changed since it was last looked at, without reading it.

use std::fs;
use std::io;
use std::path::Path;
use std::time::{SystemTime, UNIX_EPOCH};

use crate::error::{OsError, Result};

/// What a file system says about a regular file that differs once the file was replaced or
/// written.
///
/// Two stamps of one path are equal while the file is the same. Length and modification
/// time alone do not show that: two writes of equal length can fall into one clock tick, and
/// any program can set the modification time. The stamp therefore also has the identity of
/// the file, which a replacement by rename changes, and the time of the last change as the
/// system records it.
///
/// # Examples
///
/// ```
/// use livery_os::{Durability, FileStamp, atomic_write};
///
/// let path = std::env::temp_dir().join(format!("livery-os-stamp-{}", std::process::id()));
/// atomic_write(&path, b"one", Durability::Os).unwrap();
/// let before = FileStamp::of(&path).unwrap();
/// assert_eq!(FileStamp::of(&path).unwrap(), before);
///
/// atomic_write(&path, b"two", Durability::Os).unwrap();
/// assert_ne!(FileStamp::of(&path).unwrap(), before);
/// # std::fs::remove_file(&path).unwrap();
/// ```
#[derive(Copy, Clone, Debug, PartialEq, Eq, Hash)]
pub struct FileStamp {
    len: u64,
    modified_ns: i128,
    changed: i128,
    id: u64,
}

impl FileStamp {
    /// Return the stamp of the regular file at `path`, or `None` when there is none.
    ///
    /// # Errors
    ///
    /// Returns an error when the system refuses to describe the file.
    pub fn of(path: impl AsRef<Path>) -> Result<Option<Self>> {
        let path = path.as_ref();
        match stamp_of(path) {
            Ok(stamp) => Ok(stamp),
            Err(err) if err.kind() == io::ErrorKind::NotFound => Ok(None),
            Err(err) => Err(OsError::io("FileStamp::of", path, err)),
        }
    }

    /// Length of the file in bytes.
    #[must_use]
    pub const fn len(&self) -> u64 {
        self.len
    }

    /// Whether the file has no bytes.
    #[must_use]
    pub const fn is_empty(&self) -> bool {
        self.len == 0
    }
}

fn modified_ns(meta: &fs::Metadata) -> i128 {
    meta.modified()
        .ok()
        .and_then(|t: SystemTime| t.duration_since(UNIX_EPOCH).ok())
        .map_or(0, |d| d.as_nanos() as i128)
}

#[cfg(unix)]
fn stamp_of(path: &Path) -> io::Result<Option<FileStamp>> {
    use std::os::unix::fs::MetadataExt;

    let meta = fs::metadata(path)?;
    Ok(meta.is_file().then(|| FileStamp {
        len: meta.len(),
        modified_ns: modified_ns(&meta),
        changed: i128::from(meta.ctime()) * 1_000_000_000 + i128::from(meta.ctime_nsec()),
        id: meta.ino(),
    }))
}

#[cfg(windows)]
fn stamp_of(path: &Path) -> io::Result<Option<FileStamp>> {
    use std::mem::MaybeUninit;
    use std::os::windows::fs::OpenOptionsExt;
    use std::os::windows::io::AsRawHandle;
    use windows_sys::Win32::Storage::FileSystem::{
        BY_HANDLE_FILE_INFORMATION, FILE_BASIC_INFO, FILE_READ_ATTRIBUTES, FILE_SHARE_DELETE,
        FILE_SHARE_READ, FILE_SHARE_WRITE, FileBasicInfo, GetFileInformationByHandle,
        GetFileInformationByHandleEx,
    };

    let file = match fs::OpenOptions::new()
        .access_mode(FILE_READ_ATTRIBUTES)
        .share_mode(FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE)
        .open(path)
    {
        Ok(file) => file,
        // A directory cannot be opened this way.
        Err(_) if path.is_dir() => return Ok(None),
        Err(err) => return Err(err),
    };
    let meta = file.metadata()?;
    if !meta.is_file() {
        return Ok(None);
    }
    let mut by_handle = MaybeUninit::<BY_HANDLE_FILE_INFORMATION>::zeroed();
    // SAFETY: the handle is open for the lifetime of `file`, and `by_handle` is writable
    // storage of the type that the call fills.
    #[expect(unsafe_code)]
    let identified =
        unsafe { GetFileInformationByHandle(file.as_raw_handle(), by_handle.as_mut_ptr()) };
    if identified == 0 {
        return Err(io::Error::last_os_error());
    }
    // SAFETY: the call succeeded, so it filled `by_handle`.
    #[expect(unsafe_code)]
    let by_handle = unsafe { by_handle.assume_init() };
    let mut basic = FILE_BASIC_INFO {
        CreationTime: 0,
        LastAccessTime: 0,
        LastWriteTime: 0,
        ChangeTime: 0,
        FileAttributes: 0,
    };
    // SAFETY: the handle is open for the lifetime of `file`, `basic` is writable storage of
    // the type that `FileBasicInfo` fills, and the size passed is the size of that type.
    #[expect(unsafe_code)]
    let described = unsafe {
        GetFileInformationByHandleEx(
            file.as_raw_handle(),
            FileBasicInfo,
            (&raw mut basic).cast(),
            size_of::<FILE_BASIC_INFO>() as u32,
        )
    };
    if described == 0 {
        return Err(io::Error::last_os_error());
    }
    Ok(Some(FileStamp {
        len: meta.len(),
        modified_ns: modified_ns(&meta),
        changed: i128::from(basic.ChangeTime),
        id: (u64::from(by_handle.nFileIndexHigh) << 32) | u64::from(by_handle.nFileIndexLow),
    }))
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::{Durability, atomic_write, remove_sealed_all};

    #[test]
    fn a_replacement_with_the_same_length_and_time_has_another_stamp() {
        let dir = std::env::temp_dir().join(format!("livery-os-stamp-t-{}", std::process::id()));
        let _ = remove_sealed_all(&dir);
        fs::create_dir_all(&dir).unwrap();
        assert_eq!(FileStamp::of(dir.join("absent")).unwrap(), None);
        assert_eq!(FileStamp::of(&dir).unwrap(), None);

        let path = dir.join("f");
        let time = UNIX_EPOCH + std::time::Duration::from_secs(1_000_000);
        let write = |bytes: &[u8]| {
            atomic_write(&path, bytes, Durability::Os).unwrap();
            let file = fs::File::options().write(true).open(&path).unwrap();
            file.set_modified(time).unwrap();
        };
        write(b"one");
        let first = FileStamp::of(&path).unwrap().unwrap();
        assert_eq!(FileStamp::of(&path).unwrap(), Some(first));
        assert_eq!((first.len(), first.is_empty()), (3, false));
        write(b"two");
        assert_ne!(FileStamp::of(&path).unwrap(), Some(first));
        remove_sealed_all(&dir).unwrap();
    }
}
