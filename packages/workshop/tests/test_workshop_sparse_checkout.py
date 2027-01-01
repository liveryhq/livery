"""Sparse-checkout cones, uv workspace projection, and quality guardrails.

Refusals are tested first, followed by reconciliation/projection units,
a 100-package sparse-cone uv+mypy+pytest benchmark, and a 200-package
end-to-end binary-tree dependency cone test.
"""

from __future__ import annotations

import os
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

from livery import git
from livery.footman import Failed
from livery.workshop import _packages, _quality, _reconcile, _sparse, _sync
from livery.workshop import _steps as registry
from livery.workshop._packages import discover_packages
from livery.workshop._phases import PhaseContext
from livery.workshop._uv import run_uv
from workshop_installed import skip_unless_installed

_WORKSPACE_TOML = (
    "[workspace]\n"
    'name = "acme"\n'
    'namespace = "acme"\n'
    'authors = [{ name = "Acme", email = "dev@acme.test" }]\n'
    'copyright-year = "2026"\n'
    'extensions = ["python"]\n'
)


def _init_git(root: Path) -> None:
    """Initialize a clean git repo with local test identity and commit."""
    git.run(root, "init", "-b", "main")
    with (root / ".git" / "config").open("a", encoding="utf-8") as cfg:
        cfg.write(
            "[user]\n\tname = Test User\n\temail = test@acme.test\n"
            "[commit]\n\tgpgsign = false\n"
        )
    git.commit_all(root, "initial")


def _write_simple_pkg(
    root: Path,
    rel_path: str,
    dist_name: str,
    *,
    depends: tuple[str, ...] = (),
    with_pyproject: bool = False,
    dep_dists: tuple[str, ...] = (),
) -> Path:
    """Create a minimal package under *root/rel_path*."""
    directory = root / rel_path
    mod = dist_name.replace("-", "_")
    (directory / "src" / mod).mkdir(parents=True, exist_ok=True)
    (directory / "tests").mkdir(parents=True, exist_ok=True)
    imports = "\n".join(f"import {d.replace('-', '_')}" for d in dep_dists)
    val_expr = " + ".join(["1", *(f"{d.replace('-', '_')}.VALUE" for d in dep_dists)])
    (directory / "src" / mod / "__init__.py").write_text(
        f"{imports}\nVALUE: int = {val_expr}\n", encoding="utf-8"
    )
    (directory / "tests" / f"test_{mod}.py").write_text(
        f"from {mod} import VALUE\n\n"
        f"def test_{mod}_value() -> None:\n"
        "    assert VALUE >= 1\n",
        encoding="utf-8",
    )
    edge_kind = "runtime" if with_pyproject else "tool"
    dep_blocks = "".join(
        f'\n[[depends]]\npath = "{dep}"\nkind = "{edge_kind}"\nfloor = "0.1.0"\n'
        for dep in depends
    )
    (directory / "workshop.toml").write_text(
        f'name = "{dist_name}"\n{dep_blocks}',
        encoding="utf-8",
    )
    if with_pyproject:
        deps_toml = ", ".join(f'"{d}>=0.1.0"' for d in dep_dists)
        (directory / "pyproject.toml").write_text(
            "[build-system]\n"
            'requires = ["uv_build>=0.11,<0.14"]\n'
            'build-backend = "uv_build"\n\n'
            "[project]\n"
            f'name = "{dist_name}"\n'
            'version = "0.1.0"\n'
            'requires-python = ">=3.11"\n'
            f"dependencies = [{deps_toml}]\n\n"
            "[tool.uv.build-backend]\n"
            f'module-name = "{mod}"\n',
            encoding="utf-8",
        )
    return directory


def _write_root_pyproject(root: Path, members: list[tuple[str, str]]) -> None:
    """Write a virtual-root pyproject.toml listing *members* as ``(path, dist)``."""
    member_lines = "".join(f'    "{path}",\n' for path, _ in members)
    source_lines = "".join(f"{dist} = {{ workspace = true }}\n" for _, dist in members)
    dev_lines = "".join(f'    "{dist}",\n' for _, dist in members)
    (root / "pyproject.toml").write_text(
        "[project]\n"
        'name = "acme"\n'
        'version = "0.0.1"\n'
        'readme = "README.md"\n'
        'license-files = ["LICENSE"]\n'
        'requires-python = ">=3.11"\n\n'
        "[tool.uv]\n"
        "package = false\n"
        'default-groups = ["dev"]\n\n'
        "[tool.uv.workspace]\n"
        f"members = [\n{member_lines}]\n\n"
        "[tool.uv.sources]\n"
        f"{source_lines}\n"
        "[dependency-groups]\n"
        f"dev = [\n{dev_lines}]\n",
        encoding="utf-8",
    )


