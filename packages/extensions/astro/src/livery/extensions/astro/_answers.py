"""Query answers for the Astro workshop extension."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from livery.workshop import Package

#: Executables an Astro package exposes to ``fm run``.
EXECUTABLES: tuple[str, ...] = ("dev", "preview")


def executables(package: Package) -> tuple[str, ...]:
    """Return the Astro executables ``fm run`` starts for *package*."""
    _ = package
    return EXECUTABLES
