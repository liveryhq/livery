"""Regression tests for queue fast-paths, bisect, preemption, and API budget."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Literal

from livery import git
from livery.extensions.queue import (
    DEFAULT_LABEL,
    DEFAULT_URGENT_LABEL,
    BatchMember,
    BatchQueueState,
    FakeBatchBuilder,
    GitBatchBuilder,
    MemoryBatchStateStore,
    RedTreeRecord,
    SynthesizedBatch,
    queue_status,
    queue_tick,
)
from livery.extensions.queue._hooks import _queue_verdict
from livery.forge import (
    ForgeError,
    Label,
    Protection,
    PullRequest,
    RepoConfig,
    Repository,
)
from livery.forge.testing import FakeForge
from livery.workshop import EVERY_RUNNER_LABEL, _legs, _proved, state_store


def _patch(obj: object, name: str, value: object) -> None:
    """Dynamically patch a forge fake method cleanly under strict typecheckers."""
    setattr(obj, name, value)


def _pr(repo: Repository, number: int) -> PullRequest:
    """Fetch PR *number* from *repo*, asserting it exists."""
    found = repo.pr.get(number)
    assert found is not None
    return found


def _setup_repo(
    *,
    strict: bool = False,
    required_approvals: int = 0,
    extra_contexts: tuple[str, ...] = (),
) -> tuple[FakeForge, Repository]:
    fake = FakeForge()
    repo = fake.create_repo("acme", "demo")
    repo.configure(
        RepoConfig(
            labels=(
                Label(name=DEFAULT_LABEL, color="0e8a16", description="queued"),
                Label(name=DEFAULT_URGENT_LABEL, color="d93f0b", description="urgent"),
                Label(name=EVERY_RUNNER_LABEL, color="0052cc", description="all"),
            ),
        )
    )
    fake.set_protection(
        "acme",
        "demo",
        "main",
        Protection(
            required_contexts=("gate", *extra_contexts),
            block_on_outdated=strict,
            required_approvals=required_approvals,
            block_on_rejected=required_approvals > 0,
        ),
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
    extra_labels: tuple[str, ...] = (),
    approve_by: str = "",
) -> PullRequest:
    sha = fake.push("acme", "demo", branch, outcome=outcome)
    if settle:
        fake.settle("acme", "demo", sha)
    pr = repo.pr.open(branch, base, title or f"feat: {branch}", body)
    labels = tuple(dict.fromkeys((*((label,) if queued else ()), *extra_labels)))
    if labels:
        repo.pr.add_labels(pr.number, labels)
    if approve_by:
        fake.review("acme", "demo", pr.number, approve_by, "approved")
    return _pr(repo, pr.number)


def _push_batch_to_fake(
    fake: FakeForge,
    *,
    outcome_for: Callable[[tuple[int, ...]], Literal["success", "failure", "hang"]],
    settle_for: Callable[[tuple[int, ...]], bool] | None = None,
    settle: bool = True,
) -> Callable[[str, str, tuple[BatchMember, ...]], str]:
    def _on_push(branch: str, _tip: str, members: tuple[BatchMember, ...]) -> str:
        ids = tuple(m.number for m in members)
        outcome = outcome_for(ids)
        sha = fake.push("acme", "demo", branch, outcome=outcome)
        should_settle = settle if settle_for is None else settle_for(ids)
        if should_settle:
            fake.settle("acme", "demo", sha)
        return sha

    return _on_push


def _init_real_workspace(tmp_path: Path) -> tuple[Path, git.StateStore]:
    """Create a real bare+clone git workspace with multi-runner workshop.toml."""
    bare = tmp_path / "origin.git"
    bare.mkdir()
    git.run(bare, "init", "--bare", "-b", "main")

    work = tmp_path / "work"
    work.mkdir()
    git.run(work, "init", "-b", "main")
    git.run(work, "config", "user.name", "Test Bot")
    git.run(work, "config", "user.email", "test@livery.invalid")
    git.run(work, "config", "commit.gpgsign", "false")
    git.run(work, "remote", "add", "origin", str(bare))

    (work / "workshop.toml").write_text(
        "[workspace]\n"
        'name = "demo"\n'
        'extensions = ["queue"]\n\n'
        "[forge]\n"
        'kind = "github"\n'
        'owner = "acme"\n\n'
        "[ci]\n"
        'runners = ["ubuntu-latest", "windows-latest"]\n'
        'python-versions = ["3.14"]\n',
        encoding="utf-8",
    )
    (work / "README.md").write_text("seed\n", encoding="utf-8")
    git.run(work, "add", ".")
    git.run(work, "commit", "-q", "-m", "chore: seed")
    git.run(work, "push", "-q", "-u", "origin", "main")
    ci_store = replace(state_store(work), in_ci=True)
    return work, ci_store


def _commit_on_branch(
    work: Path, branch: str, base_ref: str, files: dict[str, str]
) -> str:
    """Create *branch* off *base_ref*, commit *files*, push to origin, return SHA."""
    git.run(work, "checkout", "-q", "-B", branch, base_ref)
    for rel, content in files.items():
        target = work / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        git.run(work, "add", rel)
    git.run(work, "commit", "-q", "-m", f"feat: {branch}")
    sha = git.head_sha(work)
    git.run(work, "push", "-q", "-u", "origin", branch)
    git.run(work, "checkout", "-q", "main")
    return sha


# --- 1. Acceptance (a): proved/trees fast-path in serial, batched, speculative ---


def test_serial_proved_tree_fast_path_and_refusals(tmp_path: Path) -> None:
    """Serial mode merges behind PR immediately when synthesized tree is proved."""
    # Refusal first: review-held behind PR with proved tree does NOT bypass approval.
    fake_held, repo_held = _setup_repo(required_approvals=1)
    pr_held = _open_pr(fake_held, repo_held, "feat/held")
    fake_held.push("acme", "demo", "main")
    updated_calls: list[int] = []
    orig_update = repo_held.pr.update_branch

    def _track_update(num: int) -> None:
        updated_calls.append(num)
        orig_update(num)

    _patch(repo_held.pr, "update_branch", _track_update)
    builder_held = FakeBatchBuilder()
    res_held = queue_tick(
        repo_held,
        mode="serial",
        builder=builder_held,
        tree_proved=lambda _tree: True,
    )
    assert [(a.pr_number, a.action) for a in res_held.actions] == [
        (pr_held.number, "updated")
    ]
    assert updated_calls == [pr_held.number]

    # Refusal: base conflict during synthesis evicts conflict immediately.
    fake_conf, repo_conf = _setup_repo()
    pr_conf = _open_pr(fake_conf, repo_conf, "feat/conf")
    fake_conf.push("acme", "demo", "main")
    res_conf = queue_tick(
        repo_conf,
        mode="serial",
        builder=FakeBatchBuilder(base_conflicts=(pr_conf.number,)),
        tree_proved=lambda _tree: True,
    )
    assert [(a.pr_number, a.action) for a in res_conf.actions] == [
        (pr_conf.number, "evicted-conflict")
    ]

    # Refusal: unproved tree, synthesis GitError, or merge_now refusal fall back.
    fake_fb, repo_fb = _setup_repo()
    pr_fb = _open_pr(fake_fb, repo_fb, "feat/fb")
    fake_fb.push("acme", "demo", "main")
    fb_res = queue_tick(
        repo_fb,
        mode="serial",
        builder=FakeBatchBuilder(),
        tree_proved=lambda _tree: False,
    )
    assert [(a.pr_number, a.action) for a in fb_res.actions] == [
        (pr_fb.number, "updated")
    ]

    fake_err, repo_err = _setup_repo()
    pr_err = _open_pr(fake_err, repo_err, "feat/err")
    fake_err.push("acme", "demo", "main")
    err_builder = FakeBatchBuilder()

    def _raise_git_error(*_args: object, **_kwargs: object) -> object:
        raise git.GitError("boom")

    _patch(err_builder, "synthesize", _raise_git_error)
    err_res = queue_tick(
        repo_err,
        mode="serial",
        builder=err_builder,
        tree_proved=lambda _tree: True,
    )
    assert [(a.pr_number, a.action) for a in err_res.actions] == [
        (pr_err.number, "updated")
    ]

    fake_ref, repo_ref = _setup_repo()
    pr_ref = _open_pr(fake_ref, repo_ref, "feat/refuse")
    fake_ref.push("acme", "demo", "main")

    def _raise_merge_refusal(*_args: object, **_kwargs: object) -> None:
        raise ForgeError("branch is behind")

    _patch(repo_ref.pr, "merge_now", _raise_merge_refusal)
    ref_res = queue_tick(
        repo_ref,
        mode="serial",
        builder=FakeBatchBuilder(),
        tree_proved=lambda _tree: True,
    )
    assert ref_res.actions[0].pr_number == pr_ref.number
    assert ref_res.actions[0].action in ("updated", "waiting", "held")

    # Happy path with real git proved/trees: behind PR merges without update_branch!
    work, ci_store = _init_real_workspace(tmp_path)
    main_base = git.head_sha(work)
    pr_sha = _commit_on_branch(work, "feat/a", main_base, {"a.txt": "alpha\n"})
    main_next = _commit_on_branch(work, "main", main_base, {"b.txt": "beta\n"})
    git.run(work, "push", "-q", "origin", "main")

    # Synthesize real merged tree and verify unproved/degraded fail closed first.
    git_builder = GitBatchBuilder(work)
    synth = git_builder.synthesize(
        main_next,
        (BatchMember(number=1, head_sha=pr_sha, branch="feat/a", title="feat: a"),),
    )
    assert isinstance(synth, SynthesizedBatch)
    merged_tree = synth.members[0].expected_tree

    fake, repo = _setup_repo()
    pr1 = _open_pr(fake, repo, "feat/a")
    fake.push("acme", "demo", "main")
    _patch(repo, "branch_sha", lambda _b: main_next)
    _patch(repo.pr, "head_ref", lambda _n: "refs/heads/feat/a")
    # Point PR #1 head_sha in FakeForge to the real git commit SHA for GitBatchBuilder.
    orig_list = repo.pr.list

    def _list_override(
        state: Literal["open", "closed", "all"] = "open",
    ) -> tuple[PullRequest, ...]:
        return tuple(
            replace(p, head_sha=pr_sha) if p.number == pr1.number else p
            for p in orig_list(state=state)
        )

    _patch(repo.pr, "list", _list_override)
    orig_status = repo.checks.status
    _patch(
        repo.checks,
        "status",
        lambda sha: orig_status(pr1.head_sha) if sha == pr_sha else orig_status(sha),
    )
    orig_runs = repo.checks.runs
    _patch(
        repo.checks,
        "runs",
        lambda **kw: orig_runs(
            **{
                **kw,
                "head_sha": pr1.head_sha
                if kw.get("head_sha") == pr_sha
                else kw.get("head_sha", ""),
            }
        ),
    )
    orig_merge = repo.pr.merge_now
    merged_nums: list[int] = []

    def _merge_override(
        num: int,
        *,
        title: str = "",
        message: str = "",
        expected_head: str = "",
    ) -> None:
        merged_nums.append(num)
        orig_merge(
            num,
            title=title,
            message=message,
            expected_head=pr1.head_sha if expected_head == pr_sha else expected_head,
        )

    _patch(repo.pr, "merge_now", _merge_override)
    serial_updates: list[int] = []
    _patch(repo.pr, "update_branch", lambda num: serial_updates.append(num))

    # Stamp merged_tree as proved across all configured legs in real proved/trees.
    all_legs = _legs.main_expected_legs(work)
    assert (
        _proved.stamp_proved_tree(
            work,
            tree_id=merged_tree,
            branch="feat/a",
            run_id="501",
            sha=pr_sha,
            legs=all_legs,
            store=ci_store,
        )
        == ""
    )

    res = queue_tick(repo, mode="serial", root=work)
    assert [(a.pr_number, a.action) for a in res.actions] == [(pr1.number, "merged")]
    assert "proved-tree fast-path" in res.actions[0].detail
    assert merged_nums == [pr1.number]
    assert serial_updates == []
    assert res.remaining == ()


def test_batched_proved_tree_fast_path_merges_without_pushing_ci_branch() -> None:
    """Batched mode merges a proved synthesized multi-PR tree with zero pushes."""
    fake, repo = _setup_repo()
    pr1 = _open_pr(fake, repo, "feat/one", extra_labels=(EVERY_RUNNER_LABEL,))
    pr2 = _open_pr(fake, repo, "feat/two")
    proved_tree = "a" * 40

    builder = FakeBatchBuilder(
        behind_prs=(pr1.number, pr2.number),
        tree_for=lambda _base, members: (
            proved_tree if tuple(m.number for m in members) == (1, 2) else "1" * 40
        ),
    )
    store = MemoryBatchStateStore()

    # Refusal: when tree is NOT proved, batch pushes a livery-queue/* branch normally
    # and propagates every_runner=True onto BatchProvenance.
    res_unproved = queue_tick(
        repo,
        mode="batched",
        batch_window_seconds=0,
        builder=builder,
        state_store=store,
        tree_proved=lambda _tree: False,
    )
    assert len(builder.pushed_branches) == 1
    assert store.provenances[-1].every_runner is True
    assert store.state.slots[0].every_runner is True
    assert res_unproved.actions[0].action == "waiting"

    # Happy path: with proved/trees vouching for the synthesized tree, merges
    # immediately with ZERO push_branch calls and ZERO leftover slots!
    fake2, repo2 = _setup_repo()
    p1 = _open_pr(fake2, repo2, "feat/one")
    p2 = _open_pr(fake2, repo2, "feat/two")
    builder2 = FakeBatchBuilder(
        behind_prs=(p1.number, p2.number),
        tree_for=lambda _base, members: (
            proved_tree if tuple(m.number for m in members) == (1, 2) else "2" * 40
        ),
    )
    store2 = MemoryBatchStateStore()
    res_fast = queue_tick(
        repo2,
        mode="batched",
        batch_window_seconds=0,
        builder=builder2,
        state_store=store2,
        tree_proved=lambda tree: tree == proved_tree,
    )
    assert [(a.pr_number, a.action) for a in res_fast.actions] == [
        (p1.number, "merged"),
        (p2.number, "merged"),
    ]
    assert all("proved-tree fast-path" in a.detail for a in res_fast.actions)
    assert builder2.pushed_branches == []
    assert builder2.deleted_branches == []
    assert store2.provenances == []
    assert store2.state.slots == ()
    assert res_fast.remaining == ()
    assert _pr(repo2, p1.number).merged and _pr(repo2, p2.number).merged


def test_speculative_proved_tree_fast_path_lands_on_promotion() -> None:
    """Speculative slot 2 with proved tree skips pushing and lands when slot 1 lands."""
    fake, repo = _setup_repo()
    p1 = _open_pr(fake, repo, "feat/p1")
    p2 = _open_pr(fake, repo, "feat/p2")
    p3 = _open_pr(fake, repo, "feat/p3")
    p4 = _open_pr(fake, repo, "feat/p4")

    tree_slot1 = "1" * 40
    tree_slot2 = "2" * 40

    def _tree_for(_base: str, members: tuple[BatchMember, ...]) -> str:
        ids = tuple(m.number for m in members)
        if ids == (p1.number, p2.number):
            return tree_slot1
        if ids == (p3.number, p4.number):
            return tree_slot2
        return "9" * 40

    builder = FakeBatchBuilder(
        on_push=_push_batch_to_fake(
            fake, outcome_for=lambda _ids: "success", settle=False
        ),
        tree_for=_tree_for,
    )
    store = MemoryBatchStateStore()
    proved_set = {tree_slot2}

    # Tick 1: slot 1 [1, 2] pushes normally; slot 2 [3, 4] hits proved_set and
    # queues as unpushed (ZERO push_branch call for slot 2!).
    queue_tick(
        repo,
        mode="speculative",
        max_batch_size=2,
        max_speculative=2,
        batch_window_seconds=0,
        builder=builder,
        state_store=store,
        tree_proved=proved_set.__contains__,
    )
    assert len(store.state.slots) == 2
    slot1, slot2 = store.state.slots
    assert slot1.pushed is True
    assert slot2.pushed is False
    assert len(builder.pushed_branches) == 1
    assert builder.pushed_branches[0][0] == slot1.branch

    # queue_status handles unpushed proved slot cleanly without querying runs.
    rows = queue_status(repo, mode="speculative", state_store=store)
    assert rows[2].slot == 2 and rows[2].watch_sha == ""

    # Refusal/fallback: if slot 2's proof is invalidated before promotion, it
    # retires and re-synthesizes cleanly instead of merging unproved.
    fake.settle("acme", "demo", slot1.tip_sha)
    proved_set.clear()
    res_invalidated = queue_tick(
        repo,
        mode="speculative",
        max_batch_size=2,
        max_speculative=2,
        batch_window_seconds=0,
        builder=builder,
        state_store=store,
        tree_proved=proved_set.__contains__,
    )
    assert [a.pr_number for a in res_invalidated.actions if a.action == "merged"] == [
        p1.number,
        p2.number,
    ]
    state_after = store.read()
    assert len(state_after.slots) == 1
    assert [m.number for m in state_after.slots[0].members] == [p3.number, p4.number]
    assert state_after.slots[0].pushed is True

    # Now test happy path where slot 1 becomes proved while running, cancels
    # its runs, lands, promotes unpushed slot 2, and lands slot 2 in one tick.
    fake2, repo2 = _setup_repo()
    q1 = _open_pr(fake2, repo2, "feat/q1")
    q2 = _open_pr(fake2, repo2, "feat/q2")
    q3 = _open_pr(fake2, repo2, "feat/q3")
    q4 = _open_pr(fake2, repo2, "feat/q4")
    q5 = _open_pr(fake2, repo2, "feat/q5")
    builder2 = FakeBatchBuilder(
        on_push=_push_batch_to_fake(
            fake2, outcome_for=lambda _ids: "success", settle=False
        ),
        tree_for=lambda _base, members: (
            tree_slot2
            if tuple(m.number for m in members) == (q3.number, q4.number)
            else tree_slot1
        ),
    )
    store2 = MemoryBatchStateStore()
    proved2: set[str] = {tree_slot2}
    queue_tick(
        repo2,
        mode="speculative",
        max_batch_size=2,
        max_speculative=3,
        batch_window_seconds=0,
        builder=builder2,
        state_store=store2,
        tree_proved=proved2.__contains__,
    )
    # Slot 2 is unpushed so slot 3 (q5) does not open behind it.
    assert len(store2.read().slots) == 2
    assert len(builder2.pushed_branches) == 1

    # Mark slot 1's tree proved while slot 1 is still pending on CI.
    proved2.add(tree_slot1)
    res2 = queue_tick(
        repo2,
        mode="speculative",
        max_batch_size=2,
        max_speculative=3,
        batch_window_seconds=0,
        builder=builder2,
        state_store=store2,
        tree_proved=proved2.__contains__,
    )
    assert [(a.pr_number, a.action) for a in res2.actions[:4]] == [
        (q1.number, "merged"),
        (q2.number, "merged"),
        (q3.number, "merged"),
        (q4.number, "merged"),
    ]
    assert len(builder2.pushed_branches) == 1
    assert res2.remaining == ()
    assert _pr(repo2, q5.number).merged


# --- 2. Acceptance (c): bisect preserves parent_batch & skips known-red trees ---


def test_bisect_preserves_parent_batch_and_skips_known_red_trees() -> None:
    """Bisect preserves parent_batch chains and skips re-testing known-red trees."""
    # Round-trip & malformed refusal for RedTreeRecord / BatchQueueState.red_trees.
    assert RedTreeRecord.from_dict({"tree": ""}) is None
    rec = RedTreeRecord(
        tree="f" * 40,
        batch_branch="livery-queue/batch-b0",
        parent_batch="livery-queue/batch-root",
        extra_bases=("livery-queue/batch-prev",),
        detail="ci.yml: check (failure)",
        recorded_at="2026-12-19T00:00:00+00:00",
    )
    qs = BatchQueueState().with_red_tree(rec)
    reloaded = BatchQueueState.from_dict(qs.to_dict())
    assert reloaded.red_tree_for("f" * 40) == rec
    assert reloaded.red_tree_for("0" * 40) is None

    # Scenario 1: 4-PR batch [ok1, ok2, bad3, ok4] where tree(main0 + 1 + 2 + 3 + 4)
    # equals tree(main2 + 3 + 4). After [1, 2] lands, [3, 4] hits red_trees and
    # bisects straight to [3] WITHOUT pushing [3, 4], preserving parent_batch=B0!
    fake, repo = _setup_repo()
    _open_pr(fake, repo, "feat/p1")
    _open_pr(fake, repo, "feat/p2")
    p3 = _open_pr(fake, repo, "feat/p3-bad")
    _open_pr(fake, repo, "feat/p4")

    red_tree_all = "e" * 40

    def _realistic_tree(_base: str, members: tuple[BatchMember, ...]) -> str:
        ids = tuple(m.number for m in members)
        if ids in ((1, 2, 3, 4), (3, 4)):
            return red_tree_all
        return f"{''.join(str(i) for i in ids):0<40}"[:40]

    builder = FakeBatchBuilder(
        on_push=_push_batch_to_fake(
            fake,
            outcome_for=lambda ids: "failure" if p3.number in ids else "success",
            settle=True,
        ),
        tree_for=_realistic_tree,
    )
    store = MemoryBatchStateStore()

    # Tick 1: launches B0 = [1, 2, 3, 4] -> fails red.
    queue_tick(
        repo, mode="batched", batch_window_seconds=0, builder=builder, state_store=store
    )
    b0_branch = store.state.slots[0].branch
    assert len(builder.pushed_branches) == 1

    # Tick 2: records red_tree_all and bisects to B1 = [1, 2] with parent_batch=b0.
    queue_tick(
        repo, mode="batched", batch_window_seconds=0, builder=builder, state_store=store
    )
    assert store.state.red_tree_for(red_tree_all) is not None
    assert [m.number for m in store.state.slots[0].members] == [1, 2]
    assert store.state.slots[0].parent_batch == b0_branch
    assert len(builder.pushed_branches) == 2

    # Tick 3: B1 = [1, 2] lands -> [3, 4] synthesizes red_tree_all -> SKIPS pushing
    # [3, 4] and immediately launches [3] with parent_batch == b0_branch!
    res3 = queue_tick(
        repo, mode="batched", batch_window_seconds=0, builder=builder, state_store=store
    )
    assert [a.pr_number for a in res3.actions if a.action == "merged"] == [1, 2]
    assert len(store.state.slots) == 1
    assert [m.number for m in store.state.slots[0].members] == [3]
    assert store.state.slots[0].parent_batch == b0_branch
    assert store.provenances[-1].parent_batch == b0_branch
    # Only 3 branches pushed total: [1,2,3,4], [1,2], [3] (NEVER [3,4]!).
    assert len(builder.pushed_branches) == 3

    # Scenario 2: 2-PR batch [ok1, bad2] where [ok1] is proved and tree(main0+1+2) ==
    # tree(main1+2): Tick 2 bisects B0 -> lands [ok1] via proved/trees AND evicts
    # [bad2] via red_trees in ONE single tick with ZERO extra branch pushes!
    fake2, repo2 = _setup_repo()
    ok1 = _open_pr(fake2, repo2, "feat/ok1")
    bad2 = _open_pr(fake2, repo2, "feat/bad2")
    tree_ok1 = "a1" * 20
    tree_pair = "b2" * 20

    def _pair_tree(_base: str, members: tuple[BatchMember, ...]) -> str:
        ids = tuple(m.number for m in members)
        if ids == (ok1.number,):
            return tree_ok1
        return tree_pair

    builder2 = FakeBatchBuilder(
        on_push=_push_batch_to_fake(
            fake2, outcome_for=lambda _ids: "failure", settle=True
        ),
        tree_for=_pair_tree,
    )
    store2 = MemoryBatchStateStore()
    queue_tick(
        repo2,
        mode="batched",
        batch_window_seconds=0,
        builder=builder2,
        state_store=store2,
        tree_proved=lambda t: t == tree_ok1,
    )
    assert len(builder2.pushed_branches) == 1

    res_combo = queue_tick(
        repo2,
        mode="batched",
        batch_window_seconds=0,
        builder=builder2,
        state_store=store2,
        tree_proved=lambda t: t == tree_ok1,
    )
    assert [(a.pr_number, a.action) for a in res_combo.actions] == [
        (ok1.number, "merged"),
        (bad2.number, "evicted-red"),
    ]
    assert len(builder2.pushed_branches) == 1
    assert res_combo.remaining == ()

    # Scenario 3: multi-level left bisect preserves ancestor parent_batch.
    fake3, repo3 = _setup_repo()
    for i in range(1, 5):
        _open_pr(fake3, repo3, f"feat/m{i}")
    builder3 = FakeBatchBuilder(
        on_push=_push_batch_to_fake(
            fake3, outcome_for=lambda _ids: "failure", settle=True
        )
    )
    store3 = MemoryBatchStateStore()
    queue_tick(
        repo3,
        mode="batched",
        batch_window_seconds=0,
        builder=builder3,
        state_store=store3,
    )
    b0_3 = store3.state.slots[0].branch
    queue_tick(
        repo3,
        mode="batched",
        batch_window_seconds=0,
        builder=builder3,
        state_store=store3,
    )
    b1_3 = store3.state.slots[0].branch
    assert store3.state.slots[0].parent_batch == b0_3
    queue_tick(
        repo3,
        mode="batched",
        batch_window_seconds=0,
        builder=builder3,
        state_store=store3,
    )
    b2_slot = store3.state.slots[0]
    assert [m.number for m in b2_slot.members] == [1]
    assert b2_slot.parent_batch == b1_3
    assert b0_3 in b2_slot.extra_bases
    assert b0_3 in store3.provenances[-1].extra_bases

    # Scenario 4: left half already recorded red evicts immediately during bisect
    # and carries parent_batch into extra_bases for the surviving right half.
    fake4, repo4 = _setup_repo()
    bad_left = _open_pr(fake4, repo4, "feat/bad-left")
    ok_right = _open_pr(fake4, repo4, "feat/ok-right")
    tree_bad_left = "c3" * 20
    tree_both4 = "d4" * 20
    tree_ok_right = "e5" * 20

    def _s4_tree(_base: str, members: tuple[BatchMember, ...]) -> str:
        ids = tuple(m.number for m in members)
        if ids == (bad_left.number,):
            return tree_bad_left
        if ids == (ok_right.number,):
            return tree_ok_right
        return tree_both4

    builder4 = FakeBatchBuilder(
        behind_prs=(ok_right.number,),
        on_push=_push_batch_to_fake(
            fake4,
            outcome_for=lambda ids: "failure" if bad_left.number in ids else "success",
            settle=True,
        ),
        tree_for=_s4_tree,
    )
    store4 = MemoryBatchStateStore(
        initial=BatchQueueState().with_red_tree(
            RedTreeRecord(
                tree=tree_bad_left,
                batch_branch="livery-queue/batch-prior-bad",
                parent_batch="livery-queue/batch-grandparent",
                detail="known red left",
            )
        )
    )
    queue_tick(
        repo4,
        mode="batched",
        batch_window_seconds=0,
        builder=builder4,
        state_store=store4,
    )
    b0_4 = store4.read().slots[0].branch
    res4 = queue_tick(
        repo4,
        mode="batched",
        batch_window_seconds=0,
        builder=builder4,
        state_store=store4,
    )
    assert any(
        a.pr_number == bad_left.number and a.action == "evicted-red"
        for a in res4.actions
    )
    slot_right = store4.read().slots[0]
    assert [m.number for m in slot_right.members] == [ok_right.number]
    assert b0_4 in slot_right.extra_bases
    # Only 2 branches pushed: [bad_left, ok_right] and [ok_right] (never [bad_left]).
    assert len(builder4.pushed_branches) == 2


# --- 3. Acceptance (d): unready urgent PRs do NOT preempt active batches ---


def test_unready_urgent_prs_do_not_preempt_active_batches() -> None:
    """Unapproved, pending, red, conflicting, or draft urgent PRs do not preempt."""
    fake, repo = _setup_repo(required_approvals=1)
    n1 = _open_pr(fake, repo, "feat/n1", approve_by="reviewer")
    n2 = _open_pr(fake, repo, "feat/n2", approve_by="reviewer")

    builder = FakeBatchBuilder(
        on_push=_push_batch_to_fake(fake, outcome_for=lambda _ids: "hang", settle=False)
    )
    store = MemoryBatchStateStore()

    # Tick 1: starts running normal batch [n1, n2].
    queue_tick(
        repo, mode="batched", batch_window_seconds=0, builder=builder, state_store=store
    )
    assert len(store.state.slots) == 1
    active_id = store.state.slots[0].batch_id
    active_branch = store.state.slots[0].branch

    # 1. Unapproved urgent PR (CI green, no conflict, missing approval) -> NO preempt.
    u_unapproved = _open_pr(
        fake, repo, "fix/urgent-unapproved", label=DEFAULT_URGENT_LABEL
    )
    queue_tick(
        repo, mode="batched", batch_window_seconds=0, builder=builder, state_store=store
    )
    assert store.state.slots[0].batch_id == active_id
    assert active_branch not in builder.deleted_branches

    # Even if a second ready urgent PR sits BEHIND the unapproved urgent head,
    # FIFO keeps the unready head in front so the active normal batch is preserved.
    u_ready_behind = _open_pr(
        fake,
        repo,
        "fix/urgent-ready-2",
        label=DEFAULT_URGENT_LABEL,
        approve_by="reviewer",
    )
    queue_tick(
        repo, mode="batched", batch_window_seconds=0, builder=builder, state_store=store
    )
    assert store.state.slots[0].batch_id == active_id
    repo.pr.remove_label(u_unapproved.number, DEFAULT_URGENT_LABEL)
    repo.pr.remove_label(u_ready_behind.number, DEFAULT_URGENT_LABEL)

    # 2. Urgent PR with pending CI -> NO preempt.
    u_pending = _open_pr(
        fake,
        repo,
        "fix/urgent-pending",
        label=DEFAULT_URGENT_LABEL,
        settle=False,
        approve_by="reviewer",
    )
    queue_tick(
        repo, mode="batched", batch_window_seconds=0, builder=builder, state_store=store
    )
    assert store.state.slots[0].batch_id == active_id
    repo.pr.remove_label(u_pending.number, DEFAULT_URGENT_LABEL)

    # 3. Urgent PR with red CI -> NO preempt.
    u_red = _open_pr(
        fake,
        repo,
        "fix/urgent-red",
        label=DEFAULT_URGENT_LABEL,
        outcome="failure",
        approve_by="reviewer",
    )
    queue_tick(
        repo, mode="batched", batch_window_seconds=0, builder=builder, state_store=store
    )
    assert store.state.slots[0].batch_id == active_id
    repo.pr.remove_label(u_red.number, DEFAULT_URGENT_LABEL)

    # 4. Urgent PR with merge conflict -> NO preempt.
    u_conflict = _open_pr(
        fake,
        repo,
        "fix/urgent-conflict",
        label=DEFAULT_URGENT_LABEL,
        approve_by="reviewer",
    )
    fake.set_merge_hold("acme", "demo", u_conflict.number, "dirty")
    queue_tick(
        repo, mode="batched", batch_window_seconds=0, builder=builder, state_store=store
    )
    assert store.state.slots[0].batch_id == active_id
    repo.pr.remove_label(u_conflict.number, DEFAULT_URGENT_LABEL)

    # 5. Draft urgent PR -> NO preempt.
    u_draft = _open_pr(
        fake,
        repo,
        "fix/urgent-draft",
        label=DEFAULT_URGENT_LABEL,
        approve_by="reviewer",
    )
    fake.set_merge_hold("acme", "demo", u_draft.number, "draft")
    queue_tick(
        repo, mode="batched", batch_window_seconds=0, builder=builder, state_store=store
    )
    assert store.state.slots[0].batch_id == active_id

    # 6. Once the urgent PR clears draft/approval/conflicts/CI -> DOES preempt!
    fake.set_merge_hold("acme", "demo", u_draft.number, "")
    builder.behind_prs.add(u_draft.number)
    queue_tick(
        repo, mode="batched", batch_window_seconds=0, builder=builder, state_store=store
    )
    assert active_branch in builder.deleted_branches
    assert store.state.slots[0].priority == "urgent"
    assert [m.number for m in store.state.slots[0].members] == [u_draft.number]
    # Normal PRs remain queued for right after urgent lands.
    assert DEFAULT_LABEL in _pr(repo, n1.number).labels
    assert DEFAULT_LABEL in _pr(repo, n2.number).labels


# --- 4. Acceptance (e): protection cache, single-pass scan, _queue_verdict ---


def test_queue_tick_caches_protection_and_scans_queued_prs_in_one_pass(
    tmp_path: Path,
) -> None:
    """Ticks cache protection and scan once; _queue_verdict checks one PR."""
    fake, repo = _setup_repo(required_approvals=1)
    prs = [
        _open_pr(fake, repo, f"feat/api-{i}", approve_by="reviewer")
        for i in range(1, 5)
    ]

    protection_calls = 0
    list_calls = 0
    orig_protection = repo.protection
    orig_list = repo.pr.list

    def _count_protection(branch: str) -> Protection | None:
        nonlocal protection_calls
        protection_calls += 1
        return orig_protection(branch)

    def _count_list(
        *, state: Literal["open", "closed", "all"] = "open"
    ) -> tuple[PullRequest, ...]:
        nonlocal list_calls
        list_calls += 1
        return orig_list(state=state)

    _patch(repo, "protection", _count_protection)
    _patch(repo.pr, "list", _count_list)

    # 1. Speculative tick launching 2 trains across 4 PRs: 1 protection, 1 pr.list!
    builder = FakeBatchBuilder(
        on_push=_push_batch_to_fake(fake, outcome_for=lambda _ids: "hang", settle=False)
    )
    store = MemoryBatchStateStore()
    queue_tick(
        repo,
        mode="speculative",
        max_batch_size=2,
        max_speculative=2,
        batch_window_seconds=0,
        builder=builder,
        state_store=store,
    )
    assert len(store.state.slots) == 2
    assert protection_calls == 1
    assert list_calls == 1

    # 2. Second speculative tick checking active slots: 1 protection, 1 pr.list!
    protection_calls = 0
    list_calls = 0
    queue_tick(
        repo,
        mode="speculative",
        max_batch_size=2,
        max_speculative=2,
        batch_window_seconds=0,
        builder=builder,
        state_store=store,
    )
    assert protection_calls == 1
    assert list_calls == 1

    # 3. Serial tick with 3 PRs: 1 protection, 1 pr.list!
    fake_s, repo_s = _setup_repo(required_approvals=1)
    _open_pr(fake_s, repo_s, "feat/s1", approve_by="reviewer")
    _open_pr(fake_s, repo_s, "feat/s2", approve_by="reviewer")
    _open_pr(fake_s, repo_s, "feat/s3", approve_by="reviewer")
    s_prot = 0
    s_list = 0
    s_orig_prot = repo_s.protection
    s_orig_list = repo_s.pr.list

    def _s_count_prot(branch: str) -> Protection | None:
        nonlocal s_prot
        s_prot += 1
        return s_orig_prot(branch)

    def _s_count_list(
        *, state: Literal["open", "closed", "all"] = "open"
    ) -> tuple[PullRequest, ...]:
        nonlocal s_list
        s_list += 1
        return s_orig_list(state=state)

    _patch(repo_s, "protection", _s_count_prot)
    _patch(repo_s.pr, "list", _s_count_list)
    queue_tick(repo_s, mode="serial")
    assert s_prot == 1
    assert s_list == 1

    # 4. Single-PR queue skips label_applied_at completely.
    fake_one, repo_one = _setup_repo()
    _open_pr(fake_one, repo_one, "feat/solo")
    label_time_calls: list[int] = []

    def _track_label_time(num: int, _lbl: str) -> str:
        label_time_calls.append(num)
        return ""

    _patch(repo_one.pr, "label_applied_at", _track_label_time)
    queue_tick(repo_one, mode="serial")
    assert label_time_calls == []

    # 5. Single-PR _queue_verdict shortcut: evaluates ONLY the target PR,
    #    never calling merge_hold/checks/reviews on sibling queued PRs.
    work = tmp_path / "verdict_ws"
    work.mkdir()
    (work / "workshop.toml").write_text(
        '[workspace]\nname = "demo"\nextensions = ["queue"]\n\n'
        '[queue]\nmode = "serial"\n',
        encoding="utf-8",
    )
    held_queried: list[int] = []
    orig_hold = repo.pr.merge_hold

    def _track_hold(num: int) -> str:
        held_queried.append(num)
        return orig_hold(num)

    _patch(repo.pr, "merge_hold", _track_hold)
    protection_calls = 0
    list_calls = 0
    target = prs[2]
    verdict = _queue_verdict(repo, work, target)
    assert verdict is not None
    assert verdict.state == "queued (#3)"
    assert held_queried == [target.number]
    assert list_calls == 1
    assert protection_calls <= 1
    assert queue_status(repo, mode="serial", pr_number=9999) == ()
