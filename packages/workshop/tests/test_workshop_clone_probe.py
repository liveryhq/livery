"""A throwaway measurement, never merged."""

from __future__ import annotations

import ctypes
import faulthandler
import os
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from livery.strongroom import _rungs

MB = 1_000_000
FORMAT = (
    "$ErrorActionPreference='Stop'; $ProgressPreference='SilentlyContinue';"
    "$w=[Diagnostics.Stopwatch]::StartNew();"
    "$d=New-VHD -Path '{disk}' -SizeBytes 50GB {kind};"
    "$made=$w.ElapsedMilliseconds;"
    "$p=$d|Mount-VHD -Passthru|Initialize-Disk -PassThru|"
    "New-Partition -AssignDriveLetter -UseMaximumSize;"
    "foreach($i in 1..100){if($p|Get-Volume -ErrorAction SilentlyContinue){break};"
    "Start-Sleep -Milliseconds 100};"
    "$v=$p|Format-Volume -DevDrive -Confirm:$false -Force;"
    'Write-Output "$($v.DriveLetter) made $made ms, ready $($w.ElapsedMilliseconds) ms"'
)


def _shell(script: str) -> tuple[int, str]:
    try:
        done = subprocess.run(
            ["powershell", "-NoProfile", "-Command", script],
            capture_output=True,
            text=True,
            errors="replace",
            check=False,
            timeout=200,
        )
    except subprocess.TimeoutExpired:
        return 1, "gave up after 200 s"
    return done.returncode, " ".join((done.stdout + done.stderr).split())[:400]


def _by_truncate(dst: Any, size: int) -> None:
    dst.truncate(size)


def _by_handle(dst: Any, size: int) -> None:
    kernel32 = _rungs._windows_kernel32()
    end = ctypes.c_longlong(size)
    handle = ctypes.c_void_p(_rungs._windows_get_osfhandle(dst.fileno()))
    if not kernel32.SetFileInformationByHandle(handle, 6, ctypes.byref(end), 8):
        raise OSError(_rungs._windows_last_error(), "SetFileInformationByHandle")


def _clone(
    source: Path, target: Path, sized: Callable[[Any, int], None]
) -> tuple[float, float, float]:
    """The steps of `clone_windows`, timed: set the length, clone, all of it."""
    kernel32 = _rungs._windows_kernel32()
    start = time.perf_counter()
    cluster = _rungs._windows_cluster_size(kernel32, target.parent)
    with source.open("rb") as src, target.open("wb") as dst:
        size = os.fstat(src.fileno()).st_size
        aligned = (size + cluster - 1) // cluster * cluster
        before = time.perf_counter()
        sized(dst, aligned)
        middle = time.perf_counter()
        request = _rungs._DuplicateExtentsData(
            FileHandle=_rungs._windows_get_osfhandle(src.fileno()),
            SourceFileOffset=0,
            TargetFileOffset=0,
            ByteCount=aligned,
        )
        returned = ctypes.c_ulong(0)
        if not kernel32.DeviceIoControl(
            ctypes.c_void_p(_rungs._windows_get_osfhandle(dst.fileno())),
            ctypes.c_ulong(_rungs._FSCTL_DUPLICATE_EXTENTS_TO_FILE),
            ctypes.byref(request),
            ctypes.c_ulong(ctypes.sizeof(request)),
            None,
            ctypes.c_ulong(0),
            ctypes.byref(returned),
            None,
        ):
            raise OSError(_rungs._windows_last_error(), "clone refused")
        after = time.perf_counter()
        if aligned != size:
            sized(dst, size)
    end = time.perf_counter()
    return (middle - before) * 1000, (after - middle) * 1000, (end - start) * 1000


def _list(values: list[float]) -> str:
    return " ".join(f"{one:.1f}" if one < 10 else f"{one:.0f}" for one in values)


