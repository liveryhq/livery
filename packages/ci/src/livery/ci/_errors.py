"""Error types raised when building or compiling CI specifications.

Reach for [livery.ci.CIError][] to catch any specification or backend
failure, [livery.ci.Unsupported][] for missing backend capabilities, and
[livery.ci.ExpressionError][] for disallowed host syntax inside IR nodes.
"""

from __future__ import annotations


class CIError(Exception):
    """Base error for invalid CI specifications, unknown backends, or rendering."""


class Unsupported(CIError):
    """Raised when a CI backend does not support a requested feature or capability."""


class ExpressionError(CIError):
    """Raised when an IR field contains raw host syntax or cannot compile."""
