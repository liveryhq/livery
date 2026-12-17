"""GitHub App authentication: pure-stdlib RS256 JWT and installation token minting.

Mints short-lived (1-hour) GitHub App installation access tokens narrowed to a
single role's permissions and (except for the ``org`` role) a single repository.
Tokens are cached in memory and refreshed automatically before expiry so
long-running processes seamlessly cross the one-hour boundary.

Standard library only at import time and runtime: PKCS#1 and PKCS#8 RSA PEM
private keys are decoded with a minimal ASN.1 DER reader and signed with
RFC 8017 RSASSA-PKCS1-v1_5 SHA-256 directly via Python's built-in arbitrary-
precision modular exponentiation.
"""

from __future__ import annotations

import base64
import hashlib
import html
import json
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal, TypeAlias
from urllib.parse import quote

from livery.forge._errors import ForgeError
from livery.forge._http import JsonClient, Opener

IdentityRole: TypeAlias = Literal["default", "automation", "admin", "org"]
"""Canonical forge identity roles across all backends."""

#: Narrowed GitHub App installation permissions requested for each role.
ROLE_PERMISSIONS: dict[IdentityRole, dict[str, str]] = {
    "default": {
        "contents": "read",
        "metadata": "read",
    },
    "automation": {
        "actions": "write",
        "checks": "read",
        "contents": "write",
        "issues": "write",
        "pull_requests": "write",
        "statuses": "read",
        "workflows": "write",
    },
    "admin": {
        "administration": "write",
        "contents": "write",
        "environments": "write",
        "secrets": "write",
    },
    "org": {
        "administration": "write",
        "contents": "write",
        "members": "read",
    },
}

#: Default GitHub App Manifest repository permissions per identity role.
#: Includes read-only ``checks``, ``metadata``, and ``statuses`` alongside
#: the role's write grants so the created App can serve both CI workflows
#: (including the merge queue) and installation token minting.
MANIFEST_PERMISSIONS: dict[IdentityRole, dict[str, str]] = {
    "default": {
        "contents": "read",
        "metadata": "read",
    },
    "automation": {
        "actions": "write",
        "checks": "read",
        "contents": "write",
        "issues": "write",
        "metadata": "read",
        "pull_requests": "write",
        "statuses": "read",
        "workflows": "write",
    },
    "admin": {
        "administration": "write",
        "contents": "write",
        "environments": "write",
        "metadata": "read",
        "secrets": "write",
    },
    "org": {
        "administration": "write",
        "contents": "write",
        "members": "read",
        "metadata": "read",
    },
}

#: RFC 8017 Section 9.2 DigestInfo DER prefix for SHA-256.
_SHA256_DER_PREFIX = bytes.fromhex("3031300d060960864801650304020105000420")

#: DER-encoded OID for rsaEncryption (1.2.840.113549.1.1.1).
_RSA_ENCRYPTION_OID = bytes.fromhex("2a864886f70d010101")

#: GitHub caps App JWT lifetimes at 10 minutes (600 s).
_MAX_JWT_LIFETIME = 600


@dataclass(frozen=True)
class AppToken:
    """One minted GitHub App installation access token.

    Attributes:
        token: Short-lived installation token (typically ``ghs_...``).
        expires_at: POSIX timestamp when the token expires.
        installation_id: GitHub App installation identifier that minted it.
        permissions: Narrowed permission mapping granted on the token.
        repositories: Repository names the token is scoped to; empty for
            installation-wide (organisation) tokens.
    """

    token: str
    expires_at: float
    installation_id: int
    permissions: tuple[tuple[str, str], ...] = ()
    repositories: tuple[str, ...] = ()

    def is_valid(self, *, now: float | None = None, margin: float = 300.0) -> bool:
        """Whether this token still has at least *margin* seconds before expiry."""
        current = time.time() if now is None else now
        return current + margin < self.expires_at


