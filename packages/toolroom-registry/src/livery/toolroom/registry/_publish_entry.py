"""Isolated Tier 1 entry point to sign and publish a toolroom index to Cloudflare R2.

Invoked as ``python3 -I -m livery.toolroom.registry._publish_entry`` inside a
protected CI environment holding only ``TOOLROOM_SIGNING_SEED`` and
``CLOUDFLARE_API_TOKEN``.

Pipeline:
1. Reads the unprivileged build artifact's ``pointer.json`` and ``keys.json``.
2. Signs ``pointer.json`` with the rotating online Ed25519 seed from
   ``TOOLROOM_SIGNING_SEED`` (never echoes seed bytes).
3. Verifies the signed ``pointer.json`` against the pinned root key(s)
   (``--root-key`` or ``DEFAULT_INDEX_KEYS``) and ``keys.json`` BEFORE
   invoking any upload step.
4. Delegates incremental pointer-last R2 sync (`objects/*` immutable first,
   `keys.json` and `pointer.json` strictly last) to the isolated Cloudflare
   destination entry point (``python3 -I -m livery.extensions.cloudflare._entry``)
   without importing any workshop extension module directly.
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import subprocess
import sys
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from livery.footman import Failed, fail
from livery.toolroom.env import (
    DEFAULT_INDEX_KEYS,
    KEYS_FILE,
    POINTER,
    SignatureError,
    parse_root_keys,
    sign_document,
    verify_pointer,
)
from livery.toolroom.registry._index import DEFAULT_POINTER_TTL_DAYS

#: Default environment variable carrying the rotating online Ed25519 signing seed.
DEFAULT_SEED_ENV = "TOOLROOM_SIGNING_SEED"

#: Default environment variable carrying the scoped Cloudflare API bearer token.
DEFAULT_CF_TOKEN_ENV = "CLOUDFLARE_API_TOKEN"

#: Default environment variable carrying the Cloudflare account ID.
DEFAULT_CF_ACCOUNT_ENV = "CLOUDFLARE_ACCOUNT_ID"

#: Default Cloudflare R2 bucket name for ``https://tools.livery.sh``.
DEFAULT_BUCKET = "tools-livery-sh"


@dataclass(frozen=True)
class PublishOutcome:
    """Summary of one isolated toolroom index sign-and-publish run.

    Attributes:
        keyid: Verified pointer signing ``keyid``.
        bucket: Target Cloudflare R2 bucket name.
        prefix: Target remote key prefix (empty string for bucket root).
        dry_run: Whether signing was verified without mutating R2.
        output: Stdout reported by the Cloudflare R2 sync step.
    """

    keyid: str
    bucket: str
    prefix: str
    dry_run: bool
    output: str = ""


#: Explicit OS/runtime environment variable allowlist forwarded to the
#: isolated Cloudflare R2 child process. Keeps ``TOOLROOM_SIGNING_SEED`` and
#: all unrelated parent secrets out of the upload subprocess.
_CLOUDFLARE_CHILD_EXACT_ENV: frozenset[str] = frozenset(
    {
        "PATH",
        "HOME",
        "TMPDIR",
        "TEMP",
        "TMP",
        "SYSTEMROOT",
        "SYSTEMDRIVE",
        "WINDIR",
        "COMSPEC",
        "USERPROFILE",
        "APPDATA",
        "LOCALAPPDATA",
        "SSL_CERT_FILE",
        "SSL_CERT_DIR",
        "REQUESTS_CA_BUNDLE",
        "CURL_CA_BUNDLE",
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "NO_PROXY",
        "http_proxy",
        "https_proxy",
        "no_proxy",
        "LANG",
        "TZ",
        "PYTHONUTF8",
    }
)
_CLOUDFLARE_CHILD_PREFIXES: tuple[str, ...] = ("CLOUDFLARE_", "LC_")


def _cloudflare_child_env(env: Mapping[str, str]) -> dict[str, str]:
    """Build an allowlisted environment for ``livery.extensions.cloudflare._entry``."""
    child = {
        key: value
        for key, value in env.items()
        if key in _CLOUDFLARE_CHILD_EXACT_ENV
        or key.upper() in _CLOUDFLARE_CHILD_EXACT_ENV
        or key.startswith(_CLOUDFLARE_CHILD_PREFIXES)
    }
    child["PYTHONUTF8"] = "1"
    return child


def _decode_seed(raw: str, *, where: str) -> bytes:
    cleaned = raw.strip()
    if not cleaned:
        fail(f"signing seed environment variable {where!r} is unset or empty")
    try:
        seed = (
            bytes.fromhex(cleaned)
            if len(cleaned) == 64
            else base64.b64decode(cleaned, validate=True)
        )
    except ValueError as error:
        fail(f"{where}: malformed Ed25519 seed ({error})")
    if len(seed) != 32:
        fail(f"{where}: Ed25519 seed must decode to 32 bytes, got {len(seed)}")
    return seed


def _load_json_object(path: Path, *, label: str) -> dict[str, Any]:
    if not path.is_file():
        fail(f"{path}: {label} not found")
    try:
        parsed = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        fail(f"{path}: cannot read {label} ({error})")
    if not isinstance(parsed, dict):
        fail(f"{path}: {label} must be a JSON object")
    return parsed


def _toml_str(value: str) -> str:
    return json.dumps(value)


def _render_r2_contract(
    *,
    account_id: str,
    bucket: str,
    target_dir: Path,
    prefix: str,
    delete_stale: bool,
) -> str:
    lines = [
        "[workspace]",
        'name = "tools-index-publish"',
        'extensions = ["cloudflare"]',
        "",
        "[cloudflare]",
    ]
    if account_id:
        lines.append(f"account-id = {_toml_str(account_id)}")
    lines.extend(
        [
            "",
            "[[destinations.bucket]]",
            'name = "tools-index"',
            f"path = {_toml_str(str(target_dir))}",
            'provider = "cloudflare-r2"',
            'immutable = ["objects/*"]',
            (
                f'last = ["strongroom.cbor", "listing.cbor",'
                f" {_toml_str(KEYS_FILE)}, {_toml_str(POINTER)}]"
            ),
            f"delete-stale = {'true' if delete_stale else 'false'}",
        ]
    )
    if prefix:
        lines.append(f"prefix = {_toml_str(prefix)}")
    lines.extend(
        [
            "[destinations.bucket.options]",
            f"bucket = {_toml_str(bucket)}",
        ]
    )
    return "\n".join(lines) + "\n"


def sign_and_publish_index(
    index_dir: Path,
    *,
    bucket: str = DEFAULT_BUCKET,
    account_id: str = "",
    prefix: str = "",
    keys_path: Path | None = None,
    root_keys: str | Sequence[str] = DEFAULT_INDEX_KEYS,
    seed_env: str = DEFAULT_SEED_ENV,
    delete_stale: bool = False,
    dry_run: bool = False,
    environ: Mapping[str, str] | None = None,
    api_base: str = "",
    pointer_version: int | None = None,
    ttl_days: int = DEFAULT_POINTER_TTL_DAYS,
    now: datetime | None = None,
) -> PublishOutcome:
    """Sign *index_dir*'s `pointer.json`, verify against *root_keys*, and sync to R2."""
    env = dict(os.environ if environ is None else environ)
    target_dir = index_dir.expanduser().resolve()
    pointer_path = target_dir / POINTER
    pointer = _load_json_object(pointer_path, label=POINTER)

    keys_doc: dict[str, Any] | None = None
    if keys_path is not None:
        keys_doc = _load_json_object(keys_path.expanduser().resolve(), label=KEYS_FILE)
    elif (target_dir / KEYS_FILE).is_file():
        keys_doc = _load_json_object(target_dir / KEYS_FILE, label=KEYS_FILE)

    if ttl_days < 1:
        fail(f"pointer TTL must be at least 1 day, got {ttl_days}")
    instant = (now or datetime.now(tz=UTC)).astimezone(UTC).replace(microsecond=0)
    if pointer_version is not None:
        if isinstance(pointer_version, bool) or pointer_version < 1:
            fail(f"pointer version must be a positive integer, got {pointer_version!r}")
        pointer["version"] = pointer_version
    elif "version" not in pointer:
        pointer["version"] = 1
    if "expires" not in pointer:
        pointer["expires"] = (instant + timedelta(days=ttl_days)).strftime(
            "%Y-%m-%dT%H:%M:%SZ"
        )

    seed = _decode_seed(env.get(seed_env) or "", where=seed_env)
    try:
        pinned = parse_root_keys(root_keys)
        signed = sign_document(pointer, seed)
        verified_kid = verify_pointer(signed, pinned, keys_doc=keys_doc, now=instant)
    except SignatureError as error:
        fail(f"{target_dir}: {error}")

    if not dry_run:
        if keys_doc is not None and keys_path is not None:
            (target_dir / KEYS_FILE).write_text(
                json.dumps(keys_doc, indent=2, sort_keys=True) + "\n",
                encoding="utf-8",
            )
        pointer_path.write_text(
            json.dumps(signed, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )

    cleaned_prefix = prefix.strip("/")
    resolved_account = (
        account_id.strip() or (env.get(DEFAULT_CF_ACCOUNT_ENV) or "").strip()
    )
    contract_text = _render_r2_contract(
        account_id=resolved_account,
        bucket=bucket,
        target_dir=target_dir,
        prefix=cleaned_prefix,
        delete_stale=delete_stale,
    )

    with tempfile.TemporaryDirectory(prefix="livery-tools-publish-") as tmpdir:
        ws = Path(tmpdir)
        (ws / "workshop.toml").write_text(contract_text, encoding="utf-8")
        cmd = [
            sys.executable,
            "-I",
            "-m",
            "livery.extensions.cloudflare._entry",
            "--root",
            str(ws),
            "--kind",
            "r2",
        ]
        if dry_run:
            cmd.append("--dry-run")
        if api_base:
            cmd.extend(["--api-base", api_base])
        proc = subprocess.run(
            cmd,
            env=_cloudflare_child_env(env),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or "").strip()
            fail(detail or f"cloudflare publish exited {proc.returncode}")
        sync_out = (proc.stdout or "").strip()

    prefix_note = f"/{cleaned_prefix}" if cleaned_prefix else ""
    mode_label = "publish dry-run" if dry_run else "published"
    print(f"  {mode_label} ({bucket}{prefix_note}): verified {verified_kid}")
    if sync_out:
        print(f"  {sync_out}")
    return PublishOutcome(
        keyid=verified_kid,
        bucket=bucket,
        prefix=cleaned_prefix,
        dry_run=dry_run,
        output=sync_out,
    )


def _contract_publish_config(root: Path) -> dict[str, Any]:
    """Read ``[toolroom-publish]`` from ``<root>/workshop.toml`` as pure TOML."""
    import tomllib

    path = root / "workshop.toml"
    if not path.is_file():
        return {}
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as error:
        fail(f"{path}: cannot read [toolroom-publish] ({error})")
    table = data.get("toolroom-publish")
    return dict(table) if isinstance(table, dict) else {}


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry point for ``python3 -I -m livery.toolroom.registry._publish_entry``."""
    parser = argparse.ArgumentParser(
        prog="livery.toolroom.registry._publish_entry",
        description=(
            "Sign an already-built toolroom index and sync it atomically to"
            " Cloudflare R2 in Tier 1 isolation."
        ),
    )
    parser.add_argument(
        "--root",
        default=".",
        help="workspace root carrying workshop.toml [toolroom-publish] (default: .)",
    )
    parser.add_argument(
        "--index",
        default="",
        help="built index directory containing objects/ and pointer.json",
    )
    parser.add_argument(
        "--bucket",
        default="",
        help=(
            "target Cloudflare R2 bucket name"
            f" (default: [toolroom-publish] or {DEFAULT_BUCKET})"
        ),
    )
    parser.add_argument(
        "--account-id",
        default="",
        help=(
            "Cloudflare account ID"
            f" (falls back to [toolroom-publish] then {DEFAULT_CF_ACCOUNT_ENV})"
        ),
    )
    parser.add_argument(
        "--prefix",
        default="",
        help="optional remote key prefix inside the R2 bucket",
    )
    parser.add_argument(
        "--keys",
        default="",
        help="optional path to root-signed keys.json to copy beside pointer.json",
    )
    parser.add_argument(
        "--root-key",
        default="",
        help="comma-separated root public key(s); defaults to DEFAULT_INDEX_KEYS",
    )
    parser.add_argument(
        "--seed-env",
        default=DEFAULT_SEED_ENV,
        help=f"env var holding the Ed25519 seed (default: {DEFAULT_SEED_ENV})",
    )
    parser.add_argument(
        "--delete-stale",
        action="store_true",
        default=None,
        help="delete stale R2 keys under prefix after new pointer.json is live",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="verify signature and plan R2 sync without mutating disk or Cloudflare",
    )
    parser.add_argument(
        "--api-base",
        default="",
        help="optional Cloudflare API base URL override",
    )
    parser.add_argument(
        "--ttl-days",
        type=int,
        default=DEFAULT_POINTER_TTL_DAYS,
        help=(
            f"pointer.json expiry window in days (default: {DEFAULT_POINTER_TTL_DAYS})"
        ),
    )
    parsed = parser.parse_args(list(argv) if argv is not None else None)
    try:
        ws_root = Path(parsed.root).expanduser().resolve()
        cfg = _contract_publish_config(ws_root)
        raw_index = parsed.index or str(cfg.get("index") or "dist/tools-index")
        index_path = Path(raw_index)
        if not index_path.is_absolute():
            index_path = (ws_root / index_path).resolve()
        bucket = parsed.bucket or str(cfg.get("bucket") or DEFAULT_BUCKET)
        account_id = parsed.account_id or str(cfg.get("account-id") or "")
        prefix = parsed.prefix or str(cfg.get("prefix") or "")
        raw_keys = parsed.keys or str(cfg.get("keys") or "")
        keys_path: Path | None = None
        if raw_keys:
            candidate = Path(raw_keys)
            keys_path = (
                candidate
                if candidate.is_absolute()
                else (ws_root / candidate).resolve()
            )
        root_keys = (
            parsed.root_key or str(cfg.get("root-key") or "") or DEFAULT_INDEX_KEYS
        )
        delete_stale = (
            bool(parsed.delete_stale)
            if parsed.delete_stale is not None
            else bool(cfg.get("delete-stale", False))
        )
        sign_and_publish_index(
            index_path,
            bucket=bucket,
            account_id=account_id,
            prefix=prefix,
            keys_path=keys_path,
            root_keys=root_keys,
            seed_env=parsed.seed_env,
            delete_stale=delete_stale,
            dry_run=parsed.dry_run,
            api_base=parsed.api_base,
            ttl_days=parsed.ttl_days,
        )
    except Failed as error:
        print(f"toolroom-publish: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
