"""The CI run a process belongs to, its legs and shards, and how it was planned."""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass

from livery.workshop_sdk._records import value_record

_SPELLING = re.compile(r"^(\d+)of(\d+)$")


_TAIL = re.compile(r"^(?P<leg>.+)-(?P<shard>\d+of\d+)$")


@dataclass(frozen=True)
class Shard:
    """One shard of a leg: which of how many, spelled ``<i>of<n>``.

    Attributes:
        index: The shard's number, from 1.
        count: How many shards the leg runs as.

    Raises:
        ValueError: When the count is below 1, the index below 1, or
            the index above the count.
    """

    index: int
    count: int

    def __post_init__(self) -> None:
        why = _unsound(self.index, self.count)
        if why:
            raise ValueError(f"shard {self.index} of {self.count}: {why}")

    @classmethod
    def parse(cls, text: str) -> Shard:
        """The shard *text* spells, ``2of4``.

        Raises:
            ValueError: When *text* is not of the form, naming it.
        """
        matched = _SPELLING.match(text)
        if matched is None:
            raise ValueError(
                f"{text!r} is not a shard; a shard is spelled <i>of<n>, such as 2of4"
            )
        index, count = int(matched.group(1)), int(matched.group(2))
        why = _unsound(index, count)
        if why:
            raise ValueError(f"{text!r} is not a shard: {why}")
        return cls(index, count)

    @property
    def first(self) -> bool:
        """Whether this is the first shard, the one that runs what is not split."""
        return self.index == 1

    def __str__(self) -> str:
        return f"{self.index}of{self.count}"


def _unsound(index: int, count: int) -> str:
    if count < 1:
        return "the count is at least 1"
    if index < 1:
        return "the index counts from 1"
    if index > count:
        return "the index is at most the count"
    return ""


#: The one shard of a leg that is not split.
ONE = Shard(1, 1)


def platform_leg(label: str) -> str:
    """The leg *label* without its shard; a label without one is returned as it is.

    ``check-windows-latest-3.14-2of4`` gives ``check-windows-latest-3.14``.
    """
    matched = _TAIL.match(label)
    return matched.group("leg") if matched else label


def shard_of(label: str) -> Shard:
    """The shard the leg *label* ends in; `ONE` when it ends in none.

    Raises:
        ValueError: When the label ends in a shard spelling outside the
            form, such as ``0of2``, naming it.
    """
    matched = _TAIL.match(label)
    return Shard.parse(matched.group("shard")) if matched else ONE


@value_record
@dataclass(frozen=True)
class RunContext:
    """The CI run this process belongs to, as the runner's environment names it.

    Attributes:
        forge: ``github``, ``gitea``, or ``gitlab``.
        run_id: The forge's identifier of the run (GitLab: the pipeline).
        event: What started the run (``push``, ``pull_request``, ...).
        ref: The ref the run is for, as the runner spells it.
        head_sha: The commit the forge files the run under. On a pull
            request the checkout is the merge commit the forge
            synthesised, and the run's own head is the pull request's
            head, which the event payload names; on a push both are
            the same commit. Empty when the runner did not say.
        base_ref: The branch a pull request proposes into, as the event
            payload names it (GitLab: the merge request's target);
            empty on a push or when the runner did not say.
        leg: The check leg this process runs in (``check-ubuntu-latest-3.14``),
            as the job runner names it in ``WORKSHOP_LEG`` for every entry it
            spawns; empty outside a scheduled job.
        head_ref: The branch a pull request comes from, as the event
            payload names it (GitLab: the merge request's source), the
            base of the branch's own coverage record; empty on a push
            or when the runner did not say.
        labels: The pull request's label names, as the event payload
            names them (GitLab: ``CI_MERGE_REQUEST_LABELS``); empty on
            a push, on a payload that does not name them, or when the
            runner did not say.
        attempt: Which attempt of the run this is, as the runner
            counts them from 1 (GitHub's and Gitea's
            ``GITHUB_RUN_ATTEMPT``); a rerun of some or all jobs is the
            next attempt. Empty on GitLab, and when the runner did not
            say. A shard records it, so the gate job's fold can tell
            shards of two attempts apart.
        pull_request: The pull request (or merge request) number from
            the event payload; ``None`` on a push, schedule, or dispatch.
        is_fork_pr: Whether this pull request (or merge request) comes
            from a fork repository whose token is read-only against
            upstream ``origin``.
    """

    forge: str
    run_id: str
    event: str
    ref: str
    head_sha: str = ""
    base_ref: str = ""
    leg: str = ""
    head_ref: str = ""
    labels: tuple[str, ...] = ()
    attempt: str = ""
    pull_request: int | None = None
    is_fork_pr: bool = False

    @property
    def shard(self) -> Shard:
        """The shard the leg runs as, read from the end of `leg`; one of one without.

        ``check-windows-latest-3.14-2of4`` runs as the second of four
        shards; ``check-ubuntu-latest-3.14``, and an empty leg, as the
        one shard of one. The label is the only source, so the shard
        and the leg cannot disagree. A [livery.workshop_sdk.Shard][].

        Raises:
            ValueError: When the label ends in a shard spelling outside
                the form, such as ``0of2``, naming it.
        """
        return shard_of(self.leg)


