"""Tests for fm coverage.ratchet on contractless and overridden packages."""

from __future__ import annotations

import tomllib
from pathlib import Path

import pytest

from extensions_coverage_host import (
    _bind_coverage_sdk_host as _bind_coverage_sdk_host,
)
from livery.extensions.coverage import _floors, _tasks
from livery.footman import Failed
from livery.workshop import discover_packages


def _write_workspace(root: Path, *, root_cov: str = "") -> Path:
    root.mkdir(parents=True, exist_ok=True)
    extra = f"\n[coverage]\n{root_cov}\n" if root_cov else ""
    (root / "workshop.toml").write_text(
        '[workspace]\nextensions = ["python", "coverage"]\n' + extra,
        encoding="utf-8",
    )
    return root


def _write_py_pkg(root: Path, name: str, *, contract: str = "") -> Path:
    pkg_dir = root / "packages" / name
    (pkg_dir / "src" / name).mkdir(parents=True, exist_ok=True)
    (pkg_dir / "src" / name / "__init__.py").write_text("X = 1\n", encoding="utf-8")
    (pkg_dir / "tests").mkdir(parents=True, exist_ok=True)
    (pkg_dir / "tests" / "test_ok.py").write_text(
        "def test_ok() -> None:\n    assert True\n", encoding="utf-8"
    )
    (pkg_dir / "pyproject.toml").write_text(
        '[build-system]\nrequires = ["uv_build>=0.11"]\nbuild-backend = "uv_build"\n\n'
        f'[project]\nname = "acme-{name}"\nversion = "0.1.0"\n'
        'requires-python = ">=3.14"\n',
        encoding="utf-8",
    )
    if contract:
        (pkg_dir / "workshop.toml").write_text(contract, encoding="utf-8")
    return pkg_dir


def test_ratchet_floors_creates_updates_and_unlinks_empty_contracts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _write_workspace(tmp_path / "ws", root_cov="floor = 80")
    alpha = _write_py_pkg(root, "alpha")
    beta = _write_py_pkg(root, "beta", contract="[coverage]\nfloor = 70\n")
    gamma = _write_py_pkg(root, "gamma", contract="[coverage]\nfloor = 95\n")
    delta = _write_py_pkg(root, "delta", contract="[coverage]\nrequired = false\n")
    epsilon = _write_py_pkg(root, "epsilon")
    _write_py_pkg(root, "zeta")

    monkeypatch.setattr(
        _floors,
        "measured_coverage",
        lambda _r, _pkgs, *, none_ok=False: {
            "packages/alpha": 95.4,
            "packages/beta": 80.0,
            "packages/gamma": 90.0,  # below current floor 95 -> never lowered
            "packages/delta": 50.0,  # required = false -> skipped
            "packages/epsilon": 80.0,  # matches inherited 80 with no override -> no-op
            "packages/zeta": 90.0,
        },
    )
    # First ratchet scoped to alpha + unknown path refusal.
    with pytest.raises(Failed, match="no package matches"):
        _floors.ratchet_floors(root, discover_packages(root), paths=("packages/nope",))
    lines = _floors.ratchet_floors(
        root,
        discover_packages(root),
        paths=("packages/alpha", "packages/alpha"),
    )
    assert lines == ["  coverage packages/alpha: [coverage] floor 80.0% -> 95.4%"]
    assert tomllib.loads((alpha / "workshop.toml").read_text("utf-8")) == {
        "coverage": {"floor": 95.4}
    }
    # Full ratchet handles clear/skip/lower/equal branches.
    lines = _floors.ratchet_floors(root, discover_packages(root))
    assert (
        "  coverage packages/beta: [coverage] floor cleared (now inherits 80.0%)"
        in lines
    )
    assert "  coverage packages/zeta: [coverage] floor 80.0% -> 90.0%" in lines
    assert not (beta / "workshop.toml").exists()
    assert tomllib.loads((gamma / "workshop.toml").read_text("utf-8")) == {
        "coverage": {"floor": 95}
    }
    assert not (epsilon / "workshop.toml").exists()
    assert (delta / "workshop.toml").is_file()
    # Second full run is a no-op.
    assert _floors.ratchet_floors(root, discover_packages(root)) == []


def test_ratchet_floors_under_auto_ratchet_root_and_task_verb(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root = _write_workspace(tmp_path / "ws", root_cov='floor = "auto-ratchet"')
    alpha = _write_py_pkg(root, "alpha")
    # Also cover default-100 root when no [coverage] table is declared.
    plain = _write_workspace(tmp_path / "plain")
    plain_a = _write_py_pkg(plain, "alpha", contract="[coverage]\nfloor = 90\n")

    monkeypatch.setattr(
        _floors,
        "measured_coverage",
        lambda _r, _pkgs, *, none_ok=False: {"packages/alpha": 100.0},
    )
    assert _floors.ratchet_floors(root, discover_packages(root)) == []
    assert not (alpha / "workshop.toml").exists()

    monkeypatch.setattr(_tasks, "_root", lambda: plain)
    _tasks.coverage_ratchet()
    assert "cleared (now inherits 100.0%)" in capsys.readouterr().out
    assert not (plain_a / "workshop.toml").exists()
    _tasks.coverage_ratchet()
    assert "all floors current" in capsys.readouterr().out
    # Root without workshop.toml falls back to DEFAULT_FLOOR without crashing.
    bare = tmp_path / "bare"
    bare.mkdir()
    assert _floors.ratchet_floors(bare, ()) == []
