"""Tests for the piecewise TOML gateway ``livery.workshop._toml``."""

from __future__ import annotations

import os
import sys
import time
import tomllib
from pathlib import Path
from typing import Any

import pytest

from livery.workshop import (
    TOMLDecodeError,
    TomlView,
    clear_toml_cache,
    open_toml,
    parse_toml_text,
    read_toml_section,
)
from livery.workshop._toml import (
    _MAX_CACHE_ENTRIES,
    _RACY_MTIME_WINDOW_NS,
    _TOML_CACHE,
    extract_dotted_toml,
)


def test_extract_dotted_toml_resolves_nested_and_quoted_dotted_keys() -> None:
    """Dotted key extraction resolves nested tables and quoted literal-dot keys."""
    data: dict[str, Any] = {
        "workspace": {"package-roots": ["packages"], "extensions": ["python"]},
        "project": {"entry-points": {"pytest11": {"layout": "pkg:mod"}}},
        "queries": {"python.test.runner": {"level": "workspace"}},
    }
    assert extract_dotted_toml(data, "") == (True, data)
    assert extract_dotted_toml(data, "workspace.package-roots") == (
        True,
        ["packages"],
    )
    assert extract_dotted_toml(data, "project.entry-points.pytest11") == (
        True,
        {"layout": "pkg:mod"},
    )
    assert extract_dotted_toml(data, "queries.python.test.runner.level") == (
        True,
        "workspace",
    )
    assert extract_dotted_toml(data, "queries.python.test.missing") == (False, None)
    assert extract_dotted_toml(data, "workspace.package-roots.sub") == (False, None)
    assert extract_dotted_toml(data, "absent") == (False, None)


def test_toml_view_emits_audit_events_and_clones_mutable_containers(
    tmp_path: Path,
) -> None:
    """Indexing, ``section()``, and materialisation emit ``livery.piece.*`` events."""
    events: list[tuple[str, tuple[Any, ...]]] = []

    def _hook(event: str, args: tuple[Any, ...]) -> None:
        if event.startswith("livery.piece."):
            events.append((event, args))

    sys.addaudithook(_hook)
    target = tmp_path / "workshop.toml"
    target.write_text(
        '[workspace]\npackage-roots = ["packages"]\n\n[forge]\nprovider = "gitea"\n',
        encoding="utf-8",
    )
    resolved = os.path.realpath(target)
    clear_toml_cache()
    events.clear()

    view = open_toml(target)
    assert view.path == Path(resolved)
    assert view.prefix == ""
    assert "TomlView(" in repr(view)
    assert ("livery.piece.begin", (resolved,)) in events
    assert ("livery.piece.end", (resolved,)) in events

    events.clear()
    roots = view["workspace"]["package-roots"]
    assert roots == ["packages"]
    roots.append("mutated")
    assert view["workspace"]["package-roots"] == ["packages"]
    assert ("livery.piece.subtable", (resolved, "workspace")) in events
    assert ("livery.piece.read", (resolved, "workspace.package-roots")) in events

    events.clear()
    with pytest.raises(KeyError):
        _ = view["missing"]
    assert ("livery.piece.read", (resolved, "missing")) in events

    events.clear()
    assert view.get("missing", "fallback") == "fallback"
    assert ("livery.piece.read", (resolved, "missing")) in events
    sub = view.get("forge")
    assert isinstance(sub, TomlView)
    assert sub.prefix == "forge"
    assert sub.to_dict() == {"provider": "gitea"}
    assert ("livery.piece.read", (resolved, "forge")) in events

    events.clear()
    non_str: object = 42
    assert non_str not in view
    non_str_any: Any = 42
    assert view.get(non_str_any, "non-str-default") == "non-str-default"
    assert "absent" not in view
    assert "workspace" in view
    assert "provider" in sub
    assert ("livery.piece.read", (resolved, "absent")) in events
    assert ("livery.piece.subtable", (resolved, "workspace")) in events
    assert ("livery.piece.read", (resolved, "forge.provider")) in events

    events.clear()
    assert view.section("forge.provider") == "gitea"
    assert view.section("forge.absent", "none") == "none"
    assert ("livery.piece.read", (resolved, "forge.provider")) in events
    assert ("livery.piece.read", (resolved, "forge.absent")) in events

    events.clear()
    assert view.section("") == {
        "workspace": {"package-roots": ["packages"]},
        "forge": {"provider": "gitea"},
    }
    assert list(view) == ["workspace", "forge"]
    assert len(view) == 2
    assert bool(view) is True
    assert events.count(("livery.piece.whole", (resolved,))) == 5

    in_mem = TomlView({"k": "v"})
    assert in_mem.path is None
    assert in_mem["k"] == "v"
    assert in_mem.to_dict() == {"k": "v"}


