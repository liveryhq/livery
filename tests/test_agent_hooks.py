"""The pre-bash guard refuses silently-breaking command shapes.

Each case drives `fm hooks.pre-bash` exactly as Claude Code does: the
hook event on stdin, the verdict in the exit code (2 refuses, 0
passes).
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _guard(command: str, cwd: Path = ROOT) -> subprocess.CompletedProcess[str]:
    event = {"tool_name": "Bash", "tool_input": {"command": command}}
    return subprocess.run(
        ["uv", "run", "--no-sync", "fm", "hooks.pre-bash"],
        input=json.dumps(event),
        capture_output=True,
        text=True,
        cwd=cwd,
        check=False,
    )


def test_a_piped_gate_is_refused() -> None:
    result = _guard("uv run fm check 2>&1 | tail -3")
    assert result.returncode == 2
    assert "exit code" in result.stdout + result.stderr


def test_a_bare_fm_piped_into_head_is_refused() -> None:
    assert _guard("fm test | head -5").returncode == 2


def test_quoted_fm_text_is_data() -> None:
    assert _guard('rg "fm check" notes | head -3').returncode == 0


def test_a_separator_splits_the_segments() -> None:
    assert _guard("fm check && echo done | tail -1").returncode == 0


def test_non_global_fm_is_refused_and_global_dash_c_passes() -> None:
    for command in (
        "uv run fm check",
        ".venv/bin/fm check",
        "cd .claude/worktrees/x && fm check",
    ):
        result = _guard(command)
        assert result.returncode == 2, command
        assert "handoff" in result.stdout + result.stderr
    assert _guard("fm -C=.claude/worktrees/x check").returncode == 0


def test_an_ordinary_pipe_passes() -> None:
    assert _guard("git log --oneline | head -3").returncode == 0
