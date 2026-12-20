"""Behavioral unit tests covering edge paths in livery.forge._gitlab."""

from __future__ import annotations

import io
import json
import urllib.error
import urllib.request
from email.message import Message
from http.client import HTTPMessage
from typing import Any

import pytest

from livery.forge import (
    ForgeError,
    GitlabForge,
    RepoConfig,
    Unsupported,
    gitlab_configured_host,
    gitlab_is_configured_host,
)
from livery.forge._gitlab import _inject_oauth_token, _resolve_token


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


def test_gitlab_helpers_host_token_and_oauth_injection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GITLAB_URL", "https://GitLab.Example.com/")
    assert gitlab_configured_host() == "gitlab.example.com"
    assert gitlab_is_configured_host("GITLAB.EXAMPLE.COM") is True
    assert gitlab_is_configured_host("other.example") is False
    assert gitlab_is_configured_host("") is False

    monkeypatch.delenv("GITLAB_TOKEN", raising=False)
    assert _resolve_token("not-a-url-with-netloc") == ""

    assert (
        _inject_oauth_token("https://user@host.example/repo.git", "tok")
        == "https://user@host.example/repo.git"
    )
    assert _inject_oauth_token("relative/path.git", "tok") == "relative/path.git"


def test_gitlab_forge_and_admin_edge_paths(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    api = "https://gl.example/api/v4"
    monkeypatch.setattr("livery.forge._gitlab.time.sleep", lambda _s: None)

    opener = _ScriptedOpener(
        [
            # _probe_min_approvals with empty projects list -> False
            _FakeResponse([]),
            # members 500 -> re-raise
            _http_error(f"{api}/groups/o/members", 500),
            # teams 500 -> re-raise
            _http_error(f"{api}/groups/o/subgroups", 500),
            # create_repo under own user with /application/settings returning 0
            _FakeResponse({"username": "alice"}),
            _FakeResponse({"default_branch": "main"}),
            _FakeResponse({"default_branch_protection": 0}),
            # _namespace_id skipping non-matching full_path before match
            _FakeResponse(
                [
                    {"id": 1, "full_path": "other"},
                    {"id": 2, "full_path": "grp/sub"},
                ]
            ),
            # get_repo: 500 -> re-raise, 404 -> None, mismatched path -> None
            _http_error(f"{api}/projects/o%2Fr", 500),
            _http_error(f"{api}/projects/o%2Fr", 404),
            _FakeResponse({"path_with_namespace": "o/r-deleted-1"}),
            # delete_repo 500 -> re-raise
            _http_error(f"{api}/projects/o%2Fr", 500),
            # fork_repo with into="dest" and poll returning 404 -> break
            _FakeResponse(
                {
                    "namespace": {"full_path": "dest"},
                    "path": "r",
                    "import_status": "started",
                }
            ),
            _http_error(f"{api}/projects/dest%2Fr", 404),
            # admin.ensure_org subgroup creation ("parent/child")
            _http_error(f"{api}/groups/parent%2Fchild", 404),
            _FakeResponse([{"id": 11, "full_path": "parent"}]),
            _FakeResponse({"id": 12}),
            # admin.ensure_org already matching visibility -> no PUT
            _FakeResponse({"id": 12, "visibility": "public"}),
            # admin.ensure_user already exists -> early return
            _FakeResponse([{"id": 5, "username": "alice"}]),
            # admin.ensure_org_member skips non-matching user then 500 re-raises
            _FakeResponse(
                [{"id": 4, "username": "alice2"}, {"id": 5, "username": "alice"}]
            ),
            _http_error(f"{api}/groups/grp/members", 500),
            # admin.create_token skips non-matching user
            _FakeResponse(
                [{"id": 4, "username": "alice2"}, {"id": 5, "username": "alice"}]
            ),
            _FakeResponse({"token": "glpat-xyz"}),
            # admin.import_repo poll 404 -> breaks while scheduled -> raises
            _FakeResponse({"username": "alice"}),
            _FakeResponse({"import_status": "scheduled"}),
            _http_error(f"{api}/projects/alice%2Fimp", 404),
            # admin.list_packages 500 -> re-raise
            _http_error(f"{api}/projects/o%2Fr/packages", 500),
            # admin.delete_package_version 500 -> re-raise
            _http_error(f"{api}/projects/o%2Fr/packages", 500),
            # admin.delete_package_version non-matching row + 404 on DELETE
            _FakeResponse(
                [
                    {"id": 1, "name": "other", "version": "1.0"},
                    {"id": 2, "name": "pkg", "version": "1.0"},
                ]
            ),
            _http_error(f"{api}/projects/o%2Fr/packages/2", 404),
        ]
    )
    forge = GitlabForge(api, token="tok", opener=opener)

    assert forge.supports("min_approvals") is False
    assert forge.codeowners(()).content == ""

    with pytest.raises(ForgeError) as err_m:
        forge.members("o")
    assert err_m.value.status == 500

    with pytest.raises(ForgeError) as err_t:
        forge.teams("o")
    assert err_t.value.status == 500

    created = forge.create_repo("alice", "demo")
    assert (created.owner, created.name) == ("alice", "demo")
    assert forge._namespace_id("grp/sub") == 2

    with pytest.raises(ForgeError) as err_g:
        forge.get_repo("o", "r")
    assert err_g.value.status == 500
    assert forge.get_repo("o", "r") is None
    assert forge.get_repo("o", "r") is None

    with pytest.raises(ForgeError) as err_d:
        forge.delete_repo("o", "r")
    assert err_d.value.status == 500

    forked = forge.fork_repo("o", "r", into="dest")
    assert (forked.owner, forked.name) == ("dest", "r")

    forge.admin.ensure_org("parent/child", visibility="private")
    forge.admin.ensure_org("parent/child", visibility="public")
    forge.admin.ensure_user("alice", "a@example.invalid", "pw")

    with pytest.raises(ForgeError) as err_mem:
        forge.admin.ensure_org_member("grp", "alice")
    assert err_mem.value.status == 500

    assert forge.admin.create_token("alice", "t") == "glpat-xyz"

    with pytest.raises(ForgeError, match="did not finish within 120s"):
        forge.admin.import_repo("alice", "imp", "https://src.invalid/r.git")

    with pytest.raises(ForgeError) as err_lp:
        forge.admin.list_packages("o", repo="r")
    assert err_lp.value.status == 500

    with pytest.raises(ForgeError) as err_dp:
        forge.admin.delete_package_version("o", "python", "pkg", "1.0", repo="r")
    assert err_dp.value.status == 500

    assert (
        forge.admin.delete_package_version("o", "python", "pkg", "1.0", repo="r")
        is False
    )


def test_gitlab_repository_configure_approvals_and_misc() -> None:
    api = "https://gl.example/api/v4"
    opener = _ScriptedOpener(
        [
            # configure default_branch + require_pipeline_success + protected tags
            _FakeResponse({}),
            _FakeResponse([{"name": "v*"}, "non-dict"]),
            _FakeResponse({"name": "rel/*"}),
            # configure require_codeowner_review when get_repo returns 404 -> ForgeError
            _http_error(f"{api}/projects/o%2Fr", 404),
            # configure require_codeowner_review on protected branch (False -> PATCH)
            _FakeResponse(
                {
                    "path_with_namespace": "o/r",
                    "default_branch": "main",
                    "visibility": "private",
                }
            ),
            _FakeResponse({"name": "main", "code_owner_approval_required": False}),
            _FakeResponse({"name": "main", "code_owner_approval_required": True}),
        ]
    )
    forge = GitlabForge(api, token="tok", opener=opener)
    forge._min_approvals = True
    repo = forge.repository("o", "r")

    with pytest.raises(Unsupported, match="pages_config"):
        repo.ensure_pages()
    repo.delete_environment("env")
    assert repo.default_workflow_permissions() == ""

    repo.configure(
        RepoConfig(
            default_branch="trunk",
            require_pipeline_success=True,
            protected_tag_patterns=("v*", "rel/*"),
        )
    )
    assert isinstance(opener.requests[0].data, bytes)
    assert json.loads(opener.requests[0].data) == {
        "default_branch": "trunk",
        "only_allow_merge_if_pipeline_succeeds": True,
    }

    with pytest.raises(ForgeError, match="o/r does not exist"):
        repo.configure(RepoConfig(require_codeowner_review=True))

    repo.configure(RepoConfig(require_codeowner_review=True))
    assert opener.requests[-1].get_method() == "PATCH"


def test_gitlab_pr_checks_releases_and_issues_edges() -> None:
    api = "https://gl.example/api/v4"
    opener = _ScriptedOpener(
        [
            # find_by_head_sha miss after iterating non-matching MR
            _FakeResponse([{"iid": 1, "sha": "1" * 40, "state": "opened"}]),
            # pr.list(state="open") filters out mismatched state returned by server
            _FakeResponse([{"iid": 1, "state": "closed"}]),
            _FakeResponse([]),
            # pr.update_body
            _FakeResponse({}),
            # pr.merge_now missing MR when expected_head="" -> 404
            _http_error(f"{api}/projects/o%2Fr/merge_requests/999", 404),
            # pr.merge_now 405 on unmerged MR -> re-raises 405
            _FakeResponse({"iid": 1, "state": "opened", "sha": "a" * 40}),
            _FakeResponse({"remove_source_branch_after_merge": False}),
            _http_error(f"{api}/projects/o%2Fr/merge_requests/1/merge", 405),
            _FakeResponse({"iid": 1, "state": "opened", "sha": "a" * 40}),
            # pr.arm missing MR -> 404
            _http_error(f"{api}/projects/o%2Fr/merge_requests/999", 404),
            # pr.is_armed missing MR -> 404
            _http_error(f"{api}/projects/o%2Fr/merge_requests/999", 404),
            # pr.reviews: 404 -> (), then 200 with valid + empty username
            _http_error(f"{api}/projects/o%2Fr/merge_requests/1/approvals", 404),
            _FakeResponse(
                {
                    "approved_by": [
                        {"user": {"username": "alice"}},
                        {"user": {}},
                    ]
                }
            ),
            # pr.schedule_events skips unmapped resource_state_events state
            _FakeResponse([]),
            _FakeResponse(
                [
                    {"state": "locked", "created_at": "2026-01-01T00:00:00Z"},
                    {
                        "state": "merged",
                        "user": {"username": "alice"},
                        "created_at": "2026-01-01T00:01:00Z",
                    },
                ]
            ),
            # pr.label_applied_at skips matching event with empty created_at
            _FakeResponse(
                [
                    {
                        "action": "add",
                        "label": {"name": "ci:queued"},
                        "created_at": "",
                    }
                ]
            ),
            # checks.runs(event="workflow_dispatch") skips non-matching source
            _FakeResponse(
                [
                    {"id": 1, "source": "push", "status": "success", "sha": "a" * 40},
                    {"id": 2, "source": "api", "status": "success", "sha": "a" * 40},
                ]
            ),
            # checks.cancel_run missing pipeline -> _pipeline 404
            _http_error(f"{api}/projects/o%2Fr/pipelines/999", 404),
            # release.create(prerelease=True)
            _FakeResponse(
                {
                    "tag_name": "v1.0.0-rc1",
                    "name": "rc1",
                    "description": "notes",
                    "_links": {"self": "https://gl.example/o/r/-/releases/v1.0.0-rc1"},
                }
            ),
            # release.upload_asset duplicate -> 409
            _FakeResponse({"tag_name": "v1", "name": "v1"}),
            _FakeResponse({"tag_name": "v1", "name": "v1"}),
            _FakeResponse([{"name": "dup.txt", "url": "https://gl.example/dup"}]),
            # release.upload_asset fresh -> multipart + asset link POST
            _FakeResponse({"tag_name": "v1", "name": "v1"}),
            _FakeResponse({"tag_name": "v1", "name": "v1"}),
            _FakeResponse([]),
            _FakeResponse({"full_path": "/uploads/abc/ok.txt"}),
            _FakeResponse(
                {"name": "ok.txt", "direct_asset_url": "https://gl.example/ok.txt"}
            ),
            # release.download_asset missing after seeing another asset
            _FakeResponse({"tag_name": "v1", "name": "v1"}),
            _FakeResponse([{"name": "other.txt", "url": "https://gl.example/other"}]),
            # release.assets missing release -> 404
            _http_error(f"{api}/projects/o%2Fr/releases/v404", 404),
            # issue.create with assignee skips non-matching user in _user_id
            _FakeResponse(
                [{"id": 1, "username": "alice2"}, {"id": 2, "username": "alice"}]
            ),
            _FakeResponse({"iid": 7, "title": "t", "state": "opened"}),
            # issue.unassign missing -> 404
            _http_error(f"{api}/projects/o%2Fr/issues/999", 404),
        ]
    )
    forge = GitlabForge(api, token="tok", opener=opener)
    repo = forge.repository("o", "r")

    assert repo.pr.find_by_head_sha("2" * 40) is None
    assert repo.pr.list(state="open") == ()
    repo.pr.update_body(1, "new description")

    with pytest.raises(ForgeError, match="merge request 999 does not exist"):
        repo.pr.merge_now(999, title="t")

    with pytest.raises(ForgeError) as err_405:
        repo.pr.merge_now(1, title="t")
    assert err_405.value.status == 405

    with pytest.raises(ForgeError, match="merge request 999 does not exist"):
        repo.pr.arm(999, title="t")
    with pytest.raises(ForgeError, match="no merge request 999"):
        repo.pr.is_armed(999)

    assert repo.pr.reviews(1) == ()
    revs = repo.pr.reviews(1)
    assert [(r.author, r.state) for r in revs] == [("alice", "approved")]

    events = repo.pr.schedule_events(1)
    assert len(events) == 1 and events[0].kind == "merged"

    assert repo.pr.label_applied_at(1, "ci:queued") == ""

    runs = repo.checks.runs(event="workflow_dispatch")
    assert [r.id for r in runs] == [2]

    with pytest.raises(ForgeError, match="no pipeline 999"):
        repo.checks.cancel_run(999)

    rel = repo.release.create("v1.0.0-rc1", name="rc1", prerelease=True)
    assert rel.prerelease is True

    with pytest.raises(ForgeError) as err_dup:
        repo.release.upload_asset("v1", "dup.txt", b"x")
    assert err_dup.value.status == 409

    uploaded = repo.release.upload_asset("v1", "ok.txt", b"abc")
    assert uploaded.name == "ok.txt" and uploaded.size == 3

    with pytest.raises(ForgeError, match=r"no asset named absent\.txt"):
        repo.release.download_asset("v1", "absent.txt")
    with pytest.raises(ForgeError, match="has no release"):
        repo.release.assets("v404")

    issue = repo.issue.create("t", assignee="alice")
    assert issue.number == 7

    before = len(opener.requests)
    repo.issue.update(7)
    assert len(opener.requests) == before

    with pytest.raises(ForgeError, match="no issue 999"):
        repo.issue.unassign(999)


def test_gitlab_bridge_job_log_serves_diagnostic_without_404() -> None:
    """Surfaced bridge records return diagnostic text without /jobs/:id/trace."""
    api = "https://gl.example/api/v4"
    opener = _ScriptedOpener(
        [
            # pipeline 9 jobs
            _FakeResponse([{"id": 7, "name": "plan", "status": "success"}]),
            # pipeline 9 bridges: pending without child + failed with empty child 10
            _FakeResponse(
                [
                    {
                        "id": 8,
                        "name": "ci-child-pending",
                        "status": "pending",
                        "downstream_pipeline": None,
                    },
                    {
                        "id": 9,
                        "name": "ci-child",
                        "status": "failed",
                        "failure_reason": "unknown_failure",
                        "downstream_pipeline": {"id": 10, "status": "failed"},
                    },
                ]
            ),
            # child pipeline 10 jobs -> empty (config_error before jobs materialized)
            _FakeResponse([]),
            # job 7 trace -> real trace endpoint
            _FakeResponse(b"plan succeeded\n"),
        ]
    )
    forge = GitlabForge(api, token="tok", opener=opener)
    repo = forge.repository("o", "r")
    jobs = repo.checks.jobs(9)
    assert [j.id for j in jobs] == [7, 8, 9]
    assert (
        repo.checks.job_log(8)
        == "bridge ci-child-pending: status=pending failure_reason=none\n"
    )
    assert (
        repo.checks.job_log(9) == "bridge ci-child: status=failed"
        " failure_reason=unknown_failure downstream_pipeline=10\n"
    )
    assert repo.checks.job_log(7) == "plan succeeded\n"
