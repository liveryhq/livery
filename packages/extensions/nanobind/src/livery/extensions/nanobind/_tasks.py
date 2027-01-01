"""The nanobind extension's verb, loaded through the extension's entry point."""

from __future__ import annotations

from pathlib import Path

from livery.footman import Context, fail, group
from livery.workshop_sdk import answer, find_workspace_root

nanobind = group("nanobind", help="The platform wheels of nanobind's packages")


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


@nanobind.task(name="wheels", hidden=True)
def nanobind_wheels(ctx: Context) -> None:
    """Build this runner's native artifacts for the release at HEAD."""
    from livery.extensions.nanobind._ci import host_build

    found = find_workspace_root(".")
    if found is None:
        fail("no workspace: no workshop.toml above the working directory")
    root = Path(found)
    ws_dir = Path(str(answer("workshop.workspace-dir")))
    rel_ws = (
        (root.resolve().relative_to(ws_dir.resolve()).as_posix() or ".")
        if root.resolve().is_relative_to(ws_dir.resolve())
        else "."
    )
    raw_matrix = answer("workshop.python-matrix", rel_ws)
    matrix = [str(v) for v in raw_matrix] if isinstance(raw_matrix, list) else []
    ctx.env.setdefault("CIBW_BUILD", cibw_build_set(matrix))
    ctx.env.setdefault("CIBW_SKIP", "")
    host_build(root)