def _b64url(data: bytes) -> str:
    """Base64url encode *data* without padding (RFC 7515)."""
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _read_der_tlv(data: bytes, offset: int) -> tuple[int, bytes, int]:
    """Read one ASN.1 DER (tag, value_bytes, next_offset) from *data* at *offset*."""
    if offset >= len(data):
        raise ForgeError("invalid RSA private key: truncated ASN.1 DER element")
    tag = data[offset]
    offset += 1
    if offset >= len(data):
        raise ForgeError("invalid RSA private key: truncated ASN.1 DER length")
    first_len = data[offset]
    offset += 1
    if first_len < 0x80:
        length = first_len
    else:
        num_octets = first_len & 0x7F
        if num_octets == 0 or offset + num_octets > len(data):
            raise ForgeError("invalid RSA private key: malformed ASN.1 DER length")
        length = int.from_bytes(data[offset : offset + num_octets], "big")
        offset += num_octets
    end = offset + length
    if end > len(data):
        raise ForgeError("invalid RSA private key: ASN.1 DER value overflows buffer")
    return tag, data[offset:end], end


def _read_der_int(data: bytes, offset: int) -> tuple[int, int]:
    """Read one ASN.1 DER INTEGER at *offset*, returning ``(value, next_offset)``."""
    tag, raw, nxt = _read_der_tlv(data, offset)
    if tag != 0x02 or not raw:
        raise ForgeError("invalid RSA private key: expected ASN.1 INTEGER")
    return int.from_bytes(raw, "big", signed=False), nxt


def _parse_pkcs1(der: bytes) -> tuple[int, int, int]:
    """Parse a PKCS#1 RSAPrivateKey DER sequence into ``(n, e, d)``."""
    tag, seq, _ = _read_der_tlv(der, 0)
    if tag != 0x30:
        raise ForgeError("invalid RSA private key: expected PKCS#1 SEQUENCE")
    _version, pos = _read_der_int(seq, 0)
    modulus, pos = _read_der_int(seq, pos)
    pub_exp, pos = _read_der_int(seq, pos)
    priv_exp, _pos = _read_der_int(seq, pos)
    if modulus <= 0 or pub_exp <= 0 or priv_exp <= 0:
        raise ForgeError("invalid RSA private key: non-positive RSA parameters")
    return modulus, pub_exp, priv_exp


def _parse_pkcs8(der: bytes) -> tuple[int, int, int]:
    """Parse a PKCS#8 PrivateKeyInfo DER sequence wrapping an RSA key."""
    tag, seq, _ = _read_der_tlv(der, 0)
    if tag != 0x30:
        raise ForgeError("invalid RSA private key: expected PKCS#8 SEQUENCE")
    _version, pos = _read_der_int(seq, 0)
    alg_tag, alg_seq, pos = _read_der_tlv(seq, pos)
    if alg_tag != 0x30:
        raise ForgeError("invalid RSA private key: missing AlgorithmIdentifier")
    oid_tag, oid_bytes, _ = _read_der_tlv(alg_seq, 0)
    if oid_tag != 0x06 or oid_bytes != _RSA_ENCRYPTION_OID:
        raise ForgeError("invalid RSA private key: key is not an RSA key")
    key_tag, key_octets, _ = _read_der_tlv(seq, pos)
    if key_tag != 0x04:
        raise ForgeError("invalid RSA private key: expected privateKey OCTET STRING")
    return _parse_pkcs1(key_octets)


def parse_rsa_private_key_pem(pem: str) -> tuple[int, int, int]:
    """Decode a PKCS#1 or PKCS#8 RSA private key PEM into ``(n, e, d)``.

    Args:
        pem: PEM-encoded private key text (``BEGIN RSA PRIVATE KEY`` or
            ``BEGIN PRIVATE KEY``).

    Returns:
        Tuple of ``(modulus_n, public_exponent_e, private_exponent_d)``.

    Raises:
        ForgeError: when *pem* is empty, not a supported RSA PEM block,
            has invalid base64, or contains malformed ASN.1 DER.
    """
    lines = [line.strip() for line in pem.strip().splitlines() if line.strip()]
    if len(lines) < 3:
        raise ForgeError(
            "invalid RSA private key: expected a PEM block with BEGIN/END headers"
        )
    header, footer = lines[0], lines[-1]
    if header == "-----BEGIN RSA PRIVATE KEY-----" and footer == (
        "-----END RSA PRIVATE KEY-----"
    ):
        pkcs8 = False
    elif header == "-----BEGIN PRIVATE KEY-----" and footer == (
        "-----END PRIVATE KEY-----"
    ):
        pkcs8 = True
    else:
        raise ForgeError(
            f"invalid RSA private key: unsupported PEM header {header!r};"
            " expected RSA PRIVATE KEY (PKCS#1) or PRIVATE KEY (PKCS#8)"
        )
    body = "".join(lines[1:-1])
    try:
        der = base64.b64decode(body, validate=True)
    except Exception as error:
        raise ForgeError(f"invalid RSA private key: bad base64 ({error})") from error
    return _parse_pkcs8(der) if pkcs8 else _parse_pkcs1(der)


