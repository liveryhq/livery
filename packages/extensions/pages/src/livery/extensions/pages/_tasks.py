"""Footman plugin verbs for the Pages destination extension (``fm pages.*``)."""

from __future__ import annotations

from livery.extensions.pages._contract import read_pages_config
from livery.footman import fail, group
from livery.workshop import workspace_root

pages = group(
    "pages",
    help="Inspect Pages site-hosting destination configuration",
)


@pages.task(name="status", effect="query")
def pages_status() -> None:
    """Report the workspace's Pages destination configuration and CI host support."""
    root = workspace_root()
    if root is None:
        fail("no workspace: no workshop.toml above the working directory")
    cfg = read_pages_config(root)
    state = "enabled" if cfg.enabled else "inactive"
    support = "supported" if cfg.supported else "unsupported"
    print(f"Pages destination: {state} (CI host: {cfg.ci_host}, {support})")
    print(f"  path:        {cfg.path}")
    print(f"  environment: {cfg.environment}")
    print(f"  concurrency: {cfg.concurrency_group}")
