"""In-memory testing utilities for ``livery.workshop_sdk`` extension guests.

Use [livery.workshop_sdk.testing.MemoryHost][] to exercise guest steps, unit
discovery, queries, ecosystem actions, and telemetry series handlers without
mounting a live ``livery-workshop`` workspace.
"""

from __future__ import annotations

from livery.workshop_sdk.testing._memory import ExecHandler, MemoryHost

__all__ = [
    "ExecHandler",
    "MemoryHost",
]
