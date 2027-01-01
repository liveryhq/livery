"""Contract reader and configuration types for ``livery-extensions-ssh``."""

from __future__ import annotations

import posixpath
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from livery.footman import fail

#: Default protected CI deployment environment name for SSH deploy jobs.
DEFAULT_ENVIRONMENT = "ssh-deploy"

#: Default environment variable carrying the SSH private key.
DEFAULT_KEY_ENV = "SSH_DEPLOY_KEY"

#: Default SSH TCP port.
DEFAULT_PORT = 22

#: Default SSH host-key checking policy.
DEFAULT_HOST_KEY_CHECKING = "strict"

#: Supported SSH host-key checking policies.
HOST_KEY_CHECKING_MODES = ("strict", "accept-new")


class SshError(RuntimeError):
    """Raised when an SSH deployment precondition, key, or remote command fails."""


@dataclass(frozen=True)
class SshSiteTarget:
    """One ``[[destinations.site]]`` target using ``provider = "ssh"``.

    Attributes:
        name: Unique logical target name.
        path: Local built site directory path (relative to workspace root or absolute).
        host: Target SSH hostname or IP address.
        user: SSH login username.
        remote_path: Resolved absolute POSIX destination directory on the remote host.
        remote_root: Resolved absolute POSIX remote root directory (empty when unset).
        port: SSH TCP port in ``1..65535``.
        key_env: Environment variable name carrying the private key.
        known_hosts: Optional literal ``known_hosts`` content.
        known_hosts_env: Optional environment variable carrying ``known_hosts`` content.
        host_key_checking: Host key verification policy (``"strict"`` or
            ``"accept-new"``).
        atomic: Whether to unpack into a sibling staging directory and swap atomically.
        post_command: Optional remote shell command run after deployment succeeds.
        metadata: Whether to inject ``metadata.json`` into the streamed archive.
        environment: Deployment environment name for CI jobs.
    """

    name: str
    path: str
    host: str
    user: str
    remote_path: str
    remote_root: str = ""
    port: int = DEFAULT_PORT
    key_env: str = DEFAULT_KEY_ENV
    known_hosts: str = ""
    known_hosts_env: str = ""
    host_key_checking: str = DEFAULT_HOST_KEY_CHECKING
    atomic: bool = True
    post_command: str = ""
    metadata: bool = False
    environment: str = DEFAULT_ENVIRONMENT


@dataclass(frozen=True)
class SshConfig:
    """Resolved SSH deployment configuration from ``[ssh]`` and destinations.

    Attributes:
        enabled: Whether SSH deployment is active for this workspace.
        host: Default SSH host from ``[ssh] host``.
        user: Default SSH user from ``[ssh] user``.
        port: Default SSH port from ``[ssh] port``.
        remote_root: Default remote root directory from ``[ssh] remote-root``.
        environment: Default deployment environment name.
        key_env: Default private-key environment variable name.
        known_hosts: Default literal ``known_hosts`` content.
        known_hosts_env: Default environment variable carrying ``known_hosts``.
        host_key_checking: Default host key checking policy.
        atomic: Default atomic staging swap flag.
        post_command: Default remote post-deploy command.
        metadata: Default ``metadata.json`` injection flag.
        targets: Configured ``ssh`` site targets in declaration order.
    """

    enabled: bool
    host: str = ""
    user: str = ""
    port: int = DEFAULT_PORT
    remote_root: str = ""
    environment: str = DEFAULT_ENVIRONMENT
    key_env: str = DEFAULT_KEY_ENV
    known_hosts: str = ""
    known_hosts_env: str = ""
    host_key_checking: str = DEFAULT_HOST_KEY_CHECKING
    atomic: bool = True
    post_command: str = ""
    metadata: bool = False
    targets: tuple[SshSiteTarget, ...] = ()


@dataclass(frozen=True)
class SshDeployResult:
    """Outcome of deploying one static site over SSH.

    Attributes:
        target_name: Logical target name.
        host: Remote SSH host.
        user: Remote SSH user.
        port: Remote SSH port.
        remote_path: Remote destination directory.
        files_count: Number of files packaged in the streamed archive.
        total_bytes: Total tar archive size in bytes.
        atomic: Whether atomic staging swap was used.
        metadata_written: Whether ``metadata.json`` was injected into the archive.
        post_command_ran: Whether a post-deploy remote command executed.
        dry_run: Whether the run stopped before opening any SSH connection.
    """

    target_name: str
    host: str
    user: str
    port: int
    remote_path: str
    files_count: int = 0
    total_bytes: int = 0
    atomic: bool = True
    metadata_written: bool = False
    post_command_ran: bool = False
    dry_run: bool = False


