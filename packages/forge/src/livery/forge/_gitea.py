"""The Gitea backend: livery.forge.Forge over Gitea's REST v1 API.

Server floor: Gitea 28.0, the first line with workflow-run cancellation
and dynamic Actions matrices. Every other operation works on earlier
servers; livery.forge.Checks.cancel_run probes the version once and
raises livery.forge.Unsupported naming it when the server predates the
endpoint.

Construction and the token rule: livery.forge.GiteaForge.connect
resolves the server once, an explicit ``url`` beating the configured
``GITEA_URL``, and reads ``GITEA_TOKEN`` unless a token is passed. The
token belongs to the configured host and no other:
livery.forge.gitea_is_configured_host is the test to apply before
constructing a client for a checkout's remote, and a foreign host is
read anonymously (``token=""``) instead of being sent a token it never
issued.
"""

from __future__ import annotations

import os
import re
from collections.abc import Iterator, Mapping
from datetime import datetime
from itertools import islice
from types import TracebackType
from typing import Any, Self
from urllib.parse import quote

from livery.forge._errors import ForgeError, Unsupported, refuse_unknown_labels
from livery.forge._http import JsonClient, Opener, latest_timestamp
from livery.forge._protocol import (
    Admin,
    Checks,
    Issues,
    PullRequests,
    Releases,
    Repository,
    Schedules,
    Variables,
)
from livery.forge._schedules import DeclinedSchedules
from livery.forge._types import (
    Annotation,
    Asset,
    Capability,
    CheckState,
    Codeowners,
    CodeownersEntry,
    CombinedStatus,
    Comment,
    Conclusion,
    EnvironmentInfo,
    Issue,
    ItemState,
    Job,
    Label,
    PackageVersion,
    Protection,
    PullRequest,
    RateBudget,
    RegistryKind,
    Release,
    RepoConfig,
    RepoInfo,
    Review,
    ReviewState,
    Run,
    RunStatus,
    ScheduleEvent,
    ScheduleEventKind,
    SecretInfo,
    StateFilter,
    Step,
)

#: The Gitea 28.0 floor for run cancellation (livery.forge.Checks.cancel_run).
CANCEL_FLOOR = (28, 0)


def gitea_configured_host() -> str:
    """The host ``GITEA_TOKEN`` belongs to, from ``GITEA_URL``, lowercased.

    Empty when no server is configured. Never a checkout's remote: the
    point is to have something to compare a remote against.
    """
    url = os.environ.get("GITEA_URL", "")
    return url.split("://", 1)[-1].strip("/").lower()


def gitea_is_configured_host(host: str) -> bool:
    """Whether *host* is the server this environment holds a token for.

    Apply this before constructing a client for a host taken from a
    checkout's remote; a foreign host is read with ``token=""`` rather
    than sent a token it never issued.
    """
    return bool(host) and host.lower() == gitea_configured_host()


def _version_pair(version: str) -> tuple[int, int]:
    """The leading major.minor of a Gitea version string, (0, 0) unparsed."""
    match = re.match(r"(\d+)\.(\d+)", version)
    if match is None:
        return (0, 0)
    return (int(match.group(1)), int(match.group(2)))


def _check_state(state: str, contexts: int) -> CheckState:
    """Gitea's combined-status state, normalised."""
    if contexts == 0:
        return "none"
    if state == "success":
        return "success"
    if state in ("failure", "error"):
        return "failure"
    return "pending"


_TERMINAL = {"success", "failure", "cancelled", "skipped", "stopped"}

_CONCLUSIONS: dict[str, Conclusion] = {
    "success": "success",
    "failure": "failure",
    "cancelled": "cancelled",
    "skipped": "skipped",
}


def _run_state(raw_status: str, raw_conclusion: str) -> tuple[RunStatus, Conclusion]:
    """Gitea's run or job status pair, normalised to the protocol's.

    Gitea reports terminal runs through ``status`` and sometimes also
    ``conclusion``; either way the verdict maps into the protocol's
    conclusions, an unknown terminal word reading as failure.
    """
    verdict = raw_conclusion or (raw_status if raw_status in _TERMINAL else "")
    if verdict:
        return ("completed", _CONCLUSIONS.get(verdict, "failure"))
    if raw_status == "running":
        return ("running", "")
    return ("queued", "")


def _when(value: object) -> str:
    """A time as the API served it, or empty for one the server has not set.

    Gitea keeps a run's, a job's and a step's times as Unix seconds and
    serves an unset one as the epoch itself, in the server's offset:
    a running job's end and a queued job's start both arrive as
    1970-01-01. Read as a time, the epoch measures the job at minus
    the current date. The protocol promises an empty string for a
    time the forge has not set, so the epoch reads as empty, and so
    does Go's zero time, which a time column serves for the same case.
    """
    text = str(value or "")
    if not text:
        return ""
    try:
        moment = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return text
    return "" if moment.year <= 1970 else text


def _steps(raw: list[dict[str, Any]]) -> tuple[Step, ...]:
    """A job's steps as the API lists them, each with its times."""
    steps = []
    for entry in raw:
        _, conclusion = _run_state(
            str(entry.get("status", "")), str(entry.get("conclusion") or "")
        )
        steps.append(
            Step(
                name=str(entry.get("name", "")),
                conclusion=conclusion,
                started_at=_when(entry.get("started_at")),
                completed_at=_when(entry.get("completed_at")),
            )
        )
    return tuple(steps)


