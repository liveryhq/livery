"""Footman plugin verbs for the Cloudflare extension (``fm cloudflare.*``)."""

from __future__ import annotations

import os
from typing import Annotated

from livery.extensions.cloudflare._contract import (
    SERVICE_TOKEN_ENVS,
    TOKEN_ENV,
    read_cloudflare_config,
    resolve_token,
    token_env_candidates,
)
from livery.extensions.cloudflare._entry import (
    deploy_pages_targets,
    deploy_r2_targets,
    deploy_workers_targets,
)
from livery.footman import doc, fail, group
from livery.workshop import workspace_root

cloudflare = group(
    "cloudflare",
    help="Inspect and deploy Cloudflare R2, Workers Assets, and Pages targets",
)

cloudflare_r2 = cloudflare.group(
    "r2",
    help="Deploy configured Cloudflare R2 bucket targets",
)

cloudflare_workers = cloudflare.group(
    "workers",
    help="Deploy configured Cloudflare Workers Static Assets targets",
)

cloudflare_pages = cloudflare.group(
    "pages",
    help="Deploy configured Cloudflare Pages Direct Upload targets",
)


def _token_summary(service: str) -> str:
    token, var = resolve_token(service)
    if not token:
        checked = " or ".join(token_env_candidates(service))
        return f"unset (set {checked})"
    if var == SERVICE_TOKEN_ENVS.get(service):
        return f"{var} (set)"
    return f"{var} (fallback)"


@cloudflare.task(name="status")
def cloudflare_status() -> None:
    """Report the workspace's Cloudflare destination configuration and credentials."""
    root = workspace_root()
    if root is None:
        fail("no workspace: no workshop.toml above the working directory")
    cfg = read_cloudflare_config(root)
    has_any = bool(cfg.r2 or cfg.workers or cfg.pages)
    state = "enabled" if (cfg.enabled and has_any) else "inactive"
    token_state = "set" if os.environ.get(TOKEN_ENV, "").strip() else "unset"
    account_label = cfg.account_id or "(unset)"
    print(f"Cloudflare destination: {state}")
    print(f"  account-id:  {account_label}")
    print(f"  environment: {cfg.environment}")
    print(f"  token ({TOKEN_ENV}): {token_state}")
    print(f"  r2 token:      {_token_summary('r2')}")
    print(f"  workers token: {_token_summary('workers')}")
    print(f"  pages token:   {_token_summary('pages')}")
    if not cfg.r2:
        print("  r2 targets:      (none)")
    else:
        print(f"  r2 targets:      {len(cfg.r2)}")
        for r2_target in cfg.r2:
            prefix = f"/{r2_target.prefix}" if r2_target.prefix else ""
            print(
                f"    - {r2_target.name}: {r2_target.path}"
                f" -> r2://{r2_target.bucket}{prefix}"
            )
    if not cfg.workers:
        print("  workers targets: (none)")
    else:
        print(f"  workers targets: {len(cfg.workers)}")
        for w_target in cfg.workers:
            print(
                f"    - {w_target.name}: {w_target.path}"
                f" -> worker:{w_target.script}"
                f" ({w_target.not_found_handling})"
            )
    if not cfg.pages:
        print("  pages targets:   (none)")
    else:
        print(f"  pages targets:   {len(cfg.pages)}")
        for p_target in cfg.pages:
            branch = f"@{p_target.branch}" if p_target.branch else ""
            print(
                f"    - {p_target.name}: {p_target.path}"
                f" -> pages:{p_target.project}{branch}"
            )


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


@cloudflare_workers.task(name="deploy")
def cloudflare_workers_deploy(
    target: Annotated[
        str,
        doc(
            "Single [[cloudflare.workers]] target name to deploy;"
            " all targets when omitted."
        ),
    ] = "",
    dry_run: Annotated[
        bool,
        doc(
            "Open the upload session and report counts without uploading or deploying."
        ),
    ] = False,
) -> None:
    """Deploy configured ``[[cloudflare.workers]]`` Static Assets targets."""
    root = workspace_root()
    if root is None:
        fail("no workspace: no workshop.toml above the working directory")
    deploy_workers_targets(root, target_name=target, dry_run=dry_run)


@cloudflare_pages.task(name="deploy")
def cloudflare_pages_deploy(
    target: Annotated[
        str,
        doc(
            "Single [[cloudflare.pages]] target name to deploy;"
            " all targets when omitted."
        ),
    ] = "",
    dry_run: Annotated[
        bool,
        doc("Check missing assets and report counts without creating a deployment."),
    ] = False,
) -> None:
    """Deploy configured ``[[cloudflare.pages]]`` Direct Upload targets."""
    root = workspace_root()
    if root is None:
        fail("no workspace: no workshop.toml above the working directory")
    deploy_pages_targets(root, target_name=target, dry_run=dry_run)