def _rs256_sign(message: bytes, modulus: int, private_exp: int) -> bytes:
    """Sign *message* with RSASSA-PKCS1-v1_5 SHA-256 (RFC 8017 Section 8.2)."""
    key_bytes = (modulus.bit_length() + 7) // 8
    digest_info = _SHA256_DER_PREFIX + hashlib.sha256(message).digest()
    pad_len = key_bytes - len(digest_info) - 3
    if pad_len < 8:
        raise ForgeError(
            "invalid RSA private key: modulus is too small for RS256 signing"
        )
    encoded = b"\x00\x01" + (b"\xff" * pad_len) + b"\x00" + digest_info
    sig_int = pow(int.from_bytes(encoded, "big"), private_exp, modulus)
    return sig_int.to_bytes(key_bytes, "big")


def sign_app_jwt(
    app_id: int,
    private_key_pem: str,
    *,
    now: float | None = None,
    lifetime: int = 540,
) -> str:
    """Create a signed RS256 GitHub App JWT for *app_id*.

    Args:
        app_id: Positive numeric GitHub App identifier.
        private_key_pem: PEM-encoded RSA private key belonging to the App.
        now: Optional POSIX timestamp (defaults to ``time.time()``).
        lifetime: JWT validity window in seconds (1..600, default 540).

    Returns:
        Compact JWS string ``header.payload.signature``.

    Raises:
        ForgeError: when *app_id*, *lifetime*, or *private_key_pem* is invalid.
    """
    if isinstance(app_id, bool) or app_id <= 0:
        raise ForgeError(f"invalid GitHub App ID {app_id!r}: expected positive integer")
    if lifetime <= 0 or lifetime > _MAX_JWT_LIFETIME:
        raise ForgeError(
            f"invalid GitHub App JWT lifetime {lifetime}:"
            f" must be 1..{_MAX_JWT_LIFETIME}"
        )
    modulus, _pub_exp, priv_exp = parse_rsa_private_key_pem(private_key_pem)
    issued = int(time.time() if now is None else now)
    header = json.dumps({"alg": "RS256", "typ": "JWT"}, separators=(",", ":")).encode(
        "ascii"
    )
    payload = json.dumps(
        {
            "iat": issued - 60,
            "exp": issued + lifetime,
            "iss": str(app_id),
        },
        separators=(",", ":"),
    ).encode("ascii")
    signing_input = f"{_b64url(header)}.{_b64url(payload)}".encode("ascii")
    signature = _rs256_sign(signing_input, modulus, priv_exp)
    return f"{signing_input.decode('ascii')}.{_b64url(signature)}"


def _parse_iso_timestamp(raw: str, *, fallback: float) -> float:
    """Parse a GitHub ISO-8601 ``expires_at`` timestamp into POSIX seconds."""
    if not raw:
        return fallback
    text = raw.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return fallback
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.timestamp()


def _api_and_web_roots(url: str) -> tuple[str, str]:
    """Derive ``(api_base, web_root)`` from an optional GitHub Enterprise URL."""
    web = (url or "https://github.com").rstrip("/")
    if web in ("https://github.com", "http://github.com"):
        return "https://api.github.com", "https://github.com"
    return f"{web}/api/v3", web


