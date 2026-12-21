"""The balancer: the reading, the prediction, the proposal, the write and the submit.

The refusals and the edge cases first, then the three platforms of
the measures section proposing 1, 3 and 4; the write's refusals and
the rewrite on text, then the submit's refusals and its happy path
against the fake forge.
"""

from __future__ import annotations

import json
import subprocess
from datetime import date
from pathlib import Path
from typing import Any

import pytest

from livery import git
from livery.footman import Failed
from livery.forge.testing import FakeForge
from livery.workshop import _balance, _metrics
from livery.workshop._ci_context import state_store
from livery.workshop._triggers import check_shards, pull_request_shards
from workshop_seeds import (  # noqa: F401
    Seeds,
    _seed_home,
    pushed,
    seed_copier,
    wire_pushes,
)

_FAILURES = (SystemExit, Failed)

# The measures section's platforms: F, O and S in seconds, p a ratio.
UBUNTU = _balance.Reading(
    "ubuntu-latest", "3.14", seen=10, rows=10, fixed=31, other=84, tests=534, speed=2.6
)
MACOS = _balance.Reading(
    "macos-latest", "3.14", seen=10, rows=10, fixed=74, other=78, tests=1231, speed=2.2
)
WINDOWS = _balance.Reading(
    "windows-latest",
    "3.14",
    seen=10,
    rows=10,
    fixed=69,
    other=84,
    tests=2514,
    speed=2.9,
)
RUNNERS = ["ubuntu-latest", "macos-latest", "windows-latest"]


def _job(
    *,
    scope: str = "full",
    conclusion: str = "success",
    fixed: float = 31_000.0,
    call: float = 300_000.0,
    test_ms: float = 205_385.0,
    other: dict[str, float] | None = None,
    packages: dict[str, float] | None = None,
    leg: str = "",
    test_step: bool = True,
    task_steps: dict[str, float] | None = None,
) -> dict[str, Any]:
    """One check job's row: the forge's steps, the gate's tasks, the package sums."""
    tasks = {"check": call}
    if test_step:
        tasks["check/test.pytest"] = test_ms
    tasks.update({"check/typecheck.mypy": 84_000.0} if other is None else other)
    job: dict[str, Any] = {
        "conclusion": conclusion,
        "scope": {"scope": scope, "leg": leg},
        "steps": [
            {"name": "Set up job", "ms": fixed / 2},
            {"name": "Enter the workspace", "ms": fixed / 2},
            {"name": "Check", "ms": call},
            {"name": "Complete job", "ms": None},
        ],
        "tasks": tasks,
        "packages": {
            name: {"tests_ms": ms, "tests": 3}
            for name, ms in (
                packages if packages is not None else {"workshop": 534_000.0}
            ).items()
        },
    }
    if task_steps is not None:
        job["task_steps"] = task_steps
    return job


def _row(run: int, jobs: dict[str, dict[str, Any]], *, day: int = 17) -> dict[str, Any]:
    return {
        "schema": _metrics.SCHEMA,
        "run": str(run),
        "created_at": f"2026-10-{day:02d}T10:00:00Z",
        "jobs": jobs,
    }


def _ubuntu_rows(count: int, **job: Any) -> list[dict[str, Any]]:
    return [
        _row(100 - n, {"test (ubuntu-latest, 3.14)": _job(**job)}) for n in range(count)
    ]


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, capture_output=True, text=True, check=True
    ).stdout


@pytest.fixture
def work(seeds: Seeds) -> Path:
    """A clone of a bare origin, one commit on main, pushed."""
    return seeds("pushed", pushed) / "work"


