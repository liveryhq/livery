"""The bound workshop host and step runner for ``livery-extensions-coverage`` tests."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

from livery.workshop import PhaseContext
from livery.workshop._declaration import Reference
from livery.workshop._sdk_host import WorkshopSdkHost, bind_workshop_host
from livery.workshop_sdk import StepInput, UnitResult


@pytest.fixture(autouse=True)
def _bind_coverage_sdk_host(tmp_path: Path) -> Iterator[WorkshopSdkHost]:
    """Bind a host at ``tmp_path``, as a verb or a query of the extension has one."""
    with bind_workshop_host(tmp_path, extension="coverage") as host:
        yield host


def run_step(ctx: PhaseContext, body: Callable[[StepInput], UnitResult | None]) -> None:
    """Run *body* in the run *ctx* describes, as the engine runs a declared step."""
    Reference(body.__module__, body.__name__)(ctx)
