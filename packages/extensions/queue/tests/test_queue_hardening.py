"""Tests for queue hardening: Q2, Q3, Q6, Q10, and prose/docs fast-lane batching."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal

import pytest

from livery import git
from livery.extensions.queue import (
    DEFAULT_BATCH_STARTUP_TIMEOUT_SECONDS,
    DEFAULT_LABEL,
    DEFAULT_URGENT_LABEL,
    BatchMember,
    BatchQueueState,
    BatchState,
    EvictionRecord,
    FakeBatchBuilder,
    GitBatchBuilder,
    GitBatchStateStore,
    MemoryBatchStateStore,
    is_prose_only_path,
    is_prose_only_paths,
    queue_tick,
)
from livery.extensions.queue import queue_status as real_queue_status
from livery.extensions.queue._batch import batch_branch_name
from livery.extensions.queue._batched import _is_batch_startup_expired, _pr_batch_lane
from livery.extensions.queue._hooks import _queue_verdict, status_render_cache
from livery.footman import Result as FootmanResult
from livery.forge import (
    ForgeError,
    Label,
    Protection,
    PullRequest,
    RepoConfig,
    Repository,
)
from livery.forge.testing import FakeForge


def _setup_repo() -> tuple[FakeForge, Repository]:
    fake = FakeForge()
    repo = fake.create_repo("acme", "demo")
    repo.configure(
        RepoConfig(
            labels=(
                Label(name=DEFAULT_LABEL, color="0e8a16", description="queued"),
                Label(name=DEFAULT_URGENT_LABEL, color="d93f0b", description="urgent"),
            ),
        )
    )
    fake.set_protection(
        "acme",
        "demo",
        "main",
        Protection(required_contexts=("gate",), block_on_outdated=False),
    )
    return fake, repo


def _open_pr(
    fake: FakeForge,
    repo: Repository,
    branch: str,
    *,
    outcome: Literal["success", "failure", "hang"] = "success",
    settle: bool = True,
    label: str = DEFAULT_LABEL,
) -> PullRequest:
    sha = fake.push("acme", "demo", branch, outcome=outcome)
    if settle:
        fake.settle("acme", "demo", sha)
    pr = repo.pr.open(branch, "main", f"feat: {branch}", "")
    if label:
        repo.pr.add_labels(pr.number, (label,))
    got = repo.pr.get(pr.number)
    assert got is not None
    return got


def _init_git_pair(tmp_path: Path) -> tuple[Path, Path]:
    tmp_path.mkdir(parents=True, exist_ok=True)
    bare = tmp_path / "origin.git"
    work = tmp_path / "work"
    git.run(tmp_path, "init", "--bare", "-b", "main", str(bare))
    git.run(tmp_path, "init", "-b", "main", str(work))
    git.run(work, "config", "user.name", "Test")
    git.run(work, "config", "user.email", "test@example.invalid")
    git.run(work, "config", "commit.gpgsign", "false")
    git.run(work, "remote", "add", "origin", str(bare))
    (work / "README.md").write_text("# demo\n", encoding="utf-8")
    git.run(work, "add", "README.md")
    git.run(work, "commit", "-m", "chore: initial")
    git.run(work, "push", "-u", "origin", "main")
    return bare, work


def _commit_branch(work: Path, branch: str, files: dict[str, str]) -> str:
    git.run(work, "checkout", "-B", branch, "main")
    for rel, content in files.items():
        dest = work / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(content, encoding="utf-8")
        git.run(work, "add", rel)
    git.run(work, "commit", "-m", f"change {branch}")
    sha = git.head_sha(work)
    git.run(work, "push", "-f", "origin", f"{branch}:refs/heads/{branch}")
    git.run(work, "checkout", "main")
    return sha


def test_prose_fast_lane_classifier_and_heterogeneous_batch_isolation(
    tmp_path: Path,
) -> None:
    """Pure notes/docs/*.md PRs batch together and never mix with code/manifest PRs."""
    # 1. Unit assertions on path classifier.
    assert not is_prose_only_path("")
    assert not is_prose_only_paths(())
    assert is_prose_only_paths(
        (
            "notes/20261231-plan.md",
            "docs/guide.rst",
            "README.md",
            "packages/git/docs/store.md",
        )
    )
    assert not is_prose_only_paths(
        ("notes/plan.md", "packages/git/src/livery/git/_store.py")
    )
    assert not is_prose_only_paths(("docs/gen.py",))
    assert not is_prose_only_paths(("README.md", "pyproject.toml"))
    assert not is_prose_only_paths(("README.md", "workshop.toml"))
    assert not is_prose_only_paths(("README.md", ".workshop-rendered"))

    # 2. Prose PRs at head batch together and stop before code PR (zero settle wait).
    fake, repo = _setup_repo()
    d1 = _open_pr(fake, repo, "docs/note-1")
    d2 = _open_pr(fake, repo, "docs/note-2")
    c3 = _open_pr(fake, repo, "feat/rust-native")
    d4 = _open_pr(fake, repo, "docs/note-4")

    sleeps: list[float] = []
    builder = FakeBatchBuilder(
        behind_prs=(d1.number, d2.number, c3.number, d4.number),
        pr_paths={
            d1.number: ("notes/20261231-fast.md",),
            d2.number: ("docs/overview.md", "README.md"),
            c3.number: ("packages/rust/os/src/lib.rs", "Cargo.toml"),
            d4.number: ("notes/after.md",),
        },
    )
    store = MemoryBatchStateStore()
    res1 = queue_tick(
        repo,
        mode="batched",
        batch_window_seconds=10,
        sleep=sleeps.append,
        builder=builder,
        state_store=store,
    )
    assert res1.actions[0].action == "waiting"
    # Stopped at c3 lane boundary -> zero settle sleep, pure prose batch [d1, d2]!
    assert sleeps == []
    assert [m.number for m in store.state.slots[0].members] == [d1.number, d2.number]

    # Settle prose batch green -> lands [d1, d2].
    slot1 = store.state.slots[0]
    fake.push("acme", "demo", slot1.branch, sha=slot1.tip_sha, outcome="success")
    fake.settle("acme", "demo", slot1.tip_sha)
    res_land = queue_tick(
        repo,
        mode="batched",
        batch_window_seconds=10,
        sleep=sleeps.append,
        builder=builder,
        state_store=store,
    )
    assert [a.pr_number for a in res_land.actions if a.action == "merged"] == [
        d1.number,
        d2.number,
    ]

    # 3. Code PR at head [c3, d4]: d4 (prose) does NOT merge into c3's code batch!
    res2 = queue_tick(
        repo,
        mode="batched",
        batch_window_seconds=10,
        sleep=sleeps.append,
        builder=builder,
        state_store=store,
    )
    assert res2.actions[0].action == "waiting"
    assert sleeps == []
    assert [m.number for m in store.state.slots[0].members] == [c3.number]

    # 4. Speculative mode: Slot 1 has [c3] (code), Slot 2 opens [d4] (prose) separately!
    store_spec = MemoryBatchStateStore()
    fake_s, repo_s = _setup_repo()
    cs1 = _open_pr(fake_s, repo_s, "feat/code-1")
    ds2 = _open_pr(fake_s, repo_s, "docs/prose-2")
    ds3 = _open_pr(fake_s, repo_s, "docs/prose-3")
    cs4 = _open_pr(fake_s, repo_s, "feat/code-4")
    builder_s = FakeBatchBuilder(
        behind_prs=(cs1.number, ds2.number, ds3.number, cs4.number),
        pr_paths={
            cs1.number: ("packages/forge/src/livery/forge/_http.py",),
            ds2.number: ("notes/a.md",),
            ds3.number: ("docs/b.md",),
            cs4.number: ("packages/forge/src/livery/forge/_github.py",),
        },
    )
    queue_tick(
        repo_s,
        mode="speculative",
        max_speculative=2,
        batch_window_seconds=0,
        builder=builder_s,
        state_store=store_spec,
    )
    assert len(store_spec.state.slots) == 2
    assert [m.number for m in store_spec.state.slots[0].members] == [cs1.number]
    assert [m.number for m in store_spec.state.slots[1].members] == [
        ds2.number,
        ds3.number,
    ]

    # 5. Real GitBatchBuilder changed_paths & _pr_batch_lane fallback via root checkout.
    _bare, work = _init_git_pair(tmp_path / "git-lanes")
    base_sha = git.head_sha(work)
    prose_sha = _commit_branch(work, "docs/real-note", {"notes/real.md": "# note\n"})
    code_sha = _commit_branch(work, "feat/real-code", {"src/app.py": "x = 1\n"})
    fake_g, repo_g = _setup_repo()
    fake_g.push("acme", "demo", "main", sha=base_sha, outcome="success")
    fake_g.settle("acme", "demo", base_sha)
    fake_g.push("acme", "demo", "docs/real-note", sha=prose_sha, outcome="success")
    fake_g.settle("acme", "demo", prose_sha)
    pr_prose = repo_g.pr.open("docs/real-note", "main", "docs: note", "")
    fake_g.push("acme", "demo", "feat/real-code", sha=code_sha, outcome="success")
    fake_g.settle("acme", "demo", code_sha)
    pr_code = repo_g.pr.open("feat/real-code", "main", "feat: code", "")

    gb = GitBatchBuilder(work)
    assert gb.changed_paths("", pr_prose) is None
    assert gb.changed_paths("0" * 40, pr_prose) is None
    missing_head_pr = PullRequest(
        number=99,
        title="missing",
        body="",
        state="open",
        merged=False,
        head_branch="missing-br",
        head_sha="f" * 40,
        base_branch="main",
    )
    assert gb.changed_paths(base_sha, missing_head_pr) is None
    assert (
        _pr_batch_lane(repo_g, pr_prose, base_sha=base_sha, builder=None, root=work)
        == "prose"
    )
    assert (
        _pr_batch_lane(repo_g, pr_code, base_sha=base_sha, builder=None, root=work)
        == "code"
    )


def test_q6_stuck_batch_startup_expiry_resynthesizes_when_ci_never_starts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A pushed batch whose CI workflow never starts expires after startup window."""
    fake, repo = _setup_repo()
    pr1 = _open_pr(fake, repo, "feat/q6-1")
    pr2 = _open_pr(fake, repo, "feat/q6-2")
    base_sha = repo.branch_sha("main") or ""

    old_stamp = (
        datetime.now(UTC)
        - timedelta(seconds=DEFAULT_BATCH_STARTUP_TIMEOUT_SECONDS + 30)
    ).isoformat(timespec="seconds")
    naive_old_stamp = (
        (
            datetime.now(UTC)
            - timedelta(seconds=DEFAULT_BATCH_STARTUP_TIMEOUT_SECONDS + 30)
        )
        .replace(tzinfo=None)
        .isoformat(timespec="seconds")
    )

    stuck_slot = BatchState(
        batch_id="dead00000001",
        branch=batch_branch_name("dead00000001"),
        base_sha=base_sha,
        tip_sha="9" * 40,
        status="running",
        members=(
            BatchMember(pr1.number, pr1.head_sha, pr1.head_branch, pr1.title, pr1.body),
            BatchMember(pr2.number, pr2.head_sha, pr2.head_branch, pr2.title, pr2.body),
        ),
        created_at=old_stamp,
        pushed=True,
    )

    # Edge cases: unpushed, malformed, young, naive, ForgeError, and queued run.
    assert (
        _is_batch_startup_expired(
            repo, BatchState(**{**stuck_slot.__dict__, "pushed": False})
        )
        == ""
    )
    assert (
        _is_batch_startup_expired(
            repo, BatchState(**{**stuck_slot.__dict__, "created_at": "bad"})
        )
        == ""
    )
    young_stamp = datetime.now(UTC).isoformat(timespec="seconds")
    assert (
        _is_batch_startup_expired(
            repo, BatchState(**{**stuck_slot.__dict__, "created_at": young_stamp})
        )
        == ""
    )
    assert "never started" in _is_batch_startup_expired(
        repo, BatchState(**{**stuck_slot.__dict__, "created_at": naive_old_stamp})
    )

    # If a workflow run IS queued (even not started yet), it is NOT expired!
    queued_tip = fake.push("acme", "demo", "livery-queue/batch-queued", outcome="hang")
    queued_slot = BatchState(**{**stuck_slot.__dict__, "tip_sha": queued_tip})
    assert _is_batch_startup_expired(repo, queued_slot) == ""

    # If forge checks API raises ForgeError transiently, fail safe (do not expire).
    with monkeypatch.context() as mp:
        mp.setattr(
            repo.checks,
            "runs",
            lambda **_kw: (_ for _ in ()).throw(ForgeError("503", status=503)),
        )
        assert _is_batch_startup_expired(repo, stuck_slot) == ""

    # In queue_tick: stuck_slot expires, deletes branch, and launches a fresh batch!
    builder = FakeBatchBuilder(behind_prs=(pr1.number, pr2.number))
    store = MemoryBatchStateStore(BatchQueueState(slots=(stuck_slot,)))
    res = queue_tick(
        repo,
        mode="batched",
        batch_window_seconds=0,
        builder=builder,
        state_store=store,
    )
    assert stuck_slot.branch in builder.deleted_branches
    assert len(builder.pushed_branches) == 1
    assert len(store.state.slots) == 1
    assert store.state.slots[0].created_at > old_stamp
    assert res.actions[0].action == "waiting"

    # Speculative downstream stuck slot also expires while lead slot continues running.
    lead_slot = BatchState(
        batch_id="lead00000001",
        branch="livery-queue/batch-lead00000001",
        base_sha=base_sha,
        tip_sha=queued_tip,
        status="running",
        members=(
            BatchMember(pr1.number, pr1.head_sha, pr1.head_branch, pr1.title, pr1.body),
        ),
        created_at=young_stamp,
        pushed=True,
    )
    stuck_spec = BatchState(
        batch_id="spec00000002",
        branch="livery-queue/batch-spec00000002",
        base_sha=queued_tip,
        tip_sha="8" * 40,
        status="running",
        members=(
            BatchMember(pr2.number, pr2.head_sha, pr2.head_branch, pr2.title, pr2.body),
        ),
        created_at=old_stamp,
        pushed=True,
    )
    builder_spec = FakeBatchBuilder(behind_prs=(pr1.number, pr2.number))
    store_spec = MemoryBatchStateStore(BatchQueueState(slots=(lead_slot, stuck_spec)))
    queue_tick(
        repo,
        mode="speculative",
        max_speculative=2,
        batch_window_seconds=0,
        builder=builder_spec,
        state_store=store_spec,
    )
    assert "livery-queue/batch-spec00000002" in builder_spec.deleted_branches
    assert len(store_spec.state.slots) == 2
    assert store_spec.state.slots[1].created_at >= young_stamp


def test_q2_resumed_landing_batch_rechecks_queue_label_and_staleness() -> None:
    """Resumed landing batch skips remaining PRs whose queue label was removed."""
    fake, repo = _setup_repo()
    pr1 = _open_pr(fake, repo, "feat/q2-1")
    pr2 = _open_pr(fake, repo, "feat/q2-2")

    # M_1 merged before restart, and user removed ci:queued on M_2.
    repo.pr.merge_now(pr1.number, title=pr1.title, message=pr1.body)
    post_m1_main = repo.branch_sha("main") or ""
    repo.pr.remove_label(pr2.number, DEFAULT_LABEL)

    dispatches: list[tuple[str, str]] = []
    orig_dispatch = repo.checks.dispatch

    def _record_dispatch(
        wf: str, *, ref: str, inputs: dict[str, str] | None = None
    ) -> None:
        dispatches.append((wf, ref))
        orig_dispatch(wf, ref=ref, inputs=inputs)

    object.__setattr__(repo.checks, "dispatch", _record_dispatch)

    resumed_slot = BatchState(
        batch_id="cafe00000002",
        branch=batch_branch_name("cafe00000002"),
        base_sha=post_m1_main,
        tip_sha="4" * 40,
        status="landing",
        members=(
            BatchMember(pr1.number, pr1.head_sha, pr1.head_branch, pr1.title, pr1.body),
            BatchMember(pr2.number, pr2.head_sha, pr2.head_branch, pr2.title, pr2.body),
        ),
    )
    store = MemoryBatchStateStore(BatchQueueState(slots=(resumed_slot,)))
    res = queue_tick(
        repo,
        mode="batched",
        batch_window_seconds=0,
        builder=FakeBatchBuilder(),
        state_store=store,
    )

    # M_2 was not merged, main CI was dispatched because M_1 landed, and slot cleared!
    got2 = repo.pr.get(pr2.number)
    assert got2 is not None and not got2.merged
    assert store.state.slots == ()
    assert ("ci.yml", "main") in dispatches
    assert res.actions[0].pr_number == pr2.number
    assert res.actions[0].action == "waiting"
    assert "left the queue" in res.actions[0].detail

    # Also cover ghost missing PR in resumed landing batch.
    ghost_landing = BatchState(
        batch_id="cafe00000003",
        branch=batch_branch_name("cafe00000003"),
        base_sha=post_m1_main,
        tip_sha="3" * 40,
        status="landing",
        members=(BatchMember(9999, "a" * 40, "feat/ghost", "feat: ghost", ""),),
    )
    store_ghost = MemoryBatchStateStore(BatchQueueState(slots=(ghost_landing,)))
    res_ghost = queue_tick(
        repo,
        mode="batched",
        batch_window_seconds=0,
        builder=FakeBatchBuilder(),
        state_store=store_ghost,
    )
    assert res_ghost.actions[0].action == "waiting"
    assert "left the queue" in res_ghost.actions[0].detail


def test_q3_git_fetch_failure_never_evicts_healthy_pr_as_merge_conflict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Transient git fetch error raises GitError in synthesize and defers cleanly."""
    bare, work = _init_git_pair(tmp_path / "q3-repo")
    pr_sha = _commit_branch(work, "feat/healthy", {"healthy.txt": "clean\n"})

    # Fresh single-branch clone of main does NOT have pr_sha locally yet.
    runner_clone = tmp_path / "runner-clone"
    git.run(
        tmp_path,
        "clone",
        "--no-local",
        "--single-branch",
        "--branch",
        "main",
        str(bare),
        str(runner_clone),
    )
    base_sha = git.head_sha(runner_clone)

    fake, repo = _setup_repo()
    fake.push("acme", "demo", "main", sha=base_sha, outcome="success")
    fake.settle("acme", "demo", base_sha)
    fake.push("acme", "demo", "feat/healthy", sha=pr_sha, outcome="success")
    fake.settle("acme", "demo", pr_sha)
    pr = repo.pr.open("feat/healthy", "main", "feat: healthy", "")
    repo.pr.add_labels(pr.number, (DEFAULT_LABEL,))
    pr = repo.pr.get(pr.number)  # type: ignore[assignment]
    assert pr is not None

    real_call = git.call

    def _fail_fetch(root: Path, *args: str, **kwargs: Any) -> Any:
        if args and args[0] == "fetch":
            return FootmanResult(
                128, stdout="", stderr="fatal: unable to access remote: 503"
            )
        return real_call(root, *args, **kwargs)

    monkeypatch.setattr(git, "call", _fail_fetch)

    gb = GitBatchBuilder(runner_clone)
    assert gb.is_up_to_date(base_sha, pr) is False
    with pytest.raises(git.GitError, match="503"):
        gb.synthesize(
            base_sha,
            (BatchMember(pr.number, pr.head_sha, pr.head_branch, pr.title, pr.body),),
            head_ref=lambda _n: "refs/heads/feat/healthy",
        )

    # Exercise changed_paths when diff fails and _require_commit empty-stderr fallback.
    monkeypatch.setattr(
        git,
        "call",
        lambda root, *args, **kw: (
            FootmanResult(128, stdout="", stderr="")
            if args and args[0] == "fetch"
            else real_call(root, *args, **kw)
        ),
    )

    def _no_diff(*_args: Any, **_kwargs: Any) -> tuple[str, ...]:
        raise git.GitError("git diff exited 128")

    monkeypatch.setattr(git, "paths_between", _no_diff)
    assert gb.changed_paths(base_sha, pr) is None
    assert gb.changed_paths(base_sha, replace(pr, head_sha=base_sha)) is None
    with pytest.raises(git.GitError, match="exited 128"):
        gb._require_commit("1" * 40, ref="refs/heads/feat/healthy")

    # Exercise SHA-fallback branches in _ensure_commit and _require_commit when a ref
    # fetch exits 0 without bringing the target SHA, and when SHA fetch succeeds
    # vs returns 0 without bringing the object.
    def _ref_miss_sha_hit(root: Path, *args: str, **kw: Any) -> Any:
        if args and args[0] == "fetch":
            target = args[-1]
            if target.startswith("refs/"):
                return FootmanResult(0, stdout="", stderr="")
            if target == "2" * 40:
                return FootmanResult(0, stdout="", stderr="")
            return real_call(
                root, "fetch", "--no-tags", str(bare), "refs/heads/feat/healthy"
            )
        return real_call(root, *args, **kw)

    sha_probe_clone = tmp_path / "sha-probe-clone"
    git.run(
        tmp_path,
        "clone",
        "--no-local",
        "--single-branch",
        "--branch",
        "main",
        str(bare),
        str(sha_probe_clone),
    )
    gb_sha = GitBatchBuilder(sha_probe_clone)
    monkeypatch.setattr(git, "call", _ref_miss_sha_hit)
    with pytest.raises(git.GitError, match="missing after fetch"):
        gb_sha._require_commit("2" * 40, ref="refs/heads/moved")
    assert gb_sha._ensure_commit(pr_sha, ref="") is True

    sha_req_clone = tmp_path / "sha-req-clone"
    git.run(
        tmp_path,
        "clone",
        "--no-local",
        "--single-branch",
        "--branch",
        "main",
        str(bare),
        str(sha_req_clone),
    )
    gb_req = GitBatchBuilder(sha_req_clone)
    gb_req._require_commit(pr_sha, ref="refs/heads/moved")
    assert gb_req._has_object(pr_sha)

    # Restore fetch outage mock for queue_tick assertions below.
    monkeypatch.setattr(git, "call", _fail_fetch)

    # Running queue_tick during the fetch outage keeps PR queued and NEVER evicts it!
    store = MemoryBatchStateStore()
    res = queue_tick(
        repo,
        mode="batched",
        batch_window_seconds=0,
        builder=gb,
        state_store=store,
    )
    assert len(res.actions) == 1
    assert res.actions[0].action == "waiting"
    assert "transient git fetch error" in res.actions[0].detail
    still_open = repo.pr.get(pr.number)
    assert still_open is not None
    assert DEFAULT_LABEL in still_open.labels
    assert fake.comment_bodies("acme", "demo", pr.number, kind="pr") == ()

    # Speculative downstream slot on transient fetch error stops quietly.
    lead_tip = fake.push("acme", "demo", "livery-queue/batch-q3lead", outcome="hang")
    pr_other = _open_pr(fake, repo, "feat/q3-lead")
    lead_slot_real = BatchState(
        batch_id="q3lead",
        branch="livery-queue/batch-q3lead",
        base_sha=base_sha,
        tip_sha=lead_tip,
        status="running",
        members=(
            BatchMember(
                pr_other.number,
                pr_other.head_sha,
                pr_other.head_branch,
                pr_other.title,
            ),
        ),
    )
    store_spec = MemoryBatchStateStore(BatchQueueState(slots=(lead_slot_real,)))
    res_spec = queue_tick(
        repo,
        mode="speculative",
        max_speculative=2,
        batch_window_seconds=0,
        builder=gb,
        state_store=store_spec,
    )
    assert res_spec.actions[0].action == "waiting"
    assert DEFAULT_LABEL in (repo.pr.get(pr.number) or pr).labels


def test_q10_status_verdict_computes_queue_status_once_per_board_render(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Board render with multiple queued and evicted PRs calls queue_status() once."""
    _bare, work = _init_git_pair(tmp_path / "q10-board")
    (work / "workshop.toml").write_text(
        '[workspace]\nname = "demo"\nextensions = ["queue"]\n\n'
        '[queue]\nmode = "batched"\n',
        encoding="utf-8",
    )
    fake, repo = _setup_repo()
    q1 = _open_pr(fake, repo, "feat/q1")
    q2 = _open_pr(fake, repo, "feat/q2")
    q3 = _open_pr(fake, repo, "feat/q3", label=DEFAULT_URGENT_LABEL)
    ev = _open_pr(fake, repo, "feat/evicted", label="")
    plain = _open_pr(fake, repo, "feat/plain", label="")

    GitBatchStateStore(work).write(
        BatchQueueState(
            evictions=(
                EvictionRecord(
                    pr_number=ev.number,
                    head_sha=ev.head_sha,
                    action="evicted-red",
                    reason="ci.yml: linux (failure)",
                ),
            )
        )
    )

    import livery.extensions.queue._hooks as hooks_mod

    status_calls = 0
    store_reads = 0
    real_store_read = GitBatchStateStore.read

    def _counted_status(*args: Any, **kwargs: Any) -> Any:
        nonlocal status_calls
        status_calls += 1
        return real_queue_status(*args, **kwargs)

    def _counted_read(self: GitBatchStateStore) -> BatchQueueState:
        nonlocal store_reads
        store_reads += 1
        return real_store_read(self)

    monkeypatch.setattr(hooks_mod, "queue_status", _counted_status)
    monkeypatch.setattr(GitBatchStateStore, "read", _counted_read)

    with status_render_cache():
        v_ev = _queue_verdict(repo, work, ev)
        v_plain = _queue_verdict(repo, work, plain)
        v1 = _queue_verdict(repo, work, q1)
        v2 = _queue_verdict(repo, work, q2)
        v3 = _queue_verdict(repo, work, q3)

    assert v_ev is not None and v_ev.state == "ci-failed"
    assert v_plain is None
    assert v1 is not None and v1.state == "queued (#2)"
    assert v2 is not None and v2.state == "queued (#3)"
    assert v3 is not None and v3.state == "queued (#1, urgent)"
    # 5 open PRs evaluated -> 1 queue_status() call and 1 GitBatchStateStore.read()!
    assert status_calls == 1
    assert store_reads == 1

    # Querying the SAME PR again (e.g. next watch poll) automatically refreshes!
    with status_render_cache():
        _ = _queue_verdict(repo, work, q1)
        _ = _queue_verdict(repo, work, q1)
    assert status_calls == 3

    # Full `collect_board` integration: `fm status` board render automatically
    # computes `queue_status()` once across all queued and evicted PR rows!
    from livery.extensions.workflow._board import collect_board

    status_calls = 0
    store_reads = 0
    rows, _note = collect_board(work, repo=repo)
    queued_rows = [r for r in rows if r.state.startswith("queued (")]
    assert len(queued_rows) == 3
    assert status_calls == 1
    assert store_reads == 1

    # A second `collect_board` call gets a fresh `seen_pr_numbers` set and refreshes.
    rows2, _note2 = collect_board(work, repo=repo)
    assert len([r for r in rows2 if r.state.startswith("queued (")]) == 3
    assert status_calls == 2
