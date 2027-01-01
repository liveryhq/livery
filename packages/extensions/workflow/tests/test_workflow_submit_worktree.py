"""submit, status, ci, and abort on the fake, with a real git repository."""

from __future__ import annotations

import json
import sys
from dataclasses import replace
from pathlib import Path

import pytest

from extensions_workflow_submit_rig import (  # noqa: F401
    _FAILURES,
    NAME,
    OWNER,
    _git,
    _pr,
    _repo,
    _seed,
    _stays,
    _submit,
    pushes_fixture,
    rig_fixture,
)
from livery import git
from livery.extensions.workflow._submit import (
    abandon_flow,
    submit_flow,
)
from livery.extensions.workflow._verdict import follow_pull_request, status_flow
from livery.footman import Failed
from livery.forge import (
    ForgeError,
)
from livery.forge.testing import FakeForge
from livery.workshop import _stack
from livery.workshop._ci_tasks import cancel_flow, rerun_flow
from livery.workshop._verdict import (
    EXIT_BEHIND,
    EXIT_CI_FAILED,
)
from workshop_seeds import (  # noqa: F401
    ForgePushes,
    Seeds,
    _seed_home,
    seed_copier,
    wire_pushes,
)


def _contract(clone: Path, context: str) -> None:
    (clone / "workshop.toml").write_text(
        '[workspace]\n\n[forge]\nkind = "github"\nowner = "acme"\n\n'
        f'[ci]\nrequired-context = "{context}"\n'
    )


