"""The workspace's locked tools: their programs, their receipts and their stubs."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from livery.workshop_sdk._asking import ask_workspace, path_or_none, strings
from livery.workshop_sdk._records import value_record


def tool_receipts(root: Path) -> Mapping[str, Mapping[str, Any]]:
    """What the checkout at *root* installed of each tool, by the tool's name.

    Each receipt is a table with ``version``, ``paths``, ``env``,
    ``tool_dir``, ``entry_points`` and ``stamp``, the path of the file
    whose change means the tool changed. Empty when no sync supplied the
    checkout.
    """
    return dict(ask_workspace("tool-receipts", root))


def cooldown_cutoff(root: Path, *, now: datetime | None = None) -> datetime | None:
    """The moment after which a release is too new for *root* to depend on.

    Args:
        root: The workspace.
        now: The moment to count back from; the present when None.

    Returns:
        The moment, or ``None`` when the workspace sets no cooldown.
    """
    found = ask_workspace(
        "dependencies-cooldown-cutoff", root, now=now.isoformat() if now else ""
    )
    return datetime.fromisoformat(str(found)) if found else None


def cooldown_exemptions(root: Path) -> tuple[str, ...]:
    """The dependencies *root*'s cooldown leaves out, as its contract names them."""
    return strings(ask_workspace("cooldown-exemptions", root))


def try_deployed_tool(root: Path, tool: str, binary: str = "") -> Path | None:
    """The program *binary* of the locked *tool*, or ``None`` when it is not there."""
    return path_or_none(ask_workspace("locked-program", root, tool=tool, binary=binary))


def deployed_tool(
    root: Path, tool: str, binary: str = "", *, undeployed_name: str = ""
) -> Path:
    """The program *binary* of the locked *tool*.

    Raises:
        Failed: When the checkout has no such program, naming
            *undeployed_name* and the sync that installs it.
    """
    return Path(
        ask_workspace(
            "locked-program",
            root,
            tool=tool,
            binary=binary,
            required=True,
            undeployed_name=undeployed_name,
        )
    )


@value_record
@dataclass(frozen=True)
class ToolStubs:
    """What writing the stubs of the locked tools changed.

    Attributes:
        out_dir: The directory the stubs are in, relative to the workspace;
            empty when the contract turns them off.
        written: The tools whose stub was written.
        kept: The tools whose stub was current already.
        skipped: Each tool without a stub, and why.
        removed: The files removed, relative to the workspace.
    """

    out_dir: str
    written: tuple[str, ...] = ()
    kept: tuple[str, ...] = ()
    skipped: Mapping[str, str] = field(default_factory=dict[str, str])
    removed: tuple[str, ...] = ()


def tool_stub_directory(root: Path, language: str, *, default: str) -> str:
    """Where *root* keeps its tools' stubs for *language*.

    Args:
        root: The workspace.
        language: The language the stubs are written in.
        default: The directory when the contract names none.

    Returns:
        The directory relative to *root*; empty when the contract turns
        the stubs off.
    """
    return str(
        ask_workspace("tool-stub-directory", root, language=language, default=default)
    )


def write_tool_stubs(
    root: Path, language: str, *, default: str, banner: str = "", offline: bool = False
) -> ToolStubs:
    """Write the stubs of *root*'s locked tools for *language*.

    Args:
        root: The workspace.
        language: The language the stubs are written in.
        default: The directory when the contract names none.
        banner: What each file says about itself.
        offline: Whether to stay off the network.

    Raises:
        Failed: When the tool table or the lock cannot be read.
    """
    found = ask_workspace(
        "write-tool-stubs",
        root,
        language=language,
        default=default,
        banner=banner,
        offline=offline,
    )
    if not isinstance(found, ToolStubs):
        raise TypeError(f"the host answered with {type(found).__name__}")
    return found


def check_tool_stubs(
    root: Path, language: str, *, default: str
) -> tuple[int, str, str]:
    """Count *root*'s stubs for *language*.

    Returns:
        How many there are, their directory, and what is wrong with them;
        the last is empty when nothing is, and the directory is empty
        when the contract turns the stubs off.
    """
    held, directory, problem = ask_workspace(
        "check-tool-stubs", root, language=language, default=default
    )
    return int(held), str(directory), str(problem)


def tool_stubs_current(root: Path, language: str, *, default: str) -> str:
    """Why *root*'s stubs for *language* are out of date; empty when they are not."""
    return str(
        ask_workspace("tool-stubs-current", root, language=language, default=default)
    )
