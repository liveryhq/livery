"""Resolve this workspace's repository on its forge.

The workspace contract's ``[forge]`` table names the kind and owner;
the repository name comes from the ``origin`` remote. Tokens resolve
through livery.workshop._tokens: ``FORGE_TOKEN`` (host-qualified
first), and each backend's own documented fallback when neither is
set. Nothing here is inferred from ambient state beyond those
documented lookups.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

import livery.footman as footman
from livery import git
from livery.footman import fail
from livery.forge import (
    Forge,
    ForgeError,
    GiteaForge,
    GithubForge,
    GitlabForge,
    PullRequest,
    Repository,
)
from livery.workshop import _stack
from livery.workshop._contract import load_contract
from livery.workshop._tokens import (
    admin_token,
    connect_role_github_app,
    forge_token,
    host_qualifier,
    identity_config,
    in_ci,
    resolve_role_token,
)

# http, https, and ssh URLs (ports and embedded credentials included),
# and the SCP-style user@host:owner/name form (git@, gitea@, etc.):
# the dev rig speaks plain http on a port, self-hosted Gitea often uses
# gitea@ for SSH, and GitLab namespaces may contain nested groups.
_REMOTE_RE = re.compile(
    r"^(?:(?:https?|ssh)://[^/]+/|[^/@:]+@[^/:]+:)"
    r"(?P<owner>.+?)/(?P<name>[^/]+?)(?:\.git)?$"
)

#: A URL's user and password, the part a credential rides in before the host.
_USERINFO_RE = re.compile(r"^(?P<scheme>[a-z][a-z0-9+.-]*://)[^/@]*@", re.IGNORECASE)


def shown_url(url: str) -> str:
    """*url* as a message may show it: any user and password replaced by ``***``.

    A remote's URL can carry a token (``http://oauth2:<token>@host/...``),
    and a refusal that names the URL is printed, logged and recorded. An
    ``ssh`` spelling (``git@host:owner/name``) names a user and no secret,
    and is shown as it is.
    """
    return _USERINFO_RE.sub(r"\g<scheme>***@", url)


def forge_repository(root: Path) -> str:
    """This workspace's repository name on its forge: the name ``origin`` points at.

    The remote's URL in either spelling, ``https://host/owner/name`` or
    ``git@host:owner/name``, with or without ``.git``.

    Raises:
        Failed: when *root* has no ``origin`` remote, or its URL names
            no owner and name.
    """
    try:
        url = git.remote_url(root)
    except git.GitError as error:
        fail(f"no origin remote:\n{error}")
    match = _REMOTE_RE.search(url)
    if match is None:
        fail(f"cannot read owner/name from origin url {shown_url(url)!r}")
    return match.group("name")


def _connect(kind: str, url: str, token: str | None) -> Forge:
    """One backend, connected; ``None`` lets its own resolution decide.

    The one place a workshop verb connects, so a refusal reads the
    same from every verb: when the lane resolved nothing and the
    backend found nothing either, the backend's own words (its
    variable, its CLI) are followed by the workshop's names, so the
    reader learns both ladders at once.

    Raises:
        ForgeError: when the backend cannot connect; a caller that
            falls open catches it, and a verb lets it stand as the
            refusal.
    """
    try:
        if kind == "github":
            return GithubForge.connect(url=url, token=token)
        if kind == "gitea":
            return GiteaForge.connect(url=url, token=token)
        if kind == "gitlab":
            return GitlabForge.connect(url=url, token=token)
    except ForgeError as error:
        if token is not None or "credential" not in str(error):
            raise
        qualifier = host_qualifier(kind, url)
        names = "FORGE_TOKEN" + (f" or FORGE_TOKEN__{qualifier}" if qualifier else "")
        raise ForgeError(f"{error}; the workshop reads {names} first") from error
    fail(f"unknown forge kind {kind!r}: use github, gitea, or gitlab")


def _repo_name_or_empty(root: Path) -> str:
    """Repository name from ``origin`` when present, else empty."""
    try:
        return forge_repository(root)
    except BaseException:
        return ""


def this_forge(root: Path) -> Forge:
    """The workspace's forge, per the contract's ``[forge]`` table.

    Honours ``[forge.identity.automation]`` when declared (supporting custom
    secret names and GitHub App installation token minting); otherwise reads
    ``FORGE_TOKEN`` (host-qualified first) and lets the backend's own
    documented fallback decide.

    Returns:
        The connected [livery.forge.Forge][].
    """
    contract = load_contract(root / "workshop.toml")
    forge_table = contract.get("forge") or {}
    kind = str(forge_table.get("kind", ""))
    url = str(forge_table.get("url", ""))
    if not kind:
        fail("workshop.toml [forge] must carry kind and owner")
    cfg = identity_config(contract, "automation")
    if cfg.source == "app":
        repo_name = _repo_name_or_empty(root)
        app_forge, _ = connect_role_github_app(root, "automation", repo=repo_name)
        if app_forge is not None:
            return app_forge
        token, _ = resolve_role_token(root, "automation", repo=repo_name)
        return _connect(kind, url, token or None)
    if cfg.secret:
        token, _ = resolve_role_token(
            root, "automation", repo=_repo_name_or_empty(root)
        )
        return _connect(kind, url, token or None)
    token, _ = forge_token(kind, url)
    return _connect(kind, url, token or None)


def admin_forge(root: Path) -> tuple[Forge, str]:
    """The forge for an admin verb, and the variable that armed it.

    Least privilege by split tokens: honours ``[forge.identity.admin]``
    when declared (supporting custom secret names and GitHub App minting),
    otherwise resolves ``FORGE_ADMIN_TOKEN`` (host-qualified first) with a
    desk fallback to the everyday token. In CI, never falls back.
    """
    contract = load_contract(root / "workshop.toml")
    table = contract.get("forge") or {}
    kind = str(table.get("kind", ""))
    url = str(table.get("url", ""))
    cfg = identity_config(contract, "admin")
    if cfg.source == "app":
        repo_name = _repo_name_or_empty(root)
        app_forge, app_var = connect_role_github_app(root, "admin", repo=repo_name)
        if app_forge is not None:
            return app_forge, app_var
    if cfg.source == "app" or cfg.secret:
        token, var = resolve_role_token(root, "admin", repo=_repo_name_or_empty(root))
        if not token:
            if in_ci():
                fail(
                    f"missing admin credential ({cfg.effective_secret}) in CI;"
                    f" run `{footman.prog()} credential.setup admin` to configure it"
                )
            return this_forge(root), ""
        admin_vars = (cfg.effective_secret, cfg.env_var, "FORGE_ADMIN_TOKEN")
        if any(var.startswith(prefix) for prefix in admin_vars if prefix):
            return _connect(kind, url, token), var
        return this_forge(root), ""
    token, var = admin_token(kind, url)
    if not var.startswith("FORGE_ADMIN_TOKEN"):
        if in_ci() and not token:
            fail(
                "missing admin credential (FORGE_ADMIN_TOKEN) in CI;"
                f" run `{footman.prog()} credential.setup admin` to configure it"
            )
        return this_forge(root), ""
    return _connect(kind, url, token), var


def org_owner(root: Path) -> str:
    """Organisation owner configured for the ``org`` role (or ``[forge] owner``)."""
    contract = load_contract(root / "workshop.toml")
    cfg = identity_config(contract, "org")
    if not cfg.owner:
        fail("workshop.toml [forge] must carry owner (or [forge.identity.org] owner)")
    return cfg.owner


def org_forge(root: Path) -> tuple[Forge, str]:
    """The forge for an organisation-scoped verb, and the variable that armed it.

    Honours ``[forge.identity.org]`` (token or GitHub App); at the desk
    falls back directly to the everyday token (never ``FORGE_ADMIN_TOKEN``).
    In CI, refuses when the ``org`` credential is absent.
    """
    contract = load_contract(root / "workshop.toml")
    table = contract.get("forge") or {}
    kind = str(table.get("kind", ""))
    url = str(table.get("url", ""))
    if not kind:
        fail("workshop.toml [forge] must carry kind and owner")
    cfg = identity_config(contract, "org")
    if cfg.source == "app":
        app_forge, app_var = connect_role_github_app(root, "org")
        if app_forge is not None:
            return app_forge, app_var
    token, var = resolve_role_token(root, "org")
    if not token:
        if in_ci():
            fail(
                f"missing org credential ({cfg.effective_secret}) in CI;"
                f" run `{footman.prog()} credential.setup org` to configure it"
            )
        return this_forge(root), ""
    org_vars = (cfg.effective_secret, cfg.env_var, "FORGE_ORG_TOKEN")
    armed = var if any(var.startswith(prefix) for prefix in org_vars if prefix) else ""
    return _connect(kind, url, token), armed


def admin_repository(root: Path) -> tuple[Repository, str]:
    """The repository bound to the admin ladder's forge."""
    contract = load_contract(root / "workshop.toml")
    owner = str((contract.get("forge") or {}).get("owner", ""))
    if not owner:
        fail("workshop.toml [forge] must carry kind and owner")
    forge, var = admin_forge(root)
    return forge.repository(owner, forge_repository(root)), var


