"""Pages site-hosting destination extension for the livery workshop.

[livery.extensions.pages.read_pages_config][] reads ``[pages]`` and
``[docs] publish`` from ``workshop.toml`` into a
[livery.extensions.pages.PagesConfig][]; [livery.extensions.pages.pages_enabled][]
answers whether the Pages CI deployment jobs render for a workspace and
refuses explicitly when Pages hosting is requested on Gitea.
"""

from __future__ import annotations

TYPE_CHECKING = False
if TYPE_CHECKING:
    from livery.extensions.pages._contract import (
        DEFAULT_CONCURRENCY_GROUP as DEFAULT_CONCURRENCY_GROUP,
    )
    from livery.extensions.pages._contract import (
        DEFAULT_ENVIRONMENT as DEFAULT_ENVIRONMENT,
    )
    from livery.extensions.pages._contract import DEFAULT_PATH as DEFAULT_PATH
    from livery.extensions.pages._contract import (
        PAGES_ACTIONS_PINS as PAGES_ACTIONS_PINS,
    )
    from livery.extensions.pages._contract import PagesConfig as PagesConfig
    from livery.extensions.pages._contract import pages_enabled as pages_enabled
    from livery.extensions.pages._contract import (
        read_pages_config as read_pages_config,
    )

__version__ = "0.0.1"

__all__ = [
    "DEFAULT_CONCURRENCY_GROUP",
    "DEFAULT_ENVIRONMENT",
    "DEFAULT_PATH",
    "PAGES_ACTIONS_PINS",
    "PagesConfig",
    "__version__",
    "pages_enabled",
    "read_pages_config",
]

_EXPORTS: dict[str, str] = {
    "DEFAULT_CONCURRENCY_GROUP": "livery.extensions.pages._contract",
    "DEFAULT_ENVIRONMENT": "livery.extensions.pages._contract",
    "DEFAULT_PATH": "livery.extensions.pages._contract",
    "PAGES_ACTIONS_PINS": "livery.extensions.pages._contract",
    "PagesConfig": "livery.extensions.pages._contract",
    "pages_enabled": "livery.extensions.pages._contract",
    "read_pages_config": "livery.extensions.pages._contract",
}


def __getattr__(name: str) -> object:
    """Serve a public name from its module on each read."""
    import importlib

    module = _EXPORTS.get(name)
    if module is None:
        raise AttributeError(
            f"module 'livery.extensions.pages' has no attribute {name!r}"
        )
    return getattr(importlib.import_module(module), name)
