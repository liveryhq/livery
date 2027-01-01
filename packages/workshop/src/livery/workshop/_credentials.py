"""Unified credential discovery, status reporting, and setup across core and extensions.

Provides ``fm credential.status`` and ``fm credential.setup <name>`` over one
unified table combining:

- Core forge identity roles (``automation``, ``admin``, ``org``, and optional
  GitLab Free ``deploy-key``) read from ``[forge]`` and ``[forge.identity.*]``.
- Mounted extension credentials declared via ``[credentials.<name>]`` in each
  extension's ``extension.toml`` (such as ``python``'s ``package-index``),
  reflecting OIDC trusted-publishing settings that make a stored token optional.
- Custom registry destination credentials declared via ``[[registries.<kind>]]``
  ``token-env`` entries in ``workshop.toml``.
"""

from __future__ import annotations

import getpass
import html
import json
import os
import re
import secrets
import socketserver
import sys
import threading
import webbrowser
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Annotated, Any, Literal, cast
from urllib.parse import parse_qs, urlsplit

import livery.footman as footman
from livery.footman import doc, fail, group, suggest
from livery.forge import Forge, Repository
from livery.workshop._contract import load_contract
from livery.workshop._extensions import workspace_root
from livery.workshop._governance import ci_environments
from livery.workshop._tokens import (
    DEFAULT_APP_SECRETS,
    _lookup,
    all_identity_configs,
    host_qualifier,
    identity_config,
    in_ci,
    load_pem_value,
)

credential = group(
    "credential",
    help="Inspect and configure core and extension credentials",
)

#: Per-forge URLs where maintainers create tokens or register Apps.
_CREATE_URLS: dict[tuple[str, str], str] = {
    ("github", "token"): "https://github.com/settings/personal-access-tokens/new",
    ("github", "app"): "https://github.com/settings/apps/new",
    ("gitlab", "token"): "https://gitlab.com/-/user_settings/personal_access_tokens",
    ("gitea", "token"): "<forge-url>/user/settings/applications",
}

_ROLE_DOCS: dict[str, str] = {
    "automation": (
        "proposes changes, pushes branches and receipt tags, and advances"
        " automated workflows in CI"
    ),
    "admin": (
        "governs repository settings, branch protection, protected"
        " environments, CI secrets, and CI variables"
    ),
    "org": ("creates organisation repositories and deletes repositories it created"),
}


@dataclass(frozen=True)
class DeclaredCredential:
    """One credential known to the workspace (core identity, extension, or registry).

    Attributes:
        name: Logical credential name (used by ``fm credential.setup <name>``).
        owner: ``"core"``, declaring extension name, or ``"registries.<kind>"``.
        access: Access level receiving this credential (``write`` or ``admin``).
        source: ``"token"``, ``"app"``, or ``"oidc"``.
        reads_as: Runtime environment variable name read by tools/tasks.
        secret: Secret identifier stored on the CI host.
        environment: Target protected deployment environment (for GitHub).
        optional: Whether the credential is optional under current settings.
        needed_reason: Short explanation of why it is required or optional.
        doc: Human-readable purpose of this credential.
        create: Creation/rotation URL or instructions.
        app_id: Numeric GitHub App ID when ``source == "app"``, else 0.
        role: Core forge role name (``automation``, ``admin``, ``org``) or empty.
    """

    name: str
    owner: str
    access: str
    source: str
    reads_as: str
    secret: str
    environment: str
    optional: bool
    needed_reason: str
    doc: str
    create: str
    app_id: int = 0
    role: str = ""


@dataclass(frozen=True)
class CredentialStatus:
    """Observed desk and (optionally) live CI status for one `DeclaredCredential`.

    Attributes:
        credential: The underlying declaration.
        desk_present: Whether a value is currently resolved at the desk.
        desk_source: Variable name or fallback note explaining desk resolution.
        ci_scope: Human-readable CI storage scope (environment or protected var).
        ci_present: ``True``/``False`` when checked live on the forge, else ``None``.
        status: ``"ok"``, ``"optional"``, ``"fallback"``, or ``"missing"``.
    """

    credential: DeclaredCredential
    desk_present: bool
    desk_source: str
    ci_scope: str
    ci_present: bool | None
    status: Literal["ok", "optional", "fallback", "missing"]


def _create_url(forge_kind: str, forge_url: str, source: str) -> str:
    if forge_kind == "gitea":
        base = forge_url.rstrip("/") if forge_url else "<forge-url>"
        return f"{base}/user/settings/applications"
    if forge_kind == "gitlab":
        base = forge_url.rstrip("/") if forge_url else "https://gitlab.com"
        return f"{base}/-/user_settings/personal_access_tokens"
    return _CREATE_URLS.get(
        (forge_kind or "github", source),
        _CREATE_URLS[("github", "token")],
    )