def this_repository(root: Path) -> Repository:
    """The workspace's repository, per the contract and the remote."""
    contract = load_contract(root / "workshop.toml")
    owner = str((contract.get("forge") or {}).get("owner", ""))
    if not owner:
        fail("workshop.toml [forge] must carry kind and owner")
    return this_forge(root).repository(owner, forge_repository(root))


def forge_kind(root: Path) -> str:
    """The forge the workspace's contract names, ``github``, ``gitea`` or ``gitlab``.

    Empty when the contract names none, which the fake forge speaks for,
    and when there is no contract to read.
    """
    path = root / "workshop.toml"
    if not path.is_file():
        return ""
    contract = load_contract(path)
    return str((contract.get("forge") or {}).get("kind", ""))


@dataclass(frozen=True)
class ForkContext:
    """Whether *root* is a contributor fork checkout, and where its remotes point.

    A checkout is a fork when ``origin``'s owner differs from the workspace
    contract's ``[forge] owner``. When an ``upstream`` remote is configured,
    base comparisons and integrations read ``upstream/<base>``; otherwise they
    fall back to ``origin/<base>`` while pull requests still target the
    canonical repository from ``[forge]``.

    Attributes:
        is_fork: Whether ``origin`` points at a different owner than ``[forge] owner``.
        fork_owner: The owner of ``origin`` when ``is_fork`` is true; ``""`` otherwise.
        upstream_owner: The canonical owner from ``[forge] owner``; ``""`` when absent.
        base_remote: The remote holding the target base branch: ``"upstream"``
            when ``is_fork`` and an ``upstream`` remote exists, else ``"origin"``.
    """

    is_fork: bool
    fork_owner: str
    upstream_owner: str
    base_remote: str = "origin"