class GiteaForge:
    """One Gitea server, spoken to through livery.forge.Forge's verbs.

    Build with livery.forge.GiteaForge.connect; the constructor takes
    the resolved values and applies no environment fallbacks.

    Args:
        api_base: The API root, ``<server>/api/v1``.
        token: The token sent on every request; empty reads anonymously.
        opener: The network seam; the redirect-refusing default when
            omitted.
    """

    def __init__(
        self, api_base: str, *, token: str, opener: Opener | None = None
    ) -> None:
        """Bind the client to *api_base* with *token*."""
        headers = {"Authorization": f"token {token}"} if token else {}
        headers["Accept"] = "application/json"
        self._client = JsonClient(api_base, headers=headers, opener=opener)
        self._token = token
        self._version: str | None = None
        # Gitea serves the API under /api/v1 on the web host.
        self._web_root = api_base.rstrip("/").removesuffix("/api/v1")

    @property
    def token(self) -> str:
        """The credential this connection authenticates with; empty when anonymous."""
        return self._token

    @classmethod
    def connect(
        cls,
        *,
        url: str = "",
        token: str | None = None,
        opener: Opener | None = None,
    ) -> GiteaForge:
        """The server, resolved once, never inferred from ambient state.

        An explicit *url* wins; ``GITEA_URL`` is the configured
        default. *token* defaults to ``GITEA_TOKEN``; a missing token
        raises rather than silently reading anonymously, because an
        unauthenticated write fails later and further from the cause.
        ``tea`` prints no token of its own, so there is no CLI to fall
        back to. Pass ``token=""`` to read a foreign or public server
        anonymously on purpose.
        """
        web = url or os.environ.get("GITEA_URL", "")
        if not web:
            raise ForgeError(
                "no Gitea server to connect to: pass url= or set GITEA_URL"
            )
        resolved = os.environ.get("GITEA_TOKEN", "") if token is None else token
        if token is None and not resolved:
            raise ForgeError("no Gitea credential: set GITEA_TOKEN")
        return cls(f"{web.rstrip('/')}/api/v1", token=resolved, opener=opener)

    def whoami(self) -> str:
        """The authenticated user's login name (``GET /user``)."""
        data = self._client.request("/user")
        return str(data.get("login", ""))

    def server_version(self) -> str:
        """The server's version string (``GET /version``), cached."""
        if self._version is None:
            data = self._client.request("/version")
            self._version = str(data.get("version", ""))
        return self._version

    def registry_url(self, kind: RegistryKind, owner: str) -> str:
        """Resolve *owner*'s hosted package registry URL for *kind* on Gitea.

        Accepts any package protocol supported by Gitea's Package Registry
        (``pypi``/``python``, ``conan``, ``cargo``, ``oci``/``container``,
        ``npm``, ``go``, ``nuget``, ``maven``, ``helm``, ``rubygems``,
        ``composer``, ``generic``, etc.) and raises Unsupported for unknown
        protocol names.
        """
        host = self._web_root
        pkg_type = _gitea_package_type(kind)
        if pkg_type == "container":
            bare = host.split("://", 1)[-1]
            return f"{bare}/{owner}"
        return f"{host}/api/packages/{owner}/{pkg_type}"

    def supports(self, capability: Capability) -> bool:
        """Gitea offers every named capability."""
        return capability in (
            "auto_merge",
            "force_cancel",
            "required_contexts",
            "min_approvals",
            "dismiss_stale_reviews",
            "ci_secrets",
            "schedule_events",
            "admin_orgs",
            "admin_users",
            "runner_tokens",
            "repo_import",
            "package_delete",
        )

    @property
    def admin(self) -> Admin:
        """The administrative operations for this Gitea server."""
        return _GiteaAdmin(self, self._client)

    def repository(self, owner: str, name: str) -> Repository:
        """The view onto one repository. Cheap, no network."""
        return _GiteaRepository(self, self._client, owner, name)

    def members(self, owner: str) -> tuple[str, ...]:
        """The org's member logins; a user namespace is its one login."""
        try:
            rows = self._client.paginate(
                lambda page: self._client.request(
                    f"/orgs/{quote(owner)}/members?limit=50&page={page}"
                ),
                subject=f"/orgs/{owner}/members",
            )
        except ForgeError as error:
            if error.status == 404:
                return (owner,)
            raise
        return tuple(sorted(str(row.get("login", "")) for row in rows))

    def teams(self, owner: str) -> tuple[str, ...]:
        """The org's team names; a user namespace has none."""
        try:
            rows = self._client.paginate(
                lambda page: self._client.request(
                    f"/orgs/{quote(owner)}/teams?limit=50&page={page}"
                ),
                subject=f"/orgs/{owner}/teams",
            )
        except ForgeError as error:
            if error.status == 404:
                return ()
            raise
        return tuple(sorted(str(row.get("name", "")) for row in rows))

    def codeowners(self, entries: tuple[CodeownersEntry, ...]) -> Codeowners:
        """Gitea's dialect: ``.gitea/CODEOWNERS``, ``@owner`` lines.

        Same shape as GitHub's; a per-path approval count is
        approximated repository-wide through protection, with the
        highest declared count rendered as a leading comment so
        ``approvals`` edits force a CODEOWNERS diff.
        """
        if not entries:
            return Codeowners(path=".gitea/CODEOWNERS", content="", notes=())
        highest = max(entry.min_approvals for entry in entries)
        lines = [f"# approvals: {highest}"]
        notes = []
        current_section = ""
        for entry in entries:
            if entry.section != current_section:
                current_section = entry.section
                if current_section:
                    lines.append(f"# {current_section}")
            owners = " ".join(f"@{name}" for name in entry.owners)
            lines.append(f"{entry.path} {owners}")
            if entry.min_approvals > 1:
                notes.append(
                    f"{entry.path}: {entry.min_approvals} approvals wanted;"
                    " Gitea expresses one repository-wide count through"
                    " protection, not per path"
                )
        return Codeowners(
            path=".gitea/CODEOWNERS",
            content="\n".join(lines) + "\n",
            notes=tuple(notes),
        )

    def user_url(self, login: str) -> str:
        """The address of *login*'s profile; nothing on the wire."""
        return f"{self._web_root}/{login}"

    def create_repo(
        self,
        owner: str,
        name: str,
        *,
        private: bool = True,
        description: str = "",
    ) -> Repository:
        """Create the repository under an org or the token's own user.

        ``auto_init`` gives it the default branch the protocol
        requires. Creating under a user other than the token's own is
        not a thing Gitea offers and raises.
        """
        body = {
            "name": name,
            "private": private,
            "description": description,
            "auto_init": True,
        }
        if self._client.request(f"/orgs/{quote(owner)}", none_on=(404,)) is not None:
            self._client.request(
                f"/orgs/{quote(owner)}/repos", method="POST", data=body
            )
        elif owner == self.whoami():
            self._client.request("/user/repos", method="POST", data=body)
        else:
            raise ForgeError(
                f"cannot create {owner}/{name}: {owner} is neither an"
                " organisation nor the token's own user"
            )
        return self.repository(owner, name)

    def get_repo(self, owner: str, name: str) -> RepoInfo | None:
        """The repository's settings, or None when it does not exist."""
        data = self._client.request(
            f"/repos/{quote(owner)}/{quote(name)}", none_on=(404,)
        )
        if data is None:
            return None
        return RepoInfo(
            owner=owner,
            name=name,
            default_branch=str(data.get("default_branch", "")),
            private=bool(data.get("private", False)),
        )

    def delete_repo(self, owner: str, name: str) -> None:
        """Delete the repository; one already gone is success.

        Gitea deletes a repository with a long run history slowly (a
        loop repository with 1,400 runs outran a 30 s wait), so the
        request is given two minutes; the deletion completes on the
        server whether or not the client waits for it.
        """
        self._client.request(
            f"/repos/{quote(owner)}/{quote(name)}",
            method="DELETE",
            none_on=(404,),
            timeout=120.0,
        )

    def fork_repo(self, owner: str, name: str, *, into: str = "") -> Repository:
        """Fork *owner*/*name* into the token's user or *into* organisation."""
        body: dict[str, Any] = {}
        if into and into != self.whoami():
            body["organization"] = into
        data = self._client.request(
            f"/repos/{quote(owner)}/{quote(name)}/forks",
            method="POST",
            data=body,
        )
        fork_owner = str(
            (data.get("owner") or {}).get("login") or into or self.whoami()
        )
        fork_name = str(data.get("name") or name)
        return self.repository(fork_owner, fork_name)

    def close(self) -> None:
        """Close any pooled HTTP connections held by this forge client."""
        self._client.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        del exc_type, exc, tb
        self.close()

    def _require_cancel_floor(self) -> None:
        """Raise unless the server has run cancellation (Gitea 28.0 or later)."""
        version = self.server_version()
        if _version_pair(version) < CANCEL_FLOOR:
            raise Unsupported(
                f"this Gitea is {version}, and run cancellation arrives in"
                f" {CANCEL_FLOOR[0]}.{CANCEL_FLOOR[1]}: upgrade the server"
            )


_GITEA_PROTOCOL_ALIASES: dict[str, str] = {
    "python": "pypi",
    "oci": "container",
}

#: Package protocols natively hosted by Gitea's Package Registry.
_GITEA_PACKAGE_PROTOCOLS: frozenset[str] = frozenset(
    {
        "alpine",
        "arch",
        "cargo",
        "chef",
        "composer",
        "conan",
        "conda",
        "container",
        "cran",
        "debian",
        "generic",
        "go",
        "helm",
        "maven",
        "npm",
        "nuget",
        "pub",
        "pypi",
        "rpm",
        "rubygems",
        "swift",
        "vagrant",
    }
)


def _gitea_package_type(kind: RegistryKind) -> str:
    cleaned = kind.strip().lower()
    pkg_type = _GITEA_PROTOCOL_ALIASES.get(cleaned, cleaned)
    if pkg_type not in _GITEA_PACKAGE_PROTOCOLS:
        raise Unsupported(f"gitea hosts no {kind!r} package registry")
    return pkg_type


