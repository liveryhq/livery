"""Tests for GitHub App RS256 JWT signing, token minting, and Cargo registry URLs."""

from __future__ import annotations

import base64
import builtins
import functools
import io
import json
import subprocess
import sys
import urllib.error
import urllib.request
from datetime import UTC
from typing import Any

import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, padding, rsa

from livery.forge import (
    MANIFEST_PERMISSIONS,
    ROLE_PERMISSIONS,
    AppToken,
    CreatedGitHubApp,
    ForgeError,
    GiteaForge,
    GithubAppAuth,
    GithubForge,
    GitlabForge,
    Unsupported,
    build_app_manifest,
    exchange_manifest_code,
    manifest_form_url,
    parse_rsa_private_key_pem,
    render_manifest_redirect_html,
    sign_app_jwt,
)
from livery.forge.testing import FakeForge


@functools.lru_cache(maxsize=1)
def _test_rsa_keypair() -> tuple[int, int, int, str, str]:
    """Cached 2048-bit RSA keypair encoded as PKCS#1 and PKCS#8 PEM."""
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    nums = key.private_numbers()
    pub = nums.public_numbers
    pkcs1_pem = key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.TraditionalOpenSSL,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode("ascii")
    pkcs8_pem = key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode("ascii")
    return pub.n, pub.e, nums.d, pkcs1_pem, pkcs8_pem


@functools.lru_cache(maxsize=1)
def _test_ec_pem() -> str:
    """Cached non-RSA (EC P-256) private key PEM for key-type refusal tests."""
    key = ec.generate_private_key(ec.SECP256R1())
    return key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode("ascii")


@functools.lru_cache(maxsize=1)
def _test_encrypted_rsa_pem() -> str:
    """Cached encrypted PKCS#8 RSA PEM for refusal testing."""
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    return key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.BestAvailableEncryption(b"secret-pass"),
    ).decode("ascii")


class _StubResponse:
    def __init__(self, status: int, body: dict[str, Any]) -> None:
        self.status = status
        self._data = json.dumps(body).encode("utf-8")
        self.headers: dict[str, str] = {}

    def read(self) -> bytes:
        return self._data

    def __enter__(self) -> _StubResponse:
        return self

    def __exit__(self, *args: object) -> None:
        return None


class _FuncOpener:
    def __init__(self, handler: Any) -> None:
        self._handler = handler

    def open(self, request: urllib.request.Request, timeout: float = 30.0) -> Any:
        return self._handler(request, timeout=timeout)


def _make_opener(
    routes: dict[tuple[str, str], tuple[int, dict[str, Any]]],
    recorded: list[tuple[str, str, dict[str, Any] | None, str]],
) -> Any:
    def handler(request: urllib.request.Request, timeout: float = 30.0) -> Any:
        del timeout
        method = request.get_method()
        url = request.full_url
        raw_data = request.data
        body = (
            json.loads(raw_data.decode("utf-8"))
            if isinstance(raw_data, (bytes, bytearray))
            else None
        )
        auth = request.get_header("Authorization") or ""
        recorded.append((method, url, body, auth))
        for (route_method, suffix), (status, payload) in routes.items():
            if method == route_method and url.endswith(suffix):
                if status >= 400:
                    raise urllib.error.HTTPError(
                        url,
                        status,
                        "error",
                        hdrs={},  # type: ignore[arg-type]
                        fp=io.BytesIO(json.dumps(payload).encode("utf-8")),
                    )
                return _StubResponse(status, payload)
        raise urllib.error.HTTPError(
            url,
            404,
            "not found",
            hdrs={},  # type: ignore[arg-type]
            fp=io.BytesIO(b'{"message":"Not Found"}'),
        )

    return _FuncOpener(handler)


def test_pem_parsing_and_rs256_jwt_verification() -> None:
    n, e, d, pkcs1_pem, pkcs8_pem = _test_rsa_keypair()
    assert parse_rsa_private_key_pem(pkcs1_pem) == (n, e, d)
    assert parse_rsa_private_key_pem(pkcs8_pem) == (n, e, d)

    jwt1 = sign_app_jwt(12345, pkcs1_pem, now=1_700_000_000.0)
    jwt8 = sign_app_jwt(12345, pkcs8_pem, now=1_700_000_000.0)
    assert jwt1 == jwt8

    header_b64, payload_b64, sig_b64 = jwt1.split(".")
    header = json.loads(base64.urlsafe_b64decode(header_b64 + "=="))
    payload = json.loads(base64.urlsafe_b64decode(payload_b64 + "=="))
    assert header == {"alg": "RS256", "typ": "JWT"}
    assert payload == {
        "iat": 1_700_000_000 - 60,
        "exp": 1_700_000_000 + 540,
        "iss": "12345",
    }

    # Verify RSASSA-PKCS1-v1_5 SHA-256 signature with PyCA cryptography.
    sig_bytes = base64.urlsafe_b64decode(sig_b64 + "=" * (-len(sig_b64) % 4))
    public_key = rsa.RSAPublicNumbers(e=e, n=n).public_key()
    public_key.verify(
        sig_bytes,
        f"{header_b64}.{payload_b64}".encode("ascii"),
        padding.PKCS1v15(),
        hashes.SHA256(),
    )


