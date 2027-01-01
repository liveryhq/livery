"""What continuous integration decided about a run, its legs and its trees."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, TypeVar

from livery.workshop_sdk._asking import ask_workspace, strings
from livery.workshop_sdk._host import answer
from livery.workshop_sdk._packages import Package
from livery.workshop_sdk._runs import (
    BatchMember,
    LegScope,
    NarrowedPlan,
    RunContext,
    VerifiedBranch,
    VerifiedPlan,
)

_T = TypeVar("_T")


def ci_run() -> RunContext | None:
    """The CI run this process belongs to, or ``None`` outside one."""
    found = answer("workshop.ci-run")
    return found if isinstance(found, RunContext) else None


def python_matrix(root: Path) -> list[str]:
    """The Python versions the workspace at *root* supports, oldest first."""
    return list(strings(ask_workspace("python-matrix", root)))


def check_legs(root: Path) -> list[str]:
    """The label of every check leg a full run of *root* has."""
    return list(strings(ask_workspace("check-legs", root)))


def optional_check_legs(root: Path) -> list[str]:
    """The label of every check leg *root* runs only for packages that ask for it."""
    return list(strings(ask_workspace("check-legs", root, optional=True)))


def default_runners(root: Path) -> tuple[str, ...]:
    """The runners ``[ci] runners`` of *root* names."""
    return strings(ask_workspace("runners", root))


def allowed_runners(root: Path) -> tuple[str, ...]:
    """Every runner *root* names: the default ones, then the optional ones."""
    return strings(ask_workspace("runners", root, optional=True))


def skipped_runners(root: Path) -> frozenset[str]:
    """The runners a person told *root*'s CI to go without for now."""
    return frozenset(ask_workspace("skipped-runners", root))


def planned_skipped_runners(
    root: Path, run_id: str, *, expected_tree: str = ""
) -> tuple[tuple[str, ...], str]:
    """The runners the run *run_id* was planned without, and why that is unknown.

    Args:
        root: The workspace.
        run_id: The run.
        expected_tree: The tree the plan must be about; a plan about
            another tree counts for nothing.

    Returns:
        The runners, and an empty string, or the reason the plan could
        not be read.
    """
    runners, why = ask_workspace(
        "planned-skipped-runners", root, run_id=run_id, expected_tree=expected_tree
    )
    return strings(runners), str(why)


def main_check_policy(root: Path) -> str:
    """When *root* checks ``main`` again: ``always``, ``if-unproved`` or ``never``."""
    return str(ask_workspace("main-check-policy", root))


def leg_scope(root: Path) -> LegScope:
    """What the gate ran on this leg, from the marker it left at *root*."""
    return _record(ask_workspace("leg-scope", root), LegScope)


def filter_test_files_for_leg(
    root: Path,
    package: Package,
    files: Sequence[str],
    *,
    run: RunContext | None = None,
    leg: str = "",
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Split *files* of *package* into those this leg runs and those it leaves.

    Args:
        root: The workspace.
        package: The package whose ``[[ci.test-routes]]`` decide.
        files: The test files.
        run: The CI run, when there is one.
        leg: A leg's label, to ask about another leg than this process's.
    """
    kept, left = ask_workspace(
        "leg-test-files", root, package=package, files=list(files), run=run, leg=leg
    )
    return strings(kept), strings(left)


def read_verified_plan(root: Path, run_id: str) -> tuple[VerifiedPlan | None, str]:
    """What the run *run_id* found proved already, and why that is unknown.

    Returns:
        The plan and an empty string, ``None`` and an empty string when
        the run found nothing proved, or ``None`` and the reason.
    """
    found, why = ask_workspace("verified-plan", root, run_id=run_id)
    return found if isinstance(found, VerifiedPlan) else None, str(why)


def read_narrowed_plan(root: Path, run_id: str) -> tuple[NarrowedPlan | None, str]:
    """How the run *run_id* was narrowed, and why that is unknown.

    Returns:
        The plan and an empty string, ``None`` and an empty string when
        the run was not narrowed, or ``None`` and the reason.
    """
    found, why = ask_workspace("narrowed-plan", root, run_id=run_id)
    return found if isinstance(found, NarrowedPlan) else None, str(why)


def head_tree_id(root: Path) -> str:
    """The git tree of *root*'s ``HEAD``; empty when git cannot say."""
    return str(ask_workspace("head-tree", root))


def batch_member(root: Path, run: RunContext | None) -> BatchMember | None:
    """The batch that proved ``HEAD``'s tree, when *run* is its push to ``main``.

    ``None`` for any other run, and for a tree no batch proved.
    """
    found = ask_workspace("batch-member", root, run=run)
    return found if isinstance(found, BatchMember) else None


def batch_record_bases(root: Path, branch: str) -> tuple[str, ...]:
    """The branches whose records the merge queue batch *branch* may read.

    Empty when *branch* is no batch, or what it is made of cannot be read.
    """
    return strings(ask_workspace("batch-record-bases", root, branch=branch))


def proved_tree_branch(root: Path, tree: str) -> str:
    """The branch whose run proved the git tree *tree*; empty when none did."""
    return str(ask_workspace("proved-tree-branch", root, tree=tree))


def verified_branch(root: Path) -> VerifiedBranch:
    """The pull request branch whose proof covers the checkout at *root*."""
    return _record(ask_workspace("verified-branch", root), VerifiedBranch)


def leave_section(
    root: Path, name: str, packages: Mapping[str, float], *, unit: str = ""
) -> str:
    """Leave the numbers *packages* as the section *name* of this run's row.

    Args:
        root: The workspace.
        name: The section.
        packages: A number for each package.
        unit: What the numbers count, such as ``%``.

    Returns:
        A line saying where the section is.
    """
    return str(
        ask_workspace(
            "leave-section", root, name=name, packages=dict(packages), unit=unit
        )
    )


def state_store_settings(root: Path) -> dict[str, Any]:
    """How the state store of *root* is opened, as the keywords of its constructor."""
    return dict(ask_workspace("state-store-settings", root))


def forge_repository(root: Path) -> str:
    """The name of *root*'s repository on its forge, without its owner.

    Raises:
        Failed: When the contract and the remote name none.
    """
    return str(ask_workspace("forge-repository", root))


def _record(value: object, wanted: type[_T]) -> _T:
    if not isinstance(value, wanted):
        raise TypeError(
            f"the host answered with {type(value).__name__}, not {wanted.__name__}"
        )
    return value