class _GiteaAdmin:
    """Administrative operations against Gitea's REST v1 API."""

    def __init__(self, forge: GiteaForge, client: JsonClient) -> None:
        self._forge = forge
        self._client = client

    def ensure_org(self, name: str, *, visibility: str = "public") -> None:
        existing = self._client.request(f"/orgs/{quote(name)}", none_on=(404,))
        if existing is None:
            self._client.request(
                "/orgs",
                method="POST",
                data={"username": name, "visibility": visibility},
            )
            return
        if str(existing.get("visibility") or "") != visibility:
            self._client.request(
                f"/orgs/{quote(name)}",
                method="PATCH",
                data={"visibility": visibility},
            )

    def ensure_user(
        self,
        username: str,
        email: str,
        password: str,
        *,
        admin: bool = False,
    ) -> None:
        existing = self._client.request(f"/users/{quote(username)}", none_on=(404,))
        if existing is not None:
            return
        self._client.request(
            "/admin/users",
            method="POST",
            data={
                "username": username,
                "email": email,
                "password": password,
                "must_change_password": False,
                "visibility": "public",
            },
        )
        if admin:
            self._client.request(
                f"/admin/users/{quote(username)}",
                method="PATCH",
                data={"login_name": username, "source_id": 0, "admin": True},
            )

    def ensure_org_member(self, org: str, username: str) -> None:
        teams = self._client.request(f"/orgs/{quote(org)}/teams") or []
        team_id: int | None = None
        for team in teams:
            if str(team.get("name") or "").lower() == "owners":
                team_id = int(team["id"])
                break
        if team_id is None and teams:
            team_id = int(teams[0]["id"])
        if team_id is None:
            raise ForgeError(
                f"organisation {org!r} has no teams to add {username!r} to",
                status=404,
                method="GET",
                endpoint=f"/orgs/{quote(org)}/teams",
            )
        self._client.request(
            f"/teams/{team_id}/members/{quote(username)}",
            method="PUT",
        )

    def create_token(
        self,
        username: str,
        name: str,
        *,
        scopes: tuple[str, ...] = (),
    ) -> str:
        data = self._client.request(
            f"/users/{quote(username)}/tokens",
            method="POST",
            data={"name": name, "scopes": list(scopes or ("all",))},
        )
        return str((data or {}).get("sha1") or "")

    def runner_registration_token(
        self,
        *,
        owner: str = "",
        repo: str = "",
    ) -> str:
        if owner and repo:
            endpoint = (
                f"/repos/{quote(owner)}/{quote(repo)}"
                "/actions/runners/registration-token"
            )
        elif owner:
            endpoint = f"/orgs/{quote(owner)}/actions/runners/registration-token"
        else:
            endpoint = "/admin/actions/runners/registration-token"
        data = self._client.request(endpoint, method="POST")
        return str((data or {}).get("token") or "")

    def import_repo(
        self,
        owner: str,
        name: str,
        source_url: str,
        *,
        auth_token: str = "",
        private: bool = True,
        description: str = "",
    ) -> Repository:
        body: dict[str, Any] = {
            "clone_addr": source_url,
            "repo_owner": owner,
            "repo_name": name,
            "private": private,
            "description": description,
        }
        if auth_token:
            body["auth_token"] = auth_token
        self._client.request("/repos/migrate", method="POST", data=body)
        return self._forge.repository(owner, name)

    def list_packages(
        self,
        owner: str,
        *,
        kind: RegistryKind = "python",
        repo: str = "",
    ) -> tuple[PackageVersion, ...]:
        del repo
        pkg_type = _gitea_package_type(kind)
        try:
            rows = self._client.paginate(
                lambda page: self._client.request(
                    f"/packages/{quote(owner)}?type={pkg_type}&limit=50&page={page}"
                ),
                subject=f"/packages/{owner}",
            )
        except ForgeError as error:
            if error.status == 404:
                return ()
            raise
        return tuple(
            PackageVersion(
                kind=kind, name=str(row["name"]), version=str(row["version"])
            )
            for row in rows
            if row.get("name") and row.get("version")
        )

    def delete_package_version(
        self,
        owner: str,
        kind: RegistryKind,
        name: str,
        version: str,
        *,
        repo: str = "",
    ) -> bool:
        del repo
        pkg_type = _gitea_package_type(kind)
        result = self._client.request(
            f"/packages/{quote(owner)}/{pkg_type}"
            f"/{quote(name, safe='')}/{quote(version, safe='')}",
            method="DELETE",
            none_on=(404,),
        )
        return result is not None


