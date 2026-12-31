"""An in-memory forge that answers from tables and injects faults on demand.

livery.forge.testing.FakeForge implements livery.forge.Forge without a
server: every operation reads and writes plain dictionaries, so a test
that would take minutes against a container runs in microseconds. The
fake is verified, not trusted: the same conformance suite the real
backends must pass runs against it, so behaving like the contract is a
tested property.

Beyond the protocol, the fake is the world: driver methods simulate
what the git lane and the CI runners would do (a push, a tag, a run
finishing), and livery.forge.testing.Faults injects the quirks the
real forges have taught, deterministically. Each fault mode has its
line in the package's quirks list and a regression test that fails
without it.
"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from types import TracebackType
from typing import Literal, Self

from livery.forge._errors import (
    ForgeError,
    RateLimited,
    Unsupported,
    refuse_unknown_labels,
)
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
    Schedule,
    ScheduleEvent,
    SecretInfo,
    StateFilter,
    Step,
)
from livery.forge.testing._conformance import Outcome

_ALL_CAPABILITIES: tuple[Capability, ...] = (
    "auto_merge",
    "force_cancel",
    "required_contexts",
    "ci_secrets",
    "scoped_secrets",
    "schedule_events",
    "min_approvals",
    "dismiss_stale_reviews",
    "pages_config",
    "pipeline_schedules",
    "job_annotations",
    "admin_orgs",
    "admin_users",
    "runner_tokens",
    "repo_import",
    "package_delete",
)


@dataclass
class Faults:
    """Deterministic fault injection, one attribute per known forge quirk.

    Counters arm a fault for the next N triggering calls and count
    down as they fire; a flag holds until cleared. Nothing here is
    random: a test arms exactly the fault it needs and the fake
    misbehaves exactly that often.

    Attributes:
        lose_arm_schedule: The next N calls to
            livery.forge.PullRequests.arm succeed silently without
            recording a schedule, so the pull request reads unarmed
            afterwards. The lost-auto-merge-schedule quirk.
        merge_405_window: The next N calls to
            livery.forge.PullRequests.merge_now or
            livery.forge.PullRequests.arm raise
            livery.forge.ForgeError with status 405, as a forge does
            while a mergeability recompute is in flight; the arm
            shares the merge endpoint, so the window refuses both.
        wedge_status_queue: While True, runs never leave the queued
            state: a finished run is not recorded, so the combined
            status stays pending forever. Cancelling the run is the
            relief, as it is on a real wedged queue.
        slow_status_reads: The next N calls to
            livery.forge.Checks.status answer as if nothing had
            reported for the commit, as a forge does in the window
            after a push before statuses appear.
        drop_connections: The next N calls to
            livery.forge.Checks.status or livery.forge.Checks.runs
            raise livery.forge.ForgeError with no status, as the
            client does when the server closes the connection
            without a response mid-poll. The next call answers.
        rate_limited: The next N of those same calls raise
            livery.forge.RateLimited, as a forge does once the
            caller's API budget is spent; checked before
            `drop_connections`.
        rate_limit_reset: The reset time a `rate_limited` refusal
            names, as seconds since the epoch; None for a forge that
            does not say.
        computing_mergeability: The next N calls to
            livery.forge.PullRequests.merge_hold answer ``"unknown"``
            before reporting the pull request's true mergeability
            state, as GitHub does briefly after a push or workflow
            completion while asynchronously recomputing mergeability.
        stale_job_reads: The next N calls to livery.forge.Checks.jobs
            report jobs as still ``"running"`` with an empty
            ``conclusion`` and ``completed_at`` before reporting their
            true state, as GitHub's ``/actions/runs/{run}/jobs`` listing
            can do after a job finishes and unlocks downstream ``needs:``
            jobs (especially after a ``--failed`` rerun).
        tag_protection_omits_nonmember_whitelist: While True,
            simulates Gitea v28.5 ``convert.ToTagProtection`` omitting
            non-member site admins from read-back tag protection
            whitelists while still storing them in the rule's persisted
            allowlist.
    """

    lose_arm_schedule: int = 0
    merge_405_window: int = 0
    wedge_status_queue: bool = False
    slow_status_reads: int = 0
    drop_connections: int = 0
    rate_limited: int = 0
    rate_limit_reset: float | None = None
    computing_mergeability: int = 0
    stale_job_reads: int = 0
    tag_protection_omits_nonmember_whitelist: bool = False

    def drop(self, endpoint: str) -> None:
        """Raise the armed poll fault: a spent budget first, then a dropped one."""
        if self.rate_limited > 0:
            self.rate_limited -= 1
            raise RateLimited(
                f"HTTP 403 on GET {endpoint}: the forge's API rate limit is spent",
                reset_at=self.rate_limit_reset,
                status=403,
                method="GET",
                endpoint=endpoint,
            )
        if self.drop_connections > 0:
            self.drop_connections -= 1
            raise ForgeError(
                f"server unreachable on GET {endpoint}: Remote end closed"
                " connection without response",
                method="GET",
                endpoint=endpoint,
            )


@dataclass
class _PullRequestState:
    number: int
    title: str
    body: str
    state: Literal["open", "closed"]
    merged: bool
    head_branch: str
    head_sha: str
    base_branch: str
    comments: list[str] = field(default_factory=list)
    author: str = "fake-user"
    reviews: list[Review] = field(default_factory=list)
    events: list[ScheduleEvent] = field(default_factory=list)
    merged_sha: str = ""
    labels: list[str] = field(default_factory=list)
    label_applied_at: dict[str, str] = field(default_factory=dict)
    created_at: str = ""
    head_repo: str = ""
    base_sha: str = ""
    conflict: bool = False
    hold: str = ""


@dataclass
class _IssueState:
    number: int
    title: str
    body: str
    state: Literal["open", "closed"]
    labels: tuple[str, ...]
    assignees: tuple[str, ...]
    comments: list[str] = field(default_factory=list)


def _stamp(seconds: int) -> str:
    """An ISO 8601 moment *seconds* into the fake's day."""
    moment = datetime(2026, 1, 1, tzinfo=UTC) + timedelta(seconds=seconds)
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclass
class _RunState:
    id: int
    workflow: str
    head_sha: str
    event: str
    status: Literal["queued", "running", "completed"]
    conclusion: Conclusion
    job_id: int
    outcome: Outcome = "success"
    log: str = ""
    created_at: str = ""
    started_at: str = ""
    completed_at: str = ""
    steps: tuple[Step, ...] = ()
    ref: str = ""
    failure_reason: str = ""
    annotations: list[Annotation] = field(default_factory=list)
    attempt: int = 1
    jobs: tuple[Job, ...] | None = None


@dataclass
class _RepoState:
    owner: str
    name: str
    private: bool
    description: str
    default_branch: str = "main"
    squash_only: bool = False
    delete_branch_on_merge: bool = False
    allow_auto_merge: bool = False
    required_contexts: tuple[str, ...] = ()
    protected_tag_patterns: tuple[str, ...] = ()
    protected_tag_whitelists: dict[str, tuple[str, ...]] = field(default_factory=dict)
    require_pipeline_success: bool = False
    pages_build_type: str = ""
    workflow_permissions: str = ""
    secrets: dict[str, str] = field(default_factory=dict)
    environments: dict[str, EnvironmentInfo] = field(default_factory=dict)
    environment_secrets: dict[str, dict[str, str]] = field(default_factory=dict)
    variables: dict[str, str] = field(default_factory=dict)
    labels: dict[str, Label] = field(default_factory=dict)
    branches: dict[str, str] = field(default_factory=dict)
    tags: dict[str, str] = field(default_factory=dict)
    prs: dict[int, _PullRequestState] = field(default_factory=dict)
    armed: dict[int, tuple[str, str]] = field(default_factory=dict)
    issues: dict[int, _IssueState] = field(default_factory=dict)
    releases: dict[str, Release] = field(default_factory=dict)
    assets: dict[str, dict[str, bytes]] = field(default_factory=dict)
    runs: dict[int, _RunState] = field(default_factory=dict)
    schedules: dict[str, Schedule] = field(default_factory=dict)
    protections: dict[str, Protection] = field(default_factory=dict)
    next_pr: int = 1
    next_issue: int = 1


