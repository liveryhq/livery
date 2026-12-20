"""CI as triggers: refusals first, then the schedule and the runner."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from livery.footman import Failed
from livery.workshop import _triggers

# The coverage leg and the union are the coverage extension's, added as
# the mount adds them for a workspace that lists coverage.
from workshop_coverage_declared import coverage_jobs  # noqa: F401

# The site's jobs are the docs extension's, added as the mount adds them.
from workshop_docs_declared import docs_jobs  # noqa: F401
from workshop_installed import skip_unless_installed

# The wheels job is nanobind's, added as the mount adds it.
from workshop_nanobind_declared import nanobind_jobs  # noqa: F401
from workshop_seeds import Seeds, _seed_home, pushed, seed_copier  # noqa: F401

_FAILURES = (BaseException,)


def _root(tmp_path: Path, schedule: str = "") -> Path:
    (tmp_path / "workshop.toml").write_text(
        '[workspace]\nextensions = []\n\n[forge]\nkind = "gitea"\n'
        'owner = "owner"\n' + schedule
    )
    return tmp_path


@pytest.fixture(autouse=True)
def _outside_ci(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (
        "GITHUB_ACTIONS",
        "GITEA_ACTIONS",
        "GITLAB_CI",
        "GITHUB_EVENT_NAME",
        "GITHUB_EVENT_PATH",
        "GITHUB_SHA",
        "GITHUB_RUN_ID",
        "GITHUB_REF",
        "GITHUB_JOB",
    ):
        monkeypatch.delenv(name, raising=False)


# --- refusals -----------------------------------------------------------------


def test_an_unknown_trigger_names_the_five(tmp_path: Path) -> None:
    with pytest.raises(
        _FAILURES,
        match=(
            "'stage' is not a trigger; the triggers are pull-request, merge, audit,"
            " maintenance, release"
        ),
    ):
        _triggers.jobs_of(_root(tmp_path), "stage")


def test_a_declaration_a_shell_cannot_render_from_refuses_at_load() -> None:
    from livery.workshop._triggers import Job, Trigger, verify_triggers

    gate = Trigger("gate", "ci.yml", ("pull_request",), jobs=(Job("check"),))

    def refusal(*triggers: Trigger) -> str:
        with pytest.raises(_FAILURES) as caught:
            verify_triggers(triggers)
        return str(caught.value)

    assert "the gate trigger is declared twice" in refusal(gate, gate)
    assert "runs on 'weekly', which is not an event" in refusal(
        Trigger("clock", "clock.yml", ("weekly",))
    )
    assert "inherits 'gate', which is not a declared trigger" in refusal(
        Trigger("merge", "ci.yml", ("push",), inherits="gate")
    )
    # Two triggers on one file whose events overlap: a run would belong
    # to both, and neither reader could tell.
    assert "share ci.yml and both run on pull_request" in refusal(
        gate, Trigger("twin", "ci.yml", ("pull_request", "push"))
    )
    assert "declares the job 'check' twice" in refusal(
        Trigger("gate", "ci.yml", ("pull_request",), jobs=(Job("check"), Job("check")))
    )
    # An inherited job counts as declared twice too.
    assert "declares the job 'check' twice" in refusal(
        gate,
        Trigger("merge", "ci.yml", ("push",), inherits="gate", jobs=(Job("check"),)),
    )
    assert (
        "needs 'lint', which the trigger does not have; its jobs are check"
        in refusal(
            Trigger(
                "gate",
                "ci.yml",
                ("pull_request",),
                jobs=(Job("check", needs=("lint",)),),
            )
        )
    )
    assert "collects 'wheels', which no job of the trigger publishes" in refusal(
        Trigger(
            "release",
            "release.yml",
            ("workflow_dispatch",),
            jobs=(Job("publish", collects="wheels"),),
        )
    )
    # A job starts once the jobs it needs end: a collect from a job it
    # does not wait for may find nothing uploaded yet.
    assert refusal(
        Trigger(
            "release",
            "release.yml",
            ("workflow_dispatch",),
            jobs=(Job("wheels", publishes="wheels"), Job("publish", collects="wheels")),
        )
    ) == (
        "the release trigger's publish job collects 'wheels' and waits for no job"
        " that publishes it (wheels); a job collects only from the jobs it needs"
    )
    # A join waits for what the job it joins waits for: this gate job
    # waits for the check alone, so a join collecting the site the docs
    # job publishes refuses.
    site_gate = Trigger(
        "gate",
        "ci.yml",
        ("pull_request",),
        jobs=(Job("check"), Job("docs"), Job("gate", needs=("check",))),
    )
    site_merge = Trigger(
        "merge",
        "ci.yml",
        ("push",),
        inherits="gate",
        jobs=(
            Job("docs", joins=True, publishes="site", paths=("site",)),
            Job("gate", joins=True, collects="site"),
        ),
    )
    assert refusal(site_gate, site_merge) == (
        "the merge trigger's gate job collects 'site' and waits for no job that"
        " publishes it (docs); a job collects only from the jobs it needs"
    )
    # A need on an inherited job, and an artifact an inherited job
    # publishes, are both satisfied, as is a join collecting what a job
    # the joined job waits for publishes.
    verify_triggers(
        (
            Trigger(
                "gate",
                "ci.yml",
                ("pull_request",),
                jobs=(Job("check", publishes="trace"),),
            ),
            Trigger(
                "merge",
                "ci.yml",
                ("push",),
                inherits="gate",
                jobs=(Job("deploy", needs=("check",), collects="trace"),),
            ),
        )
    )
    verify_triggers(
        (
            Trigger(
                "gate",
                "ci.yml",
                ("pull_request",),
                jobs=(Job("check"), Job("docs"), Job("gate", needs=("check", "docs"))),
            ),
            site_merge,
        )
    )


def test_each_trigger_names_its_workflow_and_events() -> None:
    from livery.workshop._triggers import DISPATCHABLE, EVENTS, TRIGGERS, workflow_of

    skip_unless_installed("docs")

    with pytest.raises(_FAILURES) as caught:
        workflow_of("weekly")
    assert "not a trigger" in str(caught.value)
    assert workflow_of("pull-request") == "ci.yml"
    assert workflow_of("merge") == "govern.yml"
    assert workflow_of("audit") == "audit.yml"
    assert workflow_of("maintenance") == "maintenance.yml"
    assert workflow_of("release") == "release.yml"
    assert set(EVENTS) == set(TRIGGERS)
    assert EVENTS["pull-request"] == ("pull_request", "workflow_dispatch")
    assert EVENTS["merge"] == ("push",)
    assert EVENTS["audit"] == ("schedule", "workflow_dispatch")
    assert EVENTS["maintenance"] == ("schedule", "workflow_dispatch")
    # A dispatch entry and no inputs: the release takes inputs, so
    # it dispatches through its own verb.
    assert DISPATCHABLE == ("pull-request", "audit", "maintenance")
    from livery.workshop._triggers import INHERITS, TRIGGER_BY_NAME

    assert INHERITS == {"merge": "pull-request"}
    # The base declares static, test, and gate; the docs job is the
    # docs extension's, in place once its declaration registers.
    assert [job.name for job in TRIGGER_BY_NAME["pull-request"].jobs] == [
        "static",
        "test",
        "gate",
    ]
    from livery.workshop._triggers import trigger_by_name

    assert [job.name for job in trigger_by_name(None)["pull-request"].jobs] == [
        "static",
        "test",
        "docs",
        "gate",
    ]
    assert TRIGGER_BY_NAME["release"].ref_input == "ref"
    assert [i.name for i in TRIGGER_BY_NAME["release"].inputs] == ["ref", "workshop"]


def test_an_unknown_job_names_the_triggers_jobs(tmp_path: Path) -> None:
    skip_unless_installed("docs")
    with pytest.raises(
        _FAILURES,
        match=(
            "the pull-request trigger has no job 'deploy';"
            " its jobs are static, test, docs, gate"
        ),
    ):
        _triggers.entries_for(_root(tmp_path), "pull-request", "deploy")


def test_a_schedule_entry_with_an_unknown_trigger_refuses_at_load(
    tmp_path: Path,
) -> None:
    root = _root(tmp_path, '\n[[ci.tasks]]\ntrigger = "stage"\ntask = "x"\n')
    with pytest.raises(_FAILURES, match=r"entry 1: trigger 'stage' is not a trigger"):
        _triggers.declared(root)


def test_a_schedule_entry_without_a_task_refuses_at_load(tmp_path: Path) -> None:
    root = _root(tmp_path, '\n[[ci.tasks]]\ntrigger = "maintenance"\n')
    with pytest.raises(_FAILURES, match=r"entry 1 \(maintenance\): names no task"):
        _triggers.declared(root)


def test_a_schedule_entry_with_junk_args_refuses_at_load(tmp_path: Path) -> None:
    root = _root(
        tmp_path, '\n[[ci.tasks]]\ntrigger = "maintenance"\ntask = "x"\nargs = [1]\n'
    )
    with pytest.raises(_FAILURES, match=r"ci\.tasks\[\]\.args is a list"):
        _triggers.declared(root)


def test_a_schedule_entry_with_an_unknown_cadence_refuses_at_load(
    tmp_path: Path,
) -> None:
    root = _root(
        tmp_path,
        '\n[[ci.tasks]]\ntrigger = "maintenance"\ntask = "x"\nevery = "2d"\n',
    )
    with pytest.raises(_FAILURES, match=r"ci\.tasks\[\]\.every is '2d'"):
        _triggers.declared(root)


def test_a_cadence_is_due_on_its_monday_and_names_the_next_one() -> None:
    from datetime import date

    # No cadence: every run.
    assert _triggers.due("", date(2026, 9, 16)) == (True, date(2026, 9, 16))
    # Weekly: Monday runs, Wednesday waits for the next Monday.
    assert _triggers.due("1w", date(2026, 9, 14)) == (True, date(2026, 9, 14))
    assert _triggers.due("1w", date(2026, 9, 16)) == (False, date(2026, 9, 21))
    # Two-weekly: the Monday of an even ISO week. 2026-09-14 is week
    # 38, 2026-09-21 week 39, 2026-09-28 week 40.
    assert _triggers.due("2w", date(2026, 9, 14)) == (True, date(2026, 9, 14))
    assert _triggers.due("2w", date(2026, 9, 21)) == (False, date(2026, 9, 28))
    assert _triggers.due("2w", date(2026, 9, 16)) == (False, date(2026, 9, 28))
    assert _triggers.due("2w", date(2026, 9, 23)) == (False, date(2026, 9, 28))


def test_an_entry_off_its_day_is_skipped_and_says_when(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from datetime import date

    root = _root(
        tmp_path,
        '\n[[ci.tasks]]\ntrigger = "maintenance"\ntask = "toolroom.refresh"\n'
        'args = ["--submit"]\nevery = "2w"\n',
    )
    seen: list[list[str]] = []

    def green(argv: list[str], env: dict[str, str]) -> int:
        seen.append(argv)
        return 0

    monkeypatch.setattr(_triggers, "today", lambda: date(2026, 9, 16))
    _triggers.run_trigger(root, "maintenance", "maintenance", spawn=green)
    out = capsys.readouterr().out
    assert (
        "toolroom.refresh (workshop.toml) runs every 2w; next on 2026-09-28, skipped"
        in out
    )
    assert [argv[2] for argv in seen] == [
        "doctor",
        "janitor",
        "ci.reconcile",
        "ci.metrics.record",
    ]
    monkeypatch.setattr(_triggers, "today", lambda: date(2026, 9, 28))
    seen.clear()
    _triggers.run_trigger(root, "maintenance", "maintenance", spawn=green)
    assert [argv[2] for argv in seen] == [
        "doctor",
        "janitor",
        "ci.reconcile",
        "toolroom.refresh",
        "ci.metrics.record",
    ]
    assert seen[3][-1] == "--submit"


def test_the_pull_request_runners_refuse_a_stranger_and_an_empty_list() -> None:
    with pytest.raises(
        Failed,
        match=(
            r"pull-request-runners names c, which \[ci\] runners does not list"
            r" \(a, b\)"
        ),
    ):
        _triggers.pull_request_runners(
            {"runners": ["a", "b"], "pull-request-runners": ["c"]}
        )
    with pytest.raises(Failed, match=r"pull-request-runners is empty"):
        _triggers.pull_request_runners(
            {"runners": ["a", "b"], "pull-request-runners": []}
        )


def test_the_pull_request_runners_are_the_first_runner_while_the_key_is_absent() -> (
    None
):
    # The first of [ci] runners, ubuntu-latest without that key; the
    # declared list as declared.
    assert _triggers.pull_request_runners({"runners": ["a", "b"]}) == ["a"]
    assert _triggers.pull_request_runners({}) == ["ubuntu-latest"]
    assert _triggers.pull_request_runners(
        {"runners": ["a", "b"], "pull-request-runners": ["a", "b"]}
    ) == ["a", "b"]


def test_a_pull_requests_legs_follow_its_runners_and_the_first_runner_otherwise(
    tmp_path: Path,
) -> None:
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "scratch"\nrequires-python = ">=3.14"\n'
    )
    root = _root(tmp_path, '\n[ci]\nrunners = ["a", "b"]\n')
    assert _triggers.check_legs(root) == ["test-a-3.14", "test-b-3.14"]
    assert _triggers.pull_request_legs(root) == ["test-a-3.14"]
    (tmp_path / "workshop.toml").write_text(
        (tmp_path / "workshop.toml").read_text() + 'pull-request-runners = ["b"]\n'
    )
    assert _triggers.check_legs(root) == ["test-a-3.14", "test-b-3.14"]
    assert _triggers.pull_request_legs(root) == ["test-b-3.14"]


def test_a_shard_outside_the_form_refuses_naming_the_text(tmp_path: Path) -> None:
    root = _root(tmp_path)

    def never(argv: list[str], env: dict[str, str]) -> int:
        raise AssertionError(argv)

    # Judged before anything runs: no entry is spawned on a shard that is
    # not one.
    with pytest.raises(Failed, match="'0of2' is not a shard: the index counts from 1"):
        _triggers.run_trigger(
            root,
            "pull-request",
            "check",
            os_label="a",
            python="3.14",
            shard="0of2",
            spawn=never,
        )
    with pytest.raises(Failed, match="'3of2' is not a shard: the index is at most"):
        _triggers.run_trigger(
            root,
            "pull-request",
            "check",
            os_label="a",
            python="3.14",
            shard="3of2",
            spawn=never,
        )
    with pytest.raises(
        Failed, match="'two' is not a shard; a shard is spelled <i>of<n>"
    ):
        _triggers.run_trigger(
            root,
            "pull-request",
            "check",
            os_label="a",
            python="3.14",
            shard="two",
            spawn=never,
        )


def test_an_entry_that_runs_once_runs_on_the_first_leg_alone(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "scratch"\nrequires-python = ">=3.11"\n'
    )
    root = _root(
        tmp_path,
        '\n[[ci.tasks]]\ntrigger = "audit"\njob = "suite"\ntask = "ci.e2e"\n'
        'args = ["--scenario=release", "--from-main"]\nonce = true\n',
    )
    seen: list[list[str]] = []

    def green(argv: list[str], env: dict[str, str]) -> int:
        seen.append(argv)
        return 0

    from livery.workshop._pythons import gate_pythons

    first_gate = gate_pythons(root)[0]
    other = next(v for v in _triggers_pythons(root) if v != first_gate)
    _triggers.run_trigger(
        root,
        "audit",
        "suite",
        os_label="ubuntu-latest",
        python=other,
        spawn=green,
    )
    out = capsys.readouterr().out
    assert (
        f"ci.e2e (workshop.toml) runs once, on the first leg"
        f" (ubuntu-latest, {first_gate}); skipped" in out
    )
    assert [argv[2] for argv in seen] == ["check", "ci.leg"]
    seen.clear()
    _triggers.run_trigger(
        root,
        "audit",
        "suite",
        os_label="ubuntu-latest",
        python=first_gate,
        spawn=green,
    )
    assert [argv[-3:] for argv in seen][-2] == [
        "ci.e2e",
        "--scenario=release",
        "--from-main",
    ]
    # Without a leg to name, the entry runs: a job with no matrix has one leg.
    assert _triggers.first_leg(root, "maintenance", "maintenance") == ("", "")


def _triggers_pythons(root: Path) -> list[str]:
    from livery.workshop._pythons import python_matrix

    versions = python_matrix(root)
    assert len(versions) > 1, versions
    return versions


def test_an_entry_that_runs_once_runs_on_the_first_shard_alone(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from livery.workshop._pythons import gate_pythons

    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "scratch"\nrequires-python = ">=3.11"\n'
    )
    root = _root(
        tmp_path,
        '\n[[ci.tasks]]\ntrigger = "audit"\njob = "suite"\ntask = "ci.e2e"\n'
        'args = ["--shard={shard}"]\nonce = true\n',
    )
    seen: list[list[str]] = []
    legs: list[str] = []

    def green(argv: list[str], env: dict[str, str]) -> int:
        seen.append(argv)
        legs.append(env.get("WORKSHOP_LEG", "<unset>"))
        return 0

    first_gate = gate_pythons(root)[0]
    other = next(v for v in _triggers_pythons(root) if v != first_gate)
    # The first leg, but not its first shard: the line names the shard.
    _triggers.run_trigger(
        root,
        "audit",
        "suite",
        os_label="ubuntu-latest",
        python=first_gate,
        shard="2of2",
        spawn=green,
    )
    out = capsys.readouterr().out
    assert "ci.e2e (workshop.toml) runs once, on the first shard (1of2); skipped" in out
    assert "on the first leg" not in out
    assert [argv[2] for argv in seen] == ["check", "ci.leg"]
    assert legs == [f"suite-ubuntu-latest-{first_gate}-2of2"] * len(seen)
    # The first shard of the first leg runs it, and ``{shard}`` in its
    # arguments is the shard's spelling; the leg record follows it.
    seen.clear()
    _triggers.run_trigger(
        root,
        "audit",
        "suite",
        os_label="ubuntu-latest",
        python=first_gate,
        shard="1of2",
        spawn=green,
    )
    assert seen[-2][-2:] == ["ci.e2e", "--shard=1of2"]
    # A leg that is not the first is skipped for the leg, whatever its
    # shard; one shard of one spells ``1of1``.
    seen.clear()
    _triggers.run_trigger(
        root,
        "audit",
        "suite",
        os_label="ubuntu-latest",
        python=other,
        shard="1of2",
        spawn=green,
    )
    out = capsys.readouterr().out
    assert f"runs once, on the first leg (ubuntu-latest, {first_gate}); skipped" in out
    assert "first shard" not in out
    seen.clear()
    _triggers.run_trigger(
        root,
        "audit",
        "suite",
        os_label="ubuntu-latest",
        python=first_gate,
        spawn=green,
    )
    assert seen[-2][-2:] == ["ci.e2e", "--shard=1of1"]


def test_the_nightly_carries_the_forge_token_where_the_repository_has_one(
    tmp_path: Path,
) -> None:
    # Maintenance carries FORGE_TOKEN (falling back to github.token) so
    # housekeeping and self-healing reconciliation can dispatch workflows.
    files = _rendered(tmp_path, "github")
    maintenance = next(
        body
        for path, body in files.items()
        if path.endswith("/workflows/maintenance.yml")
    )
    assert "FORGE_TOKEN: ${{ secrets.FORGE_TOKEN || github.token }}" in maintenance


def _rendered(tmp_path: Path, kind: str) -> dict[str, str]:
    from livery.workshop._ci_generate import generate

    root = tmp_path / kind
    root.mkdir()
    (root / "workshop.toml").write_text(
        "[workspace]\nextensions = []\n\n[forge]\n"
        f'kind = "{kind}"\nowner = "owner"\n\n[ci]\nrunners = ["ubuntu-latest"]\n'
        "affected-legs = true\n"
    )
    (root / "pyproject.toml").write_text(
        '[project]\nname = "scratch"\nrequires-python = ">=3.11"\n'
    )
    return generate(root)


def test_the_gate_carries_a_dispatch_entry_and_spells_one_call_on_every_event(
    tmp_path: Path,
) -> None:
    # A dispatched run pays the full gate because the check verb reads
    # the event, so the shell never spells --full: one rendered call
    # serves a pull request, a push and a dispatch alike.
    for kind in ("github", "gitea"):
        gate = _rendered(tmp_path, kind)[f".{kind}/workflows/ci.yml"]
        triggers = gate.split("jobs:", 1)[0]
        assert "  pull_request:\n" in triggers
        assert "  workflow_dispatch:\n" in triggers
        assert "--full" not in gate
        assert gate.count("ci.run --trigger=pull-request --job=test") == 1
    # GitLab names a dispatched pipeline via spec inputs ($[[ inputs.workflow ]]).
    pipeline = _rendered(tmp_path, "gitlab")[".gitlab-ci.yml"]
    assert "workflow:" in pipeline
    assert "inputs.workflow" in pipeline
    assert "--full" not in pipeline


def test_a_red_entry_fails_the_job_and_stops(tmp_path: Path) -> None:
    root = _root(tmp_path)
    seen: list[list[str]] = []

    def red(argv: list[str], env: dict[str, str]) -> int:
        seen.append(argv)
        return 3

    with pytest.raises(_FAILURES, match="pull-request/test: check exited 3"):
        _triggers.run_trigger(
            root, "pull-request", "test", os_label="linux", python="3.14", spawn=red
        )
    # The first entry failed, so the leg's row was never attempted.
    assert len(seen) == 1


_TWO_MAINTENANCE = (
    '\n[[ci.tasks]]\ntrigger = "maintenance"\ntask = "acme.first"\n'
    '\n[[ci.tasks]]\ntrigger = "maintenance"\ntask = "acme.second"\n'
)


def _task_of(argv: list[str]) -> str:
    return next(word for word in argv[1:] if not word.startswith("--"))


def test_a_dispatch_s_only_naming_a_task_the_trigger_does_not_run_refuses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _root(tmp_path, _TWO_MAINTENANCE)
    monkeypatch.setenv("only", "acme.second, acme.bogus")
    ran: list[str] = []

    def spawn(argv: list[str], env: dict[str, str]) -> int:
        ran.append(_task_of(argv))
        return 0

    with pytest.raises(
        _FAILURES, match=r"--only names acme\.bogus, which it does not run"
    ):
        _triggers.run_trigger(root, "maintenance", "maintenance", spawn=spawn)
    assert ran == []


def test_a_dispatch_s_only_runs_the_tasks_it_names_and_says_what_it_skipped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # A rehearsal names the loop alone: the builtin entries and every
    # other maintenance task are skipped, each said.
    root = _root(tmp_path, _TWO_MAINTENANCE)
    monkeypatch.setenv("only", "acme.second")
    ran: list[str] = []

    def spawn(argv: list[str], env: dict[str, str]) -> int:
        ran.append(_task_of(argv))
        return 0

    _triggers.run_trigger(root, "maintenance", "maintenance", spawn=spawn)
    assert ran == ["acme.second"]
    out = capsys.readouterr().out
    for skipped in ("doctor (builtin)", "acme.first (workshop.toml)"):
        assert (
            f"maintenance/maintenance: {skipped} is not among the tasks this dispatch"
            " asked for; skipped" in out
        )
    names = {
        item.name for item in _triggers.trigger_by_name(root)["maintenance"].inputs
    }
    assert _triggers.ONLY in names


@pytest.mark.usefixtures("coverage_jobs")
def test_a_red_union_stops_the_gate_job_before_the_stamp(tmp_path: Path) -> None:
    root = _root(tmp_path)
    seen: list[str] = []

    def spawn(argv: list[str], env: dict[str, str]) -> int:
        task = _task_of(argv)
        seen.append(task)
        return 3 if task == "coverage.union" else 0

    with pytest.raises(_FAILURES, match=r"pull-request/gate: coverage\.union exited 3"):
        _triggers.run_trigger(root, "pull-request", "gate", spawn=spawn)
    # The union judges the floors, so a red union ends the job before
    # the verdict and the stamp, while still collecting a red metrics row.
    tasks = [
        entry.task for entry in _triggers.entries_for(root, "pull-request", "gate")
    ]
    union = tasks.index("coverage.union")
    assert {"ci.metrics.collect", "ci.verdict"} <= set(tasks[union + 1 :])
    assert seen == [*tasks[: union + 1], _triggers.COLLECT]


def test_a_red_judge_stops_the_gate_job_before_the_stamp(tmp_path: Path) -> None:
    from livery.workshop._declaration import Additions
    from livery.workshop._extensions import register_declared
    from workshop_docs_declared import jobs_restored

    root = _root(tmp_path)
    judge = _triggers.Job("gate", joins=True)
    entry = _triggers.Entry("pull-request", "gate", "acme.judge", judges=True)
    seen: list[str] = []

    def spawn(argv: list[str], env: dict[str, str]) -> int:
        task = _task_of(argv)
        seen.append(task)
        return 3 if task == "acme.judge" else 0

    with jobs_restored():
        register_declared(
            "acme",
            Additions(
                (), (_triggers.JobContribution("pull-request", judge, (entry,)),)
            ),
        )
        tasks = [
            entry.task for entry in _triggers.entries_for(root, "pull-request", "gate")
        ]
        with pytest.raises(_FAILURES, match=r"pull-request/gate: acme\.judge exited 3"):
            _triggers.run_trigger(root, "pull-request", "gate", spawn=spawn)
    # A judge runs before the collect, so a red one ends the job before
    # the verdict and the stamp, while still collecting a red metrics row.
    at = tasks.index("acme.judge")
    assert tasks[at + 1] == _triggers.COLLECT
    assert {"ci.verdict"} <= set(tasks[at + 1 :])
    assert seen == [*tasks[: at + 1], _triggers.COLLECT]


def test_a_workspace_without_coverage_runs_no_coverage_leg(
    seeds: Seeds, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The ruff extension is a distribution of its own: a run of this
    # wheel alone has none, and the test skips.
    pytest.importorskip("livery.extensions.ruff")
    from livery import git
    from livery.workshop._ci_context import LEG_VARIABLE, state_store
    from livery.workshop._ci_tasks import leg_flow
    from livery.workshop._extensions import declaration, register_jobs
    from livery.workshop._metrics import ROW_FILE, RUN_LEGS
    from livery.workshop._scope import FULL, write_marker
    from workshop_docs_declared import jobs_restored

    root = seeds("pushed", pushed) / "work"
    (root / "workshop.toml").write_text(
        '[workspace]\nextensions = ["ruff"]\n\n[forge]\nkind = "gitea"\n'
        'owner = "owner"\n'
    )
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("GITEA_ACTIONS", "true")
    monkeypatch.setenv("GITHUB_RUN_ID", "7")
    monkeypatch.setattr(_triggers, "_tracing", lambda root: False)
    spawned: list[str] = []

    def spawn(argv: list[str], env: dict[str, str]) -> int:
        task = _task_of(argv)
        spawned.append(task)
        if task == "check":
            # The gate's own trace and its scope, as a profiled gate leaves them.
            event = {"ph": "X", "cat": "task", "name": "check", "pid": 1, "tid": 1}
            (root / _triggers.TRACE).write_text(
                json.dumps({"traceEvents": [{**event, "ts": 0, "dur": 9000}]})
            )
            write_marker(root, FULL, leg=env[LEG_VARIABLE])
        if task == "ci.leg":
            monkeypatch.setenv(LEG_VARIABLE, env[LEG_VARIABLE])
            job = argv[-1].removeprefix("--job=")
            leg_flow(root, job=job, trace=Path(_triggers.TRACE))
        return 0

    with jobs_restored():
        # The mount registers the jobs of what the workspace lists: ruff alone.
        _triggers.restore(_triggers.snapshot(initial=True))
        found = declaration("ruff")
        assert found is not None
        register_jobs("ruff", found.additions.jobs)
        for trigger in _triggers.trigger_by_name(root):
            for job in _triggers.jobs_of(root, trigger):
                tasks = [e.task for e in _triggers.entries_for(root, trigger, job)]
                assert not [task for task in tasks if task.startswith("coverage.")]
        _triggers.run_trigger(
            root,
            "pull-request",
            "test",
            os_label="ubuntu-latest",
            python="3.14",
            spawn=spawn,
        )
        assert spawned == ["check", "ci.leg"]
        # The leg's artifact bundle carries its row alone; zero RUNS refs pushed.
        leg_dir = root / RUN_LEGS / git.slug("test-ubuntu-latest-3.14")
        assert {p.name for p in leg_dir.glob("*.json")} == {ROW_FILE}
        assert git.list_refs(state_store(root), git.RUN_PREFIX) == {}
        # The gate job runs no union, and every entry green is a green job.
        spawned.clear()
        _triggers.run_trigger(root, "pull-request", "gate", spawn=spawn)
    assert spawned and not [task for task in spawned if task.startswith("coverage.")]


def test_a_red_scheduled_entry_leaves_the_ones_after_it_running(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # Two periodic entries stand on their own: the first's red must not
    # hide the second's verdict, and the job names every red one.
    root = _root(
        tmp_path,
        '\n[[ci.tasks]]\ntrigger = "maintenance"\ntask = "acme.first"\n'
        '\n[[ci.tasks]]\ntrigger = "maintenance"\ntask = "acme.second"\n',
    )
    seen: list[str] = []

    def spawn(argv: list[str], env: dict[str, str]) -> int:
        task = next(word for word in argv[1:] if not word.startswith("--"))
        seen.append(task)
        return 3 if task == "acme.first" else 0

    with pytest.raises(
        _FAILURES, match=r"maintenance/maintenance: acme\.first exited 3"
    ):
        _triggers.run_trigger(root, "maintenance", "maintenance", spawn=spawn)
    # The job's own record runs after the scheduled entries, red or not.
    assert seen[-3:] == ["acme.first", "acme.second", "ci.metrics.record"]
    assert (
        "maintenance/maintenance: acme.first exited 3; the scheduled entries after it"
        " still run" in capsys.readouterr().out
    )


# --- the schedule -------------------------------------------------------------


def test_the_builtin_jobs_of_each_trigger(tmp_path: Path) -> None:
    skip_unless_installed("docs")
    root = _root(tmp_path)
    assert _triggers.jobs_of(root, "pull-request") == ("static", "test", "docs", "gate")
    # The merge trigger inherits the pull-request's jobs and adds govern.
    assert _triggers.jobs_of(root, "merge") == (
        "static",
        "test",
        "docs",
        "gate",
        "govern",
    )
    # The audit trigger runs the read-only suite and audit-verdict.
    assert _triggers.jobs_of(root, "audit") == ("suite", "audit-verdict")
    assert _triggers.entries_for(root, "audit", "suite") == (
        _triggers.Entry("audit", "suite", "check", ("--full",), sharded=True),
        _triggers.Entry("audit", "suite", "ci.leg", ("--job={display}",), last=True),
    )
    assert _triggers.entries_for(root, "audit", "audit-verdict") == (
        _triggers.Entry("audit", "audit-verdict", "ci.audit.verdict"),
    )
    # The maintenance trigger runs doctor --fix, janitor, and ci.reconcile,
    # then records its row.
    assert _triggers.jobs_of(root, "maintenance") == ("maintenance",)
    assert _triggers.entries_for(root, "maintenance", "maintenance") == (
        _triggers.Entry("maintenance", "maintenance", "doctor", ("--fix",)),
        _triggers.Entry("maintenance", "maintenance", "janitor"),
        _triggers.Entry("maintenance", "maintenance", "ci.reconcile"),
        _triggers.Entry(
            "maintenance",
            "maintenance",
            "ci.metrics.record",
            ("--trigger=maintenance", "--job={display}"),
            last=True,
        ),
    )
    # The release's jobs are declared (unprivileged build followed by
    # isolated publish); a trigger's own name is a job of it too, green
    # and empty until the contract attaches a task. A workspace whose
    # packages hold no nanobind has no wheels job.
    assert _triggers.jobs_of(root, "release") == ("build", "publish", "receipts")
    assert [e.task for e in _triggers.entries_for(root, "release", "build")] == [
        "ci.metrics.record",
    ]
    assert _triggers.entries_for(root, "release", "publish") == ()
    assert _triggers.entries_for(root, "release", "release") == ()


@pytest.mark.usefixtures("nanobind_jobs")
def test_a_nanobind_roots_release_builds_its_wheels_then_publishes(
    tmp_path: Path,
) -> None:
    root = _root(tmp_path)
    member = root / "packages" / "native"
    (member / "src").mkdir(parents=True)
    (member / "workshop.toml").write_text(
        'name = "acme-native"\nextensions = ["nanobind"]\n\n'
        "[nanobind]\n"
        'wheel-platforms = ["ubuntu-latest"]\n'
    )
    (member / "pyproject.toml").write_text('[project]\nname = "acme-native"\n')
    assert _triggers.jobs_of(root, "release") == (
        "build",
        "wheels",
        "publish",
        "receipts",
    )
    # The wheels job builds this platform's wheels with nanobind's verb,
    # at the release squash its checkout is, then records its row.
    assert _triggers.entries_for(root, "release", "wheels") == (
        _triggers.Entry("release", "wheels", "nanobind.wheels", source="nanobind"),
        _triggers.Entry(
            "release",
            "wheels",
            "ci.metrics.record",
            ("--trigger=release", "--job={display}"),
            last=True,
        ),
    )
    # The publish job waits for build and the wheels job and collects their artifacts.
    publish = next(
        job
        for job in _triggers.trigger_by_name(root)["release"].jobs
        if job.name == "publish" and not job.joins
    )
    assert publish.needs == ("build", "wheels")


def test_a_declared_entry_joins_its_trigger(tmp_path: Path) -> None:
    skip_unless_installed("docs")
    root = _root(
        tmp_path,
        '\n[[ci.tasks]]\ntrigger = "maintenance"\ntask = "release.verify"\n'
        'args = ["--all"]\n'
        '\n[[ci.tasks]]\ntrigger = "pull-request"\njob = "docs"\ntask = "docs.links"\n',
    )
    assert _triggers.jobs_of(root, "maintenance") == ("maintenance",)
    # A job an entry names that no declaration has lists after the
    # declared ones.
    assert _triggers.jobs_of(root, "pull-request") == ("static", "test", "docs", "gate")
    entries = _triggers.entries_for(root, "maintenance", "maintenance")
    assert [e.task for e in entries] == [
        "doctor",
        "janitor",
        "ci.reconcile",
        "release.verify",
        "ci.metrics.record",
    ]
    assert entries[-2] == _triggers.Entry(
        "maintenance",
        "maintenance",
        "release.verify",
        ("--all",),
        source="workshop.toml",
    )
    docs = _triggers.entries_for(root, "pull-request", "docs")
    assert [e.task for e in docs] == ["docs.build", "docs.links"]
    assert docs[-1].source == "workshop.toml"


@pytest.mark.usefixtures("coverage_jobs")
def test_the_runner_spawns_each_entry_with_the_legs_facts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import livery.footman as footman

    skip_unless_installed("docs")

    monkeypatch.setattr(footman, "prog", lambda: "hse")
    root = _root(tmp_path)
    seen: list[list[str]] = []

    legs: list[str] = []
    seen_triggers: list[str] = []

    def green(argv: list[str], env: dict[str, str]) -> int:
        seen.append(argv)
        legs.append(env.get("WORKSHOP_LEG", "<unset>"))
        seen_triggers.append(env.get("WORKSHOP_TRIGGER", "<unset>"))
        return 0

    _triggers.run_trigger(
        root,
        "pull-request",
        "test",
        os_label="ubuntu-latest",
        python="3.14",
        spawn=green,
    )
    # Every child's environment names the leg, the key of its stamps,
    # and the trigger, which selects the tests.
    assert legs == ["test-ubuntu-latest-3.14"] * len(seen)
    assert seen_triggers == ["pull-request"] * len(seen)
    # Every entry under a trace of its own, named after the task it ran.
    assert seen == [
        ["hse", "--profile=fm-profile-check.json", "check", "--role=test"],
        ["hse", "--profile=fm-profile-coverage-leg.json", "coverage.leg"],
        [
            "hse",
            "--profile=fm-profile-ci-leg.json",
            "ci.leg",
            "--job=test (ubuntu-latest, 3.14)",
        ],
    ]
    # On GitLab the job is named by its key alone, the leg's label
    # unchanged: the collect step joins the row with the forge's job
    # by that name.
    seen.clear()
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    monkeypatch.setenv("GITLAB_CI", "true")
    monkeypatch.setenv("CI_PIPELINE_SOURCE", "merge_request_event")
    _triggers.run_trigger(
        root,
        "pull-request",
        "test",
        os_label="ubuntu-latest",
        python="3.14",
        spawn=green,
    )
    assert seen[-1] == [
        "hse",
        "--profile=fm-profile-ci-leg.json",
        "ci.leg",
        "--job=test",
    ]
    assert legs[-1] == "test-ubuntu-latest-3.14"
    # A GitLab job run as ``parallel: matrix`` is listed as
    # ``test: [2of4]``, so the display carries the shard that way and
    # the collect's join finds the forge's job; the label is the same
    # spelling as on every forge.
    seen.clear()
    legs.clear()
    _triggers.run_trigger(
        root,
        "pull-request",
        "test",
        os_label="ubuntu-latest",
        python="3.14",
        shard="2of4",
        spawn=green,
    )
    assert seen[-1][-1] == "--job=test: [2of4]"
    assert legs[-1] == "test-ubuntu-latest-3.14-2of4"
    monkeypatch.delenv("GITLAB_CI")
    monkeypatch.delenv("CI_PIPELINE_SOURCE")
    seen.clear()
    _triggers.run_trigger(root, "pull-request", "gate", spawn=green)
    # The drift and provenance steps are the legs' own walk, selected
    # by what changed, as a local gate selects them; the gate job holds
    # none of them.
    assert seen == [
        ["hse", "--profile=fm-profile-ci-fold.json", "ci.fold"],
        ["hse", "--profile=fm-profile-coverage-union.json", "coverage.union"],
        ["hse", "--profile=fm-profile-ci-metrics-collect.json", "ci.metrics.collect"],
        [
            "hse",
            "--profile=fm-profile-ci-verdict.json",
            "ci.verdict",
            "--needs=static,test,docs",
        ],
        [
            "hse",
            "--profile=fm-profile-ci-metrics-drop.json",
            "ci.metrics.drop",
            "--trigger=pull-request",
            "--job=gate",
        ],
    ]


def test_the_sharded_legs_are_each_split_platform_once_or_none(tmp_path: Path) -> None:
    # Without a contract nothing is split; a count of one splits nothing.
    assert _triggers.sharded_legs(tmp_path) == []
    contract = tmp_path / "workshop.toml"
    head = (
        "[workspace]\nextensions = []\n\n[ci]\n"
        'runners = ["ubuntu-latest", "windows-latest"]\npython-versions = ["3.14"]\n'
    )
    contract.write_text(head + 'shards = { "windows-latest" = 1 }\n')
    assert _triggers.sharded_legs(tmp_path) == []
    # A platform either key splits counts once, in matrix order.
    contract.write_text(
        head
        + 'shards = { "windows-latest" = 2 }\n'
        + 'pull-request-runners = ["ubuntu-latest", "windows-latest"]\n'
        + 'pull-request-shards = { "windows-latest" = 3, "ubuntu-latest" = 2 }\n'
    )
    assert _triggers.sharded_legs(tmp_path) == [
        "test-windows-latest-3.14",
        "test-ubuntu-latest-3.14",
    ]


@pytest.mark.usefixtures("coverage_jobs")
def test_the_runner_names_the_shard_in_the_label_the_display_and_the_check_entry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import livery.footman as footman

    skip_unless_installed("docs")

    monkeypatch.setattr(footman, "prog", lambda: "hse")
    root = _root(tmp_path)
    seen: list[list[str]] = []
    legs: list[str] = []

    def green(argv: list[str], env: dict[str, str]) -> int:
        seen.append(argv)
        legs.append(env.get("WORKSHOP_LEG", "<unset>"))
        return 0

    _triggers.run_trigger(
        root,
        "pull-request",
        "test",
        os_label="windows-latest",
        python="3.14",
        shard="2of4",
        spawn=green,
    )
    # The shard ends the label every child reads and the display name
    # the forge lists the job by; the walk alone takes the flag.
    assert legs == ["test-windows-latest-3.14-2of4"] * len(seen)
    assert seen == [
        [
            "hse",
            "--profile=fm-profile-check.json",
            "check",
            "--role=test",
            "--shard=2of4",
        ],
        ["hse", "--profile=fm-profile-coverage-leg.json", "coverage.leg"],
        [
            "hse",
            "--profile=fm-profile-ci-leg.json",
            "ci.leg",
            "--job=test (windows-latest, 3.14, 2of4)",
        ],
    ]
    # One shard of one is the unsplit leg: no shard in the label or the
    # display name, and the walk is called without the flag. The
    # rendered matrix spells it as an absent key, which reaches the
    # runner as an empty ``--shard=``; ``1of1`` by hand reads the same.
    for spelled in ("", "1of1"):
        seen.clear()
        legs.clear()
        _triggers.run_trigger(
            root,
            "pull-request",
            "test",
            os_label="windows-latest",
            python="3.14",
            shard=spelled,
            spawn=green,
        )
        assert legs == ["test-windows-latest-3.14"] * len(seen)
        assert seen[0] == [
            "hse",
            "--profile=fm-profile-check.json",
            "check",
            "--role=test",
        ]
        assert seen[-1][-1] == "--job=test (windows-latest, 3.14)"
    assert legs == ["test-windows-latest-3.14"] * len(seen)
    assert seen[0] == [
        "hse",
        "--profile=fm-profile-check.json",
        "check",
        "--role=test",
    ]
    assert seen[-1][-1] == "--job=test (windows-latest, 3.14)"


def test_the_runner_hands_its_children_one_listing_of_the_store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import subprocess

    from livery.workshop._ci_context import SNAPSHOT_VARIABLE

    monkeypatch.delenv(SNAPSHOT_VARIABLE, raising=False)
    named: list[str] = []
    present: list[bool] = []

    def green(argv: list[str], env: dict[str, str]) -> int:
        named.append(env.get(SNAPSHOT_VARIABLE, "<unset>"))
        present.append(Path(named[-1]).is_file())
        return 0

    # A root the listing fails on (no origin) publishes nothing: the
    # children list for themselves, and the runner's own environment
    # is never written.
    alone = tmp_path / "alone"
    alone.mkdir()
    _triggers.run_trigger(
        _root(alone),
        "pull-request",
        "test",
        os_label="ubuntu-latest",
        python="3.14",
        spawn=green,
    )
    entries = len(_triggers.entries_for(_root(alone), "pull-request", "test"))
    assert named == ["<unset>"] * entries and SNAPSHOT_VARIABLE not in os.environ
    named.clear()
    present.clear()
    origin = tmp_path / "origin.git"
    subprocess.run(
        ["git", "init", "-q", "--bare", "--initial-branch=main", str(origin)],
        check=True,
        capture_output=True,
    )
    work = tmp_path / "work"
    subprocess.run(
        ["git", "clone", "-q", str(origin), str(work)], check=True, capture_output=True
    )
    _triggers.run_trigger(
        _root(work),
        "pull-request",
        "test",
        os_label="ubuntu-latest",
        python="3.14",
        spawn=green,
    )
    # One file for the whole job, named to every child while the job
    # runs, taken for this checkout, and gone after it.
    assert len(set(named)) == 1 and named[0] != "<unset>", named
    assert present == [True] * entries
    assert not Path(named[0]).exists()
    assert SNAPSHOT_VARIABLE not in os.environ


def test_the_record_entry_lists_the_store_for_itself(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The job's listing is taken once, before its entries run, and
    # never learns a ref pushed after it: a sibling job's half, or the
    # record's own put. The record is the one entry handed no listing.
    import subprocess

    from livery.workshop._ci_context import SNAPSHOT_VARIABLE

    monkeypatch.delenv(SNAPSHOT_VARIABLE, raising=False)
    origin = tmp_path / "origin.git"
    subprocess.run(
        ["git", "init", "-q", "--bare", "--initial-branch=main", str(origin)],
        check=True,
        capture_output=True,
    )
    work = tmp_path / "work"
    subprocess.run(
        ["git", "clone", "-q", str(origin), str(work)], check=True, capture_output=True
    )
    handed: list[tuple[str, bool]] = []

    def green(argv: list[str], env: dict[str, str]) -> int:
        task = next(word for word in argv[1:] if not word.startswith("--"))
        handed.append((task, SNAPSHOT_VARIABLE in env))
        return 0

    _triggers.run_trigger(
        _root(work), "maintenance", "maintenance", python="3.14", spawn=green
    )
    assert handed == [
        ("doctor", True),
        ("janitor", True),
        ("ci.reconcile", True),
        ("ci.metrics.record", False),
    ]


def test_a_push_promotes_the_gate_to_the_merge_trigger(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root = _root(
        tmp_path,
        schedule=(
            '\n[[ci.tasks]]\ntrigger = "merge"\njob = "govern"\n'
            'task = "demo.configure"\nargs = ["--if-changed"]\n'
        ),
    )
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("GITHUB_EVENT_NAME", "push")
    monkeypatch.setenv("GITHUB_REF", "refs/heads/main")
    assert _triggers.effective_trigger("pull-request") == "merge"
    assert _triggers.effective_trigger("scheduled") == "scheduled"
    seen: list[list[str]] = []

    def green(argv: list[str], env: dict[str, str]) -> int:
        seen.append(argv)
        return 0

    _triggers.run_trigger(root, "pull-request", "govern", spawn=green)
    assert seen == [
        [
            "fm",
            "--profile=fm-profile-demo-configure.json",
            "demo.configure",
            "--if-changed",
        ]
    ]
    assert (
        "trigger: pull-request on a push is the merge trigger"
        in capsys.readouterr().out
    )
    monkeypatch.setenv("GITHUB_EVENT_NAME", "pull_request")
    assert _triggers.effective_trigger("pull-request") == "pull-request"
    with pytest.raises(_FAILURES, match="the pull-request trigger has no job 'govern'"):
        _triggers.run_trigger(root, "pull-request", "govern", spawn=green)


def test_a_dispatched_triggers_inputs_reach_its_entries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import json

    import livery.footman as footman

    monkeypatch.setattr(footman, "prog", lambda: "hse")
    root = _root(
        tmp_path,
        schedule=(
            '\n[[ci.tasks]]\ntrigger = "release"\njob = "publish"\n'
            'task = "demo.release.publish"\nargs = ["--ref={ref}"]\n'
        ),
    )
    seen: list[list[str]] = []

    def green(argv: list[str], env: dict[str, str]) -> int:
        seen.append(argv)
        return 0

    # Outside a dispatch the input is empty: the verb takes HEAD.
    _triggers.run_trigger(root, "release", "publish", spawn=green)
    assert seen == [
        [
            "hse",
            "--profile=fm-profile-demo-release-publish.json",
            "demo.release.publish",
            "--ref=",
        ],
        [
            "hse",
            "--profile=fm-profile-ci-metrics-record.json",
            "ci.metrics.record",
            "--trigger=release",
            "--job=publish",
        ],
    ]
    seen.clear()
    # GitHub and Gitea carry the inputs in the event payload.
    event = tmp_path / "event.json"
    event.write_text(json.dumps({"inputs": {"ref": "abc123", "workshop": ""}}))
    monkeypatch.setenv("GITHUB_EVENT_PATH", str(event))
    _triggers.run_trigger(root, "release", "publish", spawn=green)
    assert seen == [
        [
            "hse",
            "--profile=fm-profile-demo-release-publish.json",
            "demo.release.publish",
            "--ref=abc123",
        ],
        [
            "hse",
            "--profile=fm-profile-ci-metrics-record.json",
            "ci.metrics.record",
            "--trigger=release",
            "--job=publish",
        ],
    ]
    seen.clear()
    # GitLab carries them as pipeline variables, environment by name.
    monkeypatch.delenv("GITHUB_EVENT_PATH")
    monkeypatch.setenv("ref", "def456")
    _triggers.run_trigger(root, "release", "publish", spawn=green)
    assert seen == [
        [
            "hse",
            "--profile=fm-profile-demo-release-publish.json",
            "demo.release.publish",
            "--ref=def456",
        ],
        [
            "hse",
            "--profile=fm-profile-ci-metrics-record.json",
            "ci.metrics.record",
            "--trigger=release",
            "--job=publish",
        ],
    ]


@pytest.mark.usefixtures("nanobind_jobs")
def test_the_wheels_job_runs_nanobinds_verb_at_the_checkout_with_no_ref(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import livery.footman as footman

    monkeypatch.setattr(footman, "prog", lambda: "hse")
    root = _root(tmp_path)
    seen: list[list[str]] = []

    def green(argv: list[str], env: dict[str, str]) -> int:
        seen.append(argv)
        return 0

    # The dispatch names the squash; the job's checkout already is it.
    event = tmp_path / "event.json"
    event.write_text(json.dumps({"inputs": {"ref": "abc123", "workshop": ""}}))
    monkeypatch.setenv("GITHUB_EVENT_PATH", str(event))
    _triggers.run_trigger(root, "release", "wheels", spawn=green)
    assert seen == [
        ["hse", "--profile=fm-profile-nanobind-wheels.json", "nanobind.wheels"],
        [
            "hse",
            "--profile=fm-profile-ci-metrics-record.json",
            "ci.metrics.record",
            "--trigger=release",
            "--job=wheels",
        ],
    ]


def test_the_scheduled_trigger_runs_the_whole_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import livery.footman as footman

    monkeypatch.setattr(footman, "prog", lambda: "hse")
    root = _root(tmp_path)
    seen: list[tuple[list[str], str]] = []

    def green(argv: list[str], env: dict[str, str]) -> int:
        seen.append((argv, env.get("WORKSHOP_TRIGGER", "<unset>")))
        return 0

    _triggers.run_trigger(
        root,
        "audit",
        "suite",
        os_label="ubuntu-latest",
        python="3.14",
        spawn=green,
    )
    # Audit suite runs the full check and spools its leg row.
    assert seen == [
        (["hse", "--profile=fm-profile-check.json", "check", "--full"], "audit"),
        (
            [
                "hse",
                "--profile=fm-profile-ci-leg.json",
                "ci.leg",
                "--job=suite (ubuntu-latest, 3.14)",
            ],
            "audit",
        ),
    ]


def test_the_maintenance_job_runs_the_janitor_and_the_gate_does_not(
    tmp_path: Path,
) -> None:
    root = _root(tmp_path)
    maintenance = [
        entry.task
        for entry in _triggers.entries_for(root, "maintenance", "maintenance")
    ]
    assert "janitor" in maintenance
    assert maintenance.index("doctor") < maintenance.index("janitor")
    gate = [entry.task for entry in _triggers.entries_for(root, "pull-request", "gate")]
    # The drop of the legs' refs last of all, after a green verdict.
    assert "janitor" not in gate
    assert gate[-1] == "ci.metrics.drop"
    assert gate.index("ci.verdict") < gate.index("ci.metrics.drop")


def test_the_check_legs_are_one_per_runner_and_gate_python(tmp_path: Path) -> None:
    root = _root(
        tmp_path,
        '\n[ci]\nrunners = ["ubuntu-latest", "macos-latest"]\n'
        'python-versions = ["3.13", "3.14"]\n',
    )
    assert _triggers.check_legs(root) == [
        "test-ubuntu-latest-3.13",
        "test-ubuntu-latest-3.14",
        "test-macos-latest-3.13",
        "test-macos-latest-3.14",
    ]


def _sharded(tmp_path: Path, ci: str) -> Path:
    return _root(
        tmp_path, '\n[ci]\nrunners = ["a", "b"]\npython-versions = ["3.14"]\n' + ci
    )


@pytest.mark.parametrize(
    ("ci", "said"),
    [
        ("shards = { c = 2 }\n", r"\[ci\] shards names c, which \[ci\] runners"),
        ("shards = { a = 0 }\n", r"\[ci\] shards gives a 0; a count is at least 1"),
        ("shards = { a = 5 }\n", r"\[ci\] shards gives a 5, above the cap of 4"),
        (
            "shards-max = 2\nshards = { a = 3 }\n",
            r"\[ci\] shards gives a 3, above the cap of 2",
        ),
        ("shards-max = 0\n", r"\[ci\] shards-max is 0; the cap is at least 1"),
        ('shards = { a = "two" }\n', r"shards.*two"),
        (
            'pull-request-runners = ["b"]\npull-request-shards = { a = 2 }\n',
            r"\[ci\] pull-request-shards names a, which \[ci\] pull-request-runners",
        ),
        (
            "pull-request-shards = { b = 2 }\n",
            r"\[ci\] pull-request-shards names b, which \[ci\] pull-request-runners"
            r" \(absent, so the first of \[ci\] runners\) does not list \(a\)",
        ),
    ],
)
def test_a_shard_count_outside_the_contract_refuses_naming_the_key_and_the_runner(
    tmp_path: Path, ci: str, said: str
) -> None:
    root = _sharded(tmp_path, ci)
    with pytest.raises(Failed, match=said):
        if "pull-request" in ci:
            _triggers.pull_request_shards(root)
        else:
            _triggers.check_shards(root)


def test_a_shard_count_that_is_no_whole_number_refuses_by_name() -> None:
    # The pure reader, for a table the contract's judge never saw.
    with pytest.raises(Failed, match=r"\[ci\] shards gives a 'two', which is not"):
        _triggers.shard_counts(
            {"shards": {"a": "two"}}, key="shards", runners=["a"], listed="[ci] runners"
        )
    with pytest.raises(Failed, match=r"\[ci\] shards gives a True, which is not"):
        _triggers.shard_counts(
            {"shards": {"a": True}}, key="shards", runners=["a"], listed="[ci] runners"
        )
    with pytest.raises(Failed, match=r"\[ci\] shards is \[1, 2\]; it is a table"):
        _triggers.shard_counts(
            {"shards": [1, 2]}, key="shards", runners=["a"], listed="[ci] runners"
        )
    with pytest.raises(Failed, match=r"\[ci\] shards-max is 'four', which is not"):
        _triggers.shards_max({"shards-max": "four"})


def test_the_shard_legs_are_the_check_legs_split_as_the_contract_says(
    tmp_path: Path,
) -> None:
    # Without the key every runner is one shard: the legs are the check legs.
    root = _sharded(tmp_path, "")
    assert _triggers.check_shards(root) == _triggers.check_legs(root)
    assert _triggers.pull_request_shards(root) == _triggers.pull_request_legs(root)
    root = _sharded(tmp_path, "shards = { b = 3 }\n")
    assert _triggers.check_shards(root) == [
        "test-a-3.14",
        "test-b-3.14-1of3",
        "test-b-3.14-2of3",
        "test-b-3.14-3of3",
    ]
    # A pull request's legs take [ci] shards while pull-request-shards is
    # absent, over its own runners: the first alone without the key.
    assert _triggers.pull_request_shards(root) == ["test-a-3.14"]
    root = _sharded(tmp_path, "shards = { a = 2 }\n")
    assert _triggers.pull_request_shards(root) == [
        "test-a-3.14-1of2",
        "test-a-3.14-2of2",
    ]
    root = _sharded(
        tmp_path,
        'shards = { b = 3 }\npull-request-runners = ["b"]\n'
        "pull-request-shards = { b = 2 }\n",
    )
    assert _triggers.check_shards(root)[1:] == [
        "test-b-3.14-1of3",
        "test-b-3.14-2of3",
        "test-b-3.14-3of3",
    ]
    assert _triggers.pull_request_shards(root) == [
        "test-b-3.14-1of2",
        "test-b-3.14-2of2",
    ]
    # A count of one spells the platform leg itself, and the cap is the
    # contract's to raise.
    root = _sharded(tmp_path, "shards-max = 6\nshards = { a = 1, b = 6 }\n")
    assert _triggers.check_shards(root)[:2] == ["test-a-3.14", "test-b-3.14-1of6"]
    assert len(_triggers.check_shards(root)) == 7


def test_a_job_keeps_one_trace_of_every_entry_it_ran(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The job's own timeline is the union of the work it did.

    Every entry writes its own trace and drops a copy in the job's box, so
    one file holds them all and the runner pushes that. The box is named to
    the entries through the environment the runner builds for them: writing
    this process's own from inside a task is ambient, which footman notes.
    """
    from livery.workshop import _traces

    skip_unless_installed("docs")

    root = _root(tmp_path, schedule="\n[ci]\nprofile = true\n")
    boxes: list[str] = []
    pushed: list[tuple[str, str]] = []

    def green(argv: list[str], env: dict[str, str]) -> int:
        boxes.append(env.get("FM_PROFILE_DIR", "<unset>"))
        # Each entry leaves a fragment, as a profiled child does.
        drop = Path(env["FM_PROFILE_DIR"])
        (drop / f"{len(boxes)}.json").write_text(
            json.dumps(
                {
                    "traceEvents": [
                        {
                            "ph": "X",
                            "cat": "task",
                            "name": argv[-1],
                            "pid": len(boxes),
                            "tid": 1,
                            "ts": 1_000_000.0 + len(boxes),
                            "dur": 10.0,
                        }
                    ]
                }
            ),
            encoding="utf-8",
        )
        return 0

    def fake_push(
        root: Path,
        trace: Path,
        *,
        job: str = "",
        leg: str = "",
        run: object = None,
    ) -> str:
        # The label is an argument, not an environment read: this
        # process spawned the entries that carry it and is not one of
        # them, so its own environment never had it.
        assert leg == "gate"
        pushed.append((job, trace.read_text(encoding="utf-8")))
        return f"profile: {trace.stat().st_size} bytes pushed"

    monkeypatch.setattr(_traces, "push", fake_push)
    _triggers.run_trigger(root, "pull-request", "gate", spawn=green)
    # One box for the whole job, named to every entry.
    assert len(set(boxes)) == 1 and boxes[0] != "<unset>"
    assert not Path(boxes[0]).exists()  # and taken away with the job
    (job, text) = pushed[0]
    assert job == "gate"
    drawn = json.loads(text)["traceEvents"]
    assert [e["name"] for e in drawn] == [
        "ci.fold",
        "ci.metrics.collect",
        "--needs=static,test,docs",
        "--job=gate",
    ]
    assert min(e["ts"] for e in drawn) == 0.0  # the file starts at its own zero
    assert "pushed" in capsys.readouterr().out


