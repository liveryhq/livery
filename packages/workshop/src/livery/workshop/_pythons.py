"""Python version facts, derived from the workspace, never asked.

The floor comes from the root ``pyproject.toml``'s ``requires-python``
bound; the newest supported minor is the workshop's own declaration.
The CI matrix is the pair, so a new Python reaches every instance
through a wheel bump, never an instance edit.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

from livery.footman import fail, prog
from livery.workshop._contract import load_contract, load_contract_unjudged
from livery.workshop._toml import read_toml_section


def scripts_dir(venv: Path) -> Path:
    """Name *venv*'s executables directory: ``Scripts`` on Windows, ``bin`` elsewhere.

    The running platform decides: a venv is used on the machine that
    made it. Nothing is read from the disk, so the venv may not exist
    yet.

    Args:
        venv: The venv's directory.

    Returns:
        The directory its interpreter and its console scripts are in.
    """
    return venv / ("Scripts" if sys.platform == "win32" else "bin")


def venv_python(venv: Path) -> Path:
    """Name *venv*'s interpreter on this platform.

    ``python.exe`` in [livery.workshop.scripts_dir][] on Windows, and
    ``python`` there elsewhere. Nothing is read from the disk, so the
    venv may not exist yet.

    Args:
        venv: The venv's directory.

    Returns:
        The interpreter's path.
    """
    return scripts_dir(venv) / ("python.exe" if sys.platform == "win32" else "python")


def runner_script(venv: Path) -> Path:
    """The console script in *venv* of the runner this process runs as.

    Named as the running brand names its runner, with ``.exe`` on
    Windows, so a branded runner hands work to itself in another
    environment.
    """
    name = prog()
    return scripts_dir(venv) / (f"{name}.exe" if sys.platform == "win32" else name)


#: The oldest Python a workspace being born supports; the floor once
#: its ``pyproject.toml`` exists and declares one.
FLOOR_DEFAULT = "3.11"

#: The newest minor the workshop tests against. Raising it widens
#: every instance's CI matrix on its next wheel bump.
NEWEST_SUPPORTED = "3.14"


def python_floor(root: Path) -> str:
    """The workspace's Python floor.

    The lower bound of the root ``pyproject.toml``'s
    ``requires-python``;
    livery.workshop._pythons.FLOOR_DEFAULT when the file or the
    bound is absent, which is what a workspace being born looks
    like.
    """
    pyproject = root / "pyproject.toml"
    if not pyproject.is_file():
        return FLOOR_DEFAULT
    spec = str(
        read_toml_section(pyproject, "project.requires-python", default="") or ""
    )
    match = re.search(r">=\s*(\d+\.\d+)", spec)
    return match.group(1) if match else FLOOR_DEFAULT


def _minor(version: str) -> tuple[int, int]:
    major, _, minor = version.partition(".")
    return int(major), int(minor)


#: The contract key that overrides the derived matrix, born kebab-case.
PYTHONS_KEY = "python-versions"

_VERSION_RE = re.compile(r"^\d+\.\d+t?$")


def declared_pythons(root: Path) -> list[str] | None:
    """The contract's ``[ci] python-versions``, or ``None`` when undeclared.

    Refuses a declaration that is not a non-empty list of version
    strings (``3.14``, or ``3.14t`` for a free-threaded build), naming
    the key: an empty list would emit a matrix with no leg, and a
    stray value would reach the runner as a python it cannot find.
    """
    contract = root / "workshop.toml"
    if not contract.is_file():
        return None
    ci = load_contract(contract).get("ci") or {}
    if PYTHONS_KEY not in ci:
        return None
    declared = ci[PYTHONS_KEY]
    # The contract's judge holds it to a list of strings.
    if not declared:
        fail(f'[ci] {PYTHONS_KEY} must be a non-empty list of versions, like ["3.14"]')
    for value in declared:
        if not _VERSION_RE.match(value):
            fail(
                f"[ci] {PYTHONS_KEY} entry {value!r} is not a python version:"
                ' spell the minor, like "3.14", or "3.14t" for a free-threaded build'
            )
    return [str(value) for value in declared]


def gate_pythons(root: Path) -> list[str]:
    """The Pythons the gate point's check legs run: the newest of a derived matrix.

    The legs run in parallel, so a second Python adds runner minutes
    and no wall time; the floor's leg runs at the scheduled trigger, where
    the whole matrix runs, and a floor-only failure reaches a person
    the next morning. A declared ``[ci] python-versions`` runs at the
    gate as declared: the contract chose.
    """
    declared = declared_pythons(root)
    if declared is not None:
        return declared
    return python_matrix(root)[-1:]


def gate_pythons_unjudged(root: Path) -> list[str]:
    """Return gate Python versions without judging extension tables.

    Safe for isolated entries that run without workspace extensions installed.
    Returns an empty list if ``[ci] python-versions`` is declared but invalid.
    """
    contract = root / "workshop.toml"
    if contract.is_file():
        ci = load_contract_unjudged(contract).get("ci") or {}
        if isinstance(ci, dict) and PYTHONS_KEY in ci:
            declared = ci[PYTHONS_KEY]
            if (
                isinstance(declared, list)
                and declared
                and all(isinstance(v, str) and _VERSION_RE.match(v) for v in declared)
            ):
                return [str(v) for v in declared]
            return []
    floor = python_floor(root)
    if _minor(floor) >= _minor(NEWEST_SUPPORTED):
        return [floor]
    return [NEWEST_SUPPORTED]


def python_matrix(root: Path) -> list[str]:
    """The CI matrix: the contract's declaration, else the floor and the newest minor.

    ``[ci] python-versions`` in the root's ``workshop.toml`` wins where
    declared, so a development workspace runs one leg and a production
    contract keeps the full pair. Without it the pair derives: the
    lower bound of the root ``pyproject.toml``'s ``requires-python``,
    and the newest minor the workshop tests against, so a new Python
    reaches every instance through a wheel bump. Each entry is a
    version such as ``3.14``, or ``3.14t`` for a free-threaded build: in
    the declared order, or the floor first.

    Raises:
        Failed: naming the key, when ``[ci] python-versions`` is not a
            non-empty list of such versions.
    """
    declared = declared_pythons(root)
    if declared is not None:
        return declared
    floor = python_floor(root)
    if _minor(floor) >= _minor(NEWEST_SUPPORTED):
        return [floor]
    return [floor, NEWEST_SUPPORTED]
