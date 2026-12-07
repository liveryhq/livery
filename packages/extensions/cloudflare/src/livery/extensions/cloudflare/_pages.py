"""Pure-stdlib Cloudflare Pages Direct Upload deployment engine."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from livery.extensions.cloudflare._api import CloudflareClient
from livery.extensions.cloudflare._contract import PagesTarget
from livery.extensions.cloudflare._workers import collect_static_assets

#: Pages root-level control files uploaded as multipart fields beside ``manifest``.
PAGES_SPECIAL_FILES = frozenset({"_headers", "_redirects", "_routes.json"})


@dataclass(frozen=True)
class PagesDeployResult:
    """Outcome of a Cloudflare Pages Direct Upload deployment.

    Attributes:
        project: Target Cloudflare Pages project name.
        branch: Target branch name (empty string for default production branch).
        total_files: Total static files included in the deployment manifest.
        uploaded_files: Number of missing files uploaded (0 on dry run).
        skipped_files: Number of files already cached in Cloudflare Pages.
        deployment_id: Deployment ID returned by Cloudflare (empty on dry run).
        deployment_url: Deployment URL returned by Cloudflare (empty on dry run).
        dry_run: Whether asset upload and deployment creation were skipped.
        planned_uploads: Number of missing files reported by ``check-missing``.
    """

    project: str
    branch: str
    total_files: int
    uploaded_files: int
    skipped_files: int
    deployment_id: str = ""
    deployment_url: str = ""
    dry_run: bool = False
    planned_uploads: int = 0


def deploy_pages_directory(
    client: CloudflareClient,
    directory: Path,
    target: PagesTarget,
    *,
    dry_run: bool = False,
    batch_size: int = 100,
) -> PagesDeployResult:
    """Deploy *directory* to *target* via Cloudflare Pages Direct Upload.

    Fetches a Pages upload JWT, checks which file hashes are missing, skips
    cached hashes, uploads missing files in batches, upserts all hashes, and
    creates the deployment with the manifest and any root-level ``_headers``,
    ``_redirects``, or ``_routes.json`` files.
    """
    entries = collect_static_assets(
        directory,
        target_label=f"Pages target {target.name!r}",
        exclude_names=PAGES_SPECIAL_FILES,
    )
    by_hash = {entry.file_hash: entry for entry in entries}
    all_hashes = tuple(by_hash)
    manifest = {entry.web_path: entry.file_hash for entry in entries}

    extra_files: dict[str, bytes] = {}
    for special in sorted(PAGES_SPECIAL_FILES):
        candidate = directory / special
        if candidate.is_file():
            extra_files[special] = candidate.read_bytes()

    upload_jwt = client.get_pages_upload_token(target.project)
    missing = client.check_pages_missing_assets(upload_jwt, all_hashes)
    missing_entries = [by_hash[h] for h in missing if h in by_hash]
    skipped = len(all_hashes) - len(missing_entries)

    if dry_run:
        return PagesDeployResult(
            project=target.project,
            branch=target.branch,
            total_files=len(entries),
            uploaded_files=0,
            skipped_files=skipped,
            dry_run=True,
            planned_uploads=len(missing_entries),
        )

    for idx in range(0, len(missing_entries), max(1, batch_size)):
        chunk = missing_entries[idx : idx + max(1, batch_size)]
        client.upload_pages_assets(
            upload_jwt,
            [
                (
                    entry.file_hash,
                    entry.local_path.read_bytes(),
                    entry.content_type,
                )
                for entry in chunk
            ],
        )

    client.upsert_pages_hashes(upload_jwt, all_hashes)
    created = client.create_pages_deployment(
        target.project,
        manifest,
        branch=target.branch,
        extra_files=extra_files or None,
    )
    return PagesDeployResult(
        project=target.project,
        branch=target.branch,
        total_files=len(entries),
        uploaded_files=len(missing_entries),
        skipped_files=skipped,
        deployment_id=str(created.get("id") or ""),
        deployment_url=str(created.get("url") or ""),
        dry_run=False,
        planned_uploads=len(missing_entries),
    )
