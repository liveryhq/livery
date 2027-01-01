"""What a step's verdict varies over, and which CI leg runs the step.

A step names the dimensions its verdict depends on in ``variants``: none
for a linter, ``os`` for a native build, ``os`` and ``python`` for a test
suite. CI runs the step once for each combination of those dimensions
its legs have, on the first leg that has it, and a stored proof counts
wherever those dimensions agree.

`os` and `python` are built in. An extension declares a further
dimension in its ``[variants]`` table, and the workspace says which value
each runner has under ``[ci.variants.<dimension>]``.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from livery.footman import fail

if TYPE_CHECKING:
    from livery.workshop._ci_context import RunContext

#: The operating system a leg runs on.
OS = "os"

#: The Python version a leg runs.
PYTHON = "python"

#: The dimensions every workspace has.
BUILTIN: tuple[str, ...] = (OS, PYTHON)

#: The leg of the steps that vary over nothing, and its job's name.
BASE_LEG = "base"

#: What a step varies over when its declaration names nothing.
DEFAULT: tuple[str, ...] = BUILTIN


def runner_values(ci: Mapping[str, Any], runner: str) -> tuple[tuple[str, str], ...]:
    """Read the value *runner* has in each dimension ``[ci.variants]`` declares.

    Args:
        ci: The root contract's ``[ci]`` table.
        runner: The runner's logical name, as ``[ci] runners`` spells it.

    Returns:
        Sorted ``(dimension, value)`` pairs. A dimension whose table does
        not name the runner is left out, and reads as no value.

    Raises:
        Failed: when a table names a runner the workspace does not list.
    """
    from livery.workshop._runners import allowed_runners

    table = ci.get("variants")
    if not isinstance(table, Mapping) or not table:
        return ()
    listed = allowed_runners(ci)
    for name, values in table.items():
        unknown = (
            sorted(set(values) - set(listed)) if isinstance(values, Mapping) else []
        )
        if unknown:
            fail(
                f"[ci.variants.{name}] names {', '.join(unknown)}, which [ci] does"
                f" not list; its runners are {', '.join(listed)}"
            )
    return tuple(
        sorted(
            (str(name), str(values[runner]))
            for name, values in table.items()
            if isinstance(values, Mapping) and runner in values
        )
    )


@dataclass(frozen=True)
class Leg:
    """One CI leg as the dimensions see it.

    Attributes:
        runner: The runner's logical name.
        python: The Python version the leg runs, as its label spells it.
        values: The leg's value in each further dimension.
    """

    runner: str
    python: str
    values: tuple[tuple[str, str], ...] = ()

    def along(self, variants: Iterable[str]) -> tuple[str, ...]:
        """Read the leg's value in each of *variants*; empty where it has none."""
        known = {OS: self.runner, PYTHON: self.python, **dict(self.values)}
        return tuple(known.get(name, "") for name in variants)


@dataclass(frozen=True)
class LegShare:
    """Which steps one leg runs, among the legs of its run.

    Attributes:
        leg: The leg, or None away from CI and on a leg whose runner
            nothing names, where every step runs.
        legs: Every leg of the run, the primary one first.
    """

    leg: Leg | None = None
    legs: tuple[Leg, ...] = field(default=())

    def owner(self, variants: tuple[str, ...]) -> Leg | None:
        """The leg that runs a step varying over *variants* for this leg's values."""
        if self.leg is None:
            return None
        mine = self.leg.along(variants)
        return next((leg for leg in self.legs if leg.along(variants) == mine), self.leg)

    def runs(self, variants: tuple[str, ...]) -> bool:
        """Whether this leg runs a step varying over *variants*."""
        owner = self.owner(variants)
        return owner is None or owner == self.leg


def leg_share(root: Path, *, run: RunContext | None, leg: str = "") -> LegShare:
    """Work out which steps a CI leg runs.

    Args:
        root: The workspace root.
        run: The CI run, or None away from CI.
        leg: The leg's label; the run's own when empty.

    Returns:
        The leg's share. Every step runs away from CI, and wherever the
        leg's runner cannot be told, so nothing is left out by mistake.
    """
    from livery.workshop._contract import load_contract
    from livery.workshop._pythons import gate_pythons
    from livery.workshop._runners import (
        active_ci_runner,
        primary_ci_runner,
        root_runners,
        version_of_leg,
    )

    contract_path = root / "workshop.toml"
    if (run is None and not leg) or not contract_path.is_file():
        return LegShare()
    ci = load_contract(contract_path).get("ci") or {}
    active = active_ci_runner(ci, run=run, leg=leg)
    if not active:
        return LegShare()
    listed = root_runners(ci)
    primary = (
        primary_ci_runner(root, run=run) if run is not None else next(iter(listed), "")
    )
    if not primary:
        return LegShare()
    versions = tuple(reversed(gate_pythons(root)))
    version = version_of_leg(leg or (run.leg if run is not None else ""))
    if version not in versions:
        version = versions[0]
    runners = tuple(dict.fromkeys((primary, *listed, active)))
    legs = tuple(
        Leg(runner, python, runner_values(ci, runner))
        for runner in runners
        for python in versions
    )
    return LegShare(Leg(active, version, runner_values(ci, active)), legs)
