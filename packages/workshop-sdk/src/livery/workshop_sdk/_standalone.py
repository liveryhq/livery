"""Pure-stdlib workspace discovery and Tier-1 standalone contract loading."""

from __future__ import annotations

import copy
import os
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from livery.workshop_sdk._errors import SdkError
from livery.workshop_sdk._toml_files import (
    TOMLDecodeError,
    open_toml,
    parse_toml_text,
)

_CONTRACT_FILE = "workshop.toml"
_CONFIG_REPO = "workshop-config"
_CONFIG_FILE = "config.toml"
_CACHE_DIR_ENV = "WORKSHOP_CONFIG_CACHE_DIR"
_REPLACE_TABLES: frozenset[str] = frozenset({"forge", "registries", "deploy"})

_HTTP_REMOTE_RE = re.compile(
    r"^(?P<scheme>https?)://(?:[^/@]*@)?(?P<netloc>[^/]+)/(?P<owner>.+?)/(?P<name>[^/]+?)(?:\.git)?/?$",
    re.IGNORECASE,
)
_SSH_REMOTE_RE = re.compile(
    r"^(?:ssh://)?[^/@]+@(?P<netloc>[^:/]+)(?::(?P<port>\d+))?[:/](?P<owner>.+?)/(?P<name>[^/]+?)(?:\.git)?/?$",
    re.IGNORECASE,
)


def find_workspace_root(start: str = ".") -> str | None:
    """Walk upward from *start* to locate the directory containing ``workshop.toml``.

    Args:
        start: Starting directory path (defaults to ``"."``).

    Returns:
        Absolute directory path string holding ``workshop.toml``, or ``None``
        when no ancestor directory carries a workspace contract. A
        package's own contract, below one of its workspace's package
        roots, is passed over.

    Raises:
        SdkError: With ``code="invalid_payload"`` when *start* is empty or not
            a string.
    """
    if not isinstance(start, str) or not start:
        raise SdkError(
            f"find_workspace_root start must be a non-empty string: {start!r}",
            code="invalid_payload",
        )
    current = os.path.abspath(start)
    if os.path.isfile(current):
        current = os.path.dirname(current)
    found = _nearest_contract(current)
    while found is not None:
        above = _nearest_contract(os.path.dirname(found))
        if above is None or not _holds_package(above, found):
            return found
        found = above
    return None


def _nearest_contract(directory: str) -> str | None:
    """*directory* or its nearest ancestor that holds a ``workshop.toml``."""
    while not os.path.isfile(os.path.join(directory, _CONTRACT_FILE)):
        parent = os.path.dirname(directory)
        if parent == directory:
            return None
        directory = parent
    return directory


def _holds_package(workspace: str, directory: str) -> bool:
    """Whether *directory* is below a package root of the contract at *workspace*."""
    try:
        table = open_toml(Path(workspace, _CONTRACT_FILE)).get("workspace")
    except (OSError, UnicodeDecodeError, TOMLDecodeError):
        table = None
    named = table.get("package-roots") if isinstance(table, Mapping) else None
    roots = named if isinstance(named, list) and named else ["packages"]
    relative = Path(directory).relative_to(workspace)
    return any(relative.is_relative_to(str(root)) for root in roots)


def _host_qualifier(kind: str, url: str) -> str:
    cleaned = url.strip()
    if cleaned:
        netloc = urlsplit(cleaned).netloc or cleaned.split("/", 1)[0]
        netloc = netloc.rsplit("@", 1)[-1]
        tokens = [tok for tok in re.split(r"[^A-Za-z0-9]+", netloc.upper()) if tok]
        if tokens:
            return "_".join(tokens)
    if kind.strip().lower() == "github":
        return "GITHUB_COM"
    if kind.strip().lower() == "gitlab":
        return "GITLAB_COM"
    return ""


