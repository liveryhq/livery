//! Four-tier copy-on-write (`CoW`), hardlink, and byte-copy materialisation with a
//! lock-free per-mount capability cache.
//!
//! [`clone_file`] and [`clone_tree`] walk four tiers from cheapest to universal:
//! 1. macOS APFS `clonefile` (single file and whole directory).
//! 2. Linux `ioctl(FICLONE)` (`btrfs`, `XFS`, `bcachefs`) and Windows ReFS
//!    `FSCTL_DUPLICATE_EXTENTS_TO_FILE` (queried dynamically for volume cluster size and
//!    staged via sibling `.part` files).
//! 3. Hardlink (`std::fs::hard_link`) to sealed read-only store blobs when permitted by
//!    [`CloneMode`].
//! 4. Staged buffered byte copy (or direct copy inside an already-private [`AtomicDir`]).

use std::fmt;
#[cfg(any(target_os = "linux", windows, test))]
use std::fs::File;
use std::fs::{self, OpenOptions};
use std::io::{self, Read, Write};
use std::path::{Component, Path, PathBuf};
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};

use crate::atomic::{AtomicDir, AtomicFile, Durability, effective_parent};
#[cfg(any(target_os = "linux", windows, test))]
use crate::atomic::{
    create_unique_staging, next_staging_path, publish_if_absent, unlink_retry, validate_target_name,
};
use crate::error::{OsError, Result, map_io, map_io_pair};
use crate::io::open_readonly_shared;

const CACHE_SLOTS: usize = 64;
const PROBE_WINDOW: usize = 4;
const COPY_BUF_LEN: usize = 64 * 1024;
#[cfg(windows)]
const REFS_MAX_CHUNK_BYTES: u64 = 1 << 30;

static GLOBAL_CLONE_CACHE: CloneCache = CloneCache::new();

/// Materialisation rung achieved by [`clone_file`] or [`clone_tree`], ordered from
/// cheapest (`Clone`) to most expensive (`Copy`).
#[derive(Copy, Clone, Debug, PartialEq, Eq, PartialOrd, Ord, Hash)]
pub enum MadeRung {
    /// Copy-on-write clone (`clonefile`, `FICLONE`, or ReFS duplicate extents).
    Clone,
    /// Hardlink sharing the source inode (`std::fs::hard_link`).
    Hardlink,
    /// Independent buffered byte copy.
    Copy,
}

impl MadeRung {
    /// Return the lowercase rung name (`"clone"`, `"hardlink"`, or `"copy"`).
    #[inline]
    pub const fn as_str(self) -> &'static str {
        match self {
            Self::Clone => "clone",
            Self::Hardlink => "hardlink",
            Self::Copy => "copy",
        }
    }
}

impl fmt::Display for MadeRung {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(self.as_str())
    }
}

/// Materialisation sharing and permission mode for [`clone_file`] and [`clone_tree`].
#[derive(Copy, Clone, Debug, Default, PartialEq, Eq, Hash)]
pub enum CloneMode {
    /// Immutable destination (`0o444` / `0o555` or source read-only): tries copy-on-write
    /// clone, then `hard_link`, then buffered byte copy.
    ReadOnly,
    /// Read-only executable destination (`0o555` on Unix, read-only on Windows): tries
    /// copy-on-write clone, permits `hard_link` strictly on Windows (where executable
    /// status does not mutate a shared POSIX inode), and falls back to buffered byte copy.
    ReadOnlyExecutable,
    /// Mutable destination: tries copy-on-write clone then buffered byte copy (never
    /// `hard_link`) and ensures owner-write permissions (`0o644` / `0o755` on Unix,
    /// cleared `FILE_ATTRIBUTE_READONLY` on Windows).
    #[default]
    Writable,
}

impl CloneMode {
    /// Return the canonical lowercase mode name (`"readonly"`, `"readonly_executable"`, or
    /// `"writable"`).
    #[inline]
    pub const fn as_str(self) -> &'static str {
        match self {
            Self::ReadOnly => "readonly",
            Self::ReadOnlyExecutable => "readonly_executable",
            Self::Writable => "writable",
        }
    }

    #[inline]
    pub(crate) const fn allows_hardlink_on(self, is_windows: bool) -> bool {
        match self {
            Self::ReadOnly => true,
            Self::ReadOnlyExecutable => is_windows,
            Self::Writable => false,
        }
    }

    #[inline]
    pub(crate) const fn allows_hardlink(self) -> bool {
        self.allows_hardlink_on(cfg!(windows))
    }

    #[inline]
    pub(crate) const fn is_writable(self) -> bool {
        matches!(self, Self::Writable)
    }
}

impl fmt::Display for CloneMode {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(self.as_str())
    }
}

