"""Phase D4 tests: workshop dry-run proof suppression, forge fence, AST disprover."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

import livery.forge as forge
from livery.footman import Context, Group, dry_run, use_context
from livery.footman.testing import Runner
from livery.workshop import _proved, _quality, _security, _steps, _tasks
from livery.workshop._phases import PhaseContext, StepOutcome, walk_steps


def test_dry_run_walk_steps_prints_units_and_writes_zero_proved_records(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    ran: list[str] = []
    writes: list[object] = []

    def _body(_ctx: PhaseContext) -> None:
        ran.append("body")

    def _fixer(_ctx: PhaseContext) -> None:
        ran.append("fix")

    record = _steps.StepRecord("demo", "lint", _body, fix=_fixer)
    ctx = PhaseContext(root=tmp_path, packages=())
    outcomes: list[StepOutcome] = []

    def _record_write(*args: object, **kwargs: object) -> str:
        writes.append((args, kwargs))
        return ""

    monkeypatch.setattr(_proved, "write_observations", _record_write)

    with use_context(Context(dry_run=True)):
        walk_steps(ctx, (record,), outcomes=outcomes)
        walk_steps(ctx, (record,), fixing=True, outcomes=outcomes)
        # Even if a synthetic outcome is handed to _flush_proved, it writes nothing.
        _quality._flush_proved(ctx, [StepOutcome(record, ".", "green")])

    out = capsys.readouterr().out
    assert "[dry-run] would run: lint.demo" in out
    assert "[dry-run] would fix: lint.demo" in out
    assert ran == []
    assert outcomes == []
    assert writes == []


def test_workshop_forge_dry_run_fence_hook_arms_per_task() -> None:
    seen: list[bool] = []
    reg = Group("root")
    reg.wrap_task(_tasks.forge_dry_run_fence)

    @reg.task(rehearse=True)
    def check_forge() -> None:
        seen.append(forge.is_dry_run())

    res_live = Runner().invoke("check-forge", tasks=reg)
    assert res_live.ok, res_live.stderr
    assert seen == [False]
    assert not forge.is_dry_run()

    res_dry = Runner().invoke("--dry-run check-forge", tasks=reg)
    assert res_dry.ok, res_dry.stderr
    assert seen == [False, True]
    assert not forge.is_dry_run()


def test_ast_disprover_catches_mutating_query_and_unguarded_rehearse_tasks(
    tmp_path: Path,
) -> None:
    reg = Group("root")

    @reg.task(effect="query")
    def bad_query_rmtree() -> None:
        shutil.rmtree(tmp_path / "nope")

    @reg.task(effect="query")
    def bad_query_open() -> None:
        with open(tmp_path / "out.txt", "w", encoding="utf-8") as handle:
            handle.write("x")

    @reg.task(effect="query")
    def bad_query_path_open() -> None:
        with (tmp_path / "out2.txt").open(mode="a", encoding="utf-8") as handle:
            handle.write("y")

    @reg.task(effect="query")
    def bad_query_aliased_rmtree() -> None:
        from shutil import rmtree as nuke

        nuke(tmp_path / "nope")

    @reg.task(effect="query")
    def bad_query_subprocess() -> None:
        subprocess.run(["true"], check=False)

    @reg.task(effect="query")
    def bad_query_os_remove() -> None:
        os.remove(tmp_path / "nope")

    @reg.task(rehearse=True)
    def bad_rehearse_write() -> None:
        (tmp_path / "out.txt").write_text("oops", encoding="utf-8")

    @reg.task(rehearse=True)
    def good_rehearse_write() -> None:
        if dry_run():
            return
        (tmp_path / "out.txt").write_text("ok", encoding="utf-8")

    @reg.task(effect="query")
    def good_query_read() -> str:
        text = (tmp_path / "in.txt").read_text(encoding="utf-8")
        return text.replace("a", "b")

    sub = reg.group("inspect", effect="query")

    @sub.task
    def inherited_bad_query() -> None:
        (tmp_path / "x").mkdir()

    findings = _security.task_effect_findings(reg)
    bad = [f for f in findings if f.found]
    msgs = [f.found for f in bad]

    assert any("bad-query-rmtree" in m and "shutil.rmtree()" in m for m in msgs), msgs
    assert any("bad-query-open" in m and "open(" in m for m in msgs), msgs
    assert any("bad-query-path-open" in m and "Path.open(" in m for m in msgs), msgs
    assert any(
        "bad-query-aliased-rmtree" in m and "shutil.rmtree()" in m for m in msgs
    ), msgs
    assert any("bad-query-subprocess" in m and "subprocess.run()" in m for m in msgs), (
        msgs
    )
    assert any("bad-query-os-remove" in m and "os.remove()" in m for m in msgs), msgs
    assert any("bad-rehearse-write" in m and "Path.write_text()" in m for m in msgs), (
        msgs
    )
    assert any(
        "inspect.inherited-bad-query" in m and "Path.mkdir()" in m for m in msgs
    ), msgs
    assert not any("good-rehearse-write" in m for m in msgs), msgs
    assert not any("good-query-read" in m for m in msgs), msgs


def test_ast_disprover_reports_clean_when_all_tasks_safe(tmp_path: Path) -> None:
    reg = Group("root")

    @reg.task(effect="query")
    def clean_query() -> str:
        return str(tmp_path)

    findings = _security.task_effect_findings(reg)
    assert [f for f in findings if f.found] == []
    assert any("verified 1 query/rehearsal task(s)" in f.what for f in findings)
