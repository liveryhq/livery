"""Incremental Cloudflare R2 directory sync with atomic pointer-last ordering."""

from __future__ import annotations

import fnmatch
import mimetypes
from collections.abc import Callable, Iterable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import TypeVar

from livery.extensions.cloudflare._api import CloudflareClient, CloudflareError
from livery.extensions.cloudflare._contract import R2Target

_ItemT = TypeVar("_ItemT")

#: Explicit MIME types for common strongroom and static-site artifacts.
_CONTENT_TYPES: dict[str, str] = {
    ".cbor": "application/cbor",
    ".css": "text/css; charset=utf-8",
    ".gif": "image/gif",
    ".html": "text/html; charset=utf-8",
    ".ico": "image/x-icon",
    ".jpeg": "image/jpeg",
    ".jpg": "image/jpeg",
    ".js": "text/javascript; charset=utf-8",
    ".json": "application/json",
    ".map": "application/json",
    ".md": "text/markdown; charset=utf-8",
    ".mjs": "text/javascript; charset=utf-8",
    ".png": "image/png",
    ".svg": "image/svg+xml",
    ".toml": "application/toml",
    ".txt": "text/plain; charset=utf-8",
    ".wasm": "application/wasm",
    ".webp": "image/webp",
    ".woff": "font/woff",
    ".woff2": "font/woff2",
    ".xml": "application/xml",
}

#: Well-known extensionless text filenames.
_TEXT_NAMES = frozenset({"LICENSE", "README", "THIRD-PARTY-LICENSES"})

#: Local-only Strongroom control and build-fingerprint files never uploaded to R2.
_STRONGROOM_CONTROL_EXACT: frozenset[str] = frozenset(
    {
        ".strongroom-view",
        "build.json",
        "index/midx",
        "index/seal.lock",
        "index/verified.log",
    }
)
_STRONGROOM_CONTROL_PREFIXES: tuple[str, ...] = (
    "index/pruned/",
    "index/views/",
    "index/writers/",
    "refs/",
)


@dataclass(frozen=True)
class R2UploadItem:
    """One planned R2 object upload.

    Attributes:
        key: Remote key inside the bucket (including any configured prefix).
        path: Local source file path.
        content_type: ``Content-Type`` header value.
        cache_control: ``Cache-Control`` header value.
    """

    key: str
    path: Path
    content_type: str
    cache_control: str


@dataclass(frozen=True)
class R2SyncPlan:
    """Deterministic upload, skip, and stale-delete plan for one R2 target.

    Attributes:
        bucket: Target R2 bucket name.
        prefix: Target remote key prefix (empty string for bucket root).
        skipped_immutable: Remote keys already present that match ``immutable``.
        upload_regular: Regular and new immutable uploads executed first.
        upload_last: Pointer/manifest uploads executed strictly last in declared order.
        delete_stale: Remote keys under *prefix* absent locally (when ``delete_stale``).
    """

    bucket: str
    prefix: str
    skipped_immutable: tuple[str, ...]
    upload_regular: tuple[R2UploadItem, ...]
    upload_last: tuple[R2UploadItem, ...]
    delete_stale: tuple[str, ...]


@dataclass(frozen=True)
class R2SyncResult:
    """Outcome of syncing a local directory to a Cloudflare R2 bucket.

    Attributes:
        bucket: Target R2 bucket name.
        prefix: Target remote key prefix.
        uploaded: Remote keys uploaded in exact execution order (empty on dry run).
        skipped: Immutable remote keys skipped because they already existed.
        deleted: Stale remote keys deleted (empty on dry run).
        dry_run: Whether no write calls were performed.
        planned_uploads: Total number of files planned for upload.
        planned_deletes: Total number of stale keys planned for deletion.
    """

    bucket: str
    prefix: str
    uploaded: tuple[str, ...]
    skipped: tuple[str, ...]
    deleted: tuple[str, ...]
    dry_run: bool = False
    planned_uploads: int = 0
    planned_deletes: int = 0


