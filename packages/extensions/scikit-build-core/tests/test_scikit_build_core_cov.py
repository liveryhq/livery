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
        root / "packages" / "base" / "workshop.toml",
        'extensions = ["python"]\nname = "demo-base"\ndescription = "base"\n',
    )
    _write(
        root / "packages" / "mid" / "workshop.toml",
        'extensions = ["python"]\nname = "demo-mid"\ndescription = "mid"\n\n'
        '[[depends]]\npath = "packages/base"\nkind = "runtime"\nfloor = "0.1.0"\n',
    )
    _write(
        root / "packages" / "top" / "workshop.toml",
        'extensions = ["python"]\nname = "demo-top"\ndescription = "top"\n\n'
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
