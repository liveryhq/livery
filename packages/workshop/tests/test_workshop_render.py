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
    loaded = yaml.safe_load(text)
    assert isinstance(loaded, dict)
    return loaded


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
    doc = _doc(generate(_root(tmp_path, kind))[f".{kind}/workflows/ci.yml"])
    triggers = _triggers(doc)
    assert set(triggers) == {"pull_request", "push", "workflow_dispatch"}
    assert triggers["push"] == {"branches": ["main"]}
    # A label set after the push starts a run of its own, so the legs
    # job reads it: labeled joins the default pull request types.
    assert triggers["pull_request"] == {
        "types": ["opened", "synchronize", "reopened", "labeled"]
    }
    jobs = doc["jobs"]
    # The legs job picks the check matrix by the event, since a pull
    # request's legs run on the first runner alone while the contract
    # names no pull-request-runners. The release dispatch and the
    # site's publish are the gate job's entries on a push; GitHub's
    # pages seam alone adds the forge's pages deploy after it, and
    # Gitea's container seam publishes from the gate job itself.
    pages = ["pages"] if kind == "github" else []
    legs = ["legs"] if kind == "github" else []
    warm_cache = ["warm-cache"] if kind == "github" else []
    assert list(jobs) == [
        *legs,
        "check",
        "docs",
        "gate",
        "release-dispatch",
        "govern",
        *pages,
        *warm_cache,
    ]
    # The one call per job, its trigger and its job; the isolated govern
    # job runs python -I directly and the pages deploy calls nothing.
    assert {name: _calls(job) for name, job in jobs.items()} == {
        **{name: [] for name in legs},
        "check": [
            'ci.run --trigger=pull-request --job=check --os="${{ matrix.os }}"'
            ' --python="${{ matrix.python }}"'
        ],
        "docs": ["ci.run --trigger=pull-request --job=docs"],
        "gate": ["ci.run --trigger=pull-request --job=gate"],
        "release-dispatch": ["ci.run --trigger=merge --job=release-dispatch"],
        "govern": [],
        **{name: [] for name in pages},
        **{name: ["ci.cache.prepare"] for name in warm_cache},
    }
    govern_runs = "\n".join(str(s.get("run", "")) for s in jobs["govern"]["steps"])
    assert "python -I" in govern_runs
    assert "livery.workshop._govern_entry" in govern_runs
    assert "setup.sh" not in govern_runs
    # The needs and the only conditions: event filters and the
    # verdict job's always().
    assert {name: job.get("needs", []) for name, job in jobs.items()} == {
        **{name: [] for name in legs},
        "check": legs,
        "docs": [],
        "gate": ["check", "docs"],
        "release-dispatch": ["gate"],
        "govern": [],
        **{name: ["gate"] for name in pages},
        **{name: [] for name in warm_cache},
    }
    main_push = "github.event_name == 'push' && github.ref == 'refs/heads/main'"
    pr_guard = (
        "(github.event_name != 'pull_request'"
        " || contains(github.event.pull_request.labels.*.name, 'ci:every-runner')"
        " || matrix.pr_runner == true)"
    )
    assert {name: job.get("if", "") for name, job in jobs.items()} == {
        **dict.fromkeys(legs, ""),
        "check": "" if kind == "github" else pr_guard,
        "docs": "",
        "gate": "always()",
        "release-dispatch": (
            f"always() && needs.gate.result == 'success' && {main_push}"
        ),
        "govern": main_push,
        **dict.fromkeys(
            pages,
            f"always() && needs.gate.result == 'success' && {main_push}",
        ),
        **dict.fromkeys(warm_cache, main_push),
    }
    # The matrix: GitHub reads the legs job's output; Gitea uses a static
    # matrix.include with pr_runner flags because Gitea <= 1.27 evaluates
    # strategy.matrix at parse time.
    if kind == "github":
        assert jobs["check"]["strategy"]["matrix"] == (
            "${{ fromJSON(needs.legs.outputs.matrix) }}"
        )
    else:
        assert "include" in jobs["check"]["strategy"]["matrix"]
        assert "fromJSON" not in str(jobs["check"]["strategy"]["matrix"])
    assert jobs["check"]["runs-on"] == "${{ matrix.os }}"
    for name in (*legs, "docs", "gate", "release-dispatch", "govern", *pages):
        assert jobs[name]["runs-on"] == "ubuntu-latest", name
    # The secrets each job names, and no other.
    assert {name: _secrets(job) for name, job in jobs.items()} == {
        **{name: set() for name in legs},
        "check": set(),
        "docs": set(),
        "gate": {"GITHUB_TOKEN"},
        "release-dispatch": {"GITHUB_TOKEN"},
        "govern": {"FORGE_ADMIN_TOKEN"},
        **{name: set() for name in pages},
        **{name: set() for name in warm_cache},
    }
    # The checkouts a job's verbs need: the legs and the verdict diff
    # against a merge base, the docs job reads tags for the release
    # view, govern reads the commit's parent, the pages deploy checks
    # nothing out.
    depth: dict[str, dict[str, Any]] = {
        name: next(
            (
                step.get("with", {})
                for step in job["steps"]
                if str(step.get("uses", "")).startswith("actions/checkout")
            ),
            {},
        )
        for name, job in jobs.items()
    }
    assert depth["check"].get("fetch-depth") == 0
    assert depth["gate"].get("fetch-depth") == 0
    assert depth["govern"].get("fetch-depth") == 2
    assert depth["docs"].get("fetch-tags") is True
    for name in pages:
        assert not [s for s in jobs[name]["steps"] if "checkout" in str(s)], name
    # Each check leg uploads its ephemeral run-legs bundle (even when red,
    # 1-day retention), and docs uploads the built site on a push; gate
    # downloads run-legs always and site on a push.
    uploads = [
        (name, step)
        for name, job in jobs.items()
        for step in job["steps"]
        if "upload-artifact" in str(step.get("uses", ""))
    ]
    assert [
        (n, s.get("if", ""), s["with"]["name"], s["with"]["path"]) for n, s in uploads
    ] == [
        (
            "check",
            "always()",
            "run-legs-${{ matrix.os }}-${{ matrix.python }}",
            ".workshop/run-legs\n",
        ),
        ("docs", main_push, "site", "site\n"),
    ]
    assert uploads[0][1]["with"]["retention-days"] == 1
    assert uploads[0][1]["with"]["include-hidden-files"] is True
    downloads = [
        (name, step)
        for name, job in jobs.items()
        for step in job["steps"]
        if "download-artifact" in str(step.get("uses", ""))
    ]
    assert [
        (n, s.get("if", ""), s["with"]["pattern"], s["with"]["path"])
        for n, s in downloads
    ] == [
        ("gate", "", "run-legs*", ".workshop/run-legs"),
        ("gate", main_push, "site*", "site"),
    ]
    # Both downloads tolerate missing artifacts so the verdict still runs.
    assert downloads[0][1]["continue-on-error"] is True
    assert downloads[1][1]["continue-on-error"] is True


