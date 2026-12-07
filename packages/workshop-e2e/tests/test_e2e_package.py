"""The workshop-e2e package imports, carries its version, and keeps e2e out of core."""

from __future__ import annotations

import pytest

import livery.workshop_e2e as package


def test_imports_and_carries_a_version() -> None:
    from importlib.metadata import version

    assert package.__version__ == version("livery-workshop-e2e")


def test_the_namespace_stays_pep420() -> None:
    import livery

    assert package.__name__ == "livery.workshop_e2e"
    assert getattr(livery, "__file__", None) is None


def test_the_public_surface_is_pinned() -> None:
    assert set(package.__all__) == {
        "LOOP_MEMBERS",
        "__version__",
        "build_content_named",
        "checkout_index",
        "dev_members",
        "loop_stack",
        "report_loop",
        "write_dev_index",
    }
    for name in package.__all__:
        assert getattr(package, name) is not None
    with pytest.raises(AttributeError, match="no_such_attr"):
        _ = package.no_such_attr
