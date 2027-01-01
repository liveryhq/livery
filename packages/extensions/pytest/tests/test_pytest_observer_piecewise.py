"""Tests for ``livery.piece.*`` audit observation and narrow TOML footprints."""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

import livery.footman as footman
from extensions_pytest_host import (
    _bind_pytest_sdk_host as _bind_pytest_sdk_host,
)
from livery.extensions.pytest import _layout, _observer
from livery.workshop._footprint import (
    ItemReadSet,
    footprint_matches,
    workspace_piece_digesters,
)
from livery.workshop._sdk_host import bind_workshop_host
from livery.workshop_sdk import (
    PieceDigester,
    open_toml,
    read_toml_file,
)


def _fresh_observer(root: Path, out_dir: Path) -> _observer._ProcessObserver:
    out_dir.mkdir(parents=True, exist_ok=True)
    return _observer._ProcessObserver(root=root, out_dir=out_dir)


def test_piecewise_open_toml_records_narrow_piece_and_survives_unrelated_edit(
    tmp_path: Path,
) -> None:
    """``open_toml(wt)['workspace']['package-roots']`` records only that piece."""
    root = tmp_path / "repo"
    root.mkdir()
    wt = root / "workshop.toml"
    wt.write_text(
        '[workspace]\npackage-roots = ["packages"]\n\n[forge]\nprovider = "gitea"\n',
        encoding="utf-8",
    )
    item = root / "tests" / "test_sample.py"
    item.parent.mkdir()
    item.write_text("def test_ok():\n    pass\n", encoding="utf-8")

    out_dir = tmp_path / "obs"
    obs = _fresh_observer(root, out_dir)
    resolved = os.path.realpath(wt)

    obs.audit("livery.piece.begin", (resolved,))
    obs.audit("open", (resolved, "rb", 0))
    obs.audit("livery.piece.end", (resolved,))
    obs.audit("livery.piece.subtable", (resolved, "workspace"))
    obs.audit("livery.piece.read", (resolved, "workspace.package-roots"))
    obs.flush()

    raw = _observer.collect_raw_reads(out_dir, root, "tests/test_sample.py")
    assert not raw.unrecorded
    assert "workshop.toml" not in raw.files
    assert list(raw.pieces) == [("workshop.toml", "workspace.package-roots")]

    rs = ItemReadSet(
        files=raw.files,
        absent=raw.absent,
        dirs=raw.dirs,
        pieces=raw.pieces,
    )
    digesters = workspace_piece_digesters(root)
    wt.write_text(
        '[workspace]\npackage-roots = ["packages"]\n\n[forge]\nprovider = "github"\n',
        encoding="utf-8",
    )
    assert footprint_matches(rs, root, digesters=digesters) == (True, "")

    wt.write_text(
        '[workspace]\npackage-roots = ["crates"]\n\n[forge]\nprovider = "github"\n',
        encoding="utf-8",
    )
    assert footprint_matches(rs, root, digesters=digesters) == (
        False,
        "workshop.toml#workspace.package-roots",
    )


def test_piece_promotion_and_coexistence_with_raw_whole_file_reads(
    tmp_path: Path,
) -> None:
    """Zero-piece opens, ``piece.whole``, unconsumed subtables, and raw reads work."""
    root = tmp_path / "repo"
    root.mkdir()
    a = root / "a.toml"
    b = root / "b.toml"
    c = root / "c.toml"
    d = root / "d.toml"
    for path in (a, b, c, d):
        path.write_text('[workspace]\nname = "x"\n', encoding="utf-8")
    item = root / "test_x.py"
    item.write_text("pass\n", encoding="utf-8")

    out_dir = tmp_path / "obs"
    obs = _fresh_observer(root, out_dir)

    # a.toml: piece.begin/end with zero piece.read events -> promoted to files
    res_a = os.path.realpath(a)
    obs.audit("livery.piece.begin", (res_a,))
    obs.audit("open", (res_a, "rb", 0))
    obs.audit("livery.piece.end", (res_a,))

    # b.toml: piece.read AND piece.whole -> promoted to files (not pieces in RawReads)
    res_b = os.path.realpath(b)
    obs.audit("livery.piece.begin", (res_b,))
    obs.audit("livery.piece.end", (res_b,))
    obs.audit("livery.piece.read", (res_b, "workspace.name"))
    obs.audit("livery.piece.whole", (res_b,))

    # c.toml: subtable accessed without child read -> recorded as subtable piece
    res_c = os.path.realpath(c)
    obs.audit("livery.piece.begin", (res_c,))
    obs.audit("livery.piece.end", (res_c,))
    obs.audit("livery.piece.subtable", (res_c, "workspace"))

    # d.toml: read via piece.begin/read first, then read raw via open() -> whole file!
    res_d = os.path.realpath(d)
    obs.audit("livery.piece.begin", (res_d,))
    obs.audit("open", (res_d, "rb", 0))
    obs.audit("livery.piece.end", (res_d,))
    obs.audit("livery.piece.read", (res_d, "workspace.name"))
    obs.audit("open", (res_d, "r", 0))

    # External path outside root during piece.begin/open/read/whole is ignored.
    outside = tmp_path / "outside.toml"
    outside.write_text("x = 1\n", encoding="utf-8")
    res_out = os.path.realpath(outside)
    obs.audit("livery.piece.begin", (res_out,))
    obs.audit("open", (res_out, "rb", 0))
    obs.audit("livery.piece.end", (res_out,))
    obs.audit("livery.piece.read", (res_out, "x"))
    obs.audit("livery.piece.whole", (res_out,))

    # Defensive malformed audit tuples do not crash or poison state.
    obs.audit("livery.piece.begin", ())
    obs.audit("livery.piece.end", ())
    obs.audit("livery.piece.begin", ("",))
    obs.audit("livery.piece.end", ())
    obs.audit("livery.piece.read", ("only-one",))
    obs.audit("livery.piece.read", (res_c, ""))
    obs.audit("livery.piece.read", ("", "workspace"))
    obs.audit("livery.piece.whole", ())
    obs.audit("livery.piece.whole", ("",))

    obs.flush()
    raw = _observer.collect_raw_reads(out_dir, root, "test_x.py")
    assert not raw.unrecorded
    assert "a.toml" in raw.files
    assert "b.toml" in raw.files
    assert "d.toml" in raw.files
    assert "c.toml" not in raw.files
    assert list(raw.pieces) == [("c.toml", "workspace")]


