"""What a planned run's matrix starts, read from the file ``ci.plan`` appends to."""

from __future__ import annotations

import json
from collections.abc import Iterable
from typing import Any


def legs_of(matrix: dict[str, Any], job: str) -> list[dict[str, Any]]:
    """The entries of *matrix* that run as *job*, ``base`` or ``test``."""
    return [
        entry
        for entry in matrix["include"]
        if entry["label"] == job or entry["label"].startswith(f"{job} (")
    ]


def started(lines: Iterable[str]) -> set[str]:
    """What the run's legs do, of ``base``, ``docs`` and ``test``.

    A base leg that builds the docs counts as both. The ``legs`` output must
    agree with the matrix beside it.
    """
    outputs = dict(line.split("=", 1) for line in lines if "=" in line)
    matrix = json.loads(outputs["matrix"])
    found = {job for job in ("base", "test") if legs_of(matrix, job)}
    if any(entry["builds_docs"] for entry in legs_of(matrix, "base")):
        found.add("docs")
    assert outputs["legs"] == ("true" if found else "false")
    return found