class _GiteaRepository:
    """The livery.forge.Repository view onto one Gitea repository."""

    def __init__(
        self, forge: GiteaForge, client: JsonClient, owner: str, name: str
    ) -> None:
        self._owner = owner
        self._name = name
        self._forge = forge
        self._client = client
        self._base = f"/repos/{quote(owner)}/{quote(name)}"
        self.pr: PullRequests = _GiteaPullRequests(client, self._base)
        self.checks: Checks = _GiteaChecks(forge, client, self._base)
        self.issue: Issues = _GiteaIssues(forge, client, self._base)
        self.release: Releases = _GiteaReleases(client, self._base)
        self.schedule: Schedules = DeclinedSchedules("gitea")
        self.variables: Variables = _GiteaVariables(client, self._base)

    @property
    def owner(self) -> str:
        """The owner the view is bound to."""
        return self._owner

    @property
    def name(self) -> str:
        """The repository name the view is bound to."""
        return self._name

    def rate_budget(self) -> RateBudget | None:
        """The API budget the server reported on this client's last response."""
        return self._client.budget

    def ensure_pages(self, *, build_type: str = "workflow") -> None:
        """Decline: Gitea ships no Pages to configure.

        The capability is ``pages_config``.
        """
        raise Unsupported(
            "gitea cannot enable pages hosting through the API"
            " (capability: pages_config)"
        )

    def _protect_tags(
        self,
        patterns: tuple[str, ...],
        extra_users: tuple[str, ...] | None = None,
    ) -> None:
        """Protect *patterns*: matching tags cannot be deleted or moved.

        Creation stays with the configuring identity (plus any
        *extra_users*): Gitea's protected tags admit only whitelisted
        users, and the lane that configures may differ from the
        automation lane that pushes receipts. Existing rules are
        reconciled via ``PATCH`` whenever any required username is
        absent from the reported ``whitelist_usernames`` (Gitea v28.5
        ``convert.ToTagProtection`` omits non-member site admins from
        ``GET`` responses even after ``PATCH`` persists them, so the
        reconciliation stays idempotent while guaranteeing their UID is
        saved).
        """
        existing = self._client.request(f"{self._base}/tag_protections")
        by_pattern: dict[str, dict[str, Any]] = {
            str(entry.get("name_pattern", "")): entry
            for entry in existing or []
            if isinstance(entry, dict)
        }
        required_users = tuple(
            dict.fromkeys(
                user for user in (self._forge.whoami(), *(extra_users or ())) if user
            )
        )
        for pattern in patterns:
            entry = by_pattern.get(pattern)
            if entry is None:
                self._client.request(
                    f"{self._base}/tag_protections",
                    method="POST",
                    data={
                        "name_pattern": pattern,
                        "whitelist_usernames": list(required_users),
                    },
                )
                continue
            existing_users = [
                str(user) for user in (entry.get("whitelist_usernames") or []) if user
            ]
            missing = [user for user in required_users if user not in existing_users]
            rule_id = entry.get("id")
            if not missing or rule_id is None:
                continue
            payload: dict[str, Any] = {
                "whitelist_usernames": list(
                    dict.fromkeys([*existing_users, *required_users])
                )
            }
            existing_teams = [
                str(team) for team in (entry.get("whitelist_teams") or []) if team
            ]
            if existing_teams:
                payload["whitelist_teams"] = existing_teams
            self._client.request(
                f"{self._base}/tag_protections/{rule_id}",
                method="PATCH",
                data=payload,
            )

    def configure(self, config: RepoConfig) -> None:
        """Assert the stated settings; every step probes before acting."""
        if config.environments is not None or config.environment_secrets is not None:
            raise Unsupported(
                "Gitea Actions has repository and organisation secrets only,"
                " with no branch-scoped environments"
                " (capability: scoped_secrets)"
            )
        patch: dict[str, Any] = {}
        if config.default_branch is not None:
            patch["default_branch"] = config.default_branch
        if config.squash_only is not None and config.squash_only:
            patch.update(
                allow_squash_merge=True,
                allow_merge_commits=False,
                allow_rebase=False,
                allow_rebase_explicit=False,
                default_merge_style="squash",
            )
        if config.delete_branch_on_merge is not None:
            patch["default_delete_branch_after_merge"] = config.delete_branch_on_merge
        if patch:
            self._client.request(self._base, method="PATCH", data=patch)
        # allow_auto_merge needs no switch: scheduling a merge is always
        # available on Gitea.
        if (
            config.required_contexts is not None
            or config.min_approvals is not None
            or config.require_codeowner_review is not None
            or config.dismiss_stale_reviews is not None
            or config.block_on_outdated is not None
        ):
            self._protect_default_branch(config)
        if config.protected_tag_patterns is not None:
            self._protect_tags(
                config.protected_tag_patterns,
                extra_users=config.protected_tag_users,
            )
        if config.secrets is not None:
            for key, value in config.secrets.items():
                self._client.request(
                    f"{self._base}/actions/secrets/{quote(key)}",
                    method="PUT",
                    data={"data": value},
                )
        if config.variables is not None:
            for key, value in config.variables.items():
                exists = self._client.request(
                    f"{self._base}/actions/variables/{quote(key)}", none_on=(404,)
                )
                method = "PUT" if exists is not None else "POST"
                self._client.request(
                    f"{self._base}/actions/variables/{quote(key)}",
                    method=method,
                    data={"value": value},
                )
        if config.labels is not None:
            self._ensure_labels(config.labels)

    def _protect_default_branch(self, config: RepoConfig) -> None:
        """Apply the protection half of *config* as one rule.

        Admins are always bound (``apply_to_admins``): a protection
        that exempts admins is a bypass nobody reviewed.
        """
        info = self._forge.get_repo(self._owner, self._name)
        if info is None:
            raise ForgeError(f"{self._owner}/{self._name} does not exist")
        branch = info.default_branch
        payload: dict[str, object] = {
            "branch_name": branch,
            "rule_name": branch,
            "apply_to_admins": True,
        }
        if config.required_contexts is not None:
            payload["enable_status_check"] = True
            payload["status_check_contexts"] = list(config.required_contexts)
        if config.min_approvals is not None:
            payload["required_approvals"] = config.min_approvals
        if config.require_codeowner_review is not None:
            # Gitea has no codeowner-approval switch; the closest
            # enforceable substitute is blocking on official review
            # requests, which codeowners files feed. The substitution
            # is documented on RepoConfig.require_codeowner_review.
            payload["block_on_official_review_requests"] = (
                config.require_codeowner_review
            )
        if config.dismiss_stale_reviews is not None:
            payload["dismiss_stale_approvals"] = config.dismiss_stale_reviews
        if config.block_on_outdated is not None:
            payload["block_on_outdated_branch"] = config.block_on_outdated
        existing = self._client.request(
            f"{self._base}/branch_protections/{quote(branch)}", none_on=(404,)
        )
        if existing is None:
            self._client.request(
                f"{self._base}/branch_protections", method="POST", data=payload
            )
        else:
            self._client.request(
                f"{self._base}/branch_protections/{quote(branch)}",
                method="PATCH",
                data=payload,
            )

    def _ensure_labels(self, labels: tuple[Label, ...]) -> None:
        """Create or update each label by name; none are ever deleted."""
        existing = _label_ids(self._client, self._base)
        for label in labels:
            body = {
                "name": label.name,
                "color": f"#{label.color.lstrip('#')}",
                "description": label.description,
            }
            if label.name in existing:
                self._client.request(
                    f"{self._base}/labels/{existing[label.name]}",
                    method="PATCH",
                    data=body,
                )
            else:
                self._client.request(f"{self._base}/labels", method="POST", data=body)

    def tags(self, prefix: str = "") -> tuple[str, ...]:
        """Every tag name, or every one starting with *prefix*, in one request.

        Gitea lists the refs under a prefix whole, unpaged, and answers
        404 when none matches.
        """
        path = f"{self._base}/git/refs/tags" + (f"/{quote(prefix)}" if prefix else "")
        refs = self._client.request(path, none_on=(404,)) or []
        return tuple(str(ref["ref"]).removeprefix("refs/tags/") for ref in refs)

    def branch_exists(self, branch: str) -> bool:
        """Whether *branch* exists."""
        return (
            self._client.request(
                f"{self._base}/branches/{quote(branch, safe='')}", none_on=(404,)
            )
            is not None
        )

    def branch_sha(self, branch: str) -> str | None:
        """The head commit SHA of *branch*, or None when *branch* does not exist."""
        data = self._client.request(
            f"{self._base}/branches/{quote(branch, safe='')}", none_on=(404,)
        )
        if not isinstance(data, Mapping):
            return None
        commit = data.get("commit")
        sha = str(commit.get("id") or "") if isinstance(commit, Mapping) else ""
        return sha or None

    def protection(self, branch: str) -> Protection | None:
        """The protection on *branch*, or None when none is configured."""
        data = self._client.request(
            f"{self._base}/branch_protections/{quote(branch, safe='')}",
            none_on=(404,),
        )
        if data is None:
            return None
        return Protection(
            required_approvals=int(data.get("required_approvals") or 0),
            # Gitea has no codeowner-approval toggle; configure writes
            # the codeowner ask as block-on-official-review-requests
            # (the substitution RepoConfig.require_codeowner_review
            # documents), so the read answers through the same field.
            require_codeowner_review=bool(
                data.get("block_on_official_review_requests")
            ),
            dismiss_stale_reviews=bool(data.get("dismiss_stale_approvals")),
            block_on_outdated=bool(data.get("block_on_outdated_branch")),
            block_on_rejected=bool(data.get("block_on_rejected_reviews")),
            required_contexts=tuple(
                str(c) for c in (data.get("status_check_contexts") or [])
            ),
        )

    def environments(self) -> tuple[EnvironmentInfo, ...]:
        """Gitea Actions has no deployment environments."""
        return ()

    def delete_environment(self, name: str) -> None:
        """Gitea Actions has no deployment environments."""
        del name

    def default_workflow_permissions(self) -> str:
        """Gitea does not expose a GitHub-style default workflow permission setting."""
        return ""

    def secret_names(self, *, environment: str = "") -> tuple[SecretInfo, ...]:
        """Repository Actions secret names; empty for any named environment."""
        if environment:
            return ()
        rows = (
            self._client.request(f"{self._base}/actions/secrets", none_on=(404,)) or []
        )
        return tuple(
            SecretInfo(name=str(row["name"]), environment="", protected=False)
            for row in rows
            if isinstance(row, dict) and row.get("name")
        )

    def delete_secret(self, name: str, *, environment: str = "") -> None:
        """Delete repository Actions secret *name*; refuses named environments."""
        if environment:
            raise Unsupported(
                "Gitea Actions has repository and organisation secrets only,"
                " with no branch-scoped environments"
                " (capability: scoped_secrets)"
            )
        self._client.request(
            f"{self._base}/actions/secrets/{quote(name, safe='')}",
            method="DELETE",
            none_on=(404,),
        )

    def web_url(self) -> str:
        """The repository's home page; string building, nothing on the wire."""
        return f"{self._forge._web_root}/{self._owner}/{self._name}"

    def pr_url(self, number: int) -> str:
        """The address of pull request *number*."""
        return f"{self.web_url()}/pulls/{number}"

    def issue_url(self, number: int) -> str:
        """The address of issue *number*."""
        return f"{self.web_url()}/issues/{number}"

    def commit_url(self, sha: str) -> str:
        """The address of commit *sha*."""
        return f"{self.web_url()}/commit/{sha}"

    def compare_url(self, base: str, head: str) -> str:
        """The address comparing *base* to *head*."""
        return f"{self.web_url()}/compare/{base}...{head}"

    def tag_url(self, tag: str) -> str:
        """The address of *tag*'s release view."""
        return f"{self.web_url()}/releases/tag/{tag}"

    def delete_branch(self, branch: str) -> None:
        """Delete *branch*; one already gone is success."""
        self._client.request(
            f"{self._base}/branches/{quote(branch, safe='')}",
            method="DELETE",
            none_on=(404,),
        )


