"""Pure-stdlib Cloudflare Workers Static Assets deployment engine."""

from __future__ import annotations

import base64
import hashlib
from dataclasses import dataclass
from pathlib import Path

from livery.extensions.cloudflare._api import CloudflareClient, CloudflareError
from livery.extensions.cloudflare._contract import WorkersTarget
from livery.extensions.cloudflare._r2 import guess_content_type

#: Root-level Worker script module excluded from public static asset manifests.
WORKERS_SPECIAL_FILES = frozenset({"_worker.js"})


@dataclass(frozen=True)
class WorkersAssetEntry:
    """One static file prepared for a Workers Static Assets or Pages manifest.

    Attributes:
        web_path: Leading-slash POSIX route path (e.g. ``/index.html``).
        local_path: Source file path on disk.
        file_hash: Deterministic 32-character lowercase hex content+extension hash.
        size: Raw file size in bytes.
        content_type: ``Content-Type`` header value.
    """

    web_path: str
    local_path: Path
    file_hash: str
    size: int
    content_type: str


@dataclass(frozen=True)
class WorkersDeployResult:
    """Outcome of deploying static assets to a Cloudflare Worker script.

    Attributes:
        script: Target Worker script name.
        total_files: Total static files in the manifest.
        uploaded_files: Number of missing files uploaded (0 on dry run).
        skipped_files: Number of files already cached on Cloudflare.
        batches: Number of upload batches requested by Cloudflare.
        dry_run: Whether uploads and script activation were skipped.
        planned_uploads: Number of missing files Cloudflare asked to upload.
    """

    script: str
    total_files: int
    uploaded_files: int
    skipped_files: int
    batches: int
    dry_run: bool = False
    planned_uploads: int = 0


def hash_asset(data: bytes, extension: str) -> str:
    """Compute a 32-char lowercase hex hash over *data* and *extension*."""
    b64 = base64.b64encode(data)
    ext = extension.lstrip(".").lower().encode("utf-8")
    return hashlib.sha256(b64 + ext).hexdigest()[:32]


def collect_static_assets(
    directory: Path,
    *,
    target_label: str,
    exclude_names: frozenset[str] = frozenset(),
) -> tuple[WorkersAssetEntry, ...]:
    """Walk *directory* deterministically and hash every static file."""
    if not directory.is_dir():
        raise CloudflareError(
            f"{target_label}: source directory does not exist: {directory}"
        )
    entries: list[WorkersAssetEntry] = []
    for path in sorted(
        directory.rglob("*"),
        key=lambda p: p.relative_to(directory).as_posix(),
    ):
        if not path.is_file():
            continue
        rel = path.relative_to(directory).as_posix()
        if rel in exclude_names:
            continue
        raw = path.read_bytes()
        entries.append(
            WorkersAssetEntry(
                web_path=f"/{rel}",
                local_path=path,
                file_hash=hash_asset(raw, path.suffix),
                size=len(raw),
                content_type=guess_content_type(path),
            )
        )
    if not entries:
        raise CloudflareError(
            f"{target_label}: source directory contains no static files: {directory}"
        )
    return tuple(entries)


def deploy_workers_assets(
    client: CloudflareClient,
    directory: Path,
    target: WorkersTarget,
    *,
    dry_run: bool = False,
) -> WorkersDeployResult:
    """Deploy *directory* to *target* via Cloudflare's Assets Upload Session API.

    Hashes all files locally, opens an upload session so Cloudflare identifies
    which content hashes are missing, skips already-uploaded hashes, uploads
    only missing batches, and activates the Worker script with the completion JWT.
    """
    worker_js: bytes | None = None
    if not target.assets_only:
        worker_path = directory / "_worker.js"
        if not worker_path.is_file():
            raise CloudflareError(
                f"Workers target {target.name!r}: assets-only = false requires"
                f" an ES module '_worker.js' in {directory}"
            )
        worker_js = worker_path.read_bytes()
    entries = collect_static_assets(
        directory,
        target_label=f"Workers target {target.name!r}",
        exclude_names=WORKERS_SPECIAL_FILES,
    )
    by_hash: dict[str, WorkersAssetEntry] = {
        entry.file_hash: entry for entry in entries
    }
    manifest = {
        entry.web_path: {"hash": entry.file_hash, "size": entry.size}
        for entry in entries
    }

    upload_jwt, buckets = client.create_workers_assets_session(target.script, manifest)
    needed_hashes = [h for bucket in buckets for h in bucket]
    planned_uploads = len(needed_hashes)
    skipped = max(0, len(by_hash) - len(set(needed_hashes)))

    if dry_run:
        return WorkersDeployResult(
            script=target.script,
            total_files=len(entries),
            uploaded_files=0,
            skipped_files=skipped,
            batches=len(buckets),
            dry_run=True,
            planned_uploads=planned_uploads,
        )

    completion_jwt = upload_jwt
    uploaded = 0
    for bucket in buckets:
        batch_payload: dict[str, tuple[bytes, str]] = {}
        for file_hash in bucket:
            entry = by_hash.get(file_hash)
            if entry is None:
                raise CloudflareError(
                    f"Workers target {target.name!r}: server requested unknown"
                    f" asset hash {file_hash!r}"
                )
            batch_payload[file_hash] = (
                entry.local_path.read_bytes(),
                entry.content_type,
            )
        next_jwt = client.upload_workers_assets_batch(upload_jwt, batch_payload)
        if next_jwt:
            completion_jwt = next_jwt
        uploaded += len(batch_payload)

    client.deploy_workers_script_assets(
        target.script,
        completion_jwt=completion_jwt,
        compatibility_date=target.compatibility_date,
        not_found_handling=target.not_found_handling,
        worker_js=worker_js,
    )
    return WorkersDeployResult(
        script=target.script,
        total_files=len(entries),
        uploaded_files=uploaded,
        skipped_files=skipped,
        batches=len(buckets),
        dry_run=False,
        planned_uploads=planned_uploads,
    )
