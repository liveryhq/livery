//! Four-tier copy-on-write (`CoW`), hardlink, and byte-copy materialisation with a
//! lock-free per-mount capability cache.
//!
//! [`clone_file`] and [`clone_tree`] walk four tiers from cheapest to universal:
//! 1. macOS APFS `clonefile` (single file and whole directory).
//! 2. Linux `ioctl(FICLONE)` (`btrfs`, `XFS`, `bcachefs`) and Windows ReFS
//!    `FSCTL_DUPLICATE_EXTENTS_TO_FILE`.
//! 3. Hardlink (`std::fs::hard_link`) to sealed read-only store blobs when permitted by
//!    [`CloneOptions::allow_hardlink`].
//! 4. Staged buffered byte copy.
//!
//! Unsupported CoW filesystems (`ENOTSUP`, `EOPNOTSUPP`, `EINVAL`, `ENOSYS`, `EXDEV`,
//! Windows `ERROR_INVALID_FUNCTION` / `ERROR_NOT_SUPPORTED`) are cached per mount device
//! ID in [`CloneCache`] so unsupported volumes probe once rather than failing a syscall
//! per file.

use std::fmt;
use std::fs;
#[cfg(any(target_os = "linux", windows))]
use std::fs::{File, OpenOptions};
use std::io::{self, Read, Write};
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};

use crate::atomic::{AtomicDir, AtomicFile, Durability, effective_parent};
use crate::error::{OsError, Result, map_io, map_io_pair};
use crate::io::open_readonly_shared;

const CACHE_SLOTS: usize = 64;
const PROBE_WINDOW: usize = 4;
const COPY_BUF_LEN: usize = 64 * 1024;
/// Maximum byte span passed in a single ReFS `FSCTL_DUPLICATE_EXTENTS_TO_FILE` request (`1 GiB`).
pub const REFS_MAX_CHUNK_BYTES: u64 = 1 << 30;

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

/// Allowed materialisation rungs for [`clone_file`] and [`clone_tree`].
#[derive(Copy, Clone, Debug, PartialEq, Eq, Hash)]
pub struct CloneOptions {
    /// Permit Tier 1/2 copy-on-write cloning.
    pub allow_clone: bool,
    /// Permit Tier 3 hardlinking (must be `false` when the destination will be mutated).
    pub allow_hardlink: bool,
    /// Permit Tier 4 buffered byte copying.
    pub allow_copy: bool,
}

impl CloneOptions {
    /// Rung policy for immutable/sealed destinations (`Clone`, `Hardlink`, `Copy`).
    pub const READONLY: Self = Self {
        allow_clone: true,
        allow_hardlink: true,
        allow_copy: true,
    };

    /// Rung policy for mutable destinations (`Clone`, `Copy`; skips `Hardlink`).
    pub const WRITABLE: Self = Self {
        allow_clone: true,
        allow_hardlink: false,
        allow_copy: true,
    };

    /// Select [`Self::WRITABLE`] when `writable` is `true` and [`Self::READONLY`] otherwise.
    #[inline]
    pub const fn for_writable(writable: bool) -> Self {
        if writable {
            Self::WRITABLE
        } else {
            Self::READONLY
        }
    }

    /// Return the cheapest rung enabled in this option set, or `None` if all are disabled.
    #[inline]
    pub const fn cheapest_enabled(self) -> Option<MadeRung> {
        if self.allow_clone {
            Some(MadeRung::Clone)
        } else if self.allow_hardlink {
            Some(MadeRung::Hardlink)
        } else if self.allow_copy {
            Some(MadeRung::Copy)
        } else {
            None
        }
    }
}