def test_piece_only_file_mid_test_mutation_marks_unrecorded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Mutating, deleting, or corrupting piece-only traces handles every edge case."""
    import json

    root = tmp_path / "repo"
    root.mkdir()
    wt = root / "workshop.toml"
    wt.write_text('[workspace]\nname = "before"\n', encoding="utf-8")
    (root / "test_m.py").write_text("pass\n", encoding="utf-8")

    out_dir = tmp_path / "obs"
    obs = _fresh_observer(root, out_dir)
    res_wt = os.path.realpath(wt)
    obs.audit("livery.piece.begin", (res_wt,))
    obs.audit("livery.piece.end", (res_wt,))
    obs.audit("livery.piece.read", (res_wt, "workspace.name"))
    obs.audit("livery.piece.read", (res_wt, "workspace.other"))
    obs.flush()

    # Multi-piece check on unchanged file hits checked_piece_stats fast branch.
    clean = _observer.collect_raw_reads(out_dir, root, "test_m.py")
    assert not clean.unrecorded
    assert len(clean.pieces) == 2

    wt.write_text('[workspace]\nname = "mutated-after-flush"\n', encoding="utf-8")
    raw = _observer.collect_raw_reads(out_dir, root, "test_m.py")
    assert raw.unrecorded

    # Deleted after being statted -> unrecorded; missing without stat -> absent;
    # ignored path & malformed piece tuple & unreadable piece handled cleanly.
    wt.unlink()
    raw_deleted = _observer.collect_raw_reads(out_dir, root, "test_m.py")
    assert raw_deleted.unrecorded

    (root / "nostat.toml").write_text("x = 1\n", encoding="utf-8")
    out_edge = tmp_path / "obs-edge"
    out_edge.mkdir()
    (out_edge / "proc-1-0.json").write_text(
        json.dumps(
            {
                "files": ["test_m.py"],
                "pieces": [
                    ["ghost.toml", "workspace.name"],
                    ["nostat.toml", "x"],
                    [".pytest_cache/ign.toml", "x"],
                    ["bad-entry"],
                    ["unreadable.toml", "x"],
                ],
                "pid": 1,
                "ppid": 0,
            }
        ),
        encoding="utf-8",
    )
    (out_edge / "alive-1-0.flag").write_text("1", encoding="utf-8")

    def _as(toml: PieceDigester) -> None:
        monkeypatch.setattr(
            "livery.workshop._footprint.workspace_piece_digesters",
            lambda _root: {".toml": toml},
        )

    _as(lambda _r, p, _k, _c: "unreadable" if p == "unreadable.toml" else "ok")
    with bind_workshop_host(root):
        raw_edge = _observer.collect_raw_reads(out_edge, root, "test_m.py")
    assert "ghost.toml" in raw_edge.absent
    (root / "unreadable.toml").write_text("x = 1\n", encoding="utf-8")
    _as(lambda _r, _p, _k, _c: "unreadable")
    with bind_workshop_host(root):
        raw_unread = _observer.collect_raw_reads(out_edge, root, "test_m.py")
    assert raw_unread.unrecorded


def test_lower_layer_and_layout_piece_brackets_emit_narrow_pieces(
    tmp_path: Path,
) -> None:
    """``footman``, ``toolroom``, and ``pytest._layout`` emit ``livery.piece.*``."""
    root = tmp_path / "repo"
    pkg = root / "packages" / "demo"
    pkg.mkdir(parents=True)
    (root / "workshop.toml").write_text(
        '[workspace]\npackage-roots = ["packages"]\n\n[toolroom]\n',
        encoding="utf-8",
    )
    (root / "pyproject.toml").write_text(
        '[project]\nname = "demo-root"\ndependencies = []\n\n[tool.footman]\n',
        encoding="utf-8",
    )
    (pkg / "pyproject.toml").write_text(
        '[project]\nname = "demo"\ndependencies = ["click"]\n',
        encoding="utf-8",
    )

    events: list[tuple[str, tuple[object, ...]]] = []

    def _hook(event: str, args: tuple[object, ...]) -> None:
        if event.startswith("livery.piece."):
            events.append((event, args))

    sys.addaudithook(_hook)
    events.clear()

    assert _layout._raw_package_roots(root) == ("packages",)
    assert _layout._manifest_has_dependencies(pkg) is True
    _ = footman.project_builtins(root)
    _ = open_toml(root / "workshop.toml")["workspace"]["package-roots"]
    assert read_toml_file(root / "workshop.toml", "workspace.package-roots") == [
        "packages"
    ]

    read_keys = {
        (Path(str(args[0])).name, str(args[1]))
        for ev, args in events
        if ev == "livery.piece.read" and len(args) >= 2
    }
    assert ("workshop.toml", "workspace.package-roots") in read_keys
    assert ("pyproject.toml", "project.dependencies") in read_keys
    assert ("pyproject.toml", "dependency-groups") in read_keys
