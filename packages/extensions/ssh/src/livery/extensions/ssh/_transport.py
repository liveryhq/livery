"""Pure-stdlib tar-over-SSH static-site transport for ``livery-extensions-ssh``.

Streams local site directories via Python's stdlib ``tarfile`` into ``ssh``
stdin (``tar -xf -``), materialises ephemeral ``0o600`` private keys inside a
per-run ``TemporaryDirectory`` (never touching ``~/.ssh``), verifies host keys,
performs atomic staging swaps by default, optionally injects ``metadata.json``
in memory without mutating the source tree, and redacts all key material from
errors and output.
"""

from __future__ import annotations

import base64
import binascii
import contextlib
import io
import json
import os
import posixpath
import secrets
import shlex
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import tomllib
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from livery.extensions.ssh._contract import (
    DEFAULT_PORT,
    SshDeployResult,
    SshError,
    SshSiteTarget,
)

#: Environment variables indicating execution inside a CI runner.
CI_ENV_VARS = ("CI", "GITHUB_ACTIONS", "GITEA_ACTIONS", "GITLAB_CI")


def is_ci(environ: Mapping[str, str] | None = None) -> bool:
    """Return whether *environ* indicates a CI environment."""
    env = os.environ if environ is None else environ
    return any((env.get(var) or "").strip() for var in CI_ENV_VARS)


def redact_secrets(text: str, secret_values: Sequence[str]) -> str:
    """Replace every occurrence of *secret_values* (or lines) with ``<redacted>``."""
    out = text
    tokens: list[str] = []
    for secret in secret_values:
        if not secret:
            continue
        tokens.append(secret)
        stripped = secret.strip()
        if stripped and stripped != secret:
            tokens.append(stripped)
        for line in secret.splitlines():
            clean_line = line.strip()
            if len(clean_line) >= 8 and not clean_line.startswith("-----"):
                tokens.append(clean_line)
    for token in sorted(set(tokens), key=len, reverse=True):
        out = out.replace(token, "<redacted>")
    return out


def decode_private_key(raw: str) -> bytes:
    """Decode a raw OpenSSH/PEM private key or a base64-encoded private key.

    Never echoes key material in error messages.
    """
    text = raw.strip()
    if not text:
        raise SshError("SSH private key is empty")
    if text.startswith("-----BEGIN "):
        if "-----END " not in text:
            raise SshError("SSH private key is truncated or missing an END marker")
        return (text.replace("\r\n", "\n") + "\n").encode("utf-8")

    compact = "".join(text.split())
    try:
        decoded_bytes = base64.b64decode(compact, validate=True)
        decoded = decoded_bytes.decode("utf-8").strip()
    except (binascii.Error, ValueError, UnicodeDecodeError) as error:
        raise SshError(
            "SSH private key is neither a PEM/OpenSSH key nor valid base64"
        ) from error
    if not decoded.startswith("-----BEGIN ") or "-----END " not in decoded:
        raise SshError("decoded SSH private key is not a valid PEM/OpenSSH key")
    return (decoded.replace("\r\n", "\n") + "\n").encode("utf-8")


def _read_toml_table(path: Path) -> dict[str, object]:
    if not path.is_file():
        return {}
    try:
        loaded = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError):
        return {}
    return dict(loaded)


def _commit_url_from_env(environ: Mapping[str, str]) -> str:
    gh_server = (environ.get("GITHUB_SERVER_URL") or "").strip().rstrip("/")
    gh_repo = (environ.get("GITHUB_REPOSITORY") or "").strip().strip("/")
    gh_sha = (environ.get("GITHUB_SHA") or "").strip()
    if gh_server and gh_repo and gh_sha:
        return f"{gh_server}/{gh_repo}/commit/{gh_sha}"
    gl_url = (environ.get("CI_PROJECT_URL") or "").strip().rstrip("/")
    gl_sha = (environ.get("CI_COMMIT_SHA") or "").strip()
    if gl_url and gl_sha:
        return f"{gl_url}/-/commit/{gl_sha}"
    return ""


