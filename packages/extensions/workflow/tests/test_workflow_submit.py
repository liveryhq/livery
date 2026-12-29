"""submit, status, ci, and abort on the fake, with a real git repository."""

from __future__ import annotations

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
    Plan,
    abandon_flow,
    merge_flow,
    prepare,
    submit_arm,
    submit_body_context,
    submit_disarm,
    submit_merge,
)
from livery.extensions.workflow._verdict import classify
from livery.footman import Failed
from livery.forge import (
    ForgeError,
    Label,
    RepoConfig,
    Repository,
)
from livery.forge.testing import FakeForge
from livery.workshop._ci_tasks import cancel_flow
from livery.workshop._verdict import (
    EXIT_CI_FAILED,
    EXIT_PENDING,
    EXIT_TIMEOUT,
)
from workshop_seeds import (  # noqa: F401
    ForgePushes,
    Seeds,
    _seed_home,
    seed_copier,
    wire_pushes,
)


def test_submit_opens_arms_and_merges(rig: tuple[FakeForge, Path]) -> None:
    fake, root = rig
    number = _submit(fake, root, armed=True)
    pr = _repo(fake).pr.get(number)
    assert pr is not None and pr.merged
    assert pr.title == "feat: the first change"


def test_a_second_submit_reuses_the_pr(rig: tuple[FakeForge, Path]) -> None:
    fake, root = rig
    first = _submit(fake, root, armed=False, follow_to_verdict=False)
    (root / "work.txt").write_text("more\n")
    _git(root, "commit", "-am", "feat: more work")
    second = _submit(fake, root, armed=False, follow_to_verdict=False)
    assert first == second
    repo = _repo(fake)
    assert len([p for p in [repo.pr.get(first)] if p]) == 1


def test_an_unarmed_green_submit_parks_cleanly(rig: tuple[FakeForge, Path]) -> None:
    # Deliberately unarmed and green is the run finishing its job, so
    # it returns instead of raising; 11 is reserved for an armed submit
    # whose schedule went missing.
    fake, root = rig
    number = _submit(fake, root, armed=False)
    pr = _repo(fake).pr.get(number)
    assert pr is not None and pr.state == "open" and not pr.merged


def test_red_ci_names_the_failing_job(
    rig: tuple[FakeForge, Path], pushes: ForgePushes
) -> None:
    fake, root = rig
    pushes.outcome = "failure"
    with pytest.raises(SystemExit) as caught:
        _submit(fake, root, armed=True)
    assert caught.value.code == EXIT_CI_FAILED
    number = 1
    verdict = classify(_repo(fake), "feat/1-first", root)
    assert verdict.exit_code == EXIT_CI_FAILED
    assert "ci.yml" in verdict.detail
    assert verdict.pr_number == number


def test_self_heal_integrates_a_conflicting_base(rig: tuple[FakeForge, Path]) -> None:
    # Another clone advances main with a conflicting edit; the submit
    # classifies 10 on the green PR, integrates, and re-submits. The
    # conflict is real, so the heal stops on the merge for a person.
    fake, root = rig
    other = root.parent / "other"
    _git(
        root.parent,
        "clone",
        str(root.parent / "origin.git"),
        "other",
    )
    (other / "work.txt").write_text("their conflicting line\n")
    _git(other, "add", ".")
    _git(other, "commit", "-m", "feat: their change")
    _git(other, "push", "origin", "main")
    with pytest.raises(_FAILURES) as caught:
        _submit(fake, root, armed=False)
    message = str(caught.value)
    assert "resolve it, commit" in message  # the heal engaged and handed over


def test_self_heal_integrates_a_clean_advance(rig: tuple[FakeForge, Path]) -> None:
    # A non-conflicting advance of main: with the strict reading the
    # branch is merely behind, which an unarmed PR reports as 11 and
    # an armed one heals through 17; here the conflict probe stays
    # quiet and the flow ends disarmed after the push.
    fake, root = rig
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
    number = _submit(fake, root, armed=False)
    pr = _repo(fake).pr.get(number)
    assert pr is not None and pr.state == "open"
    assert git.behind_base(root, "main") > 0  # behind alone never parks a submit red


def test_the_lost_arm_schedule_is_retried(rig: tuple[FakeForge, Path]) -> None:
    fake, root = rig
    fake.faults.lose_arm_schedule = 1
    number = _submit(fake, root, armed=True)
    pr = _repo(fake).pr.get(number)
    assert pr is not None and pr.merged


def test_a_red_hold_refuses_at_once_and_never_waits(
    rig: tuple[FakeForge, Path],
    monkeypatch: pytest.MonkeyPatch,
    pushes: ForgePushes,
) -> None:
    # Red first: merging against red checks must surface on the
    # first answer with the classified message and the forge's
    # words, never after a wait.
    from livery.extensions.workflow._submit import _follow_merge_state

    def _no_sleep(_s: float) -> None:
        pytest.fail("a red refusal must never wait")

    fake, root = rig
    pushes.outcome = "failure"
    number = _submit(fake, root, armed=False, follow_to_verdict=False)
    repo = _repo(fake)
    pr = repo.pr.get(number)
    assert pr is not None
    fake._repos[(OWNER, NAME)].required_contexts = ("ci / gate (pull_request)",)
    monkeypatch.setattr("livery.workshop._verdict.time.sleep", _no_sleep)
    with pytest.raises(_FAILURES) as caught:
        _follow_merge_state(
            repo, "gitea", number, repo.pr.merge_now, number, title="feat: x"
        )
    message = str(caught.value)
    assert "required checks are red" in message
    assert "the forge said" in message


def test_a_discovered_merge_walks_past_quietly(rig: tuple[FakeForge, Path]) -> None:
    # The armed schedule can land the merge while a follow loop is
    # mid-flight; the classified success is a walk-past, not an
    # error.
    from livery.extensions.workflow._submit import _follow_merge_state

    fake, root = rig
    number = _submit(fake, root, armed=True)
    repo = _repo(fake)
    pr = repo.pr.get(number)
    assert pr is not None and pr.merged
    _follow_merge_state(
        repo, "gitea", number, repo.pr.merge_now, number, title="feat: x"
    )


