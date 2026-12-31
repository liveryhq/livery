"""Phase step adapters for the Astro workshop extension."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from livery.extensions.astro import _links, _node
from livery.footman import fail
from livery.workshop_sdk import StepInput, UnitResult, answer


@dataclass(frozen=True)
class _PkgRef:
    directory: Path
    path: str


def _step_context(step: StepInput) -> tuple[Path, _PkgRef, tuple[str, ...]]:
    root = Path(str(answer("workshop.workspace-dir")))
    rel = step.target if step.target != "." else ""
    pkg_dir = root / rel if rel else root
    raw_args = step.config.get("arguments")
    args = (
        tuple(str(item) for item in raw_args)
        if isinstance(raw_args, (list, tuple))
        else ()
    )
    return root, _PkgRef(directory=pkg_dir, path=rel), args


def sync(step: StepInput) -> UnitResult:
    """Install locked npm dependencies for the Astro package when changed."""
    root, pkg, _args = _step_context(step)
    _node.sync_package(pkg, root)
    return UnitResult(unit=step.target, status="ok")


def typecheck(step: StepInput) -> UnitResult:
    """Run ``astro check`` over the Astro package."""
    root, pkg, args = _step_context(step)
    _node.typecheck_package(pkg, args, root=root)
    return UnitResult(unit=step.target, status="ok")


def build(step: StepInput) -> UnitResult:
    """Build the Astro static site and provide its output under ``astro-site``."""
    root, pkg, args = _step_context(step)
    site_dir = _node.build_package(pkg, args, root=root)
    rel_site = site_dir.relative_to(root).as_posix()
    return UnitResult(
        unit=step.target,
        status="ok",
        reads={"provides": {"astro-site": rel_site}},
    )


def lint_links(step: StepInput) -> UnitResult:
    """Verify every internal link, asset path, and anchor in the built site."""
    _root, pkg, _args = _step_context(step)
    problems = _links.check_html_links(pkg.directory / _node.DIST_DIR)
    if problems:
        formatted = "\n  ".join(problems)
        fail(f"{pkg.path}: broken links in built Astro site:\n  {formatted}")
    return UnitResult(unit=step.target, status="ok")


def clean(step: StepInput) -> UnitResult:
    """Remove generated ``dist/`` and ``.astro/`` directories."""
    _root, pkg, _args = _step_context(step)
    _node.clean_package(pkg)
    return UnitResult(unit=step.target, status="ok")


def run(step: StepInput) -> UnitResult:
    """Start ``astro dev`` or ``astro preview`` and record its exit code."""
    root, pkg, args = _step_context(step)
    phase_inputs = step.config.get("phase_inputs")
    name = (
        str(phase_inputs.get("executable") or "")
        if isinstance(phase_inputs, Mapping)
        else ""
    )
    code = _node.run_executable(pkg, name, args, root=root)
    return UnitResult(
        unit=step.target,
        status="ok",
        reads={"exit_code": code},
    )
