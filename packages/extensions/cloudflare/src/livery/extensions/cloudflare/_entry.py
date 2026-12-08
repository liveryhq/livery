"""Isolated Tier 1 entry point for Cloudflare CI publishing.

Invoked as ``python3 -I -m livery.extensions.cloudflare._entry`` inside an
isolated environment holding pinned ``livery-extensions-cloudflare`` alone.
Never imports workspace packages or ``tasks.py``; reads ``workshop.toml``
strictly as TOML data and publishes configured R2, Workers Static Assets, and
Pages targets over Cloudflare's REST API v4 using ``CLOUDFLARE_API_TOKEN``.
"""

from __future__ import annotations

import argparse
import os
import sys
import tomllib
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import TypeVar

from livery.extensions.cloudflare._api import (
    CloudflareClient,
    CloudflareError,
    HttpOpener,
)
from livery.extensions.cloudflare._contract import (
    API_BASE,
    CloudflareConfig,
    PagesTarget,
    R2Target,
    WorkersTarget,
    parse_cloudflare_config,
    resolve_token,
    token_env_candidates,
)
from livery.extensions.cloudflare._pages import (
    PagesDeployResult,
    deploy_pages_directory,
)
from livery.extensions.cloudflare._r2 import R2SyncResult, sync_r2_directory
from livery.extensions.cloudflare._workers import (
    WorkersDeployResult,
    deploy_workers_assets,
)
from livery.footman import Failed, fail

_TargetT = TypeVar("_TargetT", R2Target, WorkersTarget, PagesTarget)


def _read_raw_contract(root: Path) -> dict[str, object]:
    """Read *root*'s ``workshop.toml`` strictly as TOML data without judging."""
    path = root / "workshop.toml"
    if not path.is_file():
        fail(f"no workshop.toml at {path}")
    try:
        return tomllib.loads(path.read_text("utf-8"))
    except (OSError, tomllib.TOMLDecodeError, UnicodeDecodeError) as error:
        fail(f"cannot read {path}: {error}")


def _resolve_dir(root: Path, raw_path: str) -> Path:
    candidate = Path(raw_path)
    return candidate if candidate.is_absolute() else (root / candidate)


def _select_targets(
    targets: tuple[_TargetT, ...], target_name: str, *, label: str
) -> tuple[_TargetT, ...]:
    if not target_name:
        return targets
    matched = tuple(t for t in targets if t.name == target_name)
    if not matched:
        known = ", ".join(t.name for t in targets) or "(none)"
        fail(f"unknown Cloudflare {label} target {target_name!r}; configured: {known}")
    return matched


def _build_client(
    cfg: CloudflareConfig,
    *,
    service: str,
    token_env: str,
    environ: Mapping[str, str],
    api_base: str,
    opener: HttpOpener | None,
) -> CloudflareClient:
    token, _var = resolve_token(service, environ=environ, token_env=token_env)
    if not token:
        checked = " or ".join(token_env_candidates(service, token_env=token_env))
        fail(f"Cloudflare API token is required (set {checked})")
    try:
        return CloudflareClient(
            cfg.account_id,
            token,
            base_url=api_base,
            opener=opener,
        )
    except CloudflareError as error:
        fail(str(error))


def deploy_r2_targets(
    root: Path,
    *,
    target_name: str = "",
    dry_run: bool = False,
    environ: Mapping[str, str] | None = None,
    api_base: str = API_BASE,
    opener: HttpOpener | None = None,
) -> tuple[R2SyncResult, ...]:
    """Deploy configured ``[[cloudflare.r2]]`` targets from *root*'s contract."""
    env = os.environ if environ is None else environ
    cfg = parse_cloudflare_config(_read_raw_contract(root), environ=env)
    targets = _select_targets(cfg.r2, target_name, label="R2")
    if not targets:
        print("  cloudflare: no [[cloudflare.r2]] targets configured")
        return ()

    results: list[R2SyncResult] = []
    for target in targets:
        source_dir = _resolve_dir(root, target.path)
        with _build_client(
            cfg,
            service="r2",
            token_env=target.token_env,
            environ=env,
            api_base=api_base,
            opener=opener,
        ) as client:
            try:
                result = sync_r2_directory(client, source_dir, target, dry_run=dry_run)
            except CloudflareError as error:
                fail(str(error))
        results.append(result)
        prefix_note = f"/{target.prefix}" if target.prefix else ""
        if dry_run:
            print(
                f"  r2 {target.name} ({target.bucket}{prefix_note}):"
                f" dry-run — {result.planned_uploads} to upload,"
                f" {len(result.skipped)} immutable skipped,"
                f" {result.planned_deletes} stale to delete"
            )
        else:
            print(
                f"  r2 {target.name} ({target.bucket}{prefix_note}):"
                f" uploaded {len(result.uploaded)},"
                f" skipped {len(result.skipped)},"
                f" deleted {len(result.deleted)}"
            )
    return tuple(results)


