"""Forge- and organisation-level ``workshop-config`` resolution, caching, and merging.

Any forge or organisation may host a governance-managed ``workshop-config``
repository carrying a ``config.toml`` with two optional top-level tables
matching the root ``workshop.toml`` schema:

- ``[defaults]``: applied *beneath* the repository's ``workshop.toml`` (the
  repository wins).
- ``[enforced]``: applied *above* the repository's ``workshop.toml`` (the
  forge/organisation wins; infrastructure tables ``[forge]`` and
  ``[registries]`` replace whole so external identities or indices cannot
  linger across forges).

``workshop-config`` is optional: a workspace on a forge/organisation without
one behaves identically to a plain repository. ``fm check`` and
``fm drift.check`` never hit the network; they read the local cache under
``<footman.data_dir()>/workshop-config/`` at the SHA pinned in
``.workshop-rendered`` when the checkout's remote matches the pin, switching
immediately when the remote points to another forge or organisation.
"""

from __future__ import annotations

import copy
import hashlib
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

import livery.footman as footman
from livery import git
from livery.footman import fail
from livery.workshop._contract import parse_contract
from livery.workshop._contract_keys import declarations, judge
from livery.workshop._fragment_engine import (
    read_forge_config_pin,
    write_forge_config_pin,
)
from livery.workshop._tokens import host_qualifier

#: Canonical repository name on each forge/organisation.
CONFIG_REPO = "workshop-config"

#: File inside ``workshop-config`` carrying ``[defaults]`` / ``[enforced]``.
CONFIG_FILE = "config.toml"

#: Environment variable overriding the local cache root (for CI and tests).
CACHE_DIR_ENV = "WORKSHOP_CONFIG_CACHE_DIR"

#: Top-level tables inside ``[enforced]`` that replace the repository's table
#: whole rather than deep-merging, so host-specific identity or registry entries
#: from another forge cannot survive.
_REPLACE_TABLES: frozenset[str] = frozenset({"forge", "registries", "deploy"})