def _make_small_repo(tmp_path: Path, *, with_pyproject: bool = False) -> Path:
    """Create a 3-package git repo: c -> b -> a."""
    root = tmp_path / "repo"
    root.mkdir()
    (root / "workshop.toml").write_text(_WORKSPACE_TOML, encoding="utf-8")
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
    _write_simple_pkg(root, "packages/a", "acme-a", with_pyproject=with_pyproject)
    _write_simple_pkg(
        root,
        "packages/b",
        "acme-b",
        depends=("packages/a",),
        with_pyproject=with_pyproject,
        dep_dists=("acme-a",) if with_pyproject else (),
    )
    _write_simple_pkg(
        root,
        "packages/c",
        "acme-c",
        depends=("packages/b",),
        with_pyproject=with_pyproject,
        dep_dists=("acme-b",) if with_pyproject else (),
    )
    if with_pyproject:
        _write_root_pyproject(
            root,
            [
                ("packages/a", "acme-a"),
                ("packages/b", "acme-b"),
                ("packages/c", "acme-c"),
            ],
        )
    _init_git(root)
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
    _write_simple_pkg(root, "libs/core", "acme-core")
    _write_simple_pkg(
        root, "apps/billing/api", "acme-billing-api", depends=("libs/core",)
    )
    _write_simple_pkg(
        root, "apps/billing/worker", "acme-billing-worker", depends=("libs/core",)
    )
    _write_simple_pkg(root, "apps/other/web", "acme-other-web")
    _init_git(root)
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


