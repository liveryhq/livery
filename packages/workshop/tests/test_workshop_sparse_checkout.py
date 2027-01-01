"""Sparse-checkout cones, uv workspace projection, and quality guardrails.

Refusals are tested first, followed by reconciliation/projection units,
a 100-package sparse-cone uv+mypy+pytest benchmark, and a 200-package
end-to-end binary-tree dependency cone test.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from livery import git
from livery.footman import Failed
from livery.workshop import _packages, _quality, _reconcile, _sparse, _sync
from livery.workshop._packages import discover_packages
from livery.workshop._phases import PhaseContext
from livery.workshop._uv import run_uv
from workshop_installed import skip_unless_installed
from workshop_sparse_rig import (
    WORKSPACE_TOML,
    init_git,
    write_root_pyproject,
    write_simple_pkg,
)


def _make_small_repo(tmp_path: Path, *, with_pyproject: bool = False) -> Path:
    """Create a 3-package git repo: c -> b -> a."""
    root = tmp_path / "repo"
    root.mkdir()
    (root / "workshop.toml").write_text(WORKSPACE_TOML, encoding="utf-8")
    (root / ".gitignore").write_text(
        ".workshop/\n.venv/\n.pytest_cache/\n__pycache__/\n*.pyc\n",
        encoding="utf-8",
    )
    (root / "README.md").write_text("# acme\n", encoding="utf-8")
    (root / "LICENSE").write_text("MIT\n", encoding="utf-8")
    (root / "tasks.py").write_text("VALUE = 1\n", encoding="utf-8")
    (root / "tests").mkdir()
    (root / "tests" / "test_root.py").write_text(
        "def test_root() -> None:\n    assert True\n", encoding="utf-8"
    )
    write_simple_pkg(root, "packages/a", "acme-a", with_pyproject=with_pyproject)
    write_simple_pkg(
        root,
        "packages/b",
        "acme-b",
        depends=("packages/a",),
        with_pyproject=with_pyproject,
        dep_dists=("acme-a",) if with_pyproject else (),
    )
    write_simple_pkg(
        root,
        "packages/c",
        "acme-c",
        depends=("packages/b",),
        with_pyproject=with_pyproject,
        dep_dists=("acme-b",) if with_pyproject else (),
    )
    if with_pyproject:
        write_root_pyproject(
            root,
            [
                ("packages/a", "acme-a"),
                ("packages/b", "acme-b"),
                ("packages/c", "acme-c"),
            ],
        )
    init_git(root)
    return root


# ---------------------------------------------------------------------------
# Refusals first
# ---------------------------------------------------------------------------


def test_lock_refuses_inside_active_sparse_cone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _make_small_repo(tmp_path)
    monkeypatch.chdir(root)
    _sparse.enter("packages/a", offline=True)
    assert git.is_sparse_checkout(root)

    called: list[str] = []
    monkeypatch.setattr(
        "livery.workshop._tool_tasks.tools_lock",
        lambda **kwargs: called.append("tools_lock"),
    )
    monkeypatch.setattr(
        "livery.workshop._uv.run_uv",
        lambda *args, **kwargs: called.append("run_uv"),
    )
    with pytest.raises(Failed, match=r"sparse\.reset"):
        _sync.lock()
    assert called == []


def test_sparse_enter_refuses_unknown_targets_and_dirty_changes_outside_cone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _make_small_repo(tmp_path)
    monkeypatch.chdir(root)

    # Empty targets refuse.
    with pytest.raises(Failed, match="sparse target required"):
        _sparse.enter()

    # Unknown package or subtree target refuses cleanly.
    with pytest.raises(Failed, match=r"unknown sparse target 'packages/ghost'"):
        _sparse.enter("packages/ghost")
    assert not git.is_sparse_checkout(root)

    # sparse.add refuses when no sparse cone is active.
    with pytest.raises(Failed, match=r"sparse\.enter"):
        _sparse.add("packages/a")

    # Dirty tracked file outside the requested cone refuses before shrinking.
    (root / "packages" / "c" / "src" / "acme_c" / "__init__.py").write_text(
        "VALUE = 999\n", encoding="utf-8"
    )
    with pytest.raises(Failed, match=r"uncommitted changes outside target cone"):
        _sparse.enter("packages/a", offline=True)
    assert not git.is_sparse_checkout(root)
    assert (root / "packages" / "c").is_dir()

    # Dirty untracked file outside the requested cone also refuses.
    git.restore(root, "packages/c/src/acme_c/__init__.py")
    (root / "packages" / "c" / "scratch.txt").write_text("wip\n", encoding="utf-8")
    with pytest.raises(Failed, match=r"uncommitted changes outside target cone"):
        _sparse.enter("packages/a", offline=True)
    assert not git.is_sparse_checkout(root)
    (root / "packages" / "c" / "scratch.txt").unlink()

    # Dirty file INSIDE the target cone (or at workspace root) is permitted.
    (root / "packages" / "a" / "local.txt").write_text("ok\n", encoding="utf-8")
    (root / "README.md").write_text("# edited root\n", encoding="utf-8")
    _sparse.enter("packages/a", offline=True)
    assert git.is_sparse_checkout(root)
    assert (root / "packages" / "a" / "local.txt").is_file()
    assert not (root / "packages" / "c").exists()


def test_check_full_and_unmaterialized_explicit_path_refuse_inside_sparse_cone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _make_small_repo(tmp_path)
    monkeypatch.chdir(root)
    _sparse.enter("packages/a", offline=True)
    assert not (root / "packages" / "c").exists()

    # `fm check --full` refuses naming sparse.reset.
    with pytest.raises(Failed, match=r"sparse\.reset"):
        _quality.check(full=True)

    # Explicit path to an unmaterialized sibling refuses naming sparse.add
    # and sparse.reset.
    with pytest.raises(Failed, match=r"sparse\.add packages/c.*sparse\.reset"):
        _quality.check("packages/c")


# ---------------------------------------------------------------------------
# Reconciliation, lock checks, and subtree selection
# ---------------------------------------------------------------------------


def test_manifests_digest_and_stale_locks_respect_sparse_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _make_small_repo(tmp_path, with_pyproject=True)
    run_uv("lock", "--offline", root=root)
    git.commit_all(root, "add lock")
    monkeypatch.chdir(root)

    full_digest = _reconcile.manifests_digest(root)

    _sparse.enter("packages/a", offline=True)
    cone_a_digest = _reconcile.manifests_digest(root)
    assert cone_a_digest != full_digest
    # Root pyproject.toml and uv.lock stay untouched on disk.
    assert git.is_clean(root)
    # stale_locks skips root uv lock --check inside an active sparse cone.
    assert _sync.stale_locks(root) == []

    _sparse.add("packages/b", offline=True)
    cone_ab_digest = _reconcile.manifests_digest(root)
    assert cone_ab_digest != cone_a_digest
    assert cone_ab_digest != full_digest

    _sparse.reset(offline=True)
    assert not git.is_sparse_checkout(root)
    assert not _sparse.sparse_dir(root).exists()
    assert _reconcile.manifests_digest(root) == full_digest


def test_sparse_targets_support_subtrees_dependents_and_root_tests(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root = tmp_path / "multi"
    root.mkdir()
    (root / "workshop.toml").write_text(
        "[workspace]\n"
        'name = "acme"\n'
        'namespace = "acme"\n'
        'authors = [{ name = "Acme", email = "dev@acme.test" }]\n'
        'copyright-year = "2026"\n'
        'package-roots = ["apps", "libs"]\n'
        'extensions = ["python"]\n',
        encoding="utf-8",
    )
    (root / ".gitignore").write_text(
        ".workshop/\n.venv/\n.pytest_cache/\n__pycache__/\n*.pyc\n",
        encoding="utf-8",
    )
    (root / "tests").mkdir()
    (root / "tests" / "test_ws.py").write_text("def test_ok() -> None: pass\n")
    write_simple_pkg(root, "libs/core", "acme-core")
    write_simple_pkg(
        root, "apps/billing/api", "acme-billing-api", depends=("libs/core",)
    )
    write_simple_pkg(
        root, "apps/billing/worker", "acme-billing-worker", depends=("libs/core",)
    )
    write_simple_pkg(root, "apps/other/web", "acme-other-web")
    init_git(root)
    monkeypatch.chdir(root)

    # Subtree target `apps/billing` pulls api + worker + their dependency libs/core.
    _sparse.enter("apps/billing", root_tests=True, offline=True)
    assert (root / "apps" / "billing" / "api").is_dir()
    assert (root / "apps" / "billing" / "worker").is_dir()
    assert (root / "libs" / "core").is_dir()
    assert (root / "tests").is_dir()
    assert not (root / "apps" / "other").exists()

    # Passing a materialized subtree directory prefix to `_check_files` selects
    # every materialized package under `apps/billing`.
    seen_ctxs: list[PhaseContext] = []
    monkeypatch.setattr(_quality, "walk", lambda ctx, **kw: seen_ctxs.append(ctx))
    _quality.check("apps/billing")
    assert len(seen_ctxs) == 1
    assert {p.path for p in seen_ctxs[0].judged} == {
        "apps/billing/api",
        "apps/billing/worker",
    }

    # `--dependents` on `libs/core` includes all packages depending on it.
    _sparse.reset(offline=True)
    _sparse.enter("acme-core", dependents=True, offline=True)
    assert (root / "libs" / "core").is_dir()
    assert (root / "apps" / "billing" / "api").is_dir()
    assert (root / "apps" / "billing" / "worker").is_dir()
    assert not (root / "apps" / "other").exists()

    # Status prints active state and materialized count.
    capsys.readouterr()
    _sparse.status()
    out = capsys.readouterr().out
    assert "3/4 packages materialized" in out
    assert "acme-core" in out

    # Inactive status prints full checkout line.
    _sparse.reset(offline=True)
    capsys.readouterr()
    _sparse.status()
    out = capsys.readouterr().out
    assert "inactive (full checkout, 4/4 packages materialized)" in out


# ---------------------------------------------------------------------------
# 100-package synthetic benchmark (projected uv sync + mypy + pytest < 5s)
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# 200-package end-to-end binary-tree dependency cone test
# ---------------------------------------------------------------------------


def test_a_graph_check_reads_the_sparse_index_once_for_every_package(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The index reads of a sparse graph check do not grow with the packages."""
    skip_unless_installed("python")
    reads: dict[int, int] = {}
    read_index = _packages.sparse_index_paths
    for count in (3, 9):
        root = tmp_path / f"mono{count}"
        root.mkdir()
        (root / "workshop.toml").write_text(WORKSPACE_TOML, encoding="utf-8")
        (root / ".gitignore").write_text(".workshop/\n.venv/\n", encoding="utf-8")
        for index in range(count):
            write_simple_pkg(root, f"packages/pkg-{index}", f"acme-pkg-{index}")
        init_git(root)
        with monkeypatch.context() as patch:
            patch.chdir(root)
            _sparse.enter("packages/pkg-0", offline=True)
            packages = discover_packages(root)
            assert len(packages) == count
            seen: list[Path] = []

            def counted(where: Path, seen: list[Path] = seen) -> frozenset[str]:
                seen.append(where)
                return read_index(where)

            patch.setattr(_packages, "sparse_index_paths", counted)
            assert _packages.graph_problems(root, packages) == []
        reads[count] = len(seen)
    assert reads[3] == reads[9] > 0