def _has_control_chars(value: str) -> bool:
    return any(ord(ch) < 32 or ord(ch) == 127 for ch in value)


def _validate_ssh_token(value: str, *, where: str, label: str) -> str:
    cleaned = value.strip()
    if not cleaned:
        fail(f"{where}: missing required {label!r}")
    if cleaned.startswith("-"):
        fail(f"{where}.{label}: {cleaned!r} must not start with '-'")
    if any(ch.isspace() for ch in cleaned) or _has_control_chars(cleaned):
        fail(
            f"{where}.{label}: {cleaned!r} must not contain whitespace"
            " or control characters"
        )
    return cleaned


def _validate_env_name(value: str, *, where: str) -> str:
    cleaned = value.strip()
    if not cleaned:
        return ""
    if any(ch.isspace() for ch in cleaned) or _has_control_chars(cleaned):
        fail(
            f"{where}: environment variable name {cleaned!r} must not contain"
            " whitespace or control characters"
        )
    return cleaned


def _validate_port(raw: object, *, where: str) -> int:
    if isinstance(raw, bool) or not isinstance(raw, int) or not (1 <= raw <= 65535):
        fail(f"{where}: expected an integer port in 1..65535")
    return raw


def _validate_bool(raw: object, *, where: str) -> bool:
    if not isinstance(raw, bool):
        fail(f"{where}: expected a boolean")
    return raw


def _validate_host_key_checking(raw: str, *, where: str) -> str:
    cleaned = raw.strip() or DEFAULT_HOST_KEY_CHECKING
    if cleaned not in HOST_KEY_CHECKING_MODES:
        fail(
            f"{where}: {cleaned!r} must be one of {', '.join(HOST_KEY_CHECKING_MODES)}"
        )
    return cleaned


def _validate_absolute_remote_path(raw: str, *, where: str) -> str:
    if _has_control_chars(raw):
        fail(f"{where}: remote path must not contain control characters")
    cleaned = raw.strip()
    if not cleaned.startswith("/"):
        fail(f"{where}: {cleaned!r} must be an absolute POSIX path starting with '/'")
    parts = [part for part in cleaned.split("/") if part]
    if ".." in parts or "." in parts:
        fail(f"{where}: remote path {raw!r} must not contain '.' or '..'")
    normalized = posixpath.normpath(cleaned)
    if normalized == "/":
        fail(f"{where}: refusing to target filesystem root '/'")
    return normalized


def _validate_relative_remote_path(raw: str, *, where: str) -> str:
    if _has_control_chars(raw):
        fail(f"{where}: remote path must not contain control characters")
    cleaned = raw.strip().replace("\\", "/")
    parts = [part for part in cleaned.split("/") if part]
    if not parts:
        fail(f"{where}: relative remote path cannot be empty")
    if ".." in parts or "." in parts:
        fail(f"{where}: remote path {raw!r} must not contain '.' or '..'")
    return "/".join(parts)


def _resolve_remote_path(
    raw_remote_path: str,
    *,
    remote_root: str,
    workspace_name: str,
    where: str,
) -> str:
    cleaned = raw_remote_path.strip()
    if cleaned.startswith("/"):
        return _validate_absolute_remote_path(
            raw_remote_path, where=f"{where}.options.remote-path"
        )
    if cleaned:
        if not remote_root:
            fail(
                f"{where}.options.remote-path: relative path {cleaned!r}"
                " requires [ssh] remote-root"
            )
        rel = _validate_relative_remote_path(
            raw_remote_path, where=f"{where}.options.remote-path"
        )
        return _validate_absolute_remote_path(
            f"{remote_root}/{rel}", where=f"{where}.options.remote-path"
        )
    if not remote_root:
        fail(f"{where}.options: missing 'remote-path' (or set [ssh] remote-root)")
    if not workspace_name:
        fail(f"{where}.options: missing 'remote-path' and workspace name is unknown")
    rel = _validate_relative_remote_path(
        workspace_name, where=f"{where}.options.remote-path"
    )
    return _validate_absolute_remote_path(
        f"{remote_root}/{rel}", where=f"{where}.options.remote-path"
    )


def _validate_post_command(raw: str, *, where: str) -> str:
    if "\x00" in raw:
        fail(f"{where}: post-command must not contain NUL bytes")
    return raw.strip()


