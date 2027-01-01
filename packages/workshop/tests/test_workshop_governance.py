"""Governance in the workshop: refusals and ladders first."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path
from typing import Any

import pytest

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
        f'[workspace]\n\n[forge]\nkind = "github"\nowner = "acme"\n\n'
        f'[ci]\nrequired-context = "gate"\n\n{owner_block}'
    )
    (root / "packages" / "core" / "workshop.toml").write_text(
        'name = "livery-core"\n\n[owners]\nusers = ["bob"]\n'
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


def test_identical_privileged_package_owner_is_deduplicated_while_distinct_stays(
    tmp_path: Path,
) -> None:
    """Privileged package entries matching root [owners] appear once in governance."""
    root = tmp_path / "selfhost"
    for name in ("workshop", "forge"):
        (root / "packages" / name).mkdir(parents=True)
    (root / "workshop.toml").write_text(
        '[workspace]\n\n[forge]\nkind = "github"\nowner = "acme"\n\n'
        '[owners]\nusers = ["alice"]\napprovals = 2\n'
    )
    # Identical owners + approvals -> deduplicated to the # governance entry alone.
    (root / "packages" / "workshop" / "workshop.toml").write_text(
        'name = "livery-workshop"\n\n'
        '[owners]\nusers = ["alice"]\napprovals = 2\n\n'
        '[[depends]]\npath = "packages/forge"\nkind = "runtime"\nfloor = "0.1.0"\n'
    )
    (root / "packages" / "workshop" / "pyproject.toml").write_text(
        '[project]\nname = "livery-workshop"\nversion = "0.1.0"\n'
        'dependencies = ["livery-forge>=0.1.0"]\n'
    )
    # Distinct owners on a privileged dependency -> both package and governance stay.
    (root / "packages" / "forge" / "workshop.toml").write_text(
        'name = "livery-forge"\n\n[owners]\nusers = ["bob"]\napprovals = 1\n'
    )
    (root / "packages" / "forge" / "pyproject.toml").write_text(
        '[project]\nname = "livery-forge"\nversion = "0.1.0"\n'
    )
    entries = governance_entries(root)
    workshop_entries = [e for e in entries if e.path == "/packages/workshop/"]
    assert len(workshop_entries) == 1
    assert workshop_entries[0].section == "governance"
    assert workshop_entries[0].owners == ("alice",)
    forge_entries = [e for e in entries if e.path == "/packages/forge/"]
    assert [(e.section, e.owners, e.min_approvals) for e in forge_entries] == [
        ("", ("bob",), 1),
        ("governance", ("alice",), 2),
    ]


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
        'name = "livery-strongroom"\n'
    )
    (root / "packages" / "strongroom" / "pyproject.toml").write_text(
        '[project]\nname = "livery-strongroom"\nversion = "0.1.0"\n'
    )
    (root / "packages" / "forge" / "workshop.toml").write_text(
        'name = "livery-forge"\n\n'
        '[[depends]]\npath = "packages/strongroom"\nkind = "runtime"\nfloor = "0.1.0"\n'
    )
    (root / "packages" / "forge" / "pyproject.toml").write_text(
        '[project]\nname = "livery-forge"\nversion = "0.1.0"\n'
    )
    (root / "packages" / "workshop" / "workshop.toml").write_text(
        'name = "livery-workshop"\n\n'
        '[[depends]]\npath = "packages/forge"\nkind = "runtime"\nfloor = "0.1.0"\n\n'
        '[owners]\nusers = ["bob"]\n'
    )
    (root / "packages" / "workshop" / "pyproject.toml").write_text(
        '[project]\nname = "livery-workshop"\nversion = "0.1.0"\n'
    )
    (root / "packages" / "app" / "workshop.toml").write_text(
        'name = "livery-app"\n\n[owners]\nusers = ["bob"]\n'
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
            'name = "livery-core"\n\n[owners]\nusers = ["bob"]\napprovals = 1\n'
        )
        with_one = codeowners_file(root)
        (root / "packages" / "core" / "workshop.toml").write_text(
            'name = "livery-core"\n\n[owners]\nusers = ["bob"]\napprovals = 0\n'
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
    from livery.workshop._governance import assert_configuration, reconcile_schedules

    root, fake, repo = _configure_rig(tmp_path, monkeypatch)
    # The decline first: a forge whose clock is in the workflow file
    # has nothing to reconcile, and the configure says so and goes on.
    real = fake.supports
    monkeypatch.setattr(
        fake, "supports", lambda c: False if c == "pipeline_schedules" else real(c)
    )
    assert reconcile_schedules(repo, fake) == [
        "  schedules: the clock is in the workflow file; nothing to reconcile"
    ]
    assert_configuration(root)
    out = capsys.readouterr().out
    assert "nothing to reconcile" in out and "asserted from the contract" in out
    # With the capability: one schedule per point on the clock, named
    # by the reconcile, at the point's cron, routed by the variable;
    # a second run changes nothing; a schedule the reconcile named for
    # a trigger no longer declared goes, and a person's stays.
    monkeypatch.setattr(fake, "supports", real)
    fake.push("acme", "ws", "main")
    repo.schedule.ensure("workshop: weekly", ref="main", cron="0 0 * * 1")
    repo.schedule.ensure("alice's audit", ref="main", cron="0 1 * * *")
    lines = reconcile_schedules(repo, fake)
    assert lines == [
        "  schedule 'workshop: audit': 28 2 * * * on main, workflow=audit.yml",
        (
            "  schedule 'workshop: maintenance': 32 5 * * * on main,"
            " workflow=maintenance.yml"
        ),
        "  schedule 'workshop: weekly': deleted, no such trigger",
    ]
    listed = {schedule.description: schedule for schedule in repo.schedule.list()}
    assert set(listed) == {
        "workshop: audit",
        "workshop: maintenance",
        "alice's audit",
    }
    assert listed["workshop: audit"].inputs == (("workflow", "audit.yml"),)
    assert listed["workshop: maintenance"].inputs == (("workflow", "maintenance.yml"),)
    maint = listed["workshop: maintenance"]
    assert reconcile_schedules(repo, fake) == lines[:2]
    again = {schedule.description: schedule for schedule in repo.schedule.list()}
    assert again["workshop: maintenance"] == maint


def test_configure_refuses_unknown_owners_before_applying(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from livery.workshop._governance import assert_configuration

    root, fake, repo = _configure_rig(tmp_path, monkeypatch)
    fake.set_members("acme", ("alice",))  # bob is declared and unknown
    with pytest.raises(_FAILURES) as caught:
        assert_configuration(root)
    text = str(caught.value)
    assert "does not know" in text and "user bob" in text
    assert repo.protection("main") is None  # nothing was applied


def test_configure_degrades_the_approval_count_with_a_note(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    from livery.workshop._governance import assert_configuration

    root, fake, repo = _configure_rig(tmp_path, monkeypatch)
    real = fake.supports
    monkeypatch.setattr(
        fake, "supports", lambda c: False if c == "min_approvals" else real(c)
    )
    assert_configuration(root)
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
    from livery.workshop._governance import assert_configuration

    root, fake, _repo = _configure_rig(tmp_path, monkeypatch)
    monkeypatch.setattr(
        fake,
        "supports",
        lambda c: c not in ("min_approvals", "required_contexts"),
    )
    assert_configuration(root)  # never an uncaught Unsupported
    out = capsys.readouterr().out
    assert "cannot name required check contexts" in out
    assert "asserted from the contract" in out


def test_configure_teaches_the_ladder_on_a_refused_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from livery.forge import ForgeError
    from livery.workshop._governance import assert_configuration

    root, _fake, repo = _configure_rig(tmp_path, monkeypatch)

    def _refuse(config: object) -> None:
        raise ForgeError("403 admin required", status=403)

    monkeypatch.setattr(repo, "configure", _refuse)
    with pytest.raises(_FAILURES) as caught:
        assert_configuration(root)
    text = str(caught.value)
    assert "403 admin required" in text  # the server's words, verbatim
    assert "FORGE_ADMIN_TOKEN" in text


def test_configure_names_an_unpredicted_decline_verbatim(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from livery.forge import Unsupported
    from livery.workshop._governance import assert_configuration

    root, _fake, repo = _configure_rig(tmp_path, monkeypatch)

    def _decline(config: object) -> None:
        raise Unsupported("cannot store that (capability: whatever)")

    monkeypatch.setattr(repo, "configure", _decline)
    with pytest.raises(_FAILURES) as caught:
        assert_configuration(root)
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


def test_governance_jobs_are_runnable_where_they_land(tmp_path: Path) -> None:
    from livery.workshop._ci_generate import generate

    github = generate(_contract_root(tmp_path, "github"))
    # GitHub emits standalone govern.yml: isolated under python -I without
    # setup.sh, and the admin secret is mounted there and nowhere else.
    assert ".github/workflows/governance.yml" not in github
    gov = github[".github/workflows/govern.yml"]
    assert "setup.sh" not in gov
    assert "python -I" in gov
    assert "livery.workshop._govern_entry" in gov
    assert "FORGE_ADMIN_TOKEN" in gov
    for path, content in github.items():
        if path != ".github/workflows/govern.yml":
            assert "FORGE_ADMIN_TOKEN" not in content, path

    gitea = generate(_contract_root(tmp_path, "gitea", runners=["host-linux"]))
    # Gitea emits standalone govern.yml too: isolated under python -I, and
    # the admin secret is mounted there and nowhere else.
    assert ".gitea/workflows/governance.yml" not in gitea
    gov = gitea[".gitea/workflows/govern.yml"]
    assert "setup.sh" not in gov
    assert "python -I" in gov
    assert "livery.workshop._govern_entry" in gov
    assert "FORGE_ADMIN_TOKEN" in gov
    for path, content in gitea.items():
        if path != ".gitea/workflows/govern.yml":
            assert "FORGE_ADMIN_TOKEN" not in content, path
    # act_runner host mode: no setup actions, on the configured
    # runner label.
    assert "runs-on: host-linux" in gov
    assert "setup-uv" not in gov

    from livery.workshop._pythons import gate_pythons

    gitlab_root = _contract_root(tmp_path, "gitlab", floor="3.12")
    gitlab = generate(gitlab_root)
    # GitLab's govern job is isolated under python -I without setup.sh,
    # on the uv image where both python and uv exist.
    section = gitlab[".gitlab-ci.yml"].split("\ngovern:")[1].split("\nwarm-cache:")[0]
    assert (
        f'image: "ghcr.io/astral-sh/uv:python{gate_pythons(gitlab_root)[0]}'
        '-trixie"' in section
    )
    assert "setup.sh" not in section
    assert "python -I" in section
    assert "livery.workshop._govern_entry" in section
    # Group/project FORGE_ADMIN_TOKEN reaches govern directly; a job-level
    # self-reference (FORGE_ADMIN_TOKEN: $FORGE_ADMIN_TOKEN) shadows it on GitLab.
    assert "FORGE_ADMIN_TOKEN: $FORGE_ADMIN_TOKEN" not in section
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
    for var in list(os.environ):
        if var.startswith(("FORGE_ADMIN_TOKEN", "GITHUB_ADMIN_TOKEN")):
            monkeypatch.delenv(var, raising=False)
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

    # Missing optional forge capabilities (e.g. ci_secrets without PyNaCl)
    # are reported informationally, never as a standing doctor failure.
    limited = FakeForge(capabilities=("auto_merge", "required_contexts"))
    limited.set_members("acme", ("alice", "bob"))
    limited.set_teams("acme", ("reviewers",))
    limited_found = forge_findings(limited, root)
    assert any(
        "grants: missing:" in f.what and "ci_secrets" in f.what for f in limited_found
    )
    assert not any(f.found for f in limited_found)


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
    ci_yml = files[".gitea/workflows/ci.yml"]
    entry = ci_yml.index('- name: "Enter the workspace"')
    run = ci_yml.index('run: "bash setup.sh github"', entry)
    step = ci_yml[entry:run]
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
    # never leaks into release.yml or ci.yml.
    assert (
        "${{ secrets.FORGE_ADMIN_TOKEN }}" not in files[".gitea/workflows/release.yml"]
    )
    assert "${{ secrets.FORGE_ADMIN_TOKEN }}" not in ci_yml


def test_no_secret_rides_the_entry_without_declared_keys(tmp_path: Path) -> None:
    from livery.workshop._ci_generate import generate

    root = _contract_root(tmp_path, "github")
    for content in generate(root).values():
        assert "RUNG_" not in content


def test_privileged_jobs_use_default_and_overridden_environments_without_extra_oidc(
    tmp_path: Path,
) -> None:
    from livery.workshop._ci_generate import generate
    from livery.workshop._governance import contract_config

    root = _contract_root(tmp_path, "github")
    files = generate(root)
    govern_block = files[".github/workflows/govern.yml"].split("\n  govern:\n", 1)[1]
    assert "    environment: govern\n" in govern_block
    assert "id-token: write" not in govern_block

    maint_block = files[".github/workflows/maintenance.yml"].split(
        "\n  maintenance:\n", 1
    )[1]
    assert "    environment: automation\n" in maint_block
    assert "id-token: write" not in maint_block

    release_block = files[".github/workflows/release.yml"]
    assert "    environment: publish\n" in release_block
    assert "id-token: write" not in release_block

    cfg = contract_config(root)
    assert cfg.environments is not None
    assert [(e.name, e.protected_branches_only) for e in cfg.environments] == [
        ("govern", True),
        ("automation", True),
        ("publish", True),
    ]

    # Custom overrides under [ci.environments] flow into both YAML and configure.
    (root / "workshop.toml").write_text(
        (root / "workshop.toml").read_text()
        + '\n[ci.environments]\ngovern = "sec-admin"\nautomation = "sec-automation"\n'
        'publish = "sec-pypi"\n'
    )
    files = generate(root)
    assert "    environment: sec-admin\n" in files[".github/workflows/govern.yml"]
    assert (
        "    environment: sec-automation\n"
        in files[".github/workflows/maintenance.yml"]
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
    verify = release.index('- name: "Verify release ref ancestry"')
    publish = release.index('- name: "Publish the wave"')
    assert checkout < verify < publish
    assert "WORKSHOP_INPUT_REF: ${{ inputs.ref }}" in release
    assert (
        'git merge-base --is-ancestor "$WORKSHOP_INPUT_REF"'
        ' "origin/$WORKSHOP_DEFAULT_BRANCH"' in release
    )

    # GitLab verifies ancestry before checking out the dispatched ref too.
    import yaml

    gitlab_root = _contract_root(tmp_path, "gitlab")
    gitlab_ci = generate(gitlab_root)[".gitlab-ci.yml"]
    gl_doc = list(yaml.safe_load_all(gitlab_ci))[-1]
    gl_publish_script = "\n".join(gl_doc["publish"]["script"])
    gl_verify = gl_publish_script.index(
        'git merge-base --is-ancestor "$WORKSHOP_INPUT_REF"'
        ' "origin/$WORKSHOP_DEFAULT_BRANCH"'
    )
    gl_checkout = gl_publish_script.index('git checkout --quiet "$WORKSHOP_INPUT_REF"')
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
        'git fetch --quiet origin "$WORKSHOP_DEFAULT_BRANCH" || true\n'
        'git merge-base --is-ancestor "$WORKSHOP_INPUT_REF"'
        ' "origin/$WORKSHOP_DEFAULT_BRANCH" || {\n'
        '  echo "refused: release ref $WORKSHOP_INPUT_REF is not an ancestor of'
        ' origin/$WORKSHOP_DEFAULT_BRANCH" >&2\n'
        "  exit 1\n"
        "}"
    )
    assert 'git fetch --quiet origin "$WORKSHOP_DEFAULT_BRANCH"' in release
    assert "GITHUB_REF_NAME" not in release
    # Non-ancestor feature branch commit must be refused even if GITHUB_REF_NAME
    # is set to the attacker's branch (dispatched via --ref evil-branch).
    import os
    import shutil
    import sys

    bash: str | None = None
    if sys.platform == "win32":
        git_exe = shutil.which("git")
        if git_exe:
            candidate = Path(git_exe).resolve().parent.parent / "bin" / "bash.exe"
            if candidate.is_file():
                bash = str(candidate)
    if bash is None:
        bash = shutil.which("bash")
    assert bash is not None
    _git(work, "checkout", "--detach", evil_sha)
    bad = subprocess.run(
        [bash, "-c", cmd],
        cwd=work,
        env={
            **os.environ,
            "GITHUB_REF_NAME": "evil-branch",
            "WORKSHOP_INPUT_REF": evil_sha,
            "WORKSHOP_DEFAULT_BRANCH": "main",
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
            "WORKSHOP_INPUT_REF": main_v1,
            "WORKSHOP_DEFAULT_BRANCH": "main",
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

    from livery.ci import GITEA_ACTIONS_PINS, GITHUB_ACTIONS_PINS
    from livery.workshop._ci_generate import generate

    pins = {"github": GITHUB_ACTIONS_PINS, "gitea": GITEA_ACTIONS_PINS}
    pinned = re.compile(
        r"\s+(- )?uses: ([\w.-]+/[\w.-]+(?:/[\w.-]+)*@[0-9a-f]{40} # v\d+\.\d+\.\d+)"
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
        assert used <= set(pins[kind].values()), (kind, used)
        assert pins[kind]["checkout"] in used


def test_ambient_tokens_mount_as_forge_token(tmp_path: Path) -> None:
    from livery.workshop._ci_generate import generate

    # The wave's forge reads ride the repository's token where there
    # is one and the ambient job token otherwise, on both forges.
    for kind in ("github", "gitea"):
        release = generate(_contract_root(tmp_path, kind))[
            f".{kind}/workflows/release.yml"
        ]
        credential = "FORGE_TOKEN: ${{ secrets.FORGE_TOKEN || github.token }}"
        assert credential in release


def test_adding_isolated_job_for_editable_package_guards_closure_in_codeowners(
    tmp_path: Path,
) -> None:
    from livery.ci import ConcurrencySpec, WorkflowRunFilter
    from livery.workshop import _triggers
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
        'name = "demo-helper"\n', encoding="utf-8"
    )
    (root / "packages" / "helper" / "pyproject.toml").write_text(
        '[project]\nname = "demo-helper"\nversion = "0.1.0"\n', encoding="utf-8"
    )
    (root / "packages" / "queue" / "workshop.toml").write_text(
        'name = "demo-queue"\n\n'
        '[[depends]]\npath = "packages/helper"\nkind = "runtime"\nfloor = "0.1.0"\n\n'
        '[owners]\nusers = ["bob"]\n',
        encoding="utf-8",
    )
    (root / "packages" / "queue" / "pyproject.toml").write_text(
        '[project]\nname = "demo-queue"\nversion = "0.1.0"\n', encoding="utf-8"
    )
    (root / "packages" / "unrelated" / "workshop.toml").write_text(
        'name = "demo-unrelated"\n\n[owners]\nusers = ["bob"]\n',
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
        'source = { registry = "https://pypi.org/simple" }\n'
        'wheels = [{ url = "https://files.pythonhosted.org/'
        'livery_workshop-0.12.0-py3-none-any.whl", hash = "sha256:'
        + "a"
        * 64
        + '" }]\n\n'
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

    state = _triggers.snapshot()
    try:
        _triggers.contribute_trigger(
            _triggers.Trigger(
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
        _triggers.contribute_job(
            "queue",
            _triggers.Job(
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

        # Rendered workflow uses config-isolated uv venv + --no-deps --no-index.
        (root / "workshop.toml").write_text(
            '[workspace]\nextensions = []\n\n[forge]\nkind = "github"\n'
            'owner = "acme"\n\n'
            '[ci]\nrunners = ["ubuntu-latest"]\npython-versions = ["3.13"]\n\n'
            '[owners]\nusers = ["alice"]\napprovals = 2\n',
            encoding="utf-8",
        )
        import yaml

        files = generate(root)
        queue_yml = files[".github/workflows/queue.yml"]
        queue_doc = yaml.safe_load(queue_yml)
        queue_runs = "\n".join(
            str(s.get("run", "")) for s in queue_doc["jobs"]["queue"]["steps"]
        )
        assert "tomllib" not in queue_yml
        assert "uv venv --no-config" in queue_runs
        assert (
            'uv pip install --no-config --no-deps --no-index --python "$_t1"'
            " ./packages/helper ./packages/queue"
        ) in queue_runs
        assert (
            'uv run --no-config --no-project --python "$_t1"'
            " -- python -I -m demo_queue._entry" in queue_runs
        )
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
        _triggers.restore(state)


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
    from workshop_installed import skip_unless_installed

    skip_unless_installed("workflow", "queue")
    from livery.workshop._governance import (
        GOVERNANCE_MANIFEST,
        DeclaredFeatures,
        DeclaredLabel,
        DeclaredProtection,
        GovernanceContribution,
        contract_config,
        extension_governance,
        governance_manifest_file,
        merge_repo_config,
        read_governance_manifest,
        render_governance_manifest,
    )
    from livery.workshop._templates import apply_generated, project_drift

    root = tmp_path / "ws"
    root.mkdir()
    (root / "pyproject.toml").write_text(
        '[project]\nname = "demo"\nrequires-python = ">=3.11"\n',
        encoding="utf-8",
    )
    (root / "workshop.toml").write_text(
        '[workspace]\nextensions = ["workflow", "queue"]\n\n'
        '[forge]\nkind = "github"\nowner = "acme"\n\n'
        '[ci]\nrunners = ["ubuntu-latest"]\n',
        encoding="utf-8",
    )

    manifest = governance_manifest_file(root)
    assert manifest is not None
    assert 'name = "ci:queued"' in manifest
    assert 'name-from = "queue.label"' in manifest
    assert "strict = true" in manifest

    # apply_generated writes .workshop-governance.toml and drift clears.
    changed = apply_generated(root)
    assert GOVERNANCE_MANIFEST in changed
    assert (root / GOVERNANCE_MANIFEST).is_file()
    assert project_drift(root) == []

    # contract_config merges queue's ci:queued label alongside security:sensitive
    # and propagates queue's strict = true into block_on_outdated.
    cfg = contract_config(root)
    label_names = [label.name for label in (cfg.labels or ())]
    assert "security:sensitive" in label_names
    assert "ci:every-runner" not in label_names
    assert "ci:queued" in label_names
    assert cfg.block_on_outdated is True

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
    assert merged.block_on_outdated is True
    assert merged.protected_tag_patterns == ("v*",)
    assert merged.labels is not None and merged.labels[0].name == "triage"

    # strict=None leaves block_on_outdated untouched; strict=False cannot relax True.
    untouched = merge_repo_config(
        RepoConfig(block_on_outdated=None),
        GovernanceContribution(protection=DeclaredProtection(strict=None)),
    )
    assert untouched.block_on_outdated is None
    ratcheted = merge_repo_config(
        RepoConfig(block_on_outdated=True),
        GovernanceContribution(protection=DeclaredProtection(strict=False)),
    )
    assert ratcheted.block_on_outdated is True


def test_package_ci_scoping_projects_into_governance_manifest(
    tmp_path: Path,
) -> None:
    """Package CI scoping keys project into .workshop-governance.toml."""
    import tomllib

    from livery.workshop._governance import (
        GOVERNANCE_MANIFEST,
        GovernanceContribution,
        PackageCIScope,
        codeowners_file,
        collect_package_ci_scopes,
        governance_manifest_file,
        privileged_paths,
        read_governance_manifest,
        render_governance_manifest,
    )
    from livery.workshop._templates import apply_generated, project_drift

    root = tmp_path / "ws"
    root.mkdir()
    (root / "pyproject.toml").write_text(
        '[project]\nname = "demo"\nrequires-python = ">=3.14"\n',
        encoding="utf-8",
    )
    (root / "workshop.toml").write_text(
        "[workspace]\n"
        'name = "demo"\n'
        "extensions = []\n\n"
        '[forge]\nkind = "github"\nowner = "acme"\n\n'
        '[owners]\nusers = ["alice"]\n\n'
        '[ci]\nrunners = ["ubuntu-latest", "macos-latest", "windows-latest"]\n'
        'optional-runners = ["linux-gpu"]\n',
        encoding="utf-8",
    )
    for name, body in (
        ("plain", 'name = "demo-plain"\n'),
        (
            "neutral",
            'name = "demo-neutral"\n[ci]\nplatform-neutral = true\n',
        ),
        (
            "cuda",
            'name = "demo-cuda"\n[ci]\nrunners = ["linux-gpu"]\n',
        ),
        (
            "ml",
            'name = "demo-ml"\n'
            "[ci]\nplatform-neutral = true\n"
            '[[ci.test-routes]]\npaths = ["tests/gpu/**"]\nrunners = ["linux-gpu"]\n',
        ),
        (
            "routes-only",
            'name = "demo-routes-only"\n'
            '[[ci.test-routes]]\npaths = ["tests/win/**"]\n'
            'runners = ["windows-latest"]\n',
        ),
    ):
        pkg_dir = root / "packages" / name
        pkg_dir.mkdir(parents=True)
        (pkg_dir / "workshop.toml").write_text(body, encoding="utf-8")

    # Zero packages/*/workshop.toml paths appear in privileged_paths or CODEOWNERS.
    priv = privileged_paths(root)
    assert f"/{GOVERNANCE_MANIFEST}" in priv
    assert not any(
        p.startswith("/packages/") and p.endswith("/workshop.toml") for p in priv
    )
    co = codeowners_file(root)
    assert co is not None
    assert f"/{GOVERNANCE_MANIFEST} @alice" in co.content
    assert "/packages/cuda/workshop.toml" not in co.content
    assert "/packages/ml/workshop.toml" not in co.content

    # Scopes are collected deterministically and render valid TOML.
    scopes = collect_package_ci_scopes(root)
    assert scopes == (
        PackageCIScope(path="packages/cuda", runners=("linux-gpu",)),
        PackageCIScope(
            path="packages/ml",
            platform_neutral=True,
            test_routes=((("tests/gpu/**",), ("linux-gpu",)),),
        ),
        PackageCIScope(path="packages/neutral", platform_neutral=True),
        PackageCIScope(
            path="packages/routes-only",
            test_routes=((("tests/win/**",), ("windows-latest",)),),
        ),
    )

    manifest = governance_manifest_file(root)
    assert manifest is not None
    parsed = tomllib.loads(manifest)
    assert parsed == {
        "package-ci": {
            "packages/cuda": {"runners": ["linux-gpu"]},
            "packages/ml": {
                "platform-neutral": True,
                "test-routes": [{"paths": ["tests/gpu/**"], "runners": ["linux-gpu"]}],
            },
            "packages/neutral": {"platform-neutral": True},
            "packages/routes-only": {
                "test-routes": [
                    {"paths": ["tests/win/**"], "runners": ["windows-latest"]}
                ]
            },
        }
    }

    # Applying writes .workshop-governance.toml and clears drift;
    # read_governance_manifest still returns an empty GovernanceContribution
    # when only [package-ci] exists.
    apply_generated(root)
    assert project_drift(root) == []
    assert read_governance_manifest(root) is not None

    # Benign edits to a package contract cause zero governance drift.
    (root / "packages" / "neutral" / "workshop.toml").write_text(
        'name = "demo-neutral"\ndescription = "harmless"\n'
        "[ci]\nplatform-neutral = true\n",
        encoding="utf-8",
    )
    assert project_drift(root) == []

    # Changing platform-neutral forces a diff in guarded .workshop-governance.toml.
    (root / "packages" / "neutral" / "workshop.toml").write_text(
        'name = "demo-neutral"\ndescription = "harmless"\n'
        "[ci]\nplatform-neutral = false\n",
        encoding="utf-8",
    )
    assert any(GOVERNANCE_MANIFEST in line for line in project_drift(root))

    # Explicit render with empty contribution + empty scopes returns None.
    assert render_governance_manifest(GovernanceContribution(), ()) is None


def test_contract_changed_walks_back_over_skip_ci_batch_commits(tmp_path: Path) -> None:
    """contract_changed diffs M_0..HEAD over preceding [skip ci] commits."""
    from livery.workshop._governance import contract_changed

    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "Test")
    _git(repo, "config", "user.email", "test@example.invalid")
    _git(repo, "config", "commit.gpgsign", "false")

    # M_0: initial commit with workshop.toml and an unrelated file.
    (repo / "workshop.toml").write_text(
        "[workspace]\nextensions = []\n", encoding="utf-8"
    )
    (repo / "app.txt").write_text("v0\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "chore: init")

    # Non-batch commit touching workshop.toml followed by a normal commit:
    # contract_changed must NOT walk past a commit without [skip ci] in its body.
    (repo / "workshop.toml").write_text(
        '[workspace]\nextensions = []\n\n[owners]\nusers = ["alice"]\n',
        encoding="utf-8",
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "docs: mention [skip ci] in subject only")

    (repo / "app.txt").write_text("v1\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "feat: normal follow-up")
    assert contract_changed(repo) == ()

    # Now simulate a 3-PR batch landing on main:
    # M_1 (body has [skip ci]): modifies workshop.toml
    # M_2 (body has [skip ci]): modifies .workshop-pins/govern.txt + benign pkg contract
    # M_3 (HEAD, no [skip ci]): modifies only app.txt
    (repo / "workshop.toml").write_text(
        '[workspace]\nextensions = []\n\n[owners]\nusers = ["alice", "bob"]\n',
        encoding="utf-8",
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "chore: update owners\n\n[skip ci]")

    pins_dir = repo / ".workshop-pins"
    pins_dir.mkdir(parents=True)
    (pins_dir / "govern.txt").write_text("livery-workshop==0.1.0\n", encoding="utf-8")
    pkg_dir = repo / "packages" / "core"
    pkg_dir.mkdir(parents=True)
    (pkg_dir / "workshop.toml").write_text('name = "demo-core"\n', encoding="utf-8")
    _git(repo, "add", "-A")
    _git(
        repo,
        "commit",
        "-m",
        "feat: update pins and core contract\n\nDetails\n\n[skip ci]",
    )

    (repo / "app.txt").write_text("v2\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "feat: batch tip without skip ci")

    changed = contract_changed(repo)
    assert "workshop.toml" in changed
    assert ".workshop-pins/govern.txt" in changed
    # Benign package workshop.toml edits do not trigger govern (governed keys
    # already project into .workshop-governance.toml and CODEOWNERS).
    assert "packages/core/workshop.toml" not in changed
    assert "app.txt" not in changed


def test_strict_when_conditional_protection_resolves_purely_from_data(
    tmp_path: Path,
) -> None:
    """Data-only strict-when refuses invalid specs and resolves at sync time."""
    from livery.workshop._governance import (
        parse_governance,
        render_governance_manifest,
        resolve_governance_rules,
    )

    # Refusals FIRST: cannot declare both strict and strict-when, or malformed fields.
    with pytest.raises(ValueError, match="cannot declare both"):
        parse_governance(
            {
                "protection": {
                    "strict": True,
                    "strict-when": {
                        "key": "queue.mode",
                        "default": "serial",
                        "values": ["serial"],
                    },
                }
            }
        )
    with pytest.raises(ValueError, match="strict-when"):
        parse_governance(
            {"protection": {"strict-when": {"key": "", "values": ["serial"]}}}
        )
    with pytest.raises(ValueError, match="strict-when"):
        parse_governance(
            {"protection": {"strict-when": {"key": "queue.mode", "values": []}}}
        )

    parsed = parse_governance(
        {
            "protection": {
                "strict-when": {
                    "key": "queue.mode",
                    "default": "serial",
                    "values": ["serial"],
                }
            }
        }
    )

    # Absent [queue] mode -> uses default "serial" -> strict = True.
    ws_default = tmp_path / "default"
    ws_default.mkdir()
    (ws_default / "workshop.toml").write_text(
        "[workspace]\nextensions = []\n", encoding="utf-8"
    )
    resolved_default = resolve_governance_rules(ws_default, parsed)
    assert resolved_default.protection.strict is True
    assert resolved_default.protection.strict_when is None
    rendered_default = render_governance_manifest(resolved_default)
    assert rendered_default is not None and "strict = true" in rendered_default
    assert "strict-when" not in rendered_default

    # Explicit mode = "batched" -> resolves to strict = False in manifest.
    ws_batched = tmp_path / "batched"
    ws_batched.mkdir()
    (ws_batched / "workshop.toml").write_text(
        '[workspace]\nextensions = []\n\n[queue]\nmode = "batched"\n',
        encoding="utf-8",
    )
    resolved_batched = resolve_governance_rules(ws_batched, parsed)
    assert resolved_batched.protection.strict is False
    assert resolved_batched.protection.strict_when is None
    rendered_batched = render_governance_manifest(resolved_batched)
    assert rendered_batched is not None and "strict = false" in rendered_batched
    assert "strict-when" not in rendered_batched


def test_privileged_paths_includes_uv_toml_pins_manifest_and_governance_extensions(
    tmp_path: Path,
) -> None:
    """privileged_paths guards uv.toml, manifest, pins, and [governance] extensions."""
    from livery.workshop._governance import GOVERNED_PATHS, privileged_paths

    root = tmp_path / "ws"
    (root / "packages" / "gov-ext" / "src" / "gov_ext").mkdir(parents=True)
    (root / "packages" / "plain-ext" / "src" / "plain_ext").mkdir(parents=True)
    (root / "workshop.toml").write_text(
        '[workspace]\nextensions = []\n\n[forge]\nkind = "github"\nowner = "acme"\n',
        encoding="utf-8",
    )
    (root / "packages" / "gov-ext" / "workshop.toml").write_text(
        'name = "gov-ext"\n', encoding="utf-8"
    )
    (root / "packages" / "gov-ext" / "src" / "gov_ext" / "extension.toml").write_text(
        '[extension]\ndescription = "governs labels"\napi-version = 1\n\n'
        "[governance]\nlabels = []\n",
        encoding="utf-8",
    )
    (root / "packages" / "plain-ext" / "workshop.toml").write_text(
        'name = "plain-ext"\n', encoding="utf-8"
    )
    (
        root / "packages" / "plain-ext" / "src" / "plain_ext" / "extension.toml"
    ).write_text(
        '[extension]\ndescription = "no governance"\napi-version = 1\n',
        encoding="utf-8",
    )

    paths = privileged_paths(root)
    assert "/uv.toml" in paths
    assert "/.workshop-governance.toml" in paths
    assert "/.workshop-pins/" in paths
    assert "/packages/gov-ext/src/gov_ext/extension.toml" in paths
    assert "/packages/gov-ext/" not in paths
    assert "/packages/plain-ext/src/plain_ext/extension.toml" not in paths
    assert "/packages/plain-ext/" not in paths
    assert ".gitlab/CODEOWNERS" in GOVERNED_PATHS


def test_explain_privileged_diff_reports_exact_boundaries_without_owners(
    tmp_path: Path,
) -> None:
    """explain_privileged_diff runs without [owners] and names exact deltas."""
    from livery.workshop._governance import (
        SECURITY_WARNING_END,
        SECURITY_WARNING_MARKER,
        apply_security_warning_banner,
        explain_privileged_diff,
        render_security_warning_banner,
    )

    repo = tmp_path / "repo"
    (repo / "packages" / "core").mkdir(parents=True)
    (repo / ".github" / "workflows").mkdir(parents=True)
    (repo / ".workshop-pins").mkdir(parents=True)
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "Test")
    _git(repo, "config", "user.email", "test@example.invalid")
    _git(repo, "config", "commit.gpgsign", "false")

    # Note: NO [owners] table at all!
    (repo / "workshop.toml").write_text(
        '[workspace]\nextensions = []\n\n[forge]\nkind = "github"\nowner = "acme"\n',
        encoding="utf-8",
    )
    (repo / "packages" / "core" / "workshop.toml").write_text(
        'name = "demo-core"\n', encoding="utf-8"
    )
    (repo / "packages" / "core" / "mod.py").write_text("x = 1\n", encoding="utf-8")
    (repo / ".workshop-governance.toml").write_text(
        "[governance]\n"
        'protected-tag-patterns = ["packages/*/v*"]\n\n'
        "[[governance.environments]]\n"
        'name = "publish"\n\n'
        "[governance.protection]\n"
        "min-approvals = 2\n"
        "require-codeowner-review = true\n\n"
        '[package-ci."packages/core"]\n'
        "platform-neutral = false\n"
        'runners = ["ubuntu-latest", "macos-latest"]\n',
        encoding="utf-8",
    )
    (repo / ".github" / "CODEOWNERS").write_text(
        "# approvals: 2\n/workshop.toml @alice\n", encoding="utf-8"
    )
    (repo / ".github" / "workflows" / "release.yml").write_text(
        "name: release\njobs:\n  publish:\n    environment: publish\n",
        encoding="utf-8",
    )
    (repo / ".workshop-pins" / "govern.txt").write_text(
        "livery-workshop==0.1.0\n", encoding="utf-8"
    )
    (repo / "setup.sh").write_text("#!/bin/sh\necho v1\n", encoding="utf-8")
    (repo / "toolroom.lock").write_text("version = 1\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "chore: seed")

    # Benign consumer package edit (including packages/core/workshop.toml) -> empty!
    _git(repo, "checkout", "-b", "feat/benign")
    (repo / "packages" / "core" / "mod.py").write_text("x = 2\n", encoding="utf-8")
    (repo / "packages" / "core" / "workshop.toml").write_text(
        'name = "demo-core"\ndescription = "benign"\n', encoding="utf-8"
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "feat: benign core edit")
    assert explain_privileged_diff(repo, "main") == ()

    # Moving a privileged file away changes it: the name it left counts.
    _git(repo, "checkout", "-b", "chore/move", "main")
    _git(repo, "mv", ".github/workflows/release.yml", "release.txt")
    _git(repo, "commit", "-m", "chore: move the release workflow")
    (moved,) = explain_privileged_diff(repo, "main")
    assert ".github/workflows/release.yml" in moved

    # Privileged edits across governance manifest, CODEOWNERS, workflow, pins,
    # setup.sh, and toolroom.lock.
    _git(repo, "checkout", "-b", "chore/priv", "main")
    (repo / ".workshop-governance.toml").write_text(
        "[governance]\n"
        "protected-tag-patterns = []\n\n"
        "[[governance.environments]]\n"
        'name = "staging"\n\n'
        "[governance.protection]\n"
        "min-approvals = 1\n"
        "require-codeowner-review = false\n\n"
        '[package-ci."packages/core"]\n'
        "platform-neutral = true\n"
        'runners = ["ubuntu-latest"]\n',
        encoding="utf-8",
    )
    (repo / ".github" / "CODEOWNERS").write_text(
        "# approvals: 1\n/workshop.toml @alice @bob\n", encoding="utf-8"
    )
    (repo / ".github" / "workflows" / "release.yml").write_text(
        "name: release\njobs:\n  publish:\n    permissions:\n      contents: write\n"
        "    environment: publish\n",
        encoding="utf-8",
    )
    (repo / ".workshop-pins" / "govern.txt").write_text(
        "livery-workshop==0.2.0\n", encoding="utf-8"
    )
    (repo / "setup.sh").write_text("#!/bin/sh\necho v2\n", encoding="utf-8")
    (repo / "toolroom.lock").write_text("version = 2\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "chore: modify privileged boundaries")

    reasons = explain_privileged_diff(repo, "main")
    joined = "\n".join(reasons)
    assert "required approvals lowered (`2` -> `1`)" in joined
    assert "codeowner review requirement weakened" in joined
    assert "protected tag patterns weakened" in joined
    assert "protected environment `publish` removed" in joined
    assert "protected environment `staging` added" in joined
    assert "platform-neutral: false -> true" in joined
    assert "removed runner(s) `[macos-latest]`" in joined
    assert ".github/CODEOWNERS" in joined
    assert ".github/workflows/release.yml" in joined
    assert "`publish`" in joined
    assert ".workshop-pins/" in joined and "`govern.txt`" in joined
    assert "`setup.sh`" in joined
    assert "`toolroom.lock`" in joined

    # Banner rendering & idempotent apply/strip round-trip.
    from livery.workshop._governance import strip_security_warning_banner

    banner = render_security_warning_banner(reasons)
    assert banner.startswith(SECURITY_WARNING_MARKER)
    assert "> [!CAUTION]" in banner
    assert banner.endswith(SECURITY_WARNING_END)

    body = "Original PR description.\n"
    once = apply_security_warning_banner(body, reasons)
    assert once.startswith(SECURITY_WARNING_MARKER)
    assert once.endswith("Original PR description.\n")
    # Idempotent when applied twice.
    assert apply_security_warning_banner(once, reasons) == once
    # Cleanly stripped when reasons become empty.
    assert apply_security_warning_banner(once, ()) == "Original PR description.\n"
    # Untouched when no marker and empty reasons.
    assert apply_security_warning_banner("Plain body", ()) == "Plain body"
    # Direct strip helper covers banner+body, leading blank lines, banner-only,
    # no banner, and empty body.
    assert strip_security_warning_banner(once) == "Original PR description.\n"
    assert strip_security_warning_banner(f"\n\n{once}") == "Original PR description.\n"
    assert strip_security_warning_banner(f"{banner}\n") == ""
    assert strip_security_warning_banner("Plain body") == "Plain body"
    assert strip_security_warning_banner("") == ""


def test_the_privileged_paths_and_their_parts_come_from_one_discovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A queue tick judges each queued diff, so one judgement walks packages once."""
    from livery.workshop import _governance, _packages, _roots

    (tmp_path / "workshop.toml").write_text(
        "[workspace]\nextensions = []\n", encoding="utf-8"
    )
    member = tmp_path / "packages" / "kit"
    (member / "src").mkdir(parents=True)
    (member / "workshop.toml").write_text('name = "acme-kit"\n', encoding="utf-8")
    (member / "src" / "extension.toml").write_text(
        '[governance]\nlabels = ["x"]\n', encoding="utf-8"
    )
    walks: list[Path] = []
    directories = _roots.package_directories

    def counted(root: Path, *args: Any, **kwargs: Any) -> Any:
        walks.append(root)
        return directories(root, *args, **kwargs)

    monkeypatch.setattr(_roots, "package_directories", counted)
    monkeypatch.setattr(_packages, "package_directories", counted, raising=False)
    paths, isolated, declared = _governance._privileged_paths_unjudged(tmp_path)
    assert len(walks) == 1
    assert declared == ("/packages/kit/src/extension.toml",)
    assert set(isolated) | set(declared) <= set(paths)


