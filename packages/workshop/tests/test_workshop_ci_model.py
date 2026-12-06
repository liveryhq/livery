"""Tests for Track 2A CI model: access, derived jobs, credentials, OIDC, CI hosts."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from livery.footman import Failed
from livery.forge import (
    ConcurrencySpec,
    CredentialSpec,
    HostStepSpec,
    OidcAudience,
    WorkflowRunFilter,
)
from livery.workshop import _points
from livery.workshop._ci_generate import generate
from livery.workshop._points import (
    HostContribution,
    Job,
    Point,
    contribute_host,
    contribute_job,
    contribute_trigger,
    declared,
    emitted_points,
    entries_for,
    register_credentials,
    register_oidc,
)


def _workspace(tmp_path: Path, extra_toml: str = "", *, kind: str = "github") -> Path:
    root = tmp_path / "ws"
    root.mkdir(parents=True, exist_ok=True)
    (root / "workshop.toml").write_text(
        "[workspace]\nextensions = []\n\n"
        f'[forge]\nkind = "{kind}"\nowner = "acme"\n\n'
        '[ci]\nrunners = ["ubuntu-latest"]\npython-versions = ["3.13"]\n' + extra_toml,
        encoding="utf-8",
    )
    (root / "pyproject.toml").write_text(
        '[project]\nname = "demo"\nrequires-python = ">=3.11"\n', encoding="utf-8"
    )
    return root


def test_untrusted_trigger_refuses_write_and_admin_access(tmp_path: Path) -> None:
    for level in ("write", "admin"):
        root = _workspace(
            tmp_path / level,
            f'\n[[ci.tasks]]\ntrigger = "pull-request"\ntask = "doctor"\n'
            f'access = "{level}"\n',
        )
        with pytest.raises(
            Failed, match="untrusted trigger 'pull-request' permits 'minimal'"
        ):
            declared(root)


def test_scheduled_and_release_refuse_admin_access(tmp_path: Path) -> None:
    for trig in ("scheduled", "release"):
        root = _workspace(
            tmp_path / trig,
            f'\n[[ci.tasks]]\ntrigger = "{trig}"\ntask = "doctor"\naccess = "admin"\n',
        )
        with pytest.raises(
            Failed, match=f"trigger {trig!r} does not permit 'admin' access"
        ):
            declared(root)


def test_pull_request_target_refuses_non_isolated_job() -> None:
    state = _points.snapshot()
    try:
        contribute_trigger(
            Point(
                "queue",
                "queue.yml",
                ("pull_request_target",),
                trust="trusted",
                pull_request_types=("labeled",),
            ),
            extension="queue",
        )
        with pytest.raises(Failed, match="pull_request_target"):
            contribute_job("queue", Job("queue", access="write"), extension="queue")
    finally:
        _points.restore(state)


def test_oidc_on_non_write_access_refuses() -> None:
    state = _points.snapshot()
    try:
        for bad in ("minimal", "admin"):
            with pytest.raises(
                Failed, match="OIDC identity tokens require access = 'write'"
            ):
                contribute_job(
                    "merge",
                    Job(
                        f"bad-{bad}",
                        access=bad,
                        oidc_audiences=(
                            OidcAudience(audience="pypi", reads_as="PYPI_ID_TOKEN"),
                        ),
                    ),
                    extension="ext",
                )
    finally:
        _points.restore(state)


def test_derived_jobs_group_tasks_by_access_and_matrix(tmp_path: Path) -> None:
    root = _workspace(
        tmp_path,
        """
[[ci.tasks]]
trigger = "scheduled"
task = "doctor"
runners = ["ubuntu-latest", "macos-latest"]

[[ci.tasks]]
trigger = "scheduled"
task = "check"
runners = ["ubuntu-latest", "macos-latest"]

[[ci.tasks]]
trigger = "merge"
task = "doctor"
access = "minimal"

