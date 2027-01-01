"""uv, mypy and pytest over a 4-package cone of a 100-package workspace.

The tools run in processes whose reads the observer cannot record. Such a file
runs on every change to anything the workshop depends on, so this one holds no
other test.
"""

from __future__ import annotations

import os
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

from livery import git
from livery.workshop import _sparse
from livery.workshop import _steps as registry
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


def test_100_package_sparse_cone_uv_mypy_pytest_benchmark(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    skip_unless_installed("mypy")
    root = tmp_path / "bench100"
    root.mkdir()
    (root / "workshop.toml").write_text(WORKSPACE_TOML, encoding="utf-8")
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
        write_simple_pkg(
            root,
            rel,
            dist,
            depends=deps,
            with_pyproject=True,
            dep_dists=dep_dists,
        )
        members.append((rel, dist))

    write_root_pyproject(root, members)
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
    init_git(root)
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
