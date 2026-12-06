"""Idempotent store migration for ``nightly`` -> ``scheduled`` series."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from livery import git
from livery.workshop import _ci_tasks, _metrics, _series, _shard, _traces
from livery.workshop._ci_context import state_store
from workshop_seeds import Seeds, _seed_home, seed_copier  # noqa: F401


def _git(cwd: Path, *args: str) -> str:
    done = subprocess.run(
        ["git", *args], cwd=cwd, capture_output=True, text=True, check=True
    )
    return done.stdout


def _seed(base: Path) -> None:
    """A bare origin with one commit on main, and a clone of it."""
    origin = base / "origin.git"
    _git(base, "init", "-q", "--bare", "--initial-branch=main", str(origin))
    work = base / "work"
    _git(base, "clone", "-q", str(origin), str(work))
    (work / "README.md").write_text("the repository\n")
    _git(work, "add", "README.md")
    _git(work, "commit", "-qm", "init")
    _git(work, "push", "-q", "-u", "origin", "main")


@pytest.fixture
def work(seeds: Seeds, tmp_path: Path) -> Path:
    """A clone whose origin is a bare repository."""
    seeds("migrate-scheduled", _seed)
    root = tmp_path / "work"
    (root / "workshop.toml").write_text("[workspace]\nextensions = []\n")
    return root


def _seed_store(root: Path) -> None:
    """Populate durations, metrics, and traces with legacy nightly/gate data."""
    store = state_store(root)

    # 1. Legacy durations series (plus an existing scheduled row to verify merge).
    assert (
        git.put(
            store,
            _shard.DURATIONS.at("nightly-3.14").ref,
            {
                "run-001.json": json.dumps({"tests/test_a.py::t": 1.2}),
                "run-002.json": json.dumps({"tests/test_a.py::t": 1.0}),
            },
            message="seed legacy nightly durations",
            ci_only=False,
        )
        == ""
    )
    assert (
        git.put(
            store,
            _shard.DURATIONS.at("scheduled-3.14").ref,
            {"run-002.json": json.dumps({"tests/test_a.py::t": 0.9})},
            message="seed existing scheduled duration",
            ci_only=False,
        )
        == ""
    )
    # Unrelated duration ref must remain untouched.
    assert (
        git.put(
            store,
            _shard.DURATIONS.at("check-ubuntu-latest-3.14").ref,
            {"run-010.json": json.dumps({"tests/test_b.py::t": 0.5})},
            message="seed unrelated check duration",
            ci_only=False,
        )
        == ""
    )

    # 2. Metrics rows: nightly trigger/workflow/jobs, gate trigger, and migrated row.
    assert (
        git.put(
            store,
            _metrics.SERIES.ref,
            {
                "100.json": json.dumps(
                    {
                        "run_id": "100",
                        "trigger": "nightly",
                        "workflow": ".github/workflows/nightly.yml",
                        "jobs": {
                            "nightly (3.14)": {"conclusion": "success", "wall_ms": 10},
                            "suite (ubuntu-latest, 3.14)": {
                                "conclusion": "success",
                                "wall_ms": 20,
                            },
                        },
                    }
                ),
                "101.json": json.dumps(
                    {
                        "run_id": "101",
                        "trigger": "gate",
                        "workflow": ".github/workflows/ci.yml",
                        "jobs": {"gate": {"conclusion": "success", "wall_ms": 5}},
                    }
                ),
                "102.json": json.dumps(
                    {
                        "run_id": "102",
                        "trigger": "merge",
                        "workflow": ".github/workflows/ci.yml",
                        "jobs": {"gate": {"conclusion": "success", "wall_ms": 5}},
                    }
                ),
            },
            message="seed metrics rows",
            ci_only=False,
        )
        == ""
    )

    # 3. Trace refs under refs/workshop-trace/run/9001/nightly-3.14 and check trace.
    assert (
        git.put(
            store,
            _traces.TRACES.at("9001", "nightly-3.14").ref,
            {
                _traces.TRACE_FILE: json.dumps({"traceEvents": []}),
                _traces.JOB_FILE: json.dumps({"job": "nightly (3.14)"}),
            },
            message="seed legacy nightly trace",
            ci_only=False,
        )
        == ""
    )
    assert (
        git.put(
            store,
            _traces.TRACES.at("9001", "check-ubuntu-latest-3.14").ref,
            {
                _traces.TRACE_FILE: json.dumps({"traceEvents": []}),
                _traces.JOB_FILE: json.dumps({"job": "check (ubuntu-latest, 3.14)"}),
            },
            message="seed unrelated check trace",
            ci_only=False,
        )
        == ""
    )


def test_migrate_scheduled_store_dry_run_real_run_and_idempotency(work: Path) -> None:
    _seed_store(work)
    store = state_store(work)

    # Dry-run reports all planned moves and mutates nothing on origin.
    dry = _series.migrate_scheduled_store(work, dry_run=True)
    assert dry == [
        "  [dry-run] durations: nightly-3.14 -> scheduled-3.14 (2 row(s))",
        "  [dry-run] metrics: migrated 2 row(s)",
        "  [dry-run] trace: run/9001/nightly-3.14 -> run/9001/scheduled-3.14",
    ]
    assert git.read(store, _shard.DURATIONS.at("nightly-3.14").ref).files is not None
    assert (
        git.read(store, _traces.TRACES.at("9001", "nightly-3.14").ref).files is not None
    )
    assert (
        git.read(store, _traces.TRACES.at("9001", "scheduled-3.14").ref).files is None
    )

    # Real run migrates durations, metrics, and traces, and removes legacy nightly refs.
    migrated = _series.migrate_scheduled_store(work)
    assert migrated == [
        "  durations: nightly-3.14 -> scheduled-3.14 (2 row(s))",
        "  metrics: migrated 2 row(s)",
        "  trace: run/9001/nightly-3.14 -> run/9001/scheduled-3.14",
    ]

    # Legacy nightly refs are deleted; target refs hold merged/migrated content.
    assert git.read(store, _shard.DURATIONS.at("nightly-3.14").ref).files is None
    dur_files = git.read(store, _shard.DURATIONS.at("scheduled-3.14").ref).files
    assert dur_files is not None
    assert set(dur_files) == {"run-001.json", "run-002.json"}
    # Existing scheduled-3.14 row was preserved (not clobbered by legacy row).
    assert json.loads(dur_files["run-002.json"]) == {"tests/test_a.py::t": 0.9}
    assert json.loads(dur_files["run-001.json"]) == {"tests/test_a.py::t": 1.2}
    # Unrelated duration ref untouched.
    assert (
        git.read(store, _shard.DURATIONS.at("check-ubuntu-latest-3.14").ref).files
        is not None
    )

    metrics_files = git.read(store, _metrics.SERIES.ref).files
    assert metrics_files is not None
    row_100 = json.loads(metrics_files["100.json"])
    assert row_100["trigger"] == "scheduled"
    assert row_100["workflow"] == ".github/workflows/scheduled.yml"
    assert set(row_100["jobs"]) == {
        "scheduled (3.14)",
        "suite (ubuntu-latest, 3.14)",
    }
    row_101 = json.loads(metrics_files["101.json"])
    assert row_101["trigger"] == "pull-request"
    assert row_101["workflow"] == ".github/workflows/ci.yml"
    assert row_101["jobs"] == {"gate": {"conclusion": "success", "wall_ms": 5}}
    row_102 = json.loads(metrics_files["102.json"])
    assert row_102["trigger"] == "merge"

    assert git.read(store, _traces.TRACES.at("9001", "nightly-3.14").ref).files is None
    trace_files = git.read(store, _traces.TRACES.at("9001", "scheduled-3.14").ref).files
    assert trace_files is not None
    assert json.loads(trace_files[_traces.JOB_FILE]) == {"job": "scheduled (3.14)"}
    assert (
        git.read(store, _traces.TRACES.at("9001", "check-ubuntu-latest-3.14").ref).files
        is not None
    )

    # Second run is a clean no-op (idempotent).
    again = _series.migrate_scheduled_store(work)
    assert again == ["  migrate-scheduled: nothing to migrate"]


def test_ci_migrate_scheduled_task_is_hidden_and_runs_migration(
    work: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    assert "migrate-scheduled" in _ci_tasks.ci.tasks
    monkeypatch.setattr(_ci_tasks, "workspace_root", lambda: work)
    _ci_tasks.ci_migrate_scheduled(dry_run=True)
    assert "[dry-run] migrate-scheduled: nothing to migrate" in capsys.readouterr().out
