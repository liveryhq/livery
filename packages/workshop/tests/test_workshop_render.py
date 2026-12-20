"""The properties the emitters enforce, pinned per forge and point.

Not bytes: a rendering may differ in every comment and in the order of
its keys. What is pinned is what a run depends on: the files, the
events, the jobs in order, each job's needs and event filter, the one
``fm`` call per job, and the secrets each job names. The pins hold
against the emitters as they are, and against whatever renders the
same shells after them.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

import pytest
import yaml

import livery.footman as footman
from livery.workshop._ci_generate import (
    _actions_workflow,
    _facts,
    _gitlab_document,
    generate,
)
from livery.workshop._triggers import Input, Job, Trigger

# The site's and pages' jobs are their extensions', added as the mount adds them.
from workshop_docs_declared import docs_jobs, pages_jobs  # noqa: F401
from workshop_installed import skip_unless_installed

# The wheels job is nanobind's, added as the mount adds it.
from workshop_nanobind_declared import nanobind_jobs  # noqa: F401

KINDS = ("github", "gitea")


def _root(tmp_path: Path, kind: str) -> Path:
    root = tmp_path / kind
    root.mkdir()
    (root / "workshop.toml").write_text(
        "[workspace]\nextensions = []\n\n[forge]\n"
        f'kind = "{kind}"\nowner = "owner"\n\n[ci]\n'
        'runners = ["ubuntu-latest", "macos-latest"]\n'
        'python-versions = ["3.13", "3.14"]\naffected-legs = true\n'
    )
    (root / "pyproject.toml").write_text(
        '[project]\nname = "scratch"\nrequires-python = ">=3.11"\n'
    )
    return root


def _doc(text: str) -> dict[Any, Any]:
    # Keyed by Any: PyYAML reads a bare ``on`` key as the boolean True.
    # GitLab 18.2 emits a 2-document YAML (`spec: inputs:` --- pipeline).
    docs = [item for item in yaml.safe_load_all(text) if isinstance(item, dict)]
    assert docs, text
    return docs[-1]


def _needs_list(job: dict[str, Any]) -> list[str]:
    raw = job.get("needs", [])
    if isinstance(raw, str):
        return [raw]
    return list(raw)


def _triggers(doc: dict[Any, Any]) -> dict[str, Any]:
    found = doc.get("on", doc.get(True))
    assert isinstance(found, dict), found
    return found


def _secrets(job: dict[str, Any]) -> set[str]:
    return set(re.findall(r"secrets\.([A-Za-z_]+)", yaml.safe_dump(job)))


def _calls(job: dict[str, Any]) -> list[str]:
    """Every runner call in the job's run steps, ``fm`` stripped."""
    prog = footman.prog()
    calls: list[str] = []
    for step in job.get("steps", []):
        run = " ".join(str(step.get("run", "")).split())
        calls.extend(m.strip() for m in re.findall(rf"(?:^|\s){prog} ([^&|;]+)", run))
    return calls


# --- the gate and the merge trigger -------------------------------------------


@pytest.mark.parametrize("kind", KINDS)
def test_the_gate_shell_runs_the_declared_jobs_on_the_declared_events(
    tmp_path: Path, kind: str
) -> None:
    skip_unless_installed("docs")
    rendered = generate(_root(tmp_path, kind))
    doc = _doc(rendered[f".{kind}/workflows/ci.yml"])
    triggers = _triggers(doc)
    assert set(triggers) == {"pull_request", "push", "workflow_dispatch"}
    assert triggers["push"] == {"branches": ["main"]}
    # A label set after the push starts a run of its own, so plan
    # reads it: labeled joins the default pull request types.
    assert triggers["pull_request"] == {
        "types": ["opened", "synchronize", "reopened", "labeled"]
    }
    jobs = doc["jobs"]
    # Primitive 1: dynamic plan -> [static (+folded docs), test] -> gate on
    # both GitHub Actions and Gitea Actions (>= 28.0 native fromJSON).
    # Govern, release, pages, and warm-cache are compiled as standalone
    # workflows rather than bloating ci.yml.
    assert list(jobs) == ["plan", "static", "test", "gate"]
    assert _calls(jobs["plan"]) == [
        'ci.plan --trigger=pull-request --output="$GITHUB_OUTPUT"'
    ]
    assert "ci.run --trigger=pull-request --job=static" in _calls(jobs["static"])
    assert "ci.run --trigger=pull-request --job=docs" in _calls(jobs["static"])
    assert _calls(jobs["test"]) == [
        'ci.run --trigger=pull-request --job=test --os="$WORKSHOP_LEG_OS"'
        ' --python="$WORKSHOP_LEG_PY"'
        ' ${WORKSHOP_LEG_SHARD:+--shard="$WORKSHOP_LEG_SHARD"}'
    ]
    assert _calls(jobs["gate"]) == ["ci.run --trigger=pull-request --job=gate"]
    assert {name: _needs_list(job) for name, job in jobs.items()} == {
        "plan": [],
        "static": ["plan"],
        "test": ["plan"],
        "gate": ["plan", "static", "test"],
    }
    assert jobs["test"]["strategy"]["matrix"] == (
        "${{ fromJSON(needs.plan.outputs.matrix) }}"
    )
    assert jobs["test"]["runs-on"] == "${{ matrix.runs_on }}"
    for name in ("plan", "static", "gate"):
        assert jobs[name]["runs-on"] == "ubuntu-latest", name
    # Read-only plan, static, test carry zero secrets; gate uses default token only.
    for name in ("plan", "static", "test", "gate"):
        assert _secrets(jobs[name]) == set(), name

    # Standalone govern.yml runs Tier-1 isolated govern with narrow path filters.
    govern_doc = _doc(rendered[f".{kind}/workflows/govern.yml"])
    govern_job = govern_doc["jobs"]["govern"]
    assert _calls(govern_job) == []
    govern_runs = "\n".join(str(s.get("run", "")) for s in govern_job["steps"])
    assert "python -I" in govern_runs
    assert "livery.workshop._govern_entry" in govern_runs
    assert "setup.sh" not in govern_runs
    assert _secrets(govern_job) == {"FORGE_ADMIN_TOKEN"}
    govern_ck = next(
        step.get("with", {})
        for step in govern_job["steps"]
        if str(step.get("uses", "")).startswith("actions/checkout")
    )
    assert govern_ck.get("fetch-depth") == 2

    # Warm-cache is standalone on GitHub Actions and omitted on Gitea.
    if kind == "github":
        warm_doc = _doc(rendered[".github/workflows/warm-cache.yml"])
        assert _calls(warm_doc["jobs"]["warm-cache"]) == ["ci.cache.prepare"]
    else:
        assert ".gitea/workflows/warm-cache.yml" not in rendered

    # Ephemeral artifacts: plan uploads plan-meta; static and test upload
    # run-legs-* always with 1-day retention; gate downloads both.
    uploads = [
        (name, step)
        for name, job in jobs.items()
        for step in job["steps"]
        if "upload-artifact" in str(step.get("uses", ""))
    ]
    assert [(n, s.get("if", ""), s["with"]["name"]) for n, s in uploads] == [
        ("plan", "always()", "plan-meta"),
        ("static", "always()", "run-legs-static"),
        (
            "test",
            "always()",
            "run-legs-${{ matrix.os }}-${{ matrix.python }}"
            "-${{ (matrix.shard || '1of1') }}",
        ),
    ]
    for _, step in uploads:
        assert step["with"]["retention-days"] == 1
        assert step["with"]["include-hidden-files"] is True
    downloads = [
        (name, step)
        for name, job in jobs.items()
        for step in job["steps"]
        if "download-artifact" in str(step.get("uses", ""))
    ]
    assert [
        (n, s["with"].get("name") or s["with"].get("pattern"), s["with"]["path"])
        for n, s in downloads
    ] == [
        ("gate", "plan-meta", ".workshop/plan-meta"),
        ("gate", "run-legs-*", ".workshop/run-legs"),
    ]
    assert downloads[0][1]["continue-on-error"] is True
    assert downloads[1][1]["continue-on-error"] is True


