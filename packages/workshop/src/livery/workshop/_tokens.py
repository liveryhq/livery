"""The forge identity and token surface: roles, sources, host-qualified ladders.

Four canonical identity roles exist across all forges: ``default`` (the
ephemeral job token in CI and everyday token at the desk), ``automation``
(``FORGE_TOKEN``), ``admin`` (``FORGE_ADMIN_TOKEN``), and ``org``
(``FORGE_ORG_TOKEN``). Each role may be configured in ``workshop.toml``
under ``[forge.identity.<role>]`` with ``source = "token"`` (default) or
``source = "app"`` (GitHub App, minting short-lived installation access
tokens cached and refreshed automatically past the hour).

At the desk, privileged roles fall back to the everyday token (``org``
falls back to the everyday token directly, never to ``admin``). In CI,
no role falls back: a missing secret stays empty so callers refuse
before performing work.
"""

from __future__ import annotations

import base64
import hashlib
import os
import re
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal
from urllib.parse import urlsplit

from livery import git
from livery.footman import Secret, fail
from livery.workshop._contract import load_contract_unjudged

if TYPE_CHECKING:
    from livery.forge import GithubAppAuth, GithubForge

#: The host a kind means when the contract carries no URL. Gitea has
#: no public default: its contract always names the server.
_DEFAULT_HOSTS = {"github": "github.com", "gitlab": "gitlab.com"}

#: Environment variables set by CI hosts indicating non-desk execution.
_CI_ENV_VARS = ("CI", "GITHUB_ACTIONS", "GITLAB_CI", "GITEA_ACTIONS")

#: Configurable identity roles under ``[forge.identity.<role>]``.
CONFIGURED_ROLES: tuple[Literal["automation", "admin", "org"], ...] = (
    "automation",
    "admin",
    "org",
)

#: Default secret names per role for ``source = "token"``.
DEFAULT_TOKEN_SECRETS: dict[str, str] = {
    "automation": "FORGE_TOKEN",
    "admin": "FORGE_ADMIN_TOKEN",
    "org": "FORGE_ORG_TOKEN",
}

#: Default secret names per role for ``source = "app"``.
DEFAULT_APP_SECRETS: dict[str, str] = {
    "automation": "FORGE_APP_KEY",
    "admin": "FORGE_ADMIN_APP_KEY",
    "org": "FORGE_ORG_APP_KEY",
}

#: Process-wide ``GithubAppAuth`` cache keyed by ``(app_id, key_sha256, url)``.
_APP_AUTH_CACHE: dict[tuple[int, str, str], GithubAppAuth] = {}


@dataclass(frozen=True)
class IdentityConfig:
    """Resolved ``[forge.identity.<role>]`` configuration for one forge role.

    Attributes:
        role: Canonical role name (``automation``, ``admin``, or ``org``).
        source: Credential source (``token`` or ``app``).
        app_id: Numeric GitHub App ID when ``source == "app"``, else 0.
        secret: Secret name supplying the token or App private key PEM.
        deploy_key_secret: Optional SSH deploy key secret name for receipt
            tags on GitLab Free (``automation`` role only).
        owner: Target owner or organisation (``org`` defaults to ``[forge] owner``).
        declared: Whether ``[forge.identity.<role>]`` was explicitly present
            in ``workshop.toml``.
    """

    role: Literal["automation", "admin", "org"]
    source: Literal["token", "app"] = "token"
    app_id: int = 0
    secret: str = ""
    deploy_key_secret: str = ""
    owner: str = ""
    declared: bool = False

    @property
    def env_var(self) -> str:
        """Runtime environment variable read for this role's credential."""
        if self.source == "app":
            return DEFAULT_APP_SECRETS[self.role]
        return DEFAULT_TOKEN_SECRETS[self.role]

    @property
    def effective_secret(self) -> str:
        """CI secret name stored on the forge for this role."""
        if self.secret:
            return self.secret
        return self.env_var


