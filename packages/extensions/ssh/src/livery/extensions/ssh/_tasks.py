"""Footman plugin verbs for the SSH destination extension (``fm ssh.*``)."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Annotated

from livery.extensions.ssh._contract import read_ssh_config
from livery.extensions.ssh._entry import deploy_ssh_targets
from livery.footman import doc, dry_run, fail, group
from livery.workshop_sdk import find_workspace_root


def workspace_root(start: Path | None = None) -> Path | None:
    """Locate the enclosing workspace directory containing ``workshop.toml``."""
    found = find_workspace_root(str(start) if start is not None else ".")
    return Path(found) if found is not None else None


ssh = group(
    "ssh",
    help="Inspect and deploy SSH static-site destination targets",
)


@ssh.task(name="status", effect="query")
def ssh_status() -> None:
    """Report the workspace's SSH static-site destination configuration."""
    root = workspace_root()
    if root is None:
        fail("no workspace: no workshop.toml above the working directory")
    cfg = read_ssh_config(root)
    state = "enabled" if (cfg.enabled and cfg.targets) else "inactive"
    key_state = "set" if os.environ.get(cfg.key_env, "").strip() else "unset"
    print(f"SSH destination: {state}")
    print(f"  host:        {cfg.host or '(unset)'}")
    print(f"  user:        {cfg.user or '(unset)'}")
    print(f"  port:        {cfg.port}")
    print(f"  remote-root: {cfg.remote_root or '(unset)'}")
    print(f"  environment: {cfg.environment}")
    print(f"  key ({cfg.key_env}): {key_state}")
    if not cfg.targets:
        print("  targets:     (none)")
        return
    print(f"  targets:     {len(cfg.targets)}")
    for target in cfg.targets:
        mode = "atomic" if target.atomic else "in-place"
        print(
            f"    - {target.name}: {target.path}"
            f" -> ssh://{target.user}@{target.host}:{target.port}{target.remote_path}"
            f" ({mode})"
        )


@ssh.task(name="deploy", rehearse=True)
def ssh_deploy(
    target: Annotated[
        str,
        doc("Single ssh site target name to deploy; all targets when omitted."),
    ] = "",
) -> None:
    """Deploy configured ``ssh`` static-site targets over tar-over-SSH."""
    root = workspace_root()
    if root is None:
        fail("no workspace: no workshop.toml above the working directory")
    deploy_ssh_targets(root, target_name=target, dry_run=dry_run())