def test_the_github_gate_grants_the_store_writes_and_the_pages_deploy(
    tmp_path: Path,
) -> None:
    skip_unless_installed("docs", "pages")
    # Every GitHub job declares explicit least-privilege permissions:
    # read-only jobs declare contents: read; gate holds contents: write alone
    # (never actions: write on pull-request runs); release-dispatch runs only
    # on push to main and holds contents: read + actions: write.
    jobs = _doc(generate(_root(tmp_path, "github"))[".github/workflows/ci.yml"])["jobs"]
    assert jobs["check"]["permissions"] == {"contents": "read"}
    assert jobs["gate"]["permissions"] == {"contents": "write"}
    assert jobs["release-dispatch"]["permissions"] == {
        "contents": "read",
        "actions": "write",
    }
    assert (
        jobs["release-dispatch"]["if"] == "always() && needs.gate.result == 'success'"
        " && github.event_name == 'push' && github.ref == 'refs/heads/main'"
    )
    # The pages seam: the gate job uploads the site it collected and
    # refreshed, on a push alone, and the pages job deploys it with
    # the environment's grant and nothing else.
    upload = next(
        step
        for step in jobs["gate"]["steps"]
        if str(step.get("uses", "")).startswith("actions/upload-pages-artifact")
    )
    assert (
        upload["if"] == "github.event_name == 'push' && github.ref == 'refs/heads/main'"
    )
    assert upload["with"] == {"path": "site"}
    assert jobs["pages"]["permissions"] == {
        "contents": "read",
        "pages": "write",
        "id-token": "write",
    }
    assert jobs["pages"]["environment"]["name"] == "github-pages"
    assert jobs["pages"]["concurrency"] == {
        "group": "pages",
        "cancel-in-progress": False,
    }
    uses = [str(step.get("uses", "")) for step in jobs["pages"]["steps"]]
    assert len(uses) == 1 and uses[0].startswith("actions/deploy-pages")
    for name in ("check", "docs", "gate", "govern", "pages"):
        assert "actions" not in str(jobs[name].get("permissions")), name
    for name in ("docs", "govern"):
        assert jobs[name]["permissions"] == {"contents": "read"}, name


def test_the_gitea_gate_carries_no_grant_and_runs_on_the_first_runner(
    tmp_path: Path,
) -> None:
    skip_unless_installed("docs")
    doc = _doc(generate(_root(tmp_path, "gitea"))[".gitea/workflows/ci.yml"])
    for name, job in doc["jobs"].items():
        assert "permissions" not in job, name
        assert "environment" not in job, name
    assert doc["jobs"]["docs"]["runs-on"] == "ubuntu-latest"


