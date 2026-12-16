"""``fm ci.e2e --scenario=queue`` and queue-enabled ``--scenario=release`` tests.

Refusals and eviction paths first, then end-to-end ``FakeForge`` + real git
rehearsals across both Gitea and GitLab lanes using the real ``queue_tick``
engine.
"""

from __future__ import annotations

import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Literal

import pytest

from livery import git
from livery.footman import Failed
from livery.forge import Job, Label, RepoConfig, Run
from livery.forge.testing import FakeForge
from livery.workshop_e2e import _e2e, _e2e_rows
from workshop_installed import skip_unless_installed


def _git(cwd: Path, *args: str) -> str:
    """Run an unsigned git command in *cwd* and return stripped stdout."""
    result = subprocess.run(
        [
            "git",
            "-c",
            "user.name=Loop Bot",
            "-c",
            "user.email=loop@example.test",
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


def _init_origin_and_clone(tmp_path: Path) -> tuple[Path, Path]:
    """Create a bare origin repository and a cloned workspace seeded with main."""
    origin = tmp_path / "origin.git"
    work = tmp_path / _e2e.E2E_REPO
    _git(tmp_path, "init", "-q", "--bare", "--initial-branch=main", str(origin))
    _git(tmp_path, "clone", "-q", str(origin), str(work))
    (work / "workshop.toml").write_text(
        '[workspace]\nname = "ci-e2e-loop"\nnamespace = "ci_e2e_loop"\n'
        'extensions = ["queue"]\n'
        'authors = [{ name = "A", email = "a@example.test" }]\n'
        '\n[forge]\nkind = "gitea"\nowner = "livery"\n'
        '\n[ci]\nmain-check = "never"\n',
        encoding="utf-8",
    )
    (work / "packages" / "loop-echo" / "tests").mkdir(parents=True)
    (work / "packages" / "loop-echo" / "workshop.toml").write_text(
        'extensions = ["python"]\nname = "ci_e2e_loop-loop-echo"\n',
        encoding="utf-8",
    )
    (work / "packages" / "loop-echo" / "tests" / "test_seed.py").write_text(
        "def test_seed() -> None:\n    assert True\n",
        encoding="utf-8",
    )
    _git(work, "add", "-A")
    _git(work, "commit", "-qm", "chore: seed loop workspace")
    _git(work, "push", "-q", "-u", "origin", "main")
    return origin, work


def _squash_branch_to_origin_main(
    origin: Path, tmp_path: Path, branch: str, title: str, message: str
) -> str:
    """Apply *branch* onto *origin*'s ``main`` as a single-parent linear squash."""
    scratch = tmp_path / f"squash-{branch.replace('/', '-')}"
    if scratch.exists():
        import shutil

        shutil.rmtree(scratch)
    _git(tmp_path, "clone", "-q", str(origin), str(scratch))
    _git(scratch, "checkout", "-q", "main")
    _git(scratch, "merge", "--squash", f"origin/{branch}")
    full = f"{title}\n\n{message}".strip() if message else title
    _git(scratch, "commit", "-qm", full)
    sha = _git(scratch, "rev-parse", "HEAD")
    _git(scratch, "push", "-q", "origin", "main")
    return sha


def _update_branch_in_origin(origin: Path, tmp_path: Path, branch: str) -> str:
    """Merge ``origin/main`` into *branch* and push the updated branch head."""
    scratch = tmp_path / f"update-{branch.replace('/', '-')}"
    if scratch.exists():
        import shutil

        shutil.rmtree(scratch)
    _git(tmp_path, "clone", "-q", str(origin), str(scratch))
    _git(scratch, "checkout", "-q", "-B", branch, f"origin/{branch}")
    _git(scratch, "merge", "-q", "--no-edit", "origin/main")
    sha = _git(scratch, "rev-parse", "HEAD")
    _git(scratch, "push", "-q", "origin", branch)
    return sha


# --- scenario selection, stack, and environment (refusals first) --------------


def test_queue_scenario_selection_refuses_main_check_and_expands() -> None:
    # Refusals first: queue sets main-check = "never", so scenarios asserting
    # main push check legs refuse cleanly when combined with queue mode.
    with pytest.raises(Failed, match="main-check = 'never'"):
        _e2e.scenarios_for("verified-skip", with_queue=True)
    with pytest.raises(Failed, match="main-check = 'never'"):
        _e2e.scenarios_for("develop", with_queue=True)
    with pytest.raises(Failed, match="main-check = 'never'"):
        _e2e.scenarios_for("queue,unproven-push")

    # Happy paths: queue alone, release with --with-queue, and queue,release.
    queue_only = _e2e.scenarios_for("queue")
    assert [s.name for s in queue_only] == ["birth", "members", "queue"]
    assert not _e2e.daemon_needed(queue_only)

    release_queued = _e2e.scenarios_for("release", with_queue=True)
    assert [s.name for s in release_queued] == ["birth", "members", "release"]
    assert _e2e.daemon_needed(release_queued)

    both = _e2e.scenarios_for("queue,release")
    assert [s.name for s in both] == ["birth", "members", "queue", "release"]
    assert _e2e.daemon_needed(both)


def test_queue_stack_adds_queue_and_eat_dev_wheels_writes_main_check_never(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    skip_unless_installed("queue")
    stacked = _e2e.queue_stack(_e2e.loop_stack())
    assert _e2e.QUEUE_EXTENSION in stacked

    # Wiring with with_queue=True writes main-check = "never" under [ci].
    (tmp_path / "workshop.toml").write_text(
        "[workspace]\n"
        'name = "ci-e2e-loop"\n'
        'extensions = ["queue"]\n'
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
    monkeypatch.setattr(_e2e, "_listed_extensions", lambda root: frozenset({"queue"}))
    monkeypatch.setattr(git, "is_clean", lambda root: True)
    monkeypatch.setattr(git, "head_sha", lambda root: "a" * 40)

    _e2e._eat_dev_wheels(tmp_path, {}, with_queue=True)  # pyright: ignore[reportPrivateUsage]
    contract = (tmp_path / "workshop.toml").read_text("utf-8")
    assert 'main-check = "never"\n' in contract
    # Idempotent: a second wiring does not duplicate the line.
    _e2e._eat_dev_wheels(tmp_path, {}, with_queue=True)  # pyright: ignore[reportPrivateUsage]
    assert (tmp_path / "workshop.toml").read_text("utf-8").count("main-check =") == 1
    # Birth's bootstrap main-check = "if-unproved" upgrades cleanly to "never".
    (tmp_path / "workshop.toml").write_text(
        (tmp_path / "workshop.toml")
        .read_text("utf-8")
        .replace('main-check = "never"', 'main-check = "if-unproved"'),
        encoding="utf-8",
    )
    _e2e._eat_dev_wheels(tmp_path, {}, with_queue=True)  # pyright: ignore[reportPrivateUsage]
    assert 'main-check = "never"\n' in (tmp_path / "workshop.toml").read_text("utf-8")


# --- contract, label, comment, and run probes (refusals first) ----------------


def test_queue_contract_check_refuses_missing_queue_or_wrong_main_check(
    tmp_path: Path,
) -> None:
    skip_unless_installed("queue")
    (tmp_path / "workshop.toml").write_text(
        '[workspace]\nextensions = []\n[ci]\nmain-check = "if-unproved"\n',
        encoding="utf-8",
    )
    with pytest.raises(Failed, match="does not list 'queue'"):
        _e2e._require_queue_contract(tmp_path)  # pyright: ignore[reportPrivateUsage]

    (tmp_path / "workshop.toml").write_text(
        '[workspace]\nextensions = ["queue"]\n[ci]\nmain-check = "always"\n',
        encoding="utf-8",
    )
    with pytest.raises(Failed, match="expected 'never'"):
        _e2e._require_queue_contract(tmp_path)  # pyright: ignore[reportPrivateUsage]

    (tmp_path / "workshop.toml").write_text(
        '[workspace]\nextensions = ["queue"]\n[ci]\nmain-check = "never"\n',
        encoding="utf-8",
    )
    _e2e._require_queue_contract(tmp_path)  # pyright: ignore[reportPrivateUsage]


@pytest.mark.parametrize("kind", ["gitea", "gitlab"])
def test_repo_labels_and_pr_comments_refuse_errors_then_parse_each_forge(
    kind: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(_e2e, "CURRENT", _e2e.Current())
    monkeypatch.delenv("GITEA_URL", raising=False)
    monkeypatch.delenv("GITEA_TOKEN", raising=False)
    monkeypatch.delenv("GITLAB_URL", raising=False)
    monkeypatch.delenv("GITLAB_TOKEN", raising=False)
    with pytest.raises(Failed, match=r"lodge\.up"):
        _e2e._repo_labels(kind)  # pyright: ignore[reportPrivateUsage]

    url_var = "GITEA_URL" if kind == "gitea" else "GITLAB_URL"
    tok_var = "GITEA_TOKEN" if kind == "gitea" else "GITLAB_TOKEN"
    monkeypatch.setenv(url_var, f"http://{kind}.example")
    monkeypatch.setenv(tok_var, "tok")

    # Refusal on non-200 HTTP answers.
    def api_500(
        method: str, url: str, token: str, body: dict[str, object] | None = None
    ) -> tuple[int, object]:
        return 500, "boom"

    def api_404(
        method: str, url: str, token: str, body: dict[str, object] | None = None
    ) -> tuple[int, object]:
        return 404, "missing"

    with pytest.raises(Failed, match="answered HTTP 500"):
        _e2e._repo_labels(kind, api=api_500)  # pyright: ignore[reportPrivateUsage]
    with pytest.raises(Failed, match="answered HTTP 404"):
        _e2e._pr_comments(kind, 7, api=api_404)  # pyright: ignore[reportPrivateUsage]

    seen: list[str] = []

    def ok_labels(
        method: str, url: str, token: str, body: object = None
    ) -> tuple[int, object]:
        seen.append(url)
        return 200, [{"name": "ci:queued"}, {"name": "ci:urgent"}]

    labels = _e2e._repo_labels(kind, api=ok_labels)  # pyright: ignore[reportPrivateUsage]
    assert labels == frozenset({"ci:queued", "ci:urgent"})
    if kind == "gitlab":
        assert "/api/v4/projects/livery%2Fci-e2e-loop/labels" in seen[-1]
    else:
        assert "/api/v1/repos/livery/ci-e2e-loop/labels" in seen[-1]

    def ok_comments(
        method: str, url: str, token: str, body: object = None
    ) -> tuple[int, object]:
        seen.append(url)
        return 200, [
            {"body": "system note", "system": True},
            {
                "body": "Removed `ci:queued` from PR #7: required check failed",
                "system": False,
            },
        ]

    comments = _e2e._pr_comments(kind, 7, api=ok_comments)  # pyright: ignore[reportPrivateUsage]
    if kind == "gitlab":
        assert comments == ("Removed `ci:queued` from PR #7: required check failed",)
        assert "/merge_requests/7/notes" in seen[-1]
    else:
        assert len(comments) == 2
        assert "/issues/7/comments" in seen[-1]


def test_require_queue_labels_and_urgent_label_refuse_before_passing(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(_e2e, "_repo_labels", lambda kind: frozenset({"ci:queued"}))
    with pytest.raises(Failed, match=r"missing queue label\(s\): ci:urgent"):
        _e2e._require_queue_labels("gitea")  # pyright: ignore[reportPrivateUsage]

    monkeypatch.setattr(
        _e2e, "_repo_labels", lambda kind: frozenset({"ci:queued", "ci:urgent"})
    )
    _e2e._require_queue_labels("gitea")  # pyright: ignore[reportPrivateUsage]
    assert "ci:queued and ci:urgent present on gitea" in capsys.readouterr().out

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
    fake.push(_e2e.E2E_OWNER, _e2e.E2E_REPO, "feat/x", sha="1" * 40)
    pr = repo.pr.open("feat/x", "main", "feat: x")
    with pytest.raises(Failed, match="disappeared"):
        _e2e._require_urgent_label(repo, 999)  # pyright: ignore[reportPrivateUsage]
    with pytest.raises(Failed, match="does not carry 'ci:urgent'"):
        _e2e._require_urgent_label(repo, pr.number)  # pyright: ignore[reportPrivateUsage]
    repo.pr.add_labels(pr.number, ("ci:urgent",))
    _e2e._require_urgent_label(repo, pr.number)  # pyright: ignore[reportPrivateUsage]


def test_completed_red_run_refuses_green_and_timeout_then_accepts_failure() -> None:
    fake = FakeForge()
    repo = fake.create_repo(_e2e.E2E_OWNER, _e2e.E2E_REPO, private=False)
    sha_green = "1" * 40
    sha_red = "2" * 40
    fake.push(
        _e2e.E2E_OWNER, _e2e.E2E_REPO, "feat/ok", outcome="success", sha=sha_green
    )
    fake.settle(_e2e.E2E_OWNER, _e2e.E2E_REPO, sha_green)
    # Mark run event as pull_request for the test.
    for run_state in fake._repos[(_e2e.E2E_OWNER, _e2e.E2E_REPO)].runs.values():
        run_state.event = "pull_request"

    with pytest.raises(Failed, match="expected 'failure'"):
        _e2e._completed_red_run(repo, sha_green, event="pull_request", interval=0)  # pyright: ignore[reportPrivateUsage]
    with pytest.raises(Failed, match="no completed pull_request run"):
        _e2e._completed_red_run(
            repo, "3" * 40, event="pull_request", timeout=0, interval=0
        )  # pyright: ignore[reportPrivateUsage]

    fake.push(_e2e.E2E_OWNER, _e2e.E2E_REPO, "feat/bad", outcome="failure", sha=sha_red)
    fake.settle(_e2e.E2E_OWNER, _e2e.E2E_REPO, sha_red)
    for run_state in fake._repos[(_e2e.E2E_OWNER, _e2e.E2E_REPO)].runs.values():
        if run_state.head_sha == sha_red:
            run_state.event = "pull_request"
    red = _e2e._completed_red_run(repo, sha_red, event="pull_request", interval=0)  # pyright: ignore[reportPrivateUsage]
    assert red.conclusion == "failure"


def test_require_main_check_never_refuses_ran_checks_then_accepts_skip(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    run = Run(42, "ci.yml", "a" * 40, "push", "completed", "success")
    repo = FakeForge().create_repo(_e2e.E2E_OWNER, _e2e.E2E_REPO, private=False)

    # Refusal 1: forge reports a check job that actually ran and succeeded.
    ran_jobs = (
        Job(1, "check (ubuntu-latest, 3.14)", "completed", "success"),
        Job(2, "gate", "completed", "success"),
    )
    monkeypatch.setattr(_e2e, "_completed_run", lambda *a, **kw: (run, ran_jobs))
    with pytest.raises(Failed, match="executed check job"):
        _e2e._require_main_check_never(repo, tmp_path, "a" * 40)  # pyright: ignore[reportPrivateUsage]

    # Refusal 2: forge shows check skipped, but metrics row recorded packages run.
    skipped_jobs = (
        Job(1, "check (ubuntu-latest, 3.14)", "completed", "skipped"),
        Job(2, "gate", "completed", "success"),
    )
    monkeypatch.setattr(_e2e, "_completed_run", lambda *a, **kw: (run, skipped_jobs))
    bad_facts = _e2e_rows.RunFacts(
        "42",
        {
            "check (ubuntu-latest, 3.14)": _e2e_rows.LegFacts(
                "check (ubuntu-latest, 3.14)",
                "full",
                ("packages/loop-echo",),
                "",
                "check-ubuntu-latest-3.14",
                ("check",),
            )
        },
        {},
    )
    monkeypatch.setattr(_e2e, "run_facts", lambda root, run_id: bad_facts)
    with pytest.raises(Failed, match="recorded check units"):
        _e2e._require_main_check_never(repo, tmp_path, "a" * 40)  # pyright: ignore[reportPrivateUsage]

    # Refusal 3: metrics row carries check shard_jobs.
    shard_facts = _e2e_rows.RunFacts(
        "42", {}, {}, shard_jobs=("check (ubuntu-latest, 3.14, 1of2)",)
    )
    monkeypatch.setattr(_e2e, "run_facts", lambda root, run_id: shard_facts)
    with pytest.raises(Failed, match="recorded check units"):
        _e2e._require_main_check_never(repo, tmp_path, "a" * 40)  # pyright: ignore[reportPrivateUsage]

    # Happy path (Gitea/GitHub shape: check skipped, gate ran, no check units).
    clean_facts = _e2e_rows.RunFacts(
        "42",
        {
            "gate": _e2e_rows.LegFacts("gate", "unknown", (), "", "", ("ci.verdict",)),
        },
        {},
    )
    monkeypatch.setattr(_e2e, "run_facts", lambda root, run_id: clean_facts)
    _e2e._require_main_check_never(repo, tmp_path, "a" * 40)  # pyright: ignore[reportPrivateUsage]
    assert "main-check=never: proven on main's push run 42" in capsys.readouterr().out

    # Refusal 3b: GitLab parallel: matrix check job also refuses.
    gitlab_bad_jobs = (
        Job(1, "check: [1of2]", "completed", "success"),
        Job(2, "gate", "completed", "success"),
    )
    monkeypatch.setattr(_e2e, "_completed_run", lambda *a, **kw: (run, gitlab_bad_jobs))
    with pytest.raises(Failed, match="check: \\[1of2\\]"):
        _e2e._require_main_check_never(repo, tmp_path, "a" * 40)  # pyright: ignore[reportPrivateUsage]

    # Happy path (GitLab shape: check omitted from pipeline altogether, gate ran).
    gitlab_jobs = (Job(2, "gate", "completed", "success"),)
    monkeypatch.setattr(_e2e, "_completed_run", lambda *a, **kw: (run, gitlab_jobs))
    _e2e._require_main_check_never(repo, tmp_path, "a" * 40)  # pyright: ignore[reportPrivateUsage]


def test_linear_squashes_refuses_stalled_merge_commit_evicted_and_wrong_order(
    tmp_path: Path,
) -> None:
    _origin, work = _init_origin_and_clone(tmp_path)
    base_sha = git.head_sha(work)

    # Refusal 1: main did not advance past base_sha.
    with pytest.raises(Failed, match="did not advance"):
        _e2e._require_linear_squashes(work, base_sha, expected_titles=("first",))  # pyright: ignore[reportPrivateUsage]

    # Refusal 2: merge commit (>1 parent) violates linear history.
    _git(work, "checkout", "-q", "-b", "side")
    (work / "side.txt").write_text("side\n")
    _git(work, "add", "-A")
    _git(work, "commit", "-qm", "chore: side commit")
    _git(work, "checkout", "-q", "main")
    (work / "main.txt").write_text("main\n")
    _git(work, "add", "-A")
    _git(work, "commit", "-qm", "chore: main commit")
    _git(work, "merge", "--no-ff", "-q", "-m", "merge side", "side")
    with pytest.raises(Failed, match="linear single-parent squashes"):
        _e2e._require_linear_squashes(work, base_sha, expected_titles=("side",))  # pyright: ignore[reportPrivateUsage]
    # GitLab default merge_method="merge" lands squash MRs as 2-parent commits
    # along --first-parent; kind="gitlab" accepts that spine while still
    # enforcing order and forbidden titles.
    gitlab_commits = _e2e._require_linear_squashes(
        work,
        base_sha,
        expected_titles=("chore: main commit", "merge side"),
        forbidden_titles=("chore: side commit",),
        kind="gitlab",
    )  # pyright: ignore[reportPrivateUsage]
    assert [c[1] for c in gitlab_commits] == ["chore: main commit", "merge side"]
    with pytest.raises(Failed, match="in FIFO order"):
        _e2e._require_linear_squashes(
            work,
            base_sha,
            expected_titles=("merge side", "chore: main commit"),
            kind="gitlab",
        )  # pyright: ignore[reportPrivateUsage]

    # Reset back to linear history for order & forbidden checks.
    _git(work, "reset", "--hard", "-q", base_sha)
    (work / "one.txt").write_text("1\n")
    _git(work, "add", "-A")
    _git(work, "commit", "-qm", "chore: second")
    (work / "two.txt").write_text("2\n")
    _git(work, "add", "-A")
    _git(work, "commit", "-qm", "chore: first")

    # Refusal 3: out of FIFO order (second landed before first).
    with pytest.raises(Failed, match="in FIFO order"):
        _e2e._require_linear_squashes(
            work, base_sha, expected_titles=("chore: first", "chore: second")
        )  # pyright: ignore[reportPrivateUsage]

    # Refusal 4: forbidden (evicted) PR landed on main.
    with pytest.raises(Failed, match="evicted PR commit 'chore: second'"):
        _e2e._require_linear_squashes(
            work,
            base_sha,
            expected_titles=("chore: first",),
            forbidden_titles=("chore: second",),
        )  # pyright: ignore[reportPrivateUsage]

    # Happy path: exact linear order, no forbidden titles.
    commits = _e2e._require_linear_squashes(
        work,
        base_sha,
        expected_titles=("chore: second", "chore: first"),
        forbidden_titles=("chore: red",),
    )  # pyright: ignore[reportPrivateUsage]
    assert len(commits) == 2


def test_require_evicted_refuses_merged_still_labelled_or_uncommented_then_passes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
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
    fake.push(_e2e.E2E_OWNER, _e2e.E2E_REPO, "chore/red", sha="b" * 40)
    pr = repo.pr.open("chore/red", "main", "chore: red")
    repo.pr.add_labels(pr.number, ("ci:queued",))

    with pytest.raises(Failed, match="does not exist"):
        _e2e._require_evicted("gitea", repo, 999)  # pyright: ignore[reportPrivateUsage]

    # Refusal: still carries ci:queued.
    with pytest.raises(Failed, match="still carries label"):
        _e2e._require_evicted("gitea", repo, pr.number)  # pyright: ignore[reportPrivateUsage]

    # Refusal: label removed but no eviction comment.
    repo.pr.remove_label(pr.number, "ci:queued")
    monkeypatch.setattr(_e2e, "_pr_comments", lambda kind, number: ())
    with pytest.raises(Failed, match="no eviction reason comment"):
        _e2e._require_evicted("gitea", repo, pr.number)  # pyright: ignore[reportPrivateUsage]

    # Happy path: eviction comment present.
    monkeypatch.setattr(
        _e2e,
        "_pr_comments",
        lambda kind, number: (
            f"Removed `ci:queued` from PR #{pr.number}: required check failed",
        ),
    )
    _e2e._require_evicted("gitea", repo, pr.number)  # pyright: ignore[reportPrivateUsage]

    # Refusal: merged PR fails eviction check.
    fake.settle(_e2e.E2E_OWNER, _e2e.E2E_REPO, "b" * 40)
    repo.pr.merge_now(pr.number, title=pr.title)
    with pytest.raises(Failed, match="expected to be evicted but is merged"):
        _e2e._require_evicted("gitea", repo, pr.number)  # pyright: ignore[reportPrivateUsage]


# --- _drive_queue refusals & conflict eviction with real queue_tick -----------


def test_drive_queue_refuses_unexpected_merge_eviction_close_and_timeout(
    tmp_path: Path,
) -> None:
    fake = FakeForge()
    repo = fake.create_repo(_e2e.E2E_OWNER, _e2e.E2E_REPO, private=False)
    repo.configure(RepoConfig(labels=(Label(name="ci:queued", color="0e8a16"),)))

    # 1. Expected-evicted PR merges -> fail immediately.
    fake.push(_e2e.E2E_OWNER, _e2e.E2E_REPO, "b1", sha="1" * 40)
    fake.settle(_e2e.E2E_OWNER, _e2e.E2E_REPO, "1" * 40)
    pr_bad = repo.pr.open("b1", "main", "bad")
    repo.pr.merge_now(pr_bad.number, title="bad")
    with pytest.raises(Failed, match=r"expected to be evicted.*merged"):
        _e2e._drive_queue(
            tmp_path,
            repo,
            expected_merged=(),
            expected_evicted=(pr_bad.number,),
            interval=0,
        )  # pyright: ignore[reportPrivateUsage]

    # 2. Expected-merged PR loses its queue label (evicted) -> fail immediately.
    fake.push(_e2e.E2E_OWNER, _e2e.E2E_REPO, "b2", sha="2" * 40)
    pr_evicted = repo.pr.open("b2", "main", "good")
    with pytest.raises(Failed, match="expected to merge but was evicted"):
        _e2e._drive_queue(
            tmp_path, repo, expected_merged=(pr_evicted.number,), interval=0
        )  # pyright: ignore[reportPrivateUsage]

    # 3. Expected-merged PR closes unmerged -> fail immediately.
    repo.pr.close(pr_evicted.number)
    with pytest.raises(Failed, match="closed unmerged"):
        _e2e._drive_queue(
            tmp_path, repo, expected_merged=(pr_evicted.number,), interval=0
        )  # pyright: ignore[reportPrivateUsage]

    # 4. Timeout before settling -> fail naming still-pending PRs.
    fake.push(_e2e.E2E_OWNER, _e2e.E2E_REPO, "b3", sha="3" * 40)
    pr_stuck = repo.pr.open("b3", "main", "stuck")
    repo.pr.add_labels(pr_stuck.number, ("ci:queued",))
    with pytest.raises(Failed, match="did not settle"):
        _e2e._drive_queue(
            tmp_path,
            repo,
            expected_merged=(pr_stuck.number,),
            timeout=0,
            interval=0,
            tick=lambda p: 0,
        )  # pyright: ignore[reportPrivateUsage]


def test_drive_queue_evicts_conflicting_pr_and_lands_valid_prs_with_real_queue_tick(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    skip_unless_installed("queue")
    from livery.extensions.queue import queue_tick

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
    fake.push(_e2e.E2E_OWNER, _e2e.E2E_REPO, "main", sha="0" * 40)
    fake.push(_e2e.E2E_OWNER, _e2e.E2E_REPO, "p1", outcome="success", sha="1" * 40)
    fake.push(_e2e.E2E_OWNER, _e2e.E2E_REPO, "p2", outcome="success", sha="2" * 40)
    fake.push(_e2e.E2E_OWNER, _e2e.E2E_REPO, "p3", outcome="success", sha="3" * 40)
    for sha in ("1" * 40, "2" * 40, "3" * 40):
        fake.settle(_e2e.E2E_OWNER, _e2e.E2E_REPO, sha)

    pr1 = repo.pr.open("p1", "main", "feat: first")
    pr2 = repo.pr.open("p2", "main", "feat: conflict")
    pr3 = repo.pr.open("p3", "main", "feat: second")
    fake.set_conflict(_e2e.E2E_OWNER, _e2e.E2E_REPO, pr2.number, True)
    for pr in (pr1, pr2, pr3):
        repo.pr.add_labels(pr.number, ("ci:queued",))

    def real_tick(_path: Path) -> int:
        res = queue_tick(repo)
        # Settle CI on any newly updated branch head.
        for entry in res.actions:
            if entry.action == "updated":
                refreshed = repo.pr.get(entry.pr_number)
                assert refreshed is not None
                fake.settle(_e2e.E2E_OWNER, _e2e.E2E_REPO, refreshed.head_sha)
        return 0

    _e2e._drive_queue(
        tmp_path,
        repo,
        expected_merged=(pr1.number, pr3.number),
        expected_evicted=(pr2.number,),
        interval=0,
        tick=real_tick,
    )  # pyright: ignore[reportPrivateUsage]
    monkeypatch.setattr(
        _e2e,
        "_pr_comments",
        lambda kind, num: tuple(
            fake._repos[(_e2e.E2E_OWNER, _e2e.E2E_REPO)].prs[num].comments
        ),
    )
    _e2e._require_evicted("gitea", repo, pr2.number)  # pyright: ignore[reportPrivateUsage]
    comment = fake._repos[(_e2e.E2E_OWNER, _e2e.E2E_REPO)].prs[pr2.number].comments[-1]
    assert "merge conflict" in comment.lower()


# --- full offline FakeForge + real git + real queue_tick rehearsals -----------


@pytest.mark.parametrize("kind", ["gitea", "gitlab"])
def test_prove_queue_end_to_end_lands_two_fifo_evicts_red_and_skips_main_check(
    kind: str,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Full ``--scenario=queue`` rehearsal across Gitea and GitLab on FakeForge."""
    skip_unless_installed("queue")
    from livery.extensions.queue import queue_tick

    origin, work = _init_origin_and_clone(tmp_path)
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

    # Intercept git.push_force so pushing a branch registers its PR CI run in
    # FakeForge (red for chore/queue-red, green for valid branches).
    real_push_force = git.push_force

    def push_and_ci(root: Path, branch: str) -> None:
        real_push_force(root, branch)
        sha = git.head_sha(root)
        outcome: Literal["success", "failure"] = (
            "failure" if branch == _e2e.QUEUE_RED_BRANCH else "success"
        )
        fake.push(_e2e.E2E_OWNER, _e2e.E2E_REPO, branch, outcome=outcome, sha=sha)
        fake.settle(_e2e.E2E_OWNER, _e2e.E2E_REPO, sha)
        for run_state in state.runs.values():
            if run_state.head_sha == sha:
                run_state.event = "pull_request"

    monkeypatch.setattr(git, "push_force", push_and_ci)
    monkeypatch.setattr(_e2e, "_dev_forge", lambda k: (fake, "tok"))
    monkeypatch.setattr(_e2e, "_repo_labels", lambda k: frozenset(state.labels.keys()))
    monkeypatch.setattr(_e2e, "_pr_comments", lambda k, n: tuple(state.prs[n].comments))

    # Intercept FakeForge's merge_now & update_branch to mirror real git
    # single-parent squashes into origin.git and emit main's push run.
    real_merge_now = repo.pr.merge_now
    real_update_branch = repo.pr.update_branch

    def mirrored_merge(
        number: int, *, title: str, message: str = "", expected_head: str = ""
    ) -> None:
        pr_state = state.prs[number]
        real_merge_now(
            number, title=title, message=message, expected_head=expected_head
        )
        squash_sha = _squash_branch_to_origin_main(
            origin, tmp_path, pr_state.head_branch, title, message
        )
        state.branches["main"] = squash_sha
        fake.push(
            _e2e.E2E_OWNER, _e2e.E2E_REPO, "main", outcome="success", sha=squash_sha
        )
        fake.settle(_e2e.E2E_OWNER, _e2e.E2E_REPO, squash_sha)

    def mirrored_update(number: int) -> None:
        pr_state = state.prs[number]
        real_update_branch(number)
        new_sha = _update_branch_in_origin(origin, tmp_path, pr_state.head_branch)
        pr_state.head_sha = new_sha
        state.branches[pr_state.head_branch] = new_sha
        outcome: Literal["success", "failure"] = (
            "failure" if pr_state.head_branch == _e2e.QUEUE_RED_BRANCH else "success"
        )
        fake.push(
            _e2e.E2E_OWNER,
            _e2e.E2E_REPO,
            pr_state.head_branch,
            outcome=outcome,
            sha=new_sha,
        )
        fake.settle(_e2e.E2E_OWNER, _e2e.E2E_REPO, new_sha)
        for run_state in state.runs.values():
            if run_state.head_sha == new_sha:
                run_state.event = "pull_request"

    monkeypatch.setattr(repo.pr, "merge_now", mirrored_merge)
    monkeypatch.setattr(repo.pr, "update_branch", mirrored_update)

    # Mock checks.jobs for main push runs: Gitea skips check job; GitLab omits it.
    real_jobs = repo.checks.jobs

    def shaped_jobs(run_id: int) -> tuple[Job, ...]:
        run_state = state.runs[run_id]
        if run_state.event == "push":
            if kind == "gitea":
                return (
                    Job(9001, "check (ubuntu-latest, 3.14)", "completed", "skipped"),
                    Job(9002, "gate", "completed", "success"),
                )
            return (Job(9002, "gate", "completed", "success"),)
        return real_jobs(run_id)

    monkeypatch.setattr(repo.checks, "jobs", shaped_jobs)
    monkeypatch.setattr(
        _e2e,
        "run_facts",
        lambda root, run_id: _e2e_rows.RunFacts(
            str(run_id),
            {
                "gate": _e2e_rows.LegFacts(
                    "gate", "unknown", (), "", "", ("ci.verdict",)
                )
            },
            {},
        ),
    )

    # On GitLab, translate FakeForge's neutral hold tokens to GitLab's verbatim
    # detailed_merge_status values so classify_gitlab_detailed_status is exercised.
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

    def fake_loop_fm(root: Path, *args: str, **kw: object) -> int:
        if args[0] == "queue.add":
            assert args[1].startswith("--pr="), f"expected --pr=<N>, got {args}"
            repo.pr.add_labels(int(args[1].removeprefix("--pr=")), (_e2e.QUEUE_LABEL,))
            return 0
        if args[0] == "queue.tick":
            queue_tick(repo, forge_kind=kind)
            return 0
        raise AssertionError(f"unexpected _loop_fm call: {args}")

    monkeypatch.setattr(_e2e, "_loop_fm", fake_loop_fm)

    # Run the full queue scenario!
    _e2e._prove_queue(work, kind)  # pyright: ignore[reportPrivateUsage]
    out = capsys.readouterr().out
    assert f"queue: proven on {kind}" in out
    assert "main-check=never: proven" in out
    assert "evicted with label removed and reason comment" in out

    # Confirm the evicted red PR was cleaned up (closed unmerged) and both valid
    # PRs landed in exact FIFO linear order on main.
    assert state.prs[1].merged is True
    assert state.prs[2].merged is False and state.prs[2].state == "closed"
    assert _e2e.QUEUE_LABEL not in state.prs[2].labels
    assert state.prs[3].merged is True


@pytest.mark.parametrize("kind", ["gitea", "gitlab"])
def test_release_act_with_queue_lands_urgent_ahead_of_normal_pr(
    kind: str,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Full queue-enabled ``--scenario=release`` rehearsal across Gitea & GitLab."""
    skip_unless_installed("queue")
    from livery.extensions.queue import queue_tick

    origin, work = _init_origin_and_clone(tmp_path)
    # Seed all three loop members in work so _release_act processes them.
    for member in _e2e.LOOP_MEMBERS:
        mdir = work / "packages" / member.name
        mdir.mkdir(parents=True, exist_ok=True)
        (mdir / "workshop.toml").write_text(
            f'extensions = ["python"]\nname = "ci_e2e_loop-{member.name}"\n',
            encoding="utf-8",
        )
    _git(work, "add", "-A")
    _git(work, "commit", "-qm", "feat: add loop members")
    _git(work, "push", "-q", "origin", "main")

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

    real_push_force = git.push_force

    def push_and_ci(root: Path, branch: str) -> None:
        real_push_force(root, branch)
        sha = git.head_sha(root)
        fake.push(_e2e.E2E_OWNER, _e2e.E2E_REPO, branch, outcome="success", sha=sha)
        fake.settle(_e2e.E2E_OWNER, _e2e.E2E_REPO, sha)
        for run_state in state.runs.values():
            if run_state.head_sha == sha:
                run_state.event = "pull_request"

    monkeypatch.setattr(git, "push_force", push_and_ci)
    monkeypatch.setattr(_e2e, "_dev_forge", lambda k: (fake, "tok"))
    monkeypatch.setattr(_e2e, "_repo_labels", lambda k: frozenset(state.labels.keys()))

    real_merge_now = repo.pr.merge_now
    real_update_branch = repo.pr.update_branch
    watched_shas: list[str] = []

    def mirrored_merge(
        number: int, *, title: str, message: str = "", expected_head: str = ""
    ) -> None:
        pr_state = state.prs[number]
        real_merge_now(
            number, title=title, message=message, expected_head=expected_head
        )
        squash_sha = _squash_branch_to_origin_main(
            origin, tmp_path, pr_state.head_branch, title, message
        )
        state.branches["main"] = squash_sha
        fake.push(
            _e2e.E2E_OWNER, _e2e.E2E_REPO, "main", outcome="success", sha=squash_sha
        )
        fake.settle(_e2e.E2E_OWNER, _e2e.E2E_REPO, squash_sha)

    def mirrored_update(number: int) -> None:
        pr_state = state.prs[number]
        real_update_branch(number)
        new_sha = _update_branch_in_origin(origin, tmp_path, pr_state.head_branch)
        pr_state.head_sha = new_sha
        state.branches[pr_state.head_branch] = new_sha
        fake.push(
            _e2e.E2E_OWNER,
            _e2e.E2E_REPO,
            pr_state.head_branch,
            outcome="success",
            sha=new_sha,
        )
        fake.settle(_e2e.E2E_OWNER, _e2e.E2E_REPO, new_sha)
        for run_state in state.runs.values():
            if run_state.head_sha == new_sha:
                run_state.event = "pull_request"

    monkeypatch.setattr(repo.pr, "merge_now", mirrored_merge)
    monkeypatch.setattr(repo.pr, "update_branch", mirrored_update)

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

    release_branch = "workflow/release/loop-cpp+loop-echo+loop-native"
    release_title = "release: loop-cpp 0.1.0, loop-echo 0.1.0, loop-native 0.1.0"
    release_body = "Release wave.\n\nChangelog-At: 2026-12-07T08:00:00Z\n"

    def fake_loop_fm(root: Path, *args: str, **kw: object) -> int:
        if args[0] == "workflow.release":
            # Prepare release branch with Changelog-At: in PR body and open PR.
            git.switch_new(root, release_branch, base_sha)
            (root / ".workshop").mkdir(exist_ok=True)
            (root / ".workshop" / "release-manifest.json").write_text(
                '{"schema": 1, "members": []}\n', encoding="utf-8"
            )
            git.commit_all(root, f"{release_title}\n\n{release_body}")
            push_and_ci(root, release_branch)
            repo.pr.open(release_branch, "main", release_title, release_body)
            _e2e._align_main(root)
            return 0
        if args[0] == "queue.add":
            assert args[1].startswith("--pr="), f"expected --pr=<N>, got {args}"
            repo.pr.add_labels(int(args[1].removeprefix("--pr=")), (_e2e.QUEUE_LABEL,))
            return 0
        if args[0] == "submit.arm" and "--urgent" in args:
            assert args[1].startswith("--pr="), f"expected --pr=<N>, got {args}"
            repo.pr.add_labels(
                int(args[1].removeprefix("--pr=")), (_e2e.QUEUE_URGENT_LABEL,)
            )
            return 0
        if args[0] == "queue.tick":
            queue_tick(repo, forge_kind=kind)
            return 0
        raise AssertionError(f"unexpected _loop_fm call: {args}")

    monkeypatch.setattr(_e2e, "_loop_fm", fake_loop_fm)

    def fake_watch(
        k: str, url: str, sha: str, *, require: tuple[str, ...] = (), **kw: object
    ) -> None:
        assert require == ("release.yml",)
        watched_shas.append(sha)

    monkeypatch.setattr(_e2e, "_watch", fake_watch)
    wave_run = Run(77, "release.yml", "f" * 40, "push", "completed", "success")
    monkeypatch.setattr(
        "livery.workshop.trigger_runs", lambda r, point, root, limit=1: (wave_run,)
    )
    monkeypatch.setattr(_e2e, "_require_prebuilt", lambda r, w, dist: None)
    monkeypatch.setattr(_e2e, "_serving_probe", lambda root: lambda name: ("0.1.0",))
    monkeypatch.setattr(_e2e, "_tag_on_remote", lambda root, tag: True)
    monkeypatch.setattr(_e2e, "_require_receipt_protected", lambda root, tag, k: None)
    monkeypatch.setattr(
        repo.checks,
        "jobs",
        lambda run_id: (Job(9002, "gate", "completed", "success"),),
    )
    monkeypatch.setattr(
        _e2e,
        "run_facts",
        lambda root, run_id: _e2e_rows.RunFacts(
            str(run_id),
            {
                "gate": _e2e_rows.LegFacts(
                    "gate", "unknown", (), "", "", ("ci.verdict",)
                )
            },
            {},
        ),
    )

    _e2e._release_act(work, kind, with_queue=True)  # pyright: ignore[reportPrivateUsage]
    out = capsys.readouterr().out
    assert "jumped ahead of normal PR #1" in out
    assert "with Changelog-At:" in out
    assert "main-check=never: proven" in out

    # Release PR (#2, urgent) must have landed BEFORE normal PR (#1, queued first)!
    commits = _e2e._linear_commits(work, base_sha)  # pyright: ignore[reportPrivateUsage]
    assert len(commits) == 2
    assert commits[0][1] == release_title
    assert "Changelog-At:" in commits[0][2]
    assert commits[1][1] == "chore(loop-echo): normal PR queued behind urgent release"
    # release.yml must have been watched on the release squash SHA (commits[0][0]),
    # NOT on the later normal PR squash!
    assert watched_shas == [commits[0][0]]


def test_land_release_via_queue_refuses_missing_changelog_at_trailer(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    skip_unless_installed("queue")
    _origin, work = _init_origin_and_clone(tmp_path)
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
    release_branch = "workflow/release/loop-echo"

    monkeypatch.setattr(_e2e, "_repo_labels", lambda k: frozenset(state.labels.keys()))
    monkeypatch.setattr(
        _e2e,
        "_open_queue_pr",
        lambda *a, **kw: (1, "1" * 40),
    )
    monkeypatch.setattr(_e2e, "_align_main", lambda root: None)
    monkeypatch.setattr(
        _e2e,
        "_completed_run",
        lambda r, sha, **kw: (
            Run(1, "ci.yml", sha, "pull_request", "completed", "success"),
            (),
        ),
    )

    def open_bad_release(root: Path, *args: str, **kw: object) -> int:
        fake.push(_e2e.E2E_OWNER, _e2e.E2E_REPO, release_branch, sha="2" * 40)
        repo.pr.open(
            release_branch, "main", "release: loop-echo 0.1.0", "No trailer here"
        )
        return 0

    monkeypatch.setattr(_e2e, "_loop_fm", open_bad_release)
    with pytest.raises(Failed, match="does not carry 'Changelog-At:'"):
        _e2e._land_release_via_queue(
            work, "gitea", repo, ("loop-echo",), release_branch, base_sha
        )  # pyright: ignore[reportPrivateUsage]


def test_ensure_members_with_queue_submits_no_follow_and_drives_queue(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    fake = FakeForge()
    repo = fake.create_repo(_e2e.E2E_OWNER, _e2e.E2E_REPO, private=False)
    repo.configure(RepoConfig(labels=(Label(name="ci:queued", color="0e8a16"),)))
    calls: list[tuple[str, ...]] = []
    monkeypatch.setattr(_e2e, "_align_main", lambda root: calls.append(("align",)))
    monkeypatch.setattr(
        _e2e, "_fresh_branch", lambda root, name: calls.append(("branch", name))
    )
    monkeypatch.setattr(_e2e, "_dev_forge", lambda kind: (fake, "tok"))
    monkeypatch.setattr(git, "head_sha", lambda root: "a" * 40)
    monkeypatch.setattr(git, "commit_all", lambda root, msg: calls.append(("commit",)))

    # Refusal: PR didn't open before queue landing.
    def loop_fm_no_pr(root: Path, *args: str, **kw: object) -> int:
        calls.append(("fm", *args))
        if args[0].startswith("new.package."):
            mdir = root / "packages" / args[1]
            mdir.mkdir(parents=True, exist_ok=True)
            (mdir / "workshop.toml").write_text("", encoding="utf-8")
        return 0

    monkeypatch.setattr(_e2e, "_loop_fm", loop_fm_no_pr)
    with pytest.raises(Failed, match="members PR for feat/members did not open"):
        _e2e._ensure_members(tmp_path, ("loop-echo",), kind="gitea", with_queue=True)  # pyright: ignore[reportPrivateUsage]

    # Happy path: PR opens, CI completes green, and _drive_queue merges it.
    import shutil

    shutil.rmtree(tmp_path / "packages" / "loop-echo")
    calls.clear()

    def loop_fm_opens_pr(root: Path, *args: str, **kw: object) -> int:
        calls.append(("fm", *args))
        if args[0].startswith("new.package."):
            mdir = root / "packages" / args[1]
            mdir.mkdir(parents=True, exist_ok=True)
            (mdir / "workshop.toml").write_text("", encoding="utf-8")
        elif args[0] == "submit":
            fake.push(_e2e.E2E_OWNER, _e2e.E2E_REPO, "feat/members", sha="a" * 40)
            pr = repo.pr.open("feat/members", "main", "feat: the loop's members")
            repo.pr.add_labels(pr.number, ("ci:queued",))
        return 0

    monkeypatch.setattr(_e2e, "_loop_fm", loop_fm_opens_pr)
    monkeypatch.setattr(
        _e2e,
        "_completed_run",
        lambda r, sha, **kw: (
            Run(1, "ci.yml", sha, "pull_request", "completed", "success"),
            (),
        ),
    )
    driven: list[tuple[int, ...]] = []
    monkeypatch.setattr(
        _e2e,
        "_drive_queue",
        lambda root, r, *, expected_merged, **kw: driven.append(tuple(expected_merged)),
    )
    _e2e._ensure_members(tmp_path, ("loop-echo",), kind="gitea", with_queue=True)  # pyright: ignore[reportPrivateUsage]
    assert ("fm", "submit", "--force", "--armed", "--no-follow") in calls
    assert driven == [(1,)]


def test_require_main_check_never_accepts_absent_metrics_row_when_checks_skipped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Under `main-check = 'never'`, skipped check jobs write no metrics row."""
    from livery.forge import Job, Run
    from livery.forge.testing import FakeForge

    fake = FakeForge()
    fake.create_repo(_e2e.E2E_OWNER, _e2e.E2E_REPO)
    repo = fake.repository(_e2e.E2E_OWNER, _e2e.E2E_REPO)
    sha = "b" * 40
    run = Run(39, "ci.yml", sha, "push", "completed", "success")
    jobs = (
        Job(1, "check (1of2)", "completed", "skipped"),
        Job(2, "check (2of2)", "completed", "skipped"),
        Job(3, "gate", "completed", "success"),
    )
    monkeypatch.setattr(_e2e, "_completed_run", lambda *a, **k: (run, jobs))

    def missing_row(_root: Path, run_id: int | str) -> object:
        raise Failed(
            f"run {run_id}: no row 00000000000000000039.json on refs/workshop/metrics;"
            " the gate job's collect did not write the run's row"
        )

    monkeypatch.setattr(_e2e, "run_facts", missing_row)
    _e2e._require_main_check_never(repo, tmp_path, sha)  # pyright: ignore[reportPrivateUsage]
    assert "all check jobs skipped" in capsys.readouterr().out


# --- batched queue scenario selection, refusals, and offline rehearsals -------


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
    tmp_path: Path,
) -> None:
    """Refusal tests for batched e2e invariants: leaked branches, stamps, skip-ci."""
    from livery.workshop import (
        QUEUE_BRANCH_PREFIX,
        ProvedTree,
        stamp_batch_proved_trees,
        state_store,
    )

    origin, work = _init_origin_and_clone(tmp_path)
    base_sha = git.head_sha(work)

    # 1. Refusal: leaked livery-queue/* branch on origin.
    leaked_branch = f"{QUEUE_BRANCH_PREFIX}batch-deadbeef0000"
    _git(work, "push", "-q", "origin", f"{base_sha}:refs/heads/{leaked_branch}")
    with pytest.raises(Failed, match="leaked on origin"):
        _e2e._require_no_queue_branches(work)  # pyright: ignore[reportPrivateUsage]
    _git(work, "push", "-q", "origin", f":refs/heads/{leaked_branch}")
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
    _git(work, "add", "-A")
    _git(work, "commit", "-qm", "feat: member 1")
    member_sha = git.head_sha(work)
    member_tree = _git(work, "rev-parse", f"{member_sha}:")

    (work / "m2.txt").write_text("two\n", encoding="utf-8")
    _git(work, "add", "-A")
    _git(work, "commit", "-qm", "feat: member 2")
    tip_sha = git.head_sha(work)
    tip_tree = _git(work, "rev-parse", f"{tip_sha}:")
    _git(work, "push", "-q", "origin", "main")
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
    from livery.extensions.queue import queue_tick
    from livery.workshop import (
        QUEUE_BRANCH_PREFIX,
        read_batch_provenance,
        stamp_batch_proved_trees,
    )

    origin, work = _init_origin_and_clone(tmp_path)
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
    _git(work, "add", "-A")
    _git(work, "commit", "-qm", "chore: enable batched queue mode")
    _git(work, "push", "-q", "origin", "main")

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

    # Track real batch CI runs, cancellations, and main push runs.
    seen_batch_shas: set[str] = set()
    cancelled_runs: list[int] = []
    main_push_shas: list[str] = []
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
        squash_sha = _squash_branch_to_origin_main(
            origin, tmp_path, pr_state.head_branch, title, message
        )
        state.branches["main"] = squash_sha
        # Mirror forge [skip ci] semantics: intermediate batch commits with
        # [skip ci] boot zero push runs on main.
        if "[skip ci]" not in message.lower():
            main_push_shas.append(squash_sha)
            fake.push(
                _e2e.E2E_OWNER, _e2e.E2E_REPO, "main", outcome="success", sha=squash_sha
            )
            fake.settle(_e2e.E2E_OWNER, _e2e.E2E_REPO, squash_sha)

    monkeypatch.setattr(repo.pr, "merge_now", mirrored_merge)

    # Main push runs execute zero check legs (Gitea skips check; GitLab omits it).
    real_jobs = repo.checks.jobs

    def shaped_jobs(run_id: int) -> tuple[Job, ...]:
        run_state = state.runs[run_id]
        if run_state.event == "push" and run_state.head_sha in main_push_shas:
            if kind == "gitea":
                return (
                    Job(9001, "check (ubuntu-latest, 3.14)", "completed", "skipped"),
                    Job(9002, "gate", "completed", "success"),
                )
            return (Job(9002, "gate", "completed", "success"),)
        return real_jobs(run_id)

    monkeypatch.setattr(repo.checks, "jobs", shaped_jobs)
    monkeypatch.setattr(
        _e2e,
        "run_facts",
        lambda root, run_id: _e2e_rows.RunFacts(
            str(run_id),
            {
                "gate": _e2e_rows.LegFacts(
                    "gate", "unknown", (), "", "", ("ci.verdict",)
                )
            },
            {},
        ),
    )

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
                _git(origin, "ls-tree", "-r", "--name-only", tip_sha).splitlines()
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
    # Only 2 push runs booted on main: urgent PR #4 and batch tip PR #2
    # (intermediate PR #1 carried [skip ci] and booted zero main push runs!).
    assert len(main_push_shas) == 2
    # Verify final PR states on forge: PR #4, #1, #2 Merged; PR #3 evicted/closed.
    assert state.prs[4].merged is True
    assert state.prs[1].merged is True
    assert state.prs[2].merged is True
    assert state.prs[3].merged is False and state.prs[3].state == "closed"
    assert _e2e.QUEUE_LABEL not in state.prs[3].labels
    assert _e2e.QUEUE_URGENT_LABEL not in state.prs[3].labels
