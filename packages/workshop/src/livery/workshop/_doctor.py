"""The workshop's doctors, registered under footman's ``footman.doctors`` group.

Four: the forge doctor, which reaches the forge and says who you are
there, which server it is, what it grants, whether every declared owner
exists and which admin token ladder is set; the host doctor, which
reads the machine, the compilers the workspace's packages need, the
tools the host serves, the listed extensions that are dormant, and the
installed extensions the contract does not list; the uv cache doctor,
which measures uv's cache against the workspace's limit; and the ssh
doctor, which says whether the git plugin shares one connection per
host and names a `ControlMaster` entry of the person's own. Each
returns findings ([livery.footman.Finding][]). Only the finding of a
cache over its limit carries a repair, the prune `fm doctor --fix`
runs; every other fix is a person's. `fm doctor` prints them,
footman's own first.
"""

from __future__ import annotations

import ctypes
import os
import re
import subprocess
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from livery.footman import Finding
from livery.forge import Capability, Forge
from livery.workshop._contract import load_contract
from livery.workshop._extensions import workspace_root

#: The forge capabilities the workshop can use; the doctor says which are granted.
CAPABILITIES: tuple[Capability, ...] = (
    "auto_merge",
    "force_cancel",
    "required_contexts",
    "ci_secrets",
    "schedule_events",
)


def forge_findings(forge: Forge, root: Path | None) -> list[Finding]:
    """The forge doctor's findings for *forge*; *root*'s contract is read when given."""
    findings: list[Finding] = []
    if root is not None:
        from livery.workshop._ci_generate import disabled_deploy_jobs
        from livery.workshop._destinations import (
            read_deploy_policy,
            skipped_destinations,
        )
        from livery.workshop._forge_config import active_forge_config
        from livery.workshop._governance import unknown_owners
        from livery.workshop._tokens import admin_token

        forge_cfg = active_forge_config(root)
        if forge_cfg is not None:
            pin_note = "pinned" if forge_cfg.pinned else "live"
            findings.append(
                Finding(
                    f"workshop-config: {forge_cfg.repo_url}"
                    f" ({forge_cfg.sha[:12]}, {pin_note})"
                )
            )
            for item in forge_cfg.entries:
                replaced = (
                    f" (replaces {item.committed!r})"
                    if item.committed is not None and item.committed != item.value
                    else ""
                )
                findings.append(
                    Finding(
                        f"workshop-config {item.layer}:"
                        f" {item.path} = {item.value!r}{replaced}"
                    )
                )
        skipped_deploys = disabled_deploy_jobs(root)
        if skipped_deploys:
            findings.append(
                Finding(
                    f"ci deploy narrowed: skipping {', '.join(skipped_deploys)}"
                    " ([ci] deploy = false)"
                )
            )

        contract = load_contract(root / "workshop.toml")
        deploy_policy = read_deploy_policy(contract)
        if deploy_policy.mode != "normal":
            findings.append(
                Finding(
                    f"deploy policy: mode={deploy_policy.mode}"
                    + (
                        f" (local-root={deploy_policy.local_root})"
                        if deploy_policy.local_root
                        else ""
                    )
                )
            )
        for skipped_dest in skipped_destinations(root):
            findings.append(
                Finding(
                    f"destination skipped: {skipped_dest.kind}/{skipped_dest.name}"
                    f" ({skipped_dest.skip_reason})"
                )
            )
        owner = str((contract.get("forge") or {}).get("owner", ""))
        kind = str((contract.get("forge") or {}).get("kind", ""))
        url = str((contract.get("forge") or {}).get("url", ""))
        _, admin_var = admin_token(kind, url)
        if admin_var.startswith("FORGE_ADMIN_TOKEN"):
            findings.append(Finding(f"admin ladder: {admin_var} set"))
        elif admin_var:
            findings.append(
                Finding(
                    "admin ladder: FORGE_ADMIN_TOKEN unset"
                    f" ({admin_var} is the fallback)"
                )
            )
        else:
            findings.append(
                Finding(
                    "admin ladder: FORGE_ADMIN_TOKEN unset"
                    " (everyday token is the fallback)"
                )
            )
        try:
            unknown = unknown_owners(root, forge, owner)
        except Exception as error:
            findings.append(Finding(f"owners: not checked ({error})"))
        else:
            for entry in unknown:
                findings.append(
                    Finding(
                        "owners",
                        f"unknown {entry}",
                        "add the user or team on the forge, or drop it from the"
                        " contract's owners",
                    )
                )
            if not unknown:
                findings.append(
                    Finding("owners: every declared owner exists on the forge")
                )
    findings.append(Finding(f"{forge.whoami()} on {forge.server_version()}"))
    granted = [name for name in CAPABILITIES if forge.supports(name)]
    missing = [name for name in CAPABILITIES if name not in granted]
    if granted:
        findings.append(Finding(f"grants: {', '.join(granted)}"))
    if missing:
        findings.append(
            Finding(
                f"grants: missing: {', '.join(missing)}"
                " (optional; the workshop works around each one it lacks)"
            )
        )
    else:
        findings.append(Finding("every capability the workshop can use is granted"))
    return findings


