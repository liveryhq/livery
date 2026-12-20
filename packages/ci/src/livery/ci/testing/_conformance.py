"""Reusable conformance suite for any [livery.ci.Backend][] implementation.

Call [livery.ci.testing.run_backend_conformance][] against built-in or
custom registered backends to verify capability honesty, deterministic
rendering, zero foreign expression leakage, path compaction, and safe
auth headers.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass

from livery.ci._errors import ExpressionError, Unsupported
from livery.ci._expr import (
    Always,
    And,
    Coalesce,
    Eq,
    EventRef,
    FormatExpr,
    HashFiles,
    InputRef,
    LiteralVal,
    MatrixRef,
    OutputRef,
    RunnerRef,
    SecretRef,
    StepOutputRef,
)
from livery.ci._ir import (
    ALL_CAPABILITIES,
    ArtifactDownloadSpec,
    ArtifactUploadSpec,
    CacheSpec,
    CheckoutSpec,
    ChildTriggerSpec,
    ConcurrencySpec,
    CredentialSpec,
    DispatchTrigger,
    JobSpec,
    MatrixSpec,
    OidcAudience,
    PagesDeploySpec,
    PipelineSpec,
    PullRequestTrigger,
    PushTrigger,
    ScheduleTrigger,
    StepSpec,
    TriggerSpec,
    WorkflowInputSpec,
    WorkflowSpec,
    ZeroCheckoutRefCheckSpec,
)
from livery.ci._protocol import Backend
from livery.ci._yaml import DEFAULT_PATH_GLOB_LIMIT


@dataclass(frozen=True)
class CheckResult:
    """Outcome of one conformance check executed against a backend.

    Attributes:
        name: Stable check identifier.
        passed: Whether the check succeeded (true for skipped checks too).
        skipped: Whether the check did not apply to this backend.
        detail: Diagnostic text explaining a failure or skip.
    """

    name: str
    passed: bool
    skipped: bool = False
    detail: str = ""


@dataclass(frozen=True)
class ConformanceReport:
    """Aggregate report returned by [livery.ci.testing.run_backend_conformance][].

    Attributes:
        backend_kind: Identifier reported by the tested backend.
        results: Ordered tuple of individual [livery.ci.testing.CheckResult][]s.
    """

    backend_kind: str
    results: tuple[CheckResult, ...]

    @property
    def ok(self) -> bool:
        """Return whether every executed check passed."""
        return all(item.passed for item in self.results)

    @property
    def failed(self) -> tuple[CheckResult, ...]:
        """Return all checks that failed."""
        return tuple(item for item in self.results if not item.passed)

    @property
    def skipped(self) -> tuple[CheckResult, ...]:
        """Return all checks that were skipped."""
        return tuple(item for item in self.results if item.skipped)

    def summary(self) -> str:
        """Format a multi-line human-readable summary of the report."""
        header = (
            f"Conformance for {self.backend_kind}: "
            f"{sum(r.passed for r in self.results)}/{len(self.results)} passed"
        )
        lines = [header]
        for item in self.results:
            status = "SKIP" if item.skipped else ("PASS" if item.passed else "FAIL")
            tail = f": {item.detail}" if item.detail else ""
            lines.append(f"  [{status}] {item.name}{tail}")
        return "\n".join(lines)


def _canonical_pipeline() -> PipelineSpec:
    """Construct a rich multi-job pipeline supported by every backend."""
    plan = JobSpec(
        name="plan",
        steps=(
            CheckoutSpec(fetch_depth=0, blobless=True),
            StepSpec(
                id="compute",
                name="Compute plan",
                run="echo planned",
                env=(("TARGET_REF", InputRef("ref")),),
            ),
        ),
        outputs=(("run_tests", StepOutputRef("compute", "run_tests")),),
    )
    check = JobSpec(
        name="check",
        needs=("plan",),
        condition=Eq(OutputRef("plan", "run_tests"), "true"),
        matrix=MatrixSpec(axes=(("python", ("3.11", "3.12")),)),
        caches=(
            CacheSpec(
                id="deps",
                paths=(".cache/deps",),
                key=FormatExpr(
                    (
                        "deps-",
                        RunnerRef("os"),
                        "-",
                        RunnerRef("arch"),
                        "-",
                        HashFiles(("lockfile.txt",)),
                    )
                ),
                restore_keys=(
                    FormatExpr(("deps-", RunnerRef("os"), "-", RunnerRef("arch"), "-")),
                ),
                mode="restore",
            ),
        ),
        steps=(
            CheckoutSpec(fetch_depth=1),
            StepSpec(
                name="Run tests",
                run="echo testing",
                env=(
                    ("PY", MatrixRef("python")),
                    ("SHA", EventRef("sha")),
                ),
            ),
            ArtifactUploadSpec(
                name=FormatExpr(("results-", MatrixRef("python"))),
                paths=("out/**",),
                retention_days=1,
                always=True,
            ),
        ),
    )
    gate = JobSpec(
        name="gate",
        needs=("plan", "check"),
        always=True,
        steps=(
            ArtifactDownloadSpec(
                pattern="results-*",
                path="collected",
                merge_multiple=True,
                continue_on_error=True,
            ),
            StepSpec(name="Finalize gate", run="echo gate"),
        ),
    )
    post_gate = JobSpec(
        name="post_gate",
        needs=("gate",),
        always=False,
        steps=(StepSpec(name="Post gate", run="echo post"),),
    )
    wf = WorkflowSpec(
        name="ci",
        triggers=TriggerSpec(
            pull_request=PullRequestTrigger(),
            push=PushTrigger(branches=("main",), paths=("src/**", "tests/**")),
            schedule=ScheduleTrigger(crons=("0 3 * * *",)),
            workflow_dispatch=DispatchTrigger(
                inputs=(
                    WorkflowInputSpec(
                        name="ref",
                        description="Target git ref",
                        default="main",
                        regex="^[A-Za-z0-9._/-]+$",
                    ),
                )
            ),
            trust="untrusted",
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
        jobs=(plan, check, gate, post_gate),
    )
    return PipelineSpec(workflows=(wf,))


def _extract_gitlab_script_lines(yaml_text: str) -> list[str]:
    """Return all lines under `script:` blocks in a GitLab CI document."""
    lines = yaml_text.splitlines()
    captured: list[str] = []
    in_script = False
    script_indent = 0
    for line in lines:
        stripped = line.lstrip(" ")
        indent = len(line) - len(stripped)
        if not stripped or stripped.startswith("#"):
            continue
        if stripped == "script:":
            in_script = True
            script_indent = indent
            continue
        if in_script:
            if indent <= script_indent:
                in_script = False
            else:
                captured.append(stripped)
    return captured


def _check_metadata_and_capabilities(backend: Backend) -> CheckResult:
    if not backend.kind or not backend.kind.strip():
        return CheckResult(
            "metadata-and-capabilities", False, detail="backend.kind is empty"
        )
    caps = backend.capabilities
    for cap in sorted(ALL_CAPABILITIES):
        expected = cap in caps
        if backend.supports(cap) is not expected:
            return CheckResult(
                "metadata-and-capabilities",
                False,
                detail=f"supports({cap!r}) disagreed with capabilities",
            )
    if backend.supports("nonexistent_capability_xyz"):
        return CheckResult(
            "metadata-and-capabilities",
            False,
            detail="supports() returned True for unknown capability",
        )
    try:
        backend.require("nonexistent_capability_xyz")
    except Unsupported:
        return CheckResult("metadata-and-capabilities", True)
    return CheckResult(
        "metadata-and-capabilities",
        False,
        detail="require() did not raise Unsupported for missing capability",
    )


def _check_determinism(backend: Backend) -> CheckResult:
    pipeline = _canonical_pipeline()
    first = backend.render(pipeline)
    second = backend.render(pipeline)
    if not first:
        return CheckResult("determinism", False, detail="render() returned no files")
    if first != second:
        return CheckResult(
            "determinism", False, detail="two render() calls produced different output"
        )
    for rel_path, content in first.items():
        if not rel_path or rel_path.startswith("/"):
            return CheckResult(
                "determinism",
                False,
                detail=f"rendered path must be non-empty relative path: {rel_path!r}",
            )
        if not content or not content.endswith("\n"):
            return CheckResult(
                "determinism",
                False,
                detail=f"rendered file {rel_path!r} must be non-empty and LF-ended",
            )
    return CheckResult("determinism", True)


def _check_zero_foreign_ir_rejection(backend: Backend) -> CheckResult:
    del backend
    samples = ("${{ github.sha }}", "$CI_COMMIT_SHA", "$[[ inputs.ref ]]")
    for sample in samples:
        try:
            LiteralVal(sample)
        except ExpressionError:
            continue
        return CheckResult(  # pragma: no cover
            "zero-foreign-ir-rejection",
            False,
            detail=f"LiteralVal accepted raw foreign token {sample!r}",
        )
    return CheckResult("zero-foreign-ir-rejection", True)


def _check_zero_foreign_output_leakage(backend: Backend) -> CheckResult:
    files = backend.render(_canonical_pipeline())
    for rel_path, content in files.items():
        if backend.kind in ("github-actions", "gitea-actions"):
            for forbidden in ("$CI_PIPELINE_SOURCE", "$CI_COMMIT_BRANCH", "$[["):
                if forbidden in content:
                    return CheckResult(
                        "zero-foreign-output-leakage",
                        False,
                        detail=f"foreign token {forbidden!r} leaked into {rel_path}",
                    )
        elif backend.kind == "gitlab-ci":
            if "${{" in content:
                return CheckResult(
                    "zero-foreign-output-leakage",
                    False,
                    detail=f"Actions token '${{{{' leaked into {rel_path}",
                )
            for s_line in _extract_gitlab_script_lines(content):
                if "$[[" in s_line:
                    return CheckResult(
                        "zero-foreign-output-leakage",
                        False,
                        detail=f"GitLab '$[[' interpolated in script: {s_line!r}",
                    )
        else:
            for forbidden in ("${{", "$CI_COMMIT_", "$[["):
                if forbidden in content:
                    return CheckResult(
                        "zero-foreign-output-leakage",
                        False,
                        detail=f"foreign token {forbidden!r} leaked into {rel_path}",
                    )
    return CheckResult("zero-foreign-output-leakage", True)


def _check_fanin_transitive_skip(backend: Backend) -> CheckResult:
    files = backend.render(_canonical_pipeline())
    joined = "\n".join(files.values())
    if backend.kind in ("github-actions", "gitea-actions"):
        expected = "always() && needs.gate.result == 'success'"
        if expected not in joined:
            return CheckResult(
                "fanin-transitive-skip",
                False,
                detail=f"missing transitive-skip guard {expected!r} on post_gate",
            )
    elif backend.kind == "gitlab-ci":
        match = re.search(r"(?ms)^post_gate:\n(.*?)(?=^\S|\Z)", joined)
        if not match or "when: always" in match.group(1):
            return CheckResult(
                "fanin-transitive-skip",
                False,
                detail="GitLab post_gate must not run with when: always",
            )
    return CheckResult("fanin-transitive-skip", True)


def _check_dynamic_matrix_honesty(backend: Backend) -> CheckResult:
    wf = WorkflowSpec(
        name="dyn",
        triggers=TriggerSpec(push=PushTrigger()),
        jobs=(
            JobSpec(
                name="plan",
                steps=(StepSpec(id="p", run="echo plan"),),
                outputs=(("matrix", StepOutputRef("p", "matrix")),),
            ),
            JobSpec(
                name="test",
                needs=("plan",),
                matrix=MatrixSpec(dynamic=OutputRef("plan", "matrix")),
                steps=(StepSpec(run="echo test"),),
            ),
        ),
    )
    pipeline = PipelineSpec(workflows=(wf,))
    if backend.supports("matrix_dynamic"):
        rendered = backend.render(pipeline)
        if not rendered:
            return CheckResult(
                "dynamic-matrix-honesty", False, detail="empty render output"
            )
        return CheckResult("dynamic-matrix-honesty", True)
    try:
        backend.render(pipeline)
    except Unsupported:
        return CheckResult("dynamic-matrix-honesty", True)
    return CheckResult(
        "dynamic-matrix-honesty",
        False,
        detail="backend lacks matrix_dynamic but did not raise Unsupported",
    )


def _check_child_pipeline_honesty(backend: Backend) -> CheckResult:
    child_wf = WorkflowSpec(
        name="child",
        jobs=(JobSpec(name="unit", steps=(StepSpec(run="echo child"),)),),
    )
    parent_wf = WorkflowSpec(
        name="parent",
        triggers=TriggerSpec(push=PushTrigger()),
        jobs=(
            JobSpec(
                name="plan",
                steps=(
                    StepSpec(run="echo emit"),
                    ArtifactUploadSpec(name="child", paths=("child.yml",)),
                ),
            ),
            JobSpec(
                name="fanout",
                needs=("plan",),
                child_trigger=ChildTriggerSpec(
                    artifact_job="plan",
                    artifact_path="child.yml",
                    strategy="mirror",
                    parent_vars=(("PARENT_RUN_ID", EventRef("run_id")),),
                ),
            ),
        ),
    )
    pipeline = PipelineSpec(workflows=(parent_wf,))
    if backend.supports("child_pipelines"):
        parent_out = backend.render(pipeline)
        child_out = backend.render_child(child_wf)
        if not parent_out or not child_out.strip():
            return CheckResult(
                "child-pipeline-honesty", False, detail="empty child pipeline output"
            )
        return CheckResult("child-pipeline-honesty", True)
    try:
        backend.render(pipeline)
        return CheckResult(
            "child-pipeline-honesty",
            False,
            detail="render() with child_trigger did not raise Unsupported",
        )
    except Unsupported:
        pass
    try:
        backend.render_child(child_wf)
    except Unsupported:
        return CheckResult("child-pipeline-honesty", True)
    return CheckResult(
        "child-pipeline-honesty",
        False,
        detail="render_child() did not raise Unsupported",
    )


def _check_caching_and_artifacts(backend: Backend) -> CheckResult:
    wf = WorkflowSpec(
        name="cache-art",
        triggers=TriggerSpec(push=PushTrigger()),
        jobs=(
            JobSpec(
                name="build",
                steps=(
                    CacheSpec(
                        id="lookup",
                        paths=("dist",),
                        key=FormatExpr(("dist-", HashFiles(("lock.json",)))),
                        mode="lookup-only",
                    ),
                    CacheSpec(
                        paths=("dist",),
                        key=FormatExpr(("dist-", HashFiles(("lock.json",)))),
                        mode="save",
                        condition=And(
                            (
                                Always(),
                                Eq(StepOutputRef("lookup", "cache-hit"), "false"),
                            )
                        ),
                    ),
                    StepSpec(run="echo build"),
                    ArtifactUploadSpec(name="bundle", paths=("dist/**",)),
                ),
            ),
        ),
    )
    rendered = backend.render(PipelineSpec(workflows=(wf,)))
    if not rendered:
        return CheckResult("caching-and-artifacts", False, detail="empty render output")
    return CheckResult("caching-and-artifacts", True)


def _check_credentials_and_oidc(backend: Backend) -> CheckResult:
    wf = WorkflowSpec(
        name="publish",
        triggers=TriggerSpec(push=PushTrigger()),
        jobs=(
            JobSpec(
                name="release",
                access="write",
                credentials=(
                    CredentialSpec(
                        name="same",
                        access="write",
                        reads_as="SAME_TOKEN",
                        secret="SAME_TOKEN",
                    ),
                    CredentialSpec(
                        name="alias",
                        access="write",
                        reads_as="TARGET_TOKEN",
                        secret="SOURCE_SECRET",
                    ),
                ),
                oidc=(OidcAudience(audience="pypi", reads_as="PYPI_ID_TOKEN"),),
                steps=(StepSpec(run="echo publish"),),
            ),
        ),
    )
    rendered = "\n".join(backend.render(PipelineSpec(workflows=(wf,))).values())
    if backend.kind == "gitlab-ci" and "SAME_TOKEN: $SAME_TOKEN" in rendered:
        return CheckResult(
            "credentials-and-oidc",
            False,
            detail="GitLab backend emitted self-referential SAME_TOKEN: $SAME_TOKEN",
        )
    if (
        backend.supports("oidc")
        and backend.kind == "github-actions"
        and "id-token: write" not in rendered
    ):
        return CheckResult(
            "credentials-and-oidc",
            False,
            detail="GitHub backend omitted id-token: write for OIDC job",
        )
    if (
        backend.supports("oidc")
        and backend.kind == "gitlab-ci"
        and ("id_tokens:" not in rendered or "PYPI_ID_TOKEN:" not in rendered)
    ):
        return CheckResult(
            "credentials-and-oidc",
            False,
            detail="GitLab backend omitted id_tokens block for OIDC job",
        )
    return CheckResult("credentials-and-oidc", True)


def _check_pages_honesty(backend: Backend) -> CheckResult:
    wf = WorkflowSpec(
        name="pages",
        triggers=TriggerSpec(push=PushTrigger()),
        jobs=(
            JobSpec(
                name="pages",
                access="write",
                pages=PagesDeploySpec(path="site"),
                steps=(StepSpec(run="echo build site"),),
            ),
        ),
    )
    pipeline = PipelineSpec(workflows=(wf,))
    if backend.supports("pages_deploy"):
        rendered = backend.render(pipeline)
        if not rendered:
            return CheckResult("pages-honesty", False, detail="empty pages output")
        return CheckResult("pages-honesty", True)
    try:
        backend.render(pipeline)
    except Unsupported:
        return CheckResult("pages-honesty", True)
    return CheckResult(
        "pages-honesty",
        False,
        detail="backend lacks pages_deploy but did not raise Unsupported",
    )


def _check_path_compaction(backend: Backend) -> CheckResult:
    many_paths = tuple(
        f"packages/group-{idx // 10}/pkg-{idx:02d}/**" for idx in range(65)
    )
    wf = WorkflowSpec(
        name="deploy",
        triggers=TriggerSpec(push=PushTrigger(branches=("main",), paths=many_paths)),
        jobs=(JobSpec(name="deploy", steps=(StepSpec(run="echo deploy"),)),),
    )
    rendered = "\n".join(backend.render(PipelineSpec(workflows=(wf,))).values())
    raw_matches = re.findall(r"packages/group-\d+/pkg-\d+/\*\*", rendered)
    if len(raw_matches) > DEFAULT_PATH_GLOB_LIMIT:
        return CheckResult(
            "path-compaction",
            False,
            detail=(
                f"rendered {len(raw_matches)} path globs, exceeding limit"
                f" {DEFAULT_PATH_GLOB_LIMIT}"
            ),
        )
    return CheckResult("path-compaction", True)


def _check_zero_checkout_ref_check(backend: Backend) -> CheckResult:
    wf = WorkflowSpec(
        name="audit",
        triggers=TriggerSpec(schedule=ScheduleTrigger(crons=("0 4 * * *",))),
        jobs=(
            JobSpec(
                name="check_ref",
                steps=(
                    ZeroCheckoutRefCheckSpec(
                        primary_ref="refs/heads/main",
                        compare_ref="refs/meta/audit-verdict",
                        token=SecretRef("READ_TOKEN"),
                    ),
                ),
            ),
        ),
    )
    rendered = "\n".join(backend.render(PipelineSpec(workflows=(wf,))).values())
    if "ls-remote" not in rendered or "extraHeader" not in rendered:
        return CheckResult(
            "zero-checkout-ref-check",
            False,
            detail="zero-checkout ref check must use ls-remote with extraHeader",
        )
    if "://x-access-token:" in rendered or "://gitlab-ci-token:" in rendered:
        return CheckResult(
            "zero-checkout-ref-check",
            False,
            detail="token must not be embedded in remote URL argv",
        )
    return CheckResult("zero-checkout-ref-check", True)


_CHECKS: tuple[Callable[[Backend], CheckResult], ...] = (
    _check_metadata_and_capabilities,
    _check_determinism,
    _check_zero_foreign_ir_rejection,
    _check_zero_foreign_output_leakage,
    _check_fanin_transitive_skip,
    _check_dynamic_matrix_honesty,
    _check_child_pipeline_honesty,
    _check_caching_and_artifacts,
    _check_credentials_and_oidc,
    _check_pages_honesty,
    _check_path_compaction,
    _check_zero_checkout_ref_check,
)


def run_backend_conformance(
    backend: Backend, *, strict: bool = True
) -> ConformanceReport:
    """Execute the full conformance suite against *backend*.

    Args:
        backend: Built-in or custom [livery.ci.Backend][] instance to verify.
        strict: When true (the default), raise `AssertionError` if any check
            fails.

    Returns:
        A [livery.ci.testing.ConformanceReport][] recording every check result.

    Raises:
        AssertionError: When *strict* is true and at least one check failed.
    """
    results = tuple(check(backend) for check in _CHECKS)
    report = ConformanceReport(backend_kind=backend.kind, results=results)
    if strict and not report.ok:
        raise AssertionError(report.summary())
    return report
