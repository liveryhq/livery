"""Tests for GitlabCI (GitLab 18.2 Free/CE) backend."""

from __future__ import annotations

import pytest

from livery.ci import (
    Always,
    And,
    ArtifactUploadSpec,
    CacheSpec,
    CheckoutSpec,
    ChildTriggerSpec,
    CIError,
    Coalesce,
    ConcurrencySpec,
    Contains,
    CredentialSpec,
    DefaultToken,
    DispatchTrigger,
    Eq,
    EventRef,
    ExpressionError,
    FormatExpr,
    GitlabCI,
    HashFiles,
    IfElse,
    In,
    InputRef,
    JobSpec,
    LiteralVal,
    MatrixRef,
    MatrixSpec,
    Ne,
    NeedResultRef,
    Not,
    OidcAudience,
    Or,
    OutputRef,
    PagesDeploySpec,
    PipelineSpec,
    PullRequestTrigger,
    PushTrigger,
    RunnerRef,
    ScheduleTrigger,
    SecretRef,
    StepOutputRef,
    StepSpec,
    TriggerSpec,
    Unsupported,
    VarRef,
    WorkflowInputSpec,
    WorkflowRunFilter,
    WorkflowSpec,
    ZeroCheckoutRefCheckSpec,
)
from livery.ci._gitlab import _extract_cache_files_and_prefix


def test_gitlab_refusals() -> None:
    gl = GitlabCI()
    gl.require("oidc")
    assert gl.supports("child_pipelines")
    assert gl.supports("typed_inputs")
    assert gl.supports("auto_cancel")
    assert not gl.supports("workflow_run")
    assert not gl.supports("matrix_dynamic")

    # Standalone workflow_run raises Unsupported.
    wf_run_only = WorkflowSpec(
        name="queue",
        triggers=TriggerSpec(workflow_run=WorkflowRunFilter(workflows=("ci",))),
        jobs=(JobSpec(name="tick", steps=(StepSpec(run="echo tick"),)),),
    )
    with pytest.raises(Unsupported, match="workflow_run"):
        gl.render(PipelineSpec(workflows=(wf_run_only,)))

    # Dynamic matrix raises Unsupported on GitLab (use child_trigger instead).
    dyn = WorkflowSpec(
        name="dyn",
        triggers=TriggerSpec(push=PushTrigger()),
        jobs=(
            JobSpec(name="plan", steps=(StepSpec(run="echo p"),)),
            JobSpec(
                name="test",
                needs=("plan",),
                matrix=MatrixSpec(dynamic=OutputRef("plan", "m")),
                steps=(StepSpec(run="echo t"),),
            ),
        ),
    )
    with pytest.raises(Unsupported, match="matrix_dynamic"):
        gl.render(PipelineSpec(workflows=(dyn,)))

    # Conflicting input types across workflows raise CIError.
    wf1 = WorkflowSpec(
        name="w1",
        triggers=TriggerSpec(
            workflow_dispatch=DispatchTrigger(
                inputs=(WorkflowInputSpec(name="x", input_type="string"),)
            )
        ),
        jobs=(JobSpec(name="j1", steps=(StepSpec(run="echo 1"),)),),
    )
    wf2 = WorkflowSpec(
        name="w2",
        triggers=TriggerSpec(
            workflow_dispatch=DispatchTrigger(
                inputs=(WorkflowInputSpec(name="x", input_type="boolean"),)
            )
        ),
        jobs=(JobSpec(name="j2", steps=(StepSpec(run="echo 2"),)),),
    )
    with pytest.raises(CIError, match="conflicting types"):
        gl.render(PipelineSpec(workflows=(wf1, wf2)))


