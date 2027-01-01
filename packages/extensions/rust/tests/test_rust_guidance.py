"""Tests for the prose guidance fragment shipped by the rust extension."""

from __future__ import annotations

from pathlib import Path

from extensions_rust_host import (
    _bind_rust_sdk_host as _bind_rust_sdk_host,
)
from livery.workshop._prose import AGENT, HUMAN, guidance

CONTRACT = (
    "[workspace]\n"
    'name = "acme"\n'
    'namespace = "acme"\n'
    'authors = [{ name = "Acme", email = "dev@acme.test" }]\n'
    'copyright-year = "2026"\n'
)


def _write_contract(root: Path, extensions: str) -> None:
    (root / "workshop.toml").write_text(
        CONTRACT + f"extensions = {extensions}\n",
        encoding="utf-8",
    )


def test_rust_guidance_fragment_absent_when_unlisted(tmp_path: Path) -> None:
    """When rust is not listed, its guidance fragment is not delivered."""
    _write_contract(tmp_path, '["python"]')
    for audience in (AGENT, HUMAN):
        names = [prose.name for prose in guidance(tmp_path, audience)]
        assert "rules.rust.md" not in names


def test_rust_guidance_fragment_delivered_for_agents_and_humans(
    tmp_path: Path,
) -> None:
    """When rust is listed, its workspace rules serve both audiences."""
    _write_contract(tmp_path, '["rust"]')
    for audience in (AGENT, HUMAN):
        delivered = {prose.name: prose for prose in guidance(tmp_path, audience)}
        assert "rules.rust.md" in delivered
        prose = delivered["rules.rust.md"]
        assert prose.extension == "rust"
        text = prose.text(tmp_path, audience)
        assert "rust-toolchain.toml" in text
        assert "unsafe_code" in text
        assert "SAFETY:" in text
        assert "missing_docs" in text
        assert "global_allocator" in text
        assert "mimalloc" in text
        assert "fm lint.clippy" in text
        assert "fm lint.kani" in text