def _resolve_git_dir(root_dir: str) -> str | None:
    dot_git = os.path.join(root_dir, ".git")
    if os.path.isdir(dot_git):
        return dot_git
    if os.path.isfile(dot_git):
        try:
            with open(dot_git, encoding="utf-8", errors="replace") as handle:
                first = handle.readline().strip()
        except OSError:
            return None
        if first.startswith("gitdir:"):
            raw = first.partition(":")[2].strip()
            target = raw if os.path.isabs(raw) else os.path.join(root_dir, raw)
            resolved = os.path.abspath(target)
            commondir_file = os.path.join(resolved, "commondir")
            if os.path.isfile(commondir_file):
                try:
                    with open(
                        commondir_file, encoding="utf-8", errors="replace"
                    ) as c_handle:
                        rel_common = c_handle.readline().strip()
                    if rel_common:
                        common = (
                            rel_common
                            if os.path.isabs(rel_common)
                            else os.path.abspath(os.path.join(resolved, rel_common))
                        )
                        if os.path.isdir(common):
                            return common
                except OSError:
                    return resolved
            return resolved if os.path.isdir(resolved) else None
    return None


def _git_remote_url(root_dir: str, remote: str = "origin") -> str:
    git_dir = _resolve_git_dir(root_dir)
    if git_dir is None:
        return ""
    cfg_path = os.path.join(git_dir, "config")
    if not os.path.isfile(cfg_path):
        return ""
    try:
        with open(cfg_path, encoding="utf-8", errors="replace") as handle:
            lines = handle.readlines()
    except OSError:
        return ""
    header = f'[remote "{remote}"]'
    in_section = False
    for raw_line in lines:
        line = raw_line.strip()
        if line.startswith("[") and line.endswith("]"):
            in_section = line == header
            continue
        if in_section and "=" in line:
            key, _, val = line.partition("=")
            if key.strip().lower() == "url":
                return val.strip()
    return ""


def _parse_remote_target(url: str) -> tuple[str, str] | None:
    cleaned = url.strip()
    if not cleaned:
        return None
    m_http = _HTTP_REMOTE_RE.match(cleaned)
    if m_http is not None:
        forge_url = (
            f"{m_http.group('scheme').lower()}://{m_http.group('netloc').lower()}"
        )
        return _host_qualifier("", forge_url), m_http.group("owner").strip("/")
    m_ssh = _SSH_REMOTE_RE.match(cleaned)
    if m_ssh is not None:
        netloc = m_ssh.group("netloc").lower()
        port = m_ssh.group("port")
        host_port = f"{netloc}:{port}" if port else netloc
        return _host_qualifier("", f"https://{host_port}"), m_ssh.group("owner").strip(
            "/"
        )
    return None


def _deep_merge_defaults(target: dict[str, Any], defaults: Mapping[str, Any]) -> None:
    for key, val in defaults.items():
        if key not in target:
            target[key] = copy.deepcopy(val)
        elif isinstance(target[key], dict) and isinstance(val, Mapping):
            _deep_merge_defaults(target[key], val)


def _deep_merge_enforced(
    target: dict[str, Any],
    enforced: Mapping[str, Any],
    *,
    top_level: bool = False,
) -> None:
    for key, val in enforced.items():
        if top_level and key in _REPLACE_TABLES:
            target[key] = copy.deepcopy(val)
        elif isinstance(target.get(key), dict) and isinstance(val, Mapping):
            _deep_merge_enforced(target[key], val, top_level=False)
        else:
            target[key] = copy.deepcopy(val)


def _default_cache_root(environ: Mapping[str, str], data_dir: str) -> str:
    override = environ.get(_CACHE_DIR_ENV, "").strip()
    if override:
        return override
    if data_dir:
        return os.path.join(data_dir, _CONFIG_REPO)
    footman_data = environ.get("FOOTMAN_DATA_DIR", "").strip()
    if footman_data:
        return os.path.join(footman_data, _CONFIG_REPO)
    xdg = environ.get("XDG_DATA_HOME", "").strip()
    if xdg:
        return os.path.join(xdg, "footman", _CONFIG_REPO)
    return os.path.join(
        os.path.expanduser("~"), ".local", "share", "footman", _CONFIG_REPO
    )


