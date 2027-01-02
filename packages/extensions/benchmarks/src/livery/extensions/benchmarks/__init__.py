"""What an extension for a benchmark tool needs to hand its results over.

Such an extension answers the query [livery.extensions.benchmarks.TOOLS][] with a
[livery.extensions.benchmarks.Tool][] for each tool it runs.
"""

from __future__ import annotations

from importlib.metadata import version as _distribution_version

from livery.extensions.benchmarks._results import (
    RESULTS_VARIABLE,
    Result,
    read_results,
)
from livery.extensions.benchmarks._tools import TOOLS, Request, Tool

__version__: str = _distribution_version("livery-extensions-benchmarks")

__all__ = [
    "RESULTS_VARIABLE",
    "TOOLS",
    "Request",
    "Result",
    "Tool",
    "__version__",
    "read_results",
]