def _oidc_active_for_extension(contract: Mapping[str, Any], extension: str) -> bool:
    """Whether contract settings activate OIDC trusted publishing for *extension*."""
    if not extension:
        return False
    ext_table = contract.get(extension)
    if isinstance(ext_table, Mapping) and bool(ext_table.get("trusted-publishing")):
        return True
    regs = (contract.get("registries") or {}).get(extension)
    return isinstance(regs, list) and any(
        isinstance(entry, Mapping) and bool(entry.get("oidc")) for entry in regs
    )


def _ci_scope_label(forge_kind: str, environment: str) -> str:
    if forge_kind == "gitlab":
        return "protected CI variable (protected=True)"
    if forge_kind == "gitea":
        return "repository Actions secret (unscoped)"
    if environment:
        return f"environment {environment!r} (protected branches)"
    return "protected environment"


def all_credentials(root: Path) -> tuple[DeclaredCredential, ...]:
    """Discover every declared credential from core, extensions, and registries."""
    from livery.workshop._triggers import declared_credentials

    contract = load_contract(root / "workshop.toml")
    forge_table = contract.get("forge") or {}
    forge_kind = str(forge_table.get("kind", "")).strip()
    forge_url = str(forge_table.get("url", "")).strip()
    envs = ci_environments(contract)
    identities = all_identity_configs(contract)

    found: list[DeclaredCredential] = []
    seen_names: set[str] = set()

    # 1. Core forge identity roles (automation, admin, org).
    env_by_role = {
        "automation": envs["automation"],
        "admin": envs["govern"],
        "org": envs["govern"],
    }
    access_by_role = {
        "automation": "write",
        "admin": "admin",
        "org": "admin",
    }
    for role in ("automation", "admin", "org"):
        cfg = identities[role]
        optional = role == "org" and not cfg.declared
        reason = (
            "optional (no [forge.identity.org] declared)"
            if optional
            else (
                f"required (GitHub App #{cfg.app_id})"
                if cfg.source == "app"
                else "required"
            )
        )
        found.append(
            DeclaredCredential(
                name=role,
                owner="core",
                access=access_by_role[role],
                source=cfg.source,
                reads_as=cfg.env_var,
                secret=cfg.effective_secret,
                environment=env_by_role[role],
                optional=optional,
                needed_reason=reason,
                doc=_ROLE_DOCS[role],
                create=_create_url(forge_kind, forge_url, cfg.source),
                app_id=cfg.app_id,
                role=role,
            )
        )
        seen_names.add(role)

    auto_cfg = identities["automation"]
    if auto_cfg.deploy_key_secret or forge_kind == "gitlab":
        deploy_secret = auto_cfg.deploy_key_secret or "FORGE_DEPLOY_KEY"
        found.append(
            DeclaredCredential(
                name="deploy-key",
                owner="core",
                access="write",
                source="token",
                reads_as=deploy_secret,
                secret=deploy_secret,
                environment=envs["automation"],
                optional=not bool(auto_cfg.deploy_key_secret),
                needed_reason=(
                    "required (configured via"
                    " [forge.identity.automation] deploy-key-secret)"
                    if auto_cfg.deploy_key_secret
                    else "optional (needed for identity-bound receipt tags"
                    " on GitLab Free)"
                ),
                doc=(
                    "SSH deploy key private half used to push receipt tags"
                    " on GitLab Free"
                ),
                create=_create_url(forge_kind, forge_url, "token"),
            )
        )
        seen_names.add("deploy-key")

    # 2. Mounted extension credentials declared via [credentials.<name>].
    from livery.workshop._registries import (
        _workspace_registry_scope,
        all_registry_specs,
    )

    publish_cred_vars = {
        spec.credential_var
        for spec in all_registry_specs(_workspace_registry_scope(root)).values()
        if spec.credential_var
    }
    for spec in declared_credentials():
        if spec.name in seen_names:
            continue
        oidc_active = _oidc_active_for_extension(contract, spec.extension)
        target_env = (
            envs["publish"]
            if spec.name == "package-index" or spec.secret_name in publish_cred_vars
            else (envs["govern"] if spec.access == "admin" else envs["automation"])
        )
        if oidc_active and spec.optional:
            source = "oidc"
            reason = "optional (OIDC trusted publishing active)"
        elif spec.optional:
            source = "token"
            reason = "optional"
        else:
            source = "token"
            reason = "required"
        found.append(
            DeclaredCredential(
                name=spec.name,
                owner=spec.extension or "core",
                access=spec.access,
                source=source,
                reads_as=spec.env_var,
                secret=spec.secret_name,
                environment=target_env,
                optional=spec.optional,
                needed_reason=reason,
                doc=spec.doc or f"credential declared by {spec.extension or 'core'}",
                create=spec.create,
            )
        )
        seen_names.add(spec.name)

    # 3. Custom registry destination token-env entries under [[registries.<kind>]].
    registries = contract.get("registries") or {}
    if isinstance(registries, Mapping):
        for kind, entries in sorted(registries.items()):
            if not isinstance(entries, list):
                continue
            for idx, entry in enumerate(entries, start=1):
                if not isinstance(entry, Mapping):
                    continue
                token_env = str(entry.get("token-env", "")).strip()
                if not token_env:
                    continue
                cred_name = (
                    f"registry-{kind}"
                    if len(entries) == 1
                    else f"registry-{kind}-{idx}"
                )
                if cred_name in seen_names:
                    continue
                oidc_on = bool(entry.get("oidc", False))
                found.append(
                    DeclaredCredential(
                        name=cred_name,
                        owner=f"registries.{kind}",
                        access="write",
                        source="oidc" if oidc_on else "token",
                        reads_as=token_env,
                        secret=token_env,
                        environment=envs["publish"],
                        optional=oidc_on,
                        needed_reason=(
                            "optional (OIDC enabled on registry entry)"
                            if oidc_on
                            else f"required by [[registries.{kind}]]"
                        ),
                        doc=(
                            f"registry token for {kind}"
                            f" ({entry.get('url') or entry.get('publish') or 'index'})"
                        ),
                        create="",
                    )
                )
                seen_names.add(cred_name)

    return tuple(found)