def test_open_toml_cache_hits_invalidates_on_edit_and_evicts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Stat-keyed cache parses once per ``(realpath, size, mtime_ns)`` and evicts."""
    clear_toml_cache()
    target = tmp_path / "pyproject.toml"
    target.write_text('[project]\nname = "alpha"\n', encoding="utf-8")

    parse_calls = 0
    real_loads = tomllib.loads

    def _counting_loads(text: str) -> dict[str, Any]:
        nonlocal parse_calls
        parse_calls += 1
        return real_loads(text)

    monkeypatch.setattr(tomllib, "loads", _counting_loads)

    assert read_toml_section(target, "project.name") == "alpha"
    assert read_toml_section(target, "project.name") == "alpha"
    assert parse_calls == 1

    target.write_text('[project]\nname = "bravo-updated"\n', encoding="utf-8")
    assert read_toml_section(target, "project.name") == "bravo-updated"
    assert parse_calls == 2

    assert read_toml_section(tmp_path / "missing.toml", "project.name", "d") == "d"
    assert parse_toml_text("[a]\nb = 1\n") == {"a": {"b": 1}}

    bad = tmp_path / "broken.toml"
    bad.write_text("[unclosed\n", encoding="utf-8")
    with pytest.raises(TOMLDecodeError):
        open_toml(bad)

    clear_toml_cache()
    for idx in range(_MAX_CACHE_ENTRIES):
        _TOML_CACHE[(f"/synthetic/{idx}.toml", 1, idx)] = (False, b"", {})
    assert len(_TOML_CACHE) == _MAX_CACHE_ENTRIES
    fresh = tmp_path / "fresh.toml"
    fresh.write_text("x = 1\n", encoding="utf-8")
    assert open_toml(fresh)["x"] == 1
    assert len(_TOML_CACHE) == 1

    real_read = Path.read_text

    def _custom_read(self: Path, *args: Any, **kwargs: Any) -> str:
        return real_read(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", _custom_read)
    assert open_toml(fresh)["x"] == 1


def test_open_toml_latched_racy_mtime_guard_prevents_stale_same_tick_reads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Latched 50ms racy-mtime guard catches same-tick overwrites after preemption."""
    clear_toml_cache()
    target = tmp_path / "workshop.toml"
    v1 = '[project]\nname = "alpha"\n'
    v2 = '[project]\nname = "bravo"\n'
    assert len(v1.encode("utf-8")) == len(v2.encode("utf-8"))

    tick_ns = 1_700_000_000_000_000_000
    clock_ns = tick_ns + 5_000_000  # +5ms (< 50ms racy window)
    monkeypatch.setattr(time, "time_ns", lambda: clock_ns)

    parse_calls = 0
    real_loads = tomllib.loads

    def _counting_loads(text: str) -> dict[str, Any]:
        nonlocal parse_calls
        parse_calls += 1
        return real_loads(text)

    monkeypatch.setattr(tomllib, "loads", _counting_loads)

    target.write_bytes(v1.encode("utf-8"))
    os.utime(target, ns=(tick_ns, tick_ns))

    # Initial read within 50ms of mtime latches cached_racy = True.
    assert read_toml_section(target, "project.name") == "alpha"
    assert parse_calls == 1
    st = target.stat()
    key = (os.path.realpath(target), st.st_size, st.st_mtime_ns)
    assert _TOML_CACHE[key][0] is True

    # Same-tick read with unchanged bytes verifies bytes without calling tomllib.loads
    # and keeps cached_racy = True while still inside the 50ms window.
    clock_ns = tick_ns + 10_000_000  # +10ms (< 50ms)
    assert read_toml_section(target, "project.name") == "alpha"
    assert parse_calls == 1
    assert _TOML_CACHE[key][0] is True

    # Same-tick, same-size overwrite happens before the kernel clock advances,
    # followed by >50ms worker preemption (clock jumps to +200ms).
    target.write_bytes(v2.encode("utf-8"))
    os.utime(target, ns=(tick_ns, tick_ns))
    clock_ns = tick_ns + _RACY_MTIME_WINDOW_NS + 150_000_000  # +200ms (> 50ms)

    # Because cached_racy was latched True on entry creation, open_toml re-reads
    # bytes, detects the overwrite, re-parses v2, and unlatches cached_racy to False.
    assert read_toml_section(target, "project.name") == "bravo"
    assert parse_calls == 2
    assert _TOML_CACHE[key][0] is False

    # Subsequent reads hit the unlatched entry with zero file opens or parses.
    assert read_toml_section(target, "project.name") == "bravo"
    assert parse_calls == 2

    # Unchanged racy entry also upgrades cached_racy -> False without re-parsing
    # once wall clock advances past the 50ms window.
    clear_toml_cache()
    clock_ns = tick_ns + 2_000_000  # +2ms (< 50ms)
    assert read_toml_section(target, "project.name") == "bravo"
    assert parse_calls == 3
    assert _TOML_CACHE[key][0] is True

    clock_ns = tick_ns + _RACY_MTIME_WINDOW_NS + 10_000_000  # +60ms (> 50ms)
    assert read_toml_section(target, "project.name") == "bravo"
    assert parse_calls == 3
    assert _TOML_CACHE[key][0] is False