def test_the_github_gate_grants_the_store_writes_and_the_pages_deploy(
    tmp_path: Path,
) -> None:
    skip_unless_installed("docs", "pages")
    root = _root(tmp_path, "github")
    text = (root / "workshop.toml").read_text("utf-8").replace(
        "extensions = []", 'extensions = ["docs", "pages"]'
    ) + '\n[[destinations.site]]\nname = "docs"\npath = "site"\nprovider = "pages"\n'
    (root / "workshop.toml").write_text(text, encoding="utf-8")
    rendered = generate(root)

    # ci.yml: every job declares least-privilege permissions; zero actions: write.
    ci_jobs = _doc(rendered[".github/workflows/ci.yml"])["jobs"]
    assert ci_jobs["plan"]["permissions"] == {"contents": "read"}
    assert ci_jobs["static"]["permissions"] == {"contents": "read"}
    assert ci_jobs["test"]["permissions"] == {"contents": "read"}
    assert ci_jobs["gate"]["permissions"] == {"contents": "write"}
    for name, job in ci_jobs.items():
        assert "actions" not in str(job.get("permissions")), name

    # Standalone govern.yml holds contents: read + govern environment.
    govern = _doc(rendered[".github/workflows/govern.yml"])["jobs"]["govern"]
    assert govern["permissions"] == {"contents": "read"}
    assert govern["environment"] == "govern"

    # Standalone pages.yml: Build -> Deploy using native PagesDeploySpec.
    pages_doc = _doc(rendered[".github/workflows/pages.yml"])
    pages_wf_jobs = pages_doc["jobs"]
    assert list(pages_wf_jobs) == ["build", "deploy"]
    assert pages_wf_jobs["build"]["permissions"] == {"contents": "read"}
    assert pages_wf_jobs["deploy"]["permissions"] == {
        "contents": "read",
        "pages": "write",
        "id-token": "write",
    }
    assert pages_wf_jobs["deploy"]["environment"]["name"] == "github-pages"
    assert pages_doc["concurrency"] == {
        "group": "pages",
        "cancel-in-progress": False,
    }
    uses = [str(step.get("uses", "")) for step in pages_wf_jobs["deploy"]["steps"]]
    assert any(u.startswith("actions/upload-pages-artifact") for u in uses)
    assert any(u.startswith("actions/deploy-pages") for u in uses)


def test_the_gitea_gate_carries_no_grant_and_runs_on_the_first_runner(
    tmp_path: Path,
) -> None:
    skip_unless_installed("docs")
    doc = _doc(generate(_root(tmp_path, "gitea"))[".gitea/workflows/ci.yml"])
    for name, job in doc["jobs"].items():
        assert "permissions" not in job, name
        assert "environment" not in job, name
    assert doc["jobs"]["static"]["runs-on"] == "ubuntu-latest"


# --- the periodic workflows (audit & maintenance) -----------------------------


