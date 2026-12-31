"""The materialiser's rungs: how one object becomes one path.

Cheapest first: clone (copy-on-write), hardlink, link, copy. Each rung
is one function with the same shape, and the platform-specific ones
sit behind seams so a test forces every fallback without the
filesystem's cooperation. The reference rung is
[livery.strongroom.Store.path][]: a path into the tier itself, with
nothing created.

Which rung a view reaches on a platform is not conformance material;
the rules that decide eligibility are, and they live in `_views`.

`remove` and `remove_tree` are the rungs' inverse: they take a path a
rung made back off the disk whatever mode the rung left on it.
"""

from __future__ import annotations

import ctypes
import ctypes.util
import importlib
import os
import shutil
import stat
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any, Literal

Rung = Literal["reference", "clone", "hardlink", "link", "copy"]
"""The ladder, cheapest first."""

MadeRung = Literal["clone", "hardlink", "link", "copy"]
"""The rungs that create a path inside a view: every rung but reference."""

RUNGS: tuple[Rung, ...] = ("reference", "clone", "hardlink", "link", "copy")

# Linux: FICLONE is _IOW(0x94, 9, int), which is 0x40049409 on every
# architecture Python supports.
_FICLONE = 0x40049409

# Windows ReFS: FSCTL_DUPLICATE_EXTENTS_TO_FILE is
# CTL_CODE(FILE_DEVICE_FILE_SYSTEM=0x9, 209, METHOD_BUFFERED=0, FILE_WRITE_DATA=0x2)
# = 0x00098344. Chunked at 1 GiB (a multiple of 4 KiB and 64 KiB ReFS clusters).
_FSCTL_DUPLICATE_EXTENTS_TO_FILE = 0x00098344
_WINDOWS_CLONE_CHUNK = 1 << 30
_DEFAULT_REFS_CLUSTER = 4096


class _DuplicateExtentsData(ctypes.Structure):
    _fields_ = (
        ("FileHandle", ctypes.c_void_p),
        ("SourceFileOffset", ctypes.c_longlong),
        ("TargetFileOffset", ctypes.c_longlong),
        ("ByteCount", ctypes.c_longlong),
    )


class RungUnavailable(OSError):
    """The rung cannot produce this path here; try the next one."""

    code: str = "rung_unavailable"


_DARWIN_LIBC: ctypes.CDLL | None = None


def _darwin_libc() -> ctypes.CDLL:
    global _DARWIN_LIBC
    if _DARWIN_LIBC is None:
        lib_name = ctypes.util.find_library("c")
        if lib_name is None:
            raise RungUnavailable(0, "clonefile: libc not found")
        _DARWIN_LIBC = ctypes.CDLL(lib_name, use_errno=True)
    return _DARWIN_LIBC


def clone_darwin(source: Path, destination: Path) -> None:
    """APFS copy-on-write through libc's clonefile."""
    libc = _darwin_libc()
    result = libc.clonefile(
        os.fsencode(source), os.fsencode(destination), ctypes.c_int(0)
    )
    if result != 0:
        errno = ctypes.get_errno()
        raise RungUnavailable(errno, f"clonefile: {os.strerror(errno)}")


def clone_linux(source: Path, destination: Path) -> None:
    """Copy-on-write through the FICLONE ioctl: btrfs, XFS, bcachefs."""
    import fcntl

    # Looked up by name: the stubs define ioctl only off Windows, and
    # this function is never called there.
    ioctl: Callable[[int, int, int], int] = getattr(fcntl, "ioctl")  # noqa: B009
    with source.open("rb") as src, destination.open("wb") as dst:
        try:
            ioctl(dst.fileno(), _FICLONE, src.fileno())
        except OSError as error:
            dst.close()
            destination.unlink(missing_ok=True)
            raise RungUnavailable(error.errno, f"FICLONE: {error.strerror}") from None


_WINDOWS_KERNEL32: Any = None


def _windows_kernel32() -> Any:
    global _WINDOWS_KERNEL32
    if _WINDOWS_KERNEL32 is None:
        win_dll = getattr(ctypes, "WinDLL", None)
        if win_dll is None:
            raise RungUnavailable(0, f"no Win32 kernel32 on {sys.platform}")
        _WINDOWS_KERNEL32 = win_dll("kernel32", use_last_error=True)
    return _WINDOWS_KERNEL32


def _windows_get_osfhandle(fd: int) -> int:
    try:
        msvcrt_mod = importlib.import_module("msvcrt")
    except ImportError:
        raise RungUnavailable(0, f"no msvcrt on {sys.platform}") from None
    get_handle: Callable[[int], int] = msvcrt_mod.get_osfhandle
    return get_handle(fd)


def _windows_last_error() -> int:
    getter: Callable[[], int] | None = getattr(ctypes, "get_last_error", None)
    return getter() if getter is not None else 0


def _windows_cluster_size(kernel32: Any, path: Path) -> int:
    sectors_per_cluster = ctypes.c_ulong(0)
    bytes_per_sector = ctypes.c_ulong(0)
    free_clusters = ctypes.c_ulong(0)
    total_clusters = ctypes.c_ulong(0)
    ok = kernel32.GetDiskFreeSpaceW(
        ctypes.c_wchar_p(path.resolve().anchor),
        ctypes.byref(sectors_per_cluster),
        ctypes.byref(bytes_per_sector),
        ctypes.byref(free_clusters),
        ctypes.byref(total_clusters),
    )
    cluster = sectors_per_cluster.value * bytes_per_sector.value
    if not ok or cluster <= 0:
        return _DEFAULT_REFS_CLUSTER
    return cluster


