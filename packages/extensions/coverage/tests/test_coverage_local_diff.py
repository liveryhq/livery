"""Tests for local 100%-floor guaranteed-CI-failure diff checks and OS exemptions.

Refusals and guaranteed CI failures come first, followed by non-blocking hints,
partial/incomplete-closure runs, and cross-OS AST platform guard exemptions.
"""

from __future__ import annotations

import subprocess
from collections.abc import Iterable
from pathlib import Path

import pytest

from livery.extensions.coverage import _floors as coverage_floors
from livery.extensions.coverage import _local_diff
from livery.extensions.coverage._format import (
    BRANCHES,
    LINES,
    TARGETS,
    Branch,
    Entry,
    Measurer,
    Merged,
)
from livery.footman import Failed
from livery.workshop import discover_packages

_GIT_ENV = {
    "GIT_AUTHOR_NAME": "Test",
    "GIT_AUTHOR_EMAIL": "test@example.invalid",
    "GIT_COMMITTER_NAME": "Test",
    "GIT_COMMITTER_EMAIL": "test@example.invalid",
}

_PY_MEASURER = Measurer(
    "coverage.py", "7.0", branches=TARGETS, judges=(LINES, BRANCHES)
)
_LINE_MEASURER = Measurer("gcov", "14.0", judges=(LINES,))


def _entry(
    statements: Iterable[int],
    executed: Iterable[int],
    branches: tuple[Branch, ...] = (),
) -> Entry:
    return Entry(
        digest="d" * 40,
        statements=frozenset(statements),
        counts=dict.fromkeys(executed, 1),
        branches=branches,
    )


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args],
        cwd=cwd,
        env=_GIT_ENV,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()


def _seed_workspace(tmp_path: Path, *, with_dependent: bool = False) -> Path:
    bare = tmp_path / "origin.git"
    bare.mkdir(parents=True, exist_ok=True)
    _git(bare, "init", "--bare", "-q", "-b", "main")
    work = tmp_path / "work"
    _git(tmp_path, "clone", "-q", str(bare), str(work))
    _git(work, "config", "commit.gpgsign", "false")
    (work / "workshop.toml").write_text(
        '[workspace]\nextensions = ["python", "pytest", "coverage"]\n',
        encoding="utf-8",
    )
    (work / "pyproject.toml").write_text('[project]\nname = "demo"\n', encoding="utf-8")

    alpha = work / "packages" / "alpha"
    (alpha / "src" / "alpha").mkdir(parents=True)
    (alpha / "tests").mkdir(parents=True)
    base_lines = "\n".join(f"V_{i} = {i}" for i in range(1, 11)) + "\n"
    (alpha / "src" / "alpha" / "mod.py").write_text(base_lines, encoding="utf-8")
    (alpha / "tests" / "test_alpha.py").write_text(
        "def test_ok() -> None:\n    assert True\n", encoding="utf-8"
    )
    (alpha / "pyproject.toml").write_text(
        '[project]\nname = "demo-alpha"\n', encoding="utf-8"
    )
    (alpha / "workshop.toml").write_text(
        'extensions = ["python"]\nname = "demo-alpha"\n'
        '[categories]\nsource = ["src/**"]\ntest = ["tests/**"]\n',
        encoding="utf-8",
    )

    if with_dependent:
        beta = work / "packages" / "beta"
        (beta / "src" / "beta").mkdir(parents=True)
        (beta / "tests").mkdir(parents=True)
        (beta / "src" / "beta" / "b.py").write_text("B = 1\n", encoding="utf-8")
        (beta / "tests" / "test_beta.py").write_text(
            "def test_b() -> None:\n    assert True\n", encoding="utf-8"
        )
        (beta / "pyproject.toml").write_text(
            '[project]\nname = "demo-beta"\n', encoding="utf-8"
        )
        (beta / "workshop.toml").write_text(
            'extensions = ["python"]\nname = "demo-beta"\n'
            '[[depends]]\npath = "packages/alpha"\nkind = "runtime"\nfloor = "0.1.0"\n'
            '[categories]\nsource = ["src/**"]\ntest = ["tests/**"]\n',
            encoding="utf-8",
        )

    _git(work, "add", ".")
    _git(work, "commit", "-qm", "seed")
    _git(work, "push", "-qu", "origin", "main")
    _git(work, "checkout", "-qb", "feat/demo")
    return work


