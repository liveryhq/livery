"""Tests for the CI-host backend axis in livery.forge."""

from __future__ import annotations

import pytest
import yaml

from livery.forge import (
    ACTION_PINS,
    ArtifactCollect,
    ArtifactPublish,
    CIJobSpec,
    CITriggerSpec,
    CIWorkspaceSpec,
    ConcurrencySpec,
    CredentialSpec,
    ForgeError,
    GiteaActionsHost,
    GithubActionsHost,
    GitlabCIHost,
    HostStepSpec,
    OidcAudience,
    Unsupported,
    WorkflowInputSpec,
    WorkflowRunFilter,
    ci_host,
    default_ci_host,
)


def _sample_spec() -> CIWorkspaceSpec:
    return CIWorkspaceSpec(
        prog="fm",
        runners=("ubuntu-latest",),
        pull_request_runners=("ubuntu-latest",),
        python_versions=("3.13",),
        gate_pythons=("3.13",),
        triggers=(
            CITriggerSpec(
                name="merge",
                workflow="ci.yml",
                events=("push",),
                trust="trusted",
                jobs=(
                    CIJobSpec(
                        name="govern",
                        trigger="merge",
                        access="admin",
                        fetch="2",
                        token="admin",
                        environment="govern",
                        isolated_command=(
                            "uv run --isolated --no-project"
                            " --with livery-workshop==1.0.0"
                            " -- python3 -I -m livery.workshop._govern_entry"
                            " --if-changed"
                        ),
                        gitlab_stage="release",
                    ),
                ),
            ),
        ),
    )


def test_default_ci_host_maps_repository_hosts_and_refuses_unknown() -> None:
    assert default_ci_host("github") == "github-actions"
    assert default_ci_host("gitlab") == "gitlab-ci"
    assert default_ci_host("gitea") == "gitea-actions"
    with pytest.raises(ForgeError, match="unknown repository forge kind"):
        default_ci_host("bitbucket")


def test_ci_host_factory_and_capabilities() -> None:
    gh = ci_host("github-actions")
    gl = ci_host("gitlab-ci")
    gt = ci_host("gitea-actions")

    assert isinstance(gh, GithubActionsHost)
    assert isinstance(gl, GitlabCIHost)
    assert isinstance(gt, GiteaActionsHost)

    assert (
        gh.supports("environments")
        and gh.supports("oidc")
        and gh.supports("workflow_run")
    )
    assert gl.supports("oidc") and gl.supports("scoped_secrets")
    assert not gl.supports("workflow_run") and not gl.supports("environments")
    assert (
        gt.supports("workflow_run")
        and not gt.supports("environments")
        and not gt.supports("oidc")
        and not gt.supports("matrix_dynamic")
    )

    assert gh.secret_scope_kind() == "environment"
    assert gl.secret_scope_kind() == "protected_variable"
    assert gt.secret_scope_kind() == "repository"
    assert gh.default_token_source() == "GITHUB_TOKEN"
    assert gl.default_token_source() == "CI_JOB_TOKEN"
    assert gt.default_token_source() == "GITEA_TOKEN"

    with pytest.raises(Unsupported, match="gitlab-ci does not support workflow_run"):
        gl.require("workflow_run")
    with pytest.raises(Unsupported, match="gitea-actions does not support oidc"):
        gt.require("oidc")
    with pytest.raises(ForgeError, match="unknown CI host"):
        ci_host("jenkins")


def test_action_pins_live_in_forge_and_pin_immutable_shas() -> None:
    for host_kind in ("github-actions", "gitea-actions"):
        pins = ACTION_PINS[host_kind]
        assert "checkout" in pins
        for ref in pins.values():
            assert "@" in ref
            sha = ref.split("@", 1)[1].split()[0]
            assert len(sha) == 40


def test_render_static_isolated_job_across_all_three_ci_hosts() -> None:
    spec = _sample_spec()
    for host_kind, expected_path in (
        ("github-actions", ".github/workflows/ci.yml"),
        ("gitea-actions", ".gitea/workflows/ci.yml"),
        ("gitlab-ci", ".gitlab-ci.yml"),
    ):
        host = ci_host(host_kind)
        assert host.workflow_paths(spec) == (expected_path,)
        rendered = host.render(spec)
        assert list(rendered) == [expected_path]
        text = rendered[expected_path]
        assert "tomllib" not in text
        assert (
            "uv run --isolated --no-project --with livery-workshop==1.0.0"
            " -- python3 -I -m livery.workshop._govern_entry --if-changed"
        ) in text
        parsed = yaml.safe_load(text)
        assert isinstance(parsed, dict)


def test_oidc_and_extension_credentials_render_per_ci_host() -> None:
    spec = CIWorkspaceSpec(
        prog="fm",
        runners=("ubuntu-latest",),
        pull_request_runners=("ubuntu-latest",),
        python_versions=("3.13",),
        gate_pythons=("3.13",),
        triggers=(
            CITriggerSpec(
                name="release",
                workflow="release.yml",
                events=("workflow_dispatch",),
                trust="trusted",
                jobs=(
                    CIJobSpec(
                        name="upload",
                        trigger="release",
                        access="write",
                        environment="pypi",
                        credentials=(
                            CredentialSpec(
                                name="package-index",
                                access="write",
                                reads_as="UV_PUBLISH_TOKEN",
                                secret="PYPI_TOKEN",
                                optional=True,
                                extension="python",
                            ),
                        ),
                        oidc_audiences=(
                            OidcAudience(
                                audience="pypi",
                                reads_as="PYPI_ID_TOKEN",
                                extension="python",
                            ),
                        ),
                        gitlab_stage="release",
                    ),
                ),
            ),
        ),
    )

    gh_doc = yaml.safe_load(
        ci_host("github-actions").render(spec)[".github/workflows/release.yml"]
    )
    gh_job = gh_doc["jobs"]["upload"]
    assert gh_job["permissions"]["id-token"] == "write"
    assert gh_job["environment"] == "pypi"
    upload_step = next(s for s in gh_job["steps"] if s.get("name") == "Upload")
    assert upload_step["env"]["UV_PUBLISH_TOKEN"] == "${{ secrets.PYPI_TOKEN }}"

    gl_doc = yaml.safe_load(ci_host("gitlab-ci").render(spec)[".gitlab-ci.yml"])
    gl_job = gl_doc["upload"]
    assert gl_job["id_tokens"] == {"PYPI_ID_TOKEN": {"aud": "pypi"}}
    assert gl_job["variables"]["UV_PUBLISH_TOKEN"] == "$PYPI_TOKEN"


