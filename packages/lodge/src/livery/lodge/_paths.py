"""Directory layout, metadata (``lodge.toml``), and secret env files for lodges."""

from __future__ import annotations

import contextlib
import os
import re
import secrets
import sys
import tempfile
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlparse, urlsplit

from livery.footman import data_dir, fail

#: Supported execution modes for a lodge.
MODES: tuple[str, ...] = ("host", "docker")

#: Supported runner cache persistence modes for a lodge.
CACHE_MODES: tuple[str, ...] = ("persistent", "ephemeral")

#: Supported forge kinds for a lodge.
FORGES: tuple[str, ...] = ("gitea", "gitlab")

#: Default lodge name when none is supplied.
DEFAULT_LODGE = "dev"

#: Seeded administrator account created on every lodge.
ADMIN_USER = "livery-admin"

#: Default organisation / top-level group created on every lodge.
DEFAULT_ORG = "livery"

#: Shared cache subdirectories under ``lodge/cache/``.
CACHES: tuple[str, ...] = ("footman", "uv", "actcache")


def lodge_dir() -> Path:
    """Root data directory for ``livery-lodge`` under footman's data directory."""
    return data_dir() / "lodge"


def envs_dir() -> Path:
    """Directory holding one subdirectory per named lodge."""
    return lodge_dir() / "envs"


def cache_dir() -> Path:
    """Shared caches surviving individual lodge removal."""
    return lodge_dir() / "cache"


def host_qualifier(url: str) -> str:
    """Collision-free host-and-port suffix for ``FORGE_TOKEN__<QUALIFIER>``.

    Matches ``livery.workshop``'s host qualifier spelling: the URL's host
    (and port when spelled, with userinfo stripped) uppercased with ``_``
    escaped as ``__U``, ``-`` escaped as ``__H``, and remaining separators
    folded to ``_`` (for example ``http://localhost:51234`` ->
    ``LOCALHOST_51234``).
    """
    if not url:
        return ""
    parts = urlsplit(url)
    hostname = parts.hostname or ""
    if hostname:
        host_part = f"[{hostname}]" if ":" in hostname else hostname
        host = f"{host_part}:{parts.port}" if parts.port is not None else host_part
    else:
        host = parts.netloc
    if not host:
        return ""
    escaped = host.upper().replace("_", "__U").replace("-", "__H")
    return re.sub(r"[^A-Z0-9_]", "_", escaped)


def workshop_config_cache_dir(qualifier: str, owner: str) -> Path:
    """Local ``workshop-config`` cache directory read by ``livery-workshop``."""
    override = os.environ.get("WORKSHOP_CONFIG_CACHE_DIR", "").strip()
    root = Path(override) if override else data_dir() / "workshop-config"
    parts = [segment for segment in owner.strip("/").split("/") if segment]
    return root.joinpath(qualifier, *parts, "workshop-config")


def validate_name(name: str) -> str:
    """Validate a lodge name (alphanumeric + dashes, not starting with a dash)."""
    if not name or not all(ch.isalnum() or ch == "-" for ch in name) or name[0] == "-":
        fail(
            f"{name!r} is not a valid lodge name:"
            " use letters, digits, and dashes (not starting with a dash)"
        )
    return name


