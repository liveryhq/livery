"""The queue extension's public API: deterministic serial merge queue over any forge.

[livery.extensions.queue.queue_tick][] advances the serial merge queue by one
deterministic tick over a [livery.forge.Repository][], returning a
[livery.extensions.queue.QueueTickResult][] of [livery.extensions.queue.QueueEntry][]
records. [livery.extensions.queue.queue_status][] reads the queued pull requests
and their current states ([livery.extensions.queue.QueueStatusEntry][]) without
mutating anything. [livery.extensions.queue.read_queue_config][] reads the
workspace's ``[queue]`` settings ([livery.extensions.queue.QueueConfig][]) from
``workshop.toml``.
"""

from __future__ import annotations

# The literal-False spelling the checkers honour without importing
# `typing`: the names below are what a checker sees, and at runtime
# `__getattr__` serves each from its module when it is read, so importing
# this module loads none of the extension's modules.
TYPE_CHECKING = False
if TYPE_CHECKING:
    from livery.extensions.queue._engine import DEFAULT_LABEL as DEFAULT_LABEL
    from livery.extensions.queue._engine import DEFAULT_MODE as DEFAULT_MODE
    from livery.extensions.queue._engine import (
        DEFAULT_POLL_SECONDS as DEFAULT_POLL_SECONDS,
    )
    from livery.extensions.queue._engine import (
        DEFAULT_REQUIRED_CONTEXT as DEFAULT_REQUIRED_CONTEXT,
    )
    from livery.extensions.queue._engine import (
        DEFAULT_URGENT_LABEL as DEFAULT_URGENT_LABEL,
    )
    from livery.extensions.queue._engine import QueueAction as QueueAction
    from livery.extensions.queue._engine import QueueConfig as QueueConfig
    from livery.extensions.queue._engine import QueueEntry as QueueEntry
    from livery.extensions.queue._engine import QueueState as QueueState
    from livery.extensions.queue._engine import QueueStatusEntry as QueueStatusEntry
    from livery.extensions.queue._engine import QueueTickResult as QueueTickResult
    from livery.extensions.queue._engine import queue_status as queue_status
    from livery.extensions.queue._engine import queue_tick as queue_tick
    from livery.extensions.queue._engine import read_queue_config as read_queue_config

__version__ = "0.0.1"

__all__ = [
    "DEFAULT_LABEL",
    "DEFAULT_MODE",
    "DEFAULT_POLL_SECONDS",
    "DEFAULT_REQUIRED_CONTEXT",
    "DEFAULT_URGENT_LABEL",
    "QueueAction",
    "QueueConfig",
    "QueueEntry",
    "QueueState",
    "QueueStatusEntry",
    "QueueTickResult",
    "__version__",
    "queue_status",
    "queue_tick",
    "read_queue_config",
]

# The module each lazily served name lives in.
_EXPORTS: dict[str, str] = {
    "DEFAULT_LABEL": "livery.extensions.queue._engine",
    "DEFAULT_MODE": "livery.extensions.queue._engine",
    "DEFAULT_POLL_SECONDS": "livery.extensions.queue._engine",
    "DEFAULT_REQUIRED_CONTEXT": "livery.extensions.queue._engine",
    "DEFAULT_URGENT_LABEL": "livery.extensions.queue._engine",
    "QueueAction": "livery.extensions.queue._engine",
    "QueueConfig": "livery.extensions.queue._engine",
    "QueueEntry": "livery.extensions.queue._engine",
    "QueueState": "livery.extensions.queue._engine",
    "QueueStatusEntry": "livery.extensions.queue._engine",
    "QueueTickResult": "livery.extensions.queue._engine",
    "queue_status": "livery.extensions.queue._engine",
    "queue_tick": "livery.extensions.queue._engine",
    "read_queue_config": "livery.extensions.queue._engine",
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
            f"module 'livery.extensions.queue' has no attribute {name!r}"
        )
    return getattr(importlib.import_module(module), name)