def build_metadata_payload(
    root: Path | None,
    target: SshSiteTarget,
    *,
    environ: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Build the ``metadata.json`` document for a deployed documentation site."""
    env = os.environ if environ is None else environ
    ws_toml = _read_toml_table(root / "workshop.toml") if root is not None else {}
    py_toml = _read_toml_table(root / "pyproject.toml") if root is not None else {}

    ws_table = ws_toml.get("workspace")
    ws_map: Mapping[str, object] = ws_table if isinstance(ws_table, Mapping) else {}
    docs_table = ws_toml.get("docs")
    docs_map: Mapping[str, object] = (
        docs_table if isinstance(docs_table, Mapping) else {}
    )
    proj_table = py_toml.get("project")
    proj_map: Mapping[str, object] = (
        proj_table if isinstance(proj_table, Mapping) else {}
    )

    name = (
        str(ws_map.get("name") or "").strip()
        or str(proj_map.get("name") or "").strip()
        or target.name
    )
    description = (
        str(docs_map.get("description") or "").strip()
        or str(ws_map.get("description") or "").strip()
        or str(proj_map.get("description") or "").strip()
    )
    version = (
        str(proj_map.get("version") or "").strip()
        or (env.get("GITHUB_REF_NAME") or "").strip()
        or "0.0.0"
    )
    return {
        "name": name,
        "description": description,
        "version": version,
        "commit_url": _commit_url_from_env(env),
        "last_updated": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }


def build_site_tar(
    source_dir: Path,
    *,
    metadata: Mapping[str, str] | None = None,
) -> tuple[bytes, int]:
    """Package *source_dir* into an in-memory POSIX tar archive.

    Skips ``.git`` directories and optionally injects ``metadata.json`` directly
    into the tar stream without modifying *source_dir*. Returns
    ``(archive_bytes, files_count)``.
    """
    if not source_dir.is_dir():
        raise SshError(f"site source directory does not exist: {source_dir}")
    buf = io.BytesIO()
    files_count = 0
    with tarfile.open(fileobj=buf, mode="w") as archive:
        entries = sorted(
            source_dir.rglob("*"),
            key=lambda p: p.relative_to(source_dir).as_posix(),
        )
        for item in entries:
            rel_parts = item.relative_to(source_dir).parts
            if ".git" in rel_parts or not item.is_file():
                continue
            rel_posix = "/".join(rel_parts)
            if metadata is not None and rel_posix == "metadata.json":
                continue
            archive.add(item, arcname=rel_posix, recursive=False)
            files_count += 1
        if metadata is not None:
            payload = (
                json.dumps(dict(metadata), indent=2, sort_keys=True) + "\n"
            ).encode("utf-8")
            info = tarfile.TarInfo(name="metadata.json")
            info.size = len(payload)
            info.mode = 0o644
            archive.addfile(info, io.BytesIO(payload))
            files_count += 1
    return buf.getvalue(), files_count


def _write_secret_file(path: Path, data: bytes) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as handle:
        handle.write(data)
    os.chmod(path, 0o600)


def _active_footman_run() -> Callable[..., Any] | None:
    """Return ``footman.run`` when executing inside an active Footman context."""
    mod = sys.modules.get("livery.footman")
    if mod is None:
        return None
    ctx = mod.current()
    if not (ctx.in_task or ctx.dry_run):
        return None
    runner: Callable[..., Any] = mod.run
    return runner


def _run_subprocess(
    cmd: Sequence[str],
    *,
    input_bytes: bytes | None,
    secret_values: Sequence[str],
    label: str,
) -> subprocess.CompletedProcess[bytes]:
    fm_run = _active_footman_run()
    if fm_run is not None:
        try:
            res = fm_run(
                list(cmd),
                capture=True,
                nofail=True,
                input=input_bytes,
                encoding="utf-8",
            )
        except OSError as error:
            safe = redact_secrets(str(error), secret_values)
            safe_exe = redact_secrets(cmd[0], secret_values)
            raise SshError(f"failed to execute {label} ({safe_exe}): {safe}") from error
        if res.dry_run:
            raise SshError(f"SSH command refused under --dry-run ({label}: {cmd[0]})")
        return subprocess.CompletedProcess(
            args=list(cmd),
            returncode=int(res.code),
            stdout=str(res.stdout).encode("utf-8", "surrogateescape"),
            stderr=str(res.stderr).encode("utf-8", "surrogateescape"),
        )
    try:
        return subprocess.run(
            list(cmd),
            input=input_bytes,
            capture_output=True,
            check=False,
        )
    except OSError as error:
        safe = redact_secrets(str(error), secret_values)
        raise SshError(f"failed to execute {label} ({cmd[0]}): {safe}") from error


def _keyscan_known_hosts(
    target: SshSiteTarget,
    *,
    keyscan_bin: str | None,
    secret_values: Sequence[str],
) -> bytes:
    exe = keyscan_bin or shutil.which("ssh-keyscan") or "ssh-keyscan"
    cmd = [exe, "-H"]
    if target.port != DEFAULT_PORT:
        cmd.extend(["-p", str(target.port)])
    cmd.append(target.host)
    proc = _run_subprocess(
        cmd,
        input_bytes=None,
        secret_values=secret_values,
        label="ssh-keyscan",
    )
    if proc.returncode != 0 or not proc.stdout.strip():
        detail = redact_secrets(
            proc.stderr.decode("utf-8", errors="replace").strip(),
            secret_values,
        )
        suffix = f": {detail}" if detail else ""
        raise SshError(
            f"ssh-keyscan failed for {target.host}:{target.port}"
            f" (exit {proc.returncode}){suffix}"
        )
    return proc.stdout.strip() + b"\n"


def _format_post_command(target: SshSiteTarget) -> str:
    cmd = target.post_command
    if "{remote_path}" in cmd:
        cmd = cmd.replace("{remote_path}", shlex.quote(target.remote_path))
    if "{remote_root}" in cmd:
        cmd = cmd.replace("{remote_root}", shlex.quote(target.remote_root))
    return cmd


def _build_ssh_base_cmd(
    target: SshSiteTarget,
    *,
    tmpdir: Path,
    environ: Mapping[str, str],
    ssh_bin: str | None,
    keyscan_bin: str | None,
    secret_values: list[str],
) -> list[str]:
    exe = ssh_bin or shutil.which("ssh") or "ssh"
    cmd: list[str] = [exe, "-o", "BatchMode=yes", "-p", str(target.port)]

    key_raw = (environ.get(target.key_env) or "").strip()
    if key_raw:
        secret_values.append(key_raw)
        key_bytes = decode_private_key(key_raw)
        secret_values.append(key_bytes.decode("utf-8", errors="ignore"))
        key_path = tmpdir / "id_deploy"
        _write_secret_file(key_path, key_bytes)
        cmd.extend(["-i", str(key_path), "-o", "IdentitiesOnly=yes"])
    elif is_ci(environ):
        raise SshError(f"SSH private key is required in CI (set {target.key_env})")

    known_hosts_text = target.known_hosts
    if not known_hosts_text and target.known_hosts_env:
        known_hosts_text = (environ.get(target.known_hosts_env) or "").strip()

    if known_hosts_text:
        kh_path = tmpdir / "known_hosts"
        _write_secret_file(kh_path, (known_hosts_text.strip() + "\n").encode("utf-8"))
        cmd.extend(
            [
                "-o",
                "StrictHostKeyChecking=yes",
                "-o",
                f"UserKnownHostsFile={kh_path}",
            ]
        )
    elif target.host_key_checking == "accept-new":
        scanned = _keyscan_known_hosts(
            target,
            keyscan_bin=keyscan_bin,
            secret_values=secret_values,
        )
        kh_path = tmpdir / "known_hosts"
        _write_secret_file(kh_path, scanned)
        cmd.extend(
            [
                "-o",
                "StrictHostKeyChecking=accept-new",
                "-o",
                f"UserKnownHostsFile={kh_path}",
            ]
        )
    elif key_raw:
        raise SshError(
            "strict host key checking requires 'known-hosts' or 'known-hosts-env'"
            " when using a private key from the environment (or opt into"
            " host-key-checking = 'accept-new')"
        )
    else:
        cmd.extend(["-o", "StrictHostKeyChecking=yes"])

    cmd.append(f"{target.user}@{target.host}")
    return cmd


def _run_remote(
    ssh_base: Sequence[str],
    remote_cmd: str,
    *,
    input_bytes: bytes | None,
    secret_values: Sequence[str],
    step: str,
) -> None:
    proc = _run_subprocess(
        [*ssh_base, remote_cmd],
        input_bytes=input_bytes,
        secret_values=secret_values,
        label="ssh",
    )
    if proc.returncode != 0:
        detail = redact_secrets(
            proc.stderr.decode("utf-8", errors="replace").strip(),
            secret_values,
        )
        suffix = f": {detail}" if detail else ""
        raise SshError(f"remote {step} failed (exit {proc.returncode}){suffix}")


def deploy_ssh_site(
    source_dir: Path,
    target: SshSiteTarget,
    *,
    root: Path | None = None,
    environ: Mapping[str, str] | None = None,
    dry_run: bool = False,
    ssh_bin: str | None = None,
    keyscan_bin: str | None = None,
) -> SshDeployResult:
    """Stream *source_dir* over SSH into *target* with optional atomic swap."""
    env = os.environ if environ is None else environ
    metadata = (
        build_metadata_payload(root, target, environ=env) if target.metadata else None
    )
    tar_bytes, files_count = build_site_tar(source_dir, metadata=metadata)
    if dry_run:
        return SshDeployResult(
            target_name=target.name,
            host=target.host,
            user=target.user,
            port=target.port,
            remote_path=target.remote_path,
            files_count=files_count,
            total_bytes=len(tar_bytes),
            atomic=target.atomic,
            metadata_written=target.metadata,
            post_command_ran=False,
            dry_run=True,
        )

    parent = posixpath.dirname(target.remote_path)
    q_parent = shlex.quote(parent)
    q_target = shlex.quote(target.remote_path)
    secret_values: list[str] = []

    with tempfile.TemporaryDirectory(prefix="livery-ssh-") as tmp_str:
        ssh_base = _build_ssh_base_cmd(
            target,
            tmpdir=Path(tmp_str),
            environ=env,
            ssh_bin=ssh_bin,
            keyscan_bin=keyscan_bin,
            secret_values=secret_values,
        )
        if target.atomic:
            token = secrets.token_hex(6)
            staging = f"{target.remote_path}.livery-staging-{token}"
            prev = f"{target.remote_path}.livery-prev-{token}"
            q_staging = shlex.quote(staging)
            q_prev = shlex.quote(prev)
            unpack_cmd = (
                f"mkdir -p {q_parent}"
                f" && rm -rf {q_staging}"
                f" && mkdir -p {q_staging}"
                f" && tar -xf - -C {q_staging}"
            )
            try:
                _run_remote(
                    ssh_base,
                    unpack_cmd,
                    input_bytes=tar_bytes,
                    secret_values=secret_values,
                    step="staging unpack",
                )
            except SshError:
                with contextlib.suppress(SshError):
                    _run_subprocess(
                        [*ssh_base, f"rm -rf {q_staging}"],
                        input_bytes=b"",
                        secret_values=secret_values,
                        label="ssh",
                    )
                raise
            swap_cmd = (
                f"rm -rf {q_prev}"
                f" && (if [ -e {q_target} ]; then mv {q_target} {q_prev}; fi)"
                f" && mv {q_staging} {q_target}"
                f" && rm -rf {q_prev}"
            )
            _run_remote(
                ssh_base,
                swap_cmd,
                input_bytes=b"",
                secret_values=secret_values,
                step="atomic swap",
            )
        else:
            inplace_cmd = (
                f"mkdir -p {q_parent}"
                f" && rm -rf {q_target}"
                f" && mkdir -p {q_target}"
                f" && tar -xf - -C {q_target}"
            )
            _run_remote(
                ssh_base,
                inplace_cmd,
                input_bytes=tar_bytes,
                secret_values=secret_values,
                step="in-place unpack",
            )

        post_ran = False
        if target.post_command:
            _run_remote(
                ssh_base,
                _format_post_command(target),
                input_bytes=b"",
                secret_values=secret_values,
                step="post-command",
            )
            post_ran = True

    return SshDeployResult(
        target_name=target.name,
        host=target.host,
        user=target.user,
        port=target.port,
        remote_path=target.remote_path,
        files_count=files_count,
        total_bytes=len(tar_bytes),
        atomic=target.atomic,
        metadata_written=target.metadata,
        post_command_ran=post_ran,
        dry_run=False,
    )
