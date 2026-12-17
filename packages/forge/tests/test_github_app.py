"""Tests for GitHub App RS256 JWT signing, token minting, and Cargo registry URLs."""

from __future__ import annotations

import base64
import hashlib
import io
import json
import urllib.error
import urllib.request
from datetime import UTC
from typing import Any

import pytest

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


def _der_len(length: int) -> bytes:
    if length < 0x80:
        return bytes([length])
    raw = length.to_bytes((length.bit_length() + 7) // 8, "big")
    return bytes([0x80 | len(raw)]) + raw


def _der_tlv(tag: int, body: bytes) -> bytes:
    return bytes([tag]) + _der_len(len(body)) + body


def _der_int(value: int) -> bytes:
    raw = value.to_bytes((value.bit_length() + 7) // 8 or 1, "big")
    if raw[0] & 0x80:
        raw = b"\x00" + raw
    return _der_tlv(0x02, raw)


def _test_rsa_keypair() -> tuple[int, int, int, str, str]:
    """Deterministic 512-bit RSA keypair encoded as PKCS#1 and PKCS#8 PEM."""
    # Two distinct 256-bit primes for fast, deterministic pure-Python unit testing.
    p = (
        0xD57E6C4D72A3E9B8F043C5A689E1F34B * 0x100000000000000000000000000000000
        + 0x91B2C3D4E5F60718293A4B5C6D7E8F3D
    )
    q = (
        0xE123456789ABCDEF0123456789ABCDEF * 0x100000000000000000000000000000000
        + 0xFEDCBA9876543210FEDCBA987654321F
    )
    # Find next probable primes with small deterministic Miller-Rabin.
    p = _next_prime(p)
    q = _next_prime(q)
    n = p * q
    phi = (p - 1) * (q - 1)
    e = 65537
    d = pow(e, -1, phi)

    pkcs1_body = b"".join(
        [
            _der_int(0),
            _der_int(n),
            _der_int(e),
            _der_int(d),
            _der_int(p),
            _der_int(q),
            _der_int(d % (p - 1)),
            _der_int(d % (q - 1)),
            _der_int(pow(q, -1, p)),
        ]
    )
    pkcs1_der = _der_tlv(0x30, pkcs1_body)
    pkcs1_pem = (
        "-----BEGIN RSA PRIVATE KEY-----\n"
        + base64.encodebytes(pkcs1_der).decode("ascii")
        + "-----END RSA PRIVATE KEY-----\n"
    )

    rsa_oid = _der_tlv(0x06, bytes.fromhex("2a864886f70d010101"))
    alg_id = _der_tlv(0x30, rsa_oid + _der_tlv(0x05, b""))
    pkcs8_der = _der_tlv(0x30, _der_int(0) + alg_id + _der_tlv(0x04, pkcs1_der))
    pkcs8_pem = (
        "-----BEGIN PRIVATE KEY-----\n"
        + base64.encodebytes(pkcs8_der).decode("ascii")
        + "-----END PRIVATE KEY-----\n"
    )
    return n, e, d, pkcs1_pem, pkcs8_pem


def _is_probable_prime(n: int) -> bool:
    if n < 2 or n % 2 == 0:
        return n == 2
    d, r = n - 1, 0
    while d % 2 == 0:
        d //= 2
        r += 1
    for a in (2, 3, 5, 7, 11, 13, 17):
        x = pow(a, d, n)
        if x in (1, n - 1):
            continue
        for _ in range(r - 1):
            x = pow(x, 2, n)
            if x == n - 1:
                break
        else:
            return False
    return True


def _next_prime(start: int) -> int:
    cand = start | 1
    while not _is_probable_prime(cand):
        cand += 2
    return cand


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

    # Verify RSASSA-PKCS1-v1_5 signature mathematically using public (n, e).
    sig_bytes = base64.urlsafe_b64decode(sig_b64 + "=" * (-len(sig_b64) % 4))
    key_bytes = (n.bit_length() + 7) // 8
    recovered = pow(int.from_bytes(sig_bytes, "big"), e, n).to_bytes(key_bytes, "big")
    sha256_prefix = bytes.fromhex("3031300d060960864801650304020105000420")
    expected_digest = hashlib.sha256(
        f"{header_b64}.{payload_b64}".encode("ascii")
    ).digest()
    assert recovered.startswith(b"\x00\x01\xff")
    assert recovered.endswith(b"\x00" + sha256_prefix + expected_digest)


@pytest.mark.parametrize(
    ("bad_pem", "match"),
    [
        ("", "PEM block"),
        (
            "-----BEGIN EC PRIVATE KEY-----\nAA==\n-----END EC PRIVATE KEY-----",
            "unsupported PEM",
        ),
        (
            "-----BEGIN RSA PRIVATE KEY-----\n!!!\n-----END RSA PRIVATE KEY-----",
            "bad base64",
        ),
        (
            "-----BEGIN RSA PRIVATE KEY-----\n"
            + base64.b64encode(b"\x02\x01\x01").decode("ascii")
            + "\n-----END RSA PRIVATE KEY-----",
            "PKCS#1 SEQUENCE",
        ),
        (
            "-----BEGIN PRIVATE KEY-----\n"
            + base64.b64encode(
                _der_tlv(
                    0x30,
                    _der_int(0)
                    + _der_tlv(0x30, _der_tlv(0x06, b"\x01\x02"))
                    + _der_tlv(0x04, b""),
                )
            ).decode("ascii")
            + "\n-----END PRIVATE KEY-----",
            "not an RSA key",
        ),
    ],
)
def test_invalid_pem_refuses_cleanly(bad_pem: str, match: str) -> None:
    with pytest.raises(ForgeError, match=match):
        parse_rsa_private_key_pem(bad_pem)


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
        ("GET", "/repos/acme/demo/installation"): (200, {"id": 500}),
        ("POST", "/app/installations/500/access_tokens"): (
            201,
            {"token": "ghs_connected", "expires_at": "2099-01-01T00:00:00Z"},
        ),
        ("GET", "/user"): (200, {"login": "livery-bot[bot]"}),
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
    assert forge.whoami() == "livery-bot[bot]"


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
        "hook_attributes": {"active": False},
    }

    admin = build_app_manifest(
        "acme-admin",
        url="https://github.com/acme/demo",
        redirect_url="http://127.0.0.1:4321/callback",
        role="admin",
        description="Govern settings",
    )
    assert admin["default_permissions"] == MANIFEST_PERMISSIONS["admin"]
    assert admin["description"] == "Govern settings"

    custom = build_app_manifest(
        "custom-app",
        url="https://example.com",
        redirect_url="http://127.0.0.1:9/cb",
        permissions={"contents": "read"},
        events=("push", "pull_request"),
        public=True,
    )
    assert custom["default_permissions"] == {"contents": "read"}
    assert custom["default_events"] == ["push", "pull_request"]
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
