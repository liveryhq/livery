"""Multi-root release tags, subtree CLI prefix expansion, and sparse-cone refusal."""

from __future__ import annotations

import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from livery import git
from livery.extensions.workflow import (
    _release,
    _release_driver,
    _verify,
    _workflow_state,
    _workflow_tasks,
)
from livery.footman import Failed
from livery.forge.testing import FakeForge
from livery.workshop import Package, discover_packages, receipt_member, release_tag

_FAILURES = (SystemExit, Failed)


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, capture_output=True, text=True, check=True
    ).stdout


def _init_repo(root: Path) -> None:
    _git(root, "init", "-b", "main")
    _git(root, "config", "user.email", "t@l")
    _git(root, "config", "user.name", "T")


def _write_multi_root_workspace(root: Path) -> None:
    (root / "workshop.toml").write_text(
        '[workspace]\nname = "demo"\nextensions = ["python", "workflow"]\n'
        'package-roots = ["apps", "libs"]\n\n'
        '[forge]\nkind = "github"\nowner = "acme"\n',
        encoding="utf-8",
    )
    (root / "pyproject.toml").write_text(
        '[project]\nname = "demo"\nrequires-python = ">=3.11"\n',
        encoding="utf-8",
    )
    for rel, name, dep_toml in (
        ("libs/core", "demo-core", ""),
        (
            "apps/billing/api",
            "demo-billing-api",
            (
                '\n[[depends]]\npath = "apps/billing/worker"\n'
                'kind = "runtime"\nfloor = "0.1.0"\n'
            ),
        ),
        ("apps/billing/worker", "demo-billing-worker", ""),
        ("apps/storefront/web", "demo-storefront-web", ""),
    ):
        pkg_dir = root / rel
        pkg_dir.mkdir(parents=True, exist_ok=True)
        (pkg_dir / "workshop.toml").write_text(
            f'extensions = ["python"]\nname = "{name}"\n{dep_toml}',
            encoding="utf-8",
        )
        (pkg_dir / "pyproject.toml").write_text(
            f'[project]\nname = "{name}"\nversion = "0.1.0"\ndependencies = []\n',
            encoding="utf-8",
        )
        mod = pkg_dir / "src" / name.replace("-", "_")
        mod.mkdir(parents=True, exist_ok=True)
        (mod / "__init__.py").write_text('"""Demo."""\n', encoding="utf-8")


# --- Refusals first ---


def test_workflow_release_refuses_inside_active_sparse_checkout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_multi_root_workspace(tmp_path)
    _init_repo(tmp_path)
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-m", "chore: init")
    _git(tmp_path, "sparse-checkout", "init", "--cone")
    _git(tmp_path, "sparse-checkout", "set", "apps/billing/api")
    assert git.is_sparse_checkout(tmp_path)

    monkeypatch.setattr(
        "livery.workshop._extensions.workspace_root", lambda start=None: tmp_path
    )
    with pytest.raises(_FAILURES, match=r"sparse\.reset"):
        _release_driver.workflow_release("apps/billing/api")


def test_resolve_set_refuses_unknown_package_or_subtree_and_ambiguous_bare_name(
    tmp_path: Path,
) -> None:
    _write_multi_root_workspace(tmp_path)
    # Add colliding bare name across two roots: apps/auth and libs/auth.
    for rel, name in (("apps/auth", "demo-apps-auth"), ("libs/auth", "demo-libs-auth")):
        pkg_dir = tmp_path / rel
        pkg_dir.mkdir(parents=True, exist_ok=True)
        (pkg_dir / "workshop.toml").write_text(
            f'extensions = ["python"]\nname = "{name}"\n', encoding="utf-8"
        )
        (pkg_dir / "pyproject.toml").write_text(
            f'[project]\nname = "{name}"\nversion = "0.1.0"\n', encoding="utf-8"
        )
    with pytest.raises(_FAILURES, match=r"not a workspace package or subtree"):
        _release_driver.resolve_set(tmp_path, ("apps/missing",))
    with pytest.raises(_FAILURES, match=r"matches multiple workspace packages"):
        _release_driver.resolve_set(tmp_path, ("auth",))


# --- Happy paths ---


def test_resolve_set_expands_subtree_prefix_in_topological_order(
    tmp_path: Path,
) -> None:
    _write_multi_root_workspace(tmp_path)
    selected = _release_driver.resolve_set(tmp_path, ("apps/billing",))
    assert [pkg.path for pkg in selected] == [
        "apps/billing/worker",
        "apps/billing/api",
    ]
    # Trailing slash and duplicate target deduplicate cleanly.
    selected_dup = _release_driver.resolve_set(
        tmp_path, ("apps/billing/", "apps/billing/api")
    )
    assert [pkg.path for pkg in selected_dup] == [
        "apps/billing/worker",
        "apps/billing/api",
    ]
    # Root-relative shorthand ("billing") and unique bare name ("core") also resolve.
    assert [p.path for p in _release_driver.resolve_set(tmp_path, ("billing",))] == [
        "apps/billing/worker",
        "apps/billing/api",
    ]
    assert [p.path for p in _release_driver.resolve_set(tmp_path, ("core",))] == [
        "libs/core"
    ]


