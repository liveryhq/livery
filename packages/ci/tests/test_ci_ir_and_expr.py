"""Unit tests for CI IR dataclasses, expression AST nodes, and YAML/path helpers."""

from __future__ import annotations

import pytest

from livery.ci import (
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
    EnvRef,
    Eq,
    EventRef,
    ExpressionError,
    FormatExpr,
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
    VarRef,
    WorkflowInputSpec,
    WorkflowRunFilter,
    WorkflowSpec,
    ZeroCheckoutRefCheckSpec,
    compact_path_globs,
    reject_foreign_syntax,
)
from livery.ci._yaml import (
    yaml_block_or_inline,
    yaml_comment,
    yaml_scalar,
    yaml_string,
)


@pytest.mark.parametrize(
    "bad",
    [
        "${{ github.sha }}",
        "prefix-${{ secrets.TOK }}",
        "$[[ inputs.ref ]]",
        "$CI_COMMIT_SHA",
        "${CI_PIPELINE_SOURCE}",
    ],
)
def test_reject_foreign_syntax_refuses_host_tokens(bad: str) -> None:
    with pytest.raises(ExpressionError):
        reject_foreign_syntax(bad)
    with pytest.raises(ExpressionError):
        LiteralVal(bad)
    with pytest.raises(ExpressionError):
        StepSpec(run=bad)


def test_expr_node_validation_refusals() -> None:
    with pytest.raises(ExpressionError):
        OutputRef("", "x")
    with pytest.raises(ExpressionError):
        OutputRef("job", " ")
    with pytest.raises(ExpressionError):
        StepOutputRef("", "x")
    with pytest.raises(ExpressionError):
        MatrixRef("")
    with pytest.raises(ExpressionError):
        InputRef("")
    with pytest.raises(ExpressionError):
        SecretRef("")
    with pytest.raises(ExpressionError):
        VarRef("")
    with pytest.raises(ExpressionError):
        EnvRef("")
    with pytest.raises(ExpressionError):
        EnvRef("${{ x }}")
    with pytest.raises(ExpressionError):
        NeedResultRef("")
    with pytest.raises(ExpressionError):
        RunnerRef("bad")  # type: ignore[arg-type]
    with pytest.raises(ExpressionError):
        EventRef("bad")  # type: ignore[arg-type]
    with pytest.raises(ExpressionError):
        HashFiles(())
    with pytest.raises(ExpressionError):
        HashFiles(("",))
    with pytest.raises(ExpressionError):
        FormatExpr(())
    with pytest.raises(ExpressionError):
        FormatExpr(("${{ x }}",))
    with pytest.raises(ExpressionError):
        Coalesce(("only-one",))
    with pytest.raises(ExpressionError):
        Coalesce(("$CI_SHA", "fallback"))
    with pytest.raises(ExpressionError):
        Eq("${{ a }}", "b")
    with pytest.raises(ExpressionError):
        Ne("a", "$CI_REF")
    with pytest.raises(ExpressionError):
        Contains("abc", "$[[ inputs.x ]]")
    with pytest.raises(ExpressionError):
        In("a", ())
    with pytest.raises(ExpressionError):
        In("a", ("${{ x }}",))
    with pytest.raises(ExpressionError):
        And(())
    with pytest.raises(ExpressionError):
        Or(())
    with pytest.raises(ExpressionError):
        IfElse(Always(), "${{ a }}", "b")