class FakeForge:
    """A livery.forge.Forge that keeps everything in memory.

    The protocol half behaves as the conformance suite demands. The
    driver half simulates the world around the protocol: pushes, tags,
    and CI runs finishing. Faults are injected through the ``faults``
    attribute; see livery.forge.testing.Faults.

    Pull request and issue numbers count in separate spaces, as GitLab
    keeps them, so code that mixes the two fails here first.

    Args:
        user: What livery.forge.Forge.whoami answers.
        version: What livery.forge.Forge.server_version answers.
        capabilities: What livery.forge.Forge.supports answers True
            for. Defaults to every known capability; pass a subset to
            model a forge that declines some by name.
        dispatch_names_run: Whether livery.forge.Checks.dispatch
            returns the id of the run it started, as every backend's
            answer names it. False answers None, as a GitHub or Gitea
            server without the run's details does.
    """

    def __init__(
        self,
        *,
        user: str = "fake-user",
        version: str = "1.0.0",
        capabilities: tuple[Capability, ...] = _ALL_CAPABILITIES,
        token: str = "",
        dispatch_names_run: bool = True,
    ) -> None:
        """Build an empty forge for *user* with *capabilities*."""
        self.faults: Faults = Faults()
        self.dispatch_names_run: bool = dispatch_names_run
        #: The API budget every repository view reports; None, as a forge
        #: that reports none, until a test sets one.
        self.budget: RateBudget | None = None
        self.closed: bool = False
        self._token = token
        self._user = user
        self._version = version
        self._capabilities = frozenset(capabilities)
        self._repos: dict[tuple[str, str], _RepoState] = {}
        self._members: dict[str, tuple[str, ...]] = {}
        self._teams: dict[str, tuple[str, ...]] = {}
        self._orgs: dict[str, str] = {}
        self._users: dict[str, dict[str, object]] = {}
        self._issued_tokens: dict[str, list[tuple[str, tuple[str, ...], str]]] = {}
        self._packages: dict[tuple[str, str, RegistryKind], list[tuple[str, str]]] = {}
        self._next_token = 1
        self._next_sha = 1
        self._next_run = 1
        self._next_job = 1
        self._next_event = 1

    # -- the protocol half -------------------------------------------------

    @property
    def admin(self) -> Admin:
        """The administrative operations for this in-memory forge."""
        return _FakeAdmin(self)

    def add_package(
        self,
        owner: str,
        kind: RegistryKind,
        name: str,
        version: str,
        *,
        repo: str = "",
    ) -> None:
        """Test helper: seed one published package version in memory."""
        bucket = self._packages.setdefault((owner, repo, kind), [])
        entry = (name, version)
        if entry not in bucket:
            bucket.append(entry)

    @property
    def token(self) -> str:
        """The credential this connection authenticates with; empty when anonymous."""
        return self._token

    def whoami(self) -> str:
        """The configured user's login name."""
        return self._user

    def server_version(self) -> str:
        """The configured version string."""
        return self._version

    def registry_url(self, kind: RegistryKind, owner: str) -> str:
        """A deterministic registry root per protocol kind, for tests."""
        cleaned = kind.strip().lower()
        if not cleaned:
            raise Unsupported("registry kind must not be empty")
        if cleaned in ("container", "oci"):
            return f"registry.fake.example/{owner}"
        return f"https://fake.example/api/packages/{owner}/{cleaned}"

    def supports(self, capability: Capability) -> bool:
        """Whether *capability* was granted at construction."""
        return capability in self._capabilities

    def repository(self, owner: str, name: str) -> Repository:
        """The view onto one repository. Cheap, no existence check."""
        return _FakeRepository(self, owner, name)

    def set_members(self, owner: str, members: tuple[str, ...]) -> None:
        """Test helper: what ``members(owner)`` answers for an org."""
        self._members[owner] = members

    def set_teams(self, owner: str, teams: tuple[str, ...]) -> None:
        """Test helper: what ``teams(owner)`` answers for an org."""
        self._teams[owner] = teams

    def protected_tag_whitelist(
        self, owner: str, name: str, pattern: str
    ) -> tuple[str, ...]:
        """Test helper: the tag-protection whitelist as read back from the server.

        When ``faults.tag_protection_omits_nonmember_whitelist`` is True,
        non-members of *owner* are omitted from the read-back tuple (matching
        Gitea v28.5 ``convert.ToTagProtection``) while remaining persisted on
        ``state.protected_tag_whitelists``.
        """
        state = self._require_repo(owner, name)
        persisted = state.protected_tag_whitelists.get(pattern, ())
        if not self.faults.tag_protection_omits_nonmember_whitelist:
            return persisted
        members = set(self.members(owner))
        return tuple(user for user in persisted if user in members)

    def members(self, owner: str) -> tuple[str, ...]:
        """Configured members; a namespace nobody configured is a user."""
        return self._members.get(owner, (owner,))

    def teams(self, owner: str) -> tuple[str, ...]:
        """Configured teams; a namespace nobody configured has none."""
        return self._teams.get(owner, ())

    def codeowners(self, entries: tuple[CodeownersEntry, ...]) -> Codeowners:
        """The fake's dialect: a root ``CODEOWNERS``, GitHub-shaped."""
        if not entries:
            return Codeowners(path="CODEOWNERS", content="", notes=())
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
                    " the fake expresses one repository-wide count through"
                    " protection, not per path"
                )
        return Codeowners(
            path="CODEOWNERS",
            content="\n".join(lines) + "\n",
            notes=tuple(notes),
        )

    def user_url(self, login: str) -> str:
        """The address of *login*'s profile under the ``fake://`` scheme."""
        return f"fake://{login}"

    def set_protection(
        self, owner: str, name: str, branch: str, protection: Protection
    ) -> None:
        """Test helper: what Repository.protection answers for *branch*."""
        self._require_repo(owner, name).protections[branch] = protection

    def review(
        self, owner: str, name: str, number: int, author: str, state: ReviewState
    ) -> None:
        """Test helper: record a submitted review on a pull request."""
        pr = self._require_pr(self._require_repo(owner, name), number)
        pr.reviews.append(Review(author=author, state=state))

    def set_conflict(
        self, owner: str, name: str, number: int, conflicting: bool = True
    ) -> None:
        """Test helper: mark pull request *number* as conflicting with its base."""
        pr = self._require_pr(self._require_repo(owner, name), number)
        pr.conflict = conflicting

    def set_merge_hold(self, owner: str, name: str, number: int, hold: str) -> None:
        """Test helper: set the verbatim merge hold returned by ``merge_hold``."""
        pr = self._require_pr(self._require_repo(owner, name), number)
        pr.hold = hold

    def set_label_applied_at(
        self, owner: str, name: str, number: int, label: str, timestamp: str
    ) -> None:
        """Test helper: override or clear when *label* was applied to PR *number*."""
        pr = self._require_pr(self._require_repo(owner, name), number)
        if timestamp:
            pr.label_applied_at[label] = timestamp
        else:
            pr.label_applied_at.pop(label, None)

    def set_failure_reason(self, owner: str, name: str, job: int, reason: str) -> None:
        """Test helper: set a job's structured failure reason (GitLab-style)."""
        state = self._require_repo(owner, name)
        for run in state.runs.values():
            if run.job_id == job:
                run.failure_reason = reason
                return
        raise ForgeError(f"no job {job} in {owner}/{name}", status=404)

    def add_annotation(
        self, owner: str, name: str, job: int, annotation: Annotation
    ) -> None:
        """Test helper: attach a check-run annotation to a job (GitHub-style)."""
        state = self._require_repo(owner, name)
        for run in state.runs.values():
            if run.job_id == job:
                run.annotations.append(annotation)
                return
        raise ForgeError(f"no job {job} in {owner}/{name}", status=404)

    def create_repo(
        self,
        owner: str,
        name: str,
        *,
        private: bool = True,
        description: str = "",
    ) -> Repository:
        """Create the repository with an initialised default branch."""
        if (owner, name) in self._repos:
            raise ForgeError(
                f"repository {owner}/{name} already exists",
                status=409,
                method="POST",
                endpoint=f"/repos/{owner}/{name}",
            )
        state = _RepoState(
            owner=owner, name=name, private=private, description=description
        )
        state.branches[state.default_branch] = self._sha()
        self._repos[(owner, name)] = state
        return self.repository(owner, name)

    def get_repo(self, owner: str, name: str) -> RepoInfo | None:
        """The repository's settings, or None when it does not exist."""
        state = self._repos.get((owner, name))
        if state is None:
            return None
        return RepoInfo(
            owner=state.owner,
            name=state.name,
            default_branch=state.default_branch,
            private=state.private,
        )

    def delete_repo(self, owner: str, name: str) -> None:
        """Delete the repository; a repository already gone is success."""
        self._repos.pop((owner, name), None)

    def fork_repo(self, owner: str, name: str, *, into: str = "") -> Repository:
        """Fork *owner*/*name* into the authenticated user or *into* namespace."""
        source = self._require_repo(owner, name)
        target_owner = into or self._user
        if (target_owner, name) in self._repos:
            raise ForgeError(
                f"repository {target_owner}/{name} already exists",
                status=409,
                method="POST",
                endpoint=f"/repos/{owner}/{name}/forks",
            )
        forked = _RepoState(
            owner=target_owner,
            name=name,
            default_branch=source.default_branch,
            private=source.private,
            description=source.description,
            branches=dict(source.branches),
        )
        self._repos[(target_owner, name)] = forked
        return self.repository(target_owner, name)

    def close(self) -> None:
        """Mark the in-memory forge closed (idempotent)."""
        self.closed = True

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

    # -- the driver half ---------------------------------------------------

    def push(
        self,
        owner: str,
        name: str,
        branch: str,
        *,
        outcome: Outcome = "success",
        sha: str = "",
    ) -> str:
        """Simulate a git push: a new head sha on *branch*, CI starting.

        Creates the branch when it is new, moves its head to *sha*
        (a rig pairing the fake with a real repository passes the
        real commit, so sha-keyed reads agree across the seam) or a
        fresh deterministic one, and queues one run for that sha, as
        a push trigger would. The run stays queued until
        livery.forge.testing.FakeForge.settle applies *outcome* (a
        ``hang`` outcome is released to success there, or cancelled
        through the protocol). Returns the new head sha.
        """
        state = self._require_repo(owner, name)
        sha = sha or self._sha()
        state.branches[branch] = sha
        self._start_run(
            state, sha, workflow="ci.yml", event="push", outcome=outcome, ref=branch
        )
        return sha

    def branch_sha(self, owner: str, name: str, branch: str) -> str:
        """What *branch* points at, empty when there is no such branch.

        The counterpart of livery.forge.testing.FakeForge.push, for a
        test that has to name a head it did not push: what a merge
        left on the base, which is the sha the base's own runs are
        filed under.
        """
        return self._require_repo(owner, name).branches.get(branch, "")

    def create_tag(self, owner: str, name: str, tag: str) -> None:
        """Simulate a tag push: *tag* at the default branch's head."""
        state = self._require_repo(owner, name)
        state.tags[tag] = state.branches[state.default_branch]

    def start_runs(self, owner: str, name: str, sha: str) -> None:
        """Simulate a runner taking every queued run for *sha*; none settles."""
        state = self._require_repo(owner, name)
        for run_state in state.runs.values():
            if run_state.head_sha == sha and run_state.status == "queued":
                run_state.status = "running"
                run_state.started_at = _stamp(run_state.id * 60 + 3)

    def set_run_jobs(
        self, owner: str, name: str, run: int, jobs: tuple[Job, ...]
    ) -> None:
        """Test helper: override the jobs returned for *run* and its status fold.

        Allows modeling multi-job workflows and intermediate states such as a
        completed ``legs`` job before downstream ``check`` and ``gate`` jobs
        have been created.
        """
        run_state = self._require_run(self._require_repo(owner, name), run)
        run_state.jobs = tuple(jobs)

    def add_workflow_run(
        self,
        owner: str,
        name: str,
        sha: str,
        *,
        workflow: str,
        event: str = "push",
        status: RunStatus = "completed",
        conclusion: Conclusion = "success",
        jobs: tuple[Job, ...] = (),
        ref: str = "",
    ) -> int:
        """Test helper: add an extra workflow run (with optional explicit jobs)."""
        state = self._require_repo(owner, name)
        run = self._start_run(
            state,
            sha,
            workflow=workflow,
            event=event,
            outcome="failure" if conclusion == "failure" else "success",
            ref=ref,
        )
        run.status = status
        run.conclusion = conclusion if status == "completed" else ""
        if status != "queued":
            run.started_at = _stamp(run.id * 60 + 3)
        if status == "completed":
            run.completed_at = _stamp(run.id * 60 + 33)
        if jobs:
            run.jobs = tuple(jobs)
        return run.id

    def set_outcome(self, owner: str, name: str, sha: str, outcome: Outcome) -> None:
        """Change what CI will do with every run for *sha* that has not settled.

        A re-run reaches the outcome set here when it settles, so a
        rig can make the second attempt of a red run pass, as a
        flaky runner would.
        """
        state = self._require_repo(owner, name)
        for run_state in state.runs.values():
            if run_state.head_sha == sha and run_state.status != "completed":
                run_state.outcome = outcome

    def settle(self, owner: str, name: str, sha: str) -> None:
        """Simulate CI settling: every run for *sha* reaches its outcome.

        A held (``hang``) run is released and concludes success, per
        the driver contract. While
        livery.forge.testing.Faults.wedge_status_queue holds, the
        results are silently dropped and the runs stay queued, which
        is what a wedged queue does to finished jobs. Settle again
        after clearing the fault.
        """
        state = self._require_repo(owner, name)
        if self.faults.wedge_status_queue:
            return
        for run_state in state.runs.values():
            if run_state.head_sha != sha or run_state.status == "completed":
                continue
            conclusion: Conclusion = (
                "success" if run_state.outcome == "hang" else run_state.outcome
            )
            run_state.status = "completed"
            run_state.conclusion = conclusion
            run_state.jobs = None
            run_state.log = f"job {run_state.job_id} concluded {conclusion}"
            # The settled run is timed like a real one: queued three
            # seconds, then a thirty-second job of one step.
            run_state.started_at = _stamp(run_state.id * 60 + 3)
            run_state.completed_at = _stamp(run_state.id * 60 + 33)
            run_state.steps = (
                Step("gate", conclusion, run_state.started_at, run_state.completed_at),
            )
        self._settle(state)

    def comment_bodies(
        self, owner: str, name: str, number: int, *, kind: Literal["pr", "issue"]
    ) -> tuple[str, ...]:
        """The comments posted on one pull request or issue, oldest first."""
        state = self._require_repo(owner, name)
        if kind == "pr":
            return tuple(self._require_pr(state, number).comments)
        return tuple(self._require_issue(state, number).comments)

    # -- internals ---------------------------------------------------------

    def _sha(self) -> str:
        sha = f"{self._next_sha:040x}"
        self._next_sha += 1
        return sha

    def _event_stamp(self) -> str:
        stamp = _stamp(self._next_event * 60)
        self._next_event += 1
        return stamp

    def _start_run(
        self,
        state: _RepoState,
        sha: str,
        *,
        workflow: str,
        event: str,
        outcome: Outcome = "success",
        ref: str = "",
    ) -> _RunState:
        run = _RunState(
            id=self._next_run,
            workflow=workflow,
            head_sha=sha,
            event=event,
            ref=ref,
            status="queued",
            conclusion="",
            job_id=self._next_job,
            outcome=outcome,
            # Deterministic times, a minute apart per run: a forge
            # says when it accepted a run, so the fake does too.
            created_at=_stamp(self._next_run * 60),
        )
        self._next_run += 1
        self._next_job += 1
        state.runs[run.id] = run
        return run

    def _require_repo(self, owner: str, name: str) -> _RepoState:
        state = self._repos.get((owner, name))
        if state is None:
            raise ForgeError(
                f"no repository {owner}/{name} on this forge",
                status=404,
                endpoint=f"/repos/{owner}/{name}",
            )
        return state

    def _require_pr(self, state: _RepoState, number: int) -> _PullRequestState:
        pr = state.prs.get(number)
        if pr is None:
            raise ForgeError(
                f"no pull request {number} in {state.owner}/{state.name}",
                status=404,
            )
        return pr

    def _require_issue(self, state: _RepoState, number: int) -> _IssueState:
        issue = state.issues.get(number)
        if issue is None:
            raise ForgeError(
                f"no issue {number} in {state.owner}/{state.name}",
                status=404,
            )
        return issue

    def _require_run(self, state: _RepoState, run: int) -> _RunState:
        run_state = state.runs.get(run)
        if run_state is None:
            raise ForgeError(f"no run {run} in {state.owner}/{state.name}", status=404)
        return run_state

    def _derived_status(self, state: _RepoState, sha: str) -> CombinedStatus:
        runs = [
            run
            for run in state.runs.values()
            if run.head_sha == sha
            # A skipped run is not a verdict, exactly as the real
            # folds hold: it must never turn an unreported commit
            # green.
            and not (run.status == "completed" and run.conclusion == "skipped")
        ]
        if not runs:
            return CombinedStatus(state="none", contexts=0)
        statuses: list[tuple[RunStatus, Conclusion]] = []
        for run in runs:
            if run.jobs is not None:
                for job in run.jobs:
                    if job.status == "completed" and job.conclusion == "skipped":
                        continue
                    statuses.append((job.status, job.conclusion))
            else:
                statuses.append((run.status, run.conclusion))
        if not statuses:
            return CombinedStatus(state="none", contexts=0)
        if any(st != "completed" for st, _ in statuses):
            return CombinedStatus(state="pending", contexts=len(statuses))
        if all(conc == "success" for _, conc in statuses):
            return CombinedStatus(state="success", contexts=len(statuses))
        return CombinedStatus(state="failure", contexts=len(statuses))

    def _settle(self, state: _RepoState) -> None:
        """Merge every armed pull request whose checks are green.

        The server-side half of auto-merge, run after every state
        change a real forge would evaluate the schedule on. A base
        protection requiring approvals holds the merge until enough
        approving reviews exist, as the real forges do: green and
        armed with reviews missing is the parked state the
        awaiting-approvals verdict reads.
        """
        for number in list(state.armed):
            pr = state.prs[number]
            if pr.state != "open":
                state.armed.pop(number)
                continue
            # Auto-merge judges the branch's current head, as the real
            # forges do; the stored sha may predate a re-push.
            head = state.branches.get(pr.head_branch, pr.head_sha)
            if self._derived_status(state, head).state != "success":
                continue
            protection = state.protections.get(pr.base_branch)
            if protection is not None and protection.required_approvals > 0:
                approved = {
                    review.author for review in pr.reviews if review.state == "approved"
                }
                if len(approved) < protection.required_approvals:
                    continue  # parked: the arm survives, reviews decide
            state.armed.pop(number)
            self._merge(state, pr)

    def _merge(self, state: _RepoState, pr: _PullRequestState) -> None:
        # Freeze the head at the merge: an open pull request tracks its
        # branch, and this is the moment tracking stops.
        pr.head_sha = state.branches.get(pr.head_branch, pr.head_sha)
        pr.state = "closed"
        pr.merged = True
        # The squash: a new commit on the base, which is what the base's
        # own runs are then filed under, and the only thing that leads
        # from a pull request to what ran after it.
        pr.merged_sha = self._sha()
        state.branches[pr.base_branch] = pr.merged_sha
        pr.events.append(ScheduleEvent(kind="merged", actor="fake-user"))
        if state.delete_branch_on_merge:
            state.branches.pop(pr.head_branch, None)
            # The strictest conforming behaviour: a forge may clear the
            # head ref once the branch is auto-deleted, so the fake
            # does, and nothing downstream can rely on finding a merged
            # pull request by branch name.
            pr.head_branch = ""