#[inline]
const fn splitmix64(mut x: u64) -> u64 {
    x = x.wrapping_add(0x9e37_79b9_7f4a_7c15);
    x = (x ^ (x >> 30)).wrapping_mul(0xbf58_476d_1ce4_e5b9);
    x = (x ^ (x >> 27)).wrapping_mul(0x94d0_49bb_1331_11eb);
    x ^ (x >> 31)
}

/// Lock-free fixed-size cache recording mount device IDs that do not support CoW cloning.
#[derive(Debug)]
pub(crate) struct CloneCache {
    zero_unsupported: AtomicBool,
    slots: [AtomicU64; CACHE_SLOTS],
}

impl CloneCache {
    pub(crate) const fn new() -> Self {
        Self {
            zero_unsupported: AtomicBool::new(false),
            slots: [const { AtomicU64::new(0) }; CACHE_SLOTS],
        }
    }

    #[inline]
    pub(crate) fn is_unsupported(&self, dev_id: u64) -> bool {
        let base = (splitmix64(dev_id) as usize) & (CACHE_SLOTS - 1);
        self.is_unsupported_at(dev_id, base)
    }

    pub(crate) fn is_unsupported_at(&self, dev_id: u64, base_slot: usize) -> bool {
        if dev_id == 0 {
            return self.zero_unsupported.load(Ordering::Relaxed);
        }
        let base = base_slot & (CACHE_SLOTS - 1);
        let mut step = 0usize;
        while step < PROBE_WINDOW {
            let idx = (base + step) & (CACHE_SLOTS - 1);
            let cur = self.slots[idx].load(Ordering::Relaxed);
            if cur == dev_id {
                return true;
            }
            if cur == 0 {
                return false;
            }
            step += 1;
        }
        false
    }

    #[inline]
    pub(crate) fn mark_unsupported(&self, dev_id: u64) {
        let base = (splitmix64(dev_id) as usize) & (CACHE_SLOTS - 1);
        self.mark_unsupported_at(dev_id, base);
    }

    pub(crate) fn mark_unsupported_at(&self, dev_id: u64, base_slot: usize) {
        if dev_id == 0 {
            self.zero_unsupported.store(true, Ordering::Relaxed);
            return;
        }
        let base = base_slot & (CACHE_SLOTS - 1);
        let mut step = 0usize;
        while step < PROBE_WINDOW {
            let idx = (base + step) & (CACHE_SLOTS - 1);
            match self.slots[idx].compare_exchange(0, dev_id, Ordering::Relaxed, Ordering::Relaxed)
            {
                Ok(_) => return,
                Err(observed) if observed == dev_id => return,
                Err(_) => step += 1,
            }
        }
        self.slots[base].store(dev_id, Ordering::Relaxed);
    }
}

impl Default for CloneCache {
    fn default() -> Self {
        Self::new()
    }
}

#[cfg(any(windows, test))]
#[inline]
pub(crate) const fn align_up_cluster(len: u64, cluster_size: u64) -> u64 {
    let cluster = if cluster_size == 0 || !cluster_size.is_power_of_two() {
        4096
    } else {
        cluster_size
    };
    let mask = cluster - 1;
    let max_i64 = i64::MAX as u64;
    let aligned = match len.checked_add(mask) {
        Some(v) => v & !mask,
        None => max_i64 & !mask,
    };
    if aligned > max_i64 {
        max_i64 & !mask
    } else {
        aligned
    }
}

#[cfg(any(windows, test))]
pub(crate) fn duplicate_extents_chunks(
    src_len: u64,
    cluster_size: u64,
    max_chunk: u64,
    mut set_len: impl FnMut(u64) -> io::Result<()>,
    mut ioctl_chunk: impl FnMut(i64, i64) -> io::Result<()>,
) -> io::Result<()> {
    if src_len == 0 {
        return ioctl_chunk(0, 0);
    }
    let aligned_total = align_up_cluster(src_len, cluster_size);
    set_len(aligned_total)?;
    let chunk_align = align_up_cluster(max_chunk, cluster_size);
    let mut offset = 0u64;
    while offset < aligned_total {
        let rem = aligned_total - offset;
        let span = if rem > chunk_align { chunk_align } else { rem };
        ioctl_chunk(offset as i64, span as i64)?;
        offset += span;
    }
    if aligned_total != src_len {
        set_len(src_len)?;
    }
    Ok(())
}

/// Classify POSIX `errno` values that indicate filesystem-wide lack of CoW support.
///
/// Note that on macOS `clonefile(2)`, `EINVAL` means invalid path/flag arguments (such as
/// cloning a directory into itself) rather than an unsupported volume, so `EINVAL` is
/// treated as unsupported strictly on Linux `ioctl(FICLONE)`.
#[cfg(any(unix, test))]
pub(crate) fn is_posix_cow_unsupported_errno(raw: Option<i32>) -> bool {
    match raw {
        #[cfg(target_os = "macos")]
        Some(code) => {
            code == libc::ENOTSUP
                || code == libc::EOPNOTSUPP
                || code == libc::ENOSYS
                || code == libc::EXDEV
        }
        #[cfg(all(unix, not(target_os = "macos")))]
        Some(code) => {
            code == libc::ENOTSUP
                || code == libc::EOPNOTSUPP
                || code == libc::ENOSYS
                || code == libc::EINVAL
                || code == libc::EXDEV
        }
        #[cfg(not(unix))]
        Some(code) => matches!(code, 18 | 38 | 45 | 95),
        None => false,
    }
}

