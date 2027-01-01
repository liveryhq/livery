"""A red speculative train cancels what it carried, bisects, and rebuilds.

Drives real git repositories against a FakeForge, in the Gitea lane and the
GitLab lane.
"""

from __future__ import annotations

from pathlib import Path
from typing import Literal

import pytest

from livery import git
from livery.extensions.queue import (
    DEFAULT_LABEL,
    GitBatchStateStore,
    queue_status,
    queue_tick,
)
from livery.workshop import (
    read_batch_provenance,
    read_proved_tree,
    state_store,
)
from workshop_e2e_speculative import (
    git_at,
    linear_commits_since,
    mirrored_forge,
    open_real_pr,
    patch_forge,
    remote_queue_branches,
    speculative_workspace,
    trigger_ci_for_active_trains,
)


@pytest.mark.parametrize("kind", ["gitea", "gitlab"])
def test_e2e_speculative_cascade_cancel_bisect_and_rebuild(
    kind: Literal["gitea", "gitlab"], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Train #1 failure cancels Train #2, bisects/evicts culprit, rebuilds & lands."""
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    origin, work = speculative_workspace(tmp_path, kind=kind)
    base_sha = git.head_sha(work)
    fake, repo, _merged = mirrored_forge(origin, work, kind=kind)

    pr1 = open_real_pr(
        origin,
        work,
        fake,
        repo,
        kind=kind,
        branch="feat/alpha",
        files={"alpha.txt": "alpha\n"},
        title="feat: alpha",
    )
    pr2 = open_real_pr(
        origin,
        work,
        fake,
        repo,
        kind=kind,
        branch="feat/beta-semantic-bad",
        files={"beta.txt": "breaks-with-alpha\n"},
        title="feat: beta semantic conflict",
    )
    pr3 = open_real_pr(
        origin,
        work,
        fake,
        repo,
        kind=kind,
        branch="feat/gamma",
        files={"gamma.txt": "gamma\n"},
        title="feat: gamma",
    )
    pr4 = open_real_pr(
        origin,
        work,
        fake,
        repo,
        kind=kind,
        branch="feat/delta",
        files={"delta.txt": "delta\n"},
        title="feat: delta",
    )

    def _ci_verdict(tip_sha: str) -> Literal["success", "failure"]:
        # Semantic conflict: passes alone, fails when BOTH alpha.txt & beta.txt exist.
        files_in_tree = set(
            git_at(origin, "ls-tree", "-r", "--name-only", tip_sha).splitlines()
        )
        if "alpha.txt" in files_in_tree and "beta.txt" in files_in_tree:
            return "failure"
        return "success"

    # Tick 1: launches Train #1 [PR #1, PR #2] and speculative Train #2 [PR #3, PR #4].
    queue_tick(
        repo,
        mode="speculative",
        max_batch_size=2,
        max_speculative=2,
        batch_window_seconds=0,
        forge_kind=kind,
        root=work,
    )
    assert git.is_clean(work)
    store = GitBatchStateStore(work)
    slots_t1 = store.read().slots
    assert len(slots_t1) == 2
    train1, train2 = slots_t1
    assert [m.number for m in train1.members] == [pr1.number, pr2.number]
    assert [m.number for m in train2.members] == [pr3.number, pr4.number]
    assert set(remote_queue_branches(origin)) == {train1.branch, train2.branch}

    # Verify Train #2's BatchProvenance carries Train #1's branch in extra_bases.
    prov2, why2 = read_batch_provenance(work, train2.branch)
    assert not why2 and prov2 is not None
    assert train1.branch in prov2.extra_bases

    # Verify queue_status reports train numbers cleanly.
    status_rows = queue_status(repo, mode="speculative", forge_kind=kind, root=work)
    assert status_rows[0].batch_role == "train #1 [2 PRs, running]"
    assert status_rows[2].batch_role == "train #2 [2 PRs, speculative]"

    # Train #1 settles RED while Train #2 is still running!
    trigger_ci_for_active_trains(
        origin, work, fake, repo, evaluate_tree=_ci_verdict, settle_slots={1}
    )
    train2_runs = repo.checks.runs(head_sha=train2.tip_sha)
    assert train2_runs and train2_runs[0].status != "completed"
    cancelled_runs: list[int] = []
    orig_cancel = repo.checks.cancel_run

    def _record_cancel(run_id: int) -> None:
        cancelled_runs.append(run_id)
        orig_cancel(run_id)

    patch_forge(repo.checks, "cancel_run", _record_cancel)

    # Tick 2: Train #1 red -> cancels Train #2's run & deletes its branch,
    # and launches bisect [PR #1] (with zero speculative trains during bisect).
    queue_tick(
        repo,
        mode="speculative",
        max_batch_size=2,
        max_speculative=2,
        batch_window_seconds=0,
        forge_kind=kind,
        root=work,
    )
    assert train2_runs[0].id in cancelled_runs
    assert train2.branch not in remote_queue_branches(origin)
    slots_t2 = store.read().slots
    assert len(slots_t2) == 1
    assert [m.number for m in slots_t2[0].members] == [pr1.number]
    assert slots_t2[0].parent_batch == train1.branch

    # Drive remaining ticks to settlement (bisect lands PR #1 -> isolates & evicts
    # PR #2 -> rebuilds and lands [PR #3, PR #4]).
    for _ in range(10):
        current_slots = store.read().slots
        if not current_slots:
            break
        trigger_ci_for_active_trains(
            origin, work, fake, repo, evaluate_tree=_ci_verdict
        )
        res = queue_tick(
            repo,
            mode="speculative",
            max_batch_size=2,
            max_speculative=2,
            batch_window_seconds=0,
            forge_kind=kind,
            root=work,
        )
        if not res.remaining and not store.read().slots:
            break

    # Final assertions: PR #1, #3, #4 merged; PR #2 evicted with comment & label drop.
    p1 = repo.pr.get(pr1.number)
    p2 = repo.pr.get(pr2.number)
    p3 = repo.pr.get(pr3.number)
    p4 = repo.pr.get(pr4.number)
    assert p1 is not None and p1.merged is True
    assert p2 is not None and p2.merged is False and DEFAULT_LABEL not in p2.labels
    assert p3 is not None and p3.merged is True
    assert p4 is not None and p4.merged is True
    p2_comments = fake._repos[("livery", "ci-e2e-spec")].prs[pr2.number].comments
    assert any("required check failed" in body for body in p2_comments)

    # Linear single-parent commits on main: PR #1, PR #3, PR #4 (no beta.txt!).
    commits = linear_commits_since(origin, base_sha)
    assert len(commits) == 3
    final_files = set(
        git_at(origin, "ls-tree", "-r", "--name-only", "refs/heads/main").splitlines()
    )
    assert {"alpha.txt", "gamma.txt", "delta.txt"} <= final_files
    assert "beta.txt" not in final_files
    assert remote_queue_branches(origin) == []
    assert store.read().slots == ()

    # Every landed main commit tree is covered in refs/workshop/proved/trees!
    proved_store = state_store(work)
    for _sha, tree, _msg in commits:
        found, why = read_proved_tree(work, tree, store=proved_store)
        assert not why and found is not None