def _round(at: Path, disk: Path, name: str, how: str, size: int) -> list[str]:
    at.mkdir()
    source = at / "source"
    source.write_bytes(os.urandom(MB) * (size // MB) + b"tail")
    with source.open("rb+") as out:
        os.fsync(out.fileno())
    steps: list[tuple[float, float, float]] = []
    grew: list[float] = []
    for turn in range(12):
        target = at / str(turn)
        before = disk.stat().st_size
        if how == "copy":
            start = time.perf_counter()
            shutil.copyfile(source, target)
            steps.append((0.0, 0.0, (time.perf_counter() - start) * 1000))
        else:
            steps.append(
                _clone(source, target, _by_handle if how == "handle" else _by_truncate)
            )
        grew.append((disk.stat().st_size - before) / MB)
    same = (at / "11").read_bytes() == source.read_bytes()
    lines = [f"  {name} [{how}, {size // MB} MB] same={same}"]
    if how != "copy":
        lines.append(f"    set length ms: {_list([one[0] for one in steps])}")
        lines.append(f"    clone call ms: {_list([one[1] for one in steps])}")
    lines.append(f"    whole ms:      {_list([one[2] for one in steps])}")
    lines.append(f"    disk grew MB:  {_list(grew)}")
    return lines


def _measure(tmp_path: Path, kind: str) -> list[str]:
    disk = tmp_path / f"{kind.strip('-')}.vhdx"
    code, said = _shell(FORMAT.replace("{disk}", str(disk)).replace("{kind}", kind))
    lines = [f"{kind}: exit {code}: {said}"]
    if code:
        return lines
    drive = Path(f"{said.split()[0]}:\\")
    lines.append(f"  file {disk.stat().st_size / MB:.0f} MB")
    try:
        lines += _round(drive / "a", disk, "1 new space", "handle", 60 * MB)
        lines += _round(drive / "b", disk, "2 new space", "truncate", 60 * MB)
        lines += _round(drive / "c", disk, "3 new space", "copy", 60 * MB)
        filler = drive / "filler"
        with filler.open("wb") as out:
            for _ in range(5000):
                out.write(b"x" * MB)
            out.flush()
            os.fsync(out.fileno())
        filler.unlink()
        time.sleep(3)
        lines.append(f"  5 GB written and deleted: {disk.stat().st_size / MB:.0f} MB")
        lines += _round(drive / "d", disk, "4 grown space", "truncate", 60 * MB)
        lines += _round(drive / "e", disk, "5 grown space", "copy", 60 * MB)
        lines += _round(drive / "f", disk, "6 grown space", "handle", 60 * MB)
        lines += _round(drive / "g", disk, "7 larger", "handle", 600 * MB)
        lines += _round(drive / "h", disk, "8 smaller", "handle", 1 * MB)
        lines += _round(drive / "i", disk, "9 smaller", "truncate", 1 * MB)
    except OSError as error:
        lines.append(f"  stopped: {error}")
    finally:
        _shell(f"Dismount-VHD -Path '{disk}'")
        disk.unlink(missing_ok=True)
    return lines


@pytest.mark.skipif(sys.platform != "win32", reason="Windows only")
def test_probe(tmp_path: Path) -> None:
    """One copy measures and the others wait, so nothing else uses the disk."""
    faulthandler.cancel_dump_traceback_later()
    result = Path(tempfile.gettempdir()) / "livery-clone-probe.txt"
    turn = result.with_suffix(".turn")
    try:
        turn.touch(exist_ok=False)
    except FileExistsError:
        until = time.monotonic() + 900
        while not result.exists() and time.monotonic() < until:
            time.sleep(1)
    else:
        free = shutil.disk_usage(tmp_path).free / MB
        lines = [f"free on {tmp_path.drive} {free:.0f} MB"]
        lines += _measure(tmp_path, "-Dynamic")
        if free > 65_000:
            lines += _measure(tmp_path, "-Fixed")
        part = result.with_suffix(".part")
        part.write_text("\n".join(lines), encoding="utf-8")
        part.replace(result)
    raise AssertionError("PROBE\n" + result.read_text(encoding="utf-8"))
