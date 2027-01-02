"""What a result depends on besides the code: the machine and its file system."""

from __future__ import annotations

import ctypes
import os
import platform
import re
import sys
from pathlib import Path
from typing import Any

#: Where the name of the file system is in macOS's ``struct statfs``, and the size
#: of a buffer that the whole structure fits in.
_STATFS_NAME = slice(72, 88)
_STATFS_BYTES = 4096


def _mac_file_system(path: Path) -> str:
    libc = ctypes.CDLL(None, use_errno=True)
    # On Intel processors the plain name is an older form of the structure.
    statfs = getattr(
        libc, "statfs$INODE64" if platform.machine() == "x86_64" else "statfs"
    )
    found = ctypes.create_string_buffer(_STATFS_BYTES)
    if statfs(os.fsencode(path), found) != 0:
        return ""
    return found.raw[_STATFS_NAME].split(b"\0", 1)[0].decode("ascii", "replace")


def mounted_as(path: str, mounts: str) -> str:
    """The file system that *path* is on, from the text of Linux's ``mountinfo``.

    The mount with the longest path that *path* is below is the one. The last of
    several at the same place hides the others.
    """
    best, found = -1, ""
    for line in mounts.splitlines():
        before, _, after = line.partition(" - ")
        fields, kind = before.split(), after.split()
        if len(fields) < 5 or not kind:
            continue
        at = re.sub(r"\\(\d{3})", lambda code: chr(int(code[1], 8)), fields[4])
        below = path == at or path.startswith(at.rstrip("/") + "/")
        if below and len(at) >= best:
            best, found = len(at), kind[0]
    return found


def _windows_file_system(path: Path) -> str:
    windll: Any = getattr(ctypes, "windll", None)
    name = ctypes.create_unicode_buffer(64)
    drive = ctypes.c_wchar_p(path.drive + "\\")
    done = windll.kernel32.GetVolumeInformationW(
        drive, None, 0, None, None, None, name, len(name)
    )
    return name.value if done else ""


def file_system(path: Path) -> str:
    """The name of the file system *path* is on, such as ``apfs``; empty if unknown."""
    at = path.resolve()
    if sys.platform == "darwin":
        return _mac_file_system(at)
    if sys.platform == "win32":
        return _windows_file_system(at)
    try:
        mounts = Path("/proc/self/mountinfo").read_text(encoding="utf-8")
    except OSError:
        return ""
    return mounted_as(str(at), mounts)


def _mac_processor() -> str:
    libc = ctypes.CDLL(None, use_errno=True)
    found = ctypes.create_string_buffer(256)
    size = ctypes.c_size_t(len(found))
    done = libc.sysctlbyname(
        b"machdep.cpu.brand_string", found, ctypes.byref(size), None, ctypes.c_size_t(0)
    )
    return found.value.decode("utf-8", "replace") if done == 0 else ""


def _windows_processor() -> str:
    # By name, because the module exists on Windows alone.
    winreg: Any = __import__("winreg")
    key = r"HARDWARE\DESCRIPTION\System\CentralProcessor\0"
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, key) as opened:
            return str(winreg.QueryValueEx(opened, "ProcessorNameString")[0])
    except OSError:
        return ""


def _linux_processor() -> str:
    try:
        text = Path("/proc/cpuinfo").read_text(encoding="utf-8")
    except OSError:
        return ""
    found = re.search(r"^model name\s*:\s*(.+)$", text, re.MULTILINE)
    return found[1] if found else ""


def processor() -> str:
    """The model of the processor; its kind when the system does not say more.

    Results from two models are not comparable, and CI gives one job this and the
    next job that.
    """
    if sys.platform == "darwin":
        model = _mac_processor()
    elif sys.platform == "win32":
        model = _windows_processor()
    else:
        model = _linux_processor()
    return " ".join(model.split()) or platform.machine()