def deploy_workers_targets(
    root: Path,
    *,
    target_name: str = "",
    dry_run: bool = False,
    environ: Mapping[str, str] | None = None,
    api_base: str = API_BASE,
    opener: HttpOpener | None = None,
) -> tuple[WorkersDeployResult, ...]:
    """Deploy configured ``[[cloudflare.workers]]`` Static Assets targets."""
    env = os.environ if environ is None else environ
    cfg = parse_cloudflare_config(_read_raw_contract(root), environ=env)
    targets = _select_targets(cfg.workers, target_name, label="Workers")
    if not targets:
        print("  cloudflare: no [[cloudflare.workers]] targets configured")
        return ()

    results: list[WorkersDeployResult] = []
    for target in targets:
        source_dir = _resolve_dir(root, target.path)
        with _build_client(
            cfg,
            service="workers",
            token_env=target.token_env,
            environ=env,
            api_base=api_base,
            opener=opener,
        ) as client:
            try:
                result = deploy_workers_assets(
                    client, source_dir, target, dry_run=dry_run
                )
            except CloudflareError as error:
                fail(str(error))
        results.append(result)
        if dry_run:
            print(
                f"  workers {target.name} ({target.script}):"
                f" dry-run — {result.planned_uploads} to upload,"
                f" {result.skipped_files} cached"
            )
        else:
            print(
                f"  workers {target.name} ({target.script}):"
                f" uploaded {result.uploaded_files},"
                f" skipped {result.skipped_files}"
                f" ({result.total_files} total)"
            )
    return tuple(results)


def deploy_pages_targets(
    root: Path,
    *,
    target_name: str = "",
    dry_run: bool = False,
    environ: Mapping[str, str] | None = None,
    api_base: str = API_BASE,
    opener: HttpOpener | None = None,
) -> tuple[PagesDeployResult, ...]:
    """Deploy configured ``[[cloudflare.pages]]`` Direct Upload targets."""
    env = os.environ if environ is None else environ
    cfg = parse_cloudflare_config(_read_raw_contract(root), environ=env)
    targets = _select_targets(cfg.pages, target_name, label="Pages")
    if not targets:
        print("  cloudflare: no [[cloudflare.pages]] targets configured")
        return ()

    results: list[PagesDeployResult] = []
    for target in targets:
        source_dir = _resolve_dir(root, target.path)
        with _build_client(
            cfg,
            service="pages",
            token_env=target.token_env,
            environ=env,
            api_base=api_base,
            opener=opener,
        ) as client:
            try:
                result = deploy_pages_directory(
                    client, source_dir, target, dry_run=dry_run
                )
            except CloudflareError as error:
                fail(str(error))
        results.append(result)
        branch_note = f"@{target.branch}" if target.branch else ""
        if dry_run:
            print(
                f"  pages {target.name} ({target.project}{branch_note}):"
                f" dry-run — {result.planned_uploads} to upload,"
                f" {result.skipped_files} cached"
            )
        else:
            url_note = f" -> {result.deployment_url}" if result.deployment_url else ""
            print(
                f"  pages {target.name} ({target.project}{branch_note}):"
                f" uploaded {result.uploaded_files},"
                f" skipped {result.skipped_files}{url_note}"
            )
    return tuple(results)


