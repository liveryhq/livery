"""Cloudflare publishing destination extension for the livery workshop.

[livery.extensions.cloudflare.read_cloudflare_config][] reads ``[cloudflare]``,
``[[destinations.bucket]]``, and ``[[destinations.site]]`` from
``workshop.toml`` into a [livery.extensions.cloudflare.CloudflareConfig][];
[livery.extensions.cloudflare.sync_r2_directory][],
[livery.extensions.cloudflare.deploy_workers_assets][], and
[livery.extensions.cloudflare.deploy_pages_directory][] perform pure-stdlib
incremental publishing over one scoped ``CLOUDFLARE_API_TOKEN``.
"""

from __future__ import annotations

from importlib.metadata import version as _distribution_version

TYPE_CHECKING = False
if TYPE_CHECKING:
    from livery.extensions.cloudflare._api import (
        CloudflareClient as CloudflareClient,
    )
    from livery.extensions.cloudflare._api import (
        CloudflareError as CloudflareError,
    )
    from livery.extensions.cloudflare._api import R2Object as R2Object
    from livery.extensions.cloudflare._api import (
        encode_multipart as encode_multipart,
    )
    from livery.extensions.cloudflare._contract import (
        ACCOUNT_ENV as ACCOUNT_ENV,
    )
    from livery.extensions.cloudflare._contract import API_BASE as API_BASE
    from livery.extensions.cloudflare._contract import (
        DEFAULT_CACHE_IMMUTABLE as DEFAULT_CACHE_IMMUTABLE,
    )
    from livery.extensions.cloudflare._contract import (
        DEFAULT_CACHE_MUTABLE as DEFAULT_CACHE_MUTABLE,
    )
    from livery.extensions.cloudflare._contract import (
        DEFAULT_COMPATIBILITY_DATE as DEFAULT_COMPATIBILITY_DATE,
    )
    from livery.extensions.cloudflare._contract import (
        DEFAULT_ENVIRONMENT as DEFAULT_ENVIRONMENT,
    )
    from livery.extensions.cloudflare._contract import (
        DEFAULT_NOT_FOUND_HANDLING as DEFAULT_NOT_FOUND_HANDLING,
    )
    from livery.extensions.cloudflare._contract import (
        DEFAULT_R2_WORKERS as DEFAULT_R2_WORKERS,
    )
    from livery.extensions.cloudflare._contract import (
        NOT_FOUND_MODES as NOT_FOUND_MODES,
    )
    from livery.extensions.cloudflare._contract import (
        PAGES_TOKEN_ENV as PAGES_TOKEN_ENV,
    )
    from livery.extensions.cloudflare._contract import (
        R2_TOKEN_ENV as R2_TOKEN_ENV,
    )
    from livery.extensions.cloudflare._contract import (
        SERVICE_TOKEN_ENVS as SERVICE_TOKEN_ENVS,
    )
    from livery.extensions.cloudflare._contract import TOKEN_ENV as TOKEN_ENV
    from livery.extensions.cloudflare._contract import (
        WORKERS_TOKEN_ENV as WORKERS_TOKEN_ENV,
    )
    from livery.extensions.cloudflare._contract import (
        CloudflareConfig as CloudflareConfig,
    )
    from livery.extensions.cloudflare._contract import (
        PagesTarget as PagesTarget,
    )
    from livery.extensions.cloudflare._contract import R2Target as R2Target
    from livery.extensions.cloudflare._contract import (
        WorkersTarget as WorkersTarget,
    )
    from livery.extensions.cloudflare._contract import (
        cloudflare_enabled as cloudflare_enabled,
    )
    from livery.extensions.cloudflare._contract import (
        parse_cloudflare_config as parse_cloudflare_config,
    )
    from livery.extensions.cloudflare._contract import (
        read_cloudflare_config as read_cloudflare_config,
    )
    from livery.extensions.cloudflare._contract import (
        resolve_token as resolve_token,
    )
    from livery.extensions.cloudflare._contract import (
        token_env_candidates as token_env_candidates,
    )
    from livery.extensions.cloudflare._pages import (
        PAGES_SPECIAL_FILES as PAGES_SPECIAL_FILES,
    )
    from livery.extensions.cloudflare._pages import (
        PagesDeployResult as PagesDeployResult,
    )
    from livery.extensions.cloudflare._pages import (
        deploy_pages_directory as deploy_pages_directory,
    )
    from livery.extensions.cloudflare._r2 import R2SyncPlan as R2SyncPlan
    from livery.extensions.cloudflare._r2 import R2SyncResult as R2SyncResult
    from livery.extensions.cloudflare._r2 import R2UploadItem as R2UploadItem
    from livery.extensions.cloudflare._r2 import (
        guess_content_type as guess_content_type,
    )
    from livery.extensions.cloudflare._r2 import plan_r2_sync as plan_r2_sync
    from livery.extensions.cloudflare._r2 import (
        sync_r2_directory as sync_r2_directory,
    )
    from livery.extensions.cloudflare._workers import (
        WorkersAssetEntry as WorkersAssetEntry,
    )
    from livery.extensions.cloudflare._workers import (
        WorkersDeployResult as WorkersDeployResult,
    )
    from livery.extensions.cloudflare._workers import (
        collect_static_assets as collect_static_assets,
    )
    from livery.extensions.cloudflare._workers import (
        deploy_workers_assets as deploy_workers_assets,
    )
    from livery.extensions.cloudflare._workers import hash_asset as hash_asset

