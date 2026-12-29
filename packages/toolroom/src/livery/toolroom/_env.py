"""Env: lightweight per-project or named environments over the shared store.

An environment is a small directory holding:

- ``bin/``: links or Windows trampolines to every `link`-mode tool's
  executables under the machine-wide [livery.toolroom.Home][], plus
  ``.links.json`` tracking which entries belong to the store.
- ``receipts/``: one JSON receipt per provisioned tool recording its
  version, host, deployment digest, PATH entries, environment variables,
  entry points, and optional `allow-host` file stat stamp.
- ``toolroom.json``: metadata linking the environment to its lockfile and
  configuration.
- ``stubs.json``: freshness receipt for generated tool stubs when enabled.

Removing an environment deletes its links, receipts, and metadata; cached
versions under `Home.tools` stay intact for every other environment on the
machine. Both the standalone ``toolroom`` CLI and workshop checkouts
provision tools through [livery.toolroom.Env][] at ``.toolroom/``.
"""

from __future__ import annotations

import json
import shlex
import shutil
import sys
from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from livery.strongroom import Source
from livery.toolroom._catalogue import (
    Catalogue,
    CatalogueError,
    installer_of,
    runtime_of,
)
from livery.toolroom._engine import (
    Ensured,
    Progress,
    StoreError,
    SupplyRequest,
    _system_deployment,
    find_in_env_bin,
    silent,
)
from livery.toolroom._home import Home
from livery.toolroom._lock import LOCK_FILE, Lock
from livery.toolroom._record import (
    DOWNLOAD_KINDS,
    MODES,
    RUNTIMES,
    Deployment,
    default_mode,
    version_key,
)
from livery.toolroom._requirement import Constraint, Requirement

DEFAULT_ENV_DIR = ".toolroom"
"""Default project environment directory name, beside ``.venv/``."""

LEGACY_ENV_DIR = ".toolenv"
"""Legacy project environment directory name removed on migration."""

RECEIPT_SCHEMA = 1
"""A receipt's shape. Bumped when a reader must know."""

ENV_META = "toolroom.json"
"""Metadata file inside an environment linking it to its lock and config."""

LEGACY_ENV_META = "toolenv.json"
"""Legacy metadata filename migrated to `ENV_META` on write and removed on cleanup."""

ENV_SCHEMA = 1
"""The environment metadata file's shape."""

STUBS_META = "stubs.json"
"""Stub freshness receipt filename stored inside an environment."""


class EnvError(Exception):
    """An environment operation that cannot proceed; the message names why."""


def _exe(name: str) -> str:
    """*name* as this platform spells an executable."""
    return f"{name}.exe" if sys.platform == "win32" else name


