"""Phase P3 soundness tests for fallback fingerprints and unified dir_listing_digest."""

from __future__ import annotations

import subprocess
from pathlib import Path

from livery.workshop import (
    dir_listing_digest,
    tracked_repo_paths,
    unrecorded_fallback_fingerprint,
)

_GIT_ENV = {
    "GIT_AUTHOR_NAME": "Test",
    "GIT_AUTHOR_EMAIL": "test@example.com",
    "GIT_COMMITTER_NAME": "Test",
    "GIT_COMMITTER_EMAIL": "test@example.com",
}


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=cwd,
        env=_GIT_ENV,
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def test_unrecorded_fallback_keeps_tracked_dotfiles_and_build_dirs(
    tmp_path: Path,
) -> None:
    """Fallback fingerprint retains .coveragerc, .github/workflows, and scikit/build."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    (repo / ".gitignore").write_text("build/\ndist/\nsite/\nnode_modules/\n")
    (repo / "workshop.toml").write_text("[workspace]\nextensions = []\n")
    (repo / "pyproject.toml").write_text('[project]\nname = "demo"\n')
    (repo / ".coveragerc").write_text("[run]\nbranch = true\n")
    (repo / ".github" / "workflows").mkdir(parents=True)
    (repo / ".github" / "workflows" / "ci.yml").write_text("name: CI\n")

    scikit_build = (
        repo
        / "packages"
        / "extensions"
        / "scikit-build-core"
        / "src"
        / "livery"
        / "extensions"
        / "scikit"
        / "build"
        / "core"
    )
    scikit_build.mkdir(parents=True)
    (
        repo / "packages" / "extensions" / "scikit-build-core" / "workshop.toml"
    ).write_text('name = "demo-scikit"\nextensions = []\n')
    (scikit_build / "mod.py").write_text("VALUE = 1\n")
    (repo / "tests").mkdir()
    (repo / "tests" / "test_root.py").write_text("def test_ok(): pass\n")

    _git(
        repo,
        "add",
        "-f",
        ".gitignore",
        "workshop.toml",
        "pyproject.toml",
        ".coveragerc",
        ".github/workflows/ci.yml",
        "packages/extensions/scikit-build-core/workshop.toml",
        "packages/extensions/scikit-build-core/src/livery/extensions/scikit/build/core/mod.py",
        "tests/test_root.py",
    )
    _git(repo, "commit", "-q", "-m", "seed")

    base_fp = unrecorded_fallback_fingerprint(
        repo, "tests/test_root.py", mode="tree", installed_dists={}
    )
    assert base_fp

    # Untracked ignored build artifacts and dot-caches must NOT move the digest.
    (repo / "build").mkdir()
    (repo / "build" / "ephemeral.o").write_text("obj\n")
    (repo / ".pytest_cache").mkdir()
    (repo / ".pytest_cache" / "v").write_text("1\n")
    (repo / ".coverage.host.123").write_text("cov\n")
    assert (
        unrecorded_fallback_fingerprint(
            repo, "tests/test_root.py", mode="tree", installed_dists={}
        )
        == base_fp
    )

    # Editing tracked .coveragerc moves the fallback fingerprint.
    (repo / ".coveragerc").write_text("[run]\nbranch = false\n")
    fp_cov = unrecorded_fallback_fingerprint(
        repo, "tests/test_root.py", mode="tree", installed_dists={}
    )
    assert fp_cov != base_fp

    # Editing tracked .github/workflows/ci.yml moves the fallback fingerprint.
    (repo / ".github" / "workflows" / "ci.yml").write_text("name: CI v2\n")
    fp_wf = unrecorded_fallback_fingerprint(
        repo, "tests/test_root.py", mode="tree", installed_dists={}
    )
    assert fp_wf != fp_cov

    # Editing tracked scikit/build/core/mod.py moves the fallback fingerprint.
    (scikit_build / "mod.py").write_text("VALUE = 2\n")
    fp_scikit = unrecorded_fallback_fingerprint(
        repo, "tests/test_root.py", mode="tree", installed_dists={}
    )
    assert fp_scikit != fp_wf


def test_dir_listing_digest_keeps_tracked_dirs_and_drops_ephemeral(
    tmp_path: Path,
) -> None:
    """dir_listing_digest retains tracked build/ dirs while dropping untracked noise."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    (repo / ".gitignore").write_text("build/\ndist/\nsite/\nnode_modules/\n")
    scikit = repo / "scikit"
    (scikit / "build").mkdir(parents=True)
    (scikit / "build" / "core.py").write_text("X = 1\n")
    _git(repo, "add", "-f", ".gitignore", "scikit/build/core.py")
    _git(repo, "commit", "-q", "-m", "seed")

    tracked_files, tracked_dirs = tracked_repo_paths(repo)
    assert "scikit/build/core.py" in tracked_files
    assert "scikit/build" in tracked_dirs

    # With tracked build/, digest differs from an empty tracked set.
    with_tracked = dir_listing_digest(repo, "scikit")
    without_tracked = dir_listing_digest(repo, "scikit", tracked=())
    assert with_tracked != without_tracked

    # Adding untracked ignored dist/ or .ruff_cache/ does NOT move the digest.
    (scikit / "dist").mkdir()
    (scikit / ".ruff_cache").mkdir()
    assert dir_listing_digest(repo, "scikit") == with_tracked

    # Adding a new non-ignored entry moves the digest.
    (scikit / "extra.py").write_text("Y = 2\n")
    after = dir_listing_digest(repo, "scikit")
    assert after != with_tracked

    # Worktree .git file resolution (gitdir:) works for tracked_repo_paths.
    wt = tmp_path / "wt"
    _git(repo, "worktree", "add", "-q", "-b", "wt-branch", str(wt))
    wt_files, wt_dirs = tracked_repo_paths(wt)
    assert "scikit/build/core.py" in wt_files
    assert "scikit/build" in wt_dirs
    assert dir_listing_digest(wt, "scikit") == with_tracked

    # Non-git directory returns empty tracked sets cleanly.
    plain = tmp_path / "plain"
    plain.mkdir()
    assert tracked_repo_paths(plain) == (frozenset(), frozenset())


