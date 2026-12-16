"""Contract reader and host support checks for the Pages destination extension."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from livery.footman import fail
from livery.forge import ci_host, default_ci_host
from livery.workshop import (
    load_contract_unjudged,
    read_contract,
    read_deploy_policy,
    resolve_destinations,
)

#: Default built-site directory uploaded to Pages.
DEFAULT_PATH = "site"

#: Default GitHub deployment environment name for Pages.
DEFAULT_ENVIRONMENT = "github-pages"

#: Default concurrency group name for Pages deployments.
DEFAULT_CONCURRENCY_GROUP = "pages"

#: Immutable pinned action SHAs owned by the Pages destination extension.
PAGES_ACTIONS_PINS: dict[str, str] = {
    "upload-pages": (
        "actions/upload-pages-artifact@fc324d3547104276b827a68afc52ff2a11cc49c9"
        " # v5.0.0"
    ),
    "deploy-pages": (
        "actions/deploy-pages@368f82528645a54fb793d4d04e342629a3f51346 # v5.0.1"
    ),
}


@dataclass(frozen=True)
class PagesConfig:
    """Resolved Pages destination settings from ``[[destinations.site]]``.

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


def _refuse_legacy_pages(root: Path) -> None:
    raw = load_contract_unjudged(root / "workshop.toml")
    if "pages" in raw:
        fail(
            "[pages] has been replaced by [[destinations.site]] with"
            ' provider = "pages"; migrate your workshop.toml'
        )
    docs_table = raw.get("docs")
    if isinstance(docs_table, Mapping) and "publish" in docs_table:
        fail(
            "[docs] publish has been replaced by [[destinations.site]];"
            " migrate your workshop.toml"
        )


def read_pages_config(root: Path) -> PagesConfig:
    """Read and validate Pages destination configuration from *root*'s contract.

    Reads ``[[destinations.site]]`` via [livery.workshop.resolve_destinations][]
    and refuses legacy ``[pages]`` / ``[docs] publish`` keys cleanly. When no
    ``[[destinations.site]]`` target is declared, defaults to enabled on CI
    hosts supporting ``pages_deploy`` (GitHub Actions, GitLab CI) under
    ``[deploy] mode = "normal"``.
    """
    _refuse_legacy_pages(root)
    contract = read_contract(root)
    host_name = _resolved_ci_host(contract)
    supported = ci_host(host_name).supports("pages_deploy")
    policy = read_deploy_policy(contract)

    resolved_sites = resolve_destinations(root, kind="site")
    if resolved_sites:
        pages_target = next(
            (
                item
                for item in resolved_sites
                if item.mode == "normal" and item.effective_provider == "pages"
            ),
            None,
        )
        if pages_target is not None:
            return PagesConfig(
                enabled=True,
                path=pages_target.path or DEFAULT_PATH,
                environment=pages_target.environment or DEFAULT_ENVIRONMENT,
                concurrency_group=(
                    str(pages_target.options.get("concurrency-group") or "").strip()
                    or DEFAULT_CONCURRENCY_GROUP
                ),
                ci_host=host_name,
                supported=supported,
            )
        has_explicit_pages = any(
            item.declared_provider == "pages" or item.effective_provider == "pages"
            for item in resolved_sites
        )
        has_active_other = any(item.mode != "skipped" for item in resolved_sites)
        if has_explicit_pages or has_active_other:
            return PagesConfig(
                enabled=False,
                path=DEFAULT_PATH,
                environment=DEFAULT_ENVIRONMENT,
                concurrency_group=DEFAULT_CONCURRENCY_GROUP,
                ci_host=host_name,
                supported=supported,
            )

    return PagesConfig(
        enabled=supported and policy.mode == "normal",
        path=DEFAULT_PATH,
        environment=DEFAULT_ENVIRONMENT,
        concurrency_group=DEFAULT_CONCURRENCY_GROUP,
        ci_host=host_name,
        supported=supported,
    )


def pages_enabled(root: Path) -> bool:
    """Predicate used by ``extension.toml`` to decide whether Pages CI jobs render."""
    return read_pages_config(root).enabled