def _toml_value(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, (list, tuple)):
        items = ", ".join(_toml_value(item) for item in value)
        return f"[{items}]"
    escaped = str(value).replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def _write_private_text(path: Path, text: str) -> None:
    """Write *text* to *path* atomically with ``0o600`` permissions on POSIX."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, raw_tmp = tempfile.mkstemp(
        dir=str(path.parent),
        prefix=f".{path.name}.",
        suffix=".tmp",
    )
    tmp = Path(raw_tmp)
    try:
        if sys.platform != "win32":
            os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp.unlink()
        raise


@dataclass(frozen=True)
class Lodge:
    """One named lodge environment on disk.

    Attributes:
        name: Lodge name (matches its directory name under ``lodge/envs/``).
        directory: Path to ``<data_dir>/lodge/envs/<name>/``.
    """

    name: str
    directory: Path

    @property
    def meta_file(self) -> Path:
        """Non-secret metadata file (``lodge.toml``)."""
        return self.directory / "lodge.toml"

    @property
    def env_file(self) -> Path:
        """Private ``0o600`` credential file (``env``)."""
        return self.directory / "env"

    @property
    def toolroom_toml(self) -> Path:
        """Per-lodge standalone toolroom configuration (``toolroom.toml``)."""
        return self.directory / "toolroom.toml"

    @property
    def toolroom_lock(self) -> Path:
        """Per-lodge resolved toolroom lockfile (``toolroom.lock``)."""
        return self.directory / "toolroom.lock"

    @property
    def toolroom_dir(self) -> Path:
        """Per-lodge environment dir (``.toolroom``) backed by the shared cache."""
        return self.directory / ".toolroom"

    @property
    def deploys_dir(self) -> Path:
        """Local deploy sink directory (``deploys/``) served by the preview server."""
        return self.directory / "deploys"

    @property
    def preview_pid_file(self) -> Path:
        """PID file for the detached static preview server."""
        return self.directory / "preview.pid"

    @property
    def preview_log_file(self) -> Path:
        """Log file for the detached static preview server."""
        return self.directory / "preview.log"

    @property
    def gitea_dir(self) -> Path:
        """Gitea work directory (config, data, logs) for host mode."""
        return self.directory / "gitea"

    @property
    def app_ini(self) -> Path:
        """Gitea ``app.ini`` configuration path."""
        return self.gitea_dir / "custom" / "conf" / "app.ini"

    @property
    def runners_dir(self) -> Path:
        """Parent directory holding numbered runner subdirectories (``01/``, ...)."""
        return self.directory / "runners"

    def runner_dir(self, number: int) -> Path:
        """Working directory for runner *number* (1-based)."""
        return self.runners_dir / f"{number:02d}"

    def meta(self) -> dict[str, Any]:
        """Parsed ``lodge.toml`` metadata, or empty dict when absent."""
        if not self.meta_file.is_file():
            return {}
        try:
            data = tomllib.loads(self.meta_file.read_text("utf-8"))
        except (OSError, tomllib.TOMLDecodeError):
            return {}
        return data if isinstance(data, dict) else {}

    def write_meta(self, updates: dict[str, Any]) -> None:
        """Merge *updates* into ``lodge.toml`` and write it atomically."""
        current = self.meta()
        current.update(updates)
        self.directory.mkdir(parents=True, exist_ok=True)
        lines = [
            f"{key} = {_toml_value(value)}\n"
            for key, value in sorted(current.items())
            if value is not None
        ]
        self.meta_file.write_text("".join(lines), encoding="utf-8")

    def secrets(self) -> dict[str, str]:
        """Parsed ``KEY=VALUE`` pairs from the private ``env`` file."""
        if not self.env_file.is_file():
            return {}
        pairs: dict[str, str] = {}
        for line in self.env_file.read_text("utf-8").splitlines():
            if "=" in line and not line.startswith("#"):
                key, _, value = line.partition("=")
                pairs[key.strip()] = value.strip()
        return pairs

    def write_secrets(self, updates: dict[str, str]) -> None:
        """Merge *updates* into the ``0o600`` ``env`` file atomically."""
        pairs = self.secrets()
        pairs.update(updates)
        _write_private_text(
            self.env_file,
            "".join(f"{key}={value}\n" for key, value in sorted(pairs.items())),
        )

    @property
    def mode(self) -> str:
        """Execution mode (``host`` or ``docker``), empty before first ``up``."""
        return str(self.meta().get("mode", ""))

    @property
    def cache_mode(self) -> str:
        """Runner cache mode (``persistent`` or ``ephemeral``), default persistent."""
        raw = str(self.meta().get("cache", "")).strip()
        return raw if raw in CACHE_MODES else "persistent"

    @property
    def forge_kind(self) -> str:
        """Forge kind (``gitea`` or ``gitlab``), empty before first ``up``."""
        return str(self.meta().get("forge", ""))

    @property
    def url(self) -> str:
        """Forge HTTP base URL, empty before first ``up``."""
        return str(self.meta().get("url", ""))

    @property
    def port(self) -> int:
        """Primary HTTP port, 0 before first ``up``."""
        raw = self.meta().get("port", 0)
        return raw if isinstance(raw, int) and not isinstance(raw, bool) else 0

    @property
    def preview_port(self) -> int:
        """Static deploy preview HTTP port, 0 when unset."""
        raw = self.meta().get("preview_port", 0)
        return raw if isinstance(raw, int) and not isinstance(raw, bool) else 0

    @property
    def preview_url(self) -> str:
        """Static deploy preview base URL, or empty when unset."""
        return f"http://localhost:{self.preview_port}" if self.preview_port else ""

    @property
    def org(self) -> str:
        """Seeded organisation / group name."""
        return str(self.meta().get("org", DEFAULT_ORG))

    @property
    def token(self) -> str:
        """Admin API token from the private ``env`` file."""
        return self.secrets().get("FORGE_TOKEN", "")

    @property
    def admin_password(self) -> str:
        """Per-lodge admin web password from the private ``0o600`` ``env`` file."""
        return self.secrets().get("ADMIN_PASSWORD", "")

    def ensure_admin_password(self) -> str:
        """Return this lodge's admin password, generating one if absent."""
        existing = self.admin_password
        if existing:
            return existing
        generated = secrets.token_urlsafe(24)
        self.write_secrets({"ADMIN_PASSWORD": generated})
        return generated

    @property
    def runner_labels(self) -> tuple[str, ...]:
        """Registered runner labels recorded in ``lodge.toml``."""
        raw = self.meta().get("labels", ())
        return tuple(str(item) for item in raw) if isinstance(raw, list) else ()

    @property
    def checkout(self) -> Path | None:
        """Local checkout path recorded by ``lodge.create``, or None."""
        raw = str(self.meta().get("checkout", "")).strip()
        return Path(raw) if raw else None

    @property
    def repo(self) -> str:
        """Populated ``<owner>/<name>`` repository slug, or empty."""
        return str(self.meta().get("repo", "")).strip()

    @property
    def web_url(self) -> str:
        """Direct browser URL for this lodge (repository page when populated)."""
        base = self.url.rstrip("/")
        if not base:
            return ""
        return f"{base}/{self.repo}" if self.repo else base

    @property
    def exists(self) -> bool:
        """Whether this lodge has an active ``lodge.toml`` record."""
        return self.meta_file.is_file()