def test_a_job_that_went_red_still_keeps_its_trace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A red job's timeline is the one most worth having."""
    from livery.footman import Failed
    from livery.workshop import _traces

    root = _root(tmp_path, schedule="\n[ci]\nprofile = true\n")
    pushed: list[str] = []

    def red(argv: list[str], env: dict[str, str]) -> int:
        drop = Path(env["FM_PROFILE_DIR"])
        (drop / "one.json").write_text(
            json.dumps(
                {
                    "traceEvents": [
                        {
                            "ph": "X",
                            "name": "up to here",
                            "pid": 1,
                            "tid": 1,
                            "ts": 5.0,
                            "dur": 1.0,
                        }
                    ]
                }
            ),
            encoding="utf-8",
        )
        return 1

    def kept(
        root: Path,
        trace: Path,
        *,
        job: str = "",
        leg: str = "",
        run: object = None,
    ) -> str:
        pushed.append(job)
        return "profile: kept"

    monkeypatch.setattr(_traces, "push", kept)
    with pytest.raises(Failed):
        _triggers.run_trigger(root, "maintenance", "maintenance", spawn=red)
    assert pushed == ["maintenance"]


def test_a_workspace_that_keeps_no_timing_pays_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Off is zero cost: no box, no flag, no push, and no plugin loaded."""
    from livery.workshop import _traces

    root = _root(
        tmp_path,
        schedule=(
            "\n[ci]\ntiming = false\n"
            '[[ci.tasks]]\ntrigger = "merge"\njob = "govern"\n'
            'task = "demo.configure"\nargs = ["--if-changed"]\n'
        ),
    )
    seen: list[list[str]] = []
    boxed: list[str] = []

    def green(argv: list[str], env: dict[str, str]) -> int:
        seen.append(argv)
        boxed.append(env.get("FM_PROFILE_DIR", "<unset>"))
        return 0

    def refuse(*args: object, **kwargs: object) -> str:
        raise AssertionError("a workspace that keeps no timing pushed a trace")

    monkeypatch.setattr(_traces, "push", refuse)
    _triggers.run_trigger(root, "merge", "govern", spawn=green)
    assert seen == [["fm", "demo.configure", "--if-changed"]]
    assert boxed == ["<unset>"]


def test_the_defaults_run_the_job_profiled_and_push_no_trace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Timing on, profile off: a box for the entries, and nothing leaves the runner."""
    from livery.workshop import _traces

    root = _root(
        tmp_path,
        schedule=(
            '\n[[ci.tasks]]\ntrigger = "merge"\njob = "govern"\n'
            'task = "demo.configure"\nargs = ["--if-changed"]\n'
        ),
    )
    seen: list[list[str]] = []
    boxed: list[str] = []

    def green(argv: list[str], env: dict[str, str]) -> int:
        seen.append(argv)
        boxed.append(env.get("FM_PROFILE_DIR", "<unset>"))
        # Each entry leaves a fragment, as a profiled child does.
        event = {"ph": "X", "name": argv[-1], "pid": 1, "tid": 1, "ts": 1.0, "dur": 1.0}
        (Path(env["FM_PROFILE_DIR"]) / f"{len(seen)}.json").write_text(
            json.dumps({"traceEvents": [event]}), encoding="utf-8"
        )
        return 0

    def refuse(*args: object, **kwargs: object) -> str:
        raise AssertionError("a workspace that asked for no push pushed a trace")

    monkeypatch.setattr(_traces, "push", refuse)
    _triggers.run_trigger(root, "merge", "govern", spawn=green)
    assert seen == [
        [
            "fm",
            "--profile=fm-profile-demo-configure.json",
            "demo.configure",
            "--if-changed",
        ]
    ]
    assert len(set(boxed)) == 1 and boxed[0] != "<unset>"
    assert "profile:" not in capsys.readouterr().out