def test_gitlab_spec_inputs_auto_cancel_changes_pages_cache_trigger_and_quirks() -> (
    None
):
    many_paths = tuple(f"packages/g{i // 10}/p{i:02d}/**" for i in range(65))
    ci_wf = WorkflowSpec(
        name="ci",
        env=(
            ("SAME_WF", SecretRef("SAME_WF")),
            ("WF_VAR", VarRef("SOURCE_WF")),
        ),
        triggers=TriggerSpec(
            pull_request=PullRequestTrigger(label_filter="ci:every-runner"),
            push=PushTrigger(branches=("main", "queue/**", "rel/*"), paths=many_paths),
            schedule=ScheduleTrigger(crons=("0 3 * * *",)),
            workflow_run=WorkflowRunFilter(workflows=("other",)),
            workflow_dispatch=DispatchTrigger(
                inputs=(
                    WorkflowInputSpec(
                        name="ref",
                        description="Target ref",
                        default="main",
                        regex="^[A-Za-z0-9._/-]+$",
                    ),
                    WorkflowInputSpec(
                        name="dry_run",
                        description="Dry run flag",
                        default="true",
                        input_type="boolean",
                    ),
                    WorkflowInputSpec(
                        name="required_param",
                        required=True,
                    ),
                )
            ),
        ),
        jobs=(
            JobSpec(
                name="plan",
                note="Plan child pipeline.",
                image="python:3.12",
                tags=("docker", "linux"),
                timeout_minutes=10,
                steps=(
                    CheckoutSpec(
                        fetch_depth=0,
                        lfs=True,
                        fetch_tags=True,
                        ref=InputRef("ref"),
                    ),
                    ZeroCheckoutRefCheckSpec(
                        primary_ref="refs/heads/main",
                        compare_ref="refs/meta/audit",
                        token=DefaultToken(),
                    ),
                    ZeroCheckoutRefCheckSpec(primary_ref="refs/heads/main"),
                    StepSpec(
                        run="echo plan",
                        working_directory="sub",
                        continue_on_error=True,
                        env=(
                            ("BOUND_REF", InputRef("ref")),
                            ("SAME_STEP", SecretRef("SAME_STEP")),
                            ("SHA_VAL", EventRef("sha")),
                        ),
                    ),
                    ArtifactUploadSpec(
                        name="child",
                        paths=("child.yml",),
                        retention_days=1,
                        always=True,
                    ),
                ),
            ),
            JobSpec(
                name="fanout",
                needs=("plan",),
                child_trigger=ChildTriggerSpec(
                    artifact_job="plan",
                    artifact_path="child.yml",
                    strategy="mirror",
                    parent_vars=(
                        ("WORKSHOP_PARENT_PIPELINE_ID", EventRef("run_id")),
                        ("WORKSHOP_PARENT_PIPELINE_SOURCE", EventRef("name")),
                    ),
                ),
            ),
            JobSpec(
                name="shared",
                needs=("plan",),
                access="write",
                concurrency=ConcurrencySpec(
                    group="deploy-lock", cancel_in_progress=False
                ),
                oidc=(OidcAudience(audience="pypi", reads_as="PYPI_ID_TOKEN"),),
                credentials=(
                    CredentialSpec(
                        name="same",
                        access="write",
                        reads_as="FORGE_ADMIN_TOKEN",
                        secret="FORGE_ADMIN_TOKEN",
                    ),
                    CredentialSpec(
                        name="alias",
                        access="write",
                        reads_as="PUBLISH_TOKEN",
                        secret="UPSTREAM_TOKEN",
                    ),
                ),
                env=(
                    ("WF_VAR", "job-override"),
                    ("SELF_VAR", VarRef("SELF_VAR")),
                    ("INT_V", 5),
                    ("BOOL_V", True),
                    ("FALSE_V", False),
                    ("LIT_V", LiteralVal("lit")),
                    ("OUT_V", OutputRef("plan", "x")),
                    ("SOUT_V", StepOutputRef("s", "y")),
                    ("NRES_V", NeedResultRef("plan")),
                    ("COAL_V", Coalesce((EventRef("pr_number"), EventRef("run_id")))),
                    ("IF_V", IfElse(Always(), "yes", "no")),
                    ("HASH_V", HashFiles(("uv.lock",))),
                ),
                matrix=MatrixSpec(
                    axes=(("PY", ("3.11", "3.12")), ("N", (1,)), ("B", (True, False))),
                    include=((("PY", "3.13"), ("N", 2), ("B", True)),),
                ),
                caches=(
                    CacheSpec(
                        paths=(".cache/a",),
                        key=HashFiles(("uv.lock",)),
                        mode="restore",
                    ),
                    CacheSpec(
                        paths=(".cache/b",),
                        key=FormatExpr(
                            ("docs-", RunnerRef("os"), "-", HashFiles(("uv.lock",)))
                        ),
                        restore_keys=(FormatExpr(("docs-", RunnerRef("os"), "-")),),
                        mode="restore-save",
                    ),
                    CacheSpec(
                        paths=(".cache/c",),
                        key="plain-key",
                        mode="save",
                    ),
                    CacheSpec(
                        paths=(".cache/d",),
                        key="prefixed",
                        key_files=("lock.json",),
                        mode="lookup-only",
                    ),
                ),
                steps=(
                    CheckoutSpec(),
                    CacheSpec(paths=(".cache/e",), key="inline-cache", mode="restore"),
                    ArtifactUploadSpec(
                        name="dist", paths=("dist/**",), retention_days=3
                    ),
                    ArtifactUploadSpec(name="dist2", paths=("dist/**",)),
                ),
            ),
            JobSpec(
                name="pages",
                stage="deploy",
                access="write",
                pages=PagesDeploySpec(path="site"),
                steps=(StepSpec(run="echo build site"),),
            ),
        ),
    )

    extra_wf = WorkflowSpec(
        name="extra",
        triggers=TriggerSpec(
            workflow_dispatch=DispatchTrigger(
                inputs=(
                    WorkflowInputSpec(
                        name="ref",
                        default="main",
                        options=("main", "dev"),
                    ),
                    WorkflowInputSpec(
                        name="required_param",
                        required=True,
                    ),
                )
            )
        ),
        jobs=(
            JobSpec(
                name="shared",
                always=True,
                interruptible=True,
                matrix=MatrixSpec(include=((("ARCH", "amd64"),),)),
                condition=And(
                    (
                        Or(
                            (
                                And((Eq(InputRef("ref"), "main"), Eq("x", "x"))),
                                In(RunnerRef("os"), ("linux",)),
                            )
                        ),
                        Contains(EventRef("label"), "fast"),
                        Not(Eq(MatrixRef("X"), LiteralVal(1))),
                        Not(Ne(SecretRef("S"), LiteralVal(True))),
                        Not(Always()),
                        Eq(OutputRef("p", "o"), StepOutputRef("s", "o")),
                        Eq(NeedResultRef("p"), DefaultToken()),
                        Eq(VarRef("V"), RunnerRef("arch")),
                        Eq(FormatExpr(("k-", RunnerRef("temp"))), False),
                        Eq(Coalesce(("a", "b")), "a"),
                    )
                ),
                steps=(PagesDeploySpec(path="public-inline"),),
            ),
        ),
    )

    out = GitlabCI().render(
        PipelineSpec(workflows=(ci_wf, extra_wf), header="# Header\n", auto_cancel=True)
    )
    yml = out[".gitlab-ci.yml"]

    # spec: inputs: header + options/regex + variables binding.
    assert yml.startswith("# Header\nspec:\n  inputs:\n")
    assert "---\n" in yml
    assert 'regex: "^[A-Za-z0-9._/-]+$"' in yml
    assert 'CI_INPUT_REF: "$[[ inputs.ref ]]"' in yml
    assert 'BOUND_REF: "$[[ inputs.ref ]]"' in yml
    assert 'workflow:\n  name: "$[[ inputs.workflow ]]"\n' in yml
    assert "auto_cancel:\n    on_new_commit: interruptible" in yml
    assert "interruptible: true" in yml

    # Guarded changes: always paired with branch + push source, compacted <= 50.
    assert '$CI_COMMIT_BRANCH == "main" && $CI_PIPELINE_SOURCE == "push"' in yml
    assert '$CI_COMMIT_BRANCH =~ /^queue\\// && $CI_PIPELINE_SOURCE == "push"' in yml
    assert '$CI_COMMIT_BRANCH =~ /^rel\\// && $CI_PIPELINE_SOURCE == "push"' in yml
    assert "changes:" in yml

    # Single-job pages: { publish: } (no mv site public).
    assert "  pages:\n    publish: site\n" in yml
    assert "mv site public" not in yml

    # Cache policies, files:, fallback_keys:.
    assert "policy: pull\n" in yml
    assert "policy: pull-push\n" in yml
    assert "policy: push\n" in yml
    assert "fallback_keys:" in yml
    assert '          - "uv.lock"\n' in yml

    # Child trigger + strategy: mirror + parent vars.
    assert "strategy: mirror" in yml
    assert "WORKSHOP_PARENT_PIPELINE_ID: $CI_PIPELINE_ID" in yml
    assert "WORKSHOP_PARENT_PIPELINE_SOURCE: $CI_PIPELINE_SOURCE" in yml

    # OIDC id_tokens, resource_group, self-referential variable omission.
    assert "  id_tokens:\n    PYPI_ID_TOKEN:\n      aud: pypi\n" in yml
    assert "  resource_group: deploy-lock\n" in yml
    assert "FORGE_ADMIN_TOKEN: $FORGE_ADMIN_TOKEN" not in yml
    assert "SELF_VAR: $SELF_VAR" not in yml
    assert "SAME_WF: $SAME_WF" not in yml
    assert "PUBLISH_TOKEN: $UPSTREAM_TOKEN" in yml

    # Cross-workflow job name collision disambiguation.
    assert '"ci:shared":' in yml
    assert '"extra:shared":' in yml

    # Zero-checkout ls-remote auth header.
    assert "gitlab-ci-token:" in yml
    assert "http.${_origin}.extraHeader" in yml


