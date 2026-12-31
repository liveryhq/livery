"""The GitLab backend: livery.forge.Forge over REST v4.

The odd one out, and the reason several protocol rules exist: merge
requests and issues are addressed by their per-project iid (which is
the number a person sees, so the protocol's number is the iid and the
global id never crosses the boundary), pipelines are the canonical CI
answer rather than commit statuses, and the owner may be a group or
subgroup path. Server floor: GitLab 18.2 Free/CE (typed pipeline and
schedule ``inputs`` plus ``/bridges`` child-pipeline traversal). The
full endpoint mapping is the package's ``docs/gitlab.md``.

Construction and the token rule: livery.forge.GitlabForge.connect
resolves the server once, an explicit ``url`` beating the configured
``GITLAB_URL``, and reads ``GITLAB_TOKEN``, then the token ``glab``
holds for the host, unless a token is passed.
The token belongs to the configured host and no other.

Capabilities: ``auto_merge`` (merge when pipeline succeeds),
``ci_secrets`` (masked variables), and ``schedule_events``
(reconstructed from system notes and state events) are supported;
``min_approvals`` is probed per instance, because GitLab
licence-gates approval rules. ``force_cancel`` and
``required_contexts`` are declined by name: pipelines have plain
cancel only, and no tier's protection names required check contexts.
"""

from __future__ import annotations

import os
import re
import subprocess
import time
from collections.abc import Iterator, Mapping
from types import TracebackType
from typing import Any, Self
from urllib.parse import quote, urlparse, urlsplit, urlunsplit

from livery.forge._errors import ForgeError, Unsupported, refuse_unknown_labels
from livery.forge._http import JsonClient, Opener, _origin, latest_timestamp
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
from livery.forge._types import (
    Annotation,
    Asset,
    Capability,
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
    Run,
    RunStatus,
    Schedule,
    ScheduleEvent,
    ScheduleEventKind,
    SecretInfo,
    StateFilter,
)


def gitlab_configured_host() -> str:
    """The host ``GITLAB_TOKEN`` belongs to, from ``GITLAB_URL``, lowercased."""
    url = os.environ.get("GITLAB_URL", "")
    return url.split("://", 1)[-1].strip("/").lower()


def gitlab_is_configured_host(host: str) -> bool:
    """Whether *host* is the server this environment holds a token for."""
    return bool(host) and host.lower() == gitlab_configured_host()


_TERMINAL = {"success", "failed", "canceled", "skipped"}

_CONCLUSIONS: dict[str, Conclusion] = {
    "success": "success",
    "failed": "failure",
    "canceled": "cancelled",
    "skipped": "skipped",
}


def _run_state(raw_status: str) -> tuple[RunStatus, Conclusion]:
    """GitLab's pipeline or job status word, normalised to the protocol's.

    Cancellation is asynchronous: a pipeline reads ``canceling``
    until its jobs acknowledge, and that is a live state, not a
    verdict.
    """
    if raw_status in _TERMINAL:
        return ("completed", _CONCLUSIONS[raw_status])
    if raw_status in ("running", "canceling"):
        return ("running", "")
    return ("queued", "")


_EVENTS = {
    "api": "workflow_dispatch",
    "trigger": "workflow_dispatch",
    "web": "workflow_dispatch",
    # A merge request pipeline is a pull request run: one vocabulary
    # for every reader, the runner's own context included.
    "merge_request_event": "pull_request",
}


def _maskable(value: str) -> bool:
    """Whether GitLab's masking rules accept *value* as a masked variable."""
    return len(value) >= 8 and re.fullmatch(r"[A-Za-z0-9+/=@:.~_-]+", value) is not None


def _resolve_token(web: str) -> str:
    """``GITLAB_TOKEN`` first, then the token ``glab`` holds for *web*'s host.

    Empty when neither answers.
    """
    token = os.environ.get("GITLAB_TOKEN", "")
    if token:
        return token
    host = urlparse(web).netloc
    if not host:
        return ""
    try:
        # cwd and env are stated deliberately: the call is
        # directory-independent and inherits the caller's world, and
        # a task runner that guards ambient subprocess state (footman
        # does) treats explicit arguments as the author's intent.
        result = subprocess.run(
            ["glab", "config", "get", "token", "--host", host],
            capture_output=True,
            text=True,
            check=False,
            cwd=os.getcwd(),
            env=dict(os.environ),
        )
    except OSError:
        return ""
    return result.stdout.strip() if result.returncode == 0 else ""


