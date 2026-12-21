"""Behavioral unit tests covering edge paths in core livery.forge modules.

Covers: _dev_tools, _dev, _merge_state, _registry, _http, and _github_app.
"""

from __future__ import annotations

import functools
import importlib.util
import io
import json
import urllib.error
import urllib.request
from email.message import Message
from http.client import HTTPMessage
from pathlib import Path
from typing import Any

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

import livery.forge._dev as dev_mod
import livery.forge._dev_tools as dev_tools
import livery.forge._github_app as github_app_mod
from livery.forge import (
    CombinedStatus,
    CreatedGitHubApp,
    ForgeError,
    GithubAppAuth,
    SimpleRegistry,
    classify_gitea_merge_refusal,
    classify_merge_refusal,
    exchange_manifest_code,
    sign_app_jwt,
)
from livery.forge._http import JsonClient, _origin, latest_timestamp
from livery.forge._registry import _StripCrossOriginAuthRedirect


class _FakeResponse:
    """Minimal urllib response supporting read() and context manager protocol."""

    def __init__(
        self,
        body: bytes,
        *,
        status: int = 200,
        headers: dict[str, str] | None = None,
    ) -> None:
        self._body = body
        self.status = status
        msg = Message()
        for key, value in (headers or {}).items():
            msg[key] = value
        self.headers = msg

    def read(self) -> bytes:
        return self._body

    def __enter__(self) -> _FakeResponse:
        return self

    def __exit__(self, *args: object) -> None:
        return None


class _ScriptedOpener:
    """Synthetic UrlOpener answering from a list of responses or exceptions."""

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
    url: str,
    status: int,
    body: bytes = b"err",
    *,
    headers: dict[str, str] | None = None,
) -> urllib.error.HTTPError:
    msg = HTTPMessage()
    for key, value in (headers or {}).items():
        msg[key] = value
    return urllib.error.HTTPError(url, status, "Error", msg, io.BytesIO(body))


@functools.lru_cache(maxsize=1)
def _rsa_pem() -> str:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    return key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode("ascii")


# --- _dev_tools & _dev --------------------------------------------------------


def test_dev_tools_declares_optional_docker() -> None:
    assert dev_tools.TOOLS == ("docker?",)


@pytest.mark.skipif(
    not dev_mod._FORGE_TESTS.is_dir(),
    reason="forge._dev conformance tasks mount only in a source checkout",
)
def test_dev_conformance_non_live_and_github_live_and_200_probe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    envs = tmp_path / "footman" / "lodge" / "envs" / "conformance"
    envs.mkdir(parents=True, exist_ok=True)
    (envs / "lodge.toml").write_text(
        'name = "conformance"\nforge = "gitea"\nmode = "host"\n'
        'url = "http://localhost:59001"\n',
        encoding="utf-8",
    )
    (envs / "env").write_text("FORGE_TOKEN=tok-ok\n", encoding="utf-8")

    probed: list[str] = []

    def _ok_urlopen(url: str, timeout: int = 5) -> _FakeResponse:
        del timeout
        probed.append(url)
        return _FakeResponse(b'{"version": "1.22.0"}')

    monkeypatch.setattr(urllib.request, "urlopen", _ok_urlopen)

    recorded: list[tuple[dict[str, str], tuple[str, ...]]] = []

    class _FakePytest:
        def opts(self, *, env: dict[str, str], **_kw: Any) -> Any:
            def _run(*args: str) -> None:
                recorded.append((env, args))

            return _run

    import livery.toolroom.tools as tools

    monkeypatch.setattr(tools, "pytest", _FakePytest())

    # Live gitea: exercises 200 urlopen answer.read() and lodge="" branch.
    dev_mod.conformance(backend="gitea", live=True)
    assert probed == ["http://localhost:59001/api/v1/version"]
    assert "FORGE_CONFORMANCE_LODGE" not in recorded[0][0]

    # Live github: exercises name not in _LOCAL_BACKENDS and FORGE_E2E_OWNER.
    dev_mod.conformance(backend="github", live=True)
    assert recorded[1][0]["FORGE_E2E_OWNER"] == "livery-forge-e2e"

    # Non-live replay: exercises live=False branch without probing lodges.
    dev_mod.conformance(backend="gitea", live=False)
    assert "FORGE_LIVE" not in recorded[2][0]


