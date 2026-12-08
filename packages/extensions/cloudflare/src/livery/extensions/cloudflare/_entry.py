"""Isolated Tier 1 entry point for Cloudflare CI publishing.

Invoked as ``python3 -I -m livery.extensions.cloudflare._entry`` inside an
isolated environment holding pinned ``livery-extensions-cloudflare`` alone.
Never imports workspace packages or ``tasks.py``; reads ``workshop.toml``
strictly as TOML data and publishes configured targets over Cloudflare's REST
API v4 using ``CLOUDFLARE_API_TOKEN``.
"""

from __future__ import annotations

import argparse
import os
import sys
import tomllib
from collections.abc import Mapping, Sequence
from pathlib import Path

from livery.extensions.cloudflare._api import (
    CloudflareClient,
    CloudflareError,
    HttpOpener,
)
from livery.extensions.cloudflare._contract import (
    API_BASE,
    TOKEN_ENV,
    CloudflareConfig,
    R2Target,
    parse_cloudflare_config,
)
from livery.extensions.cloudflare._r2 import R2SyncResult, sync_r2_directory
from livery.footman import Failed, fail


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


def _select_r2_targets(cfg: CloudflareConfig, target_name: str) -> tuple[R2Target, ...]:
    if not target_name:
        return cfg.r2
    matched = tuple(t for t in cfg.r2 if t.name == target_name)
    if not matched:
        known = ", ".join(t.name for t in cfg.r2) or "(none)"
        fail(f"unknown Cloudflare R2 target {target_name!r}; configured: {known}")
    return matched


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
    data = _read_raw_contract(root)
    cfg = parse_cloudflare_config(data, environ=env)
    targets = _select_r2_targets(cfg, target_name)
    if not targets:
        print("  cloudflare: no [[cloudflare.r2]] targets configured")
        return ()

    token = (env.get(TOKEN_ENV) or "").strip()
    try:
        client = CloudflareClient(
            cfg.account_id,
            token,
            base_url=api_base,
            opener=opener,
        )
    except CloudflareError as error:
        fail(str(error))

    results: list[R2SyncResult] = []
    for target in targets:
        source_dir = _resolve_dir(root, target.path)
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
        deploy_r2_targets(
            Path(parsed.root).resolve(),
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
