"""Unit tests for ``workflow.release.prune``, ``workflow.canary``, and ``--no-wait``."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from livery.extensions.workflow import (
    CanaryResult,
    PruneResult,
    WorkflowKind,
    WorkflowState,
    WorkflowStatus,
    canary_flow,
    prune_releases,
)
from livery.extensions.workflow import _canary as canary_mod
from livery.extensions.workflow import _prune as prune_mod
from livery.extensions.workflow import _release_driver as release_driver_mod
from livery.footman import Failed
from livery.forge import ForgeError, Unsupported
from livery.forge.testing import FakeForge
from livery.workshop import Package


def _pkg(root: Path, member: str, name: str) -> Package:
    directory = root / "packages" / member
    directory.mkdir(parents=True, exist_ok=True)
    return Package(
        name=name, path=f"packages/{member}", directory=directory, depends=()
    )


# --- _prune ---------------------------------------------------------------


def test_version_sort_key_orders_numeric_and_prerelease() -> None:
    versions = ["0.2.0", "0.10.0", "0.1.0", "1.0.0rc1", "1.0.0", "0.9.0", "weird"]
    ordered = sorted(versions, key=prune_mod._version_sort_key, reverse=True)
    assert ordered == [
        "1.0.0",
        "1.0.0rc1",
        "0.10.0",
        "0.9.0",
        "0.2.0",
        "0.1.0",
        "weird",
    ]


def test_prune_releases_refuses_keep_below_one(tmp_path: Path) -> None:
    fake = FakeForge()
    repo = fake.create_repo("acme", "ws", private=True, description="test")
    with pytest.raises(Failed, match="--keep must be at least 1"):
        prune_releases(repo, tmp_path, keep=0)


def test_prune_releases_trims_releases_and_forge_packages_only_for_workspace(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    fake = FakeForge()
    repo = fake.create_repo("acme", "ws", private=True, description="test")
    pkgs = (
        _pkg(tmp_path, "core", "acme-core"),
        _pkg(tmp_path, "cli", "acme-cli"),
    )
    monkeypatch.setattr(prune_mod, "discover_packages", lambda _root: pkgs)

    # Seed 4 releases for core (including 0.10.0 to prove numeric sort), 2 for cli,
    # plus 1 unrelated tag that must never be touched.
    for tag in (
        "packages/core/v0.1.0",
        "packages/core/v0.2.0",
        "packages/core/v0.9.0",
        "packages/core/v0.10.0",
        "packages/cli/v0.1.0",
        "packages/cli/v0.2.0",
        "archive/setup",
        "packages/other/v0.1.0",
    ):
        fake.create_tag("acme", "ws", tag)
        repo.release.create(tag, name=tag)

    # Seed forge packages under the same owner, including a sibling repo's pkg.
    for ver in ("0.1.0", "0.2.0", "0.9.0", "0.10.0"):
        fake.add_package("acme", "python", "acme_core", ver, repo="ws")
    for ver in ("0.1.0", "0.2.0", "0.3.0"):
        fake.add_package("acme", "conan", "acme-core", ver, repo="ws")
        fake.add_package("acme", "python", "foreign-pkg", ver, repo="other")

    # Dry-run reports exact deletions without removing anything.
    dry = prune_releases(repo, tmp_path, forge=fake, keep=2, dry_run=True)
    assert isinstance(dry, PruneResult)
    assert dry.dry_run is True
    assert dry.releases_deleted == ("packages/core/v0.2.0", "packages/core/v0.1.0")
    assert dry.releases_kept == (
        "packages/cli/v0.2.0",
        "packages/cli/v0.1.0",
        "packages/core/v0.10.0",
        "packages/core/v0.9.0",
    )
    assert dry.packages_deleted == (
        ("python", "acme_core", "0.2.0"),
        ("python", "acme_core", "0.1.0"),
        ("conan", "acme-core", "0.1.0"),
    )
    assert len(repo.release.list()) == 8

    # Live prune deletes only excess workspace releases and packages.
    live = prune_releases(repo, tmp_path, forge=fake, keep=2, dry_run=False)
    assert live.dry_run is False
    assert live.releases_deleted == ("packages/core/v0.2.0", "packages/core/v0.1.0")
    assert live.packages_deleted == (
        ("python", "acme_core", "0.2.0"),
        ("python", "acme_core", "0.1.0"),
        ("conan", "acme-core", "0.1.0"),
    )

    remaining_tags = {r.tag for r in repo.release.list()}
    assert remaining_tags == {
        "packages/core/v0.10.0",
        "packages/core/v0.9.0",
        "packages/cli/v0.2.0",
        "packages/cli/v0.1.0",
        "archive/setup",
        "packages/other/v0.1.0",
    }
    remaining_py = {
        (p.name, p.version)
        for p in fake.admin.list_packages("acme", kind="python", repo="ws")
    }
    assert remaining_py == {
        ("acme_core", "0.10.0"),
        ("acme_core", "0.9.0"),
    }
    # Foreign repo packages stay completely intact.
    assert len(fake.admin.list_packages("acme", kind="python", repo="other")) == 3
    remaining_conan = {
        (p.name, p.version)
        for p in fake.admin.list_packages("acme", kind="conan", repo="ws")
    }
    assert remaining_conan == {
        ("acme-core", "0.3.0"),
        ("acme-core", "0.2.0"),
    }


def test_prune_releases_handles_no_package_delete_and_unsupported_kind(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # GitHub-shaped forge without package_delete still prunes releases cleanly.
    gh_fake = FakeForge(capabilities=("auto_merge",))
    gh_repo = gh_fake.create_repo("acme", "ws", private=True, description="test")
    pkgs = (_pkg(tmp_path, "core", "acme-core"),)
    monkeypatch.setattr(prune_mod, "discover_packages", lambda _root: pkgs)
    for tag in ("packages/core/v0.1.0", "packages/core/v0.2.0"):
        gh_fake.create_tag("acme", "ws", tag)
        gh_repo.release.create(tag, name=tag)

    res = prune_releases(gh_repo, tmp_path, forge=gh_fake, keep=1)
    assert res.releases_deleted == ("packages/core/v0.1.0",)
    assert res.packages_deleted == ()
    prune_mod.render_prune_result(res)
    assert "deleted 1 release(s)" in capsys.readouterr().out

    # Unsupported or 404/501 on one package kind is skipped; 500 propagates.
    full = FakeForge()
    repo = full.create_repo("acme", "ws", private=True, description="test")

    def _list_unsupported(
        _self: Any, _owner: str, *, kind: str = "python", repo: str = ""
    ) -> Any:
        del _self, _owner, repo
        if kind == "conan":
            raise Unsupported("no conan")
        raise ForgeError("not enabled", status=404)

    monkeypatch.setattr(type(full.admin), "list_packages", _list_unsupported)
    res2 = prune_releases(repo, tmp_path, forge=full, keep=2)
    assert res2.packages_deleted == ()
    prune_mod.render_prune_result(res2)
    assert "nothing to delete" in capsys.readouterr().out

    def _list_500(
        _self: Any, _owner: str, *, kind: str = "python", repo: str = ""
    ) -> Any:
        del _self, _owner, kind, repo
        raise ForgeError("boom", status=500)

    monkeypatch.setattr(type(full.admin), "list_packages", _list_500)
    with pytest.raises(ForgeError, match="boom"):
        prune_releases(repo, tmp_path, forge=full, keep=2)


# --- _canary --------------------------------------------------------------


def test_canary_refuses_negative_keep_releases(tmp_path: Path) -> None:
    fake = FakeForge()
    repo = fake.create_repo("acme", "ws", private=True, description="test")
    with pytest.raises(Failed, match="--keep-releases must be 0 or greater"):
        canary_flow(repo, tmp_path, keep_releases=-1)


def test_canary_skips_when_workflow_active(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    fake = FakeForge()
    repo = fake.create_repo("acme", "ws", private=True, description="test")
    active = (
        WorkflowStatus(
            kind=WorkflowKind.UPDATE,
            state=WorkflowState.IN_PROGRESS,
            name="update/dependencies",
            branch="workflow/update/dependencies",
        ),
    )
    monkeypatch.setattr(canary_mod, "workflow_states", lambda _repo, _root: active)

    res = canary_flow(repo, tmp_path, armed=True, release=True)
    assert res == CanaryResult(
        action="busy", detail="update/dependencies (in_progress)"
    )


def test_canary_stops_after_opening_update_pr_and_handles_reexec_exit_zero(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    fake = FakeForge()
    repo = fake.create_repo("acme", "ws", private=True, description="test")
    monkeypatch.setattr(canary_mod, "workflow_states", lambda _repo, _root: ())

    release_called = False

    def _fail_if_release(*_a: Any, **_k: Any) -> Any:
        nonlocal release_called
        release_called = True
        return ()

    monkeypatch.setattr(canary_mod, "unreleased_members", _fail_if_release)

    def _simulate_reexec_update(driver: Any, r: Any, _root: Path) -> None:
        fake.push("acme", "ws", driver.branch)
        r.pr.open(driver.branch, "main", "chore: update dependencies", "")
        raise SystemExit(0)

    monkeypatch.setattr(canary_mod, "run_workflow", _simulate_reexec_update)

    res = canary_flow(repo, tmp_path, armed=True, release=True)
    assert res.action == "updated"
    assert res.detail == "PR #1"
    assert not release_called


def test_canary_reports_update_blocked_and_refreshes_unarmed_failed_pr(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    fake = FakeForge()
    repo = fake.create_repo("acme", "ws", private=True, description="test")
    blocked_state = (
        WorkflowStatus(
            kind=WorkflowKind.UPDATE,
            state=WorkflowState.FAILED,
            name="update/dependencies",
            branch="workflow/update/dependencies",
            armed=False,
        ),
    )
    monkeypatch.setattr(
        canary_mod, "workflow_states", lambda _repo, _root: blocked_state
    )
    seen: list[tuple[bool, bool]] = []

    def _blocked_run(driver: Any, r: Any, _root: Path, **_kw: Any) -> None:
        seen.append((driver._refresh, driver._allow_red_pr))
        fake.push("acme", "ws", driver.branch)
        r.pr.open(
            driver.branch,
            "main",
            "chore: update dependencies",
            "## Gate Failures (`fm check --fix` exited 1)\n\nGate-Status: failed",
        )

    monkeypatch.setattr(canary_mod, "run_workflow", _blocked_run)
    res = canary_flow(repo, tmp_path, armed=True, release=True)
    assert res == CanaryResult(action="update-blocked", detail="PR #1")
    assert seen == [(True, True)]


@pytest.mark.parametrize(
    ("state", "armed", "blocker_name"),
    [
        (WorkflowState.FAILED, True, "NONE"),
        (WorkflowState.FAILED, None, "NONE"),
        (WorkflowState.IN_PROGRESS, True, "CONFLICTS"),
        (WorkflowState.IN_PROGRESS, None, "CI_FAILING"),
    ],
)
def test_canary_heals_recoverable_update_prs_regardless_of_armed(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    state: WorkflowState,
    armed: bool | None,
    blocker_name: str,
) -> None:
    from livery.extensions.workflow._workflow_state import Blocker

    fake = FakeForge()
    repo = fake.create_repo("acme", "ws", private=True, description="test")
    stuck = (
        WorkflowStatus(
            kind=WorkflowKind.UPDATE,
            state=state,
            name="update/dependencies",
            branch="workflow/update/dependencies",
            armed=armed,
            blocker=Blocker[blocker_name],
        ),
    )
    monkeypatch.setattr(canary_mod, "workflow_states", lambda _repo, _root: stuck)
    seen: list[tuple[bool, object]] = []

    def _heal(driver: Any, _r: Any, _root: Path, **kw: Any) -> None:
        seen.append((driver._refresh, kw.get("current_user")))
        driver.obsolete = True

    closed: list[str] = []
    monkeypatch.setattr(canary_mod, "run_workflow", _heal)
    monkeypatch.setattr(
        "livery.extensions.workflow._submit.teardown_branch",
        lambda _repo, _root, branch, _base: closed.append(branch),
    )
    monkeypatch.setattr(canary_mod, "pending_release_waves", lambda _root: ())
    monkeypatch.setattr(canary_mod, "unreleased_members", lambda _root: ())
    res = canary_flow(repo, tmp_path, armed=True, release=True, keep_releases=0)
    assert res.action == "idle"
    assert seen == [(True, "")]
    assert closed == ["workflow/update/dependencies"]


def test_canary_propagates_nonzero_update_exit(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    fake = FakeForge()
    repo = fake.create_repo("acme", "ws", private=True, description="test")
    monkeypatch.setattr(canary_mod, "workflow_states", lambda _repo, _root: ())

    def _boom(_driver: Any, _r: Any, _root: Path) -> None:
        raise SystemExit(1)

    monkeypatch.setattr(canary_mod, "run_workflow", _boom)
    with pytest.raises(SystemExit) as exc:
        canary_flow(repo, tmp_path, armed=True, release=True)
    assert exc.value.code == 1


def test_canary_dispatches_pending_wave_before_new_release(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    fake = FakeForge()
    repo = fake.create_repo("acme", "ws", private=True, description="test")
    monkeypatch.setattr(canary_mod, "workflow_states", lambda _repo, _root: ())
    monkeypatch.setattr(canary_mod, "run_workflow", lambda *_a, **_k: None)
    monkeypatch.setattr(
        canary_mod,
        "pending_release_waves",
        lambda _root: (("abcdef1234567890", ("packages/core/v0.1.0",)),),
    )
    dispatched: list[str] = []

    def _dispatch(_root: Path, _repo: Any, *, at: str = "") -> list[str]:
        dispatched.append(at)
        return ["dispatched"]

    monkeypatch.setattr(canary_mod, "dispatch_flow", _dispatch)
    monkeypatch.setattr(prune_mod, "discover_packages", lambda _root: ())

    res = canary_flow(repo, tmp_path, armed=True, release=True, keep_releases=3)
    assert res.action == "dispatched"
    assert res.detail == "abcdef123456"
    assert dispatched == ["abcdef1234567890"]
    assert res.pruned is not None


def test_canary_opens_nonblocking_release_and_prunes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    fake = FakeForge()
    repo = fake.create_repo("acme", "ws", private=True, description="test")
    pkg = _pkg(tmp_path, "core", "acme-core")
    monkeypatch.setattr(canary_mod, "workflow_states", lambda _repo, _root: ())
    monkeypatch.setattr(canary_mod, "run_workflow", lambda *_a, **_k: None)
    monkeypatch.setattr(canary_mod, "pending_release_waves", lambda _root: ())
    monkeypatch.setattr(canary_mod, "unreleased_members", lambda _root: (pkg,))
    monkeypatch.setattr(prune_mod, "discover_packages", lambda _root: (pkg,))

    seen_watch: list[float] = []

    def _capture_release(
        make_driver: Any, _r: Any, _root: Path, *, armed: bool
    ) -> None:
        assert armed is True
        driver = make_driver()
        seen_watch.append(driver.watch)

    monkeypatch.setattr(canary_mod, "run_release", _capture_release)

    res = canary_flow(repo, tmp_path, armed=True, release=True, keep_releases=0)
    assert res.action == "released"
    assert res.detail == "core"
    assert seen_watch == [0.0]
    assert res.pruned is None


def test_canary_idle_and_dry_run_modes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    fake = FakeForge()
    repo = fake.create_repo("acme", "ws", private=True, description="test")
    pkg = _pkg(tmp_path, "core", "acme-core")
    monkeypatch.setattr(canary_mod, "workflow_states", lambda _repo, _root: ())
    monkeypatch.setattr(canary_mod, "run_workflow", lambda *_a, **_k: None)
    monkeypatch.setattr(canary_mod, "pending_release_waves", lambda _root: ())
    monkeypatch.setattr(canary_mod, "unreleased_members", lambda _root: ())
    monkeypatch.setattr(prune_mod, "discover_packages", lambda _root: (pkg,))

    idle = canary_flow(repo, tmp_path, armed=True, release=True, keep_releases=5)
    assert idle.action == "idle"
    assert idle.pruned is not None

    monkeypatch.setattr(canary_mod, "unreleased_members", lambda _root: (pkg,))
    dry = canary_flow(
        repo, tmp_path, armed=True, release=True, keep_releases=5, dry_run=True
    )
    assert dry.action == "released"
    assert dry.pruned is not None and dry.pruned.dry_run is True

    monkeypatch.setattr(
        canary_mod,
        "pending_release_waves",
        lambda _root: (("1234567890abcdef", ("packages/core/v0.1.0",)),),
    )
    dry_pending = canary_flow(
        repo, tmp_path, armed=True, release=True, keep_releases=5, dry_run=True
    )
    assert dry_pending.action == "dispatched"
    assert dry_pending.pruned is not None and dry_pending.pruned.dry_run is True


def test_workflow_release_no_wait_sets_zero_wave_timeout(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    fake = FakeForge()
    repo = fake.create_repo("acme", "ws", private=True, description="test")
    pkg = _pkg(tmp_path, "core", "acme-core")
    monkeypatch.setattr("livery.workshop._extensions.workspace_root", lambda: tmp_path)
    monkeypatch.setattr("livery.workshop._forge_lane.this_repository", lambda _r: repo)
    monkeypatch.setattr(release_driver_mod, "unreleased_members", lambda _root: (pkg,))
    monkeypatch.setattr("livery.git._ops.current_branch", lambda _root: "main")
    monkeypatch.setattr(
        release_driver_mod, "pending_release_wave_for", lambda _r, _m: None
    )
    monkeypatch.setattr(release_driver_mod, "pending_release_waves", lambda _r: ())

    seen_watch: list[float] = []

    def _capture(make_driver: Any, _repo: Any, _root: Path, *, armed: bool) -> None:
        assert armed is True
        seen_watch.append(make_driver().watch)

    monkeypatch.setattr(release_driver_mod, "run_release", _capture)
    release_driver_mod.workflow_release(all_unreleased=True, armed=True, wait=False)
    assert seen_watch == [0.0]
