"""Subtree inheritance tests for coverage policy and ratchet_floors."""

from __future__ import annotations

import tomllib
from pathlib import Path

import pytest

from extensions_coverage_host import (
    _bind_coverage_sdk_host as _bind_coverage_sdk_host,
)
from livery.extensions.coverage import _floors
from livery.footman import Failed
from livery.workshop import discover_packages


def _write_workspace(root: Path, extra: str = "") -> Path:
    root.mkdir(parents=True, exist_ok=True)
    body = '[workspace]\nname = "demo"\nextensions = ["python", "coverage"]\n'
    if extra:
        body += f"\n{extra}\n"
    (root / "workshop.toml").write_text(body, encoding="utf-8")
    return root


def _write_py_pkg(
    root: Path, rel_path: str, *, contract: str = "", with_tests: bool = True
) -> Path:
    directory = root / rel_path
    slug = directory.name.replace("-", "_")
    (directory / "src" / slug).mkdir(parents=True, exist_ok=True)
    (directory / "src" / slug / "__init__.py").write_text("X = 1\n", encoding="utf-8")
    if with_tests:
        (directory / "tests").mkdir(parents=True, exist_ok=True)
        (directory / "tests" / "test_ok.py").write_text(
            "def test_ok() -> None:\n    assert True\n", encoding="utf-8"
        )
    (directory / "pyproject.toml").write_text(
        '[build-system]\nrequires = ["uv_build>=0.11"]\nbuild-backend = "uv_build"\n\n'
        f'[project]\nname = "demo-{directory.name}"\nversion = "0.1.0"\n'
        'requires-python = ">=3.14"\n',
        encoding="utf-8",
    )
    if contract:
        (directory / "workshop.toml").write_text(contract, encoding="utf-8")
    return directory


def test_subtree_coverage_policy_cascade_and_overrides(tmp_path: Path) -> None:
    root = _write_workspace(
        tmp_path / "ws",
        extra=(
            "[coverage]\nfloor = 100\nepsilon = 0.5\n\n"
            '[subtrees."packages/legacy".coverage]\nfloor = 70\nepsilon = 1.5\n\n'
            '[subtrees."packages/legacy/core".coverage]\nfloor = 85\n\n'
            '[subtrees."packages/unjudged".coverage]\nrequired = false\n'
        ),
    )
    _write_py_pkg(root, "packages/legacy/app")
    _write_py_pkg(root, "packages/legacy/core/lib")
    _write_py_pkg(
        root, "packages/legacy/core/strict", contract="[coverage]\nfloor = 95\n"
    )
    _write_py_pkg(
        root, "packages/legacy/optout", contract="[coverage]\nrequired = false\n"
    )
    _write_py_pkg(root, "packages/unjudged/skip")
    _write_py_pkg(root, "packages/unjudged/optin", contract="[coverage]\nfloor = 80\n")
    _write_py_pkg(
        root,
        "packages/legacy/both",
        contract="[coverage]\nfloor = 80\nrequired = false\n",
    )
    pkgs = {pkg.path: pkg for pkg in discover_packages(root)}

    app_pol = _floors.coverage_policy(pkgs["packages/legacy/app"])
    assert app_pol == _floors.FloorPolicy(
        70.0, False, 1.5, required=True, default=False
    )

    lib_pol = _floors.coverage_policy(pkgs["packages/legacy/core/lib"])
    assert lib_pol == _floors.FloorPolicy(
        85.0, False, 1.5, required=True, default=False
    )

    strict_pol = _floors.coverage_policy(pkgs["packages/legacy/core/strict"])
    assert strict_pol == _floors.FloorPolicy(
        95.0, False, 1.5, required=True, default=False
    )

    optout_pol = _floors.coverage_policy(pkgs["packages/legacy/optout"])
    assert optout_pol == _floors.FloorPolicy(None, False, 1.5, required=False)

    skip_pol = _floors.coverage_policy(pkgs["packages/unjudged/skip"])
    assert skip_pol == _floors.FloorPolicy(None, False, 0.5, required=False)

    optin_pol = _floors.coverage_policy(pkgs["packages/unjudged/optin"])
    assert optin_pol == _floors.FloorPolicy(
        80.0, False, 0.5, required=True, default=False
    )

    with pytest.raises(Failed, match="required = false"):
        _floors.coverage_policy(pkgs["packages/legacy/both"])


