"""The error arms a green conformance run never reaches.

Refusals at construction, floors, unreachable servers, and the
subjects that do not exist: each driven deterministically, most
through crafted cassettes so the fixture layer serves as its own
test double.
"""

from __future__ import annotations

import json
import subprocess
import urllib.error
import urllib.request
from typing import Any

import pytest

from livery.forge import (
    Annotation,
    ForgeError,
    GiteaForge,
    GithubForge,
    GitlabForge,
    Unsupported,
)
from livery.forge._http import PAGE_CAP, PAGE_SIZE, JsonClient, _RefuseRedirect
from livery.forge.testing import Cassette, CassetteError, Exchange, ReplayOpener


def _exchange(
    method: str, url: str, status: int, body: str, *, request_body: str = ""
) -> Exchange:
    return Exchange(
        method=method,
        url=url,
        request_body=request_body,
        status=status,
        reason="",
        content_type="application/json",
        response_body=body,
    )


class _Unreachable:
    """An opener whose server never answers."""

    def open(self, request: urllib.request.Request, /, *, timeout: float = 30.0) -> Any:
        raise urllib.error.URLError("nobody home")


class _Redirecting:
    """An opener that answers every request with a 302 elsewhere."""

    def open(self, request: urllib.request.Request, /, *, timeout: float = 30.0) -> Any:
        import email.message

        headers = email.message.Message()
        headers["Location"] = "https://elsewhere.example"
        raise urllib.error.HTTPError(request.full_url, 302, "Found", headers, None)


class _Dropping:
    """An opener whose server closes the connection without a response."""

    def open(self, request: urllib.request.Request, /, *, timeout: float = 30.0) -> Any:
        import http.client

        raise http.client.RemoteDisconnected(
            "Remote end closed connection without response"
        )


class _DroppingMidRead:
    """An opener whose response drops while its body is read."""

    def open(self, request: urllib.request.Request, /, *, timeout: float = 30.0) -> Any:
        class _Response:
            def read(self) -> bytes:
                raise ConnectionResetError(54, "Connection reset by peer")

        return _Response()


def test_a_dropped_connection_raises_with_no_status() -> None:
    # The transport's own exceptions (http.client's, the socket's) are
    # not urllib's URLError; each is still "the server did not answer".
    for opener in (_Dropping(), _DroppingMidRead()):
        client = JsonClient("https://x.invalid/api", headers={}, opener=opener)
        with pytest.raises(ForgeError) as refusal:
            client.request("/user")
        assert refusal.value.status is None
        assert "unreachable" in str(refusal.value)
        assert "GET /user" in str(refusal.value)


def test_an_unreachable_server_raises_with_no_status() -> None:
    client = JsonClient("https://x.invalid/api", headers={}, opener=_Unreachable())
    with pytest.raises(ForgeError) as refusal:
        client.request("/user")
    assert refusal.value.status is None
    assert "unreachable" in str(refusal.value)


def test_a_redirect_is_refused_naming_the_location() -> None:
    client = JsonClient("https://x.invalid/api", headers={}, opener=_Redirecting())
    with pytest.raises(ForgeError) as refusal:
        client.request("/user")
    assert refusal.value.status == 302
    assert "elsewhere.example" in refusal.value.detail


def test_the_refusing_handler_never_follows() -> None:
    request = urllib.request.Request("https://x.invalid")
    assert (
        _RefuseRedirect().redirect_request(request, None, 302, "Found", None, "u")  # type: ignore[arg-type]
        is None
    )


def test_the_page_cap_raises_rather_than_truncating() -> None:
    client = JsonClient("https://x.invalid/api", headers={})
    with pytest.raises(ForgeError, match="truncated"):
        client.paginate(lambda page: [0] * PAGE_SIZE, subject="an endless listing")
    assert PAGE_CAP * PAGE_SIZE  # the cap is a positive bound
    # The lazy walk raises at the same bound, and only when read past it.
    with pytest.raises(ForgeError, match="truncated"):
        list(client.pages(lambda page: [0] * PAGE_SIZE, subject="an endless listing"))
    fetched: list[int] = []

    def endless(page: int) -> list[int]:
        fetched.append(page)
        return [page] * PAGE_SIZE

    walk = client.pages(endless, subject="an endless listing")
    assert next(item for item in walk if item == 2) == 2
    assert fetched == [1, 2]


def test_a_streaming_request_body_is_refused() -> None:
    replay = ReplayOpener(
        Cassette([_exchange("POST", "https://x.invalid/a", 200, "{}")])
    )
    request = urllib.request.Request(
        "https://x.invalid/a", data=iter([b"chunk"]), method="POST"
    )
    with pytest.raises(CassetteError, match="streaming"):
        replay.open(request)


