"""Conformance suite tests against built-in and custom Jenkinsfile backends."""

from __future__ import annotations

import pytest

from livery.ci import (
    Backend,
    GiteaActions,
    GithubActions,
    GitlabCI,
    PagesDeploySpec,
    PipelineSpec,
    Unsupported,
    WorkflowSpec,
    ZeroCheckoutRefCheckSpec,
    backend,
    compact_path_globs,
    register_backend,
    unregister_backend,
)
from livery.ci.testing import CheckResult, ConformanceReport, run_backend_conformance


class JenkinsfileBackend:
    """Minimal custom third-party CI backend rendering a declarative Jenkinsfile."""

    @property
    def kind(self) -> str:
        return "jenkins"

    @property
    def capabilities(self) -> frozenset[str]:
        return frozenset({"concurrency"})

    def supports(self, capability: str) -> bool:
        return capability in self.capabilities

    def require(self, capability: str, *, reason: str = "") -> None:
        if capability not in self.capabilities:
            tail = f" ({reason})" if reason else ""
            raise Unsupported(f"jenkins does not support {capability}{tail}")

    def render_child(self, workflow: WorkflowSpec) -> str:
        self.require("child_pipelines", reason=f"child {workflow.name!r}")
        raise AssertionError("unreachable")  # pragma: no cover

    def render(self, pipeline: PipelineSpec) -> dict[str, str]:
        lines = ["pipeline {", "  agent any", "  stages {"]
        for wf in pipeline.workflows:
            if wf.triggers and wf.triggers.push and wf.triggers.push.paths:
                compacted = compact_path_globs(wf.triggers.push.paths)
                lines.append(f"    // watch paths: {', '.join(compacted)}")
            for job in wf.jobs:
                if job.matrix is not None and job.matrix.dynamic is not None:
                    self.require("matrix_dynamic")
                if job.child_trigger is not None:
                    self.require("child_pipelines")
                if job.pages is not None:
                    self.require("pages_deploy")
                lines.append(f"    stage('{wf.name}:{job.name}') {{")
                lines.append("      steps {")
                for step in job.steps:
                    if isinstance(step, PagesDeploySpec):
                        self.require("pages_deploy")
                    elif isinstance(step, ZeroCheckoutRefCheckSpec):
                        lines.append(
                            "        sh 'GIT_CONFIG_COUNT=1"
                            ' GIT_CONFIG_KEY_0="http.origin.extraHeader"'
                            " git ls-remote origin "
                            f"{step.primary_ref}'"
                        )
                    else:
                        lines.append(f"        echo '{job.name}'")
                lines.append("      }")
                lines.append("    }")
        lines.extend(["  }", "}", ""])
        return {"Jenkinsfile": "\n".join(lines)}


@pytest.mark.parametrize(
    "factory",
    [GithubActions, GiteaActions, GitlabCI],
    ids=["github-actions", "gitea-actions", "gitlab-ci"],
)
def test_builtin_backends_pass_conformance(factory: type[Backend]) -> None:
    report = run_backend_conformance(factory())
    assert report.ok
    assert not report.failed
    assert not report.skipped
    assert "passed" in report.summary()


def test_custom_registered_jenkinsfile_backend_passes_conformance() -> None:
    register_backend("jenkins", JenkinsfileBackend)
    try:
        instance = backend("jenkins")
        report = run_backend_conformance(instance)
        assert report.ok
        assert report.backend_kind == "jenkins"
    finally:
        unregister_backend("jenkins")


