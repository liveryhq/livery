"""The release driver's edge table, forced: refusals, rollback, recovery.

The heavy validation (uv build plus the isolated venv legs) runs for
real on a minimal package, the floor and latest legs once and the head
leg once at a lock's pins; every flow test monkeypatches it, the
flows' own edges are what they force.
"""

from __future__ import annotations

import re
import subprocess
from collections.abc import Callable
from pathlib import Path

import pytest

from livery import git
from livery.extensions.workflow import _release_driver
from livery.extensions.workflow._release_driver import (
    MemberPlan,
    ReleaseDriver,
    bump_set_floors,
    derive_plans,
    local_release,
    release_name,
    require_verified_base,
    resolve_set,
    rollback_prepare,
)
from livery.extensions.workflow._workflow_engine import run_workflow
from livery.footman import Failed
from livery.forge.testing import FakeForge
from livery.workshop._graph import order_topologically
from livery.workshop._packages import Package, discover_packages
from livery.workshop._versions import derive_version
from workshop_installed import skip_unless_installed
from workshop_seeds import (  # noqa: F401
    FakeNotes,
    Seeds,
    _seed_home,
    fake_notes,
    member,
    seed_copier,
    wire_pushes,
)

ROOT = Path(__file__).resolve().parents[3]
_FAILURES = (SystemExit, Failed)

OWNER, NAME = "willemkokke", "livery"


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=cwd, capture_output=True, check=True)


def _seed(base: Path) -> None:
    """Two members, tagged and pushed, built once per session."""
    origin = base / "origin.git"
    origin.mkdir()
    _git(origin, "init", "--bare", "--initial-branch=main")
    root = base / "ws"
    _git(base, "clone", str(origin), "ws")
    (root / "workshop.toml").write_text('[workspace]\nextensions = ["python"]\n')
    member(root, "core")
    member(root, "tool", floor_on="core")
    _git(root, "add", "-A")
    _git(root, "commit", "-m", "chore: seed")
    _git(root, "tag", "packages/core/v0.2.0")
    _git(root, "tag", "packages/tool/v0.2.0")
    _git(root, "push", "-u", "origin", "main")


@pytest.fixture
def workspace(seeds: Seeds, tmp_path: Path, notes: FakeNotes) -> tuple[FakeForge, Path]:
    # The stand-in provider writes each member's entry, as a listed
    # release-notes extension would.
    del notes
    root = seeds("release-driver", _seed) / "ws"
    fake = FakeForge()
    fake.create_repo(OWNER, NAME, private=True, description="t")
    return fake, root


def _grow(root: Path, name: str, message: str) -> None:
    marker = root / "packages" / name / "src" / "livery" / name / "grown.py"
    marker.write_text(f"message = {message!r}\n")
    _git(root, "add", "-A")
    _git(root, "commit", "-m", message)


def test_an_unchanged_member_refuses_before_the_branch_exists(
    workspace: tuple[FakeForge, Path],
) -> None:
    _fake, root = workspace
    members = resolve_set(root, ("core", "tool"))
    _grow(root, "core", "feat: core grows (#1)")
    with pytest.raises(_FAILURES) as caught:
        derive_plans(root, members)
    message = str(caught.value)
    assert "tool" in message and "drop them from the set" in message
    # Nothing to undo, structurally: no workflow branch was ever cut.
    assert git.local_branches(root, "workflow/") == ()


def test_resolve_set_teaches_the_members(workspace: tuple[FakeForge, Path]) -> None:
    _fake, root = workspace
    with pytest.raises(_FAILURES) as caught:
        resolve_set(root, ("ghost",))
    assert "packages/core" in str(caught.value)
    # Bare names and full paths both resolve, dependency order held.
    ordered = resolve_set(root, ("tool", "packages/core"))
    assert [p.directory.name for p in ordered] == ["core", "tool"]


def test_order_topologically_puts_dependencies_first(
    workspace: tuple[FakeForge, Path],
) -> None:
    _fake, root = workspace
    packages = {p.directory.name: p for p in discover_packages(root)}
    ordered = order_topologically((packages["tool"], packages["core"]))
    assert [p.directory.name for p in ordered] == ["core", "tool"]


def test_a_member_released_alone_moves_no_floor(
    workspace: tuple[FakeForge, Path],
) -> None:
    _fake, root = workspace
    packages = {p.directory.name: p for p in discover_packages(root)}
    assert bump_set_floors(root, (MemberPlan(packages["tool"], "0.3.0"),)) == []
    assert git.is_clean(root)


def test_floors_rise_within_the_set_through_the_stamp_phase(
    workspace: tuple[FakeForge, Path],
) -> None:
    skip_unless_installed("python")
    _fake, root = workspace
    packages = {p.directory.name: p for p in discover_packages(root)}
    plans = (
        MemberPlan(packages["core"], "0.3.0"),
        MemberPlan(packages["tool"], "0.3.0"),
    )
    changed = bump_set_floors(root, plans)
    tool = root / "packages" / "tool"
    # python's stamp step raises the requirement, the base the edge.
    pyproject = (tool / "pyproject.toml").read_text()
    assert '"livery-core>=0.3.0,<0.4.0a0"' in pyproject
    assert sorted(changed) == ["packages/tool/pyproject.toml"]
    # The phase ran at the version each member declares: the release's
    # own stamp writes the new one.
    assert 'version = "0.2.0"' in pyproject


def _files(root: Path) -> dict[str, bytes]:
    """Every file under *root* outside ``.git``, by its path, to its bytes."""
    return {
        path.relative_to(root).as_posix(): path.read_bytes()
        for path in root.rglob("*")
        if path.is_file() and ".git" not in path.relative_to(root).parts
    }


def _past_the_refusal(_root: Path, _plans: tuple[MemberPlan, ...]) -> list[str]:
    raise AssertionError("the local act went past its refusal and wrote floors")