def deploy_all_targets(
    root: Path,
    *,
    kind: str = "all",
    target_name: str = "",
    dry_run: bool = False,
    environ: Mapping[str, str] | None = None,
    api_base: str = API_BASE,
    opener: HttpOpener | None = None,
) -> tuple[
    tuple[R2SyncResult, ...],
    tuple[WorkersDeployResult, ...],
    tuple[PagesDeployResult, ...],
]:
    """Dispatch configured R2, Workers Static Assets, and Pages targets."""
    if kind == "r2":
        return (
            deploy_r2_targets(
                root,
                target_name=target_name,
                dry_run=dry_run,
                environ=environ,
                api_base=api_base,
                opener=opener,
            ),
            (),
            (),
        )
    if kind == "workers":
        return (
            (),
            deploy_workers_targets(
                root,
                target_name=target_name,
                dry_run=dry_run,
                environ=environ,
                api_base=api_base,
                opener=opener,
            ),
            (),
        )
    if kind == "pages":
        return (
            (),
            (),
            deploy_pages_targets(
                root,
                target_name=target_name,
                dry_run=dry_run,
                environ=environ,
                api_base=api_base,
                opener=opener,
            ),
        )
    if kind != "all":
        fail(
            f"unknown Cloudflare destination kind {kind!r};"
            " use all, r2, workers, or pages"
        )

    env = os.environ if environ is None else environ
    cfg = parse_cloudflare_config(_read_raw_contract(root), environ=env)
    if not (cfg.r2 or cfg.workers or cfg.pages):
        print("  cloudflare: no targets configured")
        return (), (), ()

    r2_res = (
        deploy_r2_targets(
            root,
            target_name=target_name,
            dry_run=dry_run,
            environ=env,
            api_base=api_base,
            opener=opener,
        )
        if cfg.r2 and (not target_name or any(t.name == target_name for t in cfg.r2))
        else ()
    )
    workers_res = (
        deploy_workers_targets(
            root,
            target_name=target_name,
            dry_run=dry_run,
            environ=env,
            api_base=api_base,
            opener=opener,
        )
        if cfg.workers
        and (not target_name or any(t.name == target_name for t in cfg.workers))
        else ()
    )
    pages_res = (
        deploy_pages_targets(
            root,
            target_name=target_name,
            dry_run=dry_run,
            environ=env,
            api_base=api_base,
            opener=opener,
        )
        if cfg.pages
        and (not target_name or any(t.name == target_name for t in cfg.pages))
        else ()
    )
    if target_name and not (r2_res or workers_res or pages_res):
        known = ", ".join(
            [
                *(t.name for t in cfg.r2),
                *(t.name for t in cfg.workers),
                *(t.name for t in cfg.pages),
            ]
        )
        fail(f"unknown Cloudflare target {target_name!r}; configured: {known}")
    return r2_res, workers_res, pages_res


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry point for ``python3 -I -m livery.extensions.cloudflare._entry``."""
    parser = argparse.ArgumentParser(
        prog="livery.extensions.cloudflare._entry",
        description=(
            "Deploy configured Cloudflare destinations without entering the workspace."
        ),
    )
    parser.add_argument(
        "--root",
        default=".",
        help="workspace root directory (default: current directory)",
    )
    parser.add_argument(
        "--kind",
        default="all",
        help="destination kind to deploy: all, r2, workers, or pages (default: all)",
    )
    parser.add_argument(
        "--target",
        default="",
        help="optional single target name to deploy (default: all configured targets)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="plan uploads and deletions without mutating Cloudflare",
    )
    parser.add_argument(
        "--api-base",
        default=API_BASE,
        help="Cloudflare API base URL override (default: production v4 API)",
    )
    parsed = parser.parse_args(list(argv) if argv is not None else None)
    try:
        deploy_all_targets(
            Path(parsed.root).resolve(),
            kind=parsed.kind,
            target_name=parsed.target,
            dry_run=parsed.dry_run,
            api_base=parsed.api_base,
        )
    except (Failed, CloudflareError) as error:
        print(f"cloudflare: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