#[cfg(any(windows, test))]
pub(crate) const fn is_windows_cow_unsupported_code(raw: Option<i32>) -> bool {
    matches!(raw, Some(1 | 17 | 50 | 87))
}

/// Materialise `src` at `dst` using the cheapest rung permitted by `mode`.
///
/// Follows `src` if `src` is a symlink so all three rungs (`Clone`, `Hardlink`, `Copy`)
/// produce the target regular file consistently. Refuses with
/// [`OsError::DestinationExists`] if `dst` already exists, and returns the [`MadeRung`]
/// achieved.
pub fn clone_file(
    src: impl AsRef<Path>,
    dst: impl AsRef<Path>,
    mode: CloneMode,
) -> Result<MadeRung> {
    clone_file_with_cache(src.as_ref(), dst.as_ref(), mode, true, &GLOBAL_CLONE_CACHE)
}

pub(crate) fn clone_file_with_cache(
    src: &Path,
    dst: &Path,
    mode: CloneMode,
    try_clone: bool,
    cache: &CloneCache,
) -> Result<MadeRung> {
    if fs::symlink_metadata(dst).is_ok() {
        return Err(OsError::DestinationExists {
            path: dst.to_path_buf(),
        });
    }

    let lmeta = map_io(fs::symlink_metadata(src), "clone_file::lstat", src)?;
    let resolved_buf;
    let (effective_src, src_meta) = if lmeta.file_type().is_symlink() {
        resolved_buf = map_io(fs::canonicalize(src), "clone_file::canonicalize", src)?;
        let target_meta = map_io(
            fs::metadata(&resolved_buf),
            "clone_file::stat",
            &resolved_buf,
        )?;
        (resolved_buf.as_path(), target_meta)
    } else {
        (src, lmeta)
    };

    let dst_parent = effective_parent(dst);
    map_io(
        fs::create_dir_all(dst_parent),
        "clone_file::mkdir",
        dst_parent,
    )?;

    let (src_dev, same_dev) = probe_same_device(&src_meta, dst_parent);

    if try_clone
        && same_dev
        && !src_dev.is_some_and(|d| cache.is_unsupported(d))
        && try_platform_clone_file(effective_src, dst, &src_meta, mode, src_dev, cache)?
    {
        return Ok(MadeRung::Clone);
    }

    if mode.allows_hardlink() && same_dev && try_hardlink_rung(effective_src, dst)? {
        return Ok(MadeRung::Hardlink);
    }

    copy_file_staged(effective_src, dst, &src_meta, mode)?;
    Ok(MadeRung::Copy)
}

pub(crate) fn apply_cloned_file_permissions(
    path: &Path,
    src_meta: &fs::Metadata,
    mode: CloneMode,
    already_preserved: bool,
) -> Result<()> {
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        let raw_mode = src_meta.permissions().mode() & 0o7777;
        let desired = match mode {
            CloneMode::ReadOnly => raw_mode,
            CloneMode::ReadOnlyExecutable => (raw_mode & !0o222) | 0o555,
            CloneMode::Writable => raw_mode | 0o200,
        };
        if !already_preserved || desired != raw_mode {
            map_io(
                fs::set_permissions(path, fs::Permissions::from_mode(desired)),
                "clone_file::chmod",
                path,
            )?;
        }
    }
    #[cfg(windows)]
    {
        let _ = already_preserved;
        let mut perms = src_meta.permissions();
        if mode.is_writable() {
            if perms.readonly() {
                #[allow(clippy::permissions_set_readonly_false)]
                perms.set_readonly(false);
                map_io(fs::set_permissions(path, perms), "clone_file::chmod", path)?;
            }
        } else if perms.readonly() {
            map_io(fs::set_permissions(path, perms), "clone_file::chmod", path)?;
        }
    }
    Ok(())
}

#[cfg(unix)]
fn probe_same_device(src_meta: &fs::Metadata, dst_parent: &Path) -> (Option<u64>, bool) {
    use std::os::unix::fs::MetadataExt;
    let s_dev = src_meta.dev();
    let d_dev = fs::metadata(dst_parent).map(|m| m.dev()).unwrap_or(s_dev);
    (Some(s_dev), s_dev == d_dev)
}

#[cfg(windows)]
fn probe_same_device(_src_meta: &fs::Metadata, _dst_parent: &Path) -> (Option<u64>, bool) {
    (None, true)
}