def test_lower_layer_footman_and_toolroom_piece_audit_brackets(tmp_path: Path) -> None:
    """``livery.footman`` and ``livery.toolroom`` emit ``livery.piece.*`` brackets."""
    import livery.footman as footman
    import livery.toolroom as toolroom

    root = tmp_path / "repo"
    root.mkdir()
    (root / "workshop.toml").write_text(
        '[workspace]\npackage-roots = ["packages"]\n\n[toolroom]\n',
        encoding="utf-8",
    )
    (root / "pyproject.toml").write_text(
        '[project]\nname = "demo-root"\n\n[tool.footman]\n',
        encoding="utf-8",
    )
    events: list[tuple[str, tuple[Any, ...]]] = []

    def _hook(event: str, args: tuple[Any, ...]) -> None:
        if event.startswith("livery.piece."):
            events.append((event, args))

    (root / ".git").mkdir()
    (root / "tasks.py").write_text("", encoding="utf-8")
    sys.addaudithook(_hook)
    events.clear()
    assert toolroom.read_table(root) == {}
    _ = footman.project_builtins(root)
    assert (
        footman.App().run(
            [f"-C={root}", f"--config={root / 'pyproject.toml'}", "--list"]
        )
        == 0
    )
    read_keys = {
        (Path(str(args[0])).name, str(args[1]))
        for ev, args in events
        if ev == "livery.piece.read" and len(args) >= 2
    }
    assert ("workshop.toml", "toolroom") in read_keys
    assert ("pyproject.toml", "tool.footman") in read_keys
    assert ("pyproject.toml", "project.dependencies") in read_keys
    assert ("pyproject.toml", "dependency-groups") in read_keys