def forge(**facts: Any) -> list[Finding]:
    """The forge doctor: who you are on the forge, what it is, what it grants."""
    from livery.workshop._forge_lane import this_forge

    root = workspace_root()
    if root is None:
        return [Finding("forge: no workspace here, not checked")]
    return forge_findings(this_forge(root), root)


def host(**facts: Any) -> list[Finding]:
    """The host doctor: compilers, the host's tools, dormant and unlisted extensions."""
    from livery.workshop._env_tasks import missing_host_tools, served_by
    from livery.workshop._extensions import (
        available_extensions,
        dormancy,
        extension_names,
    )
    from livery.workshop._tools import (
        redundant_extension_tool_warnings,
        tool_receipts,
    )

    root = workspace_root()
    if root is None:
        return [Finding("host: no workspace here, not checked")]
    findings: list[Finding] = []
    missing = list(missing_host_tools(root))
    for tool in missing:
        findings.append(
            Finding(
                f"host: {tool}",
                "MISSING, a compiler the workspace's packages need",
                "install the platform toolchain",
            )
        )
    if not missing:
        findings.append(
            Finding("host: every compiler the workspace's packages need is present")
        )
    hosted = [
        f"{name} ({served_by(receipt)})"
        for name, receipt in sorted(tool_receipts(root).items())
        if receipt.source == "host"
    ]
    if hosted:
        findings.append(Finding(f"tools: served by the host: {', '.join(hosted)}"))
    for line in redundant_extension_tool_warnings(root):
        findings.append(Finding(f"tools: warning: {line}"))
    for name, waits in dormancy(root).items():
        # Information, not a fault: a listing kept for a contributor
        # still to come is a statement of intent.
        findings.append(Finding(f"extensions: {name}: dormant, {waits}"))
    for module, dist in available_extensions(extension_names(root)):
        # Information, not a fault: an extension a wheel ships that this
        # workspace has no use for is the common case.
        findings.append(Finding(unlisted(module, dist)))
    findings.extend(windows_volume_findings(root))
    return findings


def _volume_filesystem(path: Path) -> str:
    """Return the Windows volume filesystem name (``ReFS``, ``NTFS``), or ``""``."""
    if sys.platform != "win32":
        return ""
    raw = str(path)
    drive = os.path.splitdrive(raw)[0]
    if not drive:
        try:
            drive = os.path.splitdrive(str(path.resolve()))[0]
        except OSError:
            return ""
    if not drive:
        return ""
    root_dir = f"{drive}\\"
    win_dll = getattr(ctypes, "WinDLL", None)
    if win_dll is None:
        return ""
    kernel32 = win_dll("kernel32", use_last_error=True)
    fs_buf = ctypes.create_unicode_buffer(64)
    ok = kernel32.GetVolumeInformationW(
        ctypes.c_wchar_p(root_dir),
        None,
        0,
        None,
        None,
        None,
        fs_buf,
        len(fs_buf),
    )
    return str(fs_buf.value).strip() if ok else ""


