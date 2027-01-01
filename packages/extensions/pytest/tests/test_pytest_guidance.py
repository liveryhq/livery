"""Tests for the prose guidance fragment shipped by the pytest extension."""

from __future__ import annotations

from pathlib import Path

from extensions_pytest_host import (
    _bind_pytest_sdk_host as _bind_pytest_sdk_host,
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


def test_pytest_guidance_fragment_absent_when_unlisted(tmp_path: Path) -> None:
    """When pytest is not listed, its guidance fragment is not delivered."""
    _write_contract(tmp_path, '["python"]')
    for audience in (AGENT, HUMAN):
        names = [prose.name for prose in guidance(tmp_path, audience)]
        assert "rules.pytest.md" not in names


def test_pytest_guidance_fragment_delivered_for_agents_and_humans(
    tmp_path: Path,
) -> None:
    """When pytest is listed, its work-count rule serves both audiences."""
    _write_contract(tmp_path, '["python", "pytest"]')
    for audience in (AGENT, HUMAN):
        delivered = {prose.name: prose for prose in guidance(tmp_path, audience)}
        assert "rules.pytest.md" in delivered
        prose = delivered["rules.pytest.md"]
        assert prose.extension == "pytest"
        text = prose.text(tmp_path, audience)
        assert "deterministic work count" in text.lower()
        assert "process spawns" in text.lower()
        assert "blob reads" in text.lower()
        assert "toml" in text.lower()
        assert "requests" in text.lower()
        assert "assert elapsed <" in text
        assert "fm ci.scale" in text
        assert "fm ci.timings" in text
        assert "15 s on ubuntu" in text.lower()
        assert "30 s on windows" in text.lower()
        assert "fm ci.balance" in text
        assert "fm ci.narrowing" in text
