"""Tests for the ``lint.path-sort`` rule against raw ``sorted(*.rglob(...))``."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from extensions_python_host import (
    _bind_python_sdk_host as _bind_python_sdk_host,
)
from extensions_python_host import (
    run_step,
)
from livery.extensions.python import _path_sort
from livery.extensions.python._parse import ParsedModule
from livery.footman import Failed
from livery.workshop import (
    PhaseContext,
    discover_packages,
)


def test_unsorted_rglob_lines_flags_raw_path_sorts_and_allows_explicit_keys() -> None:
    """Raw ``sorted(*.rglob(...))`` and comprehensions flag; keyed/POSIX pass."""
    source = """
from pathlib import Path

def bad_direct(root: Path):
    return sorted(root.rglob("*.py"))

def bad_gen(root: Path):
    return sorted(p for p in root.rglob("*") if p.is_file())

def bad_listcomp(root: Path):
    return sorted([p for p in root.rglob("*")])

def good_keyed(root: Path):
    return sorted(root.rglob("*.py"), key=lambda p: p.as_posix())

def good_posix_strings(root: Path):
    return sorted(p.relative_to(root).as_posix() for p in root.rglob("*"))

def good_other_sorted():
    return sorted([3, 2, 1])

def good_no_args(fn):
    return sorted()
"""
    lines = _path_sort.unsorted_rglob_lines(ast.parse(source))
    assert lines == [5, 8, 11]


def test_path_sort_step_refuses_src_violations_and_ignores_tests(
    tmp_path: Path,
) -> None:
    """``lint.path-sort`` checks ``src`` and root ``tasks.py`` while skipping tests."""
    root = tmp_path / "ws"
    pkg = root / "packages" / "demo"
    (pkg / "src" / "demo").mkdir(parents=True)
    (pkg / "tests").mkdir(parents=True)
    (root / "workshop.toml").write_text(
        '[workspace]\nname = "demo"\nextensions = ["python"]\n',
        encoding="utf-8",
    )
    (pkg / "pyproject.toml").write_text(
        '[project]\nname = "demo-pkg"\n',
        encoding="utf-8",
    )
    (pkg / "src" / "demo" / "mod.py").write_text(
        'def walk(root):\n    return sorted(root.rglob("*"))\n',
        encoding="utf-8",
    )
    # Test files are exempt from the rule.
    (pkg / "tests" / "test_mod.py").write_text(
        'def test_walk(tmp_path):\n    assert sorted(tmp_path.rglob("*")) == []\n',
        encoding="utf-8",
    )

    from livery.workshop import _steps
    from livery.workshop._extensions import installed_declaration, register_declared

    packages = discover_packages(root)
    declared = installed_declaration("python")
    assert declared is not None
    state = _steps.snapshot()
    try:
        _steps.restore(_steps.snapshot(initial=True))
        assert register_declared("python", declared.additions)
        ctx = PhaseContext(root=root, packages=packages, step="lint.path-sort")
        with pytest.raises(Failed, match="path-sort rule"):
            run_step(ctx, _path_sort.path_sort)

        # Direct problems() check skips test-area ParsedModule.
        test_mod = ParsedModule(
            path=pkg / "tests" / "test_mod.py",
            relative="packages/demo/tests/test_mod.py",
            package=packages[0],
            area="test",
            dotted="demo.test_mod",
            tree=ast.parse('sorted(root.rglob("*"))'),
        )
        assert _path_sort.problems((test_mod,)) == []

        # Fix src with POSIX key and re-verify pass.
        (pkg / "src" / "demo" / "mod.py").write_text(
            "def walk(root):\n"
            '    return sorted(root.rglob("*"), key=lambda p: p.as_posix())\n',
            encoding="utf-8",
        )
        run_step(ctx, _path_sort.path_sort)
    finally:
        _steps.restore(state)
