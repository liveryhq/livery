"""Tests for generic ``env`` resolution mode across lock, graph, store, and toolenv."""

from __future__ import annotations

import platform
import sys
from pathlib import Path

import pytest

from livery.strongroom import digest_of
from livery.toolroom.env import (
    Catalogue,
    Graph,
    Home,
    Lock,
    Locked,
    LockError,
    Record,
    RecordDelta,
    Requirement,
    Store,
    StoreError,
    Surface,
    Toolenv,
    ToolenvError,
    ToolReceipt,
    _engine,
    host_key,
    receipt_gap,
    resolve_lock,
    with_graphs,
)

HERE = host_key(platform.system(), platform.machine())
HOSTS = ("linux-x64", "macos-arm", "windows-x64")
LOCK_HOSTS = HOSTS if HERE in HOSTS else (*HOSTS, HERE)


def _exe(name: str) -> str:
    return f"{name}.exe" if sys.platform == "win32" else name


def _surface() -> Surface:
    return Surface(
        ("Linux",),
        1,
        "A tool.",
        {
            "": {
                "help": "",
                "wraps": False,
                "positional": "any",
                "lead": "",
                "options": {},
            }
        },
    )


def _deltas(*versions: str) -> tuple[RecordDelta, ...]:
    first = _surface()
    return tuple(
        RecordDelta(
            seq,
            ver,
            f"2026-0{seq}-01",
            surface=first if seq == 1 else Surface(("Linux",), 1),
        )
        for seq, ver in enumerate(versions, start=1)
    )


def _catalogue(tmp_path: Path, *records: Record) -> Catalogue:
    rec_dir = tmp_path / "records"
    for record in records:
        record.save(rec_dir)
    return Catalogue.of_records(rec_dir, source="records")


def test_lock_toml_roundtrip_and_refusals_for_env_entries() -> None:
    """``env = true`` round-trips in canonical TOML and refuses bad types or graphs."""
    lock = Lock(
        LOCK_HOSTS,
        {
            "pytest": Locked("9.1.1", source="records", env=True),
            "ruff": Locked("0.17.6", source="records"),
        },
    )
    rendered = lock.to_toml()
    assert "env = true\n" in rendered
    assert "[tools.pytest.graph]" not in rendered
    assert Lock.loads(rendered) == lock

    bad_bool = rendered.replace("env = true", 'env = "yes"')
    with pytest.raises(LockError, match=r"pytest: `env` is 'yes', not true or false"):
        Lock.loads(bad_bool)

    pylock = 'lock-version = "1.0"\n'
    digest = str(digest_of(pylock.encode("utf-8")))
    with_graph = (
        rendered
        + f'\n[tools.pytest.graph]\nformat = "pylock"\ndigest = "{digest}"\n'
        + f"content = '''\n{pylock}'''\n"
    )
    with pytest.raises(
        LockError, match=r"pytest: `env = true` cannot carry a `graph` table"
    ):
        Lock.loads(with_graph)


def test_resolve_lock_env_tools_mapping_iterable_floors_and_optional(
    tmp_path: Path,
) -> None:
    """``resolve_lock`` syncs versions from ``env_tools``, checks floors, and skips graphs."""
    cat = _catalogue(
        tmp_path,
        Record(
            "pytest",
            kind="pypi",
            deltas=_deltas("9.0.0", "9.1.1"),
        ),
        Record(
            "coverage",
            kind="pypi",
            deltas=_deltas("7.16.2"),
        ),
    )

    # Mapping with explicit version ahead of the catalogue still pins to env version.
    resolved = resolve_lock(
        cat,
        [
            Requirement.parse("pytest>=9.0", site="step test.pytest"),
            Requirement.parse("coverage?", site="workshop.toml"),
        ],
        hosts=LOCK_HOSTS,
        env_tools={"pytest": "9.9.0", "coverage": "7.16.2"},
    )
    assert resolved.tools["pytest"] == Locked(
        "9.9.0", source="records", env=True, optional=False
    )
    assert resolved.tools["coverage"] == Locked(
        "7.16.2", source="records", env=True, optional=True
    )

    # Iterable form (or empty version) falls back to catalogue version with env=True.
    fallback = resolve_lock(
        cat,
        [Requirement.parse("pytest", site="step test.pytest")],
        hosts=LOCK_HOSTS,
        env_tools=("pytest",),
    )
    assert fallback.tools["pytest"] == Locked("9.1.1", source="records", env=True)

    # Required env version below declared floor raises LockError naming site.
    with pytest.raises(
        LockError,
        match=r"pytest: environment version 8\.3\.5 does not satisfy pytest>=9\.0",
    ):
        resolve_lock(
            cat,
            [Requirement.parse("pytest>=9.0", site="step test.pytest")],
            hosts=LOCK_HOSTS,
            env_tools={"pytest": "8.3.5"},
        )

    # Optional env version below floor leaves the tool out with a note.
    opt_low = resolve_lock(
        cat,
        [Requirement.parse("pytest?>=9.0", site="workshop.toml")],
        hosts=LOCK_HOSTS,
        env_tools={"pytest": "8.3.5"},
    )
    assert "pytest" not in opt_low.tools
    assert any("environment version 8.3.5 does not satisfy" in n for n in opt_low.notes)

    # with_graphs never resolves graphs for env-mode tools and drops any kept graph.
    pylock = 'lock-version = "1.0"\n'
    old_graph = Graph("pylock", digest_of(pylock.encode("utf-8")), pylock, by="uv 0.13")
    kept = Lock(LOCK_HOSTS, {"pytest": Locked("9.9.0", graph=old_graph)})
    called: list[str] = []

    def _never_resolve(*args: object, **kwargs: object) -> tuple[Graph | None, str]:
        called.append(str(args))
        raise AssertionError("with_graphs must not resolve graphs for env tools")

    updated, notes = with_graphs(resolved, cat, kept=kept, resolver=_never_resolve)
    assert called == []
    assert notes == []
    assert updated.tools["pytest"].graph is None
    assert updated.tools["coverage"].graph is None


