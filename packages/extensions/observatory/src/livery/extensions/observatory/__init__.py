"""Live project CI, merge queue, runner cost, and schedule health observatory extension.

[livery.extensions.observatory.read_observatory_config][] reads ``[observatory]``
from ``workshop.toml`` into an [livery.extensions.observatory.ObservatoryConfig][];
[livery.extensions.observatory.collect_observatory_snapshot][] transforms state-store
telemetry and workspace contracts into a plain-language dashboard dataset;
[livery.extensions.observatory.build_observatory_site][] compiles the self-contained
static Observatory web app; and
[livery.extensions.observatory.update_observatory_index][] publishes the rolling
``index.json`` summary onto ``refs/workshop/observatory/index``.
"""

from __future__ import annotations

from importlib.metadata import version as _distribution_version

TYPE_CHECKING = False
if TYPE_CHECKING:
    from livery.extensions.observatory._contract import (
        DEFAULT_OUTPUT as DEFAULT_OUTPUT,
    )
    from livery.extensions.observatory._contract import (
        DEFAULT_WINDOW as DEFAULT_WINDOW,
    )
    from livery.extensions.observatory._contract import (
        ObservatoryConfig as ObservatoryConfig,
    )
    from livery.extensions.observatory._contract import (
        ObservatoryRates as ObservatoryRates,
    )
    from livery.extensions.observatory._contract import (
        read_observatory_config as read_observatory_config,
    )
    from livery.extensions.observatory._render import (
        build_observatory_site as build_observatory_site,
    )
    from livery.extensions.observatory._render import (
        render_observatory_html as render_observatory_html,
    )
    from livery.extensions.observatory._render import (
        render_observatory_worker_js as render_observatory_worker_js,
    )
    from livery.extensions.observatory._snapshot import (
        OBSERVATORY_INDEX as OBSERVATORY_INDEX,
    )
    from livery.extensions.observatory._snapshot import (
        collect_observatory_snapshot as collect_observatory_snapshot,
    )
    from livery.extensions.observatory._snapshot import (
        update_observatory_index as update_observatory_index,
    )

__version__: str = _distribution_version("livery-extensions-observatory")

__all__ = [
    "DEFAULT_OUTPUT",
    "DEFAULT_WINDOW",
    "OBSERVATORY_INDEX",
    "ObservatoryConfig",
    "ObservatoryRates",
    "__version__",
    "build_observatory_site",
    "collect_observatory_snapshot",
    "read_observatory_config",
    "render_observatory_html",
    "render_observatory_worker_js",
    "update_observatory_index",
]

_EXPORTS: dict[str, str] = {
    "DEFAULT_OUTPUT": "livery.extensions.observatory._contract",
    "DEFAULT_WINDOW": "livery.extensions.observatory._contract",
    "OBSERVATORY_INDEX": "livery.extensions.observatory._snapshot",
    "ObservatoryConfig": "livery.extensions.observatory._contract",
    "ObservatoryRates": "livery.extensions.observatory._contract",
    "build_observatory_site": "livery.extensions.observatory._render",
    "collect_observatory_snapshot": "livery.extensions.observatory._snapshot",
    "read_observatory_config": "livery.extensions.observatory._contract",
    "render_observatory_html": "livery.extensions.observatory._render",
    "render_observatory_worker_js": "livery.extensions.observatory._render",
    "update_observatory_index": "livery.extensions.observatory._snapshot",
}


def __getattr__(name: str) -> object:
    """Serve a public name from its module on each read."""
    import importlib

    module = _EXPORTS.get(name)
    if module is None:
        raise AttributeError(
            f"module 'livery.extensions.observatory' has no attribute {name!r}"
        )
    return getattr(importlib.import_module(module), name)
