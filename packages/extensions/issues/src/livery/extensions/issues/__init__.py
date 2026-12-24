"""The issues extension's public API: optional work tracking over any forge.

[livery.extensions.issues.assignee_limit][] reads the workspace's
``[issues] assignees`` policy. [livery.extensions.issues.parse_ref][] parses
an issue reference as a number or a title to file.
[livery.extensions.issues.branch_name][] and
[livery.extensions.issues.worktree_path][] derive an issue's branch and linked
worktree path. [livery.extensions.issues.branch_issue][],
[livery.extensions.issues.resolve_closes][], and
[livery.extensions.issues.with_closes][] wire pull requests to close their
linked issue on merge.
"""

from __future__ import annotations

from importlib.metadata import version as _distribution_version

# The literal-False spelling the checkers honour without importing
# `typing`: the names below are what a checker sees, and at runtime
# `__getattr__` serves each from its module when it is read, so importing
# this module loads none of the extension's modules.
TYPE_CHECKING = False
if TYPE_CHECKING:
    from livery.extensions.issues._core import assignee_limit as assignee_limit
    from livery.extensions.issues._core import branch_issue as branch_issue
    from livery.extensions.issues._core import branch_name as branch_name
    from livery.extensions.issues._core import parse_ref as parse_ref
    from livery.extensions.issues._core import resolve_closes as resolve_closes
    from livery.extensions.issues._core import with_closes as with_closes
    from livery.extensions.issues._core import worktree_path as worktree_path

__version__: str = _distribution_version("livery-extensions-issues")

__all__ = [
    "__version__",
    "assignee_limit",
    "branch_issue",
    "branch_name",
    "parse_ref",
    "resolve_closes",
    "with_closes",
    "worktree_path",
]

# The module each lazily served name lives in.
_EXPORTS: dict[str, str] = {
    "assignee_limit": "livery.extensions.issues._core",
    "branch_issue": "livery.extensions.issues._core",
    "branch_name": "livery.extensions.issues._core",
    "parse_ref": "livery.extensions.issues._core",
    "resolve_closes": "livery.extensions.issues._core",
    "with_closes": "livery.extensions.issues._core",
    "worktree_path": "livery.extensions.issues._core",
}


def __getattr__(name: str) -> object:
    """Serve a public name from its module, each time it is read.

    The value is never kept here, so a test that patches the name in
    its module is read through.
    """
    import importlib

    module = _EXPORTS.get(name)
    if module is None:
        raise AttributeError(
            f"module 'livery.extensions.issues' has no attribute {name!r}"
        )
    return getattr(importlib.import_module(module), name)
