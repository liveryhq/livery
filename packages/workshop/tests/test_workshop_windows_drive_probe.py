"""A throwaway measurement, removed before this lands."""

from __future__ import annotations

import os
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import pytest

from livery.strongroom import _rungs
from livery.workshop._windows_drive import drive_of

MAKE = (
    "$ErrorActionPreference='Stop'; $ProgressPreference='SilentlyContinue';"
    "$w=[Diagnostics.Stopwatch]::StartNew(); $t=@();"
    "$d=New-VHD -Path '{disk}' -SizeBytes {size} -Dynamic;"
    "$t+=$w.ElapsedMilliseconds;"
    "$m=$d|Mount-VHD -Passthru|Initialize-Disk -PassThru;"
    "$t+=$w.ElapsedMilliseconds;"
    "$p=$m|New-Partition -AssignDriveLetter -UseMaximumSize;"
    "$t+=$w.ElapsedMilliseconds;"
    "$v=$p|Format-Volume -DevDrive -Confirm:$false -Force;"
    "$t+=$w.ElapsedMilliseconds;"
    "Write-Output \"$($v.DriveLetter) $($t -join ',')\""
)


def _shell(script: str) -> tuple[float, int, str]:
    start = time.perf_counter()
    done = subprocess.run(
        ["powershell", "-NoProfile", "-Command", script],
        capture_output=True,
        text=True,
        errors="replace",
        check=False,
    )
    said = " ".join((done.stdout + done.stderr).split())[:500]
    return time.perf_counter() - start, done.returncode, said


def _clone(at: Path, size: int) -> str:
    source = at / f"s{size}"
    source.write_bytes(os.urandom(size))
    out: list[str] = []
    for name, act in (
        ("clone", _rungs.clone_windows),
        ("link", _rungs.hardlink),
        ("copy", _rungs.copy),
    ):
        took: list[float] = []
        try:
            for turn in range(20):
                start = time.perf_counter()
                act(source, at / f"{name}{size}-{turn}")
                took.append((time.perf_counter() - start) * 1000)
            same = (at / f"{name}{size}-19").read_bytes() == source.read_bytes()
            out.append(f"{name} {statistics.median(took):.2f} ms same={same}")
        except OSError as error:
            out.append(f"{name} refused {error}")
    return f"{size}: " + ", ".join(out)


def _small(at: Path) -> str:
    at.mkdir()
    start = time.perf_counter()
    for index in range(2000):
        (at / str(index)).write_bytes(b"x" * 2000)
    return f"{(time.perf_counter() - start) * 1000:.0f} ms"


@pytest.mark.skipif(sys.platform != "win32", reason="Windows only")
def test_probe(tmp_path: Path) -> None:
    lines: list[str] = []
    for size in ("5GB", "25GB", "60GB"):
        disk = tmp_path / f"{size}.vhdx"
        took, code, said = _shell(
            MAKE.replace("{disk}", str(disk)).replace("{size}", size)
        )
        lines.append(f"{size}: {took:.1f} s exit {code}: {said}")
        if code:
            continue
        at = Path(f"{said.split()[0]}:\\")
        lines.append(f"  {drive_of(at)}, file {disk.stat().st_size / 1e6:.0f} MB")
        lines += [
            f"  {_clone(at, one)}" for one in (0, 100, 70_001, 5_000_001, 60_000_000)
        ]
        for turn in range(3):
            dev = _small(at / f"n{turn}")
            own = _small(tmp_path / f"{size}{turn}")
            lines.append(f"  2000 small files: dev {dev}, own {own}")
        took, code, said = _shell(f"Dismount-VHD -Path '{disk}'")
        lines.append(f"  dismount {took:.1f} s exit {code} {said}")
    name = Path(tempfile.gettempdir()) / "livery-drive-probe.txt"
    try:
        with name.open("x", encoding="utf-8") as out:
            out.write("\n".join(lines))
    except FileExistsError:
        pass
    raise AssertionError("PROBE\n" + "\n".join(lines))