def test_expr_nodes_valid_construction() -> None:
    assert LiteralVal(1).value == 1
    assert LiteralVal(True).value is True
    assert LiteralVal("ok").value == "ok"
    assert DefaultToken() == DefaultToken()
    assert EnvRef("WORKSHOP_RUNNER_CACHE_DIR").name == "WORKSHOP_RUNNER_CACHE_DIR"
    assert Not(Eq(RunnerRef("os"), "Linux")).term == Eq(RunnerRef("os"), "Linux")
    assert In(EventRef("name"), ("push", "pull_request")).values == (
        "push",
        "pull_request",
    )
    assert Coalesce((EventRef("pr_number"), EventRef("run_id"))).values[0] == EventRef(
        "pr_number"
    )
    assert IfElse(Always(), "yes", "no").if_true == "yes"
    assert Contains(VarRef("FLAGS"), "fast").needle == "fast"
    assert Or((Eq(InputRef("mode"), "a"), Ne(SecretRef("S"), ""))).terms
    assert NeedResultRef("gate").job == "gate"
    assert StepOutputRef("s", "out").output == "out"
    assert OutputRef("plan", "matrix").job == "plan"
    assert MatrixRef("os").key == "os"
    assert HashFiles(("a.lock", "b.lock")).patterns == ("a.lock", "b.lock")


