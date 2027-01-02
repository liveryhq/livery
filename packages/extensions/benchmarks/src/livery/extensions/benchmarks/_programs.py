"""The benchmarks that a package runs as plain programs, without a benchmark tool."""

from __future__ import annotations

import os
from typing import TYPE_CHECKING

from livery.extensions.benchmarks._results import (
    RESULTS_VARIABLE,
    Result,
    read_results,
)
from livery.extensions.benchmarks._tools import Request, Tool
from livery.footman import run
from livery.workshop_sdk import discover_packages, read_package_contract

if TYPE_CHECKING:
    from pathlib import Path


def _commands(tree: Path, package: str) -> dict[str, list[str]]:
    for found in discover_packages(tree):
        if found.path == package:
            table = read_package_contract(found).get("benchmarks", {})
            return {
                program["name"]: list(program["command"])
                for program in table.get("programs", ())
            }
    return {}


def _parts(tree: Path, package: str) -> tuple[str, ...]:
    return tuple(_commands(tree, package))


def _run(request: Request) -> tuple[Result, ...]:
    results = request.scratch / "results.jsonl"
    done = run(
        _commands(request.tree, request.package)[request.part],
        cwd=request.tree / request.package,
        env={**os.environ, **request.env, RESULTS_VARIABLE: str(results)},
        nofail=True,
        recorded=False,
    )
    if done.code != 0:
        raise ValueError(f"exited {done.code}:\n{done.stdout}{done.stderr}".rstrip())
    found = read_results(results)
    if not found:
        raise ValueError(f"wrote no result to the file that {RESULTS_VARIABLE} names")
    return tuple(result for result in found if request.only in result.name)


#: Runs the programs that a package's ``[[benchmarks.programs]]`` lists.
PROGRAMS = Tool(parts=_parts, run=_run)