def _check_desk_ladder(
    cred: DeclaredCredential, *, forge_kind: str, forge_url: str
) -> tuple[bool, str, bool]:
    """Return ``(present, source_description, is_fallback)`` at the desk."""
    qualifier = host_qualifier(forge_kind, forge_url)
    value, var = _lookup(cred.secret, qualifier)
    if value:
        return True, var, False
    if cred.reads_as and cred.reads_as != cred.secret:
        value, var = _lookup(cred.reads_as, qualifier)
        if value:
            return True, var, False
    if cred.role in ("admin", "org") and not in_ci():
        fallback_val, fallback_var = _lookup("FORGE_TOKEN", qualifier)
        if fallback_val:
            return True, f"fallback via {fallback_var}", True
    if (
        cred.role == "automation"
        and forge_kind == "github"
        and os.environ.get("GITHUB_TOKEN")
    ):
        return True, "fallback via GITHUB_TOKEN", True
    return False, "unset", False


def _live_secret_names(
    forge_kind: str, repo: Repository, environments: set[str]
) -> dict[str, set[str]]:
    """Query live secret names per scope (environment name, or '' for repo/project)."""
    present: dict[str, set[str]] = {"": {s.name for s in repo.secret_names()}}
    if forge_kind == "github":
        existing_envs = {env.name for env in repo.environments()}
        for env_name in sorted(environments):
            if env_name in existing_envs:
                present[env_name] = {
                    s.name for s in repo.secret_names(environment=env_name)
                }
            else:
                present[env_name] = set()
    return present


def credential_statuses(
    root: Path,
    *,
    live: bool = False,
    forge: Forge | None = None,
    repo: Repository | None = None,
) -> tuple[CredentialStatus, ...]:
    """Compute desk and (when *live*) CI statuses for every workspace credential."""
    contract = load_contract(root / "workshop.toml")
    forge_table = contract.get("forge") or {}
    forge_kind = str(forge_table.get("kind", "")).strip()
    forge_url = str(forge_table.get("url", "")).strip()
    creds = all_credentials(root)

    live_map: dict[str, set[str]] | None = None
    if live:
        if repo is None:
            from livery.workshop._forge_lane import this_repository

            repo = this_repository(root)
        env_set = {c.environment for c in creds if c.environment}
        live_map = _live_secret_names(forge_kind, repo, env_set)

    results: list[CredentialStatus] = []
    for cred in creds:
        present, desk_src, is_fallback = _check_desk_ladder(
            cred, forge_kind=forge_kind, forge_url=forge_url
        )
        ci_scope = _ci_scope_label(forge_kind, cred.environment)
        ci_present: bool | None = None
        if live_map is not None:
            if forge_kind == "github":
                ci_present = cred.secret in live_map.get(cred.environment, set())
            else:
                ci_present = cred.secret in live_map.get("", set())

        if cred.source == "oidc" and cred.optional:
            status: Literal["ok", "optional", "fallback", "missing"] = "ok"
        elif present and not is_fallback:
            status = "ok"
        elif present and is_fallback:
            status = "fallback"
        elif cred.optional:
            status = "optional"
        else:
            status = "missing"

        results.append(
            CredentialStatus(
                credential=cred,
                desk_present=present,
                desk_source=desk_src,
                ci_scope=ci_scope,
                ci_present=ci_present,
                status=status,
            )
        )
    return tuple(results)


def _known_credential_names() -> tuple[str, ...]:
    root = workspace_root()
    if root is None:
        return ("automation", "admin", "org")
    try:
        return tuple(c.name for c in all_credentials(root))
    except Exception:
        return ("automation", "admin", "org")