# --- the scheduled trigger ----------------------------------------------------


@pytest.mark.parametrize("kind", KINDS)
def test_the_nightly_shell_runs_the_clock_and_a_dispatch_on_every_python(
    tmp_path: Path, kind: str
) -> None:
    doc = _doc(generate(_root(tmp_path, kind))[f".{kind}/workflows/scheduled.yml"])
    triggers = _triggers(doc)
    assert set(triggers) == {"schedule", "workflow_dispatch"}
    assert triggers["schedule"] == [{"cron": "17 4 * * *"}]
    jobs = doc["jobs"]
    assert list(jobs) == ["due", "scheduled", "suite"]
    assert jobs["due"]["runs-on"] == "ubuntu-latest"
    assert jobs["due"]["outputs"] == {
        "scheduled": "${{ steps.due.outputs.scheduled }}",
        "suite": "${{ steps.due.outputs.suite }}",
    }
    assert _calls(jobs["due"]) == [
        'ci.due --trigger=scheduled --output="$GITHUB_OUTPUT"'
    ]
    assert jobs["scheduled"]["strategy"]["matrix"] == {"python": ["3.13", "3.14"]}
    assert jobs["scheduled"]["runs-on"] == "ubuntu-latest"
    assert _calls(jobs["scheduled"]) == [
        'ci.run --trigger=scheduled --job=scheduled --python="${{ matrix.python }}"'
    ]
    # The repository's token where there is one, else the job's.
    assert _secrets(jobs["scheduled"]) == {"FORGE_TOKEN", "GITHUB_TOKEN"}
    assert jobs["scheduled"]["needs"] == ["due"]
    assert jobs["scheduled"]["if"] == "needs.due.outputs.scheduled == 'true'"
    # The suite job fans out across every runner on the gate Python.
    assert jobs["suite"]["strategy"]["matrix"] == {
        "os": ["ubuntu-latest", "macos-latest"],
        "python": ["3.13", "3.14"],
    }
    assert jobs["suite"]["runs-on"] == "${{ matrix.os }}"
    assert jobs["suite"]["needs"] == ["due"]
    assert jobs["suite"]["if"] == "needs.due.outputs.suite == 'true'"
    assert _calls(jobs["suite"]) == [
        'ci.run --trigger=scheduled --job=suite --os="${{ matrix.os }}"'
        ' --python="${{ matrix.python }}"'
    ]
    # The job pushes its profile trace to the state store at its end,
    # which GitHub's read-only default token needs the grant for.
    if kind == "github":
        assert jobs["scheduled"]["permissions"] == {"contents": "write"}
        assert jobs["suite"]["permissions"] == {"contents": "write"}
    else:
        assert "permissions" not in jobs["scheduled"]
        assert "permissions" not in jobs["suite"]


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
        return {k: v for k, v in doc.items() if k not in ("workflow", "stages")}
    text = _actions_workflow(
        facts, prog, point.workflow, forge=kind, everything=everything
    )
    jobs: dict[str, Any] = _doc(text)["jobs"]
    return jobs


def _job_calls(job: dict[str, Any]) -> list[str]:
    """Every runner call a rendered job makes, ``fm`` stripped, on any forge."""
    if "script" not in job:
        return _calls(job)
    prog = f"{footman.prog()} "
    return [line.removeprefix(prog) for line in job["script"] if line.startswith(prog)]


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
    value = "$workshop" if kind == "gitlab" else "$WORKSHOP_DRIVER"
    assert {name: _job_calls(job) for name, job in pinned.items()} == {
        "build": [
            f'release.driver --workshop="{value}"',
            "ci.run --trigger=ship --job=build",
        ],
        "upload": [
            f'release.driver --workshop="{value}"',
            "ci.run --trigger=ship --job=upload",
        ],
    }


