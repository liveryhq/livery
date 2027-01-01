"""Contract reader and configuration types for ``livery-extensions-cloudflare``."""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from livery.footman import fail

#: Default Cloudflare REST API v4 base URL.
API_BASE = "https://api.cloudflare.com/client/v4"

#: Environment variable carrying the umbrella Cloudflare API bearer token.
TOKEN_ENV = "CLOUDFLARE_API_TOKEN"

#: Service-scoped token env var preferred for ``cloudflare-r2`` targets.
R2_TOKEN_ENV = "CLOUDFLARE_R2_TOKEN"

#: Service-scoped token env var preferred for ``cloudflare-workers`` targets.
WORKERS_TOKEN_ENV = "CLOUDFLARE_WORKERS_TOKEN"

#: Service-scoped token env var preferred for ``cloudflare-pages`` targets.
PAGES_TOKEN_ENV = "CLOUDFLARE_PAGES_TOKEN"

#: Mapping of Cloudflare destination service kind to its scoped token env var.
SERVICE_TOKEN_ENVS: dict[str, str] = {
    "r2": R2_TOKEN_ENV,
    "workers": WORKERS_TOKEN_ENV,
    "pages": PAGES_TOKEN_ENV,
}

#: Environment variable optionally supplying the Cloudflare account ID.
ACCOUNT_ENV = "CLOUDFLARE_ACCOUNT_ID"

#: Default protected CI deployment environment name for Cloudflare jobs.
DEFAULT_ENVIRONMENT = "cloudflare"

#: Default ``Cache-Control`` header for immutable content-addressed objects.
DEFAULT_CACHE_IMMUTABLE = "public, max-age=31536000, immutable"

#: Default ``Cache-Control`` header for mutable files and atomic pointer files.
DEFAULT_CACHE_MUTABLE = "public, max-age=60"

#: Default maximum concurrent worker threads for R2 object uploads and deletes.
DEFAULT_R2_WORKERS = 16

#: Default Workers compatibility date when omitted from options.
DEFAULT_COMPATIBILITY_DATE = "2025-01-01"

#: Default Workers Static Assets ``not_found_handling`` mode.
DEFAULT_NOT_FOUND_HANDLING = "404-page"

#: Supported Workers Static Assets ``not_found_handling`` modes.
NOT_FOUND_MODES = ("none", "404-page", "single-page-application")


@dataclass(frozen=True)
class R2Target:
    """One ``[[destinations.bucket]]`` target using ``provider = "cloudflare-r2"``.

    Attributes:
        name: Unique logical target name.
        bucket: Target Cloudflare R2 bucket name.
        path: Local directory path (relative to workspace root or absolute).
        prefix: Optional remote key prefix without leading or trailing slashes.
        immutable: Relative path globs or prefixes treated as immutable objects
            (skipped when already present in the bucket).
        last: Relative paths uploaded strictly last in declared order after all
            regular and immutable uploads succeed.
        cache_immutable: ``Cache-Control`` header applied to immutable objects.
        cache_mutable: ``Cache-Control`` header applied to regular and ``last`` files.
        delete_stale: Whether remote keys under *prefix* absent locally are
            deleted after new uploads succeed.
        allow_root_delete: Explicit opt-in permitting ``delete_stale`` when
            *prefix* is empty.
        exclude: Relative path globs or prefixes excluded from R2 uploads.
        workers: Maximum concurrent upload/delete worker threads (``>= 1``).
        token_env: Optional per-target environment variable override.
        environment: Optional deployment environment override.
    """

    name: str
    bucket: str
    path: str
    prefix: str = ""
    immutable: tuple[str, ...] = ()
    last: tuple[str, ...] = ()
    cache_immutable: str = DEFAULT_CACHE_IMMUTABLE
    cache_mutable: str = DEFAULT_CACHE_MUTABLE
    delete_stale: bool = False
    allow_root_delete: bool = False
    exclude: tuple[str, ...] = ()
    workers: int = DEFAULT_R2_WORKERS
    token_env: str = ""
    environment: str = DEFAULT_ENVIRONMENT