def test_ir_validation_refusals() -> None:
    with pytest.raises(CIError):
        CredentialSpec(name="", access="write")
    with pytest.raises(CIError):
        CredentialSpec(name="tok", access="minimal")
    with pytest.raises(CIError):
        CredentialSpec(name="tok", access="super")  # type: ignore[arg-type]

    cred = CredentialSpec(name="pkg", access="write")
    assert cred.env_var == "pkg"
    assert cred.secret_name == "pkg"
    cred2 = CredentialSpec(name="pkg", access="admin", reads_as="VAR", secret="SEC")
    assert cred2.env_var == "VAR"
    assert cred2.secret_name == "SEC"

    with pytest.raises(CIError):
        OidcAudience(audience="", reads_as="TOK")
    with pytest.raises(CIError):
        ConcurrencySpec(group="   ")
    with pytest.raises(CIError):
        WorkflowInputSpec(name="x", input_type="bad")  # type: ignore[arg-type]
    with pytest.raises(CIError):
        WorkflowInputSpec(name="x", input_type="choice", options=())
    with pytest.raises(CIError):
        WorkflowInputSpec(name="x", options=("",))
    with pytest.raises(CIError):
        WorkflowRunFilter(workflows=())
    with pytest.raises(CIError):
        WorkflowRunFilter(workflows=("ci",), types=())
    with pytest.raises(CIError):
        WorkflowRunFilter(workflows=("ci",), branches=("",))
    with pytest.raises(CIError):
        PullRequestTrigger(types=())
    with pytest.raises(CIError):
        PullRequestTrigger(branches=("",))
    with pytest.raises(CIError):
        PushTrigger(branches=())
    with pytest.raises(CIError):
        PushTrigger(paths=("",))
    with pytest.raises(CIError):
        ScheduleTrigger(crons=())
    with pytest.raises(CIError):
        DispatchTrigger(
            inputs=(WorkflowInputSpec(name="a"), WorkflowInputSpec(name="a"))
        )
    with pytest.raises(CIError):
        TriggerSpec()
    with pytest.raises(CIError):
        TriggerSpec(push=PushTrigger(), trust="bad")  # type: ignore[arg-type]

    with pytest.raises(CIError):
        CheckoutSpec(fetch_depth=-1)
    with pytest.raises(ExpressionError):
        CheckoutSpec(ref="${{ inputs.ref }}")
    with pytest.raises(ExpressionError):
        CheckoutSpec(token="${{ secrets.TOK }}")

    with pytest.raises(CIError):
        CacheSpec(paths=(), key="k")
    with pytest.raises(CIError):
        CacheSpec(paths=("p",), key=" ")
    with pytest.raises(CIError):
        CacheSpec(paths=("p",), key="k", mode="bad")  # type: ignore[arg-type]
    with pytest.raises(CIError):
        CacheSpec(paths=("p",), key="k", key_files=("",))

    with pytest.raises(CIError):
        ArtifactUploadSpec(name="", paths=("a",))
    with pytest.raises(CIError):
        ArtifactUploadSpec(name="a", paths=())
    with pytest.raises(CIError):
        ArtifactUploadSpec(name="a", paths=("p",), retention_days=-1)
    with pytest.raises(CIError):
        ArtifactUploadSpec(
            name="a",
            paths=("p",),
            if_no_files_found="bad",  # type: ignore[arg-type]
        )

    with pytest.raises(CIError):
        ArtifactDownloadSpec()
    with pytest.raises(ExpressionError):
        ArtifactDownloadSpec(pattern="${{ matrix.p }}")

    with pytest.raises(CIError):
        PagesDeploySpec(path="")
    with pytest.raises(CIError):
        ChildTriggerSpec(
            artifact_job="p",
            artifact_path="c.yml",
            strategy="bad",  # type: ignore[arg-type]
        )
    with pytest.raises(ExpressionError):
        ZeroCheckoutRefCheckSpec(token="${{ secrets.T }}")

    with pytest.raises(CIError):
        MatrixSpec()
    with pytest.raises(CIError):
        MatrixSpec(axes=(("os", ("linux",)),), dynamic=OutputRef("plan", "matrix"))
    with pytest.raises(CIError):
        MatrixSpec(axes=(("os", ()),))
    with pytest.raises(ExpressionError):
        MatrixSpec(axes=(("os", ("${{ x }}",)),))
    with pytest.raises(CIError):
        MatrixSpec(include=((),))
    with pytest.raises(ExpressionError):
        MatrixSpec(include=((("os", "$CI_OS"),),))
    with pytest.raises(CIError):
        MatrixSpec(include=((("runs_on", ()),),))
    with pytest.raises(ExpressionError):
        MatrixSpec(include=((("runs_on", ("${{ x }}",)),),))

    with pytest.raises(CIError):
        JobSpec(name="j", runs_on=())
    with pytest.raises(CIError):
        JobSpec(name="j", runs_on=" ")
    with pytest.raises(CIError):
        JobSpec(name="j", access="bad")  # type: ignore[arg-type]
    with pytest.raises(CIError):
        JobSpec(
            name="j",
            access="minimal",
            credentials=(CredentialSpec(name="t", access="write"),),
        )
    with pytest.raises(CIError):
        JobSpec(
            name="j",
            access="minimal",
            oidc=(OidcAudience(audience="pypi", reads_as="TOK"),),
        )
    with pytest.raises(CIError):
        JobSpec(name="j", timeout_minutes=0)
    with pytest.raises(CIError):
        JobSpec(
            name="j",
            child_trigger=ChildTriggerSpec(artifact_job="p", artifact_path="c.yml"),
            steps=(StepSpec(run="echo hi"),),
        )
    with pytest.raises(CIError):
        JobSpec(
            name="j",
            child_trigger=ChildTriggerSpec(artifact_job="p", artifact_path="c.yml"),
            pages=PagesDeploySpec(path="site"),
        )
    with pytest.raises(CIError):
        JobSpec(name="j", permissions=(("", "read"),))
    with pytest.raises(ExpressionError):
        JobSpec(name="j", image="${{ x }}")
    with pytest.raises(ExpressionError):
        JobSpec(name="j", environment_url="${{ x }}")
    with pytest.raises(CIError):
        JobSpec(name="j", tags=("",))
    with pytest.raises(CIError):
        JobSpec(name="j", needs=("",))

    with pytest.raises(CIError):
        WorkflowSpec(name="w", jobs=())
    with pytest.raises(CIError):
        WorkflowSpec(
            name="w",
            jobs=(JobSpec(name="a"), JobSpec(name="a")),
        )
    with pytest.raises(CIError):
        WorkflowSpec(
            name="w",
            jobs=(JobSpec(name="a", needs=("missing",)),),
        )
    with pytest.raises(CIError):
        WorkflowSpec(
            name="w",
            jobs=(
                JobSpec(name="a", needs=("b",)),
                JobSpec(name="b", needs=("a",)),
            ),
        )
    with pytest.raises(CIError):
        WorkflowSpec(name="w", jobs=(JobSpec(name="a"),), permissions=(("", "read"),))

    wf_a = WorkflowSpec(name="a", jobs=(JobSpec(name="j"),))
    wf_b = WorkflowSpec(name="b", filename="a.yml", jobs=(JobSpec(name="j"),))
    with pytest.raises(CIError):
        PipelineSpec(workflows=())
    with pytest.raises(CIError):
        PipelineSpec(workflows=(wf_a, wf_a))
    with pytest.raises(CIError):
        PipelineSpec(workflows=(wf_a, wf_b))


