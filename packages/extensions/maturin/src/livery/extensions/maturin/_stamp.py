"""Stamp a ``maturin`` package's release version and Cargo dependency floors."""

from __future__ import annotations

from typing import TYPE_CHECKING, cast

if TYPE_CHECKING:
    from collections.abc import Mapping
    from pathlib import Path

    from livery.workshop import Package, PhaseContext


def version_files(package: Package) -> tuple[Path, ...]:
    """Return ``Cargo.toml`` when present so release stamps keep and restore floors."""
    manifest = package.directory / "Cargo.toml"
    return (manifest,) if manifest.is_file() else ()


def stamp(ctx: PhaseContext) -> None:
    """Stamp ``pyproject.toml`` and raise ``pyproject.toml`` / ``Cargo.toml`` floors."""
    import livery.extensions.python as python
    import livery.extensions.rust as rust

    version = cast("str", ctx.read("version"))
    floors = cast("Mapping[str, str]", ctx.read("floors"))
    changed = list(python.stamp(ctx.member, version, floors))
    changed += rust.raise_floors(ctx.member, floors)
    ctx.provide("changed", list(dict.fromkeys(changed)))