def test_workflow_run_and_concurrency_render_and_gitlab_refuses_standalone() -> None:
    queue_spec = CIWorkspaceSpec(
        prog="fm",
        runners=("ubuntu-latest",),
        pull_request_runners=("ubuntu-latest",),
        python_versions=("3.13",),
        gate_pythons=("3.13",),
        triggers=(
            CITriggerSpec(
                name="queue",
                workflow="queue.yml",
                events=("push", "pull_request_target", "workflow_run"),
                trust="trusted",
                pull_request_types=("labeled",),
                workflow_run=WorkflowRunFilter(workflows=("ci",), types=("completed",)),
                concurrency=ConcurrencySpec(
                    group="merge-queue", cancel_in_progress=False
                ),
                jobs=(
                    CIJobSpec(
                        name="queue",
                        trigger="queue",
                        access="write",
                        token="secret",
                        environment="automation",
                        isolated_command=(
                            "uv run --isolated --no-project"
                            " --with ./packages/extensions/queue"
                            " -- python3 -I -m livery.extensions.queue._entry"
                        ),
                        gitlab_stage="release",
                    ),
                ),
            ),
        ),
    )

    gh_text = ci_host("github-actions").render(queue_spec)[
        ".github/workflows/queue.yml"
    ]
    gh_doc = yaml.safe_load(gh_text)
    triggers = gh_doc.get("on", gh_doc.get(True))
    assert triggers["workflow_run"] == {"workflows": ["ci"], "types": ["completed"]}
    assert triggers["pull_request_target"] == {"types": ["labeled"]}
    assert gh_doc["concurrency"] == {
        "group": "merge-queue",
        "cancel-in-progress": False,
    }
    assert gh_doc["jobs"]["queue"]["environment"] == "automation"

    # Mixed trigger renders on GitLab with resource_group.
    gl_doc = yaml.safe_load(ci_host("gitlab-ci").render(queue_spec)[".gitlab-ci.yml"])
    assert gl_doc["queue"]["resource_group"] == "merge-queue"

    # Standalone workflow_run trigger refuses on GitLab CI.
    standalone_wf_run = CIWorkspaceSpec(
        prog="fm",
        triggers=(
            CITriggerSpec(
                name="after-ci",
                workflow="after.yml",
                events=("workflow_run",),
                workflow_run=WorkflowRunFilter(workflows=("ci",)),
                jobs=(CIJobSpec(name="after", trigger="after-ci"),),
            ),
        ),
    )
    with pytest.raises(Unsupported, match="gitlab-ci does not support workflow_run"):
        ci_host("gitlab-ci").render(standalone_wf_run)


def test_host_restriction_and_host_steps() -> None:
    spec = CIWorkspaceSpec(
        prog="fm",
        triggers=(
            CITriggerSpec(
                name="merge",
                workflow="ci.yml",
                events=("push",),
                jobs=(
                    CIJobSpec(
                        name="deploy",
                        trigger="merge",
                        access="write",
                        hosts=("github-actions",),
                        host_permissions=(("pages", "write"),),
                        host_steps=(
                            HostStepSpec(
                                name="Deploy custom",
                                run="echo deployed",
                            ),
                        ),
                    ),
                ),
            ),
        ),
    )
    gh_doc = yaml.safe_load(
        ci_host("github-actions").render(spec)[".github/workflows/ci.yml"]
    )
    assert gh_doc["jobs"]["deploy"]["permissions"]["pages"] == "write"
    assert any(
        s.get("name") == "Deploy custom" for s in gh_doc["jobs"]["deploy"]["steps"]
    )

    with pytest.raises(Unsupported, match="gitea-actions is not among supported hosts"):
        ci_host("gitea-actions").render(spec)
    with pytest.raises(Unsupported, match="gitlab-ci is not among supported hosts"):
        ci_host("gitlab-ci").render(spec)


def test_full_workspace_matrices_shards_caches_pages_and_dispatches() -> None:
    spec = CIWorkspaceSpec(
        prog="fm",
        runners=("ubuntu-latest", "macos-latest"),
        pull_request_runners=("ubuntu-latest",),
        shards={"ubuntu-latest": 2, "macos-latest": 1},
        pull_request_shards={"ubuntu-latest": 1},
        python_versions=("3.12", "3.13"),
        gate_pythons=("3.13",),
        uv_pin="0.13.0",
        checkout_inputs={"lfs": "true"},
        env_keys=("API_BASE",),
        environments={"automation": "bot-env", "pypi": "pypi-env"},
        selection_enabled=True,
        due_triggers=("scheduled",),
        triggers=(
            CITriggerSpec(
                name="pull-request",
                workflow="ci.yml",
                events=("pull_request", "workflow_dispatch"),
                trust="untrusted",
                note="PR and dispatch checks.",
                jobs=(
                    CIJobSpec(
                        name="check",
                        trigger="pull-request",
                        matrix="legs",
                        fetch="full",
                        publishes=(
                            ArtifactPublish(
                                name="run-legs",
                                paths=(".workshop/run-legs",),
                                always=True,
                                retention_days=1,
                            ),
                        ),
                    ),
                    CIJobSpec(
                        name="docs",
                        trigger="pull-request",
                        fetch="tags",
                        cache_dir=".workshop/.cache/docs",
                        installs=("graphviz",),
                        publishes=(
                            ArtifactPublish(
                                name="site",
                                paths=("site",),
                                condition="github.event_name == 'push'",
                            ),
                        ),
                        gitlab_joined_artifact_paths=("site",),
                    ),
                    CIJobSpec(
                        name="gate",
                        trigger="pull-request",
                        needs=("check", "docs"),
                        always=True,
                        fetch="full",
                        token="job",
                        writes=True,
                        dispatches=True,
                        collects=(
                            ArtifactCollect(
                                name="run-legs",
                                path=".workshop/run-legs",
                                tolerant=True,
                            ),
                            ArtifactCollect(
                                name="site",
                                path="site",
                                condition="github.event_name == 'push'",
                                tolerant=True,
                            ),
                        ),
                        host_steps=(
                            HostStepSpec(
                                uses="actions/upload-pages-artifact@7b1f4a764d45c48632c6b24a0339c27f5614fb0b",
                                if_condition="github.event_name == 'push'",
                                with_inputs=(("path", "site"),),
                            ),
                        ),
                        gitlab_joined_artifact_paths=("site",),
                    ),
                ),
            ),
            CITriggerSpec(
                name="merge",
                workflow="ci.yml",
                events=("push",),
                inherits="pull-request",
                jobs=(
                    CIJobSpec(
                        name="pages",
                        trigger="merge",
                        needs=("gate",),
                        access="write",
                        host_only=True,
                        always=True,
                        if_condition="needs.gate.result == 'success'",
                        event_filter="github.event_name == 'push'",
                        environment="github-pages",
                        environment_url="${{ steps.deployment.outputs.page_url }}",
                        concurrency=ConcurrencySpec(
                            group="pages", cancel_in_progress=False
                        ),
                        host_permissions=(
                            ("contents", "read"),
                            ("pages", "write"),
                            ("id-token", "write"),
                        ),
                        host_steps=(
                            HostStepSpec(
                                step_id="deployment",
                                uses="actions/deploy-pages@d6db90164ac5ed86f2b6aed7e0febac5b3c0c03e",
                                run="mv site public",
                            ),
                        ),
                        gitlab_stage="release",
                        gitlab_artifact_paths=("public",),
                    ),
                ),
            ),
            CITriggerSpec(
                name="scheduled",
                workflow="scheduled.yml",
                events=("schedule", "workflow_dispatch"),
                cron="17 4 * * *",
                inputs=(
                    WorkflowInputSpec(
                        name="only",
                        description="tasks subset",
                        required=False,
                        default="",
                    ),
                ),
                jobs=(
                    CIJobSpec(
                        name="scheduled",
                        trigger="scheduled",
                        matrix="pythons",
                        access="write",
                        token="repository",
                        writes=True,
                        pushes=True,
                        conan_cache=True,
                        environment="automation",
                    ),
                    CIJobSpec(
                        name="hosts",
                        trigger="scheduled",
                        matrix="declared",
                        runners=("ubuntu-latest",),
                        pythons=("3.13",),
                    ),
                ),
            ),
            CITriggerSpec(
                name="release",
                workflow="release.yml",
                events=("workflow_dispatch",),
                ref_input="ref",
                inputs=(
                    WorkflowInputSpec(name="ref", description="sha", required=True),
                    WorkflowInputSpec(name="workshop", description="pin"),
                ),
                jobs=(
                    CIJobSpec(
                        name="wheels",
                        trigger="release",
                        matrix="runners",
                        runners=("ubuntu-latest",),
                        publishes=(ArtifactPublish(name="wheels", paths=("dist/*",)),),
                        gitlab_stage="release",
                    ),
                    CIJobSpec(
                        name="publish",
                        trigger="release",
                        needs=("wheels",),
                        access="write",
                        token="repository",
                        writes=True,
                        pushes=True,
                        publishes_index=True,
                        environment="pypi",
                        isolated_command=(
                            "uv run --isolated --no-project --with livery-workshop"
                            " -- python3 -I -m livery.workshop._publish_entry"
                        ),
                        isolated_override_env="WORKSHOP_DRIVER",
                        isolated_override_command=(
                            "uv run --isolated --no-project"
                            ' --with "livery-workshop==${WORKSHOP_DRIVER}"'
                            " -- python3 -I -m livery.workshop._publish_entry"
                        ),
                        concurrency=ConcurrencySpec("release-wave", True),
                        host_steps=(
                            HostStepSpec(
                                step_id="post",
                                name="Post",
                                uses="actions/checkout@0000",
                                if_condition="always()",
                                with_inputs=(("fetch-depth", "1"),),
                                env=(("FOO", "bar"),),
                                run="echo done",
                            ),
                        ),
                        gitlab_stage="release",
                    ),
                ),
            ),
        ),
    )

    for host_kind in ("github-actions", "gitea-actions", "gitlab-ci"):
        rendered = ci_host(host_kind).render(spec)
        assert rendered
        for path, text in rendered.items():
            parsed = yaml.safe_load(text)
            assert isinstance(parsed, dict), (host_kind, path)

    # Exercise static legs job (selection_enabled=False) and unsharded matrix.
    static_spec = CIWorkspaceSpec(
        prog="fm",
        runners=("ubuntu-latest", "macos-latest"),
        pull_request_runners=("ubuntu-latest",),
        python_versions=("3.13",),
        gate_pythons=("3.13",),
        selection_enabled=False,
        triggers=(spec.triggers[0],),
    )
    gh_static = ci_host("github-actions").render(static_spec)
    assert "LEGS:" in gh_static[".github/workflows/ci.yml"]

    # Exercise non-narrowed sharded and unsharded matrices directly on check job.
    for shards_map in ({"ubuntu-latest": 2}, {"ubuntu-latest": 1}):
        same_spec = CIWorkspaceSpec(
            prog="fm",
            runners=("ubuntu-latest",),
            pull_request_runners=("ubuntu-latest",),
            shards=shards_map,
            pull_request_shards=shards_map,
            python_versions=("3.13",),
            gate_pythons=("3.13",),
            selection_enabled=False,
            triggers=(spec.triggers[0],),
        )
        rendered_same = ci_host("github-actions").render(same_spec)
        assert isinstance(
            yaml.safe_load(rendered_same[".github/workflows/ci.yml"]), dict
        )


