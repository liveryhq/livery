"""Public native coverage reading, LLVM JSON reduction, and part-writing helpers.

Sibling extensions (``cmake``, ``nextest``, ``maturin``) read ``Reading``,
``from_llvm_json``, ``demangle``, ``write_part``, and related native coverage
primitives through this module's lazy public exports.
"""

from __future__ import annotations

from importlib.metadata import version as _distribution_version

TYPE_CHECKING = False
if TYPE_CHECKING:
    from livery.extensions.coverage._parts import other_parts as other_parts
    from livery.extensions.coverage._readings import CODE_REGION as CODE_REGION
    from livery.extensions.coverage._readings import (
        EXPANSION_REGION as EXPANSION_REGION,
    )
    from livery.extensions.coverage._readings import FORMAT as FORMAT
    from livery.extensions.coverage._readings import MEASURERS as MEASURERS
    from livery.extensions.coverage._readings import PARTS as PARTS
    from livery.extensions.coverage._readings import SKIPPED_REGION as SKIPPED_REGION
    from livery.extensions.coverage._readings import THROW as THROW
    from livery.extensions.coverage._readings import Reading as Reading
    from livery.extensions.coverage._readings import build_part as build_part
    from livery.extensions.coverage._readings import demangle as demangle
    from livery.extensions.coverage._readings import (
        demangle_rust_symbol as demangle_rust_symbol,
    )
    from livery.extensions.coverage._readings import from_cobertura as from_cobertura
    from livery.extensions.coverage._readings import from_gcov_json as from_gcov_json
    from livery.extensions.coverage._readings import from_llvm_json as from_llvm_json
    from livery.extensions.coverage._readings import line_counts as line_counts
    from livery.extensions.coverage._readings import relativise as relativise
    from livery.extensions.coverage._readings import remove_parts as remove_parts
    from livery.extensions.coverage._readings import stored_part as stored_part
    from livery.extensions.coverage._readings import within as within
    from livery.extensions.coverage._readings import write_part as write_part

__version__: str = _distribution_version("livery-extensions-coverage")

__all__ = [
    "CODE_REGION",
    "EXPANSION_REGION",
    "FORMAT",
    "MEASURERS",
    "PARTS",
    "SKIPPED_REGION",
    "THROW",
    "Reading",
    "__version__",
    "build_part",
    "demangle",
    "demangle_rust_symbol",
    "from_cobertura",
    "from_gcov_json",
    "from_llvm_json",
    "line_counts",
    "other_parts",
    "relativise",
    "remove_parts",
    "stored_part",
    "within",
    "write_part",
]

_EXPORTS: dict[str, str] = {
    "CODE_REGION": "livery.extensions.coverage._readings",
    "EXPANSION_REGION": "livery.extensions.coverage._readings",
    "FORMAT": "livery.extensions.coverage._readings",
    "MEASURERS": "livery.extensions.coverage._readings",
    "PARTS": "livery.extensions.coverage._readings",
    "SKIPPED_REGION": "livery.extensions.coverage._readings",
    "THROW": "livery.extensions.coverage._readings",
    "Reading": "livery.extensions.coverage._readings",
    "build_part": "livery.extensions.coverage._readings",
    "demangle": "livery.extensions.coverage._readings",
    "demangle_rust_symbol": "livery.extensions.coverage._readings",
    "from_cobertura": "livery.extensions.coverage._readings",
    "from_gcov_json": "livery.extensions.coverage._readings",
    "from_llvm_json": "livery.extensions.coverage._readings",
    "line_counts": "livery.extensions.coverage._readings",
    "other_parts": "livery.extensions.coverage._parts",
    "relativise": "livery.extensions.coverage._readings",
    "remove_parts": "livery.extensions.coverage._readings",
    "stored_part": "livery.extensions.coverage._readings",
    "within": "livery.extensions.coverage._readings",
    "write_part": "livery.extensions.coverage._readings",
}


def __getattr__(name: str) -> object:
    """Serve a public helper lazily from ``livery.extensions.coverage`` submodules."""
    import importlib

    module = _EXPORTS.get(name)
    if module is None:
        raise AttributeError(
            f"module 'livery.extensions.coverage' has no attribute {name!r}"
        )
    return getattr(importlib.import_module(module), name)
