"""A throwaway measurement of the Windows runner's drives. Never merged."""

from __future__ import annotations

import ctypes
import os
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from livery.strongroom import _rungs

BASH = r"C:\Program Files\Git\bin\bash.exe"


def _run(*args: str, **env: str) -> str:
    done = subprocess.run(
        list(args),
        env={**os.environ, **env},
        capture_output=True,
        text=True,
        errors="replace",
        check=False,
    )
    said = " / ".join(
        line.strip()
        for line in (done.stdout + done.stderr).splitlines()
        if line.strip()
    )
    return f"[{done.returncode}] {said[:900]}"


def _volume(drive: str) -> str:
    win_dll: Any = getattr(ctypes, "WinDLL", None)
    kernel32 = win_dll("kernel32", use_last_error=True)
    name = ctypes.create_unicode_buffer(64)
    kernel32.GetVolumeInformationW(
        ctypes.c_wchar_p(f"{drive}\\"), None, 0, None, None, None, name, 64
    )
    size = _rungs._windows_cluster_size(kernel32, Path(f"{drive}\\"))
    return f"{name.value}, cluster {size}"


def _tried(act: Callable[[Path, Path], object], source: Path, into: Path) -> str:
    kept: list[float] = []
    into.mkdir()
    data = source.read_bytes()
    for index in range(100):
        target = into / str(index)
        start = time.perf_counter()
        try:
            act(source, target)
        except OSError as error:
            return f"refused: {error}"
        kept.append((time.perf_counter() - start) * 1000)
    same = (into / "99").read_bytes() == data
    return f"{statistics.median(kept):.2f} ms, same bytes {same}"


def _small_files(at: Path) -> str:
    at.mkdir(parents=True)
    start = time.perf_counter()
    for index in range(2000):
        (at / str(index)).write_bytes(b"x" * 2000)
    wrote = time.perf_counter() - start
    start = time.perf_counter()
    shutil.rmtree(at)
    removed = time.perf_counter() - start
    return f"write {wrote * 1000:.0f} ms, remove {removed * 1000:.0f} ms"


def _measure(lines: list[str], tmp_path: Path) -> None:
    names = ("RUNNER_TEMP", "TEMP", "TMPDIR", "UV_CACHE_DIR", "FOOTMAN_DATA_DIR")
    lines += [f"{name}={os.environ.get(name)}" for name in (*names, "CONAN_HOME")]
    lines += [f"tmp_path={tmp_path}", f"python={sys.base_prefix}"]
    lines += [f"git={shutil.which('git')}", f"uv={shutil.which('uv')}"]
    lines += [f"{drive} {_volume(drive)}" for drive in ("C:", "D:")]
    query = ("fsutil", "devdrv", "query")
    lines.append("query: " + _run(*query))
    lines.append("query D: " + _run(*query, "D:"))
    lines.append("argument as bash hands it on: " + _run(BASH, "-c", "cmd //c echo /f"))
    trust = "fsutil devdrv trust /f D:"
    lines.append("trust as setup.sh runs it: " + _run(BASH, "-c", trust))
    lines.append("query D: " + _run(*query, "D:"))
    lines.append("trust unconverted: " + _run(BASH, "-c", trust, MSYS_NO_PATHCONV="1"))
    lines.append("query D: " + _run(*query, "D:"))
    lines.append(
        "defender: "
        + _run(
            "powershell",
            "-NoProfile",
            "-Command",
            "Get-MpComputerStatus | Format-List AMRunningMode,AntivirusEnabled,"
            "RealTimeProtectionEnabled; Get-MpPreference | Format-List"
            " DisableRealtimeMonitoring,PerformanceModeStatus,ExclusionPath",
        )
    )
    for size in (100, 70_001, 5_000_001, 60_000_000):
        source = tmp_path / f"source-{size}"
        source.write_bytes(os.urandom(size))
        for name, act in (
            ("clone", _rungs.clone_windows),
            ("hardlink", _rungs.hardlink),
            ("copy", _rungs.copy),
        ):
            if size == 60_000_000 and name == "copy":
                continue
            lines.append(
                f"{size} {name}: {_tried(act, source, tmp_path / f'{name}-{size}')}"
            )
    other = Path(tempfile.mkdtemp(dir="C:\\"))
    for turn in range(2):
        lines.append(
            f"2000 small files {turn} on D: {_small_files(tmp_path / 'small')}"
        )
        lines.append(f"2000 small files {turn} on C: {_small_files(other / 'small')}")
    cache = str(tmp_path / "uv-cache")
    wanted = ("django==5.2", "mypy==1.18.2")
    for turn, mode in enumerate(
        ("copy", "clone", "hardlink", "copy", "", "clone", "hardlink")
    ):
        linked = (f"--link-mode={mode}",) if mode else ()
        start = time.perf_counter()
        said = _run(
            "uv",
            "pip",
            "install",
            "--no-config",
            "--python",
            sys.executable,
            "--target",
            str(tmp_path / f"uv-{turn}"),
            "--cache-dir",
            cache,
            *linked,
            *wanted,
        )
        took = time.perf_counter() - start
        lines.append(f"uv {mode or 'its default'} {turn}: {took:.2f} s {said[:330]}")


@pytest.mark.skipif(sys.platform != "win32", reason="reads the Windows drives")
def test_what_the_drives_are(tmp_path: Path) -> None:
    """Print the filesystem, the trust, and what a clone costs on each drive."""
    lines: list[str] = []
    try:
        _measure(lines, tmp_path)
    except Exception as error:
        lines.append(f"stopped: {error!r}")
    first = Path("C:\\") / "livery-probe-first.txt"
    try:
        with first.open("x", encoding="utf-8") as out:
            out.write("\n".join(lines))
    except FileExistsError:
        pass
    raise AssertionError("PROBE\n" + first.read_text(encoding="utf-8"))
