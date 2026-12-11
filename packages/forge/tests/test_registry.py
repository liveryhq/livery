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


def _serve(
    monkeypatch: pytest.MonkeyPatch, body: bytes
) -> list[urllib.request.Request]:
    requests: list[urllib.request.Request] = []

    def fake_urlopen(request: urllib.request.Request, timeout: float = 0) -> _Answer:
        requests.append(request)
        return _Answer(body)

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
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

    monkeypatch.setattr(urllib.request, "urlopen", gone)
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

    monkeypatch.setattr(urllib.request, "urlopen", refused)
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