def test_forge_stays_stdlib_only_at_import_and_missing_extra_refuses(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """livery.forge loads no crypto at import; missing extra names github-app."""
    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys, livery.forge;"
            " assert 'cryptography' not in sys.modules;"
            " assert 'nacl' not in sys.modules",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr

    _, _, _, pkcs1_pem, _ = _test_rsa_keypair()
    real_import = builtins.__import__

    def blocked_import(
        name: str,
        globals: Any = None,
        locals: Any = None,
        fromlist: Any = (),
        level: int = 0,
    ) -> Any:
        if name == "cryptography" or name.startswith("cryptography."):
            raise ModuleNotFoundError("No module named 'cryptography'")
        return real_import(name, globals, locals, fromlist, level)

    monkeypatch.setattr(builtins, "__import__", blocked_import)
    with pytest.raises(ForgeError, match=r"livery-forge\[github-app\]"):
        sign_app_jwt(42, pkcs1_pem)
    with pytest.raises(ForgeError, match=r"livery-forge\[github-app\]"):
        parse_rsa_private_key_pem(pkcs1_pem)


@pytest.mark.parametrize(
    ("bad_pem", "match"),
    [
        ("", "PEM block"),
        (
            "-----BEGIN RSA PRIVATE KEY-----\n!!!\n-----END RSA PRIVATE KEY-----",
            "invalid RSA private key",
        ),
        (
            "-----BEGIN RSA PRIVATE KEY-----\n"
            + base64.b64encode(b"\x02\x01\x01").decode("ascii")
            + "\n-----END RSA PRIVATE KEY-----",
            "invalid RSA private key",
        ),
    ],
)
def test_invalid_pem_refuses_cleanly(bad_pem: str, match: str) -> None:
    with pytest.raises(ForgeError, match=match):
        parse_rsa_private_key_pem(bad_pem)


def test_non_rsa_and_encrypted_pems_refuse_cleanly() -> None:
    with pytest.raises(ForgeError, match="not an RSA key"):
        parse_rsa_private_key_pem(_test_ec_pem())
    with pytest.raises(ForgeError, match="invalid RSA private key"):
        parse_rsa_private_key_pem(_test_encrypted_rsa_pem())


def test_invalid_app_id_and_lifetime_refuse() -> None:
    _, _, _, pkcs1_pem, _ = _test_rsa_keypair()
    with pytest.raises(ForgeError, match="invalid GitHub App ID"):
        sign_app_jwt(0, pkcs1_pem)
    with pytest.raises(ForgeError, match="invalid GitHub App ID"):
        GithubAppAuth(-1, pkcs1_pem)
    with pytest.raises(ForgeError, match="invalid GitHub App JWT lifetime"):
        sign_app_jwt(42, pkcs1_pem, lifetime=601)


def test_a_missing_installation_refuses_naming_the_install_page() -> None:
    _, _, _, pkcs1_pem, _ = _test_rsa_keypair()
    recorded: list[tuple[str, str, dict[str, Any] | None, str]] = []
    auth = GithubAppAuth(
        99,
        pkcs1_pem,
        opener=_make_opener({}, recorded),
    )
    with pytest.raises(
        ForgeError, match=r"not installed on acme/demo.*settings/installations"
    ):
        auth.mint_token("acme", "demo")


def test_a_mint_asks_only_for_the_roles_permissions_and_refreshes_past_hour() -> None:
    _, _, _, pkcs1_pem, _ = _test_rsa_keypair()
    clock_now = [1_700_000_000.0]
    mint_count = [0]
    recorded: list[tuple[str, str, dict[str, Any] | None, str]] = []

    def opener(request: urllib.request.Request, timeout: float = 30.0) -> Any:
        del timeout
        method = request.get_method()
        url = request.full_url
        raw_data = request.data
        body = (
            json.loads(raw_data.decode("utf-8"))
            if isinstance(raw_data, (bytes, bytearray))
            else None
        )
        recorded.append((method, url, body, request.get_header("Authorization") or ""))
        if url.endswith("/repos/acme/demo/installation"):
            return _StubResponse(200, {"id": 777})
        if url.endswith("/orgs/acme/installation"):
            return _StubResponse(200, {"id": 888})
        if "/access_tokens" in url:
            mint_count[0] += 1
            # Return expiry 1 hour after the current simulated clock.
            from datetime import datetime

            exp = datetime.fromtimestamp(clock_now[0] + 3600.0, tz=UTC).strftime(
                "%Y-%m-%dT%H:%M:%SZ"
            )
            return _StubResponse(
                201,
                {
                    "token": f"ghs_tok_{mint_count[0]}",
                    "expires_at": exp,
                    "permissions": (body or {}).get("permissions", {}),
                },
            )
        raise AssertionError(f"unexpected URL {url}")

    auth = GithubAppAuth(
        101,
        pkcs1_pem,
        opener=_FuncOpener(opener),
        clock=lambda: clock_now[0],
        refresh_margin=300.0,
    )

    first = auth.mint_token("acme", "demo", role="automation")
    assert first.token == "ghs_tok_1"
    assert first.installation_id == 777
    assert dict(first.permissions) == ROLE_PERMISSIONS["automation"]
    assert first.repositories == ("demo",)
    # Cached hit within the hour does not re-mint.
    clock_now[0] += 1800.0
    second = auth.mint_token("acme", "demo", role="automation")
    assert second == first
    assert mint_count[0] == 1

    # Advance past refresh margin (56 min -> 4 min left < 5 min margin): re-mints!
    clock_now[0] += 1560.0
    third = auth.mint_token("acme", "demo", role="automation")
    assert third.token == "ghs_tok_2"
    assert mint_count[0] == 2

    # Org role requests org permissions and omits single-repo scoping.
    org_tok = auth.mint_token("acme", role="org")
    assert org_tok.installation_id == 888
    assert org_tok.repositories == ()
    assert dict(org_tok.permissions) == ROLE_PERMISSIONS["org"]

    # Explicit invalidate forces a re-mint even while valid.
    auth.invalidate()
    fourth = auth.mint_token("acme", "demo", role="automation")
    assert fourth.token == "ghs_tok_4"
    assert AppToken("t", expires_at=1000.0, installation_id=1).is_valid(
        now=500.0, margin=300.0
    )
    assert not AppToken("t", expires_at=1000.0, installation_id=1).is_valid(
        now=800.0, margin=300.0
    )


def test_github_forge_connect_app_mints_and_authenticates() -> None:
    _, _, _, pkcs1_pem, _ = _test_rsa_keypair()
    recorded: list[tuple[str, str, dict[str, Any] | None, str]] = []
    routes: dict[tuple[str, str], tuple[int, dict[str, Any]]] = {
        ("GET", "/repos/acme/demo/installation"): (
            200,
            {"id": 500, "app_slug": "liveryhq"},
        ),
        ("POST", "/app/installations/500/access_tokens"): (
            201,
            {"token": "ghs_connected", "expires_at": "2099-01-01T00:00:00Z"},
        ),
        # Real GitHub rejects GET /user for ghs_ installation tokens with 403!
        ("GET", "/user"): (
            403,
            {"message": "Resource not accessible by integration"},
        ),
    }
    forge = GithubForge.connect_app(
        42,
        pkcs1_pem,
        owner="acme",
        repo="demo",
        role="admin",
        opener=_make_opener(routes, recorded),
    )
    assert forge.token == "ghs_connected"
    assert forge.whoami() == "liveryhq[bot]"
    assert not any(path == "/user" for _, path, _, _ in recorded)

    # Raw ghs_ integration token (e.g. GITHUB_TOKEN without app_slug) falls back
    # to github-actions[bot], while unrelated 403 errors still raise ForgeError.
    raw_integration = GithubForge.connect(
        token="ghs_actions", opener=_make_opener(routes, recorded)
    )
    assert raw_integration.whoami() == "github-actions[bot]"

    other_403_routes: dict[tuple[str, str], tuple[int, dict[str, Any]]] = {
        ("GET", "/user"): (403, {"message": "API rate limit exceeded"}),
    }
    blocked = GithubForge.connect(
        token="ghp_blocked", opener=_make_opener(other_403_routes, recorded)
    )
    with pytest.raises(ForgeError, match="API rate limit exceeded"):
        blocked.whoami()


def test_automation_role_includes_checks_and_statuses_read() -> None:
    assert ROLE_PERMISSIONS["automation"]["checks"] == "read"
    assert ROLE_PERMISSIONS["automation"]["statuses"] == "read"


def test_github_forge_connect_app_refreshes_token_across_hour_boundary() -> None:
    """JsonClient refreshes an expired GitHub App installation token automatically."""
    from datetime import datetime

    _, _, _, pkcs1_pem, _ = _test_rsa_keypair()
    clock_now = [1_700_000_000.0]
    mint_count = [0]
    user_auths: list[str] = []

    def handler(request: urllib.request.Request, timeout: float = 30.0) -> Any:
        del timeout
        url = request.full_url
        auth = request.get_header("Authorization") or ""
        if url.endswith("/repos/acme/demo/installation"):
            return _StubResponse(200, {"id": 500})
        if "/access_tokens" in url:
            mint_count[0] += 1
            exp = datetime.fromtimestamp(clock_now[0] + 3600.0, tz=UTC).strftime(
                "%Y-%m-%dT%H:%M:%SZ"
            )
            return _StubResponse(
                201,
                {"token": f"ghs_refresh_{mint_count[0]}", "expires_at": exp},
            )
        if url.endswith("/user"):
            user_auths.append(auth)
            return _StubResponse(200, {"login": "livery-bot[bot]"})
        raise AssertionError(f"unexpected URL {url}")

    forge = GithubForge.connect_app(
        42,
        pkcs1_pem,
        owner="acme",
        repo="demo",
        role="automation",
        opener=_FuncOpener(handler),
        clock=lambda: clock_now[0],
    )
    assert forge.whoami() == "livery-bot[bot]"
    assert user_auths == ["Bearer ghs_refresh_1"]
    assert mint_count[0] == 1

    # Advance past the 1-hour expiry minus refresh margin: next API call re-mints!
    clock_now[0] += 3400.0
    assert forge.whoami() == "livery-bot[bot]"
    assert user_auths == ["Bearer ghs_refresh_1", "Bearer ghs_refresh_2"]
    assert mint_count[0] == 2
    assert forge.token == "ghs_refresh_2"


def test_cargo_registry_url_across_backends() -> None:
    gitea = GiteaForge.connect(url="http://gitea.local:3000", token="t")
    assert (
        gitea.registry_url("cargo", "acme")
        == "http://gitea.local:3000/api/packages/acme/cargo"
    )

    github = GithubForge.connect(token="t")
    with pytest.raises(Unsupported, match="cargo"):
        github.registry_url("cargo", "acme")

    gitlab = GitlabForge.connect(url="https://gitlab.example", token="t")
    with pytest.raises(Unsupported, match="cargo"):
        gitlab.registry_url("cargo", "acme")

    fake = FakeForge()
    assert (
        fake.registry_url("cargo", "acme")
        == "https://fake.example/api/packages/acme/cargo"
    )


def test_build_app_manifest_defaults_and_presets() -> None:
    auto = build_app_manifest(
        "acme-automation",
        url="https://github.com/acme/demo",
        redirect_url="http://127.0.0.1:4321/callback",
    )
    assert auto == {
        "name": "acme-automation",
        "url": "https://github.com/acme/demo",
        "redirect_url": "http://127.0.0.1:4321/callback",
        "public": False,
        "default_permissions": {
            "actions": "write",
            "checks": "read",
            "contents": "write",
            "issues": "write",
            "metadata": "read",
            "pull_requests": "write",
            "statuses": "read",
            "workflows": "write",
        },
        "default_events": [],
    }
    assert "hook_attributes" not in auto

    admin = build_app_manifest(
        "acme-admin",
        url="https://github.com/acme/demo",
        redirect_url="http://127.0.0.1:4321/callback",
        role="admin",
        description="Govern settings",
    )
    assert admin["default_permissions"] == MANIFEST_PERMISSIONS["admin"]
    assert admin["description"] == "Govern settings"
    assert "hook_attributes" not in admin

    custom = build_app_manifest(
        "custom-app",
        url="https://example.com",
        redirect_url="http://127.0.0.1:9/cb",
        permissions={"contents": "read"},
        events=("push", "pull_request"),
        webhook_url="https://hooks.example.com/github",
        public=True,
    )
    assert custom["default_permissions"] == {"contents": "read"}
    assert custom["default_events"] == ["push", "pull_request"]
    assert custom["hook_attributes"] == {
        "url": "https://hooks.example.com/github",
        "active": True,
    }
    assert custom["public"] is True

    with pytest.raises(ForgeError, match="non-empty name"):
        build_app_manifest("   ", url="https://x", redirect_url="http://127.0.0.1/cb")
    with pytest.raises(ForgeError, match="non-empty url"):
        build_app_manifest("app", url="", redirect_url="http://127.0.0.1/cb")
    with pytest.raises(ForgeError, match="non-empty redirect_url"):
        build_app_manifest("app", url="https://x", redirect_url="")


def test_manifest_form_url_personal_org_and_ghe() -> None:
    assert manifest_form_url() == "https://github.com/settings/apps/new"
    assert (
        manifest_form_url("acme", is_org=True)
        == "https://github.com/organizations/acme/settings/apps/new"
    )
    assert (
        manifest_form_url("acme corp", is_org=True, web_url="https://ghe.example.com/")
        == "https://ghe.example.com/organizations/acme%20corp/settings/apps/new"
    )
    assert (
        manifest_form_url(is_org=False, web_url="https://ghe.example.com/")
        == "https://ghe.example.com/settings/apps/new"
    )
    with pytest.raises(ForgeError, match="non-empty owner"):
        manifest_form_url("", is_org=True)


def test_render_manifest_redirect_html_escapes_action_and_payload() -> None:
    manifest = build_app_manifest(
        'acme "bot" <script>&',
        url="https://github.com/acme/demo",
        redirect_url="http://127.0.0.1:9999/callback",
    )
    page = render_manifest_redirect_html(
        'https://github.com/organizations/acme/settings/apps/new?foo=1&bar="2"',
        manifest,
        state="tok+1/2=",
    )
    assert 'method="post"' in page
    assert (
        'action="https://github.com/organizations/acme/settings/apps/new'
        '?foo=1&amp;bar=&quot;2&quot;&amp;state=tok%2B1%2F2%3D"'
    ) in page
    # Raw unescaped tags/quotes from the manifest must never appear in HTML.
    assert "<script>&" not in page
    assert "&lt;script&gt;&amp;" in page
    assert 'document.getElementById("manifest-form").submit()' in page

    with pytest.raises(ForgeError, match="non-empty action_url"):
        render_manifest_redirect_html("", manifest, state="abc")
    with pytest.raises(ForgeError, match="non-empty state"):
        render_manifest_redirect_html(
            "https://github.com/settings/apps/new", manifest, state=""
        )


def test_exchange_manifest_code_success_and_error_paths() -> None:
    _, _, _, pkcs1_pem, _ = _test_rsa_keypair()
    recorded: list[tuple[str, str, dict[str, Any] | None, str]] = []
    routes: dict[tuple[str, str], tuple[int, dict[str, Any]]] = {
        ("POST", "/app-manifests/one-time-code/conversions"): (
            201,
            {
                "id": 4242,
                "slug": "acme-automation",
                "name": "Acme Automation",
                "pem": pkcs1_pem,
                "html_url": "https://github.com/apps/acme-automation",
                "owner": {"login": "acme"},
                "client_id": "Iv1.abc123",
            },
        ),
    }
    created = exchange_manifest_code(
        "one-time-code", opener=_make_opener(routes, recorded)
    )
    assert created == CreatedGitHubApp(
        app_id=4242,
        slug="acme-automation",
        name="Acme Automation",
        pem=pkcs1_pem,
        html_url="https://github.com/apps/acme-automation",
        owner_login="acme",
        client_id="Iv1.abc123",
    )
    assert created.install_url == (
        "https://github.com/apps/acme-automation/installations/new"
    )
    assert recorded[0][0] == "POST"
    assert recorded[0][1].endswith("/app-manifests/one-time-code/conversions")

    # HTTP error propagates as ForgeError with status.
    with pytest.raises(ForgeError, match="HTTP 404") as err_info:
        exchange_manifest_code("expired-code", opener=_make_opener({}, []))
    assert err_info.value.status == 404

    # Invalid JSON raises ForgeError.
    class _BadJsonOpener:
        def open(self, request: urllib.request.Request, timeout: float = 30.0) -> Any:
            del request, timeout

            class _Resp:
                status = 201

                def __init__(self) -> None:
                    self.headers: dict[str, str] = {}

                def read(self) -> bytes:
                    return b"not-valid-json{"

            return _Resp()

    with pytest.raises(ForgeError, match="invalid JSON"):
        exchange_manifest_code("code-bad-json", opener=_BadJsonOpener())

    # Empty code / missing PEM refused.
    with pytest.raises(ForgeError, match="cannot be empty"):
        exchange_manifest_code("  ")
    no_pem_routes = {
        ("POST", "/app-manifests/no-pem/conversions"): (201, {"id": 9, "pem": ""})
    }
    with pytest.raises(ForgeError, match="no private key PEM"):
        exchange_manifest_code("no-pem", opener=_make_opener(no_pem_routes, []))
