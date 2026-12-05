"""Read-only fork-PR detection and state-store write isolation tests."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from livery import git
from livery.forge import Job
from livery.forge.testing import FakeForge
from livery.workshop import (
    _ci_context,
    _ci_tasks,
    _fold,
    _legs,
    _metrics,
    _proved,
    _speed_tasks,
    _traces,
)
from livery.workshop._ci_context import RunContext, run_context, state_store
from workshop_seeds import Seeds, _seed_home, pushed, seed_copier  # noqa: F401


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, capture_output=True, text=True, check=True
    ).stdout


def _event_file(tmp_path: Path, payload: dict[str, Any]) -> str:
    path = tmp_path / "event.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    return str(path)


# --- Fork PR detection across GitHub, Gitea, and GitLab ----------------------


@pytest.mark.parametrize("forge", ("github", "gitea"))
def test_fork_pr_detected_from_github_and_gitea_event_payload(
    tmp_path: Path, forge: str
) -> None:
    fork_event = _event_file(
        tmp_path,
        {
            "pull_request": {
                "number": 12,
                "head": {
                    "sha": "a" * 40,
                    "ref": "feat/contrib",
                    "repo": {"full_name": "contributor/livery"},
                },
                "base": {
                    "ref": "main",
                    "repo": {"full_name": "liveryhq/livery"},
                },
            }
        },
    )
    env = {
        "GITHUB_ACTIONS": "true",
        "GITHUB_RUN_ID": "401",
        "GITHUB_EVENT_NAME": "pull_request",
        "GITHUB_REF": "refs/pull/12/merge",
        "GITHUB_EVENT_PATH": fork_event,
    }
    if forge == "gitea":
        env["GITEA_ACTIONS"] = "true"
    ctx = run_context(env)
    assert ctx is not None
    assert ctx.forge == forge
    assert ctx.is_fork_pr is True


def test_same_repo_pr_is_not_fork_case_insensitively(tmp_path: Path) -> None:
    same_event = _event_file(
        tmp_path,
        {
            "pull_request": {
                "number": 13,
                "head": {
                    "sha": "b" * 40,
                    "ref": "feat/local",
                    "repo": {"full_name": "LiveryHQ/Livery"},
                },
                "base": {
                    "ref": "main",
                    "repo": {"full_name": "liveryhq/livery"},
                },
            }
        },
    )
    ctx = run_context(
        {
            "GITHUB_ACTIONS": "true",
            "GITHUB_RUN_ID": "402",
            "GITHUB_EVENT_NAME": "pull_request",
            "GITHUB_REF": "refs/pull/13/merge",
            "GITHUB_EVENT_PATH": same_event,
        }
    )
    assert ctx is not None
    assert ctx.is_fork_pr is False


def test_deleted_or_null_head_repo_defaults_safe_to_fork_pr(tmp_path: Path) -> None:
    deleted_fork = _event_file(
        tmp_path,
        {
            "pull_request": {
                "number": 14,
                "head": {
                    "sha": "c" * 40,
                    "ref": "feat/deleted",
                    "repo": None,
                },
                "base": {
                    "ref": "main",
                    "repo": {"full_name": "liveryhq/livery"},
                },
            }
        },
    )
    ctx = run_context(
        {
            "GITHUB_ACTIONS": "true",
            "GITHUB_RUN_ID": "403",
            "GITHUB_EVENT_NAME": "pull_request",
            "GITHUB_REF": "refs/pull/14/merge",
            "GITHUB_EVENT_PATH": deleted_fork,
        }
    )
    assert ctx is not None
    assert ctx.is_fork_pr is True


def test_push_event_is_never_a_fork_pr(tmp_path: Path) -> None:
    ctx = run_context(
        {
            "GITHUB_ACTIONS": "true",
            "GITHUB_RUN_ID": "404",
            "GITHUB_EVENT_NAME": "push",
            "GITHUB_REF": "refs/heads/main",
        }
    )
    assert ctx is not None
    assert ctx.is_fork_pr is False


def test_gitlab_fork_mr_detection_and_safe_default() -> None:
    fork_gl = run_context(
        {
            "GITLAB_CI": "true",
            "CI_PIPELINE_ID": "501",
            "CI_PIPELINE_SOURCE": "merge_request_event",
            "CI_COMMIT_REF_NAME": "feat/fork",
            "CI_COMMIT_SHA": "d" * 40,
            "CI_MERGE_REQUEST_IID": "21",
            "CI_MERGE_REQUEST_SOURCE_PROJECT_PATH": "contrib/livery",
            "CI_PROJECT_PATH": "liveryhq/livery",
        }
    )
    assert fork_gl is not None and fork_gl.is_fork_pr is True

    same_gl = run_context(
        {
            "GITLAB_CI": "true",
            "CI_PIPELINE_ID": "502",
            "CI_PIPELINE_SOURCE": "merge_request_event",
            "CI_COMMIT_REF_NAME": "feat/same",
            "CI_COMMIT_SHA": "e" * 40,
            "CI_MERGE_REQUEST_IID": "22",
            "CI_MERGE_REQUEST_SOURCE_PROJECT_PATH": "LiveryHQ/Livery",
            "CI_PROJECT_PATH": "liveryhq/livery",
        }
    )
    assert same_gl is not None and same_gl.is_fork_pr is False

    deleted_gl = run_context(
        {
            "GITLAB_CI": "true",
            "CI_PIPELINE_ID": "503",
            "CI_PIPELINE_SOURCE": "merge_request_event",
            "CI_COMMIT_REF_NAME": "feat/gone",
            "CI_COMMIT_SHA": "f" * 40,
            "CI_MERGE_REQUEST_IID": "23",
            "CI_MERGE_REQUEST_SOURCE_PROJECT_PATH": "",
            "CI_PROJECT_PATH": "liveryhq/livery",
        }
    )
    assert deleted_gl is not None and deleted_gl.is_fork_pr is True

    # Live GitLab CE runs fork MR pipelines inside the fork project so
    # CI_PROJECT_PATH equals CI_MERGE_REQUEST_SOURCE_PROJECT_PATH while
    # CI_MERGE_REQUEST_PROJECT_PATH holds the upstream target project.
    fork_in_fork_gl = run_context(
        {
            "GITLAB_CI": "true",
            "CI_PIPELINE_ID": "504",
            "CI_PIPELINE_SOURCE": "merge_request_event",
            "CI_COMMIT_REF_NAME": "feat/fork",
            "CI_COMMIT_SHA": "1" * 40,
            "CI_MERGE_REQUEST_IID": "24",
            "CI_PROJECT_PATH": "contrib/livery",
            "CI_MERGE_REQUEST_SOURCE_PROJECT_PATH": "contrib/livery",
            "CI_MERGE_REQUEST_PROJECT_PATH": "liveryhq/livery",
        }
    )
    assert fork_in_fork_gl is not None and fork_in_fork_gl.is_fork_pr is True


# --- Read-only isolation: zero git push / state-store writes on fork PR ------


def test_fork_pr_performs_zero_state_store_writes_across_all_ci_steps(
    seeds: Seeds,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    work = seeds("pushed", pushed) / "work"
    (work / "workshop.toml").write_text(
        '[workspace]\nextensions = []\n\n[forge]\nkind = "github"\nowner = "owner"\n'
        '[ci]\nrunners = ["ubuntu-latest"]\npython-versions = ["3.14"]\n'
        "profile = true\n",
        encoding="utf-8",
    )
    (work / "pyproject.toml").write_text(
        '[project]\nname = "demo"\nrequires-python = ">=3.14"\n', encoding="utf-8"
    )
    head = _git(work, "rev-parse", "HEAD").strip()

    fork_run = RunContext(
        "github",
        "901",
        "pull_request",
        "refs/pull/77/merge",
        head_sha=head,
        base_ref="main",
        leg="check-ubuntu-latest-3.14",
        head_ref="feat/contrib",
        attempt="1",
        pull_request=77,
        is_fork_pr=True,
    )
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("GITHUB_RUN_ID", fork_run.run_id)
    monkeypatch.setattr(_ci_context, "run_context", lambda environ=None: fork_run)

    # Every state-store write must be skipped; spy on git.put / git.drop_many.
    def _forbid(*args: object, **kwargs: object) -> str:
        raise AssertionError(f"fork PR must never mutate origin: {args} {kwargs}")

    monkeypatch.setattr(git, "put", _forbid)
    monkeypatch.setattr(git, "drop", _forbid)
    monkeypatch.setattr(git, "drop_many", _forbid)

    # 1. leg_base reads main only (never collides with upstream branch of same name).
    assert _proved.leg_base(fork_run) == _proved.MAIN

    # 2. plan_legs skips write_shard_plan and prints read-only notice.
    out_file = tmp_path / "gh_output.txt"
    _matrix, _planned = _legs.plan_legs(work, run=fork_run, output=out_file)
    assert (
        "fork PR: read-only mode, skipping state-store writes"
        in capsys.readouterr().out
    )

    # 3. put_leg writes locally to .workshop/run-legs/ with zero pushes.
    trace = tmp_path / "trace.json"
    trace.write_text(
        json.dumps(
            {
                "traceEvents": [
                    {
                        "ph": "X",
                        "cat": "task",
                        "name": "check",
                        "pid": 1,
                        "tid": 1,
                        "ts": 0,
                        "dur": 5000,
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    plat = _proved.Platform(os="Linux", image="20261205.1", python="3.14.6")
    _proved.spool_proved_observations(
        work,
        [
            _proved.Observation(
                step="lint.ruff",
                target=".",
                verdict=_proved.GREEN,
                fingerprint="a" * 64,
                platform=plat,
                run=fork_run.run_id,
                sha=head,
                branch="feat/contrib",
            )
        ],
        base=_proved.MAIN,
        leg="check-ubuntu-latest-3-14",
    )
    _lines, why = _metrics.put_leg(
        work,
        fork_run,
        job="check (ubuntu-latest, 3.14)",
        label=fork_run.leg,
        trace=trace,
    )
    assert why == ""

    # 4. fold_run skips flushing deferred proved observations on fork PR.
    _fold.fold_run(work, fork_run, folders={})
    assert (
        "fork PR: read-only mode, skipping state-store writes"
        in capsys.readouterr().out
    )

    # 5. metrics.collect and drop_halves skip all writes.
    fake = FakeForge()
    fake.create_repo("owner", "repo")
    repo = fake.repository("owner", "repo")
    collect_lines = _metrics.collect(work, repo, fork_run, sha=head)
    assert collect_lines == ["  fork PR: read-only mode, skipping state-store writes"]
    drop_lines = _metrics.drop_halves(
        work, repo, fork_run, sha=head, job="gate", writers=("check",)
    )
    assert drop_lines == ["  fork PR: read-only mode, skipping state-store writes"]

    # 6. traces.push and traces.about skip all writes.
    assert (
        _traces.push(
            work,
            trace,
            job="check (ubuntu-latest, 3.14)",
            leg=fork_run.leg,
            run=fork_run,
        )
        == "fork PR: read-only mode, skipping state-store writes"
    )
    assert _traces.about(work, run=fork_run) == ""

    # 7. _stamp_green_tree skips proved/trees write.
    _ci_tasks._stamp_green_tree(
        work,
        (
            Job(
                1,
                "check (ubuntu-latest, 3.14)",
                "completed",
                "success",
                "",
                "",
                (),
            ),
        ),
    )
    assert (
        "fork PR: read-only mode, skipping state-store writes"
        in capsys.readouterr().out
    )

    # 8. proved helpers skip all writes on fork PR.
    assert (
        _proved.put_proved_part(
            work,
            extension="coverage",
            base="main",
            leg=fork_run.leg,
            unit="packages/a",
            row_key="k",
            payload={"x": 1},
        )
        == ""
    )
    assert (
        _proved.record_selection_measure(
            work,
            run=fork_run,
            selection=_proved.ItemSelection(
                selected=("tests/test_a.py",), skipped=(), reasons={}, fingerprints={}
            ),
            durations={"tests/test_a.py": 1.0},
            step="test.pytest",
        )
        == ""
    )
    # 9. speed judge does not apply/push marks on fork PR.
    assert _speed_tasks.judge_flow(work, fork_run) == []


def test_non_fork_pr_still_reports_state_store_write_failures_loudly(
    seeds: Seeds, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    work = seeds("pushed", pushed) / "work"
    head = _git(work, "rev-parse", "HEAD").strip()
    same_repo_run = RunContext(
        "github",
        "902",
        "pull_request",
        "refs/pull/78/merge",
        head_sha=head,
        base_ref="main",
        leg="check-ubuntu-latest-3.14",
        head_ref="feat/trusted",
        attempt="1",
        pull_request=78,
        is_fork_pr=False,
    )
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("GITHUB_RUN_ID", same_repo_run.run_id)
    monkeypatch.setattr(_ci_context, "run_context", lambda environ=None: same_repo_run)

    # Break origin so pushing fails; non-fork PR must NOT swallow or skip it.
    _git(work, "remote", "set-url", "origin", str(tmp_path / "missing.git"))
    trace = tmp_path / "trace.json"
    trace.write_text(
        json.dumps(
            {
                "traceEvents": [
                    {
                        "ph": "X",
                        "cat": "task",
                        "name": "check",
                        "pid": 1,
                        "tid": 1,
                        "ts": 0,
                        "dur": 5000,
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    assert (
        _metrics.put_leg(
            work,
            same_repo_run,
            job="check (ubuntu-latest, 3.14)",
            label=same_repo_run.leg,
            trace=trace,
        )[1]
        == ""
    )
    fake = FakeForge()
    fake.create_repo("owner", "repo")
    lines = _metrics.collect(
        work, fake.repository("owner", "repo"), same_repo_run, sha=head
    )
    joined = "\n".join(lines)
    assert "fork PR" not in joined
    assert (
        "the per-run refs stay" in joined or "could not" in joined or "failed" in joined
    )
    assert (
        _proved.write_observations(
            work,
            [
                _proved.Observation(
                    step="lint.ruff",
                    target=".",
                    verdict=_proved.GREEN,
                    fingerprint="b" * 64,
                    platform=_proved.Platform(os="Linux", image="1", python="3.14.6"),
                    run=same_repo_run.run_id,
                    sha=head,
                    branch="feat/trusted",
                )
            ],
            base="feat-trusted",
            leg="check-ubuntu-latest-3-14",
            store=state_store(work),
        )
        != ""
    )