def origin_owner(root: Path) -> str:
    """The owner (or GitLab namespace) from ``origin``'s URL; ``""`` when absent."""
    try:
        url = git.remote_url(root)
    except git.GitError:
        return ""
    match = _REMOTE_RE.search(url)
    return match.group("owner") if match is not None else ""


def fork_context(root: Path) -> ForkContext:
    """Describe whether *root* is a fork checkout of ``[forge] owner``."""
    path = root / "workshop.toml"
    if not path.is_file():
        return ForkContext(False, "", "")
    contract = load_contract(path)
    upstream_owner = str((contract.get("forge") or {}).get("owner", "")).strip()
    if not upstream_owner:
        return ForkContext(False, "", "")
    owner = origin_owner(root)
    if not owner or owner.casefold() == upstream_owner.casefold():
        return ForkContext(False, "", upstream_owner)
    base_remote = "upstream" if git.has_remote(root, "upstream") else "origin"
    return ForkContext(
        is_fork=True,
        fork_owner=owner,
        upstream_owner=upstream_owner,
        base_remote=base_remote,
    )


def pull_request_for(repo: Repository, root: Path, branch: str) -> PullRequest | None:
    """The pull request *branch* is or was the head of, or None.

    By head branch first, then by the branch's head commit: a forge
    that deletes the head branch on merge may clear the merged pull
    request's head ref, and the commit persists after the branch is
    gone. A pull request found by the commit is the branch's own only
    when its head branch is *branch* or empty, and never while
    *branch* is a stacked branch still at the commit it started from:
    that commit is the parent's head, so the pull request found is the
    parent's. A forge that cannot be asked raises; the caller decides
    what an unanswered question means, never this function.
    """
    head_repo = fork_context(root).fork_owner
    pr = (
        repo.pr.find_by_head(branch, state="all", head_repo=head_repo)
        if head_repo
        else repo.pr.find_by_head(branch, state="all")
    )
    if pr is not None:
        return pr
    sha = git.any_head(root, branch)
    if not sha:
        return None
    pr = repo.pr.find_by_head_sha(sha)
    if pr is None or (pr.head_branch and pr.head_branch != branch):
        return None
    _parent, start = _stack.stack(root, branch)
    return None if start == sha else pr


def connect_forge(kind: str, url: str, token: str | None) -> Forge:
    """Connect one forge backend; thin public alias of `_connect`."""
    return _connect(kind, url, token)
