"""Python `.pyi` stub generation for locked toolroom tools.

Owned by the python extension so Python repositories automatically
refresh their configured stub directory (default `typings/`) on `fm sync`,
`fm toolroom.lock`, `fm toolroom.add`, and `fm toolroom.restub`, while
non-Python repositories (C++, Astro, Rust) generate no Python stubs.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

from livery.footman import Failed, prog
from livery.workshop_sdk import (
    ToolStubs,
    check_tool_stubs,
    tool_stub_directory,
    tool_stubs_current,
    write_tool_stubs,
)

TYPINGS = "typings"
"""Default directory under the repository root holding Python tool stubs."""

TYPINGS_PACKAGE = ("livery", "tools_stubs")
"""Namespace under the Python stubs directory holding `stubs/` and `handles.pyi`."""

__all__ = [
    "TYPINGS",
    "TYPINGS_PACKAGE",
    "check_hooks",
    "check_stubs",
    "current_hooks",
    "handles_path",
    "post_sync_hooks",
    "stub_lines",
    "stubs_current",
    "stubs_dir",
    "stubs_present",
    "typings_dir",
    "write_stubs",
]


#: The language the stubs are written in.
LANGUAGE = "python"


def _python_stubs_dir_rel(root: Path) -> str:
    """The configured Python stub directory; empty when stubs are turned off."""
    return tool_stub_directory(root, LANGUAGE, default=TYPINGS)


def typings_dir(root: Path) -> Path:
    """The workspace's Python typing stubs directory."""
    rel = _python_stubs_dir_rel(root)
    return root / (rel or TYPINGS)


def stubs_dir(root: Path) -> Path:
    """Where each tool's generated stub lives under the Python stubs directory."""
    return typings_dir(root).joinpath(*TYPINGS_PACKAGE, "stubs")


def handles_path(root: Path) -> Path:
    """The `handles.pyi` module beside the stubs, declaring the typed handles."""
    return typings_dir(root).joinpath(*TYPINGS_PACKAGE) / "handles.pyi"


def stubs_present(root: Path) -> int:
    """How many tool stubs sit under the configured Python stubs directory."""
    rel = _python_stubs_dir_rel(root)
    if not rel:
        return 0
    directory = root.joinpath(rel, *TYPINGS_PACKAGE, "stubs")
    if not directory.is_dir():
        return 0
    return sum(1 for path in directory.glob("*.pyi") if path.stem != "__init__")


def write_stubs(root: Path, *, offline: bool = False) -> ToolStubs:
    """Write the `.pyi` stubs of the locked tools for the Python target."""
    return write_tool_stubs(
        root,
        LANGUAGE,
        default=TYPINGS,
        banner=(
            f"Rendered by `{prog()} toolroom.restub`: the handles this workspace\n"
            "locks. Do not edit by hand."
        ),
        offline=offline,
    )


def stub_lines(root: Path, *, offline: bool = False, strict: bool = True) -> list[str]:
    """Write the stubs and return status lines for `sync` and lock verbs."""
    if strict:
        made = write_stubs(root, offline=offline)
    else:
        try:
            made = write_stubs(root, offline=offline)
        except Failed as refusal:
            return [f"  stubs: not written: {refusal}"]
    if not made.out_dir:
        if made.removed:
            return [f"  stubs: removed {', '.join(made.removed)}"]
        return []
    held = len(made.written) + len(made.kept)
    line = f"  stubs: {held} in {made.out_dir}/"
    if made.written:
        line += f", wrote {len(made.written)}"
    if made.removed:
        line += f", removed {', '.join(made.removed)}"
    lines = [line]
    lines += [f"  stubs: {name}: {why}" for name, why in made.skipped.items()]
    return lines


def check_stubs(root: Path) -> tuple[list[str], list[str]]:
    """Verify Python stubs for `fm env.check`; returns ``(ok_lines, problems)``."""
    held, out_rel, problem = check_tool_stubs(root, LANGUAGE, default=TYPINGS)
    if not out_rel:
        return [], []
    if problem:
        return [], [
            f"stubs: MISSING; run `{prog()} toolroom.restub`"
            f" to write them into {out_rel}/"
        ]
    return [f"  stubs: {held} in {out_rel}/"], []


def stubs_current(root: Path) -> str:
    """Return why Python stubs are missing for this host's lock, or empty if current."""
    return tool_stubs_current(root, LANGUAGE, default=TYPINGS)


def post_sync_hooks(
    root: Path,
) -> tuple[Callable[..., list[str]], ...]:
    """Workspace query answer for `toolroom.post-sync`."""
    _ = root
    return (stub_lines,)


def check_hooks(
    root: Path,
) -> tuple[Callable[[Path], tuple[list[str], list[str]]], ...]:
    """Workspace query answer for `toolroom.check`."""
    _ = root
    return (check_stubs,)


def current_hooks(
    root: Path,
) -> tuple[Callable[[Path], str], ...]:
    """Workspace query answer for `toolroom.current`."""
    _ = root
    return (stubs_current,)