@pytest.mark.parametrize(
    ("host_kind", "wf_path"),
    [
        ("github-actions", ".github/workflows/ci.yml"),
        ("gitea-actions", ".gitea/workflows/ci.yml"),
    ],
)
def test_actions_hosts_render_pull_request_types_with_and_without_labeled(
    host_kind: str, wf_path: str
) -> None:
    for types in (
        ("opened", "synchronize", "reopened"),
        ("opened", "synchronize", "reopened", "labeled"),
    ):
        spec = CIWorkspaceSpec(
            prog="fm",
            runners=("ubuntu-latest",),
            pull_request_runners=("ubuntu-latest",),
            python_versions=("3.13",),
            gate_pythons=("3.13",),
            triggers=(
                CITriggerSpec(
                    name="pull-request",
                    workflow="ci.yml",
                    events=("pull_request",),
                    trust="untrusted",
                    pull_request_types=types,
                    jobs=(CIJobSpec(name="check", trigger="pull-request"),),
                ),
            ),
        )
        doc = yaml.safe_load(ci_host(host_kind).render(spec)[wf_path])
        triggers = doc.get("on", doc.get(True))
        assert triggers["pull_request"] == {"types": list(types)}


def test_isolated_jobs_bootstrap_uv_on_gitea_and_gitlab() -> None:
    """Tier-1 isolated jobs bootstrap uv on Gitea and GitLab without setup.sh."""
    base = _sample_spec()
    check_job = CIJobSpec(name="check", trigger="merge", matrix="legs")
    govern_job = base.triggers[0].jobs[0]
    spec = CIWorkspaceSpec(
        prog="fm",
        runners=("ubuntu-latest",),
        pull_request_runners=("ubuntu-latest",),
        python_versions=("3.13",),
        gate_pythons=("3.13",),
        uv_pin="0.11.0",
        triggers=(
            CITriggerSpec(
                name="merge",
                workflow="ci.yml",
                events=("push",),
                trust="trusted",
                jobs=(check_job, govern_job),
            ),
        ),
    )
    gitea_files = ci_host("gitea-actions").render(spec)
    gitea_doc = yaml.safe_load(gitea_files[".gitea/workflows/ci.yml"])

    govern_steps = gitea_doc["jobs"]["govern"]["steps"]
    run_steps = [s for s in govern_steps if "run" in s]
    assert len(run_steps) == 1
    assert "astral.sh/uv/0.11.0/install.sh" in run_steps[0]["run"]
    assert 'export PATH="$_uv_dir:$PATH"' in run_steps[0]["run"]
    assert "uv run --isolated" in run_steps[0]["run"]
    assert "setup.sh" not in run_steps[0]["run"]

    # Non-isolated jobs on Gitea still bootstrap uv via setup.sh.
    check_steps = gitea_doc["jobs"]["check"]["steps"]
    assert not any("astral.sh/uv" in str(s.get("run", "")) for s in check_steps)

    # GitLab isolated jobs bootstrap uv inline before running `uv run --isolated`.
    gitlab_files = ci_host("gitlab-ci").render(spec)
    gitlab_doc = yaml.safe_load(gitlab_files[".gitlab-ci.yml"])
    govern_script = gitlab_doc["govern"]["script"]
    assert len(govern_script) >= 2
    assert "astral.sh/uv/0.11.0/install.sh" in govern_script[0]
    assert 'export PATH="$_uv_dir:$PATH"' in govern_script[0]
    assert "uv run --isolated" in govern_script[1]
    assert not any("setup.sh" in line for line in govern_script)

    # Unpinned uv_pin falls back to the unversioned installer URL on both hosts.
    unpinned = CIWorkspaceSpec(
        prog="fm",
        runners=("ubuntu-latest",),
        triggers=base.triggers,
    )
    gt_unpinned = yaml.safe_load(
        ci_host("gitea-actions").render(unpinned)[".gitea/workflows/ci.yml"]
    )
    assert (
        "https://astral.sh/uv/install.sh"
        in gt_unpinned["jobs"]["govern"]["steps"][1]["run"]
    )
    gl_unpinned = yaml.safe_load(
        ci_host("gitlab-ci").render(unpinned)[".gitlab-ci.yml"]
    )
    assert "https://astral.sh/uv/install.sh" in gl_unpinned["govern"]["script"][0]