@dataclass(frozen=True)
class ToolReceipt:
    """What an environment provisioned for one tool, as its receipt file records it.

    Attributes:
        tool: The tool's name.
        version: The exact version provisioned, the lock's.
        host: The host key it was provisioned for, this machine's.
        kind: The installer kind.
        mode: How it reached PATH, one of [livery.toolroom.MODES][].
        deployment: The digest of the deployment installed; empty for a
            delegated kind, whose installer resolves the host.
        tool_dir: Where the tool is, under the machine's store home.
        paths: The absolute directories the tool puts on PATH in `path`
            mode; empty otherwise.
        env: The variables the tool sets, resolved against its directory.
        entry_points: The executables' names the tool puts on PATH:
            linked into the environment's bin directory in `link` mode,
            found on `paths` in `path` mode; empty in `none` mode.
        source: ``store`` for a tool the store supplied, ``host`` for a
            copy already on the machine that served under the allowance,
            or ``env`` for a copy resolved from the workspace's language
            environment.
        answered: The version the host or env copy printed when probed;
            empty for a store install.
        stamp: The host or env copy's identity when it served: its
            ``path``, ``size``, and ``mtime``, so a refresh that finds
            the same file probes nothing; empty for a store install.
    """

    tool: str
    version: str
    host: str
    kind: str
    mode: str
    deployment: str = ""
    tool_dir: str = ""
    paths: tuple[str, ...] = ()
    env: dict[str, str] = field(default_factory=dict)
    entry_points: tuple[str, ...] = ()
    source: str = "store"
    answered: str = ""
    stamp: dict[str, str] = field(default_factory=dict)

    def to_json(self) -> dict[str, Any]:
        """The receipt as a JSON object."""
        return {
            "schema": RECEIPT_SCHEMA,
            "tool": self.tool,
            "version": self.version,
            "host": self.host,
            "kind": self.kind,
            "mode": self.mode,
            "deployment": self.deployment,
            "tool_dir": self.tool_dir,
            "paths": list(self.paths),
            "env": dict(self.env),
            "entry_points": list(self.entry_points),
            "source": self.source,
            "answered": self.answered,
            "stamp": dict(self.stamp),
        }

    def save(self, path: Path) -> None:
        """Write the receipt to *path*, preserving mtime when content matches."""
        text = json.dumps(self.to_json(), indent=2) + "\n"
        if path.is_file() and path.read_text(encoding="utf-8") == text:
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    @classmethod
    def load(cls, path: Path) -> ToolReceipt:
        """The receipt at *path*.

        Raises:
            ValueError: for a file that is not a receipt of this schema,
                naming the file.
        """
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as error:
            raise ValueError(f"{path}: not a receipt ({error})") from None
        if not isinstance(data, dict) or data.get("schema") != RECEIPT_SCHEMA:
            raise ValueError(f"{path}: not a receipt of schema {RECEIPT_SCHEMA}")
        try:
            return cls(
                str(data["tool"]),
                str(data["version"]),
                str(data["host"]),
                str(data["kind"]),
                str(data["mode"]),
                str(data.get("deployment", "")),
                str(data.get("tool_dir", "")),
                tuple(str(p) for p in data.get("paths", [])),
                {str(k): str(v) for k, v in data.get("env", {}).items()},
                tuple(str(e) for e in data.get("entry_points", [])),
                str(data.get("source", "store")),
                str(data.get("answered", "")),
                {str(k): str(v) for k, v in data.get("stamp", {}).items()},
            )
        except (KeyError, TypeError, AttributeError) as error:
            raise ValueError(f"{path}: not a receipt ({error})") from None


@dataclass(frozen=True)
class Materialised:
    """What one provisioning pass did to one tool.

    Attributes:
        receipt: The receipt written, or `None` when the tool could not
            be supplied and *strict* was off.
        installed: Whether the store installed it on this call.
        failure: Why the tool could not be supplied; empty when it was.
        note: Extra status note (for example why a host copy was passed
            over for the store's version); empty otherwise.
    """

    receipt: ToolReceipt | None
    installed: bool
    failure: str = ""
    note: str = ""


def mode_of(
    modes: Mapping[str, str] | None,
    name: str,
    kind: str,
    declared: str = "",
    *,
    paths: tuple[str, ...] = (),
    where: str = "[toolroom] modes",
) -> str:
    """The mode *name* materialises in: explicit override, record's, or kind's.

    Raises:
        EnvError: when the resolved mode is not one of `MODES`.
    """
    chosen = (modes or {}).get(name, declared) or default_mode(kind, paths)
    if chosen not in MODES:
        raise EnvError(
            f"{where} names {chosen!r} for {name}; the modes are {', '.join(MODES)}"
        )
    return str(chosen)


def _entry_point_runs(
    name: str, receipt: ToolReceipt, extra_bins: tuple[Path, ...]
) -> bool:
    """Whether *name* runs from the receipt's paths, *extra_bins*, or PATH."""
    names = (
        (name, f"{name}.exe", f"{name}.cmd")
        if sys.platform == "win32" and not Path(name).suffix
        else (name,)
    )
    directories = (*map(Path, receipt.paths), *extra_bins)
    return any(
        (directory / candidate).is_file()
        for directory in directories
        for candidate in names
    ) or bool(shutil.which(name))


