"""Tests for portable runner-label mapping across GitHub, Gitea, and GitLab CI hosts."""

from __future__ import annotations

import json

import yaml

from livery.forge import (
    CIJobSpec,
    CITriggerSpec,
    CIWorkspaceSpec,
    GiteaActionsHost,
    GithubActionsHost,
    GitlabCIHost,
)


def _base_spec(
    *,
    runners: tuple[str, ...] = ("linux",),
    pull_request_runners: tuple[str, ...] | None = None,
    optional_runners: tuple[str, ...] = (),
    runner_labels: dict[str, tuple[str, ...]] | None = None,
    shards: dict[str, int] | None = None,
    selection_enabled: bool = False,
    extra_jobs: tuple[CIJobSpec, ...] = (),
) -> CIWorkspaceSpec:
    pr_runners = runners[:1] if pull_request_runners is None else pull_request_runners
    triggers = (
        CITriggerSpec(
            name="pull-request",
            workflow="ci.yml",
            events=("pull_request", "workflow_dispatch"),
            trust="untrusted",
            jobs=(
                CIJobSpec(name="check", trigger="pull-request", matrix="legs"),
                CIJobSpec(
                    name="gate",
                    trigger="pull-request",
                    needs=("check",),
                    always=True,
                ),
                *extra_jobs,
            ),
        ),
    )
    return CIWorkspaceSpec(
        prog="fm",
        triggers=triggers,
        runners=runners,
        pull_request_runners=pr_runners,
        optional_runners=optional_runners,
        runner_labels={} if runner_labels is None else runner_labels,
        shards={} if shards is None else shards,
        python_versions=("3.14",),
        gate_pythons=("3.14",),
        selection_enabled=selection_enabled,
    )


def test_literal_runner_labels_preserve_exact_runs_on_and_no_gitlab_tags() -> None:
    """Literal labels without remapping emit matrix.os on Actions and no GitLab tags."""
    spec = _base_spec(
        runners=("ubuntu-latest", "macos-latest"),
        pull_request_runners=("ubuntu-latest", "macos-latest"),
        runner_labels={
            "linux": ("ubuntu-latest",),
            "macos": ("macos-latest",),
            "windows": ("windows-latest",),
        },
    )
    for host in (GithubActionsHost(), GiteaActionsHost()):
        wf_path = next(iter(host.workflow_paths(spec)))
        doc = yaml.safe_load(host.render(spec)[wf_path])
        assert doc["jobs"]["check"]["runs-on"] == "${{ matrix.os }}"
        assert doc["jobs"]["check"]["strategy"]["matrix"] == {
            "os": ["ubuntu-latest", "macos-latest"],
            "python": ["3.14"],
        }
        assert doc["jobs"]["gate"]["runs-on"] == "ubuntu-latest"

    gl_doc = yaml.safe_load(GitlabCIHost().render(spec)[".gitlab-ci.yml"])
    assert "tags" not in gl_doc["check"]
    assert "tags" not in gl_doc["gate"]


def test_abstract_single_and_multi_label_rendering_on_actions_hosts() -> None:
    """Single and multi-label mappings render runs-on and matrix.runs_on cleanly."""
    spec = _base_spec(
        runners=("linux", "macos"),
        pull_request_runners=("linux", "macos"),
        runner_labels={
            "linux": ("self-hosted", "linux", "x64"),
            "macos": ("macos-15",),
            "linux-gpu": ("self-hosted", "linux", "gpu:nvidia"),
        },
        extra_jobs=(
            CIJobSpec(
                name="wheel-build",
                trigger="pull-request",
                matrix="runners",
                runners=("linux", "macos"),
            ),
            CIJobSpec(
                name="gpu-bench",
                trigger="pull-request",
                matrix="declared",
                runners=("linux-gpu",),
                pythons=("3.14",),
            ),
            CIJobSpec(
                name="py-matrix",
                trigger="pull-request",
                matrix="pythons",
            ),
        ),
    )
    for host in (GithubActionsHost(), GiteaActionsHost()):
        wf_path = next(iter(host.workflow_paths(spec)))
        doc = yaml.safe_load(host.render(spec)[wf_path])
        assert doc["jobs"]["gate"]["runs-on"] == ["self-hosted", "linux", "x64"]
        assert doc["jobs"]["py-matrix"]["runs-on"] == ["self-hosted", "linux", "x64"]

        check_job = doc["jobs"]["check"]
        assert check_job["runs-on"] == "${{ matrix.runs_on }}"
        assert check_job["strategy"]["matrix"] == {
            "include": [
                {
                    "os": "linux",
                    "runs_on": ["self-hosted", "linux", "x64"],
                    "python": "3.14",
                },
                {"os": "macos", "runs_on": "macos-15", "python": "3.14"},
            ]
        }

        wheel_job = doc["jobs"]["wheel-build"]
        assert wheel_job["runs-on"] == "${{ matrix.runs_on }}"
        assert wheel_job["strategy"]["matrix"] == {
            "include": [
                {"os": "linux", "runs_on": ["self-hosted", "linux", "x64"]},
                {"os": "macos", "runs_on": "macos-15"},
            ]
        }

        gpu_job = doc["jobs"]["gpu-bench"]
        assert gpu_job["runs-on"] == "${{ matrix.runs_on }}"
        assert gpu_job["strategy"]["matrix"] == {
            "include": [
                {
                    "os": "linux-gpu",
                    "runs_on": ["self-hosted", "linux", "gpu:nvidia"],
                    "python": "3.14",
                }
            ]
        }