@dataclass(frozen=True)
class WorkersTarget:
    """One ``[[destinations.site]]`` target using ``provider = "cloudflare-workers"``.

    Attributes:
        name: Unique logical target name.
        script: Target Cloudflare Worker script name.
        path: Local static assets directory path.
        compatibility_date: Workers compatibility date (``YYYY-MM-DD``).
        assets_only: Whether to deploy as an assets-only Worker.
        not_found_handling: Static assets not-found routing mode.
        token_env: Optional per-target environment variable override.
        environment: Optional deployment environment override.
    """

    name: str
    script: str
    path: str
    compatibility_date: str = DEFAULT_COMPATIBILITY_DATE
    assets_only: bool = True
    not_found_handling: str = DEFAULT_NOT_FOUND_HANDLING
    token_env: str = ""
    environment: str = DEFAULT_ENVIRONMENT


@dataclass(frozen=True)
class PagesTarget:
    """One ``[[destinations.site]]`` target using ``provider = "cloudflare-pages"``.

    Attributes:
        name: Unique logical target name.
        project: Target Cloudflare Pages project name.
        path: Local built static site directory path.
        branch: Optional branch name (empty string for default production branch).
        token_env: Optional per-target environment variable override.
        environment: Optional deployment environment override.
    """

    name: str
    project: str
    path: str
    branch: str = ""
    token_env: str = ""
    environment: str = DEFAULT_ENVIRONMENT


@dataclass(frozen=True)
class CloudflareConfig:
    """Resolved Cloudflare configuration from ``[cloudflare]`` and destinations.

    Attributes:
        enabled: Whether Cloudflare deployment is active for this workspace.
        account_id: Cloudflare account ID (from ``[cloudflare] account-id`` or
            ``CLOUDFLARE_ACCOUNT_ID``; empty string when unset).
        environment: Default deployment environment name.
        r2: Configured ``cloudflare-r2`` targets in declaration order.
        workers: Configured ``cloudflare-workers`` targets in declaration order.
        pages: Configured ``cloudflare-pages`` targets in declaration order.
    """

    enabled: bool
    account_id: str = ""
    environment: str = DEFAULT_ENVIRONMENT
    r2: tuple[R2Target, ...] = ()
    workers: tuple[WorkersTarget, ...] = ()
    pages: tuple[PagesTarget, ...] = ()


def _clean_rel_path(raw: str, *, where: str) -> str:
    cleaned = raw.strip().replace("\\", "/").strip("/")
    if not cleaned:
        fail(f"{where}: path entry cannot be empty")
    parts = cleaned.split("/")
    if ".." in parts or "." in parts:
        fail(f"{where}: relative path {raw!r} must not contain '.' or '..'")
    return cleaned


def _string_list(value: object, *, where: str) -> tuple[str, ...]:
    if value is None:
        return ()
    if not isinstance(value, list):
        fail(f"{where}: expected a list of strings")
    items: list[str] = []
    for entry in value:
        if not isinstance(entry, str) or not entry.strip():
            fail(f"{where}: every entry must be a non-empty string")
        items.append(entry.strip())
    return tuple(items)


def _options_of(entry: Mapping[str, object], *, where: str) -> Mapping[str, object]:
    raw = entry.get("options")
    if raw is None:
        return {}
    if not isinstance(raw, Mapping):
        fail(f"{where}.options: expected a table")
    return raw


