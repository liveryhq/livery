"""The log of stored test results: what a run records, and why a miss was one.

The store side runs against a bare repository as origin. The reasons are
judged on logs written by hand, the cases where a result existed first.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from livery import git
from livery.footman import Failed
from livery.workshop import _ci_tasks, _lookups, _plan, _proved
from livery.workshop._ci_context import RunContext, state_store
from workshop_seeds import (  # noqa: F401
    Seeds,
    _seed_home,
    pushed,
    seed_copier,
)

LEG = "test-ubuntu-latest-3.14"
SLUG = git.slug(LEG)
UNIT = "packages/a/tests/test_a.py"
OTHER = "packages/a/tests/test_b.py"
NOON = datetime(2027, 1, 2, 12, 0, tzinfo=UTC)
KEY = "a" * 16
MOVED = "b" * 16


@pytest.fixture
def work(seeds: Seeds) -> Path:
    """A clone of a bare origin, one commit on main, pushed."""
    return seeds("pushed", pushed) / "work"


@pytest.fixture(autouse=True)
def _in_ci(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("GITHUB_EVENT_PATH", "GITHUB_SHA", "GITHUB_REF", "GITHUB_JOB"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("GITHUB_RUN_ID", "21")


def _pull(run_id: str = "21", *, fork: bool = False) -> RunContext:
    return RunContext(
        "github",
        run_id,
        "pull_request",
        "refs/pull/4/merge",
        "d" * 40,
        head_ref="feat/a",
        is_fork_pr=fork,
    )


def _logged(
    run: str,
    *,
    at: datetime,
    branch: str = "main",
    took: timedelta = timedelta(minutes=10),
    miss: _lookups.Miss | None = None,
    hit: _lookups.Hit | None = None,
    proof: str = "",
    part: str = "",
    bases: tuple[str, ...] = ("main",),
    takes_over: tuple[str, ...] = (),
) -> _lookups.LoggedRun:
    """One run that looked at *at* and stored its results *took* later."""
    return _lookups.LoggedRun(
        run=run,
        attempt="1",
        branch=branch,
        written=at + took,
        takes_over=takes_over,
        legs={
            SLUG: _lookups.LoggedLeg(
                lookups=_lookups.LegLookups(
                    at=at.isoformat(),
                    bases=bases,
                    hits={UNIT: hit} if hit is not None else {},
                    misses={UNIT: miss} if miss is not None else {},
                ),
                seconds={UNIT: 4.0},
                proofs={UNIT: proof} if proof else {},
                coverage={UNIT: part} if part else {},
                reads={},
            )
        },
    )


def _kind(*earlier: _lookups.LoggedRun, last: _lookups.LoggedRun) -> tuple[str, str]:
    """The kind and the store of the miss *last* has, after the *earlier* runs."""
    (found,) = [
        miss
        for miss in _lookups.classify(
            sorted((*earlier, last), key=lambda run: run.written)
        )
        if miss.run == last.run
    ]
    return found.kind, found.store


CHANGED = _lookups.Miss("fingerprint changed")
ABSENT = _lookups.Miss(_lookups.NO_ROW)


def test_a_dropped_result_is_expired_with_its_age() -> None:
    """The run stores a key that main had already stored before it looked."""
    first = _logged("1", at=NOON - timedelta(days=2), proof=KEY)
    last = _logged("2", at=NOON, branch="feat-a", miss=CHANGED, proof=KEY)
    (found,) = _lookups.classify([first, last])
    assert (found.kind, found.store) == (_lookups.EXPIRED, _lookups.PROOFS)
    assert found.age == 2 * 86400 - 600
    assert found.seconds == 4.0


def test_a_missing_part_is_judged_by_the_coverage_writes() -> None:
    """The proof was there, so its key is known and the coverage store is judged."""
    missing = _lookups.Miss(f"{_lookups.MISSING_PART}coverage", KEY)
    stored = _logged("1", at=NOON - timedelta(hours=3), proof=KEY, part=KEY)
    unstored = _logged("1", at=NOON - timedelta(hours=3), proof=KEY)
    last = _logged("2", at=NOON, miss=missing)
    assert _kind(stored, last=last) == (_lookups.EXPIRED, _lookups.COVERAGE)
    assert _kind(unstored, last=last) == (_lookups.CHANGED, _lookups.COVERAGE)


def test_another_branchs_result_is_elsewhere_until_main_takes_it_over() -> None:
    """A result counts as readable once main took its branch over."""
    branch = _logged("1", at=NOON - timedelta(hours=5), branch="feat-b", proof=KEY)
    merge = _logged("2", at=NOON - timedelta(hours=3), takes_over=("feat-b",))
    late = _logged("2", at=NOON, takes_over=("feat-b",))
    last = _logged("3", at=NOON, branch="feat-a", miss=CHANGED, proof=KEY)
    member = _logged("3", at=NOON, miss=CHANGED, proof=KEY, bases=("main", "feat-b"))
    assert _kind(branch, last=last)[0] == _lookups.ELSEWHERE
    assert _kind(branch, late, last=last)[0] == _lookups.ELSEWHERE
    assert _kind(branch, merge, last=last)[0] == _lookups.EXPIRED
    assert _kind(branch, last=member)[0] == _lookups.EXPIRED


def test_a_result_another_run_was_measuring_is_in_progress() -> None:
    """Only the run that looked later could have waited for the other."""
    first = _logged("1", at=NOON - timedelta(minutes=5), miss=CHANGED, proof=KEY)
    last = _logged("2", at=NOON, branch="feat-a", miss=CHANGED, proof=KEY)
    assert _kind(first, last=last)[0] == _lookups.IN_PROGRESS
    assert _kind(last, last=first)[0] == _lookups.CHANGED


@pytest.mark.parametrize(
    ("miss", "proof", "kind"),
    [
        (ABSENT, KEY, _lookups.NEW),
        (CHANGED, KEY, _lookups.CHANGED),
        (ABSENT, "", _lookups.NOT_STORED),
        (_lookups.Miss("verdict is red"), KEY, _lookups.FAILED),
        (_lookups.Miss("flaky"), KEY, _lookups.FAILED),
        (_lookups.Miss("hermetic descriptor evicted"), KEY, _lookups.UNUSABLE),
        (_lookups.Miss(_lookups.FULL_RUN), KEY, _lookups.FORCED),
        (_lookups.Miss(_lookups.SELECTION_OFF), KEY, _lookups.FORCED),
        (_lookups.Miss(_lookups.ESCAPED), KEY, _lookups.FORCED),
    ],
)
def test_a_miss_without_an_earlier_result(
    miss: _lookups.Miss, proof: str, kind: str
) -> None:
    """The planner's reason decides what no earlier write explains."""
    assert _kind(last=_logged("1", at=NOON, miss=miss, proof=proof))[0] == kind