def _find_cached_workshop_config(
    root_dir: str,
    contract: Mapping[str, Any],
    *,
    environ: Mapping[str, str],
    data_dir: str,
) -> dict[str, Any] | None:
    cache_base = _default_cache_root(environ, data_dir)
    candidates: list[tuple[str, str]] = []
    remote_url = _git_remote_url(root_dir, "origin")
    parsed_remote = _parse_remote_target(remote_url)
    if parsed_remote is not None:
        qual, owner = parsed_remote
        parts = [seg for seg in owner.split("/") if seg]
        for idx in range(len(parts), 0, -1):
            candidates.append((qual, "/".join(parts[:idx])))
    forge_tbl = contract.get("forge")
    if isinstance(forge_tbl, Mapping):
        kind = str(forge_tbl.get("kind") or "").strip()
        url = str(forge_tbl.get("url") or "").strip()
        owner = str(forge_tbl.get("owner") or "").strip("/")
        qual = _host_qualifier(kind, url)
        if qual and owner:
            parts = [seg for seg in owner.split("/") if seg]
            for idx in range(len(parts), 0, -1):
                pair = (qual, "/".join(parts[:idx]))
                if pair not in candidates:
                    candidates.append(pair)

    for qual, owner in candidates:
        owner_parts = [seg for seg in owner.split("/") if seg]
        cfg_file = os.path.join(
            cache_base, qual, *owner_parts, _CONFIG_REPO, _CONFIG_FILE
        )
        if os.path.isfile(cfg_file):
            with open(cfg_file, encoding="utf-8") as handle:
                return parse_toml_text(handle.read())

    if environ.get(_CACHE_DIR_ENV, "").strip():
        flat_file = os.path.join(cache_base, _CONFIG_FILE)
        if os.path.isfile(flat_file):
            with open(flat_file, encoding="utf-8") as handle:
                return parse_toml_text(handle.read())
    return None


def load_standalone_contract(
    root_dir: str,
    *,
    environ: Mapping[str, str] | None = None,
    data_dir: str = "",
) -> dict[str, Any]:
    """Load unjudged ``workshop.toml`` merged with cached ``workshop-config``.

    Intended for Tier-1 isolated CI entry points (such as deployment workers)
    that execute under ``python3 -I -m ...`` without ``livery-workshop``
    installed while still honouring organisation ``[defaults]`` and
    ``[enforced]`` policies.

    Args:
        root_dir: Workspace directory containing ``workshop.toml``.
        environ: Optional environment dictionary override.
        data_dir: Optional base data directory override for ``workshop-config``.

    Returns:
        Merged contract dictionary.

    Raises:
        SdkError: With ``code="invalid_path"`` when ``workshop.toml`` does not
            exist, or ``code="invalid_payload"`` when reading/parsing fails.
    """
    if not isinstance(root_dir, str) or not root_dir:
        raise SdkError(
            f"root_dir must be a non-empty string: {root_dir!r}",
            code="invalid_path",
        )
    contract_path = os.path.join(root_dir, _CONTRACT_FILE)
    if not os.path.isfile(contract_path):
        raise SdkError(f"no workshop.toml at {contract_path}", code="invalid_path")
    try:
        with open(contract_path, encoding="utf-8") as handle:
            raw_text = handle.read()
        data = parse_toml_text(raw_text)
    except Exception as exc:
        raise SdkError(
            f"cannot read {contract_path}: {exc}",
            code="invalid_payload",
        ) from exc

    env = os.environ if environ is None else environ
    try:
        forge_cfg = _find_cached_workshop_config(
            root_dir,
            data,
            environ=env,
            data_dir=data_dir,
        )
    except Exception:
        forge_cfg = None
    if forge_cfg is not None:
        defaults = forge_cfg.get("defaults")
        if isinstance(defaults, Mapping):
            _deep_merge_defaults(data, defaults)
        enforced = forge_cfg.get("enforced")
        if isinstance(enforced, Mapping):
            _deep_merge_enforced(data, enforced, top_level=True)
    return data
