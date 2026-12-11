"""Package-level checks for ``livery-lodge``."""

from __future__ import annotations

import livery.lodge as package


def test_imports_and_carries_a_version() -> None:
    from importlib.metadata import version

    assert package.__version__ == version("livery-lodge")


def test_the_public_surface_is_pinned() -> None:
    assert set(package.__all__) == {
        "ADMIN_PASSWORD",
        "ADMIN_USER",
        "CACHES",
        "DEFAULT_LODGE",
        "DEFAULT_ORG",
        "DeployedPreview",
        "FORGES",
        "Lodge",
        "MODES",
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
    }
