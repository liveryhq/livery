"""The issues extension: verbs, start/submit overrides, and static governance."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from livery import git
from livery.extensions.issues import (
    assignee_limit,
    branch_issue,
    branch_name,
    parse_ref,
    resolve_closes,
    with_closes,
    worktree_path,
)
from livery.extensions.workflow import worktree_home
from livery.footman import Failed
from livery.footman import _compose as compose
from livery.footman import _registry as footman_registry
from livery.footman._registry import Group
from livery.footman.testing import Runner
from livery.forge import ForgeError, Label, RepoConfig
from livery.forge.testing import FakeForge

# Load plugin modules under a fresh footman capture so their groups never
# collide with or pollute footman's ambient root registry.
with footman_registry.capture():
    compose.plugin("livery.extensions.issues")
    import livery.workshop._env_tasks  # noqa: F401
from livery.extensions.issues import _tasks as issue_tasks
from livery.extensions.issues._tasks import (
    issue_close,
    issue_comment,
    issue_create,
    issue_default,
    issue_list,
    issue_reopen,
    issue_search,
    issue_show,
    issue_stop,
    issue_update,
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
    from livery.footman import _compose as compose
    from livery.footman import _registry as footman_registry

    base = Group("root")
    base.tasks["start"] = _start.start
    submit_grp = Group("submit", help="Submit")
    submit_grp.tasks["default"] = _submit.submit_default
    base.groups["submit"] = submit_grp
    with footman_registry.capture() as tree:
        compose.include(base)
        compose.plugin("livery.extensions.issues")
    return tree


def _invoke_start(root: Path, args: str) -> object:
    tree = _tree_with_issues()
    return Runner().invoke(f"start {args}".strip(), tasks=tree, cwd=root)


def _quiet_provision(monkeypatch: pytest.MonkeyPatch) -> None:
    import livery.toolroom.tools as toolroom

    monkeypatch.setattr(
        "livery.extensions.workflow._start.tools",
        SimpleNamespace(
            uv=SimpleNamespace(
                opts=lambda **_k: (
                    lambda *_a: SimpleNamespace(code=0, stdout="", stderr="")
                )
            ),
            code=toolroom.code,
            ToolError=toolroom.ToolError,
        ),
    )
    monkeypatch.setattr(
        "livery.extensions.workflow._sweep.sweep_worktrees", lambda home, **_k: []
    )


@pytest.fixture()
def rig(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, FakeForge]:
    root = _instance(tmp_path)
    fake = FakeForge()
    fake.create_repo("willemkokke", "livery", private=True, description="t")
    repo = fake.repository("willemkokke", "livery")
    monkeypatch.setattr(
        "livery.workshop._extensions.workspace_root", lambda start=None: root
    )
    monkeypatch.setattr(
        "livery.workshop.workspace_root", lambda start=None: root, raising=False
    )
    monkeypatch.setattr(
        "livery.workshop._forge_lane.this_repository", lambda _root: repo
    )
    monkeypatch.setattr(
        "livery.workshop.this_repository", lambda _root: repo, raising=False
    )
    monkeypatch.setattr(issue_tasks, "workspace_root", lambda start=None: root)
    monkeypatch.setattr(issue_tasks, "this_repository", lambda _root: repo)
    monkeypatch.setattr(issue_tasks, "_me", lambda _repo: "fake-user")
    monkeypatch.setattr("livery.footman.data_dir", lambda: tmp_path / "home")
    monkeypatch.chdir(root)
    return root, fake


def _started(
    rig: tuple[Path, FakeForge], title: str = "the work"
) -> tuple[Path, FakeForge, int, str]:
    root, fake = rig
    repo = fake.repository("willemkokke", "livery")
    created = repo.issue.create(title)
    res = _invoke_start(root, f"{created.number} --no-worktree")
    assert getattr(res, "ok", False), getattr(res, "stderr", "")
    branch = git.current_branch(root)
    return root, fake, created.number, branch


def _started_in_worktree(
    rig: tuple[Path, FakeForge],
    monkeypatch: pytest.MonkeyPatch,
    title: str = "tree work",
) -> tuple[Path, FakeForge, int, str, Path]:
    root, fake = rig
    repo = fake.repository("willemkokke", "livery")
    created = repo.issue.create(title)
    _quiet_provision(monkeypatch)
    res = _invoke_start(root, f"{created.number} --open=none")
    assert getattr(res, "ok", False), getattr(res, "stderr", "")
    path = worktree_path(root, created.number, title)
    branch = f"feat/{created.number}-{'-'.join(title.split())}"
    return root, fake, created.number, branch, path


def _remote_has(root: Path, branch: str) -> bool:
    heads = _git(root, "ls-remote", "--heads", "origin", branch)
    return branch in heads


def _submitted_in_worktree(
    rig: tuple[Path, FakeForge], monkeypatch: pytest.MonkeyPatch, *, pull: bool
) -> tuple[Path, FakeForge, int, str, Path]:
    root, fake, number, branch, path = _started_in_worktree(rig, monkeypatch)
    (path / "work.txt").write_text("w\n", encoding="utf-8")
    git.commit_all(path, "feat: submitted work")
    _git(path, "push", "origin", branch)
    if pull:
        fake.push("willemkokke", "livery", branch, sha=git.head_sha(path))
        fake.repository("willemkokke", "livery").pr.open(
            branch, "main", "feat: submitted work"
        )
    return root, fake, number, branch, path


# --- parsing, policy, closes helpers ----------------------------------------


def test_start_number_resolves_open_pr_before_issue_and_refuses_closed_pr(
    rig: tuple[Path, FakeForge],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root, fake = rig
    repo = fake.repository("willemkokke", "livery")
    _quiet_provision(monkeypatch)

    remote_url = git.remote_url(root, "origin")
    peer = root.parent / "issues-peer"
    _git(root.parent, "clone", remote_url, "issues-peer")
    _git(peer, "config", "user.name", "Peer")
    _git(peer, "config", "user.email", "peer@acme.test")

    # Closed PR number (with no issue of that number) refuses clearly.
    _git(peer, "switch", "-c", "fix/closed-one")
    (peer / "closed.txt").write_text("c\n", encoding="utf-8")
    _git(peer, "add", "-A")
    _git(peer, "commit", "-m", "fix: closed one")
    _git(peer, "push", "-u", "origin", "fix/closed-one")
    closed_tip = _git(peer, "rev-parse", "HEAD").strip()
    fake.push("willemkokke", "livery", "fix/closed-one", sha=closed_tip)
    closed_pr = repo.pr.open("fix/closed-one", "main", "fix: closed one")
    repo.pr.close(closed_pr.number)

    closed_res = _invoke_start(root, f"{closed_pr.number} --open=none")
    assert not getattr(closed_res, "ok", True)
    assert "closed unmerged" in getattr(closed_res, "stderr", "")

    # Open PR #2 (no issue #2 exists): bare `2` and `#2` check out the PR.
    _git(peer, "switch", "main")
    _git(peer, "switch", "-c", "feat/remote-pr")
    (peer / "pr.txt").write_text("hello pr\n", encoding="utf-8")
    _git(peer, "add", "-A")
    _git(peer, "commit", "-m", "feat: remote pr")
    _git(peer, "push", "-u", "origin", "feat/remote-pr")
    pr_tip = _git(peer, "rev-parse", "HEAD").strip()
    fake.push("willemkokke", "livery", "feat/remote-pr", sha=pr_tip)
    open_pr = repo.pr.open("feat/remote-pr", "main", "feat: remote pr")

    # Refusal: --type or --body cannot be combined with a PR reference.
    bad_type = _invoke_start(root, f"pr/{open_pr.number} --type=fix --open=none")
    assert not getattr(bad_type, "ok", True)
    assert "--type cannot be combined" in getattr(bad_type, "stderr", "")

    ok_res = _invoke_start(root, f"#{open_pr.number} --open=none")
    assert getattr(ok_res, "ok", False), getattr(ok_res, "stderr", "")
    wt = worktree_home(root) / "feat-remote-pr"
    assert wt.is_dir()
    assert _git(wt, "rev-parse", "HEAD").strip() == pr_tip

    # Explicit `!N` works even on GitLab where bare numbers stay issues.
    (root / "workshop.toml").write_text(
        '[workspace]\nname = "demo"\nextensions = ["issues"]\n\n'
        '[forge]\nkind = "gitlab"\nowner = "willemkokke"\n',
        encoding="utf-8",
    )
    gl_bare = _invoke_start(root, f"{open_pr.number} --open=none")
    assert not getattr(gl_bare, "ok", True)
    assert f"issue #{open_pr.number} does not exist" in getattr(gl_bare, "stderr", "")

    gl_mr = _invoke_start(root, f"!{open_pr.number} --open=none")
    assert getattr(gl_mr, "ok", False), getattr(gl_mr, "stderr", "")
    assert f"already started: PR #{open_pr.number}" in getattr(gl_mr, "stdout", "")


def test_ref_parsing_branch_grammar_and_worktree_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert parse_ref("#123") == (123, "")
    assert parse_ref("123") == (123, "")
    assert parse_ref("fix the flaky watch") == (0, "fix the flaky watch")
    assert parse_ref("") == (0, "")
    assert parse_ref("\u00b2") == (0, "\u00b2")
    long_title = "a " + "very " * 30 + "long name"
    branch = branch_name("feat", 7, long_title)
    assert branch.startswith("feat/7-a-very-")
    assert len(branch.split("-", 1)[1]) <= 40 + len("very")
    assert branch_name("fix", 4, "!!!") == "fix/4-work"
    assert branch_issue("feat/41-title-rules") == 41
    assert branch_issue("fix/a-small-one") is None

    monkeypatch.setattr("livery.footman.data_dir", lambda: tmp_path / "runner")
    path = worktree_path(tmp_path / "repo", 9, "Fix It Now")
    assert path == tmp_path / "runner" / "worktrees" / "repo" / "9-fix-it-now"


def test_the_assignee_limit_is_workspace_policy(tmp_path: Path) -> None:
    assert assignee_limit(tmp_path) == 1
    (tmp_path / "workshop.toml").write_text(
        '[workspace]\nextensions = ["issues"]\n\n[issues]\nassignees = 3\n',
        encoding="utf-8",
    )
    assert assignee_limit(tmp_path) == 3
    (tmp_path / "workshop.toml").write_text(
        '[workspace]\nextensions = ["issues"]\n', encoding="utf-8"
    )
    assert assignee_limit(tmp_path) == 1


def test_closes_resolution_guards(
    rig: tuple[Path, FakeForge], capsys: pytest.CaptureFixture[str]
) -> None:
    _root, fake = rig
    repo = fake.repository("willemkokke", "livery")
    assert resolve_closes(repo, "feat/plain-branch", 0) is None
    assert resolve_closes(repo, "feat/9-thing", 0) is None
    assert "does not exist" in capsys.readouterr().out
    first = repo.issue.create("first")
    second = repo.issue.create("second")
    assert resolve_closes(repo, f"feat/{first.number}-thing", 0) == first.number
    assert (
        resolve_closes(repo, f"feat/{first.number}-thing", second.number)
        == second.number
    )
    assert f"--closes {second.number} beats" in capsys.readouterr().out
    with pytest.raises(_FAILURES, match="refused: the issue does not exist"):
        resolve_closes(repo, "feat/1-first", 999)
    assert with_closes("", 5) == "Closes #5"
    assert with_closes(with_closes("body", 5), 5).count("Closes #5") == 1


# --- issue.* verbs ----------------------------------------------------------


def test_list_default_search_and_outside_workspace(
    rig: tuple[Path, FakeForge],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _root, fake = rig
    repo = fake.repository("willemkokke", "livery")
    issue_default()
    assert "no open issues" in capsys.readouterr().out
    created = repo.issue.create("watcher race")
    repo.issue.assign(created.number, "fake-user")
    issue_list()
    out = capsys.readouterr().out
    assert f"#{created.number}  watcher race  (fake-user)" in out

    with pytest.raises(_FAILURES, match="name the text to search for"):
        issue_search("")
    issue_search("watcher")
    assert f"#{created.number}  watcher race" in capsys.readouterr().out

    monkeypatch.setattr(issue_tasks, "workspace_root", lambda start=None: None)
    with pytest.raises(_FAILURES, match="no workspace"):
        issue_list()


def test_show_refuses_bad_input_and_prints_issue_whole(
    rig: tuple[Path, FakeForge],
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root, fake = rig
    with pytest.raises(_FAILURES, match="not one"):
        issue_show("a title")
    with pytest.raises(_FAILURES, match="no issue #41"):
        issue_show("41")
    repo = fake.repository("willemkokke", "livery")
    made = repo.issue.create("the work", body="the order\n\nin two paragraphs")
    repo.issue.assign(made.number, "fake-user")
    repo.issue.comment(made.number, "the first reply")
    branch = branch_name("feat", made.number, "the work")
    git.create_branch(root, branch)
    (root / "w.txt").write_text("w\n", encoding="utf-8")
    _git(root, "add", "-A")
    _git(root, "commit", "-m", "feat: w")
    _git(root, "push", "-u", "origin", branch)
    fake.push("willemkokke", "livery", branch)
    repo.pr.open(branch, "main", "feat: the work", "")
    issue_show(f"#{made.number}")
    out = capsys.readouterr().out
    assert f"#{made.number}  the work  (fake-user)" in out
    assert "open PR #1 on " + branch in out
    assert "the order\n\nin two paragraphs" in out
    assert "--- " in out and "the first reply" in out

    # Tracking ref lookup without asking origin.
    _git(root, "checkout", "main")
    _git(root, "branch", "-D", branch)
    monkeypatch.setattr(
        git,
        "remote_branches",
        lambda _r, _p: (_ for _ in ()).throw(AssertionError("asked origin")),
    )
    issue_show(str(made.number))
    assert f"open PR #1 on {branch}" in capsys.readouterr().out

    # Git error degrades cleanly and still prints body and thread.
    monkeypatch.setattr(
        git,
        "local_branches",
        lambda _r, _p: (_ for _ in ()).throw(git.GitError("not a git repo")),
    )
    issue_show(str(made.number))
    out = capsys.readouterr().out
    assert "could not be looked up: not a git repo" in out
    assert "the order" in out and "the first reply" in out


def test_create_update_comment_and_label_refusal(
    rig: tuple[Path, FakeForge],
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from livery.forge.testing import _fake as fake_module

    _root, fake = rig
    repo = fake.repository("willemkokke", "livery")
    with pytest.raises(_FAILURES, match="name the issue"):
        issue_create("")
    with pytest.raises(_FAILURES, match="unknown type"):
        issue_create("bad type", type="wat")

    issue_create("bodied work", body="the work order, readable by an outsider")
    assert "filed #" in capsys.readouterr().out
    listed = [i for i in repo.issue.list() if i.title == "bodied work"]
    assert listed and listed[0].body == "the work order, readable by an outsider"

    issue = listed[0]
    with pytest.raises(_FAILURES, match="name the issue"):
        issue_update(0, body="x")
    with pytest.raises(_FAILURES, match="nothing to change"):
        issue_update(issue.number)
    with pytest.raises(_FAILURES, match="does not exist"):
        issue_update(issue.number + 999, body="nowhere")
    issue_update(issue.number, body="the corrected order")
    got = repo.issue.get(issue.number)
    assert got is not None and got.body == "the corrected order"
    assert "body updated" in capsys.readouterr().out

    with pytest.raises(_FAILURES, match="name the issue"):
        issue_comment(0, body="nowhere")
    with pytest.raises(_FAILURES, match="nothing to say"):
        issue_comment(issue.number)
    with pytest.raises(_FAILURES, match="does not exist"):
        issue_comment(issue.number + 999, body="nowhere")
    issue_comment(issue.number, body="the ruling, dated")
    assert [c.body for c in repo.issue.comments(issue.number)] == ["the ruling, dated"]
    assert "added to the thread" in capsys.readouterr().out

    real_create = fake_module._FakeIssues.create
    calls = {"n": 0}

    def _refusing(self: object, title: str, **kwargs: object) -> object:
        calls["n"] += 1
        if kwargs.get("labels"):
            raise ForgeError("labels refused", status=422)
        return real_create(self, title, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(fake_module._FakeIssues, "create", _refusing)
    issue_create("labelled work")
    out = capsys.readouterr().out
    assert "filed #" in out and "without it" in out and calls["n"] == 2


def test_stop_refusals_and_lifecycle(
    rig: tuple[Path, FakeForge],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    root, fake, number, branch = _started(rig)
    with pytest.raises(_FAILURES, match="takes a number"):
        issue_stop("a title")
    with pytest.raises(_FAILURES, match="no branch for issue #999"):
        issue_stop("999")

    # Local-only work with vanished remote refuses.
    (root / "work.txt").write_text("w\n", encoding="utf-8")
    git.commit_all(root, "feat: local only")
    with pytest.raises(_FAILURES, match="someone removed"):
        issue_stop(str(number))

    # Pushed branch with unpushed delta refuses.
    _git(root, "push", "origin", branch)
    (root / "more.txt").write_text("m\n", encoding="utf-8")
    git.commit_all(root, "feat: newer, unpushed")
    with pytest.raises(_FAILURES, match="--discard"):
        issue_stop(str(number))

    # Closed issue with local-only delta names closure.
    fake.repository("willemkokke", "livery").issue.close(number)
    with pytest.raises(_FAILURES, match="already closed"):
        issue_stop(str(number))
    fake.repository("willemkokke", "livery").issue.reopen(number)

    # Discard succeeds.
    issue_stop(str(number), discard=True)
    assert not git.local_branch_exists(root, branch)

    # Off an issue branch teaches.
    with pytest.raises(_FAILURES, match="not on an issue branch"):
        issue_stop()

    # Remote-only branch reports honestly.
    root2, fake2, number2, branch2 = _started(rig, "remote only")
    _git(root2, "push", "origin", branch2)
    git.switch(root2, "main")
    git.delete_branch(root2, branch2)
    issue_stop(str(number2))
    assert "nothing local to remove" in capsys.readouterr().out
    live2 = fake2.repository("willemkokke", "livery").issue.get(number2)
    assert live2 is not None and live2.assignees == ()

    # Bare stop from branch unassigns, cleans local, keeps remote.
    root3, _fake3, _number3, branch3 = _started(rig, "bare stop")
    (root3 / "b.txt").write_text("b\n", encoding="utf-8")
    git.commit_all(root3, "feat: pushed work")
    _git(root3, "push", "origin", branch3)
    issue_stop()
    assert not git.local_branch_exists(root3, branch3)
    assert _remote_has(root3, branch3)

    # Stop from main sees dirty worktree, then removes on --discard.
    _r4, _f4, number4, branch4, path4 = _started_in_worktree(
        rig, monkeypatch, "wt stop"
    )
    _git(path4, "push", "-u", "origin", branch4)
    (path4 / "precious.txt").write_text("dirty\n", encoding="utf-8")
    with pytest.raises(_FAILURES, match="worktree"):
        issue_stop(str(number4))
    issue_stop(str(number4), discard=True)
    assert not path4.exists()


def test_stop_after_merge_and_fail_open_unassign(
    rig: tuple[Path, FakeForge],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from livery.forge.testing import _fake as fake_module

    root, fake, number, branch = _started(rig)
    repo = fake.repository("willemkokke", "livery")
    (root / "work.txt").write_text("w\n", encoding="utf-8")
    git.commit_all(root, "feat: landed work")
    _git(root, "push", "origin", branch)
    tip = git.head_sha(root)
    fake.push("willemkokke", "livery", branch, sha=tip)
    repo.pr.open(branch, "main", "feat: landed work")
    fake.settle("willemkokke", "livery", tip)
    repo.pr.merge_now(1, title="feat: landed work")
    (root / "after.txt").write_text("a\n", encoding="utf-8")
    git.commit_all(root, "feat: after merge")
    with pytest.raises(_FAILURES, match="1 commit\\(s\\) past the merged head"):
        issue_stop(str(number))
    _git(root, "reset", "--hard", tip)
    monkeypatch.setattr(
        fake_module._FakeIssues,
        "unassign",
        lambda *_a, **_k: (_ for _ in ()).throw(ForgeError("403", status=403)),
    )
    issue_stop(str(number))
    out = capsys.readouterr().out
    assert "could not unassign" in out and "stopped #" in out
    assert not git.local_branch_exists(root, branch)


def test_close_refusals_open_pr_merged_pr_and_normal_close(
    rig: tuple[Path, FakeForge],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from livery.forge.testing import _fake as fake_module

    assert getattr(issue_close, "_footman_interactive", False) is True
    with pytest.raises(_FAILURES, match="name the issue to close"):
        issue_close("")
    with pytest.raises(_FAILURES, match="--reason"):
        issue_close("1")
    with pytest.raises(_FAILURES, match="takes a number"):
        issue_close("a title", reason="wontfix")
    with pytest.raises(_FAILURES, match="does not exist"):
        issue_close("999", reason="wontfix")

    # Only-local copy refuses without --discard or --keep-branch.
    root, _fake, number, branch = _started(rig, "only local close")
    (root / "only.txt").write_text("o\n", encoding="utf-8")
    git.commit_all(root, "feat: only local")
    with pytest.raises(_FAILURES, match="--keep-branch"):
        issue_close(str(number), reason="stale")
    _git(root, "push", "origin", branch)
    issue_close(str(number), reason="stale", keep_branch=True)
    assert git.local_branch_exists(root, branch) and _remote_has(root, branch)

    # Open PR keeps branch and worktree while closing the issue.
    r2, f2, n2, b2, p2 = _submitted_in_worktree(rig, monkeypatch, pull=True)
    issue_close(str(n2), reason="duplicate")
    out2 = capsys.readouterr().out
    assert f"kept {b2} and its worktree: PR #1 is open" in out2
    assert p2.is_dir() and git.local_branch_exists(r2, b2)
    live2 = f2.repository("willemkokke", "livery").issue.get(n2)
    assert live2 is not None and live2.state == "closed"

    # Closing PR unmerged allows issue.close to remove branches and record sha.
    f2.repository("willemkokke", "livery").pr.close(1)
    f2.repository("willemkokke", "livery").issue.reopen(n2)
    tip2 = git.head_sha(p2)
    issue_close(str(n2), reason="wontfix", message="superseded by 12")
    assert not p2.exists() and not git.local_branch_exists(r2, b2)
    assert not _remote_has(r2, b2)
    record = f2.comment_bodies("willemkokke", "livery", n2, kind="issue")[-1]
    assert "closed: wontfix" in record and "superseded by 12" in record
    assert tip2 in record

    # Merged PR degrades to already resolved.
    r3, f3, n3, b3 = _started(rig, "merged close")
    repo3 = f3.repository("willemkokke", "livery")
    (r3 / "m.txt").write_text("m\n", encoding="utf-8")
    git.commit_all(r3, "feat: landed")
    _git(r3, "push", "origin", b3)
    tip3 = git.head_sha(r3)
    f3.push("willemkokke", "livery", b3, sha=tip3)
    pr3 = repo3.pr.open(b3, "main", "feat: landed")
    f3.settle("willemkokke", "livery", tip3)
    repo3.pr.merge_now(pr3.number, title="feat: landed")
    issue_close(str(n3), reason="wontfix")
    out3 = capsys.readouterr().out
    assert "issue already resolved" in out3 and "reason does not apply" in out3
    assert not git.local_branch_exists(r3, b3)

    # Forge error on open PR check keeps branch; error on merged check refuses.
    r4, f4, n4, b4, p4 = _submitted_in_worktree(rig, monkeypatch, pull=False)
    with monkeypatch.context() as mp:
        mp.setattr(
            fake_module._FakePullRequests,
            "find_by_head",
            lambda self, head, *, state="open": (_ for _ in ()).throw(
                ForgeError("HTTP 502", status=502)
            ),
        )
        issue_close(str(n4), reason="duplicate")
    assert p4.is_dir() and git.local_branch_exists(r4, b4)

    f4.repository("willemkokke", "livery").issue.reopen(n4)
    with monkeypatch.context() as mp:

        def _half(self: object, head: str, *, state: str = "open") -> object:
            if state == "open":
                return None
            raise ForgeError("HTTP 502", status=502)

        mp.setattr(fake_module._FakePullRequests, "find_by_head", _half)
        with pytest.raises(_FAILURES, match="nothing was removed"):
            issue_close(str(n4), reason="stale")


def test_reopen_and_offline_completion(
    rig: tuple[Path, FakeForge],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _root, fake = rig
    repo = fake.repository("willemkokke", "livery")
    with pytest.raises(_FAILURES, match="name the issue to reopen"):
        issue_reopen("")
    with pytest.raises(_FAILURES, match="takes a number"):
        issue_reopen("a title")
    with pytest.raises(_FAILURES, match="does not exist"):
        issue_reopen("999")
    created = repo.issue.create("closed early")
    repo.issue.close(created.number)
    issue_reopen(str(created.number))
    assert f"reopened #{created.number}" in capsys.readouterr().out
    live = repo.issue.get(created.number)
    assert live is not None and live.state == "open" and "fake-user" in live.assignees
    issue_reopen(str(created.number))
    assert "already open" in capsys.readouterr().out

    assert issue_tasks._open_numbers() == [str(created.number)]
    monkeypatch.setattr(
        issue_tasks,
        "workspace_root",
        lambda start=None: (_ for _ in ()).throw(RuntimeError("offline")),
    )
    assert issue_tasks._open_numbers() == []


# --- @task(override=True) start & submit call-through -----------------------


def test_start_override_handles_issue_title_plain_branch_and_refusals(
    rig: tuple[Path, FakeForge], monkeypatch: pytest.MonkeyPatch
) -> None:
    from livery.forge.testing import _fake as fake_module

    root, fake = rig
    repo = fake.repository("willemkokke", "livery")
    _quiet_provision(monkeypatch)

    # Empty ref names all three forms.
    empty = _invoke_start(root, "")
    assert not getattr(empty, "ok", True)
    stderr = getattr(empty, "stderr", "")
    assert "start 123" in stderr and "start docs/the-plan" in stderr

    # Unknown type and bad branch refuse.
    bad_type = _invoke_start(root, "999 --type=wat --no-worktree")
    assert not getattr(bad_type, "ok", True)
    assert "unknown type" in getattr(bad_type, "stderr", "")

    bad_branch = _invoke_start(root, "wat/thing --no-worktree")
    assert not getattr(bad_branch, "ok", True)
    assert "<kind>/<slug>" in getattr(bad_branch, "stderr", "")

    missing = _invoke_start(root, "999 --no-worktree")
    assert not getattr(missing, "ok", True)
    assert "does not exist" in getattr(missing, "stderr", "")

    # Plain branch delegates straight through inherited() and files no issue.
    before = len(repo.issue.list(state="all"))
    plain = _invoke_start(root, "docs/a-note --open=none")
    assert getattr(plain, "ok", False), getattr(plain, "stderr", "")
    assert "no issue; submit closes nothing" in getattr(plain, "stdout", "")
    assert (worktree_home(root) / "docs-a-note").is_dir()
    assert len(repo.issue.list(state="all")) == before

    # Issue number assigns, opens <number>-<slug> worktree, and names branch.
    repo.configure(
        RepoConfig(
            labels=(Label(name="kind/fix", color="d73a4a", description="bug fix"),)
        )
    )
    created = repo.issue.create("build widget", labels=("kind/fix",))
    by_num = _invoke_start(root, f"#{created.number} --open=none")
    assert getattr(by_num, "ok", False), getattr(by_num, "stderr", "")
    wt = worktree_path(root, created.number, "build widget")
    assert wt.is_dir()
    assert _git(wt, "rev-parse", "--abbrev-ref", "HEAD").strip() == (
        f"fix/{created.number}-build-widget"
    )
    live = repo.issue.get(created.number)
    assert live is not None and "fake-user" in live.assignees

    # Title files an issue (even if labels are refused) and starts in-place.
    real_create = fake_module._FakeIssues.create
    with monkeypatch.context() as mp:
        mp.setattr(
            fake_module._FakeIssues,
            "create",
            lambda self, title, **kw: (
                (_ for _ in ()).throw(ForgeError("no labels", status=422))
                if kw.get("labels")
                else real_create(self, title, **kw)
            ),
        )
        by_title = _invoke_start(root, '"titled work" --no-worktree')
    assert getattr(by_title, "ok", False), getattr(by_title, "stderr", "")
    assert "without it" in getattr(by_title, "stdout", "")
    assert git.current_branch(root).endswith("-titled-work")
    git.switch(root, "main")

    # Assignee limit warns and continues; assign failure notes and continues.
    held = repo.issue.create("held work")
    repo.issue.assign(held.number, "colleague")
    at_limit = _invoke_start(root, f"{held.number} --no-worktree")
    assert getattr(at_limit, "ok", False), getattr(at_limit, "stderr", "")
    assert "Warning" in getattr(at_limit, "stdout", "")
    git.switch(root, "main")

    scoped = repo.issue.create("scoped token work")
    with monkeypatch.context() as mp:
        mp.setattr(
            fake_module._FakeIssues,
            "assign",
            lambda *_a, **_k: (_ for _ in ()).throw(ForgeError("403", status=403)),
        )
        fail_open = _invoke_start(root, f"{scoped.number} --no-worktree")
    assert getattr(fail_open, "ok", False), getattr(fail_open, "stderr", "")
    assert "could not assign" in getattr(fail_open, "stdout", "")


def test_submit_override_links_and_closes_issue_and_respects_no_close(
    rig: tuple[Path, FakeForge], monkeypatch: pytest.MonkeyPatch
) -> None:
    root, fake = rig
    repo = fake.repository("willemkokke", "livery")
    monkeypatch.setattr("livery.workshop._sync.stale_locks", lambda _r: ())
    real_push = git.push

    def _mirror_push(path: Path, branch_name_arg: str) -> None:
        real_push(path, branch_name_arg)
        fake.push("willemkokke", "livery", branch_name_arg, sha=git.head_sha(path))

    monkeypatch.setattr(git, "push", _mirror_push)
    issue = repo.issue.create("close me on merge")
    branch = branch_name("feat", issue.number, issue.title)
    git.create_branch(root, branch)
    (root / "feature.txt").write_text("f\n", encoding="utf-8")
    git.commit_all(root, "feat: close me on merge")

    tree = _tree_with_issues()
    # --no-close submits without Closes #N and leaves the issue open.
    no_close = Runner().invoke(
        "submit --no-local-check --no-follow --no-close",
        tasks=tree,
        cwd=root,
    )
    assert no_close.ok, no_close.stderr
    assert "closes nothing (--no-close)" in no_close.stdout
    pr = repo.pr.find_by_head(branch)
    assert pr is not None and "Closes #" not in pr.body
    repo.pr.close(pr.number)

    # Default submit attaches Closes #<number> on a fresh branch.
    issue2 = repo.issue.create("auto linked")
    branch2 = branch_name("feat", issue2.number, issue2.title)
    git.switch(root, "main")
    git.create_branch(root, branch2)
    (root / "feature2.txt").write_text("f2\n", encoding="utf-8")
    git.commit_all(root, "feat: auto linked")
    linked = Runner().invoke(
        "submit --no-local-check --no-follow",
        tasks=tree,
        cwd=root,
    )
    assert linked.ok, linked.stderr
    assert f"Closes #{issue2.number} on merge" in linked.stdout
    pr2 = repo.pr.find_by_head(branch2)
    assert pr2 is not None and f"Closes #{issue2.number}" in pr2.body


# --- static governance and isolated govern ----------------------------------


def test_issues_declares_static_governance_and_isolated_govern_never_imports_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from livery.workshop import extension_governance
    from livery.workshop._govern_entry import run_govern
    from livery.workshop._governance import (
        GOVERNANCE_MANIFEST,
        governance_manifest_file,
    )

    # Without issues listed: features.issues stays None (untouched).
    without = tmp_path / "without"
    without.mkdir()
    (without / "workshop.toml").write_text(
        '[workspace]\nname = "plain"\nextensions = []\n\n'
        '[forge]\nkind = "github"\nowner = "acme"\n',
        encoding="utf-8",
    )
    assert extension_governance(without).features.issues is None
    assert governance_manifest_file(without) is None

    # With issues listed: static manifest records features.issues = true.
    root = tmp_path / "with-issues"
    root.mkdir()
    _git(root, "init", "-b", "main")
    _git(root, "config", "user.name", "Test")
    _git(root, "config", "user.email", "test@acme.test")
    (root / "workshop.toml").write_text(
        '[workspace]\nname = "tracked"\nextensions = ["issues"]\n\n'
        '[forge]\nkind = "github"\nowner = "acme"\n\n'
        '[owners]\nusers = ["alice"]\napprovals = 0\n',
        encoding="utf-8",
    )
    manifest = governance_manifest_file(root)
    assert manifest is not None
    assert "[governance.features]\nissues = true" in manifest
    (root / GOVERNANCE_MANIFEST).write_text(manifest, encoding="utf-8")
    _git(root, "add", "workshop.toml", GOVERNANCE_MANIFEST)
    _git(root, "commit", "-m", "chore: enable issues")

    # Isolated govern reconciles without installing or importing issues.
    monkeypatch.setattr("livery.footman.installed_entry_points", lambda _g: ())
    for mod in [m for m in sys.modules if m.startswith("livery.extensions.issues")]:
        monkeypatch.delitem(sys.modules, mod)

    class _BlockIssuesImport:
        def find_spec(
            self, fullname: str, path: object = None, target: object = None
        ) -> None:
            del path, target
            if fullname.startswith("livery.extensions.issues"):
                raise AssertionError(f"isolated govern must never import {fullname!r}")
            return None

    monkeypatch.setattr(sys, "meta_path", [_BlockIssuesImport(), *sys.meta_path])

    fake = FakeForge()
    fake.create_repo("acme", "with-issues", private=True, description="t")
    fake.set_members("acme", ("alice",))
    repo = fake.repository("acme", "with-issues")
    monkeypatch.setenv("FORGE_ADMIN_TOKEN", "admin-token")
    monkeypatch.setattr(
        "livery.workshop._forge_lane.admin_repository",
        lambda _r: (repo, "FORGE_ADMIN_TOKEN"),
    )
    monkeypatch.setattr(
        "livery.workshop._forge_lane.admin_forge",
        lambda _r: (fake, "FORGE_ADMIN_TOKEN"),
    )
    run_govern(root, if_changed=True, in_ci=True)
    assert not any(m.startswith("livery.extensions.issues") for m in sys.modules)
    assert extension_governance(root).features.issues is True

    # Fresh subprocess with python3 -I also verifies zero import of issues.
    script = (
        "import importlib.abc, sys\n"
        "from pathlib import Path\n"
        "import livery.footman as fm\n"
        "from livery.workshop import extension_governance\n"
        "class Block(importlib.abc.MetaPathFinder):\n"
        "    def find_spec(self, fullname, path=None, target=None):\n"
        "        if fullname.startswith('livery.extensions.issues'):\n"
        "            raise AssertionError(f'imported {fullname}')\n"
        "        return None\n"
        "sys.meta_path.insert(0, Block())\n"
        "fm.installed_entry_points = lambda _g: ()\n"
        f"gov = extension_governance(Path({str(root)!r}))\n"
        "assert gov.features.issues is True\n"
    )
    proc = subprocess.run(
        [sys.executable, "-I", "-c", script],
        cwd=root,
        env={**os.environ},
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr


def test_start_override_through_footman_permits_chdir_on_shell_open(
    rig: tuple[Path, FakeForge], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The ``issues`` override of ``start`` keeps ``serial=True`` for ``os.chdir``."""
    root, _fake = rig
    _quiet_provision(monkeypatch)
    monkeypatch.delenv("LIVERY_START_PATH", raising=False)

    launched: list[tuple[str, Path | None, Path]] = []

    def _capture_shell(kind: str = "", *, root: Path | None = None) -> None:
        launched.append((kind, root, Path.cwd().resolve()))

    monkeypatch.setattr("livery.workshop._shell.launch_shell", _capture_shell)

    result = _invoke_start(root, "docs/issue-shell --open=shell")
    assert getattr(result, "ok", False), getattr(result, "stderr", "")
    expected_wt = worktree_home(root) / "docs-issue-shell"
    assert launched == [("", expected_wt, expected_wt.resolve())]
