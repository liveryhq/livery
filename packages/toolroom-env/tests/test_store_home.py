"""The home: its directories, a store opened twice, another layout refused."""

from __future__ import annotations

from pathlib import Path

import pytest

from livery.strongroom import ManifestError
from livery.toolroom.env import TOOLS, URLS, Home


def test_a_home_whose_store_is_another_layout_is_refused(tmp_path: Path) -> None:
    home = Home(tmp_path / "home")
    home.store.mkdir(parents=True)
    (home.store / "strongroom.cbor").write_bytes(b"\xa1flayout\x18\x63")
    with pytest.raises(ManifestError):
        home.open_store()


def test_the_home_lays_out_its_directories_and_opens_its_store_twice(
    tmp_path: Path,
) -> None:
    home = Home(tmp_path / "home")
    assert home.tools == home.root / "tools"
    assert home.tool_dir("bun", "1.3.14") == home.root / "tools" / "bun@1.3.14"
    assert home.uv == home.root / "uv" and home.npm == home.root / "npm"
    assert home.dotnet == home.root / "dotnet"
    first = home.open_store()
    assert (home.store / "strongroom.cbor").is_file()
    assert set(first.namespaces) >= {TOOLS, URLS}
    assert first.namespaces[TOOLS].mutation == "volatile"
    assert first.namespaces[URLS].mutation == "volatile"
    second = home.open_store()
    assert second.root == first.root


def test_home_drop_unseals_views_and_respects_all_and_dry_run(tmp_path: Path) -> None:
    import os

    home = Home(tmp_path / "home")
    assert home.drop() == ()

    # Populate store, sealed 0o555 view, indexes, locks, delegated caches, and envs.
    home.open_store().close()
    sealed_dir = home.tools / "tea@1.0.0" / "bin"
    sealed_dir.mkdir(parents=True)
    exe = sealed_dir / "tea"
    exe.write_bytes(b"#!/bin/sh\n")
    if os.name == "posix":
        exe.chmod(0o555)
        sealed_dir.chmod(0o555)
        (home.tools / "tea@1.0.0").chmod(0o555)
    for d in (
        home.indexes,
        home.locks,
        home.graphs,
        home.uv,
        home.npm,
        home.dotnet,
        home.envs,
    ):
        d.mkdir(parents=True, exist_ok=True)
        (d / "marker").write_bytes(b"1")

    assert home.drop(dry_run=True) == ("store", "tools", "indexes", "locks")
    assert home.store.is_dir() and home.tools.is_dir()

    assert home.drop() == ("store", "tools", "indexes", "locks")
    assert not home.store.exists()
    assert not home.tools.exists()
    assert not home.indexes.exists()
    assert not home.locks.exists()
    assert home.uv.is_dir() and home.envs.is_dir()

    assert home.drop(all=True) == ("graphs", "uv", "npm", "dotnet")
    assert not home.graphs.exists()
    assert not home.uv.exists()
    assert not home.npm.exists()
    assert not home.dotnet.exists()
    assert home.envs.is_dir()


def test_open_store_drops_legacy_json_and_hybrid_dir_refs(tmp_path: Path) -> None:
    import os

    # Legacy strongroom.json + sealed tools directory.
    h1 = Home(tmp_path / "h1")
    h1.store.mkdir(parents=True)
    (h1.store / "strongroom.json").write_text("{}", encoding="utf-8")
    sealed = h1.tools / "old@0.1"
    sealed.mkdir(parents=True)
    (sealed / "bin").write_bytes(b"x")
    if os.name == "posix":
        (sealed / "bin").chmod(0o444)
        sealed.chmod(0o555)
    s1 = h1.open_store()
    assert (h1.store / "strongroom.cbor").is_file()
    assert not h1.tools.exists()
    s1.close()

    # Hybrid store/refs/tools directory from v1 checkout.
    h2 = Home(tmp_path / "h2")
    (h2.store / "refs" / TOOLS).mkdir(parents=True)
    (h2.store / "strongroom.cbor").write_bytes(b"broken")
    s2 = h2.open_store()
    assert (h2.store / "strongroom.cbor").is_file()
    assert not (h2.store / "refs" / TOOLS).is_dir()
    s2.close()


def test_open_store_resets_legacy_json_or_hybrid_v1_v2_refs_directory(
    tmp_path: Path,
) -> None:
    # Hybrid store with both strongroom.cbor and strongroom.json resets cleanly.
    hybrid = Home(tmp_path / "hybrid")
    hybrid.open_store()
    (hybrid.store / "strongroom.json").write_text("{}\n", encoding="utf-8")
    stale_tool = hybrid.tools / "x"
    stale_tool.mkdir(parents=True)
    (stale_tool / "bin").write_text("ok", encoding="utf-8")
    stale_tool.chmod(0o555)
    reopened = hybrid.open_store()
    assert (reopened.root / "strongroom.cbor").is_file()
    assert not (reopened.root / "strongroom.json").exists()
    assert not stale_tool.exists()

    # Store with strongroom.cbor and a legacy refs/<namespace>/ dir resets cleanly.
    dir_refs = Home(tmp_path / "dir-refs")
    dir_refs.open_store()
    legacy_tools_dir = dir_refs.store / "refs" / TOOLS
    legacy_tools_dir.mkdir(parents=True)
    reopened_dir = dir_refs.open_store()
    assert not legacy_tools_dir.is_dir()
    assert reopened_dir.ref_engine.head_version_digest(TOOLS) is None
