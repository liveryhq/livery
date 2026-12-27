"""Behavioral unit tests covering edge paths in livery.forge._gitea."""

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
    CodeownersEntry,
    ForgeError,
    GiteaForge,
    RepoConfig,
    Unsupported,
    gitea_configured_host,
    gitea_is_configured_host,
)
from livery.forge._gitea import _is_fork_pr, _version_pair, _when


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


def test_gitea_helpers_host_version_when_and_codeowners(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GITEA_URL", "https://Git.Example.com/")
    assert gitea_configured_host() == "git.example.com"
    assert gitea_is_configured_host("GIT.EXAMPLE.COM") is True
    assert gitea_is_configured_host("other.example.com") is False
    assert gitea_is_configured_host("") is False

    assert _version_pair("not-a-version") == (0, 0)
    assert _when("not-iso-date") == "not-iso-date"

    forge = GiteaForge(
        "https://git.example/api/v1", token="tok", opener=_ScriptedOpener([])
    )
    assert forge.codeowners(()).content == ""
    co = forge.codeowners(
        (
            CodeownersEntry(path="a/**", owners=("alice",), section="Core"),
            CodeownersEntry(path="b/**", owners=("bob",), section=""),
        )
    )
    assert "# Core" in co.content and "b/** @bob" in co.content


def test_gitea_forge_and_admin_edge_paths() -> None:
    base = "https://git.example/api/v1"
    opener = _ScriptedOpener(
        [
            # members 500 -> re-raise
            _http_error(f"{base}/orgs/o/members", 500),
            # teams 500 -> re-raise
            _http_error(f"{base}/orgs/o/teams", 500),
            # create_repo under user (org 404, whoami matches, POST /user/repos)
            _http_error(f"{base}/orgs/alice", 404),
            _FakeResponse({"login": "alice"}),
            _FakeResponse({"name": "demo"}),
            # fork_repo into another org (whoami != into)
            _FakeResponse({"login": "alice"}),
            _FakeResponse({"owner": {"login": "dest-org"}, "name": "demo"}),
            # admin.ensure_org already matching visibility -> no PATCH
            _FakeResponse({"username": "my-org", "visibility": "public"}),
            # admin.ensure_user non-admin -> POST only, no PATCH
            _http_error(f"{base}/users/bob", 404),
            _FakeResponse({"username": "bob"}),
            # admin.ensure_org_member falls back to first team when no Owners team
            _FakeResponse([{"id": 7, "name": "Developers"}]),
            _FakeResponse({}),
            # admin.import_repo without auth_token
            _FakeResponse({"name": "imported"}),
            # admin.list_packages 500 -> re-raise
            _http_error(f"{base}/packages/o", 500),
        ]
    )
    forge = GiteaForge(base, token="tok", opener=opener)

    with pytest.raises(ForgeError) as err_m:
        forge.members("o")
    assert err_m.value.status == 500

    with pytest.raises(ForgeError) as err_t:
        forge.teams("o")
    assert err_t.value.status == 500

    created = forge.create_repo("alice", "demo")
    assert (created.owner, created.name) == ("alice", "demo")

    forked = forge.fork_repo("alice", "demo", into="dest-org")
    assert (forked.owner, forked.name) == ("dest-org", "demo")
    fork_req = opener.requests[-1]
    assert isinstance(fork_req.data, bytes)
    assert json.loads(fork_req.data) == {"organization": "dest-org"}

    forge.admin.ensure_org("my-org", visibility="public")
    forge.admin.ensure_user("bob", "bob@example.invalid", "pw", admin=False)
    forge.admin.ensure_org_member("my-org", "bob")
    assert opener.requests[-1].full_url.endswith("/teams/7/members/bob")

    imported = forge.admin.import_repo(
        "my-org", "imported", "https://src.invalid/r.git"
    )
    assert imported.name == "imported"
    import_req = opener.requests[-1]
    assert isinstance(import_req.data, bytes)
    assert "auth_token" not in json.loads(import_req.data)

    with pytest.raises(ForgeError) as err_p:
        forge.admin.list_packages("o")
    assert err_p.value.status == 500


def test_gitea_repository_configure_and_misc_edges() -> None:
    base = "https://git.example/api/v1"
    opener = _ScriptedOpener(
        [
            # configure default_branch + protected_tag_patterns (1 existing, 1 new)
            _FakeResponse({}),
            _FakeResponse([{"name_pattern": "v*"}, "non-dict"]),
            _FakeResponse({"login": "bot"}),
            _FakeResponse({}),
            # configure min_approvals when get_repo returns 404 -> ForgeError
            _http_error(f"{base}/repos/o/r", 404),
        ]
    )
    forge = GiteaForge(base, token="tok", opener=opener)
    repo = forge.repository("o", "r")

    with pytest.raises(Unsupported, match="pages_config"):
        repo.ensure_pages()

    repo.delete_environment("govern")
    assert repo.default_workflow_permissions() == ""

    repo.configure(
        RepoConfig(
            default_branch="trunk",
            protected_tag_patterns=("v*", "rel/*"),
        )
    )
    assert isinstance(opener.requests[0].data, bytes)
    assert json.loads(opener.requests[0].data) == {"default_branch": "trunk"}
    assert isinstance(opener.requests[3].data, bytes)
    assert json.loads(opener.requests[3].data)["name_pattern"] == "rel/*"

    with pytest.raises(ForgeError, match="o/r does not exist"):
        repo.configure(RepoConfig(min_approvals=1))


def test_gitea_protect_tags_reconciles_whitelist_and_preserves_teams() -> None:
    opener = _ScriptedOpener(
        [
            # GET existing tag_protections (one missing admin, one already complete)
            _FakeResponse(
                [
                    {
                        "id": 19,
                        "name_pattern": "packages/*/v*",
                        "whitelist_usernames": ["owner"],
                        "whitelist_teams": ["Owners"],
                    },
                    {
                        "id": 20,
                        "name_pattern": "packages/*/*/v*",
                        "whitelist_usernames": ["owner", "gitea", "bot"],
                    },
                    {
                        "id": 21,
                        "name_pattern": "alt/*",
                        "whitelist_usernames": ["owner"],
                    },
                ]
            ),
            # whoami
            _FakeResponse({"login": "gitea"}),
            # PATCH rule 19 (rule 20 is already complete)
            _FakeResponse({}),
            # PATCH rule 21 (no whitelist_teams)
            _FakeResponse({}),
            # POST rule rel/*
            _FakeResponse({}),
        ]
    )
    forge = GiteaForge("https://git.example/api/v1", token="tok", opener=opener)
    repo = forge.repository("o", "r")
    repo.configure(
        RepoConfig(
            protected_tag_patterns=(
                "packages/*/v*",
                "packages/*/*/v*",
                "alt/*",
                "rel/*",
            ),
            protected_tag_users=("owner", "bot"),
        )
    )
    assert len(opener.requests) == 5
    patch_req = opener.requests[2]
    assert patch_req.get_method() == "PATCH"
    assert patch_req.full_url.endswith("/tag_protections/19")
    assert isinstance(patch_req.data, bytes)
    assert json.loads(patch_req.data) == {
        "whitelist_usernames": ["owner", "gitea", "bot"],
        "whitelist_teams": ["Owners"],
    }
    patch_no_teams = opener.requests[3]
    assert patch_no_teams.get_method() == "PATCH"
    assert patch_no_teams.full_url.endswith("/tag_protections/21")
    assert isinstance(patch_no_teams.data, bytes)
    assert json.loads(patch_no_teams.data) == {
        "whitelist_usernames": ["owner", "gitea", "bot"],
    }
    post_req = opener.requests[4]
    assert post_req.get_method() == "POST"
    assert isinstance(post_req.data, bytes)
    assert json.loads(post_req.data) == {
        "name_pattern": "rel/*",
        "whitelist_usernames": ["gitea", "owner", "bot"],
    }


def test_gitea_is_fork_pr_all_branches() -> None:
    assert _is_fork_pr({"repo": {"id": 1}}, {"repo": {"id": 2}}) is True
    assert _is_fork_pr({"repo": {"id": 1}}, {"repo": {"id": 1}}) is False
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
    assert _is_fork_pr({"repo": None}, {"repo": {"id": 1}}) is True
    assert _is_fork_pr({"repo": {}}, {"repo": {}}) is False
    assert _is_fork_pr({"label": "fork:feat"}, {"label": "orig:main"}) is True
    assert _is_fork_pr({"label": "orig:feat"}, {"label": "orig:main"}) is False


def test_gitea_pr_release_issue_and_variable_edges() -> None:
    base = "https://git.example/api/v1"
    opener = _ScriptedOpener(
        [
            # find_by_head_sha miss after iterating a non-matching PR
            _FakeResponse([{"number": 1, "head": {"sha": "1" * 40}}]),
            # update_body
            _FakeResponse({}),
            # reviews with APPROVED, REQUEST_CHANGES, COMMENT, PENDING, missing user
            _FakeResponse(
                [
                    {"user": {"login": "a"}, "state": "APPROVED"},
                    {"user": {"login": "b"}, "state": "REQUEST_CHANGES"},
                    {"user": {"login": "c"}, "state": "COMMENT"},
                    {"user": {"login": "d"}, "state": "PENDING"},
                    {"user": {}, "state": "APPROVED"},
                ]
            ),
            # schedule_events skips unmapped timeline events
            _FakeResponse(
                [
                    {"type": "comment", "user": {"login": "a"}},
                    {
                        "type": "pull_scheduled_merge",
                        "user": {"login": "a"},
                        "created_at": "2026-01-01T00:00:00Z",
                    },
                ]
            ),
            # label_applied_at skips matching label event with epoch created_at
            _FakeResponse(
                [
                    {
                        "type": "label",
                        "body": "added",
                        "label": {"name": "ci:queued"},
                        "created_at": "1970-01-01T00:00:00Z",
                    }
                ]
            ),
            # release.upload_asset duplicate -> 409
            _FakeResponse({"id": 10, "tag_name": "v1", "name": "v1"}),
            _FakeResponse({"id": 10, "tag_name": "v1", "name": "v1"}),
            _FakeResponse(
                [{"name": "dup.txt", "browser_download_url": "u", "size": 1}]
            ),
            # release.upload_asset fresh -> multipart upload
            _FakeResponse({"id": 10, "tag_name": "v1", "name": "v1"}),
            _FakeResponse({"id": 10, "tag_name": "v1", "name": "v1"}),
            _FakeResponse([]),
            _FakeResponse(
                {
                    "name": "ok.txt",
                    "browser_download_url": f"{base}/dl/ok.txt",
                    "size": 3,
                }
            ),
            # release.download_asset missing after seeing another asset
            _FakeResponse({"id": 10, "tag_name": "v1", "name": "v1"}),
            _FakeResponse(
                [{"name": "other.txt", "browser_download_url": "u", "size": 1}]
            ),
            # release.assets missing release -> 404
            _http_error(f"{base}/repos/o/r/releases/tags/v404", 404),
            # issue.unassign missing issue -> 404
            _http_error(f"{base}/repos/o/r/issues/999", 404),
            # variables.get fallback to "value" when "data" is absent
            _FakeResponse({"name": "K", "value": "fallback-val"}),
        ]
    )
    forge = GiteaForge(base, token="tok", opener=opener)
    repo = forge.repository("o", "r")

    assert repo.pr.find_by_head_sha("2" * 40) is None
    repo.pr.update_body(1, "new body")

    reviews = repo.pr.reviews(1)
    assert [(r.author, r.state) for r in reviews] == [
        ("a", "approved"),
        ("b", "changes_requested"),
        ("c", "commented"),
    ]

    events = repo.pr.schedule_events(1)
    assert len(events) == 1 and events[0].kind == "scheduled"

    assert repo.pr.label_applied_at(1, "ci:queued") == ""

    with pytest.raises(ForgeError) as dup_err:
        repo.release.upload_asset("v1", "dup.txt", b"x")
    assert dup_err.value.status == 409

    uploaded = repo.release.upload_asset("v1", "ok.txt", b"abc")
    assert uploaded.name == "ok.txt" and uploaded.size == 3

    with pytest.raises(ForgeError, match=r"no asset named absent\.txt"):
        repo.release.download_asset("v1", "absent.txt")

    with pytest.raises(ForgeError, match="has no release"):
        repo.release.assets("v404")

    # issue.update with empty title and body is a no-op (no HTTP request)
    before = len(opener.requests)
    repo.issue.update(1)
    assert len(opener.requests) == before

    with pytest.raises(ForgeError, match="no issue 999"):
        repo.issue.unassign(999)

    assert repo.variables.get("K") == "fallback-val"