@credential.task(name="status", effect="query")
def credential_status(
    live: Annotated[
        bool, doc("query the forge API to check whether CI secrets are stored")
    ] = False,
) -> None:
    """Report every declared core and extension credential, ladder, and CI scope."""
    root = workspace_root()
    if root is None:
        fail("no workspace: no workshop.toml above the working directory")
    statuses = credential_statuses(root, live=live)
    prog = footman.prog()
    print("Credentials:")
    for item in statuses:
        cred = item.credential
        tag = {
            "ok": "ok  ",
            "fallback": "FALL",
            "optional": "opt ",
            "missing": "MISS",
        }[item.status]
        app_note = (
            f" (App #{cred.app_id})" if cred.source == "app" and cred.app_id else ""
        )
        ci_note = ""
        if item.ci_present is True:
            ci_note = " | CI: stored"
        elif item.ci_present is False:
            ci_note = " | CI: missing"
        print(
            f"  {tag}  {cred.name} [{cred.owner}, access={cred.access},"
            f" source={cred.source}{app_note}]"
        )
        print(
            f"        secret={cred.secret} (reads as {cred.reads_as}) |"
            f" desk: {item.desk_source} | CI scope: {item.ci_scope}{ci_note}"
        )
        print(f"        {cred.needed_reason} — {cred.doc}")
        if item.status == "missing":
            if cred.create:
                print(f"        create: {cred.create}")
            print(f"        setup:  `{prog} credential.setup {cred.name}`")


def _github_roots(forge_url: str) -> tuple[str, str]:
    """Derive ``(api_url, web_url)`` for github.com or GitHub Enterprise."""
    web = (forge_url or "https://github.com").rstrip("/")
    if web in ("https://github.com", "http://github.com"):
        return "https://api.github.com", "https://github.com"
    return f"{web}/api/v3", web


def _default_manifest_app_name(project_name: str, role: str) -> str:
    """Default GitHub App name bounded to GitHub's 34-character limit."""
    base = re.sub(r"[^A-Za-z0-9-]+", "-", f"{project_name}-{role}").strip("-")
    if not base:
        base = f"livery-{role}"
    return base[:34].rstrip("-")


def _format_identity_stanza(role: str, app_id: int, *, secret: str = "") -> str:
    """Format the ``[forge.identity.<role>]`` TOML stanza for ``workshop.toml``."""
    lines = [
        f"[forge.identity.{role}]",
        'source = "app"',
        f"app-id = {app_id}",
    ]
    if secret:
        lines.append(f'secret = "{secret}"')
    return "\n".join(lines)


def _write_private_pem(path: Path, pem: str) -> None:
    """Write *pem* atomically to *path* with owner-only (0600) permissions."""
    from livery.workshop._envfile import write_private_text

    write_private_text(path, pem)


def _desk_var_name(secret_name: str, *, qualifier: str, host_scoped: bool) -> str:
    """Host-qualify forge-scoped desk credentials to prevent cross-host leaks."""
    if host_scoped and qualifier:
        return f"{secret_name}__{qualifier}"
    return secret_name


def _store_desk_app_pem(shared_dir: Path, var_name: str, pem: str) -> Path:
    """Store *pem* in a 0600 file beside ``.repo.shared.env`` and record its path."""
    from livery.workshop._envfile import set_value

    pem_path = shared_dir / "keys" / f"{var_name}.pem"
    _write_private_pem(pem_path, pem)
    shared_path = shared_dir / ".repo.shared.env"
    set_value(shared_path, var_name, str(pem_path))
    return pem_path


def _read_pem_from_stdin(name: str, secret: str) -> str:
    """Read a multi-line PEM private key from stdin (EOF or ``-----END `` line)."""
    if not footman.attended():
        return sys.stdin.read()
    print(
        f"Paste PEM private key for {name} ({secret}), then press Ctrl-D"
        " (or pass --key-file=<path>):"
    )
    lines: list[str] = []
    while True:
        line = sys.stdin.readline()
        if not line:
            break
        lines.append(line)
        if line.strip().startswith("-----END ") and line.strip().endswith("-----"):
            break
    return "".join(lines)


class _LoopbackServer(HTTPServer):
    """Serve the manifest flow without a reverse DNS lookup at the bind.

    The base class fills `server_name` through `socket.getfqdn`, a
    reverse lookup that blocks for 35 seconds on a machine whose
    resolver has no answer for the address. Nothing here reads the
    name, so the address stands in for it.
    """

    def server_bind(self) -> None:
        """Bind the socket and record the address as the server's name."""
        socketserver.TCPServer.server_bind(self)
        self.server_name = str(self.server_address[0])
        self.server_port = self.server_address[1]


