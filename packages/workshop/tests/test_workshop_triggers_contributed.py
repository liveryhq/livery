"""A package contributes a trigger: refusals first, then the rendering and the removal.

A ``[[ci.trigger]]`` table in a package's ``workshop.toml`` declares a
scheduled trigger with a dispatch entry, one job on the runners and
Pythons it names, running the task it names with the job token and
nothing more. It renders for every forge, and it goes with the package.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest
import yaml

from livery.workshop import _triggers

_FAILURES = (BaseException,)

MOUNTED = ("extensions", "doctor", "toolroom.refresh")


def _mounted(task: str) -> bool:
    return task in MOUNTED


def _workspace(tmp_path: Path, kind: str = "github", *members: tuple[str, str]) -> Path:
    """A workspace with *members*, each ``(directory, contract tail)``."""
    root = tmp_path / kind
    (root / "packages").mkdir(parents=True)
    (root / "workshop.toml").write_text(
        "[workspace]\nextensions = []\n\n[forge]\n"
        f'kind = "{kind}"\nowner = "acme"\n\n[ci]\nrunners = ["ubuntu-latest"]\n'
        'python-versions = ["3.13", "3.14"]\n'
    )
    (root / "pyproject.toml").write_text(
        '[project]\nname = "scratch"\nrequires-python = ">=3.11"\n'
    )
    for directory, tail in members:
        member = root / "packages" / directory
        (member / "src").mkdir(parents=True)
        (member / "workshop.toml").write_text(
            f'extensions = ["python"]\nname = "acme-{directory}"\n{tail}'
        )
        (member / "pyproject.toml").write_text(
            f'[project]\nname = "acme-{directory}"\n'
        )
    return root


AUDIT = (
    "audit",
    '\n[[ci.trigger]]\nname = "host-audit"\ntask = "extensions"\nevery = "2w"\n'
    'runners = ["ubuntu-latest", "windows-latest"]\npythons = ["3.12", "3.14"]\n',
)


@pytest.fixture(autouse=True)
def _tasks_mounted(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(_triggers, "_mounted", _mounted)


# --- refusals, each naming the package and the trigger -------------------------------


def _refusal(tmp_path: Path, tail: str) -> str:
    root = _workspace(tmp_path, "github", ("audit", tail))
    with pytest.raises(_FAILURES) as caught:
        _triggers.contributed(root, mounted=_mounted)
    return str(caught.value)


def test_a_builtin_name_is_refused(tmp_path: Path) -> None:
    text = _refusal(
        tmp_path, '\n[[ci.trigger]]\nname = "pull-request"\ntask = "extensions"\n'
    )
    assert "packages/audit [[ci.trigger]] entry 1" in text
    assert (
        "'pull-request' is a builtin trigger" in text and "adds no job to the" in text
    )


def test_a_name_that_is_not_a_filename_is_refused(tmp_path: Path) -> None:
    text = _refusal(
        tmp_path, '\n[[ci.trigger]]\nname = "Host Audit"\ntask = "extensions"\n'
    )
    assert "'Host Audit' is not a trigger name" in text


def test_a_name_two_packages_claim_is_refused(tmp_path: Path) -> None:
    tail = '\n[[ci.trigger]]\nname = "host-audit"\ntask = "extensions"\n'
    root = _workspace(tmp_path, "github", ("audit", tail), ("bench", tail))
    with pytest.raises(_FAILURES) as caught:
        _triggers.contributed(root, mounted=_mounted)
    text = str(caught.value)
    assert "packages/bench [[ci.trigger]] entry 1" in text
    assert "'host-audit' is already the trigger packages/audit declares" in text


def test_a_cadence_that_is_not_one_is_refused(tmp_path: Path) -> None:
    text = _refusal(
        tmp_path,
        '\n[[ci.trigger]]\nname = "host-audit"\ntask = "extensions"\nevery = "2d"\n',
    )
    assert "ci.trigger[].every is '2d'" in text


def test_a_task_the_runner_does_not_mount_is_refused(tmp_path: Path) -> None:
    text = _refusal(
        tmp_path, '\n[[ci.trigger]]\nname = "host-audit"\ntask = "audit.hosts"\n'
    )
    assert "the runner mounts no task 'audit.hosts'" in text


def test_a_grant_a_secret_or_an_environment_is_refused(tmp_path: Path) -> None:
    for key in ("permissions", "secrets", "environment"):
        text = _refusal(
            tmp_path / key,
            f'\n[[ci.trigger]]\nname = "host-audit"\ntask = "extensions"\n'
            f'{key} = "x"\n',
        )
        assert f"[ci.trigger] has no key {key!r}" in text


def test_a_trigger_without_a_task_and_junk_lists_are_refused(tmp_path: Path) -> None:
    assert "names no task" in _refusal(tmp_path / "a", '\n[[ci.trigger]]\nname = "x"\n')
    assert "names no trigger" in _refusal(
        tmp_path / "b", '\n[[ci.trigger]]\ntask = "extensions"\n'
    )
    assert "runners must be a non-empty list of strings" in _refusal(
        tmp_path / "c",
        '\n[[ci.trigger]]\nname = "x"\ntask = "extensions"\nrunners = []\n',
    )
    assert "ci.trigger[].args is a list ([1]); it takes a list of strings" in _refusal(
        tmp_path / "d",
        '\n[[ci.trigger]]\nname = "x"\ntask = "extensions"\nargs = [1]\n',
    )


# --- the trigger, declared -----------------------------------------------------


def test_a_contributed_trigger_joins_the_workspace_with_its_defaults(
    tmp_path: Path,
) -> None:
    root = _workspace(
        tmp_path,
        "github",
        ("audit", '\n[[ci.trigger]]\nname = "host-audit"\ntask = "extensions"\n'),
    )
    everything = _triggers.triggers(root)
    assert [t.name for t in everything] == [*_triggers.TRIGGERS, "host-audit"]
    trigger = everything[-1]
    assert trigger.workflow == "host-audit.yml"
    assert trigger.events == ("schedule", "workflow_dispatch")
    assert trigger.cron == _triggers.cadence_to_cron("1d", salt="host-audit")
    (job,) = trigger.jobs
    # The defaults: the root contract's runners, the newest gate Python,
    # the job token and nothing more.
    assert job.matrix == "declared"
    assert job.runners == ("ubuntu-latest",) and job.pythons == ("3.14",)
    assert job.token == "job" and not job.writes and not job.environment
    assert _triggers.dispatchable(root) == (
        "pull-request",
        "audit",
        "maintenance",
        "host-audit",
    )
    assert _triggers.jobs_of(root, "host-audit") == ("host-audit",)
    entry, record = _triggers.entries_for(root, "host-audit", "host-audit")
    assert entry == _triggers.Entry(
        "host-audit", "host-audit", "extensions", (), source="packages/audit"
    )
    # A trigger with no gate job records its own row, last.
    assert record == _triggers.Entry(
        "host-audit",
        "host-audit",
        "ci.metrics.record",
        ("--trigger=host-audit", "--job={display}"),
        last=True,
    )
    # A root [[ci.tasks]] may attach to the contributed trigger too.
    (root / "workshop.toml").write_text(
        (root / "workshop.toml").read_text()
        + '\n[[ci.tasks]]\ntrigger = "host-audit"\ntask = "doctor"\n'
    )
    assert [
        e.task for e in _triggers.entries_for(root, "host-audit", "host-audit")
    ] == [
        "extensions",
        "doctor",
        "ci.metrics.record",
    ]


def test_the_runner_runs_a_contributed_triggers_task_on_its_day(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from datetime import date

    import livery.footman as footman

    monkeypatch.setattr(footman, "prog", lambda: "hse")
    root = _workspace(tmp_path, "github", AUDIT)
    seen: list[list[str]] = []

    def green(argv: list[str], env: dict[str, str]) -> int:
        seen.append(argv)
        return 0

    monkeypatch.setattr(_triggers, "today", lambda: date(2026, 9, 16))
    _triggers.run_trigger(
        root,
        "host-audit",
        "host-audit",
        os_label="windows-latest",
        python="3.12",
        spawn=green,
    )
    record = [
        "hse",
        "--profile=fm-profile-ci-metrics-record.json",
        "ci.metrics.record",
        "--trigger=host-audit",
        "--job=host-audit (windows-latest, 3.12)",
    ]
    # Off its day the task is skipped and the job still records its run.
    assert (
        seen == [record]
        and "runs every 2w; next on 2026-09-28, skipped" in capsys.readouterr().out
    )
    seen.clear()
    monkeypatch.setattr(_triggers, "today", lambda: date(2026, 9, 28))
    _triggers.run_trigger(
        root,
        "host-audit",
        "host-audit",
        os_label="windows-latest",
        python="3.12",
        spawn=green,
    )
    assert seen == [
        ["hse", "--profile=fm-profile-extensions.json", "extensions"],
        record,
    ]
    assert (
        "host-audit/host-audit: extensions (packages/audit)" in capsys.readouterr().out
    )


# --- the rendering, one declaration for every forge ----------------------------------


def _doc(text: str) -> dict[Any, Any]:
    docs = list(yaml.safe_load_all(text))
    loaded = docs[-1]
    assert isinstance(loaded, dict)
    return loaded


@pytest.mark.parametrize("kind", ("github", "gitea"))
def test_the_trigger_renders_as_its_own_workflow_on_github_and_gitea(
    tmp_path: Path, kind: str
) -> None:
    from livery.workshop._ci_generate import generate

    files = generate(_workspace(tmp_path, kind, AUDIT))
    text = files[f".{kind}/workflows/host-audit.yml"]
    doc = _doc(text)
    triggers = doc.get("on", doc.get(True))
    assert isinstance(triggers, dict)
    assert set(triggers) == {"schedule", "workflow_dispatch"}
    assert triggers["schedule"] == [
        {"cron": _triggers.cadence_to_cron("2w", salt="host-audit")}
    ]
    assert list(doc["jobs"]) == ["host-audit"]
    job = doc["jobs"]["host-audit"]
    assert "needs" not in job
    include = job["strategy"]["matrix"]["include"]
    assert [(e["os"], str(e["python"])) for e in include] == [
        ("ubuntu-latest", "3.12"),
        ("ubuntu-latest", "3.14"),
        ("windows-latest", "3.12"),
        ("windows-latest", "3.14"),
    ]
    run_step = next(s for s in job["steps"] if "ci.run" in str(s.get("run", "")))
    assert (
        'ci.run --trigger=host-audit --job=host-audit --os="$WORKSHOP_LEG_OS"'
        ' --python="$WORKSHOP_LEG_PY"' in run_step["run"]
    )
    assert run_step["env"]["WORKSHOP_LEG_OS"] == "${{ matrix.os }}"
    assert run_step["env"]["WORKSHOP_LEG_PY"] == "${{ matrix.python }}"
    # The job token and nothing more: read-only permissions on GitHub, no
    # write grant, no environment, no secret beyond the run's own.
    assert "environment" not in job
    if kind == "github":
        assert job["permissions"] == {"contents": "read"}
    else:
        assert "permissions" not in job
    assert set(re.findall(r"secrets\.([A-Za-z_]+)", yaml.safe_dump(job))) <= {
        "GITHUB_TOKEN"
    }
    # The builtin shells are untouched by the addition.
    expected = {
        f".{kind}/workflows/ci.yml",
        f".{kind}/workflows/govern.yml",
        f".{kind}/workflows/audit.yml",
        f".{kind}/workflows/maintenance.yml",
        f".{kind}/workflows/release.yml",
        f".{kind}/workflows/host-audit.yml",
    }
    if kind == "github":
        expected.add(".github/workflows/warm-cache.yml")
    assert {k for k in files if "workflows" in k} == expected


def test_the_trigger_renders_as_a_job_in_the_gitlab_document(tmp_path: Path) -> None:
    from livery.workshop._ci_generate import generate

    doc = _doc(generate(_workspace(tmp_path, "gitlab", AUDIT))[".gitlab-ci.yml"])
    job = doc["host-audit"]
    assert job["stage"] == "check"
    assert any("schedule" in str(rule.get("if", "")) for rule in job["rules"])
    assert any(
        "fm ci.run --trigger=host-audit --job=host-audit" in line
        for line in job["script"]
    )
    assert "variables" not in job or "FORGE_ADMIN_TOKEN" not in job["variables"]


# --- the removal ---------------------------------------------------------------


def test_removing_the_package_retires_its_workflow(tmp_path: Path) -> None:
    import shutil

    from livery.workshop._ci_generate import retired_files
    from livery.workshop._templates import apply_generated

    root = _workspace(tmp_path, "gitea", AUDIT)
    changed = apply_generated(root)
    assert ".gitea/workflows/host-audit.yml" in changed
    assert (root / ".gitea/workflows/host-audit.yml").is_file()
    # A person's own workflow beside the generated ones is never touched.
    (root / ".gitea/workflows/mine.yml").write_text("name: mine\non: push\n")
    assert retired_files(root) == ()
    shutil.rmtree(root / "packages" / "audit")
    assert [p.relative_to(root).as_posix() for p in retired_files(root)] == [
        ".gitea/workflows/host-audit.yml"
    ]
    changed = apply_generated(root)
    assert ".gitea/workflows/host-audit.yml (retired)" in changed
    assert not (root / ".gitea/workflows/host-audit.yml").exists()
    assert (root / ".gitea/workflows/mine.yml").is_file()
    assert retired_files(root) == ()