class _FakeRepository:
    """The livery.forge.Repository view onto one FakeForge repository."""

    def __init__(self, fake: FakeForge, owner: str, name: str) -> None:
        self._owner = owner
        self._name = name
        self.pr: PullRequests = _FakePullRequests(fake, owner, name)
        self.checks: Checks = _FakeChecks(fake, owner, name)
        self.issue: Issues = _FakeIssues(fake, owner, name)
        self.release: Releases = _FakeReleases(fake, owner, name)
        self.schedule: Schedules = _FakeSchedules(fake, owner, name)
        self.variables: Variables = _FakeVariables(fake, owner, name)
        self._fake = fake

    @property
    def owner(self) -> str:
        """The owner the view is bound to."""
        return self._owner

    @property
    def name(self) -> str:
        """The repository name the view is bound to."""
        return self._name

    def rate_budget(self) -> RateBudget | None:
        """The budget the fake was told to report: its ``budget`` attribute."""
        return self._fake.budget

    def ensure_pages(self, *, build_type: str = "workflow") -> None:
        """Record the Pages state the way the forge would."""
        state = self._fake._require_repo(self._owner, self._name)
        state.pages_build_type = build_type

    def configure(self, config: RepoConfig) -> None:
        """Apply the stated fields; leave None fields untouched."""
        if (
            config.min_approvals is not None
            or config.require_codeowner_review is not None
        ) and not self._fake.supports("min_approvals"):
            # Refused before anything applies, like the other
            # capability gates: assert nothing you will refuse.
            raise Unsupported(
                "this forge cannot require approving reviews"
                " (capability: min_approvals)"
            )
        if config.dismiss_stale_reviews is not None and not self._fake.supports(
            "dismiss_stale_reviews"
        ):
            raise Unsupported(
                "this forge cannot dismiss stale approving reviews"
                " (capability: dismiss_stale_reviews)"
            )

        state = self._fake._require_repo(self._owner, self._name)
        if config.required_contexts is not None and not self._fake.supports(
            "required_contexts"
        ):
            raise Unsupported(
                "this forge cannot name required check contexts in branch"
                " protection (capability: required_contexts)"
            )
        if config.secrets is not None and not self._fake.supports("ci_secrets"):
            raise Unsupported(
                "this forge cannot store CI secrets (capability: ci_secrets)"
            )
        if (
            config.environments is not None or config.environment_secrets is not None
        ) and not self._fake.supports("scoped_secrets"):
            raise Unsupported(
                "this forge cannot scope CI secrets to protected branches"
                " (capability: scoped_secrets)"
            )
        if config.environment_secrets is not None and not self._fake.supports(
            "ci_secrets"
        ):
            raise Unsupported(
                "this forge cannot store CI secrets (capability: ci_secrets)"
            )
        if config.default_branch is not None:
            state.default_branch = config.default_branch
            state.branches.setdefault(config.default_branch, self._fake._sha())
        if config.squash_only is not None:
            state.squash_only = config.squash_only
        if config.delete_branch_on_merge is not None:
            state.delete_branch_on_merge = config.delete_branch_on_merge
        if config.allow_auto_merge is not None:
            state.allow_auto_merge = config.allow_auto_merge
        if config.require_pipeline_success is not None:
            state.require_pipeline_success = config.require_pipeline_success
        if (
            config.min_approvals is not None
            or config.require_codeowner_review is not None
            or config.dismiss_stale_reviews is not None
            or config.block_on_outdated is not None
        ):
            branch = state.default_branch
            current = state.protections.get(branch, Protection())
            state.protections[branch] = Protection(
                required_approvals=(
                    config.min_approvals
                    if config.min_approvals is not None
                    else current.required_approvals
                ),
                require_codeowner_review=(
                    config.require_codeowner_review
                    if config.require_codeowner_review is not None
                    else current.require_codeowner_review
                ),
                dismiss_stale_reviews=(
                    config.dismiss_stale_reviews
                    if config.dismiss_stale_reviews is not None
                    else current.dismiss_stale_reviews
                ),
                block_on_outdated=(
                    config.block_on_outdated
                    if config.block_on_outdated is not None
                    else current.block_on_outdated
                ),
                block_on_rejected=current.block_on_rejected,
                required_contexts=current.required_contexts,
            )
        if config.protected_tag_patterns is not None:
            state.protected_tag_patterns = config.protected_tag_patterns
            required_users = tuple(
                dict.fromkeys(
                    user
                    for user in (
                        self._fake.whoami(),
                        *(config.protected_tag_users or ()),
                    )
                    if user
                )
            )
            for pattern in config.protected_tag_patterns:
                existing_users = state.protected_tag_whitelists.get(pattern, ())
                state.protected_tag_whitelists[pattern] = tuple(
                    dict.fromkeys([*existing_users, *required_users])
                )
        if config.required_contexts is not None:
            state.required_contexts = config.required_contexts
            # Asserting contexts creates the branch protection, as it
            # does on the real forges, so the protection read answers.
            existing = state.protections.get(state.default_branch)
            state.protections[state.default_branch] = Protection(
                required_approvals=existing.required_approvals if existing else 0,
                require_codeowner_review=(
                    existing.require_codeowner_review if existing else None
                ),
                dismiss_stale_reviews=(
                    existing.dismiss_stale_reviews if existing else False
                ),
                block_on_outdated=existing.block_on_outdated if existing else False,
                block_on_rejected=existing.block_on_rejected if existing else False,
                required_contexts=config.required_contexts,
            )
        if config.secrets is not None:
            state.secrets.update(config.secrets)
        if config.environments is not None:
            for env in config.environments:
                state.environments[env.name] = EnvironmentInfo(
                    name=env.name,
                    protected_branches_only=env.protected_branches_only,
                )
        if config.environment_secrets is not None:
            for env_name, items in config.environment_secrets.items():
                state.environments.setdefault(
                    env_name,
                    EnvironmentInfo(name=env_name, protected_branches_only=False),
                )
                state.environment_secrets.setdefault(env_name, {}).update(items)
        if config.variables is not None:
            state.variables.update(config.variables)
        if config.labels is not None:
            for label in config.labels:
                state.labels[label.name] = label

    def tags(self, prefix: str = "") -> tuple[str, ...]:
        """Every tag name starting with *prefix*, in creation order."""
        state = self._fake._require_repo(self._owner, self._name)
        return tuple(tag for tag in state.tags if tag.startswith(prefix))

    def branch_exists(self, branch: str) -> bool:
        """Whether *branch* exists."""
        state = self._fake._require_repo(self._owner, self._name)
        return branch in state.branches

    def branch_sha(self, branch: str) -> str | None:
        """The head commit SHA of *branch*, or None when *branch* does not exist."""
        state = self._fake._require_repo(self._owner, self._name)
        return state.branches.get(branch)

    def protection(self, branch: str) -> Protection | None:
        """The protection set through FakeForge.set_protection, or None."""
        state = self._fake._require_repo(self._owner, self._name)
        return state.protections.get(branch)

    def environments(self) -> tuple[EnvironmentInfo, ...]:
        """Deployment environments configured on this repository."""
        state = self._fake._require_repo(self._owner, self._name)
        return tuple(state.environments.values())

    def default_workflow_permissions(self) -> str:
        """Default Actions workflow permission (``read``, ``write``, or ``''``)."""
        state = self._fake._require_repo(self._owner, self._name)
        return state.workflow_permissions

    def delete_environment(self, name: str) -> None:
        """Delete deployment environment *name*; idempotent when absent."""
        state = self._fake._require_repo(self._owner, self._name)
        state.environments.pop(name, None)
        state.environment_secrets.pop(name, None)

    def secret_names(self, *, environment: str = "") -> tuple[SecretInfo, ...]:
        """Stored CI secret names at repository scope or within *environment*."""
        state = self._fake._require_repo(self._owner, self._name)
        if not environment:
            return tuple(
                SecretInfo(name=name, environment="", protected=False)
                for name in sorted(state.secrets)
            )
        env = state.environments.get(environment)
        protected = env.protected_branches_only if env is not None else False
        return tuple(
            SecretInfo(name=name, environment=environment, protected=protected)
            for name in sorted(state.environment_secrets.get(environment, ()))
        )

    def delete_secret(self, name: str, *, environment: str = "") -> None:
        """Delete CI secret *name* from *environment* or repository scope."""
        state = self._fake._require_repo(self._owner, self._name)
        if environment:
            if not self._fake.supports("scoped_secrets"):
                raise Unsupported(
                    "this forge cannot scope CI secrets to protected branches"
                    " (capability: scoped_secrets)"
                )
            env_secrets = state.environment_secrets.get(environment)
            if env_secrets is not None:
                env_secrets.pop(name, None)
            return
        state.secrets.pop(name, None)

    def web_url(self) -> str:
        """The repository's home page under the ``fake://`` scheme."""
        return f"fake://{self._owner}/{self._name}"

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
        """Delete *branch*; a branch already gone is success."""
        state = self._fake._require_repo(self._owner, self._name)
        state.branches.pop(branch, None)