def test_gitlab_render_child_and_no_auto_cancel() -> None:
    child_wf = WorkflowSpec(
        name="child",
        header="# Child pipeline\n",
        jobs=(
            JobSpec(
                name="static",
                image="python:3.12",
                steps=(StepSpec(run="echo static"),),
            ),
            JobSpec(
                name="test",
                needs=("static",),
                condition=Eq(EventRef("name"), "parent_pipeline"),
                steps=(StepSpec(run="echo test"),),
            ),
            JobSpec(
                name="gate",
                needs=("test",),
                always=True,
                steps=(StepSpec(run="echo gate"),),
            ),
            JobSpec(
                name="gate_cond",
                needs=("test",),
                always=True,
                condition=Eq("a", "a"),
                steps=(StepSpec(run="echo gate_cond"),),
            ),
        ),
    )
    child_yml = GitlabCI().render_child(child_wf)
    assert child_yml.startswith(
        "# Child pipeline\nworkflow:\n  rules:\n    - when: always\n\nstages: [check]\n"
    )
    assert "spec:" not in child_yml
    assert "when: always" in child_yml

    # auto_cancel=False omits auto_cancel block.
    simple = PipelineSpec(
        workflows=(
            WorkflowSpec(
                name="simple",
                triggers=TriggerSpec(push=PushTrigger()),
                jobs=(JobSpec(name="j", steps=(StepSpec(run="echo ok"),)),),
            ),
        ),
        auto_cancel=False,
    )
    yml = GitlabCI().render(simple)[".gitlab-ci.yml"]
    assert "auto_cancel:" not in yml
    assert "spec:" not in yml