def guess_content_type(path: Path) -> str:
    """Determine a deterministic ``Content-Type`` header for *path*."""
    suffix = path.suffix.lower()
    if suffix in _CONTENT_TYPES:
        return _CONTENT_TYPES[suffix]
    if path.name in _TEXT_NAMES:
        return "text/plain; charset=utf-8"
    guessed, _encoding = mimetypes.guess_type(path.name)
    return guessed or "application/octet-stream"


def _remote_key(prefix: str, rel_posix: str) -> str:
    return f"{prefix}/{rel_posix}" if prefix else rel_posix


def _matches_patterns(rel_posix: str, patterns: tuple[str, ...]) -> bool:
    for pattern in patterns:
        cleaned = pattern.replace("\\", "/")
        if cleaned.endswith("/") and rel_posix.startswith(cleaned):
            return True
        if fnmatch.fnmatch(rel_posix, cleaned):
            return True
    return False


def _is_excluded(rel_posix: str, patterns: tuple[str, ...]) -> bool:
    if rel_posix in _STRONGROOM_CONTROL_EXACT:
        return True
    if rel_posix.startswith(_STRONGROOM_CONTROL_PREFIXES):
        return True
    return _matches_patterns(rel_posix, patterns)


def _collect_uploadable_files(
    directory: Path,
    target: R2Target,
    *,
    allow_root_delete: bool,
) -> dict[str, Path]:
    if not directory.is_dir():
        raise CloudflareError(
            f"R2 target {target.name!r}: source directory does not exist: {directory}"
        )
    if (
        target.delete_stale
        and not target.prefix
        and not (target.allow_root_delete or allow_root_delete)
    ):
        raise CloudflareError(
            f"R2 target {target.name!r}: refusing delete_stale with empty prefix"
            " without allow_root_delete"
        )
    local_files: dict[str, Path] = {}
    for entry in sorted(
        directory.rglob("*"),
        key=lambda p: p.relative_to(directory).as_posix(),
    ):
        if entry.is_file():
            rel = entry.relative_to(directory).as_posix()
            if _is_excluded(rel, target.exclude):
                continue
            local_files[rel] = entry
    if target.delete_stale and not local_files:
        raise CloudflareError(
            f"R2 target {target.name!r}: refusing delete_stale with empty source"
            f" directory: {directory}"
        )
    if (
        target.delete_stale
        and target.last
        and not any(rel in local_files for rel in target.last)
    ):
        raise CloudflareError(
            f"R2 target {target.name!r}: refusing delete_stale when all declared"
            f" last entry artifacts are missing: {directory}"
        )
    return local_files


def plan_r2_sync(
    directory: Path,
    target: R2Target,
    *,
    remote_keys: Iterable[str],
    allow_root_delete: bool = False,
) -> R2SyncPlan:
    """Compute a deterministic `R2SyncPlan` for *directory* against *remote_keys*.

    Local-only Strongroom control files (`index/midx`, `index/verified.log`,
    `index/seal.lock`, `index/writers/*`, `refs/*`, `build.json`) and any paths
    matching ``target.exclude`` are omitted from uploads. Immutable objects
    already present in *remote_keys* are skipped. Files named in ``target.last``
    are scheduled strictly last in their declared order so pointer updates only
    happen after every content object is in place.
    """
    local_files = _collect_uploadable_files(
        directory, target, allow_root_delete=allow_root_delete
    )
    existing = set(remote_keys)

    last_set = set(target.last)
    skipped: list[str] = []
    regular: list[R2UploadItem] = []
    local_remote_keys: set[str] = set()

    for rel, path in local_files.items():
        key = _remote_key(target.prefix, rel)
        local_remote_keys.add(key)
        if rel in last_set:
            continue
        if _matches_patterns(rel, target.immutable):
            if key in existing:
                skipped.append(key)
                continue
            regular.append(
                R2UploadItem(
                    key=key,
                    path=path,
                    content_type=guess_content_type(path),
                    cache_control=target.cache_immutable,
                )
            )
        else:
            regular.append(
                R2UploadItem(
                    key=key,
                    path=path,
                    content_type=guess_content_type(path),
                    cache_control=target.cache_mutable,
                )
            )

    last_items: list[R2UploadItem] = []
    for rel in target.last:
        local_path = local_files.get(rel)
        if local_path is None:
            continue
        key = _remote_key(target.prefix, rel)
        last_items.append(
            R2UploadItem(
                key=key,
                path=local_path,
                content_type=guess_content_type(local_path),
                cache_control=target.cache_mutable,
            )
        )

    stale: list[str] = []
    if target.delete_stale:
        prefix_filter = f"{target.prefix}/" if target.prefix else ""
        for key in sorted(existing):
            if prefix_filter and not key.startswith(prefix_filter):
                continue
            if key not in local_remote_keys:
                stale.append(key)

    return R2SyncPlan(
        bucket=target.bucket,
        prefix=target.prefix,
        skipped_immutable=tuple(skipped),
        upload_regular=tuple(regular),
        upload_last=tuple(last_items),
        delete_stale=tuple(stale),
    )


