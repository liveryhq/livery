"""The workflow extension package imports, carries its version, and pins its surface."""

from __future__ import annotations

import pytest

import livery.extensions.workflow as package


def test_imports_and_carries_a_version() -> None:
    from importlib.metadata import version

    assert package.__version__ == version("livery-extensions-workflow")


def test_the_namespace_stays_pep420() -> None:
    import livery
    import livery.extensions

    assert package.__name__ == "livery.extensions.workflow"
    assert getattr(livery, "__file__", None) is None
    assert getattr(livery.extensions, "__file__", None) is None


def test_the_public_surface_is_pinned() -> None:
    for name in package.__all__:
        assert getattr(package, name) is not None
    with pytest.raises(AttributeError, match="no_such_attr"):
        _ = package.no_such_attr
