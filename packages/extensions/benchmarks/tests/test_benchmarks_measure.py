"""Results, turns and the comparison, with a made-up benchmark tool."""

from __future__ import annotations

import json
import subprocess
from collections.abc import Callable
from pathlib import Path

import pytest

from livery.extensions.benchmarks import Request, Result, Tool, read_results
from livery.extensions.benchmarks._measure import (
    Side,
    changed,
    checkout,
    measure,
    merged,
)
from livery.extensions.benchmarks._report import amount, as_data, comparison, single
from livery.extensions.benchmarks._tools import tools_by_name
from livery.footman import Failed


def result(
    name: str, value: float, spread: float = 0.0, *, metric: str = "time"
) -> Result:
    unit = {"time": "ns", "memory": "bytes"}.get(metric, "count")
    return Result(name, metric, unit, value, value - spread, value + spread)


def tool(run: Callable[[Request], tuple[Result, ...]], *parts: str) -> dict[str, Tool]:
    return {"abacus": Tool(parts=lambda _tree, _package: parts, run=run)}


def side(label: str, tmp_path: Path) -> Side:
    return Side(label, tmp_path / label, tmp_path / "build" / label)


# --- the file of results ---


@pytest.mark.parametrize(
    "line",
    [
        "not json",
        "[1]",
        '{"name": "a", "metric": "time", "unit": "ns"}',
        '{"name": "", "metric": "time", "unit": "ns", "value": 1}',
        '{"name": "a", "metric": "time", "unit": "ns", "value": "1"}',
        '{"name": "a", "metric": "time", "unit": "ns", "value": true}',
        '{"name": "a", "metric": "time", "unit": "ns", "value": 1, "samples": "x"}',
    ],
)
def test_a_line_that_is_no_result_is_refused_by_its_number(
    line: str, tmp_path: Path
) -> None:
    at = tmp_path / "results"
    at.write_text(
        '{"name": "a", "metric": "time", "unit": "ns", "value": 1}\n\n' + line
    )
    with pytest.raises(ValueError, match="line 3 of the results is not a result"):
        read_results(at)


def test_a_program_that_wrote_no_file_has_no_results(tmp_path: Path) -> None:
    assert read_results(tmp_path / "absent") == ()


def test_a_value_alone_is_its_own_range(tmp_path: Path) -> None:
    at = tmp_path / "results"
    row = {"name": "a", "metric": "memory", "unit": "bytes", "value": 7}
    at.write_text(json.dumps(row) + "\n" + json.dumps({**row, "low": 6, "high": 9}))
    assert read_results(at) == (
        Result("a", "memory", "bytes", 7.0, 7.0, 7.0, 1),
        Result("a", "memory", "bytes", 7.0, 6.0, 9.0, 1),
    )


# --- running ---


def test_a_benchmark_that_fails_stops_the_run_and_says_why(tmp_path: Path) -> None:
    def crash(_request: Request) -> tuple[Result, ...]:
        raise ValueError("exited 3: boom")

    with pytest.raises(Failed, match=r"packages/acme: abacus beads \(here\): exited 3"):
        measure(tool(crash, "beads"), [side("here", tmp_path)], "packages/acme")


def test_a_package_without_benchmarks_is_refused(tmp_path: Path) -> None:
    with pytest.raises(Failed, match="has no benchmarks"):
        measure(tool(lambda _: ()), [side("here", tmp_path)], "packages/acme")


def test_an_unknown_part_is_refused_with_the_known_ones(tmp_path: Path) -> None:
    with pytest.raises(Failed, match="no benchmark part wires; it has beads, rods"):
        measure(
            tool(lambda _: (), "rods", "beads"),
            [side("here", tmp_path)],
            "packages/acme",
            part="wires",
        )


def test_a_filter_that_leaves_nothing_is_refused(tmp_path: Path) -> None:
    with pytest.raises(Failed, match="no benchmark of packages/acme has 'zzz'"):
        measure(
            tool(lambda _: (), "beads"),
            [side("here", tmp_path)],
            "packages/acme",
            only="zzz",
        )


def test_two_results_of_one_name_are_refused(tmp_path: Path) -> None:
    with pytest.raises(Failed, match="has two results for add"):
        measure(
            tool(lambda _: (result("add", 1), result("add", 2)), "beads"),
            [side("here", tmp_path)],
            "packages/acme",
        )


def test_the_sides_take_turns_and_the_first_one_changes(tmp_path: Path) -> None:
    asked: list[tuple[str, str, Path, str, bool]] = []
    folders: set[Path] = set()

    def run(request: Request) -> tuple[Result, ...]:
        assert request.scratch.is_dir()
        folders.add(request.scratch)
        asked.append(
            (
                request.tree.name,
                request.part,
                request.build,
                request.only,
                request.quick,
            )
        )
        return (result("add", len(asked)),)

    found = measure(
        tool(run, "beads", "rods"),
        [side("old", tmp_path), side("new", tmp_path)],
        "packages/acme",
        rounds=2,
        only="add",
        quick=True,
    )
    assert [(tree, part) for tree, part, *_ in asked] == [
        ("old", "beads"),
        ("new", "beads"),
        ("new", "beads"),
        ("old", "beads"),
        ("old", "rods"),
        ("new", "rods"),
        ("new", "rods"),
        ("old", "rods"),
    ]
    assert {(build.name, only, quick) for _, _, build, only, quick in asked} == {
        ("old", "add", True),
        ("new", "add", True),
    }
    assert len(folders) == 8
    assert [r.value for r in found[0]["abacus", "beads", "add", "time"]] == [1, 4]


