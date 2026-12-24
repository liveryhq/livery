"""The update family's file movers.

The pieces ``workflow.update`` drives: raise ``[[depends]]`` floors
to the latest released tags. The driver that branches, commits, and
submits lives beside this module.
"""

from __future__ import annotations

import re
from pathlib import Path

from livery import git
from livery.footman import fail
from livery.workshop import discover_packages, latest_released


def bump_floors(root: Path, *, only: tuple[str, ...] = ()) -> list[str]:
    """Raise floors to the latest released tags; what changed.

    A floor names the oldest version a dependant accepts; this raises
    it to the newest release so instances move together. Both homes
    move in step: the ``[[depends]]`` edge in ``workshop.toml`` and the
    ``>=`` constraint in ``pyproject.toml``. *only* scopes the move
    to floors on the named distributions (``livery-forge``); empty
    moves every floor.
    """
    packages = discover_packages(root)
    dist_names = {p.path: p.name for p in packages}
    released = latest_released(git.tags(root))
    changed = []
    for package in packages:
        contract_paths = {ce.path for ce in package.contract_depends}
        for edge in package.depends:
            if edge.kind not in ("runtime", "build"):
                continue
            if only and dist_names.get(edge.path, "") not in only:
                continue
            newest = released.get(edge.path, "")
            if not edge.floor or not newest or newest == edge.floor:
                continue
            if edge.path in contract_paths:
                contract = package.directory / "workshop.toml"
                if contract.is_file():
                    text = contract.read_text("utf-8")
                    scoped = _bump_edge_floor(text, edge.path, edge.floor, newest)
                    contract.write_text(scoped, encoding="utf-8")
            pyproject = package.directory / "pyproject.toml"
            if pyproject.is_file():
                text = pyproject.read_text("utf-8")
                pyproject.write_text(
                    text.replace(f">={edge.floor}", f">={newest}"), encoding="utf-8"
                )
            changed.append(
                f"{package.path}: floor on {edge.path} {edge.floor} -> {newest}"
            )
    return changed


def _bump_edge_floor(text: str, dep_path: str, old: str, new: str) -> str:
    """The contract text with one edge's floor raised, scoped to its block."""
    anchor = text.find(f'path = "{dep_path}"')
    if anchor == -1:
        fail(f"no [[depends]] edge on {dep_path} found to bump")
    tail = text[anchor:]
    bumped, count = re.subn(
        rf'floor = "{re.escape(old)}"', f'floor = "{new}"', tail, count=1
    )
    if count != 1:
        fail(f"the edge on {dep_path} has no floor {old!r} line to bump")
    return text[:anchor] + bumped