def _options_of(entry: Mapping[str, object], *, where: str) -> Mapping[str, object]:
    raw = entry.get("options")
    if raw is None:
        return {}
    if not isinstance(raw, Mapping):
        fail(f"{where}.options: expected a table")
    return raw


def _workspace_name_from(
    contract: Mapping[str, object], default_workspace_name: str
) -> str:
    ws = contract.get("workspace")
    if isinstance(ws, Mapping):
        name = str(ws.get("name") or "").strip()
        if name:
            return name
    return default_workspace_name.strip()


def _parse_site_targets(
    raw: object,
    *,
    default_host: str,
    default_user: str,
    default_port: int,
    default_remote_root: str,
    default_env: str,
    default_key_env: str,
    default_known_hosts: str,
    default_known_hosts_env: str,
    default_host_key_checking: str,
    default_atomic: bool,
    default_post_command: str,
    default_metadata: bool,
    workspace_name: str,
    site_provider_override: str = "",
) -> tuple[SshSiteTarget, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list):
        fail("[destinations] site: expected an array of tables ([[destinations.site]])")
    targets: list[SshSiteTarget] = []
    seen_names: set[str] = set()
    for index, entry in enumerate(raw):
        where = f"[[destinations.site]][{index}]"
        if not isinstance(entry, Mapping):
            fail(f"{where}: expected a table")
        if entry.get("enabled") is False:
            continue
        provider = site_provider_override or str(entry.get("provider") or "").strip()
        if provider != "ssh":
            continue
        name = str(entry.get("name") or "").strip()
        if not name:
            fail(f"{where}: missing required 'name'")
        if name in seen_names:
            fail(f"{where}: duplicate SSH site target name {name!r}")
        seen_names.add(name)
        path = str(entry.get("path") or "").strip()
        if not path:
            fail(f"{where}: missing required 'path'")

        opts = _options_of(entry, where=where)
        host = _validate_ssh_token(
            str(opts.get("host") or default_host),
            where=f"{where}.options",
            label="host",
        )
        user = _validate_ssh_token(
            str(opts.get("user") or default_user),
            where=f"{where}.options",
            label="user",
        )
        port = (
            _validate_port(opts["port"], where=f"{where}.options.port")
            if "port" in opts
            else default_port
        )
        remote_path = _resolve_remote_path(
            str(opts.get("remote-path") or ""),
            remote_root=default_remote_root,
            workspace_name=workspace_name,
            where=where,
        )
        key_env = (
            _validate_env_name(str(opts["key-env"]), where=f"{where}.options.key-env")
            if "key-env" in opts
            else default_key_env
        ) or DEFAULT_KEY_ENV
        known_hosts = (
            str(opts["known-hosts"]).strip()
            if "known-hosts" in opts
            else default_known_hosts
        )
        known_hosts_env = (
            _validate_env_name(
                str(opts["known-hosts-env"]),
                where=f"{where}.options.known-hosts-env",
            )
            if "known-hosts-env" in opts
            else default_known_hosts_env
        )
        host_key_checking = (
            _validate_host_key_checking(
                str(opts["host-key-checking"]),
                where=f"{where}.options.host-key-checking",
            )
            if "host-key-checking" in opts
            else default_host_key_checking
        )
        atomic = (
            _validate_bool(opts["atomic"], where=f"{where}.options.atomic")
            if "atomic" in opts
            else default_atomic
        )
        post_command = (
            _validate_post_command(
                str(opts["post-command"]), where=f"{where}.options.post-command"
            )
            if "post-command" in opts
            else default_post_command
        )
        metadata = (
            _validate_bool(opts["metadata"], where=f"{where}.options.metadata")
            if "metadata" in opts
            else default_metadata
        )
        environment = str(entry.get("environment") or "").strip() or default_env
        targets.append(
            SshSiteTarget(
                name=name,
                path=path,
                host=host,
                user=user,
                remote_path=remote_path,
                remote_root=default_remote_root,
                port=port,
                key_env=key_env,
                known_hosts=known_hosts,
                known_hosts_env=known_hosts_env,
                host_key_checking=host_key_checking,
                atomic=atomic,
                post_command=post_command,
                metadata=metadata,
                environment=environment,
            )
        )
    return tuple(targets)