def test_yaml_helpers_and_path_compaction() -> None:
    assert yaml_scalar("plain") == "plain"
    assert yaml_scalar("true") == '"true"'
    assert yaml_scalar("-dash") == '"-dash"'
    assert yaml_scalar("a: b") == '"a: b"'
    assert yaml_scalar("") == '""'
    assert yaml_string('a"b') == '"a\\"b"'
    assert yaml_comment("") == ""
    assert yaml_comment("hello world", indent="  ") == "  # hello world\n"
    assert yaml_block_or_inline("one", key="k", indent="  ") == "  k: one\n"
    assert yaml_block_or_inline("a\n\nb", key="k", indent="  ") == (
        "  k: |\n    a\n\n    b\n"
    )

    with pytest.raises(CIError):
        compact_path_globs(("a",), limit=0)
    with pytest.raises(CIError):
        compact_path_globs(("",))

    # Deduplication & normalization under limit.
    assert compact_path_globs(("./src/**", "src/**", "a\\b.py"), limit=5) == (
        "src/**",
        "a/b.py",
    )

    # Collapsing deepest shared directory prefixes first.
    deep = [f"packages/ext/p{i:02d}/**" for i in range(40)] + [
        f"packages/core/c{i:02d}/**" for i in range(25)
    ]
    compacted = compact_path_globs(deep, limit=50)
    assert len(compacted) <= 50
    assert "packages/ext/**" in compacted
    assert len(compacted) == 26

    # Collapsing single nested paths up to grandparent before catch-all.
    single_nested = [f"top/d{i:02d}/file.txt" for i in range(5)]
    compacted_nested = compact_path_globs(single_nested, limit=2)
    assert len(compacted_nested) <= 2

    # Single-level nested entries that cannot shrink individually fall back cleanly.
    shallow = [f"d{i:02d}/file.txt" for i in range(5)]
    assert compact_path_globs(shallow, limit=2) == ("**",)

    # Unrelated root-level files exceeding limit fall back cleanly to ("**",).
    roots = [f"file{i:02d}.txt" for i in range(60)]
    assert compact_path_globs(roots, limit=50) == ("**",)


def test_matrix_include_tuple_values_across_actions_and_gitlab() -> None:
    from livery.ci import GithubActions, GitlabCI

    spec = PipelineSpec(
        workflows=(
            WorkflowSpec(
                name="ci",
                triggers=TriggerSpec(push=PushTrigger()),
                jobs=(
                    JobSpec(
                        name="test",
                        runs_on=MatrixRef("runs_on"),
                        matrix=MatrixSpec(
                            include=(
                                (
                                    ("os", "linux"),
                                    ("runs_on", ("self-hosted", "linux")),
                                    ("shard", 1),
                                    ("flag", True),
                                ),
                            )
                        ),
                        steps=(StepSpec(run="echo hi"),),
                    ),
                ),
            ),
        )
    )
    gh_yaml = GithubActions().render(spec)[".github/workflows/ci.yml"]
    assert "runs_on: [self-hosted, linux]" in gh_yaml
    assert "shard: 1" in gh_yaml
    assert "flag: true" in gh_yaml

    gl_yaml = GitlabCI().render(spec)[".gitlab-ci.yml"]
    assert 'runs_on: "self-hosted,linux"' in gl_yaml
    assert 'shard: "1"' in gl_yaml
    assert 'flag: "true"' in gl_yaml
