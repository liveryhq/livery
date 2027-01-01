"""The conan extension's steps in a package's lifecycle phases."""

from __future__ import annotations

import shutil
from collections.abc import Mapping
from pathlib import Path
from typing import Any, cast

from livery.extensions.conan import _package
from livery.workshop_sdk import PackageInfo, StepInput, UnitResult, answer


def _as_view(ws_root: Path, pkg: PackageInfo) -> _package.ConanPackageView:
    raw_deps = pkg.metadata.get("depends")
    deps = tuple(
        (str(d.get("path") or ""), str(d.get("kind") or "runtime"))
        for d in (raw_deps if isinstance(raw_deps, (list, tuple)) else ())
        if isinstance(d, Mapping)
    )
    meta_dir = pkg.metadata.get("directory")
    pkg_dir = (
        Path(meta_dir)
        if isinstance(meta_dir, str) and meta_dir
        else (ws_root / pkg.path if pkg.path != "." else ws_root)
    )
    return _package.ConanPackageView(
        directory=pkg_dir,
        path=pkg.path,
        name=pkg.name,
        extensions=_package._expand_extensions(pkg.extensions),
        depends=deps,
    )


def _root_and_pkg(step_input: StepInput) -> tuple[Path, _package.ConanPackageView]:
    ws_root = Path(str(answer("workshop.workspace-dir")))
    scoped = cast("list[Mapping[str, Any]]", step_input.config["scoped_packages"])
    return ws_root, _as_view(ws_root, PackageInfo.from_data(scoped[0]))


def _phase_inputs(step_input: StepInput) -> Mapping[str, Any]:
    raw = step_input.config.get("phase_inputs")
    return raw if isinstance(raw, Mapping) else {}


def profile(step_input: StepInput) -> UnitResult:
    """Make conan's default profile name a compiler before a build runs through it."""
    ws_root = Path(str(answer("workshop.workspace-dir")))
    for line in _package.ensure_profile(ws_root):
        print(line)
    return UnitResult(unit=step_input.target, status="ok")


def stamp(step_input: StepInput) -> UnitResult:
    """Write the engine's version into the recipe and raise its floors there."""
    _ws_root, pkg = _root_and_pkg(step_input)
    p_inputs = _phase_inputs(step_input)
    version = str(p_inputs["version"])
    floors = cast("Mapping[str, str]", p_inputs["floors"])
    changed: list[str] = []
    if _package.names_a_reference(pkg):
        changed += _package.stamp_version(pkg).stamp(version)
    changed += _package.raise_floors(pkg, floors)
    return UnitResult(
        unit=step_input.target,
        status="ok",
        reads={"provides": {"changed": list(dict.fromkeys(changed))}},
    )


def build(step_input: StepInput) -> UnitResult:
    """Build the package into the conan cache and save its archive under ``dist/``."""
    ws_root, pkg = _root_and_pkg(step_input)
    if not _package.names_a_reference(pkg):
        return UnitResult(unit=step_input.target, status="ok")
    dist = pkg.directory / "dist"
    shutil.rmtree(dist, ignore_errors=True)
    build_dir = _package.build(pkg, ws_root)
    _package.save_cache(pkg, _package.current_version(pkg), dist)
    rel_build = build_dir.resolve().relative_to(ws_root.resolve()).as_posix()
    return UnitResult(
        unit=step_input.target,
        status="ok",
        reads={"provides": {"conan-package": rel_build}},
    )


def publish(step_input: StepInput) -> UnitResult:
    """Upload the package to the registry target the engine resolved."""
    ws_root, pkg = _root_and_pkg(step_input)
    if not _package.names_a_reference(pkg):
        return UnitResult(unit=step_input.target, status="ok")
    p_inputs = _phase_inputs(step_input)
    version = str(p_inputs["version"])
    target = _package.ConanTarget.from_table(
        cast("Mapping[str, object]", p_inputs["registry-target"])
    )
    published = _package.publish_artifact(
        pkg,
        ws_root,
        version=version,
        target=target,
        prebuilt=bool(p_inputs["prebuilt"]),
    )
    return UnitResult(
        unit=step_input.target,
        status="ok",
        reads={"provides": {"conan-published": published}},
    )