def test_store_supply_env_and_find_in_env_bin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``Store.supply`` in ``env`` mode probes ``env_bin`` and creates zero store dirs."""
    home = Home(tmp_path / "home")
    store = Store(home, host=HERE, offline=True)

    # Missing directory and missing env_bin errors.
    assert _engine.find_in_env_bin(tmp_path / "nope", "pytest") is None
    with pytest.raises(StoreError, match="no environment bin directory"):
        store.supply("pytest", "env", "9.1.1", env_bin=None)

    env_bin = tmp_path / "venv-bin"
    env_bin.mkdir()
    with pytest.raises(StoreError, match="not in"):
        store.supply("pytest", "env", "9.1.1", env_bin=env_bin)

    # Exact match, hyphenated underscore match, and package-alias match.
    pytest_exe = env_bin / _exe("pytest")
    pytest_exe.write_text("#!/bin/sh\n", encoding="utf-8")
    hyphen_exe = env_bin / _exe("clang-format")
    hyphen_exe.write_text("#!/bin/sh\n", encoding="utf-8")
    pkg_exe = env_bin / _exe("alt-tool")
    pkg_exe.write_text("#!/bin/sh\n", encoding="utf-8")

    assert _engine.find_in_env_bin(env_bin, "pytest") == pytest_exe
    assert _engine.find_in_env_bin(env_bin, "clang_format") == hyphen_exe
    assert _engine.find_in_env_bin(env_bin, "mytool", package="alt-tool") == pkg_exe
    assert _engine.find_in_env_bin(env_bin, "missing_tool", package="absent") is None

    # Version floor failure and empty version handling.
    monkeypatch.setattr(_engine, "read_version", lambda argv: "pytest 8.3.5")
    with pytest.raises(StoreError, match=r"reports 8\.3\.5, below the floor 9\.0"):
        store.supply("pytest", "env", "9.1.1", min_version="9.0", env_bin=env_bin)

    monkeypatch.setattr(_engine, "read_version", lambda argv: "")
    with pytest.raises(StoreError, match=r"reports no version, below the floor 9\.0"):
        store.supply("pytest", "env", "9.1.1", min_version="9.0", env_bin=env_bin)

    # Empty reported version without floor falls back to locked version.
    unprinted = store.supply("pytest", "env", "9.1.1", env_bin=env_bin)
    assert unprinted.version == "9.1.1"
    assert unprinted.answered == ""

    # Reported version overrides locked version and creates zero directories under home.
    monkeypatch.setattr(_engine, "read_version", lambda argv: "pytest 9.1.1")
    ensured = store.supply("pytest", "env", "9.0.0", min_version="9.0", env_bin=env_bin)
    assert ensured.version == "9.1.1"
    assert ensured.answered == "9.1.1"
    assert ensured.installed is False
    assert ensured.tool_dir == env_bin
    assert not home.uv.exists()
    assert not home.tools.exists()


def test_toolenv_env_mode_lifecycle_caching_gaps_and_checks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``Toolenv`` creates, stat-caches, checks, and validates ``env``-mode receipts."""
    cat = _catalogue(
        tmp_path,
        Record(
            "pytest",
            kind="pypi",
            deltas=_deltas("9.1.1", "9.2.0"),
        ),
    )
    home = Home(tmp_path / "home")
    project = tmp_path / "project"
    project.mkdir()
    toolenv = Toolenv.for_project(project)
    env_bin = project / ".venv" / ("Scripts" if sys.platform == "win32" else "bin")
    env_bin.mkdir(parents=True)
    pytest_exe = env_bin / _exe("pytest")
    pytest_exe.write_text("#!/bin/sh\necho pytest 9.1.1\n", encoding="utf-8")

    monkeypatch.setattr(_engine, "read_version", lambda argv: "pytest 9.1.1")
    lock = Lock((HERE,), {"pytest": Locked("9.1.1", source="records", env=True)})

    # First create probes env_bin, writes env receipt, touches zero toolroom/uv/ dirs.
    done = toolenv.create(
        lock,
        cat,
        home=home,
        floors={"pytest": ("9.0", "python.dev-group")},
        env_bin=env_bin,
    )
    assert len(done) == 1
    receipt = done[0].receipt
    assert receipt is not None
    assert receipt.source == "env"
    assert receipt.kind == "env"
    assert receipt.mode == "none"
    assert receipt.version == "9.1.1"
    assert receipt.answered == "9.1.1"
    assert receipt.tool_dir == str(env_bin)
    assert receipt.paths == ()
    assert receipt.stamp["path"] == str(pytest_exe)
    assert done[0].installed is False
    assert not home.uv.exists()
    assert toolenv.check(lock, host=HERE) == {"pytest": ""}

    # Second create reuses fresh env receipt via stat cache without probing.
    monkeypatch.setattr(
        _engine,
        "read_version",
        lambda argv: (_ for _ in ()).throw(AssertionError("should not probe")),
    )
    cached = toolenv.create(
        lock,
        cat,
        home=home,
        floors={"pytest": ("9.0", "python.dev-group")},
        env_bin=env_bin,
    )
    assert cached[0].receipt == receipt

    # Cache misses cleanly when floor rises, env_bin moves, version bumps, or receipt corrupts.
    assert toolenv._fresh_env_receipt("pytest", "9.1.1", None, "") is None
    assert toolenv._fresh_env_receipt("pytest", "9.1.1", tmp_path / "other", "") is None
    assert toolenv._fresh_env_receipt("pytest", "9.2.0", env_bin, "") is None
    assert toolenv._fresh_env_receipt("pytest", "9.1.1", env_bin, "9.5") is None

    # Modifying the env binary invalidates both check() and _fresh_env_receipt().
    pytest_exe.write_text("#!/bin/sh\necho pytest 9.2.0 updated\n", encoding="utf-8")
    assert toolenv._fresh_env_receipt("pytest", "9.1.1", env_bin, "") is None
    check_changed = toolenv.check(lock, host=HERE)
    assert check_changed == {"pytest": "env binary changed since receipt was written"}

    # Updating lock + re-running create re-probes and updates the receipt.
    monkeypatch.setattr(_engine, "read_version", lambda argv: "pytest 9.2.0")
    lock_v2 = Lock((HERE,), {"pytest": Locked("9.2.0", source="records", env=True)})
    updated = toolenv.create(lock_v2, cat, home=home, env_bin=env_bin)
    assert updated[0].receipt is not None
    assert updated[0].receipt.version == "9.2.0"
    assert toolenv.check(lock_v2, host=HERE) == {"pytest": ""}

    # Source mismatch checks (env receipt vs store lock, store receipt vs env lock).
    store_lock = Lock((HERE,), {"pytest": Locked("9.2.0", source="records", env=False)})
    assert toolenv.check(store_lock, host=HERE) == {
        "pytest": "receipt is from env, lock requires store"
    }
    store_receipt = ToolReceipt(
        "pytest", "9.2.0", HERE, "pypi", "path", tool_dir=str(env_bin), source="store"
    )
    store_receipt.save(toolenv.receipts_dir / "pytest.json")
    assert toolenv._fresh_env_receipt("pytest", "9.2.0", env_bin, "") is None
    assert toolenv.check(lock_v2, host=HERE) == {
        "pytest": "receipt is from store, lock requires env"
    }

    # Corrupt receipt returns None from _fresh_env_receipt.
    (toolenv.receipts_dir / "pytest.json").write_text("{bad", encoding="utf-8")
    assert toolenv._fresh_env_receipt("pytest", "9.2.0", env_bin, "") is None

    # Floor failure under strict=True and strict=False names the site.
    monkeypatch.setattr(_engine, "read_version", lambda argv: "pytest 8.0.0")
    with pytest.raises(ToolenvError, match=r"python\.dev-group requires pytest>=9\.0"):
        toolenv.create(
            lock_v2,
            cat,
            home=home,
            floors={"pytest": ("9.0", "python.dev-group")},
            env_bin=env_bin,
        )
    soft = toolenv.create(
        lock_v2,
        cat,
        home=home,
        strict=False,
        floors={"pytest": ("9.0", "python.dev-group")},
        env_bin=env_bin,
    )
    assert soft[0].receipt is None and "python.dev-group" in soft[0].failure

    # receipt_gap edge cases for source == "env".
    no_dir = ToolReceipt("pytest", "9.2.0", HERE, "env", "none", source="env")
    assert "env directory (unset)" in receipt_gap("pytest", no_dir)
    missing_dir = ToolReceipt(
        "pytest",
        "9.2.0",
        HERE,
        "env",
        "none",
        tool_dir=str(tmp_path / "gone"),
        source="env",
    )
    assert "env directory" in receipt_gap("pytest", missing_dir)
    unstamped_ok = ToolReceipt(
        "pytest", "9.2.0", HERE, "env", "none", tool_dir=str(env_bin), source="env"
    )
    assert receipt_gap("pytest", unstamped_ok) == ""
    pytest_exe.unlink()
    assert "is not in" in receipt_gap("pytest", unstamped_ok)
    assert "env binary" in receipt_gap("pytest", updated[0].receipt)