@pytest.mark.parametrize("kind", (*KINDS, "gitlab"))
def test_a_runners_job_fans_out_to_each_label_its_function_names_once(
    tmp_path: Path, kind: str
) -> None:
    jobs = _rendered(_root(tmp_path, kind), kind, _shipping(_two_labels))
    assert list(jobs) == ["build", "upload"]
    assert jobs["upload"]["needs"] == ["build"]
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
    assert set(triggers) == {"workflow_dispatch"}
    inputs = triggers["workflow_dispatch"]["inputs"]
    assert set(inputs) == {"ref", "workshop"}
    assert inputs["ref"]["required"] is True
    assert inputs["workshop"]["required"] is False
    assert inputs["workshop"]["default"] == ""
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
    assert build_upload["path"] == (
        "packages/*/dist/*\npackages/*/*/dist/*\npackages/.release-dists.json\n"
    )
    assert build_upload["retention-days"] == 1

    publish = jobs["publish"]
    assert publish["needs"] == ["build"] and "if" not in publish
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
    assert checkout["ref"] == "${{ inputs.ref }}"
    assert checkout["fetch-depth"] == 0
    # On GitHub, publish uses only GITHUB_TOKEN (never FORGE_TOKEN) and hands off
    # workflow-diff tag refusals to the conditional receipts job; on Gitea,
    # protected tags still require FORGE_TOKEN on publish directly.
    if kind == "github":
        assert "token" not in checkout
        assert publish["environment"] == "publish"
        assert publish["permissions"] == {"id-token": "write", "contents": "write"}
        assert _secrets(publish) == {"GITHUB_TOKEN", "PYPI_TOKEN"}
        assert publish["outputs"] == {
            "pending_receipts": "${{ steps.publish.outputs.pending_receipts }}"
        }
        receipts = jobs["receipts"]
        assert receipts["needs"] == ["build", "publish"]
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
        assert _secrets(receipts) == {"FORGE_TOKEN", "GITHUB_TOKEN"}
        receipts_runs = "\n".join(str(s.get("run", "")) for s in receipts["steps"])
        assert "--receipts-only" in receipts_runs
    else:
        assert checkout["token"] == "${{ secrets.FORGE_TOKEN }}"
        assert "permissions" not in publish and "environment" not in publish
        assert _secrets(publish) == {"FORGE_TOKEN", "UV_PUBLISH_TOKEN", "GITHUB_TOKEN"}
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
    assert upload["path"] == "packages/*/dist/*\npackages/*/*/dist/*\n"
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
    # The fallback first: a deploy through another seam keeps its own
    # name and leaves GitLab Pages alone.
    root = _root(tmp_path, "gitlab")
    contract = (root / "workshop.toml").read_text()
    (root / "workshop.toml").write_text(
        contract.replace("extensions = []", 'extensions = ["docs"]')
        + '\n[[destinations.site]]\nname = "docs"\npath = "site"\n'
        'provider = "docs-ssh"\n'
    )
    jobs = _doc(generate(root)[".gitlab-ci.yml"])
    assert "pages" not in jobs
    # The gate job publishes through the seam from its own entries and
    # keeps no artifact; the docs job keeps the site it built for it.
    assert "artifacts" not in jobs["gate"]
    assert jobs["gate"]["script"][-1].endswith(
        "ci.run --trigger=pull-request --job=gate"
    )
    assert jobs["docs"]["artifacts"] == {"paths": ["site"], "expire_in": "1 day"}


