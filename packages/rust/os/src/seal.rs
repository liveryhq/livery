//! Sealed read-only files and directories plus permission-restoring teardown.
//!
//! [`seal_readonly`] seals regular files to `0o444` (or `0o555` when executable) and
//! directories bottom-up to `0o555` on POSIX, and sets `FILE_ATTRIBUTE_READONLY` on
//! Windows, never following symlinks.
//!
//! [`remove_sealed_all`] tears down a sealed file, symlink, or directory tree cleanly
//! across macOS, Linux, and Windows by restoring owner-write permissions on directories
//! top-down before unlinking children. On POSIX, child files are unlinked directly once
//! their parent directory is writable so hardlinked store blobs retain their sealed
//! `0o444` / `0o555` inode permissions; on Windows, surviving hardlinks (`nNumberOfLinks > 1`)
//! have `FILE_ATTRIBUTE_READONLY` restored via a shared attribute handle after unlinking.

use std::fs;
use std::io;
use std::path::{Path, PathBuf};

use crate::atomic::{run_platform_retry, unlink_retry};
use crate::error::{OsError, Result, map_io};

/// Compute the sealed POSIX file mode (`0o555` if any execute bit is set, else `0o444`).
#[cfg(any(unix, test))]
#[inline]
pub(crate) const fn sealed_posix_file_mode(current_mode: u32) -> u32 {
    if (current_mode & 0o111) != 0 {
        0o555
    } else {
        0o444
    }
}

/// Compute the writable POSIX directory mode preserving existing permission bits while
/// ensuring owner `rwx` (`0o700`).
#[cfg(any(unix, test))]
#[inline]
pub(crate) const fn unsealed_posix_dir_mode(current_mode: u32) -> u32 {
    (current_mode & 0o7777) | 0o700
}

/// Recursively seal `path` read-only without following symlinks.
///
/// What is sealed already is left alone, so its change time stays as it was.
///
/// Regular files become `0o444` (or `0o555` if executable) on POSIX and read-only on
/// Windows. Directories are sealed bottom-up (children before parents) to `0o555` on
/// POSIX and read-only on Windows. Symlinks are skipped untouched.
pub fn seal_readonly(path: impl AsRef<Path>) -> Result<()> {
    let root = path.as_ref();
    let meta = map_io(fs::symlink_metadata(root), "seal_readonly", root)?;
    let ft = meta.file_type();
    if ft.is_symlink() {
        return Ok(());
    }
    if !ft.is_dir() {
        return seal_file(root, &meta);
    }

    let mut stack = vec![root.to_path_buf()];
    let mut dirs_preorder = Vec::new();

    while let Some(dir) = stack.pop() {
        let iter = map_io(fs::read_dir(&dir), "seal_readonly::read_dir", &dir)?;
        dirs_preorder.push(dir.clone());
        for entry_res in iter {
            let entry = map_io(entry_res, "seal_readonly::read_dir_entry", &dir)?;
            let child = entry.path();
            let child_meta = map_io(fs::symlink_metadata(&child), "seal_readonly::lstat", &child)?;
            let child_ft = child_meta.file_type();
            if child_ft.is_symlink() {
                continue;
            }
            if child_ft.is_dir() {
                stack.push(child);
            } else {
                seal_file(&child, &child_meta)?;
            }
        }
    }

    for dir in dirs_preorder.iter().rev() {
        seal_dir(dir)?;
    }
    Ok(())
}

#[cfg(unix)]
fn seal_file(path: &Path, meta: &fs::Metadata) -> Result<()> {
    use std::os::unix::fs::PermissionsExt;
    let current = meta.permissions().mode();
    let mode = sealed_posix_file_mode(current);
    if current & 0o7777 == mode {
        return Ok(());
    }
    map_io(
        fs::set_permissions(path, fs::Permissions::from_mode(mode)),
        "seal_file",
        path,
    )
}

#[cfg(windows)]
fn seal_file(path: &Path, meta: &fs::Metadata) -> Result<()> {
    let mut perms = meta.permissions();
    if !perms.readonly() {
        perms.set_readonly(true);
        map_io(fs::set_permissions(path, perms), "seal_file", path)?;
    }
    Ok(())
}