def in_ci() -> bool:
    """Whether the current process is running inside a CI environment."""
    for name in _CI_ENV_VARS:
        value = os.environ.get(name, "").strip().lower()
        if value and value not in ("0", "false", "no"):
            return True
    return False


def validate_secret_name(name: str, *, forge_kind: str, where: str) -> None:
    """Refuse secret names disallowed by *forge_kind* (such as GitHub's ``GITHUB_``)."""
    cleaned = name.strip()
    if not cleaned:
        return
    if forge_kind == "github" and cleaned.upper().startswith("GITHUB_"):
        fail(
            f"{where}: secret name {cleaned!r} is refused by GitHub:"
            " GitHub reserves secret names starting with 'GITHUB_'"
        )


def identity_config(
    contract: Mapping[str, Any], role: Literal["automation", "admin", "org"]
) -> IdentityConfig:
    """Parse and validate ``[forge.identity.<role>]`` from *contract*."""
    forge_table = contract.get("forge") or {}
    forge_kind = str(forge_table.get("kind", "")).strip()
    forge_owner = str(forge_table.get("owner", "")).strip()
    identities = forge_table.get("identity") or {}
    raw = identities.get(role) if isinstance(identities, Mapping) else None
    declared = isinstance(raw, Mapping)
    table: Mapping[str, Any] = raw if isinstance(raw, Mapping) else {}

    source_raw = str(table.get("source", "token")).strip() or "token"
    if source_raw == "token":
        source: Literal["token", "app"] = "token"
    elif source_raw == "app":
        source = "app"
    else:
        fail(
            f"[forge.identity.{role}] source {source_raw!r} is invalid:"
            " use 'token' or 'app'"
        )

    app_id_raw = table.get("app-id", 0)
    app_id = (
        app_id_raw
        if isinstance(app_id_raw, int) and not isinstance(app_id_raw, bool)
        else 0
    )
    if source == "app":
        if forge_kind and forge_kind != "github":
            fail(
                f"[forge.identity.{role}] source = 'app' is only supported on"
                f" GitHub (contract declares forge kind {forge_kind!r})"
            )
        if app_id <= 0:
            fail(
                f"[forge.identity.{role}] source = 'app' requires a positive"
                " integer app-id"
            )

    secret = str(table.get("secret", "")).strip()
    if secret:
        validate_secret_name(
            secret, forge_kind=forge_kind, where=f"[forge.identity.{role}] secret"
        )

    deploy_key_secret = (
        str(table.get("deploy-key-secret", "")).strip() if role == "automation" else ""
    )
    if deploy_key_secret:
        validate_secret_name(
            deploy_key_secret,
            forge_kind=forge_kind,
            where=f"[forge.identity.{role}] deploy-key-secret",
        )

    owner = str(table.get("owner", "")).strip() or forge_owner
    return IdentityConfig(
        role=role,
        source=source,
        app_id=app_id,
        secret=secret,
        deploy_key_secret=deploy_key_secret,
        owner=owner,
        declared=declared,
    )


def all_identity_configs(
    contract: Mapping[str, Any],
) -> dict[Literal["automation", "admin", "org"], IdentityConfig]:
    """Return validated `IdentityConfig` entries for all three configurable roles."""
    return {role: identity_config(contract, role) for role in CONFIGURED_ROLES}