def clone_windows(source: Path, destination: Path) -> None:
    """Copy-on-write on Windows ReFS / Dev Drive via FSCTL_DUPLICATE_EXTENTS_TO_FILE."""
    kernel32 = _windows_kernel32()
    cluster = _windows_cluster_size(kernel32, destination.parent)
    with source.open("rb") as src, destination.open("wb") as dst:
        try:
            src_handle = _windows_get_osfhandle(src.fileno())
            dst_handle = _windows_get_osfhandle(dst.fileno())
            size = os.fstat(src.fileno()).st_size
            aligned = ((size + cluster - 1) // cluster) * cluster
            if aligned:
                dst.truncate(aligned)
            offset = 0
            while True:
                chunk = min(_WINDOWS_CLONE_CHUNK, aligned - offset)
                req = _DuplicateExtentsData(
                    FileHandle=src_handle,
                    SourceFileOffset=offset,
                    TargetFileOffset=offset,
                    ByteCount=chunk,
                )
                returned = ctypes.c_ulong(0)
                ok = kernel32.DeviceIoControl(
                    ctypes.c_void_p(dst_handle),
                    ctypes.c_ulong(_FSCTL_DUPLICATE_EXTENTS_TO_FILE),
                    ctypes.byref(req),
                    ctypes.c_ulong(ctypes.sizeof(req)),
                    None,
                    ctypes.c_ulong(0),
                    ctypes.byref(returned),
                    None,
                )
                if not ok:
                    err = _windows_last_error()
                    raise RungUnavailable(
                        err,
                        f"FSCTL_DUPLICATE_EXTENTS_TO_FILE: winerror {err}",
                    )
                offset += chunk
                if offset >= aligned:
                    break
            if aligned != size:
                dst.truncate(size)
        except RungUnavailable:
            dst.close()
            destination.unlink(missing_ok=True)
            raise
        except OSError as error:
            dst.close()
            destination.unlink(missing_ok=True)
            raise RungUnavailable(
                error.errno or 0,
                f"FSCTL_DUPLICATE_EXTENTS_TO_FILE: {error.strerror}",
            ) from None


def clone_unavailable(source: Path, destination: Path) -> None:
    """No copy-on-write here: neither APFS, FICLONE, nor ReFS block cloning exists."""
    raise RungUnavailable(0, f"no clone rung on {sys.platform}")


CLONE: Callable[[Path, Path], None] = {
    "darwin": clone_darwin,
    "linux": clone_linux,
    "win32": clone_windows,
}.get(sys.platform, clone_unavailable)
"""This platform's clone, chosen once at import."""


def hardlink(source: Path, destination: Path) -> None:
    """A second name for the object's inode; the mode is shared."""
    try:
        os.link(source, destination)
    except OSError as error:
        raise RungUnavailable(error.errno, f"link: {error.strerror}") from None


def _symlink(target: str | Path, destination: Path, *, directory: bool = False) -> None:
    try:
        os.symlink(target, destination, target_is_directory=directory)
    except OSError as error:
        raise RungUnavailable(error.errno, f"symlink: {error.strerror}") from None


Symlink = Callable[..., None]
"""The shape of the symlink seam: target, destination, and `directory` by keyword."""

symlink: Symlink = _symlink
"""A symlink to the target, relative when given so; a junction's place on Windows.

A variable, not a function, so the conformance harness can stand a
refusing platform in its place and put it back.
"""


def copy(source: Path, destination: Path) -> None:
    """The last rung: bytes copied, always available."""
    shutil.copyfile(source, destination)


def _unlink(path: Path) -> None:
    # The Windows seam: unlinking a file whose read-only attribute is
    # set is refused there, and a view marks every clone, copy, and
    # hardlink read-only. Tests fake this function to force the retry.
    os.unlink(path)


def _rmtree(path: Path) -> None:
    # The same seam for a copied directory: one read-only file inside
    # refuses the whole removal on Windows.
    shutil.rmtree(path)


def _writable(path: Path) -> None:
    # Adding the owner's write bit clears Windows' read-only attribute
    # and changes nothing else; a bare S_IWRITE would strip a POSIX
    # directory's read and search bits and make it untraversable. A
    # symlink is never marked and may dangle, so it is not followed.
    mode = os.lstat(path).st_mode
    if stat.S_ISLNK(mode):
        return
    os.chmod(path, mode | stat.S_IWRITE)


def remove(path: Path) -> None:
    """Remove a file or link a rung made, whatever its mode; a missing path is done.

    A refusal on a read-only file clears the read-only attribute and
    unlinks again. A hardlink shares that attribute with the store's
    object, which is left writable afterwards, the state the store
    keeps its objects in.
    """
    try:
        _unlink(path)
    except FileNotFoundError:
        return
    except PermissionError:
        _writable(path)
        _unlink(path)


def remove_tree(path: Path) -> None:
    """Remove a directory a rung copied, whatever the modes inside it.

    A refusal makes every directory and file under *path* writable
    and removes again.
    """
    try:
        _rmtree(path)
    except PermissionError:
        for parent, directories, files in os.walk(path):
            for name in [*directories, *files]:
                _writable(Path(parent) / name)
        _writable(path)
        _rmtree(path)
