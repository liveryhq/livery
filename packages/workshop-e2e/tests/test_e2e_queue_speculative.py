"""Offline end-to-end speculative merge queue rehearsals (Phase 5).

Drives real ``git`` repositories (bare origin + clone, real ``git merge-tree``
and ``git commit-tree`` via ``GitBatchBuilder``, real ``refs/workshop/queue/*``
and ``refs/workshop/proved/trees`` via ``GitBatchStateStore``) against
``FakeForge`` across both Gitea and GitLab lanes using the real ``queue_tick``
engine in ``mode = "speculative"``.

Failure/cascade-cancel rehearsal comes first, followed by overlap green landing.
"""

from __future__ import annotations

import subprocess
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Literal

import pytest

from livery import git
from livery.extensions.queue import (
    DEFAULT_LABEL,
    DEFAULT_URGENT_LABEL,
    GitBatchStateStore,
    queue_status,
    queue_tick,
)
from livery.footman import Failed
from livery.forge import Label, Protection, PullRequest, RepoConfig, Repository
from livery.forge.testing import FakeForge
from livery.workshop import (
    QUEUE_BRANCH_PREFIX,
    BatchProvenance,
    ProvedTree,
    read_batch_provenance,
    read_proved_tree,
    state_store,
    write_batch_provenance,
)
from livery.workshop._proved import stamp_batch_proved_trees
from livery.workshop_e2e import _e2e, _e2e_rows


def _patch(obj: object, name: str, value: object) -> None:
    """Dynamically patch a fake forge method cleanly under strict typecheckers."""
    setattr(obj, name, value)


def _git(cwd: Path, *args: str) -> str:
    """Run an unsigned git command in *cwd* and return stripped stdout."""
    result = subprocess.run(
        [
            "git",
            "-c",
            "user.name=Queue E2E Bot",
            "-c",
            "user.email=queue-e2e@example.test",
            "-c",
            "commit.gpgsign=false",
            *args,
        ],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
    )
    return result.stdout.strip()


def _init_speculative_workspace(
    tmp_path: Path, *, kind: Literal["gitea", "gitlab"]
) -> tuple[Path, Path]:
    """Create a bare origin repository and cloned speculative-queue workspace."""
    origin = tmp_path / "origin.git"
    work = tmp_path / "work"
    _git(tmp_path, "init", "-q", "--bare", "--initial-branch=main", str(origin))
    _git(tmp_path, "clone", "-q", str(origin), str(work))
    (work / "workshop.toml").write_text(
        '[workspace]\nname = "ci-e2e-spec"\nnamespace = "ci_e2e_spec"\n'
        'extensions = ["queue"]\n'
        'authors = [{ name = "A", email = "a@example.test" }]\n'
        f'\n[forge]\nkind = "{kind}"\nowner = "livery"\n'
        '\n[ci]\nmain-check = "never"\n'
        '\n[queue]\nmode = "speculative"\nmax-batch-size = 2\nmax-speculative = 2\n'
        "batch-window-seconds = 0\n",
        encoding="utf-8",
    )
    (work / "README.md").write_text("seed\n", encoding="utf-8")
    _git(work, "add", "-A")
    _git(work, "commit", "-qm", "chore: seed speculative workspace")
    _git(work, "push", "-q", "-u", "origin", "main")
    return origin, work


def _open_real_pr(
    origin: Path,
    work: Path,
    fake: FakeForge,
    repo: Repository,
    *,
    kind: Literal["gitea", "gitlab"],
    branch: str,
    files: dict[str, str],
    title: str,
    body: str = "",
) -> PullRequest:
    """Create a real git branch off ``main``, push to origin & FakeForge, and queue."""
    _git(work, "checkout", "-q", "-B", branch, "origin/main")
    for rel, content in files.items():
        path = work / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        _git(work, "add", rel)
    _git(work, "commit", "-qm", title)
    sha = _git(work, "rev-parse", "HEAD")
    _git(work, "push", "-q", "-u", "origin", branch)
    _git(work, "checkout", "-q", "main")

    fake.push("livery", "ci-e2e-spec", branch, outcome="success", sha=sha)
    fake.settle("livery", "ci-e2e-spec", sha)
    pr = repo.pr.open(branch, "main", title, body)
    # Mirror the forge's PR head ref on bare origin so GitBatchBuilder fetches
    # via repo.pr.head_ref(n) exactly as on Gitea/GitLab!
    head_ref = (
        f"refs/merge-requests/{pr.number}/head"
        if kind == "gitlab"
        else f"refs/pull/{pr.number}/head"
    )
    _git(origin, "update-ref", head_ref, sha)
    repo.pr.add_labels(pr.number, (DEFAULT_LABEL,))
    refreshed = repo.pr.get(pr.number)
    assert refreshed is not None
    return refreshed