_HTTP_REMOTE_RE = re.compile(
    r"^(?P<scheme>https?)://(?:[^/@]*@)?(?P<netloc>[^/]+)/(?P<owner>.+?)/(?P<name>[^/]+?)(?:\.git)?/?$",
    re.IGNORECASE,
)
_SSH_REMOTE_RE = re.compile(
    r"^(?:ssh://)?[^/@]+@(?P<netloc>[^:/]+)(?::(?P<port>\d+))?[:/](?P<owner>.+?)/(?P<name>[^/]+?)(?:\.git)?/?$",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class ForgeConfigTarget:
    """One resolved ``<forge>/<owner>/workshop-config`` address."""

    forge_url: str
    qualifier: str
    owner: str

    @property
    def repo_url(self) -> str:
        """Web/HTTP base URL of the ``workshop-config`` repository."""
        return f"{self.forge_url.rstrip('/')}/{self.owner}/{CONFIG_REPO}"


@dataclass(frozen=True)
class ForgeConfigEntry:
    """One effective contract key supplied or overridden by ``workshop-config``."""

    path: str
    layer: Literal["defaults", "enforced"]
    value: Any
    committed: Any


@dataclass(frozen=True)
class ActiveForgeConfig:
    """The active ``workshop-config`` for a workspace, with provenance."""

    forge_url: str
    qualifier: str
    owner: str
    repo_url: str
    sha: str
    pinned: bool
    source: Path
    defaults: dict[str, Any]
    enforced: dict[str, Any]
    entries: tuple[ForgeConfigEntry, ...] = ()


def cache_root(environ: Mapping[str, str] | None = None) -> Path:
    """Root directory holding cached ``workshop-config`` checkouts."""
    env = os.environ if environ is None else environ
    override = env.get(CACHE_DIR_ENV, "").strip()
    if override:
        return Path(override)
    return footman.data_dir() / CONFIG_REPO


def repo_cache_dir(
    qualifier: str, owner: str, *, environ: Mapping[str, str] | None = None
) -> Path:
    """Cache path for ``(qualifier, owner)/workshop-config``."""
    parts = [segment for segment in owner.strip("/").split("/") if segment]
    return cache_root(environ).joinpath(qualifier, *parts, CONFIG_REPO)


def _resolve_target_cache_dir(
    target: ForgeConfigTarget, *, environ: Mapping[str, str] | None = None
) -> Path | None:
    """Return the cached ``workshop-config`` directory for *target*, or None."""
    qualified = repo_cache_dir(target.qualifier, target.owner, environ=environ)
    if qualified.is_dir():
        return qualified
    env = os.environ if environ is None else environ
    override = env.get(CACHE_DIR_ENV, "").strip()
    if override:
        flat = Path(override)
        if (flat / CONFIG_FILE).is_file():
            return flat
    return None


def parse_remote_url(url: str) -> tuple[str, str, str] | None:
    """Parse a git remote URL into ``(forge_url, host_qualifier, owner)``."""
    cleaned = url.strip()
    if not cleaned:
        return None
    match = _HTTP_REMOTE_RE.match(cleaned)
    if match is not None:
        scheme = match.group("scheme").lower()
        netloc = match.group("netloc").lower()
        owner = match.group("owner").strip("/")
        forge_url = f"{scheme}://{netloc}"
        qualifier = host_qualifier("", forge_url)
        return forge_url, qualifier, owner
    match = _SSH_REMOTE_RE.match(cleaned)
    if match is not None:
        netloc = match.group("netloc").lower()
        port = match.group("port")
        host_port = f"{netloc}:{port}" if port else netloc
        owner = match.group("owner").strip("/")
        forge_url = f"https://{host_port}"
        qualifier = host_qualifier("", forge_url)
        return forge_url, qualifier, owner
    return None


def owner_candidates(owner: str) -> tuple[str, ...]:
    """Candidate owners from nearest subgroup upward to top-level org/group."""
    parts = [part for part in owner.strip("/").split("/") if part]
    return tuple("/".join(parts[:idx]) for idx in range(len(parts), 0, -1))


def _git_remote_url(root: Path, remote: str) -> str:
    """Read one git remote URL directly from ``.git/config`` without spawning git."""
    git_dir = _resolve_git_dir(root)
    if git_dir is None:
        return ""
    config_file = git_dir / "config"
    if not config_file.is_file():
        return ""
    try:
        text = config_file.read_text("utf-8", errors="replace")
    except OSError:
        return ""
    target_header = f'[remote "{remote}"]'
    in_section = False
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if line.startswith("[") and line.endswith("]"):
            in_section = line == target_header
            continue
        if in_section and "=" in line:
            key, _, val = line.partition("=")
            if key.strip().lower() == "url":
                return val.strip()
    return ""


def _resolve_git_dir(root: Path) -> Path | None:
    """Resolve the git directory for *root* (handling worktree ``.git`` files)."""
    dot_git = root / ".git"
    if dot_git.is_dir():
        return dot_git
    if dot_git.is_file():
        try:
            text = dot_git.read_text("utf-8", errors="replace").strip()
        except OSError:
            return None
        if text.lower().startswith("gitdir:"):
            target = Path(text.split(":", 1)[1].strip())
            resolved = target if target.is_absolute() else (root / target)
            # In a linked worktree, remotes live in the common git dir's config.
            commondir = resolved / "commondir"
            if commondir.is_file():
                try:
                    rel = commondir.read_text("utf-8", errors="replace").strip()
                except OSError:
                    return resolved
                common = Path(rel)
                return common if common.is_absolute() else (resolved / common).resolve()
            return resolved
    return None


def candidate_targets(
    root: Path, *, environ: Mapping[str, str] | None = None
) -> tuple[ForgeConfigTarget, ...]:
    """Ordered candidate ``workshop-config`` targets for *root*.

    In CI (when ``GITHUB_SERVER_URL`` + ``GITHUB_REPOSITORY`` or
    ``CI_SERVER_URL`` + ``CI_PROJECT_PATH`` are present), resolves strictly from
    the CI environment so untrusted repository metadata cannot redirect lookups.
    Otherwise reads ``origin`` first, then ``upstream`` (fork fallback), walking
    nested group paths upward for each.
    """
    env = os.environ if environ is None else environ
    ci_url = (
        env.get("GITHUB_SERVER_URL", "").strip() or env.get("CI_SERVER_URL", "").strip()
    )
    ci_slug = (
        env.get("GITHUB_REPOSITORY", "").strip()
        or env.get("CI_PROJECT_PATH", "").strip()
    )
    ci_dir = (
        env.get("GITHUB_WORKSPACE", "").strip() or env.get("CI_PROJECT_DIR", "").strip()
    )
    ci_applies = True
    if ci_dir:
        try:
            ci_applies = root.resolve().is_relative_to(Path(ci_dir).resolve())
        except OSError:
            ci_applies = False
    if ci_applies and ci_url and ci_slug and "/" in ci_slug:
        owner = ci_slug.rsplit("/", 1)[0].strip("/")
        forge_url = ci_url.rstrip("/")
        qualifier = host_qualifier("", forge_url)
        if qualifier and owner:
            return tuple(
                ForgeConfigTarget(forge_url=forge_url, qualifier=qualifier, owner=cand)
                for cand in owner_candidates(owner)
            )

    seen: set[tuple[str, str]] = set()
    targets: list[ForgeConfigTarget] = []
    for remote in ("origin", "upstream"):
        raw = _git_remote_url(root, remote)
        parsed = parse_remote_url(raw)
        if parsed is None:
            continue
        forge_url, qualifier, owner = parsed
        for cand in owner_candidates(owner):
            key = (qualifier, cand)
            if key not in seen:
                seen.add(key)
                targets.append(
                    ForgeConfigTarget(
                        forge_url=forge_url, qualifier=qualifier, owner=cand
                    )
                )
    return tuple(targets)


def _git_head_sha(repo_dir: Path) -> str:
    if not (repo_dir / ".git").exists():
        return ""
    try:
        return git.head_sha(repo_dir)
    except git.GitError:
        return ""


def _git_show_config(repo_dir: Path, sha: str) -> str | None:
    if not sha or not (repo_dir / ".git").exists():
        return None
    result = git.call(repo_dir, "show", f"{sha}:{CONFIG_FILE}")
    return result.stdout if result.code == 0 else None


def _content_sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]