# --- 1. Guaranteed CI failures fail locally with actionable hints -------------


def test_report_coverage_fails_locally_when_changed_lines_exceed_100_floor_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Uncovered changed lines exceeding epsilon fail with a report hint."""
    work = _seed_workspace(tmp_path)
    mod = work / "packages" / "alpha" / "src" / "alpha" / "mod.py"
    base_lines = mod.read_text(encoding="utf-8")
    mod.write_text(
        base_lines
        + "def added(x: int) -> int:\n"
        + "    if x > 0:\n"
        + "        return x\n"
        + "    return 0\n",
        encoding="utf-8",
    )
    pkgs = discover_packages(work)
    entry = _entry(
        range(1, 15),
        range(1, 14),
        branches=(
            Branch(12, 13, 0, 1),
            Branch(12, -1, 1, 0),
            Branch(12, None, 2, 0),
            Branch(12, 14, 3, 0),
        ),
    )
    merged = {"packages/alpha/src/alpha/mod.py": Merged(_PY_MEASURER, entry, ())}
    monkeypatch.setattr(
        coverage_floors,
        "_measured_files",
        lambda _root, _pkgs, **_kw: (merged, ("packages/alpha",)),
    )

    with pytest.raises(Failed) as caught:
        coverage_floors.report_coverage(work, pkgs)
    out = capsys.readouterr().out
    assert "coverage packages/alpha:" in out
    msg = str(caught.value)
    assert "coverage on changed lines cannot clear the CI union floors" in msg
    assert "packages/alpha: 4 uncovered statement(s)/branch(es)" in msg
    assert (
        "packages/alpha/src/alpha/mod.py: lines 14; branches 12->exit, 12#2, 12->14"
        in msg
    )
    assert "coverage.report packages/alpha`" in msg


def test_report_coverage_fails_on_untracked_unimported_new_source_module(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An untracked unimported source module in a 100%-floor package is caught too."""
    work = _seed_workspace(tmp_path)
    extra = work / "packages" / "alpha" / "src" / "alpha" / "unimported.py"
    extra.write_text(
        '"""Module docstring."""\n\n'
        "class Helper:\n"
        '    """Class docstring."""\n'
        "    def run(self, items: list[int]) -> int:\n"
        '        """Method docstring."""\n'
        "        global _G\n"
        "        vals = [v for v in items if v > 0]\n"
        "        match len(vals):\n"
        "            case 0:\n"
        "                return 0\n"
        "            case _:\n"
        "                return sum(vals)\n",
        encoding="utf-8",
    )
    pkgs = discover_packages(work)
    entry = _entry(range(1, 11), range(1, 11))
    merged = {"packages/alpha/src/alpha/mod.py": Merged(_PY_MEASURER, entry, ())}
    monkeypatch.setattr(
        coverage_floors,
        "_measured_files",
        lambda _root, _pkgs, **_kw: (merged, ("packages/alpha",)),
    )

    with pytest.raises(Failed, match=r"unimported\.py: lines .* \(unimported\)"):
        coverage_floors.report_coverage(work, pkgs)


# --- 2. Hints without false failures on within-epsilon or partial runs --------


