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


def text_of(path: Path) -> str:
    """The text of *path*; empty when it cannot be read."""
    try:
        return path.read_text(encoding="utf-8")
    except OSError:
        return ""


def _mac_file_system(path: Path) -> str:
    # On Intel processors the plain name is an older form of the structure.
    name = "statfs$INODE64" if platform.machine() == "x86_64" else "statfs"
    # It stays empty when the call fails.
    found = ctypes.create_string_buffer(_STATFS_BYTES)
    getattr(ctypes.CDLL(None), name)(os.fsencode(path), found)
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
    # The name stays empty when the call fails.
    windll.kernel32.GetVolumeInformationW(
        drive, None, 0, None, None, None, name, len(name)
    )
    return name.value


def file_system(path: Path) -> str:
    """The name of the file system *path* is on, such as ``apfs``; empty if unknown."""
    at = path.resolve()
    if sys.platform == "darwin":
        return _mac_file_system(at)
    if sys.platform == "win32":
        return _windows_file_system(at)
    return mounted_as(str(at), text_of(Path("/proc/self/mountinfo")))


def _mac_processor() -> str:
    # It stays empty when the call fails.
    found = ctypes.create_string_buffer(256)
    size = ctypes.c_size_t(len(found))
    ctypes.CDLL(None).sysctlbyname(
        b"machdep.cpu.brand_string", found, ctypes.byref(size), None, ctypes.c_size_t(0)
    )
    return found.value.decode("utf-8", "replace")


def _windows_processor() -> str:
    # By name, because the module exists on Windows alone.
    winreg: Any = __import__("winreg")
    key = r"HARDWARE\DESCRIPTION\System\CentralProcessor\0"
    with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, key) as opened:
        return str(winreg.QueryValueEx(opened, "ProcessorNameString")[0])


def model_in(cpuinfo: str) -> str:
    """The first model in the text of Linux's ``cpuinfo``; ARM processors have none."""
    found = re.search(r"^model name\s*:\s*(.+)$", cpuinfo, re.MULTILINE)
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
        model = model_in(text_of(Path("/proc/cpuinfo")))
    return " ".join(model.split()) or platform.machine()
