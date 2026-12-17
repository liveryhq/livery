"""The pre-bash guard refuses silently-breaking command shapes.

Each case drives `fm hooks.pre-bash` exactly as Claude Code does: the
hook event on stdin, the verdict in the exit code (2 refuses, 0
passes).
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

from livery.extensions.agents._tasks import HookEvent, ToolInput, _pre_bash_refusal

ROOT = Path(__file__).resolve().parents[1]


def _guard(command: str, cwd: Path = ROOT) -> tuple[int, str]:
    """Evaluate the pre-bash hook in-process against the real refusal logic."""
    event = HookEvent(
        tool_input=ToolInput(command=command),
        cwd=str(cwd),
    )
    reason = _pre_bash_refusal(event)
    return (2, reason) if reason is not None else (0, "")


def test_a_piped_gate_is_refused_over_the_cli() -> None:
    """End-to-end CLI smoke test: stdin JSON -> exit code 2 on refusal."""
    event = {
        "tool_name": "Bash",
        "tool_input": {"command": "uv run fm check 2>&1 | tail -3"},
    }
    result = subprocess.run(
        [sys.executable, "-m", "livery.footman", "hooks.pre-bash"],
        input=json.dumps(event),
        capture_output=True,
        text=True,
        cwd=ROOT,
        check=False,
    )
    assert result.returncode == 2
    assert "exit code" in result.stdout + result.stderr


def test_a_piped_gate_is_refused() -> None:
    code, message = _guard("uv run fm check 2>&1 | tail -3")
    assert code == 2
    assert "exit code" in message


def test_a_bare_fm_piped_into_head_is_refused() -> None:
    code, _ = _guard("fm test | head -5")
    assert code == 2


def test_quoted_fm_text_is_data() -> None:
    code, _ = _guard('rg "fm check" notes | head -3')
    assert code == 0


def test_a_separator_splits_the_segments() -> None:
    code, _ = _guard("fm check && echo done | tail -1")
    assert code == 0


def test_non_global_fm_is_refused_and_global_dash_c_passes() -> None:
    for command in (
        "uv run fm check",
        ".venv/bin/fm check",
        "cd .claude/worktrees/x && fm check",
    ):
        code, message = _guard(command)
        assert code == 2, command
        assert "handoff" in message
    assert _guard("fm -C=.claude/worktrees/x check")[0] == 0


def test_an_ordinary_pipe_passes() -> None:
    assert _guard("git log --oneline | head -3")[0] == 0