def test_a_sparse_discovery_reads_the_index_as_often_for_three_packages_as_for_nine(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each manifest not on disk is looked up in one read of the index."""
    skip_unless_installed("python")
    reads: dict[int, int] = {}
    read_index = _packages.sparse_index_paths
    for count in (3, 9):
        root = tmp_path / f"mono{count}"
        root.mkdir()
        (root / "workshop.toml").write_text(WORKSPACE_TOML, encoding="utf-8")
        for index in range(count):
            write_simple_pkg(
                root,
                f"packages/pkg-{index}",
                f"acme-pkg-{index}",
                with_pyproject=True,
            )
        init_git(root)
        git.run(root, "sparse-checkout", "set", "--cone", "packages/pkg-0")
        assert not (root / "packages" / "pkg-1").exists()
        seen: list[Path] = []

        def counted(where: Path, seen: list[Path] = seen) -> frozenset[str]:
            seen.append(where)
            return read_index(where)

        with monkeypatch.context() as patch:
            patch.setattr(_packages, "sparse_index_paths", counted)
            assert len(discover_packages(root)) == count
        reads[count] = len(seen)
    assert reads[3] == reads[9] > 0


def test_200_package_end_to_end_sparse_cone_lifecycle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    skip_unless_installed("python")
    root = tmp_path / "mono200"
    root.mkdir()
    (root / "workshop.toml").write_text(WORKSPACE_TOML, encoding="utf-8")
    (root / ".gitignore").write_text(
        ".workshop/\n.venv/\n.pytest_cache/\n__pycache__/\n*.pyc\n",
        encoding="utf-8",
    )
    (root / "tasks.py").write_text("VALUE = 1\n", encoding="utf-8")

    # Binary-tree dependency graph: pkg-i depends on pkg-((i - 1) // 2).
    for i in range(200):
        rel = f"packages/pkg-{i}"
        dist = f"acme-pkg-{i}"
        deps = (f"packages/pkg-{(i - 1) // 2}",) if i > 0 else ()
        write_simple_pkg(root, rel, dist, depends=deps, with_pyproject=False)
    init_git(root)
    monkeypatch.chdir(root)

    # Compute expected binary-tree ancestors of pkg-199.
    expected_199: list[str] = []
    cur = 199
    while True:
        expected_199.append(f"packages/pkg-{cur}")
        if cur == 0:
            break
        cur = (cur - 1) // 2
    expected_199.sort()
    expected_count = len(expected_199)
    assert expected_count < 15

    # 1) Enter sparse cone on packages/pkg-199.
    _sparse.enter("packages/pkg-199", offline=True)
    assert git.is_sparse_checkout(root)
    on_disk = sorted(
        f"packages/{p.name}" for p in (root / "packages").iterdir() if p.is_dir()
    )
    assert on_disk == expected_199
    assert len(on_disk) < 15
    assert 200 - len(on_disk) >= 185

    # Full graph is still discovered and verified from HEAD via git-tree discovery.
    from livery.workshop._packages import verify_graph

    assert len(discover_packages(root)) == 200
    assert len(verify_graph(root)) == 200

    # 2) sparse.status reports exact N/200 materialized count.
    capsys.readouterr()
    _sparse.status()
    status_out = capsys.readouterr().out
    assert f"{expected_count}/200 packages materialized" in status_out
    assert "packages/pkg-199" in status_out

    # 3) Bare check scopes to the materialized cone and prints the notice.
    seen_ctxs: list[PhaseContext] = []
    monkeypatch.setattr(_quality, "walk", lambda ctx, **kw: seen_ctxs.append(ctx))
    capsys.readouterr()
    _quality.check()
    check_out = capsys.readouterr().out
    assert (
        f"sparse cone active: checking {expected_count}/200 materialized packages"
        in check_out
    )
    assert "sparse.reset" in check_out
    assert len(seen_ctxs) == 1
    assert sorted(p.path for p in seen_ctxs[0].judged) == expected_199

    # 4) sparse.add expands the cone cleanly with packages/pkg-198 + its ancestors.
    _sparse.add("packages/pkg-198", offline=True)
    expanded_on_disk = sorted(
        f"packages/{p.name}" for p in (root / "packages").iterdir() if p.is_dir()
    )
    assert "packages/pkg-198" in expanded_on_disk
    assert set(expected_199) < set(expanded_on_disk)
    assert len(expanded_on_disk) < 20

    # 5) sparse.reset restores all 200 package directories on disk.
    _sparse.reset(offline=True)
    assert not git.is_sparse_checkout(root)
    restored = [p for p in (root / "packages").iterdir() if p.is_dir()]
    assert len(restored) == 200
