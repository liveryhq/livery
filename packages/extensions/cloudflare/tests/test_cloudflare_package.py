"""The package skeleton holds together."""

from __future__ import annotations

import livery.extensions.cloudflare as package


def test_imports_and_carries_a_version() -> None:
    from importlib.metadata import version

    assert package.__version__ == version("livery-extensions-cloudflare")


def test_the_public_surface_is_pinned() -> None:
    assert set(package.__all__) == {
        "ACCOUNT_ENV",
        "API_BASE",
        "CloudflareClient",
        "CloudflareConfig",
        "CloudflareError",
        "DEFAULT_CACHE_IMMUTABLE",
        "DEFAULT_CACHE_MUTABLE",
        "DEFAULT_ENVIRONMENT",
        "R2Object",
        "R2SyncPlan",
        "R2SyncResult",
        "R2Target",
        "R2UploadItem",
        "TOKEN_ENV",
        "__version__",
        "cloudflare_enabled",
        "guess_content_type",
        "parse_cloudflare_config",
        "plan_r2_sync",
        "read_cloudflare_config",
        "sync_r2_directory",
    }
