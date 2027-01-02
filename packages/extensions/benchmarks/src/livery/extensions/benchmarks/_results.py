"""One measured number, and the file in which a program hands such numbers over.

The file has one JSON object per line. `name`, `metric`, `unit` and `value` are
required. `low`, `high` and `samples` say how certain the value is.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Mapping
    from pathlib import Path

#: The environment variable that names the file a program appends its results to.
RESULTS_VARIABLE = "WORKSHOP_BENCH_RESULTS"

_NUMBERS = ("value", "low", "high")


@dataclass(frozen=True)
class Result:
    """One measured number.

    Attributes:
        name: What was measured. It stays the same from commit to commit, because two
            commits are compared by it.
        metric: What kind of number it is, such as `time`, `memory` or `allocations`.
        unit: `ns`, `bytes` or `count`.
        value: The typical value, such as the median.
        low: The lower end of the range in which the typical value lies.
        high: The upper end of that range.
        samples: How many measurements the value comes from.
    """

    name: str
    metric: str
    unit: str
    value: float
    low: float
    high: float
    samples: int = 1


def _result(row: Mapping[str, Any]) -> Result:
    texts = {key: row[key] for key in ("name", "metric", "unit")}
    numbers = {key: row.get(key, row["value"]) for key in _NUMBERS}
    samples = row.get("samples", 1)
    if (
        not all(isinstance(text, str) and text for text in texts.values())
        or not all(
            isinstance(number, (int, float)) and not isinstance(number, bool)
            for number in numbers.values()
        )
        or not isinstance(samples, int)
    ):
        raise TypeError("a field has the wrong type")
    return Result(
        name=texts["name"],
        metric=texts["metric"],
        unit=texts["unit"],
        value=float(numbers["value"]),
        low=float(numbers["low"]),
        high=float(numbers["high"]),
        samples=samples,
    )


def read_results(path: Path) -> tuple[Result, ...]:
    """Read the results that a program wrote to *path*; none when there is no file.

    Raises:
        ValueError: When a line is not a result, naming the line.
    """
    if not path.is_file():
        return ()
    found: list[Result] = []
    lines = path.read_text(encoding="utf-8").splitlines()
    for number, line in enumerate(lines, start=1):
        if not line.strip():
            continue
        try:
            found.append(_result(json.loads(line)))
        except (ValueError, KeyError, TypeError, AttributeError) as error:
            raise ValueError(
                f"line {number} of the results is not a result ({error!r}):"
                f" {line[:200]}"
            ) from error
    return tuple(found)