pub(crate) fn finish_cow_attempt(
    res: io::Result<()>,
    dst: &Path,
    dev_id: Option<u64>,
    is_unsupported: fn(Option<i32>) -> bool,
    cache: &CloneCache,
) -> Result<bool> {
    match res {
        Ok(()) => Ok(true),
        Err(err) if err.kind() == io::ErrorKind::AlreadyExists => Err(OsError::DestinationExists {
            path: dst.to_path_buf(),
        }),
        Err(err) => {
            if is_unsupported(err.raw_os_error())
                && let Some(d) = dev_id
            {
                cache.mark_unsupported(d);
            }
            Ok(false)
        }
    }
}

#[cfg(any(unix, test))]
pub(crate) fn check_zero_syscall(rc: i32, last_err: io::Error) -> io::Result<()> {
    if rc == 0 { Ok(()) } else { Err(last_err) }
}

#[cfg(target_os = "macos")]
fn try_platform_clone_file(
    src: &Path,
    dst: &Path,
    src_meta: &fs::Metadata,
    mode: CloneMode,
    src_dev: Option<u64>,
    cache: &CloneCache,
) -> Result<bool> {
    let cloned = finish_cow_attempt(
        sys_clonefile_macos(src, dst),
        dst,
        src_dev,
        is_posix_cow_unsupported_errno,
        cache,
    )?;
    if cloned {
        apply_cloned_file_permissions(dst, src_meta, mode, true)?;
    }
    Ok(cloned)
}

#[cfg(any(unix, test))]
pub(crate) fn bytes_to_cstring(bytes: &[u8]) -> io::Result<std::ffi::CString> {
    match std::ffi::CString::new(bytes) {
        Ok(c) => Ok(c),
        Err(_) => Err(io::Error::new(io::ErrorKind::InvalidInput, "interior NUL")),
    }
}

#[cfg(target_os = "macos")]
fn sys_clonefile_macos(src: &Path, dst: &Path) -> io::Result<()> {
    use std::os::unix::ffi::OsStrExt;

    let src_c = bytes_to_cstring(src.as_os_str().as_bytes())?;
    let dst_c = bytes_to_cstring(dst.as_os_str().as_bytes())?;

    // SAFETY: `src_c` and `dst_c` are valid NUL-terminated C strings that outlive the
    // `clonefile` syscall, and `flags = 0` requests default CoW behavior.
    #[expect(unsafe_code)]
    let rc = unsafe { libc::clonefile(src_c.as_ptr(), dst_c.as_ptr(), 0) };
    check_zero_syscall(rc, io::Error::last_os_error())
}

#[cfg(any(target_os = "linux", windows, test))]
fn open_cow_staging_file(candidate: &Path) -> io::Result<File> {
    OpenOptions::new()
        .read(true)
        .write(true)
        .create_new(true)
        .open(candidate)
}

#[cfg(any(target_os = "linux", windows, test))]
pub(crate) fn stage_and_publish_cow_file(
    dst: &Path,
    src_meta: &fs::Metadata,
    mode: CloneMode,
    dev_id: Option<u64>,
    is_unsupported: fn(Option<i32>) -> bool,
    cache: &CloneCache,
    clone_into_staging: impl FnOnce(&Path, File) -> io::Result<()>,
) -> Result<bool> {
    let leaf = validate_target_name("clone_file::cow", dst)?;
    let parent = effective_parent(dst);
    let (staging, dst_file) = create_unique_staging(
        "clone_file::cow_stage",
        || next_staging_path(parent, leaf, "cow.part"),
        open_cow_staging_file,
    )?;
    let clone_res = clone_into_staging(&staging, dst_file);
    let cleaned = cleanup_created_cow_dst(clone_res, &staging, None);
    let cloned = finish_cow_attempt(cleaned, dst, dev_id, is_unsupported, cache)?;
    if !cloned {
        return Ok(false);
    }
    if let Err(err) = apply_cloned_file_permissions(&staging, src_meta, mode, false) {
        let _ = unlink_retry(&staging);
        return Err(err);
    }
    let published = publish_if_absent(&staging, dst);
    let _ = unlink_retry(&staging);
    ensure_copy_created(published?, dst)?;
    Ok(true)
}

#[cfg(target_os = "linux")]
fn try_platform_clone_file(
    src: &Path,
    dst: &Path,
    src_meta: &fs::Metadata,
    mode: CloneMode,
    src_dev: Option<u64>,
    cache: &CloneCache,
) -> Result<bool> {
    let src_file = open_readonly_shared(src)?;
    stage_and_publish_cow_file(
        dst,
        src_meta,
        mode,
        src_dev,
        is_posix_cow_unsupported_errno,
        cache,
        |_staging, dst_file| sys_ficlone_linux(&src_file, &dst_file),
    )
}