def test_gitlab_script_refuses_input_interpolation_guard() -> None:
    # Defense-in-depth check inside GitlabCI._render_job script loop.
    gl = GitlabCI()
    wf = WorkflowSpec(
        name="w",
        triggers=TriggerSpec(push=PushTrigger()),
        jobs=(JobSpec(name="j", steps=(StepSpec(run="echo ok"),)),),
    )
    # Bypass IR frozen validation via object.__setattr__ to prove backend guard.
    bad_step = object.__new__(StepSpec)
    object.__setattr__(bad_step, "run", "echo $[[ inputs.x ]]")
    object.__setattr__(bad_step, "name", "")
    object.__setattr__(bad_step, "id", "")
    object.__setattr__(bad_step, "env", ())
    object.__setattr__(bad_step, "condition", None)
    object.__setattr__(bad_step, "shell", "")
    object.__setattr__(bad_step, "working_directory", "")
    object.__setattr__(bad_step, "continue_on_error", False)
    bad_job = JobSpec(name="j", steps=(bad_step,))
    bad_wf = WorkflowSpec(name="w", triggers=wf.triggers, jobs=(bad_job,))
    with pytest.raises(ExpressionError, match="forbidden inside script"):
        gl.render(PipelineSpec(workflows=(bad_wf,)))

    # Exercise FormatExpr without HashFiles returning empty files list.
    assert _extract_cache_files_and_prefix(
        CacheSpec(paths=("p",), key=FormatExpr(("a-", "b")))
    ) == ((), "")
    from livery.ci._expr import EnvRef
    from livery.ci._gitlab import _expr_to_gitlab_rule, _expr_to_gitlab_var

    assert _expr_to_gitlab_var(EnvRef("FOO")) == "$FOO"
    assert _expr_to_gitlab_rule(EnvRef("FOO")) == "$FOO"


