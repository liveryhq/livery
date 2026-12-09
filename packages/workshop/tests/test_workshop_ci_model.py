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


def test_trigger_and_access_registration_refusals_and_accessors() -> None:
    from livery.workshop._points import (
        contributed_triggers,
        declared_credentials,
        declared_oidc,
        point_has_job,
    )

    state = _points.snapshot()
    try:
        with pytest.raises(Failed, match="builtin trigger"):
            contribute_trigger(
                Point("merge", "merge.yml", ("push",)), extension="ext-a"
            )
        with pytest.raises(Failed, match="not a valid trigger name"):
            contribute_trigger(
                Point("Bad_Name", "bad.yml", ("push",)), extension="ext-a"
            )
        contribute_trigger(Point("custom", "custom.yml", ("push",)), extension="ext-a")
        with pytest.raises(Failed, match="contributed already"):
            contribute_trigger(
                Point("custom", "custom.yml", ("push",)), extension="ext-b"
            )
        assert any(item.point.name == "custom" for item in contributed_triggers())
        assert point_has_job("nonexistent-point", "check") is False

        register_credentials(
            "ext-a",
            (
                CredentialSpec(
                    name="admin-key",
                    access="admin",
                    reads_as="ADMIN_KEY",
                    extension="ext-a",
                ),
            ),
        )
        register_oidc(
            "ext-a",
            (
                OidcAudience(
                    audience="pypi", reads_as="PYPI_ID_TOKEN", extension="ext-a"
                ),
            ),
        )
        assert any(c.name == "admin-key" for c in declared_credentials())
        assert any(o.audience == "pypi" for o in declared_oidc())

        contribute_job("merge", Job("admin-job", access="admin"), extension="ext-a")
        merge_point = next(p for p in _points.points(None) if p.name == "merge")
        admin_job = next(j for j in merge_point.jobs if j.name == "admin-job")
        assert admin_job.token == "admin"
        assert admin_job.environment == "govern"
        assert any(c.name == "admin-key" for c in admin_job.credentials)
    finally:
        _points.restore(state)


def test_derived_tasks_edge_cases_and_refusals(tmp_path: Path) -> None:
    # Isolated task with args, package, duplicate slug disambiguation,
    # admin task on merge, and multi-matrix scheduled jobs.
    root = _workspace(
        tmp_path / "derived",
        """
[[ci.tasks]]
trigger = "merge"
isolated = "demo.pkg._entry"
isolated-args = ["--once"]
isolated-package = "demo-pkg"
access = "write"

[[ci.tasks]]
trigger = "merge"
isolated = "demo.other._entry"
access = "write"

[[ci.tasks]]
trigger = "merge"
task = "workflow.configure"
access = "admin"

[[ci.tasks]]
trigger = "scheduled"
task = "doctor"
pythons = ["3.12"]

[[ci.tasks]]
trigger = "scheduled"
task = "check"
pythons = ["3.13"]
""",
    )
    pts = {p.name: p for p in emitted_points(root)}
    merge_jobs = {j.name: j for j in pts["merge"].jobs}
    assert "merge-entry" in merge_jobs
    assert "merge-entry-2" in merge_jobs
    assert merge_jobs["merge-entry"].isolated_args == ("--once",)
    assert merge_jobs["merge-entry"].isolated_package == "demo-pkg"
    assert "merge-admin" in merge_jobs
    assert merge_jobs["merge-admin"].token == "admin"
    assert merge_jobs["merge-admin"].environment == "govern"

    sched_jobs = {j.name: j for j in pts["scheduled"].jobs}
    assert "scheduled-minimal-1" in sched_jobs
    assert "scheduled-minimal-2" in sched_jobs
    assert sched_jobs["scheduled-minimal-1"].pythons == ("3.12",)
    assert sched_jobs["scheduled-minimal-2"].pythons == ("3.13",)

    # Refusals on malformed [[ci.tasks]].
    for name, snippet, pattern in (
        (
            "empty-runners",
            '[[ci.tasks]]\ntrigger = "merge"\ntask = "doctor"\nrunners = []\n',
            "runners must be a non-empty",
        ),
        (
            "empty-pythons",
            '[[ci.tasks]]\ntrigger = "merge"\ntask = "doctor"\npythons = []\n',
            "pythons must be a non-empty",
        ),
        (
            "env-minimal",
            '[[ci.tasks]]\ntrigger = "merge"\ntask = "doctor"\n'
            'environment = "automation"\n',
            "requires access = 'write' or 'admin'",
        ),
        ("no-task", '[[ci.tasks]]\ntrigger = "merge"\n', "names no task"),
    ):
        bad = _workspace(tmp_path / name, "\n" + snippet)
        with pytest.raises(Failed, match=pattern):
            declared(bad)


