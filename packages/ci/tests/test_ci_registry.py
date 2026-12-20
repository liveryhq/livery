"""Unit tests for the open CI backend registry."""

from __future__ import annotations

import pytest

from livery.ci import (
    DEFAULT_BACKENDS,
    CIError,
    GiteaActions,
    GithubActions,
    GitlabCI,
    PipelineSpec,
    Unsupported,
    WorkflowSpec,
    backend,
    default_backend,
    register_backend,
    registered_backends,
    unregister_backend,
)


class _DummyBackend:
    @property
    def kind(self) -> str:
        return "dummy"

    @property
    def capabilities(self) -> frozenset[str]:
        return frozenset()

    def supports(self, capability: str) -> bool:
        return capability in self.capabilities

    def require(self, capability: str, *, reason: str = "") -> None:
        raise Unsupported(f"dummy lacks {capability} ({reason})")

    def render(self, pipeline: PipelineSpec) -> dict[str, str]:
        del pipeline
        return {"Dummyfile": "ok\n"}

    def render_child(self, workflow: WorkflowSpec) -> str:
        del workflow
        raise Unsupported("dummy lacks child_pipelines")


def test_builtin_backends_and_defaults() -> None:
    assert DEFAULT_BACKENDS == {
        "github": "github-actions",
        "gitea": "gitea-actions",
        "gitlab": "gitlab-ci",
    }
    assert set(registered_backends()) >= {
        "github-actions",
        "gitea-actions",
        "gitlab-ci",
    }
    assert isinstance(backend("github-actions"), GithubActions)
    assert isinstance(backend("gitea-actions"), GiteaActions)
    assert isinstance(backend("gitlab-ci"), GitlabCI)
    assert isinstance(default_backend("github"), GithubActions)
    assert isinstance(default_backend("gitea"), GiteaActions)
    assert isinstance(default_backend("gitlab"), GitlabCI)


def test_unknown_backend_and_forge_raise_ci_error() -> None:
    with pytest.raises(CIError, match="unknown CI backend"):
        backend("no-such-backend")
    with pytest.raises(CIError, match="unknown repository forge kind"):
        default_backend("bitbucket")


def test_register_override_and_unregister_lifecycle() -> None:
    with pytest.raises(CIError, match="non-empty"):
        register_backend("   ", _DummyBackend)
    with pytest.raises(CIError, match="built-in"):
        unregister_backend("github-actions")
    with pytest.raises(CIError, match="not registered"):
        unregister_backend("never-registered")

    register_backend("dummy", _DummyBackend)
    try:
        assert "dummy" in registered_backends()
        assert backend("dummy").kind == "dummy"
        with pytest.raises(CIError, match="already registered"):
            register_backend("dummy", _DummyBackend)
        register_backend("dummy", _DummyBackend, replace=True)
        assert backend("dummy").kind == "dummy"
    finally:
        unregister_backend("dummy")
    assert "dummy" not in registered_backends()


def test_builtin_backend_capabilities_remain_disjoint_by_host_family() -> None:
    gh = backend("github-actions")
    gt = backend("gitea-actions")
    gl = backend("gitlab-ci")
    assert gh.supports("matrix_dynamic")
    assert gt.supports("matrix_dynamic")
    assert not gt.supports("permissions")
    assert not gt.supports("environments")
    assert gl.supports("child_pipelines")
    assert not gh.supports("child_pipelines")
