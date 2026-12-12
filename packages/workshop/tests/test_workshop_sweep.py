"""Tests for core workshop state store and config directory sweeper."""

from __future__ import annotations

import subprocess
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from livery.workshop import _sweep


def _git(cwd: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
    )
    return result.stdout.strip()


@pytest.fixture
def checkout(tmp_path: Path) -> Path:
    repo = tmp_path / "livery"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.name", "Test")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "commit.gpgsign", "false")
    (repo / "README.md").write_text("hi\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "init")
    return repo


def test_the_store_is_swept_in_the_checkouts_local_scope(
    checkout: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("livery.workshop._ci_context.run_context", lambda: None)
    facts: dict[str, Any] = {
        "data_dir": tmp_path / "data",
        "cache_dir": tmp_path / "cache",
        "config_dir": tmp_path / "config",
        "now": datetime.now(UTC),
        "root": checkout,
    }
    lines = _sweep.sweep(dry_run=False, **facts)
    for name in ("proved-local", "diagnostics"):
        assert (
            f"state store: refs/workshop-local/{name}: 0 row(s), within its bounds"
            in lines
        )
    assert "state store: remote series: swept inside CI, never from a machine" in lines


def test_the_config_directory_is_reported_only(tmp_path: Path) -> None:
    data = tmp_path / "data"
    config = tmp_path / "config"
    config.mkdir()
    (config / "config.toml").write_text("")
    (config / "birth-e2e").mkdir()
    facts: dict[str, Any] = {
        "data_dir": data,
        "cache_dir": tmp_path / "cache",
        "config_dir": config,
        "now": datetime.now(UTC),
        "root": None,
    }
    said = _sweep.sweep(dry_run=True, **facts)
    assert "state store: no checkout here; nothing swept" in said
    done = _sweep.sweep(dry_run=False, **facts)
    assert (
        "config: birth-e2e is not the config, the tasks file, or the shared env;"
        " yours to remove" in done
    )
    assert (config / "birth-e2e").is_dir()
    again = _sweep.sweep(dry_run=False, **facts)
    assert any(line.startswith("config: birth-e2e") for line in again)
