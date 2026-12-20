"""Role-named periodic workflows (`audit.yml`, `maintenance.yml`) and `ci.reconcile`."""

from __future__ import annotations

import json
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast

import pytest

from livery import git
from livery.forge import Repository
from livery.forge._types import Job, Run
from livery.workshop import _ci_context, _ci_tasks, _metrics, _triggers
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
    trigger: str = "audit",
    ref: str = "refs/heads/main",
) -> None:
    row: dict[str, object] = {
        "schema": _metrics.SCHEMA,
        "run": run_id,
        "sha": sha,
        "ref": ref,
        "trigger": trigger,
        "jobs": {"suite (ubuntu-latest, 3.14)": {"status": "completed"}},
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


def test_entry_due_skips_unmoved_head_and_wakes_on_dispatch_or_moved_head(
    work: Path,
) -> None:
    sha = git.head_sha(work)
    entry = _triggers.Entry(
        "audit", "suite", "check", if_changed=True, source="builtin"
    )

    # 1. No earlier row -> due.
    assert (
        _triggers.entry_due(work, entry, trigger="audit", run=SCHEDULED, head_sha=sha)[
            0
        ]
        is True
    )

    # 2. Unfinished / cancelled row -> still due.
    _write_metrics_row(work, run_id="4001", sha=sha, verdict="")
    _write_metrics_row(work, run_id="4002", sha=sha, verdict="cancelled")
    assert (
        _triggers.entry_due(work, entry, trigger="audit", run=SCHEDULED, head_sha=sha)[
            0
        ]
        is True
    )

    # 3. Green row on current HEAD -> skipped on schedule, due on workflow_dispatch.
    _write_metrics_row(work, run_id="4010", sha=sha, verdict="green")
    due, why = _triggers.entry_due(
        work, entry, trigger="audit", run=SCHEDULED, head_sha=sha
    )
    assert (
        due is False and f"head {sha[:12]} has not moved since run 4010 (green)" in why
    )
    assert (
        _triggers.entry_due(work, entry, trigger="audit", run=DISPATCHED, head_sha=sha)[
            0
        ]
        is True
    )

    # 4. Moving HEAD makes the entry due again.
    (work / "moved.txt").write_text("moved\n", encoding="utf-8")
    _git(work, "add", "moved.txt")
    _git(work, "commit", "-q", "-m", "feat: move head")
    new_sha = git.head_sha(work)
    assert (
        _triggers.entry_due(
            work, entry, trigger="audit", run=SCHEDULED, head_sha=new_sha
        )[0]
        is True
    )


def test_standalone_periodic_tasks_and_cadence_helpers(work: Path) -> None:
    (work / "workshop.toml").write_text(
        '[workspace]\nextensions = []\n\n[forge]\nkind = "gitea"\nowner = "o"\n\n'
        '[[ci.tasks]]\nname = "toolroom-refresh"\ntask = "toolroom.refresh"\n'
        'every = "2w"\naccess = "write"\n\n'
        '[[ci.tasks]]\nname = "e2e"\ntask = "ci.e2e"\n'
        'every = "1d"\nif-changed = true\n',
        encoding="utf-8",
    )
    entries = _triggers.declared(work)
    assert [(e.trigger, e.task, e.every, e.if_changed) for e in entries] == [
        ("toolroom-refresh", "toolroom.refresh", "2w", False),
        ("e2e", "ci.e2e", "", True),
    ]
    trigs = {t.name: t for t in _triggers.emitted_triggers(work)}
    assert (
        "toolroom-refresh" in trigs
        and trigs["toolroom-refresh"].workflow == "toolroom-refresh.yml"
    )
    assert "e2e" in trigs and trigs["e2e"].workflow == "e2e.yml"
    assert trigs["toolroom-refresh"].cron != trigs["e2e"].cron
    # Deterministic period keys and cron staggering.
    now = datetime(2026, 12, 20, 12, 0, tzinfo=UTC)
    assert _triggers.period_key("1d", now) == "2026-12-20"
    assert _triggers.period_key("1w", now).startswith("2026-W")
    assert _triggers.cadence_to_cron("1d", salt="audit") != _triggers.cadence_to_cron(
        "1d", salt="maintenance"
    )


def test_audit_verdict_flow_stamps_audit_verdict_ref_when_green(
    work: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sha = git.head_sha(work)
    run = _ci_context.RunContext(
        "gitea", "5010", "schedule", "refs/heads/main", head_sha=sha
    )
    monkeypatch.setattr(_ci_context, "run_context", lambda: run)
    forge_run = Run(5010, "audit.yml", sha, "schedule", "running", "")

    class _Checks:
        def __init__(self, jobs: tuple[Job, ...]) -> None:
            self._jobs = jobs

        def runs(self, *, head_sha: str = "", event: str = "") -> tuple[Run, ...]:
            return (forge_run,)

        def jobs(self, run_id: int) -> tuple[Job, ...]:
            return self._jobs

    class _Repo:
        def __init__(self, jobs: tuple[Job, ...]) -> None:
            self.checks = _Checks(jobs)

    from livery.footman import Failed

    # Red suite job raises Failed and does NOT stamp refs/workshop/audit-verdict.
    red_repo = cast(
        Repository,
        cast(
            Any, _Repo((Job(1, "suite (ubuntu-latest, 3.14)", "completed", "failure"),))
        ),
    )
    with pytest.raises(Failed, match="failure"):
        _ci_tasks.audit_verdict_flow(red_repo, work)
    assert git.read(state_store(work), _ci_tasks.AUDIT_VERDICT_REF).files is None

    # Green suite stamps refs/workshop/audit-verdict with head sha and run id.
    green_repo = cast(
        Repository,
        cast(
            Any, _Repo((Job(1, "suite (ubuntu-latest, 3.14)", "completed", "success"),))
        ),
    )
    _ci_tasks.audit_verdict_flow(green_repo, work)
    assert git.run(work, "rev-parse", _ci_tasks.AUDIT_VERDICT_REF).strip() == sha


def test_reconcile_ci_guards_overdue_recovery_and_path_diff_dispatch(
    work: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ci.reconcile honors the 3 anti-double-run guards and dispatches missed runs."""
    (work / "workshop.toml").write_text(
        "[workspace]\nextensions = []\n\n"
        '[forge]\nkind = "github"\nowner = "acme"\n\n'
        '[ci]\naudit-every = "1d"\n'
        '[[ci.tasks]]\nname = "weekly-task"\ntask = "doctor"\nevery = "1w"\n',
        encoding="utf-8",
    )
    _git(work, "add", "workshop.toml")
    _git(work, "commit", "-q", "-m", "chore: configure periodic and governed file")
    _git(work, "push", "-q", "origin", "main")
    sha1 = git.head_sha(work)

    # Add a second commit changing workshop.toml so govern.yml watch paths
    # differ from sha1.
    (work / "workshop.toml").write_text(
        (work / "workshop.toml").read_text("utf-8") + "# updated\n", encoding="utf-8"
    )
    _git(work, "add", "workshop.toml")
    _git(work, "commit", "-q", "-m", "chore: touch workshop.toml")
    _git(work, "push", "-q", "origin", "main")
    sha2 = git.head_sha(work)

    now = datetime(2026, 12, 20, 12, 0, tzinfo=UTC)
    old_ts = (now - timedelta(days=10)).isoformat().replace("+00:00", "Z")
    dispatched: list[tuple[str, str]] = []

    class _Checks:
        def __init__(self, runs: tuple[Run, ...]) -> None:
            self._runs = runs

        def runs(
            self,
            *,
            workflow: str = "",
            head_sha: str = "",
            event: str = "",
            limit: int = 20,
        ) -> tuple[Run, ...]:
            del head_sha, event, limit
            if workflow:
                return tuple(r for r in self._runs if r.workflow == workflow)
            return self._runs

        def dispatch(
            self, workflow: str, *, ref: str, inputs: dict[str, str] | None = None
        ) -> None:
            dispatched.append((workflow, ref))

    class _Repo:
        def __init__(self, runs: tuple[Run, ...]) -> None:
            self.checks = _Checks(runs)

    # Guard 1 + 2: audit.yml has an in_progress run -> skipped;
    # weekly-task.yml is overdue (>7d + 6h) with no active run -> dispatched;
    # govern.yml last green was sha1 and workshop.toml changed in sha2 -> dispatched!
    runs = (
        Run(1, "audit.yml", sha2, "schedule", "running", "", created_at=old_ts),
        Run(
            2,
            "weekly-task.yml",
            sha1,
            "schedule",
            "completed",
            "success",
            created_at=old_ts,
        ),
        Run(3, "govern.yml", sha1, "push", "completed", "success", created_at=old_ts),
    )
    repo = cast(Repository, cast(Any, _Repo(runs)))
    lines = _ci_tasks.reconcile_ci(repo, work, now=now)
    assert ("weekly-task.yml", "main") in dispatched
    assert ("govern.yml", "main") in dispatched
    assert all(wf != "audit.yml" for wf, _ in dispatched)
    assert any("overdue" in ln and "weekly-task.yml" in ln for ln in lines)

    # Guard 3: stamping weekly-task for the current period prevents double-dispatch.
    assert (
        _triggers.write_periodic_stamp(
            work,
            workflow="weekly-task.yml",
            trigger="weekly-task",
            period=_triggers.period_key("1w", now),
            sha=sha2,
            run_id="99",
        )
        == ""
    )
    dispatched.clear()
    # Mark govern.yml green at sha2 so path diff is clean.
    runs2 = (
        Run(1, "audit.yml", sha2, "schedule", "running", "", created_at=old_ts),
        Run(
            2,
            "weekly-task.yml",
            sha1,
            "schedule",
            "completed",
            "success",
            created_at=old_ts,
        ),
        Run(4, "govern.yml", sha2, "push", "completed", "success", created_at=old_ts),
    )
    _ci_tasks.reconcile_ci(cast(Repository, cast(Any, _Repo(runs2))), work, now=now)
    assert dispatched == []


def test_last_verdict_sha_reads_tail_only_via_only_filter(
    work: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """if-changed reads only the newest metrics tail when a verdict is recent."""
    files: dict[str, str] = {}
    for idx in range(1, 81):
        is_audit = idx in (5, 80)
        files[_metrics.run_file(str(idx))] = json.dumps(
            {
                "schema": _metrics.SCHEMA,
                "when": f"2026-09-14T{idx // 60:02d}:{idx % 60:02d}:00+00:00",
                "run": str(idx),
                "trigger": "audit" if is_audit else "pull-request",
                "event": "schedule" if is_audit else "pull_request",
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
    assert _triggers.last_verdict_sha(work, trigger="audit", ref="refs/heads/main") == (
        f"{80:040x}",
        "green",
        "80",
    )
    assert read_counts == [50]

    # Excluding row 80 widens to the older batch and still finds row 5.
    read_counts.clear()
    assert _triggers.last_verdict_sha(
        work, trigger="audit", ref="refs/heads/main", exclude_run="80"
    ) == (f"{5:040x}", "green", "5")
    assert read_counts == [50, 30]


def test_audit_suite_spools_read_only_and_audit_verdict_flushes_all(
    work: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Read-only audit/suite legs spool rows locally for audit-verdict flush."""
    from livery.footman import Failed
    from livery.forge import Job, Repository, Run
    from livery.workshop import _ci_tasks, _proved

    sha = git.head_sha(work)
    suite_run = _ci_context.RunContext(
        "github",
        "9901",
        "workflow_dispatch",
        "refs/heads/main",
        head_sha=sha,
        leg="suite-ubuntu-latest-3.14",
        attempt="1",
    )
    assert _proved.leg_key(suite_run) == "test-ubuntu-latest-3-14"

    monkeypatch.setenv("WORKSHOP_TRIGGER", "audit")
    monkeypatch.setattr(_ci_context, "run_context", lambda: suite_run)

    # Read-only suite leg: spools proved items, selection measures, and escapes
    # locally into LEG_SPOOL without pushing to origin.
    rs = _proved.ItemReadSet(files={"packages/demo/tests/test_a.py": "abc123"})
    assert (
        _proved.record_item_observations(
            work,
            "test.pytest",
            (("packages/demo/tests/test_a.py", "red", rs),),
        )
        == ""
    )
    assert (
        _proved.record_selection_measure(
            work,
            run=suite_run,
            selection=_proved.ItemSelection(
                selected=(),
                skipped=("packages/demo/tests/test_a.py",),
                reasons={},
            ),
            durations={"packages/demo/tests/test_a.py": 1.25},
            step="test.pytest",
            trigger="audit",
        )
        == ""
    )
    esc = _proved.Escape(
        unit="test.pytest@packages/demo/tests/test_a.py",
        item="packages/demo/tests/test_a.py",
        package="packages/demo",
        changed_files=("packages/demo/data.txt",),
        proved_sha="1" * 40,
        proved_run="9900",
        audit_sha=sha,
        audit_run="9901",
        leg="suite-ubuntu-latest-3.14",
        contract_digest="cdig",
        item_digest="idig",
        when="2026-12-20T00:00:00+00:00",
    )
    assert _proved.record_escapes(work, (esc,)) == ""

    # Nothing has been pushed to origin yet (suite holds contents: read only).
    store = state_store(work)
    assert _proved.read_escapes(work, store=store)[0] == ()
    assert _proved.read_measures(work, store=store)[0] == ()

    # Red-leg spool copies all 3 spooled files into RUN_LEGS/suite-ubuntu-latest-3-14.
    _triggers._spool_red_leg_proved(work, "suite-ubuntu-latest-3.14")
    leg_dir = work / _metrics.RUN_LEGS / "suite-ubuntu-latest-3-14"
    assert (leg_dir / _proved.PROVED_SHARDED_FILE).is_file()
    assert (leg_dir / _proved.MEASURES_SPOOL_FILE).is_file()
    assert (leg_dir / _proved.ESCAPES_SPOOL_FILE).is_file()

    forge_run = Run(
        9901,
        "audit.yml",
        sha,
        "workflow_dispatch",
        "completed",
        "failure",
    )

    class _Checks:
        def runs(self, *, head_sha: str = "", event: str = "") -> tuple[Run, ...]:
            return (forge_run,)

        def jobs(self, run_id: int) -> tuple[Job, ...]:
            return (Job(1, "suite (ubuntu-latest, 3.14)", "completed", "failure"),)

    class _Repo:
        checks = _Checks()

    # Even on a red audit run, audit-verdict flushes escapes, proved items, and
    # measures before failing (and does NOT stamp audit-verdict).
    with pytest.raises(Failed, match="the audit run is red"):
        _ci_tasks.audit_verdict_flow(cast(Repository, cast(Any, _Repo())), work)

    assert git.read(store, _ci_tasks.AUDIT_VERDICT_REF).files is None
    escapes, esc_why = _proved.read_escapes(work, store=store)
    assert esc_why == "" and len(escapes) == 1
    assert escapes[0].item == "packages/demo/tests/test_a.py"
    measures, meas_why = _proved.read_measures(work, store=store)
    assert meas_why == "" and len(measures) == 1
    proved_rows = _proved.FAMILY.series("main", "test-ubuntu-latest-3-14").rows(store)
    assert not proved_rows.failed and len(proved_rows.rows) == 1
