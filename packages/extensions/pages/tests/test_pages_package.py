"""The package skeleton holds together."""

from __future__ import annotations

import livery.extensions.pages as package


def test_imports_and_carries_a_version() -> None:
    from importlib.metadata import version

    assert package.__version__ == version("livery-extensions-pages")


def test_the_public_surface_is_pinned() -> None:
    assert set(package.__all__) == {
        "DEFAULT_CONCURRENCY_GROUP",
        "DEFAULT_ENVIRONMENT",
        "DEFAULT_PATH",
        "PAGES_ACTIONS_PINS",
        "PagesConfig",
        "__version__",
        "pages_enabled",
        "read_pages_config",
    }