def _label_ids(client: JsonClient, base: str) -> dict[str, int]:
    """The repository's labels, name to id, complete or raising."""
    labels = client.paginate(
        lambda page: client.request(f"{base}/labels?page={page}&limit=50") or [],
        subject=f"{base}/labels",
    )
    return {str(label["name"]): int(label["id"]) for label in labels}


def _is_fork_pr(head: Mapping[str, Any], base: Mapping[str, Any]) -> bool:
    """Whether Gitea *head* and *base* pull request descriptors cross repositories."""
    head_repo_id = head.get("repo_id")
    base_repo_id = base.get("repo_id")
    if head_repo_id is not None and base_repo_id is not None:
        return bool(head_repo_id != base_repo_id)
    head_repo = head.get("repo")
    base_repo = base.get("repo")
    if isinstance(head_repo, Mapping) and isinstance(base_repo, Mapping):
        head_id = head_repo.get("id")
        base_id = base_repo.get("id")
        if head_id is not None and base_id is not None:
            return bool(head_id != base_id)
        head_full = str(head_repo.get("full_name") or "").lower()
        base_full = str(base_repo.get("full_name") or "").lower()
        if head_full and base_full:
            return head_full != base_full
    elif head_repo is None and "repo" in head and isinstance(base_repo, Mapping):
        return True
    head_label = str(head.get("label") or "")
    base_label = str(base.get("label") or "")
    if ":" in head_label:
        if ":" not in base_label:
            return True
        return (
            head_label.partition(":")[0].lower() != base_label.partition(":")[0].lower()
        )
    return False


def _as_pull_request(data: Mapping[str, Any]) -> PullRequest:
    """Gitea's pull request JSON, normalised."""
    state: ItemState = "open" if data.get("state") == "open" else "closed"
    head = data.get("head") or {}
    base = data.get("base") or {}
    return PullRequest(
        number=int(data["number"]),
        title=str(data.get("title", "")),
        body=str(data.get("body") or ""),
        state=state,
        merged=bool(data.get("merged", False)),
        head_branch=str(head.get("ref") or ""),
        head_sha=str(head.get("sha") or ""),
        base_branch=str(base.get("ref") or ""),
        url=str(data.get("html_url", "")),
        author=str((data.get("user") or {}).get("login") or ""),
        # Gitea spells it after the merge, never before.
        merged_sha=str(
            data.get("merge_commit_sha") or data.get("merged_commit_id") or ""
        ),
        labels=tuple(
            str(label.get("name", "")) for label in (data.get("labels") or [])
        ),
        created_at=_when(data.get("created_at")),
        is_fork=_is_fork_pr(head, base),
    )


