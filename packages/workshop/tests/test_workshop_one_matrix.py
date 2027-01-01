"""The legs a plan starts for the steps that vary over nothing, and their judge."""

from __future__ import annotations

import dataclasses
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from livery.forge import Conclusion, Job, RunStatus, Step
from livery.workshop import _ci_generate, _ci_tasks, _metrics, _plan, _quality, _shard
from livery.workshop._ci_context import RunContext

STEPS = ("lint.a", "lint.b", "lint.c", "typecheck.d")


@pytest.fixture
def measured(monkeypatch: pytest.MonkeyPatch) -> dict[str, float]:
    """The step seconds the split reads; a test fills them in."""
    seconds: dict[str, float] = {}

    def none_linked(names: tuple[str, ...]) -> list[SimpleNamespace]:
        return [SimpleNamespace(name=name) for name in names]

    def tools(
        _root: Path, *, steps: tuple[str, ...], docs: bool
    ) -> tuple[str, tuple[str, ...], str]:
        return "subset", (*steps, *(("site",) if docs else ())), ""

    monkeypatch.setattr(_plan, "checkout_time", lambda _root: None)
    monkeypatch.setattr(
        _plan, "read_durations", lambda *_a, **_k: (seconds, 0.0, (), "")
    )
    monkeypatch.setattr("livery.workshop._steps.with_earlier", none_linked)
    monkeypatch.setattr("livery.workshop._ci_generate.base_tool_subset", tools)
    return seconds


def _split(
    root: Path, *, running: tuple[str, ...] = STEPS, docs: bool = False
) -> tuple[_plan.BaseShard, ...]:
    return _plan._base_shards(root, STEPS, frozenset(running), docs=docs)


def test_an_unreadable_checkout_time_leaves_one_leg(
    tmp_path: Path, measured: dict[str, float], monkeypatch: pytest.MonkeyPatch
) -> None:
    from livery import git

    def unreadable(_root: Path) -> None:
        raise git.GitError("no commit")

    measured.update(dict.fromkeys(STEPS, 900.0))
    monkeypatch.setattr(_plan, "checkout_time", unreadable)
    assert [shard.steps for shard in _split(tmp_path, docs=True)] == [STEPS]


def test_steps_without_a_measurement_stay_on_one_leg(
    tmp_path: Path, measured: dict[str, float]
) -> None:
    assert measured == {}
    (only,) = _split(tmp_path, docs=True)
    assert only == _plan.BaseShard(STEPS, docs=True, sync_tools=(*STEPS, "site"))


def test_a_run_with_nothing_left_starts_no_base_leg(
    tmp_path: Path, measured: dict[str, float]
) -> None:
    measured.update(dict.fromkeys(STEPS, 900.0))
    assert _split(tmp_path, running=()) == ()
    # The docs build alone keeps one leg, with no step and the site's tools.
    assert _split(tmp_path, running=(), docs=True) == (
        _plan.BaseShard((), docs=True, sync_tools=("site",)),
    )


def test_a_leg_is_added_only_while_it_saves_what_it_costs(
    tmp_path: Path, measured: dict[str, float]
) -> None:
    # Two steps run at a time, so 200 seconds of steps hold a leg for 100 and
    # a second leg would save 50, under what a leg spends before its work.
    measured.update(dict.fromkeys(STEPS, 50.0))
    assert len(_split(tmp_path)) == 1
    measured.update(dict.fromkeys(STEPS, 200.0))
    shards = _split(tmp_path)
    assert len(shards) > 1
    assert sorted(name for shard in shards for name in shard.steps) == sorted(STEPS)
    measured.update(dict.fromkeys(STEPS, 90_000.0))
    assert len(_split(tmp_path, docs=True)) <= _plan._MAX_BASE_SHARDS


def test_a_proved_step_weighs_nothing_and_brings_no_tool(
    tmp_path: Path, measured: dict[str, float]
) -> None:
    measured.update(dict.fromkeys(STEPS, 900.0))
    (only,) = _split(tmp_path, running=("lint.b",))
    assert only.steps == STEPS
    assert only.sync_tools == ("lint.b",)


def test_the_docs_build_rides_one_leg(
    tmp_path: Path, measured: dict[str, float]
) -> None:
    measured.update(dict.fromkeys(STEPS, 400.0))
    measured[_shard.DOCS_ITEM] = 500.0
    shards = _split(tmp_path, docs=True)
    assert len(shards) > 1
    assert sum(shard.docs for shard in shards) == 1


