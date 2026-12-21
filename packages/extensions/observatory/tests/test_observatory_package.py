"""The package skeleton holds together."""

from __future__ import annotations

import pytest

import livery.extensions.observatory as package


def test_imports_and_carries_a_version() -> None:
    from importlib.metadata import version

    assert package.__version__ == version("livery-extensions-observatory")


def test_the_public_surface_is_pinned_and_resolvable() -> None:
    expected = {
        "DEFAULT_OUTPUT",
        "DEFAULT_WINDOW",
        "OBSERVATORY_INDEX",
        "ObservatoryConfig",
        "ObservatoryRates",
        "__version__",
        "build_observatory_site",
        "collect_observatory_snapshot",
        "read_observatory_config",
        "render_observatory_html",
        "render_observatory_worker_js",
        "update_observatory_index",
    }
    assert set(package.__all__) == expected
    for name in expected:
        assert getattr(package, name) is not None


def test_unknown_attribute_raises_attribute_error() -> None:
    with pytest.raises(AttributeError, match="no_such_attr"):
        _ = package.no_such_attr