def host_qualifier(kind: str, url: str) -> str:
    """The collision-free key suffix the contract's forge resolves through.

    The host (and port, when one is spelled) uppercased with ``_`` escaped
    as ``__U``, ``-`` escaped as ``__H``, and remaining separators (``.``,
    ``:``) folded to ``_`` so hosts differing only in ``.``, ``-``, and
    ``_`` never collide while standard dot-separated hosts keep readable
    names (``https://forge.example.com:3000`` is ``FORGE_EXAMPLE_COM_3000``,
    ``https://git.a-b.com`` is ``GIT_A__HB_COM``, ``https://git_a_b.com``
    is ``GIT__UA__UB_COM``). Empty when neither the URL nor the kind names
    a host.
    """
    host = ""
    if url:
        parts = urlsplit(url)
        hostname = parts.hostname or ""
        if hostname:
            host_part = f"[{hostname}]" if ":" in hostname else hostname
            host = f"{host_part}:{parts.port}" if parts.port is not None else host_part
        else:
            host = parts.netloc
    if not host:
        host = _DEFAULT_HOSTS.get(kind, "")
    if not host:
        return ""
    escaped = host.upper().replace("_", "__U").replace("-", "__H")
    return re.sub(r"[^A-Z0-9_]", "_", escaped)


def load_pem_value(raw: str) -> str:
    """Return PEM private-key text from inline *raw* or a readable file path."""
    stripped = raw.strip()
    if not stripped:
        return ""
    if "-----BEGIN " in stripped:
        return raw
    candidate = Path(stripped).expanduser()
    try:
        if candidate.is_file():
            return candidate.read_text(encoding="utf-8")
    except OSError:
        return raw
    return raw


def _lookup(name: str, qualifier: str) -> tuple[str, str]:
    """The first non-empty rung of one name's ladder, and its variable."""
    if qualifier:
        qualified = f"{name}__{qualifier}"
        value = os.environ.get(qualified, "")
        if value:
            return value, qualified
    value = os.environ.get(name, "")
    if value:
        return value, name
    return "", ""


def forge_token(kind: str, url: str, *, secret: str = "FORGE_TOKEN") -> tuple[str, str]:
    """The everyday/automation token and the variable that supplied it.

    Host-qualified first, then bare *secret* (``FORGE_TOKEN`` by default);
    both empty means the backend's own documented resolution decides
    (GitHub asks ``gh auth token``; a backend may read its own dialect's
    variables).
    """
    return _lookup(secret, host_qualifier(kind, url))


def admin_token(
    kind: str,
    url: str,
    *,
    ci: bool | None = None,
    secret: str = "FORGE_ADMIN_TOKEN",
) -> tuple[str, str]:
    """The admin ladder: ``FORGE_ADMIN_TOKEN`` first, then everyday at the desk.

    In CI (``ci=True`` or CI environment detected), no fallback occurs: a
    missing admin token returns ``("", "")`` so the job fails fast instead
    of proceeding with a lower-privileged credential.
    """
    token, var = _lookup(secret, host_qualifier(kind, url))
    if token:
        return token, var
    is_ci = in_ci() if ci is None else ci
    if is_ci:
        return "", ""
    return forge_token(kind, url)


def org_token(
    kind: str,
    url: str,
    *,
    ci: bool | None = None,
    secret: str = "FORGE_ORG_TOKEN",
) -> tuple[str, str]:
    """The organisation ladder: ``FORGE_ORG_TOKEN`` first, then everyday at the desk.

    Never falls back to ``FORGE_ADMIN_TOKEN`` (admin tokens are frequently
    scoped to a single repository). In CI, never falls back at all.
    """
    token, var = _lookup(secret, host_qualifier(kind, url))
    if token:
        return token, var
    is_ci = in_ci() if ci is None else ci
    if is_ci:
        return "", ""
    return forge_token(kind, url)


def _cached_app_auth(
    app_id: int, private_key_pem: str, *, url: str = "", opener: Any = None
) -> GithubAppAuth:
    """Return a cached `GithubAppAuth` minter (uncached when *opener* is given)."""
    from livery.forge import GithubAppAuth

    if opener is not None:
        return GithubAppAuth(app_id, private_key_pem, url=url, opener=opener)
    digest = hashlib.sha256(private_key_pem.encode("utf-8")).hexdigest()
    key = (app_id, digest, url)
    auth = _APP_AUTH_CACHE.get(key)
    if auth is None:
        auth = GithubAppAuth(app_id, private_key_pem, url=url)
        _APP_AUTH_CACHE[key] = auth
    return auth