def receipt_gap(
    tool: str,
    receipt: ToolReceipt,
    extra_bin: Path | Iterable[Path] | None = None,
) -> str:
    """Why what *receipt* claims does not hold on disk; empty when it does."""
    if extra_bin is None:
        bins: tuple[Path, ...] = ()
    elif isinstance(extra_bin, Path):
        bins = (extra_bin,)
    else:
        bins = tuple(extra_bin)
    if receipt.source == "env":
        if not receipt.tool_dir or not Path(receipt.tool_dir).is_dir():
            return (
                f"MISSING (env directory {receipt.tool_dir or '(unset)'} is not there)"
            )
        stamped = receipt.stamp.get("path", "")
        if stamped:
            if not Path(stamped).is_file():
                return f"MISSING (env binary {stamped} is not there)"
        elif find_in_env_bin(Path(receipt.tool_dir), tool) is None:
            return f"MISSING ({tool} is not in {receipt.tool_dir})"
        return ""
    for spelled in receipt.paths:
        if not Path(spelled).is_dir():
            return f"MISSING (the receipt's path {spelled} is not there)"
    for name in receipt.entry_points:
        if not _entry_point_runs(name, receipt, bins):
            return f"MISSING (the receipt names {name}, which does not run)"
    for key, value in sorted(receipt.env.items()):
        named = Path(value)
        if named.is_absolute() and not named.exists():
            return f"MISSING ({key} names {value}, which is not there)"
    claims_nothing = not (receipt.paths or receipt.entry_points or receipt.env)
    if claims_nothing and not (
        shutil.which(tool) or any((directory / tool).is_file() for directory in bins)
    ):
        return "MISSING (verified on the host, and not on PATH now)"
    return ""


def _stamp(found: Path) -> dict[str, str]:
    """The identity of *found* compared before probing; empty if gone."""
    try:
        info = found.stat()
    except OSError:
        return {}
    return {
        "path": str(found),
        "size": str(info.st_size),
        "mtime": str(info.st_mtime_ns),
    }


def _runtimes_first(
    wanted: tuple[str, ...], lock: Lock, catalogue: Catalogue
) -> tuple[str, ...]:
    """*wanted* with each runtime and installer ahead of the tools that use it."""
    needed: list[str] = []
    for name in wanted:
        listed = catalogue.listed(name)
        for dep in (runtime_of(listed), installer_of(listed)):
            if dep and dep not in needed:
                needed.append(dep)
    if not needed:
        return wanted
    rest = tuple(name for name in wanted if name not in needed)
    return (*(dep for dep in needed if dep in lock.tools), *rest)


def _ps_quote(value: str) -> str:
    """Single-quote *value* for PowerShell."""
    return "'" + value.replace("'", "''") + "'"


def _posix_path_entry(entry: str) -> str:
    r"""Convert a Windows drive path ``C:\foo`` to MSYS ``/c/foo`` for POSIX PATH."""
    if (
        len(entry) >= 3
        and entry[0].isalpha()
        and entry[1] == ":"
        and entry[2] in ("\\", "/")
    ):
        rest = entry[2:].replace("\\", "/")
        return f"/{entry[0].lower()}{rest}"
    if len(entry) == 2 and entry[0].isalpha() and entry[1] == ":":
        return f"/{entry[0].lower()}"
    return entry


