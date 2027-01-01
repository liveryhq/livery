"""The directories and the interpreter of a virtual environment, by platform."""

from __future__ import annotations

import sys
from pathlib import Path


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

    ``python.exe`` in [livery.workshop_sdk.scripts_dir][] on Windows, and
    ``python`` there elsewhere. Nothing is read from the disk, so the
    venv may not exist yet.

    Args:
        venv: The venv's directory.

    Returns:
        The interpreter's path.
    """
    return scripts_dir(venv) / ("python.exe" if sys.platform == "win32" else "python")
