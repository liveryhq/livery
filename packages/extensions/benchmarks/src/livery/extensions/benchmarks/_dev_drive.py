"""A new Dev Drive to measure on, in a disk file that is deleted afterwards.

A Dev Drive is a Windows volume with the file system ReFS, which can give a second
file the blocks of the first one. Windows has one only when somebody made it.
"""

from __future__ import annotations

import ctypes
import shutil
import tempfile
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from livery.footman import fail, run

#: The environment variable that names the disk file of the Dev Drive. The file grows
#: when the drive needs more blocks, and that takes longer than most of what is
#: measured, so a benchmark can record it.
DISK_VARIABLE = "WORKSHOP_BENCH_DISK"

# One process of the machine makes a drive at a time, because two would take the same
# free letter. The workshop's own test of a Dev Drive waits on the same mutex.
# Windows adds the volume some time after the partition.
_MAKE = """
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
$turn = New-Object Threading.Mutex($false, 'Global\\livery-test-dev-drive')
try { [void]$turn.WaitOne() } catch [Threading.AbandonedMutexException] { }
try {
    $partition = New-VHD -Path 'DISK' -SizeBytes 50GB -Dynamic |
        Mount-VHD -Passthru | Initialize-Disk -PassThru |
        New-Partition -AssignDriveLetter -UseMaximumSize
    foreach ($i in 1..100) {
        if ($partition | Get-Volume -ErrorAction SilentlyContinue) { break }
        Start-Sleep -Milliseconds 100
    }
    ($partition | Format-Volume -DevDrive -Confirm:$false -Force).DriveLetter
} finally { $turn.ReleaseMutex() }
"""


def _powershell(script: str, disk: Path) -> tuple[int, str, str]:
    done = run(
        [
            "powershell",
            "-NoProfile",
            "-Command",
            script.replace("DISK", str(disk).replace("'", "''")),
        ],
        nofail=True,
        recorded=False,
    )
    return done.code, done.stdout.strip(), done.stderr.strip()


def may_make_one() -> bool:
    """Whether this process can make a drive: on Windows, as an administrator."""
    windll: Any = getattr(ctypes, "windll", None)
    return windll is not None and bool(windll.shell32.IsUserAnAdmin())


@contextmanager
def dev_drive() -> Generator[tuple[Path, Path]]:
    """Make a Dev Drive, and delete it with all that is on it afterwards.

    Yields:
        An empty folder on the drive, and the disk file that holds the drive.
    """
    if not may_make_one():
        fail("--drive=dev makes a drive, which takes Windows and an administrator")
    home = Path(tempfile.mkdtemp(prefix="bench-drive-"))
    disk = home / "drive.vhdx"
    try:
        code, letter, said = _powershell(_MAKE, disk)
        if code != 0 or len(letter) != 1:
            fail(f"Windows made no Dev Drive (exit {code}):\n{letter}\n{said}".rstrip())
        folder = Path(f"{letter}:\\bench")
        folder.mkdir()
        yield folder, disk
    finally:
        if disk.exists():
            code, _, said = _powershell("Dismount-VHD -Path 'DISK'", disk)
            if code != 0:
                print(f"  Windows could not remove the drive in {disk}: {said}")
        shutil.rmtree(home, ignore_errors=True)