def setup_github_app_manifest(
    root: Path,
    role: Literal["automation", "admin", "org"],
    *,
    org: str = "",
    personal: bool = False,
    app_name: str = "",
    environment: str = "",
    scope: Literal["repo", "desk"] = "repo",
    output_dir: str = "",
    no_browser: bool = False,
    dry_run: bool = False,
    timeout: float = 300.0,
    forge: Forge | None = None,
    repo: Repository | None = None,
    opener: Any = None,
    open_browser: Callable[[str], Any] | None = None,
    on_server_ready: Callable[[str], None] | None = None,
) -> str:
    """Create a private GitHub App for *role* via GitHub's 2-click Manifest flow.

    Starts a temporary localhost-only HTTP server on ``127.0.0.1:0`` serving
    ``/start`` (which auto-POSTs the App Manifest to GitHub with a random CSRF
    ``state`` token) and ``/callback`` (which verifies ``state`` and exchanges
    GitHub's one-time ``code`` for the App ID and RSA private key PEM).

    The raw PEM private key is never printed to stdout or returned in the
    summary; it is stored directly into the configured protected environment
    secret, the desk shared env (``scope="desk"``), or a ``0600`` PEM file
    under *output_dir*.
    """
    from livery.forge import (
        MANIFEST_PERMISSIONS,
        CreatedGitHubApp,
        ForgeError,
        build_app_manifest,
        exchange_manifest_code,
        manifest_form_url,
        parse_rsa_private_key_pem,
        render_manifest_redirect_html,
    )
    from livery.workshop._governance import place_secret

    if personal and org.strip():
        fail("pass either --org or --personal for --manifest, not both")

    contract = load_contract(root / "workshop.toml")
    forge_table = contract.get("forge") or {}
    forge_kind = str(forge_table.get("kind", "")).strip() or "github"
    if forge_kind != "github":
        fail(
            f"--manifest is only supported on GitHub"
            f" (contract declares forge kind {forge_kind!r})"
        )
    forge_url = str(forge_table.get("url", "")).strip()
    api_url, web_url = _github_roots(forge_url)
    cfg = identity_config(contract, role)
    envs = ci_environments(contract)
    env_by_role = {
        "automation": envs["automation"],
        "admin": envs["govern"],
        "org": envs["govern"],
    }
    target_env = environment.strip() or env_by_role[role]
    secret_name = cfg.secret or DEFAULT_APP_SECRETS[role]

    workspace_table = contract.get("workspace") or {}
    project_name = str(workspace_table.get("name", "")).strip() or root.resolve().name
    effective_name = app_name.strip() or _default_manifest_app_name(project_name, role)
    if personal:
        is_org = False
        target_owner = ""
    elif org.strip():
        is_org = True
        target_owner = org.strip()
    elif cfg.owner:
        is_org = True
        target_owner = cfg.owner
    else:
        is_org = False
        target_owner = ""

    form_url = manifest_form_url(target_owner, is_org=is_org, web_url=web_url)
    homepage_url = f"{web_url}/{cfg.owner}/{project_name}" if cfg.owner else web_url
    perms = MANIFEST_PERMISSIONS[role]
    perms_text = ", ".join(f"{k}:{v}" for k, v in sorted(perms.items()))
    prog = footman.prog()

    print(f"GitHub App Manifest setup for role {role!r}:")
    print(f"  app-name:    {effective_name}")
    if is_org:
        print(
            f"  owner:       {target_owner} (organisation;"
            " pass --personal for a personal account)"
        )
    else:
        print("  owner:       personal GitHub account")
    print(f"  form-url:    {form_url}")
    print(f"  permissions: {perms_text}")
    print(f"  secret:      {secret_name} (CI environment: {target_env})")

    if dry_run:
        flags = ["--manifest"]
        if personal:
            flags.append("--personal")
        elif org.strip():
            flags.append(f"--org={org.strip()}")
        if output_dir.strip():
            flags.append(f"--output-dir={output_dir.strip()}")
        cmd = f"{prog} credential.setup {role} {' '.join(flags)}"
        print(f"  next:        {cmd}")
        return f"{role}: dry-run complete; no GitHub App created (run `{cmd}`)"

    state = secrets.token_urlsafe(24)
    done = threading.Event()
    result_box: dict[str, CreatedGitHubApp | Exception] = {}
    start_html_box: list[str] = [""]

    class _ManifestHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:
            del format, args

        def _send_bytes(self, status: int, body: bytes, *, content_type: str) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body)
            self.wfile.flush()

        def do_GET(self) -> None:
            parsed = urlsplit(self.path)
            if parsed.path in ("/", "/start"):
                self._send_bytes(
                    200,
                    start_html_box[0].encode("utf-8"),
                    content_type="text/html; charset=utf-8",
                )
                return
            if parsed.path != "/callback":
                self._send_bytes(
                    404,
                    b"Not Found\n",
                    content_type="text/plain; charset=utf-8",
                )
                return
            params = parse_qs(parsed.query)
            returned_state = params.get("state", [""])[0]
            if not returned_state or not secrets.compare_digest(returned_state, state):
                self._send_bytes(
                    400,
                    b"Invalid or missing state parameter (CSRF check failed).\n",
                    content_type="text/plain; charset=utf-8",
                )
                return
            code = params.get("code", [""])[0].strip()
            if not code:
                self._send_bytes(
                    400,
                    b"Missing code parameter in GitHub callback.\n",
                    content_type="text/plain; charset=utf-8",
                )
                return
            try:
                created = exchange_manifest_code(code, api_url=api_url, opener=opener)
            except ForgeError as error:
                result_box["error"] = error
                escaped_err = html.escape(str(error), quote=True)
                self._send_bytes(
                    502,
                    (
                        "<!DOCTYPE html><html lang='en'><body>"
                        f"<h1>GitHub App creation failed</h1><p>{escaped_err}</p>"
                        "</body></html>\n"
                    ).encode(),
                    content_type="text/html; charset=utf-8",
                )
                done.set()
                return
            result_box["app"] = created
            escaped_name = html.escape(created.name or effective_name, quote=True)
            escaped_install = html.escape(created.install_url, quote=True)
            body = (
                "<!DOCTYPE html>\n"
                '<html lang="en"><head><meta charset="utf-8">'
                "<title>GitHub App Created</title></head>\n"
                "<body>\n"
                f"  <h1>Created GitHub App: {escaped_name} (ID {created.app_id})</h1>\n"
                "  <p>You can close this tab and return to your terminal.</p>\n"
                f'  <p><a href="{escaped_install}">Install this App on GitHub</a></p>\n'
                "</body></html>\n"
            ).encode()
            self._send_bytes(200, body, content_type="text/html; charset=utf-8")
            done.set()

    server = _LoopbackServer(("127.0.0.1", 0), _ManifestHandler)
    port = server.server_address[1]
    start_url = f"http://127.0.0.1:{port}/start"
    callback_url = f"http://127.0.0.1:{port}/callback"
    manifest_doc = build_app_manifest(
        effective_name,
        url=homepage_url,
        redirect_url=callback_url,
        role=role,
        public=False,
        description=f"Livery {role} identity for {project_name}",
    )
    start_html_box[0] = render_manifest_redirect_html(
        form_url, manifest_doc, state=state
    )

    thread = threading.Thread(
        target=server.serve_forever,
        kwargs={"poll_interval": 0.05},
        daemon=True,
    )
    thread.start()
    try:
        print(f"  local-url:   {start_url}")
        if on_server_ready is not None:
            on_server_ready(start_url)
        if not no_browser:
            launcher = open_browser or webbrowser.open
            launcher(start_url)
        else:
            print("  browser:     skipped (--no-browser); open the local-url above")
        finished = done.wait(timeout=timeout)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5.0)

    if not finished:
        fail(
            f"timed out after {int(timeout)}s waiting for GitHub App manifest callback"
        )
    if "error" in result_box:
        fail(f"GitHub App manifest exchange failed: {result_box['error']}")
    created_app = cast("CreatedGitHubApp", result_box["app"])

    try:
        parse_rsa_private_key_pem(created_app.pem)
    except Exception as error:
        fail(
            f"GitHub App #{created_app.app_id}: returned invalid RSA private key"
            f" PEM ({error}); nothing stored"
        )

    storage_summary: str
    try:
        if output_dir.strip():
            out_root = Path(output_dir.strip()).expanduser().resolve()
            file_stem = created_app.slug or f"github-app-{created_app.app_id}"
            pem_path = out_root / f"{file_stem}.private-key.pem"
            meta_path = out_root / f"{file_stem}.app.json"
            _write_private_pem(pem_path, created_app.pem)
            meta_path.write_text(
                json.dumps(
                    {
                        "app_id": created_app.app_id,
                        "slug": created_app.slug,
                        "name": created_app.name,
                        "html_url": created_app.html_url,
                        "install_url": created_app.install_url,
                        "owner_login": created_app.owner_login,
                        "client_id": created_app.client_id,
                        "role": role,
                        "secret": secret_name,
                        "environment": target_env,
                    },
                    indent=2,
                    sort_keys=True,
                )
                + "\n",
                encoding="utf-8",
            )
            storage_summary = (
                f"saved private key (0600) to {pem_path} and metadata to {meta_path}"
            )
        elif scope == "desk":
            from livery.workshop._env_tasks import _shared_dir

            shared_dir = _shared_dir()
            qualifier = host_qualifier(forge_kind, forge_url)
            desk_var = _desk_var_name(
                secret_name, qualifier=qualifier, host_scoped=True
            )
            pem_path = _store_desk_app_pem(shared_dir, desk_var, created_app.pem)
            shared_path = shared_dir / ".repo.shared.env"
            storage_summary = (
                f"saved private key (0600) to {pem_path} and stored"
                f" {desk_var} in {shared_path}"
            )
        else:
            storage_summary = place_secret(
                root,
                secret_name,
                created_app.pem,
                environment=target_env,
                forge=forge,
                repo=repo,
            )
    except BaseException:
        print(
            f"  created:     {created_app.name or effective_name}"
            f" (App #{created_app.app_id}, slug={created_app.slug or 'n/a'})"
        )
        print(f"  install:     {created_app.install_url}")
        raise

    stanza = _format_identity_stanza(role, created_app.app_id, secret=cfg.secret)
    print(
        f"  created:     {created_app.name or effective_name}"
        f" (App #{created_app.app_id}, slug={created_app.slug or 'n/a'})"
    )
    if created_app.owner_login:
        print(f"  owned-by:    {created_app.owner_login}")
    if created_app.client_id:
        print(f"  client-id:   {created_app.client_id}")
    print(f"  stored:      {storage_summary}")
    print(f"  install:     {created_app.install_url}")
    print(
        "               Install on 'All repositories' (org-wide so future"
        f" `{prog} new.project` repos inherit it automatically) or selected"
        " repositories."
    )
    print("  workshop.toml:")
    for line in stanza.splitlines():
        print(f"    {line}")
    return f"{role}: created GitHub App #{created_app.app_id}; {storage_summary}"