#[cfg(target_os = "linux")]
fn sys_ficlone_linux(src: &File, dst: &File) -> io::Result<()> {
    use std::os::fd::AsRawFd;
    // SAFETY: `dst` and `src` are valid open file descriptors and `FICLONE` expects the
    // source descriptor as a `c_int` value argument.
    #[expect(unsafe_code)]
    let rc = unsafe { libc::ioctl(dst.as_raw_fd(), libc::FICLONE, src.as_raw_fd()) };
    check_zero_syscall(rc, io::Error::last_os_error())
}

#[cfg(any(target_os = "linux", windows, test))]
pub(crate) fn cleanup_created_cow_dst(
    res: io::Result<()>,
    dst: &Path,
    perms: Option<fs::Permissions>,
) -> io::Result<()> {
    match res {
        Ok(()) => {
            if let Some(p) = perms {
                let _ = fs::set_permissions(dst, p);
            }
            Ok(())
        }
        Err(err) => {
            let _ = unlink_retry(dst);
            Err(err)
        }
    }
}

#[cfg(windows)]
fn volume_serial_of_handle(file: &File) -> Option<u64> {
    use std::os::windows::io::AsRawHandle;
    use std::ptr;
    use windows_sys::Win32::Storage::FileSystem::GetVolumeInformationByHandleW;

    let mut serial = 0u32;
    // SAFETY: `file.as_raw_handle()` is a valid open handle, `&raw mut serial` points to
    // initialized stack storage, and all optional string buffers are null with length `0`.
    #[expect(unsafe_code)]
    let ok = unsafe {
        GetVolumeInformationByHandleW(
            file.as_raw_handle(),
            ptr::null_mut(),
            0,
            &raw mut serial,
            ptr::null_mut(),
            ptr::null_mut(),
            ptr::null_mut(),
            0,
        )
    };
    (ok != 0).then(|| u64::from(serial))
}

#[cfg(any(windows, test))]
pub(crate) const fn cluster_size_from_win32(
    root_ok: i32,
    space_ok: i32,
    sectors_per_cluster: u32,
    bytes_per_sector: u32,
) -> u64 {
    if root_ok == 0 || space_ok == 0 {
        return 4096;
    }
    let cluster = (sectors_per_cluster as u64).saturating_mul(bytes_per_sector as u64);
    if cluster == 0 || !cluster.is_power_of_two() {
        4096
    } else {
        cluster
    }
}

#[cfg(windows)]
pub(crate) fn query_volume_cluster_size(path: &Path) -> u64 {
    use windows_sys::Win32::Storage::FileSystem::{GetDiskFreeSpaceW, GetVolumePathNameW};

    let wide = crate::atomic::encode_win32_verbatim_path(path).unwrap_or_else(|_| vec![0]);
    let mut root_buf = vec![0u16; wide.len() + 16];
    // SAFETY: `wide` is NUL-terminated UTF-16 and `root_buf` is writable UTF-16 storage
    // of length `root_buf.len()`.
    #[expect(unsafe_code)]
    let root_ok =
        unsafe { GetVolumePathNameW(wide.as_ptr(), root_buf.as_mut_ptr(), root_buf.len() as u32) };
    let mut sectors_per_cluster = 0u32;
    let mut bytes_per_sector = 0u32;
    let mut free_clusters = 0u32;
    let mut total_clusters = 0u32;
    let space_ok = if root_ok != 0 {
        // SAFETY: `root_buf` was populated with a NUL-terminated volume root path when
        // `root_ok != 0`, and all four output `u32` pointers reference initialized stack storage.
        #[expect(unsafe_code)]
        unsafe {
            GetDiskFreeSpaceW(
                root_buf.as_ptr(),
                &raw mut sectors_per_cluster,
                &raw mut bytes_per_sector,
                &raw mut free_clusters,
                &raw mut total_clusters,
            )
        }
    } else {
        0
    };
    cluster_size_from_win32(root_ok, space_ok, sectors_per_cluster, bytes_per_sector)
}