def test_connect_refusals_name_the_missing_piece(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for var in ("GITEA_URL", "GITEA_TOKEN", "GITLAB_URL", "GITLAB_TOKEN"):
        monkeypatch.delenv(var, raising=False)
    with pytest.raises(ForgeError, match="GITEA_URL"):
        GiteaForge.connect()
    with pytest.raises(ForgeError, match="GITEA_TOKEN"):
        GiteaForge.connect(url="https://gitea.example")
    with pytest.raises(ForgeError, match="GITLAB_URL"):
        GitlabForge.connect()
    with pytest.raises(ForgeError, match="GITLAB_TOKEN"):
        GitlabForge.connect(url="https://gitlab.example")


def test_github_token_resolution_walks_its_ladder(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)

    def minted(*args: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(args=[], returncode=0, stdout="gh-tok\n")

    monkeypatch.setattr(subprocess, "run", minted)
    assert GithubForge.connect() is not None  # the gh fallback answered

    def refused(*args: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(args=[], returncode=1, stdout="")

    monkeypatch.setattr(subprocess, "run", refused)
    with pytest.raises(ForgeError, match="gh auth login"):
        GithubForge.connect()

    def absent(*args: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        raise OSError("no gh on PATH")

    monkeypatch.setattr(subprocess, "run", absent)
    with pytest.raises(ForgeError, match="GITHUB_TOKEN"):
        GithubForge.connect()


def test_gitlab_token_resolution_walks_its_ladder_and_gitea_has_no_cli(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The three refusals share one shape: no <forge> credential, then the ways in."""
    from livery.forge import GiteaForge, GitlabForge

    monkeypatch.delenv("GITLAB_TOKEN", raising=False)
    asked: list[list[str]] = []

    def minted(
        args: Any, *rest: Any, **kwargs: Any
    ) -> subprocess.CompletedProcess[str]:
        asked.append(list(args))
        return subprocess.CompletedProcess(args=[], returncode=0, stdout="glab-tok\n")

    monkeypatch.setattr(subprocess, "run", minted)
    forge = GitlabForge.connect(url="https://gitlab.example.com:8443/")
    assert forge.token == "glab-tok"
    assert asked == [
        ["glab", "config", "get", "token", "--host", "gitlab.example.com:8443"]
    ]

    def refused(*args: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(args=[], returncode=1, stdout="")

    monkeypatch.setattr(subprocess, "run", refused)
    with pytest.raises(
        ForgeError,
        match=r"^no GitLab credential: set GITLAB_TOKEN or sign in with `glab auth"
        r" login`$",
    ):
        GitlabForge.connect(url="https://gitlab.com")

    def absent(*args: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        raise OSError("no glab on PATH")

    monkeypatch.setattr(subprocess, "run", absent)
    with pytest.raises(ForgeError, match="GITLAB_TOKEN"):
        GitlabForge.connect(url="https://gitlab.com")
    monkeypatch.setenv("GITLAB_TOKEN", "from-env")
    assert GitlabForge.connect(url="https://gitlab.com").token == "from-env"
    # A GitHub refusal reads the same way.
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    with pytest.raises(
        ForgeError,
        match=r"^no GitHub credential: set GITHUB_TOKEN or sign in with `gh auth"
        r" login`$",
    ):
        GithubForge.connect()
    # Gitea: no CLI hands out a token, so the variable is the whole ladder.
    monkeypatch.delenv("GITEA_TOKEN", raising=False)
    with pytest.raises(ForgeError, match=r"^no Gitea credential: set GITEA_TOKEN$"):
        GiteaForge.connect(url="https://gitea.example.com")


def test_an_enterprise_url_gets_its_api_root() -> None:
    forge = GithubForge.connect(url="https://ghe.example", token="t")
    assert forge._client.api_base == "https://ghe.example/api/v3"


def test_gitea_cancel_below_the_floor_names_the_version() -> None:
    cassette = Cassette(
        [
            _exchange(
                "GET", "http://g.invalid/api/v1/version", 200, '{"version": "1.27.4"}'
            )
        ]
    )
    forge = GiteaForge(
        "http://g.invalid/api/v1", token="t", opener=ReplayOpener(cassette)
    )
    with pytest.raises(Unsupported, match=r"1\.27\.4.*28\.0"):
        forge.repository("o", "r").checks.cancel_run(1)


def test_gitea_reads_an_epoch_stamp_as_a_time_it_has_not_set() -> None:
    # Gitea serves a job's or a step's unset time as the Unix epoch in
    # the server's offset, never as null: a running job's end, a queued
    # job's start. Read as a time, the epoch measures the job at minus
    # the current date; the protocol promises an empty string.
    epoch = "1970-01-01T01:00:00+01:00"
    body = json.dumps(
        {
            "jobs": [
                {
                    "id": 1,
                    "name": "gate",
                    "status": "running",
                    "started_at": "2026-10-11T03:18:12Z",
                    "completed_at": epoch,
                    "steps": [
                        {
                            "name": "Verdict",
                            "status": "running",
                            "started_at": "2026-10-11T03:18:30Z",
                            "completed_at": "1970-01-01T00:00:00Z",
                        }
                    ],
                },
                {
                    "id": 2,
                    "name": "deploy",
                    "status": "waiting",
                    "started_at": epoch,
                    "completed_at": "0001-01-01T00:00:00Z",
                    "steps": [],
                },
            ]
        }
    )
    cassette = Cassette(
        [
            _exchange(
                "GET",
                "http://g.invalid/api/v1/repos/o/r/actions/runs/7/jobs?page=1&limit=50",
                200,
                body,
            )
        ]
    )
    forge = GiteaForge(
        "http://g.invalid/api/v1", token="t", opener=ReplayOpener(cassette)
    )
    gate, deploy = forge.repository("o", "r").checks.jobs(7)
    assert gate.started_at == "2026-10-11T03:18:12Z" and gate.completed_at == ""
    assert gate.steps[0].started_at == "2026-10-11T03:18:30Z"
    assert gate.steps[0].completed_at == ""
    assert deploy.status == "queued"
    assert deploy.started_at == "" and deploy.completed_at == ""


def test_gitea_refuses_creating_for_a_foreign_user() -> None:
    cassette = Cassette(
        [
            _exchange("GET", "http://g.invalid/api/v1/orgs/somebody", 404, ""),
            _exchange("GET", "http://g.invalid/api/v1/user", 200, '{"login": "me"}'),
        ]
    )
    forge = GiteaForge(
        "http://g.invalid/api/v1", token="t", opener=ReplayOpener(cassette)
    )
    with pytest.raises(ForgeError, match="neither an"):
        forge.create_repo("somebody", "repo")


def test_gitlab_refuses_an_unknown_namespace_and_user() -> None:
    cassette = Cassette(
        [
            _exchange(
                "GET", "http://gl.invalid/api/v4/user", 200, '{"username": "me"}'
            ),
            _exchange(
                "GET", "http://gl.invalid/api/v4/namespaces?search=ghost", 200, "[]"
            ),
            _exchange(
                "GET", "http://gl.invalid/api/v4/users?username=ghost", 200, "[]"
            ),
        ]
    )
    forge = GitlabForge(
        "http://gl.invalid/api/v4", token="t", opener=ReplayOpener(cassette)
    )
    with pytest.raises(ForgeError, match="no namespace"):
        forge.create_repo("ghost", "repo")
    with pytest.raises(ForgeError, match="no user named ghost"):
        forge.repository("g", "r").issue.create("t", assignee="ghost")


def test_the_fake_names_every_missing_subject() -> None:
    from livery.forge.testing import FakeForge

    fake = FakeForge()
    repo = fake.repository("no", "where")
    with pytest.raises(ForgeError, match="no repository"):
        repo.tags()
    with pytest.raises(ForgeError, match="no repository"):
        fake.push("no", "where", "b")
    fake.create_repo("acme", "here")
    here = fake.repository("acme", "here")
    with pytest.raises(ForgeError, match="no run"):
        here.checks.jobs(99)
    with pytest.raises(ForgeError, match="no job"):
        here.checks.job_log(99)
    with pytest.raises(ForgeError, match="no pull request"):
        here.pr.update_title(1, "t")
    with pytest.raises(ForgeError, match="no pull request"):
        here.pr.update_body(1, "b")
    with pytest.raises(ForgeError, match="no issue"):
        here.issue.comment(1, "b")
    with pytest.raises(ForgeError, match="no pull request"):
        here.pr.add_labels(1, ())


def test_add_labels_refuses_an_unknown_label_by_name_and_writes_nothing() -> None:
    # The refusal on every backend: the repository's labels are read,
    # the stranger is named, and no write follows, since GitHub and
    # GitLab would create the label on the write. Each cassette holds
    # the listing alone, so a write would be an unrecorded request.
    github_opener = ReplayOpener(
        Cassette(
            [
                _exchange(
                    "GET",
                    "https://api.github.com/repos/acme/ws/labels?page=1&per_page=50",
                    200,
                    '[{"name": "bug"}]',
                )
            ]
        )
    )
    github = GithubForge("https://api.github.com", token="t", opener=github_opener)
    with pytest.raises(ForgeError, match="ci:every-runner") as caught:
        github.repository("acme", "ws").pr.add_labels(5, ("bug", "ci:every-runner"))
    assert caught.value.status == 422
    assert "bug" not in str(caught.value).partition("labels do not exist")[2]
    github_opener.verify_exhausted()

    gitea_opener = ReplayOpener(
        Cassette(
            [
                _exchange(
                    "GET",
                    "http://g.invalid/api/v1/repos/acme/ws/labels?page=1&limit=50",
                    200,
                    '[{"id": 3, "name": "bug"}]',
                )
            ]
        )
    )
    gitea = GiteaForge("http://g.invalid/api/v1", token="t", opener=gitea_opener)
    with pytest.raises(ForgeError, match="ci:every-runner") as caught:
        gitea.repository("acme", "ws").pr.add_labels(5, ("ci:every-runner",))
    assert caught.value.status == 422
    gitea_opener.verify_exhausted()

    gitlab_opener = ReplayOpener(
        Cassette(
            [
                _exchange(
                    "GET",
                    f"{_GL}/projects/acme%2Fws/labels?page=1&per_page=50",
                    200,
                    '[{"id": 3, "name": "bug"}]',
                )
            ]
        )
    )
    gitlab = GitlabForge(_GL, token="t", opener=gitlab_opener)
    with pytest.raises(ForgeError, match="ci:every-runner") as caught:
        gitlab.repository("acme", "ws").pr.add_labels(5, ("ci:every-runner",))
    assert caught.value.status == 422
    gitlab_opener.verify_exhausted()


# --- a created project's default branch, and the published merge hold ---------

_GL = "http://gl.invalid/api/v4"


def _gl_exchange(method: str, url: str, status: int, body: str) -> Exchange:
    from livery.forge.testing._cassette import VOLATILE

    exchange = _exchange(method, url, status, body)
    if method in ("POST", "PUT"):
        return Exchange(**{**exchange.__dict__, "request_body": VOLATILE})
    return exchange


def test_gitlab_create_under_the_users_namespace_waits_for_the_rule(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The fallback first: a personal namespace follows the instance
    # default, which the token cannot read (403), so the create waits
    # for the rule; it arrives on the second look and goes.
    import time

    import livery.forge._gitlab as gitlab

    naps: list[float] = []
    monkeypatch.setattr(time, "sleep", naps.append)
    rules = f"{_GL}/projects/me%2Frepo/protected_branches"
    cassette = Cassette(
        [
            _gl_exchange("GET", f"{_GL}/user", 200, '{"username": "me"}'),
            _gl_exchange("POST", f"{_GL}/projects", 201, '{"default_branch": "main"}'),
            _gl_exchange(
                "GET", f"{_GL}/application/settings", 403, '{"message": "403"}'
            ),
            _gl_exchange("GET", rules, 200, "[]"),
            _gl_exchange("GET", rules, 200, '[{"name": "main"}]'),
            _gl_exchange("DELETE", f"{rules}/main", 204, ""),
        ]
    )
    opener = ReplayOpener(cassette)
    forge = GitlabForge(_GL, token="t", opener=opener)
    forge.create_repo("me", "repo")
    opener.verify_exhausted()
    assert naps == [gitlab._NEW_PROTECTION_POLL]


def test_gitlab_create_in_a_group_reads_its_default_before_waiting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A group whose default is no protection (0) never gets a rule, so
    # nothing is polled; a group the token cannot read is taken as
    # protected; and a budget that runs out leaves the branch as it is.
    import time

    import livery.forge._gitlab as gitlab

    monkeypatch.setattr(time, "sleep", lambda seconds: None)
    rules = f"{_GL}/projects/acme%2Frepo/protected_branches"

    def head(default: tuple[int, str]) -> list[Exchange]:
        return [
            _gl_exchange("GET", f"{_GL}/user", 200, '{"username": "me"}'),
            _gl_exchange(
                "GET",
                f"{_GL}/namespaces?search=acme",
                200,
                '[{"full_path": "acme", "id": 3}]',
            ),
            _gl_exchange("POST", f"{_GL}/projects", 201, '{"default_branch": "main"}'),
            _gl_exchange("GET", f"{_GL}/groups/acme", *default),
        ]

    open_default = ReplayOpener(
        Cassette(head((200, '{"default_branch_protection": 0}')))
    )
    GitlabForge(_GL, token="t", opener=open_default).create_repo("acme", "repo")
    open_default.verify_exhausted()

    unreadable = ReplayOpener(
        Cassette(
            [
                *head((404, '{"message": "404"}')),
                _gl_exchange("GET", rules, 200, '[{"name": "main"}]'),
                _gl_exchange("DELETE", f"{rules}/main", 204, ""),
            ]
        )
    )
    GitlabForge(_GL, token="t", opener=unreadable).create_repo("acme", "repo")
    unreadable.verify_exhausted()

    monkeypatch.setattr(gitlab, "_NEW_PROTECTION_WAIT", 0.0)
    budget = ReplayOpener(
        Cassette(
            [
                *head((200, '{"default_branch_protection": 2}')),
                _gl_exchange("GET", rules, 200, "[]"),
            ]
        )
    )
    GitlabForge(_GL, token="t", opener=budget).create_repo("acme", "repo")
    budget.verify_exhausted()


def test_merge_hold_names_a_missing_pull_request_and_reads_the_published_state() -> (
    None
):
    # The refusal first on every backend: a pull request that does not
    # exist raises with 404; then the published field, verbatim.
    gitlab_mr = f"{_GL}/projects/acme%2Fws/merge_requests/5"
    gitlab = GitlabForge(
        _GL,
        token="t",
        opener=ReplayOpener(
            Cassette(
                [
                    _exchange("GET", gitlab_mr, 404, '{"message": "404"}'),
                    _exchange(
                        "GET", gitlab_mr, 200, '{"detailed_merge_status": "checking"}'
                    ),
                ]
            )
        ),
    )
    with pytest.raises(ForgeError, match="no merge request 5") as caught:
        gitlab.repository("acme", "ws").pr.merge_hold(5)
    assert caught.value.status == 404
    assert gitlab.repository("acme", "ws").pr.merge_hold(5) == "checking"

    github_pr = "https://api.github.com/repos/acme/ws/pulls/5"
    github = GithubForge(
        "https://api.github.com",
        token="t",
        opener=ReplayOpener(
            Cassette(
                [
                    _exchange("GET", github_pr, 404, '{"message": "Not Found"}'),
                    _exchange("GET", github_pr, 200, '{"mergeable_state": "blocked"}'),
                ]
            )
        ),
    )
    with pytest.raises(ForgeError, match="no pull request 5"):
        github.repository("acme", "ws").pr.merge_hold(5)
    assert github.repository("acme", "ws").pr.merge_hold(5) == "blocked"

    gitea = GiteaForge(
        "http://g.invalid/api/v1",
        token="t",
        opener=ReplayOpener(
            Cassette(
                [
                    _exchange(
                        "GET", "http://g.invalid/api/v1/repos/acme/ws/pulls/5", 404, ""
                    )
                ]
            )
        ),
    )
    with pytest.raises(ForgeError, match="no pull request 5"):
        gitea.repository("acme", "ws").pr.merge_hold(5)


def test_a_locked_merge_request_is_still_open() -> None:
    # GitLab locks a merge request for the beat its merge runs; a
    # follower reading that beat as closed would stop before the
    # merge lands. Locked reads open and not merged; merged and
    # closed read as they are.
    mr = f"{_GL}/projects/acme%2Fws/merge_requests/5"
    body = '{"iid": 5, "title": "t", "state": "%s", "sha": "a", "source_branch": "f"}'
    forge = GitlabForge(
        _GL,
        token="t",
        opener=ReplayOpener(
            Cassette(
                [
                    _exchange("GET", mr, 200, body % "locked"),
                    _exchange("GET", mr, 200, body % "merged"),
                    _exchange("GET", mr, 200, body % "closed"),
                ]
            )
        ),
    )
    pulls = forge.repository("acme", "ws").pr
    locked = pulls.get(5)
    assert locked is not None and locked.state == "open" and not locked.merged
    merged = pulls.get(5)
    assert merged is not None and merged.state == "closed" and merged.merged
    closed = pulls.get(5)
    assert closed is not None and closed.state == "closed" and not closed.merged


class _AssetStore:
    """An opener that redirects an asset read to a store of its own.

    Records every request it is given, so a test can read which
    headers rode which hop.
    """

    def __init__(self, *, hops: int = 1, same_host: bool = False) -> None:
        self.seen: list[urllib.request.Request] = []
        self._hops = hops
        self._same_host = same_host

    def open(self, request: urllib.request.Request, /, *, timeout: float = 30.0) -> Any:
        import email.message

        del timeout
        self.seen.append(request)
        if len(self.seen) <= self._hops:
            headers = email.message.Message()
            host = "https://api.example" if self._same_host else "https://store.example"
            headers["Location"] = f"{host}/signed/{len(self.seen)}"
            raise urllib.error.HTTPError(request.full_url, 302, "Found", headers, None)

        class _Response:
            def read(self) -> bytes:
                return b"the asset bytes"

        return _Response()


def test_an_asset_download_follows_the_redirect_without_the_credential() -> None:
    # A signed store URL carries its own authorisation and rejects a
    # second one, so the token rides the first hop alone.
    opener = _AssetStore()
    client = JsonClient(
        "https://api.example", headers={"Authorization": "Bearer t"}, opener=opener
    )
    assert client.download("/releases/assets/7", accept="application/octet-stream") == (
        b"the asset bytes"
    )
    first, second = opener.seen
    assert first.get_header("Authorization") == "Bearer t"
    assert first.get_header("Accept") == "application/octet-stream"
    assert second.get_header("Authorization") is None
    assert second.get_header("Accept") == "application/octet-stream"
    assert second.full_url == "https://store.example/signed/1"


def test_a_redirect_on_the_same_host_keeps_the_credential() -> None:
    opener = _AssetStore(same_host=True)
    client = JsonClient(
        "https://api.example", headers={"Authorization": "Bearer t"}, opener=opener
    )
    assert client.download("/attachments/7") == b"the asset bytes"
    assert opener.seen[1].get_header("Authorization") == "Bearer t"


def test_a_redirect_that_never_lands_raises_naming_the_read() -> None:
    from livery.forge._http import REDIRECT_HOPS

    opener = _AssetStore(hops=REDIRECT_HOPS + 1, same_host=True)
    client = JsonClient("https://api.example", headers={}, opener=opener)
    with pytest.raises(ForgeError) as refusal:
        client.download("/attachments/7")
    assert "redirected more than" in str(refusal.value)


def test_a_download_of_something_that_is_not_there_raises_with_the_status() -> None:
    client = JsonClient("https://x.invalid/api", headers={}, opener=_Unreachable())
    with pytest.raises(ForgeError) as refusal:
        client.download("/attachments/7")
    assert refusal.value.status is None and "unreachable" in str(refusal.value)


def test_job_annotations_declined_on_gitea_and_gitlab() -> None:
    gitea = GiteaForge("https://gitea.invalid/api/v1", token="t")
    gitlab = GitlabForge("https://gitlab.invalid/api/v4", token="t")
    assert not gitea.supports("job_annotations")
    assert not gitlab.supports("job_annotations")
    for forge in (gitea, gitlab):
        repo = forge.repository("acme", "example")
        with pytest.raises(Unsupported, match="job_annotations"):
            repo.checks.job_annotations(42)


def test_github_job_annotations_paginates_and_propagates_errors() -> None:
    url_1 = "https://api.github.com/repos/acme/example/check-runs/42/annotations?page=1&per_page=50"
    url_2 = "https://api.github.com/repos/acme/example/check-runs/42/annotations?page=2&per_page=50"
    page_1 = [
        {
            "annotation_level": "failure",
            "message": "The job was not acquired by Runner of type hosted",
            "title": None,
            "path": ".github",
            "start_line": 1,
            "end_line": 1,
        },
        *(
            {
                "annotation_level": "warning",
                "message": f"warn {i}",
                "title": "lint",
                "path": "src/app.py",
                "start_line": i,
                "end_line": i + 1,
            }
            for i in range(2, 51)
        ),
    ]
    page_2 = [
        {
            "annotation_level": "unknown-level",
            "message": "trailing note",
        }
    ]
    opener = ReplayOpener(
        Cassette(
            [
                _exchange("GET", url_1, 200, json.dumps(page_1)),
                _exchange("GET", url_2, 200, json.dumps(page_2)),
            ]
        )
    )
    forge = GithubForge("https://api.github.com", token="t", opener=opener)
    assert forge.supports("job_annotations")
    annotations = forge.repository("acme", "example").checks.job_annotations(42)
    opener.verify_exhausted()
    assert len(annotations) == 51
    assert annotations[0] == Annotation(
        level="failure",
        message="The job was not acquired by Runner of type hosted",
        title="",
        path=".github",
        start_line=1,
        end_line=1,
    )
    assert annotations[1] == Annotation(
        level="warning",
        message="warn 2",
        title="lint",
        path="src/app.py",
        start_line=2,
        end_line=3,
    )
    assert annotations[-1] == Annotation(
        level="notice",
        message="trailing note",
    )

    missing_url = "https://api.github.com/repos/acme/example/check-runs/99/annotations?page=1&per_page=50"
    missing_opener = ReplayOpener(
        Cassette([_exchange("GET", missing_url, 404, '{"message":"Not Found"}')])
    )
    missing_forge = GithubForge(
        "https://api.github.com", token="t", opener=missing_opener
    )
    with pytest.raises(ForgeError) as refusal:
        missing_forge.repository("acme", "example").checks.job_annotations(99)
    assert refusal.value.status == 404


def test_gitlab_jobs_carries_failure_reason() -> None:
    jobs_url = "https://gitlab.invalid/api/v4/projects/acme%2Fexample/pipelines/12/jobs?page=1&per_page=50"
    bridges_url = "https://gitlab.invalid/api/v4/projects/acme%2Fexample/pipelines/12/bridges?page=1&per_page=50"
    payload = [
        {
            "id": 101,
            "name": "test",
            "status": "failed",
            "started_at": "2026-01-01T00:00:00Z",
            "finished_at": "2026-01-01T00:01:00Z",
            "failure_reason": "runner_system_failure",
        },
        {
            "id": 102,
            "name": "lint",
            "status": "success",
            "failure_reason": None,
        },
    ]
    opener = ReplayOpener(
        Cassette(
            [
                _exchange("GET", jobs_url, 200, json.dumps(payload)),
                _exchange("GET", bridges_url, 200, "[]"),
            ]
        )
    )
    forge = GitlabForge("https://gitlab.invalid/api/v4", token="t", opener=opener)
    jobs = forge.repository("acme", "example").checks.jobs(12)
    opener.verify_exhausted()
    assert [(job.id, job.conclusion, job.failure_reason) for job in jobs] == [
        (101, "failure", "runner_system_failure"),
        (102, "success", ""),
    ]


def test_github_jobs_refreshes_stale_in_progress_job_after_complete_job_step() -> None:
    # Run 48591818990 attempt 2 on github.com: /actions/runs/{run}/jobs
    # served a stale snapshot reporting check (macos-latest, 3.14, 3of3)
    # as "in_progress" with conclusion=null even though its "Complete job"
    # step already had completed_at set. Only that self-contradictory job
    # is re-read via GET /actions/jobs/{id}; genuinely running or queued
    # jobs make no extra request.
    list_url = (
        "https://api.github.com/repos/acme/example/actions/runs/48591818990/jobs"
        "?page=1&per_page=50"
    )
    stale_job_url = (
        "https://api.github.com/repos/acme/example/actions/jobs/149332402842"
    )
    missing_job_url = (
        "https://api.github.com/repos/acme/example/actions/jobs/149332402843"
    )
    listing_payload = {
        "jobs": [
            {
                "id": 149332402842,
                "name": "check (macos-latest, 3.14, 3of3)",
                "status": "in_progress",
                "conclusion": None,
                "started_at": "2026-12-10T16:57:00Z",
                "completed_at": None,
                "steps": [
                    {
                        "name": "Check",
                        "status": "completed",
                        "conclusion": "success",
                        "started_at": "2026-12-10T16:59:18Z",
                        "completed_at": "2026-12-10T17:06:07Z",
                    },
                    {
                        "name": "Complete job",
                        "status": "completed",
                        "conclusion": "success",
                        "started_at": "2026-12-10T17:06:32Z",
                        "completed_at": "2026-12-10T17:06:36Z",
                    },
                ],
            },
            {
                "id": 149332402843,
                "name": "check (ubuntu-latest, 3.14, 1of2)",
                "status": "in_progress",
                "conclusion": None,
                "started_at": "2026-12-10T16:57:00Z",
                "completed_at": None,
                "steps": [
                    {
                        "name": "Complete job",
                        "status": "completed",
                        "conclusion": "success",
                        "started_at": "2026-12-10T17:06:32Z",
                        "completed_at": "2026-12-10T17:06:36Z",
                    },
                ],
            },
            {
                "id": 149346543410,
                "name": "gate",
                "status": "in_progress",
                "conclusion": None,
                "started_at": "2026-12-10T17:06:38Z",
                "completed_at": None,
                "steps": [
                    {
                        "name": "Verdict",
                        "status": "in_progress",
                        "conclusion": None,
                        "started_at": "2026-12-10T17:07:25Z",
                        "completed_at": None,
                    },
                ],
            },
            {
                "id": 149332407396,
                "name": "check (windows-latest, 3.14, 3of3)",
                "status": "completed",
                "conclusion": "success",
                "started_at": "2026-12-10T16:57:00Z",
                "completed_at": "2026-12-10T17:03:58Z",
                "steps": [],
            },
        ]
    }
    fresh_payload = {
        "id": 149332402842,
        "name": "check (macos-latest, 3.14, 3of3)",
        "status": "completed",
        "conclusion": "success",
        "started_at": "2026-12-10T16:57:00Z",
        "completed_at": "2026-12-10T17:06:36Z",
        "steps": listing_payload["jobs"][0]["steps"],
    }
    opener = ReplayOpener(
        Cassette(
            [
                _exchange("GET", list_url, 200, json.dumps(listing_payload)),
                _exchange("GET", stale_job_url, 200, json.dumps(fresh_payload)),
                _exchange("GET", missing_job_url, 404, '{"message":"Not Found"}'),
            ]
        )
    )
    forge = GithubForge("https://api.github.com", token="t", opener=opener)
    jobs = forge.repository("acme", "example").checks.jobs(48591818990)
    opener.verify_exhausted()
    assert [(j.name, j.status, j.conclusion, j.completed_at) for j in jobs] == [
        (
            "check (macos-latest, 3.14, 3of3)",
            "completed",
            "success",
            "2026-12-10T17:06:36Z",
        ),
        ("check (ubuntu-latest, 3.14, 1of2)", "running", "", ""),
        ("gate", "running", "", ""),
        (
            "check (windows-latest, 3.14, 3of3)",
            "completed",
            "success",
            "2026-12-10T17:03:58Z",
        ),
    ]


def test_gitlab_typed_inputs_without_project_setting_mutation() -> None:
    """GitLab 18.2+ dispatch & schedules use typed inputs without override writes."""
    from livery.forge import RepoConfig

    base = f"{_GL}/projects/acme%2Fws"
    sched_url = f"{base}/pipeline_schedules/4631428"
    list_url = f"{base}/pipeline_schedules?page=1&per_page=50"
    role_key = "ci_pipeline_variables_minimum_override_role"

    # 1. configure leaves ci_pipeline_variables_minimum_override_role untouched.
    squash_req = json.dumps({"squash_option": "always"})
    config_opener = ReplayOpener(
        Cassette(
            [
                _exchange(
                    "PUT",
                    base,
                    200,
                    json.dumps({role_key: "no_one_allowed"}),
                    request_body=squash_req,
                ),
            ]
        )
    )
    GitlabForge(_GL, token="t", opener=config_opener).repository(
        "acme", "ws"
    ).configure(RepoConfig(squash_only=True))
    config_opener.verify_exhausted()

    # 2. dispatch sends typed inputs and never mutates project settings on 403.
    dispatch_req = json.dumps(
        {"ref": "main", "inputs": {"workflow": "release.yml", "ref": "abc123"}}
    )
    dispatch_opener = ReplayOpener(
        Cassette(
            [
                _exchange(
                    "POST",
                    f"{base}/pipeline",
                    201,
                    '{"id": 99}',
                    request_body=dispatch_req,
                ),
                _exchange(
                    "POST",
                    f"{base}/pipeline",
                    403,
                    '{"message":"403 Forbidden"}',
                    request_body=json.dumps(
                        {"ref": "main", "inputs": {"workflow": "release.yml"}}
                    ),
                ),
            ]
        )
    )
    dispatch_repo = GitlabForge(_GL, token="t", opener=dispatch_opener).repository(
        "acme", "ws"
    )
    assert (
        dispatch_repo.checks.dispatch(
            "release.yml", ref="main", inputs={"ref": "abc123"}
        )
        == 99
    )
    with pytest.raises(ForgeError, match="HTTP 403"):
        dispatch_repo.checks.dispatch("release.yml", ref="main")
    dispatch_opener.verify_exhausted()

    # 3. schedule.ensure creates with typed inputs, skips unchanged updates,
    #    destroys stale inputs on sync, and preserves existing inputs when inputs=None.
    created_sched = json.dumps(
        {
            "id": 4631428,
            "description": "workshop: audit",
            "ref": "main",
            "cron": "17 4 * * *",
            "active": True,
            "inputs": [
                {"name": "workflow", "value": "audit.yml"},
                {"name": "stale", "value": "old"},
            ],
        }
    )
    synced_sched = json.dumps(
        {
            "id": 4631428,
            "description": "workshop: audit",
            "ref": "main",
            "cron": "17 4 * * *",
            "active": True,
            "inputs": [{"name": "workflow", "value": "balance.yml"}],
        }
    )
    moved_sched = json.dumps(
        {
            "id": 4631428,
            "description": "workshop: audit",
            "ref": "main",
            "cron": "7 5 * * *",
            "active": True,
            "inputs": [{"name": "workflow", "value": "balance.yml"}],
        }
    )
    bare_sched = json.dumps(
        {
            "id": 4631429,
            "description": "workshop: bare",
            "ref": "main",
            "cron": "0 0 * * *",
            "active": True,
            "inputs": [],
        }
    )
    sched_opener = ReplayOpener(
        Cassette(
            [
                # Create with typed inputs
                _exchange("GET", list_url, 200, "[]"),
                _exchange(
                    "POST",
                    f"{base}/pipeline_schedules",
                    201,
                    created_sched,
                    request_body=json.dumps(
                        {
                            "description": "workshop: audit",
                            "ref": "main",
                            "cron": "17 4 * * *",
                            "active": True,
                            "inputs": [
                                {"name": "workflow", "value": "audit.yml"},
                                {"name": "stale", "value": "old"},
                            ],
                        }
                    ),
                ),
                _exchange("GET", sched_url, 200, created_sched),
                # Idempotent no-op when metadata and inputs already match
                _exchange("GET", list_url, 200, f"[{created_sched}]"),
                _exchange("GET", sched_url, 200, created_sched),
                # Sync: change workflow input and destroy stale input
                _exchange("GET", list_url, 200, f"[{created_sched}]"),
                _exchange("GET", sched_url, 200, created_sched),
                _exchange(
                    "PUT",
                    sched_url,
                    200,
                    synced_sched,
                    request_body=json.dumps(
                        {
                            "ref": "main",
                            "cron": "17 4 * * *",
                            "active": True,
                            "inputs": [
                                {"name": "workflow", "value": "balance.yml"},
                                {"name": "stale", "destroy": True},
                            ],
                        }
                    ),
                ),
                _exchange("GET", sched_url, 200, synced_sched),
                # Update cron with inputs=None leaves existing inputs untouched
                _exchange("GET", list_url, 200, f"[{synced_sched}]"),
                _exchange("GET", sched_url, 200, synced_sched),
                _exchange(
                    "PUT",
                    sched_url,
                    200,
                    moved_sched,
                    request_body=json.dumps(
                        {"ref": "main", "cron": "7 5 * * *", "active": True}
                    ),
                ),
                _exchange("GET", sched_url, 200, moved_sched),
                # Create without inputs omits the inputs key
                _exchange("GET", list_url, 200, f"[{moved_sched}]"),
                _exchange(
                    "POST",
                    f"{base}/pipeline_schedules",
                    201,
                    bare_sched,
                    request_body=json.dumps(
                        {
                            "description": "workshop: bare",
                            "ref": "main",
                            "cron": "0 0 * * *",
                            "active": True,
                        }
                    ),
                ),
                _exchange("GET", f"{base}/pipeline_schedules/4631429", 200, bare_sched),
            ]
        )
    )
    sched_repo = GitlabForge(_GL, token="t", opener=sched_opener).repository(
        "acme", "ws"
    )
    created = sched_repo.schedule.ensure(
        "workshop: audit",
        ref="main",
        cron="17 4 * * *",
        inputs={"workflow": "audit.yml", "stale": "old"},
    )
    assert created.inputs == (("workflow", "audit.yml"), ("stale", "old"))
    same = sched_repo.schedule.ensure(
        "workshop: audit",
        ref="main",
        cron="17 4 * * *",
        inputs={"workflow": "audit.yml", "stale": "old"},
    )
    assert same == created
    synced = sched_repo.schedule.ensure(
        "workshop: audit",
        ref="main",
        cron="17 4 * * *",
        inputs={"workflow": "balance.yml"},
    )
    assert synced.inputs == (("workflow", "balance.yml"),)
    moved = sched_repo.schedule.ensure(
        "workshop: audit",
        ref="main",
        cron="7 5 * * *",
    )
    assert moved.cron == "7 5 * * *"
    assert moved.inputs == (("workflow", "balance.yml"),)
    bare = sched_repo.schedule.ensure(
        "workshop: bare",
        ref="main",
        cron="0 0 * * *",
    )
    assert bare.inputs == ()
    sched_opener.verify_exhausted()


def test_gitlab_jobs_traverses_bridges_and_surfaces_pending_and_failed_bridges() -> (
    None
):
    """GitLab checks.jobs traverses /bridges and surfaces uncreated/failed bridges."""
    base = f"{_GL}/projects/acme%2Fws/pipelines"
    parent_jobs = [
        {
            "id": 10,
            "name": "plan",
            "status": "success",
            "started_at": "2026-12-20T00:00:00Z",
            "finished_at": "2026-12-20T00:00:10Z",
            "failure_reason": None,
        }
    ]
    bridges = [
        # (a) active/completed child pipeline with jobs
        {
            "id": 20,
            "name": "child-ci",
            "status": "success",
            "downstream_pipeline": {"id": 500, "status": "success"},
        },
        # (b) downstream_pipeline: null with status: failed (broken child YAML)
        {
            "id": 21,
            "name": "child-broken-yaml",
            "status": "failed",
            "started_at": "2026-12-20T00:00:11Z",
            "finished_at": "2026-12-20T00:00:12Z",
            "failure_reason": "downstream_pipeline_creation_failed",
            "downstream_pipeline": None,
        },
        # (c) downstream_pipeline: null with status: pending (queued bridge)
        {
            "id": 22,
            "name": "child-pending",
            "status": "pending",
            "downstream_pipeline": None,
        },
        # (d) downstream_pipeline with 0 jobs and failed bridge -> keep visible
        {
            "id": 23,
            "name": "child-empty-failed",
            "status": "failed",
            "failure_reason": "data_integrity_failure",
            "downstream_pipeline": {"id": 501, "status": "failed"},
        },
        # (e) downstream_pipeline with 0 jobs and running bridge -> keep visible
        {
            "id": 24,
            "name": "child-empty-running",
            "status": "running",
            "downstream_pipeline": {"id": 502, "status": "running"},
        },
        # (f) downstream_pipeline with 0 jobs and skipped bridge -> omit
        {
            "id": 25,
            "name": "child-empty-skipped",
            "status": "skipped",
            "downstream_pipeline": {"id": 503, "status": "skipped"},
        },
    ]
    child_500_jobs = [
        {
            "id": 5001,
            "name": "static",
            "status": "success",
            "started_at": "2026-12-20T00:00:12Z",
            "finished_at": "2026-12-20T00:00:30Z",
        },
        {
            "id": 5002,
            "name": "gate",
            "status": "running",
            "started_at": "2026-12-20T00:00:31Z",
            "finished_at": None,
        },
    ]
    opener = ReplayOpener(
        Cassette(
            [
                _exchange(
                    "GET",
                    f"{base}/100/jobs?page=1&per_page=50",
                    200,
                    json.dumps(parent_jobs),
                ),
                _exchange(
                    "GET",
                    f"{base}/100/bridges?page=1&per_page=50",
                    200,
                    json.dumps(bridges),
                ),
                _exchange(
                    "GET",
                    f"{base}/500/jobs?page=1&per_page=50",
                    200,
                    json.dumps(child_500_jobs),
                ),
                _exchange("GET", f"{base}/501/jobs?page=1&per_page=50", 200, "[]"),
                _exchange("GET", f"{base}/502/jobs?page=1&per_page=50", 200, "[]"),
                _exchange("GET", f"{base}/503/jobs?page=1&per_page=50", 200, "[]"),
            ]
        )
    )
    forge = GitlabForge(_GL, token="t", opener=opener)
    jobs = forge.repository("acme", "ws").checks.jobs(100)
    opener.verify_exhausted()
    assert [(j.id, j.name, j.status, j.conclusion, j.failure_reason) for j in jobs] == [
        (10, "plan", "completed", "success", ""),
        (5001, "static", "completed", "success", ""),
        (5002, "gate", "running", "", ""),
        (
            21,
            "child-broken-yaml",
            "completed",
            "failure",
            "downstream_pipeline_creation_failed",
        ),
        (22, "child-pending", "queued", "", ""),
        (23, "child-empty-failed", "completed", "failure", "data_integrity_failure"),
        (24, "child-empty-running", "running", "", ""),
    ]


def test_gitlab_rerun_cascades_to_failed_and_canceled_child_pipelines() -> None:
    """GitLab checks.rerun retries failed and canceled downstream child pipelines."""
    base = f"{_GL}/projects/acme%2Fws/pipelines"
    bridges = [
        {
            "id": 30,
            "status": "failed",
            "downstream_pipeline": {"id": 600, "status": "failed"},
        },
        {
            "id": 31,
            "status": "canceled",
            "downstream_pipeline": {"id": 601, "status": "canceled"},
        },
        {
            "id": 32,
            "status": "success",
            "downstream_pipeline": {"id": 602, "status": "success"},
        },
        {"id": 33, "status": "failed", "downstream_pipeline": None},
    ]
    opener = ReplayOpener(
        Cassette(
            [
                _exchange("GET", f"{base}/200", 200, '{"id": 200, "status": "failed"}'),
                _exchange("POST", f"{base}/200/retry", 201, '{"id": 200}'),
                _exchange(
                    "GET",
                    f"{base}/200/bridges?page=1&per_page=50",
                    200,
                    json.dumps(bridges),
                ),
                _exchange("POST", f"{base}/600/retry", 201, '{"id": 600}'),
                _exchange("POST", f"{base}/601/retry", 201, '{"id": 601}'),
            ]
        )
    )
    forge = GitlabForge(_GL, token="t", opener=opener)
    forge.repository("acme", "ws").checks.rerun(200)
    opener.verify_exhausted()


def test_fake_schedule_ensure_syncs_and_preserves_inputs() -> None:
    """FakeForge.schedule.ensure syncs provided inputs and preserves on None."""
    from livery.forge.testing import FakeForge

    fake = FakeForge()
    repo = fake.create_repo("acme", "ws")
    bare = repo.schedule.ensure("workshop: bare", ref="main", cron="0 0 * * *")
    assert bare.inputs == ()
    created = repo.schedule.ensure(
        "workshop: audit",
        ref="main",
        cron="17 4 * * *",
        inputs={"workflow": "audit.yml", "stale": "old"},
    )
    assert created.inputs == (("workflow", "audit.yml"), ("stale", "old"))
    preserved = repo.schedule.ensure("workshop: audit", ref="main", cron="7 5 * * *")
    assert preserved.id == created.id
    assert preserved.inputs == (("workflow", "audit.yml"), ("stale", "old"))
    synced = repo.schedule.ensure(
        "workshop: audit",
        ref="main",
        cron="7 5 * * *",
        inputs={"workflow": "balance.yml"},
    )
    assert synced.inputs == (("workflow", "balance.yml"),)
