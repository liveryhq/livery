"""Behavioral unit tests covering edge paths in livery.forge._github."""

from __future__ import annotations

import importlib.util
import io
import json
import urllib.error
import urllib.request
from email.message import Message
from http.client import HTTPMessage
from typing import Any

import pytest

from livery.forge import (
    CodeownersEntry,
    ForgeError,
    GithubForge,
    RepoConfig,
    Unsupported,
)
from livery.forge._github import _is_fork_pr, _paginate_wrapped
from livery.forge._http import JsonClient


class _FakeResponse:
    def __init__(self, payload: Any, *, status: int = 200) -> None:
        if isinstance(payload, bytes):
            self._body = payload
        else:
            self._body = json.dumps(payload).encode("utf-8")
        self.status = status
        self.headers = Message()

    def read(self) -> bytes:
        return self._body


class _ScriptedOpener:
    def __init__(self, answers: list[Any]) -> None:
        self._answers = list(answers)
        self.requests: list[urllib.request.Request] = []

    def open(self, request: urllib.request.Request, /, *, timeout: float = 30.0) -> Any:
        del timeout
        self.requests.append(request)
        nxt = self._answers.pop(0)
        if isinstance(nxt, BaseException):
            raise nxt
        return nxt


def _http_error(
    url: str, status: int, detail: bytes = b"err"
) -> urllib.error.HTTPError:
    return urllib.error.HTTPError(url, status, "Err", HTTPMessage(), io.BytesIO(detail))


def test_github_paginate_wrapped_multi_page_without_total_count() -> None:
    opener = _ScriptedOpener(
        [
            _FakeResponse({"items": [{"id": 1}, {"id": 2}]}),
            _FakeResponse({"items": [{"id": 3}]}),
        ]
    )
    client = JsonClient("https://api.github.com", headers={}, opener=opener)
    items, first = _paginate_wrapped(
        client, "/items", key="items", subject="/items", per_page=2
    )
    assert [row["id"] for row in items] == [1, 2, 3]
    assert first == {"items": [{"id": 1}, {"id": 2}]}


def test_github_forge_level_edge_paths() -> None:
    api = "https://api.github.com"

    # token_provider returning empty string skips Authorization header
    anon_opener = _ScriptedOpener([_FakeResponse({"login": "anon"})])
    anon_forge = GithubForge(
        api, token="", opener=anon_opener, token_provider=lambda: ""
    )
    assert anon_forge.whoami() == "anon"
    assert anon_opener.requests[0].get_header("Authorization") is None

    # codeowners transitioning from non-empty section back to ""
    co = anon_forge.codeowners(
        (
            CodeownersEntry(path="a/**", owners=("alice",), section="Core"),
            CodeownersEntry(path="b/**", owners=("bob",), section=""),
        )
    )
    assert "# Core" in co.content and "b/** @bob" in co.content

    opener = _ScriptedOpener(
        [
            # members 500 -> re-raise
            _http_error(f"{api}/orgs/o/members", 500),
            # teams 500 -> re-raise
            _http_error(f"{api}/orgs/o/teams", 500),
            # create_repo under token's own user -> POST /user/repos
            _FakeResponse({"login": "alice"}),
            _FakeResponse({"name": "demo"}),
            # graphql returning errors array -> ForgeError
            _FakeResponse({"errors": [{"message": "forbidden"}, {"message": "nope"}]}),
        ]
    )
    forge = GithubForge(api, token="tok", opener=opener)

    with pytest.raises(ForgeError) as err_m:
        forge.members("o")
    assert err_m.value.status == 500

    with pytest.raises(ForgeError) as err_t:
        forge.teams("o")
    assert err_t.value.status == 500

    created = forge.create_repo("alice", "demo")
    assert (created.owner, created.name) == ("alice", "demo")
    assert opener.requests[-1].full_url.endswith("/user/repos")

    with pytest.raises(ForgeError, match="GraphQL refused: forbidden; nope"):
        forge.graphql("query { viewer { login } }", {})