class _GiteaPullRequests:
    """The pull request operations of one Gitea repository."""

    def __init__(self, client: JsonClient, base: str) -> None:
        self._client = client
        self._base = base

    def open(
        self,
        head: str,
        base: str,
        title: str,
        body: str = "",
        *,
        head_repo: str = "",
    ) -> PullRequest:
        """Open a pull request (``POST /pulls``)."""
        qualified = f"{head_repo}:{head}" if head_repo else head
        data = self._client.request(
            f"{self._base}/pulls",
            method="POST",
            data={"title": title, "body": body, "head": qualified, "base": base},
        )
        return _as_pull_request(data)

    def _scan(self, state: StateFilter) -> Iterator[dict[str, Any]]:
        """The pull requests in *state*, fetched as they are read.

        The listing is scanned client-side because Gitea's server-side
        ``head=`` filter has been observed returning every open pull
        request when the branch name carries a ``/``; matching here
        makes the answer correct whether or not the server honours the
        filter. A caller stops at its first match, so the pages after
        it are never fetched.
        """
        return self._client.pages(
            lambda page: (
                self._client.request(
                    f"{self._base}/pulls?state={state}&page={page}&limit=50"
                )
                or []
            ),
            subject=f"{self._base}/pulls",
        )

    def find_by_head(
        self,
        branch: str,
        *,
        state: StateFilter = "open",
        head_repo: str = "",
    ) -> PullRequest | None:
        """The pull request whose head branch is *branch*, or None.

        Once a merged pull request's branch is deleted, Gitea reports
        its head ``ref`` as the pull's own ref (``refs/pull/N/head``)
        and keeps the branch name in the head's ``label``, so a merged
        pull request is still found by the branch it came from. When
        *head_repo* is given, matches only pull requests from that fork
        owner.
        """
        qualified = f"{head_repo}:{branch}".lower() if head_repo else ""
        for raw in self._scan(state):
            head = raw.get("head") or {}
            ref = str(head.get("ref") or "")
            label = str(head.get("label") or "")
            if head_repo:
                repo_owner = str(
                    ((head.get("repo") or {}).get("owner") or {}).get("login") or ""
                )
                if label.lower() == qualified or (
                    ref == branch and repo_owner.lower() == head_repo.lower()
                ):
                    return _as_pull_request(raw)
                continue
            if branch in (ref, label):
                return _as_pull_request(raw)
        return None

    def find_by_head_sha(self, sha: str) -> PullRequest | None:
        """The pull request whose head commit is *sha*, or None."""
        for raw in self._scan("all"):
            if (raw.get("head") or {}).get("sha") == sha:
                return _as_pull_request(raw)
        return None

    def get(self, number: int) -> PullRequest | None:
        """The pull request *number*, or None."""
        data = self._client.request(f"{self._base}/pulls/{number}", none_on=(404,))
        return None if data is None else _as_pull_request(data)

    def list(self, *, state: StateFilter = "open") -> tuple[PullRequest, ...]:
        """The pull requests in *state*, newest first; ``closed`` holds the merged."""
        found = [_as_pull_request(raw) for raw in self._scan(state)]
        found.sort(key=lambda pr: pr.number, reverse=True)
        return tuple(found)

    def update_title(self, number: int, title: str) -> None:
        """Retitle pull request *number*."""
        self._client.request(
            f"{self._base}/pulls/{number}", method="PATCH", data={"title": title}
        )

    def update_body(self, number: int, body: str) -> None:
        """Replace the description of pull request *number*."""
        self._client.request(
            f"{self._base}/pulls/{number}", method="PATCH", data={"body": body}
        )

    def close(self, number: int) -> None:
        """Close pull request *number* without merging."""
        self._client.request(
            f"{self._base}/pulls/{number}", method="PATCH", data={"state": "closed"}
        )

    def reopen(self, number: int) -> None:
        """Reopen the closed, unmerged pull request *number*."""
        self._client.request(
            f"{self._base}/pulls/{number}", method="PATCH", data={"state": "open"}
        )

    def merge_now(
        self,
        number: int,
        *,
        title: str,
        message: str = "",
        expected_head: str = "",
    ) -> None:
        """Squash-merge now; merging an already merged pull request is success.

        Gitea refuses a second merge with 405 once the first has committed,
        and answers 500 (``PullRequest[n] already merged``) when two
        concurrent merge calls race; either refusal is absorbed only after
        verifying the pull request really merged, while every other 405, 409,
        or 500 passes through verbatim.
        """
        payload: dict[str, object] = {
            "Do": "squash",
            "merge_title_field": title,
            "merge_message_field": message,
        }
        if expected_head:
            payload["head_commit_id"] = expected_head
        try:
            self._client.request(
                f"{self._base}/pulls/{number}/merge",
                method="POST",
                data=payload,
            )
        except ForgeError as exc:
            if exc.status in (405, 500):
                already = self.get(number)
                if already is not None and already.merged:
                    return
            raise

    def arm(self, number: int, *, title: str, message: str = "") -> None:
        """Schedule a squash merge for when the checks succeed."""
        self._client.request(
            f"{self._base}/pulls/{number}/merge",
            method="POST",
            data={
                "Do": "squash",
                "merge_when_checks_succeed": True,
                "merge_title_field": title,
                "merge_message_field": message,
            },
        )

    def disarm(self, number: int) -> bool:
        """Cancel a scheduled merge; 404 means nothing was scheduled."""
        result = self._client.request(
            f"{self._base}/pulls/{number}/merge", method="DELETE", none_on=(404,)
        )
        return result is not None

    def merge_hold(self, number: int) -> str:
        """Empty: Gitea publishes no mergeability state, the refusal's prose does."""
        if self.get(number) is None:
            raise ForgeError(f"no pull request {number} at {self._base}", status=404)
        return ""

    def is_armed(self, number: int) -> bool:
        """Whether a merge is scheduled, read from the issue timeline.

        Gitea's pull request JSON carries no auto-merge field and the
        only endpoint touching the schedule cancels it, so the one
        read-only source is the timeline: arming records a
        ``pull_scheduled_merge`` event, cancelling records
        ``pull_cancel_scheduled_merge``, and a ``close`` or
        ``merge_pull`` event clears the armed state, because Gitea
        drops the schedule when the pull request leaves the open state
        whether or not it emits a cancel event.
        """
        events = self._client.paginate(
            lambda page: (
                self._client.request(
                    f"{self._base}/issues/{number}/timeline?page={page}&limit=50"
                )
                or []
            ),
            subject=f"{self._base}/issues/{number}/timeline",
        )
        armed = False
        for event in events:
            kind = event.get("type")
            if kind == "pull_scheduled_merge":
                armed = True
            elif kind in ("pull_cancel_scheduled_merge", "close", "merge_pull"):
                armed = False
        return armed

    def reviews(self, number: int) -> tuple[Review, ...]:
        """The submitted reviews on pull request *number*."""
        rows = self._client.request(f"{self._base}/pulls/{number}/reviews")
        out: list[Review] = []
        for row in rows or []:
            author = str((row.get("user") or {}).get("login") or "")
            state = str(row.get("state") or "")
            verdicts: dict[str, ReviewState] = {
                "APPROVED": "approved",
                "REQUEST_CHANGES": "changes_requested",
                "COMMENT": "commented",
            }
            verdict = verdicts.get(state)
            # PENDING is an unsubmitted draft and carries no verdict.
            if author and verdict is not None:
                out.append(Review(author=author, state=verdict))
        return tuple(out)

    def schedule_events(self, number: int) -> tuple[ScheduleEvent, ...]:
        """The merge-scheduling history, from the issue timeline."""
        events = self._client.paginate(
            lambda page: (
                self._client.request(
                    f"{self._base}/issues/{number}/timeline?page={page}&limit=50"
                )
                or []
            ),
            subject=f"{self._base}/issues/{number}/timeline",
        )
        kinds: dict[str, ScheduleEventKind] = {
            "pull_scheduled_merge": "scheduled",
            "pull_cancel_scheduled_merge": "unscheduled",
            "merge_pull": "merged",
            "close": "closed",
            "reopen": "reopened",
            "pull_push": "pushed",
        }
        out: list[ScheduleEvent] = []
        for event in events:
            kind = kinds.get(str(event.get("type") or ""))
            if kind is None:
                continue
            out.append(
                ScheduleEvent(
                    kind=kind,
                    actor=str((event.get("user") or {}).get("login") or ""),
                    created=str(event.get("created_at") or ""),
                )
            )
        return tuple(out)

    def comment(self, number: int, body: str) -> None:
        """Post *body* on pull request *number* (the issue comments API)."""
        self._client.request(
            f"{self._base}/issues/{number}/comments",
            method="POST",
            data={"body": body},
        )

    def add_labels(self, number: int, names: tuple[str, ...]) -> None:
        """Put *names* on pull request *number* (the issue labels API).

        Gitea keys the write by label id, so the names resolve through
        the repository's labels first, and a stranger is refused by
        name before the write; nothing is created.
        """
        ids = _label_ids(self._client, self._base)
        refuse_unknown_labels(names, ids, self._base)
        self._client.request(
            f"{self._base}/issues/{number}/labels",
            method="POST",
            data={"labels": [ids[name] for name in names]},
        )

    def remove_label(self, number: int, name: str) -> None:
        """Remove *name* from pull request *number* (by resolved label id).

        Idempotent: a label absent from the repository or not present on
        the pull request is a no-op.
        """
        ids = _label_ids(self._client, self._base)
        label_id = ids.get(name)
        if label_id is None:
            return
        self._client.request(
            f"{self._base}/issues/{number}/labels/{label_id}",
            method="DELETE",
            none_on=(404,),
        )

    def label_applied_at(self, number: int, label: str) -> str:
        """When *label* was most recently applied to PR *number*, or ``""``."""
        try:
            events = self._client.paginate(
                lambda page: (
                    self._client.request(
                        f"{self._base}/issues/{number}/timeline?page={page}&limit=50",
                        none_on=(404,),
                    )
                    or []
                ),
                subject=f"{self._base}/issues/{number}/timeline",
            )
        except ForgeError:
            return ""
        stamps: list[str] = []
        for event in events:
            if not isinstance(event, dict) or event.get("type") != "label":
                continue
            # Gitea marks label removals on the timeline with an empty body.
            if "body" in event and not event.get("body"):
                continue
            event_label = event.get("label")
            if not isinstance(event_label, dict) or event_label.get("name") != label:
                continue
            created = _when(event.get("created_at"))
            if created:
                stamps.append(created)
        return latest_timestamp(stamps)

    def update_branch(self, number: int) -> None:
        """Merge base into pull request *number*'s head server-side.

        Gitea serves ``POST /repos/{owner}/{repo}/pulls/{index}/update``
        and answers 409 (or 422 naming a conflict) when the branches
        conflict; both normalise to status 409 carrying the server's words.
        When the head branch is already up to date with base (such as under
        a concurrent queue tick), Gitea answers HTTP 500 with
        ``"HeadBranch of PR <n> is up to date"``; absorb that refusal as an
        idempotent no-op.
        """
        try:
            self._client.request(
                f"{self._base}/pulls/{number}/update",
                method="POST",
            )
        except ForgeError as exc:
            lowered = exc.detail.lower()
            if exc.status == 422 and "conflict" in lowered:
                raise ForgeError(
                    str(exc),
                    status=409,
                    method=exc.method,
                    endpoint=exc.endpoint,
                    detail=exc.detail,
                ) from exc
            if exc.status == 500 and "is up to date" in lowered:
                return
            raise

    def is_behind(self, number: int) -> bool:
        """Whether pull request *number*'s head is behind its base branch.

        Compares ``head_sha...base_branch`` on Gitea: ``total_commits``
        (or the commit list length) counts commits on the base branch
        absent from the head. Closed, missing, or uncomparable refs
        answer False.
        """
        pr = self.get(number)
        if pr is None or pr.state != "open" or not pr.base_branch or not pr.head_sha:
            return False
        data = self._client.request(
            f"{self._base}/compare/{quote(pr.head_sha, safe='')}"
            f"...{quote(pr.base_branch, safe='')}",
            none_on=(404, 422),
        )
        if not isinstance(data, dict):
            return False
        return int(data.get("total_commits") or len(data.get("commits") or ())) > 0

    def head_ref(self, number: int) -> str:
        """Gitea's fetch ref for pull request *number*."""
        return f"refs/pull/{number}/head"


