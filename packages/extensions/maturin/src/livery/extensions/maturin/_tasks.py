"""The ``maturin`` extension's CLI task group, mounted via ``footman.tasks``."""

from __future__ import annotations

import livery.extensions.python as python
from livery.footman import Context, Group, fail, group
from livery.workshop import python_matrix, workspace_root

maturin: Group = group("maturin", help="The platform wheels of maturin's packages")


@maturin.task(name="wheels", hidden=True)
def maturin_wheels(ctx: Context) -> None:
    """Build this runner's ``maturin`` platform wheels and sdist at HEAD."""
    from livery.extensions.maturin._ci import host_build

    root = workspace_root()
    if root is None:
        fail("no workspace: no workshop.toml above the working directory")
    ctx.env.setdefault("CIBW_BUILD", python.cibw_build_set(python_matrix(root)))
    ctx.env.setdefault("CIBW_SKIP", "")
    host_build(root)
