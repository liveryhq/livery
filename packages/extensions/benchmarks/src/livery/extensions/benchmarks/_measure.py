"""Run a package's benchmarks, once or in turns with those of another commit."""

from __future__ import annotations

import shutil
import tempfile
from collections.abc import Callable, Generator, Mapping, Sequence
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path
from statistics import median

from livery import git
from livery.extensions.benchmarks._results import Result
from livery.extensions.benchmarks._tools import Request, Tool
from livery.footman import fail

#: Where this extension keeps build output and the second checkout.
HOME = ".workshop/benchmarks"

#: A result's tool, part, name and metric.
Key = tuple[str, str, str, str]


@dataclass(frozen=True)
class Side:
    """One of the checkouts that are measured."""

    label: str
    tree: Path
    build: Path


@contextmanager
def checkout(root: Path, commit: str) -> Generator[Path]:
    """Check *commit* out below the workspace *root*, and remove it afterwards."""
    home = root / HOME
    home.mkdir(parents=True, exist_ok=True)
    at = Path(tempfile.mkdtemp(prefix="commit-", dir=home)) / "tree"
    try:
        git.worktree_add(root, at, commit, detach=True)
    except git.GitError as error:
        shutil.rmtree(at.parent, ignore_errors=True)
        fail(str(error))
    try:
        yield at
    finally:
        with suppress(git.GitError):
            git.worktree_remove(root, at)
        shutil.rmtree(at.parent, ignore_errors=True)


def _run_part(
    tool: str,
    runner: Tool,
    side: Side,
    package: str,
    part: str,
    only: str,
    quick: bool,
    env: Mapping[str, str],
) -> dict[Key, Result]:
    with tempfile.TemporaryDirectory(prefix="bench-") as scratch:
        try:
            results = runner.run(
                Request(
                    tree=side.tree,
                    package=package,
                    part=part,
                    only=only,
                    quick=quick,
                    build=side.build,
                    scratch=Path(scratch),
                    env=env,
                )
            )
        except ValueError as error:
            fail(f"{package}: {tool} {part} ({side.label}): {error}")
    found: dict[Key, Result] = {}
    for result in results:
        key = (tool, part, result.name, result.metric)
        if key in found:
            fail(f"{package}: {tool} {part} has two results for {result.name}")
        found[key] = result
    return found


def measure(
    tools: Mapping[str, Tool],
    sides: Sequence[Side],
    package: str,
    *,
    rounds: int = 1,
    part: str = "",
    only: str = "",
    quick: bool = False,
    env: Mapping[str, str] | None = None,
    say: Callable[[str], None] = print,
) -> list[dict[Key, list[Result]]]:
    """Run *package*'s benchmarks in each of *sides* and return the results of each.

    The sides take turns for each part, and the one that goes first changes every
    round. So a change in the machine's speed reaches them all. The benchmarks get the
    variables in *env*.
    """
    found: list[dict[Key, list[Result]]] = [{} for _ in sides]
    owned = [
        [
            (tool, name)
            for tool, runner in tools.items()
            for name in runner.parts(side.tree, package)
        ]
        for side in sides
    ]
    work = dict.fromkeys(entry for entries in owned for entry in entries)
    if not work:
        fail(f"{package} has no benchmarks that a listed extension can run")
    if part:
        names = ", ".join(sorted({name for _, name in work}))
        work = {entry: None for entry in work if entry[1] == part}
        if not work:
            fail(f"{package} has no benchmark part {part}; it has {names}")
    for tool, name in work:
        for turn in range(rounds):
            order = list(range(len(sides)))
            if turn % 2:
                order.reverse()
            for index in order:
                if (tool, name) not in owned[index]:
                    continue
                side = sides[index]
                note = f", round {turn + 1} of {rounds}" if rounds > 1 else ""
                say(f"  {tool} {name}: {side.label}{note}")
                for key, result in _run_part(
                    tool, tools[tool], side, package, name, only, quick, env or {}
                ).items():
                    found[index].setdefault(key, []).append(result)
    if not any(found):
        fail(f"no benchmark of {package} has {only!r} in its name")
    return found


def merged(rounds: Sequence[Result]) -> Result:
    """One result for several rounds of the same benchmark.

    With more than one round the range is the one the rounds cover, because a second
    run differs more than the range of a single run says.
    """
    first = rounds[0]
    if len(rounds) == 1:
        return first
    values = [result.value for result in rounds]
    return Result(
        name=first.name,
        metric=first.metric,
        unit=first.unit,
        value=median(values),
        low=min(values),
        high=max(values),
        samples=sum(result.samples for result in rounds),
    )


def changed(before: Result, after: Result) -> bool:
    """Whether two results differ by more than the measurement explains.

    Their ranges do not touch, and the difference is larger than either range.
    """
    apart = before.high < after.low or after.high < before.low
    widest = max(before.high - before.low, after.high - after.low)
    return apart and abs(after.value - before.value) > widest