@pytest.mark.parametrize("kind", KINDS)
def test_the_nightly_shell_runs_the_clock_and_a_dispatch_on_every_python(
    tmp_path: Path, kind: str
) -> None:
    rendered = generate(_root(tmp_path, kind))
    assert f".{kind}/workflows/scheduled.yml" not in rendered

    # audit.yml: zero-checkout check-head -> read-only suite -> audit-verdict.
    audit_doc = _doc(rendered[f".{kind}/workflows/audit.yml"])
    audit_triggers = _triggers(audit_doc)
    assert set(audit_triggers) == {"schedule", "workflow_dispatch"}
    assert len(audit_triggers["schedule"]) == 1
    audit_jobs = audit_doc["jobs"]
    assert list(audit_jobs) == ["check-head", "suite", "audit-verdict"]
    assert audit_jobs["check-head"]["runs-on"] == "ubuntu-latest"
    assert audit_jobs["check-head"]["outputs"] == {
        "changed": "${{ steps.ref_check.outputs.changed }}"
    }
    # Zero checkout in check-head.
    assert not any(
        "checkout" in str(step.get("uses", ""))
        for step in audit_jobs["check-head"]["steps"]
    )
    # Unique legs: (runners x gate_pythons) U (runners[0] x non_gate_pythons),
    # with zero duplicate pairs.
    suite_include = audit_jobs["suite"]["strategy"]["matrix"]["include"]
    suite_pairs = [(row["os"], str(row["python"])) for row in suite_include]
    assert len(suite_pairs) == len(set(suite_pairs))
    assert ("ubuntu-latest", "3.13") in suite_pairs
    assert ("ubuntu-latest", "3.14") in suite_pairs
    assert ("macos-latest", "3.13") in suite_pairs
    assert ("macos-latest", "3.14") in suite_pairs
    assert audit_jobs["suite"]["runs-on"] == "${{ matrix.runs_on }}"
    assert _needs_list(audit_jobs["suite"]) == ["check-head"]
    assert _calls(audit_jobs["suite"]) == [
        'ci.run --trigger=audit --job=suite --os="$WORKSHOP_LEG_OS"'
        ' --python="$WORKSHOP_LEG_PY"'
    ]
    assert _secrets(audit_jobs["suite"]) == set()
    assert _needs_list(audit_jobs["audit-verdict"]) == ["check-head", "suite"]
    assert _calls(audit_jobs["audit-verdict"]) == [
        "ci.run --trigger=audit --job=audit-verdict"
    ]

    # maintenance.yml: unconditional housekeeping & self-healing reconciliation.
    maint_doc = _doc(rendered[f".{kind}/workflows/maintenance.yml"])
    maint_triggers = _triggers(maint_doc)
    assert set(maint_triggers) == {"schedule", "workflow_dispatch"}
    maint_job = maint_doc["jobs"]["maintenance"]
    assert maint_job["runs-on"] == "ubuntu-latest"
    assert _calls(maint_job) == ["ci.run --trigger=maintenance --job=maintenance"]
    assert _secrets(maint_job) == {"FORGE_TOKEN"}

    if kind == "github":
        assert audit_jobs["check-head"]["permissions"] == {"contents": "read"}
        assert audit_jobs["suite"]["permissions"] == {"contents": "read"}
        assert audit_jobs["audit-verdict"]["permissions"] == {"contents": "write"}
        assert maint_job["permissions"] == {"contents": "write", "actions": "write"}
        assert maint_job["environment"] == "automation"
    else:
        assert "permissions" not in audit_jobs["suite"]
        assert "permissions" not in audit_jobs["audit-verdict"]
        assert "permissions" not in maint_job


# --- the release --------------------------------------------------------------


def _no_label(root: Path) -> Sequence[str]:
    """A runners job's function that names no runner label for *root*."""
    del root
    return ()


def _two_labels(root: Path) -> Sequence[str]:
    """A runners job's function naming one label twice and another once."""
    del root
    return ("linux-arm", "linux-arm", "macos-arm")


def _shipping(
    labels: Callable[[Path], Sequence[str]] | None, *inputs: Input
) -> Trigger:
    """A dispatched trigger whose runners job builds what its second job uploads."""
    return Trigger(
        "ship",
        "ship.yml",
        ("workflow_dispatch",),
        inputs=inputs,
        jobs=(
            Job(
                "build",
                matrix="runners",
                labels=labels,
                publishes="out",
                paths=("out/*",),
            ),
            Job("upload", needs=("build",), collects="out"),
        ),
    )


def _rendered(root: Path, kind: str, point: Trigger) -> dict[str, Any]:
    """The jobs *point* alone renders as on *kind*, by name."""
    everything = (point,)
    facts = _facts(root, everything)
    prog = footman.prog()
    if kind == "gitlab":
        doc = _doc(_gitlab_document(facts, prog, everything=everything))
        return {
            k: v for k, v in doc.items() if k not in ("workflow", "stages", "variables")
        }
    text = _actions_workflow(
        facts, prog, point.workflow, forge=kind, everything=everything
    )
    jobs: dict[str, Any] = _doc(text)["jobs"]
    return jobs


def _job_calls(job: dict[str, Any]) -> list[str]:
    """Every runner call a rendered job makes, ``fm`` stripped, on any forge."""
    if "script" not in job:
        return _calls(job)
    prog = footman.prog()
    calls: list[str] = []
    for line in job["script"]:
        text = " ".join(str(line).split())
        calls.extend(m.strip() for m in re.findall(rf"(?:^|\s){prog} ([^&|;]+)", text))
    return calls


@pytest.mark.parametrize("kind", (*KINDS, "gitlab"))
def test_a_runners_job_whose_function_names_no_label_renders_no_job(
    tmp_path: Path, kind: str
) -> None:
    root = _root(tmp_path, kind)
    # No function, and a function naming no label: neither renders the
    # job, and the need on it drops with it.
    for labels in (None, _no_label):
        jobs = _rendered(root, kind, _shipping(labels))
        assert list(jobs) == ["upload"]
        assert "needs" not in jobs["upload"]


@pytest.mark.parametrize("kind", (*KINDS, "gitlab"))
def test_a_job_of_a_point_without_a_workshop_input_pins_no_driver(
    tmp_path: Path, kind: str
) -> None:
    root = _root(tmp_path, kind)
    jobs = _rendered(root, kind, _shipping(_two_labels))
    assert {name: _job_calls(job) for name, job in jobs.items()} == {
        "build": ["ci.run --trigger=ship --job=build"],
        "upload": ["ci.run --trigger=ship --job=upload"],
    }
    # Every job of a trigger that takes the input pins the driver before
    # its one call.
    taken = Input("workshop", "a released livery-workshop version to drive the run")
    pinned = _rendered(root, kind, _shipping(_two_labels, taken))
    assert {name: _job_calls(job) for name, job in pinned.items()} == {
        "build": [
            'release.driver --workshop="$WORKSHOP_DRIVER"',
            "ci.run --trigger=ship --job=build",
        ],
        "upload": [
            'release.driver --workshop="$WORKSHOP_DRIVER"',
            "ci.run --trigger=ship --job=upload",
        ],
    }