def test_a_unit_whose_every_row_was_dropped_is_changed_not_new() -> None:
    """The log remembers a unit the store no longer names."""
    first = _logged("1", at=NOON - timedelta(days=3), proof=MOVED)
    last = _logged("2", at=NOON, miss=ABSENT, proof=KEY)
    assert _kind(first, last=last)[0] == _lookups.CHANGED


def test_a_keeping_time_loses_replaced_hits_and_keeps_expired_results() -> None:
    """A unit's newest result stays at any age, so only a replaced one is lost."""
    runs = [
        _logged("1", at=NOON - timedelta(days=2), proof=KEY),
        _logged("2", at=NOON - timedelta(days=1), hit=_lookups.Hit(90_000, True)),
        _logged("3", at=NOON - timedelta(days=1), hit=_lookups.Hit(900_000, False)),
        _logged("4", at=NOON, miss=CHANGED, proof=KEY),
    ]
    found = {
        kept.keep: (kept.lost, kept.gained)
        for kept in _lookups.replay(runs, _lookups.classify(runs))
    }
    assert found == {
        timedelta(hours=6): ((1, 4.0), (0, 0)),
        timedelta(days=1): ((1, 4.0), (0, 0)),
        timedelta(days=3): ((0, 0), (1, 4.0)),
        timedelta(days=7): ((0, 0), (1, 4.0)),
    }


def test_leg_lookups_leave_out_what_was_never_looked_up() -> None:
    """A unit skipped with its package has no proof; an odd time has no age."""
    found = _lookups.leg_lookups(
        at=NOON,
        bases=("feat/a", "main", "main", ""),
        selected=("s1", "s2"),
        skipped=("k1", "k2", "k3"),
        reasons={"s1": "no row", "s2": "missing required part: coverage"},
        matched={
            "s2": _lookups.Match("c" * 64, "2027-01-02T11:00:00Z", False),
            "k1": _lookups.Match("d" * 64, "2027-01-02T11:59:00", True),
            "k2": _lookups.Match("e" * 64, "", False),
        },
    )
    assert found.bases == (git.slug("feat/a"), "main")
    assert found.hits == {"k1": (60, True), "k2": (-1, False)}
    assert found.misses == {
        "s1": ("no row", ""),
        "s2": ("missing required part: coverage", "c" * 16),
    }
    assert _lookups.LegLookups.from_dict(found.to_dict()) == found


