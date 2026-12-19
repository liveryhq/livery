"""Workspace query answers for the mypy extension."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from livery.workshop import load_contract_unjudged

#: Requirement added to ``python.dev-group`` when ``in-venv = true``.
REQUIREMENT = "mypy>=1.14"


def in_venv(root: Path) -> bool:
    """Whether *root* sets ``[phases.typecheck.mypy] in-venv = true``."""
    contract_path = root / "workshop.toml"
    if not contract_path.is_file():
        return False
    data: dict[str, Any] = load_contract_unjudged(contract_path)
    phases = data.get("phases")
    if not isinstance(phases, dict):
        return False
    phase = phases.get("typecheck")
    if not isinstance(phase, dict):
        return False
    value: object = phase.get("in-venv", False)
    step = phase.get("mypy")
    if isinstance(step, dict) and "in-venv" in step:
        value = step["in-venv"]
    return bool(value)


def dev_group(root: Path) -> tuple[str, ...]:
    """Return ``mypy>=1.14`` when *root* opts into ``in-venv = true``, else empty."""
    return (REQUIREMENT,) if in_venv(root) else ()