def _parse_r2_destinations(raw: object, *, default_env: str) -> tuple[R2Target, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list):
        fail(
            "[destinations] bucket: expected an array of tables"
            " ([[destinations.bucket]])"
        )
    targets: list[R2Target] = []
    seen_names: set[str] = set()
    for index, entry in enumerate(raw):
        where = f"[[destinations.bucket]][{index}]"
        if not isinstance(entry, Mapping):
            fail(f"{where}: expected a table")
        if entry.get("enabled") is False:
            continue
        provider = str(entry.get("provider") or "").strip()
        if provider and provider != "cloudflare-r2":
            continue
        opts = _options_of(entry, where=where)
        bucket = str(opts.get("bucket") or "").strip()
        if not bucket:
            fail(f"{where}.options: missing required 'bucket'")
        path = str(entry.get("path") or "").strip()
        if not path:
            fail(f"{where}: missing required 'path'")
        name = str(entry.get("name") or "").strip() or bucket
        if name in seen_names:
            fail(f"{where}: duplicate Cloudflare R2 target name {name!r}")
        seen_names.add(name)

        raw_prefix = str(entry.get("prefix") or "").strip()
        prefix = ""
        if raw_prefix:
            if raw_prefix.startswith("/"):
                fail(f"{where}.prefix: must not start with '/'")
            prefix = _clean_rel_path(raw_prefix, where=f"{where}.prefix")

        immutable = _string_list(entry.get("immutable"), where=f"{where}.immutable")
        exclude = _string_list(entry.get("exclude"), where=f"{where}.exclude")
        last_raw = _string_list(entry.get("last"), where=f"{where}.last")
        last = tuple(_clean_rel_path(item, where=f"{where}.last") for item in last_raw)

        cache_immutable = (
            str(entry.get("cache-immutable") or "").strip() or DEFAULT_CACHE_IMMUTABLE
        )
        cache_mutable = (
            str(entry.get("cache-mutable") or "").strip() or DEFAULT_CACHE_MUTABLE
        )
        delete_stale_raw = entry.get("delete-stale", False)
        if not isinstance(delete_stale_raw, bool):
            fail(f"{where}.delete-stale: expected a boolean")
        allow_root_delete_raw = entry.get("allow-root-delete", False)
        if not isinstance(allow_root_delete_raw, bool):
            fail(f"{where}.allow-root-delete: expected a boolean")
        if delete_stale_raw and not prefix and not allow_root_delete_raw:
            fail(
                f"{where}: refusing delete-stale = true with empty prefix"
                " without allow-root-delete = true"
            )
        workers_raw = opts.get("workers", DEFAULT_R2_WORKERS)
        if (
            isinstance(workers_raw, bool)
            or not isinstance(workers_raw, int)
            or workers_raw < 1
        ):
            fail(f"{where}.options.workers: expected a positive integer")
        token_env = str(opts.get("token-env") or "").strip()
        environment = str(entry.get("environment") or "").strip() or default_env
        targets.append(
            R2Target(
                name=name,
                bucket=bucket,
                path=path,
                prefix=prefix,
                immutable=immutable,
                last=last,
                cache_immutable=cache_immutable,
                cache_mutable=cache_mutable,
                delete_stale=delete_stale_raw,
                allow_root_delete=allow_root_delete_raw,
                exclude=exclude,
                workers=workers_raw,
                token_env=token_env,
                environment=environment,
            )
        )
    return tuple(targets)


def _parse_site_destinations(
    raw: object, *, default_env: str
) -> tuple[tuple[WorkersTarget, ...], tuple[PagesTarget, ...]]:
    if raw is None:
        return (), ()
    if not isinstance(raw, list):
        fail("[destinations] site: expected an array of tables ([[destinations.site]])")
    workers: list[WorkersTarget] = []
    pages: list[PagesTarget] = []
    seen_workers: set[str] = set()
    seen_pages: set[str] = set()
    for index, entry in enumerate(raw):
        where = f"[[destinations.site]][{index}]"
        if not isinstance(entry, Mapping):
            fail(f"{where}: expected a table")
        if entry.get("enabled") is False:
            continue
        provider = str(entry.get("provider") or "").strip()
        if provider == "cloudflare-workers":
            opts = _options_of(entry, where=where)
            script = str(opts.get("script") or "").strip()
            if not script:
                fail(f"{where}.options: missing required 'script'")
            path = str(entry.get("path") or "").strip()
            if not path:
                fail(f"{where}: missing required 'path'")
            name = str(entry.get("name") or "").strip() or script
            if name in seen_workers:
                fail(f"{where}: duplicate Cloudflare Workers target name {name!r}")
            seen_workers.add(name)
            compat = (
                str(opts.get("compatibility-date") or "").strip()
                or DEFAULT_COMPATIBILITY_DATE
            )
            assets_only_raw = opts.get("assets-only", True)
            if not isinstance(assets_only_raw, bool):
                fail(f"{where}.options.assets-only: expected a boolean")
            not_found = (
                str(opts.get("not-found-handling") or "").strip()
                or DEFAULT_NOT_FOUND_HANDLING
            )
            if not_found not in NOT_FOUND_MODES:
                fail(
                    f"{where}.options.not-found-handling: {not_found!r} must be one of"
                    f" {', '.join(NOT_FOUND_MODES)}"
                )
            token_env = str(opts.get("token-env") or "").strip()
            environment = str(entry.get("environment") or "").strip() or default_env
            workers.append(
                WorkersTarget(
                    name=name,
                    script=script,
                    path=path,
                    compatibility_date=compat,
                    assets_only=assets_only_raw,
                    not_found_handling=not_found,
                    token_env=token_env,
                    environment=environment,
                )
            )
        elif provider == "cloudflare-pages":
            opts = _options_of(entry, where=where)
            project = str(opts.get("project") or "").strip()
            if not project:
                fail(f"{where}.options: missing required 'project'")
            path = str(entry.get("path") or "").strip()
            if not path:
                fail(f"{where}: missing required 'path'")
            name = str(entry.get("name") or "").strip() or project
            if name in seen_pages:
                fail(f"{where}: duplicate Cloudflare Pages target name {name!r}")
            seen_pages.add(name)
            branch = str(opts.get("branch") or "").strip()
            token_env = str(opts.get("token-env") or "").strip()
            environment = str(entry.get("environment") or "").strip() or default_env
            pages.append(
                PagesTarget(
                    name=name,
                    project=project,
                    path=path,
                    branch=branch,
                    token_env=token_env,
                    environment=environment,
                )
            )
    return tuple(workers), tuple(pages)