class GithubAppAuth:
    """GitHub App installation token minter with expiry-aware caching.

    Mints installation access tokens narrowed to one role's permissions and
    (for repository-scoped roles) one repository. Cached tokens are reused
    until within *refresh_margin* seconds of expiry, then transparently
    re-minted so long-running processes work past the one-hour token limit.
    """

    def __init__(
        self,
        app_id: int,
        private_key_pem: str,
        *,
        url: str = "",
        opener: Opener | None = None,
        clock: Callable[[], float] = time.time,
        refresh_margin: float = 300.0,
    ) -> None:
        if isinstance(app_id, bool) or app_id <= 0:
            raise ForgeError(
                f"invalid GitHub App ID {app_id!r}: expected positive integer"
            )
        # Validate the PEM eagerly so misconfigured keys fail immediately.
        parse_rsa_private_key_pem(private_key_pem)
        self._app_id = app_id
        self._private_key_pem = private_key_pem
        self._api_base, self._web_root = _api_and_web_roots(url)
        self._opener = opener
        self._clock = clock
        self._refresh_margin = refresh_margin
        self._installations: dict[tuple[str, str], int] = {}
        self._tokens: dict[
            tuple[str, str, str, tuple[tuple[str, str], ...], tuple[str, ...]],
            AppToken,
        ] = {}

    @property
    def app_id(self) -> int:
        """Numeric GitHub App ID."""
        return self._app_id

    @property
    def install_url(self) -> str:
        """GitHub page where a maintainer installs this App on an account or repo."""
        return f"{self._web_root}/settings/installations"

    def _app_client(self) -> JsonClient:
        jwt_token = sign_app_jwt(self._app_id, self._private_key_pem, now=self._clock())
        return JsonClient(
            self._api_base,
            headers={
                "Accept": "application/vnd.github+json",
                "Authorization": f"Bearer {jwt_token}",
                "X-GitHub-Api-Version": "2022-11-28",
            },
            opener=self._opener,
        )

    def installation_id(self, owner: str, repo: str = "") -> int:
        """Look up the App's installation ID on *owner* (and *repo* if given).

        Raises:
            ForgeError: when the App is not installed on the target, naming
                the App ID, target, and installation page URL.
        """
        key = (owner, repo)
        cached = self._installations.get(key)
        if cached is not None:
            return cached
        client = self._app_client()
        paths = (
            [f"/repos/{quote(owner)}/{quote(repo)}/installation"]
            if repo
            else [
                f"/orgs/{quote(owner)}/installation",
                f"/users/{quote(owner)}/installation",
            ]
        )
        last_error: ForgeError | None = None
        for path in paths:
            try:
                data = client.request(path)
            except ForgeError as error:
                if error.status == 404:
                    last_error = error
                    continue
                raise
            raw_id = data.get("id")
            if isinstance(raw_id, int) and not isinstance(raw_id, bool) and raw_id > 0:
                self._installations[key] = raw_id
                return raw_id
            raise ForgeError(
                f"GitHub App {self._app_id}: installation response at {path}"
                f" carried no valid id ({raw_id!r})"
            )
        target = f"{owner}/{repo}" if repo else owner
        raise ForgeError(
            f"GitHub App {self._app_id} is not installed on {target}:"
            f" install it at {self.install_url}",
            status=404,
        ) from last_error

    def mint_token(
        self,
        owner: str,
        repo: str = "",
        *,
        role: IdentityRole = "automation",
        permissions: Mapping[str, str] | None = None,
        repositories: Sequence[str] | None = None,
    ) -> AppToken:
        """Mint (or return a cached valid) narrowed installation access token.

        Args:
            owner: Repository or organisation owner.
            repo: Repository name; scopes the token to ``[repo]`` for
                non-``org`` roles when *repositories* is omitted.
            role: Identity role determining default narrowed permissions.
            permissions: Optional explicit permission override.
            repositories: Optional explicit repository allowlist.

        Returns:
            A valid `AppToken`, refreshed automatically once within
            *refresh_margin* seconds of expiry.
        """
        effective_perms = dict(
            ROLE_PERMISSIONS[role] if permissions is None else permissions
        )
        sorted_perms = tuple(sorted(effective_perms.items()))
        if repositories is not None:
            scoped_repos = tuple(repositories)
        elif repo and role != "org":
            scoped_repos = (repo,)
        else:
            scoped_repos = ()

        cache_key = (owner, repo, role, sorted_perms, scoped_repos)
        now = self._clock()
        cached = self._tokens.get(cache_key)
        if cached is not None and cached.is_valid(now=now, margin=self._refresh_margin):
            return cached

        inst_id = self.installation_id(owner, repo)
        body: dict[str, Any] = {"permissions": dict(sorted_perms)}
        if scoped_repos:
            body["repositories"] = list(scoped_repos)

        client = self._app_client()
        data = client.request(
            f"/app/installations/{inst_id}/access_tokens",
            method="POST",
            data=body,
        )
        token_value = str(data.get("token", ""))
        if not token_value:
            raise ForgeError(
                f"GitHub App {self._app_id}: access_tokens returned an empty token"
            )
        expires_at = _parse_iso_timestamp(
            str(data.get("expires_at", "")), fallback=now + 3600.0
        )
        granted = data.get("permissions")
        granted_perms = (
            tuple(sorted((str(k), str(v)) for k, v in granted.items()))
            if isinstance(granted, Mapping)
            else sorted_perms
        )
        minted = AppToken(
            token=token_value,
            expires_at=expires_at,
            installation_id=inst_id,
            permissions=granted_perms,
            repositories=scoped_repos,
        )
        self._tokens[cache_key] = minted
        return minted

    def invalidate(self) -> None:
        """Drop all cached installation tokens so the next call re-mints."""
        self._tokens.clear()


