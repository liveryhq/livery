"""The no-kill-zero lint rule: forbid raw ``os.kill(..., 0)`` process probes.

On Windows, ``os.kill(pid, 0)`` sends ``CTRL_C_EVENT`` to the attached console
group instead of performing a POSIX signal-0 liveness check, causing stray
``KeyboardInterrupt`` cancellations across concurrent processes and test
runners. Callers that need to test whether a PID exists must use
``livery.footman.alive(pid)`` instead.

The rule is a step of the lint phase, ``[phases.lint.no-kill-zero]``, over the
shared AST parse of the workspace's python sources (root ``tasks.py`` and each
package's ``src``). Only the three low-level liveness helper modules
(``livery.footman._gc``, ``livery.strongroom._store``, and ``livery.git._ops``)
are exempt, and only when they retain an explicit Windows platform guard.
"""

from __future__ import annotations

import ast
from typing import TYPE_CHECKING

from livery.footman import fail
from livery.workshop import selected_files

if TYPE_CHECKING:
    from livery.extensions.python._parse import ParsedModule
    from livery.workshop import PhaseContext

#: Low-level modules implementing platform-dispatched liveness probes.
_ALLOWED_LIVENESS_MODULES = frozenset(
    {
        "livery.footman._gc",
        "livery.strongroom._store",
        "livery.git._ops",
    }
)


def _is_zero_int(node: ast.expr) -> bool:
    """Whether *node* is the integer literal ``0`` (excluding ``False``)."""
    return (
        isinstance(node, ast.Constant)
        and isinstance(node.value, int)
        and not isinstance(node.value, bool)
        and node.value == 0
    )


def _signal_is_zero(call: ast.Call) -> bool:
    """Whether *call* passes ``0`` as the signal argument."""
    if len(call.args) >= 2:
        return _is_zero_int(call.args[1])
    return any(
        kw.arg in ("sig", "signal") and _is_zero_int(kw.value) for kw in call.keywords
    )


def _has_windows_platform_guard(tree: ast.Module) -> bool:
    """Whether *tree* guards POSIX ``os.kill`` with a Windows platform check."""
    has_sys_platform = False
    has_win32 = False
    has_os_name = False
    has_nt = False
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
            if node.value.id == "sys" and node.attr == "platform":
                has_sys_platform = True
            elif node.value.id == "os" and node.attr == "name":
                has_os_name = True
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            if node.value == "win32":
                has_win32 = True
            elif node.value == "nt":
                has_nt = True
    return (has_sys_platform and has_win32) or (has_os_name and has_nt)


def kill_zero_lines(tree: ast.Module) -> list[int]:
    """Lines of ``os.kill(..., 0)`` calls in *tree* (including aliased/from imports)."""
    os_aliases: set[str] = set()
    kill_aliases: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "os":
                    os_aliases.add(alias.asname or "os")
        elif (
            isinstance(node, ast.ImportFrom) and node.level == 0 and node.module == "os"
        ):
            for alias in node.names:
                if alias.name == "kill":
                    kill_aliases.add(alias.asname or "kill")
    if not os_aliases and not kill_aliases:
        return []
    found: list[int] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        is_os_kill = (
            isinstance(node.func, ast.Attribute)
            and node.func.attr == "kill"
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id in os_aliases
        )
        is_direct_kill = (
            isinstance(node.func, ast.Name) and node.func.id in kill_aliases
        )
        if (is_os_kill or is_direct_kill) and _signal_is_zero(node):
            found.append(node.lineno)
    return sorted(found)


def problems(modules: tuple[ParsedModule, ...]) -> list[str]:
    """Each forbidden ``os.kill(..., 0)`` call in *modules* under root or src."""
    found: list[str] = []
    for module in modules:
        if module.area not in ("root", "src"):
            continue
        lines = kill_zero_lines(module.tree)
        if not lines:
            continue
        if module.dotted in _ALLOWED_LIVENESS_MODULES and _has_windows_platform_guard(
            module.tree
        ):
            continue
        for line in lines:
            found.append(
                f"{module.relative}:{line}: os.kill(..., 0) sends CTRL_C_EVENT on"
                " Windows; use livery.footman.alive(pid) instead"
            )
    return found


def no_kill_zero(ctx: PhaseContext) -> None:
    """Refuse ``os.kill(..., 0)`` outside guarded low-level liveness helpers."""
    from livery.extensions.python._parse import parsed_modules

    found = problems(parsed_modules(ctx.root, ctx.packages, selected_files(ctx)))
    if found:
        fail("the sources break the no-kill-zero rule:\n  " + "\n  ".join(found))