def _plan_file(
    work: Path, run_id: str, lookups: _lookups.LegLookups, **fields: Any
) -> None:
    """Write the run plan the gate job downloads, one leg with *lookups*."""
    leg = _plan.LegPlan(
        leg=LEG,
        runner="ubuntu-latest",
        version="3.14",
        shards=1,
        scope="full",
        durations={UNIT: 2.5},
        proving_branch=fields.pop("proving_branch", ""),
        lookups=lookups,
    )
    plan = _plan.RunPlan(
        tree="t",
        run_id=run_id,
        scope="full",
        tier="full",
        skip_check=False,
        skip_docs=True,
        legs={LEG: leg},
        **fields,
    )
    path = work / _plan.RUN_PLAN_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(plan.to_dict()), encoding="utf-8")


LOOKED = _lookups.LegLookups(
    at=NOON.isoformat(),
    bases=("feat-a", "main"),
    hits={OTHER: _lookups.Hit(60, True)},
    misses={UNIT: ABSENT},
)


def _leave(work: Path, run: RunContext, writes: Mapping[str, str], store: str) -> None:
    _lookups.leave(work, run, store, LEG, writes=writes)


def test_a_refused_write_is_said_and_raises_nothing(work: Path, tmp_path: Path) -> None:
    """An origin that is gone costs the log entry, not the gate."""
    _plan_file(work, "21", LOOKED)
    git.set_remote_url(work, "origin", str(tmp_path / "gone.git"))
    assert "this run's lookups are not recorded" in _lookups.publish(
        work, _pull(), now=NOON
    )


def test_nothing_is_recorded_for_a_fork_or_an_empty_run(work: Path) -> None:
    """A fork's run writes nothing, and a run without lookups has nothing to say."""
    assert _lookups.publish(work, _pull(), now=NOON) == ""
    _plan_file(work, "21", LOOKED)
    assert _lookups.publish(work, _pull(fork=True), now=NOON) == ""
    assert _lookups.LOOKUPS.listed(state_store(work)) == []


def test_a_run_round_trips_through_the_days_ref(work: Path) -> None:
    """What the plan and the gate's steps left comes back from one file."""
    run = _pull()
    # Another run's leftovers in the checkout are not this run's.
    _leave(work, _pull("20"), {UNIT: "f" * 64}, _lookups.PROOFS)
    _plan_file(work, "21", LOOKED)
    _leave(work, run, {UNIT: "a" * 64, OTHER: ""}, _lookups.PROOFS)
    _lookups.leave(
        work,
        run,
        _lookups.COVERAGE,
        LEG,
        writes={},
        reads={OTHER: ("a replaced part", "2027-01-02T11:00:00Z")},
    )
    _leave(work, run, {UNIT: "a" * 64, OTHER: "b" * 64}, _lookups.COVERAGE)
    assert _lookups.publish(work, run, now=NOON) == (
        "  refs/workshop/lookups/2027-01-02: 1 hit(s) and 1 miss(es) recorded"
    )
    runs, why = _lookups.read_runs(state_store(work), days=7, now=NOON)
    assert why == ""
    (logged,) = runs
    assert (logged.run, logged.branch, logged.takes_over) == (
        "21",
        git.slug("feat/a"),
        (),
    )
    assert logged.legs == {
        SLUG: _lookups.LoggedLeg(
            lookups=LOOKED,
            seconds={UNIT: 2.5},
            proofs={UNIT: KEY},
            coverage={UNIT: KEY, OTHER: MOVED},
            reads={OTHER: ("a replaced part", "2027-01-02T11:00:00Z")},
        )
    }
    # A day outside the window is not read.
    later = NOON + timedelta(days=9)
    assert _lookups.read_runs(state_store(work), days=7, now=later) == ([], "")


def test_mains_run_records_the_branches_it_took_over(work: Path) -> None:
    """A verified merge runs no leg, and still says whose results main now has."""
    _plan_file(
        work,
        "22",
        _lookups.LegLookups(),
        verified_branch="livery-queue/batch-1",
        proving_branch="feat/a",
        base_proving_branch="main",
    )
    push = RunContext("github", "22", "push", "refs/heads/main", "e" * 40)
    assert "0 hit(s) and 0 miss(es)" in _lookups.publish(work, push, now=NOON)
    ((logged,), _why) = _lookups.read_runs(state_store(work), days=1, now=NOON)
    assert logged.branch == "main"
    assert logged.takes_over == tuple(
        sorted((git.slug("feat/a"), git.slug("livery-queue/batch-1")))
    )
    assert logged.legs == {}


