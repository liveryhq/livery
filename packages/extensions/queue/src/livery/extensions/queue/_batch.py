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

import hashlib
import json
import os
import re
import tempfile
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal, Protocol

from livery import git
from livery.forge import PullRequest
from livery.workshop import (
    QUEUE_BRANCH_PREFIX,
    BatchProvenance,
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
        return {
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
        )


@dataclass(frozen=True)
class BatchQueueState:
    """Multi-slot queue state persisted in ``refs/workshop/queue/state``.

    Stored as a ``slots`` list from Phase 3 (``max_slots = 1`` in ``"batched"``
    mode) so Phase 5 speculative trains require zero state schema migration.
    """

    slots: tuple[BatchState, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        """Serialize to JSON mapping."""
        return {"slots": [slot.to_dict() for slot in self.slots]}

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> BatchQueueState:
        """Deserialize from JSON mapping, skipping malformed entries."""
        raw_slots = data.get("slots")
        if not isinstance(raw_slots, list):
            return cls()
        parsed: list[BatchState] = []
        for item in raw_slots:
            if isinstance(item, Mapping):
                slot = BatchState.from_dict(item)
                if slot is not None:
                    parsed.append(slot)
        return cls(slots=tuple(parsed))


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


def _is_workshop_rendered_path(path: str) -> bool:
    """Whether *path* is a ``.workshop-rendered`` receipt file."""
    return path == ".workshop-rendered" or path.endswith("/.workshop-rendered")


def _three_way_merge_json_map(
    base: Mapping[str, Any],
    ours: Mapping[str, Any],
    theirs: Mapping[str, Any],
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


def _heal_rendered_manifest_tree(
    root: Path,
    *,
    merge_base_sha: str,
    tip_sha: str,
    head_sha: str,
    conflict_tree: str,
    conflict_paths: Sequence[str],
) -> str | None:
    """Heal conflicts confined strictly to ``.workshop-rendered`` purely in git objects.

    Never checks out PR files or runs PR code: reads only the 3 JSON blobs
    from ``.git/objects``, performs a strict key-level 3-way JSON merge,
    writes healed blobs with ``git hash-object -w``, and produces a clean
    tree via a scratch ``GIT_INDEX_FILE``. Returns ``None`` if any path is
    not ``.workshop-rendered`` or if both sides edited the same key to
    different values.
    """
    if not conflict_paths or not conflict_tree:
        return None
    if not all(_is_workshop_rendered_path(path) for path in conflict_paths):
        return None
    healed_blobs: dict[str, str] = {}
    for path in conflict_paths:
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
        merged = _three_way_merge_json_map(base_obj, ours_obj, theirs_obj)
        if merged is None:
            return None
        content = json.dumps(merged, indent=2, sort_keys=True) + "\n"
        with tempfile.TemporaryDirectory() as scratch:
            blob_file = Path(scratch) / "manifest.json"
            blob_file.write_text(content, encoding="utf-8", newline="\n")
            healed_blobs[path] = git.run(
                root, "hash-object", "-w", str(blob_file)
            ).strip()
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


def _is_editable_workshop(root: Path) -> bool:
    """Whether *root* develops ``livery.workshop`` editably inside the repository."""
    return (
        root / "packages" / "workshop" / "src" / "livery" / "workshop" / "__init__.py"
    ).is_file()


class GitBatchBuilder:
    """Pure-git `BatchBuilder` operating strictly in ``.git/objects``.

    Never touches the working tree, the real index, ``HEAD``, or git hooks.
    On consumer repositories (pinned ``livery-workshop`` wheel, not editable),
    conflicts strictly confined to ``.workshop-rendered`` receipt files are
    healed purely from their JSON blobs in ``.git/objects``.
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
        self._root = root
        self._remote = remote
        self._editable_workshop = (
            _is_editable_workshop(root)
            if editable_workshop is None
            else editable_workshop
        )
        self._author = author
        self._committer = committer

    def _has_object(self, sha: str) -> bool:
        """Whether *sha* is already present in this clone's object database."""
        if not sha:
            return False
        res = git.call(self._root, "cat-file", "-e", f"{sha}^{{commit}}")
        return res.code == 0

    def _ensure_commit(self, sha: str, ref: str = "") -> None:
        """Fetch *ref* (or *sha*) from ``self._remote`` if *sha* is missing locally."""
        if self._has_object(sha):
            return
        if ref:
            res = git.call(self._root, "fetch", "--no-tags", self._remote, ref)
            if res.code == 0 and self._has_object(sha):
                return
        if sha:
            git.call(self._root, "fetch", "--no-tags", self._remote, sha)

    def is_up_to_date(self, base_sha: str, pr: PullRequest) -> bool:
        """True when *base_sha* is an ancestor of *pr.head_sha*."""
        if not base_sha or not pr.head_sha:
            return False
        self._ensure_commit(
            base_sha, f"refs/heads/{pr.base_branch}" if pr.base_branch else ""
        )
        head_ref = (
            f"refs/heads/{pr.head_branch}" if pr.head_branch and not pr.is_fork else ""
        )
        self._ensure_commit(pr.head_sha, head_ref)
        if not self._has_object(base_sha) or not self._has_object(pr.head_sha):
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
        if not self._editable_workshop and conflict_tree and conflict_paths:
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
        self._ensure_commit(base_sha, f"refs/heads/{base_branch}")
        true_main = main_sha or base_sha
        if main_sha and main_sha != base_sha:
            self._ensure_commit(main_sha, f"refs/heads/{main_branch}")
        tip = base_sha
        built_members: list[BatchMember] = []
        for member in members:
            ref = head_ref(member.number) if head_ref is not None else ""
            self._ensure_commit(member.head_sha, ref)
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
        on_push: Callable[[str, str, tuple[BatchMember, ...]], str] | None = None,
    ) -> None:
        self.base_conflicts: set[int] = set(base_conflicts)
        self.cross_conflicts: set[tuple[int, int]] = {
            (min(a, b), max(a, b)) for a, b in cross_conflicts
        }
        self.behind_prs: set[int] = set(behind_prs)
        self._on_push = on_push
        self.pushed_branches: list[tuple[str, str]] = []
        self.deleted_branches: list[str] = []
        self.synthesize_calls: list[tuple[str, tuple[int, ...]]] = []
        self._pending_members: dict[str, tuple[BatchMember, ...]] = {}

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
            joined = ",".join(str(n) for n in (*seen_numbers, member.number))
            tree_seed = f"{base_sha}:{joined}:{member.head_sha}"
            expected_tree = hashlib.sha256(tree_seed.encode("utf-8")).hexdigest()[:40]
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
