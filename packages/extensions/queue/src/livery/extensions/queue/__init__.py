"""The queue extension's public API: deterministic merge queue over any forge.

[livery.extensions.queue.queue_tick][] advances the merge queue by one
deterministic tick over a [livery.forge.Repository][], returning a
[livery.extensions.queue.QueueTickResult][] of [livery.extensions.queue.QueueEntry][]
records. [livery.extensions.queue.queue_status][] reads the queued pull requests
and their current states ([livery.extensions.queue.QueueStatusEntry][]) without
mutating anything. [livery.extensions.queue.read_queue_config][] reads the
workspace's ``[queue]`` settings ([livery.extensions.queue.QueueConfig][]) from
``workshop.toml``.
"""

from __future__ import annotations

from importlib.metadata import version as _distribution_version

# The literal-False spelling the checkers honour without importing
# `typing`: the names below are what a checker sees, and at runtime
# `__getattr__` serves each from its module when it is read, so importing
# this module loads none of the extension's modules.
TYPE_CHECKING = False
if TYPE_CHECKING:
    from livery.extensions.queue._batch import (
        DEFAULT_BATCH_STARTUP_TIMEOUT_SECONDS as DEFAULT_BATCH_STARTUP_TIMEOUT_SECONDS,
    )
    from livery.extensions.queue._batch import (
        DEFAULT_BATCH_WINDOW_SECONDS as DEFAULT_BATCH_WINDOW_SECONDS,
    )
    from livery.extensions.queue._batch import (
        DEFAULT_MAX_BATCH_SIZE as DEFAULT_MAX_BATCH_SIZE,
    )
    from livery.extensions.queue._batch import (
        DEFAULT_MAX_SPECULATIVE as DEFAULT_MAX_SPECULATIVE,
    )
    from livery.extensions.queue._batch import (
        MAX_BATCH_WINDOW_SECONDS as MAX_BATCH_WINDOW_SECONDS,
    )
    from livery.extensions.queue._batch import QUEUE_STATE as QUEUE_STATE
    from livery.extensions.queue._batch import BatchBuilder as BatchBuilder
    from livery.extensions.queue._batch import BatchMember as BatchMember
    from livery.extensions.queue._batch import BatchQueueState as BatchQueueState
    from livery.extensions.queue._batch import BatchState as BatchState
    from livery.extensions.queue._batch import BatchStateStore as BatchStateStore
    from livery.extensions.queue._batch import ConflictResult as ConflictResult
    from livery.extensions.queue._batch import EvictionAction as EvictionAction
    from livery.extensions.queue._batch import EvictionRecord as EvictionRecord
    from livery.extensions.queue._batch import FakeBatchBuilder as FakeBatchBuilder
    from livery.extensions.queue._batch import GitBatchBuilder as GitBatchBuilder
    from livery.extensions.queue._batch import GitBatchStateStore as GitBatchStateStore
    from livery.extensions.queue._batch import (
        MemoryBatchStateStore as MemoryBatchStateStore,
    )
    from livery.extensions.queue._batch import RedTreeRecord as RedTreeRecord
    from livery.extensions.queue._batch import SynthesizedBatch as SynthesizedBatch
    from livery.extensions.queue._batch import (
        is_prose_only_path as is_prose_only_path,
    )
    from livery.extensions.queue._batch import (
        is_prose_only_paths as is_prose_only_paths,
    )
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

__version__: str = _distribution_version("livery-extensions-queue")

__all__ = [
    "DEFAULT_BATCH_STARTUP_TIMEOUT_SECONDS",
    "DEFAULT_BATCH_WINDOW_SECONDS",
    "DEFAULT_LABEL",
    "DEFAULT_MAX_BATCH_SIZE",
    "DEFAULT_MAX_SPECULATIVE",
    "DEFAULT_MODE",
    "DEFAULT_POLL_SECONDS",
    "DEFAULT_REQUIRED_CONTEXT",
    "DEFAULT_URGENT_LABEL",
    "MAX_BATCH_WINDOW_SECONDS",
    "QUEUE_STATE",
    "BatchBuilder",
    "BatchMember",
    "BatchQueueState",
    "BatchState",
    "BatchStateStore",
    "ConflictResult",
    "EvictionAction",
    "EvictionRecord",
    "FakeBatchBuilder",
    "GitBatchBuilder",
    "GitBatchStateStore",
    "MemoryBatchStateStore",
    "QueueAction",
    "QueueConfig",
    "QueueEntry",
    "QueueState",
    "QueueStatusEntry",
    "QueueTickResult",
    "RedTreeRecord",
    "SynthesizedBatch",
    "__version__",
    "is_prose_only_path",
    "is_prose_only_paths",
    "queue_status",
    "queue_tick",
    "read_queue_config",
]

# The module each lazily served name lives in.
_EXPORTS: dict[str, str] = {
    "BatchBuilder": "livery.extensions.queue._batch",
    "BatchMember": "livery.extensions.queue._batch",
    "BatchQueueState": "livery.extensions.queue._batch",
    "BatchState": "livery.extensions.queue._batch",
    "BatchStateStore": "livery.extensions.queue._batch",
    "ConflictResult": "livery.extensions.queue._batch",
    "DEFAULT_BATCH_STARTUP_TIMEOUT_SECONDS": "livery.extensions.queue._batch",
    "DEFAULT_BATCH_WINDOW_SECONDS": "livery.extensions.queue._batch",
    "DEFAULT_LABEL": "livery.extensions.queue._engine",
    "DEFAULT_MAX_BATCH_SIZE": "livery.extensions.queue._batch",
    "DEFAULT_MAX_SPECULATIVE": "livery.extensions.queue._batch",
    "DEFAULT_MODE": "livery.extensions.queue._engine",
    "DEFAULT_POLL_SECONDS": "livery.extensions.queue._engine",
    "DEFAULT_REQUIRED_CONTEXT": "livery.extensions.queue._engine",
    "DEFAULT_URGENT_LABEL": "livery.extensions.queue._engine",
    "EvictionAction": "livery.extensions.queue._batch",
    "EvictionRecord": "livery.extensions.queue._batch",
    "FakeBatchBuilder": "livery.extensions.queue._batch",
    "GitBatchBuilder": "livery.extensions.queue._batch",
    "GitBatchStateStore": "livery.extensions.queue._batch",
    "MAX_BATCH_WINDOW_SECONDS": "livery.extensions.queue._batch",
    "MemoryBatchStateStore": "livery.extensions.queue._batch",
    "QUEUE_STATE": "livery.extensions.queue._batch",
    "QueueAction": "livery.extensions.queue._engine",
    "QueueConfig": "livery.extensions.queue._engine",
    "QueueEntry": "livery.extensions.queue._engine",
    "QueueState": "livery.extensions.queue._engine",
    "QueueStatusEntry": "livery.extensions.queue._engine",
    "QueueTickResult": "livery.extensions.queue._engine",
    "RedTreeRecord": "livery.extensions.queue._batch",
    "SynthesizedBatch": "livery.extensions.queue._batch",
    "is_prose_only_path": "livery.extensions.queue._batch",
    "is_prose_only_paths": "livery.extensions.queue._batch",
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