def _squash_branch_to_origin_main(
    origin: Path, branch: str, title: str, message: str
) -> str:
    """Apply *branch* onto *origin*'s ``main`` as a single-parent linear squash."""
    main_sha = _git(origin, "rev-parse", "refs/heads/main")
    branch_sha = _git(origin, "rev-parse", f"refs/heads/{branch}")
    mb = _git(origin, "merge-base", main_sha, branch_sha)
    tree = (
        _git(
            origin,
            "merge-tree",
            "--write-tree",
            f"--merge-base={mb}",
            main_sha,
            branch_sha,
        )
        .splitlines()[0]
        .strip()
    )
    full = f"{title}\n\n{message}".strip() if message else title
    sha = _git(origin, "commit-tree", tree, "-p", main_sha, "-m", full)
    _git(origin, "update-ref", "refs/heads/main", sha)
    return sha


def _remote_queue_branches(origin: Path) -> list[str]:
    """List any remaining ``refs/heads/livery-queue/*`` branches on *origin*."""
    out = _git(origin, "for-each-ref", "--format=%(refname:short)", "refs/heads/")
    return [
        line.strip()
        for line in out.splitlines()
        if line.strip().startswith(QUEUE_BRANCH_PREFIX)
    ]


def _setup_mirrored_forge(
    origin: Path,
    work: Path,
    *,
    kind: Literal["gitea", "gitlab"],
) -> tuple[FakeForge, Repository, list[tuple[int, str, str]]]:
    """Create a FakeForge repo whose merges apply real linear squashes to *origin*."""
    fake = FakeForge()
    repo = fake.create_repo("livery", "ci-e2e-spec", private=False)
    repo.configure(
        RepoConfig(
            labels=(
                Label(name=DEFAULT_LABEL, color="0e8a16", description="queued"),
                Label(name=DEFAULT_URGENT_LABEL, color="d93f0b", description="urgent"),
            )
        )
    )
    fake.set_protection(
        "livery",
        "ci-e2e-spec",
        "main",
        Protection(required_contexts=("gate",), block_on_outdated=False),
    )
    state = fake._repos[("livery", "ci-e2e-spec")]
    base_sha = git.head_sha(work)
    fake.push("livery", "ci-e2e-spec", "main", outcome="success", sha=base_sha)
    fake.settle("livery", "ci-e2e-spec", base_sha)

    merged_calls: list[tuple[int, str, str]] = []
    real_merge_now = repo.pr.merge_now

    def _mirrored_merge(
        number: int,
        *,
        title: str,
        message: str = "",
        expected_head: str = "",
    ) -> None:
        pr_state = state.prs[number]
        real_merge_now(
            number, title=title, message=message, expected_head=expected_head
        )
        squash_sha = _squash_branch_to_origin_main(
            origin, pr_state.head_branch, title, message
        )
        state.branches["main"] = squash_sha
        fake.push("livery", "ci-e2e-spec", "main", outcome="success", sha=squash_sha)
        fake.settle("livery", "ci-e2e-spec", squash_sha)
        merged_calls.append((number, title, message))

    _patch(repo.pr, "merge_now", _mirrored_merge)

    if kind == "gitlab":
        _patch(repo.pr, "head_ref", lambda n: f"refs/merge-requests/{n}/head")
        real_hold = repo.pr.merge_hold
        _gl_map = {"behind": "need_rebase", "dirty": "conflict"}
        _patch(repo.pr, "merge_hold", lambda n: _gl_map.get(real_hold(n), real_hold(n)))

    return fake, repo, merged_calls


