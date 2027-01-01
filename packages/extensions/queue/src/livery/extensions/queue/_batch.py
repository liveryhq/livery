"""Pure-git batch synthesis, persistent slot state, and batch builder protocols.

Keeps batch construction and state persistence behind narrow protocols
([livery.extensions.queue._batch.BatchBuilder][] and
[livery.extensions.queue._batch.BatchStateStore][]) so the batched queue
engine runs deterministically in milliseconds in tests without git
subprocesses or network I/O, while production runs in Tier 1 isolation
purely over ``.git/objects`` without ever touching the working tree, index,
or git hooks.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import tempfile
from collections.abc import Callable, Generator, Iterable, Mapping, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Any, Literal, Protocol, TypeAlias

from livery import git
from livery.forge import PullRequest
from livery.workshop import (
    QUEUE_BRANCH_PREFIX,
    BatchProvenance,
    TOMLDecodeError,
    parse_toml_text,
    state_store,
    write_batch_provenance,
)

#: Default maximum number of pull requests combined in one batch.
DEFAULT_MAX_BATCH_SIZE = 5

#: Default maximum concurrent speculative trains in speculative mode.
DEFAULT_MAX_SPECULATIVE = 2

#: Default settle window (seconds) before launching a partial non-urgent batch.
DEFAULT_BATCH_WINDOW_SECONDS = 10

#: Upper bound on ``[queue] batch-window-seconds``.
MAX_BATCH_WINDOW_SECONDS = 60

#: Default bounded startup window (seconds) within which a pushed batch's CI
#: workflow run must appear before the stuck batch expires and re-synthesizes.
DEFAULT_BATCH_STARTUP_TIMEOUT_SECONDS = 300

#: Git-stored state series holding the active batch slot list.
QUEUE_STATE = git.Series("queue/state", window=50, ci_only=False)

#: Row filename inside ``refs/workshop/queue/state`` holding current slot state.
_STATE_ROW = "state.json"

#: Default author/committer identity for synthetic batch commits in `.git/objects`.
_SYNTHETIC_IDENTITY = ("livery-queue", "queue@livery.invalid")

#: Regex matching conflict file paths emitted by ``git merge-tree``.
_CONFLICT_PATH_RE = re.compile(r"Merge conflict in (.+)$")

BatchStatus = Literal["running", "landing"]
BatchPriority = Literal["urgent", "normal"]
ConflictKind = Literal["base-conflict", "cross-pr-conflict"]
EvictionAction: TypeAlias = Literal["evicted-conflict", "evicted-red"]
"""Eviction kind recorded in [livery.extensions.queue.EvictionRecord][]."""

#: Maximum recent eviction records retained in ``refs/workshop/queue/state``.
_MAX_EVICTIONS = 50

#: Maximum recent known-red synthesized trees retained in ``refs/workshop/queue/state``.
_MAX_RED_TREES = 50

#: Manifest and CI filenames that disqualify a path from the pure prose/docs fast lane.
_NON_PROSE_FILENAMES: frozenset[str] = frozenset(
    {
        ".gitlab-ci.yml",
        ".workshop-rendered",
        "CODEOWNERS",
        "Cargo.lock",
        "Cargo.toml",
        "extension.toml",
        "package-lock.json",
        "package.json",
        "pnpm-lock.yaml",
        "pyproject.toml",
        "setup.sh",
        "toolroom.lock",
        "uv.lock",
        "workshop.toml",
    }
)

#: Code, script, and manifest extensions excluded from the pure prose/docs fast lane.
_NON_PROSE_SUFFIXES: tuple[str, ...] = (
    ".bash",
    ".bat",
    ".c",
    ".cc",
    ".cjs",
    ".cmd",
    ".cpp",
    ".go",
    ".h",
    ".hpp",
    ".js",
    ".jsx",
    ".lock",
    ".mjs",
    ".ps1",
    ".py",
    ".pyi",
    ".rs",
    ".sh",
    ".toml",
    ".ts",
    ".tsx",
    ".zsh",
)


def is_prose_only_path(path: str) -> bool:
    """True if *path* is pure prose/docs (``notes/**``, ``docs/**``, ``*.md``)."""
    cleaned = path.strip().replace("\\", "/").lstrip("/")
    if not cleaned:
        return False
    basename = PurePosixPath(cleaned).name
    lowered = cleaned.lower()
    if basename in _NON_PROSE_FILENAMES or lowered.endswith(_NON_PROSE_SUFFIXES):
        return False
    return cleaned.startswith(("notes/", "docs/")) or lowered.endswith(".md")


def is_prose_only_paths(paths: Iterable[str]) -> bool:
    """Whether *paths* is non-empty and every entry satisfies `is_prose_only_path`."""
    saw_any = False
    for path in paths:
        saw_any = True
        if not is_prose_only_path(path):
            return False
    return saw_any


def store_series(root: Path) -> tuple[git.Series | git.Keyed, ...]:
    """Answer ``store.series``: register ``refs/workshop/queue/state``."""
    del root
    return (QUEUE_STATE,)


@dataclass(frozen=True)
class BatchMember:
    """One pull request included in a synthetic queue batch.

    Attributes:
        number: Pull request number.
        head_sha: Pull request head commit SHA when batched.
        branch: Pull request head branch name (used for proved-unit reuse).
        title: Pull request title (squash commit subject).
        body: Pull request description (squash commit body).
        expected_tree: Synthesized git tree SHA at this step in the batch.
    """

    number: int
    head_sha: str
    branch: str
    title: str
    body: str = ""
    expected_tree: str = ""

    def to_dict(self) -> dict[str, Any]:
        """Serialize for ``refs/workshop/queue/state``."""
        return {
            "body": self.body,
            "branch": self.branch,
            "expected_tree": self.expected_tree,
            "head_sha": self.head_sha,
            "number": self.number,
            "title": self.title,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> BatchMember | None:
        """Deserialize from JSON; returns ``None`` if malformed."""
        raw_num = data.get("number")
        if not isinstance(raw_num, int) or isinstance(raw_num, bool) or raw_num <= 0:
            return None
        head_sha = str(data.get("head_sha", "") or "").strip()
        if not head_sha:
            return None
        return cls(
            number=raw_num,
            head_sha=head_sha,
            branch=str(data.get("branch", "") or "").strip(),
            title=str(data.get("title", "") or ""),
            body=str(data.get("body", "") or ""),
            expected_tree=str(data.get("expected_tree", "") or "").strip(),
        )


@dataclass(frozen=True)
class BatchState:
    """Persistent state of one active batch slot on ``refs/workshop/queue/state``.

    Attributes:
        batch_id: Deterministic 12-hex identifier for the batch.
        branch: Synthetic branch name ``livery-queue/batch-<batch_id>``.
        base_sha: Base branch SHA the batch was synthesized on top of.
        tip_sha: Synthesized commit SHA pushed to ``branch``.
        status: ``"running"`` while waiting on CI or ``"landing"`` once green.
        members: Ordered PRs in this batch.
        priority: ``"urgent"`` or ``"normal"``.
        parent_batch: Previous batch branch when this batch was created by bisect.
        extra_bases: Additional reusable base branches/slugs (for example
            earlier speculative train branches and their member branches).
        flaky_retried: Whether a bounded flaky rerun was already triggered.
        created_at: ISO-8601 UTC timestamp when the batch started.
        pushed: Whether ``branch`` was pushed to the forge remote (False when a
            speculative slot's synthesized tree was already proved in
            ``proved/trees`` and skipped pushing a CI branch).
    """

    batch_id: str
    branch: str
    base_sha: str
    tip_sha: str
    status: BatchStatus
    members: tuple[BatchMember, ...]
    priority: BatchPriority = "normal"
    parent_batch: str = ""
    extra_bases: tuple[str, ...] = ()
    flaky_retried: bool = False
    created_at: str = ""
    pushed: bool = True

    @property
    def member_bases(self) -> tuple[str, ...]:
        """Deduplicated proved-store slugs for each member PR's branch."""
        return tuple(
            dict.fromkeys(
                git.slug(member.branch) for member in self.members if member.branch
            )
        )

    @property
    def expected_trees(self) -> tuple[str, ...]:
        """Ordered synthesized tree SHAs ``(T_1, ..., T_K)`` for this batch."""
        return tuple(
            member.expected_tree for member in self.members if member.expected_tree
        )

    def to_dict(self) -> dict[str, Any]:
        """Serialize for ``refs/workshop/queue/state``."""
        payload: dict[str, Any] = {
            "base_sha": self.base_sha,
            "batch_id": self.batch_id,
            "branch": self.branch,
            "created_at": self.created_at,
            "extra_bases": list(self.extra_bases),
            "flaky_retried": self.flaky_retried,
            "members": [member.to_dict() for member in self.members],
            "parent_batch": self.parent_batch,
            "priority": self.priority,
            "status": self.status,
            "tip_sha": self.tip_sha,
        }
        if not self.pushed:
            payload["pushed"] = False
        return payload

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> BatchState | None:
        """Deserialize from JSON; returns ``None`` if malformed."""
        batch_id = str(data.get("batch_id", "") or "").strip()
        branch = str(data.get("branch", "") or "").strip()
        base_sha = str(data.get("base_sha", "") or "").strip()
        tip_sha = str(data.get("tip_sha", "") or "").strip()
        if not batch_id or not branch or not base_sha or not tip_sha:
            return None
        raw_status = str(data.get("status", "running") or "running").strip()
        status: BatchStatus = "landing" if raw_status == "landing" else "running"
        raw_priority = str(data.get("priority", "normal") or "normal").strip()
        priority: BatchPriority = "urgent" if raw_priority == "urgent" else "normal"
        raw_members = data.get("members")
        if not isinstance(raw_members, list):
            return None
        members: list[BatchMember] = []
        for item in raw_members:
            if not isinstance(item, Mapping):
                return None
            parsed = BatchMember.from_dict(item)
            if parsed is None:
                return None
            members.append(parsed)
        if not members:
            return None
        raw_extra = data.get("extra_bases")
        extra_bases = (
            tuple(str(item).strip() for item in raw_extra if str(item).strip())
            if isinstance(raw_extra, list)
            else ()
        )
        return cls(
            batch_id=batch_id,
            branch=branch,
            base_sha=base_sha,
            tip_sha=tip_sha,
            status=status,
            members=tuple(members),
            priority=priority,
            parent_batch=str(data.get("parent_batch", "") or "").strip(),
            extra_bases=extra_bases,
            flaky_retried=bool(data.get("flaky_retried", False)),
            created_at=str(data.get("created_at", "") or "").strip(),
            pushed=bool(data.get("pushed", True)),
        )


@dataclass(frozen=True)
class EvictionRecord:
    """Recorded queue eviction for a pull request at a specific head commit.

    Persisted in ``refs/workshop/queue/state`` so ``fm status`` and
    ``fm submit`` can distinguish a queue eviction from a manual disarm on
    every forge without parsing pull request comments.

    Attributes:
        pr_number: Evicted pull request number.
        head_sha: Pull request head SHA when evicted.
        action: Eviction kind (``"evicted-conflict"`` or ``"evicted-red"``).
        reason: Concise human-readable reason for the eviction.
        evicted_at: ISO-8601 UTC timestamp when evicted.
    """

    pr_number: int
    head_sha: str
    action: EvictionAction
    reason: str
    evicted_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        """Serialize for ``refs/workshop/queue/state``."""
        return {
            "action": self.action,
            "evicted_at": self.evicted_at,
            "head_sha": self.head_sha,
            "pr_number": self.pr_number,
            "reason": self.reason,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> EvictionRecord | None:
        """Deserialize from JSON; returns ``None`` if malformed."""
        raw_num = data.get("pr_number")
        if not isinstance(raw_num, int) or isinstance(raw_num, bool) or raw_num <= 0:
            return None
        head_sha = str(data.get("head_sha", "") or "").strip()
        raw_action = str(data.get("action", "") or "").strip()
        if not head_sha or raw_action not in ("evicted-conflict", "evicted-red"):
            return None
        action: EvictionAction = (
            "evicted-conflict" if raw_action == "evicted-conflict" else "evicted-red"
        )
        return cls(
            pr_number=raw_num,
            head_sha=head_sha,
            action=action,
            reason=str(data.get("reason", "") or ""),
            evicted_at=str(data.get("evicted_at", "") or "").strip(),
        )


@dataclass(frozen=True)
class RedTreeRecord:
    """Recorded red CI verdict for a synthesized batch git tree.

    Persisted in ``refs/workshop/queue/state`` so bisect steps and subsequent
    ticks skip re-testing a synthesized tree that already failed CI.

    Attributes:
        tree: Synthesized git tree SHA that failed CI.
        batch_branch: Synthetic ``livery-queue/*`` branch that proved it red.
        parent_batch: Ancestor batch branch carried into that failed batch.
        extra_bases: Additional ancestor bases carried into that failed batch.
        detail: Concise failure description recorded from the red verdict.
        recorded_at: ISO-8601 UTC timestamp when recorded.
    """

    tree: str
    batch_branch: str = ""
    parent_batch: str = ""
    extra_bases: tuple[str, ...] = ()
    detail: str = ""
    recorded_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        """Serialize for ``refs/workshop/queue/state``."""
        return {
            "batch_branch": self.batch_branch,
            "detail": self.detail,
            "extra_bases": list(self.extra_bases),
            "parent_batch": self.parent_batch,
            "recorded_at": self.recorded_at,
            "tree": self.tree,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> RedTreeRecord | None:
        """Deserialize from JSON; returns ``None`` if malformed."""
        tree = str(data.get("tree", "") or "").strip()
        if not tree:
            return None
        raw_extra = data.get("extra_bases")
        extra_bases = (
            tuple(str(item).strip() for item in raw_extra if str(item).strip())
            if isinstance(raw_extra, list)
            else ()
        )
        return cls(
            tree=tree,
            batch_branch=str(data.get("batch_branch", "") or "").strip(),
            parent_batch=str(data.get("parent_batch", "") or "").strip(),
            extra_bases=extra_bases,
            detail=str(data.get("detail", "") or ""),
            recorded_at=str(data.get("recorded_at", "") or "").strip(),
        )


@dataclass(frozen=True)
class BatchQueueState:
    """Multi-slot queue state persisted in ``refs/workshop/queue/state``.

    Stored as a ``slots`` list (``max_slots = 1`` in ``"batched"`` mode, up to
    ``max_speculative`` in ``"speculative"`` mode), a bounded ``evictions``
    ring keyed by ``(pr_number, head_sha)``, and a bounded ``red_trees`` ring
    keyed by synthesized git tree SHA so bisect avoids re-testing known-red
    trees.
    """

    slots: tuple[BatchState, ...] = ()
    evictions: tuple[EvictionRecord, ...] = ()
    red_trees: tuple[RedTreeRecord, ...] = ()

    def with_slots(self, slots: Sequence[BatchState]) -> BatchQueueState:
        """Return a copy with *slots* replaced while keeping evictions and red trees."""
        return BatchQueueState(
            slots=tuple(slots),
            evictions=self.evictions,
            red_trees=self.red_trees,
        )

    def with_eviction(
        self, record: EvictionRecord, *, limit: int = _MAX_EVICTIONS
    ) -> BatchQueueState:
        """Return a copy recording *record*, replacing any older entry for its PR."""
        kept = [item for item in self.evictions if item.pr_number != record.pr_number]
        kept.append(record)
        return BatchQueueState(
            slots=self.slots,
            evictions=tuple(kept[-limit:]),
            red_trees=self.red_trees,
        )

    def eviction_for(self, pr_number: int, head_sha: str) -> EvictionRecord | None:
        """The recorded eviction for *(pr_number, head_sha)*, or ``None``."""
        if not head_sha:
            return None
        for record in reversed(self.evictions):
            if record.pr_number == pr_number and record.head_sha == head_sha:
                return record
        return None

    def with_red_tree(
        self, record: RedTreeRecord, *, limit: int = _MAX_RED_TREES
    ) -> BatchQueueState:
        """Return a copy recording known-red synthesized *record*, replacing prior."""
        if not record.tree:
            return self
        kept = [item for item in self.red_trees if item.tree != record.tree]
        kept.append(record)
        return BatchQueueState(
            slots=self.slots,
            evictions=self.evictions,
            red_trees=tuple(kept[-limit:]),
        )

    def red_tree_for(self, tree: str) -> RedTreeRecord | None:
        """The recorded red verdict for synthesized *tree*, or ``None``."""
        if not tree:
            return None
        for record in reversed(self.red_trees):
            if record.tree == tree:
                return record
        return None

    def to_dict(self) -> dict[str, Any]:
        """Serialize to JSON mapping."""
        payload: dict[str, Any] = {"slots": [slot.to_dict() for slot in self.slots]}
        if self.evictions:
            payload["evictions"] = [record.to_dict() for record in self.evictions]
        if self.red_trees:
            payload["red_trees"] = [record.to_dict() for record in self.red_trees]
        return payload

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> BatchQueueState:
        """Deserialize from JSON mapping, skipping malformed entries."""
        raw_slots = data.get("slots")
        parsed_slots: list[BatchState] = []
        if isinstance(raw_slots, list):
            for item in raw_slots:
                if isinstance(item, Mapping):
                    slot = BatchState.from_dict(item)
                    if slot is not None:
                        parsed_slots.append(slot)
        raw_evictions = data.get("evictions")
        parsed_evictions: list[EvictionRecord] = []
        if isinstance(raw_evictions, list):
            for item in raw_evictions:
                if isinstance(item, Mapping):
                    rec = EvictionRecord.from_dict(item)
                    if rec is not None:
                        parsed_evictions.append(rec)
        raw_red_trees = data.get("red_trees")
        parsed_red_trees: list[RedTreeRecord] = []
        if isinstance(raw_red_trees, list):
            for item in raw_red_trees:
                if isinstance(item, Mapping):
                    red_rec = RedTreeRecord.from_dict(item)
                    if red_rec is not None:
                        parsed_red_trees.append(red_rec)
        return cls(
            slots=tuple(parsed_slots),
            evictions=tuple(parsed_evictions),
            red_trees=tuple(parsed_red_trees),
        )


@dataclass(frozen=True)
class SynthesizedBatch:
    """Result of successfully synthesizing a batch commit chain."""

    batch_id: str
    branch: str
    base_sha: str
    tip_sha: str
    members: tuple[BatchMember, ...]


@dataclass(frozen=True)
class ConflictResult:
    """Classified conflict encountered while synthesizing a candidate batch.

    Attributes:
        kind: ``"base-conflict"`` when the PR conflicts against ``base_sha``
            alone, or ``"cross-pr-conflict"`` when it merges cleanly onto
            ``base_sha`` alone but conflicts with earlier batch members.
        pr_number: Offending pull request number.
        reason: Concise human-readable conflict description.
        conflicting_paths: Repository-relative conflicting paths when known.
    """

    kind: ConflictKind
    pr_number: int
    reason: str
    conflicting_paths: tuple[str, ...] = ()


def compute_batch_id(base_sha: str, members: Sequence[BatchMember]) -> str:
    """Deterministic 12-hex batch id from *base_sha* and ordered *(pr, head_sha)*."""
    payload = {
        "base_sha": base_sha,
        "members": [[member.number, member.head_sha] for member in members],
    }
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:12]


def batch_branch_name(batch_id: str) -> str:
    """Synthetic branch name for *batch_id* under ``livery-queue/``."""
    return f"{QUEUE_BRANCH_PREFIX}batch-{batch_id}"


def batch_provenance_for(batch: BatchState) -> BatchProvenance:
    """Build the workshop `BatchProvenance` record for *batch*."""
    return BatchProvenance(
        batch_id=batch.batch_id,
        branch=batch.branch,
        base_sha=batch.base_sha,
        members=tuple(member.number for member in batch.members),
        member_bases=batch.member_bases,
        parent_batch=batch.parent_batch,
        extra_bases=batch.extra_bases,
        expected_trees=batch.expected_trees,
        when=batch.created_at or datetime.now(UTC).isoformat(timespec="seconds"),
    )


class BatchStateStore(Protocol):
    """Persistence boundary for active batch slot state and provenance."""

    def read(self) -> BatchQueueState:
        """Read the current persisted slot state (empty when absent)."""
        ...

    def write(self, state: BatchQueueState, *, message: str = "") -> None:
        """Persist *state* atomically."""
        ...

    def write_provenance(self, provenance: BatchProvenance) -> None:
        """Persist *provenance* to ``refs/workshop/queue/batches``."""
        ...

    def listed(self) -> AbstractContextManager[None]:
        """Answer the reads and writes inside from one look at the remote."""
        ...


class BatchBuilder(Protocol):
    """Pure-git synthesis and remote branch boundary for batched queue runs."""

    def is_up_to_date(self, base_sha: str, pr: PullRequest) -> bool:
        """Whether *pr*'s head commit already contains *base_sha*."""
        ...

    def synthesize(
        self,
        base_sha: str,
        members: Sequence[BatchMember],
        *,
        base_branch: str = "main",
        head_ref: Callable[[int], str] | None = None,
        main_sha: str = "",
        main_branch: str = "main",
        upstream_members: Sequence[int] = (),
    ) -> SynthesizedBatch | ConflictResult:
        """Synthesize *members* onto *base_sha* or classify the first conflict."""
        ...

    def push_branch(self, branch: str, tip_sha: str) -> None:
        """Push *tip_sha* to ``refs/heads/<branch>`` on the forge remote."""
        ...

    def delete_branch(self, branch: str) -> None:
        """Delete ``refs/heads/<branch>`` on the forge remote (idempotent)."""
        ...


class MemoryBatchStateStore:
    """In-memory `BatchStateStore` for fast deterministic unit tests."""

    def __init__(self, initial: BatchQueueState | None = None) -> None:
        self.state: BatchQueueState = initial or BatchQueueState()
        self.provenances: list[BatchProvenance] = []
        self.writes: list[BatchQueueState] = []

    def read(self) -> BatchQueueState:
        """Return the current in-memory slot state."""
        return self.state

    def write(self, state: BatchQueueState, *, message: str = "") -> None:
        """Store *state* in memory."""
        del message
        self.state = state
        self.writes.append(state)

    def write_provenance(self, provenance: BatchProvenance) -> None:
        """Append *provenance* to the recorded list."""
        self.provenances.append(provenance)

    def listed(self) -> AbstractContextManager[None]:
        """Do nothing: the state is in memory."""
        return contextlib.nullcontext()


class GitBatchStateStore:
    """Git-backed `BatchStateStore` writing to ``refs/workshop/queue/*``."""

    def __init__(self, root: Path, *, store: git.StateStore | None = None) -> None:
        self._root = root
        self._store = state_store(root) if store is None else store

    def read(self) -> BatchQueueState:
        """Read ``state.json`` from ``refs/workshop/queue/state``."""
        try:
            with git.remote_snapshot(self._store, fetch=(QUEUE_STATE.name,)):
                found, why = QUEUE_STATE.row(self._store, _STATE_ROW)
        except (git.GitError, OSError):
            return BatchQueueState()
        if why or found is None:
            return BatchQueueState()
        return BatchQueueState.from_dict(found.data)

    def write(self, state: BatchQueueState, *, message: str = "") -> None:
        """Write ``state.json`` to ``refs/workshop/queue/state``."""
        note = message or f"queue: state ({len(state.slots)} active slot(s))"
        QUEUE_STATE.put(self._store, {_STATE_ROW: state.to_dict()}, message=note)

    def write_provenance(self, provenance: BatchProvenance) -> None:
        """Write *provenance* to ``refs/workshop/queue/batches``."""
        write_batch_provenance(self._root, provenance, store=self._store)

    @contextlib.contextmanager
    def listed(self) -> Generator[None]:
        """Answer the reads and writes inside from one listing of the remote.

        Alone, a read lists the remote and a write fetches the ref before it
        pushes, so a change to the state costs three round trips and costs
        two here. Each push still compares with the commit that was listed
        and lists again when another writer moved it. A listing that cannot
        open leaves each read and write to its own.
        """
        with contextlib.ExitStack() as stack:
            with contextlib.suppress(git.GitError, OSError):
                stack.enter_context(
                    git.remote_snapshot(self._store, fetch=(QUEUE_STATE.name,))
                )
            yield


def _extract_conflict_paths(output: str) -> tuple[str, ...]:
    """Parse conflicting repo-relative paths from ``git merge-tree`` output."""
    paths: list[str] = []
    for line in output.splitlines():
        match = _CONFLICT_PATH_RE.search(line)
        if match is not None:
            cleaned = match.group(1).strip().replace("\\", "/")
            if cleaned:
                paths.append(cleaned)
    return tuple(dict.fromkeys(paths))


#: Codeowners paths eligible for pure-git deterministic healing.
_CODEOWNERS_PATHS: frozenset[str] = frozenset(
    {
        "CODEOWNERS",
        ".github/CODEOWNERS",
        ".gitlab/CODEOWNERS",
        ".gitea/CODEOWNERS",
    }
)

_REGION_OPEN_RE = re.compile(
    r"^\s*(?:#|//)\s*-- workshop: region ([A-Za-z0-9_-]+), .*--\s*$"
)
_REGION_CLOSE_RE = re.compile(
    r"^\s*(?:#|//)\s*-- workshop: end ([A-Za-z0-9_-]+) --\s*$"
)
_TABLE_HEADER_RE = re.compile(r"^\s*\[([^\]]+)\]\s*$")
_QUOTED_ITEM_RE = re.compile(r'^(\s*)"([^"\\]+)"(,?)\s*$')
_REQ_NAME_RE = re.compile(r"^([A-Za-z0-9][A-Za-z0-9._-]*)")


def _is_workshop_rendered_path(path: str) -> bool:
    """Whether *path* is a ``.workshop-rendered`` receipt file."""
    return path == ".workshop-rendered" or path.endswith("/.workshop-rendered")


def _is_codeowners_path(path: str) -> bool:
    """Whether *path* is a recognized CODEOWNERS file."""
    return path in _CODEOWNERS_PATHS


def _is_healable_generated_path(path: str) -> bool:
    """Whether *path* is eligible for pure-git generated manifest healing."""
    return (
        _is_workshop_rendered_path(path)
        or _is_codeowners_path(path)
        or path == "pyproject.toml"
    )


def _is_generated_workflow_path(path: str) -> bool:
    """Whether *path* is a workshop-emitted CI workflow, pin, or entry file."""
    return (
        path in (".gitlab-ci.yml", "setup.sh")
        or (
            path.startswith((".github/workflows/", ".gitea/workflows/"))
            and path.endswith(".yml")
        )
        or (path.startswith(".workshop-pins/") and path.endswith(".txt"))
    )


def _changed_paths(root: Path, base_sha: str, target_sha: str) -> frozenset[str]:
    """Paths modified between *base_sha* and *target_sha*; empty when unavailable."""
    if not base_sha or base_sha == target_sha:
        return frozenset()
    try:
        return frozenset(git.paths_between(root, base_sha, target_sha))
    except git.GitError:
        return frozenset()


def _dual_edited_generated_workflows(
    root: Path,
    *,
    ours_changed: frozenset[str],
    theirs_changed: frozenset[str],
    tree: str,
) -> tuple[str, ...]:
    """Workshop-generated workflow/entry files modified by both sides of a merge."""
    shared = sorted(
        path
        for path in (ours_changed & theirs_changed)
        if _is_generated_workflow_path(path)
    )
    drifted: list[str] = []
    for path in shared:
        cat = git.call(root, "cat-file", "-p", f"{tree}:{path}")
        if cat.code == 0 and cat.stdout.startswith("# Generated by workshop."):
            drifted.append(path)
    return tuple(drifted)


def _refresh_clean_receipts_in_tree(
    root: Path,
    *,
    tree: str,
    shared_paths: frozenset[str],
) -> str:
    """Recompute stale ``.workshop-rendered`` digests for clean shared files."""
    candidates = sorted(
        path for path in shared_paths if not _is_workshop_rendered_path(path)
    )
    if not candidates:
        return tree
    manifest_paths: set[str] = {".workshop-rendered"}
    for path in candidates:
        parent = PurePosixPath(path).parent.as_posix()
        if parent not in ("", "."):
            manifest_paths.add(f"{parent}/.workshop-rendered")
    healed_blobs: dict[str, str] = {}
    for mpath in sorted(manifest_paths):
        res = git.call(root, "cat-file", "-p", f"{tree}:{mpath}")
        if res.code != 0 or not res.stdout.strip():
            continue
        try:
            manifest_obj = json.loads(res.stdout)
        except ValueError:
            continue
        if not isinstance(manifest_obj, dict):
            continue
        parent = PurePosixPath(mpath).parent.as_posix()
        prefix = "" if parent in ("", ".") else f"{parent}/"
        updated = False
        for path in candidates:
            if prefix:
                if not path.startswith(prefix):
                    continue
                rel = path.removeprefix(prefix)
            else:
                rel = path
            if rel not in manifest_obj:
                continue
            blob = git.call(root, "cat-file", "-p", f"{tree}:{path}")
            if blob.code != 0:
                continue
            digest = _owned_digest(blob.stdout.encode("utf-8"))
            if manifest_obj[rel] != digest:
                manifest_obj[rel] = digest
                updated = True
        if updated:
            content = (
                json.dumps(manifest_obj, indent=2, sort_keys=True) + "\n"
            ).encode("utf-8")
            healed_blobs[mpath] = _hash_blob_bytes(root, content)
    if not healed_blobs:
        return tree
    with tempfile.TemporaryDirectory() as scratch:
        index_path = Path(scratch) / "index"
        env = {**os.environ, "GIT_INDEX_FILE": str(index_path)}
        git.run(root, "read-tree", tree, env=env)
        for path, blob_sha in healed_blobs.items():
            git.run(
                root,
                "update-index",
                "--add",
                "--cacheinfo",
                f"100644,{blob_sha},{path}",
                env=env,
            )
        return git.run(root, "write-tree", env=env).strip()


def _three_way_merge_str_map(
    base: Mapping[str, str],
    ours: Mapping[str, str],
    theirs: Mapping[str, str],
) -> dict[str, str] | None:
    """Key-level 3-way merge of string maps; ``None`` on same-key conflict."""
    merged: dict[str, str] = {}
    for key in sorted(set(base) | set(ours) | set(theirs)):
        in_base = key in base
        in_ours = key in ours
        in_theirs = key in theirs
        b_val = base.get(key)
        o_val = ours.get(key)
        t_val = theirs.get(key)
        if in_ours and in_theirs and o_val == t_val:
            assert o_val is not None
            merged[key] = o_val
            continue
        if in_ours and in_base and o_val == b_val:
            if in_theirs:
                assert t_val is not None
                merged[key] = t_val
            continue
        if in_theirs and in_base and t_val == b_val:
            if in_ours:
                assert o_val is not None
                merged[key] = o_val
            continue
        if not in_base and in_ours and not in_theirs:
            assert o_val is not None
            merged[key] = o_val
            continue
        if not in_base and in_theirs and not in_ours:
            assert t_val is not None
            merged[key] = t_val
            continue
        return None
    return merged


def _three_way_merge_json_map(
    base: Mapping[str, Any],
    ours: Mapping[str, Any],
    theirs: Mapping[str, Any],
    *,
    overrides: Mapping[str, Any] = {},
) -> dict[str, Any] | None:
    """Key-level 3-way merge of JSON dicts; ``None`` on same-key conflict."""
    merged: dict[str, Any] = {}
    keys = sorted(set(base) | set(ours) | set(theirs))
    for key in keys:
        in_base = key in base
        in_ours = key in ours
        in_theirs = key in theirs
        b_val = base.get(key)
        o_val = ours.get(key)
        t_val = theirs.get(key)
        if key in overrides:
            merged[key] = overrides[key]
            continue
        if in_ours and in_theirs and o_val == t_val:
            merged[key] = o_val
            continue
        if in_ours and in_base and o_val == b_val:
            if in_theirs:
                merged[key] = t_val
            continue
        if in_theirs and in_base and t_val == b_val:
            if in_ours:
                merged[key] = o_val
            continue
        if not in_base and in_ours and not in_theirs:
            merged[key] = o_val
            continue
        if not in_base and in_theirs and not in_ours:
            merged[key] = t_val
            continue
        if (
            isinstance(o_val, Mapping)
            and isinstance(t_val, Mapping)
            and (not in_base or isinstance(b_val, Mapping))
        ):
            nested = _three_way_merge_json_map(
                b_val if isinstance(b_val, Mapping) else {},
                o_val,
                t_val,
            )
            if nested is None:
                return None
            merged[key] = nested
            continue
        return None
    return merged


def _parse_codeowners(
    text: str,
) -> tuple[tuple[str, ...], dict[str, str]] | None:
    """Parse a sorted generated CODEOWNERS file into ``(header_lines, entries)``.

    Returns ``None`` when any rule is malformed, duplicated, or unsorted, or
    when comments appear after rule lines, so hand-ordered files fail closed.
    """
    header: list[str] = []
    entries: dict[str, str] = {}
    in_header = True
    for line in text.replace("\r\n", "\n").splitlines():
        stripped = line.strip()
        if not stripped:
            if in_header:
                header.append("")
            continue
        if stripped.startswith("#"):
            if not in_header:
                return None
            header.append(line)
            continue
        in_header = False
        parts = stripped.split()
        if len(parts) < 2 or parts[0].startswith("[") or parts[0] in entries:
            return None
        entries[parts[0]] = line
    keys = list(entries)
    if keys != sorted(keys):
        return None
    return tuple(header), entries


def _three_way_merge_codeowners(
    base_raw: str, ours_raw: str, theirs_raw: str
) -> str | None:
    """Three-way merge sorted generated CODEOWNERS files; ``None`` on conflict."""
    base = _parse_codeowners(base_raw)
    ours = _parse_codeowners(ours_raw)
    theirs = _parse_codeowners(theirs_raw)
    if base is None or ours is None or theirs is None:
        return None
    base_hdr, base_entries = base
    ours_hdr, ours_entries = ours
    theirs_hdr, theirs_entries = theirs
    if ours_hdr == theirs_hdr or theirs_hdr == base_hdr:
        merged_hdr = ours_hdr
    elif ours_hdr == base_hdr:
        merged_hdr = theirs_hdr
    else:
        return None
    merged_entries = _three_way_merge_str_map(
        base_entries, ours_entries, theirs_entries
    )
    if merged_entries is None:
        return None
    out_lines = [*merged_hdr, *(merged_entries[k] for k in sorted(merged_entries))]
    return "\n".join(out_lines) + "\n"


@dataclass(frozen=True)
class _ParsedRootPyproject:
    """Decomposed root ``pyproject.toml`` for deterministic 3-way merging."""

    skeleton: tuple[str, ...]
    regions: dict[str, str]
    members: tuple[str, ...]
    members_multiline: bool
    sources: dict[str, str]
    dev_blocks: tuple[tuple[tuple[str, ...], tuple[str, ...]], ...]


def _norm_requirement_name(requirement: str) -> str | None:
    """Normalize the distribution name prefix of a PEP 508 requirement string."""
    match = _REQ_NAME_RE.match(requirement.strip())
    return re.sub(r"[-_.]+", "-", match.group(1)).lower() if match else None


def _parse_root_pyproject(text: str) -> _ParsedRootPyproject | None:
    """Decompose root ``pyproject.toml`` into skeleton plus deterministic sections."""
    normalized = text.replace("\r\n", "\n")
    if not normalized.strip():
        return None
    try:
        parse_toml_text(normalized)
    except TOMLDecodeError:
        return None

    lines = normalized.splitlines()
    skeleton: list[str] = []
    regions: dict[str, str] = {}
    members: tuple[str, ...] = ()
    saw_members = False
    members_multiline = False
    sources: dict[str, str] = {}
    saw_sources = False
    dev_blocks: list[tuple[tuple[str, ...], tuple[str, ...]]] = []
    saw_dev = False

    section = ""
    index = 0
    total = len(lines)
    while index < total:
        line = lines[index]
        opened = _REGION_OPEN_RE.match(line)
        if opened is not None:
            region_name = opened.group(1)
            skeleton.append(line)
            body_lines: list[str] = []
            index += 1
            closed_ok = False
            while index < total:
                closed = _REGION_CLOSE_RE.match(lines[index])
                if closed is not None and closed.group(1) == region_name:
                    regions[region_name] = "".join(f"{item}\n" for item in body_lines)
                    skeleton.append(f"__WORKSHOP_REGION__:{region_name}")
                    skeleton.append(lines[index])
                    closed_ok = True
                    index += 1
                    break
                body_lines.append(lines[index])
                index += 1
            if not closed_ok:
                return None
            continue

        header_match = _TABLE_HEADER_RE.match(line)
        if header_match is not None:
            section = header_match.group(1).strip()
            skeleton.append(line)
            index += 1
            if section == "tool.uv.sources":
                if saw_sources:
                    return None
                saw_sources = True
                while index < total:
                    cur = lines[index]
                    stripped = cur.strip()
                    if (
                        not stripped
                        or _REGION_OPEN_RE.match(cur) is not None
                        or _TABLE_HEADER_RE.match(cur) is not None
                    ):
                        break
                    if stripped.startswith("#"):
                        if sources:
                            return None
                        skeleton.append(cur)
                        index += 1
                        continue
                    key, sep, _rest = cur.partition("=")
                    key_name = key.strip()
                    if not sep or not key_name or key_name in sources:
                        return None
                    sources[key_name] = cur
                    index += 1
                skeleton.append("__WORKSHOP_SOURCES__")
            continue

        if section == "tool.uv.workspace" and line.lstrip().startswith("members = ["):
            if saw_members:
                return None
            saw_members = True
            block_lines = [line]
            if "]" not in line:
                members_multiline = True
                index += 1
                while index < total:
                    block_lines.append(lines[index])
                    if lines[index].strip() == "]":
                        break
                    index += 1
            raw_members = parse_toml_text("\n".join(block_lines)).get("members")
            if not isinstance(raw_members, list) or not all(
                isinstance(item, str) for item in raw_members
            ):
                return None
            members = tuple(raw_members)
            skeleton.append("__WORKSHOP_MEMBERS__")
            index += 1
            continue

        if section == "dependency-groups" and line.lstrip().startswith("dev = ["):
            if saw_dev:
                return None
            saw_dev = True
            if line.strip() == "dev = []":
                dev_blocks = [((), ())]
                skeleton.append("__WORKSHOP_DEV_GROUP__")
                index += 1
                continue
            if line.strip() != "dev = [":
                return None
            index += 1
            cur_comments: list[str] = []
            cur_items: list[str] = []
            found_close = False
            while index < total:
                cur = lines[index]
                stripped = cur.strip()
                if stripped == "]":
                    dev_blocks.append((tuple(cur_comments), tuple(cur_items)))
                    found_close = True
                    index += 1
                    break
                if stripped.startswith("#"):
                    if cur_items:
                        dev_blocks.append((tuple(cur_comments), tuple(cur_items)))
                        cur_comments = [cur]
                        cur_items = []
                    else:
                        cur_comments.append(cur)
                    index += 1
                    continue
                item_match = _QUOTED_ITEM_RE.match(cur)
                if item_match is None:
                    return None
                cur_items.append(item_match.group(2))
                index += 1
            if not found_close:
                return None
            skeleton.append("__WORKSHOP_DEV_GROUP__")
            continue

        skeleton.append(line)
        index += 1

    return _ParsedRootPyproject(
        skeleton=tuple(skeleton),
        regions=regions,
        members=members,
        members_multiline=members_multiline,
        sources=sources,
        dev_blocks=tuple(dev_blocks),
    )


def _merge_dev_subblock(
    base_items: tuple[str, ...],
    ours_items: tuple[str, ...],
    theirs_items: tuple[str, ...],
) -> tuple[str, ...] | None:
    """Merge one requirement sub-block of ``[dependency-groups].dev``."""
    if ours_items == theirs_items or theirs_items == base_items:
        return ours_items
    if ours_items == base_items:
        return theirs_items
    if not (
        list(base_items) == sorted(base_items)
        and list(ours_items) == sorted(ours_items)
        and list(theirs_items) == sorted(theirs_items)
    ):
        return None
    maps: list[dict[str, str]] = []
    for items in (base_items, ours_items, theirs_items):
        mapped: dict[str, str] = {}
        for item in items:
            name = _norm_requirement_name(item)
            if name is None or name in mapped:
                return None
            mapped[name] = item
        maps.append(mapped)
    merged_map = _three_way_merge_str_map(maps[0], maps[1], maps[2])
    return tuple(sorted(merged_map.values())) if merged_map is not None else None


def _three_way_merge_root_pyproject(
    base_raw: str, ours_raw: str, theirs_raw: str
) -> str | None:
    """Three-way merge deterministic generated tables in root ``pyproject.toml``."""
    base = _parse_root_pyproject(base_raw)
    ours = _parse_root_pyproject(ours_raw)
    theirs = _parse_root_pyproject(theirs_raw)
    if base is None or ours is None or theirs is None:
        return None

    if ours.skeleton == theirs.skeleton or theirs.skeleton == base.skeleton:
        merged_skeleton = ours.skeleton
    elif ours.skeleton == base.skeleton:
        merged_skeleton = theirs.skeleton
    else:
        return None

    merged_regions = _three_way_merge_str_map(
        base.regions, ours.regions, theirs.regions
    )
    if merged_regions is None:
        return None

    base_set, ours_set, theirs_set = (
        set(base.members),
        set(ours.members),
        set(theirs.members),
    )
    removed = (base_set - ours_set) | (base_set - theirs_set)
    added = (ours_set - base_set) | (theirs_set - base_set)
    merged_members = sorted((base_set - removed) | added)
    if ours.members_multiline or theirs.members_multiline:
        merged_members_lines = (
            ["members = [", *(f'    "{m}",' for m in merged_members), "]"]
            if merged_members
            else ["members = []"]
        )
    else:
        joined = ", ".join(f'"{m}"' for m in merged_members)
        merged_members_lines = [f"members = [{joined}]"]

    merged_sources = _three_way_merge_str_map(
        base.sources, ours.sources, theirs.sources
    )
    if merged_sources is None:
        return None
    merged_sources_lines = [merged_sources[key] for key in sorted(merged_sources)]

    merged_dev_lines: list[str] = []
    if "__WORKSHOP_DEV_GROUP__" in merged_skeleton:
        base_heads = tuple(c for c, _ in base.dev_blocks)
        ours_heads = tuple(c for c, _ in ours.dev_blocks)
        theirs_heads = tuple(c for c, _ in theirs.dev_blocks)
        if ours_heads != base_heads or theirs_heads != base_heads:
            if (
                ours.dev_blocks == theirs.dev_blocks
                or theirs.dev_blocks == base.dev_blocks
            ):
                chosen_blocks = ours.dev_blocks
            elif ours.dev_blocks == base.dev_blocks:
                chosen_blocks = theirs.dev_blocks
            else:
                return None
        else:
            built_blocks: list[tuple[tuple[str, ...], tuple[str, ...]]] = []
            for idx, heading in enumerate(base_heads):
                merged_items = _merge_dev_subblock(
                    base.dev_blocks[idx][1],
                    ours.dev_blocks[idx][1],
                    theirs.dev_blocks[idx][1],
                )
                if merged_items is None:
                    return None
                built_blocks.append((heading, merged_items))
            chosen_blocks = tuple(built_blocks)

        if (
            len(chosen_blocks) == 1
            and not chosen_blocks[0][0]
            and not chosen_blocks[0][1]
        ):
            merged_dev_lines = ["dev = []"]
        else:
            merged_dev_lines = ["dev = ["]
            for heading, items in chosen_blocks:
                merged_dev_lines.extend(heading)
                merged_dev_lines.extend(f'    "{item}",' for item in items)
            merged_dev_lines.append("]")

    out_lines: list[str] = []
    for line in merged_skeleton:
        if line == "__WORKSHOP_MEMBERS__":
            out_lines.extend(merged_members_lines)
        elif line == "__WORKSHOP_SOURCES__":
            out_lines.extend(merged_sources_lines)
        elif line == "__WORKSHOP_DEV_GROUP__":
            out_lines.extend(merged_dev_lines)
        elif line.startswith("__WORKSHOP_REGION__:"):
            body = merged_regions.get(line.removeprefix("__WORKSHOP_REGION__:"), "")
            if body:
                out_lines.extend(body.split("\n")[:-1])
        else:
            out_lines.append(line)

    assembled = "\n".join(out_lines) + "\n"
    try:
        parse_toml_text(assembled)
    except TOMLDecodeError:
        return None
    return assembled


def _hash_blob_bytes(root: Path, data: bytes) -> str:
    """Write *data* into *root*'s git object store via ``git hash-object -w``."""
    with tempfile.TemporaryDirectory() as scratch:
        blob_file = Path(scratch) / "blob"
        blob_file.write_bytes(data)
        return git.run(root, "hash-object", "-w", str(blob_file)).strip()


def _owned_digest(body: bytes) -> str:
    """SHA-256 hex digest of *body* excluding lines inside workshop regions."""
    text = body.replace(b"\r\n", b"\n").decode("utf-8", errors="replace")
    lines = text.split("\n")
    inside: set[int] = set()
    open_name = ""
    start = 0
    for number, line in enumerate(lines, start=1):
        opened = _REGION_OPEN_RE.match(line)
        closed = _REGION_CLOSE_RE.match(line)
        if opened is not None and not open_name:
            open_name = opened.group(1)
            start = number
            continue
        if closed is not None and open_name and closed.group(1) == open_name:
            inside.update(range(start + 1, number))
            open_name = ""
    if not inside:
        return hashlib.sha256(body.replace(b"\r\n", b"\n")).hexdigest()
    kept = [line for number, line in enumerate(lines, start=1) if number not in inside]
    return hashlib.sha256("\n".join(kept).encode("utf-8")).hexdigest()


def _heal_rendered_manifest_tree(
    root: Path,
    *,
    merge_base_sha: str,
    tip_sha: str,
    head_sha: str,
    conflict_tree: str,
    conflict_paths: Sequence[str],
) -> str | None:
    """Heal conflicts in generated manifest files purely in git objects.

    Operates strictly on blobs in ``.git/objects`` and a scratch
    ``GIT_INDEX_FILE`` without checking out PR files or running PR code.
    Handles key-disjoint ``.workshop-rendered`` receipt maps, sorted generated
    ``CODEOWNERS`` files, and deterministic generated sections of root
    ``pyproject.toml`` (``[tool.uv.workspace].members``, ``[tool.uv.sources]``,
    and ``[dependency-groups].dev``) while preserving user-owned workshop
    regions. Returns ``None`` if any conflicting path lies outside these
    files, if any conflicting hunk lies outside the deterministic sections, or
    if both sides edited the same key, member, or user region differently.
    """
    if not conflict_paths or not conflict_tree:
        return None
    if not all(_is_healable_generated_path(path) for path in conflict_paths):
        return None

    healed_blobs: dict[str, str] = {}
    healed_contents: dict[str, bytes] = {}

    non_receipt_paths = [
        path for path in conflict_paths if not _is_workshop_rendered_path(path)
    ]
    receipt_paths = [
        path for path in conflict_paths if _is_workshop_rendered_path(path)
    ]

    for path in non_receipt_paths:
        try:
            base_raw = git.file_at(root, merge_base_sha, path) if merge_base_sha else ""
            ours_raw = git.file_at(root, tip_sha, path)
            theirs_raw = git.file_at(root, head_sha, path)
        except git.GitError:
            return None
        merged_text: str | None
        if _is_codeowners_path(path):
            merged_text = _three_way_merge_codeowners(base_raw, ours_raw, theirs_raw)
        else:
            merged_text = _three_way_merge_root_pyproject(
                base_raw, ours_raw, theirs_raw
            )
        if merged_text is None:
            return None
        raw_bytes = merged_text.encode("utf-8")
        healed_contents[path] = raw_bytes
        healed_blobs[path] = _hash_blob_bytes(root, raw_bytes)

    # Recompute owned receipt digests for any healed non-receipt files so
    # `.workshop-rendered` stays consistent with the healed blobs.
    recomputed_digests: dict[str, str] = {
        path: _owned_digest(body) for path, body in healed_contents.items()
    }

    for path in receipt_paths:
        try:
            base_raw = git.file_at(root, merge_base_sha, path) if merge_base_sha else ""
            ours_raw = git.file_at(root, tip_sha, path)
            theirs_raw = git.file_at(root, head_sha, path)
            base_obj = json.loads(base_raw) if base_raw.strip() else {}
            ours_obj = json.loads(ours_raw) if ours_raw.strip() else {}
            theirs_obj = json.loads(theirs_raw) if theirs_raw.strip() else {}
        except (git.GitError, ValueError):
            return None
        if not (
            isinstance(base_obj, Mapping)
            and isinstance(ours_obj, Mapping)
            and isinstance(theirs_obj, Mapping)
        ):
            return None
        parent = PurePosixPath(path).parent.as_posix()
        prefix = "" if parent in ("", ".") else f"{parent}/"
        local_overrides = {
            full.removeprefix(prefix): digest
            for full, digest in recomputed_digests.items()
            if (not prefix and "/" not in full) or (prefix and full.startswith(prefix))
        }
        # If both sides changed a tracked file's digest while the file itself
        # merged cleanly in `conflict_tree`, recompute its digest from that tree.
        for rel_key in sorted(set(ours_obj) & set(theirs_obj)):
            if rel_key in local_overrides:
                continue
            o_val = ours_obj.get(rel_key)
            t_val = theirs_obj.get(rel_key)
            b_val = base_obj.get(rel_key)
            if o_val in (t_val, b_val) or t_val == b_val:
                continue
            if not isinstance(o_val, str) or not isinstance(t_val, str):
                continue
            full_target = f"{prefix}{rel_key}"
            clean_blob = git.call(
                root, "cat-file", "-p", f"{conflict_tree}:{full_target}"
            )
            if clean_blob.code == 0:
                local_overrides[rel_key] = _owned_digest(
                    clean_blob.stdout.encode("utf-8")
                )
        merged = _three_way_merge_json_map(
            base_obj, ours_obj, theirs_obj, overrides=local_overrides
        )
        if merged is None:
            return None
        content = (json.dumps(merged, indent=2, sort_keys=True) + "\n").encode("utf-8")
        healed_blobs[path] = _hash_blob_bytes(root, content)

    # If root pyproject.toml or CODEOWNERS was healed while root
    # `.workshop-rendered` merged cleanly without conflicting, refresh any
    # tracked receipt entry inside root `.workshop-rendered` so the batch tree
    # stays drift-free.
    if recomputed_digests and ".workshop-rendered" not in receipt_paths:
        res = git.call(root, "cat-file", "-p", f"{conflict_tree}:.workshop-rendered")
        if res.code == 0 and res.stdout.strip():
            try:
                manifest_obj = json.loads(res.stdout)
            except ValueError:
                manifest_obj = None
            if isinstance(manifest_obj, dict):
                updated = False
                for rel_path, digest in recomputed_digests.items():
                    if rel_path in manifest_obj and manifest_obj[rel_path] != digest:
                        manifest_obj[rel_path] = digest
                        updated = True
                if updated:
                    content = (
                        json.dumps(manifest_obj, indent=2, sort_keys=True) + "\n"
                    ).encode("utf-8")
                    healed_blobs[".workshop-rendered"] = _hash_blob_bytes(root, content)

    with tempfile.TemporaryDirectory() as scratch:
        index_path = Path(scratch) / "index"
        env = {**os.environ, "GIT_INDEX_FILE": str(index_path)}
        git.run(root, "read-tree", conflict_tree, env=env)
        for path, blob_sha in healed_blobs.items():
            git.run(
                root,
                "update-index",
                "--add",
                "--cacheinfo",
                f"100644,{blob_sha},{path}",
                env=env,
            )
        return git.run(root, "write-tree", env=env).strip()


#: The commits `GitBatchBuilder` has seen in each clone.
_PRESENT: set[tuple[Path, str]] = set()


class GitBatchBuilder:
    """Pure-git `BatchBuilder` operating strictly in ``.git/objects``.

    Never touches the working tree, the real index, ``HEAD``, or git hooks.
    Conflicts strictly confined to deterministic generated manifests
    (``.workshop-rendered``, sorted ``CODEOWNERS``, and generated sections of
    root ``pyproject.toml``) are healed purely from their blobs in
    ``.git/objects`` without checking out or executing PR code, on both
    consumer and self-hosting repositories.
    """

    def __init__(
        self,
        root: Path,
        *,
        remote: str = "origin",
        editable_workshop: bool | None = None,
        author: tuple[str, str] = _SYNTHETIC_IDENTITY,
        committer: tuple[str, str] = _SYNTHETIC_IDENTITY,
    ) -> None:
        del editable_workshop
        self._root = root
        self._remote = remote
        self._author = author
        self._committer = committer

    def _has_object(self, sha: str) -> bool:
        """Whether *sha* is already present in this clone's object database.

        A commit that is there stays there, so git is asked once for it; a
        fetch can bring one that is not, so its absence is never kept.
        """
        if not sha:
            return False
        if (self._root, sha) in _PRESENT:
            return True
        res = git.call(self._root, "cat-file", "-e", f"{sha}^{{commit}}")
        if res.code == 0:
            _PRESENT.add((self._root, sha))
        return res.code == 0

    def _ensure_commit(self, sha: str, ref: str = "") -> bool:
        """Fetch *ref* (or *sha*) if *sha* is missing locally; True when present."""
        if self._has_object(sha):
            return True
        if ref:
            res = git.call(self._root, "fetch", "--no-tags", self._remote, ref)
            if res.code == 0 and self._has_object(sha):
                return True
        if sha:
            res_sha = git.call(self._root, "fetch", "--no-tags", self._remote, sha)
            if res_sha.code == 0 and self._has_object(sha):
                return True
        return self._has_object(sha)

    def _require_commit(self, sha: str, ref: str = "") -> None:
        """Ensure *sha* is fetched cleanly or raise `git.GitError` before merge-tree."""
        if self._has_object(sha):
            return
        last_error = ""
        if ref:
            res = git.call(self._root, "fetch", "--no-tags", self._remote, ref)
            if res.code == 0 and self._has_object(sha):
                return
            if res.code != 0:
                detail = (res.stderr or res.stdout).strip()
                last_error = detail or f"git fetch {ref} exited {res.code}"
        if sha:
            res_sha = git.call(self._root, "fetch", "--no-tags", self._remote, sha)
            if res_sha.code == 0 and self._has_object(sha):
                return
            if res_sha.code != 0:
                detail = (res_sha.stderr or res_sha.stdout).strip()
                last_error = detail or f"git fetch {sha} exited {res_sha.code}"
        target = ref or sha or "<empty>"
        raise git.GitError(
            last_error or f"commit {sha[:12] or target} missing after fetch"
        )

    def changed_paths(
        self, base_sha: str, pr: PullRequest, *, head_ref: str = ""
    ) -> frozenset[str] | None:
        """Return paths changed by *pr* from *base_sha*, or ``None`` if unavailable."""
        if not base_sha or not pr.head_sha:
            return None
        base_ref = f"refs/heads/{pr.base_branch}" if pr.base_branch else ""
        resolved_head_ref = head_ref or (
            f"refs/heads/{pr.head_branch}" if pr.head_branch and not pr.is_fork else ""
        )
        if not self._ensure_commit(base_sha, base_ref):
            return None
        if not self._ensure_commit(pr.head_sha, resolved_head_ref):
            return None
        try:
            return frozenset(
                git.paths_between(self._root, base_sha, pr.head_sha, since_fork=True)
            )
        except git.GitError:
            return None

    def is_up_to_date(self, base_sha: str, pr: PullRequest) -> bool:
        """True when *base_sha* is an ancestor of *pr.head_sha*."""
        if not base_sha or not pr.head_sha:
            return False
        if not self._ensure_commit(
            base_sha, f"refs/heads/{pr.base_branch}" if pr.base_branch else ""
        ):
            return False
        head_ref = (
            f"refs/heads/{pr.head_branch}" if pr.head_branch and not pr.is_fork else ""
        )
        if not self._ensure_commit(pr.head_sha, head_ref):
            return False
        res = git.call(self._root, "merge-base", "--is-ancestor", base_sha, pr.head_sha)
        return res.code == 0

    def _merge_step(
        self,
        *,
        tip: str,
        head_sha: str,
        merge_base_sha: str,
    ) -> tuple[str | None, str, tuple[str, ...]]:
        """Attempt one ``git merge-tree`` step, healing ``.workshop-rendered``."""
        args = ["merge-tree", "--write-tree"]
        if merge_base_sha:
            args.append(f"--merge-base={merge_base_sha}")
        args.extend((tip, head_sha))
        res = git.call(self._root, *args)
        if res.code == 0:
            tree = res.stdout.splitlines()[0].strip()
            if merge_base_sha and merge_base_sha not in (tip, head_sha):
                ours_changed = _changed_paths(self._root, merge_base_sha, tip)
                theirs_changed = _changed_paths(self._root, merge_base_sha, head_sha)
                drift_paths = _dual_edited_generated_workflows(
                    self._root,
                    ours_changed=ours_changed,
                    theirs_changed=theirs_changed,
                    tree=tree,
                )
                if drift_paths:
                    reason = (
                        f"generated workflow drift in {', '.join(drift_paths)}"
                        " (both sides modified a generated file)"
                    )
                    return None, reason, drift_paths
                tree = _refresh_clean_receipts_in_tree(
                    self._root,
                    tree=tree,
                    shared_paths=ours_changed & theirs_changed,
                )
            return tree, "", ()
        combined = f"{res.stdout}\n{res.stderr}".strip()
        lines = [line.strip() for line in res.stdout.splitlines() if line.strip()]
        conflict_tree = (
            lines[0]
            if lines
            and len(lines[0]) == 40
            and all(ch in "0123456789abcdef" for ch in lines[0])
            else ""
        )
        conflict_paths = _extract_conflict_paths(combined)
        if conflict_tree and conflict_paths:
            healed = _heal_rendered_manifest_tree(
                self._root,
                merge_base_sha=merge_base_sha,
                tip_sha=tip,
                head_sha=head_sha,
                conflict_tree=conflict_tree,
                conflict_paths=conflict_paths,
            )
            if healed is not None:
                return healed, "", ()
        reason = (
            f"conflict in {', '.join(conflict_paths)}"
            if conflict_paths
            else (combined.splitlines()[-1] if combined else "merge conflict")
        )
        return None, reason, conflict_paths

    def synthesize(
        self,
        base_sha: str,
        members: Sequence[BatchMember],
        *,
        base_branch: str = "main",
        head_ref: Callable[[int], str] | None = None,
        main_sha: str = "",
        main_branch: str = "main",
        upstream_members: Sequence[int] = (),
    ) -> SynthesizedBatch | ConflictResult:
        """Synthesize *members* onto *base_sha* purely in ``.git/objects``."""
        del upstream_members
        self._require_commit(base_sha, f"refs/heads/{base_branch}")
        true_main = main_sha or base_sha
        if main_sha and main_sha != base_sha:
            self._require_commit(main_sha, f"refs/heads/{main_branch}")
        tip = base_sha
        built_members: list[BatchMember] = []
        for member in members:
            ref = head_ref(member.number) if head_ref is not None else ""
            self._require_commit(member.head_sha, ref)
            mb_res = git.call(self._root, "merge-base", true_main, member.head_sha)
            mb = mb_res.stdout.strip() if mb_res.code == 0 else ""
            tree, reason, conflict_paths = self._merge_step(
                tip=tip,
                head_sha=member.head_sha,
                merge_base_sha=mb,
            )
            if tree is None:
                if tip == true_main:
                    return ConflictResult(
                        kind="base-conflict",
                        pr_number=member.number,
                        reason=reason,
                        conflicting_paths=conflict_paths,
                    )
                base_tree, base_reason, base_paths = self._merge_step(
                    tip=true_main,
                    head_sha=member.head_sha,
                    merge_base_sha=mb,
                )
                if base_tree is None:
                    return ConflictResult(
                        kind="base-conflict",
                        pr_number=member.number,
                        reason=base_reason,
                        conflicting_paths=base_paths,
                    )
                return ConflictResult(
                    kind="cross-pr-conflict",
                    pr_number=member.number,
                    reason=reason,
                    conflicting_paths=conflict_paths,
                )
            tip = git.commit_tree(
                self._root,
                tree,
                parents=(tip,),
                message=member.title or f"PR #{member.number}",
                author=self._author,
                committer=self._committer,
            )
            built_members.append(replace(member, expected_tree=tree))
        batch_id = compute_batch_id(base_sha, built_members)
        branch = batch_branch_name(batch_id)
        return SynthesizedBatch(
            batch_id=batch_id,
            branch=branch,
            base_sha=base_sha,
            tip_sha=tip,
            members=tuple(built_members),
        )

    def push_branch(self, branch: str, tip_sha: str) -> None:
        """Force-push *tip_sha* to ``refs/heads/<branch>`` on ``self._remote``."""
        git.run(
            self._root,
            "push",
            "--force",
            self._remote,
            f"{tip_sha}:refs/heads/{branch}",
        )

    def delete_branch(self, branch: str) -> None:
        """Delete ``refs/heads/<branch>`` on ``self._remote`` (best-effort)."""
        git.call(self._root, "push", self._remote, f":refs/heads/{branch}")


class FakeBatchBuilder:
    """In-memory `BatchBuilder` for deterministic millisecond unit tests."""

    def __init__(
        self,
        *,
        base_conflicts: Sequence[int] = (),
        cross_conflicts: Sequence[tuple[int, int]] = (),
        behind_prs: Sequence[int] = (),
        pr_paths: Mapping[int, Sequence[str]] | None = None,
        on_push: Callable[[str, str, tuple[BatchMember, ...]], str] | None = None,
        tree_for: Callable[[str, tuple[BatchMember, ...]], str] | None = None,
    ) -> None:
        self.base_conflicts: set[int] = set(base_conflicts)
        self.cross_conflicts: set[tuple[int, int]] = {
            (min(a, b), max(a, b)) for a, b in cross_conflicts
        }
        self.behind_prs: set[int] = set(behind_prs)
        self.pr_paths: dict[int, tuple[str, ...]] = {
            num: tuple(paths) for num, paths in (pr_paths or {}).items()
        }
        self._on_push = on_push
        self._tree_for = tree_for
        self.pushed_branches: list[tuple[str, str]] = []
        self.deleted_branches: list[str] = []
        self.synthesize_calls: list[tuple[str, tuple[int, ...]]] = []
        self._pending_members: dict[str, tuple[BatchMember, ...]] = {}

    def changed_paths(
        self, base_sha: str, pr: PullRequest, *, head_ref: str = ""
    ) -> frozenset[str] | None:
        """Return configured changed paths for *pr*, or ``None`` if unspecified."""
        del base_sha, head_ref
        configured = self.pr_paths.get(pr.number)
        return frozenset(configured) if configured is not None else None

    def is_up_to_date(self, base_sha: str, pr: PullRequest) -> bool:
        """True unless *pr.number* is marked behind."""
        del base_sha
        return pr.number not in self.behind_prs

    def synthesize(
        self,
        base_sha: str,
        members: Sequence[BatchMember],
        *,
        base_branch: str = "main",
        head_ref: Callable[[int], str] | None = None,
        main_sha: str = "",
        main_branch: str = "main",
        upstream_members: Sequence[int] = (),
    ) -> SynthesizedBatch | ConflictResult:
        """Deterministically synthesize a batch or return a configured conflict."""
        del base_branch, head_ref, main_sha, main_branch
        self.synthesize_calls.append((base_sha, tuple(m.number for m in members)))
        built: list[BatchMember] = []
        seen_numbers: list[int] = []
        for member in members:
            if member.number in self.base_conflicts:
                return ConflictResult(
                    kind="base-conflict",
                    pr_number=member.number,
                    reason=f"merge conflict with base in PR #{member.number}",
                )
            for earlier in (*upstream_members, *seen_numbers):
                pair = (min(earlier, member.number), max(earlier, member.number))
                if pair in self.cross_conflicts:
                    return ConflictResult(
                        kind="cross-pr-conflict",
                        pr_number=member.number,
                        reason=(
                            f"cross-PR conflict between #{earlier} and #{member.number}"
                        ),
                    )
            if self._tree_for is not None:
                expected_tree = self._tree_for(base_sha, (*built, member))
            else:
                joined = ",".join(str(n) for n in (*seen_numbers, member.number))
                tree_seed = f"{base_sha}:{joined}:{member.head_sha}"
                expected_tree = hashlib.sha256(tree_seed.encode("utf-8")).hexdigest()[
                    :40
                ]
            built.append(replace(member, expected_tree=expected_tree))
            seen_numbers.append(member.number)
        batch_id = compute_batch_id(base_sha, built)
        branch = batch_branch_name(batch_id)
        tip_seed = f"tip:{batch_id}:{base_sha}"
        tip_sha = hashlib.sha256(tip_seed.encode("utf-8")).hexdigest()[:40]
        if self._on_push is not None:
            pushed_sha = self._on_push(branch, tip_sha, tuple(built))
            if pushed_sha:
                tip_sha = pushed_sha
        self._pending_members[branch] = tuple(built)
        return SynthesizedBatch(
            batch_id=batch_id,
            branch=branch,
            base_sha=base_sha,
            tip_sha=tip_sha,
            members=tuple(built),
        )

    def push_branch(self, branch: str, tip_sha: str) -> None:
        """Record pushed branch."""
        self.pushed_branches.append((branch, tip_sha))

    def delete_branch(self, branch: str) -> None:
        """Record deleted branch."""
        self.deleted_branches.append(branch)