def windows_volume_findings(
    root: Path,
    *,
    platform: str = "",
    environ: Mapping[str, str] | None = None,
) -> list[Finding]:
    """Advisory Windows ReFS / Dev Drive findings for *root* and cache volumes."""
    if (platform or sys.platform) != "win32":
        return []
    import livery.footman as footman
    from livery.workshop._variables import RUNNER_CACHE_VAR

    seen_env = os.environ if environ is None else environ
    cache_raw = (
        seen_env.get(RUNNER_CACHE_VAR, "").strip()
        or seen_env.get("RUNNER_TEMP", "").strip()
        or seen_env.get("UV_CACHE_DIR", "").strip()
    )
    cache_path = Path(cache_raw) if cache_raw else footman.data_dir()
    probes = (("checkout", root), ("cache/temp", cache_path))
    findings: list[Finding] = []
    for label, target in probes:
        fs_name = _volume_filesystem(target)
        if not fs_name:
            continue
        drive = os.path.splitdrive(str(target))[0] or str(target)
        if fs_name.upper() == "REFS":
            findings.append(
                Finding(f"windows storage: {label} volume ({drive}) is ReFS")
            )
        else:
            findings.append(
                Finding(
                    f"windows storage: {label} volume ({drive}) is {fs_name};"
                    " placing checkouts and caches on a ReFS Dev Drive"
                    " (Format-Volume -FileSystem ReFS -DevDrive) enables"
                    " Strongroom block-cloning and reduces Defender scan overhead"
                )
            )
    return findings


def unlisted(module: str, dist: str, *, per_package: bool = False) -> str:
    """The doctor's line for an installed extension the workspace lists nowhere."""
    del per_package
    named = f" ({dist})" if dist else ""
    return (
        f"extensions: {module}{named} is installed and not listed; it does"
        " nothing until [workspace] extensions names it"
    )


def ssh(**facts: Any) -> list[Finding]:
    """The ssh doctor: the shared connection, and a person's own multiplexing."""
    import livery.footman as footman
    from livery import git

    del facts
    findings: list[Finding] = []
    config = Path.home() / ".ssh" / "config"
    if config.is_file():
        lines = [
            line.strip()
            for line in config.read_text("utf-8", errors="replace").splitlines()
            if line.strip().lower().startswith(("controlmaster", "controlpath"))
        ]
        if lines:
            findings.append(
                Finding(
                    f"ssh: {config} multiplexes on its own ({'; '.join(lines)}); the"
                    " git plugin's command adds a master beside it"
                )
            )
    socket_dir = git.ssh_sockets(footman.data_dir())
    environment, reason = git.ssh_environment(
        socket_dir,
        configured=git.config_get(footman.cwd(), "core.sshCommand"),
    )
    if reason:
        findings.append(
            Finding(reason, "", f"delete {socket_dir / 'unsupported'} to try again")
        )
    elif not environment:
        findings.append(
            Finding("ssh: a command of your own stands; the plugin adds nothing")
        )
    else:
        findings.append(
            Finding(f"ssh: one connection per host, sockets in {socket_dir}")
        )
    return findings


#: The size uv's cache may reach before the doctor reports it, when the
#: contract sets no `[workspace] uv-cache-limit`.
UV_CACHE_LIMIT = "10G"

_UNITS = {"K": 1024, "M": 1024**2, "G": 1024**3, "T": 1024**4}


def parse_size(text: str) -> int:
    """The bytes a size such as ``10G`` or ``500M`` names.

    Raises:
        ValueError: for any other shape, naming the accepted one.
    """
    match = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*([KMGT])B?\s*", text, flags=re.I)
    if match is None:
        raise ValueError(
            f"{text!r} is not a size: a number with K, M, G or T, like 10G"
        )
    return int(float(match.group(1)) * _UNITS[match.group(2).upper()])


def show_size(size: int) -> str:
    """A size in the largest unit that keeps one decimal, ``47.2G``."""
    for unit in ("T", "G", "M", "K"):
        if size >= _UNITS[unit]:
            return f"{size / _UNITS[unit]:.1f}{unit}"
    return f"{size}B"


def _tree_size(root: Path) -> int:
    total = 0
    stack = [root]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as entries:
                for entry in entries:
                    if entry.is_dir(follow_symlinks=False):
                        stack.append(Path(entry.path))
                    elif entry.is_file(follow_symlinks=False):
                        total += entry.stat(follow_symlinks=False).st_size
        except OSError:
            continue
    return total


def _bootstrapped_uv() -> Path | None:
    """Return a bootstrapped ``uv`` binary under footman's data dir, if present."""
    import livery.footman as footman

    uv_root = footman.data_dir() / "uv"
    if not uv_root.is_dir():
        return None
    exe = "uv.exe" if os.name == "nt" else "uv"
    for entry in sorted(uv_root.iterdir()):
        candidate = entry / exe
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return candidate
    return None