def test_unrecorded_fallback_fingerprint_is_invariant_to_workspace_suite(
    tmp_path: Path,
) -> None:
    """unrecorded_fallback_fingerprint matches with or without workspace_suite."""
    from livery.workshop import discover_packages, workspace_suite

    repo = tmp_path / "repo"
    pkg_dir = repo / "packages" / "alpha" / "src" / "alpha"
    pkg_tests = repo / "packages" / "alpha" / "tests"
    root_tests = repo / "tests"
    pkg_dir.mkdir(parents=True)
    pkg_tests.mkdir(parents=True)
    root_tests.mkdir(parents=True)
    _git(repo, "init", "-q", "-b", "main")
    (repo / "workshop.toml").write_text('extensions = ["python", "pytest"]\n')
    (repo / "mypy.ini").write_text(
        "[mypy]\nstrict = True\n\n[mypy-tests.*]\ndisallow_untyped_defs = False\n"
    )
    (repo / "packages" / "alpha" / "workshop.toml").write_text(
        'name = "alpha"\nextensions = ["python"]\n'
    )
    (repo / "packages" / "alpha" / "pyproject.toml").write_text(
        '[project]\nname = "alpha"\nversion = "0.1.0"\n'
    )
    (pkg_dir / "__init__.py").write_text("VALUE = 1\n")
    (pkg_tests / "test_alpha.py").write_text("def test_alpha() -> None: pass\n")
    (root_tests / "test_ws.py").write_text("def test_ws() -> None: pass\n")
    _git(
        repo,
        "add",
        "workshop.toml",
        "mypy.ini",
        "packages/alpha/workshop.toml",
        "packages/alpha/pyproject.toml",
        "packages/alpha/src/alpha/__init__.py",
        "packages/alpha/tests/test_alpha.py",
        "tests/test_ws.py",
    )
    _git(repo, "commit", "-q", "-m", "seed")

    pkgs = discover_packages(repo)
    ws = workspace_suite(repo)
    assert ws is not None
    with_ws = (*pkgs, ws)

    fp_pkgs = unrecorded_fallback_fingerprint(
        repo,
        "packages/alpha/tests/test_alpha.py",
        mode="closure",
        packages=pkgs,
        installed_dists={},
    )
    fp_suites = unrecorded_fallback_fingerprint(
        repo,
        "packages/alpha/tests/test_alpha.py",
        mode="closure",
        packages=with_ws,
        installed_dists={},
    )
    fp_auto = unrecorded_fallback_fingerprint(
        repo,
        "packages/alpha/tests/test_alpha.py",
        mode="closure",
        packages=None,
        installed_dists={},
    )
    assert fp_pkgs == fp_suites == fp_auto