__version__: str = _distribution_version("livery-extensions-cloudflare")

__all__ = [
    "ACCOUNT_ENV",
    "API_BASE",
    "DEFAULT_CACHE_IMMUTABLE",
    "DEFAULT_CACHE_MUTABLE",
    "DEFAULT_COMPATIBILITY_DATE",
    "DEFAULT_ENVIRONMENT",
    "DEFAULT_NOT_FOUND_HANDLING",
    "DEFAULT_R2_WORKERS",
    "NOT_FOUND_MODES",
    "PAGES_SPECIAL_FILES",
    "PAGES_TOKEN_ENV",
    "R2_TOKEN_ENV",
    "SERVICE_TOKEN_ENVS",
    "TOKEN_ENV",
    "WORKERS_TOKEN_ENV",
    "CloudflareClient",
    "CloudflareConfig",
    "CloudflareError",
    "PagesDeployResult",
    "PagesTarget",
    "R2Object",
    "R2SyncPlan",
    "R2SyncResult",
    "R2Target",
    "R2UploadItem",
    "WorkersAssetEntry",
    "WorkersDeployResult",
    "WorkersTarget",
    "__version__",
    "cloudflare_enabled",
    "collect_static_assets",
    "deploy_pages_directory",
    "deploy_workers_assets",
    "encode_multipart",
    "guess_content_type",
    "hash_asset",
    "parse_cloudflare_config",
    "plan_r2_sync",
    "read_cloudflare_config",
    "resolve_token",
    "sync_r2_directory",
    "token_env_candidates",
]

_EXPORTS: dict[str, str] = {
    "ACCOUNT_ENV": "livery.extensions.cloudflare._contract",
    "API_BASE": "livery.extensions.cloudflare._contract",
    "CloudflareClient": "livery.extensions.cloudflare._api",
    "CloudflareConfig": "livery.extensions.cloudflare._contract",
    "CloudflareError": "livery.extensions.cloudflare._api",
    "DEFAULT_CACHE_IMMUTABLE": "livery.extensions.cloudflare._contract",
    "DEFAULT_CACHE_MUTABLE": "livery.extensions.cloudflare._contract",
    "DEFAULT_COMPATIBILITY_DATE": "livery.extensions.cloudflare._contract",
    "DEFAULT_ENVIRONMENT": "livery.extensions.cloudflare._contract",
    "DEFAULT_NOT_FOUND_HANDLING": "livery.extensions.cloudflare._contract",
    "DEFAULT_R2_WORKERS": "livery.extensions.cloudflare._contract",
    "NOT_FOUND_MODES": "livery.extensions.cloudflare._contract",
    "PAGES_SPECIAL_FILES": "livery.extensions.cloudflare._pages",
    "PAGES_TOKEN_ENV": "livery.extensions.cloudflare._contract",
    "PagesDeployResult": "livery.extensions.cloudflare._pages",
    "PagesTarget": "livery.extensions.cloudflare._contract",
    "R2Object": "livery.extensions.cloudflare._api",
    "R2SyncPlan": "livery.extensions.cloudflare._r2",
    "R2SyncResult": "livery.extensions.cloudflare._r2",
    "R2Target": "livery.extensions.cloudflare._contract",
    "R2UploadItem": "livery.extensions.cloudflare._r2",
    "R2_TOKEN_ENV": "livery.extensions.cloudflare._contract",
    "SERVICE_TOKEN_ENVS": "livery.extensions.cloudflare._contract",
    "TOKEN_ENV": "livery.extensions.cloudflare._contract",
    "WORKERS_TOKEN_ENV": "livery.extensions.cloudflare._contract",
    "WorkersAssetEntry": "livery.extensions.cloudflare._workers",
    "WorkersDeployResult": "livery.extensions.cloudflare._workers",
    "WorkersTarget": "livery.extensions.cloudflare._contract",
    "cloudflare_enabled": "livery.extensions.cloudflare._contract",
    "collect_static_assets": "livery.extensions.cloudflare._workers",
    "deploy_pages_directory": "livery.extensions.cloudflare._pages",
    "deploy_workers_assets": "livery.extensions.cloudflare._workers",
    "encode_multipart": "livery.extensions.cloudflare._api",
    "guess_content_type": "livery.extensions.cloudflare._r2",
    "hash_asset": "livery.extensions.cloudflare._workers",
    "parse_cloudflare_config": "livery.extensions.cloudflare._contract",
    "plan_r2_sync": "livery.extensions.cloudflare._r2",
    "read_cloudflare_config": "livery.extensions.cloudflare._contract",
    "resolve_token": "livery.extensions.cloudflare._contract",
    "sync_r2_directory": "livery.extensions.cloudflare._r2",
    "token_env_candidates": "livery.extensions.cloudflare._contract",
}


def __getattr__(name: str) -> object:
    """Serve a public name from its module on each read."""
    import importlib

    module = _EXPORTS.get(name)
    if module is None:
        raise AttributeError(
            f"module 'livery.extensions.cloudflare' has no attribute {name!r}"
        )
    return getattr(importlib.import_module(module), name)
