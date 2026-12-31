"""Footman verbs for the neutral deployment destinations seam (``fm deploy``)."""

from __future__ import annotations

from typing import Annotated

from livery.footman import Arg, doc, dry_run, fail, group
from livery.workshop._contract import load_contract
from livery.workshop._destinations import (
    deploy_destinations,
    read_deploy_policy,
    resolve_destinations,
)
from livery.workshop._extensions import workspace_root

deploy = group(
    "deploy",
    help="Deploy declared [[destinations.<kind>]] targets or inspect their status",
)


@deploy.default(rehearse=True)
def deploy_default(
    target: Annotated[
        Arg[str], doc("optional single destination name (all targets when omitted)")
    ] = "",
    kind: Annotated[str, doc("optional destination kind filter")] = "",
) -> None:
    """Deploy matching declared ``[[destinations.<kind>]]`` targets."""
    root = workspace_root()
    if root is None:
        fail("no workspace: no workshop.toml above the working directory")
    results = deploy_destinations(root, target=target, kind=kind, dry_run=dry_run())
    if not results:
        print("  deploy: no [[destinations.*]] targets declared")
        return
    for item in results:
        if item.mode == "skipped":
            print(f"  skip {item.kind}/{item.target_name}: {item.skip_reason}")
            continue
        prefix = "[dry-run] " if item.dry_run else ""
        detail = f"{item.files_written} written"
        if item.files_skipped:
            detail += f", {item.files_skipped} skipped"
        if item.files_deleted:
            detail += f", {item.files_deleted} deleted"
        where = item.preview_url or item.destination
        suffix = f" -> {where}" if where else ""
        print(
            f"  {prefix}{item.kind}/{item.target_name}"
            f" ({item.provider}, {item.mode}): {detail}{suffix}"
        )


@deploy.task(name="status", effect="query")
def deploy_status(
    kind: Annotated[str, doc("optional destination kind filter")] = "",
    provider: Annotated[str, doc("optional provider name filter")] = "",
) -> None:
    """Print active ``[deploy]`` policy, CI host, and declared destination targets."""
    from livery.ci import default_backend

    root = workspace_root()
    if root is None:
        fail("no workspace: no workshop.toml above the working directory")
    contract = load_contract(root / "workshop.toml")
    policy = read_deploy_policy(contract)
    ci_tbl = contract.get("ci")
    forge_tbl = contract.get("forge")
    ci_host = (
        str(ci_tbl.get("host") or "").strip()
        if isinstance(ci_tbl, dict) and ci_tbl.get("host")
        else default_backend(
            str(forge_tbl.get("kind") or "github").strip()
            if isinstance(forge_tbl, dict)
            else "github"
        ).kind
    )
    print(f"Deploy policy: mode={policy.mode} (CI host: {ci_host})")
    if policy.local_root:
        print(f"  local-root: {policy.local_root}")
    if policy.local_url:
        print(f"  local-url:  {policy.local_url}")
    targets = resolve_destinations(root, kind=kind)
    if provider:
        targets = tuple(
            item
            for item in targets
            if provider in (item.effective_provider, item.declared_provider)
        )
    if not targets:
        print("  targets: (none declared)")
        return
    for item in targets:
        if item.mode == "skipped":
            print(f"  {item.kind}/{item.name}: skipped ({item.skip_reason})")
            continue
        provider_note = (
            f"{item.declared_provider} -> {item.effective_provider}"
            if item.declared_provider
            and item.declared_provider != item.effective_provider
            else item.effective_provider
        )
        extra = ""
        if item.preview_url:
            extra = f" -> {item.preview_url}"
        elif item.local_dest is not None:
            extra = f" -> {item.local_dest}"
        elif item.environment:
            extra = f" [env: {item.environment}]"
        host_native = (
            item.provider_spec.host_native if item.provider_spec is not None else ""
        )
        if host_native:
            extra += f" [host-native: {host_native}]"
        print(
            f"  {item.kind}/{item.name}: {item.mode} via {provider_note}"
            f" (path: {item.path or '(none)'}){extra}"
        )