def clear_app_auth_cache() -> None:
    """Clear all cached GitHub App installation token minters."""
    _APP_AUTH_CACHE.clear()


def connect_role_github_app(
    root: Path,
    role: Literal["automation", "admin", "org"],
    *,
    repo: str = "",
    opener: Any = None,
) -> tuple[GithubForge | None, str]:
    """Connect a refreshing `GithubForge` when *role* is configured as a GitHub App.

    Returns ``(forge, env_var_name)`` when ``[forge.identity.<role>]`` declares
    ``source = "app"`` and the private key PEM is present in the environment;
    otherwise returns ``(None, "")`` so callers apply their normal fallback or
    CI refusal.
    """
    from livery.forge import GithubForge

    contract = load_contract_unjudged(root / "workshop.toml")
    forge_table = contract.get("forge") or {}
    kind = str(forge_table.get("kind", "")).strip()
    url = str(forge_table.get("url", "")).strip()
    cfg = identity_config(contract, role)
    if kind != "github" or cfg.source != "app":
        return None, ""
    qualifier = host_qualifier(kind, url)
    key_pem, var = _lookup(cfg.effective_secret, qualifier)
    if not key_pem and cfg.effective_secret != cfg.env_var:
        key_pem, var = _lookup(cfg.env_var, qualifier)
    if not key_pem:
        return None, ""
    pem_text = load_pem_value(key_pem)
    auth = _cached_app_auth(cfg.app_id, pem_text, url=url, opener=opener)
    target_repo = "" if role == "org" else repo
    minted = auth.mint_token(cfg.owner, target_repo, role=role)
    web = (url or "https://github.com").rstrip("/")
    api_base = (
        "https://api.github.com"
        if web in ("https://github.com", "http://github.com")
        else f"{web}/api/v3"
    )
    bot_login = minted.bot_login or f"github-app-{cfg.app_id}[bot]"
    connected = GithubForge(
        api_base,
        token=minted.token,
        opener=opener,
        token_provider=lambda: auth.mint_token(cfg.owner, target_repo, role=role).token,
        bot_login=bot_login,
    )
    return connected, var


def resolve_role_token(
    root: Path,
    role: Literal["automation", "admin", "org"],
    *,
    repo: str = "",
    ci: bool | None = None,
    opener: Any = None,
) -> tuple[str, str]:
    """Resolve the live token and variable name for *role* from *root*'s contract.

    Honours ``[forge.identity.<role>]``: for ``source = "app"`` reads the
    App private key PEM from its configured secret (or default App key var)
    and mints a narrowed, cached installation token via `GithubAppAuth`;
    for ``source = "token"`` reads the role's token ladder.
    """
    contract = load_contract_unjudged(root / "workshop.toml")
    forge_table = contract.get("forge") or {}
    kind = str(forge_table.get("kind", "")).strip()
    url = str(forge_table.get("url", "")).strip()
    cfg = identity_config(contract, role)
    qualifier = host_qualifier(kind, url)
    is_ci = in_ci() if ci is None else ci

    if cfg.source == "app":
        # Try the configured secret name first, then the role's canonical App key var.
        key_pem, var = _lookup(cfg.effective_secret, qualifier)
        if not key_pem and cfg.effective_secret != cfg.env_var:
            key_pem, var = _lookup(cfg.env_var, qualifier)
        if key_pem:
            pem_text = load_pem_value(key_pem)
            auth = _cached_app_auth(cfg.app_id, pem_text, url=url, opener=opener)
            target_repo = "" if role == "org" else repo
            minted = auth.mint_token(
                cfg.owner,
                target_repo,
                role=role,
            )
            return minted.token, var
        if is_ci:
            return "", ""
        return forge_token(kind, url)

    if role == "admin":
        token, var = _lookup(cfg.effective_secret, qualifier)
        if token:
            return token, var
        if cfg.effective_secret != "FORGE_ADMIN_TOKEN":
            token, var = _lookup("FORGE_ADMIN_TOKEN", qualifier)
            if token:
                return token, var
        return admin_token(kind, url, ci=is_ci)
    if role == "org":
        token, var = _lookup(cfg.effective_secret, qualifier)
        if token:
            return token, var
        if cfg.effective_secret != "FORGE_ORG_TOKEN":
            token, var = _lookup("FORGE_ORG_TOKEN", qualifier)
            if token:
                return token, var
        return org_token(kind, url, ci=is_ci)
    token, var = _lookup(cfg.effective_secret, qualifier)
    if token:
        return token, var
    if cfg.effective_secret != "FORGE_TOKEN":
        token, var = _lookup("FORGE_TOKEN", qualifier)
        if token:
            return token, var
    return forge_token(kind, url)


