"""Public API of the workshop self-testing loop and scale bench.

Exposes the loop stack helpers ([livery.workshop_e2e.LOOP_MEMBERS][],
[livery.workshop_e2e.dev_members][], [livery.workshop_e2e.loop_stack][],
[livery.workshop_e2e.checkout_index][],
[livery.workshop_e2e.build_content_named][],
[livery.workshop_e2e.write_dev_index][]) and the loop workspace sweeper
([livery.workshop_e2e.report_loop][]).
"""

from __future__ import annotations

from importlib.metadata import version as _distribution_version

TYPE_CHECKING = False
if TYPE_CHECKING:
    from livery.workshop_e2e._e2e import LOOP_MEMBERS as LOOP_MEMBERS
    from livery.workshop_e2e._e2e import build_content_named as build_content_named
    from livery.workshop_e2e._e2e import checkout_index as checkout_index
    from livery.workshop_e2e._e2e import dev_members as dev_members
    from livery.workshop_e2e._e2e import loop_stack as loop_stack
    from livery.workshop_e2e._e2e import write_dev_index as write_dev_index
    from livery.workshop_e2e._sweep import report_loop as report_loop

__version__: str = _distribution_version("livery-workshop-e2e")

__all__ = [
    "LOOP_MEMBERS",
    "__version__",
    "build_content_named",
    "checkout_index",
    "dev_members",
    "loop_stack",
    "report_loop",
    "write_dev_index",
]

_EXPORTS: dict[str, str] = {
    "LOOP_MEMBERS": "livery.workshop_e2e._e2e",
    "build_content_named": "livery.workshop_e2e._e2e",
    "checkout_index": "livery.workshop_e2e._e2e",
    "dev_members": "livery.workshop_e2e._e2e",
    "loop_stack": "livery.workshop_e2e._e2e",
    "report_loop": "livery.workshop_e2e._sweep",
    "write_dev_index": "livery.workshop_e2e._e2e",
}


def __getattr__(name: str) -> object:
    """Serve a public name from its module, each time it is read."""
    import importlib

    module = _EXPORTS.get(name)
    if module is None:
        raise AttributeError(f"module 'livery.workshop_e2e' has no attribute {name!r}")
    return getattr(importlib.import_module(module), name)