def setup_credential(
    root: Path,
    name: str,
    *,
    value: str = "",
    key_file: str = "",
    from_env: bool = False,
    environment: str = "",
    scope: Literal["repo", "desk"] = "repo",
    dry_run: bool = False,
    interactive: bool = False,
    manifest: bool = False,
    org: str = "",
    personal: bool = False,
    app_name: str = "",
    no_browser: bool = False,
    output_dir: str = "",
    forge: Forge | None = None,
    repo: Repository | None = None,
    opener: Any = None,
    open_browser: Callable[[str], Any] | None = None,
    on_server_ready: Callable[[str], None] | None = None,
) -> str:
    """Guide or perform setup for declared credential *name*.

    When *manifest* is True, runs the 2-click GitHub App Manifest browser flow
    for forge identity roles (``automation``, ``admin``, ``org``).
    When *dry_run* is True or no value is provided in non-interactive mode,
    prints the setup instructions and exact command without mutating anything.
    When a value is provided (or prompted interactively), validates it (for
    GitHub Apps, validates the RSA PEM key before storing) and stores it in
    the target scope (never echoing the secret value).
    """
    from livery.forge import ROLE_PERMISSIONS, parse_rsa_private_key_pem
    from livery.workshop._governance import place_secret

    creds = {c.name: c for c in all_credentials(root)}
    cred = creds.get(name)
    if cred is None:
        known = ", ".join(sorted(creds))
        fail(f"unknown credential {name!r}; known credentials: {known}")

    if manifest:
        if cred.role == "automation":
            manifest_role: Literal["automation", "admin", "org"] = "automation"
        elif cred.role == "admin":
            manifest_role = "admin"
        elif cred.role == "org":
            manifest_role = "org"
        else:
            fail(
                f"--manifest is only supported for forge identity roles"
                f" (automation, admin, org); got {cred.name!r}"
            )
        return setup_github_app_manifest(
            root,
            manifest_role,
            org=org,
            personal=personal,
            app_name=app_name,
            environment=environment,
            scope=scope,
            output_dir=output_dir,
            no_browser=no_browser,
            dry_run=dry_run,
            forge=forge,
            repo=repo,
            opener=opener,
            open_browser=open_browser,
            on_server_ready=on_server_ready,
        )

    prog = footman.prog()
    print(
        f"Credential: {cred.name}"
        f" ({cred.owner}, access={cred.access}, source={cred.source})"
    )
    print(f"  purpose: {cred.doc}")
    print(f"  secret:  {cred.secret} (reads as {cred.reads_as})")
    if cred.create:
        print(f"  create:  {cred.create}")
    role_perms = {str(k): v for k, v in ROLE_PERMISSIONS.items()}.get(cred.role)
    if cred.source == "app" and role_perms is not None:
        perms = ", ".join(f"{k}:{v}" for k, v in sorted(role_perms.items()))
        print(f"  app-id:  {cred.app_id} (required permissions: {perms})")
    elif (
        cred.source == "token"
        and cred.role == "admin"
        and cred.create == _CREATE_URLS[("github", "token")]
    ):
        print(
            "  scopes:  fine-grained PAT repository permissions — Administration:"
            " Read and write, Contents: Read and write, Environments: Read and"
            " write, Secrets: Read and write, Variables: Read and write"
            " (actions_variables)"
        )

    secret_value = value
    if key_file.strip() and not secret_value:
        key_path = Path(key_file.strip()).expanduser()
        if not key_path.is_file():
            fail(f"--key-file {key_path} does not exist or is not a file")
        try:
            secret_value = key_path.read_text(encoding="utf-8")
        except OSError as error:
            fail(f"cannot read --key-file {key_path}: {error}")
    if from_env and not secret_value:
        secret_value = os.environ.get(cred.secret, "") or os.environ.get(
            cred.reads_as, ""
        )
        if not secret_value:
            fail(
                f"--from-env requested for {cred.name}, but neither"
                f" {cred.secret} nor {cred.reads_as} is set"
            )
        if cred.source == "app":
            secret_value = load_pem_value(secret_value)

    if dry_run or (not secret_value and not interactive):
        if cred.source == "app":
            cmd = f"{prog} credential.setup {cred.name} --key-file=<path-to-pem>"
            print(f"  next:    {cmd}")
        else:
            cmd = f"{prog} credential.setup {cred.name} --from-env"
            print(f"  next:    export {cred.secret}=<value> && {cmd}")
        return f"{cred.name}: no changes made (run `{cmd}`)"

    if not secret_value:
        if cred.source == "app":
            secret_value = _read_pem_from_stdin(cred.name, cred.secret)
        else:
            secret_value = getpass.getpass(
                f"Enter value for {cred.name} ({cred.secret}): "
            )

    if not secret_value.strip():
        fail(f"refusing to store an empty value for {cred.name} ({cred.secret})")

    if cred.source == "app":
        try:
            parse_rsa_private_key_pem(secret_value)
        except Exception as error:
            fail(
                f"{cred.name}: invalid GitHub App private key PEM ({error});"
                " nothing stored"
            )

    if scope == "desk":
        from livery.workshop._env_tasks import _shared_dir
        from livery.workshop._envfile import set_value

        contract = load_contract(root / "workshop.toml")
        forge_table = contract.get("forge") or {}
        forge_kind = str(forge_table.get("kind", "")).strip()
        forge_url = str(forge_table.get("url", "")).strip()
        qualifier = host_qualifier(forge_kind, forge_url)
        host_scoped = (
            cred.role in ("automation", "admin", "org") or cred.name == "deploy-key"
        )
        desk_var = _desk_var_name(
            cred.secret, qualifier=qualifier, host_scoped=host_scoped
        )
        shared_dir = _shared_dir()
        shared_path = shared_dir / ".repo.shared.env"
        if cred.source == "app":
            pem_path = _store_desk_app_pem(shared_dir, desk_var, secret_value)
            return (
                f"{cred.name}: saved private key (0600) to {pem_path} and stored"
                f" {desk_var} in {shared_path}"
            )
        set_value(shared_path, desk_var, secret_value)
        return f"{cred.name}: stored {desk_var} in {shared_path}"

    target_env = environment.strip() or cred.environment
    summary = place_secret(
        root,
        cred.secret,
        secret_value,
        environment=target_env,
        forge=forge,
        repo=repo,
    )
    return f"{cred.name}: {summary}"


