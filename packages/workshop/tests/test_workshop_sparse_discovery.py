"""Sparse git-tree contract discovery: refusals first, then 50-package cone parity."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from livery.footman import Failed
from livery.workshop import discover_packages
from livery.workshop._contract import forget_contracts
from livery.workshop._extensions import installed_set
from livery.workshop._packages import graph_problems
from livery.workshop._shipped_files import deliver, outputs, shipped_drift
from livery.workshop._templates import apply_project, project_drift
from workshop_installed import skip_unless_installed


def _git(root: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", *args],
        cwd=root,
        check=True,
        capture_output=True,
        text=True,
    )
    return result.stdout


def _init_git_repo(root: Path) -> None:
    _git(root, "init", "-b", "main")
    with (root / ".git" / "config").open("a", encoding="utf-8") as cfg:
        cfg.write(
            "[user]\n\tname = Test Author\n\temail = test@example.com\n"
            "[commit]\n\tgpgsign = false\n"
        )


def _build_workspace(
    root: Path,
    count: int,
    *,
    broken_index: int | None = None,
) -> None:
    (root / "workshop.toml").write_text(
        "[workspace]\n"
        'name = "sparse-demo"\n'
        'extensions = ["coverage", "mypy", "pytest", "python", "ruff"]\n'
        "\n"
        "[forge]\n"
        'kind = "github"\n'
        'owner = "acme"\n'
        "\n"
        "[owners]\n"
        'users = ["alice"]\n',
        encoding="utf-8",
    )
    for idx in range(count):
        member = f"pkg-{idx:02d}"
        pkg_dir = root / "packages" / member
        src_dir = pkg_dir / "src" / f"sparse_demo_{idx:02d}"
        tests_dir = pkg_dir / "tests"
        src_dir.mkdir(parents=True, exist_ok=True)
        tests_dir.mkdir(parents=True, exist_ok=True)
        if broken_index == idx:
            contract_text = 'name = "broken\nextensions = ["python"]\n'
        else:
            extra_owner = '\n[owners]\nusers = ["bob"]\n' if idx % 10 == 0 else ""
            extra_dep = (
                '\n[[depends]]\npath = "packages/pkg-00"\nkind = "runtime"\n'
                'floor = "0.1.0"\n'
                if idx == 1
                else ""
            )
            contract_text = (
                f'name = "sparse-demo-{idx:02d}"\n'
                'extensions = ["python"]\n'
                f"{extra_owner}{extra_dep}"
            )
        (pkg_dir / "workshop.toml").write_text(contract_text, encoding="utf-8")
        dep_line = '"sparse-demo-00>=0.1.0,<0.2.0a0"' if idx == 1 else ""
        (pkg_dir / "pyproject.toml").write_text(
            f'[project]\nname = "sparse-demo-{idx:02d}"\nversion = "0.1.0"\n'
            f"dependencies = [{dep_line}]\n",
            encoding="utf-8",
        )
        (src_dir / "__init__.py").write_text(
            f'"""Package {idx:02d}."""\n', encoding="utf-8"
        )
        (tests_dir / "test_basic.py").write_text(
            "def test_ok() -> None:\n    assert True\n", encoding="utf-8"
        )


# --- Refusals first ---


def test_malformed_contract_in_unmaterialized_sibling_is_refused(
    tmp_path: Path,
) -> None:
    forget_contracts()
    _init_git_repo(tmp_path)
    _build_workspace(tmp_path, 4, broken_index=2)
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-m", "initial")

    # Materialize only pkg-00; pkg-02 (broken TOML) is absent from disk.
    _git(tmp_path, "sparse-checkout", "set", "--cone", "packages/pkg-00")
    assert not (tmp_path / "packages" / "pkg-02").exists()
    forget_contracts()

    with pytest.raises(Failed, match=r"packages[/\\]pkg-02[/\\]workshop\.toml"):
        discover_packages(tmp_path)


def test_git_rm_unmaterialized_sibling_is_excluded(tmp_path: Path) -> None:
    forget_contracts()
    _init_git_repo(tmp_path)
    _build_workspace(tmp_path, 5)
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-m", "initial")

    _git(tmp_path, "sparse-checkout", "set", "--cone", "packages/pkg-00")
    assert not (tmp_path / "packages" / "pkg-03").exists()

    # Stage removal of pkg-03 from the index without materializing it.
    _git(tmp_path, "rm", "--cached", "-r", "--sparse", "packages/pkg-03")
    forget_contracts()

    paths = [p.path for p in discover_packages(tmp_path)]
    assert "packages/pkg-03" not in paths
    assert paths == [
        "packages/pkg-00",
        "packages/pkg-01",
        "packages/pkg-02",
        "packages/pkg-04",
    ]


# --- Happy path: multi-package sparse cone parity ---


def test_fifty_package_sparse_cone_matches_full_checkout_byte_for_byte(
    tmp_path: Path,
) -> None:
    skip_unless_installed("coverage", "mypy", "pytest", "python", "ruff")
    forget_contracts()
    _init_git_repo(tmp_path)
    pkg_count = 12
    _build_workspace(tmp_path, pkg_count)

    # Render all shipped and generated files in the full checkout and commit.
    deliver(tmp_path)
    apply_project(tmp_path)
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-m", "initial 12-package workspace")

    forget_contracts()
    full_packages = discover_packages(tmp_path)
    assert len(full_packages) == pkg_count
    full_installed = installed_set(tmp_path)
    full_outputs = {out.path: out.body for out in outputs(tmp_path)}
    full_drift = shipped_drift(tmp_path) + project_drift(tmp_path)
    assert full_drift == []
    assert graph_problems(tmp_path, full_packages) == []

    # Shrink working tree to 1 package (11 sibling directories absent from disk).
    _git(
        tmp_path,
        "sparse-checkout",
        "set",
        "--cone",
        "packages/pkg-00",
        ".github",
        ".vscode",
    )
    assert (tmp_path / "packages" / "pkg-00" / "workshop.toml").is_file()
    for idx in range(1, pkg_count):
        assert not (tmp_path / "packages" / f"pkg-{idx:02d}").exists()

    # Clear all walk/contract caches and re-evaluate inside the sparse cone.
    forget_contracts()
    sparse_packages = discover_packages(tmp_path)
    assert [p.path for p in sparse_packages] == [p.path for p in full_packages]
    assert sparse_packages == full_packages
    assert installed_set(tmp_path) == full_installed

    sparse_outputs = {out.path: out.body for out in outputs(tmp_path)}
    assert sparse_outputs == full_outputs

    sparse_drift = shipped_drift(tmp_path) + project_drift(tmp_path)
    assert sparse_drift == full_drift == []
    assert graph_problems(tmp_path, sparse_packages) == []

    # Even with only packages/pkg-00 in the cone (no .github/.vscode on disk),
    # discovery, installed_set, outputs(), and graph_problems remain identical.
    _git(tmp_path, "sparse-checkout", "set", "--cone", "packages/pkg-00")
    forget_contracts()
    assert discover_packages(tmp_path) == full_packages
    assert installed_set(tmp_path) == full_installed
    assert {out.path: out.body for out in outputs(tmp_path)} == full_outputs
    assert graph_problems(tmp_path, discover_packages(tmp_path)) == []
