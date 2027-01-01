"""Which packages a suite is tested with, and the reads that leave them."""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from pathlib import Path

from livery.workshop_sdk._asking import ask_workspace, strings
from livery.workshop_sdk._footprint import Footprint
from livery.workshop_sdk._graph import ManifestEdge
from livery.workshop_sdk._packages import Package


def tested_packages(
    root: Path,
    starts: Collection[str],
    *,
    packages: Sequence[Package] | None = None,
    edges: Mapping[str, Sequence[ManifestEdge]] | None = None,
) -> dict[str, tuple[str, ...]]:
    """The packages each suite of *starts* uses files of, in the order of their paths.

    Args:
        root: The workspace.
        starts: The packages whose suites are asked about, by path.
        packages: The packages to answer from; the workspace's own when None.
        edges: With *packages*, what each one's native manifest depends on, by
            the package's path.

    Returns:
        For each start the paths of the packages its tests use: itself, while
        the workspace holds it, and every package its tests and sources reach.
    """
    asked = ask_workspace(
        "tested-packages",
        root,
        starts=sorted(starts),
        packages=None if packages is None else tuple(packages),
        edges={path: tuple(found) for path, found in (edges or {}).items()},
    )
    return {str(path): strings(found) for path, found in asked.items()}


def harness_packages(root: Path) -> frozenset[str]:
    """The packages of *root* whose test harness another suite uses, by path."""
    return frozenset(strings(ask_workspace("harness-packages", root)))


def reads_outside_reach(
    root: Path, package: str, footprint: Footprint
) -> dict[str, str]:
    """What *footprint* read of *root* that the tests of *package* may not.

    Args:
        root: The workspace.
        package: The path of the package whose test left *footprint*. Any
            other path stands for the workspace's own suite, which may read
            everything but an editor's settings.
        footprint: What the test read.

    Returns:
        The graph node that owns each path read outside the package's reach,
        by that path. The node is empty for a path no node owns.
    """
    found = ask_workspace(
        "reads-outside-reach",
        root,
        package=package,
        footprint=footprint.to_dict(),
    )
    return {str(path): str(owner) for path, owner in found}
