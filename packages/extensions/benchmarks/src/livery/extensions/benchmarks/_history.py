"""The saved history: one row for each measured commit, package and machine."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from livery.footman import fail
from livery.workshop_sdk import SdkError, write_series

#: The series of the state store that has the history.
SERIES = "benchmarks/results"

_NEEDED = ("package", "commit", "file-system", "results")


def row_name(row: Mapping[str, Any]) -> str:
    """What the row is saved as. Measuring the same thing again replaces it."""
    words = [row["commit"][:12], row["package"], row["runner"], row["file-system"]]
    words += [row["part"]] if row.get("part") else []
    return "-".join(re.sub(r"[^A-Za-z0-9.]+", "-", str(word)) for word in words)


def save(report: Path, runner: str) -> str:
    """Save the *report* that ``fm bench --json-to`` wrote, and return the row's name.

    Of a comparison only the measured commit is saved, and not the one it was
    compared with.
    """
    try:
        found = json.loads(report.read_text(encoding="utf-8"))
        row = {key: value for key, value in found.items() if key != "base"}
        absent = [key for key in _NEEDED if key not in row]
    except (OSError, ValueError, AttributeError) as error:
        fail(f"{report} has no results that can be read: {error}")
    if absent:
        fail(f"{report} has no {', '.join(absent)}, so it is no report of fm bench")
    row["runner"] = runner
    name = row_name(row)
    try:
        write_series(
            SERIES,
            {name: row},
            message=f"benchmarks of {row['package']} at {row['commit'][:12]}",
        )
    except SdkError as error:
        fail(f"the results were not saved: {error}")
    return name
