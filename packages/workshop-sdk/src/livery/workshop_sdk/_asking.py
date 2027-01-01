"""How a guest function puts a question about one workspace to the bound host."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from livery.workshop_sdk._host import answer


def ask_workspace(what: str, root: Path, **arguments: Any) -> Any:
    """Ask the bound host the question ``workshop.<what>`` about the workspace *root*.

    Args:
        what: The question's name without its ``workshop.`` prefix.
        root: The workspace the question is about, which may be another
            than the one the host is bound to.
        **arguments: What the question is asked with, as data.

    Returns:
        The answer, as data.

    Raises:
        SdkError: With ``code="unbound_host"`` when no host is bound.
    """
    return answer(f"workshop.{what}", payload={"root": str(root), **arguments})


def paths(value: Any) -> tuple[Path, ...]:
    """The path names of an answer as `Path` objects."""
    return tuple(Path(item) for item in value)


def path_or_none(value: Any) -> Path | None:
    """The path name of an answer as a `Path`, or ``None`` when it holds none."""
    return None if value is None else Path(value)


def strings(value: Any) -> tuple[str, ...]:
    """The strings of an answer as a tuple."""
    return tuple(str(item) for item in value)
