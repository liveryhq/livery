"""End-to-end and scale harness test seams for ``livery-workshop-e2e``.

Re-exports internal workshop substrate helpers lazily and without module-level
attribute caching so test monkeypatches against the defining modules remain
live while keeping ``livery.workshop.testing`` focused on the extension
conformance kit.
"""

from __future__ import annotations

import importlib
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from livery.workshop._ci_tasks import trigger_runs
    from livery.workshop._composition import canonical, closure
    from livery.workshop._extensions import (
        SELF,
        declaration,
        distribution_of,
        installed_extensions,
        list_in_root,
        root_set,
    )
    from livery.workshop._forge_lane import connect_forge
    from livery.workshop._metrics import run_file
    from livery.workshop._new_project import (
        SETUP_BRANCH,
        birth_extensions,
        canonical_extensions,
    )
    from livery.workshop._packages import declare_edge
    from livery.workshop._proved import ReadSetEntry, UnitRow, rows_for_run
    from livery.workshop._runs import successor
    from livery.workshop._scaffolding import (
        available_templates,
        chain_needs,
        template_chain,
    )
    from livery.workshop._series import LOOP
    from livery.workshop._shard import DURATIONS, shard_of
    from livery.workshop._speed import forge_shard_row
    from livery.workshop._templates import apply_project, render_member
    from livery.workshop._variables import declared_variables, placed

_EXPORTS: dict[str, str] = {
    "DURATIONS": "livery.workshop._shard",
    "LOOP": "livery.workshop._series",
    "ReadSetEntry": "livery.workshop._proved",
    "SELF": "livery.workshop._extensions",
    "SETUP_BRANCH": "livery.workshop._new_project",
    "UnitRow": "livery.workshop._proved",
    "apply_project": "livery.workshop._templates",
    "available_templates": "livery.workshop._scaffolding",
    "birth_extensions": "livery.workshop._new_project",
    "canonical": "livery.workshop._composition",
    "canonical_extensions": "livery.workshop._new_project",
    "chain_needs": "livery.workshop._scaffolding",
    "closure": "livery.workshop._composition",
    "connect_forge": "livery.workshop._forge_lane",
    "declaration": "livery.workshop._extensions",
    "declare_edge": "livery.workshop._packages",
    "declared_variables": "livery.workshop._variables",
    "distribution_of": "livery.workshop._extensions",
    "forge_shard_row": "livery.workshop._speed",
    "installed_extensions": "livery.workshop._extensions",
    "list_in_root": "livery.workshop._extensions",
    "placed": "livery.workshop._variables",
    "render_member": "livery.workshop._templates",
    "root_set": "livery.workshop._extensions",
    "rows_for_run": "livery.workshop._proved",
    "run_file": "livery.workshop._metrics",
    "shard_of": "livery.workshop._shard",
    "successor": "livery.workshop._runs",
    "template_chain": "livery.workshop._scaffolding",
    "trigger_runs": "livery.workshop._ci_tasks",
}


def __getattr__(name: str) -> object:
    module = _EXPORTS.get(name)
    if module is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    return getattr(importlib.import_module(module), name)


def __dir__() -> list[str]:
    return sorted({*globals(), *__all__})


__all__ = [
    "DURATIONS",
    "LOOP",
    "SELF",
    "SETUP_BRANCH",
    "ReadSetEntry",
    "UnitRow",
    "apply_project",
    "available_templates",
    "birth_extensions",
    "canonical",
    "canonical_extensions",
    "chain_needs",
    "closure",
    "connect_forge",
    "declaration",
    "declare_edge",
    "declared_variables",
    "distribution_of",
    "forge_shard_row",
    "installed_extensions",
    "list_in_root",
    "placed",
    "render_member",
    "root_set",
    "rows_for_run",
    "run_file",
    "shard_of",
    "successor",
    "template_chain",
    "trigger_runs",
]