def test_within_epsilon_or_partial_or_incomplete_closure_prints_hint_without_failing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Within-epsilon misses, partial=True runs, and subsets print a hint only."""
    work = _seed_workspace(tmp_path, with_dependent=True)
    alpha_toml = work / "packages" / "alpha" / "workshop.toml"
    alpha_toml.write_text(
        alpha_toml.read_text(encoding="utf-8")
        + "\n[coverage]\nfloor = 100\nepsilon = 20.0\n",
        encoding="utf-8",
    )
    mod = work / "packages" / "alpha" / "src" / "alpha" / "mod.py"
    mod.write_text(mod.read_text(encoding="utf-8") + "EXTRA = 99\n", encoding="utf-8")
    _git(work, "add", ".")
    _git(work, "commit", "-qm", "add EXTRA")

    pkgs = discover_packages(work)
    entry = _entry(range(1, 12), range(1, 11))
    merged = {"packages/alpha/src/alpha/mod.py": Merged(_PY_MEASURER, entry, ())}
    monkeypatch.setattr(
        coverage_floors,
        "_measured_files",
        lambda _root, _pkgs, **_kw: (merged, ("packages/alpha",)),
    )

    # 1. Full closure, within 20% epsilon -> prints hint, does NOT raise!
    coverage_floors.report_coverage(work, pkgs)
    out1 = capsys.readouterr().out
    assert "coverage hint packages/alpha: 1 uncovered item(s)" in out1
    assert "packages/alpha/src/alpha/mod.py: lines 11" in out1

    # Tighten epsilon back to 0.5% so 1/11 exceeds budget:
    alpha_toml.write_text(
        'extensions = ["python"]\nname = "demo-alpha"\n'
        '[categories]\nsource = ["src/**"]\ntest = ["tests/**"]\n',
        encoding="utf-8",
    )
    pkgs = discover_packages(work)

    # 2. partial=True (e.g. -k filter or explicit test file) -> hint only!
    coverage_floors.report_coverage(work, pkgs, partial=True)
    assert "coverage hint packages/alpha:" in capsys.readouterr().out

    # 3. Single-package run omitting dependent packages/beta -> hint only!
    alpha_only = tuple(p for p in pkgs if p.path == "packages/alpha")
    coverage_floors.report_coverage(work, alpha_only, partial=False)
    assert "coverage hint packages/alpha:" in capsys.readouterr().out

    # 4. Workspace with root tests/ omitted from packages -> hint only!
    (work / "tests").mkdir()
    (work / "tests" / "test_ws.py").write_text("def test_w(): pass\n", encoding="utf-8")
    coverage_floors.report_coverage(work, pkgs, partial=False)
    assert "coverage hint packages/alpha:" in capsys.readouterr().out


# --- 3. Cross-OS AST platform guards and edge cases ---------------------------


def test_other_platform_branches_and_functions_never_trigger_false_failures(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Changed lines inside another OS's sys.platform / os.name / fn guards pass."""
    work = _seed_workspace(tmp_path)
    mod = work / "packages" / "alpha" / "src" / "alpha" / "mod.py"
    cross_os_code = """\
import os
import platform
import sys
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from pathlib import PureWindowsPath

_IS_WIN = sys.platform == "win32"
_IS_NT: bool = os.name == "nt"

def helper_windows() -> int:
    return 42

def run_current() -> int:
    if _IS_WIN or _IS_NT or platform.system() == "Windows":
        return 10
    if sys.platform.startswith("win") and sys.platform in ("win32", "cygwin"):
        return 20
    if os.name != "nt" and sys.platform not in ("win32",):
        val = 1
    else:
        val = 2
    if not (os.name == "nt"):
        return val
    return 99  # pragma: no cover
"""
    fake_host = {
        "sys.platform": "darwin",
        "os.name": "posix",
        "platform.system": "Darwin",
    }
    exempt, headers = _local_diff.other_platform_info(cross_os_code, host=fake_host)
    # Exempt: TYPE_CHECKING (6-7), helper_windows (12-13), win blocks (17, 19),
    # else (23), and pragma: no cover (26).
    for line_no in (6, 7, 12, 13, 17, 19, 23, 26):
        assert line_no in exempt, f"expected line {line_no} in exempt={sorted(exempt)}"
    for hdr in (16, 18, 20, 24):
        assert hdr in headers, f"expected header {hdr} in headers={sorted(headers)}"

    win_host = {
        "sys.platform": "win32",
        "os.name": "nt",
        "platform.system": "Windows",
    }
    other_fns = (
        "def f_posix():\n    return 1\n"
        "def f_darwin():\n    return 2\n"
        "def f_linux():\n    return 3\n"
    )
    win_exempt, _ = _local_diff.other_platform_info(other_fns, host=win_host)
    assert {1, 2, 3, 4, 5, 6} <= win_exempt

    monkeypatch.setattr(_local_diff, "_host_values", lambda: fake_host)
    mod.write_text(cross_os_code, encoding="utf-8")
    pkgs = discover_packages(work)
    all_stmts = {
        1,
        2,
        3,
        4,
        6,
        7,
        9,
        10,
        12,
        13,
        15,
        16,
        17,
        18,
        19,
        20,
        21,
        23,
        24,
        25,
    }
    ran_stmts = {1, 2, 3, 4, 9, 10, 15, 16, 18, 20, 21, 24, 25}
    entry = _entry(
        all_stmts,
        ran_stmts,
        branches=(
            Branch(16, 17, 0, 0),
            Branch(16, 18, 1, 1),
            Branch(20, 21, 0, 1),
            Branch(20, 23, 1, 0),
        ),
    )
    merged = {"packages/alpha/src/alpha/mod.py": Merged(_PY_MEASURER, entry, ())}
    monkeypatch.setattr(
        coverage_floors,
        "_measured_files",
        lambda _root, _pkgs, **_kw: (merged, ("packages/alpha",)),
    )
    coverage_floors.report_coverage(work, pkgs)
    out = capsys.readouterr().out
    assert "coverage hint" not in out


