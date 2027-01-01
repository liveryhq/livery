"""livery.forge.SimpleRegistry against JSON and HTML simple indexes."""

from __future__ import annotations

import base64
import io
import json
import urllib.error
import urllib.request
from email.message import Message
from typing import Any

import pytest

from livery.forge import ForgeError, SimpleRegistry


def _anchor(filename: str) -> str:
    return f'<a href="/x/{filename}#sha256=aa">{filename}</a><br/>'


_HTML_PAGE = "\n".join(
    [
        "<!DOCTYPE html>",
        "<html>",
        "  <head><title>Links for livery-forge</title></head>",
        "  <body><h1>Links for livery-forge</h1>",
        _anchor("livery_forge-0.1.0-py3-none-any.whl"),
        _anchor("livery_forge-0.1.0.tar.gz"),
        _anchor("livery_forge-0.2.0-py3-none-any.whl"),
        _anchor("unrelated-9.9.9.tar.gz"),
        "  </body>",
        "</html>",
    ]
)


class _Answer(io.BytesIO):
    def __init__(self, body: bytes) -> None:
        super().__init__(body)
        self.headers = Message()

    def __enter__(self) -> _Answer:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


class _FakeOpener:
    def __init__(self, handler: Any) -> None:
        self._handler = handler

    def open(self, request: urllib.request.Request, /, *, timeout: float = 30.0) -> Any:
        return self._handler(request, timeout=timeout)


def _serve(
    monkeypatch: pytest.MonkeyPatch, body: bytes
) -> list[urllib.request.Request]:
    requests: list[urllib.request.Request] = []

    def fake_open(request: urllib.request.Request, timeout: float = 0) -> _Answer:
        del timeout
        requests.append(request)
        return _Answer(body)

    monkeypatch.setattr(
        "livery.forge._registry._default_registry_opener",
        lambda: _FakeOpener(fake_open),
    )
    return requests


# The fallback first: an HTML-only index (Gitea's registry) answers
# PEP 503 anchors, and the probe must read the versions from them.


def test_an_html_only_index_answers_through_its_anchors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _serve(monkeypatch, _HTML_PAGE.encode())
    registry = SimpleRegistry("http://forge.example/api/packages/o/pypi/simple")
    assert registry.versions("livery-forge") == ("0.1.0", "0.2.0")


def test_an_html_page_without_this_name_answers_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _serve(monkeypatch, _HTML_PAGE.encode())
    registry = SimpleRegistry("http://forge.example/simple")
    assert registry.versions("other-name") == ()


def test_an_answer_in_neither_format_raises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _serve(monkeypatch, b"stream timeout")
    registry = SimpleRegistry("http://forge.example/simple")
    with pytest.raises(ForgeError, match="neither PEP 691 JSON nor PEP 503 HTML"):
        registry.versions("livery-forge")


def test_a_missing_name_is_the_empty_answer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def gone(request: urllib.request.Request, timeout: float = 0) -> Any:
        raise urllib.error.HTTPError(
            request.full_url, 404, "not found", Message(), None
        )

    monkeypatch.setattr(
        "livery.forge._registry._default_registry_opener",
        lambda: _FakeOpener(gone),
    )
    registry = SimpleRegistry("http://forge.example/simple")
    assert registry.versions("never-published") == ()