@pytest.mark.parametrize("kind", (*KINDS, "gitlab"))
def test_a_runners_job_fans_out_to_each_label_its_function_names_once(
    tmp_path: Path, kind: str
) -> None:
    jobs = _rendered(_root(tmp_path, kind), kind, _shipping(_two_labels))
    assert list(jobs) == ["build", "upload"]
    assert _needs_list(jobs["upload"]) == ["build"]
    if kind == "gitlab":
        # One executor: the job runs once, its artifact kept for the
        # job that needs it.
        assert "strategy" not in jobs["build"]
        assert jobs["build"]["artifacts"] == {"paths": ["out/*"]}
    else:
        assert jobs["build"]["strategy"]["matrix"] == {"os": ["linux-arm", "macos-arm"]}
        assert jobs["build"]["runs-on"] == "${{ matrix.os }}"


@pytest.mark.parametrize("kind", KINDS)
def test_the_release_shell_is_dispatched_with_a_ref_and_publishes_it(
    tmp_path: Path, kind: str
) -> None:
    doc = _doc(generate(_root(tmp_path, kind))[f".{kind}/workflows/release.yml"])
    triggers = _triggers(doc)
    assert set(triggers) == {"push", "workflow_dispatch"}
    assert triggers["push"] == {
        "branches": ["main"],
        "paths": [".release-manifests/**"],
    }
    inputs = triggers["workflow_dispatch"]["inputs"]
    assert set(inputs) == {"ref", "workshop"}
    assert inputs["ref"]["required"] is False
    assert inputs["workshop"]["required"] is False
    assert doc["concurrency"] == {"group": "release", "cancel-in-progress": False}
    # A pure workspace that is not a home: unprivileged build followed
    # by isolated publish (plus GitHub's conditional receipts fallback job),
    # no wheels job, no templates job.
    jobs = doc["jobs"]
    assert list(jobs) == (
        ["build", "publish", "receipts"] if kind == "github" else ["build", "publish"]
    )
    build = jobs["build"]
    assert "needs" not in build and "if" not in build
    assert "environment" not in build
    if kind == "github":
        assert build["permissions"] == {"contents": "read"}
    else:
        assert "permissions" not in build
    assert _secrets(build) == set()
    assert _calls(build) == [
        'release.driver --workshop="$WORKSHOP_DRIVER"',
        "ci.run --trigger=release --job=build",
    ]
    build_upload = next(
        step["with"]
        for step in build["steps"]
        if "upload-artifact" in str(step.get("uses", ""))
    )
    assert build_upload["name"] == "dists"
    assert build_upload["path"].splitlines() == [
        "packages/*/dist/*",
        "packages/*/*/dist/*",
        "packages/.release-dists.json",
        "packages/.release-traces",
    ]
    assert build_upload["retention-days"] == 1

    publish = jobs["publish"]
    assert _needs_list(publish) == ["build"] and "if" not in publish
    # Isolated Tier 1 publish: no setup.sh, no fm ci.run, launches
    # livery.workshop._publish_entry directly under python3 -I.
    assert _calls(publish) == []
    publish_runs = "\n".join(str(s.get("run", "")) for s in publish["steps"])
    assert "python -I" in publish_runs
    assert "livery.workshop._publish_entry" in publish_runs
    assert "setup.sh" not in publish_runs
    assert not [step for step in publish["steps"] if "if" in step]
    checkout = next(
        step["with"]
        for step in publish["steps"]
        if str(step.get("uses", "")).startswith("actions/checkout")
    )
    assert checkout["ref"] == "${{ inputs.ref || github.sha }}"
    assert checkout["fetch-depth"] == 0
    # On GitHub, publish uses only github.token (never FORGE_TOKEN) and hands off
    # workflow-diff tag refusals to the conditional receipts job; on Gitea,
    # protected tags still require FORGE_TOKEN on publish directly.
    if kind == "github":
        assert checkout.get("token") in (None, "${{ github.token }}")
        assert publish["environment"] == "publish"
        assert publish["permissions"] == {"contents": "write"}
        assert _secrets(publish) == {"PYPI_TOKEN"}
        assert publish["outputs"] == {
            "pending_receipts": "${{ steps.publish.outputs.pending_receipts }}"
        }
        receipts = jobs["receipts"]
        assert _needs_list(receipts) == ["build", "publish"]
        assert receipts["if"] == "needs.publish.outputs.pending_receipts == 'true'"
        assert receipts["environment"] == "automation"
        assert receipts["permissions"] == {"contents": "write"}
        receipts_checkout = next(
            step["with"]
            for step in receipts["steps"]
            if str(step.get("uses", "")).startswith("actions/checkout")
        )
        assert (
            receipts_checkout["token"] == "${{ secrets.FORGE_TOKEN || github.token }}"
        )
        assert _secrets(receipts) == {"FORGE_TOKEN"}
        receipts_runs = "\n".join(str(s.get("run", "")) for s in receipts["steps"])
        assert "--receipts-only" in receipts_runs
    else:
        assert checkout["token"] == "${{ secrets.FORGE_TOKEN || github.token }}"
        assert "permissions" not in publish and "environment" not in publish
        assert _secrets(publish) == {"FORGE_TOKEN", "UV_PUBLISH_TOKEN"}
    # Pure workspace: publish downloads dists from build, no wheels.
    downloads = [
        step["with"]
        for step in publish["steps"]
        if "download-artifact" in str(step.get("uses", ""))
    ]
    assert downloads == [
        {"pattern": "dists*", "path": "packages", "merge-multiple": True}
    ]
    uses = [str(step.get("uses", "")) for step in publish["steps"]]
    assert not any("upload-artifact" in u for u in uses)


