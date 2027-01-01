"""Tests for the merge queue extension: state machine, verbs, and conformance."""

from __future__ import annotations

import contextlib
from collections.abc import Iterator
from importlib.metadata import version
from pathlib import Path
from typing import Literal

import pytest

from livery.extensions import queue as queue_pkg
from livery.extensions.queue import (
    DEFAULT_LABEL,
    DEFAULT_MODE,
    DEFAULT_POLL_SECONDS,
    DEFAULT_REQUIRED_CONTEXT,
    QueueConfig,
    QueueStatusEntry,
    QueueTickResult,
    queue_status,
    queue_tick,
    read_queue_config,
)
from livery.extensions.queue import _tasks as queue_tasks
from livery.footman import Failed
from livery.forge import (
    CombinedStatus,
    ForgeError,
    Label,
    Protection,
    PullRequest,
    PullRequests,
    RepoConfig,
    Repository,
)
from livery.forge.testing import FakeForge
from livery.workshop import _extensions as extensions
from livery.workshop import _steps as registry
from livery.workshop import _triggers as points
from livery.workshop.testing import CLAUSES, Clause, Subject

#: The package whose extension.toml the conformance clauses judge.
PACKAGE = "livery.extensions.queue"

#: Minimal workspace contract for extension mounting tests.
CONTRACT = (
    "[workspace]\n"
    'name = "acme"\n'
    'namespace = "acme"\n'
    'authors = [{ name = "Acme", email = "dev@acme.test" }]\n'
    'copyright-year = "2026"\n'
)


def _workspace(root: Path, ext_list: str, extra: str = "") -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / "workshop.toml").write_text(
        CONTRACT + f"extensions = {ext_list}\n" + extra,
        encoding="utf-8",
    )
    return root


def _here(monkeypatch: pytest.MonkeyPatch, root: Path) -> None:
    monkeypatch.setattr(
        "livery.workshop._extensions.workspace_root", lambda start=None: root
    )


@contextlib.contextmanager
def _mounted(root: Path) -> Iterator[tuple[str, ...]]:
    from livery.footman import _registry as footman_registry

    held = (registry.snapshot(), points.snapshot(), extensions.snapshot())
    try:
        with footman_registry.capture():
            names = extensions.mount_extensions(root)
        yield names
    finally:
        registry.restore(held[0])
        points.restore(held[1])
        extensions.restore(held[2])


def _setup_repo(*, label: str = DEFAULT_LABEL) -> tuple[FakeForge, Repository]:
    fake = FakeForge()
    repo = fake.create_repo("acme", "demo")
    repo.configure(
        RepoConfig(
            labels=(
                Label(name=label, color="0e8a16", description="queued for merge"),
                Label(name="other", color="ededed", description="unrelated"),
            )
        )
    )
    return fake, repo


def _open_pr(
    fake: FakeForge,
    repo: Repository,
    branch: str,
    *,
    title: str = "",
    body: str = "",
    base: str = "main",
    outcome: Literal["success", "failure", "hang"] = "success",
    settle: bool = True,
    queued: bool = True,
    label: str = DEFAULT_LABEL,
) -> PullRequest:
    sha = fake.push("acme", "demo", branch, outcome=outcome)
    if settle:
        fake.settle("acme", "demo", sha)
    pr = repo.pr.open(branch, base, title or f"feat: {branch}", body)
    if queued:
        repo.pr.add_labels(pr.number, (label,))
    refreshed = repo.pr.get(pr.number)
    assert refreshed is not None
    return refreshed


# --- Public surface -------------------------------------------------------


def test_public_surface_lazy_exports() -> None:
    assert queue_pkg.__version__ == version("livery-extensions-queue")
    assert queue_pkg.DEFAULT_LABEL == "ci:queued"
    assert queue_pkg.queue_tick is queue_tick
    with pytest.raises(AttributeError, match="no attribute 'missing_symbol'"):
        _ = queue_pkg.__getattr__("missing_symbol")


# --- State machine: empty, FIFO, transitions ------------------------------


def test_empty_queue_and_filtering_unlabelled_or_other_base() -> None:
    fake, repo = _setup_repo()
    assert queue_tick(repo) == QueueTickResult(actions=(), remaining=())
    assert queue_status(repo) == ()

    # Open PR without queue label and PR targeting a non-main base branch.
    _open_pr(fake, repo, "feat/unlabelled", queued=False)
    fake.push("acme", "demo", "release/v1")
    _open_pr(fake, repo, "feat/for-v1", base="release/v1", queued=True)

    assert queue_tick(repo) == QueueTickResult(actions=(), remaining=())
    assert queue_status(repo) == ()


def test_fifo_ordering_merges_oldest_first_then_updates_next() -> None:
    fake, repo = _setup_repo()
    pr1 = _open_pr(fake, repo, "feat/first", title="feat: first", body="body 1")
    pr2 = _open_pr(fake, repo, "feat/second", title="feat: second", body="body 2")
    pr3 = _open_pr(fake, repo, "feat/third", title="feat: third", body="body 3")

    # repo.pr.list() returns newest first (#3, #2, #1); queue_tick must process FIFO.
    assert [p.number for p in repo.pr.list()] == [pr3.number, pr2.number, pr1.number]

    # Tick 1: #1 merges -> main advances -> #2 is now behind -> #2 updates & stops.
    res1 = queue_tick(repo)
    assert [(a.pr_number, a.action) for a in res1.actions] == [
        (pr1.number, "merged"),
        (pr2.number, "updated"),
    ]
    assert res1.remaining == (pr2.number, pr3.number)
    got1 = repo.pr.get(pr1.number)
    got2 = repo.pr.get(pr2.number)
    got3 = repo.pr.get(pr3.number)
    assert got1 is not None and got1.merged
    assert got2 is not None and not got2.merged and got2.head_sha != pr2.head_sha
    assert got3 is not None and got3.head_sha == pr3.head_sha

    # Tick 2: #2 CI is still pending -> waits; idempotent on re-tick.
    res2 = queue_tick(repo)
    assert [(a.pr_number, a.action) for a in res2.actions] == [(pr2.number, "waiting")]
    assert res2.remaining == (pr2.number, pr3.number)
    res2_again = queue_tick(repo)
    assert res2_again == res2

    # Settle #2 green -> Tick 3 merges #2 and updates #3.
    fake.settle("acme", "demo", got2.head_sha)
    res3 = queue_tick(repo)
    assert [(a.pr_number, a.action) for a in res3.actions] == [
        (pr2.number, "merged"),
        (pr3.number, "updated"),
    ]
    assert res3.remaining == (pr3.number,)

    # Settle #3 green -> Tick 4 merges #3, queue drains cleanly.
    got3_updated = repo.pr.get(pr3.number)
    assert got3_updated is not None
    fake.settle("acme", "demo", got3_updated.head_sha)
    res4 = queue_tick(repo)
    assert [(a.pr_number, a.action) for a in res4.actions] == [(pr3.number, "merged")]
    assert res4.remaining == ()

    # Tick 5: empty queue, completely idempotent.
    assert queue_tick(repo) == QueueTickResult(actions=(), remaining=())