def test_multi_root_release_tags_and_manifest_roundtrip(tmp_path: Path) -> None:
    _write_multi_root_workspace(tmp_path)
    _init_repo(tmp_path)
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-m", "chore: init")

    packages = {p.path: p for p in discover_packages(tmp_path)}
    api = packages["apps/billing/api"]
    tag = f"{api.path}/v0.1.0"
    assert tag == "apps/billing/api/v0.1.0"
    assert release_tag(tag) == ("apps/billing/api", "0.1.0")
    assert receipt_member(tag) == "apps/billing/api"
    assert _release_driver.uncut_in_set((tag,), (api,)) == (tag,)

    # Verification.tag uses package.path for multi-root packages and falls back cleanly.
    v_multi = _verify.Verification(api.member, api.name, "0.1.0", path=api.path)
    assert v_multi.tag == "apps/billing/api/v0.1.0"
    v_legacy = _verify.Verification("forge", "livery-forge", "0.1.0")
    assert v_legacy.tag == "packages/forge/v0.1.0"

    # Manifest payload and member_pairs_at resolve multi-root contracts cleanly.
    mined = git.head_sha(tmp_path)
    plan = _release_driver.MemberPlan(package=api, version="0.1.0")
    _release_driver._write_manifest(tmp_path, (plan,), mined_at=mined)
    _git(tmp_path, "add", "-A")
    _git(
        tmp_path,
        "commit",
        "-m",
        f"chore(release): released demo-billing-api v0.1.0\n\nChangelog-At: {mined}\n",
    )
    assert _release_driver.member_pairs_at(tmp_path, "HEAD") == [
        ("demo-billing-api", "0.1.0")
    ]
    pending = _release_driver._pending_manifest_waves(tmp_path, "main", cut=set())
    assert len(pending) == 1
    assert pending[0][1] == ["apps/billing/api/v0.1.0"]

    # When tag is already cut, _pending_manifest_waves reports nothing pending.
    assert (
        _release_driver._pending_manifest_waves(
            tmp_path, "main", cut={"apps/billing/api/v0.1.0"}
        )
        == []
    )


def test_workflow_state_gather_recognizes_multi_root_receipt_tags(
    tmp_path: Path,
) -> None:
    _write_multi_root_workspace(tmp_path)
    _init_repo(tmp_path)
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-m", "chore: init")
    sha = git.head_sha(tmp_path)

    fake = FakeForge()
    fake.create_repo("acme", "demo", private=True, description="t")
    repo = fake.repository("acme", "demo")
    branch = "workflow/release/apps/billing/api"
    fake.push("acme", "demo", branch, sha=sha)
    pr = repo.pr.open(
        branch, "main", "chore(release): released demo-billing-api v0.1.0"
    )
    repo.pr.merge_now(pr.number, title=pr.title)
    fake.create_tag("acme", "demo", "apps/billing/api/v0.1.0")

    sig = _workflow_state.gather(repo, tmp_path, "release/apps/billing/api")
    assert sig is not None
    assert sig.tagged == ("apps/billing/api",)
    assert _workflow_state.classify(sig) is _workflow_state.WorkflowState.SUCCEEDED


def test_reconcile_configuration_detects_multi_root_package_contract_edits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bare = tmp_path / "origin.git"
    _git(tmp_path, "init", "--bare", str(bare))
    clone = tmp_path / "clone"
    _git(tmp_path, "clone", str(bare), str(clone))
    _git(clone, "checkout", "-b", "main")
    _git(clone, "config", "user.email", "t@l")
    _git(clone, "config", "user.name", "T")
    _write_multi_root_workspace(clone)
    _git(clone, "add", "-A")
    _git(clone, "commit", "-m", "chore: init")
    _git(clone, "push", "-u", "origin", "main")

    ran: list[str] = []

    def _spawn() -> SimpleNamespace:
        ran.append("ran")
        return SimpleNamespace(code=0, stdout="", stderr="")

    monkeypatch.setattr(_workflow_tasks, "_spawn_configure", _spawn)

    # Non-contract source edit under apps/ stays silent.
    _git(clone, "checkout", "-b", "feat/src-only")
    (
        clone / "apps" / "billing" / "api" / "src" / "demo_billing_api" / "__init__.py"
    ).write_text('"""Changed."""\n', encoding="utf-8")
    _git(clone, "commit", "-am", "feat: code only")
    sha_code = git.head_sha(clone)
    _git(clone, "checkout", "main")
    _workflow_tasks._reconcile_configuration(clone, sha_code)
    assert ran == []

    # Package contract edit under apps/ triggers reconcile.
    _git(clone, "checkout", "-b", "feat/pkg-contract")
    (clone / "apps" / "billing" / "api" / "workshop.toml").write_text(
        'extensions = ["python"]\nname = "demo-billing-api"\n\n'
        '[owners]\nusers = ["alice"]\n',
        encoding="utf-8",
    )
    _git(clone, "commit", "-am", "feat: contract edit")
    sha_contract = git.head_sha(clone)
    _git(clone, "checkout", "main")
    _workflow_tasks._reconcile_configuration(clone, sha_contract)
    assert ran == ["ran"]


def test_release_verify_resolves_multi_root_package_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_multi_root_workspace(tmp_path)
    monkeypatch.setattr(_release, "_root", lambda: tmp_path)
    called: list[Package] = []

    def _fake_verify_flow(root: Path, package: Package, **_: object) -> None:
        called.append(package)

    monkeypatch.setattr(_verify, "verify_flow", _fake_verify_flow)
    monkeypatch.setattr(
        "livery.workshop.resolve_registry",
        lambda root, kind: SimpleNamespace(
            url="https://example.invalid/simple", token=""
        ),
    )
    monkeypatch.setattr("livery.workshop.ci_run", lambda: None)
    _release.release_verify("apps/billing/api")
    assert [p.path for p in called] == ["apps/billing/api"]
