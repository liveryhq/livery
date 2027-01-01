"""Stamp a ``maturin`` package's release version and Cargo dependency floors."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any, cast

from livery.extensions.maturin import _ci
from livery.workshop_sdk import PackageInfo, StepInput, UnitResult, answer


def version_files(package: PackageInfo | Any) -> tuple[Path, ...]:
    """Return ``Cargo.toml`` when present so release stamps keep and restore floors."""
    manifest = _ci.pkg_dir_for(package) / "Cargo.toml"
    return (manifest,) if manifest.is_file() else ()


def stamp(step_input: StepInput) -> UnitResult:
    """Stamp ``pyproject.toml`` and raise ``pyproject.toml`` / ``Cargo.toml`` floors."""
    import livery.extensions.python as python
    import livery.extensions.rust as rust

    ws_root = Path(str(answer("workshop.workspace-dir")))
    pkg_shim = _ci.step_package_shim(step_input, ws_root)
    p_inputs = step_input.config.get("phase_inputs")
    p_map = p_inputs if isinstance(p_inputs, Mapping) else {}
    version = str(p_map["version"])
    floors = cast("Mapping[str, str]", p_map["floors"])
    changed = list(python.stamp(pkg_shim, version, floors))
    changed += rust.raise_floors(pkg_shim, floors)
    return UnitResult(
        unit=step_input.target,
        status="ok",
        reads={"provides": {"changed": list(dict.fromkeys(changed))}},
    )