def _run_batch(
    items: Sequence[_ItemT],
    action: Callable[[_ItemT], str],
    *,
    workers: int,
) -> list[str]:
    """Run *action* over *items* concurrently when *workers* > 1, preserving order."""
    if workers <= 1 or len(items) <= 1:
        return [action(item) for item in items]
    pool_size = min(workers, len(items))
    with ThreadPoolExecutor(max_workers=pool_size) as executor:
        futures = [executor.submit(action, item) for item in items]
        try:
            return [future.result() for future in futures]
        except Exception:
            for future in futures:
                future.cancel()
            raise


def _put_item(client: CloudflareClient, bucket: str, item: R2UploadItem) -> str:
    client.put_r2_object(
        bucket,
        item.key,
        item.path.read_bytes(),
        content_type=item.content_type,
        cache_control=item.cache_control,
    )
    return item.key


def sync_r2_directory(
    client: CloudflareClient,
    directory: Path,
    target: R2Target,
    *,
    dry_run: bool = False,
    max_workers: int | None = None,
    allow_root_delete: bool = False,
) -> R2SyncResult:
    """Sync *directory* to Cloudflare R2 according to *target*.

    Validates directory and ``delete_stale`` safety guards up front, lists
    remote keys under ``target.prefix``, skips already-present immutable
    objects, uploads all regular and new immutable files concurrently (bounded
    by *max_workers* or ``target.workers``), and only uploads ``target.last``
    files sequentially in declared order after every prior upload succeeds. Any
    upload error aborts immediately without touching ``target.last`` or
    deleting stale keys.
    """
    workers = target.workers if max_workers is None else max_workers
    if workers < 1:
        raise CloudflareError("R2 sync max_workers must be >= 1")
    _collect_uploadable_files(directory, target, allow_root_delete=allow_root_delete)
    list_prefix = f"{target.prefix}/" if target.prefix else ""
    remote = client.list_r2_objects(target.bucket, prefix=list_prefix)
    plan = plan_r2_sync(
        directory,
        target,
        remote_keys=(obj.key for obj in remote),
        allow_root_delete=allow_root_delete,
    )
    planned_uploads = len(plan.upload_regular) + len(plan.upload_last)
    planned_deletes = len(plan.delete_stale)
    if dry_run:
        return R2SyncResult(
            bucket=target.bucket,
            prefix=target.prefix,
            uploaded=(),
            skipped=plan.skipped_immutable,
            deleted=(),
            dry_run=True,
            planned_uploads=planned_uploads,
            planned_deletes=planned_deletes,
        )

    uploaded = _run_batch(
        plan.upload_regular,
        lambda item: _put_item(client, target.bucket, item),
        workers=workers,
    )

    for item in plan.upload_last:
        uploaded.append(_put_item(client, target.bucket, item))

    def _delete_key(key: str) -> str:
        client.delete_r2_object(target.bucket, key)
        return key

    deleted = _run_batch(plan.delete_stale, _delete_key, workers=workers)

    return R2SyncResult(
        bucket=target.bucket,
        prefix=target.prefix,
        uploaded=tuple(uploaded),
        skipped=plan.skipped_immutable,
        deleted=tuple(deleted),
        dry_run=False,
        planned_uploads=planned_uploads,
        planned_deletes=planned_deletes,
    )