def test_ci_generate_helpers_pull_request_shards_and_checkout_refusals(
    tmp_path: Path,
) -> None:
    from livery.workshop._ci_generate import (
        _actions_workflow,
        _facts,
        _gitlab_document,
        checkout_inputs,
        matrix_for_leg_counts,
        retired_files,
    )
    from livery.workshop._queries import QueryError

    # pull-request-shards configures PR shard counts independently.
    root = _workspace(
        tmp_path / "shards",
        '[ci.shards]\n"ubuntu-latest" = 2\n'
        '[ci.pull-request-shards]\n"ubuntu-latest" = 1\n',
    )
    facts = _facts(root)
    assert facts["shards"] == {"ubuntu-latest": 2}
    assert facts["pull_request_shards"] == {"ubuntu-latest": 1}

    # matrix_for_leg_counts covers sharded (single + multi) and unsharded modes.
    unsharded = matrix_for_leg_counts(["ubuntu-latest"], ["3.13"], {}, sharded=False)
    assert unsharded == {"os": ["ubuntu-latest"], "python": ["3.13"]}
    sharded = matrix_for_leg_counts(
        ["ubuntu-latest", "macos-latest"],
        ["3.13"],
        {("ubuntu-latest", "3.13"): 2, "macos-latest": 1},
        sharded=True,
    )
    assert sharded["include"] == [
        {"os": "ubuntu-latest", "python": "3.13", "shard": "1of2"},
        {"os": "ubuntu-latest", "python": "3.13", "shard": "2of2"},
        {"os": "macos-latest", "python": "3.13"},
    ]

    # Compatibility rendering helpers produce valid GitHub, Gitea, and GitLab YAML.
    gh_ci = _actions_workflow(facts, "fm", "ci.yml", forge="github")
    assert "jobs:" in gh_ci
    gt_ci = _actions_workflow(facts, "fm", "ci.yml", forge="gitea")
    assert "jobs:" in gt_ci
    gl_ci = _gitlab_document(facts, "fm")
    assert "stages:" in gl_ci

    # checkout_inputs refuses reserved checkout keys and non-string values.
    with pytest.raises(QueryError, match="answers ref"):
        checkout_inputs({"ext": {"ref": "main"}}, lambda _name: None)
    with pytest.raises(QueryError, match="value is a string"):
        checkout_inputs({"ext": {"lfs": True}}, lambda _name: None)

    # retired_files discovers stale generated workflow files only.
    wf_dir = root / ".github" / "workflows"
    wf_dir.mkdir(parents=True)
    stale = wf_dir / "old-retired.yml"
    stale.write_text("# Generated by the workshop from workshop.toml\nname: old\n")
    hand = wf_dir / "custom.yml"
    hand.write_text("# Hand-written workflow\nname: custom\n")
    assert retired_files(root) == (stale,)