@credential.task(name="setup", interactive=True, rehearse=True)
def credential_setup(
    name: Annotated[
        str,
        suggest(_known_credential_names, strict=False),
        doc("declared credential name (e.g. automation, admin, org, package-index)"),
    ],
    value: Annotated[
        str,
        doc("credential value; omitted prompts securely when interactive"),
    ] = "",
    key_file: Annotated[
        str,
        doc("path to a PEM private key file (for GitHub App credentials)"),
    ] = "",
    from_env: Annotated[
        bool,
        doc("read the credential value from the local environment variable"),
    ] = False,
    environment: Annotated[
        str,
        doc("explicit protected CI environment override"),
    ] = "",
    scope: Annotated[
        Literal["repo", "desk"],
        doc(
            "where to store the credential: 'repo' (CI secret, default)"
            " or 'desk' (shared env)"
        ),
    ] = "repo",
    manifest: Annotated[
        bool,
        doc("create a private GitHub App via the 2-click browser manifest flow"),
    ] = False,
    org: Annotated[
        str,
        doc(
            "with --manifest, GitHub organisation owning the App"
            " (default: [forge] owner unless --personal)"
        ),
    ] = "",
    personal: Annotated[
        bool,
        doc("with --manifest, create the App under your personal GitHub account"),
    ] = False,
    app_name: Annotated[
        str,
        doc("with --manifest, custom name for the created GitHub App"),
    ] = "",
    no_browser: Annotated[
        bool,
        doc("with --manifest, print the local URL instead of opening a browser"),
    ] = False,
    output_dir: Annotated[
        str,
        doc(
            "with --manifest, save the PEM (0600) and metadata JSON into this"
            " directory instead of storing repository secrets"
        ),
    ] = "",
) -> None:
    """Configure a declared core or extension credential in its protected scope.

    Reads the credential's declaration (from ``[forge.identity.*]`` or an
    extension's ``[credentials.<name>]``), prints its purpose and creation URL,
    validates PEM keys for ``source = "app"`` roles, and stores the secret in
    the forge's protected scope (or desk shared env with ``--scope=desk``).
    With ``--manifest`` on ``automation``, ``admin``, or ``org``, starts a
    local loopback callback server to create a private GitHub App in two clicks
    and store its generated private key automatically. Non-interactive runs
    without ``--value``, ``--from-env``, or ``--manifest`` print the exact
    command and change nothing.
    """
    root = workspace_root()
    if root is None:
        fail("no workspace: no workshop.toml above the working directory")
    summary = setup_credential(
        root,
        name,
        value=value,
        key_file=key_file,
        from_env=from_env,
        environment=environment,
        scope=scope,
        dry_run=footman.dry_run(),
        interactive=footman.attended(),
        manifest=manifest,
        org=org,
        personal=personal,
        app_name=app_name,
        no_browser=no_browser,
        output_dir=output_dir,
    )
    print(f"  {summary}")
