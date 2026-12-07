"""Contract reader and host support checks for the Pages destination extension."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from livery.footman import fail
from livery.forge import ci_host, default_ci_host
from livery.workshop import read_contract

#: Default built-site directory uploaded to Pages.
DEFAULT_PATH = "site"

#: Default GitHub deployment environment name for Pages.
DEFAULT_ENVIRONMENT = "github-pages"

#: Default concurrency group name for Pages deployments.
DEFAULT_CONCURRENCY_GROUP = "pages"

#: Immutable pinned action SHAs owned by the Pages destination extension.
PAGES_ACTIONS_PINS: dict[str, str] = {
    "upload-pages": (
        "actions/upload-pages-artifact@7b1f4a764d45c48632c6b24a0339c27f5614fb0b"
        " # v4.0.0"
    ),
    "deploy-pages": (
        "actions/deploy-pages@d6db90164ac5ed86f2b6aed7e0febac5b3c0c03e # v4.0.5"
    ),
}


@dataclass(frozen=True)
class PagesConfig:
    """Resolved Pages destination settings from ``workshop.toml``.

    Attributes:
        enabled: Whether Pages deployment is active for this workspace.
        path: Built site directory uploaded to Pages.
        environment: GitHub deployment environment name for Pages.
        concurrency_group: Concurrency group serializing Pages deploys.
        ci_host: Resolved CI host identifier (``github-actions``, ``gitlab-ci``,
            or ``gitea-actions``).
        supported: Whether *ci_host* supports the ``pages_deploy`` capability.
    """

    enabled: bool
    path: str = DEFAULT_PATH
    environment: str = DEFAULT_ENVIRONMENT
    concurrency_group: str = DEFAULT_CONCURRENCY_GROUP
    ci_host: str = "github-actions"
    supported: bool = True


def _resolved_ci_host(contract: Mapping[str, object]) -> str:
    ci_table = contract.get("ci")
    if isinstance(ci_table, Mapping):
        override = str(ci_table.get("host") or "").strip()
        if override:
            return override
    forge_table = contract.get("forge")
    kind = (
        str(forge_table.get("kind") or "").strip()
        if isinstance(forge_table, Mapping)
        else ""
    )
    return default_ci_host(kind or "github")


def read_pages_config(root: Path) -> PagesConfig:
    """Read and validate Pages destination configuration from *root*'s contract.

    Refuses explicitly if Pages publishing is requested (via
    ``[docs] publish = "pages"`` or ``[pages] enabled = true``) on a CI host
    that lacks the ``pages_deploy`` capability (such as Gitea Actions).
    """
    contract = read_contract(root)
    host_name = _resolved_ci_host(contract)
    supported = ci_host(host_name).supports("pages_deploy")

    pages_table = contract.get("pages")
    pages_map: Mapping[str, object] = (
        pages_table if isinstance(pages_table, Mapping) else {}
    )
    docs_table = contract.get("docs")
    docs_map: Mapping[str, object] = (
        docs_table if isinstance(docs_table, Mapping) else {}
    )

    explicit_enabled = pages_map.get("enabled")
    docs_publish = str(docs_map.get("publish") or "").strip()

    if explicit_enabled is False:
        enabled = False
    elif explicit_enabled is True:
        if not supported:
            fail(
                f"{host_name} does not support Pages deployment"
                " (capability: pages_deploy); set [pages] enabled = false or"
                ' [docs] publish = "container" / "ssh" / "none"'
            )
        enabled = True
    elif docs_publish:
        if docs_publish == "pages":
            if not supported:
                fail(
                    f'{host_name} does not support [docs] publish = "pages"'
                    " (capability: pages_deploy); use"
                    ' [docs] publish = "container", "ssh", or "none"'
                )
            enabled = True
        else:
            enabled = False
    else:
        enabled = supported

    path = str(pages_map.get("path") or "").strip() or DEFAULT_PATH
    environment = str(pages_map.get("environment") or "").strip() or DEFAULT_ENVIRONMENT
    concurrency_group = (
        str(pages_map.get("concurrency-group") or "").strip()
        or DEFAULT_CONCURRENCY_GROUP
    )
    return PagesConfig(
        enabled=enabled,
        path=path,
        environment=environment,
        concurrency_group=concurrency_group,
        ci_host=host_name,
        supported=supported,
    )


def pages_enabled(root: Path) -> bool:
    """Predicate used by ``extension.toml`` to decide whether Pages CI jobs render."""
    return read_pages_config(root).enabled
