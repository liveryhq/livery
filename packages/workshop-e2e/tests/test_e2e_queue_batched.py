"""``fm ci.e2e --scenario=queue-batched``: refusals, then offline rehearsals.

The rehearsals drive real git repositories against a FakeForge with the real
``queue_tick``, in the Gitea lane and the GitLab lane.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Literal

import pytest

from livery import git
from livery.footman import Failed
from livery.forge import Label, RepoConfig
from livery.forge.testing import FakeForge
from livery.workshop_e2e import _e2e
from workshop_e2e_queue import init_origin_and_clone, seed_promoted_main_refs
from workshop_e2e_speculative import git_at, squash_branch_to_origin_main
from workshop_installed import skip_unless_installed


def test_queue_batched_scenario_selection_contract_and_eat_dev_wheels(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    skip_unless_installed("queue")

    # Refusals first: queue-batched cannot combine with main-check scenarios
    # or with serial queue in the same pass.
    with pytest.raises(Failed, match="main-check = 'never'"):
        _e2e.scenarios_for("queue-batched,verified-skip")
    with pytest.raises(Failed, match="main-check = 'never'"):
        _e2e.scenarios_for("queue-batched,develop")
    with pytest.raises(Failed, match="cannot run in the same pass"):
        _e2e.scenarios_for("queue,queue-batched")

    assert _e2e.QUEUE_BATCHED_SCENARIO not in _e2e.SETS["all"]
    batched_only = _e2e.scenarios_for("queue-batched")
    assert [s.name for s in batched_only] == ["birth", "members", "queue-batched"]
    assert not _e2e.daemon_needed(batched_only)

    # Contract check refuses serial mode when batched is required, then passes.
    (tmp_path / "workshop.toml").write_text(
        '[workspace]\nextensions = ["queue"]\n[ci]\nmain-check = "never"\n',
        encoding="utf-8",
    )
    with pytest.raises(Failed, match="expected 'batched'"):
        _e2e._require_queue_contract(tmp_path, expected_mode="batched")  # pyright: ignore[reportPrivateUsage]
    (tmp_path / "workshop.toml").write_text(
        '[workspace]\nextensions = ["queue"]\n[ci]\nmain-check = "never"\n'
        '[queue]\nmode = "batched"\n',
        encoding="utf-8",
    )
    _e2e._require_queue_contract(tmp_path, expected_mode="batched")  # pyright: ignore[reportPrivateUsage]

    # _eat_dev_wheels with queue_mode="batched" writes [queue] mode = "batched"
    # and upgrades an existing serial mode idempotently.
    (tmp_path / "workshop.toml").write_text(
        "[workspace]\n"
        'name = "ci-e2e-loop"\n'
        'extensions = ["python", "queue"]\n'
        "\n[toolroom]\n"
        'index = "https://tools.invalid/"\n'
        "\n[ci]\n"
        'runners = ["ubuntu-latest"]\n',
        encoding="utf-8",
    )
    lane = SimpleNamespace(
        url_var="LOOP_TEST_FORGE_URL",
        alias="http://forge.invalid:3000",
        index=lambda: "http://forge.invalid:3000/api/packages/livery/pypi/simple",
        publish=lambda: "http://forge.invalid:3000/api/packages/livery/pypi",
    )
    monkeypatch.setattr(_e2e, "_lane", lambda kind: lane)
    monkeypatch.setattr(_e2e, "_fresh_branch", lambda root, name: None)
    monkeypatch.setattr(_e2e, "_render_with_the_pass", lambda root: None)
    monkeypatch.setattr(_e2e, "_lock_pins", lambda root, pins: None)
    monkeypatch.setattr(_e2e, "_loop_fm", lambda root, *args, **kw: 0)
    monkeypatch.setattr(
        _e2e, "_listed_extensions", lambda root: frozenset({"python", "queue"})
    )
    monkeypatch.setattr(git, "is_clean", lambda root: True)
    monkeypatch.setattr(git, "head_sha", lambda root: "a" * 40)

    _e2e._eat_dev_wheels(tmp_path, {}, with_queue=True, queue_mode="batched")  # pyright: ignore[reportPrivateUsage]
    contract = (tmp_path / "workshop.toml").read_text("utf-8")
    assert 'main-check = "never"\n' in contract
    assert 'mode = "batched"\n' in contract
    assert "batch-window-seconds = 0\n" in contract

    # Upgrading from an explicit [queue] mode = "serial" succeeds idempotently.
    (tmp_path / "workshop.toml").write_text(
        contract.replace('mode = "batched"', 'mode = "serial"').replace(
            "batch-window-seconds = 0\n", ""
        ),
        encoding="utf-8",
    )
    _e2e._eat_dev_wheels(tmp_path, {}, with_queue=True, queue_mode="batched")  # pyright: ignore[reportPrivateUsage]
    upgraded = (tmp_path / "workshop.toml").read_text("utf-8")
    assert upgraded.count('mode = "batched"') == 1
    assert upgraded.count("batch-window-seconds = 0") == 1


def test_queue_batched_assertions_refuse_leaked_branch_bad_stamps_and_skip_ci(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Refusal tests for batched e2e invariants: leaked branches, stamps, skip-ci."""
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    from livery.workshop import (
        QUEUE_BRANCH_PREFIX,
        ProvedTree,
        state_store,
    )
    from livery.workshop._proved import stamp_batch_proved_trees

    origin, work = init_origin_and_clone(tmp_path)
    base_sha = git.head_sha(work)

    # 1. Refusal: leaked livery-queue/* branch on origin.
    leaked_branch = f"{QUEUE_BRANCH_PREFIX}batch-deadbeef0000"
    git_at(work, "push", "-q", "origin", f"{base_sha}:refs/heads/{leaked_branch}")
    with pytest.raises(Failed, match="leaked on origin"):
        _e2e._require_no_queue_branches(work)  # pyright: ignore[reportPrivateUsage]
    git_at(work, "push", "-q", "origin", f":refs/heads/{leaked_branch}")
    _e2e._require_no_queue_branches(work)  # pyright: ignore[reportPrivateUsage]

    # 2. Refusal: unmerged or missing PR in _require_merged_prs.
    fake = FakeForge()
    repo = fake.create_repo(_e2e.E2E_OWNER, _e2e.E2E_REPO, private=False)
    fake.push(_e2e.E2E_OWNER, _e2e.E2E_REPO, "feat/open", sha="1" * 40)
    open_pr = repo.pr.open("feat/open", "main", "feat: open")
    with pytest.raises(Failed, match="does not exist"):
        _e2e._require_merged_prs("gitea", repo, (999,))  # pyright: ignore[reportPrivateUsage]
    with pytest.raises(Failed, match="expected to read Merged"):
        _e2e._require_merged_prs("gitea", repo, (open_pr.number,))  # pyright: ignore[reportPrivateUsage]
    fake.settle(_e2e.E2E_OWNER, _e2e.E2E_REPO, "1" * 40)
    repo.pr.merge_now(open_pr.number, title=open_pr.title)
    _e2e._require_merged_prs("gitea", repo, (open_pr.number,))  # pyright: ignore[reportPrivateUsage]

    # 3. Refusal: intermediate missing [skip ci] or tip carrying [skip ci].
    c_mid_bad = ("1" * 40, "feat: mid", "feat: mid\n\nno skip marker")
    c_mid_ok = ("1" * 40, "feat: mid", "feat: mid\n\n[skip ci]")
    c_tip_bad = ("2" * 40, "feat: tip", "feat: tip\n\n[skip ci]")
    c_tip_ok = ("2" * 40, "feat: tip", "feat: tip\n\nnormal tip")
    with pytest.raises(Failed, match=r"missing '\[skip ci\]'"):
        _e2e._require_skip_ci_batch_commits(c_mid_bad, c_tip_ok)  # pyright: ignore[reportPrivateUsage]
    with pytest.raises(Failed, match=r"unexpectedly carries '\[skip ci\]'"):
        _e2e._require_skip_ci_batch_commits(c_mid_ok, c_tip_bad)  # pyright: ignore[reportPrivateUsage]
    _e2e._require_skip_ci_batch_commits(c_mid_ok, c_tip_ok)  # pyright: ignore[reportPrivateUsage]

    # 4. Refusals on proved/trees stamps (missing, wrong kind, wrong batch_tree).
    (work / "m1.txt").write_text("one\n", encoding="utf-8")
    git_at(work, "add", "-A")
    git_at(work, "commit", "-qm", "feat: member 1")
    member_sha = git.head_sha(work)
    member_tree = git_at(work, "rev-parse", f"{member_sha}:")

    (work / "m2.txt").write_text("two\n", encoding="utf-8")
    git_at(work, "add", "-A")
    git_at(work, "commit", "-qm", "feat: member 2")
    tip_sha = git.head_sha(work)
    tip_tree = git_at(work, "rev-parse", f"{tip_sha}:")
    git_at(work, "push", "-q", "origin", "main")
    del origin

    with pytest.raises(Failed, match="missing from proved/trees"):
        _e2e._require_batch_proved_trees(work, member_sha=member_sha, tip_sha=tip_sha)  # pyright: ignore[reportPrivateUsage]

    # Stamp tip as batch-member instead of direct -> refused.
    store = state_store(work)
    trees_series = git.Series("proved/trees")
    wrong_tip = ProvedTree(
        tree=tip_tree,
        branch="livery-queue-batch-111111111111",
        run="10",
        sha=tip_sha,
        legs=("ubuntu-latest-3.14",),
        kind="batch-member",
        batch_tree="f" * 40,
    )
    assert not trees_series.put(
        store,
        {f"{tip_tree}.json": wrong_tip.to_dict()},
        message="test: tip with wrong kind",
    )
    with pytest.raises(Failed, match="expected 'direct'"):
        _e2e._require_batch_proved_trees(work, member_sha=member_sha, tip_sha=tip_sha)  # pyright: ignore[reportPrivateUsage]

    # Stamp only tip as direct -> member missing.
    err = stamp_batch_proved_trees(
        work,
        tip_tree=tip_tree,
        member_trees=(),
        branch="livery-queue/batch-111111111111",
        run_id="10",
        sha=tip_sha,
        legs=("ubuntu-latest-3.14",),
    )
    assert not err
    with pytest.raises(Failed, match="missing from proved/trees"):
        _e2e._require_batch_proved_trees(work, member_sha=member_sha, tip_sha=tip_sha)  # pyright: ignore[reportPrivateUsage]

    # Stamp member as direct instead of batch-member -> refused.
    direct_member = ProvedTree(
        tree=member_tree,
        branch="livery-queue-batch-111111111111",
        run="10",
        sha=member_sha,
        legs=("ubuntu-latest-3.14",),
        kind="direct",
    )
    assert not trees_series.put(
        store,
        {f"{member_tree}.json": direct_member.to_dict()},
        message="test: member with wrong kind",
    )
    with pytest.raises(Failed, match="expected 'batch-member'"):
        _e2e._require_batch_proved_trees(work, member_sha=member_sha, tip_sha=tip_sha)  # pyright: ignore[reportPrivateUsage]

    # Stamp member as batch-member pointing at a wrong batch_tree -> refused.
    wrong_member = ProvedTree(
        tree=member_tree,
        branch="livery-queue-batch-111111111111",
        run="10",
        sha=tip_sha,
        legs=("ubuntu-latest-3.14",),
        kind="batch-member",
        batch_tree="f" * 40,
    )
    assert not trees_series.put(
        store,
        {f"{member_tree}.json": wrong_member.to_dict()},
        message="test: wrong batch_tree",
    )
    with pytest.raises(Failed, match="references batch_tree="):
        _e2e._require_batch_proved_trees(work, member_sha=member_sha, tip_sha=tip_sha)  # pyright: ignore[reportPrivateUsage]

    # Stamp both properly via stamp_batch_proved_trees -> passes!
    err = stamp_batch_proved_trees(
        work,
        tip_tree=tip_tree,
        member_trees=(member_tree, tip_tree),
        branch="livery-queue/batch-222222222222",
        run_id="11",
        sha=tip_sha,
        legs=("ubuntu-latest-3.14",),
    )
    assert not err
    _e2e._require_batch_proved_trees(work, member_sha=member_sha, tip_sha=tip_sha)  # pyright: ignore[reportPrivateUsage]