class _FakePullRequests:
    """The pull request operations of one FakeForge repository."""

    def __init__(self, fake: FakeForge, owner: str, name: str) -> None:
        self._fake = fake
        self._owner = owner
        self._name = name

    def _state(self) -> _RepoState:
        return self._fake._require_repo(self._owner, self._name)

    def _as_pull_request(self, pr: _PullRequestState) -> PullRequest:
        # An open pull request's head follows its branch, as on the real
        # forges; a merged or closed one keeps the sha it ended with.
        head_sha = pr.head_sha
        if pr.state == "open" and not pr.merged:
            head_state = (
                self._fake._repos.get((pr.head_repo, self._name), self._state())
                if pr.head_repo
                else self._state()
            )
            head_sha = head_state.branches.get(pr.head_branch, pr.head_sha)
        return PullRequest(
            number=pr.number,
            title=pr.title,
            body=pr.body,
            state=pr.state,
            merged=pr.merged,
            head_branch=pr.head_branch,
            head_sha=head_sha,
            base_branch=pr.base_branch,
            url=f"fake://{self._owner}/{self._name}/pulls/{pr.number}",
            author=pr.author,
            merged_sha=pr.merged_sha,
            labels=tuple(pr.labels),
            created_at=pr.created_at,
            is_fork=bool(pr.head_repo),
        )

    def open(
        self,
        head: str,
        base: str,
        title: str,
        body: str = "",
        *,
        head_repo: str = "",
    ) -> PullRequest:
        """Open a pull request from *head* into *base*."""
        state = self._state()
        if base not in state.branches:
            raise ForgeError(
                f"branch {base} does not exist in {self._owner}/{self._name}",
                status=422,
            )
        fork_owner = head_repo if head_repo and head_repo != self._owner else ""
        head_state = (
            self._fake._require_repo(fork_owner, self._name) if fork_owner else state
        )
        if head not in head_state.branches:
            owner_shown = fork_owner or self._owner
            raise ForgeError(
                f"branch {head} does not exist in {owner_shown}/{self._name}",
                status=422,
            )
        for pr in state.prs.values():
            if (
                pr.state == "open"
                and pr.head_branch == head
                and pr.head_repo == fork_owner
            ):
                raise ForgeError(
                    f"an open pull request for {head} already exists: #{pr.number}",
                    status=409,
                )
        pr = _PullRequestState(
            number=state.next_pr,
            title=title,
            body=body,
            state="open",
            merged=False,
            head_branch=head,
            head_sha=head_state.branches[head],
            base_branch=base,
            head_repo=fork_owner,
            base_sha=state.branches[base],
            created_at=self._fake._event_stamp(),
        )
        state.next_pr += 1
        state.prs[pr.number] = pr
        return self._as_pull_request(pr)

    def find_by_head(
        self,
        branch: str,
        *,
        state: StateFilter = "open",
        head_repo: str = "",
    ) -> PullRequest | None:
        """The pull request whose head branch is *branch*, or None."""
        fork_owner = head_repo if head_repo and head_repo != self._owner else ""
        for pr in self._state().prs.values():
            if (
                pr.head_branch == branch
                and pr.head_repo == fork_owner
                and _matches(pr.state, state)
            ):
                return self._as_pull_request(pr)
        return None

    def find_by_head_sha(self, sha: str) -> PullRequest | None:
        """The pull request whose head commit is *sha*, or None."""
        for pr in self._state().prs.values():
            if pr.head_sha == sha:
                return self._as_pull_request(pr)
        return None

    def get(self, number: int) -> PullRequest | None:
        """The pull request *number*, or None."""
        pr = self._state().prs.get(number)
        return None if pr is None else self._as_pull_request(pr)

    def list(self, *, state: StateFilter = "open") -> tuple[PullRequest, ...]:
        """The pull requests in *state*, newest first; ``closed`` holds the merged."""
        prs = sorted(self._state().prs.values(), key=lambda pr: pr.number, reverse=True)
        return tuple(
            self._as_pull_request(pr) for pr in prs if _matches(pr.state, state)
        )

    def update_title(self, number: int, title: str) -> None:
        """Retitle pull request *number*."""
        self._fake._require_pr(self._state(), number).title = title

    def update_body(self, number: int, body: str) -> None:
        """Replace the description of pull request *number*."""
        self._fake._require_pr(self._state(), number).body = body

    def close(self, number: int) -> None:
        """Close pull request *number*; closing a closed one is success."""
        state = self._state()
        pr = self._fake._require_pr(state, number)
        if pr.state == "open":
            # Tracking stops here, as at a merge.
            head_state = (
                self._fake._repos.get((pr.head_repo, self._name), state)
                if pr.head_repo
                else state
            )
            pr.head_sha = head_state.branches.get(pr.head_branch, pr.head_sha)
            pr.events.append(ScheduleEvent(kind="closed", actor="fake-user"))
        pr.state = "closed"

    def reopen(self, number: int) -> None:
        """Reopen the closed, unmerged pull request *number*."""
        pr = self._fake._require_pr(self._state(), number)
        if pr.merged:
            raise ForgeError(
                f"pull request {number} has merged and cannot reopen",
                status=422,
            )
        pr.state = "open"

    def merge_now(
        self,
        number: int,
        *,
        title: str,
        message: str = "",
        expected_head: str = "",
    ) -> None:
        """Merge pull request *number* immediately; a merged one is success."""
        state = self._state()
        pr = self._fake._require_pr(state, number)
        if pr.merged:
            return
        if pr.state != "open":
            raise ForgeError(f"pull request {number} is not open", status=405)
        head_state = (
            self._fake._repos.get((pr.head_repo, self._name), state)
            if pr.head_repo
            else state
        )
        current_head = head_state.branches.get(pr.head_branch, pr.head_sha)
        if expected_head and current_head != expected_head:
            raise ForgeError(
                f"pull request {number}: head commit {current_head}"
                f" does not match expected {expected_head}",
                status=409,
            )
        if pr.conflict:
            raise ForgeError(
                f"pull request {number}: merge conflict between {pr.base_branch}"
                f" and {pr.head_branch}",
                status=409,
            )
        protection = state.protections.get(pr.base_branch)
        if (
            protection is not None
            and protection.block_on_outdated
            and pr.base_sha
            and state.branches.get(pr.base_branch, "") != pr.base_sha
        ):
            raise ForgeError(
                f"pull request {number}: head branch is behind {pr.base_branch}",
                status=405,
            )
        if self._fake.faults.merge_405_window > 0:
            self._fake.faults.merge_405_window -= 1
            # Gitea's own words for the recompute window, so a
            # message-routing caller is exercised on the real text.
            raise ForgeError(
                f"pull request {number}: Please try again later"
                " (a mergeability recompute is in flight)",
                status=405,
            )
        if (
            state.required_contexts or state.require_pipeline_success
        ) and self._fake._derived_status(state, pr.head_sha).state != "success":
            # Gitea's own words for the protection refusal.
            raise ForgeError(
                f"pull request {number}: not all required status checks successful",
                status=405,
            )
        pr.title = title or pr.title
        self._fake._merge(state, pr)
        state.armed.pop(number, None)

    def arm(self, number: int, *, title: str, message: str = "") -> None:
        """Schedule pull request *number* to merge when green."""
        state = self._state()
        pr = self._fake._require_pr(state, number)
        if not self._fake.supports("auto_merge"):
            raise Unsupported(
                "this forge cannot schedule a merge (capability: auto_merge)"
            )
        if pr.state != "open":
            raise ForgeError(f"pull request {number} is not open", status=405)
        if pr.conflict:
            raise ForgeError(
                f"pull request {number}: merge conflict between {pr.base_branch}"
                f" and {pr.head_branch}",
                status=409,
            )
        protection = state.protections.get(pr.base_branch)
        if (
            protection is not None
            and protection.block_on_outdated
            and pr.base_sha
            and state.branches.get(pr.base_branch, "") != pr.base_sha
        ):
            raise ForgeError(
                f"pull request {number}: head branch is behind {pr.base_branch}",
                status=405,
            )
        if self._fake.faults.merge_405_window > 0:
            # The real endpoint is the merge endpoint, so the
            # recompute window refuses the arm the same way.
            self._fake.faults.merge_405_window -= 1
            raise ForgeError(
                f"pull request {number}: Please try again later"
                " (a mergeability recompute is in flight)",
                status=405,
            )
        if self._fake.faults.lose_arm_schedule > 0:
            self._fake.faults.lose_arm_schedule -= 1
            return
        state.armed[number] = (title, message)
        pr.events.append(ScheduleEvent(kind="scheduled", actor="fake-user"))
        self._fake._settle(state)

    def disarm(self, number: int) -> bool:
        """Cancel a scheduled merge; True when one was cancelled."""
        state = self._state()
        pr = self._fake._require_pr(state, number)
        cancelled = state.armed.pop(number, None) is not None
        if cancelled:
            pr.events.append(ScheduleEvent(kind="unscheduled", actor="fake-user"))
        return cancelled

    def is_armed(self, number: int) -> bool:
        """Whether pull request *number* has a merge scheduled."""
        state = self._state()
        pr = self._fake._require_pr(state, number)
        return number in state.armed and pr.state == "open"

    def merge_hold(self, number: int) -> str:
        """Published hold state, or empty when nothing holds the pull request."""
        state = self._state()
        pr = self._fake._require_pr(state, number)
        if self._fake.faults.computing_mergeability > 0:
            self._fake.faults.computing_mergeability -= 1
            return "unknown"
        if pr.hold:
            return pr.hold
        if pr.conflict:
            return "conflict"
        if (
            pr.state == "open"
            and pr.base_sha
            and state.branches.get(pr.base_branch, "") != pr.base_sha
        ):
            return "behind"
        return ""

    def reviews(self, number: int) -> tuple[Review, ...]:
        """The submitted reviews on pull request *number*."""
        return tuple(self._fake._require_pr(self._state(), number).reviews)

    def schedule_events(self, number: int) -> tuple[ScheduleEvent, ...]:
        """The merge-scheduling history, oldest first."""
        if not self._fake.supports("schedule_events"):
            raise Unsupported(
                "this forge keeps no readable scheduling history"
                " (capability: schedule_events)"
            )
        return tuple(self._fake._require_pr(self._state(), number).events)

    def comment(self, number: int, body: str) -> None:
        """Post *body* on pull request *number*."""
        self._fake._require_pr(self._state(), number).comments.append(body)

    def add_labels(self, number: int, names: tuple[str, ...]) -> None:
        """Put *names* on pull request *number*; each must exist on the repository."""
        state = self._state()
        refuse_unknown_labels(names, state.labels, f"{self._owner}/{self._name}")
        pr = self._fake._require_pr(state, number)
        for name in names:
            if name not in pr.labels:
                pr.labels.append(name)
                pr.label_applied_at[name] = self._fake._event_stamp()

    def remove_label(self, number: int, name: str) -> None:
        """Remove *name* from pull request *number*; absent label is a no-op."""
        pr = self._fake._require_pr(self._state(), number)
        if name in pr.labels:
            pr.labels.remove(name)
        pr.label_applied_at.pop(name, None)

    def label_applied_at(self, number: int, label: str) -> str:
        """When *label* was most recently applied to PR *number*, or ``""``."""
        pr = self._state().prs.get(number)
        if pr is None:
            return ""
        return pr.label_applied_at.get(label, "")

    def update_branch(self, number: int) -> None:
        """Advance pull request *number* onto its base; refuse conflicts with 409."""
        state = self._state()
        pr = self._fake._require_pr(state, number)
        if pr.state != "open":
            raise ForgeError(f"pull request {number} is not open", status=405)
        if pr.conflict:
            raise ForgeError(
                f"pull request {number}: merge conflict between {pr.base_branch}"
                f" and {pr.head_branch}",
                status=409,
            )
        current_base = state.branches.get(pr.base_branch, "")
        if pr.base_sha == current_base:
            return
        head_state = (
            self._fake._repos.get((pr.head_repo, self._name), state)
            if pr.head_repo
            else state
        )
        new_sha = self._fake._sha()
        head_state.branches[pr.head_branch] = new_sha
        pr.head_sha = new_sha
        pr.base_sha = current_base
        pr.events.append(ScheduleEvent(kind="pushed", actor="fake-user"))
        self._fake._start_run(
            state,
            new_sha,
            workflow="ci.yml",
            event="pull_request",
            outcome="success",
            ref=pr.head_branch,
        )

    def is_behind(self, number: int) -> bool:
        """Whether pull request *number*'s base branch has advanced past its base."""
        state = self._state()
        pr = state.prs.get(number)
        if pr is None or pr.state != "open":
            return False
        current_base = state.branches.get(pr.base_branch, "")
        return bool(pr.base_sha and current_base and current_base != pr.base_sha)

    def head_ref(self, number: int) -> str:
        """The fetch ref for pull request *number*."""
        return f"refs/pull/{number}/head"


