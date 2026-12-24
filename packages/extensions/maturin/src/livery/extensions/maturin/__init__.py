"""Python extension modules in Rust with PyO3 and ``maturin``.

This extension manages editable builds, pytest read-sets, stubtest
verification, platform wheels, and combined LLVM coverage for mixed
Python and Rust packages.
"""

from __future__ import annotations

from importlib.metadata import version as _distribution_version

TYPE_CHECKING = False
if TYPE_CHECKING:
    from livery.footman import Group

    maturin: Group

__all__ = ["__version__", "maturin"]

__version__: str = _distribution_version("livery-extensions-maturin")


def __getattr__(name: str) -> object:
    """Serve ``maturin`` lazily without executing ``_tasks`` on module import."""
    if name == "maturin":
        from livery.extensions.maturin._tasks import maturin

        return maturin
    raise AttributeError(
        f"module 'livery.extensions.maturin' has no attribute {name!r}"
    )