[[ci.tasks]]
trigger = "merge"
task = "janitor"
access = "write"
""",
    )
    pts = {p.name: p for p in emitted_points(root)}
    # Scheduled tasks sharing (minimal, [ubuntu-latest, macos-latest]) share one job.
    sched_derived = [
        j for j in pts["scheduled"].jobs if j.name.startswith("scheduled-minimal")
    ]
    assert len(sched_derived) == 1
    assert sched_derived[0].matrix == "declared"
    assert sched_derived[0].runners == ("ubuntu-latest", "macos-latest")
    assert [
        e.task for e in entries_for(root, "scheduled", sched_derived[0].name)[:2]
    ] == [
        "doctor",
        "check",
    ]

    # Merge derives distinct jobs for minimal vs write access.
    merge_jobs = {j.name: j for j in pts["merge"].jobs}
    assert "merge-minimal" in merge_jobs and "merge-write" in merge_jobs
    assert merge_jobs["merge-minimal"].environment == ""
    assert merge_jobs["merge-write"].environment == "automation"

    ci_doc = yaml.safe_load(generate(root)[".github/workflows/ci.yml"])
    assert "environment" not in ci_doc["jobs"]["merge-minimal"]
    assert ci_doc["jobs"]["merge-write"]["environment"] == "automation"


def test_extension_credentials_and_oidc_bind_only_to_declaring_extensions_write_jobs(
    tmp_path: Path,
) -> None:
    root = _workspace(tmp_path)
    state = _points.snapshot()
    try:
        register_credentials(
            "uploader",
            (
                CredentialSpec(
                    name="pkg-index",
                    access="write",
                    reads_as="UPLOAD_TOKEN",
                    secret="EXT_UPLOAD_SECRET",
                    extension="uploader",
                ),
            ),
        )
        register_oidc(
            "uploader",
            (
                OidcAudience(
                    audience="pypi", reads_as="PYPI_ID_TOKEN", extension="uploader"
                ),
            ),
        )
        contribute_job(
            "merge",
            Job("upload-write", access="write"),
            extension="uploader",
        )
        contribute_job(
            "merge",
            Job("upload-min", access="minimal"),
            extension="uploader",
        )
        contribute_job(
            "merge",
            Job("other-write", access="write"),
            extension="other-ext",
        )

        # GitHub Actions
        gh_doc = yaml.safe_load(generate(root)[".github/workflows/ci.yml"])
        uw = gh_doc["jobs"]["upload-write"]
        assert uw["permissions"]["id-token"] == "write"
        uw_step = next(s for s in uw["steps"] if s.get("name") == "Upload-write")
        assert uw_step["env"]["UPLOAD_TOKEN"] == "${{ secrets.EXT_UPLOAD_SECRET }}"

        um = gh_doc["jobs"]["upload-min"]
        assert "id-token" not in (um.get("permissions") or {})
        um_step = next(s for s in um["steps"] if s.get("name") == "Upload-min")
        assert "UPLOAD_TOKEN" not in (um_step.get("env") or {})

        ow = gh_doc["jobs"]["other-write"]
        assert "id-token" not in (ow.get("permissions") or {})
        ow_step = next(s for s in ow["steps"] if s.get("name") == "Other-write")
        assert "UPLOAD_TOKEN" not in (ow_step.get("env") or {})

        # GitLab CI renders id_tokens on uploader's write job only.
        gl_root = _workspace(tmp_path / "gl", kind="gitlab")
        gl_doc = yaml.safe_load(generate(gl_root)[".gitlab-ci.yml"])
        assert gl_doc["upload-write"]["id_tokens"] == {"PYPI_ID_TOKEN": {"aud": "pypi"}}
        assert (
            gl_doc["upload-write"]["variables"]["UPLOAD_TOKEN"] == "$EXT_UPLOAD_SECRET"
        )
        assert "id_tokens" not in gl_doc["upload-min"]
        assert "id_tokens" not in gl_doc["other-write"]
    finally:
        _points.restore(state)


def test_ci_host_decouples_from_repo_forge_and_applies_host_contributions(
    tmp_path: Path,
) -> None:
    # GitHub repository rendered with GitLab CI host via [ci] host override.
    root = _workspace(tmp_path / "split", 'host = "gitlab-ci"\n', kind="github")
    files = generate(root)
    assert ".gitlab-ci.yml" in files
    assert not any(p.startswith(".github/workflows/") for p in files)

    # Host-keyed step renders on github-actions and not on gitlab-ci.
    state = _points.snapshot()
    try:
        contribute_host(
            HostContribution(
                host="github-actions",
                access="write",
                permissions=(("deployments", "write"),),
                steps=(HostStepSpec(name="Notify host", run="echo ok"),),
                extension="notifier",
            )
        )
        contribute_job(
            "merge",
            Job("notify", access="write"),
            extension="notifier",
        )
        gh_root = _workspace(tmp_path / "gh", kind="github")
        gh_doc = yaml.safe_load(generate(gh_root)[".github/workflows/ci.yml"])
        assert gh_doc["jobs"]["notify"]["permissions"]["deployments"] == "write"
        assert any(
            s.get("name") == "Notify host" for s in gh_doc["jobs"]["notify"]["steps"]
        )

        gl_doc = yaml.safe_load(generate(root)[".gitlab-ci.yml"])
        assert not any("echo ok" in str(line) for line in gl_doc["notify"]["script"])
    finally:
        _points.restore(state)


def test_workflow_run_and_queue_trigger_render_cleanly(tmp_path: Path) -> None:
    root = _workspace(tmp_path)
    state = _points.snapshot()
    try:
        contribute_trigger(
            Point(
                "queue",
                "queue.yml",
                ("push", "pull_request_target", "workflow_run"),
                trust="trusted",
                pull_request_types=("labeled",),
                workflow_run=WorkflowRunFilter(workflows=("ci",), types=("completed",)),
                concurrency=ConcurrencySpec(
                    group="merge-queue", cancel_in_progress=False
                ),
            ),
            extension="queue",
        )
        contribute_job(
            "queue",
            Job(
                "queue",
                access="write",
                environment="automation",
                isolated="livery.workshop._govern_entry",
            ),
            extension="queue",
        )
        wf_text = generate(root)[".github/workflows/queue.yml"]
        doc = yaml.safe_load(wf_text)
        triggers = doc.get("on", doc.get(True))
        assert triggers["workflow_run"] == {"workflows": ["ci"], "types": ["completed"]}
        assert triggers["pull_request_target"] == {"types": ["labeled"]}
        assert doc["concurrency"] == {
            "group": "merge-queue",
            "cancel-in-progress": False,
        }
        assert "tomllib" not in wf_text
        assert "uv run --isolated --no-project" in wf_text
    finally:
        _points.restore(state)