def test_subtree_coverage_invalid_floor_and_non_measurable(tmp_path: Path) -> None:
    root = _write_workspace(
        tmp_path / "ws",
        extra='[subtrees."packages/bad".coverage]\nfloor = "nope"\n',
    )
    _write_py_pkg(root, "packages/bad/app")
    (pkg,) = discover_packages(root)
    with pytest.raises(Failed, match=r"workshop\.toml: \[coverage\] floor"):
        _floors.coverage_policy(pkg)

    root2 = _write_workspace(
        tmp_path / "ws2",
        extra='[subtrees."packages".coverage]\nfloor = "auto-ratchet"\n',
    )
    _write_py_pkg(root2, "packages/ratchet")
    (rpkg,) = discover_packages(root2)
    assert _floors.coverage_policy(rpkg) == _floors.FloorPolicy(
        None, True, 0.5, required=True, default=False
    )

    # Non-measurable package (empty Python with no sources/tests) stays None.
    empty_dir = root2 / "packages" / "empty"
    empty_dir.mkdir(parents=True)
    (empty_dir / "pyproject.toml").write_text(
        '[build-system]\nrequires = ["uv_build>=0.11"]\nbuild-backend = "uv_build"\n\n'
        '[project]\nname = "demo-empty"\nversion = "0.1.0"\n'
        'requires-python = ">=3.14"\n',
        encoding="utf-8",
    )
    by_path = {p.path: p for p in discover_packages(root2)}
    assert _floors.coverage_policy(by_path["packages/empty"]) is None


def test_ratchet_floors_clears_override_matching_subtree_floor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _write_workspace(
        tmp_path / "ws",
        extra=(
            "[coverage]\nfloor = 100\n\n"
            '[subtrees."packages/legacy".coverage]\nfloor = 75\n'
        ),
    )
    pkg_dir = _write_py_pkg(
        root, "packages/legacy/app", contract="[coverage]\nfloor = 60\n"
    )
    monkeypatch.setattr(
        _floors,
        "measured_coverage",
        lambda _r, _pkgs, *, none_ok=False: {"packages/legacy/app": 75.0},
    )
    lines = _floors.ratchet_floors(root, discover_packages(root))
    assert lines == [
        "  coverage packages/legacy/app: [coverage] floor cleared (now inherits 75.0%)"
    ]
    assert not (pkg_dir / "workshop.toml").exists()

    # Raising above subtree floor writes override.
    monkeypatch.setattr(
        _floors,
        "measured_coverage",
        lambda _r, _pkgs, *, none_ok=False: {"packages/legacy/app": 82.3},
    )
    lines = _floors.ratchet_floors(root, discover_packages(root))
    assert lines == ["  coverage packages/legacy/app: [coverage] floor 75.0% -> 82.3%"]
    assert tomllib.loads((pkg_dir / "workshop.toml").read_text("utf-8")) == {
        "coverage": {"floor": 82.3}
    }


def test_subtree_sets_key_and_ratchet_under_auto_ratchet_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _write_workspace(
        tmp_path / "ws",
        extra='[subtrees."packages/auto".coverage]\nfloor = "auto-ratchet"\n',
    )
    pkg_dir = _write_py_pkg(
        root, "packages/auto/pinned", contract="[coverage]\nfloor = 70\n"
    )
    (pkg,) = discover_packages(root)
    monkeypatch.setattr(
        _floors,
        "read_contract",
        lambda _r: {
            "subtrees": {
                "": {},
                "packages/other": {"coverage": {"floor": 50}},
                "packages/auto": {"owners": {"users": ["alice"]}},
                "bad": "ignored",
            }
        },
    )
    assert _floors._subtree_sets_key(root, pkg, "floor") is False
    monkeypatch.undo()

    monkeypatch.setattr(
        _floors,
        "measured_coverage",
        lambda _r, _pkgs, *, none_ok=False: {"packages/auto/pinned": 80.5},
    )
    lines = _floors.ratchet_floors(root, (pkg,))
    assert lines == ["  coverage packages/auto/pinned: [coverage] floor 70.0% -> 80.5%"]
    assert tomllib.loads((pkg_dir / "workshop.toml").read_text("utf-8")) == {
        "coverage": {"floor": 80.5}
    }
