"""Footman plugin verbs for the Cloudflare extension (``fm cloudflare.*``)."""

from __future__ import annotations

import os
from typing import Annotated

from livery.extensions.cloudflare._contract import (
    TOKEN_ENV,
    read_cloudflare_config,
)
from livery.extensions.cloudflare._entry import deploy_r2_targets
from livery.footman import doc, fail, group
from livery.workshop import workspace_root

cloudflare = group(
    "cloudflare",
    help="Inspect and deploy Cloudflare R2 and static-site destinations",
)

cloudflare_r2 = cloudflare.group(
    "r2",
    help="Deploy configured Cloudflare R2 bucket targets",
)


@cloudflare.task(name="status")
def cloudflare_status() -> None:
    """Report the workspace's Cloudflare destination configuration and credentials."""
    root = workspace_root()
    if root is None:
        fail("no workspace: no workshop.toml above the working directory")
    cfg = read_cloudflare_config(root)
    state = "enabled" if (cfg.enabled and cfg.r2) else "inactive"
    token_state = "set" if os.environ.get(TOKEN_ENV, "").strip() else "unset"
    account_label = cfg.account_id or "(unset)"
    print(f"Cloudflare destination: {state}")
    print(f"  account-id:  {account_label}")
    print(f"  environment: {cfg.environment}")
    print(f"  token ({TOKEN_ENV}): {token_state}")
    if not cfg.r2:
        print("  r2 targets:  (none)")
        return
    print(f"  r2 targets:  {len(cfg.r2)}")
    for target in cfg.r2:
        prefix = f"/{target.prefix}" if target.prefix else ""
        print(f"    - {target.name}: {target.path} -> r2://{target.bucket}{prefix}")


@cloudflare_r2.task(name="deploy")
def cloudflare_r2_deploy(
    target: Annotated[
        str,
        doc(
            "Single [[cloudflare.r2]] target name to deploy; all targets when omitted."
        ),
    ] = "",
    dry_run: Annotated[
        bool,
        doc("Plan uploads and deletions without mutating the R2 bucket."),
    ] = False,
) -> None:
    """Deploy configured ``[[cloudflare.r2]]`` targets to Cloudflare R2."""
    root = workspace_root()
    if root is None:
        fail("no workspace: no workshop.toml above the working directory")
    deploy_r2_targets(root, target_name=target, dry_run=dry_run)
