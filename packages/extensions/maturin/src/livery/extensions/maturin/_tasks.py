"""The ``maturin`` extension's CLI task group, mounted via ``footman.tasks``."""

from __future__ import annotations

from pathlib import Path

import livery.extensions.python as python
from livery.footman import Context, Group, fail, group
from livery.workshop_sdk import answer, find_workspace_root

maturin: Group = group("maturin", help="The platform wheels of maturin's packages")


def workspace_root() -> Path | None:
    """Locate the enclosing workspace root directory, or ``None``."""
    found = find_workspace_root(".")
    return Path(found) if found is not None else None


@maturin.task(name="wheels", hidden=True)
def maturin_wheels(ctx: Context) -> None:
    """Build this runner's ``maturin`` platform wheels and sdist at HEAD."""
    from livery.extensions.maturin._ci import host_build

    root = workspace_root()
    if root is None:
        fail("no workspace: no workshop.toml above the working directory")
    ws_dir = Path(str(answer("workshop.workspace-dir")))
    rel_ws = (
        (root.resolve().relative_to(ws_dir.resolve()).as_posix() or ".")
        if root.resolve().is_relative_to(ws_dir.resolve())
        else "."
    )
    raw_matrix: list[str] = answer("workshop.python-matrix", rel_ws)
    ctx.env.setdefault("CIBW_BUILD", python.cibw_build_set(raw_matrix))
    host_build(root)