def _trigger_ci_for_active_trains(
    origin: Path,
    work: Path,
    fake: FakeForge,
    repo: Repository,
    *,
    evaluate_tree: Callable[[str], Literal["success", "failure"]],
    settle_slots: set[int] | None = None,
) -> None:
    """Start (and optionally settle) FakeForge CI runs for real pushed train tips."""
    store = GitBatchStateStore(work)
    state = store.read()
    for idx, slot in enumerate(state.slots, start=1):
        # Verify the synthetic train branch actually exists on bare origin!
        remote_tip = _git(origin, "rev-parse", f"refs/heads/{slot.branch}")
        assert remote_tip == slot.tip_sha
        existing_runs = repo.checks.runs(head_sha=slot.tip_sha)
        if not existing_runs:
            outcome = evaluate_tree(slot.tip_sha)
            fake.push(
                "livery",
                "ci-e2e-spec",
                slot.branch,
                outcome=outcome,
                sha=slot.tip_sha,
            )
        if settle_slots is None or idx in settle_slots:
            fake.settle("livery", "ci-e2e-spec", slot.tip_sha)
            if evaluate_tree(slot.tip_sha) == "success":
                prov, why = read_batch_provenance(work, slot.branch)
                assert not why and prov is not None
                assert prov.expected_trees
                stamp_batch_proved_trees(
                    work,
                    tip_tree=prov.expected_trees[-1],
                    member_trees=prov.expected_trees[:-1],
                    branch=slot.branch,
                    run_id=f"run-{slot.batch_id}",
                    sha=slot.tip_sha,
                    legs=("ubuntu-latest",),
                )


def _linear_commits_since(origin: Path, base_sha: str) -> list[tuple[str, str, str]]:
    """Return ``(commit_sha, tree_sha, message)`` for commits since *base_sha*."""
    shas = [
        line.strip()
        for line in _git(
            origin, "rev-list", "--reverse", f"{base_sha}..refs/heads/main"
        ).splitlines()
        if line.strip()
    ]
    out: list[tuple[str, str, str]] = []
    for sha in shas:
        parents = _git(origin, "rev-list", "--parents", "-n", "1", sha).split()[1:]
        assert len(parents) == 1, f"expected linear single-parent commit, got {parents}"
        tree = _git(origin, "rev-parse", f"{sha}^{{tree}}")
        msg = _git(origin, "log", "-1", "--format=%B", sha)
        out.append((sha, tree, msg))
    return out


# --- 1. Failure & cascade-cancel rehearsal FIRST (gitea + gitlab) ---------


