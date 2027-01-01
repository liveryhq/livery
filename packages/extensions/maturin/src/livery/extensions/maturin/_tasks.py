"""The ``maturin`` extension's CLI task group, mounted via ``footman.tasks``."""

from __future__ import annotations

from pathlib import Path

from livery.footman import Group, fail, group
from livery.workshop_sdk import find_workspace_root

maturin: Group = group("maturin", help="The platform wheels of maturin's packages")


def workspace_root() -> Path | None:
    """Locate the enclosing workspace root directory, or ``None``."""
    found = find_workspace_root(".")
    return Path(found) if found is not None else None


@maturin.task(name="wheels", hidden=True)
def maturin_wheels() -> None:
    """Build this runner's ``maturin`` platform wheels and sdist at HEAD."""
    from livery.extensions.maturin._ci import host_build

    root = workspace_root()
    if root is None:
        fail("no workspace: no workshop.toml above the working directory")
    host_build(root)
