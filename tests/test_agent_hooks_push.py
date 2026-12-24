"""The pre-bash guard refuses conflicting pushes to origin/main.

Each case drives `fm hooks.pre-bash` exactly as Claude Code does: the
hook event on stdin, the verdict in the exit code (2 refuses, 0
passes).
"""

from __future__ import annotations

import subprocess
from pathlib import Path

from livery.extensions.agents._tasks import (
    _PUSH_EXEMPT,
    HookEvent,
    ToolInput,
    _pre_bash_refusal,
)

ROOT = Path(__file__).resolve().parents[1]


def _guard(command: str, cwd: Path = ROOT) -> tuple[int, str]:
    """Evaluate the pre-bash hook in-process against the real refusal logic."""
    event = HookEvent(
        tool_input=ToolInput(command=command),
        cwd=str(cwd),
    )
    reason = _pre_bash_refusal(event)
    return (2, reason) if reason is not None else (0, "")


def git(*args: str, cwd: Path) -> None:
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)


def _conflicting_clone(tmp_path: Path) -> Path:
    """A clone checked out on main, whose `feature` branch conflicts with it."""
    origin = tmp_path / "origin"
    origin.mkdir()
    git("init", "--bare", "-b", "main", cwd=origin)
    clone = tmp_path / "clone"
    git("clone", str(origin), str(clone), cwd=tmp_path)
    git("config", "user.email", "t@t", cwd=clone)
    git("config", "user.name", "t", cwd=clone)
    git("config", "commit.gpgsign", "false", cwd=clone)
    (clone / "f.txt").write_text("base\n")
    git("add", ".", cwd=clone)
    git("commit", "-m", "base", cwd=clone)
    git("push", "origin", "main", cwd=clone)
    # main moves on with a conflicting line...
    git("switch", "-c", "feature", cwd=clone)
    (clone / "f.txt").write_text("feature\n")
    git("commit", "-am", "feature", cwd=clone)
    git("switch", "main", cwd=clone)
    (clone / "f.txt").write_text("main moved\n")
    git("commit", "-am", "moved", cwd=clone)
    git("push", "origin", "main", cwd=clone)
    return clone


def test_a_conflicting_push_is_refused(tmp_path: Path) -> None:
    clone = _conflicting_clone(tmp_path)
    git("switch", "feature", cwd=clone)

    code, message = _guard(f"git -C {clone} push origin feature")
    assert code == 2
    assert "conflicts with origin/main" in message
    # ...while the exempt shapes pass untouched.
    assert _guard(f"git -C {clone} push --tags")[0] == 0


def test_the_branch_a_push_names_is_tested_rather_than_head(tmp_path: Path) -> None:
    # The checkout stays on main, which is current; the push names feature.
    clone = _conflicting_clone(tmp_path)
    code, message = _guard(f"git -C {clone} push origin feature")
    assert code == 2
    assert "conflicts with origin/main" in message
    assert _guard(f"git -C {clone} push origin main")[0] == 0


def test_a_branch_named_like_main_is_not_exempt() -> None:
    assert _PUSH_EXEMPT.search("git push origin main") is not None
    assert _PUSH_EXEMPT.search("git -C /w push origin main") is not None
    assert _PUSH_EXEMPT.search("git push origin main-fix") is None