def test_the_gitlab_document_names_its_pipelines_and_runs_every_declared_job(
    tmp_path: Path,
) -> None:
    skip_unless_installed("docs")
    prog = footman.prog()
    text = generate(_root(tmp_path, "gitlab"))[".gitlab-ci.yml"]
    doc = _doc(text)
    # Every pipeline is named after its workflow file: a dispatch or
    # the clock carries the variable, and a merge request or a push to
    # main sets it to the gate's file through the rule that admits it.
    assert doc["workflow"]["name"] == "$FORGE_WORKFLOW"
    assert doc["workflow"]["rules"] == [
        {"if": "$FORGE_WORKFLOW"},
        {
            "if": '$CI_PIPELINE_SOURCE == "merge_request_event"',
            "variables": {"FORGE_WORKFLOW": "ci.yml"},
        },
        {
            "if": '$CI_COMMIT_BRANCH == "main"',
            "variables": {"FORGE_WORKFLOW": "ci.yml"},
        },
    ]
    jobs = {k: v for k, v in doc.items() if k not in ("workflow", "stages")}
    # The declared jobs in order, GitLab Pages' own job after the gate
    # job whose site it publishes, and the wave as it is until its
    # jobs are entries.
    assert list(jobs) == [
        "check",
        "docs",
        "gate",
        "release-dispatch",
        "govern",
        "pages",
        "scheduled",
        "suite",
        "build",
        "publish",
    ]
    scripts = {
        name: [line for line in job["script"] if line.startswith(prog)]
        for name, job in jobs.items()
    }
    assert scripts == {
        "check": [
            f'{prog} ci.run --trigger=pull-request --job=check --os="ubuntu-latest"'
            ' --python="3.13"'
        ],
        "docs": [f"{prog} ci.run --trigger=pull-request --job=docs"],
        "gate": [f"{prog} ci.run --trigger=pull-request --job=gate"],
        "release-dispatch": [f"{prog} ci.run --trigger=merge --job=release-dispatch"],
        "pages": [],
        "govern": [],
        "scheduled": [
            f'{prog} ci.run --trigger=scheduled --job=scheduled --python="3.13"'
        ],
        "suite": [
            f'{prog} ci.run --trigger=scheduled --job=suite --os="ubuntu-latest"'
            ' --python="3.13"'
        ],
        "build": [
            f'{prog} release.driver --workshop="$workshop"',
            f"{prog} ci.run --trigger=release --job=build",
        ],
        "publish": [],
    }
    assert any("livery.workshop._govern_entry" in s for s in jobs["govern"]["script"])
    assert not any("setup.sh" in s for s in jobs["govern"]["script"])
    assert any("livery.workshop._publish_entry" in s for s in jobs["publish"]["script"])
    assert not any("setup.sh" in s for s in jobs["publish"]["script"])
    assert {name: job["stage"] for name, job in jobs.items()} == {
        "check": "check",
        "docs": "check",
        "gate": "check",
        "release-dispatch": "release",
        "pages": "release",
        "govern": "release",
        "scheduled": "check",
        "suite": "check",
        "build": "release",
        "publish": "release",
    }
    assert jobs["gate"]["needs"] == ["check", "docs"]
    assert jobs["pages"]["needs"] == ["gate"]

    # The rules: a tag never; the gate's jobs on a merge request, a
    # dispatch and main's push (the merge trigger inherits them); the
    # merge trigger's own on the push alone; the scheduled jobs on the clock
    # and a dispatch, both routed by the pipeline's variable.
    def conditions(name: str) -> list[str]:
        return [rule["if"] for rule in jobs[name]["rules"]]

    tag_never = "$CI_COMMIT_TAG"
    gate_rules = [
        tag_never,
        '$CI_PIPELINE_SOURCE == "merge_request_event"',
        '$FORGE_WORKFLOW == "ci.yml"',
        '$CI_COMMIT_BRANCH == "main" && $CI_PIPELINE_SOURCE == "push"',
    ]
    assert conditions("check") == gate_rules
    assert conditions("gate") == gate_rules
    assert jobs["gate"]["rules"][1]["when"] == "always"
    assert conditions("govern") == [
        tag_never,
        '$CI_COMMIT_BRANCH == "main" && $CI_PIPELINE_SOURCE == "push"',
    ]
    assert conditions("scheduled") == [
        tag_never,
        '$CI_PIPELINE_SOURCE == "schedule" && $FORGE_WORKFLOW == "scheduled.yml"',
        '$FORGE_WORKFLOW == "scheduled.yml"',
    ]
    assert conditions("pages") == [
        tag_never,
        '$CI_COMMIT_BRANCH == "main" && $CI_PIPELINE_SOURCE == "push"',
    ]
    # The pages seam and the wave's push, GitLab's own plumbing: the
    # site the docs job kept and the gate job refreshed, moved to
    # public/ as the pages artifact, and origin rewritten with the
    # push token after the dispatched ref is checked out. The
    # commit-title regex that once started the wave is gone: the gate
    # job's dispatch entry starts it through the API.
    assert jobs["pages"]["script"] == ["mv site public"]
    assert jobs["pages"]["artifacts"] == {"paths": ["public"]}
    assert jobs["docs"]["artifacts"] == {"paths": ["site"], "expire_in": "1 day"}
    assert jobs["gate"]["artifacts"] == {"paths": ["site"], "expire_in": "1 day"}
    publish_script = jobs["publish"]["script"]
    assert 'git merge-base --is-ancestor "$ref" HEAD' in publish_script[0]
    assert publish_script[1] == 'git checkout --quiet "$ref"'
    assert publish_script[2] == "git fetch --tags"
    assert "GITLAB_PUSH_TOKEN" in publish_script[3]
    assert jobs["publish"]["rules"] == [
        {"if": "$CI_COMMIT_TAG", "when": "never"},
        {"if": '$FORGE_WORKFLOW == "release.yml"'},
    ]
    assert "CI_COMMIT_TITLE" not in text

    # The job token cannot push: every job that writes the store or
    # pushes rewrites origin with the push token before its call, the
    # nightly for its profile trace among them; check runs read-only and
    # hands leg data to gate as an ephemeral artifact.
    def rewrites(name: str) -> bool:
        return any("GITLAB_PUSH_TOKEN" in line for line in jobs[name]["script"])

    assert {name for name in jobs if rewrites(name)} == {
        "gate",
        "scheduled",
        "suite",
        "publish",
    }
    assert jobs["check"]["artifacts"] == {
        "paths": [".workshop/run-legs"],
        "when": "always",
        "expire_in": "1 day",
    }
    assert jobs["gate"]["script"][0].startswith("git remote set-url origin")
    # The address is the server's own protocol, host and port: an
    # instance off 443 is unreachable at a bare https host.
    assert jobs["gate"]["script"][0] == (
        'git remote set-url origin "${CI_SERVER_PROTOCOL}://oauth2:'
        "${GITLAB_PUSH_TOKEN}@${CI_SERVER_HOST}:${CI_SERVER_PORT}/"
        '${CI_PROJECT_PATH}.git"'
    )
    # The checkouts are as deep as the verbs need; FORGE_ADMIN_TOKEN reaches
    # govern from GitLab CI/CD variables without a self-referential override.
    assert jobs["govern"]["variables"] == {"GIT_DEPTH": "2"}
    assert jobs["check"]["variables"] == {"GIT_DEPTH": "0"}
    # The docs job reads the tags for the release view.
    assert jobs["docs"]["variables"] == {"GIT_DEPTH": "0"}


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
    if kind == "github":
        # A legs job holds both matrices as literals, the event and the
        # ci:every-runner label pick one, and the check job reads it from
        # the output: GitHub starts no run for a workflow whose matrix axis
        # is itself an expression. The YAML computes nothing: a pull
        # request without the label takes the narrowed literal, a labelled
        # one and every other event the full one.
        assert list(jobs)[:2] == ["legs", "check"]
        assert jobs["legs"]["runs-on"] == "ubuntu-latest"
        assert jobs["legs"]["outputs"] == {"matrix": "${{ steps.legs.outputs.matrix }}"}
        (step,) = jobs["legs"]["steps"]
        assert step["env"]["LEGS"] == (
            "${{ github.event_name == 'pull_request'"
            " && !contains("
            "github.event.pull_request.labels.*.name, 'ci:every-runner')"
            ' && \'{"os":["ubuntu-latest"],"python":["3.13","3.14"]}\''
            ' || \'{"os":["ubuntu-latest","macos-latest"],'
            '"python":["3.13","3.14"]}\' }}'
        )
        # The comment above the job says what the two literals are and
        # what picks one, label included.
        assert "# The check legs' matrix, two literals" in rendered
        assert "without the ci:every-runner" in rendered
        assert step["run"] == 'echo "matrix=$LEGS" >> "$GITHUB_OUTPUT"'
        assert jobs["check"]["needs"] == ["legs"]
        assert (
            jobs["check"]["strategy"]["matrix"]
            == "${{ fromJSON(needs.legs.outputs.matrix) }}"
        )
    else:
        assert "legs" not in jobs
        assert "fromJSON" not in rendered
        assert "matrix.pr_runner == true" in jobs["check"]["if"]
        assert "ci:every-runner" in jobs["check"]["if"]
        assert jobs["check"]["strategy"]["matrix"]["include"] == [
            {"os": "ubuntu-latest", "python": "3.13", "pr_runner": True},
            {"os": "ubuntu-latest", "python": "3.14", "pr_runner": True},
            {"os": "macos-latest", "python": "3.13", "pr_runner": False},
            {"os": "macos-latest", "python": "3.14", "pr_runner": False},
        ]
    assert jobs["check"]["runs-on"] == "${{ matrix.os }}"
    # The verdict still waits on the legs it judges, and nothing else moved.
    assert jobs["gate"]["needs"] == ["check", "docs"]