def test_a_json_index_answers_its_versions_and_gets_asked_for_json(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    body = json.dumps({"versions": ["0.1.0", "0.2.0"]}).encode()
    requests = _serve(monkeypatch, body)
    registry = SimpleRegistry("https://pypi.org/simple", token="t")
    assert registry.versions("Livery_Forge") == ("0.1.0", "0.2.0")
    accept = requests[0].get_header("Accept", "")
    assert "application/vnd.pypi.simple.v1+json" in accept
    assert requests[0].full_url.endswith("/livery-forge/")


# The credential paths, refusals and header shape before the happy
# path: an authenticated index (a forge's own registry) is the case
# that forces them.


def test_a_refused_credential_names_the_status(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def refused(request: urllib.request.Request, timeout: float = 0) -> Any:
        raise urllib.error.HTTPError(
            request.full_url, 401, "unauthorized", Message(), None
        )

    monkeypatch.setattr(
        "livery.forge._registry._default_registry_opener",
        lambda: _FakeOpener(refused),
    )
    registry = SimpleRegistry("http://forge.example/simple", token="wrong")
    with pytest.raises(ForgeError, match="HTTP 401"):
        registry.versions("livery-forge")


def test_an_anonymous_read_sends_no_authorization(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    requests = _serve(monkeypatch, json.dumps({"versions": []}).encode())
    SimpleRegistry("http://forge.example/simple").versions("livery-forge")
    assert requests[0].get_header("Authorization") is None


def test_the_token_rides_as_basic_auth_with_the_token_user(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    requests = _serve(monkeypatch, json.dumps({"versions": []}).encode())
    SimpleRegistry("http://forge.example/simple", token="t").versions("livery-forge")
    credential = base64.b64encode(b"__token__:t").decode()
    assert requests[0].get_header("Authorization") == f"Basic {credential}"


def test_a_named_user_rides_in_the_basic_credential(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    requests = _serve(monkeypatch, json.dumps({"versions": []}).encode())
    SimpleRegistry(
        "http://forge.example/api/packages/o/pypi/simple",
        token="t",
        username="livery-admin",
    ).versions("livery-forge")
    credential = base64.b64encode(b"livery-admin:t").decode()
    assert requests[0].get_header("Authorization") == f"Basic {credential}"


def test_forge_registry_url_open_protocols() -> None:
    """Forge.registry_url accepts open protocol names and refuses unsupported ones."""
    from livery.forge import GiteaForge, GithubForge, GitlabForge, Unsupported
    from livery.forge.testing import FakeForge

    gitea = GiteaForge(api_base="http://localhost:3000/api/v1", token="t")
    github = GithubForge("https://api.github.com", token="t")
    ghe = GithubForge("https://git.corp.example/api/v3", token="t")
    gitlab = GitlabForge("https://gitlab.com/api/v4", token="t")
    fake = FakeForge()

    # Refusals first: unknown protocols, enterprise GitHub, and GitLab decline cleanly.
    with pytest.raises(Unsupported, match="no 'bogus' package registry"):
        gitea.registry_url("bogus", "acme")
    with pytest.raises(Unsupported, match="no 'bogus' package registry"):
        gitea.admin.list_packages("acme", kind="bogus")
    with pytest.raises(Unsupported, match="no 'bogus' package registry"):
        gitea.admin.delete_package_version("acme", "bogus", "pkg", "1.0.0")
    with pytest.raises(Unsupported, match="hosts no python registry"):
        github.registry_url("python", "acme")
    with pytest.raises(Unsupported, match="enterprise install"):
        ghe.registry_url("oci", "acme")
    with pytest.raises(Unsupported, match="not derivable"):
        gitlab.registry_url("npm", "acme")
    with pytest.raises(Unsupported, match="does not support"):
        gitlab.admin.list_packages("acme", kind="bogus", repo="demo")
    with pytest.raises(Unsupported, match="must not be empty"):
        fake.registry_url("  ", "acme")

    # Gitea serves standard aliases and every Gitea package protocol uniformly.
    assert (
        gitea.registry_url("python", "acme")
        == "http://localhost:3000/api/packages/acme/pypi"
    )
    assert (
        gitea.registry_url("pypi", "acme")
        == "http://localhost:3000/api/packages/acme/pypi"
    )
    assert (
        gitea.registry_url("npm", "acme")
        == "http://localhost:3000/api/packages/acme/npm"
    )
    assert (
        gitea.registry_url("cargo", "acme")
        == "http://localhost:3000/api/packages/acme/cargo"
    )
    assert (
        gitea.registry_url("nuget", "acme")
        == "http://localhost:3000/api/packages/acme/nuget"
    )
    assert gitea.registry_url("container", "acme") == "localhost:3000/acme"
    assert gitea.registry_url("oci", "acme") == "localhost:3000/acme"

    # GitHub serves OCI (ghcr.io) and npm on github.com.
    assert github.registry_url("container", "acme") == "ghcr.io/acme"
    assert github.registry_url("oci", "acme") == "ghcr.io/acme"
    assert github.registry_url("npm", "acme") == "https://npm.pkg.github.com"

    # FakeForge answers deterministic URLs for arbitrary protocol names.
    assert fake.registry_url("oci", "acme") == "registry.fake.example/acme"
    assert (
        fake.registry_url("npm", "acme") == "https://fake.example/api/packages/acme/npm"
    )


def test_cross_origin_redirect_strips_authorization_header(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """SimpleRegistry drops Authorization when redirected to another origin."""
    import http.server
    import threading

    for var in (
        "HTTP_PROXY",
        "http_proxy",
        "HTTPS_PROXY",
        "https_proxy",
        "ALL_PROXY",
        "all_proxy",
    ):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")

    seen_origin_a: list[str | None] = []
    seen_origin_b: list[str | None] = []

    class _TargetHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            seen_origin_b.append(self.headers.get("Authorization"))
            payload = json.dumps({"versions": ["1.2.3"]}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/vnd.pypi.simple.v1+json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, format: str, *args: object) -> None:
            del format, args

    target_server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _TargetHandler)
    target_port = target_server.server_address[1]

    class _RedirectHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            seen_origin_a.append(self.headers.get("Authorization"))
            self.send_response(302)
            self.send_header(
                "Location", f"http://127.0.0.1:{target_port}/simple/livery-forge/"
            )
            self.end_headers()

        def log_message(self, format: str, *args: object) -> None:
            del format, args

    origin_server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _RedirectHandler)
    origin_port = origin_server.server_address[1]
    t_a = threading.Thread(
        target=origin_server.serve_forever, args=(0.01,), daemon=True
    )
    t_b = threading.Thread(
        target=target_server.serve_forever, args=(0.01,), daemon=True
    )
    t_a.start()
    t_b.start()
    try:
        registry = SimpleRegistry(
            f"http://127.0.0.1:{origin_port}/simple",
            token="secret-pypi-token",
        )
        assert registry.versions("livery-forge") == ("1.2.3",)
    finally:
        origin_server.shutdown()
        target_server.shutdown()
        origin_server.server_close()
        target_server.server_close()

    expected_auth = "Basic " + base64.b64encode(b"__token__:secret-pypi-token").decode(
        "ascii"
    )
    assert seen_origin_a == [expected_auth]
    assert seen_origin_b == [None]


def test_pep503_normalisation_and_pep691_v1_files_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """PEP 503 collapses runs of [-_.], and PEP 691 v1.0 files fallback works."""
    body = json.dumps(
        {
            "meta": {"api-version": "1.0"},
            "name": "my-cool-pkg",
            "files": [
                {"filename": "my_cool_pkg-1.2.3-py3-none-any.whl"},
                {"filename": "my_cool_pkg-1.2.3.tar.gz"},
                {"filename": "my_cool_pkg-2.0.0-py3-none-any.whl"},
                {"filename": "other_pkg-9.9.9.tar.gz"},
            ],
        }
    ).encode("utf-8")
    requests = _serve(monkeypatch, body)
    registry = SimpleRegistry("https://index.example/simple")
    assert registry.versions("My.Cool__Pkg") == ("1.2.3", "2.0.0")
    assert requests[0].full_url == "https://index.example/simple/my-cool-pkg/"


def test_registry_maps_transport_errors_to_forge_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """URLError, OSError, and HTTPException all surface as ForgeError."""
    import http.client

    for exc in (
        http.client.RemoteDisconnected("closed"),
        OSError("connection reset"),
        urllib.error.URLError("unreachable"),
    ):

        def _boom(
            request: urllib.request.Request,
            timeout: float = 0,
            *,
            _exc: Exception = exc,
        ) -> Any:
            del request, timeout
            raise _exc

        monkeypatch.setattr(
            "livery.forge._registry._default_registry_opener",
            lambda _fn=_boom: _FakeOpener(_fn),
        )
        registry = SimpleRegistry("https://index.example/simple")
        with pytest.raises(ForgeError, match="is unreachable"):
            registry.versions("livery-forge")