class _FakeChecks:
    """The CI operations of one FakeForge repository."""

    def __init__(self, fake: FakeForge, owner: str, name: str) -> None:
        self._fake = fake
        self._owner = owner
        self._name = name

    def _state(self) -> _RepoState:
        return self._fake._require_repo(self._owner, self._name)

    def status(self, sha: str) -> CombinedStatus:
        """The combined verdict for *sha*, faults applied."""
        state = self._state()
        self._fake.faults.drop(
            f"/repos/{self._owner}/{self._name}/commits/{sha}/status"
        )
        if self._fake.faults.slow_status_reads > 0:
            self._fake.faults.slow_status_reads -= 1
            return CombinedStatus(state="none", contexts=0)
        return self._fake._derived_status(state, sha)

    def runs(
        self,
        *,
        head_sha: str = "",
        event: str = "",
        workflow: str = "",
        limit: int = 0,
    ) -> tuple[Run, ...]:
        """The repository's runs, newest first; the newest *limit* when given."""
        state = self._state()
        self._fake.faults.drop(f"/repos/{self._owner}/{self._name}/actions/runs")
        selected = [
            run
            for run in state.runs.values()
            if (not head_sha or run.head_sha == head_sha)
            and (not event or run.event == event)
            and (not workflow or run.workflow.rsplit("/", 1)[-1] == workflow)
        ]
        selected.sort(key=lambda run: run.id, reverse=True)
        if limit:
            selected = selected[:limit]
        return tuple(
            Run(
                id=run.id,
                workflow=run.workflow,
                head_sha=run.head_sha,
                event=run.event,
                status=run.status,
                conclusion=run.conclusion,
                url=f"fake://{self._owner}/{self._name}/runs/{run.id}",
                created_at=run.created_at,
                started_at=run.started_at,
                completed_at=run.completed_at,
                ref=run.ref,
                attempt=run.attempt,
            )
            for run in selected
        )

    def jobs(self, run: int) -> tuple[Job, ...]:
        """Every job of run *run*: one, in this fake."""
        run_state = self._fake._require_run(self._state(), run)
        if self._fake.faults.stale_job_reads > 0:
            self._fake.faults.stale_job_reads -= 1
            return (
                Job(
                    id=run_state.job_id,
                    name="gate",
                    status="running",
                    conclusion="",
                    started_at=run_state.started_at,
                    completed_at="",
                    steps=run_state.steps,
                    failure_reason="",
                ),
            )
        if run_state.jobs is not None:
            return run_state.jobs
        return (
            Job(
                id=run_state.job_id,
                name="gate",
                status=run_state.status,
                conclusion=run_state.conclusion,
                started_at=run_state.started_at,
                completed_at=run_state.completed_at,
                steps=run_state.steps,
                failure_reason=run_state.failure_reason,
            ),
        )

    def job_log(self, job: int) -> str:
        """The log text of job *job*."""
        state = self._state()
        for run in state.runs.values():
            if run.job_id == job:
                return run.log
        raise ForgeError(f"no job {job} in {self._owner}/{self._name}", status=404)

    def job_annotations(self, job: int) -> tuple[Annotation, ...]:
        """Structured annotations of job *job*; capability-gated."""
        if not self._fake.supports("job_annotations"):
            raise Unsupported(
                "this forge exposes no job annotations (capability: job_annotations)"
            )
        state = self._state()
        for run in state.runs.values():
            if run.job_id == job:
                return tuple(run.annotations)
        raise ForgeError(f"no job {job} in {self._owner}/{self._name}", status=404)

    def rerun(self, run: int, *, failed_only: bool = True) -> None:
        """Reset the completed run *run* to queued for another attempt."""
        run_state = self._fake._require_run(self._state(), run)
        if run_state.status != "completed":
            raise ForgeError(
                f"run {run} is still in progress: nothing to re-run yet",
                status=409,
            )
        run_state.status = "queued"
        run_state.conclusion = ""
        run_state.log = ""
        run_state.failure_reason = ""
        run_state.annotations.clear()
        run_state.attempt += 1

    def cancel_run(self, run: int, *, force: bool = False) -> None:
        """Cancel run *run*; ``force`` needs the force_cancel capability."""
        if force and not self._fake.supports("force_cancel"):
            raise Unsupported(
                "this forge cannot force-cancel a run"
                " (capability: force_cancel); plain cancel is available"
            )
        state = self._state()
        run_state = self._fake._require_run(state, run)
        if run_state.status == "completed":
            raise ForgeError(
                f"run {run} is already terminal and cannot be cancelled",
                status=409,
            )
        run_state.status = "completed"
        run_state.conclusion = "cancelled"
        run_state.log = f"job {run_state.job_id} cancelled"
        self._fake._settle(state)

    def dispatch(
        self,
        workflow: str,
        *,
        ref: str,
        inputs: Mapping[str, str] | None = None,
        outcome: Outcome = "success",
    ) -> int | None:
        """Queue a run of *workflow* at *ref*; its id under ``dispatch_names_run``.

        ``outcome`` is the fake's test knob, as on
        livery.forge.testing.FakeForge.push: the run reaches it when
        the sha settles.
        """
        state = self._state()
        sha = state.branches.get(ref) or state.tags.get(ref)
        if sha is None:
            raise ForgeError(
                f"ref {ref} does not exist in {self._owner}/{self._name}",
                status=404,
            )
        run = self._fake._start_run(
            state,
            sha,
            workflow=workflow,
            event="workflow_dispatch",
            outcome=outcome,
            ref=ref,
        )
        return run.id if self._fake.dispatch_names_run else None


