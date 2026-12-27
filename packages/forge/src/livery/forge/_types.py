"""The values the protocol speaks: literal vocabularies and frozen records.

Every record is immutable and forge-neutral. A backend translates its
server's shapes into these at the boundary and never lets a native
field leak through. Numbers identify pull requests, issues, runs, and
jobs; each kind numbers its own space, so a pull request number must
never be used as an issue number or the reverse. GitLab keeps the
spaces separate, so the protocol does too.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Literal, TypeAlias

Capability: TypeAlias = Literal[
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
]
"""What livery.forge.Forge.supports answers for, by name.

- ``auto_merge``: the forge can schedule a merge that fires when the
  checks go green (livery.forge.PullRequests.arm).
- ``force_cancel``: the forge can cancel a run whose runner stopped
  answering (``force=True`` on livery.forge.Checks.cancel_run).
- ``required_contexts``: branch protection can name the check contexts
  that must pass before a merge.
- ``ci_secrets``: livery.forge.RepoConfig.secrets can be stored
  through the backend. GitHub's backend declines: its secrets API
  demands sealed-box encryption the standard library cannot provide,
  and no workflow stores a secret there, because trusted publishing
  replaces tokens on GitHub.
- ``scoped_secrets``: CI secrets can be restricted to protected
  branches (GitHub deployment environments with
  ``protected_branches`` policy; GitLab ``protected: true`` CI
  variables). Gitea declines by name because Gitea Actions has
  repository and organisation secrets only, with no branch scoping.
