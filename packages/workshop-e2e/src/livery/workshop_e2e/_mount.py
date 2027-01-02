"""Footman plugin entry for the workshop self-testing loop and scale bench."""

from __future__ import annotations

from typing import Annotated

from livery import git
from livery.footman import doc, group
from livery.workshop_e2e._e2e import _WORKSHOP_TESTS
from livery.workshop_e2e._e2e import e2e as _e2e_impl
from livery.workshop_e2e._fitness import DEFAULT_RUNS
from livery.workshop_e2e._fitness import ci_fitness as _fitness_impl
from livery.workshop_e2e._scale import DEFAULT_COUNTS
from livery.workshop_e2e._scale import ci_scale as _scale_impl

ci = group("ci", help="The head commit's CI runs")

if _WORKSHOP_TESTS.is_dir():

    @ci.task(name="e2e", serial=True)
    @git.unsigned
    def ci_e2e(
        forge: str = "gitea",
        fresh: bool = False,
        scenario: str = "",
        env: str = "e2e",
        purge_cache: bool = False,
        extension: str = "",
        from_main: bool = False,
        with_queue: bool = False,
        local_toolroom_index: Annotated[
            bool,
            doc(
                "build, sign, and serve this checkout's toolroom records"
                " locally for offline/unreleased record testing"
            ),
        ] = False,
    ) -> None:
        """Exercise the CI and release story on a local environment, by scenario."""
        _e2e_impl(
            forge=forge,
            fresh=fresh,
            scenario=scenario,
            env=env,
            purge_cache=purge_cache,
            extension=extension,
            from_main=from_main,
            with_queue=with_queue,
            local_toolroom_index=local_toolroom_index,
        )


@ci.task(name="scale")
@git.unsigned
def ci_scale(
    python: Annotated[int, doc("members born from python-library")] = DEFAULT_COUNTS[
        "python-library"
    ],
    cpp: Annotated[int, doc("members born from cpp-package")] = DEFAULT_COUNTS[
        "cpp-package"
    ],
    nanobind: Annotated[int, doc("members born from nanobind-module")] = DEFAULT_COUNTS[
        "nanobind-module"
    ],
    keep: Annotated[
        str, doc("build the fixture in this new directory and keep it")
    ] = "",
) -> None:
    """Time sync, drift.check and check over a generated workspace."""
    _scale_impl(python=python, cpp=cpp, nanobind=nanobind, keep=keep)


@ci.task(name="fitness")
def ci_fitness(
    runs: Annotated[int, doc("how often each event is counted, per side")] = (
        DEFAULT_RUNS
    ),
    event: Annotated[str, doc("measure this event alone")] = "",
    folder: Annotated[
        str, doc("the folder to save and place; the Rust toolchain when empty")
    ] = "",
    at: Annotated[
        str, doc("measure on the disk of this folder; the temporary one when empty")
    ] = "",
    json_to: Annotated[str, doc("also write every measurement to this file")] = "",
) -> None:
    """Compare the Rust strongroom with the pure Python one, by whole events."""
    _fitness_impl(runs=runs, event=event, folder=folder, at=at, json_to=json_to)
