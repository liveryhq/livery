"""Print results for a person, and write them for a program."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import asdict
from typing import Any

from livery.extensions.benchmarks._measure import Key, changed, merged
from livery.extensions.benchmarks._results import Result

_STEPS = {
    "ns": ((1e9, "s"), (1e6, "ms"), (1e3, "us"), (1, "ns")),
    "bytes": ((1024**3, "GiB"), (1024**2, "MiB"), (1024, "KiB"), (1, "B")),
}


def amount(value: float, unit: str) -> str:
    """*value* in the largest unit in which it is at least one."""
    for size, name in _STEPS.get(unit, ()):
        if abs(value) >= size or size == 1:
            return f"{value / size:.3g} {name}" if size > 1 else f"{value:.4g} {name}"
    return f"{value:,.0f}" if unit == "count" else f"{value:.4g} {unit}"


def _table(rows: Sequence[Sequence[str]]) -> list[str]:
    widths = [max(map(len, column)) for column in zip(*rows, strict=True)]
    return [
        "  "
        + "  ".join(
            cell.ljust(width) if index < 2 else cell.rjust(width)
            for index, (cell, width) in enumerate(zip(row, widths, strict=True))
        ).rstrip()
        for row in rows
    ]


def _half_width(result: Result) -> str:
    if result.high == result.low or not result.value:
        return ""
    return f"+-{(result.high - result.low) / 2 / abs(result.value):.1%}"


def single(found: Mapping[Key, Sequence[Result]]) -> list[str]:
    """The lines for the results of one checkout."""
    rows = [("benchmark", "metric", "result", "")]
    for (_, _, name, metric), rounds in found.items():
        result = merged(rounds)
        rows.append(
            (name, metric, amount(result.value, result.unit), _half_width(result))
        )
    return _table(rows)


def _percent(before: Result, after: Result) -> str:
    if not before.value:
        return "new" if after.value else "0.0%"
    return f"{after.value / before.value - 1:+.1%}"


def comparison(
    before: Mapping[Key, Sequence[Result]], after: Mapping[Key, Sequence[Result]]
) -> list[str]:
    """The lines that say which results changed between two checkouts."""
    rows = [("benchmark", "metric", "before", "after", "change")]
    both = [key for key in after if key in before]
    for key in both:
        old, new = merged(before[key]), merged(after[key])
        if changed(old, new):
            rows.append(
                (
                    key[2],
                    key[3],
                    amount(old.value, old.unit),
                    amount(new.value, new.unit),
                    _percent(old, new),
                )
            )
    lines = _table(rows) if len(rows) > 1 else []
    lines.append(f"  {len(rows) - 1} of {len(both)} results changed")
    for label, here, there in (("gone", before, after), ("new", after, before)):
        only = [key for key in here if key not in there]
        lines.extend(f"  {label}: {key[2]} ({key[3]})" for key in only)
    return lines


def as_data(found: Mapping[Key, Sequence[Result]]) -> list[dict[str, Any]]:
    """The results as plain values, each with its tool and part."""
    return [
        {"tool": key[0], "part": key[1], **asdict(merged(rounds))}
        for key, rounds in found.items()
    ]


def as_json(report: Mapping[str, Any]) -> str:
    """*report* as the text of a JSON file."""
    return json.dumps(report, indent=2) + "\n"