- ``min_approvals``: protection can require a number of approving
  reviews (and a codeowner's), applied by
  livery.forge.Repository.configure. GitLab ties required approval
  rules to paid tiers, so its backend declines; the decline is what
  keeps a one-assignee, one-approver policy honest there.
- ``dismiss_stale_reviews``: pushing a new commit to a pull request
  invalidates existing approving reviews, applied by
  livery.forge.Repository.configure and read back on
  livery.forge.Protection. GitLab ties ``reset_approvals_on_push`` to
  paid tiers, so unlicensed instances decline by name.
- ``schedule_events``: the merge-scheduling history of a pull request
  can be read back (livery.forge.PullRequests.schedule_events).
  GitLab's backend declines: its system notes carry no reliable
  scheduling record.
- ``pages_config``: the forge's static-site hosting can be enabled
  through the API (livery.forge.Repository.ensure_pages). Only
  GitHub has one to configure: Gitea ships no Pages, and GitLab
  Pages exists implicitly through pipeline artifacts.
- ``pipeline_schedules``: the forge keeps the clock outside the
  workflow file, as a project setting the API creates
  (livery.forge.Repository.schedule). GitLab's pipeline schedules
  are that; GitHub and Gitea decline, since their clock is the
  ``schedule`` trigger in the file.
- ``job_annotations``: per-job structured annotations can be read
  back ([livery.forge.Checks.job_annotations][]). Only GitHub exposes
  check-run annotations; Gitea and GitLab decline by name (GitLab
  publishes runner-level failure reasons on [livery.forge.Job][]
  directly).
- ``admin_orgs``: organisations or groups can be created and updated
  through the admin protocol ([livery.forge.Admin.ensure_org][]).
  Gitea and GitLab support this; GitHub declines by name.
- ``admin_users``: user accounts can be created and personal access
  tokens minted through the admin protocol
  ([livery.forge.Admin.ensure_user][],
  [livery.forge.Admin.create_token][]). Gitea and GitLab support
  this; GitHub declines by name.
- ``runner_tokens``: CI runner registration tokens can be minted
  through the admin protocol
  ([livery.forge.Admin.runner_registration_token][]). Supported on
  Gitea, GitLab, and GitHub (org/repo scope on GitHub).
- ``repo_import``: repositories can be imported/migrated server-side
  from a remote URL ([livery.forge.Admin.import_repo][]). Gitea and
  GitLab support this; GitHub declines by name.
- ``package_delete``: published package versions in the forge's hosted
  registries can be listed and deleted
  ([livery.forge.Admin.list_packages][],
  [livery.forge.Admin.delete_package_version][]). Gitea and GitLab
  support this; GitHub declines by name.
"""

RegistryKind: TypeAlias = str
"""A package or artifact registry protocol name.

Common protocol identifiers include ``pypi`` (aliased as ``python``),
``conan``, ``cargo``, ``oci`` (aliased as ``container``), ``npm``,
``go``, ``nuget``, ``maven``, ``helm``, ``rubygems``, ``composer``, and
``generic``. The handles that speak these protocols are host-generic:
any server or folder speaking the protocol works. A forge answers which
protocols it hosts through livery.forge.Forge.registry_url and raises
Unsupported for protocols it does not serve or cannot derive.
"""

CheckState: TypeAlias = Literal["none", "pending", "success", "failure"]
"""The combined verdict for one commit.

``none`` means nothing has reported for the commit at all, which must
stay distinguishable from ``pending``: a commit no run ever started on
looks identical to a live run otherwise, and a poll loop would wait on
it forever.
"""

RunStatus: TypeAlias = Literal["queued", "running", "completed"]
"""Where a run is in its life. Only ``completed`` runs carry a conclusion."""

Conclusion: TypeAlias = Literal["", "success", "failure", "cancelled", "skipped"]
"""How a completed run or job ended. Empty until the run completes."""

StateFilter: TypeAlias = Literal["open", "closed", "all"]
"""Which pull requests or issues a listing includes."""

ItemState: TypeAlias = Literal["open", "closed"]
"""Where a pull request or issue is: open, or closed in any way."""


@dataclass(frozen=True)
class RateBudget:
    """The API budget a forge reports on its responses.

    Attributes:
        remaining: The requests left in the current window.
        limit: The requests the window allows.
        reset_at: When the window renews, as seconds since the epoch;
            None when the forge does not say.
    """

    remaining: int
    limit: int
    reset_at: float | None = None


@dataclass(frozen=True)
class RepoInfo:
    """What livery.forge.Forge.get_repo reports about an existing repository.

    Attributes:
        owner: The user, organisation, or group path that owns the
            repository.
        name: The repository name within the owner.
        default_branch: The branch pull requests target by default.
        private: True when the repository is not publicly visible.
    """

    owner: str
    name: str
    default_branch: str
    private: bool


@dataclass(frozen=True)
class Label:
    """One issue label, spoken by name everywhere.

    The protocol never exposes label ids: backends that key labels by
    id resolve the name at the boundary.

    Attributes:
        name: The label text, unique within the repository.
        color: Six hex digits, no leading ``#``.
        description: One line saying when the label applies.
    """

    name: str
    color: str
    description: str = ""


@dataclass(frozen=True)
class EnvironmentConfig:
    """Desired deployment environment settings for scoped CI secrets.

    Attributes:
        name: The environment name (such as ``govern``, ``bot``, ``pypi``).
        protected_branches_only: True restricts deployments (and the
            environment's secrets) to protected branches only.
    """

    name: str
    protected_branches_only: bool = True


@dataclass(frozen=True)
class EnvironmentInfo:
    """Observed deployment environment metadata on a repository.

    Attributes:
        name: The environment name.
        protected_branches_only: True when the environment restricts
            deployments to protected branches only.
    """

    name: str
    protected_branches_only: bool = False


@dataclass(frozen=True)
class SecretInfo:
    """Metadata for one stored CI secret (name and scoping, never value).

    Attributes:
        name: The secret or CI variable name.
        environment: Deployment environment name when environment-scoped,
            empty for repository/project scope.
        protected: True when the secret is restricted to protected
            branches (GitHub protected-branch environment or GitLab
            ``protected: true`` CI variable).
    """

    name: str
    environment: str = ""
    protected: bool = False


@dataclass(frozen=True)
class RepoConfig:
    """The desired repository settings livery.forge.Repository.configure asserts.

    Every field defaults to None, which means "leave this setting as it
    is". Configure applies only the fields a caller states, so one
    config value can repair one drifted setting without touching the
    rest.

    Attributes:
        default_branch: The branch pull requests target by default.
        squash_only: True allows only squash merges.
        delete_branch_on_merge: True deletes a pull request's head
            branch when it merges.
        allow_auto_merge: True lets a merge be scheduled to fire when
            the checks go green.
        required_contexts: The check contexts the default branch's
            protection requires before a merge. Setting this on a
            forge without the ``required_contexts`` capability raises
            livery.forge.Unsupported.
        require_pipeline_success: True makes the server refuse
            merges while the head's checks are not green, for
            everyone, the forge's own UI included. GitHub and Gitea
            already enforce exactly this through required_contexts
            and ignore the field; GitLab maps it to its
            merge-only-when-the-pipeline-succeeds switch, the one
            server-side block its protection offers. On a repository
            with several pipeline sources that switch blocks on any
            red pipeline, which is as precise as GitLab's data gets.
        min_approvals: Approving reviews the default branch's
            protection requires before a merge. Applied with admins
            bound: protection that exempts admins is a bypass nobody
            reviewed, so configure never leaves one open. Needs the
            ``min_approvals`` capability.
        require_codeowner_review: True also requires an approval from
            a codeowner of the touched paths. Rides the same
            capability. Gitea has no codeowner toggle and substitutes
            blocking on official review requests, which the
            codeowners file feeds; the read side answers through the
            same field.
        dismiss_stale_reviews: True dismisses existing approving
            reviews whenever a new commit is pushed to the pull
            request branch. Needs the ``dismiss_stale_reviews``
            capability.
        block_on_outdated: True requires a pull request's head branch
            to be up to date with its base before merging (GitHub's
            ``required_status_checks.strict`` and Gitea's
            ``block_on_outdated_branch``; ignored on GitLab, whose
            free tier offers no branch-protection strict toggle).
        protected_tag_patterns: Tag name patterns (glob) whose
            tags, once created, cannot be deleted or re-pointed by
            an ordinary push. Who may create them follows each
            forge's nearest model: GitLab restricts creation to
            maintainers and blocks push-deletion for everyone (the
            web interface with a deliberate unprotect is the only
            way); GitHub leaves creation open and blocks deletion
            and movement through a tag ruleset; Gitea ties creation,
            deletion, and movement to one whitelist holding the
            configuring identity (plus any *protected_tag_users*), so
            its protection binds everyone outside that lane rather
            than the lane itself. Existing Gitea rules are reconciled
            via ``PATCH`` when any required username is absent from
            the reported whitelist.
        protected_tag_users: Additional usernames whitelisted
            alongside the configuring identity on forges whose tag
            protections tie creation to a user whitelist (Gitea).
            Ignored on forges that model tag protection differently.
        secrets: CI secrets to store, by name. Write-only: no protocol
            operation reads a secret back. Setting this on a forge
            without the ``ci_secrets`` capability raises
            livery.forge.Unsupported.
        environments: Deployment environments to create or update
            (such as ``govern``, ``bot``, ``pypi``). Needs the
            ``scoped_secrets`` capability; on GitLab, where variables
            are scoped directly via ``protected: true``, this is a
            no-op.
        environment_secrets: CI secrets scoped to protected branches,
            keyed by environment name to ``{secret_name: value}``. On
            GitHub each secret is sealed into the named environment;
            on GitLab each secret is stored as a ``protected: true``
            CI variable. Needs ``scoped_secrets`` (and ``ci_secrets``
            on GitHub for sealed-box encryption).
        variables: Plain CI variables to store, by name.
        labels: The labels the repository must offer. Labels already
            present keep their issues; labels absent from this tuple
            are left alone, never deleted.
    """

    default_branch: str | None = None
    squash_only: bool | None = None
    delete_branch_on_merge: bool | None = None
    allow_auto_merge: bool | None = None
    required_contexts: tuple[str, ...] | None = None
    protected_tag_patterns: tuple[str, ...] | None = None
    protected_tag_users: tuple[str, ...] | None = None
    require_pipeline_success: bool | None = None
    min_approvals: int | None = None
    require_codeowner_review: bool | None = None
    dismiss_stale_reviews: bool | None = None
    block_on_outdated: bool | None = None
    secrets: Mapping[str, str] | None = None
    environments: tuple[EnvironmentConfig, ...] | None = None
    environment_secrets: Mapping[str, Mapping[str, str]] | None = None
    variables: Mapping[str, str] | None = None
    labels: tuple[Label, ...] | None = None


@dataclass(frozen=True)
class PullRequest:
    """One pull request, as the forge reports it.

    Attributes:
        number: The number a person sees in the forge's own UI. On
            GitLab this is the merge request iid, never the global id.
        title: The pull request title.
        body: The pull request description, in full.
        state: ``open`` or ``closed``. A merged pull request is
            ``closed`` with ``merged`` True.
        merged: True when the pull request has merged.
        head_branch: The branch the pull request proposes. May be empty
            on a merged pull request whose head branch was deleted;
            find a merged pull request by
            livery.forge.PullRequests.find_by_head_sha instead.
        head_sha: The head commit. Persists after the branch is gone.
        base_branch: The branch the pull request targets.
        url: The pull request's page, for printing to a person.
        author: The login of whoever opened it; empty when the forge
            does not say. Compare with livery.forge.Forge.whoami, the
            same namespace.
        merged_sha: The commit the merge produced, empty until it has
            merged. On a squash-only repository this is the squash, and
            it is the only way to follow a pull request into what ran on
            the base afterwards: the base's own runs are filed under
            this commit, and nothing on the pull request itself names
            it.
        labels: The label names on the pull request, as
            [livery.forge.PullRequests.add_labels][] sets them and a
            person sets them on the forge.
        created_at: When the pull request was opened, ISO 8601; empty
            when the forge did not say.
        is_fork: True when the pull request's head comes from a fork
            repository (including a deleted fork), False for a same-
            repository branch.
    """

    number: int
    title: str
    body: str
    state: ItemState
    merged: bool
    head_branch: str
    head_sha: str
    base_branch: str
    url: str = ""
    author: str = ""
    merged_sha: str = ""
    labels: tuple[str, ...] = ()
    created_at: str = ""
    is_fork: bool = False


@dataclass(frozen=True)
class CombinedStatus:
    """The one CI answer for a commit, whatever the forge calls it underneath.

    GitHub folds check runs and commit statuses into it, Gitea
    aggregates commit statuses, GitLab reports the commit's latest
    pipeline. The caller sees one verdict either way.

    Attributes:
        state: The combined verdict. ``none`` when nothing has
            reported for the commit, which is not ``pending``: see
            livery.forge.CheckState.
        contexts: How many checks the verdict aggregates. Zero exactly
            when ``state`` is ``none``.
    """

    state: CheckState
    contexts: int


@dataclass(frozen=True)
class Run:
    """One CI run: a workflow run on GitHub or Gitea, a pipeline on GitLab.

    Attributes:
        id: The identifier every ``livery.forge.Checks`` method takes.
            Backends that also number runs per repository translate;
            the protocol speaks one handle.
        workflow: The workflow that ran, as the forge names it. A
            workflow file name on GitHub and Gitea; on GitLab, which
            has one pipeline definition per repository, the pipeline's
            name, which a document sets from its typed ``workflow``
            input so a dispatched pipeline carries the workflow asked
            for, and empty for a pipeline the document does not name.
        head_sha: The commit the run checked.
        event: What triggered the run, in the forge's own vocabulary.
        status: Where the run is in its life.
        conclusion: How the run ended. Empty until ``status`` is
            ``completed``.
        url: The run's page, for printing to a person.
        created_at: When the forge accepted the run, ISO 8601; the
            queue wait starts here. Empty when the forge did not say.
        started_at: When the first job started, the same way. GitLab's
            pipeline listing does not carry it.
        completed_at: When the run ended, the same way. GitHub reports
            no end for a run; its last update stands in once the run
            is complete.
        ref: The branch or tag the run checked out, by its short name
            (``main``, ``v1.2.0``): the head branch GitHub and Gitea
            name, the ref GitLab names. A caller that dispatched a
            workflow on a ref tells its run from another ref's by
            this. Empty when the forge did not say.
        attempt: 1-based execution attempt for this run id. GitHub and
            Gitea increment ``run_attempt`` when a run is re-run in
            place; forges without in-place attempt numbering report 1.
    """

    id: int
    workflow: str
    head_sha: str
    event: str
    status: RunStatus
    conclusion: Conclusion
    url: str = ""
    created_at: str = ""
    started_at: str = ""
    completed_at: str = ""
    ref: str = ""
    attempt: int = 1


@dataclass(frozen=True)
class Step:
    """One step of a job, as the forge times it.

    GitHub and Gitea time every step, the runner's own setup and
    teardown included; GitLab runs a job as one script and serves no
    steps.

    Attributes:
        name: The step's name as the workflow spells it, or the
            runner's name for a step it adds itself.
        conclusion: How the step ended. Empty while it runs.
        started_at: When it started, ISO 8601. Empty when the forge
            did not say.
        completed_at: When it ended, the same way.
    """

    name: str
    conclusion: Conclusion
    started_at: str = ""
    completed_at: str = ""


AnnotationLevel: TypeAlias = Literal["notice", "warning", "failure"]
"""Severity of a job annotation, in the check-run vocabulary."""


@dataclass(frozen=True)
class Annotation:
    """One structured annotation attached to a job.

    GitHub attaches runner-level failures (such as runner acquisition
    timeouts when no job log exists) and workflow commands
    (``::error::``, ``::warning::``, ``::notice::``) as check-run
    annotations, read through [livery.forge.Checks.job_annotations][]
    on forges declaring the ``job_annotations`` capability.

    Attributes:
        level: Severity of the annotation (``notice``, ``warning``,
            or ``failure``).
        message: The annotation text, verbatim from the forge.
        title: Short heading, or empty when the forge did not set one.
        path: Repository-relative file path the annotation points at,
            or empty for job-level annotations.
        start_line: First 1-based line in ``path``, or 0 when absent.
        end_line: Last 1-based line in ``path``, or 0 when absent.
    """

    level: AnnotationLevel
    message: str
    title: str = ""
    path: str = ""
    start_line: int = 0
    end_line: int = 0


@dataclass(frozen=True)
class Job:
    """One job of a run.

    Attributes:
        id: The identifier [livery.forge.Checks.job_log][] and
            [livery.forge.Checks.job_annotations][] take.
        name: The job name as the workflow declares it.
        status: Where the job is in its life.
        conclusion: How the job ended. Empty until ``status`` is
            ``completed``.
        started_at: When the job started on a runner, ISO 8601. Empty
            until it has, or when the forge did not say.
        completed_at: When it ended, the same way.
        steps: The job's steps with their times, in order; empty on a
            forge that serves none.
        failure_reason: Structured reason a job failed when the forge
            publishes one on the job record (GitLab's
            ``failure_reason``, such as ``runner_system_failure`` or
            ``script_failure``); empty on forges that do not.
    """

    id: int
    name: str
    status: RunStatus
    conclusion: Conclusion
    started_at: str = ""
    completed_at: str = ""
    steps: tuple[Step, ...] = ()
    failure_reason: str = ""


@dataclass(frozen=True)
class Release:
    """One release, addressed by its tag.

    Attributes:
        tag: The tag the release describes. The tag is the identity;
            the release is its prose.
        name: The display name.
        body: The release notes, in full.
        prerelease: True when the release is marked as a prerelease.
        url: The release's page, for printing to a person.
        id: The forge's own number for the release, for the calls that
            address a release by it (an asset upload); 0 on a forge
            that addresses releases by tag alone.
    """

    tag: str
    name: str
    body: str
    prerelease: bool = False
    url: str = ""
    id: int = 0


@dataclass(frozen=True)
class Asset:
    """One file attached to a release.

    Attributes:
        name: The file name, unique within the release.
        url: Where the bytes download from, for a reader with access
            to the repository.
        size: The byte count the forge reports; 0 when it reports none.
        digest: The content digest the forge reports, `"<algorithm>:<hex>"`;
            empty when it reports none. A consumer that stages the
            bytes elsewhere verifies against it, and treats an empty
            digest as a forge that cannot prove the content.
    """

    name: str
    url: str
    size: int = 0
    digest: str = ""


@dataclass(frozen=True)
class Issue:
    """One issue, body included.

    Attributes:
        number: The number a person sees in the forge's own UI. On
            GitLab this is the issue iid, never the global id.
        title: The issue title.
        body: The issue text, in full. The body is the work order for
            issue-driven workflows, so it is always carried, never
            truncated.
        state: ``open`` or ``closed``.
        labels: The label names on the issue.
        assignees: The login names assigned to the issue.
        url: The issue's page, for printing to a person.
    """

    number: int
    title: str
    body: str
    state: ItemState
    labels: tuple[str, ...] = ()
    assignees: tuple[str, ...] = ()
    url: str = ""


ReviewState: TypeAlias = Literal["approved", "changes_requested", "commented"]
"""A submitted review's verdict, normalised across the forges.

Only ``approved`` and ``changes_requested`` decide anything; a
``commented`` review supersedes nothing. Unsubmitted drafts are never
reported.
"""


@dataclass(frozen=True)
class Review:
    """One submitted pull request review.

    Attributes:
        author: The login of the reviewer, the same namespace as
            livery.forge.Forge.whoami.
        state: The verdict, per livery.forge.ReviewState.
    """

    author: str
    state: ReviewState


@dataclass(frozen=True)
class Comment:
    """One comment on an issue's thread.

    Attributes:
        author: The login of who wrote it, the same namespace as
            livery.forge.Forge.whoami.
        created_at: When it was posted, as the forge reports it;
            empty when the forge does not say.
        body: The comment text, in full.
    """

    author: str
    created_at: str
    body: str


@dataclass(frozen=True)
class CodeownersEntry:
    """One neutral ownership declaration a codeowners file expresses.

    Attributes:
        path: The repository path the owners review (a directory or
            glob, forge-neutral, ``/`` separators).
        owners: User logins and team names, without any ``@`` sigil;
            the backend adds its forge's spelling.
        min_approvals: Approvals this path needs. Only GitLab's
            sections express a per-path count in the file itself;
            the other forges approximate through protection and say
            so in the rendering's notes.
        section: Optional logical section name (such as ``governance``).
            GitLab renders entries with the same non-empty section
            under one named ``[section]`` heading so they apply
            additively alongside earlier rules; GitHub and Gitea emit
            a ``# <section>`` comment header and rely on entry order
            (last-match-wins).
    """

    path: str
    owners: tuple[str, ...]
    min_approvals: int = 0
    section: str = ""


@dataclass(frozen=True)
class Codeowners:
    """A rendered codeowners file: where it lives and what it says.

    Attributes:
        path: The forge's canonical location for the file, relative
            to the repository root.
        content: The file's text in the forge's syntax.
        notes: What the rendering approximated rather than expressed,
            one sentence each; empty when everything was expressed.
    """

    path: str
    content: str
    notes: tuple[str, ...] = ()


@dataclass(frozen=True)
class Protection:
    """The branch protection a forge reports for one branch.

    The read side of livery.forge.RepoConfig, normalised and honest:
    a field a forge cannot express reads as its inert value, so a
    caller gating on a flag never invents a blocker the forge would
    not enforce.

    Attributes:
        required_approvals: Approving reviews the merge requires;
            0 when none.
        require_codeowner_review: True when a codeowner's approval is
            required; None when the forge cannot say.
        dismiss_stale_reviews: True when pushing a new commit
            invalidates prior approving reviews; False when disabled
            or not expressed by the forge.
        block_on_outdated: True when a head behind its base may not
            merge.
        block_on_rejected: True when a requested-changes review blocks
            the merge.
        required_contexts: The check contexts protection requires.
    """

    required_approvals: int = 0
    require_codeowner_review: bool | None = None
    dismiss_stale_reviews: bool = False
    block_on_outdated: bool = False
    block_on_rejected: bool = False
    required_contexts: tuple[str, ...] = ()


ScheduleEventKind: TypeAlias = Literal[
    "scheduled", "unscheduled", "merged", "closed", "reopened", "pushed"
]
"""What happened to a pull request's merge schedule, normalised."""


@dataclass(frozen=True)
class Schedule:
    """One pipeline schedule: the forge's clock for a workflow the file cannot time.

    Attributes:
        id: The forge's identifier of the schedule.
        description: The name a caller addresses it by; unique per
            repository as livery.forge.Schedules keeps it.
        ref: The branch the scheduled pipeline runs on.
        cron: When it runs, in cron's five fields, UTC.
        active: Whether the clock is on.
        inputs: The typed pipeline inputs each scheduled pipeline starts
            with, as (name, value) pairs in the forge's order.
    """

    id: int
    description: str
    ref: str
    cron: str
    active: bool = True
    inputs: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class ScheduleEvent:
    """One event in a pull request's merge-scheduling history.

    The record that shows a created-then-lost schedule, which no
    current-state read can. Available only where the forge keeps the
    history (the ``schedule_events`` capability).

    Attributes:
        kind: What happened, per livery.forge.ScheduleEventKind.
        actor: The login that caused it; empty when the forge does
            not say.
        created: When it happened, the forge's own timestamp string.
    """

    kind: ScheduleEventKind
    actor: str = ""
    created: str = ""


@dataclass(frozen=True)
class PackageVersion:
    """One published package version in a forge's hosted registry.

    Attributes:
        kind: The registry kind (``python``, ``conan``, ``container``,
            ``cargo``).
        name: The package name as the forge reports it.
        version: The published version string.
    """

    kind: RegistryKind
    name: str
    version: str