@pytest.fixture(autouse=True)
def _in_ci(monkeypatch: pytest.MonkeyPatch) -> None:
    # A fake run, so the store reads origin and not the mirror a sync
    # would have fetched; the runner's own payload and refs scrubbed.
    for name in ("GITHUB_EVENT_PATH", "GITHUB_SHA", "GITHUB_REF", "GITHUB_JOB"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("GITEA_ACTIONS", "true")
    monkeypatch.setenv("GITHUB_RUN_ID", "1013")


# --- the reading: refusals first ---------------------------------------------


def test_fewer_than_three_full_rows_keeps_the_count_and_says_so() -> None:
    (reading,) = _balance.readings(_ubuntu_rows(2))
    assert (reading.seen, reading.rows) == (2, 2)
    assert not reading.enough
    lines = _balance.report([reading], cap=4, runners=["ubuntu-latest"])
    assert "  ubuntu-latest, 3.14: keeps its count: 2 full green row(s), 3 needed" in (
        lines
    )
    assert (
        "  nothing proposed: no platform has 3 full green rows with the test steps'"
        " wall"
    ) in lines
    assert not any(line.startswith("  [ci] shards") for line in lines)


def test_a_row_without_the_test_steps_wall_is_seen_and_not_read() -> None:
    rows = _ubuntu_rows(2) + _ubuntu_rows(3, test_step=False)
    (reading,) = _balance.readings(rows)
    assert (reading.seen, reading.rows) == (5, 2)
    lines = _balance.report([reading], cap=4, runners=["ubuntu-latest"])
    assert (
        "  ubuntu-latest, 3.14: keeps its count: 5 full green row(s), 2 with the"
        " test steps' wall (check/test.*), 3 needed"
    ) in lines


def test_the_test_steps_wall_is_read_from_the_rows_task_steps() -> None:
    # A leg's row carries the gate's steps under task_steps, each by
    # its title inside the check task; the test wall is read there.
    rows = _ubuntu_rows(
        3,
        test_step=False,
        task_steps={"check/test.pytest": 100_000.0},
        packages={"workshop": 500_000.0},
    )
    (reading,) = _balance.readings(rows)
    assert (reading.seen, reading.rows, reading.speed) == (3, 3, 5.0)


def test_a_runner_the_contract_names_without_a_row_keeps_its_count() -> None:
    lines = _balance.report([UBUNTU], cap=4, runners=["ubuntu-latest", "macos-latest"])
    assert "  macos-latest: keeps its count: 0 full green row(s), 3 needed" in lines


def test_an_affected_or_red_row_is_not_read() -> None:
    rows = (
        _ubuntu_rows(1, scope="affected", packages={"workshop": 9_000_000.0})
        + _ubuntu_rows(1, conclusion="failure", packages={"workshop": 9_000_000.0})
        + _ubuntu_rows(3)
    )
    (reading,) = _balance.readings(rows)
    assert (reading.seen, reading.rows) == (3, 3)
    assert reading.tests == 534.0


def test_a_job_that_is_not_a_check_leg_is_skipped() -> None:
    rows = _ubuntu_rows(3)
    for row in rows:
        row["jobs"]["gate"] = {"conclusion": "success", "wall_ms": 1.0}
        row["jobs"]["docs"] = _job()
    (reading,) = _balance.readings(rows)
    assert reading.os == "ubuntu-latest"


def test_the_newest_ten_full_green_rows_are_read() -> None:
    old = _ubuntu_rows(3, packages={"workshop": 9_000_000.0})
    (reading,) = _balance.readings(_ubuntu_rows(10) + old)
    assert (reading.seen, reading.rows) == (10, 10)
    assert reading.tests == 534.0


def test_a_gitlab_job_reads_its_platform_from_the_rows_leg() -> None:
    rows = [_row(n, {"check": _job(leg="test-ubuntu-latest-3.14")}) for n in range(3)]
    (reading,) = _balance.readings(rows)
    assert (reading.os, reading.python) == ("ubuntu-latest", "3.14")


# --- the fold ----------------------------------------------------------------


def test_shards_of_one_platform_fold_into_one_reading() -> None:
    # The first shard carries the setup and the unsplit steps; the
    # second shard's own steps are not the platform's F or O.
    rows = [
        _row(
            n,
            {
                "test (ubuntu-latest, 3.14, 2of2)": _job(
                    fixed=99_000.0,
                    other={"check/typecheck.mypy": 999_000.0},
                    test_ms=100_000.0,
                    packages={"forge": 300_000.0},
                ),
                "test (ubuntu-latest, 3.14, 1of2)": _job(
                    fixed=31_000.0,
                    other={"check/typecheck.mypy": 84_000.0},
                    test_ms=100_000.0,
                    packages={"workshop": 200_000.0},
                ),
            },
        )
        for n in range(3)
    ]
    (reading,) = _balance.readings(rows)
    assert (reading.seen, reading.rows) == (3, 3)
    assert (reading.fixed, reading.other, reading.tests) == (31.0, 84.0, 500.0)
    # p is the median over shards of each shard's own S over its test wall.
    assert reading.speed == 2.5


def test_a_steps_own_command_is_not_a_gate_step_and_the_test_phase_sums() -> None:
    # A step's own command rides under check/ too, spelled as the
    # command; it is not the gate's step and never in O. The unsplit
    # steps sum into O, and two steps of the test phase make one test
    # wall.
    rows = _ubuntu_rows(
        3,
        other={
            "check/typecheck.mypy": 70_000.0,
            "check/lint.ruff": 14_000.0,
            "check/mypy --platform=linux": 80_000.0,
            "check/pytest packages/workshop/tests": 900_000.0,
            "check/test.ctest": 100_000.0,
        },
        test_ms=100_000.0,
        packages={"workshop": 500_000.0},
    )
    (reading,) = _balance.readings(rows)
    assert (reading.other, reading.speed) == (84.0, 2.5)


def test_a_platform_whose_shard_is_red_or_narrowed_is_not_read_for_that_row() -> None:
    rows = [
        _row(
            n,
            {
                "test (ubuntu-latest, 3.14, 1of2)": _job(packages={"a": 1.0}),
                "test (ubuntu-latest, 3.14, 2of2)": _job(
                    conclusion="failure" if n else "success",
                    scope="full" if n < 2 else "affected",
                    packages={"b": 1.0},
                ),
            },
        )
        for n in range(3)
    ]
    (reading,) = _balance.readings(rows)
    assert (reading.seen, reading.rows) == (1, 1)


def test_item_narrowed_full_leg_is_excluded_from_balance_readings() -> None:
    narrowed = _job(scope="full", packages={"workshop": 100_000.0})
    narrowed["scope"]["narrowed"] = True
    rows = [
        _row(100, {"test (ubuntu-latest, 3.14)": _job(scope="full")}),
        _row(101, {"test (ubuntu-latest, 3.14)": narrowed}),
    ]
    (reading,) = _balance.readings(rows)
    assert (reading.seen, reading.rows) == (1, 1)


@pytest.mark.parametrize("call_step", ["Test leg", "Audit suite"])
def test_compiled_ci_call_steps_are_excluded_from_fixed_ms(call_step: str) -> None:
    rows: list[dict[str, Any]] = []
    for n in range(3):
        job = _job(fixed=24_000.0, call=300_000.0)
        job["steps"] = [
            {"name": "Set up job", "ms": 12_000.0},
            {"name": "Setup workspace", "ms": 12_000.0},
            {"name": call_step, "ms": 300_000.0},
            {"name": "Complete job", "ms": None},
        ]
        rows.append(_row(100 - n, {"test (ubuntu-latest, 3.14)": job}))
    (reading,) = _balance.readings(rows)
    assert reading.fixed == 24.0


# --- the prediction -----------------------------------------------------------


def test_the_wall_floors_at_the_setup_and_the_unsplit_steps() -> None:
    # The first shard's slice is lighter by the tests O holds back, so
    # the shards split S / p + O: at one shard, 69 + 866.9 + 84 s.
    assert _balance.wall(WINDOWS, 1) == pytest.approx(1019.9, abs=0.1)
    assert _balance.wall(WINDOWS, 4) == pytest.approx(306.7, abs=0.1)
    # Past the count where the first shard keeps no test, more shards
    # save nothing: its wall is F + O.
    assert _balance.wall(UBUNTU, 4) == _balance.wall(UBUNTU, 5) == 115.0
    assert _balance.runner_seconds(WINDOWS, 4) == pytest.approx(1226.9, abs=0.1)


# --- the proposal: the rules ------------------------------------------------


def test_the_slowest_platforms_count_stops_at_the_first_step_saving_less_than_f() -> (
    None
):
    # Windows: 1020, 544, 386, 307, 259 s; the fifth shard saves 47 s
    # against a setup of 69 s, so the count stops at 4 whatever the cap.
    assert _balance.propose([WINDOWS], cap=5).counts == {"windows-latest": 4}
    assert _balance.propose([WINDOWS], cap=3).counts == {"windows-latest": 3}
    # A second shard that saves less than the setup keeps one.
    light = _balance.Reading("a", "3.14", 3, 3, fixed=100, other=10, tests=150, speed=1)
    assert _balance.propose([light], cap=4).counts == {"a": 1}


def test_every_other_platform_takes_the_smallest_count_within_the_tolerance() -> None:
    proposal = _balance.propose([UBUNTU, MACOS, WINDOWS], cap=4)
    assert proposal.counts == {
        "ubuntu-latest": 1,
        "macos-latest": 3,
        "windows-latest": 4,
    }
    assert proposal.slowest == "windows-latest, 3.14"
    assert proposal.wall == pytest.approx(306.7, abs=0.1)
    assert proposal.unsharded == pytest.approx(1019.9, abs=0.1)
    assert proposal.capped == ()


def test_a_platform_that_cannot_reach_the_tolerance_at_the_cap_is_named() -> None:
    # Its unsplit steps hold its wall at 400 s from two shards on, over
    # 15% above the slowest platform's 307 s.
    flat = _balance.Reading(
        "flat", "3.14", 3, 3, fixed=100, other=300, tests=100, speed=1
    )
    proposal = _balance.propose([WINDOWS, flat], cap=4)
    assert proposal.counts == {"windows-latest": 4, "flat": 4}
    assert proposal.capped == ("flat, 3.14",)
    lines = _balance.report([WINDOWS, flat], cap=4, runners=["windows-latest", "flat"])
    assert "  flat, 3.14 takes the cap, 4: 400 s is not within 15% of 307 s" in lines


def test_a_platform_without_enough_rows_takes_no_part() -> None:
    short = _balance.Reading(
        "windows-latest", "3.14", 2, 2, fixed=69, other=84, tests=2514, speed=2.9
    )
    proposal = _balance.propose([UBUNTU, MACOS, short], cap=4)
    assert proposal.counts == {"ubuntu-latest": 1, "macos-latest": 3}
    assert proposal.slowest == "macos-latest, 3.14"


def test_the_pull_request_counts_apply_over_the_narrower_runner_list() -> None:
    lines = _balance.report(
        [UBUNTU, MACOS, WINDOWS],
        cap=4,
        runners=RUNNERS,
        pull_request_runners=["ubuntu-latest", "macos-latest"],
    )
    assert '  [ci] shards = { "macos-latest" = 3, "windows-latest" = 4 }' in lines
    assert "  predicted run wall: 307 s for the slowest leg, from 1020 s" in lines
    # macos is the slowest of the two: 712, 393, 287, 233 s; the fourth
    # shard saves 53 s against a setup of 74 s.
    assert '  [ci] pull-request-shards = { "macos-latest" = 3 }' in lines
    assert "  predicted pull request wall: 287 s for the slowest leg, from 712 s" in (
        lines
    )


def test_the_pull_request_counts_are_the_counts_over_the_same_runners() -> None:
    lines = _balance.report(
        [UBUNTU, MACOS, WINDOWS], cap=4, runners=RUNNERS, pull_request_runners=RUNNERS
    )
    assert "  [ci] pull-request-shards: the same" in lines
    assert not any("pull request wall" in line for line in lines)


def test_a_proposal_of_ones_says_so() -> None:
    # Alone, a platform is the slowest: 260 s, then 180 s at two
    # shards, a saving of 80 s against a setup of 100 s.
    light = _balance.Reading("a", "3.14", 3, 3, fixed=100, other=10, tests=150, speed=1)
    lines = _balance.report([light], cap=4, runners=["a"])
    assert "  [ci] shards: none, every platform runs as one shard" in lines
    assert "  predicted run wall: 260 s for the slowest leg, from 260 s" in lines


# --- the store ---------------------------------------------------------------


def _contract(work: Path, pull_request: str = "") -> None:
    (work / "pyproject.toml").write_text(
        '[project]\nname = "scratch"\nrequires-python = ">=3.14"\n'
    )
    (work / "workshop.toml").write_text(
        '[workspace]\nextensions = []\n\n[forge]\nkind = "gitea"\nowner = "owner"\n'
        '\n[ci]\nrunners = ["ubuntu-latest", "macos-latest", "windows-latest"]\n'
        + pull_request
    )


def test_a_store_that_cannot_be_read_prints_why_and_proposes_nothing(
    work: Path, tmp_path: Path
) -> None:
    _contract(work)
    _git(work, "remote", "set-url", "origin", str(tmp_path / "gone.git"))
    lines = _balance.render(work, cap=4)
    assert lines[0].startswith("  the metrics series could not be read: ")
    assert lines[1:] == ["  nothing proposed: the record could not be read"]


def test_an_empty_store_proposes_nothing(work: Path) -> None:
    _contract(work)
    assert _balance.render(work, cap=4) == [
        "  no timing rows yet: the gate job writes one per run",
        "  nothing proposed: the record holds no row",
    ]


#: The measures section's platforms as the store's rows carry them: F, O
#: and S in milliseconds, p a ratio.
SHAPES = {
    "ubuntu-latest": (31_000.0, 84_000.0, 534_000.0, 2.6),
    "macos-latest": (74_000.0, 78_000.0, 1_231_000.0, 2.2),
    "windows-latest": (69_000.0, 84_000.0, 2_514_000.0, 2.9),
}


def _measures_files(
    shapes: dict[str, tuple[float, float, float, float]],
) -> dict[str, str]:
    """Four full green rows of *shapes*, then an affected row and a red one."""
    files: dict[str, str] = {}
    for n in range(1, 5):
        jobs = {
            f"test ({os}, 3.14)": _job(
                fixed=fixed,
                other={"check/typecheck.mypy": other},
                test_ms=tests / speed,
                packages={"workshop": tests},
            )
            for os, (fixed, other, tests, speed) in shapes.items()
        }
        files[_metrics.run_file(str(n))] = json.dumps(_row(n, jobs, day=10 + n))
    # An affected row and a red one ride in the window and are not read.
    files[_metrics.run_file("5")] = json.dumps(
        _row(5, {"test (windows-latest, 3.14)": _job(scope="affected")}, day=16)
    )
    files[_metrics.run_file("6")] = json.dumps(
        _row(6, {"test (windows-latest, 3.14)": _job(conclusion="failure")}, day=17)
    )
    return files


def _store(work: Path, files: dict[str, str]) -> None:
    assert git.put(state_store(work), _metrics.SERIES.ref, files, message="rows") == ""


def test_the_measures_rows_propose_one_three_and_four_through_the_store(
    work: Path,
) -> None:
    _contract(work, 'pull-request-runners = ["ubuntu-latest", "macos-latest"]\n')
    _store(work, _measures_files(SHAPES))
    lines = _balance.render(work, cap=4)
    assert lines[0] == (
        "  6 run(s) in the window, 2026-10-11 to 2026-10-17; the newest 10 full"
        " green row(s) per platform are read"
    )
    assert "  windows-latest, 3.14: 4 row(s): F 69 s, O 84 s, S 2514 s, p 2.9" in lines
    table = lines[
        lines.index("  windows-latest, 3.14: 4 row(s): F 69 s, O 84 s, S 2514 s, p 2.9")
        + 1 :
    ][:5]
    assert table[0].split() == ["shards", "wall", "runner", "s"]
    assert table[1].split() == ["1", "1020", "s", "1020", "s"]
    assert table[4].split() == ["4", "307", "s", "1227", "s"]
    assert '  [ci] shards = { "macos-latest" = 3, "windows-latest" = 4 }' in lines
    assert '  [ci] pull-request-shards = { "macos-latest" = 3 }' in lines
    assert "  predicted run wall: 307 s for the slowest leg, from 1020 s" in lines


# --- the write: refusals first ----------------------------------------------

#: A contract whose [ci] table has comments between its keys and a
#: table after it, as this repository's does.
CONTRACT = """\
[workspace]
extensions = []

[forge]
kind = "gitea"
owner = "owner"

[ci]
# Every tier-1 platform gates.
runners = ["ubuntu-latest", "macos-latest", "windows-latest"]
# A pull request's legs run on two of them.
pull-request-runners = ["ubuntu-latest", "macos-latest"]
# The one status name branch protection requires.
required-context = "gate"

# The refresh, scheduled.
[[ci.tasks]]
trigger = "scheduled"
task = "toolroom.refresh"
once = true
"""

SHARDS_COMMENT = (
    "# The shards each runner's check leg runs as; fm ci.balance --write sets them."
)
PULLS_COMMENT = (
    "# The shards a pull request's check legs run as; fm ci.balance --write sets them."
)


def _contract_text(work: Path, text: str) -> None:
    (work / "pyproject.toml").write_text(
        '[project]\nname = "scratch"\nrequires-python = ">=3.14"\n'
    )
    (work / "workshop.toml").write_text(text, encoding="utf-8")


def _lines(work: Path) -> list[str]:
    return (work / "workshop.toml").read_text(encoding="utf-8").splitlines()


def test_a_write_with_no_rows_writes_nothing_and_says_why(
    work: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _contract_text(work, CONTRACT)
    before = _lines(work)
    assert _balance.write(work, _balance.read(work)) is None
    assert capsys.readouterr().out == "  nothing written: the record holds no row\n"
    assert _lines(work) == before


def test_a_write_with_too_few_rows_writes_nothing_and_says_why(
    work: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _contract_text(work, CONTRACT)
    _store(
        work,
        {
            _metrics.run_file(str(n)): json.dumps(row)
            for n, row in enumerate(_ubuntu_rows(2), start=1)
        },
    )
    before = _lines(work)
    assert _balance.write(work, _balance.read(work)) is None
    assert capsys.readouterr().out == (
        "  nothing written: no platform has 3 full green rows with the test steps'"
        " wall\n"
    )
    assert _lines(work) == before


def test_a_changed_count_whose_wall_moves_within_ten_percent_writes_nothing(
    work: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # F 10 s, O 60 s, S 100 s, p 1: the walls are 170, 90, 70 and 70 s,
    # so the proposal is 3; the contract holds 4, and the wall does not
    # move between them. Writing 3 would only start the flapping the
    # hysteresis is there to stop.
    _contract_text(
        work,
        '[workspace]\nextensions = []\n\n[forge]\nkind = "gitea"\nowner = "owner"\n'
        '\n[ci]\nrunners = ["ubuntu-latest"]\nshards = { "ubuntu-latest" = 4 }\n',
    )
    rows = _ubuntu_rows(
        3,
        fixed=10_000.0,
        other={"check/typecheck.mypy": 60_000.0},
        test_ms=100_000.0,
        packages={"workshop": 100_000.0},
    )
    _store(
        work,
        {_metrics.run_file(str(n)): json.dumps(row) for n, row in enumerate(rows, 1)},
    )
    before = _lines(work)
    balance = _balance.read(work)
    assert balance.shards is not None
    assert (balance.shards.current, balance.shards.proposed) == (
        {"ubuntu-latest": 4},
        {"ubuntu-latest": 3},
    )
    assert _balance.write(work, balance) is None
    assert capsys.readouterr().out == (
        "  nothing written: the predicted run wall moves from 70 s to 70 s,"
        " within 10%\n"
    )
    assert _lines(work) == before


def test_a_max_above_the_contracts_cap_refuses_by_name(work: Path) -> None:
    _contract_text(work, CONTRACT)
    _store(work, _measures_files(SHAPES))
    with pytest.raises(_FAILURES) as caught:
        _balance.read(work, cap=6)
    assert str(caught.value).startswith("--max=6 is above [ci] shards-max, 4")


def test_a_key_spelled_as_its_own_table_refuses_by_name(work: Path) -> None:
    _contract_text(work, CONTRACT + '\n[ci.shards]\n"windows-latest" = 2\n')
    _store(work, _measures_files(SHAPES))
    before = _lines(work)
    with pytest.raises(_FAILURES) as caught:
        _balance.write(work, _balance.read(work))
    assert "[ci] shards is not a key of the [ci] table" in str(caught.value)
    assert _lines(work) == before


# --- the write ----------------------------------------------------------------


def test_a_changed_count_over_the_threshold_rewrites_the_two_keys_and_keeps_the_rest(
    work: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _contract_text(work, CONTRACT)
    _store(work, _measures_files(SHAPES))
    before = _lines(work)
    written = _balance.write(work, _balance.read(work))
    assert written == {
        "shards": {"macos-latest": 3, "windows-latest": 4},
        "pull-request-shards": {"macos-latest": 3},
    }
    at = before.index('required-context = "gate"') + 1
    assert _lines(work) == [
        *before[:at],
        SHARDS_COMMENT,
        'shards = { "macos-latest" = 3, "windows-latest" = 4 }',
        PULLS_COMMENT,
        'pull-request-shards = { "macos-latest" = 3 }',
        *before[at:],
    ]
    out = capsys.readouterr().out.splitlines()
    assert out == [
        '  [ci] shards: none becomes { "macos-latest" = 3, "windows-latest" = 4 }',
        '  [ci] pull-request-shards: none becomes { "macos-latest" = 3 }',
        "  the predicted run wall moves from 1020 s to 320 s",
    ]
    # The contract reads back as the legs the matrix fans out to.
    assert check_shards(work) == [
        "test-ubuntu-latest-3.14",
        *(f"test-macos-latest-3.14-{i}of3" for i in (1, 2, 3)),
        *(f"test-windows-latest-3.14-{i}of4" for i in (1, 2, 3, 4)),
    ]
    assert pull_request_shards(work) == [
        "test-ubuntu-latest-3.14",
        *(f"test-macos-latest-3.14-{i}of3" for i in (1, 2, 3)),
    ]
    # A second write finds the contract at the counts and leaves it.
    after = _lines(work)
    assert _balance.write(work, _balance.read(work)) is None
    assert capsys.readouterr().out == (
        "  nothing written: every count is the contract's\n"
    )
    assert _lines(work) == after


def test_a_count_of_one_removes_the_key_with_its_comment(
    work: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # F 100 s, O 10 s, S 150 s, p 1: a second shard saves 80 s against
    # a setup of 100 s, so the proposal is one; the contract holds 2.
    _contract_text(
        work,
        '[workspace]\nextensions = []\n\n[forge]\nkind = "gitea"\nowner = "owner"\n'
        '\n[ci]\n# One runner.\nrunners = ["ubuntu-latest"]\n# Set by hand.\n'
        'shards = { "ubuntu-latest" = 2 }\n# Traces on.\nprofile = true\n',
    )
    rows = _ubuntu_rows(
        3,
        fixed=100_000.0,
        other={"check/typecheck.mypy": 10_000.0},
        test_ms=150_000.0,
        packages={"workshop": 150_000.0},
    )
    _store(
        work,
        {_metrics.run_file(str(n)): json.dumps(row) for n, row in enumerate(rows, 1)},
    )
    before = _lines(work)
    assert _balance.write(work, _balance.read(work)) == {"shards": {}}
    at = before.index("# Set by hand.")
    assert _lines(work) == [*before[:at], *before[at + 2 :]]
    assert capsys.readouterr().out.splitlines() == [
        '  [ci] shards: { "ubuntu-latest" = 2 } becomes none',
        "  the predicted run wall moves from 180 s to 260 s",
    ]
    assert check_shards(work) == ["test-ubuntu-latest-3.14"]


def _counts(key: str, current: int, proposed: int, before: float, after: float):
    return _balance.Counts(
        key, ("a",), {"a": current}, {"a": proposed}, before=before, after=after
    )


def test_the_judge_writes_nothing_without_a_proposal_or_a_change() -> None:
    verdict = _balance.judge(_balance.Balance([], reason="the record holds no row"))
    assert (verdict.tables, verdict.why) == (
        None,
        "nothing written: the record holds no row",
    )
    same = _balance.Balance([], _counts("shards", 3, 3, 300.0, 300.0))
    assert _balance.judge(same).why == "nothing written: every count is the contract's"


def test_the_judge_reads_the_pull_request_wall_when_only_those_counts_change() -> None:
    shards = _counts("shards", 3, 3, 300.0, 300.0)
    moved = _balance.Balance(
        [], shards, _counts("pull-request-shards", 1, 3, 600.0, 300.0)
    )
    verdict = _balance.judge(moved)
    assert verdict.tables == {"shards": {"a": 3}, "pull-request-shards": {"a": 3}}
    assert (verdict.what, verdict.before, verdict.after) == (
        "pull request",
        600.0,
        300.0,
    )
    still = _balance.Balance(
        [], shards, _counts("pull-request-shards", 2, 3, 300.0, 280.0)
    )
    assert _balance.judge(still).why == (
        "nothing written: the predicted pull request wall moves from 300 s to"
        " 280 s, within 10%"
    )


# --- the rewrite, on text alone ----------------------------------------------


def test_the_rewrite_replaces_a_key_in_place_and_keeps_the_lines_around_it() -> None:
    text = (
        '[ci]\n# a\nrunners = [\n    "a",\n]\n# b\n'
        'shards = {\n  "a" = 2,\n}  # by hand\n# c\nprofile = true\n'
        '\n[[ci.tasks]]\ntrigger = "scheduled"\n'
    )
    out = _balance.rewrite(text, "shards", {"a": 3})
    assert out == text.replace(
        'shards = {\n  "a" = 2,\n}  # by hand', 'shards = { "a" = 3 }  # by hand'
    )
    # The same table again is the same text.
    assert _balance.rewrite(out, "shards", {"a": 3}) == out


def test_the_rewrite_adds_a_missing_key_after_the_last_key_of_the_table() -> None:
    text = (
        '[ci]  # the table\n# a\nrunners = ["a"]\n\n# The refresh.\n'
        '[[ci.tasks]]\ntrigger = "scheduled"\n'
    )
    out = _balance.rewrite(text, "pull-request-shards", {"a": 2})
    assert out == (
        '[ci]  # the table\n# a\nrunners = ["a"]\n'
        f'{PULLS_COMMENT}\npull-request-shards = {{ "a" = 2 }}\n'
        '\n# The refresh.\n[[ci.tasks]]\ntrigger = "scheduled"\n'
    )
    # A table with no key takes it right under the header.
    assert _balance.rewrite("[ci]\n\n[x]\n", "shards", {"a": 2}) == (
        f'[ci]\n{SHARDS_COMMENT}\nshards = {{ "a" = 2 }}\n\n[x]\n'
    )


def test_the_rewrite_adds_the_table_when_the_contract_has_none() -> None:
    assert _balance.rewrite('[workspace]\nname = "x"\n', "shards", {"a": 2}) == (
        f'[workspace]\nname = "x"\n\n[ci]\n{SHARDS_COMMENT}\nshards = {{ "a" = 2 }}\n'
    )
    # An absent key with an empty table is nothing to write.
    for text in ('[workspace]\nname = "x"\n', '[ci]\nrunners = ["a"]\n'):
        assert _balance.rewrite(text, "shards", {}) == text


# --- the submit: refusals first ---------------------------------------------

DAY = date(2026, 10, 17)
BRANCH = "chore/balance-20261017"


@pytest.fixture
def forge(
    work: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[FakeForge, Any, list[Path]]:
    """The fake forge wired through a local ``change.send`` seam; sync seamed."""
    from livery.workshop._queries import (
        CHANGE_SEND,
        ChangeRequest,
        ChangeResult,
    )
    from livery.workshop._queries import (
        answer as real_answer,
    )

    fake = FakeForge()
    fake.create_repo("owner", "scratch", private=True, description="t")
    repo = fake.repository("owner", "scratch")
    monkeypatch.setattr(
        "livery.workshop._forge_lane.this_repository", lambda _root: repo
    )
    wire_pushes(monkeypatch, fake, "owner", "scratch")
    synced: list[Path] = []

    def rendering(root: Path, **_: object) -> bool:
        synced.append(root)
        (root / "rendered.txt").write_text("rendered\n")
        return True

    def _send(root: Path, request: ChangeRequest) -> ChangeResult:
        came_from = git.current_branch(root) or git.head_sha(root)
        git.fetch(root)
        git.run(root, "checkout", "-B", request.branch, "origin/main")
        print(f"  on {request.branch}")
        try:
            if request.apply is not None:
                request.apply(root)
            git.run(root, "add", "-A")
            title = (
                f"{request.type}({request.scope}): {request.subject}"
                if request.scope
                else f"{request.type}: {request.subject}"
            )
            args = ["commit", "-m", title]
            if request.body.strip():
                args += ["-m", request.body.strip()]
            git.run(root, *args)
            git.push(root, request.branch)
            pr = repo.pr.open(request.branch, "main", title, request.body)
            print(f"  opened PR #{pr.number}: {title}")
            if request.armed:
                print(f"  arming: on - decided by {request.armed_reason}")
                repo.pr.arm(pr.number, title=title, message=request.body)
            else:
                print(f"  arming: off - decided by {request.armed_reason}")
            return ChangeResult(
                kind="pull-request",
                reference=f"PR #{pr.number}",
                armed=request.armed,
                pr_number=pr.number,
            )
        finally:
            if not git.is_clean(root):
                git.call(root, "reset", "--hard", "HEAD")
            if git.local_branch_exists(root, came_from):
                git.switch(root, came_from)
                print(f"  back on {came_from}")
            else:
                git.run(root, "checkout", "--detach", came_from)

    monkeypatch.setattr(
        "livery.workshop._queries.answer",
        lambda target, query, *a, **k: (
            _send if query == CHANGE_SEND else real_answer(target, query, *a, **k)
        ),
    )
    monkeypatch.setattr("livery.workshop._sync.sync_checkout", rendering)
    monkeypatch.chdir(work)
    return fake, repo, synced


def _no_forge(monkeypatch: pytest.MonkeyPatch) -> None:
    def refused(_root: Path) -> Any:
        raise AssertionError("the forge was asked")

    monkeypatch.setattr("livery.workshop._forge_lane.this_repository", refused)


def test_a_submit_off_the_default_branch_refuses_by_name(
    work: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _contract_text(work, CONTRACT)
    _store(work, _measures_files(SHAPES))
    _git(work, "add", "-A")
    _git(work, "commit", "-qm", "chore: the contract")
    git.create_branch(work, "feat/elsewhere")
    (work / "w.txt").write_text("w\n")
    _git(work, "add", "-A")
    _git(work, "commit", "-qm", "feat: elsewhere")
    _no_forge(monkeypatch)
    before = _lines(work)
    _balance.submit(work, on=DAY)
    assert capsys.readouterr().out == (
        "  not on origin's default branch (on feat/elsewhere): nothing is written"
        " or submitted; the balancer submits from the default branch alone\n"
    )
    assert _lines(work) == before
    assert git.current_branch(work) == "feat/elsewhere"
    assert not git.local_branch_exists(work, BRANCH)


def test_a_submit_with_nothing_written_opens_nothing(
    work: Path,
    forge: tuple[FakeForge, Any, list[Path]],
    capsys: pytest.CaptureFixture[str],
) -> None:
    _, repo, synced = forge
    _contract_text(work, CONTRACT)
    _git(work, "add", "-A")
    _git(work, "commit", "-qm", "chore: the contract")
    _git(work, "push", "-q", "origin", "main")
    _balance.submit(work, on=DAY)
    out = capsys.readouterr().out.splitlines()
    assert out[-2:] == [
        "  nothing written: the record holds no row",
        "  no branch, no pull request",
    ]
    assert repo.pr.find_by_head(BRANCH) is None
    assert not git.local_branch_exists(work, BRANCH)
    assert git.current_branch(work) == "main"
    assert synced == []


def test_a_submit_on_a_dirty_tree_refuses_before_any_branch(
    work: Path, forge: tuple[FakeForge, Any, list[Path]]
) -> None:
    _, repo, _synced = forge
    _contract_text(work, CONTRACT)
    _git(work, "add", "-A")
    _git(work, "commit", "-qm", "chore: the contract")
    _git(work, "push", "-q", "origin", "main")
    _store(work, _measures_files(SHAPES))
    (work / "loose.txt").write_text("loose\n")
    before = _lines(work)
    with pytest.raises(_FAILURES) as caught:
        _balance.submit(work, on=DAY)
    assert str(caught.value).startswith("the working tree has uncommitted changes")
    assert _lines(work) == before
    assert not git.local_branch_exists(work, BRANCH)
    assert repo.pr.find_by_head(BRANCH) is None


def _origin_holding(work: Path, counts: str) -> None:
    """Push the day's branch to origin holding *counts* in its contract, from main."""
    _git(work, "switch", "-qc", BRANCH, "origin/main")
    text = (work / "workshop.toml").read_text(encoding="utf-8")
    anchor = 'required-context = "gate"\n'
    assert anchor in text
    (work / "workshop.toml").write_text(
        text.replace(anchor, anchor + counts), encoding="utf-8"
    )
    _git(work, "commit", "-qam", "chore(ci): an earlier balance")
    _git(work, "push", "-q", "origin", BRANCH)
    _git(work, "switch", "-q", "main")


def test_a_second_submit_the_same_day_with_the_same_counts_opens_nothing(
    work: Path,
    forge: tuple[FakeForge, Any, list[Path]],
    capsys: pytest.CaptureFixture[str],
) -> None:
    _, repo, synced = forge
    _contract_text(work, CONTRACT)
    _git(work, "add", "-A")
    _git(work, "commit", "-qm", "chore: the contract")
    _git(work, "push", "-q", "origin", "main")
    _store(work, _measures_files(SHAPES))
    _origin_holding(
        work,
        'shards = { "macos-latest" = 3, "windows-latest" = 4 }\n'
        'pull-request-shards = { "macos-latest" = 3 }\n',
    )
    before = _lines(work)
    _balance.submit(work, on=DAY)
    out = capsys.readouterr().out.splitlines()
    assert out[-1] == (
        f"  the day's balance is already submitted: {BRANCH} on origin holds these"
        " counts; nothing is written"
    )
    assert _lines(work) == before
    assert git.current_branch(work) == "main"
    assert repo.pr.find_by_head(BRANCH) is None
    assert synced == []


def test_a_second_submit_the_same_day_with_other_counts_refuses_by_name(
    work: Path, forge: tuple[FakeForge, Any, list[Path]]
) -> None:
    _contract_text(work, CONTRACT)
    _git(work, "add", "-A")
    _git(work, "commit", "-qm", "chore: the contract")
    _git(work, "push", "-q", "origin", "main")
    _store(work, _measures_files(SHAPES))
    _origin_holding(work, 'shards = { "windows-latest" = 2 }\n')
    with pytest.raises(_FAILURES) as caught:
        _balance.submit(work, on=DAY)
    assert str(caught.value) == (
        f'{BRANCH} on origin holds other counts ([ci] shards {{ "windows-latest" = 2'
        " }; [ci] pull-request-shards none) than this reading proposes ([ci]"
        ' shards { "macos-latest" = 3, "windows-latest" = 4 }; [ci]'
        ' pull-request-shards { "macos-latest" = 3 }): merge or close its pull'
        " request, then run the balancer again; nothing is written"
    )
    assert git.current_branch(work) == "main"


# --- the submit ---------------------------------------------------------------


def test_a_due_change_is_committed_on_the_days_branch_and_submitted_unarmed(
    work: Path,
    forge: tuple[FakeForge, Any, list[Path]],
    capsys: pytest.CaptureFixture[str],
) -> None:
    _, repo, synced = forge
    _contract_text(work, CONTRACT)
    _git(work, "add", "-A")
    _git(work, "commit", "-qm", "chore: the contract")
    _git(work, "push", "-q", "origin", "main")
    _store(work, _measures_files(SHAPES))
    main = git.head_sha(work)
    _balance.submit(work, on=DAY)
    out = capsys.readouterr().out.splitlines()
    title = "chore(ci): the check legs run as macos-latest 3, windows-latest 4"
    assert f"  on {BRANCH}" in out
    assert "  arming: off - decided by the balancer, which never arms" in out
    assert f"  opened PR #1: {title}" in out
    assert "  submitted unarmed: PR #1 waits for a person" in out
    assert "  back on main" in out
    # The branch holds one commit on main's tip: the contract and what
    # the sync rendered, so the sync ran before the commit.
    assert synced == [work]
    assert _git(work, "rev-parse", f"{BRANCH}~1").strip() == main
    assert _git(work, "log", "-1", "--format=%s", BRANCH).strip() == title
    assert _git(work, "log", "-1", "--format=%b", BRANCH).strip() == (
        "the predicted run wall moves from 1020 s to 320 s"
    )
    changed = _git(work, "show", "--name-only", "--format=", BRANCH).split()
    assert sorted(changed) == ["rendered.txt", "workshop.toml"]
    held = _git(work, "show", f"{BRANCH}:workshop.toml")
    assert 'shards = { "macos-latest" = 3, "windows-latest" = 4 }' in held
    assert 'pull-request-shards = { "macos-latest" = 3 }' in held
    # The pull request is open and parked: never armed.
    pr = repo.pr.find_by_head(BRANCH)
    assert pr is not None and pr.title == title and pr.state == "open"
    assert not pr.merged and not repo.pr.is_armed(pr.number)
    # The checkout is back where it started, clean, with main untouched.
    assert git.current_branch(work) == "main"
    assert git.head_sha(work) == main
    assert git.is_clean(work)
    # The same day again finds the branch on origin at these counts.
    _balance.submit(work, on=DAY)
    assert capsys.readouterr().out.splitlines()[-1] == (
        f"  the day's balance is already submitted: {BRANCH} on origin holds these"
        " counts; nothing is written"
    )
    assert repo.pr.find_by_head(BRANCH) is not None
    assert pr.number == 1


def test_submit_arms_auto_merge_when_auto_balance_is_enabled(
    work: Path,
    forge: tuple[FakeForge, Any, list[Path]],
    capsys: pytest.CaptureFixture[str],
) -> None:
    _fake, repo, _synced = forge
    _contract_text(work, CONTRACT.replace("[ci]\n", "[ci]\nauto-balance = true\n", 1))
    _git(work, "add", "-A")
    _git(work, "commit", "-qm", "chore: enable auto-balance")
    _git(work, "push", "-q", "origin", "main")
    _store(work, _measures_files(SHAPES))
    _balance.submit(work, on=DAY)
    out = capsys.readouterr().out.splitlines()
    assert "  arming: on - decided by [ci] auto-balance" in out
    assert "  submitted armed: PR #1 merges when green" in out
    pr = repo.pr.get(1)
    assert pr.merged or repo.pr.is_armed(pr.number)


def test_folded_sharded_rows_are_read_beside_raw_forge_shards() -> None:
    # ci.fold folds a sharded leg into one entry carrying shard metadata, the
    # first shard's steps/task_steps, and the summed packages, while the forge's
    # per-shard jobs stay alongside it without scope.
    def _folded_row(n: int, *, raw_conclusion: str = "success") -> dict[str, Any]:
        folded = _job(
            fixed=70_000.0,
            other={"check/typecheck.mypy": 90_000.0},
            test_ms=200_000.0,
            packages={"workshop": 1_000_000.0},
            leg="test-windows-latest-3.14",
        )
        folded["shard"] = {
            "count": 2,
            "shards": [
                {
                    "shard": "1of2",
                    "leg": "test-windows-latest-3.14-1of2",
                    "packages": {"workshop": {"tests_ms": 500_000.0, "tests": 100}},
                },
                {
                    "shard": "2of2",
                    "leg": "test-windows-latest-3.14-2of2",
                    "packages": {"workshop": {"tests_ms": 500_000.0, "tests": 100}},
                },
            ],
        }
        return _row(
            n,
            {
                "test (windows-latest, 3.14)": folded,
                "test (windows-latest, 3.14, 1of2)": {
                    "conclusion": "success",
                    "wall_ms": 270_000.0,
                },
                "test (windows-latest, 3.14, 2of2)": {
                    "conclusion": raw_conclusion,
                    "wall_ms": 260_000.0,
                },
            },
        )

    rows = [_folded_row(0, raw_conclusion="cancelled")] + [
        _folded_row(n) for n in range(1, 4)
    ]
    (reading,) = _balance.readings(rows)
    assert (reading.os, reading.python) == ("windows-latest", "3.14")
    assert (reading.seen, reading.rows) == (3, 3)
    assert (reading.fixed, reading.other, reading.tests) == (70.0, 90.0, 1000.0)
    # p is shard 1's own test time (500 s) over shard 1's test wall (200 s).
    assert reading.speed == pytest.approx(2.5)


def test_folded_row_without_readable_shard_details_is_seen_not_read() -> None:
    empty = _job(leg="test-windows-latest-3.14")
    empty["shard"] = {"count": 2, "shards": []}
    bad_first = _job(leg="test-windows-latest-3.14")
    bad_first["shard"] = {"count": 2, "shards": ["not-a-mapping"]}
    zero_tests = _job(test_ms=0.0, leg="test-windows-latest-3.14")
    zero_tests["shard"] = {
        "count": 2,
        "shards": [{"shard": "1of2", "packages": {"workshop": {"tests_ms": 100.0}}}],
    }
    rows = [
        _row(1, {"test (windows-latest, 3.14)": empty}),
        _row(2, {"test (windows-latest, 3.14)": bad_first}),
        _row(3, {"test (windows-latest, 3.14)": zero_tests}),
    ]
    (reading,) = _balance.readings(rows)
    assert (reading.seen, reading.rows) == (3, 0)
    assert _balance._measure_folded({"shard": "not-a-mapping"}) is None


def test_report_preserves_kept_counts_in_the_printed_proposal(work: Path) -> None:
    _contract(work, 'shards = { "windows-latest" = 4 }\n')
    _store(work, _measures_files({"ubuntu-latest": SHAPES["ubuntu-latest"]}))
    lines = _balance.render(work, cap=4)
    assert "  windows-latest, 3.14: keeps its count: 0 full green row(s), 3 needed" in (
        lines
    )
    assert '  [ci] shards = { "ubuntu-latest" = 3, "windows-latest" = 4 }' in lines


def test_submit_restores_main_when_push_fails(
    work: Path,
    forge: tuple[FakeForge, Any, list[Path]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _contract_text(work, CONTRACT)
    _git(work, "add", "-A")
    _git(work, "commit", "-qm", "chore: the contract")
    _git(work, "push", "-q", "origin", "main")
    _store(work, _measures_files(SHAPES))
    main = git.head_sha(work)
    monkeypatch.setattr(
        git,
        "push",
        lambda *_a, **_k: (_ for _ in ()).throw(RuntimeError("push rejected")),
    )
    with pytest.raises(RuntimeError, match="push rejected"):
        _balance.submit(work, on=DAY)
    assert git.current_branch(work) == "main"
    assert git.head_sha(work) == main
    assert git.is_clean(work)


# --- ci.balance.proposals query and Contract 7 -------------------------------


def test_policy_proposal_refuses_auto_merge_true() -> None:
    with pytest.raises(ValueError, match="never silently auto-merges"):
        _balance.Proposal(
            name="main-check",
            summary="set [ci] main-check = never",
            apply=lambda _root: None,
            needs_sync=True,
            auto_merge=True,
            kind="policy",
        )
    perf = _balance.Proposal("shards", "tune shards", lambda _r: None, True, True)
    policy = _balance.Proposal(
        "main-check", "skip main check", lambda _r: None, True, False, kind="policy"
    )
    unarmed_perf = _balance.Proposal("custom", "custom", lambda _r: None, False, False)
    assert _balance.allows_auto_merge([perf]) is True
    assert _balance.allows_auto_merge([policy]) is False
    assert _balance.allows_auto_merge([perf, policy]) is False
    assert _balance.allows_auto_merge([perf, unarmed_perf]) is False
    assert _balance.allows_auto_merge([]) is False


def test_balance_proposals_query_enforces_unarmed_for_policy_even_with_auto_balance(
    work: Path,
    forge: tuple[FakeForge, Any, list[Path]],
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from livery.workshop import _queries

    _fake, repo, synced = forge
    _contract_text(work, CONTRACT.replace("[ci]\n", "[ci]\nauto-balance = true\n", 1))
    _git(work, "add", "-A")
    _git(work, "commit", "-qm", "chore: enable auto-balance")
    _git(work, "push", "-q", "origin", "main")
    _store(work, _measures_files(SHAPES))

    seen_rows: list[int] = []

    def _apply_policy(root: Path) -> None:
        (root / "policy-note.txt").write_text("main-check = never\n", encoding="utf-8")

    def _policy_proposer(root: Path, rows: Any) -> tuple[_balance.Proposal, ...]:
        del root
        seen_rows.append(len(rows))
        return (
            _balance.Proposal(
                name="main-check",
                summary="set [ci] main-check = never",
                apply=_apply_policy,
                needs_sync=False,
                auto_merge=False,
                detail="20 consecutive merge runs skipped check",
                kind="policy",
            ),
        )

    real_answer = _queries.answer

    def _patched_answer(subject: Any, query: Any, **kwargs: Any) -> Any:
        if query == _queries.BALANCE_PROPOSALS:
            return (_policy_proposer,)
        return real_answer(subject, query, **kwargs)

    monkeypatch.setattr(_queries, "answer", _patched_answer)

    # Combined with builtin shard proposal under [ci] auto-balance = true:
    # Contract 7 forces the PR unarmed because a policy proposal is included.
    _balance.submit(work, on=DAY)
    out = capsys.readouterr().out.splitlines()
    assert seen_rows and seen_rows[-1] > 0
    assert any(
        "proposal (main-check): set [ci] main-check = never [unarmed]" in line
        for line in out
    )
    assert any(
        "policy proposal (main-check), which never auto-merges" in line for line in out
    )
    assert "  submitted unarmed: PR #1 waits for a person" in out
    pr = repo.pr.get(1)
    assert pr is not None and not pr.merged and not repo.pr.is_armed(pr.number)
    assert synced == [work]
    changed = _git(work, "show", "--name-only", "--format=", BRANCH).split()
    assert "policy-note.txt" in changed
    assert "workshop.toml" in changed


def test_balance_proposals_needs_sync_false_skips_sync_when_alone(
    work: Path,
    forge: tuple[FakeForge, Any, list[Path]],
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from livery.workshop import _ci_tasks, _queries

    _fake, repo, synced = forge
    _contract_text(work, CONTRACT.replace("[ci]\n", "[ci]\nauto-balance = true\n", 1))
    _git(work, "add", "-A")
    _git(work, "commit", "-qm", "chore: enable auto-balance")
    _git(work, "push", "-q", "origin", "main")
    # No metrics rows -> builtin shard balancer proposes nothing; only the
    # contributed needs_sync=False policy proposal runs.

    def _apply_only(root: Path) -> None:
        (root / "policy-only.txt").write_text("tuned\n", encoding="utf-8")

    def _proposer(_root: Path, _rows: Any) -> tuple[_balance.Proposal, ...]:
        return (
            _balance.Proposal(
                name="policy-only",
                summary="apply policy note",
                apply=_apply_only,
                needs_sync=False,
                auto_merge=False,
                kind="policy",
            ),
        )

    real_answer = _queries.answer
    monkeypatch.setattr(
        _queries,
        "answer",
        lambda subject, query, **kwargs: (
            (_proposer,)
            if query == _queries.BALANCE_PROPOSALS
            else real_answer(subject, query, **kwargs)
        ),
    )

    # balance_flow --write applies the proposal without printing sync advice.
    _ci_tasks.balance_flow(work, cap=4, write=True)
    out = capsys.readouterr().out
    assert "proposal (policy-only): apply policy note [unarmed]" in out
    assert (work / "policy-only.txt").is_file()
    (work / "policy-only.txt").unlink()

    # submit skips sync_checkout (needs_sync=False) and stays unarmed.
    _balance.submit(work, on=DAY)
    out = capsys.readouterr().out
    assert "submitted unarmed: PR #1 waits for a person" in out
    assert synced == []
    pr = repo.pr.get(1)
    assert pr is not None and not repo.pr.is_armed(pr.number)


def _seed_pkg(
    root: Path,
    member: str,
    *,
    files: int = 1,
    depends: tuple[str, ...] = (),
    extra_toml: str = "",
    native_only: bool = False,
) -> None:
    """Create a synthetic member package under ``packages/<member>``."""
    pkg_dir = root / "packages" / member
    (pkg_dir / "tests").mkdir(parents=True, exist_ok=True)
    exts = '["cmake"]' if native_only else '["python"]'
    deps_toml = "".join(
        f'\n[[depends]]\npath = "{dep}"\nkind = "runtime"\n' for dep in depends
    )
    (pkg_dir / "workshop.toml").write_text(
        f'name = "demo-{member.replace("/", "-")}"\nextensions = {exts}\n'
        f"{deps_toml}{extra_toml}",
        encoding="utf-8",
    )
    if not native_only:
        (pkg_dir / "pyproject.toml").write_text(
            f'[project]\nname = "demo-{member.replace("/", "-")}"\nversion = "0.1.0"\n',
            encoding="utf-8",
        )
    for idx in range(files):
        (pkg_dir / "tests" / f"test_{idx}.py").write_text(
            f"def test_{idx}(): pass\n", encoding="utf-8"
        )


def test_affected_legs_and_selection_proposals_refusals_hysteresis_and_rewrites(
    work: Path,
    forge: tuple[FakeForge, Any, list[Path]],
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Balancer tunes `[ci] affected-legs` and per-package `[tests] selection`."""
    _fake, repo, _synced = forge

    # 1. Refusals first: dotted `ci.affected-legs` and dotted `tests.selection` refuse.
    _seed_pkg(work, "alpha", files=4)
    _seed_pkg(work, "beta", files=4)
    _contract_text(
        work,
        'ci.affected-legs = true\nci.runners = ["ubuntu-latest"]\n\n'
        '[workspace]\nname = "demo"\nextensions = []\n\n'
        '[forge]\nkind = "gitea"\nowner = "owner"\n',
    )
    small_rows = _ubuntu_rows(
        4,
        test_ms=8_000.0,
        packages={"alpha": 4_000.0, "beta": 4_000.0},
    )
    _store(
        work,
        {_metrics.run_file(str(n)): json.dumps(r) for n, r in enumerate(small_rows, 1)},
    )
    bal_small = _balance.read(work)
    props_dotted = _balance.collect_proposals(work, bal_small)
    aff_dotted = next(p for p in props_dotted if p.name == "affected-legs")
    with pytest.raises(_FAILURES, match=r"\[ci\] affected-legs is not a key"):
        aff_dotted.apply(work)

    _contract_text(
        work,
        'tests.selection = "on"\n\n[workspace]\nname = "demo"\nextensions = []\n\n'
        '[forge]\nkind = "gitea"\nowner = "owner"\n\n'
        '[ci]\nrunners = ["ubuntu-latest"]\naffected-legs = true\n',
    )
    heavy_rows = _ubuntu_rows(
        4,
        test_ms=200_000.0,
        packages={"alpha": 180_000.0, "beta": 20_000.0},
    )
    _store(
        work,
        {_metrics.run_file(str(n)): json.dumps(r) for n, r in enumerate(heavy_rows, 1)},
    )
    bal_heavy = _balance.read(work)
    sel_dotted = next(
        p
        for p in _balance.collect_proposals(work, bal_heavy)
        if p.name == "test-selection"
    )
    with pytest.raises(_FAILURES, match=r"\[tests\] selection is not a key"):
        sel_dotted.apply(work)

    # 2. Small workspace (`alpha` 4s + `beta` 4s -> saves 4s < 27s) turns
    #    `affected-legs` OFF and disables root `selection = "on"`.
    _contract_text(
        work,
        '[workspace]\nname = "demo"\nextensions = []\n\n'
        '[forge]\nkind = "gitea"\nowner = "owner"\n\n'
        '[ci]\nrunners = ["ubuntu-latest"]\naffected-legs = true  # keep comment\n\n'
        '[tests]\nselection = "on"\n',
    )
    _store(
        work,
        {_metrics.run_file(str(n)): json.dumps(r) for n, r in enumerate(small_rows, 1)},
    )
    bal_turn_off = _balance.read(work)
    props_off = _balance.collect_proposals(work, bal_turn_off)
    assert [p.name for p in props_off] == ["affected-legs", "test-selection"]
    assert _balance.allows_auto_merge(props_off) is True
    for prop in props_off:
        prop.apply(work)
    root_after_off = (work / "workshop.toml").read_text(encoding="utf-8")
    assert "affected-legs = false  # keep comment" in root_after_off
    assert 'selection = "off"' in root_after_off
    # Idempotent once applied:
    assert _balance.collect_proposals(work, _balance.read(work)) == ()

    # 3. Hysteresis guard: savings inside `[27s, 33s]` (`alpha` 30s + `beta` 30s ->
    #    saves 30s) neither enables when false nor disables when true.
    mid_rows = _ubuntu_rows(
        4,
        test_ms=60_000.0,
        packages={"alpha": 30_000.0, "beta": 30_000.0},
    )
    _store(
        work,
        {_metrics.run_file(str(n)): json.dumps(r) for n, r in enumerate(mid_rows, 1)},
    )
    assert (
        _balance.affected_legs_proposal(work, _balance.read(work), mid_rows)[0] is None
    )

    # 4. Large workspace growth:
    #    - `heavy`: 10 files, 180s -> qualifies for `selection = "on"`
    #    - `frag`: 25 files, 8s -> fragmented fast files lose against per-item cost
    #    - `single`: 1 file, 120s -> 1-file suite cannot partially skip
    #    - `native`: 6 files, 180s, cmake-only -> non-runtime suite skipped
    _seed_pkg(work, "heavy", files=10)
    _seed_pkg(work, "frag", files=25, extra_toml='\n[tests]\nselection = "on"\n')
    _seed_pkg(work, "single", files=1)
    _seed_pkg(work, "native", files=6, native_only=True)
    _contract_text(
        work,
        '[workspace]\nname = "demo"\nextensions = []\n\n'
        '[forge]\nkind = "gitea"\nowner = "owner"\n\n'
        '[ci]\nrunners = ["ubuntu-latest"]\nauto-balance = true\n\n'
        '[tests]\nselection = "on"\n',
    )
    large_rows = _ubuntu_rows(
        4,
        fixed=40_000.0,
        other={"check/typecheck.mypy": 20_000.0},
        test_ms=500_000.0,
        packages={
            "alpha": 20_000.0,
            "beta": 20_000.0,
            "heavy": 180_000.0,
            "frag": 8_000.0,
            "single": 120_000.0,
            "native": 152_000.0,
        },
    )
    _store(
        work,
        {_metrics.run_file(str(n)): json.dumps(r) for n, r in enumerate(large_rows, 1)},
    )
    bal_large = _balance.read(work)
    props_large = _balance.collect_proposals(work, bal_large)
    names_large = [p.name for p in props_large]
    assert "affected-legs" in names_large and "test-selection" in names_large
    for prop in props_large:
        if prop.name != "shards":
            prop.apply(work)

    assert "affected-legs = true" in (work / "workshop.toml").read_text("utf-8")
    assert 'selection = "off"' in (work / "workshop.toml").read_text("utf-8")
    assert 'selection = "on"' in (work / "packages/heavy/workshop.toml").read_text(
        "utf-8"
    )
    # `frag` had its stale `[tests] selection = "on"` override AND empty `[tests]`
    # header cleanly stripped; `single` and `native` stayed untouched without `"on"`.
    frag_text = (work / "packages/frag/workshop.toml").read_text("utf-8")
    assert "selection" not in frag_text and "[tests]" not in frag_text
    assert "selection" not in (work / "packages/single/workshop.toml").read_text(
        "utf-8"
    )
    assert "selection" not in (work / "packages/native/workshop.toml").read_text(
        "utf-8"
    )

    # 5. Multi-proposal `submit` idempotency: when `chore/balance-<date>` already
    #    exists on origin with the proposed shard counts alongside a second proposal,
    #    `submit` exits cleanly without re-pushing.
    _contract_text(
        work,
        '[workspace]\nname = "demo"\nextensions = []\n\n'
        '[forge]\nkind = "gitea"\nowner = "owner"\n\n'
        '[ci]\nrunners = ["ubuntu-latest"]\nauto-balance = true\n'
        'required-context = "gate"\n\n[tests]\nselection = "on"\n',
    )
    _git(work, "add", "-A")
    _git(work, "commit", "-qm", "chore: multi-proposal workspace")
    _git(work, "push", "-q", "origin", "main")
    _balance.submit(work, on=DAY)
    pr1 = repo.pr.get(1)
    assert pr1.merged or repo.pr.is_armed(pr1.number)
    capsys.readouterr()
    _balance.submit(work, on=DAY)
    assert "already submitted" in capsys.readouterr().out


def test_fixed_includes_untraced_check_overhead_and_other_uses_unsplit_ms() -> None:
    """F includes untraced Check overhead and O uses unsplit_ms union wall."""
    unsharded = {
        "conclusion": "success",
        "scope": {"scope": "full", "leg": "test-ubuntu-latest-3.14"},
        "total_ms": 200_000.0,
        "unsplit_ms": 40_000.0,
        "steps": [
            {"name": "Checkout", "ms": 30_000.0},
            {"name": "Check", "ms": 260_000.0},
            {"name": "Post", "ms": 10_000.0},
        ],
        "tasks": {"check": 200_000.0},
        "task_steps": {
            "check/lint.ruff": 30_000.0,
            "check/typecheck.mypy": 35_000.0,
            "check/typecheck.ty": 25_000.0,
            "check/test.pytest": 120_000.0,
        },
        "packages": {"alpha": {"tests_ms": 240_000.0, "tests": 12}},
    }
    folded = {
        **unsharded,
        "scope": {"scope": "full", "leg": "test-windows-latest-3.14"},
        "steps": [],
        "wall_ms": 310_000.0,
        "packages": {"alpha": {"tests_ms": 480_000.0, "tests": 24}},
        "shard": {
            "count": 2,
            "shards": [
                {
                    "shard": "1of2",
                    "job": "test (windows-latest, 3.14, 1of2)",
                    "items": 10,
                    "total_ms": 200_000.0,
                    "packages": {"_total": {"tests_ms": 240_000.0}},
                },
                {
                    "shard": "2of2",
                    "job": "test (windows-latest, 3.14, 2of2)",
                    "items": 10,
                    "total_ms": 180_000.0,
                    "packages": {"_total": {"tests_ms": 240_000.0}},
                },
            ],
        },
    }
    rows = [
        _row(
            idx,
            {
                "test (ubuntu-latest, 3.14)": unsharded,
                "test (windows-latest, 3.14)": folded,
                "test (windows-latest, 3.14, 1of2)": {
                    "conclusion": "success",
                    "wall_ms": 310_000.0,
                },
                "test (windows-latest, 3.14, 2of2)": {
                    "conclusion": "success",
                    "wall_ms": 290_000.0,
                },
            },
        )
        for idx in range(1, 4)
    ]
    by_os = {r.os: r for r in _balance.readings(rows)}
    # Ubuntu: 30s + 10s non-Check steps + (260s - 200s) untraced Check = 100s.
    # O uses unsplit_ms (40s) instead of sequential sum (30 + 35 + 25 = 90s).
    assert by_os["ubuntu-latest"].fixed == 100.0
    assert by_os["ubuntu-latest"].other == 40.0
    assert by_os["ubuntu-latest"].speed == 2.0
    # Windows without steps falls back to wall_ms - total_ms (310s - 200s = 110s).
    assert by_os["windows-latest"].fixed == 110.0
    assert by_os["windows-latest"].other == 40.0
    assert by_os["windows-latest"].tests == 480.0
    assert by_os["windows-latest"].speed == 2.0


def test_judge_enforces_runner_minutes_acceptance() -> None:
    """judge() blocks runner-minute bloat and allows flat-wall runner-minute savings."""
    # Scale-up saves 50s wall (> 10%) but adds 240s runner time -> rejected.
    bloated = _balance.Counts(
        "shards",
        ("ubuntu-latest", "windows-latest"),
        {"ubuntu-latest": 1, "windows-latest": 1},
        {"ubuntu-latest": 2, "windows-latest": 3},
        before=300.0,
        after=250.0,
        runner_before=600.0,
        runner_after=840.0,
    )
    verdict = _balance.judge(_balance.Balance([], bloated))
    assert verdict.tables is None
    assert "runner seconds move from 600 s to 840 s (+240 s)" in verdict.why
    assert "exceeding the 50 s predicted run wall gain" in verdict.why

    # Wall worsens with no runner-second savings -> rejected.
    worse = _balance.Counts(
        "shards",
        ("ubuntu-latest",),
        {"ubuntu-latest": 2},
        {"ubuntu-latest": 3},
        before=200.0,
        after=240.0,
        runner_before=400.0,
        runner_after=500.0,
    )
    verdict_worse = _balance.judge(_balance.Balance([], worse))
    assert verdict_worse.tables is None
    assert "without justifying" in verdict_worse.why

    # Scale-down keeps wall within 10% (300s -> 305s) while cutting runner time 25%.
    leaner = _balance.Counts(
        "shards",
        ("ubuntu-latest", "windows-latest"),
        {"ubuntu-latest": 2, "windows-latest": 4},
        {"ubuntu-latest": 1, "windows-latest": 2},
        before=300.0,
        after=305.0,
        runner_before=1200.0,
        runner_after=900.0,
    )
    verdict_lean = _balance.judge(_balance.Balance([], leaner))
    assert verdict_lean.tables == {"shards": {"windows-latest": 2}}
    assert (verdict_lean.runner_before, verdict_lean.runner_after) == (1200.0, 900.0)


def test_dynamic_per_runner_selection_calibration_and_three_file_floor(
    work: Path,
) -> None:
    """Selection calibrates per runner from metrics+measures and enforces k >= 3."""
    _seed_pkg(work, "twofile", files=2)
    _seed_pkg(work, "good", files=6)
    _seed_pkg(work, "skewed", files=12)
    _contract_text(
        work,
        '[workspace]\nname = "demo"\nextensions = []\n\n'
        '[forge]\nkind = "gitea"\nowner = "owner"\n\n'
        '[ci]\nrunners = ["ubuntu-latest", "windows-latest"]\n'
        "affected-legs = true\n",
    )

    def _dual_row(idx: int) -> dict[str, Any]:
        ubuntu = {
            "conclusion": "success",
            "scope": {"scope": "full", "leg": "test-ubuntu-latest-3.14"},
            "total_ms": 180_000.0,
            "unsplit_ms": 15_000.0,
            "steps": [
                {"name": "Setup", "ms": 20_000.0},
                # Untraced Check = 24s across 3 pkgs -> base 8s, 20 items -> item 1.2s
                {"name": "Check", "ms": 204_000.0},
            ],
            "tasks": {"check": 180_000.0},
            "task_steps": {"check/test.pytest": 150_000.0},
            "packages": {
                "twofile": {"tests_ms": 120_000.0, "tests": 20},
                "good": {"tests_ms": 60_000.0, "tests": 18},
                "skewed": {"tests_ms": 40_000.0, "tests": 24},
            },
        }
        windows = {
            "conclusion": "success",
            "scope": {"scope": "full", "leg": "test-windows-latest-3.14"},
            "total_ms": 200_000.0,
            "unsplit_ms": 25_000.0,
            "steps": [
                {"name": "Setup", "ms": 30_000.0},
                # Untraced Check = 60s across 3 pkgs -> base 20s, 20 items -> item 3.0s
                {"name": "Check", "ms": 260_000.0},
            ],
            "tasks": {"check": 200_000.0},
            "task_steps": {"check/test.pytest": 160_000.0},
            "packages": {
                "twofile": {"tests_ms": 160_000.0, "tests": 20},
                "good": {"tests_ms": 120_000.0, "tests": 18},
                # Small Windows wall + high Windows item_cost makes total runner-s lose.
                "skewed": {"tests_ms": 12_000.0, "tests": 24},
            },
        }
        return _row(
            idx,
            {
                "test (ubuntu-latest, 3.14)": ubuntu,
                "test (windows-latest, 3.14)": windows,
            },
        )

    rows = [_dual_row(idx) for idx in range(1, 5)]
    # Measured selection shares differ sharply by runner:
    # Ubuntu skips 80% (including a legacy row with seconds-skipped == 0),
    # Windows skips 50%.
    measures: list[dict[str, Any]] = [
        {
            "measure": "selected",
            "leg": "test-ubuntu-latest-3.14",
            "items-total": 20,
            "items-selected": 4,
            "items-skipped": 16,
            "items-ratio": 0.20,
            "seconds-total": 100.0,
            "seconds-selected": 20.0,
            "seconds-skipped": 80.0,
            "seconds-ratio": 0.20,
        },
        {
            "measure": "selected",
            "leg": "test-ubuntu-latest-3.14",
            "items-total": 20,
            "items-selected": 4,
            "items-skipped": 16,
            "items-ratio": 0.20,
            # Legacy zero seconds-skipped falls back to items-ratio (0.20 -> skip 0.80).
            "seconds-total": 20.0,
            "seconds-selected": 20.0,
            "seconds-skipped": 0.0,
            "seconds-ratio": 1.0,
        },
        {
            "measure": "selected",
            "leg": "test-ubuntu-latest-3.14",
            "items-total": 20,
            "items-selected": 4,
            "items-skipped": 16,
            "items-ratio": 0.20,
            "seconds-total": 100.0,
            "seconds-selected": 20.0,
            "seconds-skipped": 80.0,
            "seconds-ratio": 0.20,
        },
        *[
            {
                "measure": "selected",
                "leg": "test-windows-latest-3.14",
                "items-total": 20,
                "items-selected": 10,
                "items-skipped": 10,
                "items-ratio": 0.50,
                "seconds-total": 100.0,
                "seconds-selected": 50.0,
                "seconds-skipped": 50.0,
                "seconds-ratio": 0.50,
            }
            for _ in range(3)
        ],
    ]

    measured = _balance.readings(rows)
    cal = _balance.calibrate_selection(
        measured, rows, measures=measures, suite_count=3, total_items=20
    )
    assert cal["ubuntu-latest"].skip_share == pytest.approx(0.80)
    assert cal["windows-latest"].skip_share == pytest.approx(0.50)
    assert cal["ubuntu-latest"].base_cost == pytest.approx(8.0)
    assert cal["windows-latest"].base_cost == pytest.approx(20.0)
    assert cal["ubuntu-latest"].item_cost == pytest.approx(1.2)
    assert cal["windows-latest"].item_cost == pytest.approx(3.0)
    assert cal["ubuntu-latest"].measure_rows == 3
    assert cal["windows-latest"].metric_rows == 4

    # Seed store with both metrics and measures so read() + collect_proposals()
    # exercises end-to-end calibration.
    _store(
        work,
        {_metrics.run_file(str(n)): json.dumps(r) for n, r in enumerate(rows, 1)},
    )
    from livery.workshop import _proved

    assert (
        _proved.MEASURES.put(
            state_store(work),
            {f"{idx:03d}-row.json": entry for idx, entry in enumerate(measures, 1)},
            message="measures",
        )
        == ""
    )
    bal = _balance.read(work)
    assert len(bal.measures) == len(measures)
    prop = _balance.selection_proposal(
        work, bal.rows, affected_enabled=True, measures=bal.measures
    )
    assert prop is not None
    prop.apply(work)
    # `good` (6 files): net benefit beats calibrated cost on wall and runner-s -> on.
    assert 'selection = "on"' in (work / "packages/good/workshop.toml").read_text(
        "utf-8"
    )
    # `twofile` (k=2 < 3 floor) stays off despite large wall time.
    assert "selection" not in (work / "packages/twofile/workshop.toml").read_text(
        "utf-8"
    )
    # `skewed` wins on Ubuntu alone (benefit 29.3s vs cost 21.2s) but loses total
    # runner-minutes across Ubuntu + Windows (total benefit 34.8s < total cost 74.2s).
    assert "selection" not in (work / "packages/skewed/workshop.toml").read_text(
        "utf-8"
    )


def test_balance_reports_split_advisories_and_reads_tail_only(
    work: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ci.balance flags slow multi-test files and reads metrics+measures tail-only."""
    from livery.workshop import _proved, _shard

    _contract_text(
        work,
        '[workspace]\nname = "demo"\nextensions = []\n\n'
        '[forge]\nkind = "gitea"\nowner = "owner"\n\n'
        '[ci]\nrunners = ["ubuntu-latest", "windows-latest"]\n',
    )
    # Seed 80 metrics rows and 230 measures rows to verify tail-only only= reads.
    metrics_files: dict[str, str] = {}
    for idx in range(1, 81):
        metrics_files[_metrics.run_file(str(idx))] = json.dumps(
            _row(
                idx,
                {
                    "test (ubuntu-latest, 3.14)": _job(
                        fixed=50_000.0,
                        other={"check/lint.ruff": 20_000.0},
                        test_ms=100_000.0,
                        packages={"alpha": 100_000.0},
                        leg="test-ubuntu-latest-3.14",
                    ),
                    "test (windows-latest, 3.14)": _job(
                        fixed=80_000.0,
                        other={"check/lint.ruff": 30_000.0},
                        test_ms=120_000.0,
                        packages={"alpha": 120_000.0},
                        leg="test-windows-latest-3.14",
                    ),
                },
            )
        )
    _store(work, metrics_files)
    measure_files = {
        f"{idx:04d}-test-ubuntu-latest-3-14.json": {
            "measure": "selected",
            "leg": "test-ubuntu-latest-3.14",
            "items-total": 10,
            "items-selected": 4,
            "items-skipped": 6,
            "items-ratio": 0.4,
            "seconds-total": 50.0,
            "seconds-selected": 20.0,
            "seconds-skipped": 30.0,
            "seconds-ratio": 0.4,
        }
        for idx in range(1, 231)
    }
    assert (
        _proved.MEASURES.put(state_store(work), measure_files, message="measures") == ""
    )

    # Seed DURATIONS with Ubuntu (>15s) and Windows (>30s) split candidates,
    # plus single-test and under-threshold controls.
    assert (
        _shard.DURATIONS.series("test-ubuntu-latest-3.14").put(
            state_store(work),
            {
                _metrics.run_file("80"): {
                    "run": "80",
                    "items": {
                        "packages/a/tests/test_big.py": 18.5,
                        "packages/a/tests/test_single.py": 25.0,
                        "packages/a/tests/test_fast.py": 14.9,
                    },
                    "item_tests": {
                        "packages/a/tests/test_big.py": 9,
                        "packages/a/tests/test_single.py": 1,
                        "packages/a/tests/test_fast.py": 6,
                    },
                }
            },
            message="ubuntu durations",
        )
        == ""
    )
    assert (
        _shard.DURATIONS.series("test-windows-latest-3.14").put(
            state_store(work),
            {
                _metrics.run_file("80"): {
                    "run": "80",
                    "items": {
                        "packages/b/tests/test_win.py": 34.2,
                        "packages/b/tests/test_ok_win.py": 29.0,
                    },
                    "item_tests": {
                        "packages/b/tests/test_win.py": 5,
                        "packages/b/tests/test_ok_win.py": 8,
                    },
                }
            },
            message="windows durations",
        )
        == ""
    )

    metrics_reads: list[int] = []
    measures_reads: list[int] = []
    orig_rows = git.Series.rows

    def _spy_rows(self: git.Series, store: git.StateStore, *, only: Any = None) -> Any:
        if self is _metrics.SERIES:
            assert only is not None, "balance.read must pass only= for metrics"
        if self is _proved.MEASURES:
            assert only is not None, "balance.read must pass only= for measures"
        res = orig_rows(self, store, only=only)
        if self is _metrics.SERIES:
            metrics_reads.append(len(res.rows))
        elif self is _proved.MEASURES:
            measures_reads.append(len(res.rows))
        return res

    monkeypatch.setattr(git.Series, "rows", _spy_rows)
    bal = _balance.read(work)

    # Tail-only reads: only first batch (50 of 80 metrics, 200 of 230 measures).
    assert metrics_reads == [50]
    assert measures_reads == [200]
    assert [(c.item, c.leg, c.tests) for c in bal.split_advisories] == [
        ("packages/b/tests/test_win.py", "test-windows-latest-3.14", 5),
        ("packages/a/tests/test_big.py", "test-ubuntu-latest-3.14", 9),
    ]
    rendered = "\n".join(bal.lines)
    assert "split advisory (multi-test files over threshold):" in rendered
    assert "packages/a/tests/test_big.py  (18.5s > 15s" in rendered
    assert "packages/b/tests/test_win.py  (34.2s > 30s" in rendered
    assert "test_single.py" not in rendered
    assert "test_fast.py" not in rendered
    assert "test_ok_win.py" not in rendered
