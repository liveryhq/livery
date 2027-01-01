"""The offline rig the speculative merge queue's rehearsals share.

Real ``git`` repositories, a bare origin and a clone of it, beside a
``FakeForge`` whose merges land on that origin, so a rehearsal drives the
real ``queue_tick`` in ``mode = "speculative"`` with no forge running.
"""

from __future__ import annotations

import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Literal

from livery import git
from livery.extensions.queue import (
    DEFAULT_LABEL,
    DEFAULT_URGENT_LABEL,
    GitBatchStateStore,
)
from livery.forge import Label, Protection, PullRequest, RepoConfig, Repository
from livery.forge.testing import FakeForge
from livery.workshop import (
    QUEUE_BRANCH_PREFIX,
    read_batch_provenance,
)
from livery.workshop._proved import stamp_batch_proved_trees


def patch_forge(obj: object, name: str, value: object) -> None:
    """Dynamically patch a fake forge method cleanly under strict typecheckers."""
    setattr(obj, name, value)


def git_at(cwd: Path, *args: str) -> str:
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


def speculative_workspace(
    tmp_path: Path, *, kind: Literal["gitea", "gitlab"]
) -> tuple[Path, Path]:
    """Create a bare origin repository and cloned speculative-queue workspace."""
    origin = tmp_path / "origin.git"
    work = tmp_path / "work"
    git_at(tmp_path, "init", "-q", "--bare", "--initial-branch=main", str(origin))
    git_at(tmp_path, "clone", "-q", str(origin), str(work))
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
    member = work / "packages" / "loop-echo"
    member.mkdir(parents=True)
    (member / "workshop.toml").write_text('name = "ci_e2e_spec-loop-echo"\n', "utf-8")
    git_at(work, "add", "-A")
    git_at(work, "commit", "-qm", "chore: seed speculative workspace")
    git_at(work, "push", "-q", "-u", "origin", "main")
    return origin, work


def open_real_pr(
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
    git_at(work, "checkout", "-q", "-B", branch, "origin/main")
    for rel, content in files.items():
        path = work / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        git_at(work, "add", rel)
    git_at(work, "commit", "-qm", title)
    sha = git_at(work, "rev-parse", "HEAD")
    git_at(work, "push", "-q", "-u", "origin", branch)
    git_at(work, "checkout", "-q", "main")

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
    git_at(origin, "update-ref", head_ref, sha)
    repo.pr.add_labels(pr.number, (DEFAULT_LABEL,))
    refreshed = repo.pr.get(pr.number)
    assert refreshed is not None
    return refreshed


def squash_branch_to_origin_main(
    origin: Path, branch: str, title: str, message: str
) -> str:
    """Apply *branch* onto *origin*'s ``main`` as a single-parent linear squash."""
    full = f"{title}\n\n{message}".strip() if message else title
    return _merge_in_origin(origin, "main", branch, full, squash=True)


def update_branch_in_origin(origin: Path, branch: str) -> str:
    """Merge *origin*'s ``main`` into *branch*, as a forge's update button does."""
    return _merge_in_origin(origin, branch, "main", f"Merge main into {branch}")


def _merge_in_origin(
    origin: Path, into: str, other: str, message: str, *, squash: bool = False
) -> str:
    """Move *into* to a commit that merges *other*, with no clone and no checkout."""
    ours = git.sha_of(origin, f"refs/heads/{into}")
    theirs = git.sha_of(origin, f"refs/heads/{other}")
    tree = git_at(origin, "merge-tree", "--write-tree", ours, theirs).splitlines()[0]
    parents = ("-p", ours) if squash else ("-p", ours, "-p", theirs)
    sha = git_at(origin, "commit-tree", tree.strip(), *parents, "-m", message)
    git_at(origin, "update-ref", f"refs/heads/{into}", sha)
    return sha


def remote_queue_branches(origin: Path) -> list[str]:
    """List any remaining ``refs/heads/livery-queue/*`` branches on *origin*."""
    out = git_at(origin, "for-each-ref", "--format=%(refname:short)", "refs/heads/")
    return [
        line.strip()
        for line in out.splitlines()
        if line.strip().startswith(QUEUE_BRANCH_PREFIX)
    ]


def mirrored_forge(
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
        squash_sha = squash_branch_to_origin_main(
            origin, pr_state.head_branch, title, message
        )
        state.branches["main"] = squash_sha
        fake.push("livery", "ci-e2e-spec", "main", outcome="success", sha=squash_sha)
        fake.settle("livery", "ci-e2e-spec", squash_sha)
        merged_calls.append((number, title, message))

    patch_forge(repo.pr, "merge_now", _mirrored_merge)

    if kind == "gitlab":
        patch_forge(repo.pr, "head_ref", lambda n: f"refs/merge-requests/{n}/head")
        real_hold = repo.pr.merge_hold
        _gl_map = {"behind": "need_rebase", "dirty": "conflict"}
        patch_forge(
            repo.pr, "merge_hold", lambda n: _gl_map.get(real_hold(n), real_hold(n))
        )

    return fake, repo, merged_calls


def trigger_ci_for_active_trains(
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
        remote_tip = git_at(origin, "rev-parse", f"refs/heads/{slot.branch}")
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


def linear_commits_since(origin: Path, base_sha: str) -> list[tuple[str, str, str]]:
    """Return ``(commit_sha, tree_sha, message)`` for commits since *base_sha*."""
    shas = [
        line.strip()
        for line in git_at(
            origin, "rev-list", "--reverse", f"{base_sha}..refs/heads/main"
        ).splitlines()
        if line.strip()
    ]
    out: list[tuple[str, str, str]] = []
    for sha in shas:
        parents = git_at(origin, "rev-list", "--parents", "-n", "1", sha).split()[1:]
        assert len(parents) == 1, f"expected linear single-parent commit, got {parents}"
        tree = git_at(origin, "rev-parse", f"{sha}^{{tree}}")
        msg = git_at(origin, "log", "-1", "--format=%B", sha)
        out.append((sha, tree, msg))
    return out