#[cfg(windows)]
fn try_platform_clone_file(
    src: &Path,
    dst: &Path,
    src_meta: &fs::Metadata,
    mode: CloneMode,
    _src_dev: Option<u64>,
    cache: &CloneCache,
) -> Result<bool> {
    use std::os::windows::io::AsRawHandle;
    use std::ptr;
    use windows_sys::Win32::System::IO::DeviceIoControl;
    use windows_sys::Win32::System::Ioctl::{
        DUPLICATE_EXTENTS_DATA, FSCTL_DUPLICATE_EXTENTS_TO_FILE,
    };

    let src_file = open_readonly_shared(src)?;
    let vol = volume_serial_of_handle(&src_file);
    if vol.is_some_and(|v| cache.is_unsupported(v)) {
        return Ok(false);
    }

    let cluster_size = query_volume_cluster_size(src);
    let src_handle = src_file.as_raw_handle();
    stage_and_publish_cow_file(
        dst,
        src_meta,
        mode,
        vol,
        is_windows_cow_unsupported_code,
        cache,
        |_staging, dst_file| {
            let dst_handle = dst_file.as_raw_handle();
            duplicate_extents_chunks(
                src_meta.len(),
                cluster_size,
                REFS_MAX_CHUNK_BYTES,
                |len| dst_file.set_len(len),
                |off, count| {
                    let req = DUPLICATE_EXTENTS_DATA {
                        FileHandle: src_handle,
                        SourceFileOffset: off,
                        TargetFileOffset: off,
                        ByteCount: count,
                    };
                    let mut returned = 0u32;
                    // SAFETY: `dst_handle` and `src_handle` remain open for the call, `req` and
                    // `returned` are valid stack structs with exact byte sizes, and no output
                    // buffer or `OVERLAPPED` structure is used.
                    #[expect(unsafe_code)]
                    let ok = unsafe {
                        DeviceIoControl(
                            dst_handle,
                            FSCTL_DUPLICATE_EXTENTS_TO_FILE,
                            (&raw const req).cast(),
                            size_of::<DUPLICATE_EXTENTS_DATA>() as u32,
                            ptr::null_mut(),
                            0,
                            &raw mut returned,
                            ptr::null_mut(),
                        )
                    };
                    crate::qos::check_win_bool(ok, io::Error::last_os_error())
                },
            )
        },
    )
}

pub(crate) fn try_hardlink_rung(src: &Path, dst: &Path) -> Result<bool> {
    finish_hardlink_result(dst, fs::hard_link(src, dst))
}

pub(crate) fn finish_hardlink_result(dst: &Path, res: io::Result<()>) -> Result<bool> {
    match res {
        Ok(()) => Ok(true),
        Err(err) if err.kind() == io::ErrorKind::AlreadyExists => Err(OsError::DestinationExists {
            path: dst.to_path_buf(),
        }),
        Err(_) => Ok(false),
    }
}

fn copy_file_bytes_into(src: &Path, mut writer: impl Write, dst_label: &Path) -> Result<()> {
    let mut reader = open_readonly_shared(src)?;
    let mut buf = [0u8; COPY_BUF_LEN];
    loop {
        let n = map_io(reader.read(&mut buf), "clone_file::read", src)?;
        if n == 0 {
            break;
        }
        map_io(writer.write_all(&buf[..n]), "clone_file::write", dst_label)?;
    }
    Ok(())
}

fn copy_file_staged(
    src: &Path,
    dst: &Path,
    src_meta: &fs::Metadata,
    mode: CloneMode,
) -> Result<()> {
    let mut staged = AtomicFile::new(dst, Durability::Os)?;
    let staging_path = staged.staging_path().to_path_buf();
    copy_file_bytes_into(src, &mut staged, &staging_path)?;
    apply_cloned_file_permissions(&staging_path, src_meta, mode, false)?;
    let created = staged.commit_if_absent()?;
    ensure_copy_created(created, dst)
}

pub(crate) struct PrivateDirClone<'a> {
    pub(crate) mode: CloneMode,
    pub(crate) try_clone: bool,
    pub(crate) src_dev: Option<u64>,
    pub(crate) same_dev: bool,
    pub(crate) cache: &'a CloneCache,
}

/// Fast-path file materialisation inside an already-private [`AtomicDir`].
pub(crate) fn materialise_file_in_private_dir(
    src: &Path,
    dst: &Path,
    src_meta: &fs::Metadata,
    ctx: &PrivateDirClone<'_>,
) -> Result<MadeRung> {
    if ctx.try_clone
        && ctx.same_dev
        && !ctx.src_dev.is_some_and(|d| ctx.cache.is_unsupported(d))
        && try_platform_clone_file(src, dst, src_meta, ctx.mode, ctx.src_dev, ctx.cache)?
    {
        return Ok(MadeRung::Clone);
    }

    if ctx.mode.allows_hardlink() && ctx.same_dev && try_hardlink_rung(src, dst)? {
        return Ok(MadeRung::Hardlink);
    }

    // Inside an already-private `AtomicDir`, use `create(true).truncate(true)` rather than
    // `create_new(true)` because macOS ExFAT/FAT32/SMB VFS drivers synthesize AppleDouble
    // `._<name>` sidecars when `<name>` is written/chmodded before `readdir` visits `._<name>`.
    let out = map_io(
        OpenOptions::new()
            .write(true)
            .create(true)
            .truncate(true)
            .open(dst),
        "clone_tree::create_file",
        dst,
    )?;
    copy_file_bytes_into(src, out, dst)?;
    apply_cloned_file_permissions(dst, src_meta, ctx.mode, false)?;
    Ok(MadeRung::Copy)
}

pub(crate) fn ensure_copy_created(created: bool, dst: &Path) -> Result<()> {
    if created {
        Ok(())
    } else {
        Err(OsError::DestinationExists {
            path: dst.to_path_buf(),
        })
    }
}