def test_gitea_isolated_job_emits_bash_shell() -> None:
    """Self-hosted/Gitea isolated jobs specify ``shell: bash`` for Windows runners."""
    spec = _sample_spec()
    gitea_doc = yaml.safe_load(
        ci_host("gitea-actions").render(spec)[".gitea/workflows/ci.yml"]
    )
    run_steps = [s for s in gitea_doc["jobs"]["govern"]["steps"] if "run" in s]
    assert len(run_steps) == 1
    assert run_steps[0]["shell"] == "bash"


def test_actions_posix_helper_steps_emit_bash_shell() -> None:
    """POSIX helper steps (Fetch workshop-config, Verify ref) declare bash shell."""
    spec = CIWorkspaceSpec(
        prog="fm",
        runners=("windows-latest",),
        workshop_config_repo="acme/workshop-config",
        triggers=(
            CITriggerSpec(
                name="release",
                workflow="release.yml",
                events=("workflow_dispatch",),
                ref_input="ref",
                jobs=(CIJobSpec(name="release", trigger="release"),),
            ),
        ),
    )
    for host_kind, path in (
        ("github-actions", ".github/workflows/release.yml"),
        ("gitea-actions", ".gitea/workflows/release.yml"),
    ):
        doc = yaml.safe_load(ci_host(host_kind).render(spec)[path])
        by_name = {s.get("name"): s for s in doc["jobs"]["release"]["steps"]}
        assert by_name["Fetch workshop-config"]["shell"] == "bash"
        assert by_name["Verify ref is on default branch"]["shell"] == "bash"

    # GitHub Actions isolated publish step with POSIX override also emits shell: bash.
    pub_spec = CIWorkspaceSpec(
        prog="fm",
        runners=("windows-latest",),
        triggers=(
            CITriggerSpec(
                name="release",
                workflow="release.yml",
                events=("workflow_dispatch",),
                jobs=(
                    CIJobSpec(
                        name="publish",
                        trigger="release",
                        isolated_command=(
                            "uv run --isolated --no-project -- python -I -m demo"
                        ),
                        isolated_override_env="WORKSHOP_DRIVER",
                        isolated_override_command=(
                            "uv run --isolated --no-project"
                            ' --with "w==${WORKSHOP_DRIVER}"'
                            " -- python -I -m demo"
                        ),
                    ),
                ),
            ),
        ),
    )
    gh_pub = yaml.safe_load(
        ci_host("github-actions").render(pub_spec)[".github/workflows/release.yml"]
    )
    pub_by_name = {s.get("name"): s for s in gh_pub["jobs"]["publish"]["steps"]}
    assert pub_by_name["Publish"]["shell"] == "bash"
    assert (
        pub_by_name["Ensure bash on PATH (Windows)"]["if"] == "runner.os == 'Windows'"
    )


def test_actions_windows_bash_path_step() -> None:
    """Windows-capable jobs prepend Git Bash to GITHUB_PATH; Linux-only jobs omit it."""
    linux_only = CIWorkspaceSpec(
        prog="fm",
        runners=("ubuntu-latest",),
        triggers=(
            CITriggerSpec(
                name="ci",
                workflow="ci.yml",
                events=("push",),
                jobs=(CIJobSpec(name="check", trigger="ci", matrix="legs"),),
            ),
        ),
    )
    doc = yaml.safe_load(
        ci_host("gitea-actions").render(linux_only)[".gitea/workflows/ci.yml"]
    )
    names = [s.get("name") for s in doc["jobs"]["check"]["steps"]]
    assert "Ensure bash on PATH (Windows)" not in names

    # Matrix="runners" with a Windows runner and remapped label both emit the step.
    mapped = CIWorkspaceSpec(
        prog="fm",
        runners=("ubuntu-latest",),
        runner_labels={
            "win-gpu": ("self-hosted", "windows-x64"),
            "lin-gpu": ("self-hosted-linux",),
        },
        triggers=(
            CITriggerSpec(
                name="release",
                workflow="release.yml",
                events=("workflow_dispatch",),
                ref_input="ref",
                jobs=(
                    CIJobSpec(
                        name="wheels",
                        trigger="release",
                        matrix="runners",
                        runners=("lin-gpu", "win-gpu"),
                    ),
                ),
            ),
        ),
    )
    rel_doc = yaml.safe_load(
        ci_host("gitea-actions").render(mapped)[".gitea/workflows/release.yml"]
    )
    step_names = [s.get("name") for s in rel_doc["jobs"]["wheels"]["steps"]]
    assert step_names.index("Ensure bash on PATH (Windows)") < step_names.index(
        "Verify ref is on default branch"
    )
    assert step_names.index("Ensure bash on PATH (Windows)") < step_names.index(
        "Enter the workspace"
    )

    # Single-element runner_labels mapping to Windows also triggers the step.
    str_mapped = CIWorkspaceSpec(
        prog="fm",
        runners=("custom-win",),
        runner_labels={"custom-win": ("self-hosted-windows",)},
        triggers=(
            CITriggerSpec(
                name="ci",
                workflow="ci.yml",
                events=("push",),
                jobs=(CIJobSpec(name="check", trigger="ci"),),
            ),
        ),
    )
    str_doc = yaml.safe_load(
        ci_host("github-actions").render(str_mapped)[".github/workflows/ci.yml"]
    )
    assert any(
        s.get("name") == "Ensure bash on PATH (Windows)"
        for s in str_doc["jobs"]["check"]["steps"]
    )