def test_pull_request_runners_equal_to_the_runners_render_the_plain_list(
    tmp_path: Path,
) -> None:
    root = _root_narrowing(tmp_path, "github", '["ubuntu-latest", "macos-latest"]')
    jobs = _doc(generate(root)[".github/workflows/ci.yml"])["jobs"]
    assert "legs" not in jobs
    assert jobs["check"]["strategy"]["matrix"]["os"] == [
        "ubuntu-latest",
        "macos-latest",
    ]
    assert jobs["check"].get("needs", []) == []


@pytest.mark.parametrize("kind", KINDS)
def test_a_pull_request_runs_the_first_runner_alone_while_the_key_is_absent(
    tmp_path: Path, kind: str
) -> None:
    # No pull-request-runners key: the legs job's pull request literal
    # names the first runner alone, and every other event's literal
    # names every runner.
    rendered = generate(_root(tmp_path, kind))[f".{kind}/workflows/ci.yml"]
    jobs = _doc(rendered)["jobs"]
    if kind == "github":
        assert list(jobs)[:2] == ["legs", "check"]
        (step,) = jobs["legs"]["steps"]
        assert step["env"]["LEGS"] == (
            "${{ github.event_name == 'pull_request'"
            " && !contains("
            "github.event.pull_request.labels.*.name, 'ci:every-runner')"
            ' && \'{"os":["ubuntu-latest"],"python":["3.13","3.14"]}\''
            ' || \'{"os":["ubuntu-latest","macos-latest"],'
            '"python":["3.13","3.14"]}\' }}'
        )
        assert jobs["check"]["needs"] == ["legs"]
        assert (
            jobs["check"]["strategy"]["matrix"]
            == "${{ fromJSON(needs.legs.outputs.matrix) }}"
        )
    else:
        assert "legs" not in jobs
        assert "matrix.pr_runner == true" in jobs["check"]["if"]
        assert jobs["check"]["strategy"]["matrix"]["include"] == [
            {"os": "ubuntu-latest", "python": "3.13", "pr_runner": True},
            {"os": "ubuntu-latest", "python": "3.14", "pr_runner": True},
            {"os": "macos-latest", "python": "3.13", "pr_runner": False},
            {"os": "macos-latest", "python": "3.14", "pr_runner": False},
        ]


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
    # A pull request over every runner has the full set's shards, so no
    # legs job: the matrix is literal on the check job, as include
    # entries alone, one per os, python and shard in that order. A
    # runner with one shard has its entry without the key: the forge
    # names its job as the unsplit leg, `check (ubuntu-latest, 3.13)`,
    # which is how the runner names it and keys its rows, and the call's
    # shard is empty.
    assert "legs" not in jobs
    assert jobs["check"].get("needs", []) == []
    assert jobs["check"]["strategy"] == {
        "fail-fast": False,
        "matrix": {
            "include": [
                {"os": "ubuntu-latest", "python": "3.13"},
                {"os": "ubuntu-latest", "python": "3.14"},
                {"os": "macos-latest", "python": "3.13", "shard": "1of2"},
                {"os": "macos-latest", "python": "3.13", "shard": "2of2"},
                {"os": "macos-latest", "python": "3.14", "shard": "1of2"},
                {"os": "macos-latest", "python": "3.14", "shard": "2of2"},
            ]
        },
    }
    assert jobs["check"]["runs-on"] == "${{ matrix.os }}"
    assert _calls(jobs["check"]) == [
        'ci.run --trigger=pull-request --job=check --os="${{ matrix.os }}"'
        ' --python="${{ matrix.python }}" --shard="${{ matrix.shard }}"'
    ]
    # The entry's python is quoted as the plain list's is, since YAML
    # reads a bare 3.10 as a number; the shard is a word.
    assert '          - {os: macos-latest, python: "3.14", shard: 2of2}\n' in text
    assert '          - {os: ubuntu-latest, python: "3.14"}\n' in text
    # Nothing else moved: the verdict waits on the check legs as before.
    assert "check" in jobs["gate"]["needs"]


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
    jobs = _doc(generate(root)[".github/workflows/ci.yml"])["jobs"]
    # The runners are the same on every event; the counts differ, so
    # the legs job holds both matrices, each as include entries, and
    # the event picks one. A runner with one shard has no shard key in
    # either literal.
    assert list(jobs)[:2] == ["legs", "check"]
    (step,) = jobs["legs"]["steps"]
    pull = (
        '{"include":['
        '{"os":"ubuntu-latest","python":"3.13","shard":"1of2"},'
        '{"os":"ubuntu-latest","python":"3.13","shard":"2of2"},'
        '{"os":"ubuntu-latest","python":"3.14","shard":"1of2"},'
        '{"os":"ubuntu-latest","python":"3.14","shard":"2of2"},'
        '{"os":"macos-latest","python":"3.13"},'
        '{"os":"macos-latest","python":"3.14"}]}'
    )
    full = (
        '{"include":['
        '{"os":"ubuntu-latest","python":"3.13"},'
        '{"os":"ubuntu-latest","python":"3.14"},'
        '{"os":"macos-latest","python":"3.13","shard":"1of2"},'
        '{"os":"macos-latest","python":"3.13","shard":"2of2"},'
        '{"os":"macos-latest","python":"3.14","shard":"1of2"},'
        '{"os":"macos-latest","python":"3.14","shard":"2of2"}]}'
    )
    assert step["env"]["LEGS"] == (
        f"${{{{ github.event_name == 'pull_request' && !contains("
        f"github.event.pull_request.labels.*.name, 'ci:every-runner') &&"
        f" '{pull}' || '{full}' }}}}"
    )
    assert step["run"] == 'echo "matrix=$LEGS" >> "$GITHUB_OUTPUT"'
    assert jobs["check"]["needs"] == ["legs"]
    assert (
        jobs["check"]["strategy"]["matrix"]
        == "${{ fromJSON(needs.legs.outputs.matrix) }}"
    )
    assert _calls(jobs["check"]) == [
        'ci.run --trigger=pull-request --job=check --os="${{ matrix.os }}"'
        ' --python="${{ matrix.python }}" --shard="${{ matrix.shard }}"'
    ]


