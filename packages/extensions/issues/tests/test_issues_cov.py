"""Additional statement- and branch-coverage tests for livery-extensions-issues."""

from __future__ import annotations

import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from livery import git
from livery.extensions.issues import (
    _core,
    branch_name,
    resolve_closes,
)
from livery.footman import Failed
from livery.footman import _compose as compose
from livery.footman import _registry as footman_registry
from livery.footman._registry import Group
from livery.footman.testing import Runner
from livery.forge import ForgeError, Issue
from livery.forge.testing import FakeForge

with footman_registry.capture():
    compose.plugin("livery.extensions.issues")
    import livery.workshop._env_tasks
    import livery.workshop._graph  # noqa: F401
from livery.extensions.issues import _tasks as issue_tasks
from livery.extensions.issues._tasks import (
    issue_close,
    issue_create,
    issue_show,
    issue_stop,
)

_FAILURES = (SystemExit, Failed)


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, capture_output=True, text=True, check=True
    ).stdout


def _instance(tmp_path: Path) -> Path:
    origin = tmp_path / "origin.git"
    origin.mkdir()
    _git(origin, "init", "--bare", "--initial-branch=main")
    root = tmp_path / "ws"
    _git(tmp_path, "clone", str(origin), "ws")
    _git(root, "config", "user.name", "Test")
    _git(root, "config", "user.email", "test@acme.test")
    (root / "workshop.toml").write_text(
        '[workspace]\nname = "demo"\nextensions = ["issues"]\n\n'
        '[forge]\nkind = "github"\nowner = "willemkokke"\n',
        encoding="utf-8",
    )
    (root / "seed.txt").write_text("s\n", encoding="utf-8")
    _git(root, "add", "-A")
    _git(root, "commit", "-m", "chore: seed")
    _git(root, "push", "-u", "origin", "main")
    return root


def _tree_with_issues() -> Group:
    from livery.extensions.workflow import _start, _submit

    base = Group("root")
    base.tasks["start"] = _start.start
    submit_grp = Group("submit", help="Submit")
    submit_grp.tasks["default"] = _submit.submit_default
    base.groups["submit"] = submit_grp
    with footman_registry.capture() as tree:
        compose.include(base)
        compose.plugin("livery.extensions.issues")
    return tree


@pytest.fixture()
def cov_rig(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, FakeForge]:
    root = _instance(tmp_path)
    fake = FakeForge()
    fake.create_repo("willemkokke", "livery", private=True, description="t")
    repo = fake.repository("willemkokke", "livery")
    monkeypatch.setattr("livery.workshop.workspace_root", lambda start=None: root)
    monkeypatch.setattr(
        "livery.workshop._extensions.workspace_root", lambda start=None: root
    )
    monkeypatch.setattr("livery.workshop.this_repository", lambda _root: repo)
    monkeypatch.setattr(
        "livery.workshop._forge_lane.this_repository", lambda _root: repo
    )
    monkeypatch.setattr(issue_tasks, "workspace_root", lambda start=None: root)
    monkeypatch.setattr(issue_tasks, "this_repository", lambda _root: repo)
    monkeypatch.setattr(issue_tasks, "_me", lambda _repo: "fake-user")
    monkeypatch.setattr("livery.footman.data_dir", lambda: tmp_path / "home")
    monkeypatch.chdir(root)
    return root, fake