/// Resolve `dst` against its deepest existing ancestor without creating directories on
/// disk, so we can detect `dst` inside `src` before `create_dir_all` mutates `src`.
pub(crate) fn resolve_nonexistent_path(path: &Path) -> Result<PathBuf> {
    resolve_nonexistent_path_with(path, std::env::current_dir, |p| fs::canonicalize(p))
}

pub(crate) fn resolve_nonexistent_path_with(
    path: &Path,
    current_dir_fn: impl FnOnce() -> io::Result<PathBuf>,
    canonicalize_fn: impl Fn(&Path) -> io::Result<PathBuf>,
) -> Result<PathBuf> {
    let abs = if path.is_absolute() {
        path.to_path_buf()
    } else {
        map_io(current_dir_fn(), "clone_tree::current_dir", path)?.join(path)
    };
    let mut normalized = PathBuf::new();
    for comp in abs.components() {
        match comp {
            Component::ParentDir => {
                let _ = normalized.pop();
            }
            other => normalized.push(other.as_os_str()),
        }
    }

    let mut tail: Vec<std::ffi::OsString> = Vec::new();
    let mut cursor = normalized.as_path();
    loop {
        if let Ok(canon) = canonicalize_fn(cursor) {
            let mut out = canon;
            for part in tail.iter().rev() {
                out.push(part);
            }
            return Ok(out);
        }
        let Some(name) = cursor.file_name() else {
            return Ok(normalized);
        };
        tail.push(name.to_os_string());
        cursor = effective_parent(cursor);
    }
}

fn ensure_dst_not_inside_src(src: &Path, dst: &Path) -> Result<()> {
    let src_canon = map_io(fs::canonicalize(src), "clone_tree::canonicalize_src", src)?;
    let dst_resolved = resolve_nonexistent_path(dst)?;
    if dst_resolved.starts_with(&src_canon) {
        return Err(OsError::InvalidPath {
            op: "clone_tree",
            path: dst.to_path_buf(),
            reason: "destination path lies inside source directory",
        });
    }
    Ok(())
}

fn apply_tree_dir_permissions(
    dir_path: &Path,
    src_perms: &fs::Permissions,
    ensure_writable: bool,
) -> Result<()> {
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        let raw_mode = src_perms.mode() & 0o7777;
        let desired = if ensure_writable {
            raw_mode | 0o700
        } else {
            raw_mode
        };
        map_io(
            fs::set_permissions(dir_path, fs::Permissions::from_mode(desired)),
            "clone_tree::chmod_dir",
            dir_path,
        )?;
    }
    #[cfg(windows)]
    {
        let mut perms = src_perms.clone();
        if ensure_writable {
            if perms.readonly() {
                #[allow(clippy::permissions_set_readonly_false)]
                perms.set_readonly(false);
                map_io(
                    fs::set_permissions(dir_path, perms),
                    "clone_tree::chmod_dir",
                    dir_path,
                )?;
            }
        } else if perms.readonly() {
            map_io(
                fs::set_permissions(dir_path, perms),
                "clone_tree::chmod_dir",
                dir_path,
            )?;
        }
    }
    Ok(())
}

#[cfg(target_os = "macos")]
fn apply_cloned_tree_mode(root: &Path, mode: CloneMode) -> Result<()> {
    use std::os::unix::fs::PermissionsExt;
    if mode == CloneMode::ReadOnly {
        return Ok(());
    }
    let mut stack = vec![root.to_path_buf()];
    while let Some(dir) = stack.pop() {
        if mode.is_writable() {
            let dir_meta = map_io(fs::symlink_metadata(&dir), "clone_tree::lstat", &dir)?;
            let dir_mode = dir_meta.permissions().mode() & 0o7777;
            if (dir_mode & 0o700) != 0o700 {
                map_io(
                    fs::set_permissions(&dir, fs::Permissions::from_mode(dir_mode | 0o700)),
                    "clone_tree::unseal_dir",
                    &dir,
                )?;
            }
        }
        let iter = map_io(fs::read_dir(&dir), "clone_tree::read_dir", &dir)?;
        for entry_res in iter {
            let entry = map_io(entry_res, "clone_tree::entry", &dir)?;
            let child = entry.path();
            let meta = map_io(
                fs::symlink_metadata(&child),
                "clone_tree::child_lstat",
                &child,
            )?;
            let ft = meta.file_type();
            if ft.is_symlink() {
                continue;
            }
            if ft.is_dir() {
                stack.push(child);
            } else {
                apply_cloned_file_permissions(&child, &meta, mode, true)?;
            }
        }
    }
    Ok(())
}