def test_gitlab_child_parent_needs_renders_cross_pipeline_needs() -> None:
    child_wf = WorkflowSpec(
        name="ci-child",
        jobs=(
            JobSpec(name="static", steps=(StepSpec(run="echo static"),), stage="check"),
            JobSpec(
                name="gate",
                needs=("static",),
                parent_needs=(
                    ("WORKSHOP_PARENT_PIPELINE_ID", "plan"),
                    ("$PARENT_PIPE", "prep"),
                ),
                steps=(StepSpec(run="echo gate"),),
                stage="gate",
            ),
            JobSpec(
                name="solo-gate",
                parent_needs=(("WORKSHOP_PARENT_PIPELINE_ID", "plan"),),
                steps=(StepSpec(run="echo solo"),),
                stage="gate",
            ),
        ),
    )
    rendered = GitlabCI().render_child(child_wf)
    assert (
        '    - pipeline: "$WORKSHOP_PARENT_PIPELINE_ID"\n      job: plan\n' in rendered
    )
    assert '    - pipeline: "$PARENT_PIPE"\n      job: prep\n' in rendered
    assert "    - job: static\n" in rendered


def test_gitlab_topological_stage_ordering_and_cycle_refusal() -> None:
    from livery.ci import CIError

    gl = GitlabCI()
    # Maintenance declares stage 'release' before release workflow declares
    # build (stage 'build') -> publish (stage 'release', needs=['build']) +
    # verify (stage 'post-release', needs=['build', 'publish']).
    pipeline = PipelineSpec(
        workflows=(
            WorkflowSpec(
                name="maintenance.yml",
                triggers=TriggerSpec(push=PushTrigger()),
                jobs=(
                    JobSpec(
                        name="maintenance",
                        stage="release",
                        steps=(StepSpec(run="echo maint"),),
                    ),
                ),
            ),
            WorkflowSpec(
                name="release.yml",
                triggers=TriggerSpec(push=PushTrigger()),
                jobs=(
                    JobSpec(
                        name="build",
                        stage="build",
                        steps=(StepSpec(run="echo build"),),
                    ),
                    JobSpec(
                        name="wheels",
                        stage="build",
                        steps=(StepSpec(run="echo wheels"),),
                    ),
                    JobSpec(
                        name="publish",
                        stage="release",
                        needs=("build", "wheels"),
                        steps=(StepSpec(run="echo publish"),),
                    ),
                    JobSpec(
                        name="announce",
                        stage="release",
                        needs=("publish",),
                        steps=(StepSpec(run="echo announce"),),
                    ),
                    JobSpec(
                        name="verify",
                        stage="post-release",
                        needs=("build", "publish"),
                        steps=(StepSpec(run="echo verify"),),
                    ),
                ),
            ),
        )
    )
    yml = gl.render(pipeline)[".gitlab-ci.yml"]
    assert "stages: [build, release, post-release]\n" in yml

    cyclic = PipelineSpec(
        workflows=(
            WorkflowSpec(
                name="a.yml",
                triggers=TriggerSpec(push=PushTrigger()),
                jobs=(
                    JobSpec(
                        name="a1",
                        stage="s1",
                        steps=(StepSpec(run="echo a1"),),
                    ),
                    JobSpec(
                        name="a2",
                        stage="s2",
                        needs=("a1",),
                        steps=(StepSpec(run="echo a2"),),
                    ),
                ),
            ),
            WorkflowSpec(
                name="b.yml",
                triggers=TriggerSpec(push=PushTrigger()),
                jobs=(
                    JobSpec(
                        name="b1",
                        stage="s2",
                        steps=(StepSpec(run="echo b1"),),
                    ),
                    JobSpec(
                        name="b2",
                        stage="s1",
                        needs=("b1",),
                        steps=(StepSpec(run="echo b2"),),
                    ),
                ),
            ),
        )
    )
    with pytest.raises(CIError, match="cyclic stage dependencies"):
        gl.render(cyclic)


