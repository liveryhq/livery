"""Two green overlapping trains land in one tick.

Drives real git repositories against a FakeForge, in the Gitea lane and the
GitLab lane.
"""

from __future__ import annotations

from pathlib import Path
from typing import Literal

import pytest

from livery import git
from livery.extensions.queue import (
    GitBatchStateStore,
    queue_tick,
)
from livery.workshop import (
    read_proved_tree,
    state_store,
)
from workshop_e2e_speculative import (
    git_at,
    linear_commits_since,
    mirrored_forge,
    open_real_pr,
    remote_queue_branches,
    speculative_workspace,
    trigger_ci_for_active_trains,
)


@pytest.mark.parametrize("kind", ["gitea", "gitlab"])
def test_e2e_speculative_overlap_landing_on_green(
    kind: Literal["gitea", "gitlab"], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Both trains green -> Train #1 + promoted Train #2 land in ONE single tick."""
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    origin, work = speculative_workspace(tmp_path, kind=kind)
    base_sha = git.head_sha(work)
    fake, repo, merged_calls = mirrored_forge(origin, work, kind=kind)

    pr1 = open_real_pr(
        origin,
        work,
        fake,
        repo,
        kind=kind,
        branch="feat/one",
        files={"one.txt": "1\n"},
        title="feat: one",
        body="first pr",
    )
    pr2 = open_real_pr(
        origin,
        work,
        fake,
        repo,
        kind=kind,
        branch="feat/two",
        files={"two.txt": "2\n"},
        title="feat: two",
        body="second pr",
    )
    pr3 = open_real_pr(
        origin,
        work,
        fake,
        repo,
        kind=kind,
        branch="feat/three",
        files={"three.txt": "3\n"},
        title="feat: three",
        body="third pr",
    )
    pr4 = open_real_pr(
        origin,
        work,
        fake,
        repo,
        kind=kind,
        branch="feat/four",
        files={"four.txt": "4\n"},
        title="feat: four",
        body="fourth pr",
    )

    # Tick 1: launches Train #1 [PR #1, PR #2] and Train #2 [PR #3, PR #4].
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
    slots = store.read().slots
    assert len(slots) == 2
    train1, train2 = slots
    assert train2.base_sha == train1.tip_sha

    # Train #2's synthesized git commit contains ALL 4 files purely in .git/objects!
    train2_files = set(
        git_at(origin, "ls-tree", "-r", "--name-only", train2.tip_sha).splitlines()
    )
    assert {"one.txt", "two.txt", "three.txt", "four.txt"} <= train2_files

    # Settle BOTH Train #1 AND Train #2 green and stamp proved/trees for both!
    trigger_ci_for_active_trains(
        origin, work, fake, repo, evaluate_tree=lambda _sha: "success"
    )

    # Tick 2: lands Train #1, promotes Train #2, sees Train #2 ALREADY green,
    # and lands Train #2 in the EXACT SAME TICK!
    res = queue_tick(
        repo,
        mode="speculative",
        max_batch_size=2,
        max_speculative=2,
        batch_window_seconds=0,
        forge_kind=kind,
        root=work,
    )
    assert [a.pr_number for a in res.actions if a.action == "merged"] == [
        pr1.number,
        pr2.number,
        pr3.number,
        pr4.number,
    ]
    assert res.remaining == ()
    assert store.read().slots == ()
    assert remote_queue_branches(origin) == []

    # Verify linear single-parent squashes, [skip ci] placement, and proved/trees!
    assert [num for num, _t, _m in merged_calls] == [1, 2, 3, 4]
    assert "[skip ci]" in merged_calls[0][2]
    assert "[skip ci]" not in merged_calls[1][2]
    assert "[skip ci]" in merged_calls[2][2]
    assert "[skip ci]" not in merged_calls[3][2]

    commits = linear_commits_since(origin, base_sha)
    assert len(commits) == 4
    proved_store = state_store(work)
    t1, t2, t3, t4 = (tree for _sha, tree, _msg in commits)
    p_t1, w1 = read_proved_tree(work, t1, store=proved_store)
    p_t2, w2 = read_proved_tree(work, t2, store=proved_store)
    p_t3, w3 = read_proved_tree(work, t3, store=proved_store)
    p_t4, w4 = read_proved_tree(work, t4, store=proved_store)
    assert not w1 and p_t1 is not None and p_t1.kind == "batch-member"
    assert p_t1.batch_tree == t2
    assert not w2 and p_t2 is not None and p_t2.kind == "direct"
    assert not w3 and p_t3 is not None and p_t3.kind == "batch-member"
    assert p_t3.batch_tree == t4
    assert not w4 and p_t4 is not None and p_t4.kind == "direct"
