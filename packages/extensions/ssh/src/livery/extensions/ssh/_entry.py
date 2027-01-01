"""Isolated Tier 1 entry point for SSH static-site CI publishing.

Invoked as ``python3 -I -m livery.extensions.ssh._entry`` inside an isolated
environment holding pinned ``livery-extensions-ssh`` alone. Never imports
workspace packages or ``tasks.py``; loads ``workshop.toml`` through
``load_contract_unjudged`` so forge ``workshop-config`` enforcement (such as
``[enforced.deploy] mode = "local"`` or ``"off"``) is always honoured.
"""

from __future__ import annotations

import argparse
import os
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path

from livery.extensions.ssh._contract import (
    SshDeployResult,
    SshError,
    SshSiteTarget,
    parse_ssh_config,
)
from livery.extensions.ssh._transport import deploy_ssh_site
from livery.footman import Failed, fail
from livery.workshop_sdk import (
    DeployOutcome,
    DeployTarget,
    SdkError,
    answer,
    find_workspace_root,
    is_host_bound,
    load_standalone_contract,
)


def _in_ci() -> bool:
    """Whether this process is running inside a CI runner."""
    return bool(
        os.environ.get("GITHUB_ACTIONS")
        or os.environ.get("GITEA_ACTIONS")
        or os.environ.get("GITLAB_CI")
    )


def _read_raw_contract(root: Path, *, refresh: bool = False) -> dict[str, object]:
    """Read *root*'s ``workshop.toml`` with active ``workshop-config`` unjudged."""
    del refresh
    path = root / "workshop.toml"
    if not path.is_file():
        fail(f"no workshop.toml at {path}")
    try:
        return load_standalone_contract(str(root))
    except (SdkError, Failed, OSError, UnicodeDecodeError) as error:
        fail(f"cannot read {path}: {error}")


def _deploy_blocked_reason(contract: Mapping[str, object]) -> str:
    """Return a non-empty reason when deploy policy forbids SSH connections."""
    deploy_tbl = contract.get("deploy")
    mode = (
        str(deploy_tbl.get("mode") or "normal").strip()
        if isinstance(deploy_tbl, Mapping)
        else "normal"
    )
    if mode == "off":
        return "deploy disabled ([deploy] mode = 'off')"
    if mode == "local":
        return "deploy redirected to local mode ([deploy] mode = 'local')"
    return ""


def _resolve_dir(root: Path, raw_path: str) -> Path:
    candidate = Path(raw_path)
    return candidate if candidate.is_absolute() else (root / candidate)


def _select_targets(
    targets: tuple[SshSiteTarget, ...], target_name: str
) -> tuple[SshSiteTarget, ...]:
    if not target_name:
        return targets
    matched = tuple(target for target in targets if target.name == target_name)
    if not matched:
        known = ", ".join(target.name for target in targets) or "(none)"
        fail(f"unknown SSH site target {target_name!r}; configured: {known}")
    return matched


def deploy_ssh_targets(
    root: Path,
    *,
    target_name: str = "",
    dry_run: bool = False,
    environ: Mapping[str, str] | None = None,
    ssh_bin: str | None = None,
    keyscan_bin: str | None = None,
    refresh: bool = False,
) -> tuple[SshDeployResult, ...]:
    """Deploy configured ``ssh`` site targets from *root*'s contract."""
    env = os.environ if environ is None else environ
    raw = _read_raw_contract(root, refresh=refresh)
    blocked = _deploy_blocked_reason(raw)
    if blocked:
        print(f"  ssh: skipping deploy ({blocked})")
        return ()
    cfg = parse_ssh_config(raw, environ=env, default_workspace_name=root.resolve().name)
    raw_ssh = raw.get("ssh")
    if isinstance(raw_ssh, Mapping) and raw_ssh.get("enabled") is False:
        print("  ssh: disabled ([ssh] enabled = false)")
        return ()
    targets = _select_targets(cfg.targets, target_name)
    if not targets:
        print("  ssh: no ssh site targets configured")
        return ()

    results: list[SshDeployResult] = []
    for target in targets:
        source_dir = _resolve_dir(root, target.path)
        try:
            result = deploy_ssh_site(
                source_dir,
                target,
                root=root,
                environ=env,
                dry_run=dry_run,
                ssh_bin=ssh_bin,
                keyscan_bin=keyscan_bin,
            )
        except SshError as error:
            fail(str(error))
        results.append(result)
        dest_label = (
            f"ssh://{result.user}@{result.host}:{result.port}{result.remote_path}"
        )
        if dry_run:
            print(
                f"  ssh {result.target_name} ({dest_label}):"
                f" dry-run — {result.files_count} files ({result.total_bytes} bytes)"
            )
        else:
            mode_label = "atomic" if result.atomic else "in-place"
            print(
                f"  ssh {result.target_name} ({dest_label}):"
                f" deployed {result.files_count} files ({mode_label})"
            )
    return tuple(results)


def deploy_destination(
    target: DeployTarget,
    *,
    dry_run: bool = False,
    root: Path | None = None,
    environ: Mapping[str, str] | None = None,
    ssh_bin: str | None = None,
    keyscan_bin: str | None = None,
) -> DeployOutcome:
    """Provider callable registered for ``fm deploy`` on the ``ssh`` provider."""
    provider = target.provider
    if provider != "ssh":
        fail(f"unsupported SSH destination provider {provider!r}")
    ws_root = (
        root
        if root is not None
        else (
            Path(str(answer("workshop.workspace-dir")))
            if is_host_bound()
            else Path(find_workspace_root() or ".")
        )
    )
    results = deploy_ssh_targets(
        ws_root,
        target_name=target.name,
        dry_run=dry_run,
        environ=environ,
        ssh_bin=ssh_bin,
        keyscan_bin=keyscan_bin,
    )
    if not results:
        return DeployOutcome(
            target=target.name,
            url="",
            uploaded=0,
            skipped=0,
            message="skipped:SSH deployment skipped by configuration or policy",
        )
    res = results[0]
    return DeployOutcome(
        target=target.name,
        url=f"ssh://{res.user}@{res.host}:{res.port}{res.remote_path}",
        uploaded=res.files_count,
        skipped=0,
    )


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry point for ``python3 -I -m livery.extensions.ssh._entry``."""
    parser = argparse.ArgumentParser(
        prog="livery.extensions.ssh._entry",
        description=(
            "Deploy configured SSH static-site destinations without entering"
            " the workspace."
        ),
    )
    parser.add_argument(
        "--root",
        default=".",
        help="workspace root directory (default: current directory)",
    )
    parser.add_argument(
        "--target",
        action="append",
        default=[],
        help=(
            "optional target name to deploy"
            " (repeatable; default: all configured targets)"
        ),
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="package archive and report counts without opening an SSH connection",
    )
    parsed = parser.parse_args(list(argv) if argv is not None else None)
    targets = [t for t in parsed.target if t] or [""]
    try:
        for target_name in targets:
            deploy_ssh_targets(
                Path(parsed.root).resolve(),
                target_name=target_name,
                dry_run=parsed.dry_run,
                refresh=_in_ci(),
            )
    except (Failed, SshError) as error:
        print(f"ssh: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