def test_gitlab_caps_job_caches_at_4_and_key_files_at_2() -> None:
    """GitLab allows at most 4 caches per job and 2 files per cache key."""
    gl = GitlabCI()

    # > 4 caches (writable <= 4): keeps all writable, drops excess read-only.
    five_mixed = PipelineSpec(
        workflows=(
            WorkflowSpec(
                name="ci.yml",
                triggers=TriggerSpec(push=PushTrigger()),
                jobs=(
                    JobSpec(
                        name="test",
                        stage="check",
                        caches=(
                            CacheSpec(
                                paths=(".cache/uv",),
                                key="uv-key",
                                mode="restore",
                            ),
                            CacheSpec(
                                paths=(".cache/tools",),
                                key="tools-key",
                                key_files=("a.lock", "b.lock", "c.lock"),
                                mode="restore",
                            ),
                            CacheSpec(
                                paths=(".cache/conan",),
                                key="conan-key",
                                mode="restore-save",
                            ),
                            CacheSpec(
                                paths=(".cache/cargo",),
                                key=HashFiles(("f1", "f2", "f3")),
                                mode="restore-save",
                            ),
                            CacheSpec(
                                paths=(".cache/docs",),
                                key=FormatExpr(
                                    (
                                        "docs-",
                                        HashFiles(("d1", "d2")),
                                        HashFiles(("d3",)),
                                    )
                                ),
                                mode="restore",
                            ),
                        ),
                        steps=(StepSpec(run="echo ok"),),
                    ),
                ),
            ),
        )
    )
    yml_mixed = gl.render(five_mixed)[".gitlab-ci.yml"]
    assert yml_mixed.count("      paths:\n") == 4
    assert ".cache/uv" in yml_mixed
    assert ".cache/tools" in yml_mixed
    assert ".cache/conan" in yml_mixed
    assert ".cache/cargo" in yml_mixed
    assert ".cache/docs" not in yml_mixed
    assert '"c.lock"' not in yml_mixed
    assert '"f3"' not in yml_mixed

    # > 4 writable caches: merges overflow tail into the 4th entry (restore-save).
    five_writable_rs = PipelineSpec(
        workflows=(
            WorkflowSpec(
                name="ci.yml",
                triggers=TriggerSpec(push=PushTrigger()),
                jobs=(
                    JobSpec(
                        name="test",
                        stage="check",
                        caches=(
                            CacheSpec(paths=(".c/1",), key="k1", mode="save"),
                            CacheSpec(paths=(".c/2",), key="k2", mode="save"),
                            CacheSpec(paths=(".c/3",), key="k3", mode="save"),
                            CacheSpec(
                                paths=(".c/4",),
                                key=FormatExpr(("k4-", HashFiles(("a", "b", "c")))),
                                mode="save",
                            ),
                            CacheSpec(
                                paths=(".c/5", ".c/4"),
                                key="k5",
                                mode="restore-save",
                            ),
                        ),
                        steps=(StepSpec(run="echo ok"),),
                    ),
                ),
            ),
        )
    )
    yml_rs = gl.render(five_writable_rs)[".gitlab-ci.yml"]
    assert yml_rs.count("      paths:\n") == 4
    assert ".c/4" in yml_rs and ".c/5" in yml_rs
    assert "policy: pull-push\n" in yml_rs
    assert '"c"' not in yml_rs

    # > 4 save-only writable caches: merged tail keeps policy: push.
    five_save = PipelineSpec(
        workflows=(
            WorkflowSpec(
                name="ci.yml",
                triggers=TriggerSpec(push=PushTrigger()),
                jobs=(
                    JobSpec(
                        name="test",
                        stage="check",
                        caches=tuple(
                            CacheSpec(paths=(f".c/{i}",), key=f"k{i}", mode="save")
                            for i in range(1, 6)
                        ),
                        steps=(StepSpec(run="echo ok"),),
                    ),
                ),
            ),
        )
    )
    yml_save = gl.render(five_save)[".gitlab-ci.yml"]
    assert yml_save.count("      paths:\n") == 4
    assert ".c/4" in yml_save and ".c/5" in yml_save
    assert "policy: pull-push\n" not in yml_save