def configure_ci_git_push_token(root: Path, token: str) -> None:
    """Configure *root*'s CI checkout to authenticate HTTPS git pushes with *token*.

    When ``actions/checkout`` runs without an explicit ``token:`` input (as
    required for ``source = "app"`` roles where ``FORGE_APP_KEY`` is an RSA
    private key PEM rather than a bearer token), ``actions/checkout`` persists
    ``GITHUB_TOKEN`` in a temporary git credentials file referenced by
    ``includeIf.gitdir:...path``. Replacing that ``http.<origin>/.extraheader``
    with *token* (the minted ``<app_slug>[bot]`` installation access token)
    ensures ``git push`` triggers downstream workflows and passes workflow-file
    tag protections without writing secrets into ``.git/config``.

    No-op outside CI (`in_ci` is ``False``), when *token* is empty, or when
    ``origin`` is not an HTTP(S) remote.
    """
    if not token or not in_ci():
        return
    try:
        remote = git.remote_url(root).strip()
    except git.GitError:
        return
    parsed = urlsplit(remote)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return
    origin = f"{parsed.scheme}://{parsed.netloc}"
    b64 = base64.b64encode(f"x-access-token:{token}".encode()).decode("ascii")
    header = f"AUTHORIZATION: basic {b64}"

    for key in (f"http.{origin}/.extraheader", f"http.{origin}.extraheader"):
        git.call(root, "config", "--local", "--unset-all", key)

    inc = git.call(
        root, "config", "--local", "--get-regexp", r"^includeif\.gitdir:.*\.path$"
    )
    cred_files: list[Path] = []
    if inc.code == 0:
        for line in inc.stdout.splitlines():
            parts = line.strip().split(None, 1)
            if len(parts) == 2:
                candidate = Path(parts[1].strip())
                if candidate.is_file() and candidate not in cred_files:
                    cred_files.append(candidate)

    secret_header = Secret(header)
    if cred_files:
        for cred_file in cred_files:
            git.call(
                root,
                "config",
                "--file",
                str(cred_file),
                "--unset-all",
                f"http.{origin}.extraheader",
            )
            git.call(
                root,
                "config",
                "--file",
                str(cred_file),
                "--replace-all",
                f"http.{origin}/.extraheader",
                secret_header,
            )
        return

    temp_root = Path(os.environ.get("RUNNER_TEMP") or tempfile.gettempdir())
    temp_root.mkdir(parents=True, exist_ok=True)
    cred_path = temp_root / f"livery-git-credentials-{os.getpid()}.config"
    cred_path.write_text("", encoding="utf-8")
    if os.name != "nt":
        cred_path.chmod(0o600)
    git.run(
        root,
        "config",
        "--file",
        str(cred_path),
        "--replace-all",
        f"http.{origin}/.extraheader",
        secret_header,
    )
    git_dir = Path(git.run(root, "rev-parse", "--absolute-git-dir").strip())
    git.run(
        root,
        "config",
        "--local",
        f"includeIf.gitdir:{git_dir.as_posix()}.path",
        cred_path.as_posix(),
    )
