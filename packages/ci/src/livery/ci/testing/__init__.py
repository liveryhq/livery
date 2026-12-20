"""Conformance suite verifying built-in and custom CI backends.

Run [livery.ci.testing.run_backend_conformance][] against any
[livery.ci.Backend][] to verify capability honesty, determinism, path
compaction, and zero foreign expression leakage.
"""

from __future__ import annotations

from livery.ci.testing._conformance import (
    CheckResult,
    ConformanceReport,
    run_backend_conformance,
)

__all__ = [
    "CheckResult",
    "ConformanceReport",
    "run_backend_conformance",
]