def test_the_arm_rides_out_the_mergeability_recompute(
    rig: tuple[FakeForge, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    # Right after a push (a force push above all) the arm answers 405
    # like an immediate merge would; the submit waits through the
    # window instead of dying on the first refusal.
    fake, root = rig
    monkeypatch.setattr("livery.workshop._verdict.time.sleep", lambda _s: None)
    fake.faults.merge_405_window = 2
    number = _submit(fake, root, armed=True)
    pr = _repo(fake).pr.get(number)
    assert pr is not None and pr.merged


def test_a_wedged_queue_times_out_and_cancel_is_the_relief(
    rig: tuple[FakeForge, Path],
    pushes: ForgePushes,
) -> None:
    fake, root = rig
    pushes.auto_settle = False
    with pytest.raises(SystemExit) as caught:
        _submit(fake, root, armed=True, timeout=0.2)
    assert caught.value.code == EXIT_TIMEOUT
    cancel_flow(_repo(fake), root)  # the relief: the queued run cancels
    runs = _repo(fake).checks.runs()
    assert all(run.status == "completed" for run in runs)


def test_slow_status_reads_keep_the_watch_in_flight(
    rig: tuple[FakeForge, Path],
) -> None:
    fake, root = rig
    fake.faults.slow_status_reads = 2
    number = _submit(fake, root, armed=False)  # polled through the window
    assert _repo(fake).pr.get(number) is not None


def test_submit_refuses_a_branch_with_nothing_beyond_the_base(
    rig: tuple[FakeForge, Path],
) -> None:
    fake, root = rig
    _git(root, "checkout", "-b", "feat/2-empty", "origin/main")
    with pytest.raises(_FAILURES, match="no commits beyond origin/main"):
        _submit(fake, root, armed=True)
    # Nothing was pushed and nothing was opened: the refusal came first.
    assert git.remote_head(root, "feat/2-empty") == ""
    assert _repo(fake).pr.find_by_head("feat/2-empty", state="all") is None


def test_submit_merge_refuses_red_and_waits_out_pending(
    rig: tuple[FakeForge, Path],
    monkeypatch: pytest.MonkeyPatch,
    pushes: ForgePushes,
) -> None:
    # The refusal first: a red head names the red at once and never
    # merges. Pending is no refusal any more: merge means merge as
    # soon as possible, so the verb follows a running CI to its
    # verdict and merges on the green.
    fake, root = rig
    monkeypatch.setattr("livery.extensions.workflow._submit._HOLD_POLL", 0.01)
    pushes.outcome = "failure"
    _submit(fake, root, armed=False, follow_to_verdict=False)
    with pytest.raises(_FAILURES) as caught:
        merge_flow(_repo(fake), root, _pr(fake))
    assert "red" in str(caught.value)
    pr = _repo(fake).pr.get(1)
    assert pr is not None and not pr.merged
    pushes.outcome = "success"
    (root / "work.txt").write_text("more\n")
    _git(root, "commit", "-am", "feat: more work")
    _submit(fake, root, armed=False, follow_to_verdict=False)
    # The slow-status window stands in for a running CI: the merge
    # waits it out instead of refusing, then lands.
    fake.faults.slow_status_reads = 2
    merge_flow(_repo(fake), root, _pr(fake))
    pr = _repo(fake).pr.get(1)
    assert pr is not None and pr.merged


def test_submit_merge_refuses_a_behind_head(rig: tuple[FakeForge, Path]) -> None:
    fake, root = rig
    _submit(fake, root, armed=False, follow_to_verdict=False)
    _git(root, "checkout", "main")
    (root / "other.txt").write_text("moved\n")
    _git(root, "add", ".")
    _git(root, "commit", "-m", "feat: main moved")
    _git(root, "push", "origin", "main")
    _git(root, "checkout", "feat/1-first")
    with pytest.raises(_FAILURES) as caught:
        merge_flow(_repo(fake), root, _pr(fake))
    assert "behind" in str(caught.value)


def test_submit_merge_rides_out_the_405_window(
    rig: tuple[FakeForge, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    fake, root = rig
    monkeypatch.setattr("time.sleep", lambda _s: None)
    _submit(fake, root, armed=False, follow_to_verdict=False)
    fake.faults.merge_405_window = 2
    merge_flow(_repo(fake), root, _pr(fake))
    pr = _repo(fake).pr.get(1)
    assert pr is not None and pr.merged


@pytest.fixture
def verbs(
    rig: tuple[FakeForge, Path], monkeypatch: pytest.MonkeyPatch
) -> tuple[FakeForge, Path]:
    """The rig, with the pull request verbs reaching its checkout and the fake."""
    fake, root = rig
    monkeypatch.setattr(
        "livery.extensions.workflow._submit.workspace_root", lambda start=None: root
    )
    monkeypatch.setattr(
        "livery.workshop._forge_lane.this_repository", lambda _root: _repo(fake)
    )
    return fake, root


_PR_VERBS = (submit_arm, submit_disarm, submit_merge)


def test_the_pull_request_completion_costs_the_suggestions_never_the_command(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # Outside a workspace, without a token, and against a forge whose
    # listing raises: each answers no numbers, and none raises.
    from livery.extensions.workflow._submit import _open_pull_numbers

    monkeypatch.setattr(
        "livery.extensions.workflow._submit.workspace_root", lambda start=None: None
    )
    assert _open_pull_numbers() == []
    monkeypatch.setattr(
        "livery.extensions.workflow._submit.workspace_root", lambda start=None: tmp_path
    )

    def _token_less(_root: Path) -> Repository:
        raise ForgeError("no token for github.com: set GITHUB_TOKEN or `gh auth login`")

    monkeypatch.setattr("livery.workshop._forge_lane.this_repository", _token_less)
    assert _open_pull_numbers() == []
    # The fake holds no such repository, so the listing itself raises.
    unreachable = FakeForge().repository(OWNER, NAME)
    with pytest.raises(ForgeError):
        unreachable.pr.list()
    monkeypatch.setattr(
        "livery.workshop._forge_lane.this_repository", lambda _root: unreachable
    )
    assert _open_pull_numbers() == []


def test_the_pull_request_verbs_complete_the_open_numbers_newest_first(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import inspect

    from livery.extensions.workflow._submit import _open_pull_numbers
    from livery.footman import suggest

    fake = FakeForge()
    repo = fake.create_repo(OWNER, NAME, private=True, description="test")
    numbers: list[int] = []
    for branch in ("feat/2-merged", "feat/3-closed", "feat/4-open", "feat/5-open"):
        fake.push(OWNER, NAME, branch)
        numbers.append(repo.pr.open(branch, "main", f"feat: {branch}", "").number)
    merged, closed, older, newer = numbers
    repo.pr.merge_now(merged, title="feat: merged")
    repo.pr.close(closed)
    monkeypatch.setattr(
        "livery.extensions.workflow._submit.workspace_root", lambda start=None: tmp_path
    )
    monkeypatch.setattr("livery.workshop._forge_lane.this_repository", lambda _r: repo)
    assert _open_pull_numbers() == [str(newer), str(older)]
    # The three verbs offer them on their pull request argument.
    for verb in _PR_VERBS:
        hint = inspect.signature(verb, eval_str=True).parameters["pr"].annotation
        completers = [m for m in hint.__metadata__ if isinstance(m, suggest)]
        assert [(c.fn, c.strict) for c in completers] == [(_open_pull_numbers, False)]


def test_the_pull_request_verbs_refuse_a_token_that_is_no_number(
    verbs: tuple[FakeForge, Path],
) -> None:
    fake, root = verbs
    _submit(fake, root, armed=False, follow_to_verdict=False)
    for verb in _PR_VERBS:
        with pytest.raises(_FAILURES) as caught:
            verb("feat/1-first")
        assert "'feat/1-first' is not a pull request number" in str(caught.value)
    assert not _pr(fake).merged and not _repo(fake).pr.is_armed(1)


def test_the_pull_request_verbs_refuse_a_number_no_pull_request_has(
    verbs: tuple[FakeForge, Path],
) -> None:
    for verb in _PR_VERBS:
        with pytest.raises(_FAILURES, match="no pull request #41 on the forge"):
            verb("#41")


def test_the_pull_request_verbs_refuse_a_branch_without_one_naming_submit(
    verbs: tuple[FakeForge, Path],
) -> None:
    # The person's next action is to open one, or to name another.
    _fake, root = verbs
    for verb in _PR_VERBS:
        with pytest.raises(_FAILURES) as caught:
            verb()
        assert "no open pull request for feat/1-first: `fm submit` opens one" in (
            str(caught.value)
        )
    _git(root, "checkout", "--detach")
    with pytest.raises(_FAILURES, match="HEAD is detached"):
        submit_arm()


def test_the_pull_request_verbs_refuse_a_pull_request_closed_unmerged(
    verbs: tuple[FakeForge, Path],
) -> None:
    fake, root = verbs
    closed = _submit(fake, root, armed=False, follow_to_verdict=False)
    _repo(fake).pr.close(closed)
    for verb in _PR_VERBS:
        with pytest.raises(_FAILURES) as caught:
            verb(str(closed))
        assert f"PR #{closed} is closed: `fm submit` on feat/1-first" in str(
            caught.value
        )
        # On the branch, the head commit finds the closed one, which is
        # no merge: the branch has no pull request until a submit.
        with pytest.raises(_FAILURES) as caught:
            verb()
        assert "no open pull request for feat/1-first: `fm submit` opens one" in (
            str(caught.value)
        )
    pr = _pr(fake, closed)
    assert pr.state == "closed" and not pr.merged


def test_disarm_refuses_a_merged_pull_request_by_number_and_on_its_branch(
    verbs: tuple[FakeForge, Path],
) -> None:
    # The merge the disarm was to prevent has happened: too late.
    fake, root = verbs
    merged = _submit(fake, root, armed=True)
    assert _pr(fake, merged).merged
    assert _repo(fake).pr.find_by_head("feat/1-first") is None
    with pytest.raises(_FAILURES, match=f"PR #{merged} has already merged: too late"):
        submit_disarm(str(merged))
    with pytest.raises(_FAILURES, match=f"PR #{merged} has already merged: too late"):
        submit_disarm()


def test_arm_and_merge_on_a_merged_pull_request_say_so_and_succeed(
    verbs: tuple[FakeForge, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    # A merged pull request is the end both aim at, so a re-run is the
    # recovery: by number, and on its own branch once the branch has no
    # open pull request, found by the branch's head commit.
    fake, root = verbs
    merged = _submit(fake, root, armed=True)
    repo = _repo(fake)
    assert _pr(fake, merged).merged
    assert repo.pr.find_by_head("feat/1-first") is None
    done = f"  PR #{merged} has already merged; nothing to do\n"
    for ref in (str(merged), f"#{merged}", ""):
        capsys.readouterr()
        submit_arm(ref)
        assert capsys.readouterr().out == done
        submit_merge(ref)
        assert capsys.readouterr().out == done
    assert repo.pr.get(merged + 1) is None  # nothing opened, nothing merged twice


def test_arming_an_armed_and_disarming_an_unarmed_pull_request_change_nothing(
    verbs: tuple[FakeForge, Path],
    pushes: ForgePushes,
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake, root = verbs
    pushes.auto_settle = False  # CI runs on, so an arm stays armed
    number = _submit(fake, root, armed=False, follow_to_verdict=False)
    repo = _repo(fake)
    capsys.readouterr()
    submit_disarm(str(number))
    assert capsys.readouterr().out == f"  PR #{number} is not armed; nothing changed\n"
    assert not repo.pr.is_armed(number)
    repo.pr.arm(number, title="feat: armed elsewhere")
    events = len(fake._repos[(OWNER, NAME)].prs[number].events)
    submit_arm(str(number))
    assert (
        capsys.readouterr().out == f"  PR #{number} is armed already; nothing changed\n"
    )
    state = fake._repos[(OWNER, NAME)]
    assert state.armed[number][0] == "feat: armed elsewhere"  # not re-armed
    assert len(state.prs[number].events) == events


def test_arm_and_disarm_a_pull_request_by_number_from_another_branch(
    verbs: tuple[FakeForge, Path],
    pushes: ForgePushes,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # During a hold on main, the pull requests to disarm belong to
    # other worktrees: the number reaches them from any checkout.
    fake, root = verbs
    pushes.auto_settle = False
    number = _submit(fake, root, armed=False, follow_to_verdict=False)
    repo = _repo(fake)
    repo.pr.update_title(number, "feat: the titled change")
    _git(root, "checkout", "main")
    capsys.readouterr()
    submit_arm(str(number))
    assert capsys.readouterr().out == f"  armed: PR #{number} merges when green\n"
    # The squash takes the pull request's own title, not HEAD's subject.
    assert fake._repos[(OWNER, NAME)].armed[number][0] == "feat: the titled change"
    submit_disarm(f"#{number}")
    assert capsys.readouterr().out == f"  disarmed PR #{number}\n"
    pr = _pr(fake, number)
    assert pr.state == "open" and not repo.pr.is_armed(number)


def test_arm_and_disarm_the_current_branchs_pull_request(
    verbs: tuple[FakeForge, Path],
    pushes: ForgePushes,
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake, root = verbs
    pushes.auto_settle = False
    number = _submit(fake, root, armed=False, follow_to_verdict=False)
    repo = _repo(fake)
    capsys.readouterr()
    submit_arm()
    assert capsys.readouterr().out == f"  armed: PR #{number} merges when green\n"
    assert repo.pr.is_armed(number)
    submit_disarm()
    assert capsys.readouterr().out == f"  disarmed PR #{number}\n"
    assert not repo.pr.is_armed(number)
    # Armed again, the schedule merges the pull request when CI settles.
    submit_arm()
    fake.settle(OWNER, NAME, _pr(fake, number).head_sha)
    assert _pr(fake, number).merged


def test_arming_a_green_pull_request_merges_it_at_once(
    verbs: tuple[FakeForge, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    fake, root = verbs
    number = _submit(fake, root, armed=False, follow_to_verdict=False)
    capsys.readouterr()
    submit_arm(str(number))
    assert capsys.readouterr().out == f"  merged: PR #{number}\n"
    assert _pr(fake, number).merged


def test_a_hash_and_a_bare_number_name_the_same_pull_request(
    verbs: tuple[FakeForge, Path],
) -> None:
    from livery.extensions.workflow._submit import pull_request_named

    fake, root = verbs
    number = _submit(fake, root, armed=False, follow_to_verdict=False)
    repo = _repo(fake)
    bare = pull_request_named(repo, root, str(number))
    hashed = pull_request_named(repo, root, f"#{number}")
    branch = pull_request_named(repo, root, "")
    assert bare == hashed == branch
    assert bare.number == number


def test_merge_by_number_judges_that_pull_requests_head_not_this_checkouts(
    verbs: tuple[FakeForge, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    # The refusal first: standing on an up-to-date main, a pull request
    # behind main refuses, naming the branch the integrate belongs on.
    fake, root = verbs
    seed = _git(root, "rev-parse", "origin/main").strip()
    number = _submit(fake, root, armed=False, follow_to_verdict=False)
    _git(root, "checkout", "main")
    (root / "other.txt").write_text("moved\n")
    _git(root, "add", ".")
    _git(root, "commit", "-m", "feat: main moved")
    _git(root, "push", "origin", "main")
    with pytest.raises(_FAILURES) as caught:
        submit_merge(str(number))
    assert f"PR #{number} is behind main: on feat/1-first, `fm rebase --merge`" in str(
        caught.value
    )
    assert not _pr(fake, number).merged
    # Integrated and pushed, the pull request merges by number from a
    # checkout whose own HEAD is behind main.
    _git(root, "checkout", "feat/1-first")
    git.integrate(root, "main")
    _submit(fake, root, armed=False, follow_to_verdict=False)
    _git(root, "checkout", "-b", "feat/2-old", seed)
    assert git.behind_base(root, "main") > 0
    capsys.readouterr()
    submit_merge(f"#{number}")
    assert capsys.readouterr().out.endswith(f"  merged PR #{number}\n")
    assert _pr(fake, number).merged


def test_disarm_before_push_and_the_merged_refusal(rig: tuple[FakeForge, Path]) -> None:
    fake, root = rig
    _submit(fake, root, armed=False, follow_to_verdict=False)
    repo = _repo(fake)
    repo.pr.arm(1, title="feat: the first change")  # green: merges now
    merged_pr = repo.pr.get(1)
    assert merged_pr is not None and merged_pr.merged
    (root / "work.txt").write_text("late fixup\n")
    _git(root, "commit", "-am", "feat: late fixup")
    with pytest.raises(_FAILURES) as caught:
        _submit(fake, root, armed=False, follow_to_verdict=False)
    assert "already merged" in str(caught.value)


def test_a_rerun_on_the_merged_head_reports_the_merge(
    rig: tuple[FakeForge, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    # Re-running the submit is its recovery procedure: with HEAD the
    # very head the pull request merged, nothing is pushed or opened,
    # and the verdict reported is the merge. The refusal above is for
    # a head strictly ahead of the merged one.
    fake, root = rig
    number = _submit(fake, root, armed=False, follow_to_verdict=False)
    repo = _repo(fake)
    repo.pr.arm(number, title="feat: the first change")  # green: merges now
    merged_pr = repo.pr.get(number)
    assert merged_pr is not None and merged_pr.merged
    capsys.readouterr()
    again = _submit(fake, root, armed=True)
    out = capsys.readouterr().out
    assert again == number
    assert f"PR #{number} already merged this head; nothing to push" in out
    assert "opened PR" not in out and "reusing PR" not in out
    assert repo.pr.get(number + 1) is None  # no second pull request


def test_a_fresh_cycle_of_a_reused_branch_name_proceeds(
    rig: tuple[FakeForge, Path],
) -> None:
    # The release train reuses its reserved branch name every cycle,
    # so a merged past release must not block the next one: a branch
    # cut fresh off the merged base carries none of the merged head.
    fake, root = rig
    _submit(fake, root, armed=False, follow_to_verdict=False)
    repo = _repo(fake)
    repo.pr.arm(1, title="feat: the first change")  # green: merges now
    merged_pr = repo.pr.get(1)
    assert merged_pr is not None and merged_pr.merged
    _git(root, "push", "origin", "--delete", "feat/1-first")
    _git(root, "fetch", "origin")
    _git(root, "checkout", "-B", "feat/1-first", "origin/main")
    (root / "next.txt").write_text("the next cycle\n")
    _git(root, "add", ".")
    _git(root, "commit", "-m", "feat: the next cycle")
    _submit(fake, root, armed=False, follow_to_verdict=False)
    fresh = repo.pr.find_by_head("feat/1-first")
    assert fresh is not None and fresh.number != 1 and not fresh.merged


def test_fresh_cycle_after_two_parent_merge_commit_proceeds(
    rig: tuple[FakeForge, Path],
) -> None:
    # GitLab's default merge_method="merge" keeps a 1-commit MR's head_sha as
    # the second parent of main's 2-parent merge commit, so a fresh cycle cut
    # off origin/main still has is_ancestor(pr.head_sha, HEAD) == True.
    from livery.extensions.workflow._submit import abort_if_merged

    fake, root = rig
    repo = _repo(fake)
    _git(root, "checkout", "-B", "workflow/update/dependencies", "origin/main")
    (root / "deps.txt").write_text("cycle 1\n")
    _git(root, "add", ".")
    _git(root, "commit", "-m", "chore: update dependencies")
    head1 = git.head_sha(root)
    number = _submit(fake, root, armed=False, follow_to_verdict=False)
    assert number == 1
    repo.pr.arm(1, title="chore: update dependencies")
    merged_pr = repo.pr.get(1)
    assert merged_pr is not None and merged_pr.merged

    # Simulate GitLab's 2-parent merge commit on origin/main whose 2nd parent is head1.
    _git(root, "checkout", "main")
    _git(root, "merge", "--no-ff", "-m", "Merge MR !1", "workflow/update/dependencies")
    merge_sha = git.head_sha(root)
    _git(root, "push", "origin", "main")
    _git(root, "push", "origin", "--delete", "workflow/update/dependencies")
    _git(root, "fetch", "origin")

    state = fake._repos[(OWNER, NAME)]
    state.prs[1].merged_sha = merge_sha

    # 1. Idempotent re-run at HEAD == pr.head_sha still reports the merge.
    _git(root, "checkout", "-B", "workflow/update/dependencies", head1)
    assert abort_if_merged(repo, root, "workflow/update/dependencies") == 1

    # 2. Racing commit directly on head1 without integrating origin/main refuses.
    (root / "race.txt").write_text("late\n")
    _git(root, "add", ".")
    _git(root, "commit", "-m", "chore: late race")
    with pytest.raises(_FAILURES, match="has already merged"):
        abort_if_merged(repo, root, "workflow/update/dependencies")

    # 3. Fresh cycle cut off 2-parent origin/main proceeds via merged_sha.
    _git(root, "checkout", "-B", "workflow/update/dependencies", "origin/main")
    (root / "deps.txt").write_text("cycle 2\n")
    _git(root, "add", ".")
    _git(root, "commit", "-m", "chore: update dependencies")
    assert abort_if_merged(repo, root, "workflow/update/dependencies") is None
    _submit(fake, root, armed=False, follow_to_verdict=False)
    fresh = repo.pr.find_by_head("workflow/update/dependencies")
    assert fresh is not None and fresh.number != 1 and not fresh.merged

    # 4. Unreachable merged_sha safely falls through to origin/main ancestor check.
    state.prs[1].merged_sha = "f" * 40
    assert abort_if_merged(repo, root, "workflow/update/dependencies") is None

    # 5. Fast-forward origin/main == head1 allows workflow/* but refuses feat/*.
    _git(root, "update-ref", "refs/remotes/origin/main", head1)
    state.prs[1].merged_sha = ""
    assert abort_if_merged(repo, root, "workflow/update/dependencies") is None
    _git(root, "checkout", "-B", "feat/1-first", "origin/main")
    (root / "feat.txt").write_text("first\n")
    _git(root, "add", ".")
    _git(root, "commit", "-m", "feat: first")
    feat_head = git.head_sha(root)
    feat_num = _submit(fake, root, armed=False, follow_to_verdict=False)
    repo.pr.arm(feat_num, title="feat: first")
    _git(root, "update-ref", "refs/remotes/origin/main", feat_head)
    (root / "feat.txt").write_text("late\n")
    _git(root, "add", ".")
    _git(root, "commit", "-m", "feat: late")
    with pytest.raises(_FAILURES, match="has already merged"):
        abort_if_merged(repo, root, "feat/1-first")


def test_abandon_in_a_linked_worktree_removes_the_worktree(
    rig: tuple[FakeForge, Path],
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Issue #161: a linked worktree cannot switch to main (the main
    # checkout holds it), so abandoning from one removes the worktree
    # itself instead of parking it on main or dying on the switch.
    fake, root = rig
    _submit(fake, root, armed=False, follow_to_verdict=False)
    wt = tmp_path / "wt-abandon"
    _git(root, "worktree", "add", str(wt), "-b", "feat/9-linked", "main")
    (wt / "linked.txt").write_text("w\n")
    _git(wt, "add", ".")
    _git(wt, "commit", "-m", "feat: linked work")
    monkeypatch.chdir(wt)
    repo = _repo(fake)
    abandon_flow(repo, wt, "feat/9-linked", "main")
    out = capsys.readouterr().out
    assert "removed the worktree" in out and "cd " in out
    assert not wt.exists()
    listing = _git(root, "branch", "--list", "feat/9-linked")
    assert listing.strip() == ""
    # The main clone kept its own checkout untouched.
    assert _git(root, "rev-parse", "--abbrev-ref", "HEAD").strip() == "feat/1-first"


def test_submit_body_context_enriches_pr_body_without_touching_issues_by_default(
    rig: tuple[FakeForge, Path],
) -> None:
    fake, root = rig
    repo = _repo(fake)
    # Without a body hook, base submit opens the PR with its own body alone.
    seen: list[tuple[str, str]] = []

    def _hook(_r: Repository, branch: str, body: str) -> str:
        seen.append((branch, body))
        return f"{body}\n\nTrailer: ok" if body else "Trailer: ok"

    with submit_body_context(_hook):
        number = _submit(fake, root, armed=False)
    pr = repo.pr.get(number)
    assert pr is not None and pr.body == "Trailer: ok"
    assert seen == [("feat/1-first", "")]


def test_prepare_validates_branch_and_title(rig: tuple[FakeForge, Path]) -> None:
    _, root = rig
    plan = prepare(root)
    assert plan == Plan(
        branch="feat/1-first",
        base="main",
        title="feat: the first change",
        body="",
        title_given=False,
        subjects=("feat: the first change",),
    )
    with pytest.raises(_FAILURES):
        prepare(root, title="no convention here")
    _git(root, "checkout", "-b", "wrong-shape")
    with pytest.raises(_FAILURES):
        prepare(root)


def test_ci_status_reads_the_heads_runs_and_exits_by_state(
    rig: tuple[FakeForge, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    from livery.workshop._ci_tasks import runs_status_flow
    from livery.workshop._verdict import EXIT_CI_FAILED, EXIT_PENDING, EXIT_TIMEOUT

    fake, root = rig
    repo = _repo(fake)
    sha = git.head_sha(root)
    # No run yet is pending, and a wait that runs out says so and exits 14.
    assert runs_status_flow(repo, root) == EXIT_PENDING
    assert "no runs yet for" in capsys.readouterr().out
    assert (
        runs_status_flow(repo, root, wait=True, interval=0, timeout=0) == EXIT_TIMEOUT
    )
    assert "still pending after 0s" in capsys.readouterr().out
    # A queued run is pending; settled red is 13; settled green is 0.
    fake.push(OWNER, NAME, git.current_branch(root), outcome="failure", sha=sha)
    assert runs_status_flow(repo, root) == EXIT_PENDING
    fake.settle(OWNER, NAME, sha)
    assert runs_status_flow(repo, root) == EXIT_CI_FAILED
    out = capsys.readouterr().out
    assert "ci.yml" in out and "failure" in out and "red: 1 run(s)" in out
    # A new head whose run settles green is 0; a skipped run is not red.
    _git(root, "commit", "--allow-empty", "-m", "feat: a green head")
    head = git.head_sha(root)
    fake.push(OWNER, NAME, git.current_branch(root), outcome="success", sha=head)
    fake.push(OWNER, NAME, git.current_branch(root), outcome="skipped", sha=head)
    fake.settle(OWNER, NAME, head)
    assert runs_status_flow(repo, root) == 0
    assert "green: 2 run(s)" in capsys.readouterr().out


def test_ci_dispatch_refuses_points_without_a_dispatch_entry(
    rig: tuple[FakeForge, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    from livery.workshop._ci_tasks import dispatch_flow

    fake, _root = rig
    repo = _repo(fake)
    # The merge trigger runs on a push alone; pull-request, audit, and
    # maintenance carry dispatch entries.
    with pytest.raises(_FAILURES) as caught:
        dispatch_flow(repo, trigger="merge", ref="main")
    assert "the merge trigger has no dispatch entry" in str(caught.value)
    assert "on a push to main" in str(caught.value)
    assert "starts pull-request, audit, maintenance" in str(caught.value)
    with pytest.raises(_FAILURES) as caught:
        dispatch_flow(repo, trigger="release", ref="main")
    assert "workflow.release.dispatch" in str(caught.value)
    with pytest.raises(_FAILURES) as caught:
        dispatch_flow(repo, trigger="weekly", ref="main")
    assert "not a trigger" in str(caught.value)
    assert not repo.checks.runs()


def test_ci_dispatch_reports_a_forge_refusal_and_a_run_that_never_registers(
    rig: tuple[FakeForge, Path],
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from livery.workshop._ci_tasks import dispatch_flow

    fake, _root = rig
    repo = _repo(fake)
    # A ref the forge does not have: its refusal is the message.
    with pytest.raises(_FAILURES) as caught:
        dispatch_flow(repo, trigger="audit", ref="nowhere")
    assert "refused the audit dispatch" in str(caught.value)
    assert "nowhere" in str(caught.value)
    # An accepted dispatch that never shows a run is reported, exit 14.
    monkeypatch.setattr(repo.checks, "dispatch", lambda *a, **k: None)
    code = dispatch_flow(
        repo, trigger="audit", ref="main", interval=0, register_timeout=0
    )
    assert code == EXIT_TIMEOUT
    out = capsys.readouterr().out
    assert "no audit run of main appeared within 0s" in out
    assert "ci.status --trigger=audit" in out
    assert "not its own" not in out


def _concurrent(
    monkeypatch: pytest.MonkeyPatch,
    repo: Repository,
    *,
    own: bool = True,
    then: tuple[str, ...] = (),
) -> None:
    """Make the dispatch start its own run, then one more per ref in *then*.

    Without *own* the dispatch's own run never registers. The runs of
    *then* are created after this dispatch's, so they are the newest:
    another dispatch landing at the same time, as when two worktrees
    dispatch together.
    """
    original = repo.checks.dispatch

    def dispatch(
        workflow: str, *, ref: str, inputs: dict[str, str] | None = None
    ) -> int | None:
        started = original(workflow, ref=ref, inputs=inputs) if own else None
        for other in then:
            original(workflow, ref=other, inputs=inputs)
        return started

    monkeypatch.setattr(repo.checks, "dispatch", dispatch)


def test_ci_dispatch_never_follows_a_newer_run_of_another_ref(
    rig: tuple[FakeForge, Path],
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from livery.workshop._ci_tasks import dispatch_flow, trigger_runs

    fake, _root = rig
    # The forge's answer names no run, as a GitHub or Gitea server
    # without the run's details answers: the listing decides.
    fake.dispatch_names_run = False
    repo = _repo(fake)
    main = fake.push(OWNER, NAME, "main")
    fake.push(OWNER, NAME, "feat/other")
    # This dispatch's run never registers, and another ref's run,
    # created after it, does: exit 14, the other run named as not
    # this dispatch's, never followed.
    _concurrent(monkeypatch, repo, own=False, then=("feat/other",))
    code = dispatch_flow(
        repo, trigger="audit", ref="main", head=main, interval=0, register_timeout=0
    )
    assert code == EXIT_TIMEOUT
    out = capsys.readouterr().out
    (other,) = trigger_runs(repo, "audit")
    assert f"no audit run of main at {main[:10]} appeared within 0s" in out
    assert f"not its own: run {other.id} on feat/other" in out
    assert f"audit: run {other.id}" not in out
    # Both register, the other ref's last: this dispatch follows its own.
    repo = _repo(fake)
    _concurrent(monkeypatch, repo, then=("feat/other",))
    code = dispatch_flow(repo, trigger="audit", ref="main", head=main, follow=False)
    assert code == EXIT_PENDING
    newest, own, _ = trigger_runs(repo, "audit")
    assert newest.ref == "feat/other" and own.ref == "main"
    assert f"audit: run {own.id} " in capsys.readouterr().out


def test_ci_dispatch_refuses_two_runs_of_its_ref_naming_both(
    rig: tuple[FakeForge, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    from livery.workshop._ci_tasks import dispatch_flow, trigger_runs

    fake, _root = rig
    fake.dispatch_names_run = False
    repo = _repo(fake)
    main = fake.push(OWNER, NAME, "main")
    # Another dispatch on main at the same commit, and an answer that
    # names no run: the listing cannot tell the two apart, so the
    # dispatch refuses and names both.
    _concurrent(monkeypatch, repo, then=("main",))
    with pytest.raises(_FAILURES) as caught:
        dispatch_flow(repo, trigger="audit", ref="main", head=main, follow=False)
    message = str(caught.value)
    second, first = trigger_runs(repo, "audit")
    assert f"2 audit runs started on main at {main[:10]}" in message
    assert f"run {first.id} on main at {main[:10]}" in message
    assert f"run {second.id} on main at {main[:10]}" in message
    assert "cannot tell which one is its own" in message


def test_ci_dispatch_leaves_a_run_of_its_ref_at_another_commit(
    rig: tuple[FakeForge, Path],
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from livery.workshop._ci_tasks import dispatch_flow, trigger_runs

    fake, _root = rig
    fake.dispatch_names_run = False
    repo: Repository = _repo(fake)
    main = fake.push(OWNER, NAME, "main")
    original = repo.checks.dispatch

    def dispatch(
        workflow: str, *, ref: str, inputs: dict[str, str] | None = None
    ) -> int | None:
        # This dispatch starts its run at main's head; a push lands, and
        # another dispatch on main starts one at the new head.
        started = original(workflow, ref=ref, inputs=inputs)
        fake.push(OWNER, NAME, "main")
        original(workflow, ref=ref, inputs=inputs)
        return started

    monkeypatch.setattr(repo.checks, "dispatch", dispatch)
    code = dispatch_flow(repo, trigger="audit", ref="main", head=main, follow=False)
    assert code == EXIT_PENDING
    newest, own = trigger_runs(repo, "audit")
    assert own.head_sha == main and newest.head_sha != main
    out = capsys.readouterr().out
    assert f"dispatched the audit trigger on main at {main[:10]} (audit.yml)" in out
    assert f"audit: run {own.id} " in out


@pytest.mark.parametrize(
    "names_run", [False, True], ids=["answer-names-no-run", "answer-names-the-run"]
)
def test_ci_dispatch_follows_its_own_run_to_its_verdict(
    rig: tuple[FakeForge, Path],
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    names_run: bool,
) -> None:
    from livery.workshop._ci_tasks import dispatch_flow, follow_run, trigger_runs

    fake, _root = rig
    # Every backend's answer names the run it started; a GitHub or
    # Gitea server without the run's details answers with no run, and
    # the listing finds it.
    fake.dispatch_names_run = names_run
    repo = _repo(fake)
    main = fake.push(OWNER, NAME, "main")
    if names_run:
        # The named run settles what the listing could not: another
        # dispatch on main at the same commit is not followed.
        _concurrent(monkeypatch, repo, then=("main",))
    code = dispatch_flow(repo, trigger="audit", ref="main", head=main, follow=False)
    assert code == EXIT_PENDING
    own = trigger_runs(repo, "audit")[-1]
    assert (own.ref, own.head_sha, own.event) == ("main", main, "workflow_dispatch")
    assert f"audit: run {own.id} " in capsys.readouterr().out
    fake.settle(OWNER, NAME, main)
    assert follow_run(repo, "audit", own, interval=0, timeout=1) == 0
    assert f"green: audit run {own.id} success" in capsys.readouterr().out


def test_remote_head_reads_a_branch_on_origin_and_refuses_an_unreachable_one(
    rig: tuple[FakeForge, Path],
) -> None:
    from livery.workshop._ci_tasks import remote_head

    _fake, root = rig
    main = _git(root, "rev-parse", "origin/main").strip()
    _git(root, "push", "origin", "main:refs/tags/v1")
    # A branch reads as origin has it, by name or by full ref; a tag
    # or a branch origin lacks reads as no commit.
    assert remote_head(root, "main") == main
    assert remote_head(root, "refs/heads/main") == main
    assert remote_head(root, "refs/tags/v1") == ""
    assert remote_head(root, "v1") == ""
    assert remote_head(root, "nowhere") == ""
    _git(root, "remote", "set-url", "origin", str(root / "gone.git"))
    with pytest.raises(_FAILURES) as caught:
        remote_head(root, "main")
    assert "cannot read main on origin" in str(caught.value)
    assert "gone.git" in str(caught.value)


def test_ci_dispatch_starts_the_nightly_and_follows_it_to_its_verdict(
    rig: tuple[FakeForge, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    from livery.workshop._ci_tasks import dispatch_flow, follow_run, trigger_runs

    fake, _root = rig
    repo = _repo(fake)
    main = fake.push(OWNER, NAME, "main", outcome="success")
    # Started, registered, and left running: exit 18 without the follow.
    code = dispatch_flow(repo, trigger="audit", ref="main", follow=False)
    assert code == EXIT_PENDING
    out = capsys.readouterr().out
    assert "dispatched the audit trigger on main (audit.yml)" in out
    run = trigger_runs(repo, "audit")[0]
    assert run.event == "workflow_dispatch" and run.head_sha == main
    assert f"audit: run {run.id}" in out
    # Followed to red: the red job is named and the exit is 13.
    fake.set_outcome(OWNER, NAME, main, "failure")
    fake.settle(OWNER, NAME, main)
    assert follow_run(repo, "audit", run, interval=0, timeout=1) == EXIT_CI_FAILED
    out = capsys.readouterr().out
    assert f"red: audit run {run.id} failure" in out and "gate: failure" in out
    # A second dispatch, followed inline to green, is 0.
    fake.faults.drop_connections = 0
    second = dispatch_flow(repo, trigger="audit", ref="main", follow=False)
    assert second == EXIT_PENDING
    newest = trigger_runs(repo, "audit")[0]
    assert newest.id != run.id
    fake.settle(OWNER, NAME, main)
    assert follow_run(repo, "audit", newest, interval=0, timeout=1) == 0
    assert f"green: audit run {newest.id} success" in capsys.readouterr().out


def test_ci_dispatch_follow_waits_out_a_running_run_then_times_out(
    rig: tuple[FakeForge, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    from livery.workshop._ci_tasks import dispatch_flow, follow_run, trigger_runs
    from livery.workshop._verdict import EXIT_UNREACHABLE

    fake, _root = rig
    repo = _repo(fake)
    fake.push(OWNER, NAME, "main", outcome="success")
    assert dispatch_flow(repo, trigger="audit", ref="main", follow=False) == 18
    run = trigger_runs(repo, "audit")[0]
    assert follow_run(repo, "audit", run, interval=0, timeout=0) == EXIT_TIMEOUT
    out = capsys.readouterr().out
    assert f"waiting: audit run {run.id} is queued" in out
    assert "still queued after 0s" in out
    fake.faults.drop_connections = 50
    assert follow_run(repo, "audit", run, interval=0, timeout=1) == EXIT_UNREACHABLE
    assert "giving up" in capsys.readouterr().out


def test_ci_status_and_logs_read_the_newest_run_of_a_point(
    rig: tuple[FakeForge, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    from livery.workshop._ci_tasks import dispatch_flow, logs_flow, runs_status_flow

    fake, root = rig
    repo = _repo(fake)
    assert runs_status_flow(repo, root, trigger="audit") == EXIT_PENDING
    assert "no audit runs yet" in capsys.readouterr().out
    logs_flow(repo, root, trigger="audit", failed_only=False)
    assert "no audit runs" in capsys.readouterr().out
    main = fake.push(OWNER, NAME, "main", outcome="success")
    # A pull-request run on a PR is not an audit run.
    fake.push(
        OWNER, NAME, git.current_branch(root), outcome="failure", sha=git.head_sha(root)
    )
    fake.settle(OWNER, NAME, git.head_sha(root))
    dispatch_flow(repo, trigger="audit", ref="main", follow=False)
    capsys.readouterr()
    assert runs_status_flow(repo, root, trigger="audit") == EXIT_PENDING
    fake.settle(OWNER, NAME, main)
    assert runs_status_flow(repo, root, trigger="audit") == 0
    out = capsys.readouterr().out
    assert "audit.yml" in out and "workflow_dispatch" in out and main[:10] in out
    assert "green: 1 run(s) for the audit trigger" in out
    logs_flow(repo, root, trigger="audit", failed_only=False)
    out = capsys.readouterr().out
    assert "audit.yml / gate: success" in out


def test_ci_runs_lists_recent_and_active_runs_across_branches(
    rig: tuple[FakeForge, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    from livery.workshop._ci_tasks import list_runs_flow
    from livery.workshop._verdict import EXIT_UNREACHABLE

    fake, root = rig
    repo = _repo(fake)
    # Refusals and fallbacks first: invalid limit, empty listing, unreadable forge.
    with pytest.raises(Failed, match="limit must be at least 1"):
        list_runs_flow(repo, limit=0)
    assert list_runs_flow(repo) == 0
    assert "no runs" in capsys.readouterr().out
    assert list_runs_flow(repo, active=True, ref="main") == 0
    assert "no active runs (ref=main)" in capsys.readouterr().out

    fake.faults.drop_connections = 1
    assert list_runs_flow(repo) == EXIT_UNREACHABLE
    assert "the forge answered" in capsys.readouterr().out

    # Runs on two branches: main settled, feature branch still running.
    main_sha = fake.push(OWNER, NAME, "main", outcome="success")
    fake.settle(OWNER, NAME, main_sha)
    branch = git.current_branch(root)
    branch_sha = fake.push(
        OWNER, NAME, branch, outcome="success", sha=git.head_sha(root)
    )

    assert list_runs_flow(repo, limit=10) == 0
    out = capsys.readouterr().out
    assert main_sha[:10] in out and branch_sha[:10] in out
    assert "main" in out and branch in out

    # --active keeps only the in-flight run; --ref narrows to one branch.
    assert list_runs_flow(repo, active=True) == 0
    active_out = capsys.readouterr().out
    assert branch_sha[:10] in active_out and main_sha[:10] not in active_out

    assert list_runs_flow(repo, ref="main") == 0
    ref_out = capsys.readouterr().out
    assert main_sha[:10] in ref_out and branch_sha[:10] not in ref_out

    # --limit bounds the output.
    assert list_runs_flow(repo, limit=1) == 0
    assert len(capsys.readouterr().out.strip().splitlines()) == 1


# --- Phase 1: submit.merge --bypass-queue guard & --urgent flag ------------


def _write_queue_contract(root: Path, *, with_queue: bool) -> None:
    ext = '["workflow", "queue"]' if with_queue else '["workflow"]'
    (root / "workshop.toml").write_text(
        "[workspace]\n"
        'name = "acme"\n'
        'namespace = "acme"\n'
        'authors = [{ name = "Acme", email = "dev@acme.test" }]\n'
        'copyright-year = "2026"\n'
        f"extensions = {ext}\n"
        '[forge]\nkind = "github"\nowner = "willemkokke"\n',
        encoding="utf-8",
    )


def test_submit_merge_without_bypass_refuses_when_queue_is_listed(
    verbs: tuple[FakeForge, Path],
    capsys: pytest.CaptureFixture[str],
) -> None:
    # Refusal FIRST: with `queue` listed, plain `fm submit.merge` refuses,
    # prints the queue command, explains when `--bypass-queue` applies, and
    # leaves the PR unmerged.
    fake, root = verbs
    _write_queue_contract(root, with_queue=True)
    number = _submit(fake, root, armed=False, follow_to_verdict=False)
    with pytest.raises(_FAILURES) as caught:
        submit_merge(str(number))
    msg = str(caught.value)
    assert "queue.add" in msg
    assert "submit --armed" in msg
    assert "--bypass-queue" in msg
    assert not _pr(fake, number).merged

    # Recovery path: `--bypass-queue` warns that the tree was not proved
    # through the queue and merges the green PR.
    capsys.readouterr()
    submit_merge(str(number), bypass_queue=True)
    out = capsys.readouterr().out
    assert "warning:" in out.lower()
    assert "--bypass-queue" in out
    assert "not proved through the queue" in out
    assert f"merged PR #{number}" in out
    assert _pr(fake, number).merged


def test_submit_urgent_refusals_and_queue_forwarding(
    verbs: tuple[FakeForge, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from workshop_installed import skip_unless_installed

    skip_unless_installed("queue")

    fake, root = verbs
    repo = _repo(fake)
    repo.configure(
        RepoConfig(
            labels=(
                Label(name="ci:queued", color="0e8a16"),
                Label(name="ci:urgent", color="d93f0b"),
            )
        )
    )
    monkeypatch.setattr("livery.workshop._sync.stale_locks", lambda _r: [])

    # Refusal 1: --urgent without --armed refuses cleanly before pushing.
    _write_queue_contract(root, with_queue=True)
    with pytest.raises(_FAILURES, match="--armed"):
        _submit(fake, root, armed=False, urgent=True, follow_to_verdict=False)

    # Refusal 2: --urgent without a queue extension refuses cleanly.
    _write_queue_contract(root, with_queue=False)
    with pytest.raises(_FAILURES, match="queue"):
        _submit(fake, root, armed=True, urgent=True, follow_to_verdict=False)

    # Refusal 3: submit.arm --urgent without a queue extension refuses cleanly.
    number = _submit(fake, root, armed=False, follow_to_verdict=False)
    with pytest.raises(_FAILURES, match="queue"):
        submit_arm(str(number), urgent=True)

    # Happy path: with queue listed, submit.arm --urgent applies ci:urgent.
    _write_queue_contract(root, with_queue=True)
    submit_arm(str(number), urgent=True)
    pr = _pr(fake, number)
    assert "ci:urgent" in pr.labels
    assert not repo.pr.is_armed(number)

    # Happy path: submit --armed --urgent applies ci:urgent directly.
    repo.pr.remove_label(number, "ci:urgent")
    _submit(fake, root, armed=True, urgent=True, follow_to_verdict=False)
    pr_after = _pr(fake, number)
    assert "ci:urgent" in pr_after.labels


def test_release_train_arms_urgent_when_queue_is_listed(
    rig: tuple[FakeForge, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from workshop_installed import skip_unless_installed

    skip_unless_installed("queue")
    from livery.extensions.workflow._release_driver import ReleaseDriver
    from livery.extensions.workflow._workflow_engine import Submission, run_workflow
    from livery.extensions.workflow._workflow_state import WorkflowKind

    fake, root = rig
    repo = _repo(fake)
    repo.configure(
        RepoConfig(
            labels=(
                Label(name="ci:queued", color="0e8a16"),
                Label(name="ci:urgent", color="d93f0b"),
            )
        )
    )
    _write_queue_contract(root, with_queue=True)
    _git(root, "checkout", "main")
    _git(root, "add", "workshop.toml")
    _git(root, "commit", "-m", "chore: list queue")
    _git(root, "push", "origin", "main")
    monkeypatch.setattr("livery.workshop._sync.stale_locks", lambda _r: [])

    assert ReleaseDriver.urgent is True

    class _FakeReleaseDriver:
        kind = WorkflowKind.RELEASE
        name = "release/demo"
        armed = True
        urgent = True
        members: tuple[str, ...] = ("demo",)
        watch = 0.0

        @property
        def branch(self) -> str:
            return "workflow/release/demo"

        @property
        def base(self) -> str:
            return "main"

        def prepare(self) -> Submission:
            git.create_branch(root, self.branch)
            (root / "rel.txt").write_text("1.0.0\n")
            git.commit_all(root, "chore(release): released demo v1.0.0")
            return Submission(
                title="chore(release): released demo v1.0.0",
                body="## Release summary\n- **demo** v1.0.0",
            )

        def discard(self) -> None:
            pass

        def on_merged(self) -> None:
            pass

    run_workflow(_FakeReleaseDriver(), repo, root, current_user="fake-user")
    pr = repo.pr.find_by_head("workflow/release/demo")
    assert pr is not None
    assert "ci:urgent" in pr.labels
    assert not repo.pr.is_armed(pr.number)


def test_submit_updates_existing_pr_metadata_and_defaults_queue_timeout_to_3600(
    rig: tuple[FakeForge, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Reusing a PR updates metadata with --title/--body/--sync-pr and 3600s timeout."""
    from types import SimpleNamespace

    from livery.extensions.workflow import default_submit_timeout, submit_flow

    fake, root = rig
    repo = _repo(fake)

    # Without queue extension, default timeout is 1800s.
    assert default_submit_timeout(root) == 1800

    # With queue extension listed in workshop.toml, default timeout is 3600s.
    queued_ws = tmp_path / "queued-ws"
    queued_ws.mkdir()
    (queued_ws / "workshop.toml").write_text(
        '[workspace]\nname = "demo"\nextensions = ["queue"]\n\n'
        '[forge]\nkind = "github"\nowner = "willemkokke"\n',
        encoding="utf-8",
    )
    assert default_submit_timeout(queued_ws) == 3600

    # Verify submit_flow forwards the 3600s default when timeout=None.
    observed_timeouts: list[float] = []

    def _capture_follow(
        _repo: object,
        _branch: str,
        _root: Path,
        *,
        interval: float = 15,
        timeout: float = 1800,
        **_k: object,
    ) -> object:
        observed_timeouts.append(timeout)
        return SimpleNamespace(state="merged", exit_code=0, detail="merged")

    monkeypatch.setattr(
        "livery.extensions.workflow._submit.follow_pull_request", _capture_follow
    )
    monkeypatch.setattr(
        "livery.extensions.workflow._submit._tidy_after_merge", lambda *_a: None
    )

    number = _submit(fake, root, armed=False, follow_to_verdict=False)
    pr_initial = _pr(fake, number)

    # Explicit --title and --body update the existing open PR.
    capsys.readouterr()
    _submit(
        fake,
        root,
        title="fix(workshop): explicit updated title",
        body="explicit updated body",
        armed=False,
        follow_to_verdict=False,
    )
    pr_explicit = _pr(fake, number)
    assert pr_explicit.title == "fix(workshop): explicit updated title"
    assert pr_explicit.body == "explicit updated body"
    assert pr_explicit.title != pr_initial.title

    # Amending HEAD and submitting with sync_pr=True syncs PR title & body from HEAD.
    _git(
        root,
        "commit",
        "--amend",
        "-m",
        "feat(workshop): amended head title",
        "-m",
        "amended head body",
    )
    _submit(
        fake,
        root,
        force=True,
        sync_pr=True,
        armed=False,
        follow_to_verdict=False,
    )
    pr_synced = _pr(fake, number)
    assert pr_synced.title == "feat(workshop): amended head title"
    assert pr_synced.body == "amended head body"

    # When queue is active, submit_flow(..., timeout=None) passes 3600.0 to follow.
    monkeypatch.setattr(
        "livery.extensions.workflow._submit._queue_active", lambda _r: True
    )
    submit_flow(
        repo,
        root,
        armed=False,
        local_check=False,
        follow_to_verdict=True,
        interval=0,
        timeout=None,
    )
    assert observed_timeouts == [3600.0]


def test_submit_applies_and_reverts_security_warning_banner_and_label(
    rig: tuple[FakeForge, Path],
) -> None:
    """Submit adds CAUTION + security:sensitive without [owners] and reverts cleanly."""
    from livery.workshop._governance import (
        SECURITY_SENSITIVE_LABEL,
        SECURITY_WARNING_END,
        SECURITY_WARNING_MARKER,
    )

    fake, root = rig
    repo = _repo(fake)
    # Provision security:sensitive label on repo; note workshop.toml has NO [owners].
    repo.configure(
        RepoConfig(
            labels=(
                Label(
                    name=SECURITY_SENSITIVE_LABEL,
                    color="b60205",
                    description="security sensitive",
                ),
            )
        )
    )

    # Touch a privileged CI workflow referencing a protected environment.
    wf_dir = root / ".github" / "workflows"
    wf_dir.mkdir(parents=True, exist_ok=True)
    wf_file = wf_dir / "release.yml"
    wf_file.write_text(
        "name: release\njobs:\n  publish:\n    environment: publish\n",
        encoding="utf-8",
    )
    _git(root, "add", ".github/workflows/release.yml")
    _git(root, "commit", "-qm", "chore: touch release workflow")

    number = _submit(
        fake,
        root,
        title="chore(ci): update release workflow",
        body="Updates the release pipeline.",
        armed=False,
        follow_to_verdict=False,
    )
    opened = _pr(fake, number)
    assert SECURITY_SENSITIVE_LABEL in opened.labels
    assert SECURITY_WARNING_MARKER in opened.body
    assert "> [!CAUTION]" in opened.body
    assert ".github/workflows/release.yml" in opened.body
    assert "`publish`" in opened.body
    assert SECURITY_WARNING_END in opened.body
    assert opened.body.endswith("Updates the release pipeline.")

    # Re-submitting without --sync-pr is idempotent (no duplicate banner).
    _submit(fake, root, armed=False, follow_to_verdict=False)
    resubmitted = _pr(fake, number)
    assert resubmitted.body == opened.body
    assert resubmitted.body.count(SECURITY_WARNING_MARKER) == 1

    # Reverting the privileged file on a subsequent push strips banner + label
    # even without --sync-pr!
    wf_file.unlink()
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", "chore: revert workflow edit")
    _submit(fake, root, armed=False, follow_to_verdict=False)
    reverted = _pr(fake, number)
    assert SECURITY_SENSITIVE_LABEL not in reverted.labels
    assert SECURITY_WARNING_MARKER not in reverted.body
    assert reverted.body == "Updates the release pipeline."


def test_submit_ignores_missing_security_sensitive_label_on_ungoverned_repo(
    rig: tuple[FakeForge, Path],
) -> None:
    """Submit adds the CAUTION banner even when the repo lacks security:sensitive."""
    from livery.workshop._governance import (
        SECURITY_SENSITIVE_LABEL,
        SECURITY_WARNING_MARKER,
    )

    fake, root = rig
    # Intentionally do NOT configure security:sensitive label on repo.
    (root / "setup.sh").write_text("#!/bin/sh\necho changed\n", encoding="utf-8")
    _git(root, "add", "setup.sh")
    _git(root, "commit", "-qm", "chore: edit setup script")

    number = _submit(
        fake,
        root,
        title="chore(ci): edit setup.sh",
        body="Bootstrap tweak.",
        armed=False,
        follow_to_verdict=False,
    )
    pr = _pr(fake, number)
    assert SECURITY_SENSITIVE_LABEL not in pr.labels
    assert SECURITY_WARNING_MARKER in pr.body
    assert "`setup.sh`" in pr.body
