"""Questions about a path that read nothing from the disk."""

from __future__ import annotations

import re
from pathlib import Path


def match_route_path(rel_posix: str, pattern: str) -> bool:
    """Whether package-relative POSIX path *rel_posix* matches glob *pattern*.

    Supports ``**`` across zero or more path segments, ``*`` within a single
    segment, and ``?`` for one non-separator character.
    """
    norm_path = rel_posix.strip().replace("\\", "/")
    while norm_path.startswith("./"):
        norm_path = norm_path[2:]
    norm_pattern = pattern.strip().replace("\\", "/")
    while norm_pattern.startswith("./"):
        norm_pattern = norm_pattern[2:]
    if not norm_path or not norm_pattern:
        return False
    if norm_pattern == "**":
        return True
    segments = norm_pattern.split("/")
    parts: list[str] = []
    for idx, segment in enumerate(segments):
        is_last = idx == len(segments) - 1
        if segment == "**":
            parts.append(".*" if is_last else "(?:.*/)?")
        else:
            escaped = re.escape(segment).replace(r"\*", "[^/]*").replace(r"\?", "[^/]")
            parts.append(escaped if is_last else escaped + "/")
    return re.match("^" + "".join(parts) + "$", norm_path) is not None


def is_example(path: Path) -> bool:
    """Tell whether *path* is a documentation example.

    An example is a python file under a ``docs/examples/`` directory at
    any depth of *path*, which the examples plugin collects as one
    test. A ``conftest.py`` there is the package's setup around the
    examples, never an example. Nothing is read from the disk.

    Args:
        path: The file, relative or absolute.

    Returns:
        True for an example; False for any other file.
    """
    if path.suffix != ".py" or path.name == "conftest.py":
        return False
    parts = path.parts
    return any(parts[i : i + 2] == ("docs", "examples") for i in range(len(parts) - 1))