class GitlabForge:
    """One GitLab server, spoken to through livery.forge.Forge's verbs.

    Build with livery.forge.GitlabForge.connect; the constructor takes
    the resolved values and applies no environment fallbacks.

    Args:
        api_base: The API root, ``<server>/api/v4``.
        token: The token sent on every request; empty reads anonymously.
        opener: The network seam; the redirect-refusing default when
            omitted.
    """

    def __init__(
        self, api_base: str, *, token: str, opener: Opener | None = None
    ) -> None:
        """Bind the client to *api_base* with *token*.

        The timeout is generous: a single-node GitLab under load
        legitimately takes tens of seconds for its heaviest writes
        (project creation), and "slow" must stay distinguishable from
        "unreachable".
        """
        headers = {"PRIVATE-TOKEN": token} if token else {}
        self._client = JsonClient(api_base, headers=headers, opener=opener, timeout=120)
        self._token = token
        # GitLab serves the API under /api/v4 on the web host.
        self._web_root = api_base.rstrip("/").removesuffix("/api/v4")
        #: The licence probe's cached answer; None until first asked.
        self._min_approvals: bool | None = None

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
    ) -> GitlabForge:
        """The server, resolved once, never inferred from ambient state.

        An explicit *url* wins; ``GITLAB_URL`` is the configured
        default. *token* resolves as ``GITLAB_TOKEN`` first, then the
        token ``glab`` holds for the server's host (``glab config get
        token --host``); nothing found raises rather than silently
        reading anonymously. Pass ``token=""`` to read anonymously on
        purpose.
        """
        web = url or os.environ.get("GITLAB_URL", "")
        if not web:
            raise ForgeError(
                "no GitLab server to connect to: pass url= or set GITLAB_URL"
            )
        resolved = _resolve_token(web) if token is None else token
        if token is None and not resolved:
            raise ForgeError(
                "no GitLab credential: set GITLAB_TOKEN or sign in with"
                " `glab auth login`"
            )
        return cls(f"{web.rstrip('/')}/api/v4", token=resolved, opener=opener)

    def whoami(self) -> str:
        """The authenticated user's login name (``GET /user``)."""
        data = self._client.request("/user")
        return str(data.get("username", ""))

    def server_version(self) -> str:
        """The server's version string (``GET /version``)."""
        data = self._client.request("/version")
        return str(data.get("version", ""))

    def registry_url(self, kind: RegistryKind, owner: str) -> str:
        """Decline every kind, each naming its reason.

        GitLab's python and conan registries are addressed by project
        id, not by owner and name, and its container registry lives
        on a per-install host the API base does not reveal; the
        contract's declaration is the path on GitLab until a
        project-resolved surface earns its keep.
        """
        raise Unsupported(
            f"gitlab's {kind} registry is not derivable from the API base"
            " (project-id or per-install-host addressed); declare it in"
            " the contract"
        )

    def supports(self, capability: Capability) -> bool:
        """Honest per instance: approvals depend on the licence.

        ``auto_merge``, ``ci_secrets``, and ``schedule_events`` are
        every tier's. ``min_approvals`` is probed once per connection
        and cached: GitLab licence-gates approval rules, so the first
        ask reads a visible project's approval-rules endpoint, which
        an unlicensed server answers with 404. ``force_cancel`` and
        ``required_contexts`` are declined at every tier: no tier
        cancels a run harder than plain cancel, and no tier's
        protection names check contexts.
        """
        if capability in ("min_approvals", "dismiss_stale_reviews"):
            return self._probe_min_approvals()
        return capability in (
            "auto_merge",
            "ci_secrets",
            "scoped_secrets",
            "schedule_events",
            "pipeline_schedules",
            "admin_orgs",
            "admin_users",
            "runner_tokens",
            "repo_import",
            "package_delete",
        )

    @property
    def admin(self) -> Admin:
        """The administrative operations for this GitLab server."""
        return _GitlabAdmin(self, self._client)

    def _probe_min_approvals(self) -> bool:
        """Whether this instance's licence grants approval rules.

        The rules API is project-scoped, so the probe reads through
        the first project the token can see. A token that sees no
        project answers no: the capability cannot be exercised where
        it cannot even be probed.
        """
        answer = self._min_approvals
        if answer is None:
            projects = (
                self._client.request("/projects?membership=true&per_page=1") or []
            )
            if not projects:
                answer = False
            else:
                rules = self._client.request(
                    f"/projects/{int(projects[0]['id'])}/approval_rules?per_page=1",
                    none_on=(403, 404),
                )
                answer = rules is not None
            self._min_approvals = answer
        return answer

    def repository(self, owner: str, name: str) -> Repository:
        """The view onto one repository. Cheap, no network."""
        return _GitlabRepository(self, self._client, owner, name)

    def members(self, owner: str) -> tuple[str, ...]:
        """The group's member usernames; a user namespace is its login."""
        try:
            rows = self._client.paginate(
                lambda page: self._client.request(
                    f"/groups/{quote(owner, safe='')}/members?per_page=100&page={page}"
                ),
                subject=f"/groups/{owner}/members",
            )
        except ForgeError as error:
            if error.status == 404:
                return (owner,)
            raise
        return tuple(sorted(str(row.get("username", "")) for row in rows))

    def teams(self, owner: str) -> tuple[str, ...]:
        """GitLab's teams are its subgroups: their full paths.

        A personal namespace has no subgroups and answers empty.
        """
        try:
            rows = self._client.paginate(
                lambda page: self._client.request(
                    f"/groups/{quote(owner, safe='')}/subgroups?per_page=100"
                    f"&page={page}"
                ),
                subject=f"/groups/{owner}/subgroups",
            )
        except ForgeError as error:
            if error.status in (301, 404):
                return ()
            raise
        return tuple(sorted(str(row.get("full_path", "")) for row in rows))

    def codeowners(self, entries: tuple[CodeownersEntry, ...]) -> Codeowners:
        """GitLab's dialect: ``.gitlab/CODEOWNERS`` with sections.

        A section headed ``[name][n]`` carries the per-path approval
        count in the file itself, the one dialect that can; nothing
        is approximated. Every entry after a heading belongs to that
        section until the next one, so unnamed plain entries render
        first, each unnamed counted entry gets its own section after
        them, and named sections (such as ``governance``) render last
        as grouped additive sections: order in the input can never
        leak a count onto a neighbour. A leading ``# approvals: <n>``
        comment records the highest count so ``1 -> 0`` changes also
        force a CODEOWNERS diff. Enforcing the counts still needs a
        paid tier, which the ``min_approvals`` capability declines.
        """
        if not entries:
            return Codeowners(path=".gitlab/CODEOWNERS", content="", notes=())
        highest = max(entry.min_approvals for entry in entries)
        plain = [
            entry for entry in entries if not entry.section and entry.min_approvals <= 1
        ]
        counted = [
            entry for entry in entries if not entry.section and entry.min_approvals > 1
        ]
        named: dict[str, list[CodeownersEntry]] = {}
        for entry in entries:
            if entry.section:
                named.setdefault(entry.section, []).append(entry)
        lines = [f"# approvals: {highest}"]
        for entry in plain:
            owners = " ".join(f"@{name}" for name in entry.owners)
            lines.append(f"{entry.path} {owners}")
        for index, entry in enumerate(counted, 1):
            owners = " ".join(f"@{name}" for name in entry.owners)
            lines.append(f"[owners-{index}][{entry.min_approvals}]")
            lines.append(f"{entry.path} {owners}")
        for section, group in named.items():
            approvals = max(entry.min_approvals for entry in group)
            if approvals == 0:
                lines.append(f"^[{section}]")
            elif approvals == 1:
                lines.append(f"[{section}]")
            else:
                lines.append(f"[{section}][{approvals}]")
            for entry in group:
                owners = " ".join(f"@{name}" for name in entry.owners)
                lines.append(f"{entry.path} {owners}")
        return Codeowners(
            path=".gitlab/CODEOWNERS",
            content="\n".join(lines) + "\n",
            notes=(),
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
        """Create the project under a group path or the token's own user.

        ``initialize_with_readme`` gives it the default branch the
        protocol requires. A group or subgroup owner resolves to its
        namespace id first. GitLab protects a new project's default
        branch on creation (the instance or group default, maintainers
        push and no force push); that rule is removed, so the creator
        can push its history over the init commit, as on every other
        forge, and protection starts when the caller configures it.
        """
        body: dict[str, Any] = {
            "name": name,
            "path": name,
            "visibility": "private" if private else "public",
            "description": description,
            "initialize_with_readme": True,
        }
        me = self.whoami()
        if owner != me:
            body["namespace_id"] = self._namespace_id(owner)
        created = self._client.request("/projects", method="POST", data=body)
        branch = str((created or {}).get("default_branch") or "main")
        if self._default_branch_protected(owner, me):
            self._unprotect_new_default(owner, name, branch)
        return self.repository(owner, name)

    def _default_branch_protected(self, owner: str, me: str) -> bool:
        """Whether a new project under *owner* gets a default branch rule.

        A group carries its own default (``default_branch_protection``,
        0 for none); a personal namespace follows the instance setting,
        which only an administrator can read. What cannot be read
        reads as protected, so the create waits for a rule that may
        never come rather than push into one it did not remove.
        """
        if owner != me:
            group = self._client.request(
                f"/groups/{quote(owner, safe='')}", none_on=(404,)
            )
            if group is None:
                return True
            return int(group.get("default_branch_protection") or 0) != 0
        settings = self._client.request("/application/settings", none_on=(403,))
        if settings is None:
            return True
        return int(settings.get("default_branch_protection") or 0) != 0

    def _unprotect_new_default(self, owner: str, name: str, branch: str) -> None:
        """Remove the protection GitLab puts on a new project's default branch.

        The rule is written by a background job after the create
        returns: under a second on an idle local instance, several
        seconds under load. The removal waits for it to appear, up to
        a budget; a create that gave up early would hand the caller a
        branch that closes a moment later.
        """
        rules_path = f"/projects/{_path(owner, name)}/protected_branches"
        deadline = time.monotonic() + _NEW_PROTECTION_WAIT
        while True:
            rules = self._client.request(rules_path) or []
            if any(rule.get("name") == branch for rule in rules):
                self._client.request(
                    f"{rules_path}/{quote(branch, safe='')}",
                    method="DELETE",
                    none_on=(404,),
                )
                return
            if time.monotonic() >= deadline:
                return
            time.sleep(_NEW_PROTECTION_POLL)

    def _namespace_id(self, owner: str) -> int:
        """The namespace id for a group or subgroup path."""
        matches = self._client.request(f"/namespaces?search={quote(owner)}")
        for entry in matches or []:
            if entry.get("full_path") == owner:
                return int(entry["id"])
        raise ForgeError(f"no namespace with path {owner} on this GitLab")

    def get_repo(self, owner: str, name: str) -> RepoInfo | None:
        """The project's settings, or None when it does not exist.

        A deleting project is renamed to a corpse path and the old
        path answers as moved for a moment; a redirect here therefore
        means "no project at this path" and reads as None, never
        followed.
        """
        try:
            data = self._client.request(
                f"/projects/{_path(owner, name)}", none_on=(404,)
            )
        except ForgeError as exc:
            if exc.status is not None and 300 <= exc.status < 400:
                return None
            raise
        if data is None:
            return None
        if str(data.get("path_with_namespace")) != f"{owner}/{name}":
            # A redirect route answered for the old path: the project
            # that came back is a renamed corpse, not the one asked
            # for. The subject of the answer is verified, never
            # assumed.
            return None
        return RepoInfo(
            owner=owner,
            name=name,
            default_branch=str(data.get("default_branch") or ""),
            private=str(data.get("visibility")) == "private",
        )

    def delete_repo(self, owner: str, name: str) -> None:
        """Delete the project; one already gone is success.

        GitLab deletes asynchronously: the project is renamed to a
        corpse path, the old path answers 405 ("Non GET methods are
        not allowed for moved projects") until the rename lands, and
        the path can stay reserved for a short while after. The 405 on
        a moved project IS the already-deleting case, so it reads as
        success; a creator reusing a just-deleted path retries on the
        refusal.
        """
        try:
            self._client.request(
                f"/projects/{_path(owner, name)}", method="DELETE", none_on=(404,)
            )
        except ForgeError as exc:
            already_deleting = exc.status == 405 and "moved" in exc.detail
            already_marked = exc.status == 400 and "marked for deletion" in exc.detail
            if already_deleting or already_marked:
                return
            raise

    def fork_repo(self, owner: str, name: str, *, into: str = "") -> Repository:
        """Fork *owner*/*name* into the token's user or *into* namespace path.

        GitLab imports the fork asynchronously; waits briefly until
        import completes so callers can push branches immediately.
        """
        body: dict[str, Any] = {}
        if into:
            body["namespace_path"] = into
        data = self._client.request(
            f"/projects/{_path(owner, name)}/fork",
            method="POST",
            data=body,
        )
        ns = data.get("namespace") or {}
        fork_owner = str(ns.get("full_path") or into or self.whoami())
        fork_name = str(data.get("path") or name)
        deadline = time.monotonic() + 30.0
        status = str(data.get("import_status") or "")
        while status in ("scheduled", "started") and time.monotonic() < deadline:
            time.sleep(0.5)
            polled = self._client.request(
                f"/projects/{_path(fork_owner, fork_name)}", none_on=(404,)
            )
            if polled is None:
                break
            status = str(polled.get("import_status") or "")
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


_GITLAB_PROTOCOL_ALIASES: dict[str, str] = {
    "python": "pypi",
    "go": "golang",
}

#: Package types accepted by GitLab's project packages REST API.
_GITLAB_PACKAGE_TYPES: frozenset[str] = frozenset(
    {
        "composer",
        "conan",
        "debian",
        "generic",
        "golang",
        "helm",
        "maven",
        "ml_model",
        "npm",
        "nuget",
        "pypi",
        "rpm",
        "rubygems",
        "terraform_module",
    }
)


def _norm_pkg_name(name: str) -> str:
    return name.lower().replace("_", "-").replace(".", "-")


def _inject_oauth_token(source_url: str, auth_token: str) -> str:
    if not auth_token:
        return source_url
    parts = urlsplit(source_url)
    if not parts.netloc or "@" in parts.netloc:
        return source_url
    return urlunsplit(
        (
            parts.scheme,
            f"oauth2:{quote(auth_token, safe='')}@{parts.netloc}",
            parts.path,
            parts.query,
            parts.fragment,
        )
    )


class _GitlabAdmin:
    """Administrative operations against GitLab's REST v4 API."""

    def __init__(self, forge: GitlabForge, client: JsonClient) -> None:
        self._forge = forge
        self._client = client

    def ensure_org(self, name: str, *, visibility: str = "public") -> None:
        encoded = quote(name, safe="")
        existing = self._client.request(f"/groups/{encoded}", none_on=(404,))
        if existing is None:
            leaf = name.rsplit("/", 1)[-1]
            body: dict[str, Any] = {
                "name": leaf,
                "path": leaf,
                "visibility": visibility,
            }
            if "/" in name:
                parent = name.rsplit("/", 1)[0]
                body["parent_id"] = self._forge._namespace_id(parent)
            self._client.request("/groups", method="POST", data=body)
            return
        if str(existing.get("visibility") or "") != visibility:
            self._client.request(
                f"/groups/{encoded}",
                method="PUT",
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
        matches = self._client.request(f"/users?username={quote(username)}") or []
        if any(str(row.get("username") or "") == username for row in matches):
            return
        self._client.request(
            "/users",
            method="POST",
            data={
                "username": username,
                "name": username,
                "email": email,
                "password": password,
                "skip_confirmation": True,
                "admin": admin,
            },
        )

    def ensure_org_member(self, org: str, username: str) -> None:
        matches = self._client.request(f"/users?username={quote(username)}") or []
        uid: int | None = None
        for row in matches:
            if str(row.get("username") or "") == username:
                uid = int(row["id"])
                break
        if uid is None:
            raise ForgeError(
                f"no user {username!r} on this GitLab",
                status=404,
                method="GET",
                endpoint=f"/users?username={quote(username)}",
            )
        encoded = quote(org, safe="")
        try:
            self._client.request(
                f"/groups/{encoded}/members",
                method="POST",
                data={"user_id": uid, "access_level": 50},
            )
        except ForgeError as error:
            if error.status != 409:
                raise

    def create_token(
        self,
        username: str,
        name: str,
        *,
        scopes: tuple[str, ...] = (),
    ) -> str:
        matches = self._client.request(f"/users?username={quote(username)}") or []
        uid: int | None = None
        for row in matches:
            if str(row.get("username") or "") == username:
                uid = int(row["id"])
                break
        if uid is None:
            raise ForgeError(
                f"no user {username!r} on this GitLab",
                status=404,
                method="GET",
                endpoint=f"/users?username={quote(username)}",
            )
        data = self._client.request(
            f"/users/{uid}/personal_access_tokens",
            method="POST",
            data={"name": name, "scopes": list(scopes or ("api",))},
        )
        return str((data or {}).get("token") or "")

    def runner_registration_token(
        self,
        *,
        owner: str = "",
        repo: str = "",
    ) -> str:
        if owner and repo:
            project = self._client.request(f"/projects/{_path(owner, repo)}")
            body: dict[str, Any] = {
                "runner_type": "project_type",
                "project_id": int(project["id"]),
            }
        elif owner:
            group = self._client.request(f"/groups/{quote(owner, safe='')}")
            body = {
                "runner_type": "group_type",
                "group_id": int(group["id"]),
            }
        else:
            body = {"runner_type": "instance_type", "run_untagged": True}
        data = self._client.request("/user/runners", method="POST", data=body)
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
            "name": name,
            "path": name,
            "import_url": _inject_oauth_token(source_url, auth_token),
            "visibility": "private" if private else "public",
            "description": description,
        }
        me = self._forge.whoami()
        if owner != me:
            body["namespace_id"] = self._forge._namespace_id(owner)
        data = self._client.request("/projects", method="POST", data=body)
        deadline = time.monotonic() + 120.0
        status = str((data or {}).get("import_status") or "")
        while status in ("scheduled", "started") and time.monotonic() < deadline:
            time.sleep(0.5)
            polled = self._client.request(
                f"/projects/{_path(owner, name)}", none_on=(404,)
            )
            if polled is None:
                break
            status = str(polled.get("import_status") or "")
            if status == "failed":
                reason = str(polled.get("import_error") or "import failed")
                raise ForgeError(
                    f"gitlab import of {owner}/{name} failed: {reason}",
                    method="POST",
                    endpoint="/projects",
                    detail=reason,
                )
        if status in ("scheduled", "started"):
            raise ForgeError(
                f"gitlab import of {owner}/{name} did not finish within 120s"
                f" (status: {status})",
                method="POST",
                endpoint="/projects",
            )
        return self._forge.repository(owner, name)

    def _gitlab_package_type(self, kind: RegistryKind) -> str:
        cleaned = kind.strip().lower()
        mapped = _GITLAB_PROTOCOL_ALIASES.get(cleaned, cleaned)
        if mapped not in _GITLAB_PACKAGE_TYPES:
            raise Unsupported(
                f"gitlab packages API does not support {kind} package listing/deletion"
            )
        return mapped

    def list_packages(
        self,
        owner: str,
        *,
        kind: RegistryKind = "python",
        repo: str = "",
    ) -> tuple[PackageVersion, ...]:
        if not repo:
            raise ForgeError(
                "gitlab packages are project-scoped: pass repo=<name>",
                method="GET",
                endpoint=f"/projects/{owner}/packages",
            )
        pkg_type = self._gitlab_package_type(kind)
        encoded = _path(owner, repo)
        try:
            rows = self._client.paginate(
                lambda page: self._client.request(
                    f"/projects/{encoded}/packages?package_type={pkg_type}"
                    f"&per_page=100&page={page}"
                ),
                subject=f"/projects/{owner}/{repo}/packages",
            )
        except ForgeError as error:
            if error.status in (301, 404):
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
        if not repo:
            raise ForgeError(
                "gitlab packages are project-scoped: pass repo=<name>",
                method="DELETE",
                endpoint=f"/projects/{owner}/packages",
            )
        pkg_type = self._gitlab_package_type(kind)
        encoded = _path(owner, repo)
        try:
            rows = self._client.paginate(
                lambda page: self._client.request(
                    f"/projects/{encoded}/packages?package_type={pkg_type}"
                    f"&per_page=100&page={page}"
                ),
                subject=f"/projects/{owner}/{repo}/packages",
            )
        except ForgeError as error:
            if error.status in (301, 404):
                return False
            raise
        target = _norm_pkg_name(name)
        deleted = False
        for row in rows:
            row_name = str(row.get("name") or "")
            row_version = str(row.get("version") or "")
            if _norm_pkg_name(row_name) == target and row_version == version:
                pkg_id = row.get("id")
                result = self._client.request(
                    f"/projects/{encoded}/packages/{pkg_id}",
                    method="DELETE",
                    none_on=(404,),
                )
                if result is not None:
                    deleted = True
        return deleted


#: How long a new project's default branch protection may take to appear
#: before the create stops waiting for it, and how often it looks.
_NEW_PROTECTION_WAIT = 60.0
_NEW_PROTECTION_POLL = 0.5


def _path(owner: str, name: str) -> str:
    """The URL-encoded project path GitLab addresses everything by."""
    return quote(f"{owner}/{name}", safe="")


class _GitlabRepository:
    """The livery.forge.Repository view onto one GitLab project."""

    def __init__(
        self, forge: GitlabForge, client: JsonClient, owner: str, name: str
    ) -> None:
        self._owner = owner
        self._name = name
        self._forge = forge
        self._client = client
        self._base = f"/projects/{_path(owner, name)}"
        self.pr: PullRequests = _GitlabPullRequests(
            client, self._base, owner=owner, name=name
        )
        self.checks: Checks = _GitlabChecks(client, self._base)
        self.issue: Issues = _GitlabIssues(forge, client, self._base)
        self.release: Releases = _GitlabReleases(client, self._base, forge._web_root)
        self.schedule: Schedules = _GitlabSchedules(client, self._base)
        self.variables: Variables = _GitlabVariables(client, self._base)

    @property
    def owner(self) -> str:
        """The group path or user the view is bound to."""
        return self._owner

    @property
    def name(self) -> str:
        """The project name the view is bound to."""
        return self._name

    def rate_budget(self) -> RateBudget | None:
        """The API budget the server reported on this client's last response."""
        return self._client.budget

    def ensure_pages(self, *, build_type: str = "workflow") -> None:
        """Decline: GitLab Pages rides pipeline artifacts, not a config API.

        The capability is ``pages_config``.
        """
        raise Unsupported(
            "gitlab cannot enable pages hosting through the API"
            " (capability: pages_config)"
        )

    def _protect_tags(self, patterns: tuple[str, ...]) -> None:
        """Protect *patterns*: matching tags cannot be deleted or moved.

        Creation needs maintainer level; deleting a protected tag
        needs a deliberate unprotect first, which is the audit trail
        the receipt tags want. Already-protected patterns are left
        as they are.
        """
        existing = self._client.request(f"{self._base}/protected_tags")
        present = {
            str(entry.get("name", ""))
            for entry in existing or []
            if isinstance(entry, dict)
        }
        for pattern in patterns:
            if pattern in present:
                continue
            self._client.request(
                f"{self._base}/protected_tags",
                method="POST",
                data={"name": pattern, "create_access_level": 40},
            )

    def configure(self, config: RepoConfig) -> None:
        """Assert the stated settings; every step probes before acting."""
        if (
            config.min_approvals is not None
            or config.require_codeowner_review is not None
            or config.dismiss_stale_reviews is not None
        ):
            # Refused before anything else applies: assert nothing
            # you will refuse, and the verb stays idempotent for a
            # caller that probes supports() first.
            if (
                config.min_approvals is not None
                or config.require_codeowner_review is not None
            ) and not self._forge.supports("min_approvals"):
                raise Unsupported(
                    "this instance cannot require approving reviews"
                    " (capability: min_approvals): GitLab licence-gates"
                    " approval rules, and this server's licence does not"
                    " grant them"
                )
            if config.dismiss_stale_reviews is not None and not self._forge.supports(
                "dismiss_stale_reviews"
            ):
                raise Unsupported(
                    "this instance cannot dismiss stale approving reviews"
                    " (capability: dismiss_stale_reviews): GitLab"
                    " licence-gates approval settings, and this server's"
                    " licence does not grant them"
                )
            self._configure_approvals(config)
        patch: dict[str, Any] = {}
        if config.default_branch is not None:
            patch["default_branch"] = config.default_branch
        if config.squash_only is not None and config.squash_only:
            patch["squash_option"] = "always"
        if config.delete_branch_on_merge is not None:
            patch["remove_source_branch_after_merge"] = config.delete_branch_on_merge
        # allow_auto_merge needs no switch: merge when pipeline
        # succeeds is always available on GitLab. block_on_outdated is
        # ignored cleanly: GitLab Free offers no branch-protection
        # strict toggle.
        if config.require_pipeline_success is not None:
            # The one server-side block GitLab's protection offers:
            # it binds the UI's merge button too, for everyone.
            patch["only_allow_merge_if_pipeline_succeeds"] = (
                config.require_pipeline_success
            )
        if patch:
            self._client.request(self._base, method="PUT", data=patch)
        if config.required_contexts is not None:
            raise Unsupported(
                "GitLab protection cannot name required check contexts"
                " (capability: required_contexts): the nearest fact, only"
                " allowing merges when the pipeline succeeds, is a"
                " boolean, set through require_pipeline_success"
            )
        if config.protected_tag_patterns is not None:
            self._protect_tags(config.protected_tag_patterns)
        if config.secrets is not None:
            for key, value in config.secrets.items():
                self._put_variable(key, value, masked=_maskable(value))
        if config.environment_secrets is not None:
            for items in config.environment_secrets.values():
                for key, value in items.items():
                    self._put_variable(
                        key, value, masked=_maskable(value), protected=True
                    )
        if config.variables is not None:
            for key, value in config.variables.items():
                self._put_variable(key, value, masked=False)
        if config.labels is not None:
            self._ensure_labels(config.labels)

    def _configure_approvals(self, config: RepoConfig) -> None:
        """Apply the approvals half on a licensed instance.

        The count lands on the project's any-approver approval rule,
        created or updated after a read. The codeowner requirement is
        a field on the protected default branch, which is protected
        first when it is not yet; only that field is ever written, so
        an existing protection's access levels stay untouched.
        """
        if config.min_approvals is not None:
            rules = self._client.request(f"{self._base}/approval_rules") or []
            any_rule = next(
                (
                    rule
                    for rule in rules
                    if str(rule.get("rule_type")) == "any_approver"
                ),
                None,
            )
            if any_rule is None:
                self._client.request(
                    f"{self._base}/approval_rules",
                    method="POST",
                    data={
                        "name": "Any approver",
                        "rule_type": "any_approver",
                        "approvals_required": config.min_approvals,
                    },
                )
            elif int(any_rule.get("approvals_required") or 0) != config.min_approvals:
                self._client.request(
                    f"{self._base}/approval_rules/{int(any_rule['id'])}",
                    method="PUT",
                    data={"approvals_required": config.min_approvals},
                )
        if config.require_codeowner_review is not None:
            info = self._forge.get_repo(self._owner, self._name)
            if info is None:
                raise ForgeError(f"{self._owner}/{self._name} does not exist")
            branch = info.default_branch
            record = self._client.request(
                f"{self._base}/protected_branches/{quote(branch, safe='')}",
                none_on=(404,),
            )
            wanted = config.require_codeowner_review
            if record is None:
                self._client.request(
                    f"{self._base}/protected_branches",
                    method="POST",
                    data={"name": branch, "code_owner_approval_required": wanted},
                )
            elif bool(record.get("code_owner_approval_required")) != wanted:
                self._client.request(
                    f"{self._base}/protected_branches/{quote(branch, safe='')}",
                    method="PATCH",
                    data={"code_owner_approval_required": wanted},
                )
        if config.dismiss_stale_reviews is not None:
            current = (
                self._client.request(f"{self._base}/approvals", none_on=(404,)) or {}
            )
            wanted = config.dismiss_stale_reviews
            if bool(current.get("reset_approvals_on_push")) != wanted:
                self._client.request(
                    f"{self._base}/approvals",
                    method="POST",
                    data={"reset_approvals_on_push": wanted},
                )

    def _put_variable(
        self,
        key: str,
        value: str,
        *,
        masked: bool,
        protected: bool | None = None,
    ) -> None:
        """Create or update one CI variable; masked when the rules allow.

        A secret whose value fails GitLab's masking rules is stored
        unmasked by construction, never downgraded silently at
        request time: the maskability decision is taken here, once.
        """
        exists = self._client.request(
            f"{self._base}/variables/{quote(key, safe='')}", none_on=(404,)
        )
        body: dict[str, object] = {"key": key, "value": value, "masked": masked}
        if protected is not None:
            body["protected"] = protected
        if exists is None:
            self._client.request(f"{self._base}/variables", method="POST", data=body)
        else:
            self._client.request(
                f"{self._base}/variables/{quote(key, safe='')}",
                method="PUT",
                data=body,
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
                    method="PUT",
                    data=body,
                )
            else:
                self._client.request(f"{self._base}/labels", method="POST", data=body)

    def tags(self, prefix: str = "") -> tuple[str, ...]:
        """Every tag name, or every one starting with *prefix*, complete or raising.

        GitLab matches a prefix on the server: a search starting with
        ``^`` matches names that begin with the rest. Its match is the
        prefix's, so the names are checked again here.
        """
        search = f"&search={quote('^' + prefix, safe='')}" if prefix else ""
        tags = self._client.paginate(
            lambda page: (
                self._client.request(
                    f"{self._base}/repository/tags?page={page}&per_page=100{search}",
                    none_on=(404,),
                )
                or []
            ),
            subject=f"{self._base}/repository/tags",
            size=100,
        )
        return tuple(
            str(tag["name"]) for tag in tags if str(tag["name"]).startswith(prefix)
        )

    def branch_exists(self, branch: str) -> bool:
        """Whether *branch* exists."""
        return (
            self._client.request(
                f"{self._base}/repository/branches/{quote(branch, safe='')}",
                none_on=(404,),
            )
            is not None
        )

    def branch_sha(self, branch: str) -> str | None:
        """The head commit SHA of *branch*, or None when *branch* does not exist."""
        data = self._client.request(
            f"{self._base}/repository/branches/{quote(branch, safe='')}",
            none_on=(404,),
        )
        if not isinstance(data, Mapping):
            return None
        commit = data.get("commit")
        sha = str(commit.get("id") or "") if isinstance(commit, Mapping) else ""
        return sha or None

    def protection(self, branch: str) -> Protection | None:
        """The protection on *branch*, or None when the branch is open.

        GitLab splits the story across endpoints and licence tiers:
        the protected-branch record says the branch is guarded and
        carries the codeowner requirement, the approval rules say how
        many approvals a merge needs (the highest count over the
        rules; an unlicensed server has none and reads as zero).
        What cannot be read reads as inert, per
        livery.forge.Protection.
        """
        record = self._client.request(
            f"{self._base}/protected_branches/{quote(branch, safe='')}",
            none_on=(404,),
        )
        if record is None:
            return None
        rules = self._client.request(f"{self._base}/approval_rules", none_on=(403, 404))
        dismiss = False
        if rules is not None:
            approvals_cfg = (
                self._client.request(f"{self._base}/approvals", none_on=(403, 404))
                or {}
            )
            dismiss = bool(approvals_cfg.get("reset_approvals_on_push"))
        return Protection(
            required_approvals=max(
                (int(rule.get("approvals_required") or 0) for rule in (rules or [])),
                default=0,
            ),
            require_codeowner_review=bool(record.get("code_owner_approval_required"))
            or None,
            dismiss_stale_reviews=dismiss,
            block_on_outdated=False,
            block_on_rejected=False,
            required_contexts=(),
        )

    def environments(self) -> tuple[EnvironmentInfo, ...]:
        """GitLab scopes secrets via ``protected: true`` variables, not environments."""
        return ()

    def delete_environment(self, name: str) -> None:
        """GitLab scopes secrets via ``protected: true`` variables, not environments."""
        del name

    def default_workflow_permissions(self) -> str:
        """GitLab does not expose a GitHub-style default workflow permission setting."""
        return ""

    def secret_names(self, *, environment: str = "") -> tuple[SecretInfo, ...]:
        """Project CI variable names and their ``protected`` flags, never values."""
        rows = (
            self._client.request(f"{self._base}/variables?per_page=100", none_on=(404,))
            or []
        )
        found = [
            SecretInfo(
                name=str(row["key"]),
                environment="",
                protected=bool(row.get("protected")),
            )
            for row in rows
            if isinstance(row, dict) and row.get("key")
        ]
        if environment:
            return tuple(item for item in found if item.protected)
        return tuple(found)

    def delete_secret(self, name: str, *, environment: str = "") -> None:
        """Delete project CI variable *name*; idempotent when absent."""
        del environment
        self._client.request(
            f"{self._base}/variables/{quote(name, safe='')}",
            method="DELETE",
            none_on=(404,),
        )

    def web_url(self) -> str:
        """The project's home page; string building, nothing on the wire."""
        return f"{self._forge._web_root}/{self._owner}/{self._name}"

    def pr_url(self, number: int) -> str:
        """The address of merge request *number*."""
        return f"{self.web_url()}/-/merge_requests/{number}"

    def issue_url(self, number: int) -> str:
        """The address of issue *number*."""
        return f"{self.web_url()}/-/issues/{number}"

    def commit_url(self, sha: str) -> str:
        """The address of commit *sha*."""
        return f"{self.web_url()}/-/commit/{sha}"

    def compare_url(self, base: str, head: str) -> str:
        """The address comparing *base* to *head*."""
        return f"{self.web_url()}/-/compare/{base}...{head}"

    def tag_url(self, tag: str) -> str:
        """The address of *tag*'s tag view."""
        return f"{self.web_url()}/-/tags/{tag}"

    def delete_branch(self, branch: str) -> None:
        """Delete *branch*; one already gone is success."""
        self._client.request(
            f"{self._base}/repository/branches/{quote(branch, safe='')}",
            method="DELETE",
            none_on=(404,),
        )


def _label_ids(client: JsonClient, base: str) -> dict[str, int]:
    """The project's labels, name to id, complete or raising."""
    return {
        str(label["name"]): int(label["id"])
        for label in client.paginate(
            lambda page: client.request(f"{base}/labels?page={page}&per_page=50") or [],
            subject=f"{base}/labels",
        )
    }


def _as_pull_request(data: Mapping[str, Any]) -> PullRequest:
    """GitLab's merge request JSON, normalised; the number is the iid.

    A merge request reads ``locked`` while GitLab merges it, for a
    beat between the merge starting and ``merged``; it is still open
    here, since a caller following the merge must keep following,
    and a ``closed`` read would call it closed unmerged.
    """
    raw_state = str(data.get("state", ""))
    state: ItemState = "open" if raw_state in ("opened", "locked") else "closed"
    source_project_id = data.get("source_project_id")
    target_project_id = data.get("target_project_id")
    is_fork = target_project_id is not None and (
        (source_project_id is not None and source_project_id != target_project_id)
        or (source_project_id is None and "source_project_id" in data)
    )
    return PullRequest(
        number=int(data["iid"]),
        title=str(data.get("title", "")),
        body=str(data.get("description") or ""),
        state=state,
        merged=raw_state == "merged",
        head_branch=str(data.get("source_branch") or ""),
        head_sha=str(data.get("sha") or ""),
        base_branch=str(data.get("target_branch") or ""),
        url=str(data.get("web_url", "")),
        author=str((data.get("author") or {}).get("username") or ""),
        # A squashed merge request carries both; the squash is the commit
        # the base actually ran, so it wins.
        merged_sha=str(
            data.get("squash_commit_sha") or data.get("merge_commit_sha") or ""
        ),
        labels=tuple(str(label) for label in (data.get("labels") or [])),
        created_at=str(data.get("created_at") or ""),
        is_fork=is_fork,
    )


class _GitlabPullRequests:
    """The merge request operations of one GitLab project."""

    def __init__(
        self, client: JsonClient, base: str, *, owner: str = "", name: str = ""
    ) -> None:
        self._client = client
        self._base = base
        self._owner = owner
        self._name = name

    def _delete_source_branch(self) -> bool:
        """Whether the project wants source branches deleted on merge.

        The project setting only pre-fills the checkbox for merge
        requests created in the UI; an API merge deletes the branch
        only when the merge call itself says so, so the setting is
        read here and passed through.
        """
        data = self._client.request(self._base) or {}
        return bool(data.get("remove_source_branch_after_merge"))

    def open(
        self,
        head: str,
        base: str,
        title: str,
        body: str = "",
        *,
        head_repo: str = "",
    ) -> PullRequest:
        """Open a merge request; a duplicate open source branch is refused.

        When *head_repo* names a fork namespace different from this
        project's owner, creates the merge request on the fork project
        with ``target_project_id`` pointing at this upstream project.
        """
        if head_repo and head_repo.lower() != self._owner.lower():
            upstream = self._client.request(self._base) or {}
            target_id = int(upstream["id"])
            fork_base = f"/projects/{_path(head_repo, self._name)}"
            data = self._client.request(
                f"{fork_base}/merge_requests",
                method="POST",
                data={
                    "source_branch": head,
                    "target_branch": base,
                    "target_project_id": target_id,
                    "title": title,
                    "description": body,
                },
            )
            return _as_pull_request(data)
        data = self._client.request(
            f"{self._base}/merge_requests",
            method="POST",
            data={
                "source_branch": head,
                "target_branch": base,
                "title": title,
                "description": body,
            },
        )
        return _as_pull_request(data)

    def _scan(self, query: str, *, state: str = "all") -> _Rows:
        """The merge requests in GitLab's own *state*, narrowed by *query*.

        Typed as ``_Rows`` because the class's own ``list`` method
        shadows the builtin in its annotations.
        """
        return self._client.paginate(
            lambda page: (
                self._client.request(
                    f"{self._base}/merge_requests?state={state}"
                    f"{query}&page={page}&per_page=50"
                )
                or []
            ),
            subject=f"{self._base}/merge_requests",
        )

    def find_by_head(
        self,
        branch: str,
        *,
        state: StateFilter = "open",
        head_repo: str = "",
    ) -> PullRequest | None:
        """The merge request whose source branch is *branch*, or None.

        The protocol's ``closed`` filter takes GitLab's closed and
        merged states both. When *head_repo* names a fork namespace,
        resolves that fork's project id and matches ``source_project_id``.
        """
        fork_id: int | None = None
        if head_repo and head_repo.lower() != self._owner.lower():
            fork_data = self._client.request(
                f"/projects/{_path(head_repo, self._name)}", none_on=(404,)
            )
            if fork_data is None:
                return None
            fork_id = int(fork_data["id"])
        for raw in self._scan(f"&source_branch={quote(branch)}"):
            if (
                fork_id is not None
                and int(raw.get("source_project_id") or 0) != fork_id
            ):
                continue
            candidate = _as_pull_request(raw)
            if candidate.head_branch == branch and _matches(candidate, state):
                return candidate
        return None

    def find_by_head_sha(self, sha: str) -> PullRequest | None:
        """The merge request whose head commit is *sha*, or None.

        Asked of the commit: GitLab lists the merge requests that carry
        it, so the project's history costs nothing. The head commit is
        matched here.
        """
        rows = self._client.pages(
            lambda page: (
                self._client.request(
                    f"{self._base}/repository/commits/{quote(sha, safe='')}"
                    f"/merge_requests?page={page}&per_page=100",
                    none_on=(404,),
                )
                or []
            ),
            subject=f"{self._base}/repository/commits/{sha}/merge_requests",
            size=100,
        )
        for raw in rows:
            if raw.get("sha") == sha:
                return _as_pull_request(raw)
        return None

    def get(self, number: int) -> PullRequest | None:
        """The merge request *number* (its iid), or None."""
        data = self._client.request(
            f"{self._base}/merge_requests/{number}", none_on=(404,)
        )
        return None if data is None else _as_pull_request(data)

    def list(self, *, state: StateFilter = "open") -> tuple[PullRequest, ...]:
        """The merge requests in *state*, newest first.

        GitLab keeps four states where the protocol keeps two:
        ``opened`` and ``locked`` (a merge running) read as open,
        ``closed`` and ``merged`` as closed. Each is asked of the
        server by name, so listing the open ones never reads the
        merged history.
        """
        asked = _SERVER_STATES[state]
        found: dict[int, PullRequest] = {}
        for server_state in asked:
            for raw in self._scan("", state=server_state):
                candidate = _as_pull_request(raw)
                if _matches(candidate, state):
                    found[candidate.number] = candidate
        return tuple(sorted(found.values(), key=lambda pr: pr.number, reverse=True))

    def update_title(self, number: int, title: str) -> None:
        """Retitle merge request *number*."""
        self._client.request(
            f"{self._base}/merge_requests/{number}",
            method="PUT",
            data={"title": title},
        )

    def update_body(self, number: int, body: str) -> None:
        """Replace the description of merge request *number*."""
        self._client.request(
            f"{self._base}/merge_requests/{number}",
            method="PUT",
            data={"description": body},
        )

    def close(self, number: int) -> None:
        """Close merge request *number* without merging."""
        self._client.request(
            f"{self._base}/merge_requests/{number}",
            method="PUT",
            data={"state_event": "close"},
        )

    def reopen(self, number: int) -> None:
        """Reopen the closed, unmerged merge request *number*."""
        self._client.request(
            f"{self._base}/merge_requests/{number}",
            method="PUT",
            data={"state_event": "reopen"},
        )

    def merge_now(
        self,
        number: int,
        *,
        title: str,
        message: str = "",
        expected_head: str = "",
    ) -> None:
        """Squash-merge now; merging an already merged request is success.

        GitLab refuses the second merge with a 405, so the refusal is
        absorbed only after verifying the merge request really merged;
        every other refusal passes through verbatim, the 422 "Branch
        cannot be merged" it answers while the mergeability recompute
        runs after a pipeline included; a caller classifies that one
        through livery.forge.PullRequests.merge_hold. The head sha rides
        along: *expected_head* when given, otherwise the head read from
        the merge request, since newer GitLab refuses a merge without
        ``sha`` ("SHA must be provided when merging") and pinning the
        verified SHA prevents merging a racing push.
        """
        squash_message = f"{title}\n\n{message}" if message else title
        sha = expected_head
        if not sha:
            current = self.get(number)
            if current is None:
                raise ForgeError(f"merge request {number} does not exist", status=404)
            sha = current.head_sha
        payload: dict[str, Any] = {
            "sha": sha,
            "squash": True,
            "squash_commit_message": squash_message,
            "should_remove_source_branch": self._delete_source_branch(),
        }
        if message:
            # Under GitLab's default merge_method="merge", squash=True still
            # creates a 2-parent merge commit whose message comes from
            # merge_commit_message (ignoring squash_commit_message on the
            # merge commit itself and dropping trailers such as [skip ci]).
            payload["merge_commit_message"] = squash_message
        try:
            self._client.request(
                f"{self._base}/merge_requests/{number}/merge",
                method="PUT",
                data=payload,
            )
        except ForgeError as exc:
            if exc.status == 405:
                already = self.get(number)
                if already is not None and already.merged:
                    return
            raise

    def merge_hold(self, number: int) -> str:
        """The merge request's ``detailed_merge_status``, verbatim."""
        data = self._client.request(
            f"{self._base}/merge_requests/{number}", none_on=(404,)
        )
        if data is None:
            raise ForgeError(f"no merge request {number} at {self._base}", status=404)
        return str(data.get("detailed_merge_status") or "")

    def arm(self, number: int, *, title: str, message: str = "") -> None:
        """Merge when the pipeline succeeds, on the merge request itself.

        GitLab refuses the schedule while no pipeline is running (a
        405), so arming a just-pushed merge request can race the
        pipeline's creation; the refusal passes through verbatim for
        the caller to act on. The head sha rides along, as on
        livery.forge.PullRequests.merge_now.
        """
        squash_message = f"{title}\n\n{message}" if message else title
        current = self.get(number)
        if current is None:
            raise ForgeError(f"merge request {number} does not exist", status=404)
        payload: dict[str, Any] = {
            "sha": current.head_sha,
            "merge_when_pipeline_succeeds": True,
            "squash": True,
            "squash_commit_message": squash_message,
            "should_remove_source_branch": self._delete_source_branch(),
        }
        if message:
            payload["merge_commit_message"] = squash_message
        self._client.request(
            f"{self._base}/merge_requests/{number}/merge",
            method="PUT",
            data=payload,
        )

    def disarm(self, number: int) -> bool:
        """Cancel the schedule; False when nothing was scheduled."""
        if not self.is_armed(number):
            return False
        self._client.request(
            f"{self._base}/merge_requests/{number}/cancel_merge_when_pipeline_succeeds",
            method="POST",
        )
        return True

    def is_armed(self, number: int) -> bool:
        """Readable state on the merge request itself: no timeline walk."""
        data = self._client.request(
            f"{self._base}/merge_requests/{number}", none_on=(404,)
        )
        if data is None:
            raise ForgeError(f"no merge request {number} at {self._base}", status=404)
        return data.get("state") == "opened" and bool(
            data.get("merge_when_pipeline_succeeds")
        )

    def reviews(self, number: int) -> tuple[Review, ...]:
        """The approvals on merge request *number*, as reviews.

        GitLab's review model is approvals: an approver appears here
        as an ``approved`` review. Requested changes have no
        first-class shape on GitLab, so none are ever reported.
        """
        data = self._client.request(
            f"{self._base}/merge_requests/{number}/approvals", none_on=(404,)
        )
        if data is None:
            return ()
        out: list[Review] = []
        for row in data.get("approved_by") or []:
            login = str((row.get("user") or {}).get("username") or "")
            if login:
                out.append(Review(author=login, state="approved"))
        return tuple(out)

    def schedule_events(self, number: int) -> tuple[ScheduleEvent, ...]:
        """The merge-scheduling history, from notes and state events.

        GitLab keeps no dedicated timeline; the system notes carry
        the schedule ("enabled an automatic merge ..." when set,
        "canceled ..." or "aborted ..." when lost) and the resource
        state events carry merged, closed, and reopened. Both are
        read and merged oldest first by timestamp. The note wording
        is a parsing contract with the server; a wording change
        breaks this read, never the schedule itself.
        """
        notes = self._client.paginate(
            lambda page: (
                self._client.request(
                    f"{self._base}/merge_requests/{number}/notes"
                    f"?page={page}&per_page=50&sort=asc"
                )
                or []
            ),
            subject=f"{self._base}/merge_requests/{number}/notes",
        )
        out: list[tuple[str, ScheduleEvent]] = []
        for note in notes:
            if not note.get("system"):
                continue
            body = str(note.get("body") or "")
            kind: ScheduleEventKind | None = None
            if body.startswith("enabled an automatic merge"):
                kind = "scheduled"
            elif body.startswith(
                ("canceled the automatic merge", "aborted the automatic merge")
            ):
                kind = "unscheduled"
            elif body.startswith("added ") and "commit" in body:
                kind = "pushed"
            if kind is None:
                continue
            created = str(note.get("created_at") or "")
            out.append(
                (
                    created,
                    ScheduleEvent(
                        kind=kind,
                        actor=str((note.get("author") or {}).get("username") or ""),
                        created=created,
                    ),
                )
            )
        states = self._client.paginate(
            lambda page: (
                self._client.request(
                    f"{self._base}/merge_requests/{number}/resource_state_events"
                    f"?page={page}&per_page=50"
                )
                or []
            ),
            subject=f"{self._base}/merge_requests/{number}/resource_state_events",
        )
        kinds: dict[str, ScheduleEventKind] = {
            "merged": "merged",
            "closed": "closed",
            "reopened": "reopened",
        }
        for event in states:
            kind_mapped = kinds.get(str(event.get("state") or ""))
            if kind_mapped is None:
                continue
            created = str(event.get("created_at") or "")
            out.append(
                (
                    created,
                    ScheduleEvent(
                        kind=kind_mapped,
                        actor=str((event.get("user") or {}).get("username") or ""),
                        created=created,
                    ),
                )
            )
        out.sort(key=lambda pair: pair[0])
        return tuple(event for _, event in out)

    def comment(self, number: int, body: str) -> None:
        """Post *body* as a note on merge request *number*."""
        self._client.request(
            f"{self._base}/merge_requests/{number}/notes",
            method="POST",
            data={"body": body},
        )

    def add_labels(self, number: int, names: tuple[str, ...]) -> None:
        """Put *names* on merge request *number* (``add_labels`` on the update).

        GitLab creates a label it does not know when one is added to a
        merge request, so the project's labels are read first and a
        stranger is refused by name before the write.
        """
        refuse_unknown_labels(names, _label_ids(self._client, self._base), self._base)
        self._client.request(
            f"{self._base}/merge_requests/{number}",
            method="PUT",
            data={"add_labels": ",".join(names)},
        )

    def remove_label(self, number: int, name: str) -> None:
        """Remove *name* from merge request *number* (``remove_labels`` on update).

        Idempotent: GitLab ignores a label not currently on the merge request.
        """
        self._client.request(
            f"{self._base}/merge_requests/{number}",
            method="PUT",
            data={"remove_labels": name},
        )

    def label_applied_at(self, number: int, label: str) -> str:
        """When *label* was most recently applied to MR *number*, or ``""``."""
        try:
            events = self._client.paginate(
                lambda page: (
                    self._client.request(
                        f"{self._base}/merge_requests/{number}"
                        f"/resource_label_events?page={page}&per_page=100",
                        none_on=(404,),
                    )
                    or []
                ),
                subject=f"{self._base}/merge_requests/{number}/resource_label_events",
                size=100,
            )
        except ForgeError:
            return ""
        stamps: list[str] = []
        for event in events:
            if not isinstance(event, dict) or event.get("action") != "add":
                continue
            event_label = event.get("label")
            if not isinstance(event_label, dict) or event_label.get("name") != label:
                continue
            created = str(event.get("created_at") or "")
            if created:
                stamps.append(created)
        return latest_timestamp(stamps)

    def update_branch(self, number: int) -> None:
        """Rebase merge request *number* onto its target branch server-side.

        A rebase conflict arrives as 409, as a 422 whose body names a
        conflict or rebase refusal, or as a ``merge_error`` field in the
        response; all normalise to status 409 carrying the server's words.
        """
        endpoint = f"{self._base}/merge_requests/{number}/rebase"
        try:
            answer = self._client.request(endpoint, method="PUT")
        except ForgeError as exc:
            lowered = exc.detail.lower()
            if exc.status == 422 and ("conflict" in lowered or "rebase" in lowered):
                raise ForgeError(
                    str(exc),
                    status=409,
                    method=exc.method,
                    endpoint=exc.endpoint,
                    detail=exc.detail,
                ) from exc
            raise
        if isinstance(answer, dict) and answer.get("merge_error"):
            detail = str(answer["merge_error"])
            raise ForgeError(
                f"PUT {endpoint}: {detail}",
                status=409,
                method="PUT",
                endpoint=endpoint,
                detail=detail,
            )

    def is_behind(self, number: int) -> bool:
        """Whether merge request *number*'s head is behind its target branch.

        Compares ``from=head_sha&to=base_branch`` on GitLab: any commit
        in the answer lives on the target branch and not in the head.
        Closed, missing, or uncomparable refs answer False.
        """
        pr = self.get(number)
        if pr is None or pr.state != "open" or not pr.base_branch or not pr.head_sha:
            return False
        data = self._client.request(
            f"{self._base}/repository/compare"
            f"?from={quote(pr.head_sha, safe='')}"
            f"&to={quote(pr.base_branch, safe='')}",
            none_on=(404, 422),
        )
        if not isinstance(data, dict):
            return False
        return bool(data.get("commits"))

    def head_ref(self, number: int) -> str:
        """GitLab's fetch ref for merge request *number*."""
        return f"refs/merge-requests/{number}/head"


def _matches(pr: PullRequest, wanted: StateFilter) -> bool:
    """Whether *pr* passes the protocol's state filter."""
    return wanted == "all" or pr.state == wanted


#: The GitLab merge request states each protocol filter asks for.
_SERVER_STATES: dict[StateFilter, tuple[str, ...]] = {
    "open": ("opened", "locked"),
    "closed": ("closed", "merged"),
    "all": ("all",),
}


class _GitlabChecks:
    """The CI operations of one GitLab project: pipelines are the answer."""

    def __init__(self, client: JsonClient, base: str) -> None:
        self._client = client
        self._base = base
        self._bridge_logs: dict[int, str] = {}

    def _pipelines(self, query: str) -> list[dict[str, Any]]:
        return list(self._pipelines_newest(query))

    def _pipelines_newest(self, query: str) -> Iterator[dict[str, Any]]:
        """The pipelines, newest first, fetched as they are read."""
        return self._client.pages(
            lambda page: (
                self._client.request(
                    f"{self._base}/pipelines?page={page}&per_page=50{query}"
                )
                or []
            ),
            subject=f"{self._base}/pipelines",
        )

    def status(self, sha: str) -> CombinedStatus:
        """The newest relevant pipeline for *sha* decides the verdict.

        Skipped pipelines are not verdicts: nothing ran, so they do
        not count as contexts, and a commit with only skipped
        pipelines reads as unreported.
        """
        pipelines = [
            entry
            for entry in self._pipelines(f"&sha={quote(sha, safe='')}")
            if str(entry.get("status")) != "skipped"
        ]
        if not pipelines:
            return CombinedStatus(state="none", contexts=0)
        newest = max(pipelines, key=lambda entry: int(entry["id"]))
        status, conclusion = _run_state(str(newest.get("status", "")))
        if status != "completed":
            return CombinedStatus(state="pending", contexts=len(pipelines))
        if conclusion in ("success", "skipped"):
            return CombinedStatus(state="success", contexts=len(pipelines))
        return CombinedStatus(state="failure", contexts=len(pipelines))

    def runs(
        self,
        *,
        head_sha: str = "",
        event: str = "",
        workflow: str = "",
        limit: int = 0,
    ) -> tuple[Run, ...]:
        """One Run per pipeline, newest first.

        The pipeline ``source`` maps into the protocol's event
        vocabulary: an API-, trigger-, or web-created pipeline reads
        as ``workflow_dispatch``, a push as ``push``, anything else
        verbatim. The pipeline's ``name`` is the run's workflow: a
        document setting ``workflow: name`` from its typed ``workflow``
        input names a dispatched pipeline after the workflow the
        dispatch asked for, and every other pipeline stays unnamed.
        """
        query = f"&sha={quote(head_sha, safe='')}" if head_sha else ""
        runs: list[Run] = []
        for entry in self._pipelines_newest(query):
            if limit and len(runs) == limit:
                break
            source = str(entry.get("source", ""))
            mapped = _EVENTS.get(source, source)
            if event and mapped != event:
                continue
            # Only a dispatched pipeline carries a workflow's name; an
            # unnamed one may belong to any workflow and is kept.
            name = str(entry.get("name") or "")
            if workflow and name and name.rsplit("/", 1)[-1] != workflow:
                continue
            status, conclusion = _run_state(str(entry.get("status", "")))
            runs.append(
                Run(
                    id=int(entry["id"]),
                    workflow=str(entry.get("name") or ""),
                    head_sha=str(entry.get("sha", "")),
                    event=mapped,
                    status=status,
                    conclusion=conclusion,
                    url=str(entry.get("web_url", "")),
                    # The listing carries the creation only; the start
                    # and the end live on the pipeline's own page.
                    created_at=str(entry.get("created_at") or ""),
                    ref=str(entry.get("ref") or ""),
                )
            )
        runs.sort(key=lambda run: run.id, reverse=True)
        return tuple(runs)

    def _pipeline(self, run: int) -> dict[str, Any]:
        data = self._client.request(f"{self._base}/pipelines/{run}", none_on=(404,))
        if data is None:
            raise ForgeError(f"no pipeline {run} at {self._base}", status=404)
        result: dict[str, Any] = data
        return result

    def _pipeline_jobs(self, run: int) -> list[dict[str, Any]]:
        return self._client.paginate(
            lambda page: (
                self._client.request(
                    f"{self._base}/pipelines/{run}/jobs?page={page}&per_page=50"
                )
                or []
            ),
            subject=f"{self._base}/pipelines/{run}/jobs",
        )

    def _pipeline_bridges(self, run: int) -> list[dict[str, Any]]:
        return self._client.paginate(
            lambda page: (
                self._client.request(
                    f"{self._base}/pipelines/{run}/bridges?page={page}&per_page=50"
                )
                or []
            ),
            subject=f"{self._base}/pipelines/{run}/bridges",
        )

    def _record_bridge(
        self, bridge: Mapping[str, Any], *, child_id: int | None = None
    ) -> Job:
        job = _as_job(bridge)
        reason = job.failure_reason or "none"
        child_note = f" downstream_pipeline={child_id}" if child_id is not None else ""
        self._bridge_logs[job.id] = (
            f"bridge {job.name}: status={bridge.get('status', '')}"
            f" failure_reason={reason}{child_note}\n"
        )
        return job

    def jobs(self, run: int) -> tuple[Job, ...]:
        """Every job of one pipeline, traversing triggered child pipelines."""
        jobs = [_as_job(entry) for entry in self._pipeline_jobs(run)]
        for bridge in self._pipeline_bridges(run):
            downstream = bridge.get("downstream_pipeline")
            child_id = (
                int(downstream["id"])
                if isinstance(downstream, Mapping) and downstream.get("id") is not None
                else None
            )
            if child_id is None:
                jobs.append(self._record_bridge(bridge))
                continue
            child_jobs = [_as_job(entry) for entry in self._pipeline_jobs(child_id)]
            if child_jobs:
                jobs.extend(child_jobs)
            else:
                bridge_job = _as_job(bridge)
                if (
                    bridge_job.status != "completed"
                    or bridge_job.conclusion == "failure"
                ):
                    jobs.append(self._record_bridge(bridge, child_id=child_id))
        return tuple(jobs)

    def job_log(self, job: int) -> str:
        """The raw trace of one job (or diagnostic summary for a surfaced bridge)."""
        if job in self._bridge_logs:
            return self._bridge_logs[job]
        text = self._client.text(f"{self._base}/jobs/{job}/trace")
        return text or ""

    def job_annotations(self, job: int) -> tuple[Annotation, ...]:
        """GitLab CI has no check-run annotations API; read Job.failure_reason."""
        raise Unsupported(
            "gitlab exposes no job annotations API (capability: job_annotations);"
            " read Job.failure_reason instead"
        )

    def rerun(self, run: int, *, failed_only: bool = True) -> None:
        """Retry the pipeline's failed jobs and any failed downstream child pipelines.

        GitLab's retry covers failed and cancelled jobs, which is the
        ``failed_only`` contract; a whole-pipeline re-run under the
        same id does not exist, so ``failed_only=False`` maps to the
        same retry. A live pipeline is refused here, because GitLab
        would accept the retry and the protocol promises a refusal.
        """
        status, _ = _run_state(str(self._pipeline(run).get("status", "")))
        if status != "completed":
            raise ForgeError(
                f"pipeline {run} is still in progress: nothing to re-run yet",
                status=409,
            )
        self._client.request(f"{self._base}/pipelines/{run}/retry", method="POST")
        for bridge in self._pipeline_bridges(run):
            downstream = bridge.get("downstream_pipeline")
            if not isinstance(downstream, Mapping) or downstream.get("id") is None:
                continue
            child_status = str(downstream.get("status", ""))
            if child_status in ("failed", "canceled"):
                child_id = int(downstream["id"])
                self._client.request(
                    f"{self._base}/pipelines/{child_id}/retry", method="POST"
                )

    def cancel_run(self, run: int, *, force: bool = False) -> None:
        """Cancel the pipeline; ``force`` is declined by name.

        GitLab answers 200 when cancelling an already finished
        pipeline, so the terminal probe lives here: the protocol
        promises the refusal.
        """
        if force:
            raise Unsupported(
                "GitLab pipelines have plain cancel only (capability: force_cancel)"
            )
        status, _ = _run_state(str(self._pipeline(run).get("status", "")))
        if status == "completed":
            raise ForgeError(
                f"pipeline {run} is already terminal and cannot be cancelled",
                status=409,
            )
        self._client.request(f"{self._base}/pipelines/{run}/cancel", method="POST")

    def dispatch(
        self, workflow: str, *, ref: str, inputs: Mapping[str, str] | None = None
    ) -> int:
        """Trigger the project's pipeline on *ref*; return the pipeline's id.

        GitLab 18.2+ routes pipelines on typed ``spec: inputs:`` without
        requiring project-level pipeline-variable overrides: *workflow*
        travels as the ``workflow`` input alongside any caller *inputs*
        in the JSON ``inputs`` object. GitLab answers with the pipeline
        it created, so its id comes back.
        """
        pipeline_inputs: dict[str, str] = {"workflow": workflow}
        if inputs:
            pipeline_inputs.update(inputs)
        payload: dict[str, Any] = {"ref": ref, "inputs": pipeline_inputs}
        created = self._client.request(
            f"{self._base}/pipeline",
            method="POST",
            data=payload,
        )
        assert created is not None
        return int(created["id"])


def _as_job(entry: Mapping[str, Any]) -> Job:
    """One job or bridge record from GitLab, normalised."""
    status, conclusion = _run_state(str(entry.get("status", "")))
    return Job(
        id=int(entry["id"]),
        name=str(entry.get("name", "")),
        status=status,
        conclusion=conclusion,
        started_at=str(entry.get("started_at") or ""),
        completed_at=str(entry.get("finished_at") or ""),
        failure_reason=str(entry.get("failure_reason") or ""),
    )


class _GitlabSchedules:
    """The pipeline schedules of one GitLab project, by description.

    A schedule's listing carries no typed inputs; the single read does,
    so every schedule returned is read once more for them. Creating
    and changing a schedule needs the maintainer role.
    """

    def __init__(self, client: JsonClient, base: str) -> None:
        self._client = client
        self._base = base

    def _read(self, schedule_id: int) -> Schedule:
        data = self._client.request(f"{self._base}/pipeline_schedules/{schedule_id}")
        assert data is not None
        return _as_schedule(data)

    def _find(self, description: str) -> dict[str, Any] | None:
        rows = self._client.paginate(
            lambda page: (
                self._client.request(
                    f"{self._base}/pipeline_schedules?page={page}&per_page=50"
                )
                or []
            ),
            subject=f"{self._base}/pipeline_schedules",
        )
        for row in rows:
            if str(row.get("description", "")) == description:
                found: dict[str, Any] = row
                return found
        return None

    def list(self) -> tuple[Schedule, ...]:
        """Every schedule, each read once more for its typed inputs."""
        rows = self._client.paginate(
            lambda page: (
                self._client.request(
                    f"{self._base}/pipeline_schedules?page={page}&per_page=50"
                )
                or []
            ),
            subject=f"{self._base}/pipeline_schedules",
        )
        return tuple(self._read(int(row["id"])) for row in rows)

    def ensure(
        self,
        description: str,
        *,
        ref: str,
        cron: str,
        inputs: Mapping[str, str] | None = None,
    ) -> Schedule:
        """Create or update the schedule described *description*; the schedule."""
        found = self._find(description)
        if found is None:
            payload: dict[str, Any] = {
                "description": description,
                "ref": ref,
                "cron": cron,
                "active": True,
            }
            if inputs:
                payload["inputs"] = [
                    {"name": key, "value": value} for key, value in inputs.items()
                ]
            created = self._client.request(
                f"{self._base}/pipeline_schedules",
                method="POST",
                data=payload,
            )
            assert created is not None
            return self._read(int(created["id"]))
        schedule_id = int(found["id"])
        existing = self._read(schedule_id)
        needs_meta = existing.ref != ref or existing.cron != cron or not existing.active
        input_ops: list[dict[str, Any]] = []
        if inputs is not None:
            current = dict(existing.inputs)
            for key, value in inputs.items():
                if current.get(key) != value:
                    input_ops.append({"name": key, "value": value})
            for key in current:
                if key not in inputs:
                    input_ops.append({"name": key, "destroy": True})
        if not needs_meta and not input_ops:
            return existing
        update: dict[str, Any] = {"ref": ref, "cron": cron, "active": True}
        if input_ops:
            update["inputs"] = input_ops
        self._client.request(
            f"{self._base}/pipeline_schedules/{schedule_id}",
            method="PUT",
            data=update,
        )
        return self._read(schedule_id)

    def delete(self, description: str) -> bool:
        """Delete the schedule described *description*; False when there is none."""
        found = self._find(description)
        if found is None:
            return False
        self._client.request(
            f"{self._base}/pipeline_schedules/{int(found['id'])}", method="DELETE"
        )
        return True


def _as_schedule(data: dict[str, Any]) -> Schedule:
    """One schedule from its GitLab record."""
    inputs = tuple(
        (str(item.get("name", "")), str(item.get("value", "")))
        for item in data.get("inputs") or []
        if isinstance(item, dict)
    )
    return Schedule(
        id=int(data["id"]),
        description=str(data.get("description", "")),
        ref=str(data.get("ref", "")).removeprefix("refs/heads/"),
        cron=str(data.get("cron", "")),
        active=bool(data.get("active", False)),
        inputs=inputs,
    )


class _GitlabReleases:
    """The release operations of one GitLab project."""

    def __init__(self, client: JsonClient, base: str, web_root: str = "") -> None:
        self._client = client
        self._base = base
        self._web_root = web_root or client.api_base.removesuffix("/api/v4")

    def create(
        self, tag: str, *, name: str, body: str = "", prerelease: bool = False
    ) -> Release:
        """Create the release for *tag*; an existing release is refused.

        GitLab has no prerelease flag; the field is carried in the
        record and not expressed on the server.
        """
        data = self._client.request(
            f"{self._base}/releases",
            method="POST",
            data={"tag_name": tag, "name": name, "description": body},
        )
        release = _as_release(data)
        if prerelease:
            release = Release(
                tag=release.tag,
                name=release.name,
                body=release.body,
                prerelease=True,
                url=release.url,
            )
        return release

    def get(self, tag: str) -> Release | None:
        """The release for *tag*, or None; the tag is URL-encoded whole."""
        data = self._client.request(
            f"{self._base}/releases/{quote(tag, safe='')}", none_on=(404,)
        )
        return None if data is None else _as_release(data)

    def list(self) -> tuple[Release, ...]:
        """Every release on this project, paginated."""
        rows = self._client.paginate(
            lambda page: (
                self._client.request(f"{self._base}/releases?per_page=100&page={page}")
                or []
            ),
            subject=f"{self._base}/releases",
            size=100,
        )
        return tuple(_as_release(row) for row in rows)

    def delete(self, tag: str) -> bool:
        """Delete *tag*'s release, leaving the git tag intact."""
        result = self._client.request(
            f"{self._base}/releases/{quote(tag, safe='')}",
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

        GitLab has no release file store: the bytes are uploaded to
        the project, and the release gets a link to them named *name*.
        The content type is the form's, so *content_type* is accepted
        for the protocol and not sent.
        """
        del content_type
        self._released(tag)
        if any(asset.name == name for asset in self.assets(tag)):
            raise ForgeError(
                f"release {tag} already has an asset named {name}: probe with"
                " release.assets before uploading",
                status=409,
            )
        uploaded = self._client.multipart(f"{self._base}/uploads", "file", name, data)
        url = f"{self._web_root}{uploaded.get('full_path', '')}"
        link = self._client.request(
            f"{self._base}/releases/{quote(tag, safe='')}/assets/links",
            method="POST",
            data={"name": name, "url": url, "link_type": "package"},
        )
        return _as_asset(link, size=len(data))

    def assets(self, tag: str) -> tuple[Asset, ...]:
        """The files linked to *tag*'s release."""
        self._released(tag)
        rows = self._client.request(
            f"{self._base}/releases/{quote(tag, safe='')}/assets/links"
        )
        return tuple(_as_asset(row) for row in rows or [])

    def download_asset(self, tag: str, name: str) -> bytes:
        """The bytes behind the release link *name*.

        On GitLab 18.x, project markdown upload web URLs
        (``/-/project/<id>/uploads/<secret>/<file>``) on private projects
        redirect ``PRIVATE-TOKEN`` requests to ``/users/sign_in`` instead of
        serving the file; rewriting them to the authenticated API route
        ``/api/v4/projects/<id>/uploads/<secret>/<file>`` downloads the
        exact bytes.
        """
        for asset in self.assets(tag):
            if asset.name == name:
                url = asset.url
                matched = re.search(
                    r"/-/project/(\d+)/uploads/([^/]+/[^/?#]+)$",
                    url,
                )
                if matched and _origin(url) == _origin(self._client.api_base):
                    project_id, tail = matched.group(1), matched.group(2)
                    url = (
                        f"{self._client.api_base}/projects/{project_id}/uploads/{tail}"
                    )
                return self._client.download(url)
        raise ForgeError(f"release {tag} has no asset named {name}", status=404)

    def _released(self, tag: str) -> Release:
        release = self.get(tag)
        if release is None:
            raise ForgeError(f"tag {tag} has no release", status=404)
        return release


def _as_asset(data: Mapping[str, Any], *, size: int = 0) -> Asset:
    """GitLab's release link JSON, normalised; the size is the caller's."""
    return Asset(
        name=str(data.get("name", "")),
        url=str(data.get("direct_asset_url") or data.get("url") or ""),
        size=size,
    )


def _as_release(data: Mapping[str, Any]) -> Release:
    """GitLab's release JSON, normalised."""
    links = data.get("_links") or {}
    return Release(
        tag=str(data.get("tag_name", "")),
        name=str(data.get("name") or ""),
        body=str(data.get("description") or ""),
        prerelease=False,
        url=str(links.get("self", "")),
    )


#: Resolved at module scope: inside the issues classes the method
#: named `list` shadows the builtin in annotation scope.
_Rows = list[dict[str, Any]]


def _as_issue(data: Mapping[str, Any]) -> Issue:
    """GitLab's issue JSON, normalised; the number is the iid."""
    state: ItemState = "open" if data.get("state") == "opened" else "closed"
    return Issue(
        number=int(data["iid"]),
        title=str(data.get("title", "")),
        body=str(data.get("description") or ""),
        state=state,
        labels=tuple(str(label) for label in (data.get("labels") or [])),
        assignees=tuple(
            str(person.get("username", "")) for person in (data.get("assignees") or [])
        ),
        url=str(data.get("web_url", "")),
    )


def _as_comment(row: Mapping[str, Any]) -> Comment:
    """One comment row, normalised."""
    return Comment(
        author=str((row.get("author") or {}).get("username") or ""),
        created_at=str(row.get("created_at") or ""),
        body=str(row.get("body") or ""),
    )


class _GitlabIssues:
    """The issue operations of one GitLab project."""

    def __init__(self, forge: GitlabForge, client: JsonClient, base: str) -> None:
        self._forge = forge
        self._client = client
        self._base = base

    def _listing(self, query: str, *, state: StateFilter) -> _Rows:
        mapped = {"open": "opened", "closed": "closed", "all": "all"}[state]
        state_query = f"&state={mapped}" if mapped != "all" else ""
        return self._client.paginate(
            lambda page: (
                self._client.request(
                    f"{self._base}/issues?page={page}&per_page=50{state_query}{query}"
                )
                or []
            ),
            subject=f"{self._base}/issues",
        )

    def _user_id(self, username: str) -> int:
        matches = self._client.request(f"/users?username={quote(username)}")
        for entry in matches or []:
            if entry.get("username") == username:
                return int(entry["id"])
        raise ForgeError(f"no user named {username} on this GitLab")

    def create(
        self,
        title: str,
        *,
        body: str = "",
        labels: tuple[str, ...] = (),
        assignee: str = "",
    ) -> Issue:
        """Open an issue; the assignee username resolves to an id here."""
        payload: dict[str, Any] = {
            "title": title,
            "description": body,
            "labels": ",".join(labels),
        }
        if assignee:
            payload["assignee_ids"] = [self._user_id(assignee)]
        data = self._client.request(f"{self._base}/issues", method="POST", data=payload)
        return _as_issue(data)

    def get(self, number: int) -> Issue | None:
        """The issue *number* (its iid), body included, or None."""
        data = self._client.request(f"{self._base}/issues/{number}", none_on=(404,))
        return None if data is None else _as_issue(data)

    def update(self, number: int, *, title: str = "", body: str = "") -> None:
        """Rewrite the provided fields of issue *number* (its iid)."""
        data: dict[str, Any] = {}
        if title:
            data["title"] = title
        if body:
            data["description"] = body
        if not data:
            return
        self._client.request(f"{self._base}/issues/{number}", method="PUT", data=data)

    def list(self, *, state: StateFilter = "open") -> tuple[Issue, ...]:
        """The project's issues in *state*, oldest first."""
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
        over the complete listing, as every backend does, so the
        answer does not depend on a search index's freshness.
        """
        query = f"&labels={quote(','.join(labels))}" if labels else ""
        issues = [
            _as_issue(raw)
            for raw in self._listing(query, state=state)
            if text in str(raw.get("title", ""))
            or text in str(raw.get("description") or "")
        ]
        issues.sort(key=lambda issue: issue.number)
        return tuple(issues)

    def _assignee_ids(self, number: int) -> tuple[int, ...]:
        """The issue's current assignees, as GitLab user ids.

        A tuple, because inside this class ``list`` names the issue
        listing, not the builtin.
        """
        data = self._client.request(f"{self._base}/issues/{number}")
        return tuple(
            int(person["id"])
            for person in (data or {}).get("assignees") or []
            if person.get("id") is not None
        )

    def assign(self, number: int, assignee: str) -> None:
        """Add *assignee* to the issue's assignees.

        GitLab's PUT replaces the whole list, so the add is a
        read-modify-write over the current assignee ids: two adds
        racing can lose one. The free tier keeps one assignee and
        silently drops the rest; the caller's policy limit is what
        makes both honest.
        """
        if self.get(number) is None:
            raise ForgeError(f"no issue {number} at {self._base}", status=404)
        ids = self._assignee_ids(number)
        wanted = self._user_id(assignee)
        if wanted not in ids:
            ids = (*ids, wanted)
        self._client.request(
            f"{self._base}/issues/{number}",
            method="PUT",
            data={"assignee_ids": list(ids)},
        )

    def unassign(self, number: int) -> None:
        """Remove the authenticated user from the issue's assignees."""
        if self.get(number) is None:
            raise ForgeError(f"no issue {number} at {self._base}", status=404)
        ids = self._assignee_ids(number)
        mine = self._user_id(self._forge.whoami())
        if mine not in ids:
            return
        # 0 is GitLab's documented clear-all sentinel; an empty list
        # is ignored by some versions, which would leave the caller
        # assigned while reporting success.
        self._client.request(
            f"{self._base}/issues/{number}",
            method="PUT",
            data={"assignee_ids": [i for i in ids if i != mine] or [0]},
        )

    def close(self, number: int) -> None:
        """Close issue *number*; a closed issue stays closed.

        ``state_event=close`` on an already-closed issue is refused
        by GitLab, so the current state gates the write.
        """
        issue = self.get(number)
        if issue is None:
            raise ForgeError(f"no issue {number} at {self._base}", status=404)
        if issue.state == "closed":
            return
        self._client.request(
            f"{self._base}/issues/{number}",
            method="PUT",
            data={"state_event": "close"},
        )

    def reopen(self, number: int) -> None:
        """Reopen issue *number*; an open issue stays open.

        ``state_event=reopen`` on an open issue is refused by GitLab,
        so the current state gates the write.
        """
        issue = self.get(number)
        if issue is None:
            raise ForgeError(f"no issue {number} at {self._base}", status=404)
        if issue.state == "open":
            return
        self._client.request(
            f"{self._base}/issues/{number}",
            method="PUT",
            data={"state_event": "reopen"},
        )

    def assigned_to_me(self) -> tuple[Issue, ...]:
        """The open issues assigned to the token's user."""
        return tuple(
            _as_issue(raw)
            for raw in self._listing("&scope=assigned_to_me", state="open")
        )

    def comment(self, number: int, body: str) -> None:
        """Post *body* as a note on issue *number*."""
        self._client.request(
            f"{self._base}/issues/{number}/notes",
            method="POST",
            data={"body": body},
        )

    def comments(self, number: int) -> tuple[Comment, ...]:
        """The issue's notes people wrote, oldest first; system notes are left out."""
        if self.get(number) is None:
            raise ForgeError(f"no issue {number} at {self._base}", status=404)
        rows = self._client.paginate(
            lambda page: (
                self._client.request(
                    f"{self._base}/issues/{number}/notes?sort=asc&order_by=created_at"
                    f"&page={page}&per_page=100"
                )
                or []
            ),
            subject=f"{self._base}/issues/{number}/notes",
        )
        return tuple(_as_comment(row) for row in rows if not row.get("system"))


class _GitlabVariables:
    """The plaintext CI variable operations of one GitLab project.

    Variables written here are non-masked and non-protected so merge
    request pipelines can read them directly.
    """

    def __init__(self, client: JsonClient, base: str) -> None:
        self._client = client
        self._base = base

    def get(self, name: str) -> str | None:
        """Read project CI variable *name*, or None when absent (404)."""
        data = self._client.request(
            f"{self._base}/variables/{quote(name, safe='')}", none_on=(404,)
        )
        if data is None:
            return None
        return str(data.get("value", ""))

    def set(self, name: str, value: str) -> None:
        """Create or update a plain non-masked, non-protected project variable."""
        encoded = quote(name, safe="")
        exists = self._client.request(
            f"{self._base}/variables/{encoded}", none_on=(404,)
        )
        body: dict[str, object] = {
            "key": name,
            "value": value,
            "masked": False,
            "protected": False,
        }
        if exists is None:
            self._client.request(f"{self._base}/variables", method="POST", data=body)
        else:
            self._client.request(
                f"{self._base}/variables/{encoded}", method="PUT", data=body
            )

    def delete(self, name: str) -> None:
        """Delete project CI variable *name*; 404 is a no-op."""
        self._client.request(
            f"{self._base}/variables/{quote(name, safe='')}",
            method="DELETE",
            none_on=(404,),
        )