def test_github_repository_pages_configure_and_environments(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    api = "https://api.github.com"
    opener = _ScriptedOpener(
        [
            # ensure_pages: 404 -> POST
            _http_error(f"{api}/repos/o/r/pages", 404),
            _FakeResponse({"build_type": "workflow"}),
            # ensure_pages: mismatched build_type -> PUT
            _FakeResponse({"build_type": "legacy"}),
            _FakeResponse({"build_type": "workflow"}),
            # ensure_pages: already matching -> no PUT
            _FakeResponse({"build_type": "workflow"}),
            # configure: default_branch + protected_tag_patterns (no ruleset -> POST)
            _FakeResponse({}),
            _FakeResponse([]),
            _FakeResponse({"id": 1}),
            # configure: min_approvals when get_repo is 404 -> ForgeError
            _http_error(f"{api}/repos/o/r", 404),
            # environments: skips entry without name
            _FakeResponse(
                {
                    "total_count": 2,
                    "environments": [
                        {"name": ""},
                        {
                            "name": "prod",
                            "deployment_branch_policy": {"protected_branches": True},
                        },
                    ],
                }
            ),
            # delete_environment
            _FakeResponse({}),
        ]
    )
    forge = GithubForge(api, token="tok", opener=opener)
    repo = forge.repository("o", "r")

    repo.ensure_pages(build_type="workflow")
    repo.ensure_pages(build_type="workflow")
    repo.ensure_pages(build_type="workflow")
    assert opener.requests[1].get_method() == "POST"
    assert opener.requests[3].get_method() == "PUT"

    repo.configure(RepoConfig(default_branch="trunk", protected_tag_patterns=("v*",)))
    assert opener.requests[7].get_method() == "POST"
    assert opener.requests[7].full_url.endswith("/rulesets")

    with pytest.raises(ForgeError, match="o/r does not exist"):
        repo.configure(RepoConfig(min_approvals=1))

    envs = repo.environments()
    assert len(envs) == 1 and envs[0].name == "prod" and envs[0].protected_branches_only

    repo.delete_environment("prod")
    assert opener.requests[-1].get_method() == "DELETE"

    # Missing PyNaCl declines secrets and environment_secrets
    monkeypatch.setattr(importlib.util, "find_spec", lambda _name: None)
    with pytest.raises(Unsupported, match="ci_secrets"):
        repo.configure(RepoConfig(secrets={"K": "V"}))
    with pytest.raises(Unsupported, match="ci_secrets"):
        repo.configure(RepoConfig(environment_secrets={"prod": {"K": "V"}}))


def test_github_is_fork_pr_branches() -> None:
    assert (
        _is_fork_pr(
            {"repo": {"full_name": "a/r"}},
            {"repo": {"full_name": "b/r"}},
        )
        is True
    )
    assert (
        _is_fork_pr(
            {"repo": {"full_name": "a/r"}},
            {"repo": {"full_name": "A/R"}},
        )
        is False
    )
    assert _is_fork_pr({"repo": {}}, {"repo": {}}) is False
    assert _is_fork_pr({"label": "fork:feat"}, {"label": "orig:main"}) is True
    assert _is_fork_pr({"label": "orig:feat"}, {"label": "orig:main"}) is False


def test_github_pr_checks_releases_and_issues_edges(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    api = "https://api.github.com"
    opener = _ScriptedOpener(
        [
            # find_by_head skips PR whose owner/label don't match head_repo
            _FakeResponse(
                [
                    {
                        "number": 5,
                        "head": {
                            "ref": "feat",
                            "label": "other:feat",
                            "repo": {"owner": {"login": "other"}},
                        },
                    }
                ]
            ),
            # update_body
            _FakeResponse({}),
            # arm -> _node_id 404
            _http_error(f"{api}/repos/o/r/pulls/999", 404),
            # arm when already armed -> disables then enables
            _FakeResponse({"node_id": "PR_1"}),
            _FakeResponse({"state": "open", "auto_merge": {"enabled": True}}),
            _FakeResponse({"data": {"disablePullRequestAutoMerge": {}}}),
            _FakeResponse({"data": {"enablePullRequestAutoMerge": {}}}),
            # is_armed 404
            _http_error(f"{api}/repos/o/r/pulls/999", 404),
            # reviews with PENDING (ignored) and APPROVED
            _FakeResponse(
                [
                    {"user": {"login": "a"}, "state": "PENDING"},
                    {"user": {"login": "b"}, "state": "APPROVED"},
                ]
            ),
            # label_applied_at skips matching event with empty created_at
            _FakeResponse(
                [
                    {
                        "event": "labeled",
                        "label": {"name": "ci:queued"},
                        "created_at": "",
                    }
                ]
            ),
            # checks.status: success commit status only (1862->1866)
            _FakeResponse({"state": "success", "statuses": [{"state": "success"}]}),
            _FakeResponse({"total_count": 0, "check_runs": []}),
            # checks.status: failure commit status + in_progress check_run (1868->1866)
            _FakeResponse({"state": "failure", "statuses": [{"state": "failure"}]}),
            _FakeResponse(
                {
                    "total_count": 1,
                    "check_runs": [{"id": 1, "name": "ci", "status": "in_progress"}],
                }
            ),
            # job_log: 404 re-raises, then 200 direct text returns body
            _http_error(f"{api}/repos/o/r/actions/jobs/1/logs", 404),
            _FakeResponse(b"direct log line\n"),
            # cancel_run: 502 retried then succeeds; then 3x 502 raises
            _http_error(f"{api}/repos/o/r/actions/runs/1/cancel", 502),
            _FakeResponse(b""),
            _http_error(f"{api}/repos/o/r/actions/runs/1/cancel", 502),
            _http_error(f"{api}/repos/o/r/actions/runs/1/cancel", 502),
            _http_error(f"{api}/repos/o/r/actions/runs/1/cancel", 502),
            # release.upload_asset success path
            _FakeResponse({"id": 7, "tag_name": "v1", "name": "v1"}),
            _FakeResponse([]),
            _FakeResponse(
                {
                    "name": "a.txt",
                    "browser_download_url": "https://github.com/dl/a.txt",
                    "size": 2,
                }
            ),
            # release.download_asset missing after seeing another asset
            _FakeResponse({"id": 7, "tag_name": "v1", "name": "v1"}),
            _FakeResponse([{"id": 9, "name": "other.txt"}]),
            # release.assets missing release -> 404
            _http_error(f"{api}/repos/o/r/releases/tags/v404", 404),
            # issue.unassign missing -> 404
            _http_error(f"{api}/repos/o/r/issues/999", 404),
            # issue.reopen missing -> 404, then existing -> PATCH
            _http_error(f"{api}/repos/o/r/issues/999", 404),
            _FakeResponse({"number": 3, "state": "closed", "title": "t"}),
            _FakeResponse({}),
        ]
    )
    forge = GithubForge(api, token="tok", opener=opener)
    repo = forge.repository("o", "r")

    assert repo.pr.find_by_head("feat", head_repo="fork-owner") is None
    repo.pr.update_body(1, "body text")

    with pytest.raises(ForgeError, match="no pull request 999"):
        repo.pr.arm(999, title="t")

    repo.pr.arm(1, title="t")
    with pytest.raises(ForgeError, match="no pull request 999"):
        repo.pr.is_armed(999)

    reviews = repo.pr.reviews(1)
    assert [(r.author, r.state) for r in reviews] == [("b", "approved")]
    assert repo.pr.label_applied_at(1, "ci:queued") == ""

    assert repo.checks.status("a" * 40).state == "success"
    assert repo.checks.status("b" * 40).state == "failure"

    with pytest.raises(ForgeError) as log_err:
        repo.checks.job_log(1)
    assert log_err.value.status == 404
    assert repo.checks.job_log(1) == "direct log line\n"

    sleeps: list[float] = []
    monkeypatch.setattr("livery.forge._github.time.sleep", sleeps.append)
    repo.checks.cancel_run(1)
    assert sleeps == [1]
    with pytest.raises(ForgeError) as cancel_err:
        repo.checks.cancel_run(1)
    assert cancel_err.value.status == 502
    assert sleeps == [1, 1, 2]

    asset = repo.release.upload_asset("v1", "a.txt", b"hi", content_type="text/plain")
    assert asset.name == "a.txt"
    with pytest.raises(ForgeError, match=r"no asset named missing\.txt"):
        repo.release.download_asset("v1", "missing.txt")
    with pytest.raises(ForgeError, match="has no release"):
        repo.release.assets("v404")

    before = len(opener.requests)
    repo.issue.update(1)
    assert len(opener.requests) == before

    with pytest.raises(ForgeError, match="no issue 999"):
        repo.issue.unassign(999)
    with pytest.raises(ForgeError, match="no issue 999"):
        repo.issue.reopen(999)
    repo.issue.reopen(3)
    assert opener.requests[-1].get_method() == "PATCH"
