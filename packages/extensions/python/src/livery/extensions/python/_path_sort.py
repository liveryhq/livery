"""The path-sort lint rule: ``sorted(*.rglob(...))`` must use an explicit sort key.

``Path`` comparisons on Windows are case-insensitive (``PureWindowsPath`` folds
case before ordering), so ``sorted(tree.rglob("*"))`` yields a different order
on Windows than on POSIX whenever a tree mixes upper- and lower-case names.
Passing ``key=lambda p: p.as_posix()`` (or sorting POSIX strings such as
``p.relative_to(root).as_posix()``) keeps tree walks deterministic across
platforms.

The rule is a step of the lint phase, ``[phases.lint.path-sort]``, over the
shared AST parse of the workspace's python sources (root ``tasks.py`` and each
package's ``src``).
"""

from __future__ import annotations

import ast
from typing import TYPE_CHECKING

from livery.footman import fail
from livery.workshop import selected_files

if TYPE_CHECKING:
    from livery.extensions.python._parse import ParsedModule
    from livery.workshop import PhaseContext


def _is_rglob_call(node: ast.expr) -> bool:
    """Whether *node* is a ``<expr>.rglob(...)`` call."""
    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "rglob"
    )


def _is_raw_rglob_iterable(arg: ast.expr) -> bool:
    """Whether *arg* yields raw ``Path`` objects from ``.rglob(...)``."""
    if _is_rglob_call(arg):
        return True
    return isinstance(arg, (ast.GeneratorExp, ast.ListComp)) and (
        len(arg.generators) == 1
        and _is_rglob_call(arg.generators[0].iter)
        and isinstance(arg.generators[0].target, ast.Name)
        and isinstance(arg.elt, ast.Name)
        and arg.elt.id == arg.generators[0].target.id
    )


def unsorted_rglob_lines(tree: ast.Module) -> list[int]:
    """Lines of ``sorted(...)`` calls sorting raw ``rglob`` Paths without a key."""
    found: list[int] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        if not (isinstance(node.func, ast.Name) and node.func.id == "sorted"):
            continue
        if not node.args:
            continue
        if any(kw.arg == "key" for kw in node.keywords):
            continue
        if _is_raw_rglob_iterable(node.args[0]):
            found.append(node.lineno)
    return sorted(found)


def problems(modules: tuple[ParsedModule, ...]) -> list[str]:
    """Each raw ``sorted(*.rglob(...))`` call in *modules* under ``root`` or ``src``."""
    found: list[str] = []
    for module in modules:
        if module.area not in ("root", "src"):
            continue
        for line in unsorted_rglob_lines(module.tree):
            found.append(
                f"{module.relative}:{line}: sorted(*.rglob(...)) without key= compares"
                " Path objects case-insensitively on Windows; pass"
                " key=lambda p: p.as_posix() or sort POSIX strings"
            )
    return found


def path_sort(ctx: PhaseContext) -> None:
    """Refuse raw ``sorted(*.rglob(...))`` calls lacking an explicit sort key."""
    from livery.extensions.python._parse import parsed_modules

    found = problems(parsed_modules(ctx.root, ctx.packages, selected_files(ctx)))
    if found:
        fail("the sources break the path-sort rule:\n  " + "\n  ".join(found))