class _FakeSchedules:
    """The pipeline schedules of one FakeForge repository, in memory."""

    def __init__(self, fake: FakeForge, owner: str, name: str) -> None:
        self._fake = fake
        self._owner = owner
        self._name = name

    def _require(self) -> dict[str, Schedule]:
        if not self._fake.supports("pipeline_schedules"):
            raise Unsupported(
                "this fake keeps its clock in the workflow file"
                " (capability: pipeline_schedules)"
            )
        return self._fake._require_repo(self._owner, self._name).schedules

    def list(self) -> tuple[Schedule, ...]:
        """Every schedule, in creation order."""
        return tuple(self._require().values())

    def ensure(
        self,
        description: str,
        *,
        ref: str,
        cron: str,
        inputs: Mapping[str, str] | None = None,
    ) -> Schedule:
        """Create or update the schedule described *description*."""
        schedules = self._require()
        state = self._fake._require_repo(self._owner, self._name)
        if ref not in state.branches:
            raise ForgeError(
                f"ref {ref} does not exist in {self._owner}/{self._name}", status=400
            )
        held = schedules.get(description)
        if inputs is None:
            resolved = held.inputs if held else ()
        else:
            resolved = tuple(inputs.items())
        fresh = max((item.id for item in schedules.values()), default=0) + 1
        schedule = Schedule(
            id=held.id if held else fresh,
            description=description,
            ref=ref,
            cron=cron,
            active=True,
            inputs=resolved,
        )
        schedules[description] = schedule
        return schedule

    def delete(self, description: str) -> bool:
        """Delete the schedule described *description*; False when there is none."""
        return self._require().pop(description, None) is not None


