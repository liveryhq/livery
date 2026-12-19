"""Scheduled ``if-changed`` and ``due`` checks: fallbacks first, then skips."""

from __future__ import annotations

import json
import subprocess
from datetime import date
from pathlib import Path

import pytest

from livery import git
from livery.workshop import _ci_context, _metrics, _triggers
from livery.workshop._ci_context import state_store
from workshop_seeds import Seeds, _seed_home, pushed, seed_copier  # noqa: F401

SCHEDULED = _ci_context.RunContext("gitea", "5001", "schedule", "refs/heads/main")
DISPATCHED = _ci_context.RunContext(
    "gitea", "5002", "workflow_dispatch", "refs/heads/main"
)


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, capture_output=True, text=True, check=True
    ).stdout


@pytest.fixture(autouse=True)
def _in_ci(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("GITHUB_EVENT_PATH", "GITHUB_SHA", "GITHUB_REF", "GITHUB_JOB"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("GITEA_ACTIONS", "true")
    monkeypatch.setenv("GITHUB_RUN_ID", SCHEDULED.run_id)


@pytest.fixture
def work(seeds: Seeds) -> Path:
    """A clone of a bare origin with a minimal root contract, pushed to main."""
    repo = seeds("pushed", pushed) / "work"
    (repo / "workshop.toml").write_text(
        '[workspace]\nextensions = []\n\n[forge]\nkind = "gitea"\nowner = "o"\n',
        encoding="utf-8",
    )
    _git(repo, "add", "workshop.toml")
    _git(repo, "commit", "-q", "-m", "chore: add workshop contract")
    _git(repo, "push", "-q", "origin", "main")
    return repo


def _write_metrics_row(
    work: Path,
    *,
    run_id: str,
    sha: str,
    verdict: str,
    trigger: str = "scheduled",
    ref: str = "refs/heads/main",
) -> None:
    row: dict[str, object] = {
        "schema": _metrics.SCHEMA,
        "run": run_id,
        "sha": sha,
        "ref": ref,
        "trigger": trigger,
        "jobs": {"scheduled (3.14)": {"status": "completed"}},
    }
    if verdict:
        row["verdict"] = verdict
    assert (
        git.put(
            state_store(work),
            _metrics.SERIES.ref,
            {_metrics.run_file(run_id): json.dumps(row)},
            message=f"metrics: run {run_id}",
            ci_only=True,
        )
        == ""
    )


def test_a_run_with_no_earlier_row_is_due(
    work: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    output = tmp_path / "github_output"
    result = _triggers.due_jobs(work, "scheduled", run=SCHEDULED, output=output)
    assert result == {"scheduled": True, "suite": True}
    assert output.read_text(encoding="utf-8") == "scheduled=true\nsuite=true\n"
    out = capsys.readouterr().out
    assert "scheduled/scheduled: due" in out
    assert "scheduled/suite: due" in out


def test_a_run_whose_last_row_has_no_verdict_is_due(work: Path, tmp_path: Path) -> None:
    sha = git.head_sha(work)
    # A cancelled or unfinished run leaves no verdict (or an unknown one): due again.
    _write_metrics_row(work, run_id="4001", sha=sha, verdict="")
    _write_metrics_row(work, run_id="4002", sha=sha, verdict="cancelled")
    output = tmp_path / "github_output"
    result = _triggers.due_jobs(work, "scheduled", run=SCHEDULED, output=output)
    assert result == {"scheduled": True, "suite": True}
    assert output.read_text(encoding="utf-8") == "scheduled=true\nsuite=true\n"


def test_a_dispatch_by_hand_is_due_on_an_unmoved_head(
    work: Path, tmp_path: Path
) -> None:
    sha = git.head_sha(work)
    _write_metrics_row(work, run_id="4010", sha=sha, verdict="green")
    output = tmp_path / "github_output"
    result = _triggers.due_jobs(work, "scheduled", run=DISPATCHED, output=output)
    assert result == {"scheduled": True, "suite": True}
    assert output.read_text(encoding="utf-8") == "scheduled=true\nsuite=true\n"


def test_a_head_that_has_not_moved_starts_no_job(
    work: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    sha = git.head_sha(work)
    _write_metrics_row(work, run_id="4020", sha=sha, verdict="green")
    output = tmp_path / "github_output"
    result = _triggers.due_jobs(work, "scheduled", run=SCHEDULED, output=output)
    assert result == {"scheduled": False, "suite": False}
    assert output.read_text(encoding="utf-8") == "scheduled=false\nsuite=false\n"
    out = capsys.readouterr().out
    assert f"head {sha[:12]} has not moved since run 4020 (green)" in out

    # A red verdict also counts as having reached a verdict on that head.
    _write_metrics_row(work, run_id="4021", sha=sha, verdict="red")
    assert _triggers.due_jobs(work, "scheduled", run=SCHEDULED) == {
        "scheduled": False,
        "suite": False,
    }

    # Moving HEAD makes the scheduled run due again.
    (work / "moved.txt").write_text("moved\n", encoding="utf-8")
    _git(work, "add", "moved.txt")
    _git(work, "commit", "-q", "-m", "feat: move head")
    assert _triggers.due_jobs(work, "scheduled", run=SCHEDULED) == {
        "scheduled": True,
        "suite": True,
    }


def test_declared_if_changed_and_every_combine_on_a_scheduled_task(
    work: Path,
) -> None:
    sha = git.head_sha(work)
    _write_metrics_row(work, run_id="4030", sha=sha, verdict="green")
    (work / "workshop.toml").write_text(
        '[workspace]\nextensions = []\n\n[forge]\nkind = "gitea"\nowner = "o"\n\n'
        '[[ci.tasks]]\ntrigger = "scheduled"\ntask = "toolroom.refresh"\n'
        'every = "2w"\n\n'
        '[[ci.tasks]]\ntrigger = "scheduled"\ntask = "ci.e2e"\n'
        "if-changed = true\n",
        encoding="utf-8",
    )
    entries = _triggers.declared(work)
    assert [(e.task, e.every, e.if_changed) for e in entries] == [
        ("toolroom.refresh", "2w", False),
        ("ci.e2e", "", True),
    ]
    # Off cadence with unmoved head: nothing due anywhere.
    assert _triggers.due_jobs(
        work, "scheduled", run=SCHEDULED, on=date(2026, 9, 16)
    ) == {
        "scheduled": False,
        "suite": False,
    }
    # On cadence (even Monday) with unmoved head: toolroom.refresh wakes scheduled,
    # while suite stays skipped.
    assert _triggers.due_jobs(
        work, "scheduled", run=SCHEDULED, on=date(2026, 9, 14)
    ) == {
        "scheduled": True,
        "suite": False,
    }


def test_last_verdict_sha_reads_tail_only_via_only_filter(
    work: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """if-changed reads only the newest metrics tail when a verdict is recent."""
    from typing import Any

    # Seed 80 rows: oldest row 5 is scheduled green, rows 6..79 are pull-request,
    # row 80 is scheduled green.
    files: dict[str, str] = {}
    for idx in range(1, 81):
        is_sched = idx in (5, 80)
        files[_metrics.run_file(str(idx))] = json.dumps(
            {
                "schema": _metrics.SCHEMA,
                "when": f"2026-09-14T{idx // 60:02d}:{idx % 60:02d}:00+00:00",
                "run": str(idx),
                "trigger": "scheduled" if is_sched else "pull-request",
                "event": "schedule" if is_sched else "pull_request",
                "ref": "refs/heads/main",
                "sha": f"{idx:040x}",
                "verdict": "green",
                "jobs": {},
            }
        )
    assert (
        git.put(state_store(work), _metrics.SERIES.ref, files, message="80 rows") == ""
    )

    read_counts: list[int] = []
    orig_rows = git.Series.rows

    def _spy_rows(self: git.Series, store: git.StateStore, *, only: Any = None) -> Any:
        if self is _metrics.SERIES:
            assert only is not None, "last_verdict_sha must pass only= filter"
        res = orig_rows(self, store, only=only)
        if self is _metrics.SERIES:
            read_counts.append(len(res.rows))
        return res

    monkeypatch.setattr(git.Series, "rows", _spy_rows)

    # Recent match at row 80: reads only the first 50-row tail batch.
    assert _triggers.last_verdict_sha(
        work, trigger="scheduled", ref="refs/heads/main"
    ) == (f"{80:040x}", "green", "80")
    assert read_counts == [50]

    # Excluding row 80 widens to the older batch and still finds row 5.
    read_counts.clear()
    assert _triggers.last_verdict_sha(
        work, trigger="scheduled", ref="refs/heads/main", exclude_run="80"
    ) == (f"{5:040x}", "green", "5")
    assert read_counts == [50, 30]