def test_the_local_act_refuses_an_edit_to_a_file_it_writes_and_writes_nothing(
    workspace: tuple[FakeForge, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    # The refusal first: core's pyproject has an edit of its own, which
    # the restore after the act would discard. The pyproject is one of
    # the files python's stamp writes.
    skip_unless_installed("python")
    _fake, root = workspace
    monkeypatch.setattr(
        "livery.extensions.workflow._release_driver.bump_set_floors", _past_the_refusal
    )
    _grow(root, "core", "feat: core grows (#1)")
    pyproject = root / "packages" / "core" / "pyproject.toml"
    pyproject.write_text(pyproject.read_text() + "# by hand\n")
    before = _files(root)
    with pytest.raises(_FAILURES) as caught:
        local_release(root, resolve_set(root, ("core",)))
    assert "packages/core/pyproject.toml" in str(caught.value)
    assert _files(root) == before
    assert git.dirty_paths(root) == ["packages/core/pyproject.toml"]


def test_the_local_act_refuses_a_first_releases_hand_made_changelog_and_keeps_it(
    workspace: tuple[FakeForge, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    # tool has never released, and its changelog, which HEAD lacks, was
    # written by hand: the rollback would delete it.
    _fake, root = workspace
    monkeypatch.setattr(
        "livery.extensions.workflow._release_driver.bump_set_floors", _past_the_refusal
    )
    _git(root, "tag", "-d", "packages/tool/v0.2.0")
    _git(root, "rm", "-q", "packages/tool/CHANGELOG.md")
    _git(root, "commit", "-m", "chore: tool has no changelog yet")
    changelog = root / "packages" / "tool" / "CHANGELOG.md"
    changelog.write_text("# Changelog\n\nWritten by hand.\n")
    before = _files(root)
    with pytest.raises(_FAILURES) as caught:
        local_release(root, resolve_set(root, ("tool",)))
    assert "packages/tool/CHANGELOG.md" in str(caught.value)
    assert _files(root) == before


def test_an_untracked_file_outside_what_the_local_act_writes_does_not_refuse(
    workspace: tuple[FakeForge, Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    skip_unless_installed("python")
    _fake, root = workspace
    _grow(root, "core", "feat: core grows (#1)")
    for stray in (root / "conanbuild.sh", root / "packages" / "core" / "notes.txt"):
        stray.write_text("stray\n")
    before = _files(root)
    monkeypatch.setattr(
        "livery.extensions.workflow._release_driver.validate_member",
        lambda _root, plan, dirs: None,
    )
    monkeypatch.setattr(
        "livery.workshop._lifecycle.build_release", lambda package, root, **kw: None
    )
    local_release(root, resolve_set(root, ("core",)))
    assert "would release: livery-core v0.2.1" in capsys.readouterr().out
    assert _files(root) == before
    assert sorted(git.dirty_paths(root)) == ["conanbuild.sh", "packages/core/notes.txt"]


def test_a_first_release_failing_its_legs_leaves_the_tree_as_it_was(
    workspace: tuple[FakeForge, Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    skip_unless_installed("python")
    # The fallback first: tool has never released, so prepare creates
    # its changelog, which HEAD lacks. The legs fail, and the rollback
    # removes that changelog and restores every file prepare edited.
    _fake, root = workspace
    _git(root, "tag", "-d", "packages/tool/v0.2.0")
    _git(root, "rm", "-q", "packages/tool/CHANGELOG.md")
    _git(root, "commit", "-m", "chore: tool has no changelog yet")
    _grow(root, "core", "feat: core grows (#1)")
    _grow(root, "tool", "feat: tool grows (#2)")
    before = _files(root)
    changelog = root / "packages" / "tool" / "CHANGELOG.md"
    created: list[bool] = []

    def _red(_root: Path, plan: MemberPlan, dirs: tuple[Path, ...]) -> None:
        created.append(changelog.is_file())
        raise SystemExit(f"{plan.package.name} isolated tests (head) failed")

    monkeypatch.setattr(
        "livery.extensions.workflow._release_driver.validate_member", _red
    )
    monkeypatch.setattr(
        "livery.workshop._lifecycle.build_release", lambda package, root, **kw: None
    )
    with pytest.raises(_FAILURES, match="livery-core isolated tests"):
        local_release(root, resolve_set(root, ("core", "tool")))
    assert created == [True]
    assert not changelog.exists()
    assert _files(root) == before
    assert git.is_clean(root)
    assert "could not restore" not in capsys.readouterr().out


def test_the_local_act_refuses_a_root_module_without_its_version_before_any_leg(
    workspace: tuple[FakeForge, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    skip_unless_installed("python")
    # Manifest-only stamping: a root __init__.py without literal __version__
    # no longer blocks local_release; legs run and the tree stays clean on return.
    _fake, root = workspace
    init = root / "packages" / "core" / "src" / "livery" / "core" / "__init__.py"
    kept = [
        line
        for line in init.read_text().splitlines()
        if not line.startswith("__version__")
    ]
    init.write_text("\n".join(kept) + "\n")
    _git(root, "commit", "-am", "refactor: core's root module keeps no version")
    _grow(root, "core", "feat: core grows (#1)")
    before = _files(root)
    legs: list[str] = []
    monkeypatch.setattr(
        "livery.extensions.workflow._release_driver.validate_member",
        lambda _root, plan, _dirs: legs.append(plan.package.name),
    )
    monkeypatch.setattr(
        "livery.workshop._lifecycle.build_release", lambda package, root, **kw: None
    )
    local_release(root, resolve_set(root, ("core",)))
    assert legs == ["livery-core"]
    assert _files(root) == before
    assert git.is_clean(root)


def test_a_rollback_that_cannot_restore_one_path_restores_the_rest_and_names_it(
    workspace: tuple[FakeForge, Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # Each member's pyproject is one of the files python's stamp writes.
    skip_unless_installed("python")
    _fake, root = workspace
    members = resolve_set(root, ("core", "tool"))
    core = root / "packages" / "core"
    tool = root / "packages" / "tool"
    before = {
        path: path.read_text()
        for path in (core / "pyproject.toml", tool / "pyproject.toml")
    }
    # What a prepare leaves: an entry in core's changelog, and both
    # members' versions stamped.
    stamped_changelog = (core / "CHANGELOG.md").read_text() + "\n## 9.9.9\n"
    (core / "CHANGELOG.md").write_text(stamped_changelog)
    for path, text in before.items():
        path.write_text(text.replace('"0.2.0"', '"9.9.9"'))
    refused = "packages/core/CHANGELOG.md"
    restore = git.restore

    def _refusing(at: Path, *paths: str) -> str:
        # git refuses a whole call for one path it cannot write.
        if refused in paths:
            return f"error: unable to unlink old '{refused}': Permission denied"
        return restore(at, *paths)

    monkeypatch.setattr(git, "restore", _refusing)
    rollback_prepare(root, members)
    assert {path: path.read_text() for path in before} == before
    assert (core / "CHANGELOG.md").read_text() == stamped_changelog
    out = capsys.readouterr().out
    named = [line for line in out.splitlines() if "packages/" in line]
    assert len(named) == 1 and refused in named[0]


def test_a_file_prepare_created_that_cannot_go_is_named_and_the_rest_go_back(
    workspace: tuple[FakeForge, Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from livery.workshop import release_manifest_path

    skip_unless_installed("python")
    _fake, root = workspace
    pyproject = root / "packages" / "core" / "pyproject.toml"
    before = pyproject.read_text()
    pyproject.write_text(before.replace('"0.2.0"', '"9.9.9"'))
    # A first release's manifest, which HEAD lacks, while another git
    # holds the index: git cannot take the manifest out of it.
    manifest_rel = release_manifest_path(("core",))
    manifest_path = root / manifest_rel
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    manifest_path.write_text("{}\n")
    unstage = git.unstage

    def _locked(at: Path, path: str) -> None:
        if path == manifest_rel:
            raise git.GitError(
                "fatal: Unable to create '.git/index.lock': File exists."
            )
        unstage(at, path)

    monkeypatch.setattr(git, "unstage", _locked)
    rollback_prepare(root, resolve_set(root, ("core",)))
    assert pyproject.read_text() == before
    assert manifest_path.is_file()
    lines = capsys.readouterr().out.splitlines()
    assert len(lines) == 1 and manifest_rel in lines[0]


def test_rollback_restores_exactly_what_prepare_writes(
    workspace: tuple[FakeForge, Path],
) -> None:
    skip_unless_installed("python")
    _fake, root = workspace
    members = resolve_set(root, ("core", "tool"))
    before = {
        path: path.read_text()
        for member in members
        for path in [
            member.directory / "CHANGELOG.md",
            member.directory / "pyproject.toml",
            *(
                [member.directory / "workshop.toml"]
                if (member.directory / "workshop.toml").is_file()
                else []
            ),
        ]
    }
    from livery.extensions.workflow._release import prepare_release

    prepare_release(root, "packages/core", "9.9.9")
    reported = bump_set_floors(
        root,
        (MemberPlan(members[0], "9.9.9"), MemberPlan(members[1], "9.9.9")),
    )
    assert reported
    rollback_prepare(root, members, reported)
    after = {path: path.read_text() for path in before}
    assert after == before
    assert git.is_clean(root)


def test_the_rollback_restores_a_reported_file_no_version_file_names(
    workspace: tuple[FakeForge, Path],
) -> None:
    # A stamp step may write a file of its own beyond the version files:
    # the rollback restores it because the phase reported it.
    _fake, root = workspace
    members = resolve_set(root, ("core",))
    own = root / "packages" / "core" / "VERSION.txt"
    own.write_text("0.2.0\n")
    _git(root, "add", "-A")
    _git(root, "commit", "-m", "chore: a file of the step's own")
    own.write_text("9.9.9\n")
    rollback_prepare(root, members, ["packages/core/VERSION.txt"])
    assert own.read_text() == "0.2.0\n"
    assert git.is_clean(root)


def test_rollback_restores_the_version_in_a_roots_init(
    workspace: tuple[FakeForge, Path],
) -> None:
    skip_unless_installed("python")
    # Manifest-only stamping: pyproject.toml is stamped and rolled back;
    # __init__.py is never mutated.
    _fake, root = workspace
    pyproject = root / "packages" / "core" / "pyproject.toml"
    init = root / "packages" / "core" / "src" / "livery" / "core" / "__init__.py"
    members = resolve_set(root, ("core",))
    from livery.extensions.workflow._release import prepare_release

    prepare_release(root, "packages/core", "9.9.9")
    assert 'version = "9.9.9"' in pyproject.read_text()
    assert '__version__ = "0.2.0"' in init.read_text()
    rollback_prepare(root, members)
    assert 'version = "0.2.0"' in pyproject.read_text()
    assert '__version__ = "0.2.0"' in init.read_text()
    assert git.is_clean(root)


def test_the_legs_follow_release_prove_package_over_workspace(
    workspace: tuple[FakeForge, Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from livery.extensions.workflow._release_driver import (
        proved_resolutions,
        validate_member,
    )

    skip_unless_installed("python")
    _fake, root = workspace
    core = resolve_set(root, ("core",))[0]
    ran: list[str] = []

    def _leg(
        package: object, root: Path, *, release_dirs: object, resolution: str
    ) -> dict[str, str]:
        ran.append(resolution)
        return {}

    monkeypatch.setattr("livery.extensions.python._backend.run_isolated_test", _leg)
    # The fallback first: neither contract lists any, so the floor and
    # the latest legs run, and no file is named.
    assert proved_resolutions(root, core) == (("floor", "latest"), "")
    validate_member(root, MemberPlan(core, "0.3.0"), ())
    assert ran == ["floor", "latest"]
    assert "[release] prove in" not in capsys.readouterr().out
    contract = core.directory / "workshop.toml"
    package_text = contract.read_text() if contract.is_file() else ""
    # The workspace lists the lock's resolution for every member.
    (root / "workshop.toml").write_text(
        '[workspace]\nextensions = ["python"]\n\n[release]\nprove = ["head"]\n'
    )
    assert proved_resolutions(root, core) == (("head",), "workshop.toml")
    ran.clear()
    validate_member(root, MemberPlan(core, "0.3.0"), ())
    assert ran == ["head"]
    assert (
        "  livery-core: [release] prove in workshop.toml lists head\n"
        in capsys.readouterr().out
    )
    # A package's own list wins, and its legs run floor first whatever
    # the order it lists them in.
    contract.write_text(package_text + '\n[release]\nprove = ["head", "floor"]\n')
    assert proved_resolutions(root, core) == (
        ("floor", "head"),
        "packages/core/workshop.toml",
    )
    ran.clear()
    validate_member(root, MemberPlan(core, "0.3.0"), ())
    assert ran == ["floor", "head"]
    # An empty list runs no leg, and says so.
    contract.write_text(package_text + "\n[release]\nprove = []\n")
    ran.clear()
    validate_member(root, MemberPlan(core, "0.3.0"), ())
    assert ran == []
    assert (
        "  livery-core: [release] prove in packages/core/workshop.toml lists"
        " nothing, so no leg runs\n" in capsys.readouterr().out
    )


def test_validate_member_skips_a_member_with_no_isolated_test(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from livery.extensions.workflow._release_driver import validate_member

    # A C++ package: cpp adds no isolated test.
    directory = tmp_path / "packages" / "lib"
    directory.mkdir(parents=True)
    package = Package(
        directory=directory,
        path="packages/lib",
        name="acme-lib",
        depends=(),
        extensions=("cpp",),
    )
    validate_member(tmp_path, MemberPlan(package=package, version="0.1.0"), ())
    out = capsys.readouterr().out
    assert "isolated legs skip (its extensions add no isolated test" in out


def test_the_base_gate_refuses_red_and_teaches(
    workspace: tuple[FakeForge, Path],
) -> None:
    fake, root = workspace
    sha = git.remote_head(root, "main")
    fake.push(OWNER, NAME, "main", outcome="failure", sha=sha)
    fake.settle(OWNER, NAME, sha)
    repo = fake.repository(OWNER, NAME)
    with pytest.raises(_FAILURES) as caught:
        require_verified_base(repo, root, "main")
    message = str(caught.value)
    assert "red" in message and "force-unverified-base" in message
    # And force is the taught override, skipping the wait entirely.
    require_verified_base(repo, root, "main", force=True)


def test_the_base_gate_fails_open_when_the_forge_is_unreachable(
    workspace: tuple[FakeForge, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    fake, root = workspace
    repo = fake.repository(OWNER, NAME)

    def _down(sha: str):
        raise RuntimeError("down")

    monkeypatch.setattr(repo.checks, "status", _down)
    require_verified_base(repo, root, "main")  # returns; the engine's story


def test_local_release_reports_builds_and_restores(
    workspace: tuple[FakeForge, Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    skip_unless_installed("python")
    _fake, root = workspace
    _grow(root, "core", "feat: core grows (#1)")
    _grow(root, "tool", "feat: tool grows (#2)")
    validated: list[str] = []
    monkeypatch.setattr(
        "livery.extensions.workflow._release_driver.validate_member",
        lambda _root, plan, dirs: validated.append(plan.package.name),
    )
    monkeypatch.setattr(
        "livery.workshop._lifecycle.build_release", lambda package, root, **kw: None
    )
    members = resolve_set(root, ("core", "tool"))
    local_release(root, members)
    out = capsys.readouterr().out
    assert "would release: livery-core v0.2.1, livery-tool v0.2.1" in out
    assert validated == ["livery-core", "livery-tool"]
    assert git.is_clean(root)  # the stamps rolled back


def test_a_local_rehearsal_reads_the_receipts_a_wave_cut_since_the_last_fetch(
    workspace: tuple[FakeForge, Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    skip_unless_installed("python")
    # The fallback first: an origin this checkout cannot reach leaves
    # the derivation to its own tags, and says so.
    _fake, root = workspace
    _grow(root, "core", "feat: core grows (#1)")
    _git(root, "push", "origin", "main")
    monkeypatch.setattr(
        "livery.extensions.workflow._release_driver.validate_member",
        lambda _root, plan, dirs: None,
    )
    monkeypatch.setattr(
        "livery.workshop._lifecycle.build_release", lambda package, root, **kw: None
    )
    origin = subprocess.run(
        ["git", "remote", "get-url", "origin"],
        cwd=root,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    _git(root, "remote", "set-url", "origin", str(root.parent / "gone.git"))
    local_release(root, resolve_set(root, ("core",)))
    out = capsys.readouterr().out
    assert "origin could not be fetched" in out
    assert "would release: livery-core v0.2.1" in out
    # A wave elsewhere cuts core's receipt at that commit; this checkout
    # has not fetched it, and the rehearsal reads it all the same.
    _git(root, "remote", "set-url", "origin", origin)
    other = root.parent / "other"
    _git(root.parent, "clone", origin, "other")
    _git(other, "tag", "packages/core/v0.3.0")
    _git(other, "push", "origin", "packages/core/v0.3.0")
    with pytest.raises(_FAILURES, match=r"nothing unreleased touches: core\."):
        local_release(root, resolve_set(root, ("core",)))
    assert git.is_clean(root)


def test_a_failing_member_rolls_the_whole_prepare_back(
    workspace: tuple[FakeForge, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    fake, root = workspace
    _grow(root, "core", "feat: core grows (#1)")
    _grow(root, "tool", "feat: tool grows (#2)")
    _git(root, "push", "origin", "main")
    wire_pushes(monkeypatch, fake, OWNER, NAME)
    sha = git.remote_head(root, "main")
    fake.push(OWNER, NAME, "main", sha=sha)
    fake.settle(OWNER, NAME, sha)

    def _explode(_root: Path, plan: MemberPlan, dirs: tuple[Path, ...]) -> None:
        if plan.package.name == "livery-tool":
            raise SystemExit("tool validation failed")

    monkeypatch.setattr(
        "livery.extensions.workflow._release_driver.validate_member", _explode
    )
    driver = ReleaseDriver(
        root,
        fake.repository(OWNER, NAME),
        resolve_set(root, ("core", "tool")),
        armed=False,
    )
    with pytest.raises(_FAILURES):
        driver.prepare()
    # The base is restored exactly: clean tree, on main, no branch.
    assert git.current_branch(root) == "main"
    assert git.is_clean(root)
    assert not git.local_branch_exists(root, driver.branch)


def test_the_driver_prepares_commits_and_the_engine_lands_it(
    workspace: tuple[FakeForge, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    skip_unless_installed("python")
    fake, root = workspace
    _grow(root, "core", "feat: core grows (#1)")
    _grow(root, "tool", "feat: tool grows (#2)")
    _git(root, "push", "origin", "main")
    wire_pushes(monkeypatch, fake, OWNER, NAME)
    sha = git.remote_head(root, "main")
    fake.push(OWNER, NAME, "main", sha=sha)
    fake.settle(OWNER, NAME, sha)
    monkeypatch.setattr(
        "livery.extensions.workflow._release_driver.validate_member",
        lambda _root, plan, dirs: None,
    )
    members = resolve_set(root, ("core", "tool"))
    driver = ReleaseDriver(
        root, fake.repository(OWNER, NAME), members, armed=True, wave_timeout=0
    )
    run_workflow(driver, fake.repository(OWNER, NAME), root, current_user="fake-user")
    pr = fake.repository(OWNER, NAME).pr.get(1)
    assert pr is not None and pr.merged
    assert pr.title == "chore(release): released livery-core v0.2.1, livery-tool v0.2.1"
    assert "- **livery-core** v0.2.1" in pr.body
    assert f"Changelog-At: {sha}" in pr.body
    assert "Mined-At:" not in pr.body
    # The act returned to main and dropped its local copy of the
    # reserved branch; origin's copy under the pull request holds it.
    assert git.current_branch(root) == "main"
    assert not git.local_branch_exists(root, driver.branch)
    subjects = git.log_paths(root, f"origin/main..origin/{driver.branch}", (".",))
    assert subjects == (
        "chore(release): livery-tool v0.2.1",
        "chore(release): livery-core v0.2.1",
    )
    tool_pyproject = git.file_at(
        root, f"origin/{driver.branch}", "packages/tool/pyproject.toml"
    )
    assert '"livery-core>=0.2.1,<0.3.0a0"' in tool_pyproject


def test_an_armed_release_follows_its_pull_request_and_then_the_wave(
    workspace: tuple[FakeForge, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """From main: the pull request to its squash, then the wave to its verdict."""
    from types import SimpleNamespace

    from livery.extensions.workflow import _release_driver, _workflow_engine

    skip_unless_installed("python")
    fake, root = workspace
    _grow(root, "core", "feat: core grows (#1)")
    _git(root, "push", "origin", "main")
    wire_pushes(monkeypatch, fake, OWNER, NAME)
    sha = git.remote_head(root, "main")
    fake.push(OWNER, NAME, "main", sha=sha)
    fake.settle(OWNER, NAME, sha)
    monkeypatch.setattr(
        "livery.extensions.workflow._release_driver.validate_member",
        lambda _root, plan, dirs: None,
    )
    merged = iter([False, True])
    monkeypatch.setattr(
        _workflow_engine, "_merged", lambda repo, git, branch: next(merged)
    )
    followed: list[tuple[str, float]] = []

    def following(repo: object, branch: str, git: object, **kw: float) -> None:
        followed.append((branch, kw["timeout"]))

    monkeypatch.setattr(
        "livery.extensions.workflow._verdict.follow_pull_request", following
    )
    run = SimpleNamespace(id=7, status="completed", url="https://forge.test/run/7")
    monkeypatch.setattr(
        _release_driver,
        "await_wave",
        lambda repo, *, before, timeout, transient, merge_sha="": 7,
    )
    monkeypatch.setattr(_release_driver, "_wave_runs", lambda repo: (run,))
    watched: list[tuple[str, int]] = []

    def watching(repo: object, point: str, seen: object, **kw: float) -> int:
        watched.append((point, seen.id))  # type: ignore[attr-defined]
        return 0

    monkeypatch.setattr("livery.workshop._ci_tasks.follow_run", watching)
    members = resolve_set(root, ("core",))
    driver = ReleaseDriver(
        root, fake.repository(OWNER, NAME), members, armed=True, wave_timeout=90
    )
    run_workflow(driver, fake.repository(OWNER, NAME), root, current_user="fake-user")
    assert followed == [(driver.branch, 90.0)]
    assert watched == [("release", 7)]
    assert git.current_branch(root) == "main"
    # A red wave ends the act with the wave's exit, and everything the
    # release caused joins its own trace before that: a red wave's
    # timeline is the one most worth having. The walk starts at the
    # release branch's commit, whose merge commit it hops to, never at
    # whatever main's tip happens to be.
    chained: list[str] = []

    def chaining(repo: object, git: object, *, commit: str = "", depth: int = 2) -> str:
        chained.append(commit)
        return "profile: the chain joins this trace"

    monkeypatch.setattr("livery.workshop._traces.drop_chain", chaining)
    monkeypatch.setattr("livery.workshop._ci_tasks.follow_run", lambda *a, **k: 13)
    with pytest.raises(SystemExit) as caught:
        driver.on_merged()
    assert caught.value.code == 13
    assert chained == [git.sha_of(root, driver.branch)]
    assert chained[0] != git.head_sha(root)


def test_on_merged_does_not_exclude_already_started_wave_on_merge_sha(
    workspace: tuple[FakeForge, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A push-triggered release.yml already on merge_sha is followed, not ignored."""
    from types import SimpleNamespace

    from livery.extensions.workflow import _release_driver

    fake, root = workspace
    members = resolve_set(root, ("core",))
    driver = ReleaseDriver(
        root, fake.repository(OWNER, NAME), members, armed=True, wave_timeout=90
    )
    old_run = SimpleNamespace(
        id=10, head_sha="0" * 40, status="completed", url="https://forge.test/run/10"
    )
    merge_sha = "a" * 40
    merge_run = SimpleNamespace(
        id=11, head_sha=merge_sha, status="in_progress", url="https://forge.test/run/11"
    )
    monkeypatch.setattr(driver, "_merge_sha", lambda: merge_sha)
    monkeypatch.setattr(
        _release_driver, "_wave_runs", lambda repo: (old_run, merge_run)
    )
    seen_before: list[set[int]] = []

    def fake_await(
        repo: object,
        *,
        before: set[int],
        timeout: float,
        transient: object,
        merge_sha: str = "",
    ) -> int:
        seen_before.append(set(before))
        return 11

    monkeypatch.setattr(_release_driver, "await_wave", fake_await)
    monkeypatch.setattr("livery.workshop._ci_tasks.follow_run", lambda *a, **k: 0)
    monkeypatch.setattr("livery.workshop._traces.drop_chain", lambda *a, **k: "")
    driver.on_merged()
    assert seen_before == [{10}]


def test_a_release_already_stamped_on_the_base_reprepares_cleanly(
    workspace: tuple[FakeForge, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    skip_unless_installed("python")
    # A release squash-merged but never published leaves main carrying
    # the stamped versions and entries; re-preparing is the recovery,
    # and a member whose stamp produces no diff is that state, not a
    # fault ("nothing to commit" once failed the whole re-run here).
    fake, root = workspace
    _grow(root, "core", "feat: core grows (#1)")
    _git(root, "push", "origin", "main")
    wire_pushes(monkeypatch, fake, OWNER, NAME)
    sha = git.remote_head(root, "main")
    fake.push(OWNER, NAME, "main", sha=sha)
    fake.settle(OWNER, NAME, sha)
    monkeypatch.setattr(
        "livery.extensions.workflow._release_driver.validate_member",
        lambda _root, plan, dirs: None,
    )
    members = resolve_set(root, ("core",))
    driver = ReleaseDriver(
        root, fake.repository(OWNER, NAME), members, armed=True, wave_timeout=0
    )
    run_workflow(driver, fake.repository(OWNER, NAME), root, current_user="fake-user")
    # The squash landed the stamps on main; the publish never ran, so
    # a second armed run re-prepares the same release. The merged
    # branch is gone both sides (the forge deletes on merge, and the
    # taught recovery is fm workflow.abort locally).
    assert git.current_branch(root) == "main"
    _git(root, "merge", "--squash", "origin/workflow/release/core")
    _git(root, "commit", "-m", "chore(release): released livery-core v0.2.1 (#1)")
    _git(root, "push", "origin", "main")
    _git(root, "push", "origin", "--delete", "workflow/release/core")
    fake.repository(OWNER, NAME).delete_branch("workflow/release/core")
    sha = git.remote_head(root, "main")
    fake.push(OWNER, NAME, "main", sha=sha)
    fake.settle(OWNER, NAME, sha)
    members = resolve_set(root, ("core",))
    driver = ReleaseDriver(
        root, fake.repository(OWNER, NAME), members, armed=True, wave_timeout=0
    )
    run_workflow(driver, fake.repository(OWNER, NAME), root, current_user="fake-user")
    pr = fake.repository(OWNER, NAME).pr.get(2)
    assert pr is not None
    assert "livery-core v0.2.1" in pr.title
    # The re-prepared branch touches no changelog (the stamps were on
    # the base), so the manifest is what names the set to the squash's
    # discovery.
    from livery.workshop._publish import read_manifest, release_manifest_path

    wave_manifest = release_manifest_path(("core",))
    recorded = read_manifest(
        git.file_at(root, f"origin/{driver.branch}", wave_manifest)
    )
    assert recorded == (("core", "0.2.1"),)
    # The same members at the same versions, and still a commit: the
    # manifest records the point this prepare mined at, so the branch
    # touches it (a forge refuses a pull request with no commits) and
    # the dispatch finds this squash, never the abandoned one, as the
    # last commit touching it.
    import json

    branch_manifest = json.loads(
        git.file_at(root, f"origin/{driver.branch}", wave_manifest)
    )
    assert branch_manifest["mined-at"] == sha
    touched = subprocess.run(
        [
            "git",
            "log",
            "--format=%H",
            f"{sha}..origin/{driver.branch}",
            "--",
            wave_manifest,
        ],
        cwd=root,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.split()
    assert touched


def test_recovery_reads_the_branch_and_rebuilds_nothing(
    workspace: tuple[FakeForge, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    skip_unless_installed("python")
    fake, root = workspace
    _grow(root, "core", "feat: core grows (#1)")
    _grow(root, "tool", "feat: tool grows (#2)")
    _git(root, "push", "origin", "main")
    wire_pushes(monkeypatch, fake, OWNER, NAME)
    sha = git.remote_head(root, "main")
    fake.push(OWNER, NAME, "main", sha=sha)
    fake.settle(OWNER, NAME, sha)
    monkeypatch.setattr(
        "livery.extensions.workflow._release_driver.validate_member",
        lambda _root, plan, dirs: None,
    )
    members = resolve_set(root, ("core", "tool"))
    driver = ReleaseDriver(root, fake.repository(OWNER, NAME), members, armed=False)
    first = driver.prepare()
    assert first is not None
    assert f"Changelog-At: {sha}" in first.body
    assert "Mined-At:" not in first.body
    rebuilt: list[str] = []
    monkeypatch.setattr(
        "livery.extensions.workflow._release_driver.derive_plans",
        lambda _root, _members: rebuilt.append("derived"),
    )
    again = ReleaseDriver(root, fake.repository(OWNER, NAME), members, armed=False)
    recovered = again.prepare()
    assert recovered is not None
    assert recovered.title == first.title  # from the ref, not the tree
    assert f"Changelog-At: {sha}" in recovered.body
    assert "Mined-At:" not in recovered.body
    assert rebuilt == []  # recovery derives nothing


def test_recovery_survives_a_rider_and_a_hand_edited_entry(
    workspace: tuple[FakeForge, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    skip_unless_installed("python")
    # Finding 12's scenario, on the fixed shape: the title rebuilds
    # from the branch's changelogs, so a rider commit (even with the
    # reserved prefix) never enters it, and hand-editing an entry on
    # the prepared branch is a supported flow.
    fake, root = workspace
    _grow(root, "core", "feat: core grows (#1)")
    _git(root, "push", "origin", "main")
    wire_pushes(monkeypatch, fake, OWNER, NAME)
    sha = git.remote_head(root, "main")
    fake.push(OWNER, NAME, "main", sha=sha)
    fake.settle(OWNER, NAME, sha)
    monkeypatch.setattr(
        "livery.extensions.workflow._release_driver.validate_member",
        lambda _root, plan, dirs: None,
    )
    members = resolve_set(root, ("core",))
    driver = ReleaseDriver(root, fake.repository(OWNER, NAME), members, armed=False)
    first = driver.prepare()
    assert first is not None
    changelog = root / "packages" / "core" / "CHANGELOG.md"
    edited = changelog.read_text().replace("- what changed", "- The 0.3.0 story, told")
    assert edited != changelog.read_text()
    changelog.write_text(edited)
    (root / "uv.lock.marker").write_text("a rider\n")
    _git(root, "add", "-A")
    _git(root, "commit", "-m", "chore(release): the lock records something")
    again = ReleaseDriver(root, fake.repository(OWNER, NAME), members, armed=False)
    recovered = again.prepare()
    assert recovered is not None
    assert recovered.title == first.title
    assert "the lock records" not in recovered.title


def test_recovery_refuses_a_prepared_branch_whose_base_moved(
    workspace: tuple[FakeForge, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    skip_unless_installed("python")
    # Issue #161: reusing prepared commits after main advanced would
    # release code the entries never mined; the recovery refuses and
    # teaches the abandon-and-rerun path instead.
    fake, root = workspace
    _grow(root, "core", "feat: core grows (#1)")
    _git(root, "push", "origin", "main")
    wire_pushes(monkeypatch, fake, OWNER, NAME)
    sha = git.remote_head(root, "main")
    fake.push(OWNER, NAME, "main", sha=sha)
    fake.settle(OWNER, NAME, sha)
    monkeypatch.setattr(
        "livery.extensions.workflow._release_driver.validate_member",
        lambda _root, plan, dirs: None,
    )
    members = resolve_set(root, ("core",))
    driver = ReleaseDriver(root, fake.repository(OWNER, NAME), members, armed=False)
    assert driver.prepare() is not None
    _git(root, "checkout", "main")
    moved = root / "packages" / "core" / "src" / "livery" / "core" / "moved.py"
    moved.write_text("y = 2\n")
    _git(root, "add", "-A")
    _git(root, "commit", "-m", "feat: main moves on (#9)")
    _git(root, "push", "origin", "main")
    _git(root, "checkout", driver.branch)
    again = ReleaseDriver(root, fake.repository(OWNER, NAME), members, armed=False)
    with pytest.raises(_FAILURES) as caught:
        again.prepare()
    assert "moved past this prepared release" in str(caught.value)


def test_release_name_sorts_its_members() -> None:
    assert release_name(("workshop", "forge")) == "release/forge+workshop"
    # A long set is named by its size and a digest: short whatever its
    # size, and the same set earns the same name in any order.
    many = tuple(f"extensions/tool-{index}" for index in range(15))
    named = release_name(many)
    assert re.fullmatch(r"release/15-packages-[0-9a-f]{12}", named), named
    assert release_name(tuple(reversed(many))) == named
    assert release_name(many[:-1]) != named


def test_the_base_gate_timeout_names_failed_run_creation(
    workspace: tuple[FakeForge, Path],
) -> None:
    # A tip the forge never mints a run for: not started and hanging
    # are different problems, and this timeout names run creation.
    fake, root = workspace
    repo = fake.repository(OWNER, NAME)
    with pytest.raises(_FAILURES) as caught:
        require_verified_base(repo, root, "main", timeout=0.2, poll=0.01)
    message = str(caught.value)
    assert "never got a CI run" in message
    assert "fresh push event" in message


def test_the_base_gate_timeout_names_the_runners_when_a_run_hangs(
    workspace: tuple[FakeForge, Path],
) -> None:
    # A run exists and never finishes: the reader goes to the
    # runners, not to minting push events.
    fake, root = workspace
    repo = fake.repository(OWNER, NAME)
    git.fetch(root)
    fake.push(OWNER, NAME, "main", sha=git.remote_head(root, "main"))
    with pytest.raises(_FAILURES) as caught:
        require_verified_base(repo, root, "main", timeout=0.2, poll=0.01)
    message = str(caught.value)
    assert "never went green" in message and "runners" in message


def test_derive_plans_judges_by_tags_not_the_stamp(
    workspace: tuple[FakeForge, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    # The stranded shape: stamped and written, never tagged. The set
    # must still release; only the tag is the receipt.
    _fake, root = workspace
    packages = {p.directory.name: p for p in discover_packages(root)}
    monkeypatch.setattr(
        "livery.extensions.workflow._release_driver.derive_version",
        lambda root, package, released="": "0.9.0",
    )
    plans = derive_plans(root, (packages["core"],))
    assert plans and plans[0].version == "0.9.0"


def test_a_set_s_commits_are_read_once_a_package(
    workspace: tuple[FakeForge, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    _fake, root = workspace
    _grow(root, "core", "feat!: core breaks (#1)")
    read: list[str] = []

    def counted(root: Path, package: Package, *, released: str = "") -> str:
        read.append(package.member)
        return derive_version(root, package, released=released)

    monkeypatch.setattr(_release_driver, "derive_version", counted)
    # The break crosses tool's bound on core, so the set widens and is judged again.
    plans = derive_plans(root, resolve_set(root, ("core",)))
    assert [(p.package.member, p.version) for p in plans] == [
        ("core", "0.3.0"),
        ("tool", "0.2.1"),
    ]
    assert sorted(read) == ["core", "tool"]
    read.clear()
    members = _release_driver.unreleased_members(root)
    assert [p.member for p in members] == ["core", "tool"]
    assert sorted(read) == ["core", "tool"]


def test_the_driver_builds_the_whole_set_before_any_leg(
    workspace: tuple[FakeForge, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    skip_unless_installed("python")
    # The legs' find-links name each sibling's dist, so a two-member
    # set must build both wheels before either member's legs run.
    fake, root = workspace
    _grow(root, "core", "feat: core grows (#1)")
    _grow(root, "tool", "feat: tool grows (#2)")
    _git(root, "push", "origin", "main")
    wire_pushes(monkeypatch, fake, OWNER, NAME)
    sha = git.remote_head(root, "main")
    fake.push(OWNER, NAME, "main", sha=sha)
    fake.settle(OWNER, NAME, sha)
    events: list[str] = []
    monkeypatch.setattr(
        "livery.workshop._lifecycle.build_release",
        lambda package, root, **kw: events.append(f"build:{package.name}"),
    )

    def _leg(package: Package, root: Path, **kw: object) -> dict[str, str]:
        events.append(f"leg:{package.name}")
        return {}

    monkeypatch.setattr("livery.workshop._lifecycle.isolated_test", _leg)
    driver = ReleaseDriver(
        root,
        fake.repository(OWNER, NAME),
        resolve_set(root, ("core", "tool")),
        armed=False,
    )
    assert driver.prepare() is not None
    first_leg = next(i for i, e in enumerate(events) if e.startswith("leg:"))
    builds_before = {e for e in events[:first_leg] if e.startswith("build:")}
    assert builds_before == {"build:livery-core", "build:livery-tool"}


def test_a_verified_tip_tree_lets_the_release_start_without_waiting(
    workspace: tuple[FakeForge, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    fake, root = workspace
    sha = git.remote_head(root, "main")
    # The push CI is red, which alone would refuse; the proved record vouches.
    fake.push(OWNER, NAME, "main", outcome="failure", sha=sha)
    fake.settle(OWNER, NAME, sha)
    repo = fake.repository(OWNER, NAME)
    asked: list[str] = []

    def _proved(root: Path, base: str) -> tuple[bool, str]:
        asked.append(base)
        return True, ""

    monkeypatch.setattr("livery.workshop._proved.base_proved", _proved)
    require_verified_base(repo, root, "main")  # returns at once
    assert asked == ["main"]
    # When not proved: the red push CI decides again.
    monkeypatch.setattr(
        "livery.workshop._proved.base_proved", lambda root, base: (False, "")
    )
    with pytest.raises(_FAILURES):
        require_verified_base(repo, root, "main")


def test_a_release_title_names_its_members_until_it_would_pass_the_limit() -> None:
    from livery.extensions.workflow._release_driver import TITLE_LIMIT, release_title

    one = release_title([("livery-core", "0.3.0")])
    assert one == "chore(release): released livery-core v0.3.0"
    twelve = [(f"livery-extensions-member-{n}", "0.1.0") for n in range(12)]
    counted = release_title(twelve)
    assert counted == "chore(release): released 12 packages"
    assert len(counted) <= TITLE_LIMIT
    # At the limit the members are named; one character past it, counted.
    name = "x" * (TITLE_LIMIT - len("chore(release): released  v1.0.0"))
    assert release_title([(name, "1.0.0")]).endswith(f"{name} v1.0.0")
    assert release_title([(name + "y", "1.0.0")]) == (
        "chore(release): released 1 package"
    )


def test_the_isolated_legs_run_in_the_listed_order_with_the_sets_dist_directories(
    workspace: tuple[FakeForge, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    from livery.extensions.workflow._release_driver import _wheel_dists, validate_member

    skip_unless_installed("python")
    fake, root = workspace
    packages = {p.directory.name: p for p in discover_packages(root)}
    core, tool = packages["core"], packages["tool"]
    # The edge first: a member whose build writes nothing to dist/ (a
    # conan member's) has no directory for a leg to search, so the
    # set's directories are the ones its builds left, in set order.
    native = Package(
        directory=root / "packages" / "native",
        path="packages/native",
        name="livery-native",
        depends=(),
        extensions=("cmake", "conan"),
    )
    dists = (core.directory / "dist", tool.directory / "dist")
    plans = (
        MemberPlan(core, "0.3.0"),
        MemberPlan(native, "0.1.0"),
        MemberPlan(tool, "0.3.0"),
    )
    assert _wheel_dists(plans) == ()
    for dist in dists:
        dist.mkdir()
    assert _wheel_dists(plans) == dists
    # One member's legs: the floor leg, then the latest leg, each handed
    # the directories as given.
    legs: list[tuple[str, str, tuple[Path, ...]]] = []

    def _leg(
        package: Package, root: Path, *, resolution: str, release_dirs: tuple[Path, ...]
    ) -> dict[str, str]:
        legs.append((package.name, resolution, release_dirs))
        return {}

    monkeypatch.setattr("livery.workshop._lifecycle.isolated_test", _leg)
    validate_member(root, MemberPlan(core, "0.3.0"), dists)
    assert legs == [
        ("livery-core", "floor", dists),
        ("livery-core", "latest", dists),
    ]
    # The driver hands every member's legs the whole set's directories,
    # member after member in set order.
    legs.clear()
    _grow(root, "core", "feat: core grows (#1)")
    _grow(root, "tool", "feat: tool grows (#2)")
    _git(root, "push", "origin", "main")
    wire_pushes(monkeypatch, fake, OWNER, NAME)
    sha = git.remote_head(root, "main")
    fake.push(OWNER, NAME, "main", sha=sha)
    fake.settle(OWNER, NAME, sha)

    def _build(package: Package, root: Path, *, epoch: int = 0) -> Path:
        # A build writes the member's dist/, which a find-links names.
        dist = package.directory / "dist"
        dist.mkdir(exist_ok=True)
        return dist

    for dist in dists:
        dist.rmdir()
    monkeypatch.setattr("livery.workshop._lifecycle.build_release", _build)
    driver = ReleaseDriver(
        root,
        fake.repository(OWNER, NAME),
        resolve_set(root, ("core", "tool")),
        armed=False,
    )
    assert driver.prepare() is not None
    assert legs == [
        ("livery-core", "floor", dists),
        ("livery-core", "latest", dists),
        ("livery-tool", "floor", dists),
        ("livery-tool", "latest", dists),
    ]


def test_each_leg_reports_what_it_resolved_per_co_member_and_sibling(
    workspace: tuple[FakeForge, Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from livery.extensions.workflow._release_driver import validate_member

    skip_unless_installed("python")
    _fake, root = workspace
    packages = {p.directory.name: p for p in discover_packages(root)}
    core, tool = packages["core"], packages["tool"]
    # The edge first: a leg that resolved no sibling says so.
    monkeypatch.setattr(
        "livery.workshop._lifecycle.isolated_test",
        lambda package, root, **kw: {"livery-core": "0.3.0", "packaging": "25.0"},
    )
    validate_member(root, MemberPlan(core, "0.3.0"), ())
    out = capsys.readouterr().out
    assert "  livery-core floor leg: no siblings\n" in out
    assert "  livery-core latest leg: no siblings\n" in out
    # Each leg names every sibling it resolved, by name and version, and
    # neither the member itself nor a third-party distribution.
    resolved = {
        "livery-core": "0.2.0",
        "livery-tool": "0.3.0",
        "packaging": "25.0",
    }
    monkeypatch.setattr(
        "livery.workshop._lifecycle.isolated_test", lambda package, root, **kw: resolved
    )
    validate_member(root, MemberPlan(tool, "0.3.0"), ())
    out = capsys.readouterr().out
    assert "  livery-tool floor leg: livery-core 0.2.0\n" in out
    assert "  livery-tool latest leg: livery-core 0.2.0\n" in out
    assert out.index("floor leg") < out.index("latest leg")


def test_the_publish_verb_asks_each_member_s_probe_once_through_its_extensions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The wave polls one probe per member, the one its extensions answer."""
    from livery.extensions.workflow import _release_driver
    from livery.workshop import _lifecycle, _publish

    (tmp_path / "workshop.toml").write_text("[workspace]\n")
    monkeypatch.setattr(
        "livery.workshop._extensions.workspace_root", lambda start=None: tmp_path
    )
    monkeypatch.setenv("PYTHON_REGISTRY_URL", "https://idx.example/simple")
    monkeypatch.setenv("PYTHON_PUBLISH_INDEX", "https://idx.example/")
    monkeypatch.setenv("PYTHON_REGISTRY_TOKEN", "t")
    asked: list[str] = []

    class _Probe:
        def versions(self, name: str) -> tuple[str, ...]:
            return (name,)

    def _answered(package: Package) -> _Probe:
        asked.append(package.path)
        return _Probe()

    monkeypatch.setattr(_lifecycle, "registry", _answered)
    members = [
        Package(
            directory=tmp_path / "packages" / name,
            path=f"packages/{name}",
            name=f"livery-{name}",
            depends=(),
            extensions=("python",),
        )
        for name in ("core", "tool")
    ]
    polled: list[object] = []

    def _wave(
        root: Path,
        registry_for: Callable[[Package], _publish.Registry],
        **_kwargs: object,
    ) -> tuple[()]:
        assert root == tmp_path
        for package in (*members, *members):
            polled.append(registry_for(package))
        return ()

    monkeypatch.setattr(_publish, "publish_release", _wave)
    _release_driver.workflow_release_publish(prebuilt=True)
    assert asked == ["packages/core", "packages/tool"]
    # The second ask of each member polls the probe the first one built.
    assert polled[0] is polled[2] and polled[1] is polled[3]


def test_local_release_keep_going_validates_every_member_and_rolls_back(
    workspace: tuple[FakeForge, Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    skip_unless_installed("python")
    _fake, root = workspace
    # Add a third member so we have pass + two failures in one set.
    member(root, "extra")
    _git(root, "add", "-A")
    _git(root, "commit", "-m", "chore: add extra")
    _git(root, "tag", "packages/extra/v0.2.0")
    _grow(root, "core", "feat: core grows (#1)")
    _grow(root, "tool", "feat: tool grows (#2)")
    _grow(root, "extra", "feat: extra grows (#3)")
    before = _files(root)

    monkeypatch.setattr(
        "livery.workshop._lifecycle.build_release", lambda package, root, **kw: None
    )
    visited: list[str] = []

    def _validate(_root: Path, plan: MemberPlan, _dirs: tuple[Path, ...]) -> None:
        visited.append(plan.package.name)
        if plan.package.name == "livery-core":
            raise Failed("core wheel import failed")
        if plan.package.name == "livery-tool":
            raise SystemExit("tool isolated test failed")

    monkeypatch.setattr(
        "livery.extensions.workflow._release_driver.validate_member", _validate
    )
    members = resolve_set(root, ("core", "tool", "extra"))
    with pytest.raises(_FAILURES) as caught:
        local_release(root, members, keep_going=True)
    assert set(visited) == {"livery-core", "livery-tool", "livery-extra"}
    message = str(caught.value)
    assert "validated 1/3 member(s); 2 failed" in message
    assert "livery-core v0.2.1: core wheel import failed" in message
    assert "livery-tool v0.2.1: tool isolated test failed" in message
    assert _files(root) == before
    assert git.is_clean(root)

    # When every member passes with keep_going=True, prints the 0-failed summary.
    monkeypatch.setattr(
        "livery.extensions.workflow._release_driver.validate_member",
        lambda _root, _plan, _dirs: None,
    )
    capsys.readouterr()
    local_release(root, members, keep_going=True)
    out = capsys.readouterr().out
    assert "validated 3/3 member(s); 0 failed" in out
    assert _files(root) == before


def test_all_unreleased_and_keep_going_cli_validation(
    workspace: tuple[FakeForge, Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from livery.extensions.workflow import _release_driver

    skip_unless_installed("python")
    _fake, root = workspace
    # Add an internal publish=false package and an unversioned site package;
    # neither should be picked up by --all-unreleased or releasable_members.
    member(root, "internal")
    internal_contract = root / "packages" / "internal" / "workshop.toml"
    internal_contract.write_text("[release]\npublish = false\n")
    site_dir = root / "packages" / "site"
    site_dir.mkdir(parents=True)
    (site_dir / "workshop.toml").write_text('name = "livery-site"\n')
    _git(root, "add", "-A")
    _git(root, "commit", "-m", "chore: add internal and site")

    monkeypatch.setattr(
        "livery.workshop._extensions.workspace_root", lambda start=None: root
    )

    # --all-unreleased combined with positional paths refuses cleanly.
    with pytest.raises(_FAILURES, match="either package names or --all-unreleased"):
        _release_driver.workflow_release("core", all_unreleased=True)

    # Zero unreleased releasable packages returns cleanly with a clear message.
    assert _release_driver.unreleased_members(root) == ()
    capsys.readouterr()
    _release_driver.workflow_release(all_unreleased=True, local=True)
    assert "nothing to release: no package has unreleased commits" in (
        capsys.readouterr().out
    )

    # Grow core only: --all-unreleased selects only core and forwards global -k.
    _grow(root, "core", "feat: core grows (#1)")
    assert [p.member for p in _release_driver.unreleased_members(root)] == ["core"]
    seen: list[tuple[tuple[str, ...], bool]] = []

    def _fake_local(
        _root: Path, members: tuple[Package, ...], *, keep_going: bool = False
    ) -> None:
        seen.append((tuple(p.member for p in members), keep_going))

    from livery.footman import Context, use_context

    monkeypatch.setattr(_release_driver, "local_release", _fake_local)
    with use_context(Context(keep_going=True)):
        _release_driver.workflow_release(all_unreleased=True, local=True)
    assert seen == [(("core",), True)]

    # A breaking bump on core (0.2.0 -> 0.3.0) crosses tool's ^0.2.0 caret
    # ceiling, automatically widening both --all-unreleased and solo `core`
    # release waves to co-release published dependents (`tool` via patch bump,
    # `extra` via its derived bump) with raised sibling bounds while leaving
    # never-released publishable packages (`unpub`) out of targeted waves.
    internal = root / "packages" / "internal"
    (internal / "workshop.toml").write_text(
        (internal / "workshop.toml").read_text()
        + '\n[[depends]]\npath = "packages/core"\nkind = "runtime"\nfloor = "0.2.0"\n'
    )
    (internal / "pyproject.toml").write_text(
        (internal / "pyproject.toml")
        .read_text()
        .replace("dependencies = []", 'dependencies = ["livery-core>=0.2.0,<0.3.0a0"]')
    )
    member(root, "extra", floor_on="core")
    member(root, "unpub", floor_on="core")
    _git(root, "add", "-A")
    _git(root, "commit", "-m", "chore: internal, extra, and unpub depend on core")
    _git(root, "tag", "packages/extra/v0.2.0")
    _grow(root, "extra", "fix: extra tweak (#3)")
    _grow(root, "core", "feat!: breaking core API (#2)")
    assert [p.member for p in _release_driver.unreleased_members(root)] == [
        "core",
        "extra",
        "unpub",
        "tool",
    ]
    plans = derive_plans(root, resolve_set(root, ("core",)))
    assert [(p.package.member, p.version) for p in plans] == [
        ("core", "0.3.0"),
        ("extra", "0.2.1"),
        ("tool", "0.2.1"),
    ]
    changed = bump_set_floors(root, plans)
    assert "packages/extra/pyproject.toml" in changed
    assert "packages/tool/pyproject.toml" in changed
    assert "packages/internal/pyproject.toml" in changed
    assert (
        '"livery-core>=0.3.0,<0.4.0a0"'
        in (root / "packages" / "tool" / "pyproject.toml").read_text()
    )
    assert '"livery-core>=0.3.0,<0.4.0a0"' in (internal / "pyproject.toml").read_text()
    rollback_prepare(root, tuple(p.package for p in plans), changed)


def test_rehearse_flow_handles_unreleased_released_failures_and_cli(
    workspace: tuple[FakeForge, Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from livery.extensions.workflow import _release_driver

    skip_unless_installed("python")
    _fake, root = workspace
    # core has unreleased commits (derives 0.3.0); tool stays released at 0.2.0.
    _grow(root, "core", "feat: core grows (#1)")
    before = _files(root)

    # Empty member list returns cleanly.
    capsys.readouterr()
    _release_driver.rehearse_flow(root, ())
    assert "nothing to rehearse" in capsys.readouterr().out

    # Both unreleased (0.3.0) and already-released (0.2.0) packages build & validate.
    built: list[tuple[str, str]] = []
    validated: list[tuple[str, str]] = []

    def _build(package: Package, _root: Path, **kw: object) -> Path:
        from livery.workshop import current_version

        del kw
        built.append((package.name, current_version(package)))
        dist = package.directory / "dist"
        dist.mkdir(exist_ok=True)
        return dist

    def _validate(_root: Path, plan: MemberPlan, _dirs: tuple[Path, ...]) -> None:
        validated.append((plan.package.name, plan.version))

    monkeypatch.setattr("livery.workshop._lifecycle.build_release", _build)
    monkeypatch.setattr(_release_driver, "validate_member", _validate)

    members = _release_driver.releasable_members(root)
    assert [p.member for p in members] == ["core", "tool"]
    capsys.readouterr()
    _release_driver.rehearse_flow(root, members)
    out = capsys.readouterr().out
    assert built == [("livery-core", "0.2.1"), ("livery-tool", "0.2.0")]
    assert validated == [("livery-core", "0.2.1"), ("livery-tool", "0.2.0")]
    assert "validated 2/2 member(s); 0 failed" in out
    assert "rehearsal passed; the tree is restored" in out
    for pkg in members:
        dist = pkg.directory / "dist"
        if dist.is_dir():
            dist.rmdir()
    assert _files(root) == before
    assert git.is_clean(root)

    # Failures in rehearse_flow keep going across every member and roll back.
    def _validate_red(_root: Path, plan: MemberPlan, _dirs: tuple[Path, ...]) -> None:
        if plan.package.name == "livery-core":
            raise Failed("broken wheel")

    monkeypatch.setattr(_release_driver, "validate_member", _validate_red)
    with pytest.raises(_FAILURES, match="validated 1/2 member\\(s\\); 1 failed"):
        _release_driver.rehearse_flow(root, members)
    for pkg in members:
        dist = pkg.directory / "dist"
        if dist.is_dir():
            dist.rmdir()
    assert _files(root) == before
    assert git.is_clean(root)

    # CLI task workflow_release_rehearse routing & refusals.
    monkeypatch.setattr(
        "livery.workshop._extensions.workspace_root", lambda start=None: root
    )
    with pytest.raises(_FAILURES, match="either package names or --unreleased-only"):
        _release_driver.workflow_release_rehearse("core", unreleased_only=True)

    rehearsed: list[tuple[str, ...]] = []
    monkeypatch.setattr(
        _release_driver,
        "rehearse_flow",
        lambda _root, pkgs: rehearsed.append(tuple(p.member for p in pkgs)),
    )
    _release_driver.workflow_release_rehearse()
    _release_driver.workflow_release_rehearse("tool")
    _release_driver.workflow_release_rehearse(unreleased_only=True)
    assert rehearsed == [("core", "tool"), ("tool",), ("core",)]

    # --unreleased-only when nothing is unreleased returns cleanly.
    monkeypatch.setattr(_release_driver, "unreleased_members", lambda _root: ())
    capsys.readouterr()
    _release_driver.workflow_release_rehearse(unreleased_only=True)
    assert "nothing to rehearse: no package has unreleased commits" in (
        capsys.readouterr().out
    )


def test_publish_false_sibling_cotagged_when_dependent_releases(
    workspace: tuple[FakeForge, Path],
) -> None:
    """Bundled ``publish = false`` siblings with unreleased commits co-tag."""
    from livery.extensions.workflow import _release_driver

    _fake, root = workspace
    sib = root / "packages" / "core"
    (sib / "workshop.toml").write_text("[release]\npublish = false\n")
    _git(root, "add", "-A")
    _git(root, "commit", "-m", "chore: make core publish = false")
    _grow(root, "core", "feat: core bundled change (#1)")

    # Releasing `tool` (which depends on `core`) automatically co-tags `core`!
    plans = derive_plans(root, resolve_set(root, ("tool",)))
    assert sorted(p.package.member for p in plans) == ["core", "tool"]
    assert sorted(p.member for p in _release_driver.unreleased_members(root)) == [
        "core",
        "tool",
    ]


def test_stamp_and_build_if_served_skip_unserved_publish_false_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`stamp_if_served` and `build_if_served` skip only unserved `publish=false`."""
    from livery.extensions.workflow._release import build_if_served, stamp_if_served
    from livery.footman import Failed
    from livery.workshop import Package

    priv = Package(
        directory=tmp_path / "priv",
        path="packages/priv",
        name="priv",
        depends=(),
        extensions=("rust",),
        publish=False,
    )
    pub = Package(
        directory=tmp_path / "pub",
        path="packages/pub",
        name="pub",
        depends=(),
        extensions=("rust",),
        publish=True,
    )

    def _no_stamp(*_a: object, **_kw: object) -> list[str]:
        raise Failed("packages/x: add no step to the stamp phase")

    def _no_build(*_a: object, **_kw: object) -> Path:
        raise Failed("packages/x: provide no build output")

    def _other_fail(*_a: object, **_kw: object) -> list[str]:
        raise Failed("boom")

    monkeypatch.setattr("livery.workshop.stamp_package", _no_stamp)
    assert stamp_if_served(priv, tmp_path, "0.1.0") == []
    with pytest.raises(Failed, match="add no step to the stamp phase"):
        stamp_if_served(pub, tmp_path, "0.1.0")

    monkeypatch.setattr("livery.workshop.build_release", _no_build)
    build_if_served(priv, tmp_path)
    with pytest.raises(Failed, match="provide no build output"):
        build_if_served(pub, tmp_path)

    monkeypatch.setattr("livery.workshop.stamp_package", _other_fail)
    with pytest.raises(Failed, match="boom"):
        stamp_if_served(priv, tmp_path, "0.1.0")

    monkeypatch.setattr("livery.workshop.build_release", _other_fail)
    with pytest.raises(Failed, match="boom"):
        build_if_served(priv, tmp_path)


def test_rehearsal_receipt_round_trips_and_invalidates_on_drift(
    workspace: tuple[FakeForge, Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Clean local_release writes a receipt reused by ReleaseDriver.prepare()."""
    from livery.extensions.workflow._release_driver import (
        _rehearsal_receipt_path,
        _rehearsed_members,
        _write_rehearsal_receipt,
        derive_plans,
    )

    skip_unless_installed("python")
    fake, root = workspace
    (root / ".gitignore").write_text("dist/\n", encoding="utf-8")
    _grow(root, "core", "feat: core grows (#1)")
    _git(root, "push", "origin", "main")
    wire_pushes(monkeypatch, fake, OWNER, NAME)
    repo = fake.repository(OWNER, NAME)
    fake.push(OWNER, NAME, "main")
    fake.settle(OWNER, NAME, git.head_sha(root))

    builds: list[str] = []
    validations: list[str] = []

    def _fake_build(package: Package, ws: Path, **_kw: object) -> Path:
        del ws
        builds.append(package.name)
        dist = package.directory / "dist"
        dist.mkdir(parents=True, exist_ok=True)
        wheel = dist / f"{package.name}-0.2.1-py3-none-any.whl"
        wheel.write_bytes(b"wheel-bytes-v1")
        return wheel

    monkeypatch.setattr("livery.workshop.build_release", _fake_build)
    monkeypatch.setattr(
        "livery.extensions.workflow._release_driver.validate_member",
        lambda _r, plan, _dirs: validations.append(plan.package.name),
    )

    members = resolve_set(root, ("core",))
    local_release(root, members)
    receipt = _rehearsal_receipt_path(root)
    assert receipt.is_file()
    assert builds == ["livery-core"]
    assert validations == ["livery-core"]

    # ReleaseDriver.prepare() reuses the wheel and skips build + validate.
    builds.clear()
    validations.clear()
    capsys.readouterr()
    driver = ReleaseDriver(root, repo, members, armed=False, force_unverified_base=True)
    sub = driver.prepare()
    assert sub is not None
    assert builds == []
    assert validations == []
    assert "wheel and legs kept from local rehearsal" in capsys.readouterr().out

    # Switch back to main to exercise invalidation paths cleanly.
    git.switch(root, "main")
    git.delete_branch(root, driver.branch)
    head = git.head_sha(root)
    plans = derive_plans(root, members)
    assert _rehearsed_members(root, head, plans) == {"core"}
    assert _rehearsed_members(root, "", plans) == set()
    assert _rehearsed_members(root, "deadbeef", plans) == set()

    # Tampered wheel invalidates.
    wheel = plans[0].package.directory / "dist" / "livery-core-0.2.1-py3-none-any.whl"
    wheel.write_bytes(b"tampered")
    assert _rehearsed_members(root, head, plans) == set()

    # Re-write receipt; changed version/plan invalidates.
    _write_rehearsal_receipt(root, head, plans)
    other = (MemberPlan(package=plans[0].package, version="9.9.9"),)
    assert _rehearsed_members(root, head, other) == set()

    # Corrupt receipt and bad schema invalidate.
    receipt.write_text("{not-json", encoding="utf-8")
    assert _rehearsed_members(root, head, plans) == set()
    receipt.write_text('{"schema": 2}', encoding="utf-8")
    assert _rehearsed_members(root, head, plans) == set()
    receipt.unlink()
    assert _rehearsed_members(root, head, plans) == set()