/// Materialise a file or whole directory tree `src` at `dst` using the cheapest rung
/// permitted by `mode`.
///
/// Refuses with [`OsError::InvalidPath`] if `dst` lies inside `src` and
/// [`OsError::DestinationExists`] if `dst` already exists. Returns the highest-cost
/// [`MadeRung`] used across the tree.
pub fn clone_tree(
    src: impl AsRef<Path>,
    dst: impl AsRef<Path>,
    mode: CloneMode,
) -> Result<MadeRung> {
    clone_tree_with_cache(src.as_ref(), dst.as_ref(), mode, true, &GLOBAL_CLONE_CACHE)
}

pub(crate) fn clone_tree_with_cache(
    src: &Path,
    dst: &Path,
    mode: CloneMode,
    try_clone: bool,
    cache: &CloneCache,
) -> Result<MadeRung> {
    if fs::symlink_metadata(dst).is_ok() {
        return Err(OsError::DestinationExists {
            path: dst.to_path_buf(),
        });
    }

    let src_meta = map_io(fs::symlink_metadata(src), "clone_tree::lstat", src)?;
    if !src_meta.is_dir() {
        return clone_file_with_cache(src, dst, mode, try_clone, cache);
    }

    ensure_dst_not_inside_src(src, dst)?;

    let dst_parent = effective_parent(dst);
    map_io(
        fs::create_dir_all(dst_parent),
        "clone_tree::mkdir",
        dst_parent,
    )?;

    let ensure_writable = mode.is_writable();
    let (src_dev, same_dev) = probe_same_device(&src_meta, dst_parent);

    #[cfg(target_os = "macos")]
    {
        if try_clone
            && same_dev
            && !src_dev.is_some_and(|d| cache.is_unsupported(d))
            && finish_cow_attempt(
                sys_clonefile_macos(src, dst),
                dst,
                src_dev,
                is_posix_cow_unsupported_errno,
                cache,
            )?
        {
            apply_cloned_tree_mode(dst, mode)?;
            return Ok(MadeRung::Clone);
        }
    }

    let staged = AtomicDir::new(dst, Durability::Os)?;
    let mut dirs_to_mode: Vec<(PathBuf, fs::Permissions)> =
        vec![(staged.staging_path().to_path_buf(), src_meta.permissions())];
    let mut stack: Vec<(PathBuf, PathBuf)> =
        vec![(src.to_path_buf(), staged.staging_path().to_path_buf())];
    let mut worst: Option<MadeRung> = None;

    let walk_ctx = PrivateDirClone {
        mode,
        try_clone,
        src_dev,
        same_dev,
        cache,
    };

    while let Some((src_dir, dst_dir)) = stack.pop() {
        let iter = map_io(fs::read_dir(&src_dir), "clone_tree::read_dir", &src_dir)?;
        for entry_res in iter {
            let entry = map_io(entry_res, "clone_tree::entry", &src_dir)?;
            let src_child = entry.path();
            let dst_child = dst_dir.join(entry.file_name());
            let child_meta = map_io(
                fs::symlink_metadata(&src_child),
                "clone_tree::child_lstat",
                &src_child,
            )?;
            let ft = child_meta.file_type();
            if ft.is_symlink() {
                replicate_symlink(&src_child, &dst_child, &ft)?;
            } else if ft.is_dir() {
                map_io(
                    fs::create_dir(&dst_child),
                    "clone_tree::mkdir_child",
                    &dst_child,
                )?;
                dirs_to_mode.push((dst_child.clone(), child_meta.permissions()));
                stack.push((src_child, dst_child));
            } else {
                let rung = materialise_file_in_private_dir(
                    &src_child,
                    &dst_child,
                    &child_meta,
                    &walk_ctx,
                )?;
                worst = Some(match worst {
                    Some(prev) if prev >= rung => prev,
                    _ => rung,
                });
            }
        }
    }

    for (dir_path, perms) in dirs_to_mode.iter().rev() {
        apply_tree_dir_permissions(dir_path, perms, ensure_writable)?;
    }

    staged.commit_new()?;
    Ok(worst.unwrap_or(MadeRung::Copy))
}

#[cfg(unix)]
fn replicate_symlink(src_link: &Path, dst_link: &Path, _ft: &fs::FileType) -> Result<()> {
    let target = map_io(fs::read_link(src_link), "read_link", src_link)?;
    map_io_pair(
        std::os::unix::fs::symlink(&target, dst_link),
        "symlink",
        src_link,
        dst_link,
    )
}

#[cfg(windows)]
fn replicate_symlink(src_link: &Path, dst_link: &Path, ft: &fs::FileType) -> Result<()> {
    use std::os::windows::fs::{FileTypeExt, symlink_dir, symlink_file};
    let target = map_io(fs::read_link(src_link), "read_link", src_link)?;
    let res = if ft.is_symlink_dir() {
        symlink_dir(&target, dst_link)
    } else {
        symlink_file(&target, dst_link)
    };
    map_io_pair(res, "symlink", src_link, dst_link)
}