def test_an_unreadable_log_is_a_reason(
    work: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A remote that cannot be listed, and a day that cannot be read, say so."""
    store = state_store(work)
    _plan_file(work, "21", LOOKED)
    assert _lookups.publish(work, _pull(), now=NOON)
    with monkeypatch.context() as patched:
        patched.setattr(
            git.Series,
            "rows",
            lambda *_a, **_k: git.Rows(rows=(), failed=True, reason="cut off"),
        )
        assert _lookups.read_runs(store, days=7, now=NOON) == ([], "cut off")
    git.set_remote_url(work, "origin", str(tmp_path / "gone.git"))
    runs, why = _lookups.read_runs(store, days=7, now=NOON)
    assert runs == [] and "could not be listed" in why
    monkeypatch.setattr(_ci_tasks, "workspace_root", lambda: work)
    with pytest.raises(Failed, match="could not be read"):
        _ci_tasks.ci_lookups()
    monkeypatch.setattr(_ci_tasks, "workspace_root", lambda: None)
    with pytest.raises(Failed, match="no workspace"):
        _ci_tasks.ci_lookups()


def test_the_verb_prints_every_kind_and_the_keeping_times(
    work: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The report names counts and seconds per kind and store."""
    monkeypatch.setattr(_ci_tasks, "workspace_root", lambda: work)
    assert _ci_tasks.ci_lookups() == {"runs": 0}
    assert "no run recorded yet" in capsys.readouterr().out

    runs = [
        _logged("1", at=NOON - timedelta(days=2), proof=KEY),
        _logged("2", at=NOON - timedelta(days=1), hit=_lookups.Hit(7200, True)),
        _logged("3", at=NOON, miss=CHANGED, proof=KEY),
    ]
    lines, data = _lookups.report(runs)
    assert (
        "  hits: 1 test unit(s), 4 s not run; 1 on a result a newer one had"
        in (lines[1])
    )
    assert "    expired: a run stored this result where this run looks, and it" in (
        "\n".join(lines)
    )
    assert f"    4.0 s  {UNIT} on {SLUG}, run 3: expired (proofs)" in lines
    assert "    3 d: loses 0 hit(s), 0 s; keeps 1 expired result(s), 4 s" in lines
    assert data["misses"] == {"expired": {"proofs": {"count": 1, "seconds": 4.0}}}
    assert data["keeping"][0]["hours"] == 6
    changed = _logged("4", at=NOON, miss=CHANGED, proof=MOVED)
    lines, data = _lookups.report([*runs, changed])
    assert "    4 s, 1 unit(s): fingerprint changed" in lines
    assert data["changed-by"] == [
        {"input": "fingerprint changed", "count": 1, "seconds": 4.0}
    ]
    lines, _data = _lookups.report(runs, top=0)
    assert not [line for line in lines if "the longest units" in line]


def test_the_gates_last_step_publishes_the_log(
    work: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """``ci.metrics.collect`` records the run, and the verb reads it back."""
    from livery.workshop import _metrics

    run = _pull()
    monkeypatch.setattr("livery.workshop._ci_context.run_context", lambda: run)
    monkeypatch.setattr(_metrics, "collect", lambda *_a, **_k: ["  the timing row"])
    _plan_file(work, "21", LOOKED)
    _ci_tasks.metrics_collect_flow(work, None)  # type: ignore[arg-type]
    out = capsys.readouterr().out
    assert "the timing row" in out and "1 hit(s) and 1 miss(es) recorded" in out
    monkeypatch.setattr(_ci_tasks, "workspace_root", lambda: work)
    assert _ci_tasks.ci_lookups()["runs"] == 1


def test_a_match_is_superseded_only_when_every_row_moved_on() -> None:
    """Main's row moved on and the branch's did not, so the result is still current."""

    def entry(key: str, when: str) -> _proved.ReadSetEntry:
        return _proved.ReadSetEntry(fingerprint=key, when=when, since=when)

    def row(*entries: _proved.ReadSetEntry) -> Any:
        return (
            _proved.UnitRow(
                unit=_proved.unit_id("test.pytest", UNIT),
                step="test.pytest",
                target=UNIT,
                entries=entries,
            ),
            {},
        )

    old, new = "a" * 64, "b" * 64
    moved = row(entry(old, "2027-01-01T00:00:00Z"), entry(new, "2027-01-02T00:00:00Z"))
    current = row(entry(old, "2027-01-01T06:00:00Z"))
    elsewhere = row(entry(new, "2027-01-02T00:00:00Z"))
    assert _proved._match([moved, elsewhere], old) == (
        old,
        "2027-01-01T00:00:00Z",
        True,
    )
    assert _proved._match([moved, current], old) == (old, "2027-01-01T06:00:00Z", False)