#[cfg(unix)]
fn seal_dir(path: &Path) -> Result<()> {
    use std::os::unix::fs::PermissionsExt;
    let meta = map_io(fs::symlink_metadata(path), "seal_dir::lstat", path)?;
    if meta.permissions().mode() & 0o7777 == 0o555 {
        return Ok(());
    }
    map_io(
        fs::set_permissions(path, fs::Permissions::from_mode(0o555)),
        "seal_dir",
        path,
    )
}

#[cfg(windows)]
fn seal_dir(path: &Path) -> Result<()> {
    let meta = map_io(fs::symlink_metadata(path), "seal_dir::lstat", path)?;
    let mut perms = meta.permissions();
    if !perms.readonly() {
        perms.set_readonly(true);
        map_io(fs::set_permissions(path, perms), "seal_dir", path)?;
    }
    Ok(())
}

pub(crate) enum TeardownFrame {
    Enter(PathBuf, fs::Metadata),
    Leave(PathBuf),
}

/// Remove a file, symlink, or directory tree created or sealed by [`seal_readonly`].
///
/// Missing paths return `Ok(())`. Directories have owner `rwx` permissions restored
/// top-down before their entries are unlinked and are removed bottom-up without
/// recursion. Symlinks (including dangling symlinks and Windows directory symlinks) are
/// removed without following them.
pub fn remove_sealed_all(path: impl AsRef<Path>) -> Result<()> {
    let root = path.as_ref();
    let Some(meta) =
        classify_optional_lstat(fs::symlink_metadata(root), "remove_sealed_all", root)?
    else {
        return Ok(());
    };

    let ft = meta.file_type();
    if ft.is_symlink() {
        return remove_symlink(root, &ft);
    }
    if !ft.is_dir() {
        return remove_regular_file(root, &meta);
    }

    let mut stack = vec![TeardownFrame::Enter(root.to_path_buf(), meta)];
    while let Some(frame) = stack.pop() {
        match frame {
            TeardownFrame::Enter(dir, dir_meta) => {
                unseal_dir(&dir, &dir_meta)?;
                let iter = map_io(fs::read_dir(&dir), "remove_sealed_all::read_dir", &dir)?;
                stack.push(TeardownFrame::Leave(dir.clone()));
                for entry_res in iter {
                    let entry = map_io(entry_res, "remove_sealed_all::entry", &dir)?;
                    let child = entry.path();
                    let lstat_res = fs::symlink_metadata(&child);
                    process_teardown_child(child, lstat_res, &mut stack)?;
                }
            }
            TeardownFrame::Leave(dir) => {
                finish_rmdir_result(&dir, run_platform_retry(|| fs::remove_dir(&dir)))?;
            }
        }
    }
    Ok(())
}

pub(crate) fn classify_optional_lstat(
    res: io::Result<fs::Metadata>,
    op: &'static str,
    path: &Path,
) -> Result<Option<fs::Metadata>> {
    match res {
        Ok(meta) => Ok(Some(meta)),
        Err(err) if err.kind() == io::ErrorKind::NotFound => Ok(None),
        Err(err) => Err(OsError::io(op, path, err)),
    }
}

pub(crate) fn process_teardown_child(
    child: PathBuf,
    lstat_res: io::Result<fs::Metadata>,
    stack: &mut Vec<TeardownFrame>,
) -> Result<()> {
    let Some(child_meta) = classify_optional_lstat(lstat_res, "remove_sealed_all::lstat", &child)?
    else {
        return Ok(());
    };
    let child_ft = child_meta.file_type();
    if child_ft.is_symlink() {
        remove_symlink(&child, &child_ft)
    } else if child_ft.is_dir() {
        stack.push(TeardownFrame::Enter(child, child_meta));
        Ok(())
    } else {
        remove_regular_file(&child, &child_meta)
    }
}