def test_behind_base_pr_is_never_merged_stale_when_merge_hold_reports_clean(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Behind PRs update first even when merge_hold reports clean/empty/mergeable."""
    fake, repo = _setup_repo()
    pr1 = _open_pr(fake, repo, "feat/first", title="feat: first")
    pr2 = _open_pr(fake, repo, "feat/second", title="feat: second")

    # Simulate GitHub with strict=false ("clean"), Gitea (""), and GitLab Free
    # ("mergeable"): merge_hold never says "behind", yet is_behind detects stale PRs.
    for forge_kind, clean_hold in (
        ("github", "clean"),
        ("gitea", ""),
        ("gitlab", "mergeable"),
    ):
        fake.set_merge_hold("acme", "demo", pr1.number, clean_hold)
        fake.set_merge_hold("acme", "demo", pr2.number, clean_hold)

        # Before main advances, both report ready.
        status_before = queue_status(repo, forge_kind=forge_kind)
        assert [row.state for row in status_before] == ["ready", "ready"]

    # Advance main directly: PR #1 still has merge_hold="clean" (strict=false),
    # so queue_status MUST report "behind" and queue_tick MUST update, NEVER merge!
    fake.push("acme", "demo", "main")
    fake.set_merge_hold("acme", "demo", pr1.number, "clean")
    fake.set_merge_hold("acme", "demo", pr2.number, "clean")

    status_stale = queue_status(repo, forge_kind="github")
    assert [(row.pr_number, row.state) for row in status_stale] == [
        (pr1.number, "behind"),
        (pr2.number, "behind"),
    ]

    res_stale = queue_tick(repo, forge_kind="github")
    assert [(a.pr_number, a.action) for a in res_stale.actions] == [
        (pr1.number, "updated")
    ]
    assert res_stale.remaining == (pr1.number, pr2.number)
    got1 = repo.pr.get(pr1.number)
    got2 = repo.pr.get(pr2.number)
    assert got1 is not None and not got1.merged and got1.head_sha != pr1.head_sha
    assert got2 is not None and not got2.merged and got2.head_sha == pr2.head_sha

    # Settle PR #1 on top of the updated main -> next tick merges #1, main advances
    # again, and PR #2 (whose merge_hold still says "") MUST update instead of
    # merging stale in the same tick!
    fake.settle("acme", "demo", got1.head_sha)
    monkeypatch.setattr(repo.pr, "merge_hold", lambda _n: "")
    res_serial = queue_tick(repo, forge_kind="gitea")
    assert [(a.pr_number, a.action) for a in res_serial.actions] == [
        (pr1.number, "merged"),
        (pr2.number, "updated"),
    ]
    assert res_serial.remaining == (pr2.number,)
    got2_updated = repo.pr.get(pr2.number)
    assert got2_updated is not None and not got2_updated.merged
    assert got2_updated.head_sha != pr2.head_sha

    # Only after CI settles green on PR #2's updated head does PR #2 merge.
    fake.settle("acme", "demo", got2_updated.head_sha)
    res_final = queue_tick(repo, forge_kind="gitea")
    assert [(a.pr_number, a.action) for a in res_final.actions] == [
        (pr2.number, "merged")
    ]
    assert res_final.remaining == ()


def test_wait_on_pending_and_computing_holds() -> None:
    fake, repo = _setup_repo()
    pr = _open_pr(fake, repo, "feat/pending", settle=False)

    res = queue_tick(repo)
    assert len(res.actions) == 1
    assert res.actions[0].pr_number == pr.number
    assert res.actions[0].action == "waiting"
    assert res.remaining == (pr.number,)

    # Forge computing mergeability ("checking" / "unknown") also waits cleanly.
    fake.set_merge_hold("acme", "demo", pr.number, "checking")
    res_computing = queue_tick(repo, forge_kind="gitlab")
    assert [(a.pr_number, a.action) for a in res_computing.actions] == [
        (pr.number, "waiting")
    ]
    assert "computing" in res_computing.actions[0].detail

    # GitHub "unknown" maps to computing as well.
    fake.set_merge_hold("acme", "demo", pr.number, "unknown")
    res_gh = queue_tick(repo, forge_kind="github")
    assert res_gh.actions[0].action == "waiting"


def test_evict_on_conflict_comments_removes_label_and_advances() -> None:
    fake, repo = _setup_repo()
    pr1 = _open_pr(fake, repo, "feat/conflict")
    pr2 = _open_pr(fake, repo, "feat/clean")
    fake.set_conflict("acme", "demo", pr1.number, True)

    res = queue_tick(repo)
    assert [(a.pr_number, a.action) for a in res.actions] == [
        (pr1.number, "evicted-conflict"),
        (pr2.number, "merged"),
    ]
    assert res.remaining == ()

    got1 = repo.pr.get(pr1.number)
    got2 = repo.pr.get(pr2.number)
    assert got1 is not None and DEFAULT_LABEL not in got1.labels
    assert got2 is not None and got2.merged
    comments = fake.comment_bodies("acme", "demo", pr1.number, kind="pr")
    assert len(comments) == 1
    assert "conflict" in comments[0].lower()
    assert DEFAULT_LABEL in comments[0]


def test_evict_when_update_branch_raises_conflict_and_advances(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake, repo = _setup_repo()
    pr1 = _open_pr(fake, repo, "feat/behind-conflict")
    pr2 = _open_pr(fake, repo, "feat/next")
    # Simulate a forge reporting "behind" first, then failing update_branch with 409.
    fake.set_merge_hold("acme", "demo", pr1.number, "behind")
    fake.set_conflict("acme", "demo", pr1.number, True)

    res = queue_tick(repo, forge_kind="github")
    assert [(a.pr_number, a.action) for a in res.actions] == [
        (pr1.number, "evicted-conflict"),
        (pr2.number, "merged"),
    ]
    comments = fake.comment_bodies("acme", "demo", pr1.number, kind="pr")
    assert len(comments) == 1 and "conflict" in comments[0].lower()

    # Non-conflict ForgeError from update_branch propagates instead of evicting.
    pr3 = _open_pr(fake, repo, "feat/server-err")
    fake.set_merge_hold("acme", "demo", pr3.number, "behind")

    def _boom(_number: int) -> None:
        raise ForgeError("HTTP 500 internal error", status=500)

    monkeypatch.setattr(repo.pr, "update_branch", _boom)
    with pytest.raises(ForgeError, match="HTTP 500"):
        queue_tick(repo)


def test_evict_on_red_ci_names_failing_job_and_advances() -> None:
    fake, repo = _setup_repo()
    pr1 = _open_pr(fake, repo, "feat/broken", outcome="failure")
    pr2 = _open_pr(fake, repo, "feat/good", outcome="success")

    res = queue_tick(repo)
    assert [(a.pr_number, a.action) for a in res.actions] == [
        (pr1.number, "evicted-red"),
        (pr2.number, "merged"),
    ]
    assert "ci.yml: gate (failure)" in res.actions[0].detail
    got1 = repo.pr.get(pr1.number)
    got2 = repo.pr.get(pr2.number)
    assert got1 is not None and DEFAULT_LABEL not in got1.labels
    assert got2 is not None and got2.merged
    comments = fake.comment_bodies("acme", "demo", pr1.number, kind="pr")
    assert len(comments) == 1
    assert "gate" in comments[0]
    assert DEFAULT_LABEL in comments[0]


def test_eviction_removes_label_and_advances_when_comment_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake, repo = _setup_repo()
    pr_red = _open_pr(fake, repo, "feat/red-no-comment", outcome="failure")
    pr_conflict = _open_pr(fake, repo, "feat/conflict-no-comment")
    pr_good = _open_pr(fake, repo, "feat/good-after-evictions")
    fake.set_conflict("acme", "demo", pr_conflict.number, True)

    def _forbid_comment(_number: int, _body: str) -> None:
        raise ForgeError("HTTP 403: Resource not accessible by PAT", status=403)

    monkeypatch.setattr(repo.pr, "comment", _forbid_comment)
    res = queue_tick(repo)
    assert [(a.pr_number, a.action) for a in res.actions] == [
        (pr_red.number, "evicted-red"),
        (pr_conflict.number, "evicted-conflict"),
        (pr_good.number, "merged"),
    ]
    assert "comment skipped" in res.actions[0].detail
    assert "comment skipped" in res.actions[1].detail
    got_red = repo.pr.get(pr_red.number)
    got_conflict = repo.pr.get(pr_conflict.number)
    got_good = repo.pr.get(pr_good.number)
    assert got_red is not None and DEFAULT_LABEL not in got_red.labels
    assert got_conflict is not None and DEFAULT_LABEL not in got_conflict.labels
    assert got_good is not None and got_good.merged


def test_red_ci_without_runs_and_superseded_rerun(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake, repo = _setup_repo()
    pr = _open_pr(fake, repo, "feat/status-only-red")

    # Failure status with no workflow runs falls back to naming required_context.
    with monkeypatch.context() as mp:
        mp.setattr(
            repo.checks,
            "status",
            lambda _sha: CombinedStatus(state="failure", contexts=1),
        )
        mp.setattr(repo.checks, "runs", lambda **kwargs: ())
        res = queue_tick(repo, required_context="gate")
        assert [(a.pr_number, a.action) for a in res.actions] == [
            (pr.number, "evicted-red")
        ]
        assert "gate" in res.actions[0].detail

    # Superseded red run: earlier run failed, newer run is pending -> waits.
    pr2 = _open_pr(fake, repo, "feat/flaky", outcome="failure")
    run_id = repo.checks.runs(head_sha=pr2.head_sha)[0].id
    repo.checks.rerun(run_id)
    fake.set_outcome("acme", "demo", pr2.head_sha, "success")
    # Force combined status to failure from older run while deciding run is pending.
    with monkeypatch.context() as mp:
        mp.setattr(
            repo.checks,
            "status",
            lambda _sha: CombinedStatus(state="failure", contexts=2),
        )
        res_pending = queue_tick(repo)
        assert res_pending.actions[0].action == "waiting"
        # Once the newer run settles green, deciding run is green -> merges!
        fake.settle("acme", "demo", pr2.head_sha)
        res_green = queue_tick(repo)
        assert res_green.actions[0].action == "merged"


def test_review_holds_and_unblock_on_approval() -> None:
    fake, repo = _setup_repo()
    fake.set_protection(
        "acme",
        "demo",
        "main",
        Protection(required_approvals=1, block_on_rejected=True),
    )
    pr = _open_pr(fake, repo, "feat/needs-review")

    # No approvals yet -> held, label stays, no spam comments on re-tick.
    res1 = queue_tick(repo)
    assert [(a.pr_number, a.action) for a in res1.actions] == [(pr.number, "held")]
    assert "awaiting 1 approval" in res1.actions[0].detail
    assert res1.remaining == (pr.number,)
    assert queue_tick(repo) == res1
    assert fake.comment_bodies("acme", "demo", pr.number, kind="pr") == ()

    # Reviewer requests changes -> held naming reviewer.
    fake.review("acme", "demo", pr.number, "alice", "changes_requested")
    res_changes = queue_tick(repo)
    assert res_changes.actions[0].action == "held"
    assert "alice" in res_changes.actions[0].detail

    # Comment-only review does not clear changes_requested.
    fake.review("acme", "demo", pr.number, "alice", "commented")
    assert queue_tick(repo).actions[0].action == "held"

    # Alice approves -> unblocked and merges!
    fake.review("acme", "demo", pr.number, "alice", "approved")
    res_merged = queue_tick(repo)
    assert [(a.pr_number, a.action) for a in res_merged.actions] == [
        (pr.number, "merged")
    ]


def test_published_hold_states_on_github_and_gitlab() -> None:
    fake, repo = _setup_repo()
    pr = _open_pr(fake, repo, "feat/held")

    # GitHub "blocked" with green CI -> held (protection/approvals blocker).
    fake.set_merge_hold("acme", "demo", pr.number, "blocked")
    res_gh = queue_tick(repo, forge_kind="github")
    assert res_gh.actions[0].action == "held"
    assert "blocked" in res_gh.actions[0].detail

    # GitLab "not_approved" -> held.
    fake.set_merge_hold("acme", "demo", pr.number, "not_approved")
    res_gl = queue_tick(repo, forge_kind="gitlab")
    assert res_gl.actions[0].action == "held"
    assert "approvals-missing" in res_gl.actions[0].detail

    # GitHub "draft" -> held.
    fake.set_merge_hold("acme", "demo", pr.number, "draft")
    assert queue_tick(repo, forge_kind="github").actions[0].action == "held"


def test_merge_now_refusal_fallback_handling(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake, repo = _setup_repo()
    pr = _open_pr(fake, repo, "feat/recompute")

    # Transient 405 mergeability recompute -> waiting, does not crash or evict.
    fake.faults.merge_405_window = 1
    res = queue_tick(repo)
    assert [(a.pr_number, a.action) for a in res.actions] == [(pr.number, "waiting")]
    # Next tick succeeds cleanly.
    res_ok = queue_tick(repo)
    assert [(a.pr_number, a.action) for a in res_ok.actions] == [(pr.number, "merged")]

    # Direct refusal classifications on merge_now: conflict, behind, approvals.
    _open_pr(fake, repo, "feat/r-conflict")
    monkeypatch.setattr(
        repo.pr,
        "merge_now",
        lambda n, **kw: (_ for _ in ()).throw(
            ForgeError("HTTP 409: merge conflict", status=409)
        ),
    )
    res_c = queue_tick(repo)
    assert res_c.actions[0].action == "evicted-conflict"

    pr_behind = _open_pr(fake, repo, "feat/r-behind")
    monkeypatch.setattr(
        repo.pr,
        "merge_now",
        lambda n, **kw: (_ for _ in ()).throw(
            ForgeError("HTTP 405: branch is out-of-date", status=405)
        ),
    )
    res_b = queue_tick(repo)
    assert [(a.pr_number, a.action) for a in res_b.actions] == [
        (pr_behind.number, "updated")
    ]

    monkeypatch.setattr(
        repo.pr,
        "merge_now",
        lambda n, **kw: (_ for _ in ()).throw(
            ForgeError("HTTP 405: not enough approvals", status=405)
        ),
    )
    res_h = queue_tick(repo)
    assert res_h.actions[0].action == "held"


def test_merge_now_pins_expected_head_and_waits_on_409_head_moved(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake, repo = _setup_repo()
    pr = _open_pr(fake, repo, "feat/raced")
    seen_expected: list[str] = []
    real_merge_now = repo.pr.merge_now

    def _race_then_merge(
        number: int,
        *,
        title: str,
        message: str = "",
        expected_head: str = "",
    ) -> None:
        seen_expected.append(expected_head)
        # Simulate a racing push landing right before merge_now executes.
        fake.push("acme", "demo", "feat/raced")
        real_merge_now(
            number, title=title, message=message, expected_head=expected_head
        )

    monkeypatch.setattr(repo.pr, "merge_now", _race_then_merge)
    res = queue_tick(repo)
    assert seen_expected == [pr.head_sha]
    assert len(res.actions) == 1
    assert res.actions[0].pr_number == pr.number
    assert res.actions[0].action == "waiting"
    assert "head moved" in res.actions[0].detail
    assert res.remaining == (pr.number,)
    refreshed = repo.pr.get(pr.number)
    assert refreshed is not None
    assert not refreshed.merged
    assert DEFAULT_LABEL in refreshed.labels
    assert fake.comment_bodies("acme", "demo", pr.number, kind="pr") == ()

    # Non-409 conflict prose still evicts cleanly.
    pr2 = _open_pr(fake, repo, "feat/conflict-prose")
    fake.settle("acme", "demo", refreshed.head_sha)
    repo.pr.remove_label(pr.number, DEFAULT_LABEL)
    monkeypatch.setattr(
        repo.pr,
        "merge_now",
        lambda n, **kw: (_ for _ in ()).throw(
            ForgeError("HTTP 422: merge conflict on target", status=422)
        ),
    )
    res2 = queue_tick(repo)
    assert [(a.pr_number, a.action) for a in res2.actions] == [
        (pr2.number, "evicted-conflict")
    ]


def test_cancelled_and_unfinished_runs_rerun_once_without_eviction_or_loop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from livery.forge import Job, Run

    fake, repo = _setup_repo()
    pr = _open_pr(fake, repo, "feat/cancelled", settle=False)
    run_id = repo.checks.runs(head_sha=pr.head_sha)[0].id
    repo.checks.cancel_run(run_id)
    assert repo.checks.status(pr.head_sha).state == "failure"

    # queue_status reports waiting before first rerun.
    status_before = queue_status(repo)
    assert [(s.pr_number, s.state) for s in status_before] == [(pr.number, "waiting")]
    assert "unfinished" in status_before[0].detail

    # Tick 1: first cancellation triggers one bounded rerun, keeps queue label.
    res1 = queue_tick(repo)
    assert [(a.pr_number, a.action) for a in res1.actions] == [(pr.number, "waiting")]
    assert "re-running unfinished check" in res1.actions[0].detail
    assert res1.remaining == (pr.number,)
    got = repo.pr.get(pr.number)
    assert got is not None and DEFAULT_LABEL in got.labels
    assert fake.comment_bodies("acme", "demo", pr.number, kind="pr") == ()
    runs_after = repo.checks.runs(head_sha=pr.head_sha)
    assert runs_after[0].status == "queued"
    assert runs_after[0].attempt == 2

    # Tick 2 while rerun is in progress waits without re-triggering rerun.
    res2 = queue_tick(repo)
    assert [(a.pr_number, a.action) for a in res2.actions] == [(pr.number, "waiting")]

    # Happy recovery: rerun settles green -> Tick 3 merges cleanly.
    fake.settle("acme", "demo", pr.head_sha)
    res3 = queue_tick(repo)
    assert [(a.pr_number, a.action) for a in res3.actions] == [(pr.number, "merged")]

    # Bounded retry: if the rerun ALSO gets cancelled, hold instead of looping forever.
    pr2 = _open_pr(fake, repo, "feat/cancelled-twice", settle=False)
    run2 = repo.checks.runs(head_sha=pr2.head_sha)[0].id
    repo.checks.cancel_run(run2)
    rerun_calls: list[int] = []
    real_rerun = repo.checks.rerun

    def _spy_rerun(rid: int, *, failed_only: bool = True) -> None:
        rerun_calls.append(rid)
        real_rerun(rid, failed_only=failed_only)

    monkeypatch.setattr(repo.checks, "rerun", _spy_rerun)
    first_tick = queue_tick(repo)
    assert first_tick.actions[0].action == "waiting"
    assert rerun_calls == [run2]

    # Cancel the rerun too (attempt == 2).
    repo.checks.cancel_run(run2)
    status_held = queue_status(repo)
    assert [(s.pr_number, s.state) for s in status_held] == [(pr2.number, "held")]
    second_tick = queue_tick(repo)
    assert [(a.pr_number, a.action) for a in second_tick.actions] == [
        (pr2.number, "held")
    ]
    assert "after rerun" in second_tick.actions[0].detail
    # Never called rerun a second time, and never evicted the PR.
    assert rerun_calls == [run2]
    got2 = repo.pr.get(pr2.number)
    assert got2 is not None and DEFAULT_LABEL in got2.labels

    # Rerun refusal (e.g. forge 409) degrades gracefully to waiting without evicting.
    pr3 = _open_pr(fake, repo, "feat/rerun-409", settle=False)
    repo.pr.remove_label(pr2.number, DEFAULT_LABEL)
    run3 = repo.checks.runs(head_sha=pr3.head_sha)[0].id
    repo.checks.cancel_run(run3)
    monkeypatch.setattr(
        repo.checks,
        "rerun",
        lambda _rid, **_kw: (_ for _ in ()).throw(ForgeError("busy", status=409)),
    )
    res_busy = queue_tick(repo)
    assert [(a.pr_number, a.action) for a in res_busy.actions] == [
        (pr3.number, "waiting")
    ]

    # Run-level unfinished conclusion with no failed jobs (e.g. timed_out) and
    # _handle_merge_refusal checks-red with unfinished verdict also never evict.
    fake_run = Run(
        id=999,
        workflow="ci.yml",
        head_sha=pr3.head_sha,
        event="pull_request",
        status="completed",
        conclusion="cancelled",
        attempt=1,
    )
    monkeypatch.setattr(repo.checks, "runs", lambda **_kw: (fake_run,))
    monkeypatch.setattr(
        repo.checks,
        "jobs",
        lambda _rid: (
            Job(id=1, name="gate", status="completed", conclusion="skipped"),
        ),
    )
    res_run_only = queue_tick(repo)
    assert res_run_only.actions[0].action == "waiting"
    assert "ci.yml (cancelled)" in res_run_only.actions[0].detail

    # Merge refusal reporting checks-red while verdict is unfinished -> waiting.
    from livery.extensions.queue._engine import _handle_merge_refusal

    got3 = repo.pr.get(pr3.number)
    assert got3 is not None
    refusal_entry = _handle_merge_refusal(
        repo,
        got3,
        ForgeError("HTTP 405: not all required status checks successful", status=405),
        label=DEFAULT_LABEL,
        required_context=DEFAULT_REQUIRED_CONTEXT,
        forge_kind="",
    )
    assert refusal_entry.action == "waiting"


def test_queue_status_reports_every_state_without_mutating() -> None:
    fake, repo = _setup_repo()
    pr_ready = _open_pr(fake, repo, "feat/ready", title="feat: ready")
    pr_pending = _open_pr(
        fake, repo, "feat/pending", title="feat: pending", settle=False
    )
    pr_red = _open_pr(fake, repo, "feat/red", title="feat: red", outcome="failure")
    pr_conflict = _open_pr(fake, repo, "feat/conflict", title="feat: conflict")
    pr_behind = _open_pr(fake, repo, "feat/behind", title="feat: behind")
    pr_held = _open_pr(fake, repo, "feat/held", title="feat: held")

    fake.set_conflict("acme", "demo", pr_conflict.number, True)
    fake.set_merge_hold("acme", "demo", pr_behind.number, "behind")
    fake.set_merge_hold("acme", "demo", pr_held.number, "not_approved")

    rows = queue_status(repo)
    assert [(r.position, r.pr_number, r.state) for r in rows] == [
        (1, pr_ready.number, "ready"),
        (2, pr_pending.number, "waiting"),
        (3, pr_red.number, "red"),
        (4, pr_conflict.number, "conflict"),
        (5, pr_behind.number, "behind"),
        (6, pr_held.number, "held"),
    ]
    assert isinstance(rows[0], QueueStatusEntry)
    # Read-only: every PR is still open and labelled.
    assert len(repo.pr.list(state="open")) == 6
    assert all(DEFAULT_LABEL in p.labels for p in repo.pr.list(state="open"))


# --- Contract config & extension mounting ---------------------------------


def test_read_queue_config_defaults_and_custom_values(tmp_path: Path) -> None:
    assert read_queue_config(tmp_path) == QueueConfig(
        label=DEFAULT_LABEL,
        mode=DEFAULT_MODE,
        poll_seconds=DEFAULT_POLL_SECONDS,
        required_context=DEFAULT_REQUIRED_CONTEXT,
        forge_kind="",
    )

    root = _workspace(
        tmp_path / "ws",
        '["queue"]',
        extra=(
            '\n[forge]\nkind = "github"\nowner = "acme"\n'
            '\n[ci]\nrequired-context = "check"\n'
            '\n[queue]\nlabel = "merge:ready"\nmode = "serial"\npoll-seconds = 30\n'
        ),
    )
    assert read_queue_config(root) == QueueConfig(
        label="merge:ready",
        mode="serial",
        poll_seconds=30,
        required_context="check",
        forge_kind="github",
    )


def test_contract_refuses_unknown_queue_mode(tmp_path: Path) -> None:
    from livery.workshop import read_contract

    root = _workspace(tmp_path / "ws", '["queue"]', extra='\n[queue]\nmode = "batch"\n')
    with pytest.raises(Failed, match="serial"):
        read_contract(root)


def test_unlisted_does_not_mount_and_listed_mounts_queue_plugin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    unlisted = _workspace(tmp_path / "unlisted", "[]")
    _here(monkeypatch, unlisted)
    with _mounted(unlisted) as names:
        assert "queue" not in names

    listed = _workspace(tmp_path / "listed", '["queue"]')
    _here(monkeypatch, listed)
    with _mounted(listed) as names:
        assert names == ("queue",)


@pytest.mark.parametrize("clause", CLAUSES, ids=lambda clause: clause.name)
def test_queue_conforms(
    clause: Clause, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _workspace(tmp_path / "ws", '["queue"]')
    _here(monkeypatch, root)
    with _mounted(root):
        subject = Subject(PACKAGE)
        assert clause.judge(subject) == []


# --- CLI verb flows -------------------------------------------------------


def test_cli_verbs_add_drop_status_tick_watch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    root = _workspace(
        tmp_path / "ws",
        '["queue"]',
        extra='\n[queue]\nlabel = "ci:queued"\nmode = "serial"\npoll-seconds = 5\n',
    )
    fake, repo = _setup_repo()
    pr1 = _open_pr(fake, repo, "feat/one", title="feat: one", queued=False)
    pr2 = _open_pr(fake, repo, "feat/two", title="feat: two", queued=False)

    monkeypatch.setattr(queue_tasks, "workspace_root", lambda: root)
    monkeypatch.setattr(queue_tasks, "this_repository", lambda _r: repo)
    monkeypatch.setattr(queue_tasks, "this_forge", lambda _r: fake)
    monkeypatch.setattr("livery.git.current_branch", lambda _r: "feat/one")

    # Empty status and tick.
    queue_tasks.status()
    assert "queue empty" in capsys.readouterr().out
    queue_tasks.tick()
    assert "queue empty" in capsys.readouterr().out

    # queue.add with default current branch PR, and explicit --pr=#number.
    queue_tasks.add()
    assert f"queued PR #{pr1.number}" in capsys.readouterr().out
    queue_tasks.add(pr=f"#{pr2.number}")
    assert f"queued PR #{pr2.number}" in capsys.readouterr().out

    # queue.status lists both FIFO.
    queue_tasks.status()
    status_out = capsys.readouterr().out
    assert f"1. PR #{pr1.number} [ready]" in status_out
    assert f"2. PR #{pr2.number} [ready]" in status_out

    # queue.drop removes label from PR #2 via --pr=<N>.
    queue_tasks.drop(pr=str(pr2.number))
    assert f"dropped PR #{pr2.number}" in capsys.readouterr().out
    got2 = repo.pr.get(pr2.number)
    assert got2 is not None and DEFAULT_LABEL not in got2.labels

    # Verify CLI option shape matches status/submit.arm/ci.* (--pr=VALUE).
    from typing import get_args, get_type_hints

    for fn in (queue_tasks.add, queue_tasks.drop):
        target = getattr(fn, "__wrapped__", fn)
        pr_hint = get_type_hints(target, include_extras=True)["pr"]
        assert get_args(pr_hint)[0] is str
        assert "optional-arg" not in repr(pr_hint)

    # queue.tick merges PR #1.
    queue_tasks.tick()
    tick_out = capsys.readouterr().out
    assert f"PR #{pr1.number}: merged" in tick_out

    # queue.watch polls and exits cleanly on KeyboardInterrupt.
    slept: list[float] = []

    def _interrupt_after_one(seconds: float) -> None:
        slept.append(seconds)
        raise KeyboardInterrupt

    monkeypatch.setattr("time.sleep", _interrupt_after_one)
    queue_tasks.watch()
    watch_out = capsys.readouterr().out
    assert slept == [5]
    assert "queue watch stopped" in watch_out

    # queue.watch respects explicit interval override and max_ticks.
    slept.clear()
    queue_tasks._watch_loop(
        repo,
        QueueConfig(poll_seconds=5),
        base_branch="main",
        interval=2,
        sleep=slept.append,
        max_ticks=2,
    )
    assert slept == [2]


def test_cli_verb_error_paths(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = _workspace(tmp_path / "ws", '["queue"]')
    fake, repo = _setup_repo()
    pr_closed = _open_pr(fake, repo, "feat/closed", queued=False)
    repo.pr.close(pr_closed.number)

    monkeypatch.setattr(queue_tasks, "workspace_root", lambda: root)
    monkeypatch.setattr(queue_tasks, "this_repository", lambda _r: repo)
    monkeypatch.setattr(queue_tasks, "this_forge", lambda _r: fake)

    with pytest.raises(Failed, match="invalid pull request number"):
        queue_tasks.add("not-a-number")

    with pytest.raises(Failed, match="does not exist"):
        queue_tasks.add("999")

    with pytest.raises(Failed, match="closed"):
        queue_tasks.add(str(pr_closed.number))

    monkeypatch.setattr("livery.git.current_branch", lambda _r: "")
    with pytest.raises(Failed, match="detached"):
        queue_tasks.add()

    monkeypatch.setattr("livery.git.current_branch", lambda _r: "feat/no-pr")
    with pytest.raises(Failed, match="no open pull request"):
        queue_tasks.drop()

    monkeypatch.setattr(queue_tasks, "workspace_root", lambda: None)
    with pytest.raises(Failed, match=r"no workshop\.toml"):
        queue_tasks.status()


def test_engine_edge_branches_and_fallbacks(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from livery import git
    from livery.forge import Run

    fake, repo = _setup_repo()

    # Empty [queue] table falls back cleanly to defaults.
    root = _workspace(tmp_path / "ws-defaults", '["queue"]', extra="\n[queue]\n")
    assert read_queue_config(root) == QueueConfig()

    # Run-level failure when jobs() returns empty tuple.
    _open_pr(fake, repo, "feat/run-level-red", outcome="failure")
    with monkeypatch.context() as mp:
        mp.setattr(repo.checks, "jobs", lambda _run_id: ())
        res = queue_tick(repo)
        assert res.actions[0].action == "evicted-red"
        assert "ci.yml (failure)" in res.actions[0].detail

    # Unreadable protection or reviews degrades safely (does not falsely hold).
    pr_prot = _open_pr(fake, repo, "feat/unreadable-prot")
    with monkeypatch.context() as mp:
        mp.setattr(
            repo,
            "protection",
            lambda _b: (_ for _ in ()).throw(ForgeError("forbidden", status=403)),
        )
        assert queue_tick(repo).actions[0].action == "merged"
    assert pr_prot.number > 0

    pr_zero_prot = _open_pr(fake, repo, "feat/zero-prot")
    fake.set_protection("acme", "demo", "main", Protection(required_approvals=0))
    assert queue_tick(repo).actions[0].action == "merged"
    assert pr_zero_prot.number > 0

    pr_rev_err = _open_pr(fake, repo, "feat/rev-err")
    fake.set_protection("acme", "demo", "main", Protection(required_approvals=1))
    with monkeypatch.context() as mp:
        mp.setattr(
            repo.pr,
            "reviews",
            lambda _n: (_ for _ in ()).throw(ForgeError("transient", status=500)),
        )
        assert queue_tick(repo).actions[0].action == "merged"
    assert pr_rev_err.number > 0
    fake.set_protection("acme", "demo", "main", Protection(required_approvals=0))

    # queue_status computing state.
    pr_comp = _open_pr(fake, repo, "feat/computing")
    fake.set_merge_hold("acme", "demo", pr_comp.number, "checking")
    rows = queue_status(repo)
    assert [(r.pr_number, r.state) for r in rows] == [(pr_comp.number, "waiting")]
    fake.set_merge_hold("acme", "demo", pr_comp.number, "")

    # _handle_merge_refusal: checks-red and already-merged and terminal/re-raise.
    with monkeypatch.context() as mp:
        mp.setattr(
            repo.pr,
            "merge_now",
            lambda n, **kw: (_ for _ in ()).throw(
                ForgeError(
                    "HTTP 405: not all required status checks successful", status=405
                )
            ),
        )
        mp.setattr(
            repo.checks,
            "status",
            lambda _sha: CombinedStatus(state="failure", contexts=1),
        )
        mp.setattr(
            repo.checks,
            "runs",
            lambda **kw: (
                Run(
                    id=99,
                    workflow="ci.yml",
                    head_sha=pr_comp.head_sha,
                    event="push",
                    status="completed",
                    conclusion="failure",
                ),
            ),
        )
        mp.setattr(repo.checks, "jobs", lambda _rid: ())
        # Directly call refusal handler to cover checks-red and merged branches.
        from livery.extensions.queue import _engine

        red_entry = _engine._handle_merge_refusal(
            repo,
            pr_comp,
            ForgeError("HTTP 405: status checks failed", status=405),
            label=DEFAULT_LABEL,
            required_context="gate",
            forge_kind="",
        )
        assert red_entry.action == "evicted-red"

        merged_pr = PullRequest(
            number=pr_comp.number,
            title=pr_comp.title,
            body=pr_comp.body,
            state="closed",
            merged=True,
            head_branch=pr_comp.head_branch,
            head_sha=pr_comp.head_sha,
            base_branch=pr_comp.base_branch,
            labels=(DEFAULT_LABEL,),
        )
        mp.setattr(repo.pr, "get", lambda _n: merged_pr)
        merged_entry = _engine._handle_merge_refusal(
            repo,
            pr_comp,
            ForgeError("HTTP 405: already merged", status=405),
            label=DEFAULT_LABEL,
            required_context="gate",
            forge_kind="",
        )
        assert merged_entry.action == "merged"

        closed_pr = PullRequest(
            number=pr_comp.number,
            title=pr_comp.title,
            body=pr_comp.body,
            state="closed",
            merged=False,
            head_branch=pr_comp.head_branch,
            head_sha=pr_comp.head_sha,
            base_branch=pr_comp.base_branch,
            labels=(DEFAULT_LABEL,),
        )
        mp.setattr(repo.pr, "get", lambda _n: closed_pr)
        with pytest.raises(ForgeError, match="closed"):
            _engine._handle_merge_refusal(
                repo,
                pr_comp,
                ForgeError("HTTP 405: closed", status=405),
                label=DEFAULT_LABEL,
                required_context="gate",
                forge_kind="",
            )

    # _tasks helpers: _base_branch fallbacks and GitError from current_branch.
    with monkeypatch.context() as mp:
        mp.setattr(
            queue_tasks,
            "this_forge",
            lambda _r: (_ for _ in ()).throw(ForgeError("no auth", status=401)),
        )
        assert queue_tasks._base_branch(root, repo) == "main"

        mp.setattr(queue_tasks, "this_forge", lambda _r: fake)
        mp.setattr(fake, "get_repo", lambda _o, _n: None)
        assert queue_tasks._base_branch(root, repo) == "main"

        mp.setattr(
            "livery.git.current_branch",
            lambda _r: (_ for _ in ()).throw(git.GitError("not a repo")),
        )
        with pytest.raises(Failed, match="cannot determine current branch"):
            queue_tasks._resolve_pr(repo, root, "")


# --- Track 2B seams: governance data, submit --armed, fm status ------------


def test_queue_extension_declares_static_governance_label(tmp_path: Path) -> None:
    from livery.extensions.queue import DEFAULT_URGENT_LABEL
    from livery.workshop._governance import extension_governance

    root = _workspace(tmp_path / "gov", '["queue"]')
    contrib = extension_governance(root)
    assert len(contrib.labels) == 2
    by_from = {item.name_from: item for item in contrib.labels}
    assert by_from["queue.label"].name == DEFAULT_LABEL
    assert by_from["queue.label"].color == "0e8a16"
    assert by_from["queue.urgent-label"].name == DEFAULT_URGENT_LABEL
    assert by_from["queue.urgent-label"].color == "d93f0b"

    # Custom [queue] label and urgent-label resolve statically via name-from.
    custom = _workspace(
        tmp_path / "gov-custom",
        '["queue"]',
        '[queue]\nlabel = "merge:train"\nurgent-label = "merge:hotfix"\n',
    )
    custom_contrib = extension_governance(custom)
    custom_by_from = {item.name_from: item for item in custom_contrib.labels}
    assert custom_by_from["queue.label"].name == "merge:train"
    assert custom_by_from["queue.urgent-label"].name == "merge:hotfix"


def test_submit_armed_intercepted_by_queue_applies_label_instead_of_pr_arm(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import subprocess

    from livery.extensions.workflow._submit import arm_flow, submit_flow

    bare = tmp_path / "origin.git"
    root = tmp_path / "ws"
    subprocess.run(
        ["git", "init", "--bare", str(bare)], check=True, capture_output=True
    )
    subprocess.run(
        ["git", "clone", str(bare), str(root)], check=True, capture_output=True
    )
    for args in (
        ("config", "user.name", "Test"),
        ("config", "user.email", "test@acme.test"),
        ("checkout", "-b", "main"),
    ):
        subprocess.run(["git", *args], cwd=root, check=True, capture_output=True)
    _workspace(
        root,
        '["queue"]',
        '[forge]\nkind = "github"\nowner = "acme"\n\n[queue]\nlabel = "merge:queued"\n',
    )
    subprocess.run(["git", "add", "-A"], cwd=root, check=True, capture_output=True)
    subprocess.run(
        ["git", "commit", "-m", "chore: init"],
        cwd=root,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "push", "-u", "origin", "main"],
        cwd=root,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "checkout", "-b", "feat/queued-work"],
        cwd=root,
        check=True,
        capture_output=True,
    )
    (root / "work.txt").write_text("hello\n", encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=root, check=True, capture_output=True)
    subprocess.run(
        ["git", "commit", "-m", "feat: queued work"],
        cwd=root,
        check=True,
        capture_output=True,
    )
    head_sha = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=root,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()

    fake, repo = _setup_repo(label="merge:queued")
    fake.push("acme", "demo", "feat/queued-work", sha=head_sha)
    arm_calls: list[int] = []
    real_arm = repo.pr.arm

    def _spy_arm(number: int, **kw: str) -> None:
        arm_calls.append(number)
        real_arm(number, **kw)

    monkeypatch.setattr(repo.pr, "arm", _spy_arm)
    monkeypatch.setattr("livery.workshop._sync.stale_locks", lambda _r: [])

    number = submit_flow(
        repo,
        root,
        armed=True,
        armed_reason="--armed (this invocation)",
        local_check=False,
        follow_to_verdict=False,
    )
    out = capsys.readouterr().out
    assert number == 1
    assert arm_calls == []
    assert not repo.pr.is_armed(number)
    pr = repo.pr.get(number)
    assert pr is not None and "merge:queued" in pr.labels
    assert "queued: PR #1 labelled merge:queued" in out

    # fm submit.arm (arm_flow) also routes through the queue arming seam
    # and best-effort dispatches queue.yml on the PR's base branch.
    dispatched: list[tuple[str, str]] = []
    real_dispatch = repo.checks.dispatch

    def _spy_dispatch(workflow: str, *, ref: str, inputs: object = None) -> int | None:
        dispatched.append((workflow, ref))
        return real_dispatch(workflow, ref=ref)

    monkeypatch.setattr(repo.checks, "dispatch", _spy_dispatch)
    repo.pr.remove_label(number, "merge:queued")
    refreshed = repo.pr.get(number)
    assert refreshed is not None and "merge:queued" not in refreshed.labels
    # While required CI is still pending on GitHub, arm_flow skips dispatching
    # queue.yml because workflow_run will wake queue.yml once CI completes.
    arm_flow(repo, root, refreshed)
    assert arm_calls == []
    assert dispatched == []
    # Once CI has completed on head_sha, arm_flow dispatches queue.yml immediately.
    fake.settle("acme", "demo", head_sha)
    repo.pr.remove_label(number, "merge:queued")
    settled_pr = repo.pr.get(number)
    assert settled_pr is not None
    arm_flow(repo, root, settled_pr)
    assert dispatched == [("queue.yml", "main")]
    after = repo.pr.get(number)
    assert after is not None and "merge:queued" in after.labels

    # A dispatch error (e.g. token lacks workflow dispatch permission) is ignored.
    monkeypatch.setattr(
        repo.checks,
        "dispatch",
        lambda _wf, **_kw: (_ for _ in ()).throw(ForgeError("forbidden", status=403)),
    )
    arm_flow(repo, root, after)
    assert arm_calls == []

    # When queue is NOT listed in [workspace] extensions, arm_flow calls repo.pr.arm.
    (root / "workshop.toml").write_text(
        CONTRACT + 'extensions = []\n[forge]\nkind = "github"\nowner = "acme"\n',
        encoding="utf-8",
    )
    arm_flow(repo, root, after)
    assert arm_calls == [number]


def test_status_reports_queued_position_and_preserves_terminal_states(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import subprocess

    from livery.extensions.workflow._verdict import classify, status_flow
    from livery.workshop._verdict import EXIT_CI_FAILED, EXIT_DISARMED

    bare = tmp_path / "origin.git"
    root = tmp_path / "ws"
    subprocess.run(
        ["git", "init", "--bare", str(bare)], check=True, capture_output=True
    )
    subprocess.run(
        ["git", "clone", str(bare), str(root)], check=True, capture_output=True
    )
    for args in (
        ("config", "user.name", "Test"),
        ("config", "user.email", "test@acme.test"),
        ("checkout", "-b", "main"),
    ):
        subprocess.run(["git", *args], cwd=root, check=True, capture_output=True)
    _workspace(
        root,
        '["queue"]',
        '[forge]\nkind = "github"\nowner = "acme"\n',
    )
    subprocess.run(["git", "add", "-A"], cwd=root, check=True, capture_output=True)
    subprocess.run(
        ["git", "commit", "-m", "chore: init"],
        cwd=root,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "push", "-u", "origin", "main"],
        cwd=root,
        check=True,
        capture_output=True,
    )

    fake, repo = _setup_repo()
    pr1 = _open_pr(fake, repo, "feat/first", settle=False, queued=True)
    pr2 = _open_pr(fake, repo, "feat/second", settle=True, queued=True)
    pr_unlabelled = _open_pr(fake, repo, "feat/plain", settle=True, queued=False)
    pr_red = _open_pr(
        fake, repo, "feat/red", outcome="failure", settle=True, queued=True
    )

    # Pending queued PR #1 reports queued (#1) with exit 0.
    v1 = classify(repo, pr1.head_branch, root, pr=pr1)
    assert v1.state == "queued (#1)"
    assert v1.exit_code == 0
    assert v1.pr_number == pr1.number

    # Green queued PR #2 (unarmed by repo.pr.arm!) reports queued (#2), NOT disarmed.
    v2 = classify(repo, pr2.head_branch, root, pr=pr2, grace_spent=True)
    assert v2.state == "queued (#2)"
    assert v2.exit_code == 0
    assert "ready" in v2.detail

    # status_flow prints the queued state and exits 0.
    code = status_flow(repo, root, pr=pr2)
    assert code == 0
    assert "queued (#2):" in capsys.readouterr().out

    # Once #1 merges, #2 advances to queued (#1) and #1 reports merged.
    fake.settle("acme", "demo", pr1.head_sha)
    repo.pr.merge_now(pr1.number, title=pr1.title)
    pr1_merged = repo.pr.get(pr1.number)
    assert pr1_merged is not None
    assert classify(repo, pr1_merged.head_branch, root, pr=pr1_merged).state == "merged"
    v2_next = classify(repo, pr2.head_branch, root, pr=pr2)
    assert v2_next.state == "queued (#1)"
    assert v2_next.exit_code == 0

    # Unlabelled green PR still classifies as disarmed (exit 11).
    v_plain = classify(repo, pr_unlabelled.head_branch, root, pr=pr_unlabelled)
    assert v_plain.state == "disarmed"
    assert v_plain.exit_code == EXIT_DISARMED

    # Red queued PR still classifies as ci-failed (exit 13).
    v_red = classify(repo, pr_red.head_branch, root, pr=pr_red)
    assert v_red.state == "ci-failed"
    assert v_red.exit_code == EXIT_CI_FAILED


# --- Isolated CI entry point and rendered queue workflows ---------------------


def test_isolated_entry_helpers_across_forges(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import subprocess

    from livery.extensions.queue import _entry as queue_entry

    # Missing workshop.toml and invalid TOML refuse cleanly.
    with pytest.raises(Failed, match=r"no workshop\.toml"):
        queue_entry._read_raw_contract(tmp_path / "missing")
    bad = tmp_path / "bad"
    bad.mkdir()
    (bad / "workshop.toml").write_text("not = [toml\n", encoding="utf-8")
    with pytest.raises(Failed, match="cannot read"):
        queue_entry._read_raw_contract(bad)

    # Raw TOML with unrelated extension tables parses without contract judging.
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "workshop.toml").write_text(
        '[workspace]\nname = "demo"\nextensions = ["queue", "docs"]\n'
        '[forge]\nkind = "github"\nowner = "acme"\n'
        '[docs]\nsite-url = "https://docs.example.test/"\n'
        '[queue]\nlabel = "q:merge"\n'
        '[ci]\nrequired-context = "verdict"\n',
        encoding="utf-8",
    )
    raw = queue_entry._read_raw_contract(ws)
    assert raw["docs"] == {"site-url": "https://docs.example.test/"}

    # Slug splitting (including nested GitLab group namespaces).
    assert queue_entry._split_slug("acme/demo") == ("acme", "demo")
    assert queue_entry._split_slug("org/sub/demo") == ("org/sub", "demo")
    assert queue_entry._split_slug("invalid") == ("", "")

    # URL resolution across github, gitea, gitlab.
    assert queue_entry._resolve_forge_url("github", "", {}) == ""
    assert (
        queue_entry._resolve_forge_url("github", "https://ghe.local", {})
        == "https://ghe.local"
    )
    assert (
        queue_entry._resolve_forge_url("gitea", "", {"GITEA_URL": "http://gitea:3000"})
        == "http://gitea:3000"
    )
    assert (
        queue_entry._resolve_forge_url(
            "gitea", "", {"GITHUB_SERVER_URL": "http://gitea-act:3000"}
        )
        == "http://gitea-act:3000"
    )
    assert (
        queue_entry._resolve_forge_url(
            "gitlab", "", {"GITLAB_URL": "https://gitlab.local"}
        )
        == "https://gitlab.local"
    )
    assert (
        queue_entry._resolve_forge_url(
            "gitlab", "", {"CI_SERVER_URL": "https://gl-ci.local"}
        )
        == "https://gl-ci.local"
    )

    # Repo coordinates from CI env (GITHUB_REPOSITORY and CI_PROJECT_PATH),
    # git origin remote, and refusal when neither is available.
    assert queue_entry._resolve_repo_coords(
        ws, "acme", {"GITHUB_REPOSITORY": "acme/demo"}
    ) == ("acme", "demo")
    assert queue_entry._resolve_repo_coords(
        ws, "", {"CI_PROJECT_PATH": "org/sub/repo"}
    ) == ("org/sub", "repo")
    with pytest.raises(Failed, match="cannot resolve repository owner/name"):
        queue_entry._resolve_repo_coords(ws, "acme", {})

    git_ws = tmp_path / "git-ws"
    git_ws.mkdir()
    subprocess.run(["git", "init", "-b", "main"], cwd=git_ws, check=True)
    subprocess.run(
        ["git", "remote", "add", "origin", "https://github.com/acme/from-git.git"],
        cwd=git_ws,
        check=True,
    )
    assert queue_entry._resolve_repo_coords(git_ws, "acme", {}) == ("acme", "from-git")

    # _connect_forge routes github, gitea, gitlab and refuses unknown kind.
    from livery.forge import GiteaForge, GithubForge, GitlabForge

    seen_connects: list[tuple[str, str, str | None]] = []

    def _fake_connect(kind: str):
        def _inner(*, url: str = "", token: str | None = None) -> object:
            seen_connects.append((kind, url, token))
            return FakeForge()

        return _inner

    monkeypatch.setattr(GithubForge, "connect", _fake_connect("github"))
    monkeypatch.setattr(GiteaForge, "connect", _fake_connect("gitea"))
    monkeypatch.setattr(GitlabForge, "connect", _fake_connect("gitlab"))
    queue_entry._connect_forge("github", "", "gh-tok")
    queue_entry._connect_forge("gitea", "http://gitea:3000", "gt-tok")
    queue_entry._connect_forge("gitlab", "https://gl.local", "gl-tok")
    assert seen_connects == [
        ("github", "", "gh-tok"),
        ("gitea", "http://gitea:3000", "gt-tok"),
        ("gitlab", "https://gl.local", "gl-tok"),
    ]
    with pytest.raises(Failed, match="unknown forge kind"):
        queue_entry._connect_forge("bitbucket", "", "tok")

    # _isolated_context refuses missing [forge] or missing kind.
    no_forge = tmp_path / "no-forge"
    no_forge.mkdir()
    (no_forge / "workshop.toml").write_text("[workspace]\n", encoding="utf-8")
    with pytest.raises(Failed, match=r"\[forge\] must carry kind and owner"):
        queue_entry._isolated_context(no_forge, environ={})
    empty_kind = tmp_path / "empty-kind"
    empty_kind.mkdir()
    (empty_kind / "workshop.toml").write_text(
        '[forge]\nowner = "acme"\n', encoding="utf-8"
    )
    with pytest.raises(Failed, match=r"\[forge\] must carry kind and owner"):
        queue_entry._isolated_context(empty_kind, environ={})

    # _isolated_context resolves forge, repo, and queue config cleanly.
    fake = FakeForge()
    fake.create_repo("acme", "demo")
    monkeypatch.setattr(queue_entry, "_connect_forge", lambda _k, _u, _t: fake)
    monkeypatch.setenv("FORGE_TOKEN", "pat-123")
    f_got, r_got, cfg = queue_entry._isolated_context(
        ws, environ={"GITHUB_REPOSITORY": "acme/demo", "FORGE_TOKEN": "pat-123"}
    )
    assert f_got is fake
    assert (r_got.owner, r_got.name) == ("acme", "demo")
    assert cfg.label == "q:merge"
    assert cfg.required_context == "verdict"
    assert cfg.forge_kind == "github"

    # GitHub App automation role connects refreshing app forge and sets CI push token.
    from livery.forge import GithubForge

    configured_tokens: list[str] = []
    app_stub = GithubForge("https://api.github.com", token="ghs_app_queue_tok")
    monkeypatch.setattr(
        queue_entry,
        "connect_role_github_app",
        lambda _root, _role, *, repo="": (app_stub, "FORGE_APP_KEY"),
    )
    monkeypatch.setattr(
        queue_entry,
        "configure_ci_git_push_token",
        lambda _root, tok: configured_tokens.append(tok),
    )
    f_app, r_app, _cfg_app = queue_entry._isolated_context(
        ws, environ={"GITHUB_REPOSITORY": "acme/demo"}
    )
    assert f_app is app_stub
    assert (r_app.owner, r_app.name) == ("acme", "demo")
    assert configured_tokens == ["ghs_app_queue_tok"]


def test_isolated_entry_main_runs_tick_and_handles_errors(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import subprocess
    import sys

    from livery.extensions.queue import _entry as queue_entry

    fake, repo = _setup_repo()
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "workshop.toml").write_text(
        '[workspace]\nname = "demo"\nextensions = ["queue"]\n'
        '[forge]\nkind = "github"\nowner = "acme"\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("GITHUB_REPOSITORY", "acme/demo")
    monkeypatch.setenv("FORGE_TOKEN", "pat-123")
    monkeypatch.setattr(queue_entry, "_connect_forge", lambda _k, _u, _t: fake)

    # Empty queue -> exit 0, prints "queue empty".
    assert queue_entry.main(["--root", str(ws)]) == 0
    assert "queue empty" in capsys.readouterr().out

    # Active queue: merges PR #1 and updates PR #2; prints actions and remaining.
    pr1 = _open_pr(fake, repo, "feat/one")
    pr2 = _open_pr(fake, repo, "feat/two")
    assert queue_entry.main(["--root", str(ws)]) == 0
    out = capsys.readouterr().out
    assert f"PR #{pr1.number}: merged" in out
    assert f"PR #{pr2.number}: updated" in out
    assert f"queue remaining: #{pr2.number}" in out

    # _default_base_branch falls back to "main" when get_repo raises or returns empty.
    def _boom(_owner: str, _name: str) -> object:
        raise ForgeError("offline")

    monkeypatch.setattr(fake, "get_repo", _boom)
    assert queue_entry._default_base_branch(fake, repo) == "main"
    monkeypatch.setattr(fake, "get_repo", lambda _o, _n: None)
    assert queue_entry._default_base_branch(fake, repo) == "main"

    # ForgeError during tick returns exit code 1 with diagnostic on stderr.
    monkeypatch.setattr(
        queue_entry,
        "run_queue_tick",
        lambda *_a, **_kw: (_ for _ in ()).throw(ForgeError("rate limited")),
    )
    assert queue_entry.main(["--root", str(ws)]) == 1
    assert "queue: rate limited" in capsys.readouterr().err

    # python3 -I -m livery.extensions.queue._entry --help succeeds cleanly.
    proc = subprocess.run(
        [sys.executable, "-I", "-m", "livery.extensions.queue._entry", "--help"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert "livery.extensions.queue._entry" in proc.stdout


def test_isolated_entry_waits_out_computing_mergeability(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from livery.extensions.queue import _entry as queue_entry

    fake, repo = _setup_repo()
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "workshop.toml").write_text(
        '[workspace]\nname = "demo"\nextensions = ["queue"]\n'
        '[forge]\nkind = "github"\nowner = "acme"\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("GITHUB_REPOSITORY", "acme/demo")
    monkeypatch.setenv("FORGE_TOKEN", "pat-123")
    monkeypatch.setattr(queue_entry, "_connect_forge", lambda _k, _u, _t: fake)

    now = [0.0]
    sleeps: list[float] = []

    def _clock() -> float:
        return now[0]

    def _sleep(seconds: float) -> None:
        sleeps.append(seconds)
        now[0] += seconds

    # Case 1: GitHub returns mergeable_state == "unknown" twice before settling ->
    # run_queue_tick polls via follow() and merges in the same CI invocation.
    pr1 = _open_pr(fake, repo, "feat/computing")
    fake.faults.computing_mergeability = 2
    res = queue_entry.run_queue_tick(
        ws,
        computing_interval=3.0,
        computing_timeout=30.0,
        clock=_clock,
        sleep=_sleep,
    )
    out = capsys.readouterr().out
    assert [(a.pr_number, a.action) for a in res.actions] == [(pr1.number, "merged")]
    assert res.remaining == ()
    assert sleeps == [3.0, 3.0]
    assert "forge computing mergeability (unknown)" in out
    assert f"PR #{pr1.number}: merged" in out

    # Case 2: PR #2 merges, then PR #3 briefly answers "unknown" before reading
    # "behind" -> combined result reports both merged and updated.
    sleeps.clear()
    now[0] = 0.0
    pr2 = _open_pr(fake, repo, "feat/first")
    pr3 = _open_pr(fake, repo, "feat/second")
    pr_cls = type(repo.pr)
    orig_merge_hold = pr_cls.merge_hold
    hold_calls = [0]

    def _unknown_for_second(self: PullRequests, number: int) -> str:
        if number == pr3.number and hold_calls[0] == 0:
            hold_calls[0] += 1
            return "unknown"
        return orig_merge_hold(self, number)

    with monkeypatch.context() as mp:
        mp.setattr(pr_cls, "merge_hold", _unknown_for_second)
        res_pair = queue_entry.run_queue_tick(
            ws,
            computing_interval=3.0,
            computing_timeout=30.0,
            clock=_clock,
            sleep=_sleep,
        )
    assert [(a.pr_number, a.action) for a in res_pair.actions] == [
        (pr2.number, "merged"),
        (pr3.number, "updated"),
    ]
    assert res_pair.remaining == (pr3.number,)
    assert sleeps == [3.0]

    # Case 3: Computing timeout exits cleanly with the waiting entry (no crash).
    sleeps.clear()
    now[0] = 0.0
    pr3_refreshed = repo.pr.get(pr3.number)
    assert pr3_refreshed is not None
    fake.settle("acme", "demo", pr3_refreshed.head_sha)
    fake.faults.computing_mergeability = 100
    res_timeout = queue_entry.run_queue_tick(
        ws,
        computing_interval=3.0,
        computing_timeout=6.0,
        clock=_clock,
        sleep=_sleep,
    )
    assert [(a.pr_number, a.action) for a in res_timeout.actions] == [
        (pr3.number, "waiting")
    ]
    assert res_timeout.remaining == (pr3.number,)
    assert sleeps == [3.0, 3.0]


def test_queue_extension_renders_isolated_workflows_across_forges_and_codeowners(
    tmp_path: Path,
) -> None:
    import yaml

    from livery.workshop._ci_generate import generate
    from livery.workshop._governance import privileged_paths

    for kind, wf_key in (
        ("github", ".github/workflows/queue.yml"),
        ("gitea", ".gitea/workflows/queue.yml"),
        ("gitlab", ".gitlab-ci.yml"),
    ):
        root = _workspace(
            tmp_path / kind,
            '["queue"]',
            f'[forge]\nkind = "{kind}"\nowner = "acme"\n'
            '[ci]\nrunners = ["ubuntu-latest"]\npython-versions = ["3.13"]\n',
        )
        (root / "pyproject.toml").write_text(
            '[project]\nname = "demo"\nrequires-python = ">=3.11"\n',
            encoding="utf-8",
        )
        (root / "uv.lock").write_text(
            "version = 1\n\n"
            "[[package]]\n"
            'name = "livery-workshop"\n'
            'version = "0.12.0"\n'
            'source = { registry = "https://pypi.org/simple" }\n'
            'wheels = [{ url = "https://files.pythonhosted.org/'
            'livery_workshop-0.12.0-py3-none-any.whl", hash = "sha256:'
            + "a"
            * 64
            + '" }]\n\n'
            "[[package]]\n"
            'name = "livery-extensions-queue"\n'
            'version = "0.0.1"\n'
            'source = { editable = "packages/extensions/queue" }\n',
            encoding="utf-8",
        )
        with _mounted(root):
            files = generate(root)
            priv = privileged_paths(root)

        assert "/packages/extensions/queue/" in priv
        assert wf_key in files
        text = files[wf_key]
        assert "uv venv --no-config" in text
        assert "uv run --no-config --no-project" in text
        assert "python -I -m livery.extensions.queue._entry" in text
        assert "tomllib" not in text

        doc = list(yaml.safe_load_all(text))[-1]
        if kind in ("github", "gitea"):
            triggers = doc.get("on", doc.get(True))
            assert "pull_request_target" not in triggers
            assert "push" not in triggers
            assert triggers["schedule"] == [{"cron": "0 * * * *"}]
            assert triggers["workflow_run"] == {
                "workflows": ["ci"],
                "types": ["completed"],
            }
            assert "workflow_dispatch" in triggers
            assert doc["concurrency"] == {
                "group": "merge-queue",
                "cancel-in-progress": False,
            }
            job = doc["jobs"]["queue"]
            assert "setup.sh" not in text
            if kind == "github":
                assert job["environment"] == "automation"
                assert job["permissions"] == {
                    "contents": "write",
                    "pull-requests": "write",
                    "actions": "write",
                }
        else:
            q_job = doc["queue"]
            assert q_job["resource_group"] == "merge-queue"
            # Queue must never run on untrusted GitLab MR pipelines or main pushes.
            rules_text = str(q_job["rules"])
            assert "merge_request_event" not in rules_text
            assert '$CI_PIPELINE_SOURCE == "push"' not in rules_text
            assert '$CI_PIPELINE_SOURCE == "schedule"' in rules_text


def test_queue_workflow_emits_full_fetch_and_forge_token_for_batch_pushes(
    tmp_path: Path,
) -> None:
    """`queue.yml` must check out with `fetch-depth: 0` and `FORGE_TOKEN`.

    GitHub Actions suppresses `on: push` workflow triggers for pushes made with
    `GITHUB_TOKEN`, so batched queue pushes to `livery-queue/**` require
    `pushes = true` (`token: ${{ secrets.FORGE_TOKEN || github.token }}`), and
    `git merge-base` for behind-main PRs requires `fetch-depth: 0`.
    """
    from livery.workshop._ci_generate import generate

    root = _workspace(
        tmp_path,
        '["queue"]',
        '[forge]\nkind = "github"\nowner = "acme"\n'
        '[ci]\nrunners = ["ubuntu-latest"]\npython-versions = ["3.13"]\n'
        '[queue]\nmode = "batched"\n',
    )
    (root / "pyproject.toml").write_text(
        '[project]\nname = "demo"\nrequires-python = ">=3.11"\n',
        encoding="utf-8",
    )
    (root / "uv.lock").write_text(
        "version = 1\n\n"
        "[[package]]\n"
        'name = "livery-workshop"\n'
        'version = "0.12.0"\n'
        'source = { registry = "https://pypi.org/simple" }\n'
        'wheels = [{ url = "https://files.pythonhosted.org/'
        'livery_workshop-0.12.0-py3-none-any.whl", hash = "sha256:'
        + "a"
        * 64
        + '" }]\n\n'
        "[[package]]\n"
        'name = "livery-extensions-queue"\n'
        'version = "0.0.1"\n'
        'source = { editable = "packages/extensions/queue" }\n',
        encoding="utf-8",
    )
    with _mounted(root):
        emitted = generate(root)
    queue_yml = emitted[".github/workflows/queue.yml"]
    assert "fetch-depth: 0" in queue_yml
    assert "token: ${{ secrets.FORGE_TOKEN || github.token }}" in queue_yml

    # Under [forge.identity.automation] source = "app", actions/checkout must NOT
    # receive the multi-line RSA private key PEM (FORGE_APP_KEY) as `token:`, while
    # the precheck step still receives FORGE_TOKEN: ${{ github.token }} for idle checks.
    app_dir = tmp_path / "app-ws"
    app_dir.mkdir()
    app_root = _workspace(
        app_dir,
        '["queue"]',
        '[forge]\nkind = "github"\nowner = "acme"\n'
        '[forge.identity.automation]\nsource = "app"\napp-id = 6321039\n'
        '[ci]\nrunners = ["ubuntu-latest"]\npython-versions = ["3.13"]\n'
        '[queue]\nmode = "batched"\n',
    )
    with _mounted(app_root):
        app_emitted = generate(app_root)
    app_queue_yml = app_emitted[".github/workflows/queue.yml"]
    assert "FORGE_APP_KEY: ${{ secrets.FORGE_APP_KEY }}" in app_queue_yml
    assert "token: ${{ secrets.FORGE_APP_KEY }}" not in app_queue_yml
    assert "FORGE_TOKEN: ${{ github.token }}" in app_queue_yml


# --- Phase 1: urgent priority, label-time FIFO, eviction, and hooks --------


def test_label_time_orders_earlier_armed_pr_first(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Fallback FIRST: when label_applied_at returns "" or raises ForgeError,
    # ordering falls back deterministically to created_at then PR number.
    fake = FakeForge()
    repo = fake.create_repo("acme", "demo")
    repo.configure(
        RepoConfig(
            labels=(
                Label(name="ci:queued", color="0e8a16"),
                Label(name="ci:urgent", color="d93f0b"),
            )
        )
    )
    sha1 = fake.push("acme", "demo", "feat/first-opened")
    fake.settle("acme", "demo", sha1)
    pr1 = repo.pr.open("feat/first-opened", "main", "feat: first opened", "")

    sha2 = fake.push("acme", "demo", "feat/second-opened")
    fake.settle("acme", "demo", sha2)
    pr2 = repo.pr.open("feat/second-opened", "main", "feat: second opened", "")

    # Arm PR #2 BEFORE PR #1.
    repo.pr.add_labels(pr2.number, ("ci:queued",))
    repo.pr.add_labels(pr1.number, ("ci:queued",))

    # Fallback: ForgeError from label_applied_at falls back to created_at / PR number.
    with monkeypatch.context() as mp:
        mp.setattr(
            repo.pr,
            "label_applied_at",
            lambda _n, _l: (_ for _ in ()).throw(ForgeError("events unavailable")),
        )
        fallback_rows = queue_status(repo)
        assert [row.pr_number for row in fallback_rows] == [pr1.number, pr2.number]

    # Empty label_applied_at also falls back to created_at / PR number.
    with monkeypatch.context() as mp:
        mp.setattr(repo.pr, "label_applied_at", lambda _n, _l: "")
        empty_rows = queue_status(repo)
        assert [row.pr_number for row in empty_rows] == [pr1.number, pr2.number]

    # Happy path: label-applied timestamp orders PR #2 ahead of PR #1.
    rows = queue_status(repo)
    assert [row.pr_number for row in rows] == [pr2.number, pr1.number]

    # queue_tick merges PR #2 first, then updates PR #1 (now behind main).
    fake.set_protection("acme", "demo", "main", Protection(block_on_outdated=True))
    res = queue_tick(repo)
    assert [(a.pr_number, a.action) for a in res.actions] == [
        (pr2.number, "merged"),
        (pr1.number, "updated"),
    ]
    assert res.remaining == (pr1.number,)


def test_urgent_entry_jumps_ahead_of_normal_fifo(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake = FakeForge()
    repo = fake.create_repo("acme", "demo")
    repo.configure(
        RepoConfig(
            labels=(
                Label(name="ci:queued", color="0e8a16"),
                Label(name="ci:urgent", color="d93f0b"),
            )
        )
    )
    fake.set_protection("acme", "demo", "main", Protection(block_on_outdated=True))

    sha1 = fake.push("acme", "demo", "feat/normal-one")
    fake.settle("acme", "demo", sha1)
    pr1 = repo.pr.open("feat/normal-one", "main", "feat: normal one", "")
    repo.pr.add_labels(pr1.number, ("ci:queued",))

    sha2 = fake.push("acme", "demo", "feat/normal-two")
    fake.settle("acme", "demo", sha2)
    pr2 = repo.pr.open("feat/normal-two", "main", "feat: normal two", "")
    repo.pr.add_labels(pr2.number, ("ci:queued",))

    # Urgent PR #3 is opened and queued AFTER #1 and #2, yet jumps ahead of both.
    sha3 = fake.push("acme", "demo", "fix/urgent-hotfix")
    fake.settle("acme", "demo", sha3)
    pr3 = repo.pr.open("fix/urgent-hotfix", "main", "fix: urgent hotfix", "")
    repo.pr.add_labels(pr3.number, ("ci:urgent",))

    # A second urgent PR #4 queued later stays behind #3 but ahead of #1 and #2.
    sha4 = fake.push("acme", "demo", "fix/urgent-second")
    fake.settle("acme", "demo", sha4)
    pr4 = repo.pr.open("fix/urgent-second", "main", "fix: urgent second", "")
    repo.pr.add_labels(pr4.number, ("ci:queued", "ci:urgent"))

    rows = queue_status(repo)
    assert [(r.pr_number, r.urgent) for r in rows] == [
        (pr3.number, True),
        (pr4.number, True),
        (pr1.number, False),
        (pr2.number, False),
    ]

    # Tick merges urgent #3 first and updates #4 (next urgent); #1/#2 wait behind.
    res = queue_tick(repo)
    assert [(a.pr_number, a.action) for a in res.actions] == [
        (pr3.number, "merged"),
        (pr4.number, "updated"),
    ]
    assert res.remaining == (pr4.number, pr1.number, pr2.number)

    # Evicting a red/conflicting urgent PR removes BOTH ci:urgent and ci:queued.
    updated_pr4 = repo.pr.get(pr4.number)
    assert updated_pr4 is not None
    fake.set_outcome("acme", "demo", updated_pr4.head_sha, "failure")
    fake.settle("acme", "demo", updated_pr4.head_sha)
    res2 = queue_tick(repo)
    assert res2.actions[0].pr_number == pr4.number
    assert res2.actions[0].action == "evicted-red"
    after_evict = repo.pr.get(pr4.number)
    assert after_evict is not None
    assert "ci:urgent" not in after_evict.labels
    assert "ci:queued" not in after_evict.labels

    # Conflict eviction also strips ci:urgent cleanly.
    sha5 = fake.push("acme", "demo", "fix/urgent-conflict")
    fake.settle("acme", "demo", sha5)
    pr5 = repo.pr.open("fix/urgent-conflict", "main", "fix: urgent conflict", "")
    repo.pr.add_labels(pr5.number, ("ci:urgent",))
    fake.set_conflict("acme", "demo", pr5.number, True)
    res3 = queue_tick(repo)
    assert res3.actions[0].pr_number == pr5.number
    assert res3.actions[0].action == "evicted-conflict"
    after_conflict = repo.pr.get(pr5.number)
    assert after_conflict is not None and "ci:urgent" not in after_conflict.labels

    # fm queue.add --urgent and fm queue.drop handle ci:urgent.
    root = _workspace(tmp_path / "urgent-cli", '["queue"]')
    monkeypatch.setattr(
        queue_tasks, "_context", lambda: (root, repo, read_queue_config(root), "main")
    )
    sha6 = fake.push("acme", "demo", "feat/cli-urgent")
    fake.settle("acme", "demo", sha6)
    pr6 = repo.pr.open("feat/cli-urgent", "main", "feat: cli urgent", "")
    capsys.readouterr()
    queue_tasks.add(str(pr6.number), urgent=True)
    assert "ci:urgent" in capsys.readouterr().out
    got6 = repo.pr.get(pr6.number)
    assert got6 is not None and "ci:urgent" in got6.labels
    queue_tasks.drop(str(pr6.number))
    assert "ci:urgent" in capsys.readouterr().out
    dropped6 = repo.pr.get(pr6.number)
    assert dropped6 is not None and "ci:urgent" not in dropped6.labels


def test_urgent_arm_and_verdict_report_urgent_position(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from livery.extensions.queue._hooks import _queue_arm, _queue_verdict

    root = _workspace(tmp_path / "hooks-urgent", '["queue"]')
    fake = FakeForge()
    repo = fake.create_repo("acme", "demo")
    repo.configure(
        RepoConfig(
            labels=(
                Label(name="ci:queued", color="0e8a16"),
                Label(name="ci:urgent", color="d93f0b"),
            )
        )
    )
    sha1 = fake.push("acme", "demo", "feat/normal")
    fake.settle("acme", "demo", sha1)
    pr1 = repo.pr.open("feat/normal", "main", "feat: normal", "")
    _queue_arm(repo, root, pr1.number, title=pr1.title, message="")

    sha2 = fake.push("acme", "demo", "fix/urgent")
    fake.settle("acme", "demo", sha2)
    pr2 = repo.pr.open("fix/urgent", "main", "fix: urgent", "")
    capsys.readouterr()
    _queue_arm(repo, root, pr2.number, title=pr2.title, message="", urgent=True)
    out = capsys.readouterr().out
    assert "ci:urgent" in out

    refreshed2 = repo.pr.get(pr2.number)
    assert refreshed2 is not None and "ci:urgent" in refreshed2.labels
    verdict2 = _queue_verdict(repo, root, refreshed2)
    assert verdict2 is not None
    assert verdict2.state == "queued (#1, urgent)"
    assert verdict2.exit_code == 0

    refreshed1 = repo.pr.get(pr1.number)
    assert refreshed1 is not None
    verdict1 = _queue_verdict(repo, root, refreshed1)
    assert verdict1 is not None
    assert verdict1.state == "queued (#2)"


# --- Phase 2: bounded single retry for flagged flaky units -----------------


def test_non_flaky_failure_evicts_immediately(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Non-flaky, mixed, unreadable proved store, and rerun errors evict immediately."""
    from livery.forge import Unsupported

    fake, repo = _setup_repo()
    rerun_calls: list[int] = []
    real_rerun = repo.checks.rerun

    def _spy_rerun(rid: int, *, failed_only: bool = True) -> None:
        rerun_calls.append(rid)
        real_rerun(rid, failed_only=failed_only)

    monkeypatch.setattr(repo.checks, "rerun", _spy_rerun)

    # 1. Non-flaky failure (lookup returns empty): evicts immediately, never reruns.
    pr1 = _open_pr(fake, repo, "feat/real-failure", outcome="failure")
    res1 = queue_tick(repo, flaky_lookup=lambda _sha, _branch: ())
    assert [(a.pr_number, a.action) for a in res1.actions] == [
        (pr1.number, "evicted-red")
    ]
    assert rerun_calls == []
    got1 = repo.pr.get(pr1.number)
    assert got1 is not None and DEFAULT_LABEL not in got1.labels

    # 2. Unreadable / non-git proved store at root: fails closed and evicts immediately.
    pr2 = _open_pr(fake, repo, "feat/no-store", outcome="failure")
    res2 = queue_tick(repo, root=tmp_path)
    assert [(a.pr_number, a.action) for a in res2.actions] == [
        (pr2.number, "evicted-red")
    ]
    assert rerun_calls == []

    # 3. Mixed failure (1 flaky + 1 non-flaky in proved store): fails closed & evicts.
    import subprocess

    from livery import git
    from livery.workshop import _proved

    bare = tmp_path / "origin.git"
    bare.mkdir()
    subprocess.run(["git", "init", "--bare", "-q", "-b", "main"], cwd=bare, check=True)
    clone = tmp_path / "work"
    subprocess.run(["git", "clone", "-q", str(bare), str(clone)], check=True)
    for args in (
        ("config", "user.name", "Test"),
        ("config", "user.email", "test@acme.test"),
        ("config", "commit.gpgsign", "false"),
    ):
        subprocess.run(["git", *args], cwd=clone, check=True)
    (clone / "workshop.toml").write_text(CONTRACT + 'extensions = ["queue"]\n')
    subprocess.run(["git", "add", "workshop.toml"], cwd=clone, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "seed"], cwd=clone, check=True)
    subprocess.run(["git", "push", "-q", "-u", "origin", "main"], cwd=clone, check=True)

    store = git.StateStore(
        clone,
        in_ci=True,
        identity=("tester", "tester@acme.test"),
        snapshot_variable="WORKSHOP_SNAPSHOT",
    )
    plat = _proved.Platform("ubuntu-latest", "ubuntu24:20261207.1", "3.14.6")
    pr3 = _open_pr(fake, repo, "feat/mixed-failure", outcome="failure")
    assert (
        _proved.write_observations(
            clone,
            [
                _proved.Observation(
                    step="test.pytest",
                    target="packages/a",
                    verdict=_proved.GREEN,
                    fingerprint="a" * 64,
                    platform=plat,
                    run="10",
                    sha="0" * 40,
                    branch="feat/mixed-failure",
                    when="2026-12-07T08:00:00Z",
                ),
                _proved.Observation(
                    step="test.pytest",
                    target="packages/a",
                    verdict=_proved.RED,
                    fingerprint="a" * 64,
                    platform=plat,
                    run="11",
                    sha=pr3.head_sha,
                    branch="feat/mixed-failure",
                    when="2026-12-07T08:01:00Z",
                ),
                _proved.Observation(
                    step="lint.ruff",
                    target="packages/a",
                    verdict=_proved.RED,
                    fingerprint="b" * 64,
                    platform=plat,
                    run="11",
                    sha=pr3.head_sha,
                    branch="feat/mixed-failure",
                    when="2026-12-07T08:01:00Z",
                ),
            ],
            base="feat/mixed-failure",
            leg="check-ubuntu-latest-3-14",
            store=store,
        )
        == ""
    )
    res3 = queue_tick(repo, root=clone)
    assert [(a.pr_number, a.action) for a in res3.actions] == [
        (pr3.number, "evicted-red")
    ]
    assert rerun_calls == []

    # 4. Rerun raising Unsupported or ForgeError evicts cleanly instead of crashing.
    pr4 = _open_pr(fake, repo, "feat/rerun-unsupported", outcome="failure")
    with monkeypatch.context() as mp:
        mp.setattr(
            repo.checks,
            "rerun",
            lambda _rid, **_kw: (_ for _ in ()).throw(Unsupported("rerun unsupported")),
        )
        res4 = queue_tick(
            repo,
            flaky_lookup=lambda _sha, _branch: ("test.pytest@packages/a",),
        )
        assert [(a.pr_number, a.action) for a in res4.actions] == [
            (pr4.number, "evicted-red")
        ]

    pr5 = _open_pr(fake, repo, "feat/rerun-forge-error", outcome="failure")
    with monkeypatch.context() as mp:
        mp.setattr(
            repo.checks,
            "rerun",
            lambda _rid, **_kw: (_ for _ in ()).throw(
                ForgeError("HTTP 403", status=403)
            ),
        )
        res5 = queue_tick(
            repo,
            flaky_lookup=lambda _sha, _branch: ("test.pytest@packages/a",),
        )
        assert [(a.pr_number, a.action) for a in res5.actions] == [
            (pr5.number, "evicted-red")
        ]


