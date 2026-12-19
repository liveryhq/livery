"""Tests for in-process entry-point caching and monkeypatch bypass."""

from __future__ import annotations

import importlib.metadata
import sys
from importlib.metadata import EntryPoint
from pathlib import Path
from typing import ClassVar

import pytest

from livery.footman import _entries


def test_entry_points_bypass_cache_when_stdlib_entry_points_patched(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Monkeypatching ``importlib.metadata.entry_points`` bypasses the cache immediately."""
    _entries.clear_entry_points_cache()
    # Warm the cache with real stdlib metadata first.
    _entries.installed_entry_points("footman.plugins")

    fake_ep = EntryPoint(
        name="patched-plugin", value="fake.mod:fn", group="footman.plugins"
    )
    calls: list[str | None] = []

    def fake_entry_points(*, group: str | None = None) -> tuple[EntryPoint, ...]:
        calls.append(group)
        if group is None or group == "footman.plugins":
            return (fake_ep,)
        return ()

    monkeypatch.setattr(importlib.metadata, "entry_points", fake_entry_points)
    assert _entries.installed_entry_points("footman.plugins") == (fake_ep,)
    assert _entries.installed_entry_points("other.group") == ()
    assert calls == ["footman.plugins", "other.group"]


def test_entry_points_bypass_cache_when_stdlib_distributions_patched(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Monkeypatching ``importlib.metadata.distributions`` bypasses the cache immediately."""
    _entries.clear_entry_points_cache()
    _entries.installed_entry_points("footman.plugins")

    fake_ep = EntryPoint(
        name="dist-plugin", value="fake.dist:fn", group="footman.plugins"
    )

    class _FakeDist:
        metadata: ClassVar[dict[str, str]] = {"Name": "fake-dist"}
        entry_points = (fake_ep,)

    calls = 0

    def fake_distributions() -> list[_FakeDist]:
        nonlocal calls
        calls += 1
        return [_FakeDist()]

    monkeypatch.setattr(importlib.metadata, "distributions", fake_distributions)
    assert _entries.installed_entry_points("footman.plugins") == (fake_ep,)
    assert _entries.installed_entry_points("footman.plugins") == (fake_ep,)
    assert calls == 2


def test_entry_points_cache_indexed_by_group_and_invalidated_on_sys_path_or_clear(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Repeated calls reuse one scan; changing ``sys.path`` or clearing rescans."""
    _entries.clear_entry_points_cache()
    scan_count = 0
    real_scan = _entries._scan  # pyright: ignore[reportPrivateUsage]

    def counting_scan() -> tuple[EntryPoint, ...]:
        nonlocal scan_count
        scan_count += 1
        return real_scan()

    monkeypatch.setattr(_entries, "_scan", counting_scan)

    first = _entries.installed_entry_points("footman.plugins")
    second = _entries.installed_entry_points("footman.plugins")
    assert first is second
    assert scan_count == 1

    # Changing sys.path invalidates the cached scan.
    extra_dir = str(tmp_path / "extra-site")
    monkeypatch.setattr(sys, "path", [*sys.path, extra_dir])
    _entries.installed_entry_points("footman.plugins")
    assert scan_count == 2

    # Explicit clear forces a fresh scan.
    _entries.clear_entry_points_cache()
    _entries.installed_entry_points("footman.plugins")
    assert scan_count == 3


def test_entry_points_cache_reuses_per_sys_path_tuple_and_invalidates_on_dir_change(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Restoring a prior ``sys.path`` reuses its scan; new dists invalidate it."""
    import os

    _entries.clear_entry_points_cache()
    scan_count = 0
    real_scan = _entries._scan  # pyright: ignore[reportPrivateUsage]

    def counting_scan() -> tuple[EntryPoint, ...]:
        nonlocal scan_count
        scan_count += 1
        return real_scan()

    monkeypatch.setattr(_entries, "_scan", counting_scan)

    cwd_dir = tmp_path / "cwd"
    cwd_dir.mkdir()
    monkeypatch.chdir(cwd_dir)
    repo_root = str(Path(__file__).resolve().parents[3])
    base_path = [p for p in sys.path if p not in ("", repo_root)]
    site_dir = tmp_path / "site"
    site_dir.mkdir()
    tasks_dir = tmp_path / "tasks"
    tasks_dir.mkdir()

    # 1. Warm scan on [site_dir, "", "", *base_path].
    path_a = [str(site_dir), "", "", *base_path]
    monkeypatch.setattr(sys, "path", list(path_a))
    first_all = _entries.installed_entry_points()
    first_plugins = _entries.installed_entry_points("footman.plugins")
    assert scan_count == 1

    # 2. Simulate tasks.py load: prepend tasks_dir, scan once for new tuple.
    path_b = [str(tasks_dir), *path_a]
    monkeypatch.setattr(sys, "path", list(path_b))
    _entries.installed_entry_points("footman.plugins")
    assert scan_count == 2

    # 3. Restore path_a: reuses cached scan without a third site-packages walk.
    monkeypatch.setattr(sys, "path", list(path_a))
    restored_plugins = _entries.installed_entry_points("footman.plugins")
    restored_all = _entries.installed_entry_points()
    assert scan_count == 2
    assert restored_plugins is first_plugins
    assert restored_all is first_all

    # 4. Switch back to path_b: also hits cache.
    monkeypatch.setattr(sys, "path", list(path_b))
    _entries.installed_entry_points("footman.plugins")
    assert scan_count == 2

    # 5. Add a new distribution inside site_dir and switch back to path_a:
    # directory mtime change invalidates the cached scan for path_a.
    dist_info = site_dir / "demo_p7_pkg-0.1.0.dist-info"
    dist_info.mkdir()
    (dist_info / "METADATA").write_text(
        "Metadata-Version: 2.1\nName: demo-p7-pkg\nVersion: 0.1.0\n",
        encoding="utf-8",
    )
    (dist_info / "entry_points.txt").write_text(
        "[demo.p7.group]\nhello = demo_p7:main\n",
        encoding="utf-8",
    )
    st = site_dir.stat()
    os.utime(site_dir, ns=(st.st_atime_ns, st.st_mtime_ns + 2_000_000_000))

    monkeypatch.setattr(sys, "path", list(path_a))
    found = _entries.installed_entry_points("demo.p7.group")
    assert scan_count == 3
    assert len(found) == 1
    assert found[0].name == "hello"
    assert _entries.distribution_of(found[0]) == "demo-p7-pkg"

    # 6. Manual _SCAN = None reset clears per-path cache and rescans cleanly.
    monkeypatch.setattr(_entries, "_SCAN", None)
    _entries.installed_entry_points("demo.p7.group")
    assert scan_count == 4

    # 7. rescan_entry_points() clears cached scans across all sys.path tuples.
    _entries.rescan_entry_points()
    _entries.installed_entry_points("footman.plugins")
    assert scan_count == 5

    # 8. Bounded cache evicts oldest entries cleanly when exceeding _MAX_PATH_SCANS.
    monkeypatch.setattr(_entries, "_MAX_PATH_SCANS", 2)
    _entries.clear_entry_points_cache()
    for idx in range(3):
        monkeypatch.setattr(sys, "path", [*base_path, str(tmp_path / f"miss-{idx}")])
        _entries.installed_entry_points("footman.plugins")
    assert len(_entries._SCANS_BY_PATH) == 2  # pyright: ignore[reportPrivateUsage]
