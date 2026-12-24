"""Package surface and version smoke tests for ``livery-extensions-maturin``."""

from __future__ import annotations

import livery.extensions.maturin as package
from livery.footman import Group


def test_imports_and_carries_a_version() -> None:
    from importlib.metadata import version

    assert package.__version__ == version("livery-extensions-maturin")
    assert isinstance(package.maturin, Group)


def test_the_public_surface_is_pinned() -> None:
    assert set(package.__all__) == {"__version__", "maturin"}
