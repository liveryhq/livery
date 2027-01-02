"""The package imports, carries its version, and pins its surface."""

from __future__ import annotations

from importlib.metadata import version

import livery.extensions.benchmarks as package


def test_carries_the_installed_version() -> None:
    assert package.__version__ == version("livery-extensions-benchmarks")


def test_the_public_surface_is_pinned() -> None:
    assert set(package.__all__) == {
        "RESULTS_VARIABLE",
        "TOOLS",
        "Request",
        "Result",
        "Tool",
        "__version__",
        "read_results",
    }