@pytest.mark.usefixtures("nanobind_jobs")
def test_wheel_platforms_render_the_wheels_job_before_the_wave(
    tmp_path: Path,
) -> None:
    root = _root(tmp_path, "github")
    member = root / "packages" / "native"
    (member / "src").mkdir(parents=True)
    (member / "workshop.toml").write_text(
        'name = "acme-native"\nextensions = ["nanobind"]\n\n'
        "[nanobind]\n"
        'wheel-platforms = ["ubuntu-latest", "macos-latest"]\n'
    )
    (member / "pyproject.toml").write_text('[project]\nname = "acme-native"\n')
    text = generate(root)[".github/workflows/release.yml"]
    jobs = _doc(text)["jobs"]
    assert list(jobs) == ["build", "wheels", "publish", "receipts"]
    wheels = jobs["wheels"]
    assert wheels["strategy"]["matrix"] == {"os": ["ubuntu-latest", "macos-latest"]}
    assert _calls(wheels) == [
        'release.driver --workshop="$WORKSHOP_DRIVER"',
        "ci.run --trigger=release --job=wheels",
    ]
    upload = next(
        step["with"]
        for step in wheels["steps"]
        if "upload-artifact" in str(step.get("uses", ""))
    )
    assert upload["name"] == "wheels-${{ matrix.os }}"
    # A forge glob stops at a slash: a package in a group directory is
    # one level deeper.
    assert upload["path"].splitlines() == [
        "packages/*/dist/*",
        "packages/*/*/dist/*",
    ]
    # The publish job waits for build and every wheels leg and collects
    # each artifact into the packages' directories before the wave.
    assert jobs["publish"]["needs"] == ["build", "wheels"]
    downloads = [
        step["with"]
        for step in jobs["publish"]["steps"]
        if "download-artifact" in str(step.get("uses", ""))
    ]
    assert downloads == [
        {
            "pattern": "dists*",
            "path": "packages",
            "merge-multiple": True,
        },
        {
            "pattern": "wheels*",
            "path": "packages",
            "merge-multiple": True,
        },
    ]
    # The wave spells no --prebuilt: it decides from the collected dist.
    assert "--prebuilt" not in text


# --- GitLab, one document -----------------------------------------------------


def test_a_gitlab_site_published_elsewhere_runs_no_pages_job(tmp_path: Path) -> None:
    skip_unless_installed("docs")
    # A site destination with a non-pages provider renders its own deploy job
    # and never emits a GitLab Pages `pages` job.
    root = _root(tmp_path, "gitlab")
    contract = (root / "workshop.toml").read_text()
    (root / "workshop.toml").write_text(
        contract.replace("extensions = []", 'extensions = ["docs"]')
        + '\n[[destinations.site]]\nname = "docs"\npath = "site"\n'
        'provider = "docs-ssh"\n'
    )
    jobs = _doc(generate(root)[".gitlab-ci.yml"])
    assert "pages" not in jobs
    assert any(name.startswith("deploy-docs") for name in jobs)


def test_the_gitlab_document_names_its_pipelines_and_runs_every_declared_job(
    tmp_path: Path,
) -> None:
    skip_unless_installed("docs", "pages")
    prog = footman.prog()
    root = _root(tmp_path, "gitlab")
    (root / "workshop.toml").write_text(
        (root / "workshop.toml")
        .read_text("utf-8")
        .replace("extensions = []", 'extensions = ["docs", "pages"]')
        + '\n[[destinations.site]]\nname = "docs"\npath = "site"\nprovider = "pages"\n',
        encoding="utf-8",
    )
    text = generate(root)[".gitlab-ci.yml"]
    docs = [item for item in yaml.safe_load_all(text) if isinstance(item, dict)]
    assert len(docs) == 2
    spec_doc, doc = docs
    assert "inputs" in spec_doc["spec"]
    assert "workflow" in spec_doc["spec"]["inputs"]
    assert doc["workflow"]["name"] == "$CI_INPUT_WORKFLOW"
    jobs = {
        k: v for k, v in doc.items() if k not in ("workflow", "stages", "variables")
    }
    # Dynamic child pipeline (plan -> ci-child) plus standalone govern,
    # pages, audit, maintenance, and release jobs.
    assert "plan" in jobs
    assert "ci-child" in jobs
    assert jobs["ci-child"]["trigger"]["include"] == [
        {"artifact": ".workshop/child.yml", "job": "plan"}
    ]
    assert "govern" in jobs
    assert "pages" in jobs
    assert jobs["pages"]["pages"] == {"publish": "site"}
    assert "audit-suite" in jobs or "suite" in jobs
    assert "maintenance" in jobs
    assert "build" in jobs or any(k.endswith("-build") for k in jobs)
    assert "publish" in jobs or any(k.endswith("-publish") for k in jobs)
    assert any("livery.workshop._govern_entry" in s for s in jobs["govern"]["script"])
    assert not any("setup.sh" in s for s in jobs["govern"]["script"])
    publish_key = next(k for k in jobs if k == "publish" or k.endswith("-publish"))
    assert any(
        "livery.workshop._publish_entry" in s for s in jobs[publish_key]["script"]
    )
    assert not any("setup.sh" in s for s in jobs[publish_key]["script"])
    assert "CI_COMMIT_TITLE" not in text
    assert str(jobs["govern"]["variables"]["GIT_DEPTH"]) == "2"
    assert str(jobs["plan"]["variables"]["GIT_DEPTH"]) == "0"
    assert any(
        f"{prog} ci.plan" in s and "--emit-gitlab-child=.workshop/child.yml" in s
        for s in jobs["plan"]["script"]
    )


def _root_narrowing(tmp_path: Path, kind: str, declared: str) -> Path:
    root = _root(tmp_path, kind)
    contract = root / "workshop.toml"
    contract.write_text(contract.read_text() + f"pull-request-runners = {declared}\n")
    return root


@pytest.mark.parametrize("kind", KINDS)
def test_a_pull_request_runner_outside_runners_refuses_naming_both(
    tmp_path: Path, kind: str
) -> None:
    root = _root_narrowing(tmp_path, kind, '["windows-latest"]')
    with pytest.raises(
        footman.Failed,
        match=(
            r"pull-request-runners names windows-latest, which \[ci\] runners"
            r" does not list \(ubuntu-latest, macos-latest\)"
        ),
    ):
        generate(root)


def test_an_empty_pull_request_runners_list_refuses(tmp_path: Path) -> None:
    root = _root_narrowing(tmp_path, "github", "[]")
    with pytest.raises(footman.Failed, match=r"pull-request-runners is empty"):
        generate(root)


