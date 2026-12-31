"""The GitHub backend: livery.forge.Forge over REST v3 plus one GraphQL pair.

REST carries everything except auto-merge, which GitHub exposes only
as the GraphQL mutations ``enablePullRequestAutoMerge`` and
``disablePullRequestAutoMerge``.

Construction and the token rule: livery.forge.GithubForge.connect
resolves the server once (github.com unless a GitHub Enterprise URL is
given) and the token as ``GITHUB_TOKEN`` first, then ``gh auth token``,
so a machine with a signed-in gh CLI needs no configuration. The token
belongs to the resolved host and no other.

Capabilities: ``auto_merge``, ``force_cancel``, ``required_contexts``,
``schedule_events``, ``min_approvals``, ``pages_config``, and
``job_annotations`` are supported.
``ci_secrets`` depends on the
``github-secrets`` extra: the secrets API demands sealed-box
encryption (libsodium), which PyNaCl provides and the standard
library cannot, so ``livery-forge[github-secrets]`` turns the
capability on and a bare install declines it by name. The import is
lazy; nothing outside the secrets path ever loads it.
"""

from __future__ import annotations

import base64
import importlib
import importlib.util
import os
import subprocess
import time
from collections.abc import Callable, Iterator, Mapping
from itertools import islice
from types import TracebackType
from typing import Any, Self
from urllib.parse import quote, urlsplit

from livery.forge._errors import ForgeError, Unsupported, refuse_unknown_labels
from livery.forge._http import PAGE_CAP, JsonClient, Opener, latest_timestamp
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
    AnnotationLevel,
    Asset,
    Capability,
    CheckState,
    Codeowners,
    CodeownersEntry,
    CombinedStatus,
    Comment,
    Conclusion,
    EnvironmentConfig,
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

_CONCLUSIONS: dict[str, Conclusion] = {
    "success": "success",
    "failure": "failure",
    "cancelled": "cancelled",
    "skipped": "skipped",
    "neutral": "skipped",
}

_ANNOTATION_LEVELS: dict[str, AnnotationLevel] = {
    "notice": "notice",
    "warning": "warning",
    "failure": "failure",
}


def _run_state(raw_status: str, raw_conclusion: str) -> tuple[RunStatus, Conclusion]:
    """GitHub's run or job status pair, normalised to the protocol's.

    Terminal words outside the protocol's vocabulary (timed_out,
    action_required, stale) read as failure: the run is over and it is
    not green.
    """
    if raw_status == "completed":
        return ("completed", _CONCLUSIONS.get(raw_conclusion, "failure"))
    if raw_status == "in_progress":
        return ("running", "")
    return ("queued", "")


def _resolve_token(host: str = "") -> str:
    """Resolve a token scoped to *host* without leaking ``GITHUB_TOKEN`` to GHE.

    For ``github.com`` (or empty *host*), checks ``GITHUB_TOKEN`` then
    ``gh auth token``. For any GitHub Enterprise host, checks
    ``GITHUB_ENTERPRISE_TOKEN`` then ``gh auth token --hostname <host>`` and
    never reads ``GITHUB_TOKEN``.
    """
    cleaned = host.strip().lower()
    is_enterprise = bool(cleaned and cleaned != "github.com")
    if is_enterprise:
        token = os.environ.get("GITHUB_ENTERPRISE_TOKEN", "")
        gh_cmd = ["gh", "auth", "token", "--hostname", cleaned]
    else:
        token = os.environ.get("GITHUB_TOKEN", "")
        gh_cmd = ["gh", "auth", "token"]
    if token:
        return token
    try:
        # cwd and env are stated deliberately: the call is
        # directory-independent and inherits the caller's world, and
        # a task runner that guards ambient subprocess state (footman
        # does) treats explicit arguments as the author's intent.
        result = subprocess.run(
            gh_cmd,
            capture_output=True,
            text=True,
            check=False,
            cwd=os.getcwd(),
            env=dict(os.environ),
        )
    except OSError:
        return ""
    return result.stdout.strip() if result.returncode == 0 else ""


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
                started_at=str(entry.get("started_at") or ""),
                completed_at=str(entry.get("completed_at") or ""),
            )
        )
    return tuple(steps)


def _job_from_entry(entry: dict[str, Any]) -> Job:
    """One GitHub Actions job payload parsed into the protocol's ``Job``."""
    status, conclusion = _run_state(
        str(entry.get("status", "")), str(entry.get("conclusion") or "")
    )
    return Job(
        id=int(entry["id"]),
        name=str(entry.get("name", "")),
        status=status,
        conclusion=conclusion,
        started_at=str(entry.get("started_at") or ""),
        completed_at=str(entry.get("completed_at") or ""),
        steps=_steps(entry.get("steps") or []),
    )


