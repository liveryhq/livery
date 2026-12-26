"""Tests for GithubActions and GiteaActions backends."""

from __future__ import annotations

import pytest

from livery.ci import (
    ACTION_PINS,
    GITEA_ACTIONS_PINS,
    GITHUB_ACTIONS_PINS,
    Always,
    And,
    ArtifactDownloadSpec,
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
    FormatExpr,
    GiteaActions,
    GithubActions,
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
    SetupUvSpec,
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


def test_action_pins_match_sha_contracts() -> None:
    assert ACTION_PINS["github-actions"] is GITHUB_ACTIONS_PINS
    assert ACTION_PINS["gitea-actions"] is GITEA_ACTIONS_PINS
    assert "3d3c42e5aac5ba805825da76410c181273ba90b1" in GITHUB_ACTIONS_PINS["checkout"]
    assert "11d5960a326750d5838078e36cf38b85af677262" in GITEA_ACTIONS_PINS["checkout"]
    assert "upload-pages-artifact" in GITHUB_ACTIONS_PINS
    assert "deploy-pages" in GITHUB_ACTIONS_PINS


def test_actions_refusals_and_capability_boundaries() -> None:
    gh = GithubActions()
    gt = GiteaActions()

    assert gh.supports("matrix_dynamic")
    assert gt.supports("matrix_dynamic")
    assert gh.supports("pages_deploy")
    assert not gt.supports("pages_deploy")
    assert not gh.supports("child_pipelines")
    assert not gt.supports("child_pipelines")

    # Missing triggers refused.
    no_trigger = PipelineSpec(
        workflows=(WorkflowSpec(name="orphan", jobs=(JobSpec(name="j"),)),)
    )
    with pytest.raises(CIError, match="requires triggers"):
        gh.render(no_trigger)

    # Child pipelines refused on both Actions backends.
    child_wf = WorkflowSpec(name="child", jobs=(JobSpec(name="j"),))
    with pytest.raises(Unsupported, match="child_pipelines"):
        gh.render_child(child_wf)
    with pytest.raises(Unsupported, match="child_pipelines"):
        gt.render_child(child_wf)

    trigger_wf = WorkflowSpec(
        name="p",
        triggers=TriggerSpec(push=PushTrigger()),
        jobs=(
            JobSpec(name="plan", steps=(StepSpec(run="echo p"),)),
            JobSpec(
                name="sub",
                needs=("plan",),
                child_trigger=ChildTriggerSpec(
                    artifact_job="plan", artifact_path="child.yml"
                ),
            ),
        ),
    )
    with pytest.raises(Unsupported, match="child_pipelines"):
        gh.render(PipelineSpec(workflows=(trigger_wf,)))

    # Pages refused on GiteaActions.
    pages_wf = WorkflowSpec(
        name="pages",
        triggers=TriggerSpec(push=PushTrigger()),
        jobs=(JobSpec(name="pub", access="write", pages=PagesDeploySpec(path="site")),),
    )
    with pytest.raises(Unsupported, match="pages_deploy"):
        gt.render(PipelineSpec(workflows=(pages_wf,)))


def test_gitea_supports_dynamic_matrix_omits_permissions_env_caches_and_sets_bash() -> (
    None
):
    wf = WorkflowSpec(
        name="ci",
        triggers=TriggerSpec(
            pull_request=PullRequestTrigger(
                branches=("main",), label_filter="ci:every-runner"
            ),
            push=PushTrigger(branches=("main", "queue/**")),
            workflow_dispatch=DispatchTrigger(
                inputs=(
                    WorkflowInputSpec(
                        name="mode",
                        description="Mode",
                        default="fast",
                        options=("fast", "full"),
                        input_type="choice",
                    ),
                )
            ),
        ),
        jobs=(
            JobSpec(
                name="plan",
                steps=(
                    CheckoutSpec(fetch_depth=0, blobless=True, lfs=True),
                    StepSpec(id="p", run="echo matrix"),
                ),
                outputs=(("matrix", StepOutputRef("p", "matrix")),),
            ),
            JobSpec(
                name="test",
                needs=("plan",),
                access="write",
                environment="staging",
                oidc=(OidcAudience(audience="pypi", reads_as="PYPI_ID_TOKEN"),),
                runs_on=MatrixRef("runs_on"),
                matrix=MatrixSpec(dynamic=OutputRef("plan", "matrix")),
                caches=(
                    CacheSpec(
                        paths=(".cache",),
                        key=FormatExpr(("k-", RunnerRef("os"))),
                        mode="restore-save",
                    ),
                ),
                steps=(StepSpec(name="Run", run="echo ok"),),
            ),
        ),
    )
    out = GiteaActions().render(PipelineSpec(workflows=(wf,)))
    yml = out[".gitea/workflows/ci.yml"]
    assert "matrix: ${{ fromJSON(needs.plan.outputs.matrix) }}" in yml
    assert "runs-on: ${{ matrix.runs_on }}" in yml
    assert "shell: bash" in yml
    assert "permissions:" not in yml
    assert "environment:" not in yml
    assert "actions/cache" not in yml
    assert "lfs: true" in yml
    assert "filter: blob:none" not in yml
    assert "github.event.label.name == 'ci:every-runner'" in yml


def test_github_renders_full_feature_set_and_expressions() -> None:
    expr_cond = And(
        (
            Or(
                (
                    Eq(EventRef("name"), "push"),
                    In(EventRef("action"), ("opened", "reopened")),
                )
            ),
            Not(Contains(VarRef("SKIP_LIST"), "unit")),
            Ne(
                IfElse(
                    Eq(InputRef("flag"), LiteralVal(True)),
                    FormatExpr(
                        (
                            "a-",
                            MatrixRef("os"),
                            "-",
                            LiteralVal("x"),
                            "-",
                            LiteralVal(1),
                            "-",
                            LiteralVal(False),
                            "-",
                            2,
                            "-",
                            True,
                        )
                    ),
                    Coalesce((SecretRef("PRIMARY"), DefaultToken())),
                ),
                FormatExpr(("plain", LiteralVal("text"))),
            ),
        )
    )
    wf = WorkflowSpec(
        name="full",
        note="Workflow summary comment.",
        header="# Generated header\n",
        permissions=(("contents", "read"),),
        env=(
            ("GLOBAL_NUM", 42),
            ("GLOBAL_BOOL", True),
            ("GLOBAL_FALSE", False),
            ("GLOBAL_LIT", LiteralVal("hello")),
            ("GLOBAL_COLON", FormatExpr(("a: ", RunnerRef("temp")))),
            (
                "GLOBAL_MIXED",
                FormatExpr(
                    (
                        "p-",
                        LiteralVal("s"),
                        "-",
                        1,
                        "-",
                        True,
                        "-",
                        False,
                        "-",
                        LiteralVal(2),
                        "-",
                        LiteralVal(True),
                        "-",
                        LiteralVal(False),
                    )
                ),
            ),
        ),
        triggers=TriggerSpec(
            pull_request=PullRequestTrigger(types=("opened", "synchronize")),
            push=PushTrigger(
                branches=("main",),
                paths=tuple(f"packages/g{i // 10}/p{i:02d}/**" for i in range(60)),
            ),
            schedule=ScheduleTrigger(crons=("0 2 * * *",)),
            workflow_run=WorkflowRunFilter(
                workflows=("ci",), types=("completed",), branches=("main",)
            ),
            workflow_dispatch=DispatchTrigger(
                inputs=(
                    WorkflowInputSpec(
                        name="choice_in",
                        description="Choose one",
                        default="a",
                        options=("a", "b"),
                        input_type="choice",
                    ),
                    WorkflowInputSpec(
                        name="flag",
                        description="Toggle",
                        default="false",
                        input_type="boolean",
                    ),
                    WorkflowInputSpec(name="req", required=True),
                )
            ),
        ),
        concurrency=ConcurrencySpec(
            group=FormatExpr(
                (
                    EventRef("workflow"),
                    "-",
                    Coalesce((EventRef("pr_number"), EventRef("run_id"))),
                )
            ),
            cancel_in_progress=True,
        ),
        jobs=(
            JobSpec(
                name="prep",
                note="Prepare build inputs.",
                runs_on=("self-hosted", "linux"),
                timeout_minutes=15,
                steps=(
                    CheckoutSpec(
                        name="Check out",
                        fetch_depth=0,
                        blobless=True,
                        fetch_tags=True,
                        ref=InputRef("req"),
                        persist_credentials=False,
                        token=Coalesce((SecretRef("PUSH_TOKEN"), DefaultToken())),
                        condition=Eq(EventRef("name"), "push"),
                    ),
                    ZeroCheckoutRefCheckSpec(
                        name="Check main",
                        id="chk",
                        primary_ref="refs/heads/main",
                        compare_ref="refs/meta/stamp",
                        condition=Ne(EventRef("name"), "pull_request"),
                    ),
                    ZeroCheckoutRefCheckSpec(
                        name="Check presence only",
                        id="chk2",
                        primary_ref="refs/heads/main",
                    ),
                ),
            ),
            JobSpec(
                name="build",
                needs=("prep",),
                condition=expr_cond,
                matrix=MatrixSpec(
                    axes=(
                        ("os", ("ubuntu-latest",)),
                        ("n", (1, 2)),
                        ("flag", (True, False)),
                    ),
                    include=((("os", "macos-latest"), ("n", 3), ("flag", True)),),
                    fail_fast=True,
                ),
                fail_fast=False,
                caches=(
                    CacheSpec(
                        name="Restore multi",
                        id="c1",
                        paths=(".a", ".b"),
                        key=FormatExpr(
                            (
                                "c-",
                                RunnerRef("os"),
                                "-",
                                HashFiles(("a.lock", "b.lock")),
                            )
                        ),
                        restore_keys=(
                            FormatExpr(("c-", RunnerRef("os"), "-")),
                            "c-",
                        ),
                        mode="restore",
                        condition=Eq(MatrixRef("flag"), True),
                    ),
                    CacheSpec(
                        paths=(".single",),
                        key="single-key",
                        restore_keys=("single-",),
                        mode="lookup-only",
                    ),
                    CacheSpec(
                        paths=(".single",),
                        key="single-key",
                        mode="save",
                    ),
                    CacheSpec(
                        paths=(".single",),
                        key="single-key",
                        mode="restore-save",
                    ),
                ),
                steps=(
                    StepSpec(
                        name="Multi-line",
                        id="s1",
                        condition=Or((And((Eq("a", "a"), Ne("a", "b"))), Eq("c", "c"))),
                        shell="bash",
                        working_directory="sub",
                        continue_on_error=True,
                        env=(("K", "V"),),
                        run="echo 1\n\necho 2",
                    ),
                    StepSpec(run="echo bare"),
                    StepSpec(id="only_id", run="echo id"),
                    StepSpec(condition=Always(), run="echo cond"),
                    StepSpec(shell="pwsh", run="echo sh"),
                    StepSpec(working_directory="w", run="echo wd"),
                    StepSpec(continue_on_error=True, run="echo coe"),
                    StepSpec(env=(("E", "1"),), run="echo env"),
                    ArtifactUploadSpec(
                        step_name="Upload logs",
                        name="logs",
                        paths=("a.log", "b.log"),
                        retention_days=7,
                        always=True,
                        include_hidden_files=True,
                        if_no_files_found="ignore",
                        condition=Eq(MatrixRef("os"), "ubuntu-latest"),
                    ),
                    ArtifactUploadSpec(
                        name="bare-up",
                        paths=("one.txt",),
                        always=True,
                        condition=Always(),
                    ),
                    ArtifactDownloadSpec(
                        step_name="Fetch one",
                        name="logs",
                        path="dl",
                        condition=Always(),
                    ),
                    ArtifactDownloadSpec(
                        pattern="logs*",
                        merge_multiple=True,
                        continue_on_error=True,
                    ),
                ),
            ),
            JobSpec(
                name="gate",
                needs=("prep", "build"),
                always=True,
                condition=Ne(EventRef("name"), "schedule"),
                steps=(StepSpec(run="echo gate"),),
            ),
            JobSpec(
                name="gate_always_explicit",
                needs=("prep",),
                always=True,
                condition=And((Not(Always()), Eq(NeedResultRef("prep"), "success"))),
                steps=(CheckoutSpec(), StepSpec(run="echo gate2")),
            ),
            JobSpec(
                name="empty_steps_job",
                needs=("prep",),
            ),
            JobSpec(
                name="deploy_pages",
                needs=("gate",),
                access="write",
                concurrency=ConcurrencySpec(group="pages", cancel_in_progress=False),
                credentials=(
                    CredentialSpec(
                        name="tok", access="write", reads_as="TOK", secret="MY_TOK"
                    ),
                ),
                env=(("TOK", "override"), ("EXTRA", VarRef("V"))),
                pages=PagesDeploySpec(
                    path="site",
                    environment="github-pages",
                    condition=Eq(EventRef("ref"), "refs/heads/main"),
                ),
            ),
            JobSpec(
                name="inline_pages",
                needs=("gate",),
                access="write",
                environment="custom-env",
                permissions=(("deployments", "write"),),
                steps=(PagesDeploySpec(path="dist"),),
            ),
        ),
    )

    out = GithubActions().render(PipelineSpec(workflows=(wf,)))
    yml = out[".github/workflows/full.yml"]
    assert yml.startswith("# Generated header\nname: full\n")
    assert "filter: blob:none" in yml
    assert "fetch-tags: true" in yml
    assert "persist-credentials: false" in yml
    assert "type: choice" in yml
    assert "type: boolean" in yml
    assert "lookup-only: true" in yml
    assert "include-hidden-files: true" in yml
    assert "if-no-files-found: ignore" in yml
    assert "merge-multiple: true" in yml
    assert "always() && needs.gate.result == 'success'" in yml
    assert "actions/upload-pages-artifact@" in yml
    assert "actions/deploy-pages@" in yml
    assert "pages: write" in yml
    assert "id-token: write" in yml
    assert "url: ${{ steps.deployment.outputs.page_url }}" in yml
    assert "environment: custom-env" in yml
    assert "EXTRA: ${{ vars.V }}" in yml
    assert "TOK: override" in yml
    assert "format(" in yml
    assert "http.${_origin}.extraHeader" in yml
    assert "x-access-token:" in yml

    # Empty dispatch inputs and workflow_run without branches.
    minimal_wf = WorkflowSpec(
        name="min",
        triggers=TriggerSpec(
            workflow_run=WorkflowRunFilter(workflows=("full",)),
            workflow_dispatch=DispatchTrigger(),
        ),
        jobs=(JobSpec(name="j", steps=(StepSpec(run="echo ok"),)),),
    )
    min_yml = GithubActions().render(PipelineSpec(workflows=(minimal_wf,)))[
        ".github/workflows/min.yml"
    ]
    assert "workflow_dispatch:\n" in min_yml
    assert "branches:" not in min_yml


def test_setup_uv_and_expr_cache_paths_across_backends() -> None:
    from livery.ci import GitlabCI

    with pytest.raises(CIError, match=r"CacheSpec\.paths entry must be non-empty"):
        CacheSpec(paths=("   ",), key="k")

    wf = WorkflowSpec(
        name="uv-test",
        triggers=TriggerSpec(push=PushTrigger()),
        jobs=(
            JobSpec(
                name="j",
                display_name=MatrixRef("label"),
                steps=(
                    CheckoutSpec(),
                    SetupUvSpec(version="0.13.12", enable_cache=False),
                    SetupUvSpec(
                        version="",
                        enable_cache=True,
                        condition=Eq(StepOutputRef("pre", "ok"), "true"),
                    ),
                    CacheSpec(
                        paths=(FormatExpr((RunnerRef("temp"), "/uv-cache")),),
                        key="k1",
                        mode="restore",
                    ),
                    StepSpec(run="uv --version"),
                ),
            ),
        ),
    )
    pipe = PipelineSpec(workflows=(wf,))
    gh_yml = GithubActions().render(pipe)[".github/workflows/uv-test.yml"]
    assert GITHUB_ACTIONS_PINS["setup-uv"] in gh_yml
    assert 'version: "0.13.12"' in gh_yml
    assert "enable-cache: false" in gh_yml
    assert "enable-cache: true" in gh_yml
    assert "path: ${{ runner.temp }}/uv-cache" in gh_yml
    from livery.ci._actions import _expr_to_actions
    from livery.ci._expr import EnvRef

    assert _expr_to_actions(EnvRef("FOO")) == "env.FOO"
    assert "name: ${{ matrix.label }}" in gh_yml

    gt_yml = GiteaActions().render(pipe)[".gitea/workflows/uv-test.yml"]
    assert "setup-uv" not in gt_yml

    gl_yml = GitlabCI().render(pipe)[".gitlab-ci.yml"]
    assert "uv --version" in gl_yml


def _job_if(yml: str, job: str) -> str:
    """The ``if:`` line of *job* in rendered Actions YAML, or empty."""
    block = yml.split(f"\n  {job}:\n", 1)[1]
    for line in block.splitlines():
        if line.startswith("  ") and not line.startswith("    "):
            break
        if line.startswith("    if: "):
            return line.removeprefix("    if: ")
    return ""


def test_label_filter_also_gates_always_jobs() -> None:
    label = "github.event.label.name == 'ci:every-runner'"
    root = JobSpec(name="plan", steps=(StepSpec(run="echo p"),))

    def render(
        gate: JobSpec, *, label_filter: str, backend: GithubActions | GiteaActions
    ) -> str:
        wf = WorkflowSpec(
            name="ci",
            triggers=TriggerSpec(
                pull_request=PullRequestTrigger(label_filter=label_filter),
            ),
            jobs=(root, gate),
        )
        files = backend.render(PipelineSpec(workflows=(wf,)))
        return next(iter(files.values()))

    for backend in (GithubActions(), GiteaActions()):
        # No condition: always() alone without a filter, filtered with one, so a
        # `labeled` event for any other label skips the verdict job too.
        bare = JobSpec(name="gate", needs=("plan",), always=True)
        assert _job_if(render(bare, label_filter="", backend=backend), "gate") == (
            "always()"
        )
        filtered = _job_if(
            render(bare, label_filter="ci:every-runner", backend=backend), "gate"
        )
        assert filtered.startswith("always() && (")
        assert label in filtered

        # A condition that already carries always() keeps it and gains the filter.
        carries = JobSpec(
            name="gate",
            needs=("plan",),
            always=True,
            condition=And((Always(), Eq(EventRef("name"), "pull_request"))),
        )
        assert _job_if(render(carries, label_filter="", backend=backend), "gate") == (
            "always() && github.event_name == 'pull_request'"
        )
        with_filter = _job_if(
            render(carries, label_filter="ci:every-runner", backend=backend), "gate"
        )
        assert with_filter.startswith("always() && github.event_name == 'pull_request'")
        assert label in with_filter

        # A plain condition is joined with always() and the filter.
        plain = JobSpec(
            name="gate",
            needs=("plan",),
            always=True,
            condition=Eq(EventRef("name"), "pull_request"),
        )
        assert _job_if(render(plain, label_filter="", backend=backend), "gate") == (
            "always() && github.event_name == 'pull_request'"
        )
        both = _job_if(
            render(plain, label_filter="ci:every-runner", backend=backend), "gate"
        )
        assert both.startswith("always() && github.event_name == 'pull_request' && (")
        assert label in both