def test_a_part_that_one_side_lacks_runs_on_the_other(tmp_path: Path) -> None:
    abacus = Tool(
        parts=lambda tree, _package: ("beads",) if tree.name == "new" else (),
        run=lambda _: (result("add", 1),),
    )
    before, after = measure(
        {"abacus": abacus},
        [side("old", tmp_path), side("new", tmp_path)],
        "packages/acme",
    )
    assert not before
    assert comparison(before, after) == [
        "  0 of 0 results changed",
        "  new: add (time)",
    ]
    assert comparison(after, before)[1] == "  gone: add (time)"


def test_two_extensions_cannot_run_the_same_tool() -> None:
    one = tool(lambda _: ())
    assert tools_by_name({"a": one, "b": {}}, None) == one
    with pytest.raises(ValueError, match="a and b both run the benchmarks of abacus"):
        tools_by_name({"a": one, "b": one}, None)


# --- what counts as changed ---


@pytest.mark.parametrize(
    ("before", "after", "expected"),
    [
        (result("add", 100, 5), result("add", 100, 5), False),
        # The ranges touch.
        (result("add", 100, 5), result("add", 108, 5), False),
        # They do not touch, but one side alone varies by more than the difference.
        (result("add", 100, 1), result("add", 115, 10), False),
        (result("add", 100, 5), result("add", 120, 5), True),
        (result("add", 120, 5), result("add", 100, 5), True),
        (result("add", 7), result("add", 8), True),
    ],
)
def test_a_change_is_larger_than_the_measurement_explains(
    before: Result, after: Result, expected: bool
) -> None:
    assert changed(before, after) is expected


def test_rounds_become_one_result_with_their_range() -> None:
    assert merged([result("add", 3, 1)]) == result("add", 3, 1)
    assert merged([result("add", v, 50) for v in (5, 3, 9)]) == Result(
        "add", "time", "ns", 5, 3, 9, 3
    )


# --- the report ---


def test_amounts_are_read_easily() -> None:
    assert amount(1_500_000, "ns") == "1.5 ms"
    assert amount(0.5, "ns") == "0.5 ns"
    assert amount(2_500_000_000, "ns") == "2.5 s"
    assert amount(3 * 1024**2, "bytes") == "3 MiB"
    assert amount(1234567, "count") == "1,234,567"
    assert amount(1.5, "joules") == "1.5 joules"


def test_the_reports_list_every_result_and_only_the_changes() -> None:
    old = {
        ("abacus", "beads", "add", "time"): [result("add", 1000, 10)],
        ("abacus", "beads", "carry", "time"): [result("carry", 50)],
        ("abacus", "beads", "carry", "memory"): [result("carry", 0, metric="memory")],
    }
    new = {
        **old,
        ("abacus", "beads", "add", "time"): [result("add", 2000, 10)],
        ("abacus", "beads", "carry", "memory"): [result("carry", 64, metric="memory")],
    }
    assert single(old) == [
        "  benchmark  metric  result",
        "  add        time      1 us  +-1.0%",
        "  carry      time     50 ns",
        "  carry      memory     0 B",
    ]
    assert comparison(old, new) == [
        "  benchmark  metric  before  after   change",
        "  add        time      1 us   2 us  +100.0%",
        "  carry      memory     0 B   64 B      new",
        "  2 of 3 results changed",
    ]
    assert as_data(old)[0] == {
        "tool": "abacus",
        "part": "beads",
        "name": "add",
        "metric": "time",
        "unit": "ns",
        "value": 1000,
        "low": 990,
        "high": 1010,
        "samples": 1,
    }


# --- the second checkout ---


def test_a_commit_is_checked_out_and_removed_again(tmp_path: Path) -> None:
    def git(*arguments: str) -> None:
        subprocess.run(
            ["git", "-c", "user.name=a", "-c", "user.email=a@b.test", *arguments],
            cwd=tmp_path,
            check=True,
            capture_output=True,
        )

    git("init", "-q")
    (tmp_path / "file").write_text("old")
    git("add", "file")
    git("-c", "commit.gpgsign=false", "commit", "-qm", "one")
    (tmp_path / "file").write_text("new")
    with pytest.raises(RuntimeError), checkout(tmp_path, "HEAD") as tree:
        assert (tree / "file").read_text() == "old"
        raise RuntimeError
    assert not list((tmp_path / ".workshop" / "benchmarks").iterdir())
    with pytest.raises(Failed), checkout(tmp_path, "absent"):
        pass
    assert not list((tmp_path / ".workshop" / "benchmarks").iterdir())
