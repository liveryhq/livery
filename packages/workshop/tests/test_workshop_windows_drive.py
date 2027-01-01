"""What a drive is, asked of Windows itself: its own drive and a real Dev Drive."""

from __future__ import annotations

import ctypes
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from livery.workshop import _windows_drive
from livery.workshop._windows_drive import Drive, drive_of, report_drives, trust

on_windows = pytest.mark.skipif(
    sys.platform != "win32", reason="asks Windows about its drives"
)


_MAKE_DRIVE = """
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


def _powershell(script: str) -> str:
    done = subprocess.run(
        ["powershell", "-NoProfile", "-Command", script],
        capture_output=True,
        text=True,
        errors="replace",
        check=False,
    )
    assert done.returncode == 0, done.stdout + done.stderr
    return done.stdout


@pytest.fixture(scope="module")
def dev_drive(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Drive]:
    """A new Dev Drive in a file that grows as it is used, gone afterwards.

    One process makes a drive at a time, by a mutex the whole machine sees: CI
    runs several copies of a changed test at once, and each would otherwise take
    the drive letter it found free. The format waits for the volume, which
    Windows adds some time after the partition.
    """
    windll: Any = getattr(ctypes, "windll", None)
    if windll is None or not windll.shell32.IsUserAnAdmin():
        pytest.skip("creating a drive takes an administrator")
    disk = tmp_path_factory.mktemp("dev-drive") / "drive.vhdx"
    try:
        letter = _powershell(_MAKE_DRIVE.replace("DISK", str(disk))).strip()
        found = drive_of(Path(f"{letter}:\\"))
        assert found is not None
        yield found
    finally:
        if disk.exists():
            _powershell(f"Dismount-VHD -Path '{disk}'")


@pytest.mark.skipif(sys.platform == "win32", reason="Windows has drives to report")
def test_off_windows_there_is_no_drive_to_report(tmp_path: Path) -> None:
    assert drive_of(tmp_path) is None
    assert report_drives((tmp_path, tmp_path)) == []


def test_each_kind_of_drive_is_described_without_asking_to_trust_it() -> None:
    """None of these may be trusted, so nothing starts fsutil."""
    described = _windows_drive._described
    assert described(Drive("D:", "NTFS")) == "NTFS"
    assert "cannot be trusted" in described(Drive("D:", "ReFS"))
    unread = Drive("D:", "ReFS", unread="Windows error 5")
    assert described(unread).endswith("could not be read: Windows error 5")
    trusted = Drive("D:", "ReFS", dev_drive=True, trusted=True)
    assert described(trusted) == "a ReFS Dev Drive, trusted"


def test_a_machine_without_fsutil_says_so(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.chdir(tmp_path)
    assert "fsutil, which trusts a drive, is not on PATH" in _windows_drive._described(
        Drive("D:", "ReFS", dev_drive=True)
    )


@on_windows
def test_the_drive_the_tests_run_on_is_reported_once(tmp_path: Path) -> None:
    found = drive_of(tmp_path)
    assert found is not None
    assert found.letter == tmp_path.drive
    assert found.filesystem in ("NTFS", "ReFS")
    (line,) = report_drives((tmp_path, tmp_path / "absent"))
    assert line.startswith(f"  drive {found.letter} is ")


@on_windows
def test_a_drive_windows_does_not_have_is_no_drive() -> None:
    assert drive_of(Path("B:\\nothing")) is None
    flags, why = _windows_drive._state("B:")
    assert flags == 0
    assert why.startswith("Windows error ")


@on_windows
def test_fsutil_s_own_words_are_kept_when_it_will_not_trust_a_drive() -> None:
    said = trust(Drive("B:", "ReFS", dev_drive=True))
    assert said.startswith("not trusted, and `fsutil devdrv trust B:` exited ")
    assert not said.endswith(": ")


@on_windows
def test_a_dev_drive_is_trusted_again_after_the_machine_stops_trusting_it(
    dev_drive: Drive,
) -> None:
    assert (dev_drive.filesystem, dev_drive.dev_drive) == ("ReFS", True)
    assert dev_drive.trusted, "a new Dev Drive is trusted by the machine it is made on"
    at = Path(f"{dev_drive.letter}\\")
    (at / "kept.txt").write_text("kept", encoding="utf-8")
    _powershell(f"fsutil devdrv untrust {dev_drive.letter}; exit $LASTEXITCODE")
    stopped = drive_of(at)
    assert stopped is not None
    assert not stopped.trusted
    (line,) = report_drives((at,))
    assert line.startswith(f"  drive {dev_drive.letter} is a ReFS Dev Drive, trusted ")
    again = drive_of(at)
    assert again is not None
    assert again.trusted
    assert (at / "kept.txt").read_text(encoding="utf-8") == "kept"