def test_dev_module_skips_task_registration_outside_source_checkout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import livery.footman as footman

    original_is_dir = Path.is_dir

    def _hide_forge_tests(self: Path) -> bool:
        if self.name == "tests" and self.parent.name == "forge":
            return False
        return original_is_dir(self)

    monkeypatch.setattr(Path, "is_dir", _hide_forge_tests)
    spec = importlib.util.spec_from_file_location(
        "_forge_dev_no_tests_probe", dev_mod.__file__
    )
    assert spec is not None and spec.loader is not None
    isolated = importlib.util.module_from_spec(spec)
    with footman.capture():
        spec.loader.exec_module(isolated)
    assert not hasattr(isolated, "conformance")
    assert not hasattr(isolated, "fixtures_record")


# --- _merge_state -------------------------------------------------------------


def test_merge_state_gitea_changes_requested_and_dispatch_branches() -> None:
    empty = CombinedStatus(state="none", contexts=0)

    rejected = classify_gitea_merge_refusal(
        "review has been rejected by a maintainer",
        combined=empty,
        item_state="open",
        merged=False,
    )
    assert rejected.state == "changes-requested"
    assert rejected.category == "recoverable"

    closed = classify_merge_refusal(
        "github",
        "Pull request is closed",
        combined=empty,
        item_state="closed",
        merged=False,
    )
    assert closed.state == "closed"
    assert closed.category == "terminal"

    via_gitea = classify_merge_refusal(
        "gitea",
        "Please try again later",
        combined=empty,
        item_state="open",
        merged=False,
    )
    assert via_gitea.state == "computing"


# --- _registry ----------------------------------------------------------------


