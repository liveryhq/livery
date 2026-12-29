"""The store's doctor: a damaged view is named and mended from its tree alone."""

from __future__ import annotations

import stat
import sys
from pathlib import Path

import pytest

from livery.toolroom import (
    Artifact,
    Home,
    Layout,
    Record,
    RecordDelta,
    Store,
    _doctor,
    _engine,
)
from toolroom_archives import make_zip, sha

EXE = ".exe" if sys.platform == "win32" else ""


def _supplied(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    """A store under a data directory, one tool supplied: the data dir, the tool."""
    data = tmp_path / "data"
    store = Store(Home.under(data))
    host = store.host
    files = {
        f"tool-1.0.0/bin/tool{EXE}": b"#!/bin/sh\necho hi\n",
        "tool-1.0.0/README": b"r",
        "tool-1.0.0/doc/a": b"a",
        "tool-1.0.0/doc/b": b"b",
        "tool-1.0.0/doc/c": b"c",
    }
    zipped = make_zip(files, executable=(f"tool-1.0.0/bin/tool{EXE}",))
    url = f"https://origin.test/tool/1.0.0/{host}.zip"
    record = Record(
        "tool",
        kind="download",
        hosts=(host,),
        layout=Layout(
            root="tool-1.0.0", entry_points=(f"bin/tool{EXE}",), paths=("bin",)
        ),
        deltas=(RecordDelta(1, "1.0.0", "", {host: Artifact(url, sha(zipped))}),),
    )
    monkeypatch.setattr(
        _engine, "download", lambda asked: zipped if asked == url else b""
    )
    ensured = store.ensure(record, "1.0.0")
    return data, ensured.tool_dir / "bin" / f"tool{EXE}"


def _offline(asked: str) -> bytes:
    raise OSError(f"offline: {asked}")


def test_without_a_store_there_is_nothing_to_audit(tmp_path: Path) -> None:
    found = _doctor.doctor(data_dir=tmp_path / "data")
    assert [f.what for f in found] == ["views: no tool store here"]
    assert not any(f.found for f in found)


def test_a_damaged_view_is_named_and_the_repair_views_the_tree_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data, tool = _supplied(tmp_path, monkeypatch)
    whole = ["views: every tool's view is whole"]
    assert [f.what for f in _doctor.doctor(data_dir=data)] == whole
    tool.parent.chmod(tool.parent.stat().st_mode | stat.S_IWUSR)
    tool.chmod(tool.stat().st_mode | stat.S_IWUSR)
    tool.unlink()
    # The origin is gone: the mend needs nothing from it.
    monkeypatch.setattr(_engine, "download", _offline)
    found = _doctor.doctor(data_dir=data)
    assert [f.what for f in found] == ["views: tool 1.0.0"]
    assert "file(s) missing: bin/tool" in found[0].found
    assert "fm doctor --fix" in found[0].fix and found[0].repair is not None
    found[0].repair()
    assert tool.exists()
    assert [f.what for f in _doctor.doctor(data_dir=data)] == whole


def test_many_missing_files_are_counted_and_three_named(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data, tool = _supplied(tmp_path, monkeypatch)
    # A view's files are read-only, and Windows refuses to unlink one.
    gone = [tool.parent.parent / "doc" / name for name in "abc"]
    for path in (*gone, tool.parent.parent / "README"):
        path.parent.chmod(path.parent.stat().st_mode | stat.S_IWUSR)
        path.chmod(path.stat().st_mode | stat.S_IWUSR)
        path.unlink()
    found = _doctor.doctor(data_dir=data)
    assert found[0].found.startswith("4 file(s) missing: ")
    assert found[0].found.endswith(" and 1 more")


def test_a_url_is_an_index_wherever_it_is_named(tmp_path: Path) -> None:
    from livery.toolroom import (
        DEFAULT_INDEX,
        CatalogueError,
        index_source,
        is_records,
    )

    assert is_records("https://tools.example/index/") is False
    assert index_source({"index": "https://tools.example/"}, tmp_path) == (
        "https://tools.example/"
    )
    assert index_source({"index": "records"}, tmp_path) == str(tmp_path / "records")
    assert index_source({}, tmp_path) == DEFAULT_INDEX
    with pytest.raises(CatalogueError) as raised:
        index_source({"index": ""}, tmp_path)
    assert raised.value.code == "invalid_config"


def test_doctor_reports_and_repairs_unreadable_store(
    tmp_path: Path,
) -> None:
    # Corrupt strongroom.cbor manifest.
    data2 = tmp_path / "d2"
    h2 = Home.under(data2)
    h2.store.mkdir(parents=True)
    (h2.store / "strongroom.cbor").write_bytes(b"\xa1flayout\x18\x63")
    findings2 = _doctor.doctor(data_dir=data2)
    assert len(findings2) == 1
    assert findings2[0].what == "store"
    assert "unreadable store" in findings2[0].found
    assert findings2[0].repair is not None
    findings2[0].repair()
    assert not h2.store.exists()
    assert [f.what for f in _doctor.doctor(data_dir=data2)] == [
        "views: every tool's view is whole"
    ]


def test_sweeper_covers_absent_dry_run_error_and_normal_sweep(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from livery.strongroom import LockTimeout
    from livery.toolroom import GcReport, _sweep

    data = tmp_path / "sweep_data"
    assert _sweep.sweep(data_dir=data) == ["store: no tool store here; nothing swept"]

    home = Home.under(data)
    home.open_store().close()

    dry = _sweep.sweep(data_dir=data, dry_run=True)
    assert len(dry) == 1 and dry[0].startswith(f"store: gc {home.root}:")
    assert "would reclaim" in dry[0]

    def _busy(
        self: Home, *, dry_run: bool = False, max_age_days: int | None = None
    ) -> GcReport:
        raise LockTimeout("lock busy")

    monkeypatch.setattr(Home, "gc", _busy)
    assert _sweep.sweep(data_dir=data) == ["store: sweep skipped (lock busy)"]

    monkeypatch.setattr(
        Home,
        "gc",
        lambda self, *, dry_run=False, max_age_days=None: GcReport(
            pruned_leases=1,
            kept_leases=2,
            removed_views=1,
            removed_delegated=0,
            swept_objects=3,
            bytes_reclaimed=42,
            compacted_packs=1,
        ),
    )
    assert _sweep.sweep(data_dir=data) == [
        f"store: gc {home.root}: leases pruned=1 kept=2, views removed=1,"
        " delegated removed=0, objects swept=3, packs compacted=1,"
        " reclaimed 42 byte(s)"
    ]
