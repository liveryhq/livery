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

    # Store with strongroom.cbor and a legacy refs/<namespace>/ directory resets cleanly.
    dir_refs = Home(tmp_path / "dir-refs")
    dir_refs.open_store()
    legacy_tools_dir = dir_refs.store / "refs" / TOOLS
    legacy_tools_dir.mkdir(parents=True)
    reopened_dir = dir_refs.open_store()
    assert not legacy_tools_dir.is_dir()
    assert reopened_dir.ref_engine.head_version_digest(TOOLS) is None
