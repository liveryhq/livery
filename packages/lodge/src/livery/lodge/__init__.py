"""Disposable named local development forge environments (lodges).

Each lodge owns one directory under ``<footman.data_dir()>/lodge/envs/<name>/``,
runs on its own free port with stripped runner environments and host-qualified
credentials, and publishes an enforced ``<org>/workshop-config`` repository so
any livery workspace transfers into a lodge without editing ``workshop.toml``.
"""

from __future__ import annotations

from importlib.metadata import version as _distribution_version

TYPE_CHECKING = False
if TYPE_CHECKING:
    from livery.lodge._config import render_workshop_config as render_workshop_config
    from livery.lodge._docker import compose_project as compose_project
    from livery.lodge._docker import render_compose_yaml as render_compose_yaml
    from livery.lodge._lifecycle import config_text as config_text
    from livery.lodge._lifecycle import create as create
    from livery.lodge._lifecycle import credential_helper as credential_helper
    from livery.lodge._lifecycle import describe as describe
    from livery.lodge._lifecycle import down as down
    from livery.lodge._lifecycle import lodge_logs as lodge_logs
    from livery.lodge._lifecycle import open_lodge as open_lodge
    from livery.lodge._lifecycle import remove as remove
    from livery.lodge._lifecycle import restart as restart
    from livery.lodge._lifecycle import up as up
    from livery.lodge._paths import ADMIN_USER as ADMIN_USER
    from livery.lodge._paths import CACHE_MODES as CACHE_MODES
    from livery.lodge._paths import CACHES as CACHES
    from livery.lodge._paths import DEFAULT_LODGE as DEFAULT_LODGE
    from livery.lodge._paths import DEFAULT_ORG as DEFAULT_ORG
    from livery.lodge._paths import FORGES as FORGES
    from livery.lodge._paths import MODES as MODES
    from livery.lodge._paths import Lodge as Lodge
    from livery.lodge._paths import cache_dir as cache_dir
    from livery.lodge._paths import envs_dir as envs_dir
    from livery.lodge._paths import host_qualifier as host_qualifier
    from livery.lodge._paths import lodge as lodge
    from livery.lodge._paths import lodge_dir as lodge_dir
    from livery.lodge._paths import lodge_for_directory as lodge_for_directory
    from livery.lodge._paths import lodges as lodges
    from livery.lodge._paths import resolve_lodge_name as resolve_lodge_name
    from livery.lodge._paths import web_login as web_login
    from livery.lodge._preview import DeployedPreview as DeployedPreview
    from livery.lodge._preview import (
        list_deployed_targets as list_deployed_targets,
    )
    from livery.lodge._preview import make_preview_server as make_preview_server
    from livery.lodge._preview import start_preview as start_preview
    from livery.lodge._preview import stop_preview as stop_preview
    from livery.lodge._proc import daemon_environment as daemon_environment
    from livery.lodge._proc import purge_cache as purge_cache
    from livery.lodge._proc import removal_blocker as removal_blocker
    from livery.lodge._proc import remove_tree as remove_tree
    from livery.lodge._runners import RunnerSpec as RunnerSpec
    from livery.lodge._runners import parse_runners as parse_runners
    from livery.lodge._sweep import report_lodges as report_lodges

__version__: str = _distribution_version("livery-lodge")

__all__ = [
    "ADMIN_USER",
    "CACHES",
    "CACHE_MODES",
    "DEFAULT_LODGE",
    "DEFAULT_ORG",
    "FORGES",
    "MODES",
    "DeployedPreview",
    "Lodge",
    "RunnerSpec",
    "__version__",
    "cache_dir",
    "compose_project",
    "config_text",
    "create",
    "credential_helper",
    "daemon_environment",
    "describe",
    "down",
    "envs_dir",
    "host_qualifier",
    "list_deployed_targets",
    "lodge",
    "lodge_dir",
    "lodge_for_directory",
    "lodge_logs",
    "lodges",
    "make_preview_server",
    "open_lodge",
    "parse_runners",
    "purge_cache",
    "removal_blocker",
    "remove",
    "remove_tree",
    "render_compose_yaml",
    "render_workshop_config",
    "report_lodges",
    "resolve_lodge_name",
    "restart",
    "start_preview",
    "stop_preview",
    "up",
    "web_login",
]

_EXPORTS: dict[str, str] = {
    "ADMIN_USER": "livery.lodge._paths",
    "CACHE_MODES": "livery.lodge._paths",
    "CACHES": "livery.lodge._paths",
    "DEFAULT_LODGE": "livery.lodge._paths",
    "DEFAULT_ORG": "livery.lodge._paths",
    "FORGES": "livery.lodge._paths",
    "MODES": "livery.lodge._paths",
    "DeployedPreview": "livery.lodge._preview",
    "Lodge": "livery.lodge._paths",
    "RunnerSpec": "livery.lodge._runners",
    "cache_dir": "livery.lodge._paths",
    "compose_project": "livery.lodge._docker",
    "config_text": "livery.lodge._lifecycle",
    "create": "livery.lodge._lifecycle",
    "credential_helper": "livery.lodge._lifecycle",
    "daemon_environment": "livery.lodge._proc",
    "describe": "livery.lodge._lifecycle",
    "down": "livery.lodge._lifecycle",
    "envs_dir": "livery.lodge._paths",
    "host_qualifier": "livery.lodge._paths",
    "list_deployed_targets": "livery.lodge._preview",
    "lodge": "livery.lodge._paths",
    "lodge_dir": "livery.lodge._paths",
    "lodge_for_directory": "livery.lodge._paths",
    "lodge_logs": "livery.lodge._lifecycle",
    "lodges": "livery.lodge._paths",
    "make_preview_server": "livery.lodge._preview",
    "open_lodge": "livery.lodge._lifecycle",
    "parse_runners": "livery.lodge._runners",
    "purge_cache": "livery.lodge._proc",
    "removal_blocker": "livery.lodge._proc",
    "remove": "livery.lodge._lifecycle",
    "remove_tree": "livery.lodge._proc",
    "render_compose_yaml": "livery.lodge._docker",
    "render_workshop_config": "livery.lodge._config",
    "report_lodges": "livery.lodge._sweep",
    "resolve_lodge_name": "livery.lodge._paths",
    "restart": "livery.lodge._lifecycle",
    "start_preview": "livery.lodge._preview",
    "stop_preview": "livery.lodge._preview",
    "up": "livery.lodge._lifecycle",
    "web_login": "livery.lodge._paths",
}


def __getattr__(name: str) -> object:
    """Serve a public name from its module lazily on first read."""
    import importlib

    module = _EXPORTS.get(name)
    if module is None:
        raise AttributeError(f"module 'livery.lodge' has no attribute {name!r}")
    return getattr(importlib.import_module(module), name)