# --- GitHub App Manifest flow -------------------------------------------------


@dataclass(frozen=True)
class CreatedGitHubApp:
    """Result returned by GitHub's App Manifest conversion endpoint.

    Attributes:
        app_id: Positive numeric GitHub App identifier.
        slug: URL slug of the created App (used in ``/apps/<slug>/...``).
        name: Human-readable App name.
        pem: PEM-encoded RSA private key generated by GitHub (secret material).
        html_url: Web URL of the created App page on GitHub.
        owner_login: Login of the personal account or organisation that owns the App.
        client_id: OAuth client identifier assigned to the App.
    """

    app_id: int
    slug: str
    name: str
    pem: str
    html_url: str
    owner_login: str
    client_id: str

    @property
    def install_url(self) -> str:
        """Direct GitHub URL to install this App on repositories."""
        if self.html_url:
            return f"{self.html_url.rstrip('/')}/installations/new"
        if self.slug:
            return (
                f"https://github.com/apps/{quote(self.slug, safe='')}/installations/new"
            )
        return "https://github.com/settings/installations"


def build_app_manifest(
    name: str,
    *,
    url: str,
    redirect_url: str,
    permissions: Mapping[str, str] | None = None,
    role: IdentityRole = "automation",
    events: Sequence[str] = (),
    public: bool = False,
    description: str = "",
) -> dict[str, Any]:
    """Build a GitHub App Manifest JSON payload.

    Args:
        name: Desired GitHub App name (must be non-empty).
        url: Homepage URL for the App (must be non-empty).
        redirect_url: Local or remote callback URL receiving ``?code=...&state=...``.
        permissions: Explicit ``default_permissions`` mapping; defaults to
            `MANIFEST_PERMISSIONS` for *role* (``automation`` by default).
        role: Identity role preset used when *permissions* is omitted.
        events: Webhook event names to subscribe to (empty by default).
        public: Whether the App is public (False by default — private App).
        description: Optional short description shown on GitHub.

    Returns:
        Dictionary ready to serialise as the ``manifest`` form field.

    Raises:
        ForgeError: when *name*, *url*, or *redirect_url* is empty.
    """
    cleaned_name = name.strip()
    cleaned_url = url.strip()
    cleaned_redirect = redirect_url.strip()
    if not cleaned_name:
        raise ForgeError("GitHub App manifest requires a non-empty name")
    if not cleaned_url:
        raise ForgeError("GitHub App manifest requires a non-empty url")
    if not cleaned_redirect:
        raise ForgeError("GitHub App manifest requires a non-empty redirect_url")
    effective_perms = (
        dict(MANIFEST_PERMISSIONS[role]) if permissions is None else dict(permissions)
    )
    payload: dict[str, Any] = {
        "name": cleaned_name,
        "url": cleaned_url,
        "redirect_url": cleaned_redirect,
        "public": public,
        "default_permissions": effective_perms,
        "default_events": list(events),
        "hook_attributes": {"active": False},
    }
    if description.strip():
        payload["description"] = description.strip()
    return payload


def manifest_form_url(
    owner: str = "",
    *,
    is_org: bool = False,
    web_url: str = "https://github.com",
) -> str:
    """Return the GitHub App Manifest creation form endpoint.

    Args:
        owner: Organisation login when *is_org* is True.
        is_org: When True, targets ``/organizations/<owner>/settings/apps/new``
            (so the App is org-owned and installable across All repositories);
            when False, targets ``/settings/apps/new`` under the user's account.
        web_url: GitHub web base URL (defaults to ``https://github.com``;
            override for GitHub Enterprise Server).

    Raises:
        ForgeError: when *is_org* is True and *owner* is empty.
    """
    base = (web_url or "https://github.com").rstrip("/")
    if is_org:
        cleaned_owner = owner.strip()
        if not cleaned_owner:
            raise ForgeError(
                "organisation GitHub App manifest URL requires a non-empty owner"
            )
        return f"{base}/organizations/{quote(cleaned_owner, safe='')}/settings/apps/new"
    return f"{base}/settings/apps/new"


