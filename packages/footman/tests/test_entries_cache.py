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