class _FakeIssues:
    """The issue operations of one FakeForge repository."""

    def __init__(self, fake: FakeForge, owner: str, name: str) -> None:
        self._fake = fake
        self._owner = owner
        self._name = name

    def _state(self) -> _RepoState:
        return self._fake._require_repo(self._owner, self._name)

    def _as_issue(self, issue: _IssueState) -> Issue:
        return Issue(
            number=issue.number,
            title=issue.title,
            body=issue.body,
            state=issue.state,
            labels=issue.labels,
            assignees=issue.assignees,
            url=f"fake://{self._owner}/{self._name}/issues/{issue.number}",
        )

    def create(
        self,
        title: str,
        *,
        body: str = "",
        labels: tuple[str, ...] = (),
        assignee: str = "",
    ) -> Issue:
        """Open an issue; its labels must already exist on the repository."""
        state = self._state()
        for label in labels:
            if label not in state.labels:
                raise ForgeError(
                    f"label {label} does not exist in"
                    f" {self._owner}/{self._name}: configure it first",
                    status=422,
                )
        issue = _IssueState(
            number=state.next_issue,
            title=title,
            body=body,
            state="open",
            labels=labels,
            assignees=(assignee,) if assignee else (),
        )
        state.next_issue += 1
        state.issues[issue.number] = issue
        return self._as_issue(issue)

    def get(self, number: int) -> Issue | None:
        """The issue *number*, body included, or None."""
        issue = self._state().issues.get(number)
        return None if issue is None else self._as_issue(issue)

    def update(self, number: int, *, title: str = "", body: str = "") -> None:
        """Rewrite the provided fields of issue *number*."""
        issue = self._fake._require_issue(self._state(), number)
        if title:
            issue.title = title
        if body:
            issue.body = body

    def list(self, *, state: StateFilter = "open") -> tuple[Issue, ...]:
        """The issues in *state*, oldest first."""
        return tuple(
            self._as_issue(issue)
            for issue in self._state().issues.values()
            if _matches(issue.state, state)
        )

    def search(
        self,
        text: str,
        *,
        state: StateFilter = "open",
        labels: tuple[str, ...] = (),
    ) -> tuple[Issue, ...]:
        """The issues whose title or body contains *text*."""
        return tuple(
            self._as_issue(issue)
            for issue in self._state().issues.values()
            if _matches(issue.state, state)
            and (text in issue.title or text in issue.body)
            and all(label in issue.labels for label in labels)
        )

    def assign(self, number: int, assignee: str) -> None:
        """Add *assignee* to issue *number*'s assignees."""
        issue = self._fake._require_issue(self._state(), number)
        if assignee not in issue.assignees:
            issue.assignees = (*issue.assignees, assignee)

    def unassign(self, number: int) -> None:
        """Remove the authenticated user from issue *number*'s assignees."""
        issue = self._fake._require_issue(self._state(), number)
        me = self._fake.whoami()
        issue.assignees = tuple(name for name in issue.assignees if name != me)

    def assigned_to_me(self) -> tuple[Issue, ...]:
        """The open issues assigned to the authenticated user."""
        me = self._fake.whoami()
        return tuple(
            self._as_issue(issue)
            for issue in self._state().issues.values()
            if issue.state == "open" and me in issue.assignees
        )

    def comment(self, number: int, body: str) -> None:
        """Post *body* on issue *number*."""
        self._fake._require_issue(self._state(), number).comments.append(body)

    def comments(self, number: int) -> tuple[Comment, ...]:
        """The issue's comments, oldest first, each by the fake's own user."""
        bodies = self._fake._require_issue(self._state(), number).comments
        author = self._fake.whoami()
        return tuple(
            Comment(author=author, created_at="", body=body) for body in bodies
        )

    def close(self, number: int) -> None:
        """Close issue *number*; a closed issue stays closed."""
        self._fake._require_issue(self._state(), number).state = "closed"

    def reopen(self, number: int) -> None:
        """Reopen issue *number*; an open issue stays open."""
        self._fake._require_issue(self._state(), number).state = "open"


class _FakeReleases:
    """The release operations of one FakeForge repository."""

    def __init__(self, fake: FakeForge, owner: str, name: str) -> None:
        self._fake = fake
        self._owner = owner
        self._name = name

    def _state(self) -> _RepoState:
        return self._fake._require_repo(self._owner, self._name)

    def create(
        self, tag: str, *, name: str, body: str = "", prerelease: bool = False
    ) -> Release:
        """Create the release for the existing tag *tag*."""
        state = self._state()
        if tag not in state.tags:
            raise ForgeError(
                f"tag {tag} does not exist in {self._owner}/{self._name}:"
                " push the tag before releasing it",
                status=404,
            )
        if tag in state.releases:
            raise ForgeError(
                f"tag {tag} already has a release: probe with release.get"
                " before creating",
                status=409,
            )
        release = Release(
            tag=tag,
            name=name,
            body=body,
            prerelease=prerelease,
            url=f"fake://{self._owner}/{self._name}/releases/{tag}",
        )
        state.releases[tag] = release
        return release

    def get(self, tag: str) -> Release | None:
        """The release for *tag*, or None."""
        return self._state().releases.get(tag)

    def list(self) -> tuple[Release, ...]:
        """Every release on this repository."""
        return tuple(self._state().releases.values())

    def delete(self, tag: str) -> bool:
        """Delete *tag*'s release and its assets, leaving the git tag intact."""
        state = self._state()
        if tag not in state.releases:
            return False
        del state.releases[tag]
        state.assets.pop(tag, None)
        return True

    def upload_asset(
        self,
        tag: str,
        name: str,
        data: bytes,
        *,
        content_type: str = "application/octet-stream",
    ) -> Asset:
        """Attach *data* to *tag*'s release; a name already there is refused."""
        del content_type
        state = self._state()
        if tag not in state.releases:
            raise ForgeError(f"tag {tag} has no release", status=404)
        held = state.assets.setdefault(tag, {})
        if name in held:
            raise ForgeError(
                f"release {tag} already has an asset named {name}: probe with"
                " release.assets before uploading",
                status=409,
            )
        held[name] = data
        return self._asset(tag, name, data)

    def assets(self, tag: str) -> tuple[Asset, ...]:
        """The files attached to *tag*'s release, in upload order."""
        state = self._state()
        if tag not in state.releases:
            raise ForgeError(f"tag {tag} has no release", status=404)
        return tuple(
            self._asset(tag, name, data)
            for name, data in state.assets.get(tag, {}).items()
        )

    def download_asset(self, tag: str, name: str) -> bytes:
        """The bytes attached under *name*; the same bytes that went up."""
        state = self._state()
        if tag not in state.releases:
            raise ForgeError(f"tag {tag} has no release", status=404)
        held = state.assets.get(tag, {})
        if name not in held:
            raise ForgeError(f"release {tag} has no asset named {name}", status=404)
        return held[name]

    def _asset(self, tag: str, name: str, data: bytes) -> Asset:
        """One asset row, digest included: the fake computes what a forge reports."""
        return Asset(
            name,
            self._asset_url(tag, name),
            len(data),
            digest=f"sha256:{hashlib.sha256(data).hexdigest()}",
        )

    def _asset_url(self, tag: str, name: str) -> str:
        return f"fake://{self._owner}/{self._name}/releases/{tag}/assets/{name}"