pub(crate) fn finish_rmdir_result(path: &Path, res: io::Result<()>) -> Result<()> {
    match res {
        Ok(()) => Ok(()),
        Err(err) if err.kind() == io::ErrorKind::NotFound => Ok(()),
        Err(err) => Err(OsError::io("remove_dir", path, err)),
    }
}

#[cfg(unix)]
fn unseal_dir(path: &Path, meta: &fs::Metadata) -> Result<()> {
    use std::os::unix::fs::PermissionsExt;
    let cur = meta.permissions().mode();
    if (cur & 0o700) != 0o700 {
        let target = unsealed_posix_dir_mode(cur);
        return map_io(
            fs::set_permissions(path, fs::Permissions::from_mode(target)),
            "unseal_dir",
            path,
        );
    }
    Ok(())
}

#[cfg(windows)]
#[allow(clippy::permissions_set_readonly_false)]
fn unseal_dir(path: &Path, meta: &fs::Metadata) -> Result<()> {
    let mut perms = meta.permissions();
    if perms.readonly() {
        perms.set_readonly(false);
        return map_io(fs::set_permissions(path, perms), "unseal_dir", path);
    }
    Ok(())
}

#[cfg(unix)]
fn remove_regular_file(path: &Path, _meta: &fs::Metadata) -> Result<()> {
    let _ = unlink_retry(path)?;
    Ok(())
}

#[cfg(windows)]
pub(crate) fn open_shared_link_guard(path: &Path) -> Option<fs::File> {
    use std::mem::MaybeUninit;
    use std::os::windows::fs::OpenOptionsExt;
    use std::os::windows::io::AsRawHandle;
    use windows_sys::Win32::Storage::FileSystem::{
        BY_HANDLE_FILE_INFORMATION, FILE_READ_ATTRIBUTES, FILE_SHARE_DELETE, FILE_SHARE_READ,
        FILE_SHARE_WRITE, FILE_WRITE_ATTRIBUTES, GetFileInformationByHandle,
    };

    let file = fs::OpenOptions::new()
        .access_mode(FILE_READ_ATTRIBUTES | FILE_WRITE_ATTRIBUTES)
        .share_mode(FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE)
        .open(path)
        .ok()?;
    let mut info = MaybeUninit::<BY_HANDLE_FILE_INFORMATION>::zeroed();
    // SAFETY: `file.as_raw_handle()` is a valid open handle and `info` points to
    // writable `BY_HANDLE_FILE_INFORMATION` stack storage.
    #[expect(unsafe_code)]
    let ok = unsafe { GetFileInformationByHandle(file.as_raw_handle(), info.as_mut_ptr()) };
    // SAFETY: `info` was zero-initialized above and populated when `ok != 0`.
    #[expect(unsafe_code)]
    let links = unsafe { info.assume_init() }.nNumberOfLinks;
    (ok != 0 && links > 1).then_some(file)
}

#[cfg(windows)]
#[allow(clippy::permissions_set_readonly_false)]
fn remove_regular_file(path: &Path, meta: &fs::Metadata) -> Result<()> {
    let mut perms = meta.permissions();
    if !perms.readonly() {
        let _ = unlink_retry(path)?;
        return Ok(());
    }
    let shared_guard = open_shared_link_guard(path);
    perms.set_readonly(false);
    map_io(fs::set_permissions(path, perms), "unseal_file", path)?;
    let unlink_res = unlink_retry(path);
    if let Some(file) = shared_guard {
        let mut ro = meta.permissions();
        ro.set_readonly(true);
        let _ = file.set_permissions(ro);
    }
    let _ = unlink_res?;
    Ok(())
}

#[cfg(unix)]
fn remove_symlink(path: &Path, _ft: &fs::FileType) -> Result<()> {
    let _ = unlink_retry(path)?;
    Ok(())
}

#[cfg(windows)]
fn remove_symlink(path: &Path, ft: &fs::FileType) -> Result<()> {
    use std::os::windows::fs::FileTypeExt;
    if ft.is_symlink_dir() {
        finish_rmdir_result(path, run_platform_retry(|| fs::remove_dir(path)))
    } else {
        let _ = unlink_retry(path)?;
        Ok(())
    }
}