def test_flagged_flaky_unit_retries_once_then_evicts_on_second_red(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Flagged flaky failure retries once, merges if green, and evicts on second red."""
    import subprocess

    from livery import git
    from livery.extensions.queue import _entry as queue_entry
    from livery.forge import Job, Run
    from livery.workshop import _proved

    fake, repo = _setup_repo()
    rerun_calls: list[int] = []
    real_rerun = repo.checks.rerun

    def _spy_rerun(rid: int, *, failed_only: bool = True) -> None:
        rerun_calls.append(rid)
        real_rerun(rid, failed_only=failed_only)

    monkeypatch.setattr(repo.checks, "rerun", _spy_rerun)

    # Case A: Flagged flaky unit fails -> retries once -> second red evicts.
    pr_flaky = _open_pr(fake, repo, "feat/flaky-twice", outcome="failure")
    pr_next = _open_pr(fake, repo, "feat/next-pr", outcome="success")
    run_id = repo.checks.runs(head_sha=pr_flaky.head_sha)[0].id

    flaky_units_for_sha = (
        "test.pytest@packages/foo/tests/test_flaky.py",
        "test.pytest@packages/foo/tests/test_flaky_2.py",
        "test.pytest@packages/foo/tests/test_flaky_3.py",
        "test.pytest@packages/foo/tests/test_flaky_4.py",
    )
    res1 = queue_tick(
        repo,
        flaky_lookup=lambda sha, _b: (
            flaky_units_for_sha if sha == pr_flaky.head_sha else ()
        ),
    )
    assert [(a.pr_number, a.action) for a in res1.actions] == [
        (pr_flaky.number, "waiting")
    ]
    assert "test.pytest@packages/foo/tests/test_flaky.py" in res1.actions[0].detail
    assert "+1 more" in res1.actions[0].detail
    assert res1.remaining == (pr_flaky.number, pr_next.number)
    assert rerun_calls == [run_id]
    # Queue label stays intact and no eviction comment was posted.
    got_waiting = repo.pr.get(pr_flaky.number)
    assert got_waiting is not None and DEFAULT_LABEL in got_waiting.labels
    assert fake.comment_bodies("acme", "demo", pr_flaky.number, kind="pr") == ()

    # While rerun is in progress -> waits without triggering another rerun.
    res_pending = queue_tick(
        repo,
        flaky_lookup=lambda _sha, _b: flaky_units_for_sha,
    )
    assert [(a.pr_number, a.action) for a in res_pending.actions] == [
        (pr_flaky.number, "waiting")
    ]
    assert rerun_calls == [run_id]

    # Second red on the same head_sha (attempt == 2) -> evicts immediately and advances!
    fake.settle("acme", "demo", pr_flaky.head_sha)
    res2 = queue_tick(
        repo,
        flaky_lookup=lambda _sha, _b: flaky_units_for_sha,
    )
    assert [(a.pr_number, a.action) for a in res2.actions] == [
        (pr_flaky.number, "evicted-red"),
        (pr_next.number, "merged"),
    ]
    assert rerun_calls == [run_id]
    got_evicted = repo.pr.get(pr_flaky.number)
    assert got_evicted is not None and DEFAULT_LABEL not in got_evicted.labels

    # Case B: Multiple runs for the same workflow & head_sha (attempt=1) also evict.
    pr_two_runs = _open_pr(fake, repo, "feat/two-runs", outcome="failure")
    with monkeypatch.context() as mp:
        mp.setattr(
            repo.checks,
            "runs",
            lambda **_kw: (
                Run(
                    id=101,
                    workflow="ci.yml",
                    head_sha=pr_two_runs.head_sha,
                    event="pull_request",
                    status="completed",
                    conclusion="failure",
                    attempt=1,
                ),
                Run(
                    id=102,
                    workflow="ci.yml",
                    head_sha=pr_two_runs.head_sha,
                    event="pull_request",
                    status="completed",
                    conclusion="failure",
                    attempt=1,
                ),
            ),
        )
        mp.setattr(
            repo.checks,
            "jobs",
            lambda _rid: (
                Job(id=1, name="gate", status="completed", conclusion="failure"),
            ),
        )
        res_two = queue_tick(
            repo,
            flaky_lookup=lambda _sha, _b: ("test.pytest@packages/foo",),
        )
        assert [(a.pr_number, a.action) for a in res_two.actions] == [
            (pr_two_runs.number, "evicted-red")
        ]

    # Case C: End-to-end with real proved store via _entry.run_queue_tick & _tasks.tick:
    # retries once, rerun settles green, next tick merges cleanly!
    bare = tmp_path / "origin.git"
    bare.mkdir()
    subprocess.run(["git", "init", "--bare", "-q", "-b", "main"], cwd=bare, check=True)
    clone = tmp_path / "work"
    subprocess.run(["git", "clone", "-q", str(bare), str(clone)], check=True)
    for args in (
        ("config", "user.name", "Test"),
        ("config", "user.email", "test@acme.test"),
        ("config", "commit.gpgsign", "false"),
    ):
        subprocess.run(["git", *args], cwd=clone, check=True)
    (clone / "workshop.toml").write_text(
        CONTRACT
        + 'extensions = ["queue"]\n'
        + '[forge]\nkind = "github"\nowner = "acme"\n',
        encoding="utf-8",
    )
    subprocess.run(["git", "add", "workshop.toml"], cwd=clone, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "seed"], cwd=clone, check=True)
    subprocess.run(["git", "push", "-q", "-u", "origin", "main"], cwd=clone, check=True)

    store = git.StateStore(
        clone,
        in_ci=True,
        identity=("tester", "tester@acme.test"),
        snapshot_variable="WORKSHOP_SNAPSHOT",
    )
    plat = _proved.Platform("ubuntu-latest", "ubuntu24:20261207.1", "3.14.6")
    pr_recover = _open_pr(fake, repo, "feat/flaky-recover", outcome="failure")
    assert (
        _proved.write_observations(
            clone,
            [
                _proved.Observation(
                    step="test.pytest",
                    target="packages/demo/tests/test_flaky.py",
                    verdict=_proved.GREEN,
                    fingerprint="f" * 64,
                    platform=plat,
                    run="50",
                    sha="0" * 40,
                    branch="main",
                    when="2026-12-07T07:00:00Z",
                ),
                _proved.Observation(
                    step="test.pytest",
                    target="packages/demo/tests/test_flaky.py",
                    verdict=_proved.RED,
                    fingerprint="f" * 64,
                    platform=plat,
                    run="51",
                    sha="0" * 40,
                    branch="main",
                    when="2026-12-07T07:05:00Z",
                ),
            ],
            base="main",
            leg="check-ubuntu-latest-3-14",
            store=store,
        )
        == ""
    )
    assert (
        _proved.write_observations(
            clone,
            [
                _proved.Observation(
                    step="test.pytest",
                    target="packages/demo/tests/test_flaky.py",
                    verdict=_proved.RED,
                    fingerprint="f" * 64,
                    platform=plat,
                    run="52",
                    sha=pr_recover.head_sha,
                    branch="feat/flaky-recover",
                    when="2026-12-07T08:00:00Z",
                ),
            ],
            base="feat/flaky-recover",
            leg="check-ubuntu-latest-3-14",
            store=store,
        )
        == ""
    )

    monkeypatch.setenv("GITHUB_REPOSITORY", "acme/demo")
    monkeypatch.setenv("FORGE_TOKEN", "pat-123")
    monkeypatch.setattr(queue_entry, "_connect_forge", lambda _k, _u, _t: fake)

    entry_res = queue_entry.run_queue_tick(clone)
    assert [(a.pr_number, a.action) for a in entry_res.actions] == [
        (pr_recover.number, "waiting")
    ]
    assert (
        "test.pytest@packages/demo/tests/test_flaky.py" in entry_res.actions[0].detail
    )

    # Rerun settles green -> fm queue.tick merges!
    fake.set_outcome("acme", "demo", pr_recover.head_sha, "success")
    fake.settle("acme", "demo", pr_recover.head_sha)
    monkeypatch.setattr(
        queue_tasks,
        "_context",
        lambda: (clone, repo, read_queue_config(clone), "main"),
    )
    queue_tasks.tick()
    merged = repo.pr.get(pr_recover.number)
    assert merged is not None and merged.merged

    # Case D: _handle_merge_refusal checks-red race retries once on flagged flaky unit.
    from livery.extensions.queue._engine import _handle_merge_refusal

    pr_race = _open_pr(fake, repo, "feat/flaky-merge-race", outcome="failure")
    race_entry = _handle_merge_refusal(
        repo,
        pr_race,
        ForgeError("HTTP 405: not all required status checks successful", status=405),
        label=DEFAULT_LABEL,
        required_context=DEFAULT_REQUIRED_CONTEXT,
        forge_kind="",
        flaky_lookup=lambda _sha, _b: ("test.pytest@packages/demo",),
    )
    assert race_entry.action == "waiting"
    assert "test.pytest@packages/demo" in race_entry.detail


def test_gate_failure_with_cancelled_shard_reruns_once_without_false_eviction(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When gate fails only because a check shard was cancelled, treat as unfinished."""
    from livery.extensions.queue._engine import _check_verdict
    from livery.forge import Job, Run

    fake, repo = _setup_repo()
    pr = _open_pr(fake, repo, "feat/macos-shard-cancelled", outcome="failure")
    real_run = repo.checks.runs(head_sha=pr.head_sha)[0]
    failed_run = Run(
        id=real_run.id,
        workflow="ci.yml",
        head_sha=pr.head_sha,
        event="pull_request",
        status="completed",
        conclusion="failure",
        attempt=1,
    )
    shard_jobs = (
        Job(id=10, name="legs", status="completed", conclusion="success"),
        Job(
            id=11,
            name="check (ubuntu-latest, 3.14, 1of2)",
            status="completed",
            conclusion="success",
        ),
        Job(
            id=12,
            name="check (macos-latest, 3.14, 3of3)",
            status="completed",
            conclusion="cancelled",
        ),
        Job(id=13, name="docs", status="completed", conclusion="success"),
        Job(id=14, name="gate", status="completed", conclusion="failure"),
    )

    active_runs: list[Run] = [failed_run]
    active_jobs: tuple[Job, ...] = shard_jobs
    rerun_calls: list[int] = []

    monkeypatch.setattr(repo.checks, "runs", lambda **_kw: tuple(active_runs))
    monkeypatch.setattr(repo.checks, "jobs", lambda _rid: active_jobs)
    monkeypatch.setattr(
        repo.checks,
        "rerun",
        lambda rid, **_kw: rerun_calls.append(rid),
    )

    # 1. Verdict is unfinished (NOT red) and names the cancelled shard.
    verdict = _check_verdict(
        repo, pr.head_sha, required_context=DEFAULT_REQUIRED_CONTEXT
    )
    assert verdict.state == "unfinished"
    assert verdict.unfinished_run == failed_run
    assert verdict.attempts == 1
    assert "check (macos-latest, 3.14, 3of3) (cancelled)" in verdict.detail

    status_before = queue_status(repo)
    assert [(s.pr_number, s.state) for s in status_before] == [(pr.number, "waiting")]
    assert "check (macos-latest, 3.14, 3of3) (cancelled)" in status_before[0].detail

    # Tick 1: triggers one bounded rerun and does NOT evict.
    res1 = queue_tick(repo)
    assert [(a.pr_number, a.action) for a in res1.actions] == [(pr.number, "waiting")]
    assert "re-running unfinished check" in res1.actions[0].detail
    assert "check (macos-latest, 3.14, 3of3) (cancelled)" in res1.actions[0].detail
    assert rerun_calls == [failed_run.id]
    assert res1.remaining == (pr.number,)
    got = repo.pr.get(pr.number)
    assert got is not None and DEFAULT_LABEL in got.labels
    assert fake.comment_bodies("acme", "demo", pr.number, kind="pr") == ()

    # 2. Second attempt still cancelled -> hits attempt cap -> held, no 2nd rerun.
    active_runs[0] = Run(
        id=failed_run.id,
        workflow="ci.yml",
        head_sha=pr.head_sha,
        event="pull_request",
        status="completed",
        conclusion="failure",
        attempt=2,
    )
    status_attempt2 = queue_status(repo)
    assert [(s.pr_number, s.state) for s in status_attempt2] == [(pr.number, "held")]
    assert "after rerun" in status_attempt2[0].detail
    res2 = queue_tick(repo)
    assert [(a.pr_number, a.action) for a in res2.actions] == [(pr.number, "held")]
    assert "after rerun" in res2.actions[0].detail
    assert rerun_calls == [failed_run.id]

    # 3. Real non-gate check job failure alongside a cancelled shard -> red & evicted.
    pr_mixed = _open_pr(fake, repo, "feat/real-failure-plus-cancel", outcome="failure")
    repo.pr.remove_label(pr.number, DEFAULT_LABEL)
    mixed_run = Run(
        id=2001,
        workflow="ci.yml",
        head_sha=pr_mixed.head_sha,
        event="pull_request",
        status="completed",
        conclusion="failure",
        attempt=1,
    )
    active_runs[0] = mixed_run
    active_jobs = (
        Job(
            id=21,
            name="check (ubuntu-latest, 3.14, 1of2)",
            status="completed",
            conclusion="failure",
        ),
        Job(
            id=22,
            name="check (macos-latest, 3.14, 3of3)",
            status="completed",
            conclusion="cancelled",
        ),
        Job(id=23, name="gate", status="completed", conclusion="failure"),
    )
    rerun_calls.clear()
    verdict_mixed = _check_verdict(
        repo, pr_mixed.head_sha, required_context=DEFAULT_REQUIRED_CONTEXT
    )
    assert verdict_mixed.state == "red"
    assert "check (ubuntu-latest, 3.14, 1of2) (failure)" in verdict_mixed.detail
    res_mixed = queue_tick(repo)
    assert [(a.pr_number, a.action) for a in res_mixed.actions] == [
        (pr_mixed.number, "evicted-red")
    ]
    assert rerun_calls == []
    got_mixed = repo.pr.get(pr_mixed.number)
    assert got_mixed is not None and DEFAULT_LABEL not in got_mixed.labels

    # 4. Gate failure alone (zero unfinished jobs, e.g. floor drop) -> red & evicted.
    pr_gate = _open_pr(fake, repo, "feat/gate-only-red", outcome="failure")
    gate_run = Run(
        id=2002,
        workflow="ci.yml",
        head_sha=pr_gate.head_sha,
        event="pull_request",
        status="completed",
        conclusion="failure",
        attempt=1,
    )
    active_runs[0] = gate_run
    active_jobs = (
        Job(
            id=31,
            name="check (ubuntu-latest, 3.14, 1of2)",
            status="completed",
            conclusion="success",
        ),
        Job(id=32, name="gate", status="completed", conclusion="failure"),
    )
    verdict_gate = _check_verdict(
        repo, pr_gate.head_sha, required_context=DEFAULT_REQUIRED_CONTEXT
    )
    assert verdict_gate.state == "red"
    assert "gate (failure)" in verdict_gate.detail
    res_gate = queue_tick(repo)
    assert [(a.pr_number, a.action) for a in res_gate.actions] == [
        (pr_gate.number, "evicted-red")
    ]
    assert rerun_calls == []


def test_queue_status_prints_degraded_banner_and_degrades_on_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from datetime import UTC, datetime, timedelta

    from livery.forge import Unsupported

    root = _workspace(tmp_path / "ws", '["queue"]')
    fake, repo = _setup_repo()
    pr1 = _open_pr(fake, repo, "feat/one", title="feat: one", queued=True)

    monkeypatch.setattr(queue_tasks, "workspace_root", lambda: root)
    monkeypatch.setattr(queue_tasks, "this_repository", lambda _r: repo)
    monkeypatch.setattr(queue_tasks, "this_forge", lambda _r: fake)

    # Active degraded runner variable prints banner at top of queue.status.
    future = (datetime.now(UTC) + timedelta(hours=3)).strftime("%Y-%m-%dT%H:%M:%SZ")
    repo.variables.set("LIVERY_SKIP_RUNNERS", f"macos-latest@{future}")
    queue_tasks.status()
    out = capsys.readouterr().out
    lines = out.strip().splitlines()
    assert f"DEGRADED: skipping macos-latest until {future}" in lines[0]
    assert f"1. PR #{pr1.number} [ready]" in out

    # Expired degraded entry prints no banner.
    past = (datetime.now(UTC) - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    repo.variables.set("LIVERY_SKIP_RUNNERS", f"macos-latest@{past}")
    queue_tasks.status()
    out_expired = capsys.readouterr().out
    assert "DEGRADED:" not in out_expired
    assert f"1. PR #{pr1.number} [ready]" in out_expired

    # Best-effort: ForgeError and Unsupported from variables.get are swallowed silently.
    for exc in (ForgeError("forbidden", status=403), Unsupported("no vars")):
        monkeypatch.setattr(
            repo.variables,
            "get",
            lambda _name, _e=exc: (_ for _ in ()).throw(_e),
        )
        queue_tasks.status()
        out_err = capsys.readouterr().out
        assert "DEGRADED:" not in out_err
        assert f"1. PR #{pr1.number} [ready]" in out_err


def test_isolated_queue_honours_workshop_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import subprocess

    from livery.extensions.queue import _entry as queue_entry
    from livery.workshop._contract import forget_contracts
    from livery.workshop._forge_config import CACHE_DIR_ENV

    cache = tmp_path / "wc-cache"
    monkeypatch.setenv(CACHE_DIR_ENV, str(cache))
    forget_contracts()

    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(
        ["git", "init", "-q", "--initial-branch=main", str(repo)], check=True
    )
    (repo / "workshop.toml").write_text(
        '[workspace]\nname = "demo"\nextensions = ["queue"]\n'
        '[forge]\nkind = "github"\nowner = "liveryhq"\n',
        encoding="utf-8",
    )

    wc_dir = cache / "LOCALHOST_50011" / "livery" / "workshop-config"
    wc_dir.mkdir(parents=True)
    (wc_dir / "config.toml").write_text(
        '[enforced.forge]\nkind = "gitea"\nowner = "livery"\n'
        'url = "http://localhost:50011"\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("GITHUB_SERVER_URL", "http://localhost:50011")
    monkeypatch.setenv("GITHUB_REPOSITORY", "livery/demo")
    monkeypatch.setenv("GITHUB_WORKSPACE", str(repo))

    data = queue_entry._read_raw_contract(repo)
    assert data["forge"] == {
        "kind": "gitea",
        "owner": "livery",
        "url": "http://localhost:50011",
    }