def test_optional_runners_triggers_dynamic_legs_job_and_remapped_runs_on() -> None:
    """GitHub emits dynamic ci.legs for optional_runners; Gitea stays static."""
    spec = _base_spec(
        runners=("ubuntu-latest",),
        pull_request_runners=("ubuntu-latest",),
        optional_runners=("linux-gpu",),
        runner_labels={
            "linux-gpu": ("self-hosted", "linux", "gpu"),
        },
        shards={"linux-gpu": 2},
    )
    gh = GithubActionsHost()
    gh_text = gh.render(spec)[".github/workflows/ci.yml"]
    gh_doc = yaml.safe_load(gh_text)
    assert "legs" in gh_doc["jobs"]
    assert any(
        "ci.legs" in step.get("run", "") for step in gh_doc["jobs"]["legs"]["steps"]
    )
    assert gh_doc["jobs"]["check"]["runs-on"] == "${{ matrix.runs_on }}"
    assert "legs" in gh_doc["jobs"]["check"]["needs"]
    assert '--shard="${{ matrix.shard }}"' in gh_text

    gt = GiteaActionsHost()
    gt_text = gt.render(spec)[".gitea/workflows/ci.yml"]
    gt_doc = yaml.safe_load(gt_text)
    assert "legs" not in gt_doc["jobs"]
    assert "fromJSON" not in gt_text
    assert gt_doc["jobs"]["check"]["runs-on"] == "${{ matrix.os }}"


def test_gitea_static_pr_runner_narrowing_avoids_fromjson_matrix() -> None:
    """Gitea narrows pull-request runners with a static matrix + job if guard."""
    spec = _base_spec(
        runners=("linux", "macos", "windows"),
        pull_request_runners=("linux",),
        runner_labels={
            "linux": ("ubuntu-latest",),
            "macos": ("macos-latest",),
            "windows": ("windows-latest",),
        },
    )
    text = GiteaActionsHost().render(spec)[".gitea/workflows/ci.yml"]
    doc = yaml.safe_load(text)
    assert "legs" not in doc["jobs"]
    assert "fromJSON" not in text
    check_job = doc["jobs"]["check"]
    assert "needs" not in check_job
    assert check_job["runs-on"] == "${{ matrix.runs_on }}"
    assert "matrix.pr_runner == true" in check_job["if"]
    assert "ci:every-runner" in check_job["if"]
    assert check_job["strategy"]["matrix"] == {
        "include": [
            {
                "os": "linux",
                "runs_on": "ubuntu-latest",
                "python": "3.14",
                "pr_runner": True,
            },
            {
                "os": "macos",
                "runs_on": "macos-latest",
                "python": "3.14",
                "pr_runner": False,
            },
            {
                "os": "windows",
                "runs_on": "windows-latest",
                "python": "3.14",
                "pr_runner": False,
            },
        ]
    }


def test_static_legs_job_embeds_runs_on_when_remapped() -> None:
    """Static two-literal legs job embeds runs_on in both JSON matrix literals."""
    spec = _base_spec(
        runners=("linux", "windows"),
        pull_request_runners=("linux",),
        runner_labels={
            "linux": ("ubuntu-latest",),
            "windows": ("self-hosted", "win"),
        },
    )
    text = GithubActionsHost().render(spec)[".github/workflows/ci.yml"]
    doc = yaml.safe_load(text)
    assert doc["jobs"]["legs"]["runs-on"] == "ubuntu-latest"
    assert doc["jobs"]["check"]["runs-on"] == "${{ matrix.runs_on }}"
    legs_env = doc["jobs"]["legs"]["steps"][0]["env"]["LEGS"]
    # Extract both single-quoted JSON literals from the Actions expression.
    parts = legs_env.split("'")
    json_payloads = [json.loads(p) for p in parts if p.startswith("{")]
    assert len(json_payloads) == 2
    assert json_payloads[0] == {
        "include": [{"os": "linux", "runs_on": "ubuntu-latest", "python": "3.14"}]
    }
    assert json_payloads[1] == {
        "include": [
            {"os": "linux", "runs_on": "ubuntu-latest", "python": "3.14"},
            {"os": "windows", "runs_on": ["self-hosted", "win"], "python": "3.14"},
        ]
    }


def test_gitlab_renders_mapped_runner_tags_for_default_and_declared_jobs() -> None:
    """GitLab CI flattens single and multi-label runner mappings into job tags."""
    spec = _base_spec(
        runners=("linux",),
        pull_request_runners=("linux",),
        runner_labels={
            "linux": ("docker", "linux", "docker"),
            "linux-gpu": ("self-hosted", "gpu:a100"),
        },
        extra_jobs=(
            CIJobSpec(
                name="gpu-bench",
                trigger="pull-request",
                matrix="declared",
                runners=("linux-gpu",),
                pythons=("3.14",),
            ),
        ),
    )
    gl_doc = yaml.safe_load(GitlabCIHost().render(spec)[".gitlab-ci.yml"])
    assert gl_doc["check"]["tags"] == ["docker", "linux"]
    assert gl_doc["gate"]["tags"] == ["docker", "linux"]
    assert gl_doc["gpu-bench"]["tags"] == ["self-hosted", "gpu:a100"]