@pytest.mark.parametrize("kind", ["gitea", "gitlab"])
def test_prove_queue_batched_end_to_end_preempts_bisects_stamps_and_skips_main_check(
    kind: str,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Full ``--scenario=queue-batched`` rehearsal across Gitea & GitLab on FakeForge.

    Exercises real git object synthesis (``GitBatchBuilder``), real state and
    provenance refs (``GitBatchStateStore``), real ``queue_tick(mode="batched")``,
    real semantic failure evaluation on synthesized batch trees, and real
    ``stamp_batch_proved_trees`` into ``refs/workshop/proved/trees``.
    """
    skip_unless_installed("queue")
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    from livery.extensions.queue import queue_tick
    from livery.workshop import (
        QUEUE_BRANCH_PREFIX,
        read_batch_provenance,
    )
    from livery.workshop._proved import stamp_batch_proved_trees

    origin, work = init_origin_and_clone(tmp_path)
    # Configure batched mode with 0s settle window on the seeded workspace.
    (work / "workshop.toml").write_text(
        '[workspace]\nname = "ci-e2e-loop"\nnamespace = "ci_e2e_loop"\n'
        'extensions = ["queue"]\n'
        'authors = [{ name = "A", email = "a@example.test" }]\n'
        f'\n[forge]\nkind = "{kind}"\nowner = "livery"\n'
        '\n[ci]\nmain-check = "never"\n'
        '\n[queue]\nmode = "batched"\nbatch-window-seconds = 0\n',
        encoding="utf-8",
    )
    git_at(work, "add", "-A")
    git_at(work, "commit", "-qm", "chore: enable batched queue mode")
    git_at(work, "push", "-q", "origin", "main")

    fake = FakeForge()
    repo = fake.create_repo(_e2e.E2E_OWNER, _e2e.E2E_REPO, private=False)
    repo.configure(
        RepoConfig(
            labels=(
                Label(name="ci:queued", color="0e8a16"),
                Label(name="ci:urgent", color="d93f0b"),
            )
        )
    )
    state = fake._repos[(_e2e.E2E_OWNER, _e2e.E2E_REPO)]
    base_sha = git.head_sha(work)
    fake.push(_e2e.E2E_OWNER, _e2e.E2E_REPO, "main", outcome="success", sha=base_sha)
    fake.settle(_e2e.E2E_OWNER, _e2e.E2E_REPO, base_sha)

    # Track real batch CI runs, cancellations, and landed main tips.
    seen_batch_shas: set[str] = set()
    cancelled_runs: list[int] = []
    main_tip_shas: list[str] = []
    first_batch_pending = True

    orig_cancel = repo.checks.cancel_run

    def tracked_cancel(run_id: int, *, force: bool = False) -> None:
        cancelled_runs.append(run_id)
        orig_cancel(run_id, force=force)

    monkeypatch.setattr(repo.checks, "cancel_run", tracked_cancel)

    real_push_force = git.push_force

    def push_and_pr_ci(root: Path, branch: str) -> None:
        real_push_force(root, branch)
        sha = git.head_sha(root)
        # All 4 PRs pass their own PR gate (including PR 3 on its own branch).
        fake.push(_e2e.E2E_OWNER, _e2e.E2E_REPO, branch, outcome="success", sha=sha)
        fake.settle(_e2e.E2E_OWNER, _e2e.E2E_REPO, sha)
        for run_state in state.runs.values():
            if run_state.head_sha == sha:
                run_state.event = "pull_request"

    monkeypatch.setattr(git, "push_force", push_and_pr_ci)
    monkeypatch.setattr(_e2e, "_dev_forge", lambda k: (fake, "tok"))
    monkeypatch.setattr(_e2e, "_repo_labels", lambda k: frozenset(state.labels.keys()))
    monkeypatch.setattr(_e2e, "_pr_comments", lambda k, n: tuple(state.prs[n].comments))

    real_merge_now = repo.pr.merge_now

    def mirrored_merge(
        number: int, *, title: str, message: str = "", expected_head: str = ""
    ) -> None:
        pr_state = state.prs[number]
        real_merge_now(
            number, title=title, message=message, expected_head=expected_head
        )
        squash_sha = squash_branch_to_origin_main(
            origin, pr_state.head_branch, title, message
        )
        state.branches["main"] = squash_sha
        # Under main-check = "never", zero ci.yml/queue.yml push runs boot on
        # main; queue promotes proved/main directly at each non-[skip ci] tip.
        if "[skip ci]" not in message.lower():
            main_tip_shas.append(squash_sha)
            seed_promoted_main_refs(work, squash_sha)

    monkeypatch.setattr(repo.pr, "merge_now", mirrored_merge)

    if kind == "gitlab":
        real_hold = repo.pr.merge_hold
        _gl_map = {"behind": "need_rebase", "dirty": "conflict"}
        monkeypatch.setattr(
            repo.pr, "merge_hold", lambda n: _gl_map.get(real_hold(n), real_hold(n))
        )

    real_drive = _e2e._drive_queue  # pyright: ignore[reportPrivateUsage]
    monkeypatch.setattr(
        _e2e,
        "_drive_queue",
        lambda *a, **kw: real_drive(*a, **{**kw, "interval": 0}),
    )

    def _run_batch_ci_on_origin() -> None:
        """Evaluate CI on any newly pushed ``livery-queue/*`` branch on origin."""
        nonlocal first_batch_pending
        refs = git.ls_remote(work, f"refs/heads/{QUEUE_BRANCH_PREFIX}*")
        for ref_name, tip_sha in refs.items():
            if tip_sha in seen_batch_shas:
                continue
            seen_batch_shas.add(tip_sha)
            branch = ref_name.removeprefix("refs/heads/")
            # Evaluate the real synthesized git tree in origin.git: fails when
            # BOTH PR 1's test file and PR 3's semantic culprit file coexist.
            files = set(
                git_at(origin, "ls-tree", "-r", "--name-only", tip_sha).splitlines()
            )
            has_first = "packages/loop-echo/tests/test_queue_batched_first.py" in files
            has_culprit = (
                "packages/loop-echo/tests/test_queue_batched_culprit.py" in files
            )
            outcome: Literal["success", "failure"] = (
                "failure" if (has_first and has_culprit) else "success"
            )
            if first_batch_pending:
                # Leave the initial normal batch running in-flight so PR 4
                # (ci:urgent) genuinely preempts and cancels it mid-flight!
                first_batch_pending = False
                fake.push(
                    _e2e.E2E_OWNER,
                    _e2e.E2E_REPO,
                    branch,
                    outcome="hang",
                    sha=tip_sha,
                )
                continue
            fake.push(
                _e2e.E2E_OWNER,
                _e2e.E2E_REPO,
                branch,
                outcome=outcome,
                sha=tip_sha,
            )
            fake.settle(_e2e.E2E_OWNER, _e2e.E2E_REPO, tip_sha)
            if outcome == "success":
                prov, prov_why = read_batch_provenance(work, branch)
                assert not prov_why and prov is not None
                tip_tree = git_at(origin, "rev-parse", f"{tip_sha}:")
                run_id = max(
                    (r.id for r in state.runs.values() if r.head_sha == tip_sha),
                    default=1,
                )
                err = stamp_batch_proved_trees(
                    work,
                    tip_tree=tip_tree,
                    member_trees=prov.expected_trees,
                    branch=branch,
                    run_id=str(run_id),
                    sha=tip_sha,
                    legs=("ubuntu-latest-3.14",),
                )
                assert not err

    def fake_loop_fm(root: Path, *args: str, **kw: object) -> int:
        if args[0] == "queue.add":
            assert args[1].startswith("--pr="), f"expected --pr=<N>, got {args}"
            target_label = (
                _e2e.QUEUE_URGENT_LABEL if "--urgent" in args else _e2e.QUEUE_LABEL
            )
            repo.pr.add_labels(int(args[1].removeprefix("--pr=")), (target_label,))
            return 0
        if args[0] == "queue.tick":
            queue_tick(
                repo,
                mode="batched",
                root=root,
                forge_kind=kind,
                batch_window_seconds=0,
            )
            _run_batch_ci_on_origin()
            return 0
        raise AssertionError(f"unexpected _loop_fm call: {args}")

    monkeypatch.setattr(_e2e, "_loop_fm", fake_loop_fm)

    # Execute the full batched queue scenario end-to-end!
    _e2e._prove_queue_batched(work, kind)  # pyright: ignore[reportPrivateUsage]
    out = capsys.readouterr().out
    assert f"queue-batched: proven on {kind}" in out
    assert "all livery-queue/* branches deleted on remote" in out
    assert "direct tip" in out and "batch-member" in out
    assert "main-check=never: proven" in out

    # Urgent preemption actually cancelled the in-flight normal batch run!
    assert len(cancelled_runs) >= 1
    # 2 non-[skip ci] tips landed (urgent PR #4 and batch tip PR #2), and
    # neither booted any ci.yml/queue.yml push run on main!
    assert len(main_tip_shas) == 2
    for sha in main_tip_shas:
        assert not [
            r
            for r in repo.checks.runs(head_sha=sha)
            if r.event == "push" and r.workflow.endswith(("ci.yml", "queue.yml"))
        ]
    # Verify final PR states on forge: PR #4, #1, #2 Merged; PR #3 evicted/closed.
    assert state.prs[4].merged is True
    assert state.prs[1].merged is True
    assert state.prs[2].merged is True
    assert state.prs[3].merged is False and state.prs[3].state == "closed"
    assert _e2e.QUEUE_LABEL not in state.prs[3].labels
    assert _e2e.QUEUE_URGENT_LABEL not in state.prs[3].labels