@dataclass(frozen=True)
class Env:
    """A tool environment at *directory*, backed by the machine's shared store.

    Attributes:
        directory: Root directory of the environment (for example
            ``<project>/.toolroom`` or ``<home>/envs/<name>``).
    """

    directory: Path

    @classmethod
    def for_project(cls, root: Path) -> Env:
        """The default project environment under *root*: ``<root>/.toolroom``."""
        return cls(root / DEFAULT_ENV_DIR)

    @classmethod
    def named(cls, home: Home, name: str) -> Env:
        """A named environment under *home*'s ``envs/`` directory."""
        return cls(home.env_dir(name))

    @property
    def bin_dir(self) -> Path:
        """Directory holding linked executables and Windows trampolines."""
        return self.directory / "bin"

    @property
    def receipts_dir(self) -> Path:
        """Directory holding one JSON receipt per provisioned tool."""
        return self.directory / "receipts"

    @property
    def meta_path(self) -> Path:
        """Metadata file recording the lock and config paths for this environment."""
        return self.directory / ENV_META

    @property
    def stubs_meta_path(self) -> Path:
        """Stub freshness receipt path inside this environment."""
        return self.directory / STUBS_META

    def receipts(self) -> dict[str, ToolReceipt]:
        """Every receipt currently recorded in this environment, keyed by tool name.

        Raises:
            ValueError: when a receipt file is malformed, naming it.
        """
        if not self.receipts_dir.is_dir():
            return {}
        found: dict[str, ToolReceipt] = {}
        for path in sorted(self.receipts_dir.glob("*.json")):
            receipt = ToolReceipt.load(path)
            found[receipt.tool] = receipt
        return found

    def metadata(self) -> dict[str, str]:
        """Metadata recorded in ``toolroom.json`` (or legacy ``toolenv.json``)."""
        path = self.meta_path
        if not path.is_file():
            legacy = self.directory / LEGACY_ENV_META
            if not legacy.is_file():
                return {}
            path = legacy
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        if not isinstance(raw, dict) or raw.get("schema") != ENV_SCHEMA:
            return {}
        return {
            str(k): v for k, v in raw.items() if k != "schema" and isinstance(v, str)
        }

    def _fresh_host_receipt(
        self,
        name: str,
        min_version: str = "",
        constraints: tuple[Constraint, ...] = (),
    ) -> ToolReceipt | None:
        """*name*'s receipt when a host copy served and the same file still stands."""
        path = self.receipts_dir / f"{name}.json"
        if not path.is_file():
            return None
        try:
            receipt = ToolReceipt.load(path)
        except ValueError:
            return None
        if receipt.source != "host" or not receipt.stamp.get("path"):
            return None
        if _stamp(Path(receipt.stamp["path"])) != receipt.stamp:
            return None
        if min_version and (
            not receipt.answered
            or not Constraint(">=", min_version).satisfied_by(receipt.answered)
        ):
            return None
        if constraints and any(
            not c.satisfied_by(receipt.answered) for c in constraints
        ):
            return None
        return receipt

    def _fresh_env_receipt(
        self,
        name: str,
        expected_version: str,
        env_bin: Path | None,
        min_version: str,
        constraints: tuple[Constraint, ...] = (),
    ) -> ToolReceipt | None:
        """*name*'s receipt when an env copy served and still matches on disk."""
        if env_bin is None:
            return None
        path = self.receipts_dir / f"{name}.json"
        if not path.is_file():
            return None
        try:
            receipt = ToolReceipt.load(path)
        except ValueError:
            return None
        if receipt.source != "env" or not receipt.stamp.get("path"):
            return None
        stamped = Path(receipt.stamp["path"])
        if stamped.parent != env_bin or receipt.version != expected_version:
            return None
        if _stamp(stamped) != receipt.stamp:
            return None
        if min_version and (
            not receipt.answered
            or not Constraint(">=", min_version).satisfied_by(receipt.answered)
        ):
            return None
        if constraints and any(
            not c.satisfied_by(receipt.answered) for c in constraints
        ):
            return None
        return receipt

    def emission(self) -> tuple[tuple[str, ...], dict[str, str]]:
        """PATH entries and environment variables this environment contributes.

        ``bin_dir`` leads when any receipt is in `link` mode, followed
        by each `path` receipt's directories in tool order, and each
        receipt's environment variables (later receipts winning).
        """
        held = self.receipts()
        paths: list[str] = []
        env: dict[str, str] = {}
        if any(receipt.mode == "link" for receipt in held.values()):
            paths.append(str(self.bin_dir))
        for receipt in held.values():
            for entry in receipt.paths:
                if entry not in paths:
                    paths.append(entry)
            env.update(receipt.env)
        return tuple(paths), env

    def emit(self, shell: Literal["posix", "windows"] = "posix") -> str:
        """Render shell commands that activate this environment on *shell*."""
        paths, env = self.emission()
        lines: list[str] = []
        if shell == "posix":
            if paths:
                joined = ":".join(_posix_path_entry(p) for p in paths)
                lines.append(f'export PATH={shlex.quote(joined)}:"$PATH"')
            for key, value in sorted(env.items()):
                lines.append(f"export {key}={shlex.quote(value)}")
        else:
            if paths:
                joined = ";".join(paths)
                lines.append(f'$env:PATH = {_ps_quote(joined)} + ";" + $env:PATH')
            for key, value in sorted(env.items()):
                lines.append(f"$env:{key} = {_ps_quote(value)}")
        return "\n".join(lines) + ("\n" if lines else "")

    def create(
        self,
        lock: Lock,
        catalogue: Catalogue,
        *,
        home: Home,
        sources: Iterable[Source] = (),
        offline: bool = False,
        strict: bool = True,
        modes: Mapping[str, str] | None = None,
        modes_where: str = "[toolroom] modes",
        floors: Mapping[str, tuple[str, str]] | None = None,
        requirements: Iterable[Requirement] = (),
        names: tuple[str, ...] = (),
        lock_path: Path | None = None,
        config_path: Path | None = None,
        env_bin: Path | None = None,
        host: str = "",
        host_glibc: str | None = None,
        progress: Progress = silent,
    ) -> tuple[Materialised, ...]:
        """Provision *lock* into this env, writing links, receipts, and metadata.

        Idempotent: repeated calls reuse already-cached store views,
        unchanged `allow-host` file stat stamps, and matching receipt
        files without rewriting them. When *names* is empty (full
        bundle), receipts for tools no longer in *lock* are pruned.

        Raises:
            EnvError: when a requested tool is absent from *lock* or
                not locked for this host, when a mode override is
                invalid, or when a required tool cannot be supplied
                under ``strict=True``.
        """
        import livery.toolroom as _env

        store = _env.Store(
            home,
            host=host,
            sources=tuple(sources),
            offline=offline,
            progress=progress,
        )
        host = store.host
        here = lock.on_host(host)
        wanted = names or here
        for name in wanted:
            if name not in lock.tools:
                raise EnvError(
                    f"{name} is not in {LOCK_FILE}; the lock holds"
                    f" {', '.join(sorted(lock.tools)) or 'nothing'}"
                )
            if name not in here:
                raise EnvError(
                    f"{name} is locked for {', '.join(lock.tools[name].on)} and not"
                    f" for this host ({host}); the sites require it there alone"
                )

        floor_map = floors or {}
        req_constraints: dict[str, list[Constraint]] = {}
        constraint_sites: dict[str, list[str]] = {}
        for req in requirements:
            if req.constraints and req.on((host,)):
                req_constraints.setdefault(req.name, []).extend(req.constraints)
                if req.site:
                    constraint_sites.setdefault(req.name, []).append(
                        f"{req} ({req.site})"
                    )
        done_by_name: dict[str, Materialised] = {}
        linked: list[tuple[ToolReceipt, Ensured]] = []
        wanted = _runtimes_first(wanted, lock, catalogue)
        tool_exes: dict[str, Path] = {}
        requests: list[SupplyRequest] = []
        pending_meta: dict[str, tuple[str, str, Deployment | None, str]] = {}
        exclude_bins = (self.bin_dir,)

        for name in wanted:
            locked = lock.tools[name]
            listed = catalogue.listed(name)
            tool_constraints = tuple(dict.fromkeys(req_constraints.get(name, ())))
            floor, site = listed.min_version, ""
            asked = (
                floor_map.get(name) if (listed.kind == "system" or locked.env) else None
            )
            if asked is not None and (
                not floor or version_key(asked[0]) > version_key(floor)
            ):
                floor, site = asked
            note = ""
            if locked.env:
                fresh_env = self._fresh_env_receipt(
                    name, locked.version, env_bin, floor, tool_constraints
                )
                if fresh_env is not None:
                    done_by_name[name] = Materialised(fresh_env, False)
                    continue
                pending_meta[name] = (floor, site, None, "")
                requests.append(
                    SupplyRequest(
                        name,
                        "env",
                        locked.version,
                        None,
                        package=listed.package,
                        min_version=floor,
                        env_bin=env_bin,
                        constraints=tool_constraints,
                    )
                )
                continue
            if locked.allow_host:
                asked = floor_map.get(name)
                host_floor = asked[0] if asked is not None else listed.min_version
                fresh = self._fresh_host_receipt(
                    name, min_version=host_floor, constraints=tool_constraints
                )
                if fresh is not None:
                    if name in RUNTIMES or name == "uv":
                        tool_exes[name] = Path(fresh.stamp["path"])
                    if fresh.mode == "link" and fresh.entry_points:
                        linked.append(
                            (
                                fresh,
                                Ensured(
                                    name,
                                    fresh.version,
                                    False,
                                    Path(fresh.tool_dir),
                                    _system_deployment(fresh.entry_points),
                                    None,
                                    fresh.answered,
                                ),
                            )
                        )
                    done_by_name[name] = Materialised(fresh, False)
                    continue
                declared_entries: tuple[str, ...] = ()
                if listed.kind in DOWNLOAD_KINDS:
                    try:
                        dep_info = catalogue.deployment(name, locked.version, host)
                        declared_entries = dep_info.entry_points
                    except CatalogueError:
                        declared_entries = ()
                try:
                    served = store.supply(
                        name,
                        "system",
                        locked.version,
                        None,
                        package=listed.package,
                        min_version=host_floor,
                        constraints=tool_constraints,
                        version_args=listed.version_args,
                        exclude_path_dirs=exclude_bins,
                        entry_points=declared_entries,
                    )
                except StoreError as error:
                    note = f"{error}; the store's {locked.version} serves"
                else:
                    found_name = (
                        served.deployment.entry_points[0]
                        if served.deployment.entry_points
                        else _exe(name)
                    )
                    found = served.tool_dir / found_name
                    if name in RUNTIMES or name == "uv":
                        tool_exes[name] = found
                    host_mode = mode_of(
                        modes,
                        name,
                        "system",
                        "",
                        where=modes_where,
                    )
                    host_paths = (str(served.tool_dir),) if host_mode == "path" else ()
                    host_entries = (
                        (found_name,) if host_mode in ("link", "path") else ()
                    )
                    receipt = ToolReceipt(
                        name,
                        locked.version,
                        host,
                        listed.kind,
                        host_mode,
                        tool_dir=str(served.tool_dir),
                        paths=host_paths,
                        entry_points=host_entries,
                        source="host",
                        answered=served.answered,
                        stamp=_stamp(found),
                    )
                    if host_mode == "link":
                        linked.append((receipt, served))
                    done_by_name[name] = Materialised(receipt, False)
                    continue
            deployment: Deployment | None = None
            if listed.kind in DOWNLOAD_KINDS:
                try:
                    deployment = catalogue.deployment(name, locked.version, host)
                except CatalogueError as error:
                    reason = f"{name} {locked.version}: not locked for {host}: {error}"
                    if strict and not locked.optional:
                        raise EnvError(reason) from None
                    done_by_name[name] = Materialised(None, False, reason)
                    continue
                expected = locked.hosts.get(host)
                actual = deployment.digest()
                if expected is None:
                    reason = (
                        f"{name} {locked.version}: {LOCK_FILE} pins no deployment"
                        f" digest for {host}; run `fm toolroom.lock` or"
                        " `toolroom lock`"
                    )
                    if strict and not locked.optional:
                        raise EnvError(reason)
                    done_by_name[name] = Materialised(None, False, reason)
                    continue
                if actual != expected:
                    reason = (
                        f"{name} {locked.version}: catalogue deployment for {host}"
                        f" is {actual}, but {LOCK_FILE} pins {expected}; refused"
                        " (run `fm toolroom.lock` or `toolroom lock` to update"
                        " the pin)"
                    )
                    if strict:
                        raise EnvError(reason)
                    done_by_name[name] = Materialised(None, False, reason)
                    continue
                if host in ("linux-x64", "linux-arm64") and deployment.min_glibc:
                    from livery.toolroom._record import glibc_version, version_tuple

                    detected_glibc = (
                        glibc_version() if host_glibc is None else host_glibc
                    )
                    if detected_glibc:
                        req_t = version_tuple(deployment.min_glibc)
                        det_t = version_tuple(detected_glibc)
                        width = max(len(req_t), len(det_t))
                        det_pad = (*det_t, *(0,) * (width - len(det_t)))
                        req_pad = (*req_t, *(0,) * (width - len(req_t)))
                        if det_pad < req_pad:
                            reason = (
                                f"{name} {locked.version}: {host} deployment requires"
                                f" glibc >= {deployment.min_glibc}, but this host"
                                f" has glibc {detected_glibc}"
                            )
                            if strict and not locked.optional:
                                raise EnvError(reason)
                            done_by_name[name] = Materialised(None, False, reason)
                            continue
            pending_meta[name] = (floor, site, deployment, note)
            graph_file = (
                home.materialize_graph(locked.graph)
                if locked.graph is not None
                else None
            )
            requests.append(
                SupplyRequest(
                    name,
                    listed.kind,
                    locked.version,
                    deployment,
                    package=listed.package,
                    min_version=floor,
                    runtime=listed.runtime,
                    runtime_exe=tool_exes.get(runtime_of(listed)),
                    installer_exe=tool_exes.get(installer_of(listed)),
                    graph=graph_file,
                    constraints=tool_constraints,
                    version_args=listed.version_args,
                    exclude_path_dirs=exclude_bins,
                )
            )

        supplied = {result.name: result for result in store.supply_many(requests)}
        done: list[Materialised] = []
        for name in wanted:
            already = done_by_name.get(name)
            if already is not None:
                done.append(already)
                continue
            locked = lock.tools[name]
            listed = catalogue.listed(name)
            floor, site, deployment, note = pending_meta[name]
            outcome = supplied[name]
            if outcome.ensured is None:
                reason = outcome.error
                if site and f"floor {floor}" in reason:
                    reason = f"{reason}; {site} requires {name}>={floor}"
                elif "does not satisfy" in reason and (
                    csites := constraint_sites.get(name)
                ):
                    reason = f"{reason}; required by {', '.join(dict.fromkeys(csites))}"
                if strict and not locked.optional:
                    raise EnvError(reason)
                done.append(Materialised(None, False, reason))
                continue
            ensured = outcome.ensured
            if locked.env:
                found_exe = ensured.tool_dir / ensured.deployment.entry_points[0]
                receipt = ToolReceipt(
                    name,
                    ensured.version,
                    host,
                    "env",
                    "none",
                    tool_dir=str(ensured.tool_dir),
                    source="env",
                    answered=ensured.answered,
                    stamp=_stamp(found_exe),
                )
                done.append(Materialised(receipt, False, note=note))
                continue
            mode = mode_of(
                modes,
                name,
                listed.kind,
                listed.mode,
                paths=deployment.paths if deployment is not None else (),
                where=modes_where,
            )
            entry_points = (
                tuple(Path(entry).name for entry in ensured.deployment.entry_points)
                if mode in ("link", "path")
                else ()
            )
            recorded_deployment = (
                str(deployment.digest())
                if deployment is not None
                else (str(locked.graph.digest) if locked.graph is not None else "")
            )
            receipt = ToolReceipt(
                name,
                locked.version,
                host,
                listed.kind,
                mode,
                recorded_deployment,
                str(ensured.tool_dir),
                tuple(str(p) for p in ensured.paths) if mode == "path" else (),
                ensured.env,
                entry_points,
                answered=ensured.answered,
            )
            if mode == "link":
                linked.append((receipt, ensured))
            done.append(Materialised(receipt, ensured.installed, note=note))

        if linked or self.bin_dir.is_dir():
            store.link([ensured for _, ensured in linked], self.bin_dir)
        self.receipts_dir.mkdir(parents=True, exist_ok=True)
        for made in done:
            if made.receipt is None:
                continue
            made.receipt.save(self.receipts_dir / f"{made.receipt.tool}.json")
        if not names:
            for stale in self.receipts_dir.glob("*.json"):
                if stale.stem not in here:
                    stale.unlink()
        self._write_meta(host=host, lock_path=lock_path, config_path=config_path)
        if self.directory.name == DEFAULT_ENV_DIR:
            legacy_dir = self.directory.parent / LEGACY_ENV_DIR
            if legacy_dir.is_dir():
                Env(legacy_dir).remove()
        return tuple(done)

    refresh = create

    def _write_meta(
        self,
        *,
        host: str,
        lock_path: Path | None,
        config_path: Path | None,
    ) -> None:
        meta: dict[str, Any] = {"schema": ENV_SCHEMA, "host": host}
        if lock_path is not None:
            meta["lock"] = str(lock_path.resolve())
        if config_path is not None:
            meta["config"] = str(config_path.resolve())
        text = json.dumps(meta, indent=2) + "\n"
        if (
            not self.meta_path.is_file()
            or self.meta_path.read_text(encoding="utf-8") != text
        ):
            self.directory.mkdir(parents=True, exist_ok=True)
            self.meta_path.write_text(text, encoding="utf-8")
        legacy_meta = self.directory / LEGACY_ENV_META
        if legacy_meta.is_file():
            legacy_meta.unlink()

    def check(
        self,
        lock: Lock,
        *,
        host: str = "",
        required: Collection[str] = (),
        extra_bin: Path | None = None,
    ) -> dict[str, str]:
        """Verify receipts against *lock* and disk; empty value means healthy.

        Checks every tool in *required* (or ``lock.on_host(host)`` when
        *required* is empty): missing receipt, version mismatch,
        deployment digest drift, and on-disk `receipt_gap`.
        """
        from livery.toolroom._record import host_key

        target_host = host or host_key()
        names = tuple(required) if required else lock.on_host(target_host)
        held = self.receipts()
        results: dict[str, str] = {}
        for name in names:
            if name not in lock.tools:
                results[name] = f"not locked in {LOCK_FILE}"
                continue
            locked = lock.tools[name]
            receipt = held.get(name)
            if receipt is None:
                results[name] = f"no receipt for {locked.version}"
                continue
            if locked.env and receipt.source != "env":
                results[name] = f"receipt is from {receipt.source}, lock requires env"
                continue
            if not locked.env and receipt.source == "env":
                results[name] = "receipt is from env, lock requires store"
                continue
            if receipt.version != locked.version:
                results[name] = f"receipt {receipt.version}, lock {locked.version}"
                continue
            if (
                receipt.source == "env"
                and receipt.stamp.get("path")
                and Path(receipt.stamp["path"]).is_file()
                and _stamp(Path(receipt.stamp["path"])) != receipt.stamp
            ):
                results[name] = "env binary changed since receipt was written"
                continue
            if receipt.source not in ("host", "env"):
                expected = locked.hosts.get(receipt.host)
                if expected is not None and str(expected) != receipt.deployment:
                    rec_disp = (
                        f"{receipt.deployment[:19]}..."
                        if receipt.deployment
                        else "none"
                    )
                    results[name] = (
                        f"DRIFT: the deployment of {locked.version} on"
                        f" {receipt.host} disagrees with {LOCK_FILE}"
                        f" (receipt {rec_disp}, lock {str(expected)[:19]}...)"
                    )
                    continue
                if (
                    locked.graph is not None
                    and str(locked.graph.digest) != receipt.deployment
                ):
                    rec_disp = (
                        f"{receipt.deployment[:19]}..."
                        if receipt.deployment
                        else "none"
                    )
                    results[name] = (
                        f"DRIFT: the graph of {locked.version} on"
                        f" {receipt.host} disagrees with {LOCK_FILE}"
                        f" (receipt {rec_disp},"
                        f" lock {str(locked.graph.digest)[:19]}...)"
                    )
                    continue
            if receipt.tool_dir and not Path(receipt.tool_dir).is_dir():
                results[name] = (
                    f"MISSING (the store no longer holds {receipt.tool_dir})"
                )
                continue
            check_bins = (
                (self.bin_dir, extra_bin) if extra_bin is not None else (self.bin_dir,)
            )
            if gap := receipt_gap(name, receipt, check_bins):
                results[name] = gap
                continue
            results[name] = ""
        return results

    def remove(self) -> bool:
        """Delete this environment's links, receipts, and metadata; keep cached views.

        Returns:
            True when any environment file or directory was removed, False
            when the environment did not exist.
        """
        existed = False
        for child in (self.bin_dir, self.receipts_dir):
            if child.exists():
                shutil.rmtree(child)
                existed = True
        for meta in (
            self.meta_path,
            self.directory / LEGACY_ENV_META,
            self.stubs_meta_path,
        ):
            if meta.is_file():
                meta.unlink()
                existed = True
        if self.directory.is_dir():
            try:
                self.directory.rmdir()
                existed = True
            except OSError:
                pass
        return existed