def test_registry_redirect_handler_edge_branches(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    handler = _StripCrossOriginAuthRedirect()
    req = urllib.request.Request(
        "https://idx.example/simple/pkg/",
        headers={"Authorization": "Basic dXNlcjpwYXNz"},
    )
    same_origin = handler.redirect_request(
        req,
        io.BytesIO(),
        302,
        "Found",
        HTTPMessage(),
        "https://idx.example/simple/pkg/v2/",
    )
    assert same_origin is not None
    assert same_origin.get_header("Authorization") == "Basic dXNlcjpwYXNz"

    monkeypatch.setattr(
        urllib.request.HTTPRedirectHandler,
        "redirect_request",
        lambda *args, **kwargs: None,
    )
    assert (
        handler.redirect_request(
            req,
            io.BytesIO(),
            302,
            "Found",
            HTTPMessage(),
            "https://other.example/",
        )
        is None
    )


def test_registry_zip_unknown_extension_empty_version_and_non_dict_json() -> None:
    html_page = (
        "<html><body>"
        "<a href='pkg-1.0.0.zip'>pkg-1.0.0.zip</a>"
        "<a href='pkg-2.0.0.tar.bz2'>pkg-2.0.0.tar.bz2</a>"
        "<a href='pkg--.whl'>pkg--.whl</a>"
        "</body></html>"
    )
    opener = _ScriptedOpener([_FakeResponse(html_page.encode("utf-8"))])
    registry = SimpleRegistry("https://idx.example/simple", opener=opener)
    assert registry.versions("pkg") == ("1.0.0",)

    bad_json_opener = _ScriptedOpener([_FakeResponse(b'["1.0.0"]')])
    bad_registry = SimpleRegistry("https://idx.example/simple", opener=bad_json_opener)
    with pytest.raises(ForgeError, match="unexpected JSON"):
        bad_registry.versions("pkg")


# --- _http --------------------------------------------------------------------


def test_http_origin_ipv6_and_default_ports() -> None:
    assert _origin("http://[::1]:8080/api") == ("http", "[::1]:8080")
    assert _origin("https://forge.example:443/api") == ("https", "forge.example")
    assert _origin("http://forge.example:80/api") == ("http", "forge.example")


def test_http_upload_multipart_download_error_and_timestamps() -> None:
    opener = _ScriptedOpener(
        [
            _FakeResponse(b'{"id": 1}'),
            _FakeResponse(b""),
            _FakeResponse(b'{"id": 2}'),
            _FakeResponse(b""),
            _http_error("https://api.example/assets/1", 404, b"missing"),
        ]
    )
    client = JsonClient("https://api.example", headers={"Auth": "t"}, opener=opener)

    assert client.upload("/upload", b"abc", content_type="") == {"id": 1}
    assert opener.requests[0].get_header("Content-type") == "application/octet-stream"
    assert client.upload("/upload", b"def", content_type="text/plain") == {}

    assert client.multipart("/multi", "attachment", "a.txt", b"hello") == {"id": 2}
    assert client.multipart("/multi", "attachment", "b.txt", b"world") == {}

    with pytest.raises(ForgeError, match="HTTP 404 on GET /assets/1"):
        client.download("/assets/1")

    assert (
        latest_timestamp(
            ["not-a-timestamp", "2026-01-01T00:00:00", "2026-01-02T00:00Z"]
        )
        == "2026-01-02T00:00Z"
    )
    assert latest_timestamp(["not-a-timestamp"]) == "not-a-timestamp"


# --- _github_app --------------------------------------------------------------


def test_github_app_edge_branches(monkeypatch: pytest.MonkeyPatch) -> None:
    pem = _rsa_pem()

    # sign_app_jwt wraps ValueError from key.sign into ForgeError.
    class _FailingKey:
        def sign(self, *_args: Any, **_kwargs: Any) -> bytes:
            raise ValueError("key too small")

    monkeypatch.setattr(
        github_app_mod, "_load_rsa_private_key", lambda _p: _FailingKey()
    )
    with pytest.raises(ForgeError, match="invalid RSA private key: key too small"):
        sign_app_jwt(42, pem)
    monkeypatch.undo()

    # _parse_iso_timestamp edge branches: empty, non-Z offset, invalid, naive.
    assert github_app_mod._parse_iso_timestamp("", fallback=123.0) == 123.0
    assert (
        github_app_mod._parse_iso_timestamp("2026-01-01T00:00:00+00:00", fallback=0.0)
        == 1767225600.0
    )
    assert github_app_mod._parse_iso_timestamp("not-iso", fallback=456.0) == 456.0
    assert (
        github_app_mod._parse_iso_timestamp("2026-01-01T00:00:00", fallback=0.0)
        == 1767225600.0
    )

    # Enterprise API/web root + app_id property + error paths.
    opener = _ScriptedOpener(
        [
            _http_error(
                "https://ghe.example/api/v3/repos/o/r/installation", 500, b"boom"
            ),
            _FakeResponse(b'{"id": "bad"}'),
            _FakeResponse(b'{"id": 77}'),
            _FakeResponse(b'{"token": ""}'),
            _FakeResponse(
                json.dumps(
                    {
                        "token": "ghs_explicit",
                        "expires_at": "2099-01-01T00:00:00Z",
                    }
                ).encode()
            ),
        ]
    )
    auth = GithubAppAuth(
        99,
        pem,
        url="https://ghe.example",
        opener=opener,
        clock=lambda: 1_700_000_000.0,
    )
    assert auth.app_id == 99
    assert auth.install_url == "https://ghe.example/settings/installations"

    with pytest.raises(ForgeError, match="HTTP 500"):
        auth.installation_id("o", "r")

    with pytest.raises(ForgeError, match="carried no valid id"):
        auth.installation_id("o", "r")

    with pytest.raises(ForgeError, match="returned an empty token"):
        auth.mint_token("o", "r", repositories=["repo-a", "repo-b"])

    token = auth.mint_token("o", "r", repositories=["repo-a", "repo-b"])
    assert token.token == "ghs_explicit"
    assert token.repositories == ("repo-a", "repo-b")

    # CreatedGitHubApp.install_url fallbacks.
    with_slug = CreatedGitHubApp(
        app_id=1,
        slug="my-app",
        name="My App",
        pem=pem,
        html_url="",
        owner_login="o",
        client_id="c",
    )
    assert with_slug.install_url == "https://github.com/apps/my-app/installations/new"

    bare = CreatedGitHubApp(
        app_id=1,
        slug="",
        name="My App",
        pem=pem,
        html_url="",
        owner_login="o",
        client_id="c",
    )
    assert bare.install_url == "https://github.com/settings/installations"

    # exchange_manifest_code non-object JSON and invalid id.
    bad_exchange = _ScriptedOpener(
        [_FakeResponse(b'["not-an-object"]'), _FakeResponse(b'{"id": 0}')]
    )
    with pytest.raises(ForgeError, match="non-object JSON payload"):
        exchange_manifest_code("abc", opener=bad_exchange)
    with pytest.raises(ForgeError, match="invalid app id"):
        exchange_manifest_code("abc", opener=bad_exchange)
