"""Fail-fast scheduler gating and cancelled generator step contracts."""

from __future__ import annotations

import threading
import time
from pathlib import Path

import pytest

from livery.footman import (
    Context,
    RunFailed,
    _context,
    _manifest,
    lane,
    step,
    use_context,
)
from livery.footman._registry import Group
from livery.footman._schedule import run_plan
from livery.footman._split import split_chain


def _plan(build, line: str):
    reg = Group("root")
    build(reg)
    tree = _manifest.build_manifest(reg)["tree"]
    segs = split_chain(tree, line.split())[1]
    return reg, segs


def test_fail_fast_j1_skips_queued_successor_without_running_body(
    fm_project, tmp_path: Path
) -> None:
    """``fm -j=1 test publish`` skips ``publish`` completely when ``test`` fails."""
    ran: list[str] = []

    def tasks(reg: Group) -> None:
        @reg.task
        def test() -> None:
            ran.append("test")
            raise SystemExit(1)

        @reg.task
        def publish() -> None:
            ran.append("publish")

    reg, segs = _plan(tasks, "test publish")
    results = {r.task: r for r in run_plan(reg, segs, sequential=False, jobs=1)}
    assert ran == ["test"]
    assert not results["test"].ok
    assert results["publish"].state == "skipped"

    # Also prove end-to-end via CLI with -j=1.
    fm = fm_project(
        """
        from pathlib import Path
        from livery.footman import task

        @task
        def test():
            raise SystemExit(1)

        @task
        def publish():
            Path("published.txt").write_text("boom", encoding="utf-8")
        """
    )
    res = fm.invoke("-j=1 test publish")
    assert not res.ok
    assert not (tmp_path / "published.txt").exists()


def test_fail_fast_skips_lane_waiting_sibling() -> None:
    """A task blocked waiting on a lane never starts its body after fail-fast."""
    ran: list[str] = []
    lane_entered = threading.Event()
    release_lane = threading.Event()
    deploy_lane = lane("deploy", reason="serialise deploys")

    def tasks(reg: Group) -> None:
        @reg.task(lanes=(deploy_lane,), atomic=True)
        def holder() -> None:
            ran.append("holder")
            lane_entered.set()
            release_lane.wait(timeout=5)

        @reg.task(lanes=(deploy_lane,))
        def waiter() -> None:
            ran.append("waiter")

        @reg.task
        def boom() -> None:
            assert lane_entered.wait(timeout=5)
            # Give waiter a moment to queue on the lane before failing.
            time.sleep(0.05)
            try:
                raise SystemExit(1)
            finally:
                # Release holder shortly after fail-fast triggers so waiter wakes up.
                threading.Timer(0.05, release_lane.set).start()

    reg, segs = _plan(tasks, "holder waiter boom")
    results = {r.task: r for r in run_plan(reg, segs, sequential=False, jobs=4)}
    assert "holder" in ran
    assert "waiter" not in ran
    assert not results["boom"].ok
    assert results["waiter"].state == "skipped"


def test_fail_fast_skips_pending_retry() -> None:
    """A task with retries does not launch another attempt after fail-fast aborts."""
    attempts: list[int] = []
    attempt1_done = threading.Event()

    def tasks(reg: Group) -> None:
        @reg.task(retries=2)
        def flaky() -> None:
            attempts.append(len(attempts) + 1)
            attempt1_done.set()
            time.sleep(0.08)
            raise SystemExit(1)

        @reg.task
        def boom() -> None:
            assert attempt1_done.wait(timeout=5)
            raise SystemExit(2)

    reg, segs = _plan(tasks, "flaky boom")
    results = {r.task: r for r in run_plan(reg, segs, sequential=False, jobs=2)}
    assert attempts == [1]
    assert not results["boom"].ok
    assert not results["flaky"].ok


def test_generator_step_cancelled_by_fail_fast_raises_and_runs_finally() -> None:
    """A generator step cut off by fail-fast unwinds ``finally:`` and raises ``RunFailed``."""
    cleaned: list[str] = []

    @step
    def worker():
        try:
            yield
            _context._aborting.set()
            yield
            return "unreachable"
        finally:
            cleaned.append("cleaned")

    _context.reset_abort()
    ctx = Context()
    try:
        with use_context(ctx), pytest.raises(RunFailed) as caught:
            worker()()
        assert cleaned == ["cleaned"]
        assert caught.value.result.cancelled is True
        assert caught.value.result.code != 0
        record = ctx.steps[-1]
        assert record.cancelled is True
        assert record.code != 0
    finally:
        _context.reset_abort()


def test_generator_step_cancelled_by_ctrl_c_even_under_keep_going() -> None:
    """Ctrl-C (``_abort_full``) cancels generator steps even when ``keep_going=True``."""
    cleaned: list[str] = []

    @step
    def worker():
        try:
            yield
            _context._abort_full.set()
            _context._aborting.set()
            yield
            return "unreachable"
        finally:
            cleaned.append("cleaned")

    _context.reset_abort()
    ctx = Context(keep_going=True)
    try:
        with use_context(ctx), pytest.raises(RunFailed) as caught:
            worker()()
        assert cleaned == ["cleaned"]
        assert caught.value.result.cancelled is True
        assert caught.value.result.code == 130
        record = ctx.steps[-1]
        assert record.cancelled is True
        assert record.code == 130
    finally:
        _context.reset_abort()