def test_conformance_report_detects_every_failure_mode() -> None:
    # Exercise CheckResult / ConformanceReport summary and strict=True/False paths.
    sample = ConformanceReport(
        backend_kind="sample",
        results=(
            CheckResult("a", True),
            CheckResult("b", True, skipped=True, detail="n/a"),
            CheckResult("c", False, detail="boom"),
        ),
    )
    assert not sample.ok
    assert len(sample.failed) == 1
    assert len(sample.skipped) == 1
    assert "[SKIP] b: n/a" in sample.summary()
    assert "[FAIL] c: boom" in sample.summary()

    # Broken backend failing metadata, determinism, leakage, honesty, and compaction.
    class _BrokenBackend:
        def __init__(
            self,
            *,
            kind: str = "broken",
            caps: frozenset[str] = frozenset(),
            support_lie: bool = False,
            support_unknown: bool = False,
            require_silent: bool = False,
            empty_render: bool = False,
            nondeterministic: bool = False,
            bad_path: bool = False,
            no_newline: bool = False,
            leak: str = "",
            accept_unsupported: bool = False,
            child_silent: bool = False,
            empty_child: bool = False,
            uncompacted_paths: bool = False,
            token_in_url: bool = False,
        ) -> None:
            self._kind = kind
            self._caps = caps
            self._support_lie = support_lie
            self._support_unknown = support_unknown
            self._require_silent = require_silent
            self._empty_render = empty_render
            self._nondeterministic = nondeterministic
            self._bad_path = bad_path
            self._no_newline = no_newline
            self._leak = leak
            self._accept_unsupported = accept_unsupported
            self._child_silent = child_silent
            self._empty_child = empty_child
            self._uncompacted_paths = uncompacted_paths
            self._token_in_url = token_in_url
            self._calls = 0

        @property
        def kind(self) -> str:
            return self._kind

        @property
        def capabilities(self) -> frozenset[str]:
            return self._caps

        def supports(self, capability: str) -> bool:
            if self._support_unknown and capability == "nonexistent_capability_xyz":
                return True
            if self._support_lie and capability == "oidc":
                return capability not in self._caps
            return capability in self._caps

        def require(self, capability: str, *, reason: str = "") -> None:
            if self._require_silent:
                return
            if capability not in self._caps:
                raise Unsupported(f"{self._kind} lacks {capability} {reason}")

        def render_child(self, workflow: WorkflowSpec) -> str:
            del workflow
            if self._empty_child:
                return ""
            if self._child_silent:
                return "ok\n"
            self.require("child_pipelines")
            return "stages: [check]\n"

        def render(self, pipeline: PipelineSpec) -> dict[str, str]:
            self._calls += 1
            if self._empty_render:
                return {}
            if not self._accept_unsupported:
                for wf in pipeline.workflows:
                    for job in wf.jobs:
                        if job.matrix and job.matrix.dynamic:
                            self.require("matrix_dynamic")
                        if job.child_trigger:
                            self.require("child_pipelines")
                        if job.pages:
                            self.require("pages_deploy")
            key = "/abs.yml" if self._bad_path else "out.yml"
            body = f"run-{self._calls}" if self._nondeterministic else "ok"
            if self._leak:
                body += "\n" + self._leak
            if self._uncompacted_paths:
                for wf in pipeline.workflows:
                    if wf.triggers and wf.triggers.push:
                        body += "\n" + "\n".join(wf.triggers.push.paths)
            if self._token_in_url:
                body += "\nls-remote extraHeader https://x-access-token:abc@host/r"
            if not self._no_newline:
                body += "\n"
            return {key: body}

    # Strict mode raises AssertionError when checks fail.
    with pytest.raises(AssertionError):
        run_backend_conformance(_BrokenBackend(kind=""))

    cases = [
        _BrokenBackend(kind=""),
        _BrokenBackend(support_lie=True),
        _BrokenBackend(support_unknown=True),
        _BrokenBackend(require_silent=True),
        _BrokenBackend(
            empty_render=True,
            caps=frozenset({"matrix_dynamic", "child_pipelines", "pages_deploy"}),
        ),
        _BrokenBackend(nondeterministic=True),
        _BrokenBackend(bad_path=True),
        _BrokenBackend(no_newline=True),
        _BrokenBackend(kind="github-actions", leak="$CI_COMMIT_BRANCH"),
        _BrokenBackend(kind="gitlab-ci", leak="${{ github.sha }}"),
        _BrokenBackend(
            kind="gitlab-ci",
            leak=(
                "job:\n  # comment\n\n  script:\n"
                "    - echo $[[ inputs.x ]]\n  stage: s\n"
                "post_gate:\n  when: always\nSAME_TOKEN: $SAME_TOKEN"
            ),
            caps=frozenset({"oidc"}),
        ),
        _BrokenBackend(kind="gitlab-ci", caps=frozenset({"oidc"})),
        _BrokenBackend(kind="github-actions", caps=frozenset({"oidc"})),
        _BrokenBackend(kind="custom", leak="${{ bad }}"),
        _BrokenBackend(accept_unsupported=True),
        _BrokenBackend(child_silent=True),
        _BrokenBackend(caps=frozenset({"child_pipelines"}), empty_child=True),
        _BrokenBackend(uncompacted_paths=True),
        _BrokenBackend(token_in_url=True),
    ]
    for broken in cases:
        rep = run_backend_conformance(broken, strict=False)
        assert not rep.ok