@pytest.mark.parametrize("kind", KINDS)
def test_pull_request_runners_narrow_the_check_legs_on_a_pull_request_alone(
    tmp_path: Path, kind: str
) -> None:
    skip_unless_installed("docs")
    root = _root_narrowing(tmp_path, kind, '["ubuntu-latest"]')
    rendered = generate(root)[f".{kind}/workflows/ci.yml"]
    jobs = _doc(rendered)["jobs"]
    # Both GitHub Actions and Gitea Actions (>= 28.0) emit plan -> [static, test]
    # -> gate where `plan` computes narrowed PR legs + tool subsets via `ci.plan`.
    assert list(jobs) == ["plan", "static", "test", "gate"]
    assert jobs["plan"]["runs-on"] == "ubuntu-latest"
    assert jobs["plan"]["outputs"] == {
        "matrix": "${{ steps.plan.outputs.matrix }}",
        "run_static": "${{ steps.plan.outputs.run_static }}",
        "run_docs": "${{ steps.plan.outputs.run_docs }}",
        "run_test": "${{ steps.plan.outputs.run_test }}",
    }
    assert _calls(jobs["plan"]) == [
        'ci.plan --trigger=pull-request --output="$GITHUB_OUTPUT"'
    ]
    assert _needs_list(jobs["test"]) == ["plan"]
    assert (
        jobs["test"]["strategy"]["matrix"]
        == "${{ fromJSON(needs.plan.outputs.matrix) }}"
    )
    assert jobs["test"]["runs-on"] == "${{ matrix.runs_on }}"
    assert _needs_list(jobs["gate"]) == ["plan", "static", "test"]


def test_pull_request_runners_equal_to_the_runners_render_the_plain_list(
    tmp_path: Path,
) -> None:
    root = _root_narrowing(tmp_path, "github", '["ubuntu-latest", "macos-latest"]')
    jobs = _doc(generate(root)[".github/workflows/ci.yml"])["jobs"]
    # Multi-runner workspace still uses dynamic plan -> [static, test] -> gate,
    # while omitting the `labeled` trigger event when PR runners == all runners.
    assert list(jobs) == ["plan", "static", "test", "gate"]
    assert (
        jobs["test"]["strategy"]["matrix"]
        == "${{ fromJSON(needs.plan.outputs.matrix) }}"
    )


@pytest.mark.parametrize("kind", KINDS)
def test_a_pull_request_runs_the_first_runner_alone_while_the_key_is_absent(
    tmp_path: Path, kind: str
) -> None:
    # No pull-request-runners key: plan dynamically computes the narrowed
    # PR matrix (first runner alone unless labeled ci:every-runner).
    root = _root(tmp_path, kind)
    facts = _facts(root)
    assert facts["pull_request_runners"] == ["ubuntu-latest"]
    rendered = generate(root)[f".{kind}/workflows/ci.yml"]
    jobs = _doc(rendered)["jobs"]
    assert list(jobs) == ["plan", "static", "test", "gate"]
    assert "ci:every-runner" in jobs["plan"]["if"]
    assert (
        jobs["test"]["strategy"]["matrix"]
        == "${{ fromJSON(needs.plan.outputs.matrix) }}"
    )


def _root_sharded(tmp_path: Path, kind: str, ci: str) -> Path:
    root = _root(tmp_path, kind)
    contract = root / "workshop.toml"
    contract.write_text(contract.read_text() + ci)
    return root


@pytest.mark.parametrize(
    ("ci", "said"),
    [
        (
            'shards = { "macos-latest" = 5 }\n',
            r"\[ci\] shards gives macos-latest 5, above the cap of 4",
        ),
        (
            'shards = { "windows-latest" = 2 }\n',
            r"\[ci\] shards names windows-latest, which \[ci\] runners does not list",
        ),
        (
            'pull-request-shards = { "ubuntu-latest" = 0 }\n',
            r"\[ci\] pull-request-shards gives ubuntu-latest 0; a count is at least 1",
        ),
        (
            'pull-request-shards = { "macos-latest" = 2 }\n',
            r"\[ci\] pull-request-shards names macos-latest, which \[ci\]"
            r" pull-request-runners \(absent, so the first of \[ci\] runners\)"
            r" does not list \(ubuntu-latest\)",
        ),
    ],
)
def test_a_shard_count_outside_the_contract_refuses_at_render(
    tmp_path: Path, ci: str, said: str
) -> None:
    # The refusal is the contract reader's own; the render reaches it
    # before it writes a line.
    with pytest.raises(footman.Failed, match=said):
        generate(_root_sharded(tmp_path, "github", ci))


def test_the_facts_carry_one_shard_per_runner_while_no_shard_is_declared(
    tmp_path: Path,
) -> None:
    facts = _facts(_root(tmp_path, "github"))
    assert facts["shards"] == {"ubuntu-latest": 1, "macos-latest": 1}
    # A pull request's facts cover its runners: the first alone without the key.
    assert facts["pull_request_runners"] == ["ubuntu-latest"]
    assert facts["pull_request_shards"] == {"ubuntu-latest": 1}


@pytest.mark.parametrize("kind", KINDS)
def test_a_shard_count_renders_the_check_matrix_as_include_entries_in_order(
    tmp_path: Path, kind: str
) -> None:
    root = _root_sharded(
        tmp_path,
        kind,
        'shards = { "macos-latest" = 2 }\n'
        'pull-request-runners = ["ubuntu-latest", "macos-latest"]\n',
    )
    text = generate(root)[f".{kind}/workflows/ci.yml"]
    jobs = _doc(text)["jobs"]
    # Sharded multi-runner workspace compiles to plan -> [static, test] -> gate
    # passing per-leg shard, tool subset, and native-sync flags through matrix.
    assert list(jobs) == ["plan", "static", "test", "gate"]
    assert _needs_list(jobs["test"]) == ["plan"]
    assert jobs["test"]["strategy"] == {
        "fail-fast": False,
        "matrix": "${{ fromJSON(needs.plan.outputs.matrix) }}",
    }
    assert jobs["test"]["runs-on"] == "${{ matrix.runs_on }}"
    assert _calls(jobs["test"]) == [
        'ci.run --trigger=pull-request --job=test --os="$WORKSHOP_LEG_OS"'
        ' --python="$WORKSHOP_LEG_PY"'
        ' ${WORKSHOP_LEG_SHARD:+--shard="$WORKSHOP_LEG_SHARD"}'
    ]
    assert "test" in _needs_list(jobs["gate"])