def test_core_resolve_closes_matching_and_plain_branches(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """--closes with a plain branch or matching branch prints no disagreement note."""
    fake = FakeForge()
    fake.create_repo("acme", "demo", private=True, description="t")
    repo = fake.repository("acme", "demo")
    created = repo.issue.create("target issue")

    # Plain branch (parsed is None) with explicit --closes.
    assert resolve_closes(repo, "docs/plain-branch", created.number) == created.number
    # Matching issue branch (parsed == closes_flag) with explicit --closes.
    assert (
        resolve_closes(repo, f"feat/{created.number}-target", created.number)
        == created.number
    )
    assert "beats the branch's" not in capsys.readouterr().out


def test_core_issue_kind_override_and_non_kind_labels() -> None:
    """_issue_kind honors explicit override and skips non-kind / unknown labels."""
    assert _core._issue_kind(("kind/docs",), "fix") == "fix"
    assert _core._issue_kind(("priority/high", "kind/unknown", "kind/chore"), "") == (
        "chore"
    )
    assert _core._issue_kind(("priority/high", "kind/unknown"), "") == "feat"


def test_me_resolves_identity_handles_missing_workspace_and_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """_me returns forge whoami, or empty when outside workspace or on error."""
    fake = FakeForge()
    fake.create_repo("acme", "demo", private=True, description="t")
    repo = fake.repository("acme", "demo")

    monkeypatch.setattr(issue_tasks, "workspace_root", lambda start=None: tmp_path)
    monkeypatch.setattr(
        issue_tasks, "this_forge", lambda _root: SimpleNamespace(whoami=lambda: "alice")
    )
    assert issue_tasks._me(repo) == "alice"

    monkeypatch.setattr(issue_tasks, "workspace_root", lambda start=None: None)
    assert issue_tasks._me(repo) == ""

    def _boom(_root: Path) -> object:
        raise RuntimeError("offline")

    monkeypatch.setattr(issue_tasks, "workspace_root", lambda start=None: tmp_path)
    monkeypatch.setattr(issue_tasks, "this_forge", _boom)
    assert issue_tasks._me(repo) == ""


def test_issue_show_empty_body_and_issue_create_without_url(
    cov_rig: tuple[Path, FakeForge],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """issue.show skips empty body output; issue.create omits blank URL."""
    _root, fake = cov_rig
    repo = fake.repository("willemkokke", "livery")
    empty = repo.issue.create("empty body issue", body="   ")

    issue_show(str(empty.number))
    out = capsys.readouterr().out
    assert f"#{empty.number}  empty body issue" in out

    # issue.create when forge returns an Issue with empty url.
    import livery.forge.testing._fake as fake_module

    no_url_issue = Issue(
        number=99,
        title="url-less issue",
        body="",
        state="open",
        labels=("kind/feat",),
        assignees=(),
        url="",
    )
    with monkeypatch.context() as mp:
        mp.setattr(fake_module._FakeIssues, "create", lambda *_a, **_k: no_url_issue)
        issue_create("url-less issue")
    created_out = capsys.readouterr().out
    assert created_out.strip() == "filed #99: url-less issue"


def test_issue_stop_when_merged_lookup_fails_and_when_issue_already_closed(
    cov_rig: tuple[Path, FakeForge],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """issue.stop survives ForgeError on merged lookup and skips unassign if closed."""
    root, fake = cov_rig
    repo = fake.repository("willemkokke", "livery")
    created = repo.issue.create("closed stop")
    branch = branch_name("feat", created.number, created.title)
    git.create_branch(root, branch)
    (root / "work.txt").write_text("w\n", encoding="utf-8")
    git.commit_all(root, "feat: work")
    _git(root, "push", "-u", "origin", branch)

    # Close the issue so state != "open" (covers 435->442), and make
    # merged_pull_request raise ForgeError (covers 407-408).
    repo.issue.close(created.number)

    def _fail_merged(_repo: object, _root: Path, _branch: str) -> None:
        raise ForgeError("transient forge outage")

    monkeypatch.setattr("livery.extensions.workflow.merged_pull_request", _fail_merged)
    issue_stop(str(created.number))
    out = capsys.readouterr().out
    assert f"stopped #{created.number}" in out
    assert "unassigned" not in out
    assert not git.local_branch_exists(root, branch)


def test_issue_close_merged_keeps_local_extra_commits_and_handles_remote_only_closed(
    cov_rig: tuple[Path, FakeForge],
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Merged close keeps extra local commits and handles remote-only closed issues."""
    root, fake = cov_rig
    repo = fake.repository("willemkokke", "livery")

    # Case 1: merged PR, local branch has an extra commit beyond merged head -> kept.
    first = repo.issue.create("extra local commit")
    branch1 = branch_name("feat", first.number, first.title)
    git.create_branch(root, branch1)
    (root / "part1.txt").write_text("1\n", encoding="utf-8")
    git.commit_all(root, "feat: part 1")
    merged_sha = git.head_sha(root)
    _git(root, "push", "-u", "origin", branch1)
    fake.push("willemkokke", "livery", branch1, sha=merged_sha)
    pr1 = repo.pr.open(branch1, "main", "part 1")
    fake.settle("willemkokke", "livery", merged_sha)
    repo.pr.merge_now(pr1.number, title="part 1")
    # Add a local-only commit after merge.
    (root / "part2.txt").write_text("2\n", encoding="utf-8")
    git.commit_all(root, "feat: unpushed extra")

    issue_close(str(first.number), reason="done")
    out1 = capsys.readouterr().out
    assert "the PR merged, so the supplied reason does not apply" in out1
    assert f"kept {branch1}:" in out1
    assert "pass --discard to remove it" in out1
    assert "issue already resolved, nothing left to do" in out1
    assert git.local_branch_exists(root, branch1)
    closed1 = repo.issue.get(first.number)
    assert closed1 is not None and closed1.state == "closed"

    # Case 2: merged PR, NO local branch (only remote exists) and issue already closed.
    git.switch(root, "main")
    second = repo.issue.create("remote only closed")
    branch2 = branch_name("feat", second.number, second.title)
    git.create_branch(root, branch2)
    (root / "r.txt").write_text("r\n", encoding="utf-8")
    git.commit_all(root, "feat: remote only")
    sha2 = git.head_sha(root)
    _git(root, "push", "-u", "origin", branch2)
    fake.push("willemkokke", "livery", branch2, sha=sha2)
    pr2 = repo.pr.open(branch2, "main", "remote only")
    fake.settle("willemkokke", "livery", sha2)
    repo.pr.merge_now(pr2.number, title="remote only")
    repo.issue.close(second.number)
    git.switch(root, "main")
    git.delete_branch(root, branch2)
    assert not git.local_branch_exists(root, branch2)

    issue_close(str(second.number), reason="done")
    out2 = capsys.readouterr().out
    assert "issue already resolved, nothing left to do" in out2
    assert repo.issue.comments(second.number) == ()


def test_issue_close_unpushed_local_only_branch_with_discard(
    cov_rig: tuple[Path, FakeForge],
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Closing an unpushed local-only branch with --discard skips remote deletion."""
    root, fake = cov_rig
    repo = fake.repository("willemkokke", "livery")
    created = repo.issue.create("local only discard")
    branch = branch_name("feat", created.number, created.title)
    git.create_branch(root, branch)
    (root / "local.txt").write_text("l\n", encoding="utf-8")
    git.commit_all(root, "feat: local only")

    issue_close(str(created.number), reason="wontfix", discard=True)
    out = capsys.readouterr().out
    assert f"closed #{created.number}: wontfix" in out
    assert "removed the remote branch" not in out
    assert not git.local_branch_exists(root, branch)


def test_start_rejects_type_and_body_with_pr_references(
    cov_rig: tuple[Path, FakeForge],
) -> None:
    """Start rejects --body on pr/N and rejects --type and --body on bare PR numbers."""
    root, fake = cov_rig
    repo = fake.repository("willemkokke", "livery")
    tree = _tree_with_issues()

    # Explicit pr/1 with --body.
    res_body = Runner().invoke('start pr/1 --body="extra"', tasks=tree, cwd=root)
    assert not res_body.ok
    assert "--body cannot be combined with pull request reference 'pr/1'" in (
        res_body.stderr
    )

    # Create a PR whose number has no matching issue (on GitHub forge).
    git.create_branch(root, "feat/pr-only")
    (root / "pr.txt").write_text("p\n", encoding="utf-8")
    git.commit_all(root, "feat: pr only")
    _git(root, "push", "-u", "origin", "feat/pr-only")
    fake.push("willemkokke", "livery", "feat/pr-only", sha=git.head_sha(root))
    pr = repo.pr.open("feat/pr-only", "main", "pr only")
    git.switch(root, "main")
    assert repo.issue.get(pr.number) is None

    res_bare_type = Runner().invoke(
        f"start {pr.number} --type=fix", tasks=tree, cwd=root
    )
    assert not res_bare_type.ok
    assert (
        f"--type cannot be combined with pull request #{pr.number}"
        in res_bare_type.stderr
    )

    res_bare_body = Runner().invoke(
        f'start {pr.number} --body="extra"', tasks=tree, cwd=root
    )
    assert not res_bare_body.ok
    assert (
        f"--body cannot be combined with pull request #{pr.number}"
        in res_bare_body.stderr
    )


def test_submit_on_plain_branch_leaves_body_without_closes_footer(
    cov_rig: tuple[Path, FakeForge],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Submitting a plain branch with no issue number returns the PR body unchanged."""
    root, fake = cov_rig
    repo = fake.repository("willemkokke", "livery")
    monkeypatch.setattr("livery.workshop._sync.stale_locks", lambda _r: ())
    real_push = git.push

    def _mirror_push(cwd: Path, branch_name_arg: str) -> None:
        real_push(cwd, branch_name_arg)
        fake.push("willemkokke", "livery", branch_name_arg, sha=git.head_sha(cwd))

    monkeypatch.setattr(git, "push", _mirror_push)
    git.create_branch(root, "docs/plain-note")
    (root / "note.txt").write_text("n\n", encoding="utf-8")
    git.commit_all(root, "docs: plain note\n\nDetailed note body.")

    tree = _tree_with_issues()
    res = Runner().invoke(
        "submit --no-local-check --no-follow",
        tasks=tree,
        cwd=root,
    )
    assert res.ok, res.stderr
    pr = repo.pr.find_by_head("docs/plain-note")
    assert pr is not None
    assert "Closes #" not in pr.body
    assert "Detailed note body." in pr.body
