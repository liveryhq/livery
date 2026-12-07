"""Cloudflare publishing destination extension for the livery workshop.

[livery.extensions.cloudflare.read_cloudflare_config][] reads ``[cloudflare]``
and ``[[cloudflare.r2]]`` from ``workshop.toml`` into a
[livery.extensions.cloudflare.CloudflareConfig][];
[livery.extensions.cloudflare.sync_r2_directory][] performs pure-stdlib
incremental R2 bucket publishing with immutable object skipping and atomic
pointer-last ordering over one scoped ``CLOUDFLARE_API_TOKEN``.
"""

from __future__ import annotations

TYPE_CHECKING = False
if TYPE_CHECKING:
    from livery.extensions.cloudflare._api import (
        CloudflareClient as CloudflareClient,
    )
    from livery.extensions.cloudflare._api import (
        CloudflareError as CloudflareError,
    )
    from livery.extensions.cloudflare._api import R2Object as R2Object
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
        DEFAULT_ENVIRONMENT as DEFAULT_ENVIRONMENT,
    )
    from livery.extensions.cloudflare._contract import TOKEN_ENV as TOKEN_ENV
    from livery.extensions.cloudflare._contract import (
        CloudflareConfig as CloudflareConfig,
    )
    from livery.extensions.cloudflare._contract import R2Target as R2Target
    from livery.extensions.cloudflare._contract import (
        cloudflare_enabled as cloudflare_enabled,
    )
    from livery.extensions.cloudflare._contract import (
        parse_cloudflare_config as parse_cloudflare_config,
    )
    from livery.extensions.cloudflare._contract import (
        read_cloudflare_config as read_cloudflare_config,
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

__version__ = "0.0.1"

__all__ = [
    "ACCOUNT_ENV",
    "API_BASE",
    "DEFAULT_CACHE_IMMUTABLE",
    "DEFAULT_CACHE_MUTABLE",
    "DEFAULT_ENVIRONMENT",
    "TOKEN_ENV",
    "CloudflareClient",
    "CloudflareConfig",
    "CloudflareError",
    "R2Object",
    "R2SyncPlan",
    "R2SyncResult",
    "R2Target",
    "R2UploadItem",
    "__version__",
    "cloudflare_enabled",
    "guess_content_type",
    "parse_cloudflare_config",
    "plan_r2_sync",
    "read_cloudflare_config",
    "sync_r2_directory",
]

_EXPORTS: dict[str, str] = {
    "ACCOUNT_ENV": "livery.extensions.cloudflare._contract",
    "API_BASE": "livery.extensions.cloudflare._contract",
    "CloudflareClient": "livery.extensions.cloudflare._api",
    "CloudflareConfig": "livery.extensions.cloudflare._contract",
    "CloudflareError": "livery.extensions.cloudflare._api",
    "DEFAULT_CACHE_IMMUTABLE": "livery.extensions.cloudflare._contract",
    "DEFAULT_CACHE_MUTABLE": "livery.extensions.cloudflare._contract",
    "DEFAULT_ENVIRONMENT": "livery.extensions.cloudflare._contract",
    "R2Object": "livery.extensions.cloudflare._api",
    "R2SyncPlan": "livery.extensions.cloudflare._r2",
    "R2SyncResult": "livery.extensions.cloudflare._r2",
    "R2Target": "livery.extensions.cloudflare._contract",
    "R2UploadItem": "livery.extensions.cloudflare._r2",
    "TOKEN_ENV": "livery.extensions.cloudflare._contract",
    "cloudflare_enabled": "livery.extensions.cloudflare._contract",
    "guess_content_type": "livery.extensions.cloudflare._r2",
    "parse_cloudflare_config": "livery.extensions.cloudflare._contract",
    "plan_r2_sync": "livery.extensions.cloudflare._r2",
    "read_cloudflare_config": "livery.extensions.cloudflare._contract",
    "sync_r2_directory": "livery.extensions.cloudflare._r2",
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