def uv_cache_dir() -> Path:
    """Where uv keeps its cache on this machine, as the locked uv answers."""
    if env_dir := os.environ.get("UV_CACHE_DIR", "").strip():
        return Path(env_dir)
    import livery.tools as tools

    try:
        result = tools.uv.opts(nofail=True, recorded=False)("cache", "dir")
    except OSError:
        fallback = _bootstrapped_uv()
        if fallback is None:
            raise RuntimeError("no executable 'uv' found on PATH") from None
        proc = subprocess.run(
            [str(fallback), "cache", "dir"],
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode != 0:
            raise RuntimeError(
                f"uv cache dir exited {proc.returncode}: {proc.stderr.strip()}"
            ) from None
        return Path(proc.stdout.strip())
    if result.code != 0:
        raise RuntimeError(
            f"uv cache dir exited {result.code}: {result.stderr.strip()}"
        )
    return Path(result.stdout.strip())


def prune_uv_cache() -> None:
    """Drop the cache entries nothing references, through the locked uv."""
    import livery.tools as tools

    try:
        tools.uv.opts(recorded=False)("cache", "prune")
    except OSError:
        fallback = _bootstrapped_uv()
        if fallback is None:
            raise RuntimeError("no executable 'uv' found on PATH") from None
        subprocess.run([str(fallback), "cache", "prune"], check=True)


def _check_cache_dir(
    label: str,
    target: Path,
    limit: int,
    declared: str,
    fix: str,
    repair: Any,
) -> Finding:
    size = _tree_size(target) if target.is_dir() else 0
    if size <= limit:
        return Finding(f"{label}: {show_size(size)}, under the {declared} limit")
    return Finding(label, f"{show_size(size)}, over the {declared} limit", fix, repair)


def uv_cache(**facts: Any) -> list[Finding]:
    """The uv cache doctor: its size against the limit the workspace sets."""
    root = workspace_root()
    if root is None:
        return [Finding("uv cache: no workspace here, not checked")]
    workspace = load_contract(root / "workshop.toml").get("workspace") or {}
    declared = str(workspace.get("uv-cache-limit", UV_CACHE_LIMIT))
    try:
        limit = parse_size(declared)
    except ValueError as error:
        return [
            Finding(
                "uv cache",
                f"[workspace] uv-cache-limit: {error}",
                "set it to a size such as 10G in workshop.toml",
            )
        ]
    try:
        cache = uv_cache_dir()
    except RuntimeError as error:
        return [Finding("uv cache", str(error), "fm sync installs the locked uv")]
    return [
        _check_cache_dir(
            "uv cache",
            cache,
            limit,
            declared,
            "fm doctor --fix runs `uv cache prune`; `uv cache clean` empties it;"
            " raise [workspace] uv-cache-limit in workshop.toml if this machine"
            " needs a larger one",
            prune_uv_cache,
        )
    ]


def extension_caches(**facts: Any) -> list[Finding]:
    """Check extension-declared ``[ci.cache]`` directories exposing ``prune``."""
    del facts
    root = workspace_root()
    if root is None:
        return [Finding("extension caches: no workspace here, not checked")]
    from livery.workshop._ci_tasks import cache_handlers

    workspace = load_contract(root / "workshop.toml").get("workspace") or {}
    declared = str(workspace.get("uv-cache-limit", UV_CACHE_LIMIT))
    try:
        limit = parse_size(declared)
    except ValueError as error:
        return [
            Finding(
                "extension caches",
                f"[workspace] uv-cache-limit: {error}",
                "set it to a size such as 10G in workshop.toml",
            )
        ]
    findings: list[Finding] = []
    for handler in cache_handlers(root, include_uv=False):
        if handler.prune is None or not handler.env:
            continue
        raw = os.environ.get(handler.env, "").strip()
        if not raw:
            continue
        target = Path(raw)
        if not target.is_dir():
            continue
        label = f"{handler.key_prefix} cache"
        prune_fn = handler.prune

        def _repair(fn: Any = prune_fn, path: Path = target) -> None:
            fn(path)

        findings.append(
            _check_cache_dir(
                label,
                target,
                limit,
                declared,
                f"fm doctor --fix prunes {label} at {target}",
                _repair,
            )
        )
    return findings


def security(**facts: Any) -> list[Finding]:
    """The security doctor: CODEOWNERS boundary, isolated jobs, and secret scopes."""
    from livery.workshop._security import security_findings

    del facts
    root = workspace_root()
    if root is None:
        return [Finding("security: no workspace here, not checked")]
    return security_findings(root)
