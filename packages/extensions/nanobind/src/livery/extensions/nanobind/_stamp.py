"""Stamp a nanobind package's release: its version, and its floors in both manifests."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any, cast

from livery.extensions.nanobind import _ci
from livery.workshop_sdk import PackageInfo, StepInput, UnitResult, answer

#: The recipe the package's extension module builds against.
RECIPE_FILE = "conanfile.py"


def version_files(package: PackageInfo | Any) -> tuple[Path, ...]:
    """The recipe, the file the stamp writes beyond python's; empty with none."""
    recipe = _ci.pkg_dir_for(package) / RECIPE_FILE
    return (recipe,) if recipe.is_file() else ()


def stamp(step_input: StepInput) -> UnitResult:
    """Write the engine's version and raise floors in ``pyproject.toml`` and recipe."""
    import livery.extensions.conan as conan
    import livery.extensions.python as python

    ws_root = Path(str(answer("workshop.workspace-dir")))
    pkg_shim = _ci.step_package_shim(step_input, ws_root)
    p_inputs = step_input.config.get("phase_inputs")
    p_map = p_inputs if isinstance(p_inputs, Mapping) else {}
    version = str(p_map["version"])
    floors = cast("Mapping[str, str]", p_map["floors"])
    changed = python.stamp(pkg_shim, version, floors)
    changed += conan.raise_floors(pkg_shim, floors)
    return UnitResult(
        unit=step_input.target,
        status="ok",
        reads={"provides": {"changed": changed}},
    )