def test_pull_request_shards_that_differ_render_the_legs_job_with_include_literals(
    tmp_path: Path,
) -> None:
    root = _root_sharded(
        tmp_path,
        "github",
        'shards = { "macos-latest" = 2 }\n'
        'pull-request-runners = ["ubuntu-latest", "macos-latest"]\n'
        'pull-request-shards = { "ubuntu-latest" = 2 }\n',
    )
    facts = _facts(root)
    assert facts["shards"] == {"ubuntu-latest": 1, "macos-latest": 2}
    assert facts["pull_request_shards"] == {"ubuntu-latest": 2, "macos-latest": 1}
    jobs = _doc(generate(root)[".github/workflows/ci.yml"])["jobs"]
    assert list(jobs) == ["plan", "static", "test", "gate"]
    assert _needs_list(jobs["test"]) == ["plan"]
    assert (
        jobs["test"]["strategy"]["matrix"]
        == "${{ fromJSON(needs.plan.outputs.matrix) }}"
    )
    assert _calls(jobs["test"]) == [
        'ci.run --trigger=pull-request --job=test --os="$WORKSHOP_LEG_OS"'
        ' --python="$WORKSHOP_LEG_PY"'
        ' ${WORKSHOP_LEG_SHARD:+--shard="$WORKSHOP_LEG_SHARD"}'
    ]


def test_narrowed_pull_request_runners_with_a_shard_render_include_literals_for_both(
    tmp_path: Path,
) -> None:
    root = _root_sharded(
        tmp_path,
        "github",
        'shards = { "macos-latest" = 2 }\npull-request-runners = ["ubuntu-latest"]\n',
    )
    facts = _facts(root)
    assert facts["pull_request_runners"] == ["ubuntu-latest"]
    assert facts["pull_request_shards"] == {"ubuntu-latest": 1}
    jobs = _doc(generate(root)[".github/workflows/ci.yml"])["jobs"]
    assert list(jobs) == ["plan", "static", "test", "gate"]
    assert _calls(jobs["test"]) == [
        'ci.run --trigger=pull-request --job=test --os="$WORKSHOP_LEG_OS"'
        ' --python="$WORKSHOP_LEG_PY"'
        ' ${WORKSHOP_LEG_SHARD:+--shard="$WORKSHOP_LEG_SHARD"}'
    ]


def test_the_gitlab_check_job_runs_the_first_runners_shards_as_a_parallel_matrix(
    tmp_path: Path,
) -> None:
    prog = footman.prog()
    # Sharded / multi-runner GitLab workspace uses plan -> ci-child dynamic
    # child pipeline (GitLab >= 18.2).
    root = _root_sharded(tmp_path, "gitlab", 'shards = { "ubuntu-latest" = 3 }\n')
    jobs = _doc(generate(root)[".gitlab-ci.yml"])
    assert "plan" in jobs
    assert "ci-child" in jobs
    assert any(
        f"{prog} ci.plan" in line and "--emit-gitlab-child=.workshop/child.yml" in line
        for line in jobs["plan"]["script"]
    )
    assert jobs["plan"]["artifacts"]["paths"] == [
        ".workshop/child.yml",
        ".workshop/plan-meta",
    ]
    assert jobs["ci-child"]["trigger"]["include"] == [
        {"artifact": ".workshop/child.yml", "job": "plan"}
    ]


@pytest.mark.parametrize("kind", KINDS)
def test_check_uploads_ephemeral_run_legs_artifact_without_write_permission(
    tmp_path: Path, kind: str
) -> None:
    root = _root_sharded(
        tmp_path,
        kind,
        'shards = { "macos-latest" = 2 }\n'
        'pull-request-runners = ["ubuntu-latest", "macos-latest"]\n',
    )
    jobs = _doc(generate(root)[f".{kind}/workflows/ci.yml"])["jobs"]
    test_job = jobs["test"]
    if kind == "github":
        assert test_job["permissions"] == {"contents": "read"}
    else:
        assert "permissions" not in test_job
    uploads = [
        step for step in test_job["steps"] if "upload-artifact" in str(step.get("uses"))
    ]
    assert len(uploads) == 1
    upload = uploads[0]
    assert upload["if"] == "always()"
    assert upload["with"] == {
        "name": (
            "run-legs-${{ matrix.os }}-${{ matrix.python }}"
            "-${{ (matrix.shard || '1of1') }}"
        ),
        "path": ".workshop/run-legs",
        "if-no-files-found": "ignore",
        "include-hidden-files": True,
        "retention-days": 1,
    }
    downloads = [
        step
        for step in jobs["gate"]["steps"]
        if "download-artifact" in str(step.get("uses"))
        and step.get("with", {}).get("pattern") == "run-legs-*"
    ]
    assert len(downloads) == 1
    assert downloads[0]["continue-on-error"] is True
    assert downloads[0]["with"] == {
        "pattern": "run-legs-*",
        "path": ".workshop/run-legs",
        "merge-multiple": True,
    }


def test_gitlab_check_uploads_run_legs_always_with_one_day_expiry(
    tmp_path: Path,
) -> None:
    # Single-runner unsharded GitLab workspace collapses into test + gate directly
    # in .gitlab-ci.yml with ephemeral run-legs artifact (1 day, always).
    root = tmp_path / "single-gitlab"
    root.mkdir()
    (root / "workshop.toml").write_text(
        '[workspace]\nextensions = []\n\n[forge]\nkind = "gitlab"\nowner = "owner"\n'
        '\n[ci]\nrunners = ["ubuntu-latest"]\npython-versions = ["3.14"]\n',
        encoding="utf-8",
    )
    (root / "pyproject.toml").write_text(
        '[project]\nname = "scratch"\nrequires-python = ">=3.14"\n', encoding="utf-8"
    )
    jobs = _doc(generate(root)[".gitlab-ci.yml"])
    assert jobs["test"]["artifacts"] == {
        "paths": [".workshop/run-legs"],
        "when": "always",
        "expire_in": "1 day",
    }