def test_100_package_sparse_cone_uv_mypy_pytest_benchmark(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    skip_unless_installed("mypy")
    root = tmp_path / "bench100"
    root.mkdir()
    (root / "workshop.toml").write_text(_WORKSPACE_TOML, encoding="utf-8")
    (root / ".gitignore").write_text(
        ".workshop/\n.venv/\n.pytest_cache/\n__pycache__/\n*.pyc\n",
        encoding="utf-8",
    )
    (root / "README.md").write_text("# bench100\n", encoding="utf-8")
    (root / "LICENSE").write_text("MIT\n", encoding="utf-8")
    (root / "tasks.py").write_text("VALUE = 1\n", encoding="utf-8")

    members: list[tuple[str, str]] = []
    # Build 100 packages: chain pkg-3 -> pkg-2 -> pkg-1 -> pkg-0, plus 96 siblings.
    for i in range(100):
        rel = f"packages/pkg-{i:03d}"
        dist = f"acme-pkg-{i:03d}"
        deps = (f"packages/pkg-{i - 1:03d}",) if 1 <= i <= 3 else ()
        dep_dists = (f"acme-pkg-{i - 1:03d}",) if 1 <= i <= 3 else ()
        _write_simple_pkg(
            root,
            rel,
            dist,
            depends=deps,
            with_pyproject=True,
            dep_dists=dep_dists,
        )
        members.append((rel, dist))

    _write_root_pyproject(root, members)
    # Root mypy.ini lists all 100 packages (96 will be absent on disk in the cone).
    files_list = ",\n".join(f"    {rel}/src,\n    {rel}/tests" for rel, _ in members)
    mypy_paths = ",\n".join(f"    {rel}/src,\n    {rel}/tests" for rel, _ in members)
    (root / "mypy.ini").write_text(
        "[mypy]\n"
        f"files =\n{files_list},\n    tasks.py\n"
        f"mypy_path =\n    typings,\n{mypy_paths}\n"
        "namespace_packages = True\n"
        "explicit_package_bases = True\n"
        "platform = linux\n"
        "python_version = 3.11\n"
        "strict = True\n",
        encoding="utf-8",
    )

    # Lock full 100-package workspace offline (uses cached uv_build), then commit.
    run_uv("lock", "--offline", root=root)
    _init_git(root)
    root_pyproject_before = (root / "pyproject.toml").read_bytes()
    root_lock_before = (root / "uv.lock").read_bytes()

    # Enter the 4-package cone: pkg-003 -> pkg-002 -> pkg-001 -> pkg-000.
    monkeypatch.chdir(root)
    git.run(
        root,
        "sparse-checkout",
        "set",
        "--cone",
        "--sparse-index",
        "packages/pkg-000",
        "packages/pkg-001",
        "packages/pkg-002",
        "packages/pkg-003",
    )
    assert git.is_sparse_checkout(root)
    materialized_dirs = [p for p in (root / "packages").iterdir() if p.is_dir()]
    assert len(materialized_dirs) == 4

    # Register mypy step so scoped_paths resolves its options/inputs cleanly.
    from livery.workshop._extensions import declaration, register_declared

    state = registry.snapshot()
    mypy_decl = declaration("mypy")
    assert mypy_decl is not None
    register_declared("mypy", mypy_decl.additions)
    try:
        # Warm the projected venv once, then benchmark cone sync + mypy + pytest.
        run_uv("sync", "--locked", "--offline", root=root)
        # Verify all 4 cone packages installed into root/.venv.
        venv_python = (
            root / ".venv" / "Scripts" / "python.exe"
            if sys.platform == "win32"
            else root / ".venv" / "bin" / "python"
        )
        check_import = subprocess.run(
            [
                str(venv_python),
                "-c",
                "import acme_pkg_003; assert acme_pkg_003.VALUE == 4",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        assert check_import.returncode == 0, check_import.stderr

        all_pkgs = discover_packages(root)
        assert len(all_pkgs) == 100
        cone_pkgs = _sparse.materialized_packages(root, all_pkgs)
        assert len(cone_pkgs) == 4
        cone_ctx = PhaseContext(root=root, packages=all_pkgs, subset=cone_pkgs)

        # 1) Projected uv sync --frozen --offline against .workshop/sparse/
        run_uv("sync", "--frozen", "--offline", root=root)
        proj_dir = _sparse.sparse_dir(root)
        proj_pyproject = tomllib.loads(
            (proj_dir / "pyproject.toml").read_text(encoding="utf-8")
        )
        proj_lock = tomllib.loads((proj_dir / "uv.lock").read_text(encoding="utf-8"))
        root_lock = tomllib.loads((root / "uv.lock").read_text(encoding="utf-8"))
        assert len(proj_pyproject["tool"]["uv"]["workspace"]["members"]) == 4
        assert len(proj_lock["package"]) < 10
        assert len(root_lock["package"]) >= 101

        # 2) Mypy typecheck over the 4-package cone (with 96 missing dirs in mypy.ini)
        mypy_targets = registry.scoped_paths(cone_ctx, "typecheck.mypy")
        assert mypy_targets
        assert not any(
            f"pkg-{idx:03d}" in target
            for idx in range(4, 100)
            for target in mypy_targets
        )
        registry.step_for("typecheck.mypy").run(cone_ctx)

        # 3) Pytest over the 4-package cone
        cone_tests = [str(p.directory / "tests") for p in cone_pkgs]
        py_path = os.pathsep.join(str(p.directory / "src") for p in cone_pkgs)
        pytest_run = subprocess.run(
            [sys.executable, "-m", "pytest", "-q", "-p", "no:xdist", *cone_tests],
            cwd=root,
            env={
                **os.environ,
                "LIVERY_PYTEST": "1",
                "PYTHONPATH": py_path,
            },
            capture_output=True,
            text=True,
            check=False,
        )
        assert pytest_run.returncode == 0, pytest_run.stdout + pytest_run.stderr
    finally:
        registry.restore(state)

    # Root pyproject.toml and uv.lock remained byte-for-byte untouched.
    assert (root / "pyproject.toml").read_bytes() == root_pyproject_before
    assert (root / "uv.lock").read_bytes() == root_lock_before
    assert git.is_clean(root)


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
        (root / "workshop.toml").write_text(_WORKSPACE_TOML, encoding="utf-8")
        (root / ".gitignore").write_text(".workshop/\n.venv/\n", encoding="utf-8")
        for index in range(count):
            _write_simple_pkg(root, f"packages/pkg-{index}", f"acme-pkg-{index}")
        _init_git(root)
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
        (root / "workshop.toml").write_text(_WORKSPACE_TOML, encoding="utf-8")
        for index in range(count):
            _write_simple_pkg(
                root,
                f"packages/pkg-{index}",
                f"acme-pkg-{index}",
                with_pyproject=True,
            )
        _init_git(root)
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
    (root / "workshop.toml").write_text(_WORKSPACE_TOML, encoding="utf-8")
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
        _write_simple_pkg(root, rel, dist, depends=deps, with_pyproject=False)
    _init_git(root)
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