def test_actions_checkout_filter_zensical_fallback_and_skip_native_env() -> None:
    spec = CIWorkspaceSpec(
        prog="fm",
        runners=("ubuntu-latest",),
        pull_request_runners=("ubuntu-latest",),
        python_versions=("3.13",),
        gate_pythons=("3.13",),
        triggers=(
            CITriggerSpec(
                name="pull-request",
                workflow="ci.yml",
                events=("pull_request",),
                trust="untrusted",
                jobs=(
                    CIJobSpec(
                        name="check",
                        trigger="pull-request",
                        matrix="legs",
                        fetch="full",
                    ),
                    CIJobSpec(
                        name="docs",
                        trigger="pull-request",
                        fetch="tags",
                        cache_dir=".workshop/.cache/zensical",
                    ),
                    CIJobSpec(
                        name="gate",
                        trigger="pull-request",
                        needs=("check", "docs"),
                        always=True,
                        fetch="full",
                    ),
                ),
            ),
        ),
    )

    gh = ci_host("github-actions")
    gh_doc = yaml.safe_load(gh.render(spec)[".github/workflows/ci.yml"])

    # Full-fetch checkouts emit filter: blob:none.
    for job_name in ("check", "gate"):
        co = next(
            s
            for s in gh_doc["jobs"][job_name]["steps"]
            if str(s.get("uses", "")).startswith("actions/checkout@")
        )
        assert co["with"]["fetch-depth"] == 0
        assert co["with"]["filter"] == "blob:none"

    # Docs cache uses read-only restore keyed on uv.lock (no github.sha).
    docs_steps = gh_doc["jobs"]["docs"]["steps"]
    zensical_cache = next(
        s
        for s in docs_steps
        if str(s.get("uses", "")).startswith("actions/cache/restore@")
        and s.get("with", {}).get("path") == ".workshop/.cache/zensical"
    )
    assert (
        zensical_cache["with"]["key"]
        == "docs-${{ runner.os }}-${{ runner.arch }}-${{ hashFiles('uv.lock') }}"
    )
    assert "github.sha" not in zensical_cache["with"]["key"]
    assert (
        zensical_cache["with"]["restore-keys"]
        == "docs-${{ runner.os }}-${{ runner.arch }}-"
    )

    # GitHub jobs keep setup-uv enable-cache: false, restore uv-cache read-only,
    # and never emit actions/cache/save on a pull_request-only workflow.
    uv_cache = next(
        s
        for s in docs_steps
        if str(s.get("uses", "")).startswith("actions/cache/restore@")
        and "uv-cache" in str(s.get("with", {}).get("path", ""))
    )
    assert (
        uv_cache["with"]["key"]
        == "uv-${{ runner.os }}-${{ runner.arch }}-3.13-${{ hashFiles('uv.lock') }}"
    )
    assert not any(
        str(s.get("uses", "")).startswith(("actions/cache@", "actions/cache/save@"))
        for s in docs_steps
    )
    setup_uv = next(
        s
        for s in docs_steps
        if str(s.get("uses", "")).startswith("astral-sh/setup-uv@")
    )
    assert setup_uv["with"]["enable-cache"] is False

    # docs and gate set WORKSHOP_SKIP_NATIVE_SYNC=1; check does not.
    for no_native in ("docs", "gate"):
        enter = next(
            s
            for s in gh_doc["jobs"][no_native]["steps"]
            if s.get("name") == "Enter the workspace"
        )
        assert enter["env"]["WORKSHOP_SKIP_NATIVE_SYNC"] == "1"
    check_enter = next(
        s
        for s in gh_doc["jobs"]["check"]["steps"]
        if s.get("name") == "Enter the workspace"
    )
    assert "WORKSHOP_SKIP_NATIVE_SYNC" not in check_enter.get("env", {})

    # Explicit checkout_inputs filter is respected without duplicating the YAML key.
    custom = CIWorkspaceSpec(
        prog="fm",
        runners=("ubuntu-latest",),
        pull_request_runners=("ubuntu-latest",),
        python_versions=("3.13",),
        gate_pythons=("3.13",),
        checkout_inputs={"filter": "tree:0"},
        triggers=spec.triggers,
    )
    custom_doc = yaml.safe_load(gh.render(custom)[".github/workflows/ci.yml"])
    custom_co = next(
        s
        for s in custom_doc["jobs"]["check"]["steps"]
        if str(s.get("uses", "")).startswith("actions/checkout@")
    )
    assert custom_co["with"]["filter"] == "tree:0"

    # Full-fetch checkouts with lfs: true omit filter: blob:none (git lfs fetch
    # cannot scan pointer blobs omitted by a blobless partial clone).
    lfs_spec = CIWorkspaceSpec(
        prog="fm",
        runners=("ubuntu-latest",),
        pull_request_runners=("ubuntu-latest",),
        python_versions=("3.13",),
        gate_pythons=("3.13",),
        checkout_inputs={"lfs": "true"},
        triggers=spec.triggers,
    )
    for host_kind, wf_path in (
        ("github-actions", ".github/workflows/ci.yml"),
        ("gitea-actions", ".gitea/workflows/ci.yml"),
    ):
        lfs_doc = yaml.safe_load(ci_host(host_kind).render(lfs_spec)[wf_path])
        lfs_co = next(
            s
            for s in lfs_doc["jobs"]["check"]["steps"]
            if str(s.get("uses", "")).startswith("actions/checkout@")
        )
        assert lfs_co["with"]["lfs"] is True
        assert lfs_co["with"]["fetch-depth"] == 0
        assert "filter" not in lfs_co["with"]

    # Gitea Actions gets filter: blob:none on full fetch and emits no actions/cache.
    gt_text = ci_host("gitea-actions").render(spec)[".gitea/workflows/ci.yml"]
    assert "actions/cache@" not in gt_text
    gt_doc = yaml.safe_load(gt_text)
    gt_co = next(
        s
        for s in gt_doc["jobs"]["check"]["steps"]
        if str(s.get("uses", "")).startswith("actions/checkout@")
    )
    assert gt_co["with"]["filter"] == "blob:none"


def test_conan_cache_step_uses_spec_recipe_globs() -> None:
    assert CIWorkspaceSpec.default_conan_recipe_globs(("packages",)) == (
        "packages/*/conanfile.py",
        "packages/*/*/conanfile.py",
    )
    assert CIWorkspaceSpec.default_conan_recipe_globs(("packages",), deep=True) == (
        "packages/**/conanfile.py",
    )
    assert CIWorkspaceSpec.default_conan_recipe_globs(("apps", "libs")) == (
        "apps/**/conanfile.py",
        "libs/**/conanfile.py",
    )

    spec = CIWorkspaceSpec(
        prog="fm",
        conan_recipe_globs=("apps/**/conanfile.py", "libs/**/conanfile.py"),
        triggers=(
            CITriggerSpec(
                name="scheduled",
                workflow="scheduled.yml",
                events=("schedule",),
                cron="17 4 * * *",
                jobs=(CIJobSpec(name="suite", trigger="scheduled", conan_cache=True),),
            ),
        ),
    )
    rendered = ci_host("github-actions").render(spec)[".github/workflows/scheduled.yml"]
    assert "hashFiles('apps/**/conanfile.py', 'libs/**/conanfile.py')" in rendered
    parsed = yaml.safe_load(rendered)
    assert isinstance(parsed, dict)


def test_gitlab_image_uses_trixie_and_gate_python() -> None:
    trigger = CITriggerSpec(
        name="pull-request",
        workflow="ci.yml",
        events=("pull_request",),
        jobs=(CIJobSpec(name="check", trigger="pull-request"),),
    )
    pinned = CIWorkspaceSpec(
        prog="fm",
        uv_pin="0.13.12",
        python_versions=("3.11", "3.14"),
        gate_pythons=("3.14",),
        triggers=(trigger,),
    )
    rendered = ci_host("gitlab-ci").render(pinned)[".gitlab-ci.yml"]
    assert "image: ghcr.io/astral-sh/uv:0.13.12-python3.14-trixie" in rendered
    assert "bookworm" not in rendered

    fallback = CIWorkspaceSpec(
        prog="fm",
        python_versions=("3.13",),
        gate_pythons=(),
        triggers=(trigger,),
    )
    rendered_fallback = ci_host("gitlab-ci").render(fallback)[".gitlab-ci.yml"]
    assert "image: ghcr.io/astral-sh/uv:python3.13-trixie" in rendered_fallback