def test_steps_that_share_an_earlier_step_stay_together(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    earlier = {"lint.a": ("sync",), "typecheck.d": ("sync",)}

    def reach(names: tuple[str, ...]) -> list[SimpleNamespace]:
        (name,) = names
        return [SimpleNamespace(name=n) for n in (*earlier.get(name, ()), name)]

    monkeypatch.setattr("livery.workshop._steps.with_earlier", reach)
    assert _plan._linked_steps(STEPS) == [
        ("lint.a", "typecheck.d"),
        ("lint.b",),
        ("lint.c",),
    ]


# --- the leg itself ----------------------------------------------------------

RUN = RunContext(
    forge="github",
    run_id="7",
    event="pull_request",
    ref="refs/pull/7/merge",
    head_sha="a" * 40,
    leg="base",
)


@pytest.fixture
def walked(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """What the leg asked the walk for, in order."""
    calls: list[dict[str, Any]] = []
    monkeypatch.setattr(_quality, "walk", lambda _ctx, **how: calls.append(how))
    monkeypatch.setattr(_quality, "_current_trigger", lambda: "pull-request")
    monkeypatch.setattr(_quality, "_context", lambda **_k: SimpleNamespace())
    monkeypatch.setattr("livery.workshop._proved.head_tree_id", lambda _r: "t")
    monkeypatch.setattr("livery.workshop._scope.write_marker", lambda *_a, **_k: None)
    return calls


def _planned(
    monkeypatch: pytest.MonkeyPatch, *base: _plan.BaseShard, why: str = ""
) -> None:
    plan = None
    if not why:
        plan = _plan.RunPlan(
            tree="t",
            run_id="7",
            scope="full",
            tier="full",
            skip_check=False,
            skip_docs=True,
            base=base,
            base_skip_units=("lint.a@.",),
        )
    monkeypatch.setattr(_plan, "read_run_plan", lambda *_a, **_k: (plan, why))


def _leg(root: Path, shard: _shard.Shard, *, full: bool = False) -> None:
    _quality._check_base(root, RUN, shard, full=full, trigger="pull-request")


def test_a_leg_that_cannot_read_the_plan_runs_every_base_step(
    tmp_path: Path,
    walked: list[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _planned(monkeypatch, why="run-plan.json does not parse")
    _leg(tmp_path, _shard.Shard(2, 2))
    assert walked == [{"record_proved": True, "role": "base"}]
    assert "run-plan.json does not parse" in capsys.readouterr().out
    # No record of a share is left, so the gate cannot fold the pair as whole.
    assert not (tmp_path / _shard.SHARD_FILE).exists()


def test_a_plan_of_another_leg_count_runs_every_base_step(
    tmp_path: Path, walked: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    _planned(monkeypatch, _plan.BaseShard(STEPS))
    _leg(tmp_path, _shard.Shard(1, 2))
    assert walked == [{"record_proved": True, "role": "base"}]


def test_a_leg_that_only_builds_the_docs_walks_no_step(
    tmp_path: Path, walked: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    _planned(monkeypatch, _plan.BaseShard((), docs=True))
    _leg(tmp_path, _shard.ONE)
    assert walked == []


def test_a_leg_walks_its_own_steps_less_what_the_record_proves(
    tmp_path: Path, walked: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    _planned(monkeypatch, _plan.BaseShard(STEPS))
    _leg(tmp_path, _shard.ONE)
    _leg(tmp_path, _shard.ONE, full=True)
    monkeypatch.setattr(_quality, "_current_trigger", lambda: "audit")
    _leg(tmp_path, _shard.ONE)
    assert [call["only"] for call in walked] == [frozenset(STEPS)] * 3
    # A run asked to judge afresh passes over no proof.
    assert [call["skip_units"] for call in walked] == [
        frozenset({"lint.a@."}),
        frozenset(),
        frozenset(),
    ]


# --- the gate job's judge ----------------------------------------------------


def _job(
    name: str, conclusion: Conclusion = "success", status: RunStatus = "completed"
) -> Job:
    return Job(id=1, name=name, status=status, conclusion=conclusion)


def _red(jobs: tuple[Job, ...], planned: tuple[str, ...] | None) -> list[str]:
    repo: Any = SimpleNamespace()
    run: Any = SimpleNamespace(id=7)
    red, _waiting = _ci_tasks._judge_jobs(
        repo, run, jobs, needs=("base", "test"), job="gate", planned=planned
    )
    return red


def test_a_planned_leg_the_forge_never_started_is_red() -> None:
    planned = ("base (1of2)", "base (2of2)")
    assert _red((_job("base (1of2)"),), planned) == [
        "base (2of2): not among the run's jobs"
    ]


def test_a_job_the_plan_started_no_leg_of_may_be_absent_or_skipped() -> None:
    assert _red((_job("base"),), ("base",)) == []
    assert _red((_job("base"), _job("test", "skipped")), ("base",)) == []


def test_without_a_plan_every_needed_job_must_be_there() -> None:
    assert _red((_job("base"),), None) == ["test: not among the run's jobs"]


# --- the times the next plan reads, and the caches a leg restores ------------


def test_the_docs_seconds_are_the_base_legs_docs_step() -> None:
    def timed(conclusion: Conclusion) -> dict[str, Job]:
        step = Step(
            name=_shard.DOCS_STEP,
            conclusion=conclusion,
            started_at="2026-12-31T10:00:00Z",
            completed_at="2026-12-31T10:01:28Z",
        )
        return {"base (2of2)": dataclasses.replace(_job("base (2of2)"), steps=(step,))}

    assert _metrics._docs_seconds({"base": _job("base")}) is None
    # A failed build stopped early, so its time says nothing of a whole one.
    assert _metrics._docs_seconds(timed("failure")) is None
    assert _metrics._docs_seconds(timed("success")) == 88.0


def test_a_cache_condition_joins_the_runner_and_the_need() -> None:
    from livery.ci import And, MatrixRef, Ne

    need = Ne(MatrixRef("sync_tools"), "")
    ephemeral = _ci_generate.EPHEMERAL_CACHE_CONDITION
    assert _ci_generate._cache_condition("gitlab-ci", need) == need
    assert _ci_generate._cache_condition("gitlab-ci") is None
    assert _ci_generate._cache_condition("github-actions") == ephemeral
    assert _ci_generate._cache_condition("github-actions", need) == And(
        (ephemeral, need)
    )