def _paginate_wrapped(
    client: JsonClient,
    endpoint: str,
    *,
    key: str,
    subject: str,
    per_page: int = 100,
    none_on: tuple[int, ...] = (),
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Collect every page of a GitHub wrapped-array endpoint, raising on truncation.

    Walks ``page=1..PAGE_CAP`` asking for *per_page* items per page and reads the
    list under *key* from each JSON object response. Returns ``(items, first_page)``
    where ``first_page`` is the parsed dict of page 1 (or ``{}`` when page 1
    answered a status in *none_on*).

    Stops once ``total_count`` is satisfied (when reported) or a page is shorter
    than *per_page* (when ``total_count`` is absent). Raises
    `livery.forge.ForgeError` if ``PAGE_CAP`` is exhausted while more entries
    remain or if the server stops early with fewer entries than ``total_count``.
    """
    sep = "&" if "?" in endpoint else "?"
    items: list[dict[str, Any]] = []
    first_page: dict[str, Any] = {}
    expected_total: int | None = None
    finished = False
    for page in range(1, PAGE_CAP + 1):
        data = client.request(
            f"{endpoint}{sep}per_page={per_page}&page={page}",
            none_on=none_on if page == 1 else (),
        )
        if not isinstance(data, dict):
            finished = True
            break
        if page == 1:
            first_page = data
        raw_total = data.get("total_count")
        if isinstance(raw_total, int) and not isinstance(raw_total, bool):
            expected_total = raw_total
        raw_batch = data.get(key)
        batch = raw_batch if isinstance(raw_batch, list) else []
        items.extend(entry for entry in batch if isinstance(entry, dict))
        if not batch:
            finished = True
            break
        if expected_total is not None:
            if len(items) >= expected_total:
                finished = True
                break
        elif len(batch) < per_page:
            finished = True
            break
    if not finished:
        raise ForgeError(
            f"scanned {len(items)} entries of {subject} across {PAGE_CAP} pages"
            " and the server has more: reporting a truncated listing would be a"
            " guess. Narrow the query."
        )
    if expected_total is not None and len(items) < expected_total:
        raise ForgeError(
            f"{subject} returned {len(items)} of {expected_total} entries:"
            " refusing a truncated listing"
        )
    return items, first_page


def _dedupe_check_runs(check_runs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Keep only the newest check run (highest ``id``) per non-empty ``name``.

    GitHub's ``/commits/{sha}/check-runs`` returns earlier workflow attempts
    alongside re-runs (#1705). A newer attempt of the same check name carries a
    higher check-run ``id`` and supersedes earlier attempts; anonymous or
    id-less entries remain distinct.
    """
    newest_by_name: dict[str, tuple[int, int, dict[str, Any]]] = {}
    passthrough: list[tuple[int, dict[str, Any]]] = []
    for index, run in enumerate(check_runs):
        name = str(run.get("name") or "")
        raw_id = run.get("id")
        if name and isinstance(raw_id, int) and not isinstance(raw_id, bool):
            existing = newest_by_name.get(name)
            if existing is None or (raw_id, index) > (existing[0], existing[1]):
                newest_by_name[name] = (raw_id, index, run)
        else:
            passthrough.append((index, run))
    ordered = [
        (index, run) for _raw_id, index, run in newest_by_name.values()
    ] + passthrough
    ordered.sort(key=lambda pair: pair[0])
    return [run for _index, run in ordered]


def _job_looks_stale(job: Job) -> bool:
    """Whether a listed GitHub job reports non-completed after ``Complete job`` ended.

    GitHub's ``/actions/runs/{run}/jobs`` listing can serve a stale replica
    snapshot where a finished job still reports ``status: "in_progress"``
    even though its ``Complete job`` step already carries a ``completed_at``
    timestamp. Re-reading that job by id hits the single-job endpoint
    without touching genuinely running jobs.
    """
    if job.status == "completed":
        return False
    return any(
        step.name == "Complete job" and bool(step.completed_at) for step in job.steps
    )


class GithubForge:
    """One GitHub server, spoken to through livery.forge.Forge's verbs.

    Build with livery.forge.GithubForge.connect; the constructor takes
    the resolved values and applies no environment fallbacks.

    Args:
        api_base: The API root: ``https://api.github.com``, or a
            GitHub Enterprise server's ``<url>/api/v3``.
        token: The token sent on every request.
        opener: The network seam; the redirect-refusing default when
            omitted.
    """

    def __init__(
        self,
        api_base: str,
        *,
        token: str,
        opener: Opener | None = None,
        token_provider: Callable[[], str] | None = None,
        bot_login: str = "",
    ) -> None:
        """Bind the client to *api_base* with *token* or a live *token_provider*."""
        base_headers = {
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        }
        self._token = token
        self._token_provider = token_provider
        self._bot_login = bot_login.strip()
        if token_provider is not None:

            def _dynamic_headers() -> dict[str, str]:
                current = token_provider()
                self._token = current
                hdrs = dict(base_headers)
                if current:
                    hdrs["Authorization"] = f"Bearer {current}"
                return hdrs

            self._client = JsonClient(api_base, headers=_dynamic_headers, opener=opener)
        else:
            headers = dict(base_headers)
            if token:
                headers["Authorization"] = f"Bearer {token}"
            self._client = JsonClient(api_base, headers=headers, opener=opener)
        self._opener = opener
        # github.com's API lives on its own host; an Enterprise server
        # serves the API under /api/v3 on the web host.
        stripped = api_base.rstrip("/")
        if stripped == "https://api.github.com":
            self._web_root = "https://github.com"
        else:
            self._web_root = stripped.removesuffix("/api/v3")

    @property
    def token(self) -> str:
        """The credential this connection authenticates with; empty when anonymous."""
        if self._token_provider is not None:
            self._token = self._token_provider()
        return self._token

    @classmethod
    def connect(
        cls,
        *,
        url: str = "",
        token: str | None = None,
        opener: Opener | None = None,
    ) -> GithubForge:
        """The server, resolved once, never inferred from ambient state.

        github.com unless *url* names a GitHub Enterprise server (its
        API is at ``<url>/api/v3``). *token* resolves as
        ``GITHUB_TOKEN`` first, then ``gh auth token`` for github.com, or
        ``GITHUB_ENTERPRISE_TOKEN`` / ``gh auth token --hostname <host>``
        for GitHub Enterprise (never sending ``GITHUB_TOKEN`` to GHE);
        nothing found raises, because an unauthenticated write fails
        later and further from the cause. Pass ``token=""`` to read
        anonymously on purpose.
        """
        web = (url or "https://github.com").rstrip("/")
        host = (urlsplit(web).hostname or "").lower()
        if web in ("https://github.com", "http://github.com") or host == "github.com":
            api = "https://api.github.com"
            is_enterprise = False
        else:
            api = f"{web}/api/v3"
            is_enterprise = True
        resolved = _resolve_token(host) if token is None else token
        if token is None and not resolved:
            if is_enterprise:
                raise ForgeError(
                    f"no GitHub Enterprise credential for {host}:"
                    " set GITHUB_ENTERPRISE_TOKEN or sign in with"
                    f" `gh auth login --hostname {host}`"
                )
            raise ForgeError(
                "no GitHub credential: set GITHUB_TOKEN or sign in with `gh auth login`"
            )
        return cls(api, token=resolved, opener=opener)

    @classmethod
    def connect_app(
        cls,
        app_id: int,
        private_key_pem: str,
        *,
        owner: str,
        repo: str = "",
        role: str = "automation",
        url: str = "",
        opener: Opener | None = None,
        clock: Callable[[], float] = time.time,
    ) -> GithubForge:
        """Connect using a GitHub App installation token narrowed to *role*.

        Mints a short-lived installation token scoped to *owner* (and *repo*
        for non-``org`` roles) with the permissions of *role* via
        `livery.forge.GithubAppAuth`, and attaches an auto-refreshing header
        provider so long-running processes seamlessly cross the 1-hour expiry.
        """
        from typing import cast

        from livery.forge._github_app import (
            GithubAppAuth,
            IdentityRole,
            _api_and_web_roots,
        )

        auth = GithubAppAuth(
            app_id, private_key_pem, url=url, opener=opener, clock=clock
        )
        typed_role = cast("IdentityRole", role)
        # Mint eagerly so misconfigured App IDs or missing installations fail fast.
        minted = auth.mint_token(owner, repo, role=typed_role)
        api_base, _web_root = _api_and_web_roots(url)
        return cls(
            api_base,
            token=minted.token,
            opener=opener,
            token_provider=lambda: auth.mint_token(owner, repo, role=typed_role).token,
            bot_login=minted.bot_login,
        )

    def whoami(self) -> str:
        """The authenticated user's (or GitHub App bot's) login name."""
        if self._bot_login:
            return self._bot_login
        try:
            data = self._client.request("/user")
        except ForgeError as error:
            if error.status == 403 and "Resource not accessible by integration" in str(
                error
            ):
                return "github-actions[bot]"
            raise
        return str(data.get("login", ""))

    def server_version(self) -> str:
        """The Enterprise version from ``GET /meta``, or ``github.com``.

        github.com carries no version; the constant string satisfies
        the protocol's non-empty answer and names the host class.
        """
        data = self._client.request("/meta")
        return str(data.get("installed_version") or "github.com")

    def registry_url(self, kind: RegistryKind, owner: str) -> str:
        """GitHub hosts container (ghcr.io) and npm registries on github.com.

        ``container`` / ``oci`` answers the ghcr prefix on github.com, and
        ``npm`` answers ``https://npm.pkg.github.com`` (an enterprise install's
        registry host is not derivable from the API base, so it declines there
        too, and the contract's own declaration is the path).
        """
        cleaned = kind.strip().lower()
        if cleaned in ("container", "oci"):
            if self._web_root == "https://github.com":
                return f"ghcr.io/{owner}"
            raise Unsupported(
                f"github hosts no {kind} registry"
                " (an enterprise install's registry host is not derivable;"
                " declare it in the contract)"
            )
        if cleaned == "npm" and self._web_root == "https://github.com":
            return "https://npm.pkg.github.com"
        raise Unsupported(f"github hosts no {kind} registry")

    def supports(self, capability: Capability) -> bool:
        """Honest per-install: ``ci_secrets`` needs the extra installed."""
        if capability == "ci_secrets":
            return importlib.util.find_spec("nacl") is not None
        return capability in (
            "auto_merge",
            "force_cancel",
            "required_contexts",
            "scoped_secrets",
            "schedule_events",
            "min_approvals",
            "dismiss_stale_reviews",
            "pages_config",
            "job_annotations",
            "runner_tokens",
        )

    @property
    def admin(self) -> Admin:
        """The administrative operations for this GitHub server."""
        return _GithubAdmin(self._client)

    def repository(self, owner: str, name: str) -> Repository:
        """The view onto one repository. Cheap, no network."""
        return _GithubRepository(self, self._client, owner, name)

    def members(self, owner: str) -> tuple[str, ...]:
        """The org's member logins; a user namespace is its one login."""
        try:
            rows = self._client.paginate(
                lambda page: self._client.request(
                    f"/orgs/{quote(owner)}/members?per_page=100&page={page}"
                ),
                subject=f"/orgs/{owner}/members",
            )
        except ForgeError as error:
            if error.status == 404:
                return (owner,)
            raise
        return tuple(sorted(str(row.get("login", "")) for row in rows))

    def teams(self, owner: str) -> tuple[str, ...]:
        """The org's team slugs; a user namespace has none."""
        try:
            rows = self._client.paginate(
                lambda page: self._client.request(
                    f"/orgs/{quote(owner)}/teams?per_page=100&page={page}"
                ),
                subject=f"/orgs/{owner}/teams",
            )
        except ForgeError as error:
            if error.status == 404:
                return ()
            raise
        return tuple(sorted(str(row.get("slug", "")) for row in rows))

    def codeowners(self, entries: tuple[CodeownersEntry, ...]) -> Codeowners:
        """GitHub's dialect: ``.github/CODEOWNERS``, ``@owner`` lines.

        A per-path approval count has no spelling here; protection
        approximates it repository-wide, and the note says so. The
        highest declared count is still rendered as a leading comment
        so lowering or raising ``approvals`` forces a CODEOWNERS diff.
        """
        if not entries:
            return Codeowners(path=".github/CODEOWNERS", content="", notes=())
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
                    " GitHub expresses one repository-wide count through"
                    " protection, not per path"
                )
        return Codeowners(
            path=".github/CODEOWNERS",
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
        requires.
        """
        body = {
            "name": name,
            "private": private,
            "description": description,
            "auto_init": True,
        }
        if owner == self.whoami():
            self._client.request("/user/repos", method="POST", data=body)
        else:
            self._client.request(
                f"/orgs/{quote(owner)}/repos", method="POST", data=body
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

        The token needs the ``delete_repo`` scope; a 403 quotes
        GitHub's refusal verbatim.
        """
        self._client.request(
            f"/repos/{quote(owner)}/{quote(name)}", method="DELETE", none_on=(404,)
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

    def graphql(self, query: str, variables: dict[str, Any]) -> dict[str, Any]:
        """One GraphQL call; errors raise with GitHub's words verbatim.

        GraphQL failures answer 200 with an ``errors`` array, so the
        HTTP layer cannot see them; this is where they become
        livery.forge.ForgeError.
        """
        data = self._client.request(
            "/graphql", method="POST", data={"query": query, "variables": variables}
        )
        errors = data.get("errors") or []
        if errors:
            said = "; ".join(str(e.get("message", "")) for e in errors)
            raise ForgeError(
                f"GraphQL refused: {said}",
                method="POST",
                endpoint="/graphql",
                detail=said,
            )
        result: dict[str, Any] = data.get("data") or {}
        return result


class _GithubAdmin:
    """Administrative operations against GitHub's REST v3 API."""

    def __init__(self, client: JsonClient) -> None:
        self._client = client

    def ensure_org(self, name: str, *, visibility: str = "public") -> None:
        del name, visibility
        raise Unsupported(
            "github declines admin_orgs: organisations cannot be created through"
            " the REST API"
        )

    def ensure_user(
        self,
        username: str,
        email: str,
        password: str,
        *,
        admin: bool = False,
    ) -> None:
        del username, email, password, admin
        raise Unsupported(
            "github declines admin_users: user accounts cannot be created through"
            " the REST API"
        )

    def ensure_org_member(self, org: str, username: str) -> None:
        del org, username
        raise Unsupported(
            "github declines admin_users: organisation members cannot be seeded"
            " directly without an invitation through the REST API"
        )

    def create_token(
        self,
        username: str,
        name: str,
        *,
        scopes: tuple[str, ...] = (),
    ) -> str:
        del username, name, scopes
        raise Unsupported(
            "github declines admin_users: personal access tokens cannot be minted"
            " through the REST API"
        )

    def runner_registration_token(
        self,
        *,
        owner: str = "",
        repo: str = "",
    ) -> str:
        if not owner:
            raise Unsupported(
                "github runner registration tokens require an owner (org or repo scope)"
            )
        if repo:
            endpoint = (
                f"/repos/{quote(owner)}/{quote(repo)}"
                "/actions/runners/registration-token"
            )
        else:
            endpoint = f"/orgs/{quote(owner)}/actions/runners/registration-token"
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
        del owner, name, source_url, auth_token, private, description
        raise Unsupported(
            "github declines repo_import: GitHub retired its Source Import API"
        )

    def list_packages(
        self,
        owner: str,
        *,
        kind: RegistryKind = "python",
        repo: str = "",
    ) -> tuple[PackageVersion, ...]:
        del owner, kind, repo
        raise Unsupported(
            "github declines package_delete: GitHub Packages registry deletion is"
            " not supported"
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
        del owner, kind, name, version, repo
        raise Unsupported(
            "github declines package_delete: GitHub Packages registry deletion is"
            " not supported"
        )


class _GithubRepository:
    """The livery.forge.Repository view onto one GitHub repository."""

    def __init__(
        self, forge: GithubForge, client: JsonClient, owner: str, name: str
    ) -> None:
        self._owner = owner
        self._name = name
        self._forge = forge
        self._client = client
        self._base = f"/repos/{quote(owner)}/{quote(name)}"
        self.pr: PullRequests = _GithubPullRequests(forge, client, self._base, owner)
        self.checks: Checks = _GithubChecks(forge, client, self._base)
        self.issue: Issues = _GithubIssues(forge, client, self._base)
        self.release: Releases = _GithubReleases(client, self._base)
        self.schedule: Schedules = DeclinedSchedules("github")
        self.variables: Variables = _GithubVariables(client, self._base)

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
        """Enable Pages with *build_type*; idempotent drift repair."""
        current = self._client.request(f"{self._base}/pages", none_on=(404,))
        if current is None:
            self._client.request(
                f"{self._base}/pages",
                method="POST",
                data={"build_type": build_type},
            )
            return
        if str(current.get("build_type", "")) != build_type:
            self._client.request(
                f"{self._base}/pages",
                method="PUT",
                data={"build_type": build_type},
            )

    def _protect_tags(self, patterns: tuple[str, ...]) -> None:
        """Protect *patterns* through one tag ruleset, idempotently.

        Deletion, update, and non-fast-forward moves are blocked for
        everyone; creation stays open, which is where the release
        train pushes. The ruleset is found by its name and updated
        in place when the patterns change.
        """
        payload = {
            "name": "workshop-protected-tags",
            "target": "tag",
            "enforcement": "active",
            "conditions": {
                "ref_name": {
                    "include": [f"refs/tags/{p}" for p in patterns],
                    "exclude": [],
                }
            },
            "rules": [
                {"type": "deletion"},
                {"type": "update"},
                {"type": "non_fast_forward"},
            ],
        }
        existing = self._client.paginate(
            lambda page: (
                self._client.request(f"{self._base}/rulesets?per_page=100&page={page}")
                or []
            ),
            subject=f"{self._base}/rulesets",
            size=100,
        )
        found = next(
            (
                entry
                for entry in existing
                if isinstance(entry, dict)
                and entry.get("name") == "workshop-protected-tags"
            ),
            None,
        )
        if found is None:
            self._client.request(f"{self._base}/rulesets", method="POST", data=payload)
        else:
            self._client.request(
                f"{self._base}/rulesets/{found['id']}", method="PUT", data=payload
            )

    def configure(self, config: RepoConfig) -> None:
        """Assert the stated settings; every step probes before acting."""
        patch: dict[str, Any] = {}
        if config.default_branch is not None:
            patch["default_branch"] = config.default_branch
        if config.squash_only is not None and config.squash_only:
            patch.update(
                allow_squash_merge=True,
                allow_merge_commit=False,
                allow_rebase_merge=False,
            )
        if config.delete_branch_on_merge is not None:
            patch["delete_branch_on_merge"] = config.delete_branch_on_merge
        if config.allow_auto_merge is not None:
            patch["allow_auto_merge"] = config.allow_auto_merge
        if patch:
            self._client.request(self._base, method="PATCH", data=patch)
        if (
            config.required_contexts is not None
            or config.min_approvals is not None
            or config.require_codeowner_review is not None
            or config.dismiss_stale_reviews is not None
            or config.block_on_outdated is not None
        ):
            self._protect_default_branch(config)
        if config.protected_tag_patterns is not None:
            self._protect_tags(config.protected_tag_patterns)
        if config.secrets is not None:
            if importlib.util.find_spec("nacl") is None:
                raise Unsupported(
                    "storing CI secrets on GitHub needs sealed-box encryption"
                    " (capability: ci_secrets): install"
                    " livery-forge[github-secrets]"
                )
            self._put_secrets(config.secrets)
        if config.environments is not None:
            self._ensure_environments(config.environments)
        if config.environment_secrets is not None:
            if importlib.util.find_spec("nacl") is None:
                raise Unsupported(
                    "storing CI secrets on GitHub needs sealed-box encryption"
                    " (capability: ci_secrets): install"
                    " livery-forge[github-secrets]"
                )
            self._put_environment_secrets(config.environment_secrets)
        if config.variables is not None:
            for key, value in config.variables.items():
                exists = self._client.request(
                    f"{self._base}/actions/variables/{quote(key)}", none_on=(404,)
                )
                if exists is None:
                    self._client.request(
                        f"{self._base}/actions/variables",
                        method="POST",
                        data={"name": key, "value": value},
                    )
                else:
                    self._client.request(
                        f"{self._base}/actions/variables/{quote(key)}",
                        method="PATCH",
                        data={"name": key, "value": value},
                    )
        if config.labels is not None:
            self._ensure_labels(config.labels)

    def _put_secrets(self, secrets: Mapping[str, str]) -> None:
        """Seal each value to the repository's public key and store it."""
        nacl_public = importlib.import_module("nacl.public")
        key_data = self._client.request(f"{self._base}/actions/secrets/public-key")
        public_key = nacl_public.PublicKey(base64.b64decode(str(key_data["key"])))
        box = nacl_public.SealedBox(public_key)
        for name, value in secrets.items():
            sealed = box.encrypt(value.encode())
            self._client.request(
                f"{self._base}/actions/secrets/{quote(name)}",
                method="PUT",
                data={
                    "encrypted_value": base64.b64encode(sealed).decode(),
                    "key_id": str(key_data["key_id"]),
                },
            )

    def _ensure_environments(self, environments: tuple[EnvironmentConfig, ...]) -> None:
        """Create or update each deployment environment and its branch policy."""
        for env in environments:
            policy = (
                {"protected_branches": True, "custom_branch_policies": False}
                if env.protected_branches_only
                else None
            )
            self._client.request(
                f"{self._base}/environments/{quote(env.name, safe='')}",
                method="PUT",
                data={"deployment_branch_policy": policy},
            )

    def _put_environment_secrets(
        self, env_secrets: Mapping[str, Mapping[str, str]]
    ) -> None:
        """Seal each value to its environment's public key and store it."""
        nacl_public = importlib.import_module("nacl.public")
        for env_name, secrets in env_secrets.items():
            encoded_env = quote(env_name, safe="")
            key_data = self._client.request(
                f"{self._base}/environments/{encoded_env}/secrets/public-key"
            )
            public_key = nacl_public.PublicKey(base64.b64decode(str(key_data["key"])))
            box = nacl_public.SealedBox(public_key)
            for name, value in secrets.items():
                sealed = box.encrypt(value.encode())
                self._client.request(
                    f"{self._base}/environments/{encoded_env}/secrets/{quote(name)}",
                    method="PUT",
                    data={
                        "encrypted_value": base64.b64encode(sealed).decode(),
                        "key_id": str(key_data["key_id"]),
                    },
                )

    def _protect_default_branch(self, config: RepoConfig) -> None:
        """Apply the protection half of *config* as one rule.

        GitHub's protection PUT replaces the whole rule, so the
        pieces the caller did not state are read back and preserved.
        Admins are always bound (``enforce_admins``): a protection
        that exempts admins is a bypass nobody reviewed, and the
        one case that would want it (automating the base-CI nudge)
        is an explicit future ruling, never a default.
        """
        info = self._forge.get_repo(self._owner, self._name)
        if info is None:
            raise ForgeError(f"{self._owner}/{self._name} does not exist")
        current = self.protection(info.default_branch)
        contexts = (
            config.required_contexts
            if config.required_contexts is not None
            else (current.required_contexts if current else ())
        )
        approvals = (
            config.min_approvals
            if config.min_approvals is not None
            else (current.required_approvals if current else 0)
        )
        codeowner = (
            config.require_codeowner_review
            if config.require_codeowner_review is not None
            else bool(current.require_codeowner_review)
            if current
            else False
        )
        dismiss = (
            config.dismiss_stale_reviews
            if config.dismiss_stale_reviews is not None
            else (current.dismiss_stale_reviews if current else False)
        )
        reviews: dict[str, Any] | None = None
        if (
            approvals
            or codeowner
            or dismiss
            or config.dismiss_stale_reviews is not None
            or (current is not None and current.block_on_rejected)
        ):
            reviews = {
                "required_approving_review_count": approvals,
                "require_code_owner_reviews": codeowner,
            }
            if config.dismiss_stale_reviews is not None or dismiss:
                reviews["dismiss_stale_reviews"] = dismiss
        strict = (
            config.block_on_outdated
            if config.block_on_outdated is not None
            else (current.block_on_outdated if current else False)
        )
        # restrictions and the review settings this protocol does not
        # model are cleared by the whole-rule PUT; strict
        # (block_on_outdated) is applied when stated and preserved
        # otherwise, like the rest.
        self._client.request(
            f"{self._base}/branches/{quote(info.default_branch, safe='')}/protection",
            method="PUT",
            data={
                "required_status_checks": {
                    "strict": strict,
                    "contexts": list(contexts),
                },
                "enforce_admins": True,
                "required_pull_request_reviews": reviews,
                "restrictions": None,
            },
        )

    def _ensure_labels(self, labels: tuple[Label, ...]) -> None:
        """Create or update each label by name; none are ever deleted."""
        existing = _label_names(self._client, self._base)
        for label in labels:
            body = {
                "name": label.name,
                "color": label.color.lstrip("#"),
                "description": label.description,
            }
            if label.name in existing:
                self._client.request(
                    f"{self._base}/labels/{quote(label.name)}",
                    method="PATCH",
                    data=body,
                )
            else:
                self._client.request(f"{self._base}/labels", method="POST", data=body)

    def tags(self, prefix: str = "") -> tuple[str, ...]:
        """Every tag name, or every one starting with *prefix*, in one request.

        GitHub's matching refs answer whole in one response, unpaged;
        an empty repository has no refs to match and answers 409.
        """
        refs = (
            self._client.request(
                f"{self._base}/git/matching-refs/tags/{quote(prefix)}",
                none_on=(404, 409),
            )
            or []
        )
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
        sha = str(commit.get("sha") or "") if isinstance(commit, Mapping) else ""
        return sha or None

    def protection(self, branch: str) -> Protection | None:
        """The protection on *branch*, or None when none is configured.

        Reading protection needs an administrating token; GitHub
        answers 404 both for "no protection" and for a repository the
        token cannot administer, and 403 on a private repository of a
        plan without branch protection, where none can exist. All three
        read None here: what cannot be read reads as inert. ``strict``
        on the required checks is the up-to-date-before-merge rule,
        the protocol's ``block_on_outdated``.
        """
        data = self._client.request(
            f"{self._base}/branches/{quote(branch, safe='')}/protection",
            none_on=(403, 404),
        )
        if data is None:
            return None
        checks = data.get("required_status_checks") or {}
        reviews = data.get("required_pull_request_reviews") or {}
        return Protection(
            required_approvals=int(reviews.get("required_approving_review_count") or 0),
            require_codeowner_review=(
                bool(reviews.get("require_code_owner_reviews")) if reviews else None
            ),
            dismiss_stale_reviews=bool(reviews.get("dismiss_stale_reviews")),
            block_on_outdated=bool(checks.get("strict")),
            block_on_rejected=bool(reviews),
            required_contexts=tuple(str(c) for c in (checks.get("contexts") or [])),
        )

    def environments(self) -> tuple[EnvironmentInfo, ...]:
        """Deployment environments configured on this repository."""
        entries, _ = _paginate_wrapped(
            self._client,
            f"{self._base}/environments",
            key="environments",
            subject=f"{self._base}/environments",
            per_page=100,
            none_on=(404,),
        )
        result: list[EnvironmentInfo] = []
        for entry in entries:
            if not entry.get("name"):
                continue
            policy = entry.get("deployment_branch_policy") or {}
            result.append(
                EnvironmentInfo(
                    name=str(entry["name"]),
                    protected_branches_only=bool(
                        isinstance(policy, dict) and policy.get("protected_branches")
                    ),
                )
            )
        return tuple(result)

    def default_workflow_permissions(self) -> str:
        """Default Actions workflow permission (``read``, ``write``, or ``''``)."""
        data = self._client.request(
            f"{self._base}/actions/permissions/workflow", none_on=(403, 404)
        )
        if not isinstance(data, dict):
            return ""
        return str(data.get("default_workflow_permissions") or "")

    def delete_environment(self, name: str) -> None:
        """Delete deployment environment *name*; idempotent when absent."""
        self._client.request(
            f"{self._base}/environments/{quote(name, safe='')}",
            method="DELETE",
            none_on=(404,),
        )

    def secret_names(self, *, environment: str = "") -> tuple[SecretInfo, ...]:
        """Stored CI secret names at repository scope or within *environment*."""
        if not environment:
            entries, _ = _paginate_wrapped(
                self._client,
                f"{self._base}/actions/secrets",
                key="secrets",
                subject=f"{self._base}/actions/secrets",
                per_page=100,
                none_on=(404,),
            )
            return tuple(
                SecretInfo(name=str(item["name"]), environment="", protected=False)
                for item in entries
                if item.get("name")
            )
        encoded_env = quote(environment, safe="")
        env_data = self._client.request(
            f"{self._base}/environments/{encoded_env}", none_on=(404,)
        )
        policy = (
            env_data.get("deployment_branch_policy")
            if isinstance(env_data, dict)
            else None
        )
        protected = bool(isinstance(policy, dict) and policy.get("protected_branches"))
        entries, _ = _paginate_wrapped(
            self._client,
            f"{self._base}/environments/{encoded_env}/secrets",
            key="secrets",
            subject=f"{self._base}/environments/{environment}/secrets",
            per_page=100,
            none_on=(404,),
        )
        return tuple(
            SecretInfo(
                name=str(item["name"]),
                environment=environment,
                protected=protected,
            )
            for item in entries
            if item.get("name")
        )

    def delete_secret(self, name: str, *, environment: str = "") -> None:
        """Delete CI secret *name* from *environment* or repository scope."""
        encoded_name = quote(name, safe="")
        if environment:
            encoded_env = quote(environment, safe="")
            path = f"{self._base}/environments/{encoded_env}/secrets/{encoded_name}"
        else:
            path = f"{self._base}/actions/secrets/{encoded_name}"
        self._client.request(path, method="DELETE", none_on=(404,))

    def web_url(self) -> str:
        """The repository's home page; string building, nothing on the wire."""
        return f"{self._forge._web_root}/{self._owner}/{self._name}"

    def pr_url(self, number: int) -> str:
        """The address of pull request *number*."""
        return f"{self.web_url()}/pull/{number}"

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
        """Delete *branch*; one already gone is success.

        GitHub answers 422, not 404, for a ref that does not exist.
        """
        self._client.request(
            f"{self._base}/git/refs/heads/{quote(branch, safe='')}",
            method="DELETE",
            none_on=(404, 422),
        )


def _label_names(client: JsonClient, base: str) -> set[str]:
    """The repository's label names, complete or raising."""
    return {
        str(label["name"])
        for label in client.paginate(
            lambda page: client.request(f"{base}/labels?page={page}&per_page=50") or [],
            subject=f"{base}/labels",
        )
    }


def _is_fork_pr(head: Mapping[str, Any], base: Mapping[str, Any]) -> bool:
    """Whether GitHub *head* and *base* pull request descriptors cross repositories."""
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
        # Deleted fork repository: head.repo is null while base.repo is populated.
        return True
    head_label = str(head.get("label") or "")
    base_label = str(base.get("label") or "")
    if ":" in head_label and ":" in base_label:
        return (
            head_label.partition(":")[0].lower() != base_label.partition(":")[0].lower()
        )
    return False


def _as_pull_request(data: Mapping[str, Any]) -> PullRequest:
    """GitHub's pull request JSON, normalised.

    The single read says ``merged`` and a listing row says only
    ``merged_at``; either marks a merged pull request. GitHub fills
    ``merge_commit_sha`` with a test merge commit once it has computed
    an open pull request's mergeability, so the field names the merge
    only after there is one.
    """
    state: ItemState = "open" if data.get("state") == "open" else "closed"
    head = data.get("head") or {}
    base = data.get("base") or {}
    merged = bool(data.get("merged", False)) or bool(data.get("merged_at"))
    return PullRequest(
        number=int(data["number"]),
        title=str(data.get("title", "")),
        body=str(data.get("body") or ""),
        state=state,
        merged=merged,
        head_branch=str(head.get("ref") or ""),
        head_sha=str(head.get("sha") or ""),
        base_branch=str(base.get("ref") or ""),
        url=str(data.get("html_url", "")),
        author=str((data.get("user") or {}).get("login") or ""),
        merged_sha=str(data.get("merge_commit_sha") or "") if merged else "",
        labels=tuple(
            str(label.get("name", "")) for label in (data.get("labels") or [])
        ),
        created_at=str(data.get("created_at") or ""),
        is_fork=_is_fork_pr(head, base),
    )


_ENABLE_AUTO_MERGE = """\
mutation($id: ID!, $title: String!, $body: String!) {
  enablePullRequestAutoMerge(input: {
    pullRequestId: $id, mergeMethod: SQUASH,
    commitHeadline: $title, commitBody: $body
  }) { clientMutationId }
}
"""

#: The most UTF-8 bytes of commit headline the auto-merge mutation
#: takes. A longer one is refused with "Commit title is too long
#: (maximum is 80 characters)": the message names the byte limit
#: divided by four, so 320 bytes of any text arm and 321 refuse.
_HEADLINE_BYTES = 320

#: The most UTF-8 bytes of commit body the auto-merge mutation takes;
#: its refusal names 16383 characters, the byte limit divided by four.
_BODY_BYTES = 65535


def _squash_headline(title: str) -> str:
    """*title* as a commit headline the auto-merge mutation takes.

    A title within ``_HEADLINE_BYTES`` comes back unchanged (the same
    object). A longer one is cut to its longest start that ends
    between two words and fits; when no word ends within the limit,
    the cut falls after the last whole character that fits, so a
    multi-byte character is never split. The cut carries no ellipsis
    and no pull request number: the squash subject is the title's
    start, as the title is the subject whole when it fits.
    """
    encoded = title.encode()
    if len(encoded) <= _HEADLINE_BYTES:
        return title
    kept = encoded[:_HEADLINE_BYTES].decode("utf-8", errors="ignore")
    if not title[len(kept)].isspace():
        boundary = max(
            (index for index, char in enumerate(kept) if char.isspace()), default=0
        )
        if kept[:boundary].strip():
            kept = kept[:boundary]
    return kept.rstrip()


_DISABLE_AUTO_MERGE = """\
mutation($id: ID!) {
  disablePullRequestAutoMerge(input: {pullRequestId: $id}) {
    clientMutationId
  }
}
"""


class _GithubPullRequests:
    """The pull request operations of one GitHub repository."""

    def __init__(
        self, forge: GithubForge, client: JsonClient, base: str, owner: str
    ) -> None:
        self._forge = forge
        self._client = client
        self._base = base
        self._owner = owner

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

    def _scan(
        self, state: StateFilter, *, head: str = "", head_owner: str = ""
    ) -> Iterator[dict[str, Any]]:
        """The pull requests in *state*, newest first, fetched as they are read.

        *head* asks the server for the pull requests whose head is that
        branch of *head_owner* (or this repository's owner), which GitHub
        answers with one short page.
        """
        owner = head_owner or self._owner
        narrowed = f"&head={quote(owner)}:{quote(head)}" if head else ""
        return self._client.pages(
            lambda page: (
                self._client.request(
                    f"{self._base}/pulls?state={state}{narrowed}"
                    f"&page={page}&per_page=50"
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

        Asked with the server's ``head`` filter, so a repository's
        history costs one request, and matched client-side as every
        backend does: a server that ignored the filter still gives the
        right answer, read until the first match.
        """
        for raw in self._scan(state, head=branch, head_owner=head_repo):
            head_info = raw.get("head") or {}
            if head_info.get("ref") != branch:
                continue
            if head_repo:
                label = str(head_info.get("label") or "")
                repo_owner = str(
                    ((head_info.get("repo") or {}).get("owner") or {}).get("login")
                    or ""
                )
                if (
                    repo_owner.lower() != head_repo.lower()
                    and not label.lower().startswith(f"{head_repo.lower()}:")
                ):
                    continue
            return self.get(int(raw["number"]))
        return None

    def find_by_head_sha(self, sha: str) -> PullRequest | None:
        """The pull request whose head commit is *sha*, or None.

        Asked of the commit: GitHub lists the pull requests that carry
        it, a merged one whose branch is gone among them, so the
        repository's history costs nothing. The head commit is matched
        here.
        """
        rows = self._client.pages(
            lambda page: (
                self._client.request(
                    f"{self._base}/commits/{quote(sha)}/pulls?page={page}&per_page=100",
                    none_on=(404, 422),
                )
                or []
            ),
            subject=f"{self._base}/commits/{sha}/pulls",
            size=100,
        )
        for raw in rows:
            if (raw.get("head") or {}).get("sha") == sha:
                return self.get(int(raw["number"]))
        return None

    def get(self, number: int) -> PullRequest | None:
        """The pull request *number*, or None.

        The single GET is the one listing entries lack: it carries
        ``merged`` and ``auto_merge``, so the find methods re-read
        through it.
        """
        data = self._client.request(f"{self._base}/pulls/{number}", none_on=(404,))
        return None if data is None else _as_pull_request(data)

    def list(self, *, state: StateFilter = "open") -> tuple[PullRequest, ...]:
        """The pull requests in *state*, newest first, each built from its row.

        GitHub's ``closed`` holds the merged pull requests too. A row
        says ``merged_at`` where the single read says ``merged``, and
        the conversion reads either, so no row is read again.
        """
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
        """Squash-merge now; 405 and 409 refusals pass through verbatim."""
        payload: dict[str, object] = {
            "merge_method": "squash",
            "commit_title": title,
            "commit_message": message,
        }
        if expected_head:
            payload["sha"] = expected_head
        self._client.request(
            f"{self._base}/pulls/{number}/merge",
            method="PUT",
            data=payload,
        )

    def _node_id(self, number: int) -> str:
        data = self._client.request(f"{self._base}/pulls/{number}", none_on=(404,))
        if data is None:
            raise ForgeError(f"no pull request {number} at {self._base}", status=404)
        return str(data["node_id"])

    def arm(self, number: int, *, title: str, message: str = "") -> None:
        """Enable auto-merge through GraphQL, replacing any schedule.

        GitHub cannot update an armed schedule's commit headline, so an
        armed pull request is disarmed first: the protocol promises
        that re-arming replaces the schedule, title included. GitHub
        only arms a pull request that something blocks (branch
        protection with required checks); arming an unblocked one is
        refused with GitHub's own words.

        GitHub limits the squash message the mutation takes: a title
        over 320 UTF-8 bytes is cut at the last word boundary that
        fits, and a *message* over 65535 bytes is refused before any
        call, because a cut body would lose its closing footers.

        Raises:
            ForgeError: *message* is over 65535 UTF-8 bytes, or GitHub
                refused the arm; its words are in the message.
        """
        body_bytes = len(message.encode())
        if body_bytes > _BODY_BYTES:
            raise ForgeError(
                f"GitHub arms a squash with at most {_BODY_BYTES} bytes of"
                f" commit body, and pull request {number}'s has {body_bytes}:"
                " shorten the message to arm, or merge once the checks are green"
            )
        headline = _squash_headline(title)
        node = self._node_id(number)
        if self.is_armed(number):
            self._forge.graphql(_DISABLE_AUTO_MERGE, {"id": node})
        self._forge.graphql(
            _ENABLE_AUTO_MERGE, {"id": node, "title": headline, "body": message}
        )

    def disarm(self, number: int) -> bool:
        """Disable auto-merge; False when nothing was armed."""
        if not self.is_armed(number):
            return False
        self._forge.graphql(_DISABLE_AUTO_MERGE, {"id": self._node_id(number)})
        return True

    def is_armed(self, number: int) -> bool:
        """Whether auto-merge is enabled: readable state on the REST GET."""
        data = self._client.request(f"{self._base}/pulls/{number}", none_on=(404,))
        if data is None:
            raise ForgeError(f"no pull request {number} at {self._base}", status=404)
        return data.get("state") == "open" and data.get("auto_merge") is not None

    def merge_hold(self, number: int) -> str:
        """The pull request's ``mergeable_state``, verbatim."""
        data = self._client.request(f"{self._base}/pulls/{number}", none_on=(404,))
        if data is None:
            raise ForgeError(f"no pull request {number} at {self._base}", status=404)
        return str(data.get("mergeable_state") or "")

    def reviews(self, number: int) -> tuple[Review, ...]:
        """The submitted reviews on pull request *number*."""
        rows = self._client.paginate(
            lambda page: (
                self._client.request(
                    f"{self._base}/pulls/{number}/reviews?per_page=100&page={page}"
                )
                or []
            ),
            subject=f"{self._base}/pulls/{number}/reviews",
            size=100,
        )
        out: list[Review] = []
        for row in rows:
            author = str((row.get("user") or {}).get("login") or "")
            state = str(row.get("state") or "")
            verdicts: dict[str, ReviewState] = {
                "APPROVED": "approved",
                "CHANGES_REQUESTED": "changes_requested",
                "COMMENTED": "commented",
            }
            verdict = verdicts.get(state)
            # PENDING is an unsubmitted draft and DISMISSED verdicts no
            # longer stand; neither is a review the caller may count.
            if author and verdict is not None:
                out.append(Review(author=author, state=verdict))
        return tuple(out)

    def schedule_events(self, number: int) -> tuple[ScheduleEvent, ...]:
        """The merge-scheduling history, from the issue timeline."""
        rows = self._client.paginate(
            lambda page: (
                self._client.request(
                    f"{self._base}/issues/{number}/timeline?per_page=100&page={page}"
                )
                or []
            ),
            subject=f"{self._base}/issues/{number}/timeline",
            size=100,
        )
        kinds: dict[str, ScheduleEventKind] = {
            # One schedule, three spellings: GitHub names the enable
            # event after the merge method, so a squash arm records
            # auto_squash_enabled and a plain auto_merge_enabled never
            # appears for it. Disabling is method-blind.
            "auto_merge_enabled": "scheduled",
            "auto_squash_enabled": "scheduled",
            "auto_rebase_enabled": "scheduled",
            "auto_merge_disabled": "unscheduled",
            "merged": "merged",
            "closed": "closed",
            "reopened": "reopened",
            "head_ref_force_pushed": "pushed",
        }
        out: list[ScheduleEvent] = []
        for row in rows:
            kind = kinds.get(str(row.get("event") or ""))
            if kind is None:
                continue
            out.append(
                ScheduleEvent(
                    kind=kind,
                    actor=str((row.get("actor") or {}).get("login") or ""),
                    created=str(row.get("created_at") or ""),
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

        GitHub creates a label it does not know when one is added to
        an issue, so the repository's labels are read first and a
        stranger is refused by name before the write.
        """
        refuse_unknown_labels(names, _label_names(self._client, self._base), self._base)
        self._client.request(
            f"{self._base}/issues/{number}/labels",
            method="POST",
            data={"labels": list(names)},
        )

    def remove_label(self, number: int, name: str) -> None:
        """Remove *name* from pull request *number*; 404 is an idempotent no-op."""
        self._client.request(
            f"{self._base}/issues/{number}/labels/{quote(name, safe='')}",
            method="DELETE",
            none_on=(404,),
        )

    def label_applied_at(self, number: int, label: str) -> str:
        """When *label* was most recently applied to PR *number*, or ``""``."""
        try:
            events = self._client.paginate(
                lambda page: (
                    self._client.request(
                        f"{self._base}/issues/{number}/events?page={page}&per_page=100",
                        none_on=(404,),
                    )
                    or []
                ),
                subject=f"{self._base}/issues/{number}/events",
                size=100,
            )
        except ForgeError:
            return ""
        stamps: list[str] = []
        for event in events:
            if not isinstance(event, dict) or event.get("event") != "labeled":
                continue
            event_label = event.get("label")
            if not isinstance(event_label, dict) or event_label.get("name") != label:
                continue
            created = str(event.get("created_at") or "")
            if created:
                stamps.append(created)
        return latest_timestamp(stamps)

    def update_branch(self, number: int) -> None:
        """Merge base into pull request *number*'s head server-side.

        GitHub answers 422 when the update conflicts; a conflict refusal
        normalises to status 409 carrying the server's words so callers
        branch on 409 uniformly across forges.
        """
        try:
            self._client.request(
                f"{self._base}/pulls/{number}/update-branch",
                method="PUT",
                data={},
            )
        except ForgeError as exc:
            if exc.status == 422 and "conflict" in exc.detail.lower():
                raise ForgeError(
                    str(exc),
                    status=409,
                    method=exc.method,
                    endpoint=exc.endpoint,
                    detail=exc.detail,
                ) from exc
            raise

    def is_behind(self, number: int) -> bool:
        """Whether pull request *number*'s head is behind its base branch.

        Compares ``base...head`` on GitHub and reads ``behind_by``:
        positive means the base branch has commits absent from the pull
        request's head. Closed, missing, or uncomparable refs answer False.
        """
        pr = self.get(number)
        if pr is None or pr.state != "open" or not pr.base_branch or not pr.head_sha:
            return False
        data = self._client.request(
            f"{self._base}/compare/{quote(pr.base_branch, safe='')}"
            f"...{quote(pr.head_sha, safe='')}",
            none_on=(404, 422),
        )
        if not isinstance(data, dict):
            return False
        return int(data.get("behind_by") or 0) > 0

    def head_ref(self, number: int) -> str:
        """GitHub's fetch ref for pull request *number*."""
        return f"refs/pull/{number}/head"


class _GithubChecks:
    """The CI operations of one GitHub repository."""

    def __init__(self, forge: GithubForge, client: JsonClient, base: str) -> None:
        self._forge = forge
        self._client = client
        self._base = base

    def status(self, sha: str) -> CombinedStatus:
        """Commit statuses and check runs folded into the one verdict.

        GitHub keeps two reporting systems: the combined status covers
        commit statuses only, and Actions reports check runs. Both
        endpoints paginate across all pages (``per_page=100``, raising
        on truncated listings), and check runs deduplicate by newest
        ``id`` per check ``name`` so a re-run supersedes an earlier
        attempt.
        """
        quoted = quote(sha, safe="")
        statuses, combined = _paginate_wrapped(
            self._client,
            f"{self._base}/commits/{quoted}/status",
            key="statuses",
            subject=f"{self._base}/commits/{sha}/status",
            per_page=100,
            none_on=(404, 422),
        )
        raw_check_runs, _runs_page = _paginate_wrapped(
            self._client,
            f"{self._base}/commits/{quoted}/check-runs",
            key="check_runs",
            subject=f"{self._base}/commits/{sha}/check-runs",
            per_page=100,
            none_on=(404, 422),
        )
        # A skipped run is not a verdict (the GitLab fold's rule,
        # held here too): a workflow whose jobs all skip completes in
        # seconds, and counting it would report a commit green before
        # the real gate has even started. Skipped runs are dropped
        # *before* the newest-per-name dedupe: GitHub files a skipped
        # check run for every job whose ``if:`` is false on a later event
        # for the same commit (a ``labeled`` event, say), and as the
        # newest attempt it would otherwise hide the earlier real
        # verdict, turning a green gate into "none" and a red one green.
        decided = [
            run
            for run in raw_check_runs
            if _run_state(str(run.get("status", "")), str(run.get("conclusion") or ""))
            != ("completed", "skipped")
        ]
        judged = [
            _run_state(str(run.get("status", "")), str(run.get("conclusion") or ""))
            for run in _dedupe_check_runs(decided)
        ]
        contexts = len(statuses) + len(judged)
        if contexts == 0:
            return CombinedStatus(state="none", contexts=0)
        state: CheckState = "success"
        if statuses:
            status_states = [
                str(entry.get("state") or "")
                for entry in statuses
                if entry.get("state")
            ]
            if any(st in ("failure", "error") for st in status_states) or (
                not status_states and str(combined.get("state")) in ("failure", "error")
            ):
                state = "failure"
            elif any(st == "pending" for st in status_states) or (
                not status_states and str(combined.get("state")) == "pending"
            ):
                state = "pending"
        for run_state, conclusion in judged:
            if run_state != "completed":
                if state != "failure":
                    state = "pending"
            elif conclusion != "success":
                state = "failure"
        return CombinedStatus(state=state, contexts=contexts)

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
        per_page = min(limit, 100) if limit else 50
        raw = islice(
            self._client.pages(
                lambda page: (
                    (
                        self._client.request(
                            f"{listing}?page={page}&per_page={per_page}{query}",
                            none_on=(404,) if workflow else (),
                        )
                        or {}
                    ).get("workflow_runs")
                    or []
                ),
                subject=listing,
                size=per_page,
            ),
            limit or None,
        )
        runs = []
        for entry in raw:
            status, conclusion = _run_state(
                str(entry.get("status", "")), str(entry.get("conclusion") or "")
            )
            runs.append(
                Run(
                    id=int(entry["id"]),
                    workflow=str(entry.get("path", "")),
                    head_sha=str(entry.get("head_sha", "")),
                    event=str(entry.get("event", "")),
                    status=status,
                    conclusion=conclusion,
                    url=str(entry.get("html_url", "")),
                    created_at=str(entry.get("created_at") or ""),
                    started_at=str(entry.get("run_started_at") or ""),
                    # GitHub reports no end for a run; once it is
                    # complete, its last update is that moment.
                    completed_at=(
                        str(entry.get("updated_at") or "")
                        if status == "completed"
                        else ""
                    ),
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
                    f"{self._base}/actions/runs/{run}/jobs?page={page}&per_page=50"
                ).get("jobs")
                or []
            ),
            subject=f"{self._base}/actions/runs/{run}/jobs",
        )
        jobs = []
        for entry in raw:
            job = _job_from_entry(entry)
            if _job_looks_stale(job):
                fresh = self._client.request(
                    f"{self._base}/actions/jobs/{job.id}",
                    none_on=(404,),
                )
                if fresh:
                    job = _job_from_entry(fresh)
            jobs.append(job)
        return tuple(jobs)

    def job_log(self, job: int) -> str:
        """The raw log text of one job.

        GitHub answers the logs endpoint with a redirect to a signed,
        short-lived URL. The refused redirect carries that location in
        the error's detail; it is followed once, bare, with no token
        attached, which is the one redirect this package ever follows.
        """
        try:
            text = self._client.text(f"{self._base}/actions/jobs/{job}/logs")
        except ForgeError as exc:
            if exc.status is None or not (300 <= exc.status < 400) or not exc.detail:
                raise
            plain = JsonClient(exc.detail, headers={}, opener=self._forge._opener)
            return plain.text("") or ""
        return text or ""

    def job_annotations(self, job: int) -> tuple[Annotation, ...]:
        """Structured annotations attached to job *job*.

        A GitHub Actions job id is its check-run id, so the check-runs
        annotations endpoint serves both runner-level failures (when no
        log exists) and workflow command annotations.
        """
        raw = self._client.paginate(
            lambda page: (
                self._client.request(
                    f"{self._base}/check-runs/{job}/annotations?page={page}&per_page=50"
                )
                or []
            ),
            subject=f"{self._base}/check-runs/{job}/annotations",
        )
        annotations = []
        for entry in raw:
            raw_level = str(entry.get("annotation_level") or "")
            level = _ANNOTATION_LEVELS.get(raw_level, "notice")
            annotations.append(
                Annotation(
                    level=level,
                    message=str(entry.get("message") or ""),
                    title=str(entry.get("title") or ""),
                    path=str(entry.get("path") or ""),
                    start_line=int(entry.get("start_line") or 0),
                    end_line=int(entry.get("end_line") or 0),
                )
            )
        return tuple(annotations)

    def rerun(self, run: int, *, failed_only: bool = True) -> None:
        """Re-run failed jobs, or the whole run; a live run's refusal passes."""
        endpoint = "rerun-failed-jobs" if failed_only else "rerun"
        self._client.request(
            f"{self._base}/actions/runs/{run}/{endpoint}", method="POST"
        )

    def cancel_run(self, run: int, *, force: bool = False) -> None:
        """Cancel the run; ``force`` discards later runner reports.

        github.com intermittently answers 5xx on the cancel endpoints
        while a run is mid-transition; those are retried briefly, and
        the last answer surfaces verbatim.
        """
        endpoint = "force-cancel" if force else "cancel"
        attempt = 0
        while True:
            try:
                self._client.request(
                    f"{self._base}/actions/runs/{run}/{endpoint}", method="POST"
                )
            except ForgeError as exc:
                if exc.status is not None and exc.status >= 500 and attempt < 2:
                    time.sleep(1 + attempt)
                    attempt += 1
                    continue
                raise
            return

    def dispatch(
        self, workflow: str, *, ref: str, inputs: Mapping[str, str] | None = None
    ) -> int | None:
        """Trigger the workflow file's ``workflow_dispatch`` on *ref*; the run's id.

        Asked for ``return_run_details``, GitHub answers 200 naming the
        run it started in ``workflow_run_id``. A server without that
        answer replies 204 with no body, and None comes back.
        """
        answer = self._client.request(
            f"{self._base}/actions/workflows/{quote(workflow)}/dispatches",
            method="POST",
            data={
                "ref": ref,
                "inputs": dict(inputs or {}),
                "return_run_details": True,
            },
        )
        run = (answer or {}).get("workflow_run_id")
        return None if run is None else int(run)


#: Resolved at module scope: inside classes with a ``list`` method,
#: that name shadows the builtin in annotation scope.
_Rows = list[dict[str, Any]]


class _GithubReleases:
    """The release operations of one GitHub repository."""

    def __init__(self, client: JsonClient, base: str) -> None:
        self._client = client
        self._base = base

    def create(
        self, tag: str, *, name: str, body: str = "", prerelease: bool = False
    ) -> Release:
        """Create the release for *tag*; an existing release is refused."""
        existing = self.get(tag)
        if existing is not None:
            raise ForgeError(
                f"tag {tag} already has a release: probe with release.get"
                " before creating",
                status=409,
            )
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
                self._client.request(f"{self._base}/releases?per_page=100&page={page}")
                or []
            ),
            subject=f"{self._base}/releases",
            size=100,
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

    def _asset_rows(self, release_id: int) -> _Rows:
        """Every asset JSON row of release *release_id*, paginated."""
        return self._client.paginate(
            lambda page: (
                self._client.request(
                    f"{self._base}/releases/{release_id}/assets"
                    f"?per_page=100&page={page}"
                )
                or []
            ),
            subject=f"{self._base}/releases/{release_id}/assets",
            size=100,
        )

    def upload_asset(
        self,
        tag: str,
        name: str,
        data: bytes,
        *,
        content_type: str = "application/octet-stream",
    ) -> Asset:
        """Attach *data* to *tag*'s release; a name already there is refused.

        GitHub takes the bytes on its uploads host, addressed by the
        release's number, with the file name as a query parameter.
        """
        release = self._released(tag)
        if any(
            str(row.get("name", "")) == name for row in self._asset_rows(release.id)
        ):
            raise ForgeError(
                f"release {tag} already has an asset named {name}: probe with"
                " release.assets before uploading",
                status=409,
            )
        api = self._client.api_base
        uploads = api.replace("api.github.com", "uploads.github.com")
        target = f"{uploads}{self._base}/releases/{release.id}/assets"
        answer = self._client.upload(
            f"{target}?name={quote(name, safe='')}",
            data,
            content_type=content_type,
        )
        return _as_asset(answer)

    def assets(self, tag: str) -> tuple[Asset, ...]:
        """The files attached to *tag*'s release."""
        release = self._released(tag)
        rows = self._asset_rows(release.id)
        return tuple(_as_asset(row) for row in rows)

    def download_asset(self, tag: str, name: str) -> bytes:
        """The bytes of the asset *name*, from the API, redirects followed.

        GitHub serves an asset's bytes from the asset's own API
        address when the request asks for the octet stream, and
        answers a redirect to its object store, which the client
        follows without the token.
        """
        release = self._released(tag)
        rows = self._asset_rows(release.id)
        for row in rows:
            if str(row.get("name", "")) == name:
                return self._client.download(
                    f"{self._base}/releases/assets/{int(row.get('id') or 0)}",
                    accept="application/octet-stream",
                )
        raise ForgeError(f"release {tag} has no asset named {name}", status=404)

    def _released(self, tag: str) -> Release:
        release = self.get(tag)
        if release is None:
            raise ForgeError(f"tag {tag} has no release", status=404)
        return release


def _as_release(data: Mapping[str, Any]) -> Release:
    """GitHub's release JSON, normalised."""
    return Release(
        tag=str(data.get("tag_name", "")),
        name=str(data.get("name") or ""),
        body=str(data.get("body") or ""),
        prerelease=bool(data.get("prerelease", False)),
        url=str(data.get("html_url", "")),
        id=int(data.get("id") or 0),
    )


def _as_asset(data: Mapping[str, Any]) -> Asset:
    """GitHub's release asset JSON, normalised.

    GitHub computes the digest itself and reports it as
    ``"sha256:<hex>"``; an asset uploaded before it did so reports
    none, and the field is then empty.
    """
    return Asset(
        name=str(data.get("name", "")),
        url=str(data.get("browser_download_url", "")),
        size=int(data.get("size") or 0),
        digest=str(data.get("digest") or ""),
    )


def _as_issue(data: Mapping[str, Any]) -> Issue:
    """GitHub's issue JSON, normalised."""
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


class _GithubIssues:
    """The issue operations of one GitHub repository.

    GitHub's issue endpoints serve pull requests too; listings filter
    them out and livery.forge.Issues.get answers None for a number
    that names a pull request, so the two spaces never mix.
    """

    def __init__(self, forge: GithubForge, client: JsonClient, base: str) -> None:
        self._forge = forge
        self._client = client
        self._base = base

    def _listing(self, query: str, *, state: StateFilter) -> _Rows:
        raw = self._client.paginate(
            lambda page: (
                self._client.request(
                    f"{self._base}/issues?state={state}{query}&page={page}&per_page=50"
                )
                or []
            ),
            subject=f"{self._base}/issues",
        )
        return [entry for entry in raw if "pull_request" not in entry]

    def create(
        self,
        title: str,
        *,
        body: str = "",
        labels: tuple[str, ...] = (),
        assignee: str = "",
    ) -> Issue:
        """Open an issue; GitHub takes label names directly."""
        data = self._client.request(
            f"{self._base}/issues",
            method="POST",
            data={
                "title": title,
                "body": body,
                "labels": list(labels),
                "assignees": [assignee] if assignee else [],
            },
        )
        return _as_issue(data)

    def get(self, number: int) -> Issue | None:
        """The issue *number*, or None; a pull request's number answers None."""
        data = self._client.request(f"{self._base}/issues/{number}", none_on=(404,))
        if data is None or "pull_request" in data:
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

        Matched client-side over the complete listing: GitHub's search
        API indexes asynchronously, and a probe that can miss what was
        just created is not a probe.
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
        """Add *assignee* to the issue's assignees."""
        if self.get(number) is None:
            raise ForgeError(f"no issue {number} at {self._base}", status=404)
        self._client.request(
            f"{self._base}/issues/{number}/assignees",
            method="POST",
            data={"assignees": [assignee]},
        )

    def unassign(self, number: int) -> None:
        """Remove the authenticated user from the issue's assignees."""
        if self.get(number) is None:
            raise ForgeError(f"no issue {number} at {self._base}", status=404)
        self._client.request(
            f"{self._base}/issues/{number}/assignees",
            method="DELETE",
            data={"assignees": [self._forge.whoami()]},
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
        if self.get(number) is None:
            raise ForgeError(f"no issue {number} at {self._base}", status=404)
        self._client.request(
            f"{self._base}/issues/{number}/comments",
            method="POST",
            data={"body": body},
        )

    def comments(self, number: int) -> tuple[Comment, ...]:
        """The issue's comments, oldest first, through the issue comments API."""
        if self.get(number) is None:
            raise ForgeError(f"no issue {number} at {self._base}", status=404)
        rows = self._client.paginate(
            lambda page: (
                self._client.request(
                    f"{self._base}/issues/{number}/comments?page={page}&per_page=100"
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


class _GithubVariables:
    """The plaintext Actions variable operations of one GitHub repository."""

    def __init__(self, client: JsonClient, base: str) -> None:
        self._client = client
        self._base = base

    def get(self, name: str) -> str | None:
        """Read variable *name*, or None when absent (404)."""
        data = self._client.request(
            f"{self._base}/actions/variables/{quote(name)}", none_on=(404,)
        )
        if data is None:
            return None
        return str(data.get("value", ""))

    def set(self, name: str, value: str) -> None:
        """Create or update repository Actions variable *name*."""
        exists = self._client.request(
            f"{self._base}/actions/variables/{quote(name)}", none_on=(404,)
        )
        if exists is None:
            self._client.request(
                f"{self._base}/actions/variables",
                method="POST",
                data={"name": name, "value": value},
            )
        else:
            self._client.request(
                f"{self._base}/actions/variables/{quote(name)}",
                method="PATCH",
                data={"name": name, "value": value},
            )

    def delete(self, name: str) -> None:
        """Delete repository Actions variable *name*; 404 is a no-op."""
        self._client.request(
            f"{self._base}/actions/variables/{quote(name)}",
            method="DELETE",
            none_on=(404,),
        )