def web_login(target: Lodge) -> tuple[str, str]:
    """Return ``(username, password)`` for signing into *target*'s web UI."""
    user = "root" if target.forge_kind == "gitlab" else ADMIN_USER
    return user, target.admin_password


def _git_origin_url(start: Path) -> str:
    """Read ``remote.origin.url`` from the nearest enclosing git repo, if any."""
    current = start.expanduser().resolve()
    for candidate in (current, *current.parents):
        dot_git = candidate / ".git"
        git_dir: Path | None = None
        if dot_git.is_dir():
            git_dir = dot_git
        elif dot_git.is_file():
            try:
                text = dot_git.read_text("utf-8", errors="replace").strip()
            except OSError:
                continue
            if text.lower().startswith("gitdir:"):
                raw_target = Path(text.split(":", 1)[1].strip())
                resolved = (
                    raw_target if raw_target.is_absolute() else (candidate / raw_target)
                )
                commondir = resolved / "commondir"
                if commondir.is_file():
                    try:
                        rel = commondir.read_text("utf-8", errors="replace").strip()
                    except OSError:
                        git_dir = resolved
                    else:
                        common = Path(rel)
                        git_dir = (
                            common
                            if common.is_absolute()
                            else (resolved / common).resolve()
                        )
                else:
                    git_dir = resolved
        if git_dir is None:
            continue
        config_file = git_dir / "config"
        if not config_file.is_file():
            return ""
        try:
            lines = config_file.read_text("utf-8", errors="replace").splitlines()
        except OSError:
            return ""
        in_origin = False
        for raw_line in lines:
            stripped = raw_line.strip()
            if stripped.startswith("[") and stripped.endswith("]"):
                in_origin = stripped == '[remote "origin"]'
                continue
            if in_origin and "=" in stripped:
                key, _, val = stripped.partition("=")
                if key.strip().lower() == "url":
                    return val.strip()
        return ""
    return ""


def lodge_for_directory(cwd: Path | None = None) -> Lodge | None:
    """Infer the lodge associated with *cwd* (via checkout path or ``origin`` URL)."""
    here = (cwd or Path.cwd()).expanduser().resolve()
    known = lodges()
    if not known:
        return None
    for item in known:
        checkout = item.checkout
        if checkout is not None:
            try:
                if here.is_relative_to(checkout.expanduser().resolve()):
                    return item
            except OSError:
                continue
    origin = _git_origin_url(here)
    if origin:
        origin_parsed = urlparse(origin)
        origin_host = (origin_parsed.scheme.lower(), origin_parsed.netloc.lower())
        if origin_host[0] and origin_host[1]:
            for item in known:
                if not item.url:
                    continue
                item_parsed = urlparse(item.url)
                if (
                    item_parsed.scheme.lower(),
                    item_parsed.netloc.lower(),
                ) == origin_host:
                    return item
    return None


def resolve_lodge_name(name: str = "", *, cwd: Path | None = None) -> str:
    """Resolve *name*, inferring from *cwd* when omitted and falling back to ``dev``."""
    cleaned = name.strip()
    if cleaned:
        return cleaned
    inferred = lodge_for_directory(cwd)
    return inferred.name if inferred is not None else DEFAULT_LODGE


def lodge(name: str) -> Lodge:
    """Return the `Lodge` record for *name* after validating the name."""
    validate_name(name)
    return Lodge(name=name, directory=envs_dir() / name)


def lodges() -> tuple[Lodge, ...]:
    """Return every lodge recorded under ``lodge/envs/``, sorted by name."""
    root = envs_dir()
    if not root.is_dir():
        return ()
    return tuple(
        Lodge(name=child.name, directory=child)
        for child in sorted(root.iterdir())
        if child.is_dir() and (child / "lodge.toml").is_file()
    )
