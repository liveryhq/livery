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
        "DEFAULT_COMPATIBILITY_DATE",
        "DEFAULT_ENVIRONMENT",
        "DEFAULT_NOT_FOUND_HANDLING",
        "NOT_FOUND_MODES",
        "PAGES_SPECIAL_FILES",
        "PagesDeployResult",
        "PagesTarget",
        "R2Object",
        "R2SyncPlan",
        "R2SyncResult",
        "R2Target",
        "R2UploadItem",
        "TOKEN_ENV",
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
        "sync_r2_directory",
    }