def test_run_only_host_step_and_parenthesised_if_precedence() -> None:
    """Run-only HostStepSpec keeps its own if/env, and joined || if clauses wrap."""
    spec = CIWorkspaceSpec(
        prog="fm",
        default_branch="trunk",
        due_triggers=("deploy",),
        triggers=(
            CITriggerSpec(
                name="deploy",
                workflow="deploy.yml",
                events=("schedule", "workflow_dispatch"),
                cron="0 4 * * *",
                ref_input="ref",
                inputs=(
                    WorkflowInputSpec("ref", "commit", required=True),
                    WorkflowInputSpec("workshop", "driver", required=False),
                ),
                jobs=(
                    CIJobSpec(
                        name="ship",
                        trigger="deploy",
                        if_condition=(
                            "github.event_name == 'schedule'"
                            " || github.event_name == 'workflow_dispatch'"
                        ),
                        host_steps=(
                            HostStepSpec(
                                run="echo ok",
                                if_condition="success()",
                                env=(("FLAG", "enabled"),),
                            ),
                        ),
                    ),
                    CIJobSpec(
                        name="iso",
                        trigger="deploy",
                        isolated_command=(
                            "uv run --isolated --no-project -- python -I -m demo"
                        ),
                    ),
                ),
            ),
        ),
    )
    rendered = ci_host("github-actions").render(spec)[".github/workflows/deploy.yml"]
    doc = yaml.safe_load(rendered)
    # Joined job if: wraps the top-level || clause so && does not steal precedence.
    assert doc["jobs"]["ship"]["if"] == (
        "(github.event_name == 'schedule' || github.event_name == 'workflow_dispatch')"
        " && needs.due.outputs.ship == 'true'"
    )
    # Every job declares explicit permissions, including due and read-only jobs.
    assert doc["jobs"]["due"]["permissions"] == {"contents": "read"}
    assert doc["jobs"]["ship"]["permissions"] == {"contents": "read"}
    assert doc["jobs"]["iso"]["permissions"] == {"contents": "read"}
    # Run-only host step stays a separate list item with its own if and env.
    last_step = doc["jobs"]["ship"]["steps"][-1]
    assert last_step == {
        "if": "success()",
        "env": {"FLAG": "enabled"},
        "run": "echo ok",
    }
    # Verify ref checks spec.default_branch, never GITHUB_REF_NAME.
    by_name = {s.get("name"): s for s in doc["jobs"]["ship"]["steps"]}
    assert (
        'git fetch --no-tags origin "trunk"'
        in by_name["Verify ref is on default branch"]["run"]
    )
    assert "GITHUB_REF_NAME" not in by_name["Verify ref is on default branch"]["run"]
    # Pin the driver passes inputs.workshop through env:, never inside run:.
    driver_step = by_name["Pin the driver"]
    assert driver_step["env"] == {"WORKSHOP_DRIVER": "${{ inputs.workshop }}"}
    assert driver_step["shell"] == "bash"
    assert "${{ inputs." not in driver_step["run"]
    # Isolated non-push job without ref_input sets persist-credentials: false.
    iso_only = CIWorkspaceSpec(
        prog="fm",
        triggers=(
            CITriggerSpec(
                name="govern",
                workflow="govern.yml",
                events=("push",),
                jobs=(
                    CIJobSpec(
                        name="govern",
                        trigger="govern",
                        isolated_command=(
                            "uv run --isolated --no-project -- python -I -m demo"
                        ),
                    ),
                ),
            ),
        ),
    )
    iso_doc = yaml.safe_load(
        ci_host("github-actions").render(iso_only)[".github/workflows/govern.yml"]
    )
    co = iso_doc["jobs"]["govern"]["steps"][0]
    assert co["with"]["persist-credentials"] is False


def test_always_fanin_guards_direct_needs_on_actions_not_gitlab() -> None:
    """Jobs needing `always=True` fan-in guard needs on Actions, not GitLab."""
    main_push = "github.event_name == 'push' && github.ref == 'refs/heads/main'"
    spec = CIWorkspaceSpec(
        prog="fm",
        shards={"ubuntu-latest": 2},
        affected_legs=True,
        selection_enabled=False,
        main_check="never",
        triggers=(
            CITriggerSpec(
                name="pull-request",
                workflow="ci.yml",
                events=("pull_request",),
                trust="untrusted",
                jobs=(
                    CIJobSpec(name="check", trigger="pull-request", matrix="legs"),
                    CIJobSpec(
                        name="gate",
                        trigger="pull-request",
                        needs=("check",),
                        always=True,
                        writes=True,
                    ),
                ),
            ),
            CITriggerSpec(
                name="merge",
                workflow="ci.yml",
                events=("push",),
                inherits="pull-request",
                jobs=(
                    CIJobSpec(
                        name="release-dispatch",
                        trigger="merge",
                        needs=("gate",),
                        dispatches=True,
                        event_filter=main_push,
                    ),
                    CIJobSpec(
                        name="build-site",
                        trigger="merge",
                        event_filter=main_push,
                    ),
                    CIJobSpec(
                        name="deploy-site",
                        trigger="merge",
                        needs=("gate", "build-site"),
                        event_filter=main_push,
                    ),
                    CIJobSpec(
                        name="legacy-guard",
                        trigger="merge",
                        needs=("gate",),
                        always=True,
                        if_condition="needs.gate.result == 'success'",
                        event_filter=main_push,
                    ),
                ),
            ),
        ),
    )

    gh_doc = yaml.safe_load(
        ci_host("github-actions").render(spec)[".github/workflows/ci.yml"]
    )
    # 2A: `affected_legs=True` renders dynamic `legs` (`fm ci.legs`) even when
    # `selection_enabled=False` and `shards={}`.
    assert "legs" in gh_doc["jobs"]
    assert "ci.legs" in str(gh_doc["jobs"]["legs"]["steps"])

    # 1A: Actions guards direct `needs` with `always() && needs.<n>.result == 'success'`
    # so skipped `legs`/`check` behind `gate` (`if: always()`) never transitively skip
    # `release-dispatch` or `deploy-site` (#2274). With `affected_legs=True` on a
    # push-inheriting workflow, merge jobs also depend on `legs` and check `skip_merge`.
    assert gh_doc["jobs"]["release-dispatch"]["if"] == (
        "always() && needs.legs.result == 'success' && needs.gate.result == 'success'"
        f" && {main_push}"
        " && !contains(needs.legs.outputs.skip_merge, ',release-dispatch,')"
    )
    assert gh_doc["jobs"]["deploy-site"]["if"] == (
        "always() && needs.legs.result == 'success' && needs.gate.result == 'success'"
        f" && needs.build-site.result == 'success' && {main_push}"
        " && !contains(needs.legs.outputs.skip_merge, ',deploy-site,')"
    )

    gt_doc = yaml.safe_load(
        ci_host("gitea-actions").render(spec)[".gitea/workflows/ci.yml"]
    )
    assert gt_doc["jobs"]["release-dispatch"]["if"] == (
        f"always() && needs.gate.result == 'success' && {main_push}"
    )
    assert gt_doc["jobs"]["deploy-site"]["if"] == (
        "always() && needs.gate.result == 'success'"
        f" && needs.build-site.result == 'success' && {main_push}"
    )

    # GitLab CI must keep `on_success` (no `when: always`) on `release-dispatch`,
    # `deploy-site`, AND `legacy-guard` so none of them run when `gate` fails!
    gl_doc = yaml.safe_load(ci_host("gitlab-ci").render(spec)[".gitlab-ci.yml"])
    assert any(rule.get("when") == "always" for rule in gl_doc["gate"]["rules"])
    for job_name in ("release-dispatch", "deploy-site", "legacy-guard"):
        rules = gl_doc[job_name]["rules"]
        assert not any(rule.get("when") == "always" for rule in rules), (
            job_name,
            rules,
        )

    # Contrast for 2A: `affected_legs=False` + `selection_enabled=False` -> no `legs`.
    small_spec = CIWorkspaceSpec(
        prog="fm",
        affected_legs=False,
        selection_enabled=False,
        triggers=spec.triggers,
    )
    small_gh = yaml.safe_load(
        ci_host("github-actions").render(small_spec)[".github/workflows/ci.yml"]
    )
    assert "legs" not in small_gh["jobs"]