def is_main_push(run: RunContext | None, *, default_branch: str = "main") -> bool:
    """Whether *run* is a push to *default_branch* (never a queue or feature branch).

    Matches both Actions' full ref spelling (``refs/heads/<branch>``) and
    GitLab's short ref name (``<branch>``). Returns False when *run* is None,
    not a ``push`` event, or targets any other branch such as ``livery-queue/**``.
    """
    if run is None or getattr(run, "event", "") != "push":
        return False
    return getattr(run, "ref", "") in (f"refs/heads/{default_branch}", default_branch)


@value_record
@dataclass(frozen=True)
class LegScope:
    """What the gate ran on one check leg, as the marker the leg left says.

    Attributes:
        scope: What the gate ran: ``full``, ``affected``, ``nothing``,
            ``verified``, or ``unknown`` when no marker exists or it
            does not parse.
        packages: The paths of the suites a narrowed gate ran; empty
            for every other scope.
        leg: The label the leg's rows are keyed by
            (``check-ubuntu-latest-3.14``); empty when absent.
        base_tree: The tree a narrowed gate measured from; empty when
            absent.
        branch: The pull request branch whose proved rows satisfied a
            ``main`` push leg, when known; empty otherwise.
    """

    scope: str
    packages: tuple[str, ...] = ()
    leg: str = ""
    base_tree: str = ""
    branch: str = ""


@value_record
@dataclass(frozen=True)
class VerifiedBranch:
    """The branch whose proved rows cover a tree, or why the record could not say.

    Attributes:
        branch: The pull request branch whose run proved the tree;
            empty when no branch proved it or the record could not be read.
        reason: Why the record decided nothing; empty when the record was read.
    """

    branch: str
    reason: str = ""


@value_record
@dataclass(frozen=True)
class VerifiedPlan:
    """Verified-tree metadata in ``plan-meta/plan.json`` when checks were skipped."""

    tree: str
    branch: str
    run: str
    kind: str = "direct"
    superseded: bool = False
    skip_docs: bool = False


@value_record
@dataclass(frozen=True)
class NarrowedPlan:
    """PR narrowing metadata recorded in ``plan-meta/plan.json`` by ``ci.plan``.

    Attributes:
        tier: Narrowing tier (``no-check``, ``platform-neutral``, or ``full``).
        tree: Git tree object id (``HEAD:``) the narrowing decision was made on.
        skip_check: Whether the ``test`` matrix was skipped on this run.
        skip_docs: Whether the ``docs`` build was skipped on this run.
        jobs: The names of the legs the plan started, as the forge lists them.
    """

    tier: str
    tree: str
    skip_check: bool = False
    skip_docs: bool = False
    jobs: tuple[str, ...] = ()

    @property
    def tests(self) -> bool:
        """Whether the plan started a leg of the steps that vary over a dimension."""
        return any(name.startswith("test") for name in self.jobs)


#: Pattern matching ``<logical-runner>-<python-version>`` at the tail of a leg.
_LEG_PYTHON_RE = re.compile(r"^(?P<runner>.+)-\d+\.\d+[a-z0-9]*$")


def runner_of_leg(leg: str, known_runners: Sequence[str] = ()) -> str:
    """Extract the logical runner name from a CI leg label, or ``""``.

    Handles hyphenated logical runner names (such as ``linux-gpu`` or
    ``ubuntu-latest``) and sharded suffixes (``check-linux-gpu-3.14-1of2`` ->
    ``linux-gpu``).
    """
    if not leg:
        return ""
    base = platform_leg(leg)
    for prefix in ("check-", "test-", "suite-"):
        if base.startswith(prefix):
            body = base[len(prefix) :]
            break
    else:
        return ""
    if known_runners:
        for runner in sorted(known_runners, key=len, reverse=True):
            if body == runner or body.startswith(f"{runner}-"):
                return runner
    matched = _LEG_PYTHON_RE.match(body)
    if matched is not None:
        return matched.group("runner")
    return ""


#: Prefix of synthetic merge-queue branches that carry batch provenance.
QUEUE_BRANCH_PREFIX = "livery-queue/"

#: The state store's series that says what each merge queue batch is made of.
QUEUE_BATCHES_SERIES = "queue/batches"


def is_queue_branch(branch_or_ref: str) -> bool:
    """Whether *branch_or_ref* names a synthetic ``livery-queue/*`` branch."""
    clean = branch_or_ref.strip().removeprefix("refs/heads/")
    return clean.startswith(QUEUE_BRANCH_PREFIX)


def is_degradable_run(event: str, ref: str = "") -> bool:
    """Whether a CI run (*event*, *ref*) honours ``LIVERY_SKIP_RUNNERS``.

    Pull requests, batched merge-queue push runs (``livery-queue/**``), and
    ``main`` pushes may bypass degraded runners; tag pushes, other branches,
    scheduled runs, and manual dispatches always ignore degraded mode.
    """
    if event == "pull_request":
        return True
    if event == "push" and ref:
        if ref in ("main", "refs/heads/main"):
            return True
        return is_queue_branch(ref)
    return False


@value_record
@dataclass(frozen=True)
class BatchMember:
    """The merge queue batch whose run proved a tree that reached ``main``.

    Attributes:
        tree: The git tree.
        batch_tree: The tree of the batch's last member, which the run tested.
        superseded: Whether ``main`` has moved past the commit already.
    """

    tree: str
    batch_tree: str
    superseded: bool = False