def test_narrowed_pull_request_runners_with_a_shard_render_include_literals_for_both(
    tmp_path: Path,
) -> None:
    root = _root_sharded(
        tmp_path,
        "github",
        'shards = { "macos-latest" = 2 }\npull-request-runners = ["ubuntu-latest"]\n',
    )
    jobs = _doc(generate(root)[".github/workflows/ci.yml"])["jobs"]
    # A count above one on any event puts both literals in the include
    # shape, so the one call passes the shard on every event, empty
    # for a runner with one shard; the pull request's literal holds its
    # runners alone, each with the count [ci] shards gives it while
    # pull-request-shards is absent.
    (step,) = jobs["legs"]["steps"]
    pull = (
        '{"include":['
        '{"os":"ubuntu-latest","python":"3.13"},'
        '{"os":"ubuntu-latest","python":"3.14"}]}'
    )
    full = (
        '{"include":['
        '{"os":"ubuntu-latest","python":"3.13"},'
        '{"os":"ubuntu-latest","python":"3.14"},'
        '{"os":"macos-latest","python":"3.13","shard":"1of2"},'
        '{"os":"macos-latest","python":"3.13","shard":"2of2"},'
        '{"os":"macos-latest","python":"3.14","shard":"1of2"},'
        '{"os":"macos-latest","python":"3.14","shard":"2of2"}]}'
    )
    assert step["env"]["LEGS"] == (
        f"${{{{ github.event_name == 'pull_request' && !contains("
        f"github.event.pull_request.labels.*.name, 'ci:every-runner') &&"
        f" '{pull}' || '{full}' }}}}"
    )
    assert _calls(jobs["check"]) == [
        'ci.run --trigger=pull-request --job=check --os="${{ matrix.os }}"'
        ' --python="${{ matrix.python }}" --shard="${{ matrix.shard }}"'
    ]