def test_gitlab_omits_self_referential_token_variables_but_keeps_aliases() -> None:
    """GitLab job-level FOO: $FOO shadows group/project secrets; emit aliases only."""
    spec = CIWorkspaceSpec(
        prog="fm",
        triggers=(
            CITriggerSpec(
                name="merge",
                workflow="ci.yml",
                events=("push",),
                jobs=(
                    CIJobSpec(
                        name="govern",
                        trigger="merge",
                        fetch="2",
                        token="admin",
                    ),
                    CIJobSpec(
                        name="govern-aliased",
                        trigger="merge",
                        fetch="2",
                        token="admin",
                        token_var="FORGE_ADMIN_TOKEN",
                        token_secret="CUSTOM_ADMIN_SECRET",
                    ),
                    CIJobSpec(
                        name="bot-same",
                        trigger="merge",
                        token="repository",
                        token_var="MY_BOT_TOKEN",
                        token_secret="MY_BOT_TOKEN",
                    ),
                    CIJobSpec(
                        name="bot-aliased",
                        trigger="merge",
                        token="repository",
                        token_var="FORGE_TOKEN",
                        token_secret="CUSTOM_BOT_TOKEN",
                    ),
                ),
            ),
        ),
    )
    gl_doc = yaml.safe_load(ci_host("gitlab-ci").render(spec)[".gitlab-ci.yml"])
    assert gl_doc["govern"]["variables"] == {"GIT_DEPTH": "2"}
    assert gl_doc["govern-aliased"]["variables"] == {
        "GIT_DEPTH": "2",
        "FORGE_ADMIN_TOKEN": "$CUSTOM_ADMIN_SECRET",
    }
    assert "variables" not in gl_doc["bot-same"]
    assert gl_doc["bot-aliased"]["variables"] == {"FORGE_TOKEN": "$CUSTOM_BOT_TOKEN"}


def test_github_actions_tool_store_cache_key_is_versioned() -> None:
    """Tool store cache key and restore-keys include the store layout version."""
    spec = CIWorkspaceSpec(
        prog="fm",
        affected_legs=True,
        tool_store_cache_version="v9",
        triggers=(
            CITriggerSpec(
                name="pull-request",
                workflow="ci.yml",
                events=("pull_request",),
                trust="untrusted",
                jobs=(CIJobSpec(name="check", trigger="pull-request", matrix="legs"),),
            ),
            CITriggerSpec(
                name="scheduled",
                workflow="scheduled.yml",
                events=("schedule",),
                cron="0 6 * * 1",
                jobs=(CIJobSpec(name="audit", trigger="scheduled"),),
            ),
        ),
    )
    rendered = ci_host("github-actions").render(spec)
    for workflow in (".github/workflows/ci.yml", ".github/workflows/scheduled.yml"):
        text = rendered[workflow]
        assert (
            "key: tools-v9-${{ runner.os }}-${{ runner.arch }}-"
            "${{ hashFiles('toolroom.lock') }}" in text
        )
        assert "restore-keys: tools-v9-${{ runner.os }}-${{ runner.arch }}-" in text
        assert "key: tools-${{ runner.os }}" not in text
        assert "restore-keys: tools-${{ runner.os }}" not in text


def test_actions_p5_caching_warm_cache_pr_concurrency_and_tool_subsets() -> None:
    """Verify read-only PR restores, warm-cache, PR concurrency, and tool scoping."""
    spec = CIWorkspaceSpec(
        prog="fm",
        runners=("ubuntu-latest", "macos-latest", "windows-latest"),
        pull_request_runners=("ubuntu-latest", "macos-latest", "windows-latest"),
        python_versions=("3.11", "3.14"),
        gate_pythons=("3.14",),
        shards={"ubuntu-latest": 2, "macos-latest": 2, "windows-latest": 2},
        affected_legs=True,
        queue_batch_branches=True,
        triggers=(
            CITriggerSpec(
                name="pull-request",
                workflow="ci.yml",
                events=("pull_request", "workflow_dispatch"),
                trust="untrusted",
                jobs=(
                    CIJobSpec(
                        name="check",
                        trigger="pull-request",
                        matrix="legs",
                        fetch="full",
                    ),
                    CIJobSpec(
                        name="docs",
                        trigger="pull-request",
                        fetch="tags",
                        cache_dir=".workshop/.cache/zensical",
                        tool_cache="subset",
                        tool_subset=("zensical",),
                        tool_subset_hash="0123456789abcdef",
                    ),
                    CIJobSpec(
                        name="gate",
                        trigger="pull-request",
                        needs=("check", "docs"),
                        always=True,
                        fetch="full",
                        tool_cache="none",
                    ),
                ),
            ),
            CITriggerSpec(
                name="merge",
                workflow="ci.yml",
                events=("push",),
                inherits="pull-request",
                jobs=(
                    CIJobSpec(
                        name="release-dispatch",
                        trigger="merge",
                        needs=("gate",),
                        dispatches=True,
                        tool_cache="none",
                    ),
                    CIJobSpec(
                        name="build-website",
                        trigger="merge",
                        tool_cache="subset",
                        tool_subset=("node",),
                        tool_subset_hash="fedcba9876543210",
                        skip_native_sync=True,
                    ),
                ),
            ),
        ),
    )
    ci_text = ci_host("github-actions").render(spec)[".github/workflows/ci.yml"]
    doc = yaml.safe_load(ci_text)

    # PR concurrency cancels stale PR runs without cancelling main or queue pushes.
    assert doc["concurrency"] == {
        "group": (
            "${{ github.workflow }}-"
            "${{ github.event.pull_request.number || github.run_id }}"
        ),
        "cancel-in-progress": True,
    }
    assert "uses: actions/cache@" not in ci_text
    assert "${{ runner.temp }}/footman/toolroom/tools" not in ci_text

    # Zero-tool control-plane jobs omit toolroom cache and set WORKSHOP_SKIP_TOOLS=1.
    for cp in ("legs", "gate", "release-dispatch"):
        cp_steps = doc["jobs"][cp]["steps"]
        assert not any(
            "footman/toolroom" in str(s.get("with", {}).get("path", ""))
            for s in cp_steps
        )
        assert not any(
            str(s.get("uses", "")).startswith("actions/cache/save@") for s in cp_steps
        )
        enter = next(s for s in cp_steps if s.get("name") == "Enter the workspace")
        assert enter["env"]["WORKSHOP_SKIP_TOOLS"] == "1"
        assert enter["env"]["UV_PYTHON"] == "3.14"

    # check restores uv-cache and 6-subdir toolroom read-only, never saving.
    check_steps = doc["jobs"]["check"]["steps"]
    assert not any(
        str(s.get("uses", "")).startswith("actions/cache/save@") for s in check_steps
    )
    tool_restore = next(
        s
        for s in check_steps
        if str(s.get("uses", "")).startswith("actions/cache/restore@")
        and "footman/toolroom" in str(s.get("with", {}).get("path", ""))
    )
    assert tool_restore["with"]["path"].strip().splitlines() == [
        "${{ runner.temp }}/footman/toolroom/store",
        "${{ runner.temp }}/footman/toolroom/uv",
        "${{ runner.temp }}/footman/toolroom/npm",
        "${{ runner.temp }}/footman/toolroom/dotnet",
        "${{ runner.temp }}/footman/toolroom/graphs",
        "${{ runner.temp }}/footman/toolroom/indexes",
    ]

    # docs and build-website use subset keys, WORKSHOP_SYNC_TOOLS, and main-only saves.
    docs_steps = doc["jobs"]["docs"]["steps"]
    docs_enter = next(s for s in docs_steps if s.get("name") == "Enter the workspace")
    assert docs_enter["env"]["WORKSHOP_SYNC_TOOLS"] == "zensical"
    docs_saves = [
        s
        for s in docs_steps
        if str(s.get("uses", "")).startswith("actions/cache/save@")
    ]
    assert len(docs_saves) == 2
    for save in docs_saves:
        assert save["if"].startswith(
            "github.event_name == 'push' && github.ref == 'refs/heads/main'"
        )
        assert "github.sha" not in save["with"]["key"]

    web_steps = doc["jobs"]["build-website"]["steps"]
    web_enter = next(s for s in web_steps if s.get("name") == "Enter the workspace")
    assert web_enter["env"]["WORKSHOP_SYNC_TOOLS"] == "node"
    assert web_enter["env"]["WORKSHOP_SKIP_NATIVE_SYNC"] == "1"
    web_tool_restore = next(
        s
        for s in web_steps
        if str(s.get("uses", "")).startswith("actions/cache/restore@")
        and "footman/toolroom" in str(s.get("with", {}).get("path", ""))
    )
    assert (
        web_tool_restore["with"]["key"]
        == "tools-v2-sub-node-${{ runner.os }}-${{ runner.arch }}-fedcba9876543210"
    )

    # warm-cache runs on push to main across all [ci] runners with lookup-only checks,
    # gated by `skip_merge` when `affected_legs=True`.
    warm = doc["jobs"]["warm-cache"]
    assert warm["needs"] == ["legs"]
    assert warm["if"] == (
        "github.event_name == 'push' && github.ref == 'refs/heads/main'"
        " && !contains(needs.legs.outputs.skip_merge, ',warm-cache,')"
    )
    assert warm["strategy"]["matrix"]["os"] == [
        "ubuntu-latest",
        "macos-latest",
        "windows-latest",
    ]
    assert warm["strategy"]["matrix"]["python"] == ["3.14"]
    checks = [s for s in warm["steps"] if s.get("with", {}).get("lookup-only") is True]
    assert {s["id"] for s in checks} == {"tool-cache-check", "uv-cache-check"}
    prepare = next(
        s for s in warm["steps"] if s.get("name") == "Prepare caches for save"
    )
    assert prepare["run"] == "fm ci.cache.prepare"
    warm_saves = [
        s
        for s in warm["steps"]
        if str(s.get("uses", "")).startswith("actions/cache/save@")
    ]
    assert len(warm_saves) == 2


