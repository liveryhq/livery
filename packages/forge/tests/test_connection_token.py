"""The connection's credential is the protocol's to answer."""

from __future__ import annotations

from livery.forge import GiteaForge, GithubForge, GitlabForge
from livery.forge.testing import FakeForge


def test_an_anonymous_connection_answers_empty() -> None:
    # The fallback first: anonymous means empty, never a placeholder.
    assert FakeForge().token == ""
    assert GiteaForge("http://forge.example/api/v1", token="").token == ""


def test_every_backend_surfaces_the_resolved_credential() -> None:
    assert GiteaForge("http://forge.example/api/v1", token="t1").token == "t1"
    assert GitlabForge("http://forge.example/api/v4", token="t2").token == "t2"
    assert GithubForge("https://api.github.example", token="t3").token == "t3"
    assert FakeForge(token="t4").token == "t4"


def test_github_enterprise_never_reads_github_token(
    monkeypatch: object,
) -> None:
    """GHE uses GITHUB_ENTERPRISE_TOKEN or gh --hostname and never GITHUB_TOKEN."""
    import subprocess

    import pytest

    from livery.forge import ForgeError

    mp = monkeypatch
    assert isinstance(mp, pytest.MonkeyPatch)
    mp.setenv("GITHUB_TOKEN", "ghp_dotcom_secret")
    mp.delenv("GITHUB_ENTERPRISE_TOKEN", raising=False)

    gh_calls: list[list[str]] = []

    def fake_run(
        cmd: list[str],
        **kwargs: object,
    ) -> subprocess.CompletedProcess[str]:
        del kwargs
        gh_calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 1, "", "not logged in")

    mp.setattr("livery.forge._github.subprocess.run", fake_run)

    # github.com still reads GITHUB_TOKEN.
    assert GithubForge.connect().token == "ghp_dotcom_secret"

    # Enterprise host refuses when only GITHUB_TOKEN is set.
    with pytest.raises(ForgeError, match="GITHUB_ENTERPRISE_TOKEN"):
        GithubForge.connect(url="https://git.corp.example")
    assert gh_calls == [["gh", "auth", "token", "--hostname", "git.corp.example"]]

    # Enterprise host reads GITHUB_ENTERPRISE_TOKEN when set.
    mp.setenv("GITHUB_ENTERPRISE_TOKEN", "ghe_enterprise_secret")
    ghe = GithubForge.connect(url="https://git.corp.example")
    assert ghe.token == "ghe_enterprise_secret"

    # Enterprise host falls back to `gh auth token --hostname <host>` when env unset.
    mp.delenv("GITHUB_ENTERPRISE_TOKEN")

    def fake_run_ok(
        cmd: list[str],
        **kwargs: object,
    ) -> subprocess.CompletedProcess[str]:
        del kwargs
        gh_calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, "ghe_from_gh_cli\n", "")

    mp.setattr("livery.forge._github.subprocess.run", fake_run_ok)
    ghe_cli = GithubForge.connect(url="https://git.corp.example")
    assert ghe_cli.token == "ghe_from_gh_cli"
    assert gh_calls[-1] == ["gh", "auth", "token", "--hostname", "git.corp.example"]
