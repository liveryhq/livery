"""Tests for in-process entry-point caching and monkeypatch bypass."""

from __future__ import annotations

import importlib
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


def _only(monkeypatch: pytest.MonkeyPatch, *path: str) -> None:
    """Leave *path* alone on ``sys.path``, the standard library's directory gone."""
    # What reads a whole METADATA file is imported on first use.
    importlib.import_module("email.message")
    monkeypatch.setattr(sys, "path", list(path))


def _distribution(
    site: Path, name: str, entries: str, *, metadata: str | None = None
) -> None:
    """Install a distribution called *name* into *site*, as a wheel's install does."""
    info = site / f"{name.replace('-', '_')}-0.1.0.dist-info"
    info.mkdir(parents=True)
    given = f"Metadata-Version: 2.1\nName: {name}\nVersion: 0.1.0\n"
    (info / "METADATA").write_text(given if metadata is None else metadata)
    (info / "entry_points.txt").write_text(f"[demo.group]\n{entries}\n")


def _offered() -> dict[str, str]:
    """Each entry point of the demo group, by name, and who offers it."""
    return {
        entry.name: _entries.distribution_of(entry)
        for entry in _entries.installed_entry_points("demo.group")
    }


def _counted(monkeypatch: pytest.MonkeyPatch) -> list[object]:
    """What each call asks ``importlib.metadata`` for: a path, or everything."""
    asked: list[object] = []
    real = importlib.metadata.distributions

    def asking(*, path: list[str] | None = None) -> object:
        asked.append(path)
        return real() if path is None else real(path=path)

    # The cache stands aside for a patched function, so this one is named as
    # the standard library's own.
    asking.__module__ = real.__module__
    asking.__qualname__ = real.__qualname__
    monkeypatch.setattr(importlib.metadata, "distributions", asking)
    monkeypatch.setattr(_entries, "_STDLIB_DISTRIBUTIONS", asking)
    return asked


def test_a_new_directory_on_the_path_is_the_only_one_read(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    site, tasks = tmp_path / "site", tmp_path / "tasks"
    _distribution(site, "demo-one", "one = demo:one")
    tasks.mkdir()
    _entries.clear_entry_points_cache()
    asked = _counted(monkeypatch)
    _only(monkeypatch, str(site))
    assert _offered() == {"one": "demo-one"}
    _only(monkeypatch, str(tasks), str(tmp_path / "gone"), str(site))
    assert _offered() == {"one": "demo-one"}
    # A path with nothing there is not asked at all.
    assert asked == [[str(site)], [str(tasks)]]


def test_forgetting_the_scans_reads_a_directory_again_only_when_it_changed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """What the test session does between two tests, and what a rescan does."""
    import os

    site = tmp_path / "site"
    _distribution(site, "demo-one", "one = demo:one")
    _entries.clear_entry_points_cache()
    asked = _counted(monkeypatch)
    _only(monkeypatch, str(site))
    assert _offered() == {"one": "demo-one"}
    # A scan one test faked is gone for the next.
    faked = EntryPoint(name="fake", value="demo:fake", group="demo.group")
    monkeypatch.setattr(_entries, "_SCAN", (faked,))
    assert [entry.name for entry in _entries.installed_entry_points()] == ["fake"]
    _entries.forget_scans()
    assert _offered() == {"one": "demo-one"}
    assert len(asked) == 1
    # A distribution installed since is found.
    _distribution(site, "demo-two", "two = demo:two")
    found = site.stat()
    os.utime(site, ns=(found.st_atime_ns, found.st_mtime_ns + 2_000_000_000))
    _entries.forget_scans()
    assert _offered() == {"one": "demo-one", "two": "demo-two"}
    assert len(asked) == 2
    # A rescan asks again whatever the stamp says.
    _entries.rescan_entry_points()
    assert _offered() == {"one": "demo-one", "two": "demo-two"}
    assert len(asked) == 3


def test_the_copy_earlier_on_the_path_wins_whichever_was_read_first(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    near, far = tmp_path / "near", tmp_path / "far"
    _distribution(far, "demo-one", "old = demo:old")
    _distribution(near, "Demo_One", "new = demo:new")
    _entries.clear_entry_points_cache()
    _only(monkeypatch, str(far))
    assert _offered() == {"old": "demo-one"}
    _only(monkeypatch, str(near), str(far))
    assert _offered() == {"new": "Demo_One"}


def test_another_finder_of_distributions_is_asked_every_time(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Such a finder may answer without the path, so no directory speaks for it."""
    site, elsewhere = tmp_path / "site", tmp_path / "elsewhere"
    _distribution(site, "demo-one", "one = demo:one")
    _distribution(elsewhere, "demo-two", "two = demo:two")

    class _Finder(importlib.metadata.DistributionFinder):
        def find_distributions(
            self,
            context: importlib.metadata.DistributionFinder.Context = (
                importlib.metadata.DistributionFinder.Context()
            ),
        ) -> list[importlib.metadata.Distribution]:
            del context
            return [importlib.metadata.Distribution.at(found) for found in infos]

    infos = list(elsewhere.iterdir())
    _entries.clear_entry_points_cache()
    _only(monkeypatch, str(site))
    monkeypatch.setattr(sys, "meta_path", [*sys.meta_path, _Finder()])
    asked = _counted(monkeypatch)
    assert _offered() == {"one": "demo-one", "two": "demo-two"}
    assert asked == [None]


@pytest.mark.parametrize(
    ("metadata", "name"),
    [
        # No header names it, though the description has such a line.
        ("Metadata-Version: 2.1\nVersion: 0.1.0\n\nName: not-this\n", ""),
        # No metadata at all.
        ("", ""),
        # Spelled otherwise, after a header folded over two lines.
        (
            "Summary: a\n  Name: not-this\nNAME:  demo-one \n\nName: nor-this\n",
            "demo-one",
        ),
    ],
)
def test_a_distribution_is_named_by_its_header_alone(
    metadata: str, name: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _distribution(tmp_path, "demo-one", "one = demo:one", metadata=metadata)
    _entries.clear_entry_points_cache()
    _only(monkeypatch, str(tmp_path))
    assert _offered() == {"one": name}