def test_main_check_never_skips_legs_and_check_across_all_ci_hosts(
    tmp_path: Path,
) -> None:
    # 1. GitHub Actions with dynamic legs (sharded + selection) and static legs.
    gh_dyn = tmp_path / "gh-dyn"
    gh_dyn.mkdir()
    (gh_dyn / "workshop.toml").write_text(
        "[workspace]\nextensions = []\n\n"
        '[forge]\nkind = "github"\nowner = "acme"\n\n'
        '[ci]\nrunners = ["ubuntu-latest", "macos-latest"]\n'
        'python-versions = ["3.13"]\n'
        'shards = { "ubuntu-latest" = 2, "macos-latest" = 2 }\n'
        'main-check = "never"\n',
        encoding="utf-8",
    )
    (gh_dyn / "pyproject.toml").write_text(
        '[project]\nname = "demo"\nrequires-python = ">=3.11"\n', encoding="utf-8"
    )
    pkg = gh_dyn / "packages" / "alpha"
    pkg.mkdir(parents=True)
    (pkg / "workshop.toml").write_text(
        'name = "demo-alpha"\nextensions = []\n[tests]\nselection = "on"\n',
        encoding="utf-8",
    )
    gh_doc = yaml.safe_load(generate(gh_dyn)[".github/workflows/ci.yml"])
    assert gh_doc["jobs"]["legs"]["if"] == "github.event_name != 'push'"
    assert "github.event_name != 'push'" in gh_doc["jobs"]["check"]["if"]
    assert gh_doc["jobs"]["gate"]["if"] == "always()"
    gate_checkout = next(
        s for s in gh_doc["jobs"]["gate"]["steps"] if "checkout" in s.get("uses", "")
    )
    assert gate_checkout["with"]["fetch-depth"] == 0
    assert any(
        "ci.run --trigger=pull-request --job=gate" in s.get("run", "")
        for s in gh_doc["jobs"]["gate"]["steps"]
    )

    # 2. GitHub Actions with static legs (PR-runner subset, no dynamic selection).
    gh_static = tmp_path / "gh-static"
    gh_static.mkdir()
    (gh_static / "workshop.toml").write_text(
        "[workspace]\nextensions = []\n\n"
        '[forge]\nkind = "github"\nowner = "acme"\n\n'
        '[ci]\nrunners = ["ubuntu-latest", "macos-latest"]\n'
        'pull-request-runners = ["ubuntu-latest"]\n'
        'python-versions = ["3.13"]\n'
        'main-check = "never"\n',
        encoding="utf-8",
    )
    (gh_static / "pyproject.toml").write_text(
        '[project]\nname = "demo"\nrequires-python = ">=3.11"\n', encoding="utf-8"
    )
    gh_static_doc = yaml.safe_load(generate(gh_static)[".github/workflows/ci.yml"])
    assert gh_static_doc["jobs"]["legs"]["if"] == "github.event_name != 'push'"
    assert gh_static_doc["jobs"]["check"]["if"] == "github.event_name != 'push'"

    # 3. Gitea Actions without legs job (single runner) still guards check job.
    gt_root = _workspace(tmp_path / "gitea", 'main-check = "never"\n', kind="gitea")
    gt_doc = yaml.safe_load(generate(gt_root)[".gitea/workflows/ci.yml"])
    assert "legs" not in gt_doc["jobs"]
    assert gt_doc["jobs"]["check"]["if"] == "github.event_name != 'push'"
    assert gt_doc["jobs"]["gate"]["if"] == "always()"

    # 4. GitLab CI excludes push-to-main from check and marks gate's need optional.
    gl_root = _workspace(tmp_path / "gitlab", 'main-check = "never"\n', kind="gitlab")
    gl_doc = yaml.safe_load(generate(gl_root)[".gitlab-ci.yml"])
    check_rules = str(gl_doc["check"]["rules"])
    assert (
        '$CI_COMMIT_BRANCH == "main" && $CI_PIPELINE_SOURCE == "push"'
        not in check_rules
    )
    assert "merge_request_event" in check_rules
    assert gl_doc["gate"]["needs"] == [{"job": "check", "optional": True}]

    # 5. Enabling queue automatically defaults main-check to "never" in rendered CI.
    q_root = tmp_path / "queue-auto"
    q_root.mkdir()
    (q_root / "workshop.toml").write_text(
        '[workspace]\nextensions = ["queue"]\n\n'
        '[forge]\nkind = "github"\nowner = "acme"\n\n'
        '[ci]\nrunners = ["ubuntu-latest"]\npython-versions = ["3.13"]\n',
        encoding="utf-8",
    )
    (q_root / "pyproject.toml").write_text(
        '[project]\nname = "demo"\nrequires-python = ">=3.11"\n', encoding="utf-8"
    )
    q_doc = yaml.safe_load(generate(q_root)[".github/workflows/ci.yml"])
    assert q_doc["jobs"]["check"]["if"] == "github.event_name != 'push'"
    assert q_doc["jobs"]["gate"]["if"] == "always()"
    q_gate_checkout = next(
        s for s in q_doc["jobs"]["gate"]["steps"] if "checkout" in s.get("uses", "")
    )
    assert q_gate_checkout["with"]["fetch-depth"] == 0
    assert any(
        "ci.run --trigger=pull-request --job=gate" in s.get("run", "")
        for s in q_doc["jobs"]["gate"]["steps"]
    )


def test_pull_request_labeled_type_depends_on_runner_narrowing(tmp_path: Path) -> None:
    full_pr = tmp_path / "full-pr"
    full_pr.mkdir()
    (full_pr / "workshop.toml").write_text(
        "[workspace]\nextensions = []\n\n"
        '[forge]\nkind = "github"\nowner = "acme"\n\n'
        '[ci]\nrunners = ["ubuntu-latest", "macos-latest"]\n'
        'pull-request-runners = ["ubuntu-latest", "macos-latest"]\n'
        'python-versions = ["3.13"]\n',
        encoding="utf-8",
    )
    (full_pr / "pyproject.toml").write_text(
        '[project]\nname = "demo"\nrequires-python = ">=3.11"\n', encoding="utf-8"
    )
    full_doc = yaml.safe_load(generate(full_pr)[".github/workflows/ci.yml"])
    full_on = full_doc.get("on", full_doc.get(True))
    assert full_on["pull_request"] == {"types": ["opened", "synchronize", "reopened"]}

    narrow_pr = tmp_path / "narrow-pr"
    narrow_pr.mkdir()
    (narrow_pr / "workshop.toml").write_text(
        "[workspace]\nextensions = []\n\n"
        '[forge]\nkind = "github"\nowner = "acme"\n\n'
        '[ci]\nrunners = ["ubuntu-latest", "macos-latest"]\n'
        'pull-request-runners = ["ubuntu-latest"]\n'
        'python-versions = ["3.13"]\n',
        encoding="utf-8",
    )
    (narrow_pr / "pyproject.toml").write_text(
        '[project]\nname = "demo"\nrequires-python = ">=3.11"\n', encoding="utf-8"
    )
    narrow_doc = yaml.safe_load(generate(narrow_pr)[".github/workflows/ci.yml"])
    narrow_on = narrow_doc.get("on", narrow_doc.get(True))
    assert narrow_on["pull_request"] == {
        "types": ["opened", "synchronize", "reopened", "labeled"]
    }
