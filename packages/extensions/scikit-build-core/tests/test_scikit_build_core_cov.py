"""Additional branch-coverage tests for livery-extensions-scikit-build-core."""

from __future__ import annotations

from pathlib import Path

from livery.extensions.scikit.build.core import _editable
from livery.workshop import Edge, Package, discover_packages


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def test_dependency_closure_deduplicates_diamond_and_ignores_missing_edges(
    tmp_path: Path,
) -> None:
    """Diamond dependencies and unknown dependency edges do not duplicate or fail."""
    root = tmp_path / "ws"
    _write(
        root / "workshop.toml",
        '[workspace]\nname = "demo"\nextensions = ["python", "scikit-build-core"]\n',
    )
    _write(
        root / "packages" / "mid" / "workshop.toml",
        '[[depends]]\npath = "packages/base"\nkind = "runtime"\nfloor = "0.1.0"\n',
    )
    _write(
        root / "packages" / "top" / "workshop.toml",
        '[[depends]]\npath = "packages/mid"\nkind = "runtime"\nfloor = "0.1.0"\n\n'
        '[[depends]]\npath = "packages/base"\nkind = "runtime"\nfloor = "0.1.0"\n',
    )

    for slug in ("base", "mid", "top"):
        _write(
            root / "packages" / slug / "pyproject.toml",
            f'[project]\nname = "demo-{slug}"\nversion = "0.1.0"\n',
        )

    by_path = {pkg.path: pkg for pkg in discover_packages(root)}
    top = by_path["packages/top"]

    # Diamond dependency: top -> mid -> base AND top -> base visits base twice.
    closure = _editable.dependency_closure(root, top)
    assert [pkg.path for pkg in closure] == [
        "packages/top",
        "packages/base",
        "packages/mid",
    ]

    # Unknown edge path: missing member is skipped cleanly.
    with_missing = Package(
        directory=top.directory,
        path=top.path,
        name=top.name,
        depends=(
            *top.depends,
            Edge(path="packages/nonexistent", kind="runtime", floor="0.1.0"),
        ),
        extensions=top.extensions,
    )
    assert [pkg.path for pkg in _editable.dependency_closure(root, with_missing)] == [
        "packages/top",
        "packages/base",
        "packages/mid",
    ]


def test_is_scikit_build_project_git_bytes_fallbacks(
    tmp_path: Path, monkeypatch: object
) -> None:
    """Sparse git-blob fallbacks in _ci._is_scikit_build_project cover all paths."""
    import pytest

    import livery.workshop as workshop
    from livery.extensions.scikit.build.core import _ci

    assert isinstance(monkeypatch, pytest.MonkeyPatch)
    root = tmp_path / "sparse-ws"
    pkg_dir = root / "packages" / "ext"
    pkg_dir.mkdir(parents=True)

    blob_map: dict[str, bytes | None] = {}

    def _fake_bytes(_r: Path, _d: Path, name: str) -> bytes | None:
        return blob_map.get(name)

    monkeypatch.setattr(workshop, "package_file_bytes", _fake_bytes)

    # 1. Invalid workshop.toml in git + missing pyproject.toml -> returns False.
    blob_map.update({"pyproject.toml": b"", "workshop.toml": b"= invalid toml"})
    assert _ci._is_scikit_build_project(root, pkg_dir) is False

    # 2. Valid workshop.toml in git with kind = "library" -> returns True.
    blob_map.update(
        {
            "pyproject.toml": b"[project]\nname = 'x'\n",
            "workshop.toml": b'[scikit-build-core]\nkind = "library"\n',
        }
    )
    assert _ci._is_scikit_build_project(root, pkg_dir) is True

    # 3. workshop.toml non-library + pyproject.toml becomes None mid-check -> False.
    calls = {"pyproject": 0}

    def _vanishing_bytes(_r: Path, _d: Path, name: str) -> bytes | None:
        if name == "workshop.toml":
            return b'name = "ext"\n'
        calls["pyproject"] += 1
        return b"x" if calls["pyproject"] == 1 else None

    monkeypatch.setattr(workshop, "package_file_bytes", _vanishing_bytes)
    assert _ci._is_scikit_build_project(root, pkg_dir) is False

    # 4. workshop.toml None + invalid TOML pyproject.toml -> False.
    monkeypatch.setattr(workshop, "package_file_bytes", _fake_bytes)
    blob_map.update({"workshop.toml": None, "pyproject.toml": b"= bad toml"})
    assert _ci._is_scikit_build_project(root, pkg_dir) is False

    # 5. workshop.toml None + valid scikit-build-core pyproject.toml -> True.
    blob_map.update(
        {
            "workshop.toml": None,
            "pyproject.toml": (
                b'[build-system]\nrequires = ["scikit-build-core>=0.10"]\n'
            ),
        }
    )
    assert _ci._is_scikit_build_project(root, pkg_dir) is True
