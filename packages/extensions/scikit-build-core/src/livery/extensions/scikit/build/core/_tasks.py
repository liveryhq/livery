"""The ``scikit-build-core`` extension's CLI task, loaded via ``footman.tasks``.

Registers the ``scikit-build-core`` group and its hidden ``wheels`` verb, which
each leg of the release trigger's ``scikit-build-wheels`` job runs.
"""

from __future__ import annotations

from pathlib import Path

from livery.footman import Context, fail, group
from livery.workshop_sdk import answer, find_workspace_root

scikit_build_core = group(
    "scikit-build-core",
    help="The platform wheels of scikit-build-core packages",
)


def workspace_root(start: Path | None = None) -> Path | None:
    """Locate the enclosing workspace root for *start*."""
    found = find_workspace_root(str(start) if start is not None else ".")
    return Path(found) if found is not None else None


def cibw_build_set(pythons: list[str]) -> str:
    """The cibuildwheel build identifiers for *pythons*, space-separated."""
    identifiers = []
    for version in pythons:
        minor, free_threaded = (
            (version[:-1], True) if version.endswith("t") else (version, False)
        )
        major, _, rest = minor.partition(".")
        identifiers.append(f"cp{major}{rest}{'t' if free_threaded else ''}-*")
    return " ".join(identifiers)


@scikit_build_core.task(name="wheels", hidden=True)
def scikit_build_core_wheels(ctx: Context) -> None:
    """Build this runner's ``scikit-build-core`` wheel artifacts for HEAD.

    Raises:
        Failed: When no workspace contract is above the working directory.
    """
    from livery.extensions.scikit.build.core._ci import host_build

    root = workspace_root()
    if root is None:
        fail("no workspace: no workshop.toml above the working directory")
    raw_matrix = answer("workshop.python-matrix")
    matrix = [str(v) for v in raw_matrix] if isinstance(raw_matrix, list) else []
    ctx.env.setdefault("CIBW_BUILD", cibw_build_set(matrix))
    ctx.env.setdefault("CIBW_SKIP", "")
    host_build(root)