def test_a_context_rename_refuses_teaching_fix_armed(
    rig: tuple[FakeForge, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    fake, root = rig
    _contract(root, "gate")
    _git(root, "checkout", "main")
    _git(root, "add", "-A")
    _git(root, "commit", "-m", "chore: contract")
    _git(root, "push", "origin", "main")
    _git(root, "checkout", "feat/1-first")
    _contract(root, "the-new-gate")
    _git(root, "add", "-A")
    _git(root, "commit", "-m", "feat: rename the required context")
    monkeypatch.setattr(
        "livery.workshop._extensions.workspace_root", lambda start=None: root
    )
    monkeypatch.setattr("livery.workshop._forge_lane.this_forge", lambda _root: fake)
    # The title is decided before anything else, so the two-commit
    # branch names its intent; the rename refusal comes next.
    with pytest.raises(_FAILURES) as caught:
        _submit(
            fake,
            root,
            follow_to_verdict=False,
            title="feat: rename the required context",
        )
    message = str(caught.value)
    assert "renames the required CI context" in message
    assert "submit --fix --armed" in message
    assert "--fix never" in message  # the flag never implies the arm


def test_fix_applies_the_rename_and_rereruns_quietly(
    rig: tuple[FakeForge, Path],
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from livery.forge import Protection

    fake, root = rig
    _contract(root, "gate")
    _git(root, "checkout", "main")
    _git(root, "add", "-A")
    _git(root, "commit", "-m", "chore: contract")
    _git(root, "push", "origin", "main")
    _git(root, "checkout", "feat/1-first")
    _contract(root, "the-new-gate")
    _git(root, "add", "-A")
    _git(root, "commit", "-m", "feat: rename the required context")
    monkeypatch.setattr(
        "livery.workshop._extensions.workspace_root", lambda start=None: root
    )
    monkeypatch.setattr("livery.workshop._forge_lane.this_forge", lambda _root: fake)
    monkeypatch.setattr(
        "livery.workshop._forge_lane.admin_repository",
        lambda _root: (_repo(fake), "GITHUB_ADMIN_TOKEN"),
    )
    _submit(
        fake,
        root,
        fix=True,
        local_check=False,
        follow_to_verdict=False,
        title="feat: rename the required context",
    )
    out = capsys.readouterr().out
    assert "protection now requires 'the-new-gate'" in out
    assert "park" in out  # the window cost is stated
    # The heal landed on the fake; a re-run read-compares and is
    # quietly green, applying nothing twice.
    fake.set_protection(
        OWNER, NAME, "main", Protection(required_contexts=("the-new-gate",))
    )
    _submit(
        fake,
        root,
        fix=True,
        local_check=False,
        follow_to_verdict=False,
        title="feat: rename the required context",
    )
    out = capsys.readouterr().out
    assert "protection now requires" not in out


def test_a_refused_admin_write_teaches_instead_of_half_healing(
    rig: tuple[FakeForge, Path], monkeypatch: pytest.MonkeyPatch
) -> None:

    fake, root = rig
    _contract(root, "gate")
    _git(root, "checkout", "main")
    _git(root, "add", "-A")
    _git(root, "commit", "-m", "chore: contract")
    _git(root, "push", "origin", "main")
    _git(root, "checkout", "feat/1-first")
    _contract(root, "the-new-gate")
    _git(root, "add", "-A")
    _git(root, "commit", "-m", "feat: rename the required context")
    monkeypatch.setattr(
        "livery.workshop._extensions.workspace_root", lambda start=None: root
    )
    monkeypatch.setattr("livery.workshop._forge_lane.this_forge", lambda _root: fake)

    class _Refused:
        def protection(self, branch: str) -> object:
            raise ForgeError("admin required to read protection", status=403)

        def configure(self, config: object) -> None:
            raise ForgeError("403 must be an administrator", status=403)

    monkeypatch.setattr(
        "livery.workshop._forge_lane.admin_repository",
        lambda _root: (_Refused(), ""),
    )
    with pytest.raises(_FAILURES) as caught:
        _submit(
            fake,
            root,
            fix=True,
            local_check=False,
            follow_to_verdict=False,
            title="feat: rename the required context",
        )
    text = str(caught.value)
    assert "403 must be an administrator" in text  # verbatim
    assert "the everyday token" in text  # which rung refused
    assert "admin variable" in text  # and the repair


def test_the_rename_heal_skips_a_forge_that_names_no_contexts(
    rig: tuple[FakeForge, Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # The GitLab shape, forced first: protection cannot name check
    # contexts there, so a required-context rename has nothing to
    # heal, and the submit proceeds saying so, without --fix and
    # with it. Before the gate existed, the no-fix arm failed
    # falsely and the --fix arm died on an unhandled Unsupported.
    fake, root = rig
    _git(root, "checkout", "main")
    (root / "workshop.toml").write_text(
        '[workspace]\n\n[forge]\nkind = "gitlab"\nowner = "acme"\n\n'
        '[ci]\nrequired-context = "old-gate"\n'
    )
    _git(root, "add", "-A")
    _git(root, "commit", "-m", "chore: contract")
    _git(root, "push", "origin", "main")
    _git(root, "checkout", "feat/1-first")
    _git(root, "rebase", "main")
    (root / "workshop.toml").write_text(
        '[workspace]\n\n[forge]\nkind = "gitlab"\nowner = "acme"\n\n'
        '[ci]\nrequired-context = "new-gate"\n'
    )
    _git(root, "add", "-A")
    _git(root, "commit", "-m", "feat: rename the gate")
    limited = FakeForge(
        capabilities=(
            "auto_merge",
            "force_cancel",
            "ci_secrets",
            "schedule_events",
            "min_approvals",
            "pages_config",
        )
    )
    monkeypatch.setattr(
        "livery.workshop._extensions.workspace_root", lambda start=None: root
    )
    monkeypatch.setattr("livery.workshop._forge_lane.this_forge", lambda _root: limited)
    number = _submit(fake, root, armed=False, title="feat: rename the gate")
    assert "nothing to heal" in capsys.readouterr().out
    (root / "more.txt").write_text("x\n")
    _git(root, "add", "-A")
    _git(root, "commit", "-m", "feat: more work")
    assert (
        _submit(fake, root, armed=False, fix=True, title="feat: rename the gate")
        == number
    )
    assert "nothing to heal" in capsys.readouterr().out


# --- the gate narrows the way the CI legs do ---------------------------------


def _recording_check(calls: list[dict[str, object]]):
    def _check(full: bool = False, fix: bool = False, base: str = "main") -> None:
        calls.append({"full": full, "fix": fix, "base": base})

    return _check


def _declare(root: Path, contract: str) -> None:
    """The contract rides the branch's one unpushed commit."""
    (root / "workshop.toml").write_text(contract)
    _git(root, "add", "-A")
    _git(root, "commit", "--amend", "--no-edit")


def test_the_gate_is_the_reflex_whatever_the_contract_declares(
    rig: tuple[FakeForge, Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # With or without the affected-legs key, the submit's gate is the
    # reflex fm check runs on a machine, with and without --fix, and
    # the submit says why the chain did not spare it.
    fake, root = rig
    calls: list[dict[str, object]] = []
    monkeypatch.setattr("livery.workshop._quality.check", _recording_check(calls))
    _declare(root, '[workspace]\n\n[ci]\nrunners = ["ubuntu-latest"]\n')
    _submit(fake, root, local_check=True, armed=False, follow_to_verdict=False)
    assert calls == [{"full": False, "fix": False, "base": "main"}]
    out = capsys.readouterr().out
    assert "gate: no proved record yet; running the gate" in out
    calls.clear()
    _submit(
        fake, root, local_check=True, fix=True, armed=False, follow_to_verdict=False
    )
    assert calls == [{"full": False, "fix": True, "base": "main"}]


def test_the_gate_skips_a_tree_this_machines_check_proved(
    rig: tuple[FakeForge, Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from livery.workshop import _proved, _quality

    fake, root = rig
    monkeypatch.chdir(root)
    monkeypatch.setattr("livery.footman.data_dir", lambda: root.parent / "home")
    calls: list[dict[str, object]] = []
    monkeypatch.setattr("livery.workshop._quality.check", _recording_check(calls))
    _declare(root, "[workspace]\n\n[ci]\naffected-legs = true\n")
    # No row: the gate runs. Once every unit is proved green: the gate is
    # skipped, with and without --fix.
    _submit(fake, root, local_check=True, armed=False, follow_to_verdict=False)
    assert len(calls) == 1
    plat = _proved.Platform(os="Linux", image="img", python="3.14.0")
    proved_decision = _proved.UnitDecision(
        proved=frozenset({"drift.check@."}), running=()
    )
    monkeypatch.setattr(
        _quality,
        "_proved_decision",
        lambda *a, **kw: (_quality._context(), proved_decision, plat),
    )
    calls.clear()
    _submit(
        fake, root, local_check=True, fix=True, armed=False, follow_to_verdict=False
    )
    assert calls == []
    assert "all 1 unit(s) proved green; skipping" in capsys.readouterr().out
    # An unproved unit makes the gate run again.
    monkeypatch.setattr(_quality, "_proved_decision", lambda *a, **kw: None)
    (root / "more.txt").write_text("more\n")
    _git(root, "add", ".")
    _git(root, "commit", "-m", "feat: more")
    _submit(fake, root, local_check=True, armed=False, follow_to_verdict=False)
    assert len(calls) == 1


def test_the_gate_narrows_against_the_base_when_the_legs_do(
    rig: tuple[FakeForge, Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake, root = rig
    calls: list[dict[str, object]] = []
    monkeypatch.setattr("livery.workshop._quality.check", _recording_check(calls))
    _declare(root, "[workspace]\n\n[ci]\naffected-legs = true\n")
    _git(root, "branch", "develop", "main")
    _git(root, "push", "origin", "develop")
    fake.push(OWNER, NAME, "develop", sha=_git(root, "rev-parse", "develop").strip())
    _submit(
        fake,
        root,
        local_check=True,
        fix=True,
        armed=False,
        follow_to_verdict=False,
        base="develop",
    )
    # The same narrowing the CI legs apply, against the branch the pull
    # request merges into, with the fix mode the caller asked for.
    assert calls == [{"full": False, "fix": True, "base": "develop"}]
    out = capsys.readouterr().out
    assert "running the gate" in out


def test_the_self_heal_gate_narrows_the_same_way(
    rig: tuple[FakeForge, Path],
    monkeypatch: pytest.MonkeyPatch,
    pushes: ForgePushes,
) -> None:
    # A clean advance of main behind an armed submit heals through 17:
    # integrate, gate again, push again. The second gate is the same
    # affected gate, never a silent widening to the whole workspace.
    # The fake merges a green armed PR whatever its distance from
    # main, so the follow answers 17 once by hand, as a strict forge
    # would.
    fake, root = rig
    calls: list[dict[str, object]] = []
    monkeypatch.setattr("livery.workshop._quality.check", _recording_check(calls))
    _declare(root, "[workspace]\n\n[ci]\naffected-legs = true\n")
    other = root.parent / "other"
    _git(
        root.parent,
        "clone",
        str(root.parent / "origin.git"),
        "other",
    )
    (other / "elsewhere.txt").write_text("independent\n")
    _git(other, "add", ".")
    _git(other, "commit", "-m", "feat: independent change")
    _git(other, "push", "origin", "main")
    answered: list[int] = []

    def _follow(*args: object, **kwargs: object) -> None:
        if not answered:
            answered.append(EXIT_BEHIND)
            raise SystemExit(EXIT_BEHIND)

    monkeypatch.setattr(
        "livery.extensions.workflow._submit.follow_pull_request", _follow
    )
    pushes.auto_settle = False  # CI never settles, so the PR waits for the heal
    _submit(fake, root, local_check=True, armed=True)
    assert answered == [EXIT_BEHIND]
    assert calls == [{"full": False, "fix": False, "base": "main"}] * 2
    assert git.behind_base(root, "main") == 0  # the heal integrated the advance


def test_the_self_heal_hands_the_merged_checkout_to_a_fresh_submit(
    rig: tuple[FakeForge, Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    pushes: ForgePushes,
) -> None:
    # The merge can carry the code this process runs, so the gate after
    # it belongs to a fresh submit on the merged code. Above, the
    # handoff cannot start and the heal gates in this process.
    from livery.workshop import _reconcile

    fake, root = rig
    calls: list[dict[str, object]] = []
    monkeypatch.setattr("livery.workshop._quality.check", _recording_check(calls))
    other = root.parent / "other"
    _git(
        root.parent,
        "clone",
        str(root.parent / "origin.git"),
        "other",
    )
    (other / "elsewhere.txt").write_text("independent\n")
    _git(other, "add", ".")
    _git(other, "commit", "-m", "feat: independent change")
    _git(other, "push", "origin", "main")
    answered: list[int] = []

    def _follow(*args: object, **kwargs: object) -> None:
        answered.append(EXIT_BEHIND)
        raise SystemExit(EXIT_BEHIND)

    handed: list[Path] = []

    def _handed_on(root: Path, cause: str) -> None:
        handed.append(root)
        raise SystemExit(0)

    monkeypatch.setattr(
        "livery.extensions.workflow._submit.follow_pull_request", _follow
    )
    monkeypatch.setattr(_reconcile, "_reexec", _handed_on)
    pushes.auto_settle = False
    before = git.head_sha(root)
    with pytest.raises(SystemExit) as caught:
        _submit(fake, root, local_check=True, armed=True)
    assert caught.value.code == 0
    assert answered == [EXIT_BEHIND]
    assert handed == [root]
    # The first gate ran here; the one after the merge is the fresh
    # submit's, on the merged code.
    assert calls == [{"full": False, "fix": False, "base": "main"}]
    out = capsys.readouterr().out
    assert (
        f"the checkout moved from {before[:12]} to {git.head_sha(root)[:12]}; the"
        " submit continues on that code" in out
    )


# --- the one keep-or-drop rule, and the submit's own teardown ------------------


def _squash_and_forget(root: Path, branch: str) -> str:
    """Squash *branch* onto origin's main and delete the remote branch; the tip."""
    tip = _git(root, "rev-parse", branch).strip()
    other = root.parent / "squasher"
    if not other.is_dir():
        _git(
            root.parent,
            "clone",
            "-q",
            str(root.parent / "origin.git"),
            "squasher",
        )
        _git(other, "config", "user.email", "ci@livery.local")
        _git(other, "config", "user.name", "CI")
    _git(other, "fetch", "-q", "origin")
    _git(other, "checkout", "-q", "main")
    _git(other, "reset", "-q", "--hard", "origin/main")
    _git(other, "merge", "-q", "--squash", f"origin/{branch}")
    _git(other, "commit", "-qm", f"squash of {branch}")
    _git(other, "push", "-q", "origin", "main")
    _git(other, "push", "-q", "origin", "--delete", branch)
    _git(root, "fetch", "-q", "--prune", "origin")
    return tip


def test_the_rule_keeps_a_tip_past_the_merged_head_and_frees_the_merged_tip(
    rig: tuple[FakeForge, Path],
) -> None:
    from livery.extensions.workflow._submit import only_local_work

    _fake, root = rig
    git.push(root, "feat/1-first")
    tip = _squash_and_forget(root, "feat/1-first")
    # Without the merged head the ancestry rule speaks, and after a
    # squash it reads every commit as unique: the fallback, pinned.
    assert only_local_work(root, "feat/1-first") == "1 commit(s) not on any remote"
    # A commit past the merge is unique work, named as such.
    (root / "after.txt").write_text("a\n")
    git.commit_all(root, "feat: after the merge")
    assert (
        only_local_work(root, "feat/1-first", merged_head=tip)
        == "1 commit(s) past the merged head"
    )
    _git(root, "reset", "-q", "--hard", tip)
    # The merged head itself holds nothing only here.
    assert only_local_work(root, "feat/1-first", merged_head=tip) == ""
    # Dirt is dirt whatever the head.
    (root / "dirt.txt").write_text("d\n")
    assert (
        only_local_work(root, "feat/1-first", merged_head=tip) == "uncommitted changes"
    )
    (root / "dirt.txt").unlink()


def test_a_merged_submit_in_a_linked_worktree_keeps_a_dirty_tree_and_names_it(
    rig: tuple[FakeForge, Path],
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from livery.extensions.workflow._verdict import follow_pull_request as real_follow

    fake, root = rig
    wt = tmp_path / "wt-dirty"
    _git(root, "worktree", "add", str(wt), "-b", "feat/9-linked", "main")
    (wt / "linked.txt").write_text("w\n")
    _git(wt, "add", ".")
    _git(wt, "commit", "-m", "feat: linked work")
    monkeypatch.chdir(wt)
    linked = wt

    def dirty_follow(*args: object, **kwargs: object) -> object:
        (wt / "scratch.txt").write_text("s\n")  # dirt arrives while the follow waits
        return real_follow(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(
        "livery.extensions.workflow._submit.follow_pull_request", dirty_follow
    )
    number = submit_flow(
        _repo(fake), linked, local_check=False, armed=True, interval=0, timeout=5
    )
    out = capsys.readouterr().out
    pr = _repo(fake).pr.get(number)
    assert pr is not None and pr.merged
    assert "kept the worktree" in out and "uncommitted changes" in out
    assert wt.is_dir() and (wt / "scratch.txt").exists()


def _linked(root: Path, wt: Path) -> None:
    _git(root, "worktree", "add", str(wt), "-b", "feat/9-linked", "main")
    (wt / "linked.txt").write_text("w\n")
    _git(wt, "add", ".")
    _git(wt, "commit", "-m", "feat: linked work")


def _sweep(root: Path, wt: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Remove *wt* the way another command's janitor does."""
    if sys.platform == "win32":
        # Windows refuses to delete a directory that is a process's
        # current directory, so there the janitor can sweep the tree
        # only after this process has left it. Elsewhere the process
        # stays inside the deleted tree, which the tidy must leave.
        monkeypatch.chdir(wt.parent)
    _git(root, "worktree", "remove", "--force", str(wt))


def test_a_merged_submit_whose_worktree_was_swept_meanwhile_finishes_clean(
    rig: tuple[FakeForge, Path],
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Any fm command's janitor sweeps a worktree whose branch merged,
    # so another one can remove the tree between the merge and the
    # tidy: the merge landed, and nothing is left to do.
    from livery.extensions.workflow._verdict import follow_pull_request as real_follow

    fake, root = rig
    wt = tmp_path / "wt-swept"
    _linked(root, wt)
    monkeypatch.chdir(wt)
    linked = wt

    def swept_follow(*args: object, **kwargs: object) -> object:
        result = real_follow(*args, **kwargs)  # type: ignore[arg-type]
        _sweep(root, wt, monkeypatch)
        return result

    monkeypatch.setattr(
        "livery.extensions.workflow._submit.follow_pull_request", swept_follow
    )
    number = submit_flow(
        _repo(fake), linked, local_check=False, armed=True, interval=0, timeout=5
    )
    pr = _repo(fake).pr.get(number)
    assert pr is not None and pr.merged
    assert f"the worktree {wt} is gone already" in capsys.readouterr().out
    assert Path.cwd().is_dir()


def test_a_worktree_swept_while_the_tidy_runs_still_finishes_clean(
    rig: tuple[FakeForge, Path],
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from livery.extensions.workflow import _submit

    fake, root = rig
    wt = tmp_path / "wt-racing"
    _linked(root, wt)
    monkeypatch.chdir(wt)
    linked = wt
    real_check = _submit.only_local_work

    def swept_mid_tidy(*args: object, **kwargs: object) -> str:
        found = real_check(*args, **kwargs)  # type: ignore[arg-type]
        _sweep(root, wt, monkeypatch)
        return found

    monkeypatch.setattr(_submit, "only_local_work", swept_mid_tidy)
    number = submit_flow(
        _repo(fake), linked, local_check=False, armed=True, interval=0, timeout=5
    )
    pr = _repo(fake).pr.get(number)
    assert pr is not None and pr.merged
    assert f"the worktree {wt} is gone already" in capsys.readouterr().out


@pytest.mark.parametrize("error", [FileNotFoundError, NotADirectoryError, git.GitError])
def test_the_tidy_reads_every_error_as_a_sweep_only_when_the_tree_is_gone(
    rig: tuple[FakeForge, Path],
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    error: type[Exception],
) -> None:
    # Each platform's error, forced on every platform: the CI legs
    # meet only their own. The last is an in-process reader's.
    from livery.extensions.workflow import _submit

    fake, _ = rig
    tree = tmp_path / "wt-gone"
    tree.mkdir()
    gone = tree

    def present(*args: object) -> None:
        raise error(2, "no such program: git")

    # A tree that is still there turns the error into a fault: a missing
    # executable, say. It raises.
    monkeypatch.setattr(_submit, "_tidy_tree", present)
    with pytest.raises(error, match="no such program"):
        _submit._tidy_after_merge(  # pyright: ignore[reportPrivateUsage]
            _repo(fake), gone, "feat/9-gone", "main", 1
        )

    def swept(*args: object) -> None:
        tree.rmdir()
        raise error(2, "the directory is gone")

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(_submit, "_tidy_tree", swept)
    _submit._tidy_after_merge(  # pyright: ignore[reportPrivateUsage]
        _repo(fake), gone, "feat/9-gone", "main", 1
    )
    assert f"the worktree {tree} is gone already" in capsys.readouterr().out


def test_a_merged_submit_in_a_linked_worktree_removes_the_worktree(
    rig: tuple[FakeForge, Path],
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake, root = rig
    wt = tmp_path / "wt-merged"
    _git(root, "worktree", "add", str(wt), "-b", "feat/9-linked", "main")
    (wt / "linked.txt").write_text("w\n")
    _git(wt, "add", ".")
    _git(wt, "commit", "-m", "feat: linked work")
    monkeypatch.chdir(wt)
    linked = wt
    number = submit_flow(
        _repo(fake), linked, local_check=False, armed=True, interval=0, timeout=5
    )
    out = capsys.readouterr().out
    pr = _repo(fake).pr.get(number)
    assert pr is not None and pr.merged
    # The submit opened the tree's work and closes it: the tree and
    # the local branch are gone, and the shell is told where to go.
    assert "removed the worktree" in out and "cd " in out
    assert not wt.exists()
    assert _git(root, "branch", "--list", "feat/9-linked").strip() == ""
    # The main checkout is not the submit's to move.
    assert _git(root, "rev-parse", "--abbrev-ref", "HEAD").strip() == "feat/1-first"


def test_the_verbs_that_remove_a_worktree_own_the_real_directory() -> None:
    # Removing a linked worktree moves the process into the main checkout
    # (Windows refuses to remove a directory a process stands in), and
    # footman lets only a serial task move the real directory: the first
    # live teardown at a merge stopped on that refusal.
    from livery.extensions.workflow._submit import abandon, submit_default

    assert getattr(submit_default, "_footman_serial", False) is True
    assert getattr(abandon, "_footman_serial", False) is True


def test_a_merged_submit_in_the_main_checkout_keeps_its_branch(
    rig: tuple[FakeForge, Path],
) -> None:
    fake, root = rig
    _submit(fake, root, armed=True)
    # A person reads the run from here; the janitor's branch rule
    # drops the branch later.
    assert git.current_branch(root) == "feat/1-first"


# --- slice 2: no-close, a named abandon, and arming a green pull request ------


def test_base_submit_submits_without_closing_issues(
    rig: tuple[FakeForge, Path],
) -> None:
    fake, root = rig
    issue = _repo(fake).issue.create("the work behind feat/1-first")
    assert issue.number == 1
    number = _submit(fake, root, armed=True)
    pr = _repo(fake).pr.get(number)
    assert pr is not None and pr.merged and "Closes #" not in pr.body
    live = _repo(fake).issue.get(1)
    assert live is not None and live.state == "open"


def test_abandon_of_a_named_branch_refuses_a_dirty_worktree_then_removes_it(
    rig: tuple[FakeForge, Path], tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    fake, root = rig
    repo = _repo(fake)
    # A branch that is nowhere is nothing to undo, said plainly.
    abandon_flow(repo, root, "feat/9-nowhere", "main")
    assert "no open pull request for feat/9-nowhere" in capsys.readouterr().out
    wt = tmp_path / "wt-named"
    _git(root, "worktree", "add", str(wt), "-b", "feat/9-linked", "main")
    (wt / "linked.txt").write_text("w\n")
    _git(wt, "add", ".")
    _git(wt, "commit", "-m", "feat: linked work")
    linked = wt
    git.push(linked, "feat/9-linked")
    repo.pr.open("feat/9-linked", "main", "feat: linked work")
    (wt / "dirt.txt").write_text("d\n")
    with pytest.raises(_FAILURES, match="uncommitted changes"):
        abandon_flow(repo, root, "feat/9-linked", "main")
    (wt / "dirt.txt").unlink()
    abandon_flow(repo, root, "feat/9-linked", "main")
    out = capsys.readouterr().out
    assert "removed the worktree" in out and "deleted feat/9-linked" in out
    assert not wt.exists()
    assert _git(root, "branch", "--list", "feat/9-linked").strip() == ""
    closed = repo.pr.find_by_head("feat/9-linked", state="all")
    assert closed is not None and closed.state == "closed" and not closed.merged
    # This checkout never moved, and the output does not say it did.
    assert git.current_branch(root) == "feat/1-first"
    assert "back on" not in out


def test_a_refused_arm_on_a_running_pull_request_follows_ci_and_merges_when_green(
    rig: tuple[FakeForge, Path],
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    pushes: ForgePushes,
) -> None:

    fake, root = rig
    repo = _repo(fake)

    def refuse(number: int, *, title: str, message: str = "") -> None:
        raise ForgeError("Commit title is too long (maximum is 80 characters)")

    monkeypatch.setattr(repo.pr, "arm", refuse)
    monkeypatch.setattr("livery.extensions.workflow._submit._HOLD_POLL", 0.0)
    real = repo.checks.status
    verdicts = iter(["pending", "pending"])

    def running(sha: str) -> object:
        found = real(sha)
        state = next(verdicts, found.state)
        return found if state == found.state else replace(found, state=state)

    monkeypatch.setattr(repo.checks, "status", running)
    # Red after the wait: refused, naming the refusal and the state.
    pushes.outcome = "failure"
    with pytest.raises(_FAILURES, match=r"arming was refused \(Commit title is too"):
        submit_flow(repo, root, local_check=False, armed=True, interval=0, timeout=5)
    # Green after the wait: followed and merged. A new head, since the
    # fake keeps the red verdict of the old one.
    verdicts = iter(["pending", "pending"])
    pushes.outcome = "success"
    (root / "more.txt").write_text("m\n")
    git.commit_all(root, "feat: more work")
    number = submit_flow(
        repo, root, local_check=False, armed=True, interval=0, timeout=5
    )
    out = capsys.readouterr().out
    assert "CI is still running, so the submit follows it" in out
    # Merged here, so the submit says merged, never armed.
    assert f"  merged: PR #{number}" in out
    assert "armed: PR" not in out
    pr = repo.pr.get(number)
    assert pr is not None and pr.merged


def test_arming_a_green_pull_request_merges_it_when_the_forge_refuses_to_arm(
    rig: tuple[FakeForge, Path],
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    pushes: ForgePushes,
) -> None:

    fake, root = rig
    repo = _repo(fake)

    def refuse(number: int, *, title: str, message: str = "") -> None:
        raise ForgeError("Pull request Pull request is in clean status", status=422)

    monkeypatch.setattr(repo.checks, "status", repo.checks.status)
    monkeypatch.setattr(repo.pr, "arm", refuse)
    # Red: refused, naming the forge's own error.
    pushes.outcome = "failure"
    with pytest.raises(_FAILURES, match="clean status"):
        submit_flow(repo, root, local_check=False, armed=True, interval=0, timeout=5)
    # Green: merged when green was the intent, and it is green. A new
    # head, since the fake keeps the red verdict of the old one.
    pushes.outcome = "success"
    (root / "more.txt").write_text("m\n")
    git.commit_all(root, "feat: more work")
    number = submit_flow(
        repo, root, local_check=False, armed=True, interval=0, timeout=5
    )
    out = capsys.readouterr().out
    assert "arming refused" in out and "merged now" in out
    assert f"  merged: PR #{number}" in out
    assert "armed: PR" not in out
    pr = repo.pr.get(number)
    assert pr is not None and pr.merged


def test_the_base_is_the_recorded_parent_while_origin_has_it(
    rig: tuple[FakeForge, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    from livery.extensions.workflow._submit import resolve_base

    _fake, root = rig
    # No record: the default stands, silently.
    assert resolve_base(root, "main", given=False) == "main"
    git.config_set(root, "branch.feat/1-first.workshop-parent", "feat/0-parent")
    # The parent gone from origin (merged, its branch deleted): the
    # default again, said out loud. The fallback before the happy path.
    assert resolve_base(root, "main", given=False) == "main"
    assert "gone from origin" in capsys.readouterr().out
    _git(root, "branch", "feat/0-parent", "origin/main")
    _git(root, "push", "-u", "origin", "feat/0-parent")
    assert resolve_base(root, "main", given=False) == "feat/0-parent"
    # The parent merged and the forge deleted its branch, which is the
    # state a stacked child submits in. A plain fetch does not prune, so
    # the tracking ref is still here and answers as if the branch were
    # too; origin itself is the only honest answer.
    head = git.remote_head(root, "feat/0-parent")
    _git(root, "push", "origin", "--delete", "feat/0-parent")
    # The forge deletes the branch, not this checkout, so the tracking
    # ref stays until something prunes it. Put it back to be that state.
    _git(root, "update-ref", "refs/remotes/origin/feat/0-parent", head)
    assert git.remote_head(root, "feat/0-parent") == head
    assert resolve_base(root, "main", given=False) == "main"
    assert "gone from origin" in capsys.readouterr().out
    # The flag wins over the record.
    assert resolve_base(root, "release", given=True) == "release"


def test_a_stacked_branch_whose_parent_merged_moves_its_own_commits_before_the_push(
    rig: tuple[FakeForge, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    fake, root = rig
    root = root
    # The parent: two commits, the second fixing the first, pushed; the
    # child starts on it, as `fm start --from` leaves it.
    _git(root, "checkout", "-b", "feat/0-parent", "origin/main")
    (root / "shared.txt").write_text("a\nb\nc\n")
    _git(root, "add", ".")
    _git(root, "commit", "-m", "feat: the parent")
    (root / "shared.txt").write_text("a\nB\nc\n")
    _git(root, "commit", "-am", "fix: the parent's fix")
    _git(root, "push", "-u", "origin", "feat/0-parent")
    start = git.head_sha(root)
    _git(root, "checkout", "-B", "feat/1-first", "feat/0-parent")
    _stack.record_stack(root, "feat/1-first", "feat/0-parent", start)
    (root / "shared.txt").write_text("a\nB\nc\nd\n")
    _git(root, "commit", "-am", "feat: the child")
    # The parent lands on main as one squash commit, and origin deletes
    # its branch: a merge of main into the child would replay the squash
    # against the parent's own two commits.
    _git(root, "checkout", "-b", "landing", "origin/main")
    _git(root, "merge", "--squash", "feat/0-parent")
    _git(root, "commit", "-m", "feat: the parent (#0)")
    _git(root, "push", "origin", "landing:main")
    _git(root, "push", "origin", "--delete", "feat/0-parent")
    _git(root, "checkout", "feat/1-first")
    _git(root, "branch", "-D", "landing")
    _submit(fake, root, armed=False, follow_to_verdict=False)
    out = capsys.readouterr().out
    assert "feat/0-parent has merged: feat/1-first stands on main now" in out
    subjects = _git(root, "log", "--format=%s", "origin/main..HEAD").split("\n")[:-1]
    assert subjects == ["feat: the child"]
    # The rewrite reached origin: the push went with the lease.
    assert _git(root, "ls-remote", "origin", "feat/1-first").split()[0] == (
        git.head_sha(root)
    )


def test_an_armed_stacked_branch_waits_for_its_open_parent_unarmed(
    rig: tuple[FakeForge, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    """A child of an open parent is never armed; the recovery is named."""
    fake, root = rig
    root = root
    _git(root, "checkout", "-b", "feat/0-parent", "origin/main")
    (root / "parent.txt").write_text("p\n")
    _git(root, "add", ".")
    _git(root, "commit", "-m", "feat: the parent")
    git.push(root, "feat/0-parent")
    _git(root, "checkout", "-B", "feat/1-first", "feat/0-parent")
    _stack.record_stack(root, "feat/1-first", "feat/0-parent", git.head_sha(root))
    (root / "child.txt").write_text("c\n")
    _git(root, "add", ".")
    _git(root, "commit", "-m", "feat: the child")
    # The task resolves the base from the record before the flow runs.
    number = _submit(
        fake, root, armed=True, follow_to_verdict=False, base="feat/0-parent"
    )
    out = capsys.readouterr().out
    assert (
        "  arming: off - feat/0-parent is still open; after it merges, run"
        " `fm sync` then `fm submit --armed`"
    ) in out
    repo = _repo(fake)
    pr = repo.pr.get(number)
    assert pr is not None and pr.base_branch == "feat/0-parent"
    assert not repo.pr.is_armed(number)


def test_the_watch_prints_each_jobs_move_and_names_the_red_one_with_its_lines(
    rig: tuple[FakeForge, Path],
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    pushes: ForgePushes,
) -> None:
    from livery.extensions.workflow._verdict import follow_pull_request
    from livery.workshop._verdict import (
        EXIT_CI_FAILED,
        JobWatch,
        elapsed_label,
    )

    assert [elapsed_label(s) for s in (0, 37, 65, 3725)] == [
        "0s",
        "37s",
        "1m05s",
        "1h02m",
    ]

    fake, root = rig
    pushes.auto_settle = False
    pushes.outcome = "failure"
    number = _submit(fake, root, armed=False, follow_to_verdict=False)
    repo = _repo(fake)
    pr = repo.pr.get(number)
    assert pr is not None
    # The clock is read once when the watch starts and once per line.
    ticks = iter([0.0, 0.0, 12.0, 65.0])
    watch = JobWatch(clock=lambda: next(ticks))
    # The first report names the queued job; a report with nothing moved
    # prints nothing at all.
    assert watch.report(repo, pr.head_sha) == ["      0s  ci.yml / gate: queued"]
    assert watch.report(repo, pr.head_sha) == []
    fake.start_runs(OWNER, NAME, pr.head_sha)
    assert watch.report(repo, pr.head_sha) == ["     12s  ci.yml / gate: running"]
    # A log the forge has not stored yet: the red job is named alone.
    stored = type(repo.checks).job_log

    def not_yet(self: object, job: int) -> str:
        raise ForgeError("not stored yet", status=404)

    monkeypatch.setattr(type(repo.checks), "job_log", not_yet)
    fake.settle(OWNER, NAME, pr.head_sha)
    assert watch.report(repo, pr.head_sha) == ["   1m05s  ci.yml / gate: failed"]
    # With the log there, the failure lines print under the name.
    monkeypatch.setattr(type(repo.checks), "job_log", stored)
    fresh = JobWatch(clock=lambda: 0.0)
    log = "collecting\nFAILED tests/test_x.py::test_y - boom\n1 failed\n"
    monkeypatch.setattr(type(repo.checks), "job_log", lambda self, job: log)
    lines = fresh.report(repo, pr.head_sha)
    assert lines == [
        "      0s  ci.yml / gate: failed",
        "          FAILED tests/test_x.py::test_y - boom",
    ]
    # The follow prints the same, then the verdict naming the job.
    capsys.readouterr()
    with pytest.raises(SystemExit) as caught:
        follow_pull_request(repo, "feat/1-first", root, interval=0, timeout=1)
    assert caught.value.code == EXIT_CI_FAILED
    out = capsys.readouterr().out
    assert out.index("ci.yml / gate: failed") < out.index(
        "ci-failed: ci.yml: gate (failure)"
    )


def test_a_profiled_submit_puts_the_run_it_followed_in_its_own_trace(
    rig: tuple[FakeForge, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The phase's point: one file from the local command to the last test.

    The submit follows the run to its merge and then hands that run to
    whatever is keeping this command's trace, so the timeline holds the verb
    and the run it caused rather than the verb alone.
    """
    fake, root = rig
    box = tmp_path / "box"
    box.mkdir()
    monkeypatch.setenv("FM_PROFILE_DIR", str(box))
    _submit(fake, root, armed=True)
    printed = capsys.readouterr().out
    assert "joins this trace" in printed, printed
    (fragment,) = list(box.glob("*.json"))
    events = json.loads(fragment.read_text(encoding="utf-8"))["traceEvents"]
    # Every job the forge listed for the run, on the wall clock.
    assert [e["name"] for e in events if e.get("cat") == "job"]
    assert min(e["ts"] for e in events if "ts" in e) > 1.7e15


def test_an_unprofiled_submit_asks_the_forge_for_no_run_at_all(
    rig: tuple[FakeForge, Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The ordinary submit pays one environment read and nothing else."""
    fake, root = rig
    monkeypatch.delenv("FM_PROFILE_DIR", raising=False)
    _submit(fake, root, armed=True)
    assert "joins this trace" not in capsys.readouterr().out


def test_a_red_run_is_traced_too(
    rig: tuple[FakeForge, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    pushes: ForgePushes,
) -> None:
    """A timeline is wanted most where something went wrong.

    The first profiled submit of this feature followed a run that went red
    and wrote a file holding the submit's own task and nothing else, because
    the trace was taken on the way to a merge rather than at every way out.
    """
    fake, root = rig
    box = tmp_path / "box"
    box.mkdir()
    monkeypatch.setenv("FM_PROFILE_DIR", str(box))
    pushes.outcome = "failure"
    with pytest.raises(SystemExit) as exited:
        _submit(fake, root, armed=True)
    assert exited.value.code == EXIT_CI_FAILED
    assert "joins this trace" in capsys.readouterr().out
    assert len(list(box.glob("*.json"))) == 1


def test_ci_logs_surfaces_annotations_and_failure_reason_across_forges(
    rig: tuple[FakeForge, Path],
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from livery.forge import Annotation
    from livery.workshop._ci_tasks import logs_flow

    fake, root = rig
    repo = _repo(fake)
    sha = git.head_sha(root)
    branch = git.current_branch(root)

    # Cancelled GitHub-shaped job whose log 404s (runner never acquired):
    # annotations still explain the failure, and "no failed jobs" is not printed.
    fake.push(OWNER, NAME, branch, outcome="hang", sha=sha)
    run = repo.checks.runs(head_sha=sha)[0]
    repo.checks.cancel_run(run.id)
    job = repo.checks.jobs(run.id)[0]
    fake.add_annotation(
        OWNER,
        NAME,
        job.id,
        Annotation(
            level="failure",
            message="The job was not acquired by Runner of type hosted",
        ),
    )
    fake.add_annotation(
        OWNER,
        NAME,
        job.id,
        Annotation(
            level="warning",
            title="lint",
            path="src/app.py",
            start_line=10,
            end_line=12,
            message="first line\nsecond line",
        ),
    )
    monkeypatch.setattr(
        repo.checks,
        "job_log",
        lambda _job_id: (_ for _ in ()).throw(ForgeError("Not Found", status=404)),
    )
    logs_flow(repo, root)
    out = capsys.readouterr().out
    assert "ci.yml / gate: cancelled" in out
    assert "annotations:" in out
    assert "[failure] The job was not acquired by Runner of type hosted" in out
    assert "[warning] src/app.py:10-12: lint: first line" in out
    assert "      second line" in out
    assert "log not available yet (404)" in out
    assert "no failed jobs" not in out

    # GitLab-shaped forge (job_annotations unsupported) with Job.failure_reason:
    # degrades cleanly without Unsupported escaping and prints failure_reason.
    gitlab_fake = FakeForge(capabilities=("auto_merge", "ci_secrets"))
    gitlab_repo = gitlab_fake.create_repo(OWNER, NAME, private=True, description="gl")
    gitlab_fake.push(OWNER, NAME, branch, outcome="failure", sha=sha)
    gitlab_fake.settle(OWNER, NAME, sha)
    gl_run = gitlab_repo.checks.runs(head_sha=sha)[0]
    gl_job = gitlab_repo.checks.jobs(gl_run.id)[0]
    gitlab_fake.set_failure_reason(OWNER, NAME, gl_job.id, "runner_system_failure")
    logs_flow(gitlab_repo, root)
    gl_out = capsys.readouterr().out
    assert "ci.yml / gate: failure" in gl_out
    assert "failure reason: runner_system_failure" in gl_out
    assert "annotations:" not in gl_out
    assert f"job {gl_job.id} concluded failure" in gl_out

    # Annotation read failure (ForgeError) degrades cleanly and never hides the log.
    monkeypatch.setattr(
        repo.checks,
        "job_log",
        lambda _job_id: "step failed\nFAILED tests/test_a.py::test_b\n",
    )
    monkeypatch.setattr(
        repo.checks,
        "job_annotations",
        lambda _job_id: (_ for _ in ()).throw(ForgeError("boom", status=500)),
    )
    logs_flow(repo, root)
    degraded_out = capsys.readouterr().out
    assert "FAILED tests/test_a.py::test_b" in degraded_out
    assert "annotations:" not in degraded_out


def test_status_and_ci_verbs_target_another_pr_by_number(
    rig: tuple[FakeForge, Path],
    capsys: pytest.CaptureFixture[str],
    pushes: ForgePushes,
) -> None:
    from livery.workshop._ci_tasks import (
        _target_pr,
        logs_flow,
        runs_status_flow,
    )
    from livery.workshop._verdict import EXIT_CLOSED

    fake, root = rig
    pushes.outcome = "failure"
    _submit(fake, root, armed=False, follow_to_verdict=False)
    repo = _repo(fake)
    first_pr = repo.pr.find_by_head(git.current_branch(root))
    assert first_pr is not None

    # Switch to an unrelated branch (main) so HEAD is NOT the PR's branch.
    _git(root, "checkout", "main")
    target = _target_pr(repo, root, f"#{first_pr.number}", allow_closed=True)
    assert target is not None and target.number == first_pr.number
    assert _target_pr(repo, root, "") is None

    # status, ci.status, and ci.logs inspect PR #1 from main.
    assert status_flow(repo, root, pr=target) == EXIT_CI_FAILED
    assert "ci-failed" in capsys.readouterr().out

    assert runs_status_flow(repo, root, pr=target) == EXIT_CI_FAILED
    out = capsys.readouterr().out
    assert f"PR #{first_pr.number}" in out

    logs_flow(repo, root, pr=target)
    assert "ci.yml / gate: failure" in capsys.readouterr().out

    # ci.rerun targets PR #1 from main and re-queues its run.
    rerun_flow(repo, root, settle_interval=0, pr=target)
    assert "re-running ci.yml" in capsys.readouterr().out

    # ci.cancel targets PR #1 from main and cancels its queued run.
    cancel_flow(repo, root, pr=target)
    assert "cancelled ci.yml" in capsys.readouterr().out
    cancel_flow(repo, root, pr=target)
    assert f"nothing running for PR #{first_pr.number}" in capsys.readouterr().out

    # Mutually exclusive PR + --point fails cleanly.
    with pytest.raises(Failed, match="not both"):
        runs_status_flow(repo, root, trigger="nightly", pr=target)
    with pytest.raises(Failed, match="not both"):
        logs_flow(repo, root, trigger="nightly", pr=target)

    # Closed PR is inspectable via status_flow (allow_closed=True),
    # and follow_pull_request with pr_number tracks it from another branch.
    repo.pr.close(first_pr.number)
    closed = _target_pr(repo, root, str(first_pr.number), allow_closed=True)
    assert closed is not None
    assert status_flow(repo, root, pr=closed) == EXIT_CLOSED
    capsys.readouterr()
    with pytest.raises(SystemExit) as ended:
        follow_pull_request(
            repo,
            closed.head_branch,
            root,
            pr_number=closed.number,
            interval=0,
            timeout=5,
        )
    assert ended.value.code == EXIT_CLOSED
    assert f"PR #{closed.number} is closed" in capsys.readouterr().out


def test_job_watch_falls_back_to_annotations_and_failure_reason_when_log_missing(
    rig: tuple[FakeForge, Path],
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from livery.extensions.workflow._verdict import follow_pull_request
    from livery.forge import Annotation
    from livery.workshop._verdict import EXIT_CI_FAILED, JobWatch

    fake, root = rig
    repo = _repo(fake)
    sha = git.head_sha(root)
    branch = git.current_branch(root)
    fake.push(OWNER, NAME, branch, outcome="hang", sha=sha)
    repo.pr.open(branch, "main", "feat: first")
    run = repo.checks.runs(head_sha=sha)[0]
    repo.checks.cancel_run(run.id)
    job = repo.checks.jobs(run.id)[0]
    fake.add_annotation(
        OWNER,
        NAME,
        job.id,
        Annotation(
            level="failure",
            path=".github",
            start_line=1,
            end_line=1,
            message="The job was not acquired by Runner of type hosted",
        ),
    )
    monkeypatch.setattr(
        repo.checks,
        "job_log",
        lambda _job_id: (_ for _ in ()).throw(ForgeError("Not Found", status=404)),
    )
    watch = JobWatch(clock=lambda: 0.0)
    lines = watch.report(repo, sha)
    assert lines == [
        "      0s  ci.yml / gate: cancelled",
        "          [failure] .github:1:"
        " The job was not acquired by Runner of type hosted",
    ]
    # A log with no failure marks also falls back to annotations.
    monkeypatch.setattr(repo.checks, "job_log", lambda _job_id: "plain output only\n")
    assert JobWatch(clock=lambda: 0.0).report(repo, sha) == lines
    # A non-merged watch ending names the exact store.show --row command.
    capsys.readouterr()
    with pytest.raises(SystemExit) as caught:
        follow_pull_request(repo, branch, root, interval=0, timeout=1)
    assert caught.value.code == EXIT_CI_FAILED
    out = capsys.readouterr().out
    assert "store.show diagnostics --row=" in out

    # GitLab-shaped forge (job_annotations unsupported) surfaces Job.failure_reason.
    gitlab_fake = FakeForge(capabilities=("auto_merge", "ci_secrets"))
    gitlab_repo = gitlab_fake.create_repo(OWNER, NAME, private=True, description="gl")
    gitlab_fake.push(OWNER, NAME, branch, outcome="failure", sha=sha)
    gitlab_fake.settle(OWNER, NAME, sha)
    gl_run = gitlab_repo.checks.runs(head_sha=sha)[0]
    gl_job = gitlab_repo.checks.jobs(gl_run.id)[0]
    gitlab_fake.set_failure_reason(OWNER, NAME, gl_job.id, "runner_system_failure")
    assert JobWatch(clock=lambda: 0.0).report(gitlab_repo, sha) == [
        "      0s  ci.yml / gate: failed",
        "          failure reason: runner_system_failure",
    ]


def test_submit_post_merge_cleanup_fast_forwards_clean_main(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Post-merge worktree cleanup fast-forwards clean main and spares dirty main."""
    from livery.extensions.workflow._submit import _tidy_after_merge

    origin = tmp_path / "origin.git"
    _git(tmp_path, "init", "--bare", "-b", "main", str(origin))
    main_repo = tmp_path / "ws"
    _git(tmp_path, "clone", str(origin), str(main_repo))
    for k, v in (
        ("user.name", "Test"),
        ("user.email", "test@acme.test"),
        ("commit.gpgsign", "false"),
    ):
        _git(main_repo, "config", k, v)
    (main_repo / "workshop.toml").write_text(
        '[workspace]\nname = "demo"\nextensions = []\n\n'
        '[forge]\nkind = "github"\nowner = "willemkokke"\n',
        encoding="utf-8",
    )
    (main_repo / "seed.txt").write_text("s\n", encoding="utf-8")
    _git(main_repo, "add", "-A")
    _git(main_repo, "commit", "-m", "chore: seed")
    _git(main_repo, "push", "-u", "origin", "main")
    old_main_sha = _git(main_repo, "rev-parse", "HEAD").strip()

    fake = FakeForge()
    fake.create_repo(OWNER, NAME, private=True, description="demo")
    repo = fake.repository(OWNER, NAME)

    def _merge_on_origin(branch: str, filename: str) -> tuple[Path, int, str]:
        wt = tmp_path / f"wt-{filename}"
        _git(main_repo, "worktree", "add", "-b", branch, str(wt), "main")
        (wt / f"{filename}.txt").write_text(f"{filename}\n", encoding="utf-8")
        _git(wt, "add", "-A")
        _git(wt, "commit", "-m", f"feat: {filename}")
        _git(wt, "push", "-u", "origin", branch)
        tip = _git(wt, "rev-parse", "HEAD").strip()
        fake.push(OWNER, NAME, branch, sha=tip)
        pr = repo.pr.open(branch, "main", f"feat: {filename}")
        fake.settle(OWNER, NAME, tip)
        repo.pr.merge_now(pr.number, title=f"feat: {filename}")
        # Simulate the merged squash landing on origin/main via a second clone.
        peer = tmp_path / f"peer-{filename}"
        _git(tmp_path, "clone", str(origin), str(peer))
        for k, v in (
            ("user.name", "Test"),
            ("user.email", "test@acme.test"),
            ("commit.gpgsign", "false"),
        ):
            _git(peer, "config", k, v)
        (peer / f"{filename}.txt").write_text(f"{filename}\n", encoding="utf-8")
        _git(peer, "add", "-A")
        _git(peer, "commit", "-m", f"feat: {filename} (#{pr.number})")
        _git(peer, "push", "origin", "main")
        new_main = _git(peer, "rev-parse", "HEAD").strip()
        return wt, pr.number, new_main

    # Case 1 (refusal/guard first): dirty primary checkout on main is NEVER touched.
    wt_dirty, pr_dirty, main_after_1 = _merge_on_origin("feat/dirty-guard", "one")
    (main_repo / "local-untracked.txt").write_text("keep me\n", encoding="utf-8")
    monkeypatch.chdir(wt_dirty)
    _tidy_after_merge(repo, wt_dirty, "feat/dirty-guard", "main", pr_dirty)
    out_dirty = capsys.readouterr().out
    assert not wt_dirty.exists()
    assert "fast-forwarded main" not in out_dirty
    assert _git(main_repo, "rev-parse", "HEAD").strip() == old_main_sha
    assert (main_repo / "local-untracked.txt").is_file()
    (main_repo / "local-untracked.txt").unlink()

    # Case 2 (happy path): clean primary checkout on main fast-forwards to origin/main.
    wt_clean, pr_clean, main_after_2 = _merge_on_origin("feat/clean-ff", "two")
    monkeypatch.chdir(wt_clean)
    _tidy_after_merge(repo, wt_clean, "feat/clean-ff", "main", pr_clean)
    out_clean = capsys.readouterr().out
    assert not wt_clean.exists()
    assert f"fast-forwarded main to {main_after_2[:8]}" in out_clean
    assert _git(main_repo, "rev-parse", "HEAD").strip() == main_after_2
    assert main_after_2 != main_after_1
