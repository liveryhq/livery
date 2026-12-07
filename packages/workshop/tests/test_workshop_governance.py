"""Governance in the workshop: refusals and ladders first."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from livery import git
from livery.footman import Failed
from livery.forge import RepoConfig, Repository
from livery.forge.testing import FakeForge
from livery.workshop._governance import (
    codeowners_file,
    governance_config,
    governance_entries,
    owners_of,
    privileged_paths,
    unknown_owners,
)
from workshop_seeds import Seeds, _seed_home, pushed, seed_copier  # noqa: F401

_FAILURES = (SystemExit, Failed)


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, capture_output=True, text=True, check=True
    ).stdout


def _workspace(tmp_path: Path, *, owners: bool = True) -> Path:
    root = tmp_path / "ws"
    (root / "packages" / "core").mkdir(parents=True)
    owner_block = (
        '[owners]\nusers = ["alice"]\nteams = ["reviewers"]\napprovals = 2\n'
        if owners
        else ""
    )
    (root / "workshop.toml").write_text(
        f'[workspace]\n\n[forge]\nkind = "github"\nowner = "acme"\n\n{owner_block}'
    )
    (root / "packages" / "core" / "workshop.toml").write_text(
        'extensions = ["python"]\nname = "livery-core"\n\n[owners]\nusers = ["bob"]\n'
    )
    (root / "packages" / "core" / "pyproject.toml").write_text(
        '[project]\nname = "livery-core"\nversion = "0.1.0"\n'
    )
    return root


def test_owner_declarations_parse_with_their_defaults() -> None:
    users, teams, approvals = owners_of(
        {"owners": {"users": ["a"], "teams": ["t"], "approvals": 3}}
    )
    assert users == ("a",) and teams == ("t",) and approvals == 3
    users, teams, approvals = owners_of({"owners": {"users": ["a"]}})
    # Declared owners document and route review; they gate nothing
    # until a count is asked for, so a solo repo never deadlocks.
    assert approvals == 0
    users, teams, approvals = owners_of({})
    assert users == () and teams == () and approvals == 0


def test_entries_guard_the_governance_files_and_qualify_teams(tmp_path: Path) -> None:
    root = _workspace(tmp_path)
    entries = governance_entries(root)
    paths = [entry.path for entry in entries]
    # Config-as-code guarded by itself: the contract, CODEOWNERS, workflows,
    # entry, locks, and root .repo.env.
    assert "/workshop.toml" in paths
    assert "/.github/CODEOWNERS" in paths
    assert "/.github/workflows/" in paths
    assert "/pyproject.toml" in paths
    assert "/uv.lock" in paths
    assert "/.repo.env" in paths
    assert "/packages/core/" in paths
    # Package entries come before the governance section (last-match-wins).
    assert paths.index("/packages/core/") < paths.index("/workshop.toml")
    guard = next(entry for entry in entries if entry.path == "/workshop.toml")
    assert guard.owners == ("alice", "acme/reviewers")
    assert guard.min_approvals == 2
    assert guard.section == "governance"


def test_privileged_paths_omits_package_contracts_and_consumer_packages(
    tmp_path: Path,
) -> None:
    root = _workspace(tmp_path)
    paths = privileged_paths(root)
    for expected in (
        "/workshop.toml",
        "/.github/CODEOWNERS",
        "/.github/workflows/",
        "/.gitea/workflows/",
        "/.gitlab-ci.yml",
        "/.gitlab/",
        "/setup.sh",
        "/tasks.py",
        "/pyproject.toml",
        "/uv.lock",
        "/toolroom.lock",
        "/.repo.env",
    ):
        assert expected in paths
    # Without [toolroom] records, /records/ is not hardcoded into CODEOWNERS.
    assert "/records/" not in paths
    # Consumer packages and per-package workshop.toml / .repo.env stay
    # outside root CODEOWNERS; drift.check guards privileged edits indirectly.
    assert "/packages/core/" not in paths
    assert "/packages/core/workshop.toml" not in paths
    assert "/packages/core/.repo.env" not in paths


def test_privileged_paths_guards_configured_toolroom_records_and_toolroom_toml(
    tmp_path: Path,
) -> None:
    root = _workspace(tmp_path)
    (root / "workshop.toml").write_text(
        (root / "workshop.toml").read_text(encoding="utf-8")
        + '\n[toolroom]\nrecords = "tools/recs"\n',
        encoding="utf-8",
    )
    (root / "toolroom.toml").write_text("", encoding="utf-8")
    paths = privileged_paths(root)
    assert "/tools/recs/" in paths
    assert "/toolroom.toml" in paths
    rendered = codeowners_file(root)
    assert rendered is not None
    assert "/tools/recs/ @alice @acme/reviewers" in rendered.content
    assert "/toolroom.toml @alice @acme/reviewers" in rendered.content


def test_privileged_paths_guards_driver_closure_when_self_hosting(
    tmp_path: Path,
) -> None:
    root = tmp_path / "selfhost"
    for name in ("workshop", "forge", "strongroom", "app"):
        (root / "packages" / name).mkdir(parents=True)
    (root / "workshop.toml").write_text(
        '[workspace]\n\n[forge]\nkind = "github"\nowner = "acme"\n\n'
        '[owners]\nusers = ["alice"]\napprovals = 2\n'
    )
    (root / "packages" / "strongroom" / "workshop.toml").write_text(
        'extensions = ["python"]\nname = "livery-strongroom"\n'
    )
    (root / "packages" / "strongroom" / "pyproject.toml").write_text(
        '[project]\nname = "livery-strongroom"\nversion = "0.1.0"\n'
    )
    (root / "packages" / "forge" / "workshop.toml").write_text(
        'extensions = ["python"]\nname = "livery-forge"\n\n'
        '[[depends]]\npath = "packages/strongroom"\nkind = "runtime"\nfloor = "0.1.0"\n'
    )
    (root / "packages" / "forge" / "pyproject.toml").write_text(
        '[project]\nname = "livery-forge"\nversion = "0.1.0"\n'
    )
    (root / "packages" / "workshop" / "workshop.toml").write_text(
        'extensions = ["python"]\nname = "livery-workshop"\n\n'
        '[[depends]]\npath = "packages/forge"\nkind = "runtime"\nfloor = "0.1.0"\n\n'
        '[owners]\nusers = ["bob"]\n'
    )
    (root / "packages" / "workshop" / "pyproject.toml").write_text(
        '[project]\nname = "livery-workshop"\nversion = "0.1.0"\n'
    )
    (root / "packages" / "app" / "workshop.toml").write_text(
        'extensions = ["python"]\nname = "livery-app"\n\n[owners]\nusers = ["bob"]\n'
    )
    (root / "packages" / "app" / "pyproject.toml").write_text(
        '[project]\nname = "livery-app"\nversion = "0.1.0"\n'
    )

    paths = privileged_paths(root)
    assert "/packages/workshop/" in paths
    assert "/packages/forge/" in paths
    assert "/packages/strongroom/" in paths
    assert "/packages/app/" not in paths

    # On GitHub and Gitea (last-match-wins), the package entry for
    # /packages/workshop/ (@bob) must appear before the governance guard
    # (@alice) so package owners cannot shadow root owners.
    for kind in ("github", "gitea"):
        (root / "workshop.toml").write_text(
            f'[workspace]\n\n[forge]\nkind = "{kind}"\nowner = "acme"\n\n'
            '[owners]\nusers = ["alice"]\napprovals = 2\n'
        )
        rendered = codeowners_file(root)
        assert rendered is not None
        lines = rendered.content.splitlines()
        assert lines.index("/packages/workshop/ @bob") < lines.index(
            "/packages/workshop/ @alice"
        )

    # On GitLab, the governance guard renders in its own additive
    # [governance][2] section after package entries.
    (root / "workshop.toml").write_text(
        '[workspace]\n\n[forge]\nkind = "gitlab"\nowner = "acme"\n\n'
        '[owners]\nusers = ["alice"]\napprovals = 2\n'
    )
    rendered = codeowners_file(root)
    assert rendered is not None
    lines = rendered.content.splitlines()
    assert lines.index("/packages/workshop/ @bob") < lines.index("[governance][2]")
    assert lines.index("[governance][2]") < lines.index("/packages/workshop/ @alice")


def test_lowering_package_approvals_changes_codeowners_on_all_forges(
    tmp_path: Path,
) -> None:
    root = _workspace(tmp_path)
    for kind in ("github", "gitea", "gitlab"):
        (root / "workshop.toml").write_text(
            f'[workspace]\n\n[forge]\nkind = "{kind}"\nowner = "acme"\n\n'
            '[owners]\nusers = ["alice"]\napprovals = 0\n'
        )
        (root / "packages" / "core" / "workshop.toml").write_text(
            'extensions = ["python"]\nname = "livery-core"\n\n'
            '[owners]\nusers = ["bob"]\napprovals = 1\n'
        )
        with_one = codeowners_file(root)
        (root / "packages" / "core" / "workshop.toml").write_text(
            'extensions = ["python"]\nname = "livery-core"\n\n'
            '[owners]\nusers = ["bob"]\napprovals = 0\n'
        )
        with_zero = codeowners_file(root)
        assert with_one is not None and with_zero is not None
        assert with_one.content != with_zero.content
        assert "# approvals: 1" in with_one.content
        assert "# approvals: 0" in with_zero.content


def test_unknown_root_owner_is_reported_once_at_root_contract(
    tmp_path: Path,
) -> None:
    root = _workspace(tmp_path)
    fake = FakeForge()
    fake.set_members("acme", ("bob",))
    fake.set_teams("acme", ("reviewers",))
    missing = unknown_owners(root, fake, "acme")
    assert missing == ("user alice (declared on /workshop.toml)",)


def test_no_declarations_means_no_file_and_no_requirement(tmp_path: Path) -> None:
    root = tmp_path / "bare"
    (root / "packages").mkdir(parents=True)
    (root / "workshop.toml").write_text(
        '[workspace]\n\n[forge]\nkind = "github"\nowner = "acme"\n'
    )
    assert governance_entries(root) == ()
    assert codeowners_file(root) is None
    assert governance_config(root) == RepoConfig()


def test_the_config_takes_the_highest_declared_count(tmp_path: Path) -> None:
    root = _workspace(tmp_path)
    config = governance_config(root)
    assert config.min_approvals == 2  # the root guard's, over core's 0
    assert config.require_codeowner_review is True
    assert config.dismiss_stale_reviews is True

    # A workspace whose declarations all sit at zero documents
    # ownership without gating: no codeowner requirement or stale-review
    # dismissal either, or a forge that forbids self-approval deadlocks
    # a solo repo.
    (root / "workshop.toml").write_text(
        (root / "workshop.toml").read_text().replace("approvals = 2", "approvals = 0")
    )
    config = governance_config(root)
    assert config.min_approvals == 0
    assert config.require_codeowner_review is False
    assert config.dismiss_stale_reviews is False


def test_the_rendered_file_is_the_forges_dialect(tmp_path: Path) -> None:
    root = _workspace(tmp_path)
    rendered = codeowners_file(root)
    assert rendered is not None
    assert rendered.path == ".github/CODEOWNERS"
    assert "/packages/core/ @bob" in rendered.content
    assert "@acme/reviewers" in rendered.content


def test_unknown_owners_are_named_with_where_they_are_declared(tmp_path: Path) -> None:
    root = _workspace(tmp_path)
    fake = FakeForge()
    fake.set_members("acme", ("alice", "fake-user"))
    fake.set_teams("acme", ("reviewers",))
    # bob is declared on core and unknown to the forge.
    missing = unknown_owners(root, fake, "acme")
    assert len(missing) == 1
    assert "user bob" in missing[0] and "/packages/core/" in missing[0]
    fake.set_members("acme", ("alice", "bob"))
    assert unknown_owners(root, fake, "acme") == ()


def test_the_admin_ladder_prefers_the_admin_variable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from livery.workshop._forge_lane import admin_forge

    root = _workspace(tmp_path)
    for name in (
        "CI",
        "GITHUB_ACTIONS",
        "GITLAB_CI",
        "GITEA_ACTIONS",
        "FORGE_ADMIN_TOKEN",
        "FORGE_ADMIN_TOKEN__GITHUB_COM",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("FORGE_TOKEN", "everyday")
    _forge, var = admin_forge(root)
    assert var == ""  # the fallback: everyday token, nothing extra
    monkeypatch.setenv("FORGE_ADMIN_TOKEN", "admin")
    _forge, var = admin_forge(root)
    assert var == "FORGE_ADMIN_TOKEN"


def _contract(clone: Path) -> None:
    """The workspace contract the reconcile verbs read, and a file to move."""
    (clone / "workshop.toml").write_text(
        '[workspace]\n\n[forge]\nkind = "github"\nowner = "acme"\n'
    )
    (clone / "seed.txt").write_text("s\n")


def _build(base: Path) -> None:
    pushed(base, clone="clone", fill=_contract)


def _reconcile_rig(seeds: Seeds) -> Path:
    """The clone whose contract names a forge, copied for this test."""
    clone = seeds("contract", _build) / "clone"
    return clone


def test_the_reconcile_is_silent_when_provably_unneeded(
    seeds: Seeds, monkeypatch: pytest.MonkeyPatch
) -> None:
    from livery.workshop import _workflow_tasks

    root = _reconcile_rig(seeds)
    monkeypatch.setattr(
        "livery.workshop._extensions.workspace_root", lambda start=None: root
    )
    monkeypatch.chdir(root)
    # A branch that never touched a governance path.
    _git(root, "checkout", "-b", "feat/1-plain")
    (root / "plain.txt").write_text("p\n")
    _git(root, "add", "-A")
    _git(root, "commit", "-m", "feat: plain")
    sha = git.head_sha(root)
    _git(root, "checkout", "main")
    from types import SimpleNamespace

    ran: list[str] = []

    def _spawn() -> SimpleNamespace:
        ran.append("ran")
        return SimpleNamespace(code=0, stdout="", stderr="")

    monkeypatch.setattr(_workflow_tasks, "_spawn_configure", _spawn)
    _workflow_tasks._reconcile_configuration(root, sha)
    assert ran == []  # untouched: provably unneeded, so silent


def test_the_reconcile_runs_when_governance_paths_moved(
    seeds: Seeds, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    from types import SimpleNamespace

    from livery.workshop import _workflow_tasks

    root = _reconcile_rig(seeds)
    monkeypatch.setattr(
        "livery.workshop._extensions.workspace_root", lambda start=None: root
    )
    monkeypatch.chdir(root)
    _git(root, "checkout", "-b", "feat/2-gov")
    (root / "workshop.toml").write_text(
        '[workspace]\n\n[forge]\nkind = "github"\nowner = "acme"\n\n'
        '[owners]\nusers = ["alice"]\n'
    )
    _git(root, "commit", "-am", "feat: owners")
    sha = git.head_sha(root)
    _git(root, "checkout", "main")
    ran: list[str] = []

    def _refusing() -> SimpleNamespace:
        ran.append("ran")
        return SimpleNamespace(code=1, stdout="", stderr="refused: ADMIN_TOKEN")

    monkeypatch.setattr(_workflow_tasks, "_spawn_configure", _refusing)
    _workflow_tasks._reconcile_configuration(root, sha)
    out = capsys.readouterr().out
    assert ran == ["ran"]
    # The reason arrives verbatim, never summarised away.
    assert "refused: ADMIN_TOKEN" in out
    assert "administrator" in out and "workflow.configure" in out

    # Any other failure carries its reason verbatim too: the text is
    # never read as a boolean to pick a message.
    def _soft() -> SimpleNamespace:
        return SimpleNamespace(code=1, stdout="", stderr="connection reset")

    monkeypatch.setattr(_workflow_tasks, "_spawn_configure", _soft)
    _workflow_tasks._reconcile_configuration(root, sha)
    out = capsys.readouterr().out
    assert "connection reset" in out and "workflow.configure" in out


def test_the_check_title_task_refuses_a_drifted_title(
    seeds: Seeds, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    from livery.workshop._release_driver import workflow_release_check_title

    root = _reconcile_rig(seeds)
    monkeypatch.setattr(
        "livery.workshop._extensions.workspace_root", lambda start=None: root
    )
    monkeypatch.chdir(root)
    _git(root, "checkout", "-b", "workflow/release/core")
    member = root / "packages" / "core"
    member.mkdir(parents=True, exist_ok=True)
    (member / "workshop.toml").write_text(
        'extensions = ["python"]\nname = "livery-core"\n'
    )
    (root / ".release-manifest.json").write_text(
        '{"schema": 1, "members": [{"dir": "core", "name": "livery-core",'
        ' "version": "0.2.0"}]}\n'
    )
    # A rider file rides too: the title rebuilds from the member list,
    # so it changes nothing.
    (root / "r.txt").write_text("r\n")
    _git(root, "add", "-A")
    _git(root, "commit", "-m", "chore(release): livery-core v0.2.0")
    workflow_release_check_title(title="chore(release): released livery-core v0.2.0")
    assert "matches" in capsys.readouterr().out
    with pytest.raises(_FAILURES) as caught:
        workflow_release_check_title(title="chore(release): released nothing")
    assert "does not match" in str(caught.value)


def test_awaiting_approvals_is_a_clean_stop_naming_the_reviewers(
    seeds: Seeds, monkeypatch: pytest.MonkeyPatch
) -> None:
    from livery.forge import Protection
    from livery.workshop._verdict import classify

    root = _reconcile_rig(seeds)
    (root / "workshop.toml").write_text(
        '[workspace]\n\n[forge]\nkind = "github"\nowner = "acme"\n\n'
        '[owners]\nusers = ["alice", "author"]\n'
    )
    _git(root, "add", "-A")
    _git(root, "commit", "-m", "chore: owners")
    _git(root, "push", "origin", "main")
    monkeypatch.setattr(
        "livery.workshop._extensions.workspace_root", lambda start=None: root
    )
    monkeypatch.chdir(root)
    fake = FakeForge()
    fake.create_repo("acme", "ws", private=True, description="t")
    repo = fake.repository("acme", "ws")
    _git(root, "checkout", "-b", "feat/1-work")
    (root / "workshop.toml").write_text(
        '[workspace]\n\n[forge]\nkind = "github"\nowner = "acme"\n\n'
        '[owners]\nusers = ["alice", "author"]\napprovals = 1\n'
    )
    _git(root, "commit", "-am", "feat: touch governance")
    _git(root, "push", "-u", "origin", "feat/1-work")
    sha = git.head_sha(root)
    fake.push("acme", "ws", "feat/1-work", sha=sha)
    fake.settle("acme", "ws", sha)
    repo.pr.open("feat/1-work", "main", "feat: touch governance")
    # Protection first: the fake's auto-merge honours it, so the arm
    # parks instead of firing.
    fake.set_protection("acme", "ws", "main", Protection(required_approvals=1))
    repo.pr.arm(1, title="feat: touch governance")
    # Green, armed, unmerged, with protection demanding a review the
    # PR does not have: nobody's error, exit 0's territory.
    verdict = classify(repo, "feat/1-work", root, grace_spent=True)
    assert verdict.state == "awaiting-approvals"
    assert verdict.exit_code == 0
    assert "1 approval" in verdict.detail
    assert "alice" in verdict.detail  # eligible: owner, not the author
    assert "arm survives" in verdict.detail
    # An approval satisfies it: the reading moves on (here, stalled,
    # because the fake never merges without its own trigger).
    fake.review("acme", "ws", 1, "alice", "approved")
    fake.settle("acme", "ws", sha)  # the review was the last gate
    verdict = classify(repo, "feat/1-work", root, grace_spent=True)
    assert verdict.state == "merged"


def test_unreadable_protection_never_asserts_a_review_blocker(
    seeds: Seeds, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from livery.workshop._verdict import classify

    root = _reconcile_rig(seeds)
    monkeypatch.setattr(
        "livery.workshop._extensions.workspace_root", lambda start=None: root
    )
    monkeypatch.chdir(root)
    fake = FakeForge()
    fake.create_repo("acme", "ws", private=True, description="t")
    repo = fake.repository("acme", "ws")
    _git(root, "checkout", "-b", "feat/2-work")
    (root / "w.txt").write_text("w\n")
    _git(root, "add", "-A")
    _git(root, "commit", "-m", "feat: work")
    _git(root, "push", "-u", "origin", "feat/2-work")
    sha = git.head_sha(root)
    fake.push("acme", "ws", "feat/2-work", sha=sha)
    fake.settle("acme", "ws", sha)
    repo.pr.open("feat/2-work", "main", "feat: work")
    from livery.forge import Protection
    from livery.forge.testing import _fake as fake_module

    fake.set_protection("acme", "ws", "main", Protection(required_approvals=1))
    repo.pr.arm(1, title="feat: work")

    def _unreadable(self: object, branch: str) -> object:
        from livery.forge import ForgeError

        raise ForgeError("admin required to read protection", status=403)

    monkeypatch.setattr(fake_module._FakeRepository, "protection", _unreadable)
    # Protection exists but cannot be read: the softer stalled
    # wording holds, a blocker is never asserted from a state that
    # could not be read.
    verdict = classify(repo, "feat/2-work", root, grace_spent=True)
    assert verdict.state == "stalled"


def _configure_rig(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[Path, FakeForge, Repository]:
    """workflow.configure against the fake through the admin seams."""
    root = _workspace(tmp_path)
    monkeypatch.setattr(
        "livery.workshop._extensions.workspace_root", lambda start=None: root
    )
    monkeypatch.chdir(root)
    fake = FakeForge()
    fake.create_repo("acme", "ws", private=True, description="t")
    fake.set_members("acme", ("alice", "bob"))
    fake.set_teams("acme", ("reviewers",))
    repo = fake.repository("acme", "ws")
    monkeypatch.setattr(
        "livery.workshop._forge_lane.admin_repository",
        lambda _root: (repo, "GITHUB_ADMIN_TOKEN"),
    )
    monkeypatch.setattr(
        "livery.workshop._forge_lane.admin_forge",
        lambda _root: (fake, "GITHUB_ADMIN_TOKEN"),
    )
    return root, fake, repo


def test_the_clock_is_reconciled_only_where_the_forge_keeps_it(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    from livery.workshop._workflow_tasks import reconcile_schedules, workflow_configure

    _root, fake, repo = _configure_rig(tmp_path, monkeypatch)
    # The decline first: a forge whose clock is in the workflow file
    # has nothing to reconcile, and the configure says so and goes on.
    real = fake.supports
    monkeypatch.setattr(
        fake, "supports", lambda c: False if c == "pipeline_schedules" else real(c)
    )
    assert reconcile_schedules(repo, fake) == [
        "  schedules: the clock is in the workflow file; nothing to reconcile"
    ]
    workflow_configure()
    out = capsys.readouterr().out
    assert "nothing to reconcile" in out and "asserted from the contract" in out
    # With the capability: one schedule per point on the clock, named
    # by the reconcile, at the point's cron, routed by the variable;
    # a second run changes nothing; a schedule the reconcile named for
    # a point no longer declared goes, and a person's stays.
    monkeypatch.setattr(fake, "supports", real)
    fake.push("acme", "ws", "main")
    repo.schedule.ensure("workshop: weekly", ref="main", cron="0 0 * * 1")
    repo.schedule.ensure("alice's audit", ref="main", cron="0 1 * * *")
    lines = reconcile_schedules(repo, fake)
    assert lines == [
        "  schedule 'workshop: scheduled': 17 4 * * * on main,"
        " FORGE_WORKFLOW=scheduled.yml",
        "  schedule 'workshop: weekly': deleted, no such point",
    ]
    listed = {schedule.description: schedule for schedule in repo.schedule.list()}
    assert set(listed) == {"workshop: scheduled", "alice's audit"}
    assert listed["workshop: scheduled"].variables == (
        ("FORGE_WORKFLOW", "scheduled.yml"),
    )
    scheduled = listed["workshop: scheduled"]
    assert reconcile_schedules(repo, fake) == [lines[0]]
    again = {schedule.description: schedule for schedule in repo.schedule.list()}
    assert again["workshop: scheduled"] == scheduled


def test_configure_refuses_unknown_owners_before_applying(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from livery.workshop._workflow_tasks import workflow_configure

    _root, fake, repo = _configure_rig(tmp_path, monkeypatch)
    fake.set_members("acme", ("alice",))  # bob is declared and unknown
    with pytest.raises(_FAILURES) as caught:
        workflow_configure()
    text = str(caught.value)
    assert "does not know" in text and "user bob" in text
    assert repo.protection("main") is None  # nothing was applied


def test_configure_degrades_the_approval_count_with_a_note(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    from livery.workshop._workflow_tasks import workflow_configure

    _root, fake, repo = _configure_rig(tmp_path, monkeypatch)
    real = fake.supports
    monkeypatch.setattr(
        fake, "supports", lambda c: False if c == "min_approvals" else real(c)
    )
    workflow_configure()
    out = capsys.readouterr().out
    assert "cannot enforce approval counts" in out
    assert "asserted from the contract" in out
    protection = repo.protection("main")
    assert protection is not None
    assert protection.required_approvals == 0  # degraded, not asserted
    assert "gate" in protection.required_contexts  # the rest applied


def test_configure_degrades_required_contexts_like_gitlab(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    from livery.workshop._workflow_tasks import workflow_configure

    _root, fake, _repo = _configure_rig(tmp_path, monkeypatch)
    monkeypatch.setattr(
        fake,
        "supports",
        lambda c: c not in ("min_approvals", "required_contexts"),
    )
    workflow_configure()  # never an uncaught Unsupported
    out = capsys.readouterr().out
    assert "cannot name required check contexts" in out
    assert "asserted from the contract" in out


def test_configure_teaches_the_ladder_on_a_refused_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from livery.forge import ForgeError
    from livery.workshop._workflow_tasks import workflow_configure

    _root, _fake, repo = _configure_rig(tmp_path, monkeypatch)

    def _refuse(config: object) -> None:
        raise ForgeError("403 admin required", status=403)

    monkeypatch.setattr(repo, "configure", _refuse)
    with pytest.raises(_FAILURES) as caught:
        workflow_configure()
    text = str(caught.value)
    assert "403 admin required" in text  # the server's words, verbatim
    assert "FORGE_ADMIN_TOKEN" in text


def test_configure_names_an_unpredicted_decline_verbatim(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from livery.forge import Unsupported
    from livery.workshop._workflow_tasks import workflow_configure

    _root, _fake, repo = _configure_rig(tmp_path, monkeypatch)

    def _decline(config: object) -> None:
        raise Unsupported("cannot store that (capability: whatever)")

    monkeypatch.setattr(repo, "configure", _decline)
    with pytest.raises(_FAILURES) as caught:
        workflow_configure()
    text = str(caught.value)
    assert "declined part of the configuration" in text
    assert "capability: whatever" in text  # verbatim, no token teaching
    assert "ADMIN_TOKEN" not in text


def _contract_root(
    tmp_path: Path,
    kind: str,
    *,
    url: str = "",
    runners: list[str] | None = None,
    floor: str = "3.11",
) -> Path:
    """A scratch workspace whose contract carries the CI facts."""
    root = tmp_path / f"contract-{kind}"
    root.mkdir(exist_ok=True)
    lines = [
        "[workspace]",
        "extensions = []",
        "",
        "[forge]",
        f'kind = "{kind}"',
        'owner = "owner"',
    ]
    if url:
        lines.append(f'url = "{url}"')
    labels = ", ".join(f'"{label}"' for label in (runners or ["ubuntu-latest"]))
    lines += ["", "[ci]", f"runners = [{labels}]", 'required-context = "gate"']
    (root / "workshop.toml").write_text("\n".join(lines) + "\n")
    (root / "pyproject.toml").write_text(
        f'[project]\nname = "scratch"\nrequires-python = ">={floor}"\n'
    )
    return root


def test_the_title_check_is_the_gate_jobs_first_entry(tmp_path: Path) -> None:
    from livery.workshop._ci_generate import generate
    from livery.workshop._points import entries_for

    # No shell has a title job: the legs start at once, and the gate
    # job checks the title first, from the event payload, before the
    # union and the verdict. Its checkout has the history the
    # comparison against origin/main needs.
    for kind in ("github", "gitea"):
        root = _contract_root(tmp_path, kind)
        gate = generate(root)[f".{kind}/workflows/ci.yml"]
        assert "release-title" not in gate and "TITLE" not in gate
        assert "${ github" not in gate
        job = gate.split("  gate:")[1].split("  deploy:")[0]
        assert "fetch-depth: 0" in job
        first = entries_for(root, "pull-request", "gate")[0]
        assert first.task == "workflow.release.check-title"


def test_governance_jobs_are_runnable_where_they_land(tmp_path: Path) -> None:
    from livery.workshop._ci_generate import generate

    github = generate(_contract_root(tmp_path, "github"))
    # GitHub folds governance into ci.yml's merge point like gitea:
    # the govern job runs on the push alone, isolated under python3 -I
    # without setup.sh, and the admin secret is mounted there and
    # nowhere else, in no other file either.
    assert ".github/workflows/governance.yml" not in github
    ci = github[".github/workflows/ci.yml"]
    gov = ci.split("  govern:")[1].split("  dispatch:")[0]
    assert "setup.sh" not in gov
    assert "python3 -I" in gov
    assert "livery.workshop._govern_entry" in gov
    assert "FORGE_ADMIN_TOKEN" in gov
    for path, content in github.items():
        assert "FORGE_ADMIN_TOKEN" not in content.replace(gov, ""), path

    gitea = generate(_contract_root(tmp_path, "gitea", runners=["host-linux"]))
    # The gitea lane folds governance into ci.yml's merge point: the
    # govern job runs on the push alone, isolated under python3 -I, and
    # the admin secret is mounted there and nowhere else.
    assert ".gitea/workflows/governance.yml" not in gitea
    ci = gitea[".gitea/workflows/ci.yml"]
    gov = ci.split("  govern:")[1]
    assert "setup.sh" not in gov
    assert "python3 -I" in gov
    assert "livery.workshop._govern_entry" in gov
    assert "FORGE_ADMIN_TOKEN" in gov
    assert "FORGE_ADMIN_TOKEN" not in ci.split("  govern:")[0]
    # act_runner host mode: no setup actions, on the configured
    # runner label.
    assert "runs-on: host-linux" in gov
    assert "setup-uv" not in gov

    gitlab = generate(_contract_root(tmp_path, "gitlab", floor="3.12"))
    # GitLab's govern job is the merge point's, like the other two
    # forges: isolated under python3 -I without setup.sh, on the uv
    # image where both python3 and uv exist.
    section = gitlab[".gitlab-ci.yml"].split("\ngovern:")[1].split("\nscheduled:")[0]
    assert "image: ghcr.io/astral-sh/uv:python3.12-bookworm" in section
    assert "setup.sh" not in section
    assert "python3 -I" in section
    assert "livery.workshop._govern_entry" in section
    assert "FORGE_ADMIN_TOKEN: $FORGE_ADMIN_TOKEN" in section
    assert "governance-apply" not in gitlab[".gitlab-ci.yml"]


def test_the_forge_doctor_names_the_ladder_and_the_owner_verdicts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from livery.workshop._doctor import forge_findings

    root = _workspace(tmp_path)
    monkeypatch.setattr(
        "livery.workshop._extensions.workspace_root", lambda start=None: root
    )
    monkeypatch.chdir(root)
    monkeypatch.delenv("GITHUB_ADMIN_TOKEN", raising=False)
    fake = FakeForge()

    def _broken(owner: str) -> tuple[str, ...]:
        raise RuntimeError("boom")

    # The check that cannot run fails open, named, and stands against
    # nobody: a forge that cannot answer is not an unknown owner.
    fake.set_members("acme", ("alice", "bob"))
    fake.set_teams("acme", ("reviewers",))
    monkeypatch.setattr(fake, "members", _broken)
    found = forge_findings(fake, root)
    assert "owners: not checked (boom)" in [f.what for f in found]
    assert all(not f.found for f in found if f.what.startswith("owners"))
    fake = FakeForge()
    fake.set_members("acme", ("alice", "bob"))
    fake.set_teams("acme", ("reviewers",))
    found = forge_findings(fake, root)
    whats = [f.what for f in found]
    assert (
        "admin ladder: FORGE_ADMIN_TOKEN unset (everyday token is the fallback)"
        in whats
    )
    assert "owners: every declared owner exists on the forge" in whats
    assert not any(f.found for f in found)
    # An unknown owner stands, with its fix; the ladder names the set token.
    monkeypatch.setenv("FORGE_ADMIN_TOKEN", "x")
    fake.set_members("acme", ("alice",))  # bob becomes unknown
    found = forge_findings(fake, root)
    assert "admin ladder: FORGE_ADMIN_TOKEN set" in [f.what for f in found]
    standing = [f for f in found if f.found]
    assert [f.what for f in standing] == ["owners"]
    assert standing[0].found.startswith("unknown user bob")
    assert "drop it from the contract" in standing[0].fix and standing[0].repair is None


def test_the_entry_step_carries_declared_keys_as_vars_never_secrets(
    tmp_path: Path,
) -> None:
    # Non-secret Actions variables ride the entry step's environment
    # (vars.*), never CI secrets (secrets.*): declaring a key name in
    # committed .repo.env can never pull a secret into pull_request jobs.
    from livery.workshop._ci_generate import generate

    root = _contract_root(tmp_path, "gitea", runners=["host-linux"])
    (root / ".repo.env").write_text(
        "PYTHON_PUBLISH_INDEX=https://forge/api/packages/o/pypi\n"
        "PYTHON_REGISTRY_URL=https://forge/api/packages/o/pypi/simple\n"
        "FORGE_ADMIN_TOKEN=\n"
    )
    files = generate(root)
    release = files[".gitea/workflows/release.yml"]
    entry = release.index("- name: Enter the workspace")
    run = release.index("run: bash setup.sh github", entry)
    step = release[entry:run]
    assert "RUNG_PYTHON_PUBLISH_INDEX: ${{ vars.PYTHON_PUBLISH_INDEX }}" in step
    assert "RUNG_PYTHON_REGISTRY_URL: ${{ vars.PYTHON_REGISTRY_URL }}" in step
    assert "RUNG_FORGE_ADMIN_TOKEN: ${{ vars.FORGE_ADMIN_TOKEN }}" in step
    assert "${{ secrets.PYTHON_PUBLISH_INDEX }}" not in step
    assert "${{ secrets.PYTHON_REGISTRY_URL }}" not in step
    assert "${{ secrets.FORGE_ADMIN_TOKEN }}" not in step
    for content in files.values():
        assert "Environment rung" not in content
        assert 'if [ -n "$RUNG_' not in content
        assert "WORKSHOP_SHARED_ENV_FILE" not in content
        # The whole-store dump would hand every job the lot.
        assert "toJSON(secrets)" not in content
    # Even with FORGE_ADMIN_TOKEN= in .repo.env, secrets.FORGE_ADMIN_TOKEN
    # never leaks into release.yml or check jobs.
    assert "${{ secrets.FORGE_ADMIN_TOKEN }}" not in release


def test_no_secret_rides_the_entry_without_declared_keys(tmp_path: Path) -> None:
    from livery.workshop._ci_generate import generate

    root = _contract_root(tmp_path, "github")
    for content in generate(root).values():
        assert "RUNG_" not in content


def test_privileged_jobs_use_default_and_overridden_environments_without_extra_oidc(
    tmp_path: Path,
) -> None:
    from livery.workshop._ci_generate import generate
    from livery.workshop._workflow_tasks import contract_config

    root = _contract_root(tmp_path, "github")
    files = generate(root)
    govern_block = files[".github/workflows/ci.yml"].split("\n  govern:\n", 1)[1]
    assert "    environment: govern\n" in govern_block
    assert "id-token: write" not in govern_block

    scheduled_block = (
        files[".github/workflows/scheduled.yml"]
        .split("\n  scheduled:\n", 1)[1]
        .split("\n  suite:\n", 1)[0]
    )
    assert "    environment: automation\n" in scheduled_block
    assert "id-token: write" not in scheduled_block

    release_block = files[".github/workflows/release.yml"]
    assert "    environment: pypi\n" in release_block
    assert "      id-token: write\n" in release_block

    cfg = contract_config(root)
    assert cfg.environments is not None
    assert [(e.name, e.protected_branches_only) for e in cfg.environments] == [
        ("govern", True),
        ("automation", True),
        ("pypi", True),
    ]

    # Custom overrides under [ci.environments] flow into both YAML and configure.
    (root / "workshop.toml").write_text(
        (root / "workshop.toml").read_text()
        + '\n[ci.environments]\ngovern = "sec-admin"\nautomation = "sec-automation"\n'
        'pypi = "sec-pypi"\n'
    )
    files = generate(root)
    assert "    environment: sec-admin\n" in files[".github/workflows/ci.yml"]
    assert (
        "    environment: sec-automation\n" in files[".github/workflows/scheduled.yml"]
    )
    assert "    environment: sec-pypi\n" in files[".github/workflows/release.yml"]
    cfg = contract_config(root)
    assert cfg.environments is not None
    assert [e.name for e in cfg.environments] == [
        "sec-admin",
        "sec-automation",
        "sec-pypi",
    ]


def test_release_workflow_verifies_ref_ancestry_before_entering_workspace(
    tmp_path: Path,
) -> None:
    from livery.workshop._ci_generate import generate

    root = _contract_root(tmp_path, "github")
    release = generate(root)[".github/workflows/release.yml"]
    checkout = release.index("actions/checkout")
    verify = release.index("- name: Verify ref is on default branch")
    enter = release.index("- name: Enter the workspace")
    assert checkout < verify < enter
    assert "TARGET_REF: ${{ inputs.ref }}" in release
    assert "git merge-base --is-ancestor HEAD FETCH_HEAD" in release

    # GitLab verifies ancestry before checking out the dispatched ref too.
    gitlab_root = _contract_root(tmp_path, "gitlab")
    gitlab_ci = generate(gitlab_root)[".gitlab-ci.yml"]
    gl_verify = gitlab_ci.index('git merge-base --is-ancestor "$ref" HEAD')
    gl_checkout = gitlab_ci.index('git checkout --quiet "$ref"')
    assert gl_verify < gl_checkout

    # Execute the exact ancestry check command against a real git repo:
    # a commit on main passes; an unmerged feature-branch commit fails exit 1.
    bare = tmp_path / "origin.git"
    work = tmp_path / "work"
    subprocess.run(
        ["git", "init", "--bare", str(bare)], check=True, capture_output=True
    )
    subprocess.run(
        ["git", "clone", str(bare), str(work)], check=True, capture_output=True
    )
    _git(work, "config", "user.name", "Test")
    _git(work, "config", "user.email", "test@example.com")
    _git(work, "checkout", "-b", "main")
    (work / "a.txt").write_text("v1\n")
    _git(work, "add", "a.txt")
    _git(work, "commit", "-m", "init")
    main_v1 = _git(work, "rev-parse", "HEAD").strip()
    (work / "a.txt").write_text("v2\n")
    _git(work, "commit", "-am", "v2")
    _git(work, "push", "-u", "origin", "main")

    _git(work, "checkout", "-b", "evil-branch", main_v1)
    (work / "evil.txt").write_text("evil\n")
    _git(work, "add", "evil.txt")
    _git(work, "commit", "-m", "evil")
    evil_sha = _git(work, "rev-parse", "HEAD").strip()
    _git(work, "push", "origin", "evil-branch")

    cmd = (
        'git fetch --no-tags origin "${GITHUB_REF_NAME:-main}" && '
        "git merge-base --is-ancestor HEAD FETCH_HEAD || "
        '(echo "refused: $TARGET_REF is not an ancestor of '
        '${GITHUB_REF_NAME:-main}" >&2; exit 1)'
    )
    # Non-ancestor feature branch commit must be refused.
    import os
    import shutil

    bash = shutil.which("bash")
    assert bash is not None
    _git(work, "checkout", "--detach", evil_sha)
    bad = subprocess.run(
        [bash, "-c", cmd],
        cwd=work,
        env={
            **os.environ,
            "GITHUB_REF_NAME": "main",
            "TARGET_REF": evil_sha,
        },
        capture_output=True,
        text=True,
    )
    assert bad.returncode == 1
    assert "refused:" in bad.stderr

    # Ancestor commit on main must pass.
    _git(work, "checkout", "--detach", main_v1)
    good = subprocess.run(
        [bash, "-c", cmd],
        cwd=work,
        env={
            **os.environ,
            "GITHUB_REF_NAME": "main",
            "TARGET_REF": main_v1,
        },
        capture_output=True,
        text=True,
    )
    assert good.returncode == 0


def test_every_action_a_rendered_file_uses_is_pinned_to_a_commit(
    tmp_path: Path,
) -> None:
    # A tag moves; a commit does not. Both forges' files name a
    # commit with its version beside it, from the one pin table.
    import re

    from livery.workshop._ci_generate import ACTIONS, generate

    pinned = re.compile(
        r"\s+(- )?uses: ([\w.-]+/[\w.-]+@[0-9a-f]{40} # v\d+\.\d+\.\d+)"
    )
    for kind in ("github", "gitea"):
        root = _contract_root(tmp_path, kind, runners=["host-linux"])
        used: set[str] = set()
        for path, content in generate(root).items():
            for line in content.splitlines():
                if "uses:" in line:
                    match = pinned.fullmatch(line)
                    assert match, f"{kind} {path}: {line.strip()}"
                    used.add(match.group(2))
        # Every pin a file names is the forge's own table's, and the
        # checkout, which every job starts with, is among them.
        assert used <= set(ACTIONS[kind].values()), (kind, used)
        assert ACTIONS[kind]["checkout"] in used


def test_ambient_tokens_mount_as_forge_token(tmp_path: Path) -> None:
    from livery.workshop._ci_generate import generate

    # The wave's forge reads ride the repository's token where there
    # is one and the ambient job token otherwise, on both forges.
    for kind in ("github", "gitea"):
        release = generate(_contract_root(tmp_path, kind))[
            f".{kind}/workflows/release.yml"
        ]
        credential = "FORGE_TOKEN: ${{ secrets.FORGE_TOKEN || secrets.GITHUB_TOKEN }}"
        assert credential in release


def test_a_lagging_pr_head_stays_in_flight(
    seeds: Seeds, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Right after a push the forge's pull request read can still
    # report the previous head; a verdict on that head judges the
    # commit the push replaced (it once reported a fresh fix red
    # from the stale run, and a fresh red green).
    from livery.workshop._verdict import classify

    root = _reconcile_rig(seeds)
    monkeypatch.setattr(
        "livery.workshop._extensions.workspace_root", lambda start=None: root
    )
    monkeypatch.chdir(root)
    fake = FakeForge()
    fake.create_repo("acme", "ws", private=True, description="t")
    repo = fake.repository("acme", "ws")
    _git(root, "checkout", "-b", "feat/1-work")
    (root / "work.txt").write_text("w\n")
    _git(root, "add", "-A")
    _git(root, "commit", "-m", "feat: work")
    _git(root, "push", "-u", "origin", "feat/1-work")
    old_sha = git.head_sha(root)
    fake.push("acme", "ws", "feat/1-work", sha=old_sha)
    fake.settle("acme", "ws", old_sha)
    repo.pr.open("feat/1-work", "main", "feat: work")
    # The fix lands locally and pushes; the fake (like a lagging
    # forge) still reports the old head.
    (root / "work.txt").write_text("w2\n")
    _git(root, "commit", "-am", "fix: the fix")
    _git(root, "push", "origin", "feat/1-work")
    new_sha = git.head_sha(root)
    verdict = classify(repo, "feat/1-work", root, grace_spent=True)
    assert verdict.state == "in-flight"
    assert old_sha[:10] in verdict.detail
    assert new_sha[:10] in verdict.detail
    # The forge catches up green: the verdict moves on.
    fake.push("acme", "ws", "feat/1-work", sha=new_sha)
    fake.settle("acme", "ws", new_sha)
    verdict = classify(repo, "feat/1-work", root, grace_spent=True)
    assert verdict.state == "disarmed"
    # From another checkout (a watcher not on the branch) the guard
    # never engages: the forge's head is the only truth in reach.
    _git(root, "checkout", "main")
    verdict = classify(repo, "feat/1-work", root, grace_spent=True)
    assert verdict.state == "disarmed"


def test_a_disarmed_behind_pr_teaches_integrate(
    seeds: Seeds, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Without the behind arm, the parked answer said "merge it" while
    # the merge verb refused behindness, and the two pointed at each
    # other with no exit.
    from livery.workshop._verdict import classify

    root = _reconcile_rig(seeds)
    monkeypatch.setattr(
        "livery.workshop._extensions.workspace_root", lambda start=None: root
    )
    monkeypatch.chdir(root)
    fake = FakeForge()
    fake.create_repo("acme", "ws", private=True, description="t")
    repo = fake.repository("acme", "ws")
    _git(root, "checkout", "-b", "feat/1-work")
    (root / "work.txt").write_text("w\n")
    _git(root, "add", "-A")
    _git(root, "commit", "-m", "feat: work")
    _git(root, "push", "-u", "origin", "feat/1-work")
    sha = git.head_sha(root)
    fake.push("acme", "ws", "feat/1-work", sha=sha)
    fake.settle("acme", "ws", sha)
    repo.pr.open("feat/1-work", "main", "feat: work")
    verdict = classify(repo, "feat/1-work", root, grace_spent=True)
    assert verdict.state == "disarmed"
    assert "submit --armed" in verdict.detail
    # Main advances; the parked answer now teaches the way out.
    other = tmp_path / "advance"
    _git(tmp_path, "clone", str(tmp_path / "origin.git"), "advance")
    _git(other, "config", "user.email", "t@l")
    _git(other, "config", "user.name", "T")
    (other / "ahead.txt").write_text("a\n")
    _git(other, "add", "-A")
    _git(other, "commit", "-m", "feat: main moves")
    _git(other, "push", "origin", "main")
    verdict = classify(repo, "feat/1-work", root, grace_spent=True)
    assert verdict.state == "disarmed"
    assert "behind" in verdict.detail
    assert "integrate" in verdict.detail


def test_the_reconcile_spawns_the_runner_by_a_module_that_resolves(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import importlib.util
    from types import SimpleNamespace

    import livery.footman as footman
    from livery.workshop import _workflow_tasks

    # The spawn runs at the workspace root, so the test brings one: the
    # wheel's isolated release leg runs the suite outside any workspace.
    (tmp_path / "workshop.toml").write_text("[workspace]\nextensions = []\n")
    monkeypatch.chdir(tmp_path)
    spawned: list[list[str]] = []

    def _run(argv: list[str], **_: object) -> SimpleNamespace:
        spawned.append(list(argv))
        return SimpleNamespace(code=0, stdout="", stderr="")

    monkeypatch.setattr(footman, "run", _run)
    _workflow_tasks._spawn_configure()
    (argv,) = spawned
    assert argv[1:2] == ["-m"]
    assert importlib.util.find_spec(argv[2]) is not None, argv
    assert argv[3:] == ["workflow.configure"]


def test_adding_isolated_job_for_editable_package_guards_closure_in_codeowners(
    tmp_path: Path,
) -> None:
    from livery.forge import ConcurrencySpec, WorkflowRunFilter
    from livery.workshop import _points
    from livery.workshop._ci_generate import generate

    root = tmp_path / "ws"
    for name in ("helper", "queue", "unrelated"):
        (root / "packages" / name).mkdir(parents=True)
    (root / "packages" / "queue" / "src" / "demo_queue").mkdir(parents=True)
    (root / "packages" / "queue" / "src" / "demo_queue" / "_entry.py").write_text(
        "print('tick')\n", encoding="utf-8"
    )
    (root / "workshop.toml").write_text(
        "[workspace]\nextensions = []\n\n"
        '[forge]\nkind = "github"\nowner = "acme"\n\n'
        '[ci]\nrunners = ["ubuntu-latest"]\npython-versions = ["3.13"]\n\n'
        '[owners]\nusers = ["alice"]\napprovals = 2\n',
        encoding="utf-8",
    )
    (root / "pyproject.toml").write_text(
        '[project]\nname = "demo"\nrequires-python = ">=3.11"\n', encoding="utf-8"
    )
    (root / "packages" / "helper" / "workshop.toml").write_text(
        'extensions = ["python"]\nname = "demo-helper"\n', encoding="utf-8"
    )
    (root / "packages" / "helper" / "pyproject.toml").write_text(
        '[project]\nname = "demo-helper"\nversion = "0.1.0"\n', encoding="utf-8"
    )
    (root / "packages" / "queue" / "workshop.toml").write_text(
        'extensions = ["python"]\nname = "demo-queue"\n\n'
        '[[depends]]\npath = "packages/helper"\nkind = "runtime"\nfloor = "0.1.0"\n\n'
        '[owners]\nusers = ["bob"]\n',
        encoding="utf-8",
    )
    (root / "packages" / "queue" / "pyproject.toml").write_text(
        '[project]\nname = "demo-queue"\nversion = "0.1.0"\n', encoding="utf-8"
    )
    (root / "packages" / "unrelated" / "workshop.toml").write_text(
        'extensions = ["python"]\nname = "demo-unrelated"\n\n'
        '[owners]\nusers = ["bob"]\n',
        encoding="utf-8",
    )
    (root / "packages" / "unrelated" / "pyproject.toml").write_text(
        '[project]\nname = "demo-unrelated"\nversion = "0.1.0"\n', encoding="utf-8"
    )
    # Consumer-style uv.lock: livery-workshop external, demo-queue/helper editable.
    (root / "uv.lock").write_text(
        "version = 1\n\n"
        "[[package]]\n"
        'name = "livery-workshop"\n'
        'version = "0.12.0"\n'
        'source = { registry = "https://pypi.org/simple" }\n\n'
        "[[package]]\n"
        'name = "demo-helper"\n'
        'version = "0.1.0"\n'
        'source = { editable = "packages/helper" }\n\n'
        "[[package]]\n"
        'name = "demo-queue"\n'
        'version = "0.1.0"\n'
        'source = { editable = "packages/queue" }\n'
        'dependencies = [{ name = "demo-helper" }]\n\n'
        "[[package]]\n"
        'name = "demo-unrelated"\n'
        'version = "0.1.0"\n'
        'source = { editable = "packages/unrelated" }\n',
        encoding="utf-8",
    )

    # Before adding the isolated job, none of the consumer packages are privileged.
    before = privileged_paths(root)
    assert "/packages/queue/" not in before
    assert "/packages/helper/" not in before
    assert "/packages/unrelated/" not in before

    state = _points.snapshot()
    try:
        _points.contribute_trigger(
            _points.Point(
                "queue",
                "queue.yml",
                ("push", "pull_request_target", "workflow_run"),
                trust="trusted",
                pull_request_types=("labeled",),
                workflow_run=WorkflowRunFilter(workflows=("ci",), types=("completed",)),
                concurrency=ConcurrencySpec(
                    group="merge-queue", cancel_in_progress=False
                ),
            ),
            extension="queue",
        )
        _points.contribute_job(
            "queue",
            _points.Job(
                "queue",
                access="write",
                environment="automation",
                isolated="demo_queue._entry",
            ),
            extension="queue",
        )

        # Adding the isolated job automatically adds demo-queue and its transitive
        # editable dependency demo-helper to privileged_paths and CODEOWNERS.
        after = privileged_paths(root)
        assert "/packages/helper/" in after
        assert "/packages/queue/" in after
        assert "/packages/unrelated/" not in after

        for kind in ("github", "gitea"):
            (root / "workshop.toml").write_text(
                f'[workspace]\nextensions = []\n\n[forge]\nkind = "{kind}"\n'
                'owner = "acme"\n\n'
                '[ci]\nrunners = ["ubuntu-latest"]\npython-versions = ["3.13"]\n\n'
                '[owners]\nusers = ["alice"]\napprovals = 2\n',
                encoding="utf-8",
            )
            rendered_co = codeowners_file(root)
            assert rendered_co is not None
            lines = rendered_co.content.splitlines()
            assert "/packages/helper/ @alice" in lines
            assert lines.index("/packages/queue/ @bob") < lines.index(
                "/packages/queue/ @alice"
            )
            assert "/packages/unrelated/ @alice" not in lines

        # Rendered workflow uses a single-line static uv run --isolated command.
        (root / "workshop.toml").write_text(
            '[workspace]\nextensions = []\n\n[forge]\nkind = "github"\n'
            'owner = "acme"\n\n'
            '[ci]\nrunners = ["ubuntu-latest"]\npython-versions = ["3.13"]\n\n'
            '[owners]\nusers = ["alice"]\napprovals = 2\n',
            encoding="utf-8",
        )
        files = generate(root)
        queue_yml = files[".github/workflows/queue.yml"]
        assert "tomllib" not in queue_yml
        assert (
            "uv run --isolated --no-project --with ./packages/helper"
            " --with ./packages/queue -- python3 -I -m demo_queue._entry"
        ) in queue_yml
        assert "./packages/unrelated" not in queue_yml

        # On GitLab, the governance guard renders both in [governance][2].
        (root / "workshop.toml").write_text(
            '[workspace]\nextensions = []\n\n[forge]\nkind = "gitlab"\n'
            'owner = "acme"\n\n'
            '[ci]\nrunners = ["ubuntu-latest"]\npython-versions = ["3.13"]\n\n'
            '[owners]\nusers = ["alice"]\napprovals = 2\n',
            encoding="utf-8",
        )
        gl_co = codeowners_file(root)
        assert gl_co is not None
        gl_lines = gl_co.content.splitlines()
        gov_idx = gl_lines.index("[governance][2]")
        assert gl_lines.index("/packages/helper/ @alice") > gov_idx
        assert gl_lines.index("/packages/queue/ @alice") > gov_idx
    finally:
        _points.restore(state)


def test_parse_governance_refuses_malformed_and_conflicting_contributions() -> None:
    from livery.workshop._governance import (
        DeclaredFeatures,
        DeclaredLabel,
        GovernanceContribution,
        merge_governance_contributions,
        parse_governance,
    )

    with pytest.raises(ValueError, match="non-empty string 'name'"):
        parse_governance({"labels": [{"name": "", "color": "0e8a16"}]})
    with pytest.raises(ValueError, match="6-character hex 'color'"):
        parse_governance({"labels": [{"name": "ci:queued", "color": "#0e8a16"}]})
    with pytest.raises(ValueError, match="non-negative integer"):
        parse_governance({"protection": {"min-approvals": True}})
    with pytest.raises(ValueError, match="non-negative integer"):
        parse_governance({"protection": {"min-approvals": -1}})
    with pytest.raises(ValueError, match="must be a boolean"):
        parse_governance({"features": {"issues": "yes"}})

    a = GovernanceContribution(
        labels=(DeclaredLabel(name="ci:queued", color="0e8a16"),),
        features=DeclaredFeatures(issues=True),
    )
    b = GovernanceContribution(
        labels=(DeclaredLabel(name="ci:queued", color="ff0000"),),
    )
    with pytest.raises(ValueError, match="conflicting governance label"):
        merge_governance_contributions([a, b])

    c = GovernanceContribution(features=DeclaredFeatures(issues=False))
    with pytest.raises(ValueError, match="conflicting governance contributions"):
        merge_governance_contributions([a, c])


def test_static_extension_governance_manifest_drift_retirement_and_contract_config(
    tmp_path: Path,
) -> None:
    from livery.workshop._governance import (
        GOVERNANCE_MANIFEST,
        DeclaredFeatures,
        DeclaredLabel,
        DeclaredProtection,
        GovernanceContribution,
        extension_governance,
        governance_manifest_file,
        merge_repo_config,
        read_governance_manifest,
        render_governance_manifest,
    )
    from livery.workshop._templates import apply_generated, project_drift
    from livery.workshop._workflow_tasks import contract_config

    root = tmp_path / "ws"
    root.mkdir()
    (root / "pyproject.toml").write_text(
        '[project]\nname = "demo"\nrequires-python = ">=3.11"\n',
        encoding="utf-8",
    )
    (root / "workshop.toml").write_text(
        '[workspace]\nextensions = ["queue"]\n\n'
        '[forge]\nkind = "github"\nowner = "acme"\n\n'
        '[ci]\nrunners = ["ubuntu-latest"]\n',
        encoding="utf-8",
    )

    manifest = governance_manifest_file(root)
    assert manifest is not None
    assert 'name = "ci:queued"' in manifest
    assert 'name-from = "queue.label"' in manifest

    # apply_generated writes .workshop-governance.toml and drift clears.
    changed = apply_generated(root)
    assert GOVERNANCE_MANIFEST in changed
    assert (root / GOVERNANCE_MANIFEST).is_file()
    assert project_drift(root) == []

    # contract_config merges queue's ci:queued label alongside ci:every-runner.
    cfg = contract_config(root)
    label_names = [label.name for label in (cfg.labels or ())]
    assert "ci:every-runner" in label_names
    assert "ci:queued" in label_names

    # Overriding [queue] label resolves statically via name-from.
    (root / "workshop.toml").write_text(
        (root / "workshop.toml").read_text(encoding="utf-8")
        + '\n[queue]\nlabel = "merge:ready"\n',
        encoding="utf-8",
    )
    custom_cfg = contract_config(root)
    custom_names = [label.name for label in (custom_cfg.labels or ())]
    assert "merge:ready" in custom_names
    assert "ci:queued" not in custom_names

    # Editing .workshop-governance.toml surfaces as drift.
    (root / GOVERNANCE_MANIFEST).write_text("[governance]\n", encoding="utf-8")
    assert any(GOVERNANCE_MANIFEST in line for line in project_drift(root))

    # Removing queue retires .workshop-governance.toml cleanly.
    (root / "workshop.toml").write_text(
        "[workspace]\nextensions = []\n\n"
        '[forge]\nkind = "github"\nowner = "acme"\n\n'
        '[ci]\nrunners = ["ubuntu-latest"]\n',
        encoding="utf-8",
    )
    assert any("retired" in line for line in project_drift(root))
    retired = apply_generated(root)
    assert f"{GOVERNANCE_MANIFEST} (retired)" in retired
    assert not (root / GOVERNANCE_MANIFEST).is_file()

    # Round-trip protection (including strict) and features (issues) through TOML.
    rich = GovernanceContribution(
        labels=(DeclaredLabel(name="triage", color="abcdef", description="triage"),),
        protection=DeclaredProtection(
            required_contexts=("extra-check",),
            min_approvals=2,
            require_codeowner_review=True,
            dismiss_stale_reviews=True,
            require_pipeline_success=True,
            strict=True,
        ),
        features=DeclaredFeatures(issues=True),
        protected_tag_patterns=("v*",),
    )
    rendered = render_governance_manifest(rich)
    assert rendered is not None
    (root / GOVERNANCE_MANIFEST).write_text(rendered, encoding="utf-8")
    loaded = read_governance_manifest(root)
    assert loaded == rich
    assert extension_governance(root).protection.strict is True
    assert extension_governance(root).features.issues is True

    merged = merge_repo_config(
        RepoConfig(required_contexts=("gate",), min_approvals=1),
        rich,
        forge_kind="github",
    )
    assert merged.required_contexts == ("gate", "extra-check")
    assert merged.min_approvals == 2
    assert merged.require_codeowner_review is True
    assert merged.dismiss_stale_reviews is True
    assert merged.require_pipeline_success is True
    assert merged.protected_tag_patterns == ("v*",)
    assert merged.labels is not None and merged.labels[0].name == "triage"