def test_the_gitlab_check_job_runs_the_first_runners_shards_as_a_parallel_matrix(
    tmp_path: Path,
) -> None:
    prog = footman.prog()
    # The fallback first: a count on another runner leaves the one
    # GitLab leg, on the first runner, as it is.
    root = _root_sharded(tmp_path, "gitlab", 'shards = { "macos-latest" = 2 }\n')
    jobs = _doc(generate(root)[".gitlab-ci.yml"])
    assert "parallel" not in jobs["check"]
    assert jobs["check"]["script"][-1] == (
        f'{prog} ci.run --trigger=pull-request --job=check --os="ubuntu-latest"'
        ' --python="3.13"'
    )
    # The first runner's count runs the job as that many, each passing
    # its SHARD.
    (root / "workshop.toml").write_text(
        (root / "workshop.toml")
        .read_text()
        .replace('shards = { "macos-latest" = 2 }', 'shards = { "ubuntu-latest" = 3 }')
    )
    text = generate(root)[".gitlab-ci.yml"]
    jobs = _doc(text)
    assert jobs["check"]["parallel"] == {
        "matrix": [{"SHARD": ["1of3", "2of3", "3of3"]}]
    }
    assert jobs["check"]["script"][-1] == (
        f'{prog} ci.run --trigger=pull-request --job=check --os="ubuntu-latest"'
        ' --python="3.13" --shard="$SHARD"'
    )
    assert '  parallel:\n    matrix:\n      - SHARD: ["1of3", "2of3", "3of3"]\n' in text
    # The verdict waits on the check job as before, and nothing else moved.
    assert "check" in jobs["gate"]["needs"]
    assert "parallel" not in jobs["gate"]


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
    check = jobs["check"]
    if kind == "github":
        assert check["permissions"] == {"contents": "read"}
    else:
        assert "permissions" not in check
    uploads = [
        step for step in check["steps"] if "upload-artifact" in str(step.get("uses"))
    ]
    assert len(uploads) == 1
    upload = uploads[0]
    assert upload["if"] == "always()"
    assert upload["with"] == {
        "name": "run-legs-${{ matrix.os }}-${{ matrix.python }}-${{ matrix.shard }}",
        "path": ".workshop/run-legs\n",
        "if-no-files-found": "ignore",
        "include-hidden-files": True,
        "retention-days": 1,
    }
    downloads = [
        step
        for step in jobs["gate"]["steps"]
        if "download-artifact" in str(step.get("uses"))
        and step.get("with", {}).get("pattern") == "run-legs*"
    ]
    assert len(downloads) == 1
    assert downloads[0]["continue-on-error"] is True
    assert downloads[0]["with"] == {
        "pattern": "run-legs*",
        "path": ".workshop/run-legs",
        "merge-multiple": True,
    }


def test_gitlab_check_uploads_run_legs_always_with_one_day_expiry(
    tmp_path: Path,
) -> None:
    root = _root_sharded(tmp_path, "gitlab", 'shards = { "ubuntu-latest" = 2 }\n')
    jobs = _doc(generate(root)[".gitlab-ci.yml"])
    assert jobs["check"]["artifacts"] == {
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
    assert "legs" in jobs
    assert _calls(jobs["legs"]) == [
        'ci.legs --trigger=pull-request --output="$GITHUB_OUTPUT"'
    ]
    assert "needs.legs.outputs.skip_check != 'true'" in jobs["check"]["if"]
