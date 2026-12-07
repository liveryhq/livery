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
import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Any, Literal

import livery.footman as footman
from livery.footman import doc, fail, group, suggest
from livery.forge import Forge, Repository
from livery.workshop._contract import load_contract
from livery.workshop._extensions import workspace_root
from livery.workshop._governance import ci_environments
from livery.workshop._tokens import (
    _lookup,
    all_identity_configs,
    host_qualifier,
    in_ci,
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
        " environments, and CI secrets"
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
    from livery.workshop._points import declared_credentials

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
    for spec in declared_credentials():
        if spec.name in seen_names:
            continue
        oidc_active = _oidc_active_for_extension(contract, spec.extension)
        target_env = (
            envs["pypi"]
            if spec.name == "package-index"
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
                        environment=(
                            envs["pypi"]
                            if str(entry.get("audience", "")).strip() == "pypi"
                            else envs["automation"]
                        ),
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


@credential.task(name="status")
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


def setup_credential(
    root: Path,
    name: str,
    *,
    value: str = "",
    from_env: bool = False,
    environment: str = "",
    scope: Literal["repo", "desk"] = "repo",
    dry_run: bool = False,
    interactive: bool = False,
    forge: Forge | None = None,
    repo: Repository | None = None,
) -> str:
    """Guide or perform setup for declared credential *name*.

    When *dry_run* is True or no value is provided in non-interactive mode,
    prints the setup instructions and exact command without mutating anything.
    When a value is provided (or prompted interactively), validates it (for
    GitHub Apps, validates the RSA PEM key before storing) and stores it in
    the target scope (never echoing the secret value).
    """
    from livery.forge import ROLE_PERMISSIONS, parse_rsa_private_key_pem
    from livery.workshop._workflow_tasks import place_secret

    creds = {c.name: c for c in all_credentials(root)}
    cred = creds.get(name)
    if cred is None:
        known = ", ".join(sorted(creds))
        fail(f"unknown credential {name!r}; known credentials: {known}")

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

    secret_value = value
    if from_env and not secret_value:
        secret_value = os.environ.get(cred.secret, "") or os.environ.get(
            cred.reads_as, ""
        )
        if not secret_value:
            fail(
                f"--from-env requested for {cred.name}, but neither"
                f" {cred.secret} nor {cred.reads_as} is set"
            )

    if dry_run or (not secret_value and not interactive):
        cmd = f"{prog} credential.setup {cred.name} --from-env"
        print(f"  next:    export {cred.secret}=<value> && {cmd}")
        return f"{cred.name}: no changes made (run `{cmd}`)"

    if not secret_value:
        prompt = (
            f"Paste PEM private key for {cred.name} ({cred.secret}): "
            if cred.source == "app"
            else f"Enter value for {cred.name} ({cred.secret}): "
        )
        secret_value = getpass.getpass(prompt)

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

        shared_path = _shared_dir() / ".repo.shared.env"
        set_value(shared_path, cred.secret, secret_value)
        return f"{cred.name}: stored {cred.secret} in {shared_path}"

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


@credential.task(name="setup", interactive=True)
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
    dry_run: Annotated[
        bool,
        doc("print setup instructions and command without storing anything"),
    ] = False,
) -> None:
    """Configure a declared core or extension credential in its protected scope.

    Reads the credential's declaration (from ``[forge.identity.*]`` or an
    extension's ``[credentials.<name>]``), prints its purpose and creation URL,
    validates PEM keys for ``source = "app"`` roles, and stores the secret in
    the forge's protected scope (or desk shared env with ``--scope=desk``).
    Non-interactive runs without ``--value`` or ``--from-env`` print the exact
    command and change nothing.
    """
    root = workspace_root()
    if root is None:
        fail("no workspace: no workshop.toml above the working directory")
    summary = setup_credential(
        root,
        name,
        value=value,
        from_env=from_env,
        environment=environment,
        scope=scope,
        dry_run=dry_run,
        interactive=footman.attended(),
    )
    print(f"  {summary}")
