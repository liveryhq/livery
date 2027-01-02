"""How an extension for a benchmark tool is asked to run a package's benchmarks."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from livery.extensions.benchmarks._results import Result
from livery.workshop_sdk import Query


@dataclass(frozen=True)
class Request:
    """One part of a package's benchmarks to run.

    Attributes:
        tree: The checkout to measure. It is the workspace itself, or another commit
            checked out below it.
        package: The package's path in the checkout.
        part: The part to run, one of those the tool named.
        only: Run only the benchmarks whose name contains this; all when empty.
        quick: Give a rough answer in less time.
        build: The folder for build output. Each checkout has its own.
        scratch: An empty folder for this run.
        env: The environment variables to give the benchmarks, such as the temporary
            folder they write to.
    """

    tree: Path
    package: str
    part: str
    only: str
    quick: bool
    build: Path
    scratch: Path
    env: Mapping[str, str] = field(default_factory=dict[str, str])


@dataclass(frozen=True)
class Tool:
    """What a benchmark tool can do for a package.

    Attributes:
        parts: Names the parts of a package's benchmarks that can run on their own,
            from the checkout and the package's path. None when the package has no
            benchmarks for this tool.
        run: Runs one part and returns its results. It raises `ValueError` when a
            benchmark fails or its results cannot be read.
    """

    parts: Callable[[Path, str], tuple[str, ...]]
    run: Callable[[Request], tuple[Result, ...]]


#: Each listed extension for a benchmark tool answers with its tools, by name.
TOOLS: Query[Mapping[str, Tool]] = Query("benchmarks.tools")


def tools_by_name(answers: Mapping[str, Any], lookup: object) -> dict[str, Tool]:
    """Combine the answers to ``benchmarks.tools``: each extension's tools, by name.

    Raises:
        ValueError: When two extensions answer with the same tool, naming both.
    """
    del lookup
    found: dict[str, Tool] = {}
    by: dict[str, str] = {}
    for extension, tools in answers.items():
        for name, tool in dict(tools).items():
            if name in found:
                raise ValueError(
                    f"{by[name]} and {extension} both run the benchmarks of {name};"
                    " one extension runs each"
                )
            found[name] = tool
            by[name] = extension
    return found