class _GiteaChecks:
    """The CI operations of one Gitea repository."""

    def __init__(self, forge: GiteaForge, client: JsonClient, base: str) -> None:
        self._forge = forge
        self._client = client
        self._base = base

    def status(self, sha: str) -> CombinedStatus:
        """The combined commit status, ``none`` kept distinct from pending."""
        data = (
            self._client.request(
                f"{self._base}/commits/{quote(sha, safe='')}/status", none_on=(404,)
            )
            or {}
        )
        statuses = data.get("statuses") or []
        return CombinedStatus(
            state=_check_state(str(data.get("state", "")), len(statuses)),
            contexts=len(statuses),
        )

    def runs(
        self,
        *,
        head_sha: str = "",
        event: str = "",
        workflow: str = "",
        limit: int = 0,
    ) -> tuple[Run, ...]:
        """The repository's Actions runs, newest first.

        A *workflow* is asked of its own listing, and a *limit* stops the
        walk once the newest runs are read.
        """
        query = "".join(
            f"&{key}={quote(value)}"
            for key, value in (("head_sha", head_sha), ("event", event))
            if value
        )
        listing = (
            f"{self._base}/actions/workflows/{quote(workflow)}/runs"
            if workflow
            else f"{self._base}/actions/runs"
        )
        raw = islice(
            self._client.pages(
                lambda page: (
                    (
                        self._client.request(
                            f"{listing}?page={page}&limit=50{query}",
                            none_on=(404,) if workflow else (),
                        )
                        or {}
                    ).get("workflow_runs")
                    or []
                ),
                subject=listing,
            ),
            limit or None,
        )
        runs = []
        for entry in raw:
            status, conclusion = _run_state(
                str(entry.get("status", "")), str(entry.get("conclusion", ""))
            )
            runs.append(
                Run(
                    id=int(entry["id"]),
                    workflow=str(entry.get("path", "")).split("@", 1)[0],
                    head_sha=str(entry.get("head_sha", "")),
                    event=str(entry.get("event", "")),
                    status=status,
                    conclusion=conclusion,
                    url=str(entry.get("html_url", "")),
                    created_at=_when(entry.get("created_at")),
                    started_at=_when(entry.get("started_at")),
                    completed_at=_when(entry.get("completed_at")),
                    ref=str(entry.get("head_branch") or ""),
                    attempt=max(1, int(entry.get("run_attempt") or 1)),
                )
            )
        runs.sort(key=lambda run: run.id, reverse=True)
        return tuple(runs)

    def jobs(self, run: int) -> tuple[Job, ...]:
        """Every job of one run."""
        raw = self._client.paginate(
            lambda page: (
                self._client.request(
                    f"{self._base}/actions/runs/{run}/jobs?page={page}&limit=50"
                ).get("jobs")
                or []
            ),
            subject=f"{self._base}/actions/runs/{run}/jobs",
        )
        jobs = []
        for entry in raw:
            status, conclusion = _run_state(
                str(entry.get("status", "")), str(entry.get("conclusion", ""))
            )
            jobs.append(
                Job(
                    id=int(entry["id"]),
                    name=str(entry.get("name", "")),
                    status=status,
                    conclusion=conclusion,
                    started_at=_when(entry.get("started_at")),
                    completed_at=_when(entry.get("completed_at")),
                    steps=_steps(entry.get("steps") or []),
                )
            )
        return tuple(jobs)

    def job_log(self, job: int) -> str:
        """The raw log text of one job."""
        text = self._client.text(f"{self._base}/actions/jobs/{job}/logs")
        return text or ""

    def job_annotations(self, job: int) -> tuple[Annotation, ...]:
        """Gitea Actions has no check-run annotations API."""
        raise Unsupported(
            "gitea exposes no job annotations API (capability: job_annotations)"
        )

    def rerun(self, run: int, *, failed_only: bool = True) -> None:
        """Re-run failed jobs, or the whole run; 409 while live passes through."""
        endpoint = "rerun-failed-jobs" if failed_only else "rerun"
        self._client.request(
            f"{self._base}/actions/runs/{run}/{endpoint}", method="POST"
        )

    def cancel_run(self, run: int, *, force: bool = False) -> None:
        """Cancel the run; both endpoints need the 28.0 floor."""
        self._forge._require_cancel_floor()
        endpoint = "force-cancel" if force else "cancel"
        self._client.request(
            f"{self._base}/actions/runs/{run}/{endpoint}", method="POST"
        )

    def dispatch(
        self, workflow: str, *, ref: str, inputs: Mapping[str, str] | None = None
    ) -> int | None:
        """Trigger the workflow file's ``workflow_dispatch`` on *ref*; the run's id.

        Asked for ``return_run_details`` (a query parameter here), Gitea
        answers 200 naming the run it started in ``workflow_run_id``. A
        server without that answer replies 204 with no body, and None
        comes back.
        """
        answer = self._client.request(
            f"{self._base}/actions/workflows/{quote(workflow)}/dispatches"
            "?return_run_details=true",
            method="POST",
            data={"ref": ref, "inputs": dict(inputs or {})},
        )
        run = (answer or {}).get("workflow_run_id")
        return None if run is None else int(run)


class _GiteaReleases:
    """The release operations of one Gitea repository."""

    def __init__(self, client: JsonClient, base: str) -> None:
        self._client = client
        self._base = base

    def create(
        self, tag: str, *, name: str, body: str = "", prerelease: bool = False
    ) -> Release:
        """Create the release for *tag*; an existing release is refused."""
        data = self._client.request(
            f"{self._base}/releases",
            method="POST",
            data={
                "tag_name": tag,
                "name": name,
                "body": body,
                "prerelease": prerelease,
            },
        )
        return _as_release(data)

    def get(self, tag: str) -> Release | None:
        """The release for *tag*, or None; the tag is URL-encoded whole."""
        data = self._client.request(
            f"{self._base}/releases/tags/{quote(tag, safe='')}", none_on=(404,)
        )
        return None if data is None else _as_release(data)

    def list(self) -> tuple[Release, ...]:
        """Every release on this repository, paginated."""
        rows = self._client.paginate(
            lambda page: (
                self._client.request(f"{self._base}/releases?limit=50&page={page}")
                or []
            ),
            subject=f"{self._base}/releases",
            size=50,
        )
        return tuple(_as_release(row) for row in rows)

    def delete(self, tag: str) -> bool:
        """Delete *tag*'s release by id, leaving the git tag intact."""
        release = self.get(tag)
        if release is None:
            return False
        result = self._client.request(
            f"{self._base}/releases/{release.id}",
            method="DELETE",
            none_on=(404,),
        )
        return result is not None

    def upload_asset(
        self,
        tag: str,
        name: str,
        data: bytes,
        *,
        content_type: str = "application/octet-stream",
    ) -> Asset:
        """Attach *data* to *tag*'s release; a name already there is refused.

        Gitea takes the file as the ``attachment`` part of a form, on
        the release addressed by its number; the content type is the
        form's, so *content_type* is accepted for the protocol and not
        sent.
        """
        del content_type
        release = self._released(tag)
        if any(asset.name == name for asset in self.assets(tag)):
            raise ForgeError(
                f"release {tag} already has an asset named {name}: probe with"
                " release.assets before uploading",
                status=409,
            )
        answer = self._client.multipart(
            f"{self._base}/releases/{release.id}/assets?name={quote(name, safe='')}",
            "attachment",
            name,
            data,
        )
        return _as_asset(answer)

    def assets(self, tag: str) -> tuple[Asset, ...]:
        """The files attached to *tag*'s release."""
        release = self._released(tag)
        rows = self._client.request(f"{self._base}/releases/{release.id}/assets")
        return tuple(_as_asset(row) for row in rows or [])

    def download_asset(self, tag: str, name: str) -> bytes:
        """The bytes of the attachment *name* on *tag*'s release.

        Gitea serves an attachment from the repository's own host, so
        the lane's credential rides the whole read.
        """
        for asset in self.assets(tag):
            if asset.name == name:
                return self._client.download(asset.url)
        raise ForgeError(f"release {tag} has no asset named {name}", status=404)

    def _released(self, tag: str) -> Release:
        release = self.get(tag)
        if release is None:
            raise ForgeError(f"tag {tag} has no release", status=404)
        return release


def _as_release(data: Mapping[str, Any]) -> Release:
    """Gitea's release JSON, normalised."""
    return Release(
        tag=str(data.get("tag_name", "")),
        name=str(data.get("name", "")),
        body=str(data.get("body") or ""),
        prerelease=bool(data.get("prerelease", False)),
        url=str(data.get("html_url", "")),
        id=int(data.get("id") or 0),
    )


