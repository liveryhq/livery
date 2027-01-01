"""The toml-reads lint rule: route TOML parses through the SDK's gateway.

Whole-file ``tomllib`` opens in the workshop, its SDK and ``livery.extensions.*``
trip the per-item ``sys.audit("open", ...)`` observer hook and poison test
item footprints with whole-file dependencies on ``workshop.toml`` and
``pyproject.toml``. Callers in ``livery.workshop``, ``livery.extensions.*``,
and root ``tasks.py`` must route TOML reads through ``open_toml``,
``read_toml_file``, or ``parse_toml_text`` so section reads emit
``sys.audit("livery.piece.*", ...)`` events instead.

Lower stdlib-only layers (``livery.footman``, ``livery.toolroom``,
``livery.forge``, ``livery.git``) do not depend on ``livery.workshop_sdk`` and
remain outside this rule's scope, emitting ``sys.audit("livery.piece.*", ...)``
directly where they open workspace manifests. Within the rule's scope, only
``livery.workshop_sdk._toml_files`` itself and ``livery.extensions.pytest._layout`` (a
``pytest11`` startup hook that runs inside scoped sessions where
``livery.workshop_sdk`` is excluded from ``sys.path``, provided it emits
``livery.piece.*`` audit events) may import ``tomllib``.
"""

from __future__ import annotations

import ast
from typing import TYPE_CHECKING

from livery.workshop_sdk import selected_files, step_packages, workspace_dir

if TYPE_CHECKING:
    from livery.extensions.python._parse import ParsedModule
    from livery.workshop_sdk import StepInput, UnitResult

#: The piecewise TOML gateway module that wraps ``tomllib``.
_GATEWAY_MODULE = "livery.workshop_sdk._toml_files"

#: Bootstrap plugin modules allowed to import ``tomllib`` when they emit
#: ``sys.audit("livery.piece.*", ...)`` events directly.
_AUDIT_BOOTSTRAP_MODULES = frozenset({"livery.extensions.pytest._layout"})


def _has_piece_audit(tree: ast.Module) -> bool:
    """Whether *tree* emits at least one ``sys.audit('livery.piece....', ...)`` call."""
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "audit"
            and node.args
            and isinstance(node.args[0], ast.Constant)
            and isinstance(node.args[0].value, str)
            and node.args[0].value.startswith("livery.piece.")
        ):
            return True
    return False


def _in_scope(module: ParsedModule) -> bool:
    """Whether *module* is ``tasks.py``, the workshop, its SDK, or an extension."""
    if module.area == "root":
        return True
    if module.area != "src":
        return False
    dotted = module.dotted
    return (
        dotted == "livery.workshop"
        or dotted.startswith("livery.workshop.")
        or dotted.startswith("livery.workshop_guard")
        or dotted.startswith("livery.workshop_sdk")
        or dotted.startswith("livery.extensions.")
    )


def tomllib_import_lines(tree: ast.Module) -> list[int]:
    """Line numbers of ``import tomllib`` or ``from tomllib import ...`` in *tree*."""
    found: list[int] = []
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Import)
            and any(alias.name == "tomllib" for alias in node.names)
        ) or (
            isinstance(node, ast.ImportFrom)
            and node.level == 0
            and node.module == "tomllib"
        ):
            found.append(node.lineno)
    return sorted(found)


def problems(modules: tuple[ParsedModule, ...]) -> list[str]:
    """Each forbidden ``tomllib`` import in *modules* across workshop and extensions."""
    found: list[str] = []
    for module in modules:
        if not _in_scope(module) or module.dotted == _GATEWAY_MODULE:
            continue
        lines = tomllib_import_lines(module.tree)
        if not lines:
            continue
        if module.dotted in _AUDIT_BOOTSTRAP_MODULES and _has_piece_audit(module.tree):
            continue
        for line in lines:
            found.append(
                f"{module.relative}:{line}: raw tomllib read bypasses piecewise"
                " observation; use livery.workshop_sdk.open_toml, read_toml_file,"
                " or parse_toml_text instead"
            )
    return found


def toml_reads(step: StepInput) -> UnitResult:
    """Refuse raw ``tomllib`` imports in workshop, extensions, and root ``tasks.py``."""
    from livery.extensions.python._parse import parsed_modules, rule_result

    found = problems(parsed_modules(workspace_dir(), step_packages(), selected_files()))
    return rule_result(step, "toml-reads", found)
