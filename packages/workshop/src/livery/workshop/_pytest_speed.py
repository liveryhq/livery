"""Sum each package's test time in a pytest run, for the runner to print.

Registered through livery-workshop's ``pytest11`` entry point, so every
pytest this venv starts carries it. It acts only when the test runner
names a file in [livery.workshop.SPEED_FILE_VARIABLE][],
``WORKSHOP_SPEED_FILE``: every phase of every test adds its duration
to the sum of its package, the one [livery.workshop.package_of][]
names, and the session's end writes the sums as JSON to that file,
from the controlling process alone under xdist. A pytest started
without the variable, the nested runs the workshop's own tests spawn
included, sums nothing and writes nothing.
"""

from __future__ import annotations

import json
import os
import tomllib
from collections import defaultdict
from pathlib import Path

import pytest

from livery.workshop import SPEED_FILE_VARIABLE, package_of

_sums: dict[str, dict[str, float]] = defaultdict(lambda: {"seconds": 0.0, "tests": 0})
_roots: tuple[str, ...] | None = None


def _raw_package_roots(root: Path) -> tuple[str, ...]:
    """Read ``[workspace] package-roots`` from *root* without importing internals."""
    contract = root / "workshop.toml"
    if not contract.is_file():
        return ("packages",)
    try:
        data = tomllib.loads(contract.read_text("utf-8"))
    except (OSError, tomllib.TOMLDecodeError, UnicodeDecodeError):
        return ("packages",)
    workspace = data.get("workspace")
    if not isinstance(workspace, dict):
        return ("packages",)
    raw = workspace.get("package-roots")
    if not isinstance(raw, list) or not raw:
        return ("packages",)
    cleaned: list[str] = []
    seen: set[str] = set()
    for entry in raw:
        if not isinstance(entry, str):
            return ("packages",)
        norm = entry.strip().replace("\\", "/")
        if (
            not norm
            or norm.startswith("/")
            or norm.endswith("/")
            or (len(norm) >= 2 and norm[1] == ":" and norm[0].isalpha())
        ):
            return ("packages",)
        parts = norm.split("/")
        if (
            not parts
            or "//" in norm
            or any(part in ("", ".", "..") or part.startswith(".") for part in parts)
            or norm in seen
        ):
            return ("packages",)
        seen.add(norm)
        cleaned.append(norm)
    return tuple(cleaned)


def pytest_configure(config: pytest.Config) -> None:
    """Record the workspace's configured package roots for this session."""
    global _roots
    _roots = _raw_package_roots(Path(config.rootpath))


def pytest_runtest_logreport(report: pytest.TestReport) -> None:
    """Add the phase's duration to its package's sum."""
    if not os.environ.get(SPEED_FILE_VARIABLE):
        return
    package = package_of(report.nodeid, _roots)
    if not package:
        return
    _sums[package]["seconds"] += report.duration
    if report.when == "call":
        _sums[package]["tests"] += 1


def pytest_sessionfinish(
    session: pytest.Session, exitstatus: int | pytest.ExitCode
) -> None:
    """Write the sums to the named file, from the controlling process."""
    target = os.environ.get(SPEED_FILE_VARIABLE)
    if not target or hasattr(session.config, "workerinput"):
        return
    Path(target).write_text(
        json.dumps(
            {
                package: {
                    "seconds": round(data["seconds"], 1),
                    "tests": int(data["tests"]),
                }
                for package, data in sorted(_sums.items())
            }
        ),
        encoding="utf-8",
    )
