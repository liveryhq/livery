"""The cmake extension's steps: the gate build's configure and compile, and ctest."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path

from livery.extensions.cmake import _build
from livery.workshop_sdk import Package, StepInput, UnitResult, answer


def _step_pkg(step: StepInput) -> tuple[Path, Package | None]:
    root = Path(str(answer("workshop.workspace-dir")))
    scoped = step.config.get("scoped_packages")
    if not isinstance(scoped, list) or not scoped or not isinstance(scoped[0], Mapping):
        return root, None
    info = scoped[0]
    rel = str(info["path"])
    meta_raw = info.get("metadata")
    meta = meta_raw if isinstance(meta_raw, Mapping) else {}
    raw_dir = meta.get("directory")
    pkg_dir = Path(raw_dir) if isinstance(raw_dir, str) and raw_dir else (root / rel)
    raw_exts = info.get("extensions")
    exts = tuple(str(e) for e in (raw_exts if isinstance(raw_exts, list) else ()))
    return root, Package(
        directory=pkg_dir,
        path=rel,
        name=str(info.get("name", "")),
        depends=(),
        extensions=exts,
    )


def _step_args(step: StepInput) -> tuple[str, ...]:
    raw = step.config.get("arguments")
    return tuple(str(a) for a in raw) if isinstance(raw, (list, tuple)) else ()


def _step_selection(step: StepInput) -> tuple[str, ...]:
    raw = step.config.get("selection")
    return tuple(str(s) for s in raw) if isinstance(raw, (list, tuple)) else ()


def configure(step: StepInput) -> UnitResult:
    """Configure the package's gate build into ``build/gate``."""
    _root, pkg = _step_pkg(step)
    if pkg is None or not _build.is_standalone_cmake_package(pkg):
        return UnitResult(unit=step.target, status="skipped")
    _build.configure(pkg, _step_args(step))
    return UnitResult(unit=step.target, status="ok")


def compile(step: StepInput) -> UnitResult:
    """Build the configured gate build, incrementally."""
    _root, pkg = _step_pkg(step)
    if pkg is None or not _build.is_standalone_cmake_package(pkg):
        return UnitResult(unit=step.target, status="skipped")
    _build.compile(pkg, _step_args(step))
    return UnitResult(unit=step.target, status="ok")


def ctest(step: StepInput) -> UnitResult:
    """Run ctest over the gate build: every test, or the selection's alone."""
    root, pkg = _step_pkg(step)
    if pkg is None or not _build.is_standalone_cmake_package(pkg):
        return UnitResult(unit=step.target, status="skipped")
    _build.test(pkg, root, selection=_step_selection(step), arguments=_step_args(step))
    return UnitResult(unit=step.target, status="ok")