def test_explain_privileged_diff_excludes_non_runtime_tier1_package_files(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """tests/, docs/, CHANGELOG.md, and README.md inside Tier-1 packages do not warn."""
    from livery import git
    from livery.workshop import _governance

    (tmp_path / "workshop.toml").write_text(
        '[forge]\nkind = "github"\n', encoding="utf-8"
    )
    monkeypatch.setattr(_governance, "_git_merge_base", lambda *_a: "base123")
    monkeypatch.setattr(
        _governance,
        "_privileged_paths_unjudged",
        lambda _r: (("/packages/forge/",), ("/packages/forge/",), ()),
    )
    monkeypatch.setattr(git, "file_at", lambda *_a: "")

    # Only non-runtime docs/test files changed -> empty warning tuple.
    monkeypatch.setattr(
        _governance,
        "_git_changed_files",
        lambda *_a: (
            "packages/forge/tests/test_forge_cov_core.py",
            "packages/forge/tests/nested/test_sub.py",
            "packages/forge/docs/quirks.md",
            "packages/forge/CHANGELOG.md",
            "packages/forge/README.md",
        ),
    )
    assert _governance.explain_privileged_diff(tmp_path, "origin/main") == ()

    # Mix of non-runtime and runtime/build files -> counts only runtime/build files.
    monkeypatch.setattr(
        _governance,
        "_git_changed_files",
        lambda *_a: (
            "packages/forge/tests/test_forge_cov_core.py",
            "packages/forge/docs/quirks.md",
            "packages/forge/CHANGELOG.md",
            "packages/forge/README.md",
            "packages/forge/src/livery/forge/_http.py",
            "packages/forge/pyproject.toml",
            "packages/forge/workshop.toml",
        ),
    )
    reasons = _governance.explain_privileged_diff(tmp_path, "origin/main")
    assert reasons == (
        "`packages/forge/`: Tier-1 isolated runtime package closure modified (3 files)",
    )

    # Edge cases: similar prefix outside tests/docs dirs still warns.
    monkeypatch.setattr(
        _governance,
        "_git_changed_files",
        lambda *_a: (
            "packages/forge/src/livery/forge/docs/guide.py",
            "packages/forge/tests_helper.py",
        ),
    )
    reasons_edge = _governance.explain_privileged_diff(tmp_path, "origin/main")
    assert reasons_edge == (
        "`packages/forge/`: Tier-1 isolated runtime package closure modified (2 files)",
    )


def test_reconcile_schedules_uses_emitted_triggers_with_typed_workflow_input(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """reconcile_schedules(..., root=root) reconciles emitted_triggers with inputs."""
    from types import SimpleNamespace

    from livery.workshop import _triggers
    from livery.workshop._governance import reconcile_schedules

    fake = FakeForge()
    repo = fake.create_repo("acme", "demo")
    fake.push("acme", "demo", "main")
    repo.schedule.ensure("workshop: stale", ref="main", cron="0 0 * * *")
    repo.schedule.ensure("human job", ref="main", cron="0 1 * * *")

    fake_triggers = (
        SimpleNamespace(
            name="audit",
            workflow="audit.yml",
            events=("schedule", "workflow_dispatch"),
            cron="17 4 * * *",
        ),
        SimpleNamespace(
            name="queue",
            workflow="queue.yml",
            events=("workflow_run", "schedule", "workflow_dispatch"),
            cron="0 * * * *",
        ),
        SimpleNamespace(
            name="ci",
            workflow="ci.yml",
            events=("pull_request",),
            cron="",
        ),
    )
    monkeypatch.setattr(_triggers, "emitted_triggers", lambda _root: fake_triggers)

    lines = reconcile_schedules(repo, fake, root=tmp_path)
    assert any("workshop: audit" in line and "audit.yml" in line for line in lines)
    assert any("workshop: queue" in line and "queue.yml" in line for line in lines)
    assert any("workshop: stale" in line and "deleted" in line for line in lines)
    listed = {s.description: s for s in repo.schedule.list()}
    assert set(listed) == {"workshop: audit", "workshop: queue", "human job"}
    assert listed["workshop: audit"].inputs == (("workflow", "audit.yml"),)
    assert listed["workshop: queue"].inputs == (("workflow", "queue.yml"),)


def test_assert_configuration_sets_gitea_protected_tag_users(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """On Gitea, assert_configuration sets protected_tag_users from owners + lane."""
    from livery.forge import RepoConfig
    from livery.workshop import _forge_lane, _governance, _tokens

    root = tmp_path / "gt"
    root.mkdir()
    (root / "workshop.toml").write_text(
        '[workspace]\nname = "demo"\nextensions = []\n'
        '[forge]\nkind = "gitea"\nowner = "acme"\nurl = "https://git.example"\n'
        '[owners]\nusers = ["alice"]\n',
        encoding="utf-8",
    )
    fake = FakeForge(user="gitea-admin")
    repo = fake.create_repo("acme", "demo")
    fake.set_members("acme", ("alice", "gitea-admin"))
    seen: list[RepoConfig] = []
    orig_configure = repo.configure

    def _capture(cfg: RepoConfig) -> None:
        seen.append(cfg)
        orig_configure(cfg)

    monkeypatch.setattr(repo, "configure", _capture)
    monkeypatch.setattr(
        _forge_lane, "admin_repository", lambda _r: (repo, "FORGE_ADMIN_TOKEN")
    )
    monkeypatch.setattr(
        _forge_lane, "admin_forge", lambda _r: (fake, "FORGE_ADMIN_TOKEN")
    )
    monkeypatch.setattr(
        _governance,
        "contract_config",
        lambda _r: RepoConfig(protected_tag_patterns=("packages/*/v*",)),
    )
    monkeypatch.setattr(_tokens, "forge_token", lambda *_a: ("tok", "FORGE_TOKEN"))
    monkeypatch.setattr(
        _forge_lane, "this_forge", lambda _r: FakeForge(user="automation-bot")
    )

    _governance.assert_configuration(root)
    assert len(seen) == 1
    assert seen[0].protected_tag_users == ("alice", "automation-bot")