@pytest.mark.parametrize("kind", ["gitea", "gitlab"])
def test_e2e_speculative_cascade_cancel_bisect_and_rebuild(
    kind: Literal["gitea", "gitlab"], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Train #1 failure cancels Train #2, bisects/evicts culprit, rebuilds & lands."""
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    origin, work = _init_speculative_workspace(tmp_path, kind=kind)
    base_sha = git.head_sha(work)
    fake, repo, _merged = _setup_mirrored_forge(origin, work, kind=kind)

    pr1 = _open_real_pr(
        origin,
        work,
        fake,
        repo,
        kind=kind,
        branch="feat/alpha",
        files={"alpha.txt": "alpha\n"},
        title="feat: alpha",
    )
    pr2 = _open_real_pr(
        origin,
        work,
        fake,
        repo,
        kind=kind,
        branch="feat/beta-semantic-bad",
        files={"beta.txt": "breaks-with-alpha\n"},
        title="feat: beta semantic conflict",
    )
    pr3 = _open_real_pr(
        origin,
        work,
        fake,
        repo,
        kind=kind,
        branch="feat/gamma",
        files={"gamma.txt": "gamma\n"},
        title="feat: gamma",
    )
    pr4 = _open_real_pr(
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
            _git(origin, "ls-tree", "-r", "--name-only", tip_sha).splitlines()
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
    assert set(_remote_queue_branches(origin)) == {train1.branch, train2.branch}

    # Verify Train #2's BatchProvenance carries Train #1's branch in extra_bases.
    prov2, why2 = read_batch_provenance(work, train2.branch)
    assert not why2 and prov2 is not None
    assert train1.branch in prov2.extra_bases

    # Verify queue_status reports train numbers cleanly.
    status_rows = queue_status(repo, mode="speculative", forge_kind=kind, root=work)
    assert status_rows[0].batch_role == "train #1 [2 PRs, running]"
    assert status_rows[2].batch_role == "train #2 [2 PRs, speculative]"

    # Train #1 settles RED while Train #2 is still running!
    _trigger_ci_for_active_trains(
        origin, work, fake, repo, evaluate_tree=_ci_verdict, settle_slots={1}
    )
    train2_runs = repo.checks.runs(head_sha=train2.tip_sha)
    assert train2_runs and train2_runs[0].status != "completed"
    cancelled_runs: list[int] = []
    orig_cancel = repo.checks.cancel_run

    def _record_cancel(run_id: int) -> None:
        cancelled_runs.append(run_id)
        orig_cancel(run_id)

    _patch(repo.checks, "cancel_run", _record_cancel)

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
    assert train2.branch not in _remote_queue_branches(origin)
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
        _trigger_ci_for_active_trains(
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
    commits = _linear_commits_since(origin, base_sha)
    assert len(commits) == 3
    final_files = set(
        _git(origin, "ls-tree", "-r", "--name-only", "refs/heads/main").splitlines()
    )
    assert {"alpha.txt", "gamma.txt", "delta.txt"} <= final_files
    assert "beta.txt" not in final_files
    assert _remote_queue_branches(origin) == []
    assert store.read().slots == ()

    # Every landed main commit tree is covered in refs/workshop/proved/trees!
    proved_store = state_store(work)
    for _sha, tree, _msg in commits:
        found, why = read_proved_tree(work, tree, store=proved_store)
        assert not why and found is not None


# --- 2. Overlap green landing rehearsal (gitea + gitlab) ------------------


@pytest.mark.parametrize("kind", ["gitea", "gitlab"])
def test_e2e_speculative_overlap_landing_on_green(
    kind: Literal["gitea", "gitlab"], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Both trains green -> Train #1 + promoted Train #2 land in ONE single tick."""
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    origin, work = _init_speculative_workspace(tmp_path, kind=kind)
    base_sha = git.head_sha(work)
    fake, repo, merged_calls = _setup_mirrored_forge(origin, work, kind=kind)

    pr1 = _open_real_pr(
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
    pr2 = _open_real_pr(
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
    pr3 = _open_real_pr(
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
    pr4 = _open_real_pr(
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
        _git(origin, "ls-tree", "-r", "--name-only", train2.tip_sha).splitlines()
    )
    assert {"one.txt", "two.txt", "three.txt", "four.txt"} <= train2_files

    # Settle BOTH Train #1 AND Train #2 green and stamp proved/trees for both!
    _trigger_ci_for_active_trains(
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
    assert _remote_queue_branches(origin) == []

    # Verify linear single-parent squashes, [skip ci] placement, and proved/trees!
    assert [num for num, _t, _m in merged_calls] == [1, 2, 3, 4]
    assert "[skip ci]" in merged_calls[0][2]
    assert "[skip ci]" not in merged_calls[1][2]
    assert "[skip ci]" in merged_calls[2][2]
    assert "[skip ci]" not in merged_calls[3][2]

    commits = _linear_commits_since(origin, base_sha)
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


# --- 3. Live scenario wiring, refusals, and full _prove_queue_speculative ----


def test_queue_speculative_scenario_selection_contract_and_eat_dev_wheels(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Scenario selection, mode conflict refusals, and speculative contract wiring."""
    with pytest.raises(Failed, match="main-check = 'never'"):
        _e2e.scenarios_for("queue-speculative,verified-skip")
    with pytest.raises(Failed, match="main-check = 'never'"):
        _e2e.scenarios_for("queue-speculative,develop")
    with pytest.raises(Failed, match="cannot run in the same pass"):
        _e2e.scenarios_for("queue,queue-speculative")
    with pytest.raises(Failed, match="cannot run in the same pass"):
        _e2e.scenarios_for("queue-batched,queue-speculative")

    assert _e2e.QUEUE_SPECULATIVE_SCENARIO not in _e2e.SETS["all"]
    spec_only = _e2e.scenarios_for("queue-speculative")
    assert [s.name for s in spec_only] == ["birth", "members", "queue-speculative"]
    assert not _e2e.daemon_needed(spec_only)

    (tmp_path / "workshop.toml").write_text(
        '[workspace]\nextensions = ["queue"]\n[ci]\nmain-check = "never"\n'
        '[queue]\nmode = "batched"\n',
        encoding="utf-8",
    )
    with pytest.raises(Failed, match="expected 'speculative'"):
        _e2e._require_queue_contract(tmp_path, expected_mode="speculative")  # pyright: ignore[reportPrivateUsage]
    (tmp_path / "workshop.toml").write_text(
        '[workspace]\nextensions = ["queue"]\n[ci]\nmain-check = "never"\n'
        '[queue]\nmode = "speculative"\n',
        encoding="utf-8",
    )
    _e2e._require_queue_contract(tmp_path, expected_mode="speculative")  # pyright: ignore[reportPrivateUsage]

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

    _e2e._eat_dev_wheels(tmp_path, {}, with_queue=True, queue_mode="speculative")  # pyright: ignore[reportPrivateUsage]
    contract = (tmp_path / "workshop.toml").read_text("utf-8")
    assert 'main-check = "never"\n' in contract
    assert 'mode = "speculative"\n' in contract
    assert "max-batch-size = 2\n" in contract
    assert "max-speculative = 2\n" in contract
    assert "batch-window-seconds = 0\n" in contract

    # Idempotent upgrade from batched mode keeps single key entries.
    (tmp_path / "workshop.toml").write_text(
        contract.replace('mode = "speculative"', 'mode = "batched"').replace(
            "max-speculative = 2\n", ""
        ),
        encoding="utf-8",
    )
    _e2e._eat_dev_wheels(tmp_path, {}, with_queue=True, queue_mode="speculative")  # pyright: ignore[reportPrivateUsage]
    upgraded = (tmp_path / "workshop.toml").read_text("utf-8")
    assert upgraded.count('mode = "speculative"') == 1
    assert upgraded.count("max-batch-size = 2") == 1
    assert upgraded.count("max-speculative = 2") == 1
    assert upgraded.count("batch-window-seconds = 0") == 1


def test_require_speculative_overlap_and_direct_proved_tree_refusals(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Refusal checks for speculative overlap and direct proved/trees helpers."""
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    _origin, work = _init_speculative_workspace(tmp_path, kind="gitea")
    base_sha = git.head_sha(work)
    base_tree = _git(work, "rev-parse", f"{base_sha}:")

    # Refusal: fewer than 2 active livery-queue/* branches.
    with pytest.raises(Failed, match="expected at least 2 concurrent"):
        _e2e._require_speculative_overlap(work)  # pyright: ignore[reportPrivateUsage]

    b1 = f"{QUEUE_BRANCH_PREFIX}batch-111111111111"
    b2 = f"{QUEUE_BRANCH_PREFIX}batch-222222222222"
    _git(work, "push", "-q", "origin", f"{base_sha}:refs/heads/{b1}")
    _git(work, "push", "-q", "origin", f"{base_sha}:refs/heads/{b2}")

    # Refusal: branches exist but provenance missing.
    with pytest.raises(Failed, match="missing batch provenance"):
        _e2e._require_speculative_overlap(work)  # pyright: ignore[reportPrivateUsage]

    # Refusal: provenance exists but extra_bases does not chain train #1.
    assert not write_batch_provenance(
        work,
        BatchProvenance(
            batch_id="111111111111",
            branch=b1,
            base_sha=base_sha,
            members=(1, 2),
            member_bases=("a1", "a2"),
            expected_trees=(base_tree,),
        ),
    )
    assert not write_batch_provenance(
        work,
        BatchProvenance(
            batch_id="222222222222",
            branch=b2,
            base_sha=base_sha,
            members=(3, 4),
            member_bases=("a3", "a4"),
            expected_trees=(base_tree,),
        ),
    )
    with pytest.raises(Failed, match=r"BatchProvenance\.extra_bases"):
        _e2e._require_speculative_overlap(work)  # pyright: ignore[reportPrivateUsage]

    # Happy path: train #2 extra_bases names train #1.
    assert not write_batch_provenance(
        work,
        BatchProvenance(
            batch_id="222222222222",
            branch=b2,
            base_sha=base_sha,
            members=(3, 4),
            member_bases=("a3", "a4"),
            expected_trees=(base_tree,),
            extra_bases=(b1,),
        ),
    )
    assert _e2e._require_speculative_overlap(work) == (b1, b2)  # pyright: ignore[reportPrivateUsage]

    # Direct proved/trees refusals -> pass.
    with pytest.raises(Failed, match="missing from proved/trees"):
        _e2e._require_direct_proved_tree(work, sha=base_sha)  # pyright: ignore[reportPrivateUsage]

    store = state_store(work)
    trees_series = git.Series("proved/trees")
    wrong = ProvedTree(
        tree=base_tree,
        branch="livery-queue-batch-111111111111",
        run="1",
        sha=base_sha,
        legs=("ubuntu-latest-3.14",),
        kind="batch-member",
        batch_tree="f" * 40,
    )
    assert not trees_series.put(
        store, {f"{base_tree}.json": wrong.to_dict()}, message="test: wrong kind"
    )
    with pytest.raises(Failed, match="expected 'direct'"):
        _e2e._require_direct_proved_tree(work, sha=base_sha)  # pyright: ignore[reportPrivateUsage]

    assert not stamp_batch_proved_trees(
        work,
        tip_tree=base_tree,
        member_trees=(),
        branch=b1,
        run_id="2",
        sha=base_sha,
        legs=("ubuntu-latest-3.14",),
    )
    _e2e._require_direct_proved_tree(work, sha=base_sha)  # pyright: ignore[reportPrivateUsage]


@pytest.mark.parametrize("kind", ["gitea", "gitlab"])
def test_prove_queue_speculative_scenario_end_to_end(
    kind: Literal["gitea", "gitlab"],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Full ``--scenario=queue-speculative`` rehearsal across Gitea & GitLab."""
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    origin, work = _init_speculative_workspace(tmp_path, kind=kind)
    fake = FakeForge()
    repo = fake.create_repo(_e2e.E2E_OWNER, _e2e.E2E_REPO, private=False)
    repo.configure(
        RepoConfig(
            labels=(
                Label(name=DEFAULT_LABEL, color="0e8a16", description="queued"),
                Label(name=DEFAULT_URGENT_LABEL, color="d93f0b", description="urgent"),
            )
        )
    )
    state = fake._repos[(_e2e.E2E_OWNER, _e2e.E2E_REPO)]
    base_sha = git.head_sha(work)
    fake.push(_e2e.E2E_OWNER, _e2e.E2E_REPO, "main", outcome="success", sha=base_sha)
    fake.settle(_e2e.E2E_OWNER, _e2e.E2E_REPO, base_sha)

    seen_batch_shas: set[str] = set()
    cancelled_runs: list[int] = []
    main_tip_shas: list[str] = []
    phase_b_train2_hung = False

    orig_cancel = repo.checks.cancel_run

    def tracked_cancel(run_id: int, *, force: bool = False) -> None:
        cancelled_runs.append(run_id)
        orig_cancel(run_id, force=force)

    monkeypatch.setattr(repo.checks, "cancel_run", tracked_cancel)

    real_push_force = git.push_force

    def push_and_pr_ci(root: Path, branch: str) -> None:
        real_push_force(root, branch)
        sha = git.head_sha(root)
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

    def _seed_promoted_main(sha: str) -> None:
        from livery.workshop import _ci_context, _proved

        run_ctx = _ci_context.RunContext(
            kind, "77", "workflow_dispatch", "refs/heads/main"
        )
        orig_ctx = _ci_context.run_context
        _ci_context.run_context = lambda environ=None: run_ctx
        try:
            store = state_store(work)
            obs = _proved.Observation(
                step="test.pytest",
                target="packages/loop-echo",
                verdict=_proved.GREEN,
                fingerprint="fp-1",
                platform=_proved.Platform(os="Linux", image="img", python="3.14.0"),
                run="77",
                sha=sha,
                branch="main",
            )
            assert (
                _proved.write_observations(
                    work, [obs], base="main", leg="test-ubuntu-latest-3.14"
                )
                == ""
            )
            cov_series = _e2e_rows.COVERAGE_RECORD.series(
                "main", "test-ubuntu-latest-3.14"
            )
            assert (
                cov_series.put(
                    store,
                    {
                        "packages-loop-echo.json": {
                            "unit": "packages/loop-echo",
                            "run": "77",
                            "sha": sha,
                            "closure": "c1",
                            "when": "2026-12-20T00:00:00+00:00",
                        }
                    },
                    message="coverage: promote main",
                )
                == ""
            )
        finally:
            _ci_context.run_context = orig_ctx

    def mirrored_merge(
        number: int, *, title: str, message: str = "", expected_head: str = ""
    ) -> None:
        pr_state = state.prs[number]
        real_merge_now(
            number, title=title, message=message, expected_head=expected_head
        )
        squash_sha = _squash_branch_to_origin_main(
            origin, pr_state.head_branch, title, message
        )
        state.branches["main"] = squash_sha
        if "[skip ci]" not in message.lower():
            main_tip_shas.append(squash_sha)
            _seed_promoted_main(squash_sha)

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
        lambda *a, **kw: real_drive(*a, **{**kw, "interval": 0, "timeout": 120.0}),
    )

    def _run_batch_ci_on_origin() -> None:
        nonlocal phase_b_train2_hung
        refs = git.ls_remote(work, f"refs/heads/{QUEUE_BRANCH_PREFIX}*")
        for ref_name, tip_sha in refs.items():
            if tip_sha in seen_batch_shas:
                continue
            seen_batch_shas.add(tip_sha)
            branch = ref_name.removeprefix("refs/heads/")
            files = set(
                _git(origin, "ls-tree", "-r", "--name-only", tip_sha).splitlines()
            )
            has_b1 = "packages/loop-echo/tests/test_queue_spec_b1.py" in files
            has_b2 = "packages/loop-echo/tests/test_queue_spec_b2_culprit.py" in files
            has_b3 = (
                "packages/loop-echo/tests/test_queue_spec_b3_downstream.py" in files
            )
            if not phase_b_train2_hung and has_b1 and has_b2 and has_b3:
                # Leave Phase B's initial Train #2 running while Train #1 fails so
                # cascade-cancel genuinely cancels its in-flight run!
                phase_b_train2_hung = True
                fake.push(
                    _e2e.E2E_OWNER,
                    _e2e.E2E_REPO,
                    branch,
                    outcome="hang",
                    sha=tip_sha,
                )
                continue
            outcome: Literal["success", "failure"] = (
                "failure" if (has_b1 and has_b2) else "success"
            )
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
                tip_tree = _git(origin, "rev-parse", f"{tip_sha}:")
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
            repo.pr.add_labels(int(args[1].removeprefix("--pr=")), (_e2e.QUEUE_LABEL,))
            return 0
        if args[0] == "queue.tick":
            queue_tick(
                repo,
                mode="speculative",
                max_batch_size=2,
                max_speculative=2,
                batch_window_seconds=0,
                forge_kind=kind,
                root=root,
            )
            _run_batch_ci_on_origin()
            return 0
        raise AssertionError(f"unexpected _loop_fm call: {args}")

    monkeypatch.setattr(_e2e, "_loop_fm", fake_loop_fm)

    _e2e._prove_queue_speculative(work, kind)  # pyright: ignore[reportPrivateUsage]
    out = capsys.readouterr().out
    assert f"queue-speculative: proven on {kind}" in out
    assert out.count("speculative overlap:") == 2
    assert len(cancelled_runs) >= 1
    # 4 non-[skip ci] main tips landed (a2, a4, b1, b3), all with zero
    # ci.yml/queue.yml push runs on main!
    assert len(main_tip_shas) == 4
    for sha in main_tip_shas:
        assert not [
            r
            for r in repo.checks.runs(head_sha=sha)
            if r.event == "push" and r.workflow.endswith(("ci.yml", "queue.yml"))
        ]
    for merged_num in (1, 2, 3, 4, 5, 7):
        assert state.prs[merged_num].merged is True
    assert state.prs[6].merged is False and state.prs[6].state == "closed"
    assert DEFAULT_LABEL not in state.prs[6].labels