def parse_cloudflare_config(
    contract: Mapping[str, object],
    *,
    environ: Mapping[str, str] | None = None,
) -> CloudflareConfig:
    """Parse ``[cloudflare]`` and ``[[destinations.*]]`` from a contract mapping.

    Safe to call in Tier-1 isolated entry points without importing
    ``livery.workshop``.
    """
    env = os.environ if environ is None else environ
    table = contract.get("cloudflare")
    if table is not None and not isinstance(table, Mapping):
        fail("[cloudflare]: expected a table")
    cf_map: Mapping[str, object] = table if isinstance(table, Mapping) else {}
    for key in cf_map:
        if key not in ("enabled", "account-id", "environment"):
            fail(f"[cloudflare] has no key {key!r}")

    environment = str(cf_map.get("environment") or "").strip() or DEFAULT_ENVIRONMENT
    account_id = (
        str(cf_map.get("account-id") or "").strip()
        or (env.get(ACCOUNT_ENV) or "").strip()
    )

    dest_table = contract.get("destinations")
    dest_map: Mapping[str, object] = (
        dest_table if isinstance(dest_table, Mapping) else {}
    )
    r2 = _parse_r2_destinations(dest_map.get("bucket"), default_env=environment)
    workers, pages = _parse_site_destinations(
        dest_map.get("site"), default_env=environment
    )

    explicit_enabled = cf_map.get("enabled")
    if explicit_enabled is False:
        enabled = False
    elif explicit_enabled is True:
        enabled = True
    else:
        enabled = bool(r2 or workers or pages)

    return CloudflareConfig(
        enabled=enabled,
        account_id=account_id,
        environment=environment,
        r2=r2,
        workers=workers,
        pages=pages,
    )


def read_cloudflare_config(
    root: Path,
    *,
    environ: Mapping[str, str] | None = None,
) -> CloudflareConfig:
    """Read and validate Cloudflare configuration from *root*'s contract."""
    from livery.workshop_sdk import SdkError, load_standalone_contract

    try:
        loaded = load_standalone_contract(str(root), environ=environ)
    except SdkError as err:
        fail(str(err))
    return parse_cloudflare_config(loaded, environ=environ)


def token_env_candidates(service: str, *, token_env: str = "") -> tuple[str, ...]:
    """Ordered Cloudflare API token env var names checked for *service*.

    Order: explicit *token_env* (when set) -> service-scoped env var
    (``CLOUDFLARE_R2_TOKEN`` / ``CLOUDFLARE_WORKERS_TOKEN`` /
    ``CLOUDFLARE_PAGES_TOKEN``) -> umbrella ``CLOUDFLARE_API_TOKEN``.
    """
    ordered: list[str] = []
    for candidate in (
        token_env.strip(),
        SERVICE_TOKEN_ENVS.get(service, ""),
        TOKEN_ENV,
    ):
        if candidate and candidate not in ordered:
            ordered.append(candidate)
    return tuple(ordered)


def resolve_token(
    service: str,
    *,
    environ: Mapping[str, str] | None = None,
    token_env: str = "",
) -> tuple[str, str]:
    """Resolve ``(token, env_var_name)`` for *service* using the fallback ladder.

    Returns ``("", "")`` when none of the candidate environment variables are set.
    """
    env = os.environ if environ is None else environ
    for var in token_env_candidates(service, token_env=token_env):
        value = (env.get(var) or "").strip()
        if value:
            return value, var
    return "", ""


def cloudflare_enabled(root: Path) -> bool:
    """Whether Cloudflare targets are configured and enabled for *root*."""
    cfg = read_cloudflare_config(root)
    return cfg.enabled and bool(cfg.r2 or cfg.workers or cfg.pages)