def test_local_diff_parser_and_syntax_error_fallbacks(tmp_path: Path) -> None:
    """Exercise diff hunk edge cases, non-git dirs, main branch, and syntax errors."""
    plain = tmp_path / "plain"
    plain.mkdir()
    assert _local_diff.changed_lines_by_file(plain) == {}

    ex, hd = _local_diff.other_platform_info(
        "def broken(:\n    x = 1  # pragma: no cover\n"
    )
    assert ex == frozenset({2}) and hd == frozenset()
    assert _local_diff._ast_unimported_counts("def broken(:\n") == (frozenset(), 0)

    sample_diff = (
        "diff --git a/old.py b/old.py\n"
        "--- a/old.py\n"
        "+++ /dev/null\n"
        "@@ -1,3 +0,0 @@\n"
        "diff --git a/a.py b/a.py\n"
        "--- a/a.py\n"
        "+++ b/a.py\n"
        "@@ -5,2 +5,0 @@\n"
        "@@ bogus @@\n"
        "@@ -10 +10 @@\n"
        "@@ -20,2 +20,3 @@\n"
    )
    assert _local_diff._parse_unified_zero_diff(sample_diff) == {
        "a.py": {10, 20, 21, 22}
    }

    work = _seed_workspace(tmp_path / "repo")
    _git(work, "checkout", "-q", "main")
    mod = work / "packages" / "alpha" / "src" / "alpha" / "mod.py"
    mod.write_text(
        mod.read_text(encoding="utf-8") + "MAIN_EDIT = 1\n", encoding="utf-8"
    )
    changed_on_main = _local_diff.changed_lines_by_file(work)
    assert 11 in changed_on_main["packages/alpha/src/alpha/mod.py"]

    pkgs = discover_packages(work)
    low_policy = {"packages/alpha": coverage_floors.FloorPolicy(90.0, False, 0.5)}
    assert _local_diff.check_local_100_floors(work, pkgs, low_policy, {}) == ([], [])
    high_policy = {
        "packages/alpha": coverage_floors.FloorPolicy(100.0, False, 0.5, default=True)
    }
    assert _local_diff.check_local_100_floors(work, pkgs, high_policy, {}) == ([], [])

    entry = _entry(
        range(1, 12),
        range(1, 12),
        branches=(Branch(11, -1, 0, 0),),
    )
    merged = {"packages/alpha/src/alpha/mod.py": Merged(_LINE_MEASURER, entry, ())}
    assert _local_diff.check_local_100_floors(work, pkgs, high_policy, merged) == (
        [],
        [],
    )

    # Partial branch ONLY (0 missed statements) on changed line + other non-source files
    # in files map + contractless root closure check.
    py_partial = {"packages/alpha/src/alpha/mod.py": Merged(_PY_MEASURER, entry, ())}
    mixed_files = {
        **py_partial,
        "other/outside.py": Merged(_PY_MEASURER, entry, ()),
    }
    hints, probs = _local_diff.check_local_100_floors(
        work, pkgs, high_policy, mixed_files, partial=True
    )
    assert not probs and len(hints) == 1 and "mod.py: branches 11->exit" in hints[0]
    assert "mod.py: lines" not in hints[0]
    assert _local_diff._has_full_dependent_closure(
        plain, pkgs[0], frozenset({"packages/alpha"})
    )

    # Clean repository (zero changed files) returns ([], []) immediately.
    _git(work, "checkout", "-q", "--", "packages/alpha/src/alpha/mod.py")
    assert _local_diff.check_local_100_floors(work, pkgs, high_policy, py_partial) == (
        [],
        [],
    )

    # Feature branch in a repo with no main/origin/main branch falls back to HEAD;
    # empty untracked .py, docstring-only unimported .py, and exempt-only changed .py.
    orphan = tmp_path / "orphan"
    orphan.mkdir()
    _git(orphan, "init", "-q", "-b", "topic")
    _git(orphan, "config", "commit.gpgsign", "false")
    pkg_dir = orphan / "packages" / "solo"
    (pkg_dir / "src" / "solo").mkdir(parents=True)
    (pkg_dir / "tests").mkdir(parents=True)
    doc_only = pkg_dir / "src" / "solo" / "doconly.py"
    doc_only.write_text('"""Only a module docstring."""\n', encoding="utf-8")
    (pkg_dir / "pyproject.toml").write_text(
        '[project]\nname = "solo"\n', encoding="utf-8"
    )
    (pkg_dir / "workshop.toml").write_text(
        'extensions = ["python"]\nname = "solo"\n'
        '[categories]\nsource = ["src/**"]\ntest = ["tests/**"]\n',
        encoding="utf-8",
    )
    (orphan / "workshop.toml").write_text(
        '[workspace]\nextensions = ["python"]\n', encoding="utf-8"
    )
    _git(orphan, "add", ".")
    _git(orphan, "commit", "-qm", "init topic")
    # Add an empty untracked .py, a non-.py file, and modify doconly.py.
    (pkg_dir / "src" / "solo" / "empty.py").write_text("", encoding="utf-8")
    (pkg_dir / "notes.txt").write_text("ignored\n", encoding="utf-8")
    doc_only.write_text('"""Updated docstring."""\n', encoding="utf-8")
    solo_pkgs = discover_packages(orphan)
    solo_pol = {
        "packages/solo": coverage_floors.FloorPolicy(100.0, False, 0.5, default=True)
    }
    dummy_merged = {"other.py": Merged(_PY_MEASURER, entry, ())}
    # pkg_coverable == 0 on docstring-only package -> skipped cleanly.
    assert _local_diff.check_local_100_floors(
        orphan, solo_pkgs, solo_pol, dummy_merged
    ) == ([], [])

    # Add an unimported helper with an if-branch so pkg_coverable > 0, while
    # doconly.py has only docstring changes and exempt.py is all-exempt.
    (pkg_dir / "src" / "solo" / "base.py").write_text(
        "def f(x: int) -> int:\n    if x:\n        return 1\n    return 0\n",
        encoding="utf-8",
    )
    _git(orphan, "add", "packages/solo/src/solo/base.py")
    _git(orphan, "commit", "-qm", "add base")
    doc_only.write_text('"""Another docstring."""\n', encoding="utf-8")
    (pkg_dir / "src" / "solo" / "exempt.py").write_text(
        "X = 1  # pragma: no cover\n", encoding="utf-8"
    )
    assert _local_diff.check_local_100_floors(
        orphan, solo_pkgs, solo_pol, dummy_merged
    ) == ([], [])

    # Additional AST predicate edge shapes: Or->True, non-str startswith, < compare,
    # non-string tuple in `in`, and non-platform BoolOp.
    edge_ast = (
        "import os, sys\n"
        'if os.name == "posix" or sys.platform == "win32":\n'
        "    A = 1\n"
        "else:\n"
        "    A = 2\n"
        'if sys.platform.startswith(123) or sys.platform < "z" '
        'or sys.platform in (1, "a") or sys.platform == ("a",):\n'
        "    B = 1\n"
    )
    fake_host = {
        "sys.platform": "darwin",
        "os.name": "posix",
        "platform.system": "Darwin",
    }
    ex2, hd2 = _local_diff.other_platform_info(edge_ast, host=fake_host)
    assert 5 in ex2 and 2 in hd2 and 7 not in ex2