def render_manifest_redirect_html(
    action_url: str,
    manifest: Mapping[str, Any],
    *,
    state: str,
) -> str:
    """Render a minimal self-submitting HTML form posting *manifest* to GitHub.

    Both the form ``action`` URL (with the CSRF ``state`` query parameter
    attached) and the JSON ``manifest`` hidden input value are HTML-escaped.

    Raises:
        ForgeError: when *action_url* or *state* is empty.
    """
    cleaned_action = action_url.strip()
    cleaned_state = state.strip()
    if not cleaned_action:
        raise ForgeError("manifest redirect HTML requires a non-empty action_url")
    if not cleaned_state:
        raise ForgeError("manifest redirect HTML requires a non-empty state")
    sep = "&" if "?" in cleaned_action else "?"
    target = f"{cleaned_action}{sep}state={quote(cleaned_state, safe='')}"
    manifest_json = json.dumps(dict(manifest), separators=(",", ":"), sort_keys=True)
    escaped_action = html.escape(target, quote=True)
    escaped_manifest = html.escape(manifest_json, quote=True)
    return (
        "<!DOCTYPE html>\n"
        '<html lang="en">\n'
        "<head>\n"
        '  <meta charset="utf-8">\n'
        "  <title>Create GitHub App</title>\n"
        "</head>\n"
        "<body>\n"
        "  <p>Redirecting to GitHub to create your private GitHub App&hellip;</p>\n"
        f'  <form id="manifest-form" method="post" action="{escaped_action}">\n'
        f'    <input type="hidden" name="manifest" value="{escaped_manifest}">\n'
        '    <button type="submit">Continue to GitHub</button>\n'
        "  </form>\n"
        "  <script>\n"
        '    document.getElementById("manifest-form").submit();\n'
        "  </script>\n"
        "</body>\n"
        "</html>\n"
    )


def exchange_manifest_code(
    code: str,
    *,
    api_url: str = "https://api.github.com",
    opener: Opener | None = None,
) -> CreatedGitHubApp:
    """Exchange a one-time GitHub App Manifest *code* for App credentials.

    Calls ``POST {api_url}/app-manifests/{code}/conversions`` using pure stdlib
    HTTP plumbing and validates the returned payload.

    Raises:
        ForgeError: on empty *code*, HTTP 4xx/5xx, network errors, invalid JSON,
            or missing required fields in GitHub's response.
    """
    cleaned_code = code.strip()
    if not cleaned_code:
        raise ForgeError("GitHub App manifest code cannot be empty")
    api_base = (api_url or "https://api.github.com").rstrip("/")
    client = JsonClient(
        api_base,
        headers={
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        },
        opener=opener,
    )
    endpoint = f"/app-manifests/{quote(cleaned_code, safe='')}/conversions"
    try:
        data = client.request(endpoint, method="POST")
    except ValueError as error:
        raise ForgeError(
            f"invalid JSON from GitHub App manifest conversion: {error}",
            method="POST",
            endpoint=endpoint,
        ) from error
    if not isinstance(data, Mapping):
        raise ForgeError(
            "GitHub App manifest conversion returned a non-object JSON payload",
            method="POST",
            endpoint=endpoint,
        )
    raw_id = data.get("id")
    if not isinstance(raw_id, int) or isinstance(raw_id, bool) or raw_id <= 0:
        raise ForgeError(
            f"GitHub App manifest conversion returned invalid app id ({raw_id!r})",
            method="POST",
            endpoint=endpoint,
        )
    pem = data.get("pem")
    if not isinstance(pem, str) or not pem.strip():
        raise ForgeError(
            f"GitHub App {raw_id}: manifest conversion returned no private key PEM",
            method="POST",
            endpoint=endpoint,
        )
    owner = data.get("owner")
    owner_login = (
        str(owner.get("login", "")).strip() if isinstance(owner, Mapping) else ""
    )
    return CreatedGitHubApp(
        app_id=raw_id,
        slug=str(data.get("slug", "")).strip(),
        name=str(data.get("name", "")).strip(),
        pem=pem,
        html_url=str(data.get("html_url", "")).strip(),
        owner_login=owner_login,
        client_id=str(data.get("client_id", "")).strip(),
    )