@pytest.mark.parametrize("kind", KINDS)
def test_pull_request_types_omits_labeled_when_all_runners_run_on_pr(
    tmp_path: Path, kind: str
) -> None:
    # When pull-request-runners equals runners, ci:every-runner is a no-op, so
    # "labeled" is omitted to avoid firing a duplicate run when labels apply.
    same_dir = tmp_path / "same"
    same_dir.mkdir()
    same = _root_sharded(
        same_dir,
        kind,
        'pull-request-runners = ["ubuntu-latest", "macos-latest"]\n',
    )
    same_triggers = _triggers(_doc(generate(same)[f".{kind}/workflows/ci.yml"]))
    assert same_triggers["pull_request"] == {
        "types": ["opened", "synchronize", "reopened"]
    }

    # Single-runner workspace also has pull-request-runners == runners by default.
    single = tmp_path / "single" / kind
    single.mkdir(parents=True)
    (single / "workshop.toml").write_text(
        "[workspace]\nextensions = []\n\n[forge]\n"
        f'kind = "{kind}"\nowner = "owner"\n\n[ci]\n'
        'runners = ["ubuntu-latest"]\npython-versions = ["3.14"]\n'
    )
    (single / "pyproject.toml").write_text(
        '[project]\nname = "scratch"\nrequires-python = ">=3.11"\n'
    )
    single_triggers = _triggers(_doc(generate(single)[f".{kind}/workflows/ci.yml"]))
    assert single_triggers["pull_request"] == {
        "types": ["opened", "synchronize", "reopened"]
    }

    # When pull-request-runners is a strict subset of runners, "labeled" stays
    # so applying ci:every-runner still triggers the full matrix.
    subset_dir = tmp_path / "subset"
    subset_dir.mkdir()
    subset = _root_sharded(
        subset_dir,
        kind,
        'pull-request-runners = ["ubuntu-latest"]\n',
    )
    subset_triggers = _triggers(_doc(generate(subset)[f".{kind}/workflows/ci.yml"]))
    assert subset_triggers["pull_request"] == {
        "types": ["opened", "synchronize", "reopened", "labeled"]
    }


def test_python_trusted_publishing_omits_uv_publish_token_in_release_workflow(
    tmp_path: Path,
) -> None:
    """Python trusted publishing omits UV_PUBLISH_TOKEN while keeping id-token."""
    skip_unless_installed("python")

    def _py_ws(name: str, extra: str) -> Path:
        base = tmp_path / name
        base.mkdir()
        root = _root(base, "github")
        text = (
            (root / "workshop.toml")
            .read_text("utf-8")
            .replace("extensions = []", 'extensions = ["python"]')
        )
        (root / "workshop.toml").write_text(text + extra, encoding="utf-8")
        return root

    # Case 1: [python] trusted-publishing = true -> no UV_PUBLISH_TOKEN / PYPI_TOKEN,
    # id-token: write stays granted via trusted_publishing_audiences.
    oidc_root = _py_ws("oidc", "\n[python]\ntrusted-publishing = true\n")
    oidc_publish = _doc(generate(oidc_root)[".github/workflows/release.yml"])["jobs"][
        "publish"
    ]
    assert oidc_publish["permissions"] == {"id-token": "write", "contents": "write"}
    assert "PYPI_TOKEN" not in _secrets(oidc_publish)
    assert "UV_PUBLISH_TOKEN" not in str(oidc_publish)

    # Case 2: [registries] oidc = false re-enables UV_PUBLISH_TOKEN even with
    # [python] trusted-publishing = true.
    disabled_root = _py_ws(
        "disabled",
        "\n[registries]\noidc = false\n\n[python]\ntrusted-publishing = true\n",
    )
    disabled_publish = _doc(generate(disabled_root)[".github/workflows/release.yml"])[
        "jobs"
    ]["publish"]
    assert "PYPI_TOKEN" in _secrets(disabled_publish)

    # Case 3: [[registries.python]] with oidc = true omits UV_PUBLISH_TOKEN.
    reg_oidc_root = _py_ws(
        "reg-oidc",
        '\n[[registries.python]]\nurl = "https://idx.example/simple"\n'
        'publish = "https://idx.example/upload"\noidc = true\n',
    )
    reg_oidc_publish = _doc(generate(reg_oidc_root)[".github/workflows/release.yml"])[
        "jobs"
    ]["publish"]
    assert reg_oidc_publish["permissions"] == {"id-token": "write", "contents": "write"}
    assert "PYPI_TOKEN" not in _secrets(reg_oidc_publish)

    # Case 4: [[registries.python]] with a non-OIDC entry keeps UV_PUBLISH_TOKEN.
    reg_tok_root = _py_ws(
        "reg-tok",
        '\n[[registries.python]]\nurl = "https://idx.example/simple"\n'
        'publish = "https://idx.example/upload"\n',
    )
    reg_tok_publish = _doc(generate(reg_tok_root)[".github/workflows/release.yml"])[
        "jobs"
    ]["publish"]
    assert "PYPI_TOKEN" in _secrets(reg_tok_publish)


def test_sharded_workspace_with_affected_legs_and_selection_off_renders_dynamic_legs(
    tmp_path: Path,
) -> None:
    """Sharded workspace with `affected-legs=true` and `selection="off"` keeps legs."""
    root = _root_sharded(
        tmp_path,
        "github",
        'shards = { "ubuntu-latest" = 2 }\n'
        'pull-request-runners = ["ubuntu-latest", "macos-latest"]\n\n'
        '[tests]\nselection = "off"\n',
    )
    pkg = root / "packages" / "demo"
    (pkg / "tests").mkdir(parents=True)
    (pkg / "tests" / "test_demo.py").write_text(
        "def test_ok(): pass\n", encoding="utf-8"
    )
    (pkg / "pyproject.toml").write_text('[project]\nname = "demo"\nversion = "0.1.0"\n')
    (pkg / "workshop.toml").write_text('name = "demo"\nextensions = []\n')

    jobs = _doc(generate(root)[".github/workflows/ci.yml"])["jobs"]
    assert "plan" in jobs
    assert _calls(jobs["plan"]) == [
        'ci.plan --trigger=pull-request --output="$GITHUB_OUTPUT"'
    ]
    assert "needs.plan.outputs.run_test == 'true'" in jobs["test"]["if"]
