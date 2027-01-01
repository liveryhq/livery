"""The python extension's steps: a package's lifecycle phases and its isolated test."""

from __future__ import annotations

from pathlib import Path

from livery.extensions.python import _backend
from livery.workshop_sdk import (
    RegistryTarget,
    StepInput,
    UnitResult,
    provided,
    step_package,
    step_reads,
    workspace_dir,
)


def stamp(step: StepInput) -> UnitResult:
    """Write the engine's version into ``pyproject.toml`` and raise its floors there.

    The version goes into ``pyproject.toml`` alone; each requirement on one
    of the engine's floors, a member released with this one, takes that
    member's version.
    """
    changed = _backend.stamp(
        step_package(step), str(step_reads(step, "version")), step_reads(step, "floors")
    )
    return provided(step, {"changed": changed})


def build(step: StepInput) -> UnitResult:
    """Build the package's wheel and sdist into its ``dist/``, at the engine's epoch."""
    built = _backend.build(
        step_package(step), workspace_dir(), epoch=int(step_reads(step, "epoch"))
    )
    return provided(step, {"python-distributions": str(built)})


def publish(step: StepInput) -> UnitResult:
    """Upload the built distributions to the registry target the engine resolved."""
    published = _backend.publish_artifact(
        step_package(step),
        workspace_dir(),
        version=str(step_reads(step, "version")),
        target=RegistryTarget.from_table(step_reads(step, "registry-target")),
    )
    return provided(step, {"python-published": published})


def isolated_test(step: StepInput) -> UnitResult:
    """Test the built wheel in a fresh venv at the engine's resolution; what it got."""
    root = workspace_dir()
    resolved = _backend.isolated_test(
        step_package(step),
        root,
        release_dirs=tuple(root / path for path in step_reads(step, "release-dirs")),
        resolution=str(step_reads(step, "resolution")),
    )
    return provided(step, {"resolved": dict(resolved)})


def run(step: StepInput) -> UnitResult:
    """Start the script the engine names with the words after the dashes; its code."""
    code = _backend.run_script(
        step_package(step),
        workspace_dir(),
        str(step_reads(step, "executable")),
        tuple(step.config["arguments"]),
    )
    return UnitResult(unit=step.target, status="ok", reads={"exit_code": code})


def verify(step: StepInput) -> UnitResult:
    """Install the released version alone and run its tests at the engine's tree."""
    code = _backend.verify(
        step_package(step),
        tree=Path(workspace_dir(), step_reads(step, "tree")),
        version=str(step_reads(step, "version")),
        python=str(step_reads(step, "interpreter")),
        index=str(step_reads(step, "index")),
        extras=str(step_reads(step, "extras")),
    )
    return provided(step, {"exit-code": code})
