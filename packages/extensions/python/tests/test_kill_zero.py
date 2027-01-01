"""Tests for the ``lint.no-kill-zero`` rule against raw ``os.kill(..., 0)``."""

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
from livery.extensions.python import _kill_zero
from livery.extensions.python._parse import ParsedModule
from livery.footman import Failed
from livery.workshop import (
    PhaseContext,
    discover_packages,
)


def test_kill_zero_lines_flags_all_import_and_call_spellings() -> None:
    """Direct, aliased, from-imported, and keyword ``sig=0``/``signal=0`` calls flag."""
    source = """
import os
import os as _os
import signal
from os import getpid, kill
from os import kill as _k

def bad_plain(pid: int):
    os.kill(pid, 0)

def bad_alias(pid: int):
    _os.kill(pid, 0)

def bad_from(pid: int):
    kill(pid, 0)

def bad_from_alias(pid: int):
    _k(pid, 0)

def bad_kw_sig(pid: int):
    os.kill(pid, sig=0)

def bad_kw_signal(pid: int):
    kill(pid, signal=0)

def good_sigterm(pid: int):
    os.kill(pid, signal.SIGTERM)

def good_numeric(pid: int):
    os.kill(pid, 9)

def good_kw_nonzero(pid: int):
    os.kill(pid, sig=9)

def good_bool_not_zero(pid: int):
    os.kill(pid, False)

def good_one_arg(pid: int):
    os.kill(pid)

def good_proc_method(proc):
    proc.kill()
"""
    lines = _kill_zero.kill_zero_lines(ast.parse(source))
    assert lines == [9, 12, 15, 18, 21, 24]
    # A module without any os or kill import short-circuits cleanly.
    assert (
        _kill_zero.kill_zero_lines(ast.parse("import sys\nprint(sys.platform)\n")) == []
    )


def test_problems_allows_guarded_liveness_helpers_and_refuses_unguarded_or_other() -> (
    None
):
    """Only allowlisted modules retaining a Windows platform guard are exempt."""

    def _mod(dotted: str, source: str, area: str = "src") -> ParsedModule:
        return ParsedModule(
            path=Path(f"{dotted.replace('.', '/')}.py"),
            relative=f"src/{dotted.replace('.', '/')}.py",
            package=None,
            area=area,
            dotted=dotted,
            tree=ast.parse(source),
        )

    guarded_sys = _mod(
        "livery.footman._gc",
        "import os, sys\n"
        "def alive(pid):\n"
        "    if sys.platform == 'win32':\n"
        "        return True\n"
        "    os.kill(pid, 0)\n",
    )
    guarded_os_name = _mod(
        "livery.strongroom._store",
        "import os\n"
        "def _posix(pid):\n"
        "    os.kill(pid, 0)\n"
        "_PROBE = {'posix': _posix, 'nt': lambda p: True}.get(os.name)\n",
    )
    unguarded_allowed = _mod(
        "livery.git._ops",
        "import os\ndef _pid_alive(pid):\n    os.kill(pid, 0)\n",
    )
    other_with_guard = _mod(
        "livery.workshop._sweep",
        "import os, sys\n"
        "def alive(pid):\n"
        "    if sys.platform == 'win32':\n"
        "        return True\n"
        "    os.kill(pid, 0)\n",
    )
    clean_src = _mod(
        "livery.workshop._clean",
        "from livery import footman\ndef check(pid):\n    return footman.alive(pid)\n",
    )
    test_mod = _mod(
        "demo.test_kill",
        "import os\ndef test_probe():\n    os.kill(1, 0)\n",
        area="test",
    )

    assert (
        _kill_zero.problems((guarded_sys, guarded_os_name, clean_src, test_mod)) == []
    )
    flagged = _kill_zero.problems((unguarded_allowed, other_with_guard))
    assert len(flagged) == 2
    assert all("livery.footman.alive(pid)" in msg for msg in flagged)
    assert "livery/git/_ops.py:3" in flagged[0]
    assert "livery/workshop/_sweep.py:5" in flagged[1]


def test_no_kill_zero_step_refuses_src_and_tasks_and_passes_with_footman_alive(
    tmp_path: Path,
) -> None:
    """``lint.no-kill-zero`` checks ``src`` and ``tasks.py`` while skipping tests."""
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
        "import os\n"
        "def is_alive(pid: int) -> bool:\n"
        "    os.kill(pid, 0)\n"
        "    return True\n",
        encoding="utf-8",
    )
    (pkg / "tests" / "test_mod.py").write_text(
        "import os\ndef test_kill():\n    os.kill(1, 0)\n",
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
        ctx = PhaseContext(root=root, packages=packages, step="lint.no-kill-zero")
        with pytest.raises(Failed, match="no-kill-zero rule"):
            run_step(ctx, _kill_zero.no_kill_zero)

        # Fix src to use footman.alive(pid) and allow non-zero signal.SIGTERM.
        (pkg / "src" / "demo" / "mod.py").write_text(
            "import os\n"
            "import signal\n"
            "from livery import footman\n"
            "def is_alive(pid: int) -> bool:\n"
            "    return footman.alive(pid)\n"
            "def stop(pid: int) -> None:\n"
            "    os.kill(pid, signal.SIGTERM)\n",
            encoding="utf-8",
        )
        run_step(ctx, _kill_zero.no_kill_zero)
    finally:
        _steps.restore(state)