def test_narrows_merge_rendering_and_non_affected_legs_unchanged() -> None:
    """Post-merge narrowing wires legs, skip_docs, and skip_merge on affected_legs."""
    from livery.forge import ArtifactCollect, HostStepSpec

    main_push = "github.event_name == 'push' && github.ref == 'refs/heads/main'"
    triggers = (
        CITriggerSpec(
            name="pull-request",
            workflow="ci.yml",
            events=("pull_request",),
            trust="untrusted",
            jobs=(
                CIJobSpec(name="check", trigger="pull-request", matrix="legs"),
                CIJobSpec(name="docs", trigger="pull-request"),
                CIJobSpec(
                    name="gate",
                    trigger="pull-request",
                    needs=("check", "docs"),
                    always=True,
                    writes=True,
                    collects=(
                        ArtifactCollect(
                            name="site",
                            path="site",
                            condition=main_push,
                            publisher="docs",
                        ),
                    ),
                    host_steps=(
                        HostStepSpec(
                            name="Upload site for GitHub Pages",
                            uses="actions/upload-pages-artifact@v3",
                            with_inputs=(("path", "site"),),
                            if_condition=main_push,
                            gated_by="docs",
                        ),
                    ),
                ),
            ),
        ),
        CITriggerSpec(
            name="merge",
            workflow="ci.yml",
            events=("push",),
            inherits="pull-request",
            jobs=(
                CIJobSpec(
                    name="pages",
                    trigger="merge",
                    needs=("gate",),
                    host_only=True,
                    event_filter=main_push,
                ),
                CIJobSpec(
                    name="govern",
                    trigger="merge",
                    event_filter=main_push,
                ),
                CIJobSpec(
                    name="build-web",
                    trigger="merge",
                    event_filter=main_push,
                ),
                CIJobSpec(
                    name="deploy-web",
                    trigger="merge",
                    needs=("gate", "build-web"),
                    event_filter=main_push,
                ),
            ),
        ),
    )

    # 1. affected_legs=True + main_check="never": legs runs on main push and narrows.
    spec = CIWorkspaceSpec(
        prog="fm",
        shards={"ubuntu-latest": 2},
        affected_legs=True,
        main_check="never",
        triggers=triggers,
    )
    doc = yaml.safe_load(
        ci_host("github-actions").render(spec)[".github/workflows/ci.yml"]
    )

    legs_job = doc["jobs"]["legs"]
    assert "if" not in legs_job
    assert legs_job["outputs"]["skip_merge"] == "${{ steps.legs.outputs.skip_merge }}"

    assert doc["jobs"]["docs"]["if"] == "needs.legs.outputs.skip_docs != 'true'"
    assert doc["jobs"]["docs"]["needs"] == ["legs"]

    gate_steps = doc["jobs"]["gate"]["steps"]
    dl_site = next(s for s in gate_steps if s.get("with", {}).get("pattern") == "site*")
    assert "needs.legs.outputs.skip_docs != 'true'" in dl_site["if"]
    upload_pages = next(
        s for s in gate_steps if s.get("name") == "Upload site for GitHub Pages"
    )
    assert "needs.legs.outputs.skip_docs != 'true'" in upload_pages["if"]

    for job_name in ("pages", "govern", "build-web", "deploy-web", "warm-cache"):
        job = doc["jobs"][job_name]
        assert "legs" in job["needs"], job_name
        assert f"!contains(needs.legs.outputs.skip_merge, ',{job_name},')" in job["if"]

    # 2. affected_legs=False + selection_enabled=True: legacy main-push skip on legs.
    legacy = CIWorkspaceSpec(
        prog="fm",
        shards={"ubuntu-latest": 2},
        affected_legs=False,
        selection_enabled=True,
        main_check="never",
        triggers=triggers,
    )
    legacy_doc = yaml.safe_load(
        ci_host("github-actions").render(legacy)[".github/workflows/ci.yml"]
    )
    assert (
        legacy_doc["jobs"]["legs"]["if"]
        == "(github.event_name != 'push' || github.ref != 'refs/heads/main')"
    )
    assert "skip_merge" not in legacy_doc["jobs"]["legs"]["outputs"]
    assert legacy_doc["jobs"]["docs"]["if"] == (
        "always() && !cancelled() && ("
        "(github.event_name == 'push' && github.ref == 'refs/heads/main')"
        " || (needs.legs.result == 'success'"
        " && needs.legs.outputs.skip_docs != 'true'))"
    )
    legacy_gate = legacy_doc["jobs"]["gate"]["steps"]
    legacy_dl = next(
        s for s in legacy_gate if s.get("with", {}).get("pattern") == "site*"
    )
    assert "skip_docs" not in legacy_dl["if"]
    legacy_upload = next(
        s for s in legacy_gate if s.get("name") == "Upload site for GitHub Pages"
    )
    assert "skip_docs" not in legacy_upload["if"]
    assert "needs" not in legacy_doc["jobs"]["warm-cache"]
    assert "skip_merge" not in legacy_doc["jobs"]["warm-cache"]["if"]
    assert "skip_merge" not in legacy_doc["jobs"]["govern"]["if"]