impl Default for CloneOptions {
    fn default() -> Self {
        Self::WRITABLE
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
pub struct CloneCache {
    zero_unsupported: AtomicBool,
    slots: [AtomicU64; CACHE_SLOTS],
}

impl CloneCache {
    /// Create an empty `const`-initializable CoW capability cache.
    pub const fn new() -> Self {
        Self {
            zero_unsupported: AtomicBool::new(false),
            slots: [const { AtomicU64::new(0) }; CACHE_SLOTS],
        }
    }

    /// Return `true` if `dev_id` was previously marked as not supporting CoW cloning.
    #[inline]
    pub fn is_unsupported(&self, dev_id: u64) -> bool {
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

    /// Record that mount `dev_id` does not support CoW cloning.
    #[inline]
    pub fn mark_unsupported(&self, dev_id: u64) {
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

/// Round `len` up to the next multiple of power-of-two `cluster_size` (saturating at
/// `i64::MAX as u64` for Win32 `LONGLONG` extent offsets).
#[inline]
pub const fn align_up_cluster(len: u64, cluster_size: u64) -> u64 {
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

#[cfg(any(unix, test))]
pub(crate) fn is_posix_cow_unsupported_errno(raw: Option<i32>) -> bool {
    match raw {
        #[cfg(unix)]
        Some(code) => {
            code == libc::ENOTSUP
                || code == libc::EOPNOTSUPP
                || code == libc::ENOSYS
                || code == libc::EINVAL
                || code == libc::EXDEV
        }
        #[cfg(not(unix))]
        Some(code) => matches!(code, 18 | 22 | 38 | 45 | 95),
        None => false,
    }
}

#[cfg(any(windows, test))]
pub(crate) const fn is_windows_cow_unsupported_code(raw: Option<i32>) -> bool {
    matches!(raw, Some(1 | 17 | 50 | 87))
}

/// Materialise `src` at `dst` using the cheapest allowed rung in `options`.
///
/// Refuses with [`OsError::DestinationExists`] if `dst` already exists, and returns the
/// [`MadeRung`] achieved (`Clone`, `Hardlink`, or `Copy`).
pub fn clone_file(
    src: impl AsRef<Path>,
    dst: impl AsRef<Path>,
    options: CloneOptions,
) -> Result<MadeRung> {
    clone_file_with_cache(src.as_ref(), dst.as_ref(), options, &GLOBAL_CLONE_CACHE)
}

/// Materialise `src` at `dst` using an explicit [`CloneCache`] instance.
pub fn clone_file_with_cache(
    src: &Path,
    dst: &Path,
    options: CloneOptions,
    cache: &CloneCache,
) -> Result<MadeRung> {
    if fs::symlink_metadata(dst).is_ok() {
        return Err(OsError::DestinationExists {
            path: dst.to_path_buf(),
        });
    }
    if options.cheapest_enabled().is_none() {
        return Err(OsError::NoAllowedRung {
            src: src.to_path_buf(),
            dst: dst.to_path_buf(),
        });
    }

    let src_meta = map_io(fs::metadata(src), "clone_file::stat", src)?;
    let dst_parent = effective_parent(dst);
    map_io(
        fs::create_dir_all(dst_parent),
        "clone_file::mkdir",
        dst_parent,
    )?;

    let (src_dev, same_dev) = probe_same_device(&src_meta, dst_parent);

    if options.allow_clone
        && same_dev
        && !src_dev.is_some_and(|d| cache.is_unsupported(d))
        && try_platform_clone_file(src, dst, &src_meta, src_dev, cache)?
    {
        return Ok(MadeRung::Clone);
    }

    if options.allow_hardlink && same_dev && try_hardlink_rung(src, dst)? {
        return Ok(MadeRung::Hardlink);
    }

    if options.allow_copy {
        copy_file_staged(src, dst, &src_meta)?;
        return Ok(MadeRung::Copy);
    }

    Err(OsError::NoAllowedRung {
        src: src.to_path_buf(),
        dst: dst.to_path_buf(),
    })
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
    _src_meta: &fs::Metadata,
    src_dev: Option<u64>,
    cache: &CloneCache,
) -> Result<bool> {
    finish_cow_attempt(
        sys_clonefile_macos(src, dst),
        dst,
        src_dev,
        is_posix_cow_unsupported_errno,
        cache,
    )
}

#[cfg(any(target_os = "macos", test))]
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

#[cfg(target_os = "linux")]
fn try_platform_clone_file(
    src: &Path,
    dst: &Path,
    src_meta: &fs::Metadata,
    src_dev: Option<u64>,
    cache: &CloneCache,
) -> Result<bool> {
    let src_file = open_readonly_shared(src)?;
    let cow_res = OpenOptions::new()
        .write(true)
        .create_new(true)
        .open(dst)
        .and_then(|dst_file| {
            let ioctl_res = sys_ficlone_linux(&src_file, &dst_file);
            drop(dst_file);
            cleanup_created_cow_dst(ioctl_res, dst, Some(src_meta.permissions()))
        });
    finish_cow_attempt(cow_res, dst, src_dev, is_posix_cow_unsupported_errno, cache)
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
            let _ = crate::atomic::unlink_retry(dst);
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

#[cfg(windows)]
fn try_platform_clone_file(
    src: &Path,
    dst: &Path,
    src_meta: &fs::Metadata,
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

    let src_handle = src_file.as_raw_handle();
    // ReFS supports 4 KiB and 64 KiB clusters; aligning up to 64 KiB satisfies both.
    let cow_res = OpenOptions::new()
        .read(true)
        .write(true)
        .create_new(true)
        .open(dst)
        .and_then(|dst_file| {
            let dst_handle = dst_file.as_raw_handle();
            let clone_res = duplicate_extents_chunks(
                src_meta.len(),
                64 * 1024,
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
                    // SAFETY: `dst_handle` and `src_handle` remain open for the call, `req`
                    // and `returned` are valid stack structs with exact byte sizes, and no
                    // output buffer or `OVERLAPPED` structure is used.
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
            );
            drop(dst_file);
            cleanup_created_cow_dst(clone_res, dst, None)
        });
    finish_cow_attempt(cow_res, dst, vol, is_windows_cow_unsupported_code, cache)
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

fn copy_file_staged(src: &Path, dst: &Path, src_meta: &fs::Metadata) -> Result<()> {
    let mut reader = open_readonly_shared(src)?;
    let mut staged = AtomicFile::new(dst, Durability::Os)?;
    let staging_path = staged.staging_path().to_path_buf();
    let mut buf = [0u8; COPY_BUF_LEN];
    loop {
        let n = map_io(reader.read(&mut buf), "clone_file::read", src)?;
        if n == 0 {
            break;
        }
        map_io(
            staged.write_all(&buf[..n]),
            "clone_file::write",
            &staging_path,
        )?;
    }
    #[cfg(unix)]
    {
        map_io(
            fs::set_permissions(&staging_path, src_meta.permissions()),
            "clone_file::chmod",
            &staging_path,
        )?;
    }
    #[cfg(not(unix))]
    let _ = src_meta;

    let created = staged.commit_if_absent()?;
    ensure_copy_created(created, dst)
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

/// Materialise a file or whole directory tree `src` at `dst` using the cheapest allowed
/// rung in `options`.
///
/// On macOS APFS with `options.allow_clone`, clones the entire directory tree in one
/// `clonefile` syscall. Otherwise builds the tree inside a sibling [`AtomicDir`],
/// preserving symlinks without following them and cloning each regular file through
/// [`clone_file`], then atomically publishes into `dst`. Returns the highest-cost
/// [`MadeRung`] used across the tree.
pub fn clone_tree(
    src: impl AsRef<Path>,
    dst: impl AsRef<Path>,
    options: CloneOptions,
) -> Result<MadeRung> {
    clone_tree_with_cache(src.as_ref(), dst.as_ref(), options, &GLOBAL_CLONE_CACHE)
}

/// Materialise `src` at `dst` using an explicit [`CloneCache`] instance.
pub fn clone_tree_with_cache(
    src: &Path,
    dst: &Path,
    options: CloneOptions,
    cache: &CloneCache,
) -> Result<MadeRung> {
    if fs::symlink_metadata(dst).is_ok() {
        return Err(OsError::DestinationExists {
            path: dst.to_path_buf(),
        });
    }
    let Some(empty_rung) = options.cheapest_enabled() else {
        return Err(OsError::NoAllowedRung {
            src: src.to_path_buf(),
            dst: dst.to_path_buf(),
        });
    };

    let src_meta = map_io(fs::symlink_metadata(src), "clone_tree::lstat", src)?;
    if !src_meta.is_dir() {
        return clone_file_with_cache(src, dst, options, cache);
    }

    let dst_parent = effective_parent(dst);
    map_io(
        fs::create_dir_all(dst_parent),
        "clone_tree::mkdir",
        dst_parent,
    )?;

    #[cfg(target_os = "macos")]
    {
        let (src_dev, same_dev) = probe_same_device(&src_meta, dst_parent);
        if options.allow_clone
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
            return Ok(MadeRung::Clone);
        }
    }

    let staged = AtomicDir::new(dst, Durability::Os)?;
    let mut stack: Vec<(PathBuf, PathBuf)> =
        vec![(src.to_path_buf(), staged.staging_path().to_path_buf())];
    let mut worst: Option<MadeRung> = None;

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
                stack.push((src_child, dst_child));
            } else {
                let rung = clone_file_with_cache(&src_child, &dst_child, options, cache)?;
                worst = Some(match worst {
                    Some(prev) if prev >= rung => prev,
                    _ => rung,
                });
            }
        }
    }

    staged.commit_new()?;
    Ok(worst.unwrap_or(empty_rung))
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