def _load_raw_config_doc(
    target: ForgeConfigTarget,
    cache_dir: Path,
    root: Path,
    *,
    live: bool,
) -> tuple[str, str, bool, Path] | None:
    """Return ``(text, sha, pinned, source_path)`` for *cache_dir*, or None."""
    config_path = cache_dir / CONFIG_FILE
    pin = None if live else read_forge_config_pin(root)
    if (
        pin
        and pin.get("forge") == target.forge_url
        and pin.get("owner") == target.owner
        and pin.get("sha")
    ):
        pinned_sha = pin["sha"]
        shown = _git_show_config(cache_dir, pinned_sha)
        if shown is not None:
            return shown, pinned_sha, True, config_path
    if not config_path.is_file():
        return None
    text = config_path.read_text("utf-8")
    head = _git_head_sha(cache_dir) or _content_sha(text)
    is_pinned = bool(
        pin
        and pin.get("forge") == target.forge_url
        and pin.get("owner") == target.owner
        and pin.get("sha") == head
    )
    return text, head, is_pinned, config_path


def _parse_config_document(
    text: str, *, where: str
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Parse ``config.toml`` and validate its top-level sections."""
    doc = parse_contract(text, where=where)
    unknown_top = [key for key in doc if key not in ("defaults", "enforced")]
    if unknown_top:
        listed = ", ".join(unknown_top)
        fail(
            f"{where}: unknown top-level section(s) {listed};"
            " workshop-config/config.toml allows only [defaults] and [enforced]"
        )
    defaults = doc.get("defaults", {})
    enforced = doc.get("enforced", {})
    if not isinstance(defaults, dict):
        fail(f"{where}: [defaults] must be a table")
    if not isinstance(enforced, dict):
        fail(f"{where}: [enforced] must be a table")
    return defaults, enforced


def resolve_forge_config(
    root: Path,
    *,
    live: bool = False,
    environ: Mapping[str, str] | None = None,
) -> ActiveForgeConfig | None:
    """Resolve the active cached ``workshop-config`` for *root*, or None."""
    for target in candidate_targets(root, environ=environ):
        cache_dir = _resolve_target_cache_dir(target, environ=environ)
        if cache_dir is None:
            continue
        loaded = _load_raw_config_doc(target, cache_dir, root, live=live)
        if loaded is None:
            continue
        text, sha, pinned, source = loaded
        where = f"{target.repo_url}/{CONFIG_FILE} ({source})"
        defaults, enforced = _parse_config_document(text, where=where)
        return ActiveForgeConfig(
            forge_url=target.forge_url,
            qualifier=target.qualifier,
            owner=target.owner,
            repo_url=target.repo_url,
            sha=sha,
            pinned=pinned,
            source=source,
            defaults=defaults,
            enforced=enforced,
        )
    return None


def forge_config_stamp(
    root: Path,
    *,
    live: bool = False,
    environ: Mapping[str, str] | None = None,
) -> tuple[Any, ...]:
    """Cache-invalidation stamp for *root*'s active ``workshop-config``."""
    pin = None if live else read_forge_config_pin(root)
    pin_key = tuple(sorted(pin.items())) if pin else ()
    for target in candidate_targets(root, environ=environ):
        cache_dir = _resolve_target_cache_dir(target, environ=environ)
        if cache_dir is None:
            continue
        config_path = cache_dir / CONFIG_FILE
        if config_path.is_file():
            try:
                stat = config_path.stat()
                file_stamp: tuple[int, int] | None = (stat.st_mtime_ns, stat.st_size)
            except OSError:
                file_stamp = None
            return (target.forge_url, target.owner, pin_key, live, file_stamp)
    return (pin_key, live, None)


def _filter_section_for_repo(
    section: dict[str, Any],
    *,
    listed: frozenset[str] | None,
    judge_keys: bool,
    where: str,
) -> dict[str, Any]:
    """Drop tables for extensions this repository does not enable, then judge the rest.

    An organisation's ``workshop-config/config.toml`` may configure optional
    extensions (such as ``[defaults.cloudflare]`` or ``[enforced.ssh]``) that
    only a subset of repositories in the organisation install or list. Filter
    those tables out before judging so repositories without those extensions
    installed do not fail on unknown top-level tables, while repositories that
    *do* enable them still judge every key and type strictly.
    """
    if not section:
        return {}
    if listed is None:
        filtered = copy.deepcopy(section)
    else:
        scoped = declarations(listed)
        filtered = {
            key: copy.deepcopy(value)
            for key, value in section.items()
            if not isinstance(value, dict) or ("root", key) in scoped
        }
    if judge_keys and filtered:
        problems = judge(filtered, contract="root", where=where, listed=listed)
        if problems:
            fail(f"{where}:\n" + "\n".join(f"  {line}" for line in problems))
    return filtered


def _deep_merge(
    base: dict[str, Any],
    overlay: Mapping[str, Any],
    *,
    replace_top: frozenset[str] = frozenset(),
) -> dict[str, Any]:
    """Recursively merge *overlay* over *base*; lists and scalars replace."""
    merged = copy.deepcopy(base)
    for key, value in overlay.items():
        if (
            key not in replace_top
            and isinstance(value, dict)
            and value
            and isinstance(merged.get(key), dict)
        ):
            merged[key] = _deep_merge(merged[key], value)
        else:
            merged[key] = copy.deepcopy(value)
    return merged


def _flatten_leaf_paths(table: Mapping[str, Any], prefix: str = "") -> dict[str, Any]:
    """Flatten nested tables into dotted paths for provenance reporting."""
    found: dict[str, Any] = {}
    for key, value in table.items():
        path = f"{prefix}.{key}" if prefix else key
        if isinstance(value, dict) and value:
            found.update(_flatten_leaf_paths(value, path))
        else:
            found[path] = value
    return found


def merge_forge_config(
    repo_data: dict[str, Any],
    config: ActiveForgeConfig,
    *,
    listed: frozenset[str] | None,
    judge_keys: bool = True,
) -> tuple[dict[str, Any], tuple[ForgeConfigEntry, ...]]:
    """Merge ``[defaults]`` -> *repo_data* -> ``[enforced]`` and return provenance."""
    where_base = f"{config.repo_url}/{CONFIG_FILE}"
    defaults = _filter_section_for_repo(
        config.defaults,
        listed=listed,
        judge_keys=judge_keys,
        where=f"{where_base} [defaults]",
    )
    enforced = _filter_section_for_repo(
        config.enforced,
        listed=listed,
        judge_keys=judge_keys,
        where=f"{where_base} [enforced]",
    )
    with_defaults = _deep_merge(defaults, repo_data)
    merged = _deep_merge(with_defaults, enforced, replace_top=_REPLACE_TABLES)

    repo_flat = _flatten_leaf_paths(repo_data)
    defaults_flat = _flatten_leaf_paths(defaults)
    enforced_flat = _flatten_leaf_paths(enforced)

    entries: list[ForgeConfigEntry] = []
    for path, val in sorted(defaults_flat.items()):
        if path not in repo_flat and path not in enforced_flat:
            entries.append(
                ForgeConfigEntry(path=path, layer="defaults", value=val, committed=None)
            )
    for path, val in sorted(enforced_flat.items()):
        entries.append(
            ForgeConfigEntry(
                path=path,
                layer="enforced",
                value=val,
                committed=repo_flat.get(path),
            )
        )
    return merged, tuple(entries)


def active_forge_config(
    root: Path,
    *,
    live: bool = False,
    environ: Mapping[str, str] | None = None,
) -> ActiveForgeConfig | None:
    """The active ``workshop-config`` for *root* with effective provenance entries."""
    from livery.workshop._contract import load_contract
    from livery.workshop._contract_keys import listed_extensions

    found = resolve_forge_config(root, live=live, environ=environ)
    if found is None:
        return None
    contract_path = root / "workshop.toml"
    if not contract_path.is_file():
        return found
    raw_repo = load_contract(contract_path, raw=True)
    listed = listed_extensions(raw_repo)
    _, entries = merge_forge_config(raw_repo, found, listed=listed, judge_keys=False)
    return ActiveForgeConfig(
        forge_url=found.forge_url,
        qualifier=found.qualifier,
        owner=found.owner,
        repo_url=found.repo_url,
        sha=found.sha,
        pinned=found.pinned,
        source=found.source,
        defaults=found.defaults,
        enforced=found.enforced,
        entries=entries,
    )


def refresh_forge_config(
    root: Path,
    *,
    offline: bool = False,
    environ: Mapping[str, str] | None = None,
) -> dict[str, str] | None:
    """Fetch/update the local ``workshop-config`` cache for *root* and pin its SHA.

    Silent no-op when the forge hosts no ``workshop-config`` repository or when
    *root* has no git remote. Returns the pinned dict written to
    ``.workshop-rendered``, or None when absent. When a cached clone already
    has an ``origin`` remote and ``git fetch origin`` fails in online mode,
    refuses rather than silently re-pinning a stale SHA.
    """
    env = os.environ if environ is None else environ
    for target in candidate_targets(root, environ=env):
        cache_dir = repo_cache_dir(target.qualifier, target.owner)
        if not offline:
            clean_url = f"{target.repo_url}.git"
            token = (
                env.get(f"FORGE_TOKEN__{target.qualifier}", "").strip()
                or env.get("FORGE_TOKEN", "").strip()
            )
            git_env = git.auth_env(
                clean_url,
                token,
                base_env={**dict(env), "GIT_TERMINAL_PROMPT": "0"},
            )
            try:
                if (cache_dir / ".git").exists():
                    origin_check = git.call(
                        cache_dir, "remote", "get-url", "origin", env=git_env
                    )
                    existing_url = (
                        origin_check.stdout.strip() if origin_check.code == 0 else ""
                    )
                    if existing_url:
                        if "@" in urlsplit(existing_url).netloc:
                            git.call(
                                cache_dir,
                                "remote",
                                "set-url",
                                "origin",
                                clean_url,
                                env=git_env,
                            )
                        fetched = git.call(
                            cache_dir,
                            "fetch",
                            "origin",
                            env=git_env,
                        )
                        if fetched.code != 0:
                            detail = (fetched.stderr or fetched.stdout).strip()
                            suffix = f": {detail}" if detail else ""
                            fail(
                                f"workshop-config: git fetch from {target.repo_url}"
                                f" failed (exit {fetched.code}){suffix}"
                            )
                        git.call(
                            cache_dir,
                            "reset",
                            "--hard",
                            "FETCH_HEAD",
                            env=git_env,
                        )
                else:
                    cache_dir.parent.mkdir(parents=True, exist_ok=True)
                    cloned = git.call(
                        cache_dir.parent,
                        "clone",
                        "--depth=1",
                        clean_url,
                        str(cache_dir),
                        env=git_env,
                    )
                    if cloned.code != 0:
                        continue
            except (git.GitError, OSError):
                continue
        if (cache_dir / CONFIG_FILE).is_file():
            sha = _git_head_sha(cache_dir) or _content_sha(
                (cache_dir / CONFIG_FILE).read_text("utf-8")
            )
            pin = {
                "forge": target.forge_url,
                "owner": target.owner,
                "sha": sha,
            }
            write_forge_config_pin(root, pin)
            return pin
    return None
