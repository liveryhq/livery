"""Pure-stdlib helpers shared by the workshop's ``pytest11`` plugins.

Every pytest session in an environment with ``livery-workshop``
installed loads its ``pytest11`` entry points before any test runs.
Keeping these constants and path helpers in a leaf module with no
workshop imports keeps the workshop's module graph out of every
test session's startup and out of every test file's recorded reads.
"""

from __future__ import annotations

from pathlib import Path

#: The directory every package lives under, relative to the root.
PACKAGES_DIR = "packages"

#: The variable the job runner sets for every entry it spawns, naming
#: the check leg (``check-ubuntu-latest-3.14``).
LEG_VARIABLE = "WORKSHOP_LEG"

#: The environment variable naming the CI trigger a process runs at:
#: ``pull-request``, ``merge``, ``scheduled`` or ``release``.
TRIGGER_VARIABLE = "WORKSHOP_TRIGGER"

#: Transitional alias for `TRIGGER_VARIABLE`.
POINT_VARIABLE = TRIGGER_VARIABLE

#: The environment variable a test runner sets to the file the speed
#: plugin writes each package's summed test time into, as JSON.
SPEED_FILE_VARIABLE = "WORKSHOP_SPEED_FILE"

#: The directories a package's tests live under: the path before the
#: first of them names the package, one level deeper in a group
#: directory (``packages/extensions/widgets/tests/...``).
PACKAGE_TREES = frozenset({"tests", "src", "docs"})


def is_group(directory: Path) -> bool:
    """Whether *directory* under ``packages/`` groups packages rather than being one.

    A group has no ``workshop.toml`` of its own and at least one
    subdirectory that has one. Groups do not nest.
    """
    if (directory / "workshop.toml").is_file():
        return False
    return any((child / "workshop.toml").is_file() for child in directory.iterdir())


def package_directories(root: Path) -> tuple[Path, ...]:
    """List every directory under ``packages/`` that should hold a package.

    A package lives at ``packages/<name>/`` or, inside a group
    directory, at ``packages/<group>/<name>/``. A group is a directory
    with no ``workshop.toml`` of its own and at least one subdirectory
    that has one. The directories are listed whether or not they carry
    a contract, and nothing in them is judged;
    [livery.workshop.discover_packages][] reads and judges the
    contracts. Reach for this where a glob would assume one level.

    Args:
        root: The workspace root.

    Returns:
        The directories, sorted by path; empty when *root* has no
        ``packages/`` directory.
    """
    packages_dir = root / PACKAGES_DIR
    if not packages_dir.is_dir():
        return ()
    found: list[Path] = []
    for directory in (p for p in packages_dir.iterdir() if p.is_dir()):
        if is_group(directory):
            found.extend(p for p in directory.iterdir() if p.is_dir())
        else:
            found.append(directory)
    return tuple(sorted(found, key=lambda path: path.as_posix()))


def package_of(nodeid: str) -> str:
    """Name the workspace package a test belongs to, from its pytest node id.

    The package is the path before the first directory a package keeps
    its tests or sources in, ``tests``, ``src`` or ``docs``:
    ``packages/forge/tests/test_x.py::test_y`` belongs to
    ``packages/forge``. A package in a group directory is one level
    deeper, and its own name may be one of those three: in
    ``packages/extensions/docs/tests/test_x.py::test_y`` the ``tests``
    beneath ``docs`` says ``docs`` is the package, so the answer is
    ``packages/extensions/docs``. Nothing is read from the disk.

    Args:
        nodeid: A test's node id, relative to the workspace root.

    Returns:
        The package's path relative to the workspace root, or ``""`` for
        a node outside ``packages/``, such as a workspace test under
        ``tests/``.
    """
    parts = nodeid.split("::", 1)[0].split("/")
    if len(parts) < 3 or parts[0] != "packages":
        return ""
    for index in range(2, len(parts) - 1):
        if parts[index] not in PACKAGE_TREES:
            continue
        if index == 2 and parts[3] in PACKAGE_TREES and len(parts) > 4:
            continue
        return "/".join(parts[:index])
    return "/".join(parts[:2])