def _as_asset(data: Mapping[str, Any]) -> Asset:
    """Gitea's release attachment JSON, normalised."""
    return Asset(
        name=str(data.get("name", "")),
        url=str(data.get("browser_download_url", "")),
        size=int(data.get("size") or 0),
    )


#: Resolved at module scope: inside the issues classes the method
#: named `list` shadows the builtin in annotation scope.
_Rows = list[dict[str, Any]]


def _as_issue(data: Mapping[str, Any]) -> Issue:
    """Gitea's issue JSON, normalised."""
    state: ItemState = "open" if data.get("state") == "open" else "closed"
    return Issue(
        number=int(data["number"]),
        title=str(data.get("title", "")),
        body=str(data.get("body") or ""),
        state=state,
        labels=tuple(
            str(label.get("name", "")) for label in (data.get("labels") or [])
        ),
        assignees=tuple(
            str(person.get("login", "")) for person in (data.get("assignees") or [])
        ),
        url=str(data.get("html_url", "")),
    )


def _as_comment(row: Mapping[str, Any]) -> Comment:
    """One comment row, normalised."""
    return Comment(
        author=str((row.get("user") or {}).get("login") or ""),
        created_at=str(row.get("created_at") or ""),
        body=str(row.get("body") or ""),
    )


class _GiteaIssues:
    """The issue operations of one Gitea repository.

    Gitea's issue endpoints serve pull requests too; every listing here
    passes ``type=issues`` and livery.forge.Issues.get answers None for
    a number that names a pull request, so the two spaces never mix.
    """

    def __init__(self, forge: GiteaForge, client: JsonClient, base: str) -> None:
        self._forge = forge
        self._client = client
        self._base = base

    def _listing(self, query: str, *, state: StateFilter) -> _Rows:
        return self._client.paginate(
            lambda page: (
                self._client.request(
                    f"{self._base}/issues?state={state}&type=issues"
                    f"{query}&page={page}&limit=50"
                )
                or []
            ),
            subject=f"{self._base}/issues",
        )

    def create(
        self,
        title: str,
        *,
        body: str = "",
        labels: tuple[str, ...] = (),
        assignee: str = "",
    ) -> Issue:
        """Open an issue; label names resolve to ids at this boundary."""
        ids = _label_ids(self._client, self._base)
        refuse_unknown_labels(labels, ids, self._base)
        data = self._client.request(
            f"{self._base}/issues",
            method="POST",
            data={
                "title": title,
                "body": body,
                "labels": [ids[label] for label in labels],
                "assignees": [assignee] if assignee else [],
            },
        )
        return _as_issue(data)

    def get(self, number: int) -> Issue | None:
        """The issue *number*, or None; a pull request's number answers None."""
        data = self._client.request(f"{self._base}/issues/{number}", none_on=(404,))
        if data is None or data.get("pull_request"):
            return None
        return _as_issue(data)

    def update(self, number: int, *, title: str = "", body: str = "") -> None:
        """Rewrite the provided fields of issue *number*."""
        data: dict[str, Any] = {}
        if title:
            data["title"] = title
        if body:
            data["body"] = body
        if not data:
            return
        self._client.request(f"{self._base}/issues/{number}", method="PATCH", data=data)

    def list(self, *, state: StateFilter = "open") -> tuple[Issue, ...]:
        """The repository's issues in *state*, oldest first."""
        issues = [_as_issue(raw) for raw in self._listing("", state=state)]
        issues.sort(key=lambda issue: issue.number)
        return tuple(issues)

    def search(
        self,
        text: str,
        *,
        state: StateFilter = "open",
        labels: tuple[str, ...] = (),
    ) -> tuple[Issue, ...]:
        """The issues whose title or body contains *text*.

        The label filter is server-side; the text match is client-side
        over the complete listing, because the protocol promises a
        body match and Gitea's ``q`` filter does not.
        """
        query = f"&labels={quote(','.join(labels))}" if labels else ""
        issues = [
            _as_issue(raw)
            for raw in self._listing(query, state=state)
            if text in str(raw.get("title", "")) or text in str(raw.get("body") or "")
        ]
        issues.sort(key=lambda issue: issue.number)
        return tuple(issues)

    def assign(self, number: int, assignee: str) -> None:
        """Add *assignee* to the issue's assignees.

        Gitea's PATCH replaces the whole list, so the add is a
        read-modify-write over the current assignees: two adds racing
        can lose one, and the caller's assignee policy is what keeps
        concurrent assignment rare.
        """
        issue = self.get(number)
        if issue is None:
            raise ForgeError(f"no issue {number} at {self._base}", status=404)
        assignees = list(issue.assignees)
        if assignee not in assignees:
            assignees.append(assignee)
        self._client.request(
            f"{self._base}/issues/{number}",
            method="PATCH",
            data={"assignees": assignees},
        )

    def unassign(self, number: int) -> None:
        """Remove the authenticated user from the issue's assignees."""
        issue = self.get(number)
        if issue is None:
            raise ForgeError(f"no issue {number} at {self._base}", status=404)
        me = self._forge.whoami()
        if me not in issue.assignees:
            return
        self._client.request(
            f"{self._base}/issues/{number}",
            method="PATCH",
            data={"assignees": [name for name in issue.assignees if name != me]},
        )

    def assigned_to_me(self) -> tuple[Issue, ...]:
        """The open issues assigned to the token's user."""
        me = self._forge.whoami()
        return tuple(
            _as_issue(raw)
            for raw in self._listing(f"&assignee={quote(me)}", state="open")
        )

    def comment(self, number: int, body: str) -> None:
        """Post *body* on issue *number*."""
        self._client.request(
            f"{self._base}/issues/{number}/comments",
            method="POST",
            data={"body": body},
        )

    def comments(self, number: int) -> tuple[Comment, ...]:
        """The issue's comments, oldest first, through Gitea's issue comments API."""
        if self.get(number) is None:
            raise ForgeError(f"no issue {number} at {self._base}", status=404)
        rows = self._client.paginate(
            lambda page: (
                self._client.request(
                    f"{self._base}/issues/{number}/comments?page={page}&limit=50"
                )
                or []
            ),
            subject=f"{self._base}/issues/{number}/comments",
        )
        return tuple(_as_comment(row) for row in rows)

    def close(self, number: int) -> None:
        """Close issue *number*; a closed issue stays closed."""
        if self.get(number) is None:
            raise ForgeError(f"no issue {number} at {self._base}", status=404)
        self._client.request(
            f"{self._base}/issues/{number}",
            method="PATCH",
            data={"state": "closed"},
        )

    def reopen(self, number: int) -> None:
        """Reopen issue *number*; an open issue stays open."""
        if self.get(number) is None:
            raise ForgeError(f"no issue {number} at {self._base}", status=404)
        self._client.request(
            f"{self._base}/issues/{number}",
            method="PATCH",
            data={"state": "open"},
        )


class _GiteaVariables:
    """The plaintext Actions variable operations of one Gitea repository."""

    def __init__(self, client: JsonClient, base: str) -> None:
        self._client = client
        self._base = base

    def get(self, name: str) -> str | None:
        """Read repository Actions variable *name*, or None when absent (404)."""
        data = self._client.request(
            f"{self._base}/actions/variables/{quote(name)}", none_on=(404,)
        )
        if data is None:
            return None
        # Gitea serves ActionVariable under ``data`` (falling back to ``value``).
        raw = data.get("data")
        if raw is None:
            raw = data.get("value", "")
        return str(raw)

    def set(self, name: str, value: str) -> None:
        """Create or update repository Actions variable *name*."""
        encoded = quote(name)
        exists = self._client.request(
            f"{self._base}/actions/variables/{encoded}", none_on=(404,)
        )
        method = "PUT" if exists is not None else "POST"
        self._client.request(
            f"{self._base}/actions/variables/{encoded}",
            method=method,
            data={"value": value},
        )

    def delete(self, name: str) -> None:
        """Delete repository Actions variable *name*; 404 is a no-op."""
        self._client.request(
            f"{self._base}/actions/variables/{quote(name)}",
            method="DELETE",
            none_on=(404,),
        )