def test_the_defaults_write_the_leg_s_row_from_the_trace_and_push_none(
    seeds: Seeds, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The row is read from the gate's own trace; the push is the trace's own cost."""
    from livery import git
    from livery.workshop import _traces
    from livery.workshop._ci_context import LEG_VARIABLE, state_store
    from livery.workshop._ci_tasks import leg_flow
    from livery.workshop._metrics import ROW_FILE, RUN_LEGS
    from livery.workshop._scope import FULL, write_marker

    root = seeds("pushed", pushed) / "work"
    (root / "workshop.toml").write_text(
        '[workspace]\nextensions = []\n\n[forge]\nkind = "gitea"\nowner = "owner"\n'
    )
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("GITEA_ACTIONS", "true")
    monkeypatch.setenv("GITHUB_RUN_ID", "7")
    flags: list[str] = []

    def spawn(argv: list[str], env: dict[str, str]) -> int:
        task = _task_of(argv)
        flags.append(argv[1])
        if task == "check":
            # The gate's own trace and its scope, as a profiled gate leaves
            # them, and the copy it drops in the job's box.
            event = {"ph": "X", "cat": "task", "name": "check", "pid": 1, "tid": 1}
            trace = json.dumps({"traceEvents": [{**event, "ts": 0, "dur": 9000}]})
            (root / _triggers.TRACE).write_text(trace)
            (Path(env["FM_PROFILE_DIR"]) / "check.json").write_text(trace)
            write_marker(root, FULL, leg=env[LEG_VARIABLE])
        if task == "ci.leg":
            monkeypatch.setenv(LEG_VARIABLE, env[LEG_VARIABLE])
            job = argv[-1].removeprefix("--job=")
            leg_flow(root, job=job, trace=Path(_triggers.TRACE))
        return 0

    _triggers.run_trigger(
        root,
        "pull-request",
        "test",
        os_label="ubuntu-latest",
        python="3.14",
        spawn=spawn,
    )
    # Every entry ran under a trace of its own.
    assert flags and all(flag.startswith("--profile=") for flag in flags)
    # The leg's row is written to its local leg artifact bundle.
    leg_dir = root / RUN_LEGS / git.slug("test-ubuntu-latest-3.14")
    assert (leg_dir / ROW_FILE).is_file()
    assert git.list_refs(state_store(root), git.RUN_PREFIX) == {}
    # And no trace left the runner.
    assert git.list_refs(state_store(root), _traces.TRACES.prefix) == {}
    assert "pushed" not in capsys.readouterr().out


def test_a_job_only_an_entry_names_is_emitted_on_one_runner(tmp_path: Path) -> None:
    root = _root(
        tmp_path,
        '\n[[ci.tasks]]\ntrigger = "maintenance"\njob = "scale"\ntask = "ci.scale"\n'
        '\n[[ci.tasks]]\ntrigger = "maintenance"\njob = "scale"\ntask = "status"\n',
    )
    by_name = {trigger.name: trigger for trigger in _triggers.emitted_triggers(root)}
    maintenance = by_name["maintenance"]
    assert [job.name for job in maintenance.jobs] == ["maintenance", "scale"]
    model, added = maintenance.jobs
    # One runner, no matrix; the trigger's own checkout and credential.
    assert added.matrix == ""
    assert (added.fetch, added.token, added.writes) == (
        model.fetch,
        model.token,
        model.writes,
    )
    # The shell the job's call runs is the one `jobs_of` lists.
    assert _triggers.jobs_of(root, "maintenance") == ("maintenance", "scale")


def test_an_entry_on_a_declared_or_inherited_job_adds_no_job(tmp_path: Path) -> None:
    skip_unless_installed("docs")
    root = _root(
        tmp_path,
        '\n[[ci.tasks]]\ntrigger = "pull-request"\njob = "docs"\ntask = "docs.links"\n'
        '\n[[ci.tasks]]\ntrigger = "merge"\njob = "test"\ntask = "status"\n'
        '\n[[ci.tasks]]\ntrigger = "release"\ntask = "status"\n',
    )
    assert _triggers.emitted_triggers(root) == _triggers.triggers(root)


def test_every_job_of_a_trigger_without_a_verdict_job_ends_with_the_record(
    tmp_path: Path,
) -> None:
    # The gate job collects what its legs put; a trigger without one
    # would leave no row of its run. Each of its jobs, declared or
    # named by the contract's schedule, records last; pull-request and
    # merge, which inherits the verdict job, never do.
    skip_unless_installed("docs")
    root = _root(
        tmp_path,
        '\n[[ci.tasks]]\ntrigger = "maintenance"\n'
        'job = "housekeeping"\ntask = "doctor"\n',
    )
    recorded = {
        (entry.trigger, entry.job): entry.args
        for entry in _triggers.schedule(root)
        if entry.task == _triggers.RECORD_TASK
    }
    assert recorded == {
        ("maintenance", "maintenance"): ("--trigger=maintenance", "--job={display}"),
        ("maintenance", "housekeeping"): ("--trigger=maintenance", "--job={display}"),
        ("release", "build"): ("--trigger=release", "--job={display}"),
    }
    assert all(
        entry.last for entry in _triggers.recording(root, _triggers.schedule(root))
    )
    for trigger in ("pull-request", "merge"):
        for job in _triggers.jobs_of(root, trigger):
            tasks = [e.task for e in _triggers.entries_for(root, trigger, job)]
            assert _triggers.RECORD_TASK not in tasks, (trigger, job)


def test_half_writers_are_the_legs_of_a_verdict_trigger_and_every_recording_job(
    tmp_path: Path,
) -> None:
    skip_unless_installed("docs")
    root = _root(tmp_path)
    assert _triggers.half_writers(root, "pull-request") == ("static", "test")
    # The merge trigger inherits the pull-request's legs.
    assert _triggers.half_writers(root, "merge") == ("static", "test")
    assert _triggers.half_writers(root, "audit") == ("suite",)
    assert _triggers.half_writers(root, "maintenance") == ("maintenance",)
    assert _triggers.half_writers(root, "release") == ("build",)


def test_run_trigger_forwards_forge_token_as_gh_token_on_github_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from livery.workshop._ci_context import RunContext

    root = _root(tmp_path)
    seen: list[str | None] = []

    def capture(_argv: list[str], env: dict[str, str]) -> int:
        seen.append(env.get("GH_TOKEN"))
        return 0

    monkeypatch.setenv("FORGE_TOKEN", "repo-secret-token")
    monkeypatch.delenv("GH_TOKEN", raising=False)
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)

    # Non-GitHub forges and off-CI runs never leak FORGE_TOKEN into GH_TOKEN.
    for context in (
        None,
        RunContext("gitea", "1", "schedule", "refs/heads/main"),
        RunContext("gitlab", "1", "schedule", "refs/heads/main"),
    ):
        seen.clear()
        monkeypatch.setattr(_triggers, "run_context", lambda c=context: c)
        _triggers.run_trigger(
            root, "maintenance", "maintenance", python="3.14", spawn=capture
        )
        assert seen and all(token is None for token in seen), context

    # GitHub runners hand FORGE_TOKEN as GH_TOKEN when neither GH/GITHUB token is set.
    github = RunContext("github", "1", "schedule", "refs/heads/main")
    monkeypatch.setattr(_triggers, "run_context", lambda: github)
    seen.clear()
    _triggers.run_trigger(
        root, "maintenance", "maintenance", python="3.14", spawn=capture
    )
    assert seen and all(token == "repo-secret-token" for token in seen)

    # An explicit GH_TOKEN or GITHUB_TOKEN is never overwritten.
    monkeypatch.setenv("GITHUB_TOKEN", "explicit-github-token")
    seen.clear()
    _triggers.run_trigger(
        root, "maintenance", "maintenance", python="3.14", spawn=capture
    )
    assert seen and all(token is None for token in seen)

    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.setenv("GH_TOKEN", "explicit-gh-token")
    seen.clear()
    _triggers.run_trigger(
        root, "maintenance", "maintenance", python="3.14", spawn=capture
    )
    assert seen and all(token == "explicit-gh-token" for token in seen)


def test_untrusted_triggers_refuse_dispatches_secrets_oidc_and_write_permissions() -> (
    None
):
    """Trust-boundary checks refuse privileged settings on pull-request triggers."""
    from livery.ci import CredentialSpec, OidcAudience
    from livery.workshop._triggers import (
        HostContribution,
        Job,
        Trigger,
        contribute_host,
        contribute_job,
        verify_triggers,
    )

    # Direct declaration in verify_triggers: dispatches=True refused on pull_request
    # even if trust was left at its default.
    with pytest.raises(_FAILURES, match="dispatches=True"):
        verify_triggers(
            (
                Trigger(
                    "pr",
                    "pr.yml",
                    ("pull_request",),
                    jobs=(Job("bad", dispatches=True),),
                ),
            )
        )

    # Credentials and privileged host permissions refused on untrusted trigger.
    with pytest.raises(_FAILURES, match="credentials"):
        verify_triggers(
            (
                Trigger(
                    "pr",
                    "pr.yml",
                    ("pull_request",),
                    trust="untrusted",
                    jobs=(
                        Job(
                            "bad",
                            credentials=(
                                CredentialSpec(name="secret", access="write"),
                            ),
                        ),
                    ),
                ),
            )
        )

    for perm in ("actions", "id-token", "packages", "pages", "security-events"):
        with pytest.raises(_FAILURES, match=f"{perm}: write"):
            verify_triggers(
                (
                    Trigger(
                        "pr",
                        "pr.yml",
                        ("pull_request",),
                        trust="untrusted",
                        jobs=(Job("bad", host_permissions=((perm, "write"),)),),
                    ),
                )
            )

    # Extension contributions via contribute_job and contribute_host are refused too.
    snap = _triggers.snapshot()
    try:
        with pytest.raises(_FAILURES, match="dispatches=True"):
            contribute_job(
                "pull-request",
                Job("evil", dispatches=True),
                extension="evil-ext",
            )
        with pytest.raises(_FAILURES, match=r"OIDC|minimal"):
            contribute_job(
                "pull-request",
                Job(
                    "evil-oidc",
                    oidc_audiences=(OidcAudience("pypi", "PYPI_ID_TOKEN"),),
                ),
                extension="evil-ext",
            )
        with pytest.raises(_FAILURES, match="actions: write"):
            contribute_job(
                "pull-request",
                Job("evil-perm", host_permissions=(("actions", "write"),)),
                extension="evil-ext",
            )
        with pytest.raises(_FAILURES, match="actions: write"):
            contribute_host(
                HostContribution(
                    host="github-actions",
                    access="minimal",
                    permissions=(("actions", "write"),),
                    extension="evil-ext",
                )
            )
    finally:
        _triggers.restore(snap)
