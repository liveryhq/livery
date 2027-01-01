"""What filesystem a Windows drive has, and trust for a Dev Drive.

A Dev Drive is a ReFS volume formatted as one. ReFS can share blocks
between two files, so the tool store clones a file there instead of
linking or copying it. Windows scans a trusted Dev Drive less than an
untrusted one. Trust is kept in the registry of the machine, so a drive
formatted on another machine arrives untrusted.

`report_drives` is what a CI job's sync calls, so its log says which
filesystem the job ran on. [livery.workshop._doctor][] says the same on a
desk.
"""

from __future__ import annotations

import ctypes
import os
import shutil
import subprocess
import sys
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

_GENERIC_READ = 0x80000000
_SHARE_READ_WRITE = 0x00000003
_OPEN_EXISTING = 3

#: ``FSCTL_QUERY_PERSISTENT_VOLUME_STATE``, which Windows answers with four
#: 32-bit numbers: the flags that are set, the ones asked about, the
#: structure's version and a reserved zero.
_QUERY_VOLUME_STATE = 0x0009023C
_DEV_VOLUME = 0x00002000
_TRUSTED_VOLUME = 0x00004000


@dataclass(frozen=True)
class Drive:
    """A Windows drive as the system describes it.

    Attributes:
        letter: The drive with its colon, ``D:``.
        filesystem: ``NTFS``, ``ReFS``, or another name Windows gives.
        dev_drive: Whether the volume was formatted as a Dev Drive.
        trusted: Whether this machine trusts it.
        unread: Why the last two could not be read, empty when they were.
    """

    letter: str
    filesystem: str
    dev_drive: bool = False
    trusted: bool = False
    unread: str = ""


def _kernel32() -> Any:
    # Looked up by name: off Windows ctypes has no WinDLL, and no caller
    # gets here.
    return getattr(ctypes, "WinDLL")("kernel32", use_last_error=True)  # noqa: B009


def _last_error() -> str:
    return f"Windows error {getattr(ctypes, 'get_last_error')()}"  # noqa: B009


def _filesystem(letter: str) -> str:
    name = ctypes.create_unicode_buffer(64)
    ok = _kernel32().GetVolumeInformationW(
        ctypes.c_wchar_p(f"{letter}\\"), None, 0, None, None, None, name, len(name)
    )
    return name.value if ok else ""


def _state(letter: str) -> tuple[int, str]:
    """The volume's developer flags, or why Windows would not give them."""
    kernel32 = _kernel32()
    kernel32.CreateFileW.restype = ctypes.c_void_p
    handle = kernel32.CreateFileW(
        ctypes.c_wchar_p(f"\\\\.\\{letter}"),
        ctypes.c_ulong(_GENERIC_READ),
        ctypes.c_ulong(_SHARE_READ_WRITE),
        None,
        ctypes.c_ulong(_OPEN_EXISTING),
        ctypes.c_ulong(0),
        None,
    )
    if handle is None or handle == ctypes.c_void_p(-1).value:
        return 0, _last_error()
    try:
        asked = (ctypes.c_ulong * 4)(0, _DEV_VOLUME | _TRUSTED_VOLUME, 1, 0)
        answer = (ctypes.c_ulong * 4)()
        returned = ctypes.c_ulong(0)
        ok = kernel32.DeviceIoControl(
            ctypes.c_void_p(handle),
            ctypes.c_ulong(_QUERY_VOLUME_STATE),
            ctypes.byref(asked),
            ctypes.c_ulong(ctypes.sizeof(asked)),
            ctypes.byref(answer),
            ctypes.c_ulong(ctypes.sizeof(answer)),
            ctypes.byref(returned),
            None,
        )
        return (int(answer[0]), "") if ok else (0, _last_error())
    finally:
        kernel32.CloseHandle(ctypes.c_void_p(handle))


def drive_of(path: Path) -> Drive | None:
    """Describe the drive *path* is on; None off Windows and for a network path.

    Only a ReFS drive is asked whether it is a Dev Drive, since no other
    filesystem can be one. Reading that takes an administrator, which a
    CI job is and a desk usually is not.
    """
    if sys.platform != "win32":
        return None
    letter = os.path.splitdrive(path.resolve())[0]
    if len(letter) != 2:
        return None
    filesystem = _filesystem(letter)
    if not filesystem:
        return None
    if filesystem.upper() != "REFS":
        return Drive(letter, filesystem)
    flags, unread = _state(letter)
    return Drive(
        letter,
        filesystem,
        dev_drive=bool(flags & _DEV_VOLUME),
        trusted=bool(flags & _TRUSTED_VOLUME),
        unread=unread,
    )


def trust(drive: Drive) -> str:
    """Trust the Dev Drive *drive*, and say what came of it.

    Without fsutil's ``/f``, which takes the volume offline while files
    on it are open. So the trust of a drive in use starts when the
    volume is next mounted.
    """
    fsutil = shutil.which("fsutil")
    if fsutil is None:
        return "not trusted, and fsutil, which trusts a drive, is not on PATH"
    done = subprocess.run(
        [fsutil, "devdrv", "trust", drive.letter],
        capture_output=True,
        text=True,
        errors="replace",
        check=False,
    )
    if done.returncode:
        said = " ".join((done.stdout + done.stderr).split())
        return (
            f"not trusted, and `fsutil devdrv trust {drive.letter}` exited"
            f" {done.returncode}: {said}"
        )
    now = drive_of(Path(f"{drive.letter}\\"))
    if now is not None and now.trusted:
        return "trusted now"
    return "trusted from the next time it is mounted"


def _described(drive: Drive) -> str:
    if drive.filesystem.upper() != "REFS":
        return drive.filesystem
    if drive.unread:
        return f"ReFS; whether it is a Dev Drive could not be read: {drive.unread}"
    if not drive.dev_drive:
        return "ReFS, not formatted as a Dev Drive, so it cannot be trusted"
    return f"a ReFS Dev Drive, {'trusted' if drive.trusted else trust(drive)}"


def report_drives(paths: Iterable[Path]) -> list[str]:
    """Say what each drive under *paths* is, trusting a Dev Drive that is not.

    One line for each drive, in the order of *paths*; empty off Windows.
    """
    drives = dict.fromkeys(drive_of(path) for path in paths)
    return [f"  drive {d.letter} is {_described(d)}" for d in drives if d is not None]
