"""The layers below the workshop emit the same TOML audit events it does."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any


def test_lower_layer_footman_and_toolroom_piece_audit_brackets(tmp_path: Path) -> None:
    """``livery.footman`` and ``livery.toolroom`` emit ``livery.piece.*`` brackets."""
    import livery.footman as footman
    import livery.toolroom as toolroom

    root = tmp_path / "repo"
    root.mkdir()
    (root / "workshop.toml").write_text(
        '[workspace]\npackage-roots = ["packages"]\n\n[toolroom]\n',
        encoding="utf-8",
    )
    (root / "pyproject.toml").write_text(
        '[project]\nname = "demo-root"\n\n[tool.footman]\n',
        encoding="utf-8",
    )
    events: list[tuple[str, tuple[Any, ...]]] = []

    def _hook(event: str, args: tuple[Any, ...]) -> None:
        if event.startswith("livery.piece."):
            events.append((event, args))

    (root / ".git").mkdir()
    (root / "tasks.py").write_text("", encoding="utf-8")
    sys.addaudithook(_hook)
    events.clear()
    assert toolroom.read_table(root) == {}
    _ = footman.project_builtins(root)
    assert (
        footman.App().run(
            [f"-C={root}", f"--config={root / 'pyproject.toml'}", "--list"]
        )
        == 0
    )
    read_keys = {
        (Path(str(args[0])).name, str(args[1]))
        for ev, args in events
        if ev == "livery.piece.read" and len(args) >= 2
    }
    assert ("workshop.toml", "toolroom") in read_keys
    assert ("pyproject.toml", "tool.footman") in read_keys
    assert ("pyproject.toml", "project.dependencies") in read_keys
    assert ("pyproject.toml", "dependency-groups") in read_keys
