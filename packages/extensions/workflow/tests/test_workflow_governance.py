"""Governance in the workshop: refusals and ladders first."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from livery import git
from livery.footman import Failed
from livery.forge.testing import FakeForge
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


def _contract(clone: Path) -> None:
    """The workspace contract the reconcile verbs read, and a file to move."""
    (clone / "workshop.toml").write_text(
        '[workspace]\nextensions = ["workflow"]\n\n'
        '[forge]\nkind = "github"\nowner = "acme"\n'
    )
    (clone / "seed.txt").write_text("s\n")


def _build(base: Path) -> None:
    pushed(base, clone="clone", fill=_contract)


def _reconcile_rig(seeds: Seeds) -> Path:
    """The clone whose contract names a forge, copied for this test."""
    clone = seeds("contract-workflow", _build) / "clone"
    return clone


def test_the_reconcile_is_silent_when_provably_unneeded(
    seeds: Seeds, monkeypatch: pytest.MonkeyPatch
) -> None:
    from livery.extensions.workflow import _workflow_tasks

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

    from livery.extensions.workflow import _workflow_tasks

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
    from livery.extensions.workflow._release_driver import workflow_release_check_title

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
    from livery.workshop import release_manifest_path

    manifest_file = root / release_manifest_path(("core",))
    manifest_file.parent.mkdir(parents=True, exist_ok=True)
    manifest_file.write_text(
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
    from livery.extensions.workflow._verdict import classify
    from livery.forge import Protection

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
    from livery.extensions.workflow._verdict import classify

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


def _contract_root(
    tmp_path: Path,
    kind: str,
    *,
    url: str = "",
    runners: list[str] | None = None,
    floor: str = "3.11",
) -> Path:
    """A scratch workspace whose contract carries the CI facts and lists workflow."""
    root = tmp_path / f"contract-{kind}"
    root.mkdir(exist_ok=True)
    lines = [
        "[workspace]",
        'extensions = ["workflow"]',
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
    from livery.workshop._extensions import declaration, register_jobs
    from livery.workshop._triggers import entries_for
    from workshop_docs_declared import jobs_restored

    # No shell has a title job: the legs start at once, and the gate
    # job checks the title first, from the event payload, before the
    # union and the verdict. Its checkout has the history the
    # comparison against origin/main needs.
    found = declaration("workflow")
    assert found is not None
    with jobs_restored():
        register_jobs("workflow", found.additions.jobs)
        for kind in ("github", "gitea"):
            root = _contract_root(tmp_path, kind)
            gate = generate(root)[f".{kind}/workflows/ci.yml"]
            assert "release-title" not in gate and "TITLE" not in gate
            assert "${ github" not in gate
            job = gate.split("  gate:")[1].split("  deploy:")[0]
            assert "fetch-depth: 0" in job
            tasks = [entry.task for entry in entries_for(root, "pull-request", "gate")]
            assert "workflow.release.check-title" in tasks
            assert tasks.index("workflow.release.check-title") < tasks.index(
                "ci.verdict"
            )


def test_a_lagging_pr_head_stays_in_flight(
    seeds: Seeds, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Right after a push the forge's pull request read can still
    # report the previous head; a verdict on that head judges the
    # commit the push replaced (it once reported a fresh fix red
    # from the stale run, and a fresh red green).
    from livery.extensions.workflow._verdict import classify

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
    from livery.extensions.workflow._verdict import classify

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
    assert "rebase --merge" in verdict.detail


def test_the_reconcile_spawns_the_runner_by_a_module_that_resolves(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import importlib.util
    from types import SimpleNamespace

    import livery.footman as footman
    from livery.extensions.workflow import _workflow_tasks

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


def test_workflow_secret_delete_delegates_to_remove_secret(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from livery.extensions.workflow import _workflow_tasks

    (tmp_path / "workshop.toml").write_text("[workspace]\nextensions = []\n")
    monkeypatch.setattr(_workflow_tasks, "_root", lambda: tmp_path)
    calls: list[tuple[Path, str, str, bool]] = []

    def _fake_remove(
        root: Path,
        name: str,
        *,
        environment: str = "",
        repo_scope: bool = False,
    ) -> str:
        calls.append((root, name, environment, repo_scope))
        return f"{name}: deleted from repository scope"

    monkeypatch.setattr(_workflow_tasks, "remove_secret", _fake_remove)
    _workflow_tasks.workflow_secret_delete("PYPI_TOKEN", repo=True)
    assert calls == [(tmp_path, "PYPI_TOKEN", "", True)]
    assert "PYPI_TOKEN: deleted from repository scope" in capsys.readouterr().out


def test_workflow_secret_set_passes_repo_flag(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from livery.extensions.workflow import _workflow_tasks

    (tmp_path / "workshop.toml").write_text("[workspace]\nextensions = []\n")
    monkeypatch.setattr(_workflow_tasks, "_root", lambda: tmp_path)
    calls: list[tuple[Path, str, str, str, bool]] = []

    def _fake_place(
        root: Path,
        name: str,
        value: str,
        *,
        environment: str = "",
        repo_scope: bool = False,
    ) -> str:
        calls.append((root, name, value, environment, repo_scope))
        return f"{name}: stored at repository scope"

    monkeypatch.setattr(_workflow_tasks, "place_secret", _fake_place)
    monkeypatch.setenv("FORGE_TOKEN", "secret-val")
    _workflow_tasks.workflow_secret_set("FORGE_TOKEN", from_env=True, repo=True)
    assert calls == [(tmp_path, "FORGE_TOKEN", "secret-val", "", True)]
    assert "FORGE_TOKEN: stored at repository scope" in capsys.readouterr().out