def parse_ssh_config(
    contract: Mapping[str, object],
    *,
    environ: Mapping[str, str] | None = None,
    default_workspace_name: str = "",
) -> SshConfig:
    """Parse ``[ssh]`` and ``[[destinations.site]]`` from a contract mapping.

    Safe to call in Tier-1 isolated entry points without importing
    ``livery.workshop``.
    """
    del environ
    table = contract.get("ssh")
    ssh_map: Mapping[str, object] = table if isinstance(table, Mapping) else {}

    raw_host = str(ssh_map.get("host") or "").strip()
    host = (
        _validate_ssh_token(raw_host, where="[ssh]", label="host") if raw_host else ""
    )
    raw_user = str(ssh_map.get("user") or "").strip()
    user = (
        _validate_ssh_token(raw_user, where="[ssh]", label="user") if raw_user else ""
    )
    port = (
        _validate_port(ssh_map["port"], where="[ssh] port")
        if "port" in ssh_map
        else DEFAULT_PORT
    )
    raw_remote_root = str(ssh_map.get("remote-root") or "")
    remote_root = (
        _validate_absolute_remote_path(raw_remote_root, where="[ssh] remote-root")
        if raw_remote_root.strip()
        else ""
    )
    environment = str(ssh_map.get("environment") or "").strip() or DEFAULT_ENVIRONMENT
    key_env = (
        _validate_env_name(str(ssh_map.get("key-env") or ""), where="[ssh] key-env")
        or DEFAULT_KEY_ENV
    )
    known_hosts = str(ssh_map.get("known-hosts") or "").strip()
    known_hosts_env = _validate_env_name(
        str(ssh_map.get("known-hosts-env") or ""), where="[ssh] known-hosts-env"
    )
    host_key_checking = _validate_host_key_checking(
        str(ssh_map.get("host-key-checking") or ""), where="[ssh] host-key-checking"
    )
    atomic = (
        _validate_bool(ssh_map["atomic"], where="[ssh] atomic")
        if "atomic" in ssh_map
        else True
    )
    post_command = _validate_post_command(
        str(ssh_map.get("post-command") or ""), where="[ssh] post-command"
    )
    metadata = (
        _validate_bool(ssh_map["metadata"], where="[ssh] metadata")
        if "metadata" in ssh_map
        else False
    )

    explicit_enabled: bool | None = (
        _validate_bool(ssh_map["enabled"], where="[ssh] enabled")
        if "enabled" in ssh_map
        else None
    )

    deploy_table = contract.get("deploy")
    deploy_providers = (
        deploy_table.get("providers") if isinstance(deploy_table, Mapping) else None
    )
    site_provider_override = (
        str(deploy_providers.get("site") or "").strip()
        if isinstance(deploy_providers, Mapping)
        else ""
    )

    dest_table = contract.get("destinations")
    dest_map: Mapping[str, object] = (
        dest_table if isinstance(dest_table, Mapping) else {}
    )
    ws_name = _workspace_name_from(contract, default_workspace_name)
    if explicit_enabled is False:
        targets: tuple[SshSiteTarget, ...] = ()
        enabled = False
    else:
        targets = _parse_site_targets(
            dest_map.get("site"),
            default_host=host,
            default_user=user,
            default_port=port,
            default_remote_root=remote_root,
            default_env=environment,
            default_key_env=key_env,
            default_known_hosts=known_hosts,
            default_known_hosts_env=known_hosts_env,
            default_host_key_checking=host_key_checking,
            default_atomic=atomic,
            default_post_command=post_command,
            default_metadata=metadata,
            workspace_name=ws_name,
            site_provider_override=site_provider_override,
        )
        enabled = explicit_enabled if explicit_enabled is not None else bool(targets)

    return SshConfig(
        enabled=enabled,
        host=host,
        user=user,
        port=port,
        remote_root=remote_root,
        environment=environment,
        key_env=key_env,
        known_hosts=known_hosts,
        known_hosts_env=known_hosts_env,
        host_key_checking=host_key_checking,
        atomic=atomic,
        post_command=post_command,
        metadata=metadata,
        targets=targets,
    )


def read_ssh_config(
    root: Path,
    *,
    environ: Mapping[str, str] | None = None,
) -> SshConfig:
    """Read and validate SSH deployment configuration from *root*'s contract."""
    from livery.workshop_sdk import SdkError, load_standalone_contract

    try:
        loaded = load_standalone_contract(str(root), environ=environ)
    except SdkError as err:
        fail(str(err))
    return parse_ssh_config(
        loaded,
        environ=environ,
        default_workspace_name=root.resolve().name,
    )


def ssh_enabled(root: Path) -> bool:
    """Whether SSH static-site targets are configured and enabled for *root*."""
    cfg = read_ssh_config(root)
    return cfg.enabled and bool(cfg.targets)