def _matches(state: Literal["open", "closed"], wanted: StateFilter) -> bool:
    """Whether an item in *state* passes the *wanted* filter."""
    return wanted == "all" or state == wanted


class FakeDriver:
    """The livery.forge.testing.ForgeDriver over a FakeForge.

    The reference driver: it makes the conformance scenarios runnable
    with no server at all, and shows a real backend's test rig what it
    must supply.

    Args:
        fake: The forge to drive. A fresh full-capability one when
            omitted.
    """

    def __init__(self, fake: FakeForge | None = None) -> None:
        """Bind the driver to *fake*, creating one when omitted."""
        self.fake: FakeForge = fake if fake is not None else FakeForge()
        self._counter = 0

    @property
    def forge(self) -> FakeForge:
        """The forge under test."""
        return self.fake

    def unused_repo_name(self) -> tuple[str, str]:
        """An owner and name no repository has yet."""
        self._counter += 1
        return ("acme", f"repo-{self._counter}")

    def fresh_repo(self) -> Repository:
        """A new repository with an initialised default branch."""
        owner, name = self.unused_repo_name()
        # An org shape for the listings: the caller is a member, as
        # on any real forge the scenarios run against.
        self.fake.set_members(owner, (self.fake.whoami(), "colleague"))
        self.fake.set_teams(owner, ("core",))
        return self.fake.create_repo(owner, name)

    def push(
        self,
        repo_owner: str,
        repo_name: str,
        branch: str,
        *,
        outcome: Outcome = "success",
    ) -> str:
        """Push *branch* with *outcome* and return its new head sha."""
        return self.fake.push(repo_owner, repo_name, branch, outcome=outcome)

    def create_tag(self, repo_owner: str, repo_name: str, tag: str) -> None:
        """Create *tag* at the default branch's head."""
        self.fake.create_tag(repo_owner, repo_name, tag)

    def settle(self, repo_owner: str, repo_name: str, sha: str) -> None:
        """Apply every pushed outcome for *sha*; immediate on the fake."""
        self.fake.settle(repo_owner, repo_name, sha)

    def await_run(
        self, repo_owner: str, repo_name: str, *, head_sha: str = "", event: str = ""
    ) -> Run:
        """The one run matching the filters; the fake never waits.

        Raises AssertionError unless exactly one run matches, which is
        the driver contract.
        """
        runs = self.fake.repository(repo_owner, repo_name).checks.runs(
            head_sha=head_sha, event=event
        )
        assert len(runs) == 1, f"expected one matching run, found {len(runs)}"
        return runs[0]

    def comment_bodies(
        self,
        repo_owner: str,
        repo_name: str,
        number: int,
        *,
        kind: Literal["pr", "issue"],
    ) -> tuple[str, ...]:
        """The comments on one pull request or issue, oldest first."""
        return self.fake.comment_bodies(repo_owner, repo_name, number, kind=kind)

    def await_mergeable(self, repo_owner: str, repo_name: str, number: int) -> None:
        """The fake computes mergeability synchronously: nothing to await."""
        self.fake._require_pr(self.fake._require_repo(repo_owner, repo_name), number)

    def await_merged(self, repo_owner: str, repo_name: str, number: int) -> None:
        """The fake merges inside settle: nothing to await."""
        self.fake._require_pr(self.fake._require_repo(repo_owner, repo_name), number)

    def await_branch(
        self, repo_owner: str, repo_name: str, branch: str, *, present: bool
    ) -> None:
        """The fake is immediately consistent."""

    def await_head_change(
        self, repo_owner: str, repo_name: str, number: int, previous_sha: str
    ) -> None:
        """The fake's branch update is synchronous: only verify the SHA changed."""
        pr = self.fake.repository(repo_owner, repo_name).pr.get(number)
        assert pr is not None and pr.head_sha != previous_sha

    def await_issue(
        self, repo_owner: str, repo_name: str, number: int, *, assignee: str = ""
    ) -> None:
        """The fake's listings are immediate: only verify the state."""
        issue = self.fake._require_issue(
            self.fake._require_repo(repo_owner, repo_name), number
        )
        assert not assignee or assignee in issue.assignees

    def required_context(self) -> str:
        """The fake reports checks under the plain job name."""
        return "gate"


class _FakeVariables:
    """In-memory repository CI variables backed by ``_RepoState.variables``."""

    def __init__(self, fake: FakeForge, owner: str, name: str) -> None:
        self._fake = fake
        self._owner = owner
        self._name = name

    def get(self, name: str) -> str | None:
        """Read variable *name*, or None when absent."""
        return self._fake._require_repo(self._owner, self._name).variables.get(name)

    def set(self, name: str, value: str) -> None:
        """Create or update variable *name* with *value*."""
        self._fake._require_repo(self._owner, self._name).variables[name] = value

    def delete(self, name: str) -> None:
        """Delete variable *name*; absent is a no-op."""
        self._fake._require_repo(self._owner, self._name).variables.pop(name, None)


def _norm_pkg(name: str) -> str:
    return name.lower().replace("_", "-").replace(".", "-")


class _FakeAdmin:
    """In-memory implementation of livery.forge.Admin."""

    def __init__(self, fake: FakeForge) -> None:
        self._fake = fake

    def ensure_org(self, name: str, *, visibility: str = "public") -> None:
        if not self._fake.supports("admin_orgs"):
            raise Unsupported("fake declines admin_orgs")
        self._fake._orgs[name] = visibility
        self._fake._members.setdefault(name, (self._fake._user,))

    def ensure_user(
        self,
        username: str,
        email: str,
        password: str,
        *,
        admin: bool = False,
    ) -> None:
        if not self._fake.supports("admin_users"):
            raise Unsupported("fake declines admin_users")
        if username not in self._fake._users:
            self._fake._users[username] = {
                "email": email,
                "password": password,
                "admin": admin,
            }

    def ensure_org_member(self, org: str, username: str) -> None:
        if not self._fake.supports("admin_users"):
            raise Unsupported("fake declines admin_users")
        if username != self._fake._user and username not in self._fake._users:
            raise ForgeError(
                f"no user {username!r} on this forge",
                status=404,
                method="PUT",
                endpoint=f"/orgs/{org}/members/{username}",
            )
        existing = set(self._fake._members.get(org, ()))
        existing.add(username)
        self._fake._members[org] = tuple(sorted(existing))

    def create_token(
        self,
        username: str,
        name: str,
        *,
        scopes: tuple[str, ...] = (),
    ) -> str:
        if not self._fake.supports("admin_users"):
            raise Unsupported("fake declines admin_users")
        if username != self._fake._user and username not in self._fake._users:
            raise ForgeError(
                f"no user {username!r} on this forge",
                status=404,
                method="POST",
                endpoint=f"/users/{username}/tokens",
            )
        seq = self._fake._next_token
        self._fake._next_token += 1
        secret = f"fake-pat-{username}-{seq}"
        self._fake._issued_tokens.setdefault(username, []).append(
            (name, scopes, secret)
        )
        return secret

    def runner_registration_token(
        self,
        *,
        owner: str = "",
        repo: str = "",
    ) -> str:
        if not self._fake.supports("runner_tokens"):
            raise Unsupported("fake declines runner_tokens")
        seq = self._fake._next_token
        self._fake._next_token += 1
        scope = f"{owner}/{repo}" if owner and repo else (owner or "instance")
        return f"fake-runner-token-{scope}-{seq}"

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
        if not self._fake.supports("repo_import"):
            raise Unsupported("fake declines repo_import")
        if not source_url:
            raise ForgeError(
                "import_repo requires a non-empty source_url",
                status=422,
                method="POST",
                endpoint="/repos/migrate",
            )
        return self._fake.create_repo(
            owner, name, private=private, description=description
        )

    def list_packages(
        self,
        owner: str,
        *,
        kind: RegistryKind = "python",
        repo: str = "",
    ) -> tuple[PackageVersion, ...]:
        if not self._fake.supports("package_delete"):
            raise Unsupported("fake declines package_delete")
        items = list(self._fake._packages.get((owner, repo, kind), ()))
        if repo:
            for entry in self._fake._packages.get((owner, "", kind), ()):
                if entry not in items:
                    items.append(entry)
        return tuple(
            PackageVersion(kind=kind, name=name, version=version)
            for name, version in items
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
        if not self._fake.supports("package_delete"):
            raise Unsupported("fake declines package_delete")
        target = _norm_pkg(name)
        keys: list[tuple[str, str, RegistryKind]] = [(owner, repo, kind)]
        if repo:
            keys.append((owner, "", kind))
        deleted = False
        for key in keys:
            bucket = self._fake._packages.get(key)
            if not bucket:
                continue
            kept = [
                entry
                for entry in bucket
                if not (_norm_pkg(entry[0]) == target and entry[1] == version)
            ]
            if len(kept) < len(bucket):
                self._fake._packages[key] = kept
                deleted = True
        return deleted
