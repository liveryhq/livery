"""What a running step asks: its packages, its files, its options, its verdicts."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

from livery.workshop_sdk._asking import ask_workspace, paths, strings
from livery.workshop_sdk._errors import SdkError
from livery.workshop_sdk._host import answer
from livery.workshop_sdk._packages import Package
from livery.workshop_sdk._types import StepInput, UnitResult


def workspace_dir() -> Path:
    """The root of the workspace the bound host answers about."""
    return Path(str(answer("workshop.workspace-dir")))


def step_package(step: StepInput) -> Package:
    """The package a step over one package runs for.

    Raises:
        SdkError: With ``code="invalid_payload"`` when *step* runs for the
            workspace and not for a package.
    """
    for package in scoped_packages():
        if package.path == step.target:
            return package
    raise SdkError(
        f"{step.target!r} is no package of this step", code="invalid_payload"
    )


def step_reads(step: StepInput, key: str) -> Any:
    """The value under *key*, one of the keys the step's table ``reads``.

    A path inside the workspace comes relative to its root, and any other
    path absolute.

    Raises:
        SdkError: With ``code="invalid_payload"`` when the step does not
            read *key*.
    """
    given = step.config.get("phase_inputs")
    if not isinstance(given, Mapping) or key not in given:
        raise SdkError(f"the step reads no {key!r}", code="invalid_payload")
    return given[key]


def judged(step: StepInput, refusal: str = "") -> UnitResult:
    """The result of a step that judges all it was given as one.

    Args:
        step: What the step was given.
        refusal: What is wrong and what to do about it; empty when nothing
            is wrong.
    """
    return UnitResult(
        unit=step.target, status="failed" if refusal else "ok", message=refusal
    )


def provided(step: StepInput, values: Mapping[str, Any]) -> UnitResult:
    """The result of a step that gives *values* to the steps after it.

    Args:
        step: What the step was given.
        values: A value for each key the step's table ``provides``; a path
            is its name.
    """
    return UnitResult(unit=step.target, status="ok", reads={"provides": dict(values)})


def step_packages() -> tuple[Package, ...]:
    """Every package of the run the step belongs to, whichever the step judges."""
    return tuple(answer("workshop.step-packages"))


def scoped_packages() -> tuple[Package, ...]:
    """The packages the running step judges in this run."""
    return tuple(answer("workshop.step-packages", payload={"scoped": True}))


def selected_files() -> frozenset[str] | None:
    """The files the running step judges; ``None`` for every file it reads.

    A workspace step that declares ``inputs`` judges, in a run that knows
    what changed, the changed files among its inputs and what its
    ``widen`` reference adds.
    """
    found = answer("workshop.selected-files")
    return None if found is None else frozenset(found)


def claimed_files(package: Package) -> tuple[Path, ...]:
    """The files of *package* that the run names and the running step takes.

    Empty when the run names no files: then the step judges every file it
    reads.
    """
    return paths(answer("workshop.claimed-files", payload={"package": package.path}))


def packages_reached_by_tests() -> frozenset[str]:
    """The packages a scoped run reaches by their changed tests alone, by path.

    A step that judges something else than tests leaves them out. Empty in
    a run over every package.
    """
    return frozenset(strings(answer("workshop.packages-reached-by-tests")))


def record_target_verdicts(verdicts: Mapping[str, str]) -> None:
    """Record a verdict for each package a step over several packages ran.

    Args:
        verdicts: ``green``, ``red``, ``unfinished`` or ``skipped`` by
            package path. Outside a step's run nothing is recorded.
    """
    answer("workshop.record-verdicts", payload={"verdicts": dict(verdicts)})


def mark_unit_skipped() -> None:
    """Report the running step as skipped: it found nothing to judge."""
    answer("workshop.mark-skipped")


def step_option(step: str, package: Package, option: str) -> object:
    """The value of *option* of the step *step* for *package*."""
    return answer(
        "workshop.option-value",
        payload={"step": step, "package": package, "option": option},
    )


def step_extensions(step: str) -> tuple[str, ...]:
    """The extensions whose packages the step *step* judges."""
    return strings(answer(f"workshop.step-extensions:{step}"))


def run_phase(root: Path, phase: str, *, outputs: Iterable[str] = ()) -> None:
    """Run the steps of a phase the gate never runs, over the workspace at *root*.

    Args:
        root: The workspace.
        phase: The phase, one declared with ``gated = false``.
        outputs: The paths this run writes that no step declares.

    Raises:
        Exception: The first failing step's, once every step ran.
    """
    ask_workspace("run-phase", root, phase=phase, outputs=list(outputs))
