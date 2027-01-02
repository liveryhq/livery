"""What a result says about the machine, and a real Dev Drive on Windows."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from livery.extensions.benchmarks import _dev_drive
from livery.extensions.benchmarks._machine import file_system, mounted_as, processor
from livery.footman import Failed, run

MOUNTS = """\
21 1 0:20 / / rw - overlay overlay rw
22 21 0:21 / /proc rw,nosuid - proc proc rw
bad line
23 21 8:1 / /data rw master:1 - ext4 /dev/sda1 rw
24 21 8:2 / /data rw - xfs /dev/sda2 rw
25 21 8:3 / /my\\040disk rw - btrfs /dev/sda3 rw
"""


@pytest.mark.parametrize(
    ("path", "found"),
    [
        ("/", "overlay"),
        ("/database", "overlay"),
        ("/data", "xfs"),
        ("/data/one/two", "xfs"),
        ("/my disk/file", "btrfs"),
    ],
)
def test_the_deepest_and_last_mount_names_the_file_system(
    path: str, found: str
) -> None:
    assert mounted_as(path, MOUNTS) == found


def test_nothing_is_mounted_where_the_list_is_empty() -> None:
    assert mounted_as("/data", "") == ""


def test_this_machine_is_named(tmp_path: Path) -> None:
    assert processor()
    found = file_system(tmp_path)
    assert found
    if sys.platform == "darwin":
        assert found in ("apfs", "hfs")
    if sys.platform == "win32":
        assert found in ("NTFS", "ReFS")


@pytest.mark.skipif(sys.platform == "win32", reason="Windows can make one")
def test_a_dev_drive_is_refused_off_windows() -> None:
    with (
        pytest.raises(Failed, match="takes Windows and an administrator"),
        _dev_drive.dev_drive(),
    ):
        pass


@pytest.mark.skipif(sys.platform != "win32", reason="makes a Windows volume")
def test_a_dev_drive_is_made_for_the_block_and_gone_after_it() -> None:
    if not _dev_drive.may_make_one():
        pytest.skip("making a drive takes an administrator")
    with _dev_drive.dev_drive() as (folder, disk):
        assert file_system(folder) == "ReFS"
        before = disk.stat().st_size
        (folder / "file").write_bytes(b"x" * 100_000_000)
        flushed = run(
            [
                "powershell",
                "-NoProfile",
                "-Command",
                f"Write-VolumeCache {folder.drive[0]}",
            ],
            nofail=True,
        )
        assert flushed.code == 0, flushed.stderr
        assert disk.stat().st_size > before
    assert not disk.exists()
    assert not folder.exists()
