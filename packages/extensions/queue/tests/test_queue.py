"""Tests for the serial merge queue extension: state machine, verbs, and conformance."""

from __future__ import annotations

import contextlib
from collections.abc import Iterator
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
    RepoConfig,
    Repository,
)
from livery.forge.testing import FakeForge
from livery.workshop import _extensions as extensions
from livery.workshop import _points as points
from livery.workshop import _steps as registry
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
    assert queue_pkg.__version__ == "0.0.1"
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

    # queue.add with default current branch PR, and explicit #number.
    queue_tasks.add()
    assert f"queued PR #{pr1.number}" in capsys.readouterr().out
    queue_tasks.add(f"#{pr2.number}")
    assert f"queued PR #{pr2.number}" in capsys.readouterr().out

    # queue.status lists both FIFO.
    queue_tasks.status()
    status_out = capsys.readouterr().out
    assert f"1. PR #{pr1.number} [ready]" in status_out
    assert f"2. PR #{pr2.number} [ready]" in status_out

    # queue.drop removes label from PR #2.
    queue_tasks.drop(str(pr2.number))
    assert f"dropped PR #{pr2.number}" in capsys.readouterr().out
    got2 = repo.pr.get(pr2.number)
    assert got2 is not None and DEFAULT_LABEL not in got2.labels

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
