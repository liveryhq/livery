"""Standalone `toolroom` command-line interface (zero footman/workshop dependency).

Provides `lock`, `create`, `env`, `list`, `check`, `audit`, `remove`,
`drop`, and `run` over [livery.toolroom.env.Env][],
[livery.toolroom.env.Catalogue][], and [livery.toolroom.env.Home][].
"""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
from collections.abc import Mapping, Sequence
from dataclasses import replace
from pathlib import Path
from typing import Literal, cast

from livery.toolroom.env import (
    CONFIG_FILES,
    LOCK_FILE,
    Catalogue,
    CatalogueError,
    Env,
    EnvError,
    Home,
    Lock,
    LockError,
    RecordError,
    Requirement,
    SpecError,
    StoreError,
    TableError,
    __version__,
    parse_exclude_newer,
    parse_hosts,
    read_table,
    resolve_graph,
    resolve_lock,
    runtime_of,
    sources_from_table,
    version_key,
)


def default_home(override: str = "") -> Home:
    """Resolve the machine-wide toolroom home directory.

    Precedence: explicit *override* (``--home``), ``TOOLROOM_HOME``
    environment variable, then the platform user data directory.
    """
    if override:
        return Home(Path(override).expanduser())
    env_home = os.environ.get("TOOLROOM_HOME", "").strip()
    if env_home:
        return Home(Path(env_home).expanduser())
    if sys.platform == "win32":  # pragma: no cover - platform-specific
        base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        return Home(Path(base) / "toolroom")
    if sys.platform == "darwin":  # pragma: no cover - platform-specific
        return Home(Path.home() / "Library" / "Application Support" / "toolroom")
    base = os.environ.get("XDG_DATA_HOME") or str(
        Path.home() / ".local" / "share"
    )  # pragma: no cover - platform-specific
    return Home(Path(base) / "toolroom")  # pragma: no cover - platform-specific


def _config_path(directory: Path, explicit: str | None) -> Path | None:
    if explicit:
        return Path(explicit)
    present = [
        directory / name for name in CONFIG_FILES if (directory / name).is_file()
    ]
    return present[0] if len(present) == 1 else None


def _resolve_target(home: Home, target: str | None) -> Env:
    """Resolve a positional `[path|name]` argument to an `Env`."""
    if not target:
        return Env.for_project(Path.cwd())
    candidate = Path(target)
    has_sep = "/" in target or "\\" in target or target.startswith(".")
    if has_sep or candidate.exists():
        return Env(candidate)
    named = home.env_dir(target)
    if named.is_dir():
        return Env(named)
    return Env(candidate)


def _table_requirements(
    table: Mapping[str, object], *, where: str
) -> list[Requirement]:
    raw = table.get("requires", [])
    items = cast("list[str]", raw)
    return [Requirement.parse(item, site=where) for item in items]


def _table_floors(
    table: Mapping[str, object], *, where: str
) -> dict[str, tuple[str, str]]:
    floors: dict[str, tuple[str, str]] = {}
    for req in _table_requirements(table, where=where):
        if not req.floor:
            continue
        held = floors.get(req.name)
        if held is None or version_key(req.floor) > version_key(held[0]):
            floors[req.name] = (req.floor, req.site)
    return floors


def _with_runtimes(
    requirements: list[Requirement], catalogue: Catalogue
) -> list[Requirement]:
    """Append transitive runtime requirements (such as `node`, `bun`, `dotnet`)."""
    out = list(requirements)
    seen = {req.name for req in out}
    for req in requirements:
        if req.name not in catalogue.tools:
            continue
        rt = runtime_of(catalogue.listed(req.name))
        if rt and rt not in seen:
            seen.add(rt)
            out.append(Requirement(rt, site=f"runtime of {req.name}"))
    return out


def _cmd_lock(args: argparse.Namespace, home: Home) -> int:
    directory = Path(args.dir).resolve()
    config = Path(args.config) if args.config else None
    table = dict(read_table(directory, path=config))
    if args.index:
        table["index"] = args.index
    if args.records:
        table["records"] = args.records
    if args.exclude_newer:
        table["exclude-newer"] = args.exclude_newer
    if args.platform:
        tokens: list[str] = []
        for item in args.platform:
            tokens.extend(part.strip() for part in item.split(",") if part.strip())
        table["hosts"] = tokens

    cfg_label = (
        str(config)
        if config is not None
        else str(_config_path(directory, None) or directory)
    )
    requirements = _table_requirements(table, where=cfg_label)
    if not requirements:
        raise LockError(f"{cfg_label}: [toolroom] requires lists no tools to lock")

    hosts = parse_hosts(table, where=f"{cfg_label}: [toolroom] hosts")
    host_allowed = cast("list[str]", table.get("host-allowed", []))
    raw_exclude_newer = str(table.get("exclude-newer", "") or "").strip()
    cutoff = (
        parse_exclude_newer(
            raw_exclude_newer, where=f"{cfg_label}: [toolroom] exclude-newer"
        )
        if raw_exclude_newer
        else None
    )
    catalogue = Catalogue.from_table(directory, table, home=home, offline=args.offline)
    all_reqs = _with_runtimes(requirements, catalogue)

    lock_file = directory / LOCK_FILE
    keep: Lock | None = None
    if not args.relock and lock_file.is_file():
        keep = Lock.load(lock_file)

    resolved = resolve_lock(
        catalogue,
        all_reqs,
        hosts=hosts,
        keep=keep,
        host_allowed=host_allowed,
        exclude_newer=cutoff,
    )

    if not args.no_graphs and not args.offline:
        updated = dict(resolved.tools)
        for name, locked in resolved.tools.items():
            listed = catalogue.listed(name)
            if listed.kind not in ("pypi", "npm"):
                continue
            graph, note = resolve_graph(
                listed.package or name,
                locked.version,
                kind=listed.kind,
                exclude_newer=cutoff,
            )
            if graph is not None:
                updated[name] = replace(locked, graph=graph)
            elif note:
                print(f"  graphs: {name} {locked.version}: {note}", file=sys.stderr)
        resolved = Lock(resolved.hosts, updated, resolved.notes)

    resolved.save(lock_file)
    print(f"{LOCK_FILE}: {len(resolved.tools)} tool(s) for {', '.join(resolved.hosts)}")
    for note in resolved.notes:
        print(f"  note: {note}")
    return 0


def _cmd_create(args: argparse.Namespace, home: Home) -> int:
    if args.path and args.name:
        raise EnvError("pass either a path or --name, not both")
    if args.name:
        env = Env.named(home, args.name)
    elif args.path:
        env = Env(Path(args.path))
    else:
        env = Env.for_project(Path.cwd())

    config = Path(args.config) if args.config else None
    project_dir = config.resolve().parent if config is not None else Path.cwd()
    table = read_table(project_dir, path=config)
    resolved_config = _config_path(project_dir, args.config)

    lock_file = Path(args.lock) if args.lock else project_dir / LOCK_FILE
    if not lock_file.is_file():
        raise LockError(f"{lock_file}: not found; run `toolroom lock` first")
    lock = Lock.load(lock_file)

    catalogue = Catalogue.from_table(
        project_dir, table, home=home, offline=args.offline
    )
    sources = sources_from_table(table, project_dir)
    modes = cast("dict[str, str]", table.get("modes", {}))
    where = str(resolved_config or project_dir)
    floors = _table_floors(table, where=where)

    done = env.create(
        lock,
        catalogue,
        home=home,
        sources=sources,
        modes=modes,
        modes_where=f"{where}: [toolroom] modes",
        floors=floors,
        offline=args.offline,
        lock_path=lock_file,
        config_path=resolved_config,
    )
    installed = [m.receipt.tool for m in done if m.receipt is not None and m.installed]
    summary = f"installed {', '.join(installed)}" if installed else "up to date"
    print(f"{env.directory}: {len(done)} tool(s), {summary}")
    for item in done:
        if item.note:
            print(f"  {item.note}")
    return 0


def _cmd_env(args: argparse.Namespace, home: Home) -> int:
    env = _resolve_target(home, args.target)
    shell: Literal["posix", "windows"] = args.shell or (
        "windows" if sys.platform == "win32" else "posix"
    )
    output = env.emit(shell)
    if output:
        sys.stdout.write(output)
    return 0


def _cmd_list(args: argparse.Namespace, home: Home) -> int:
    _ = args
    if not home.envs.is_dir():
        print("no named environments")
        return 0
    entries = sorted(p for p in home.envs.iterdir() if p.is_dir())
    if not entries:
        print("no named environments")
        return 0
    for entry in entries:
        env = Env(entry)
        try:
            receipts = env.receipts()
        except ValueError as error:
            print(f"{entry.name}  {entry}  (unreadable: {error})")
            continue
        tools = (
            ", ".join(f"{name}@{rec.version}" for name, rec in sorted(receipts.items()))
            or "(empty)"
        )
        print(f"{entry.name}  {entry}  {tools}")
    return 0


def _cmd_check(args: argparse.Namespace, home: Home) -> int:
    env = _resolve_target(home, args.target)
    meta = env.metadata()
    if args.lock:
        lock_file = Path(args.lock)
    elif meta.get("lock"):
        lock_file = Path(meta["lock"])
    else:
        lock_file = Path.cwd() / LOCK_FILE
    if not lock_file.is_file():
        raise LockError(f"{lock_file}: not found")
    lock = Lock.load(lock_file)
    results = env.check(lock)
    problems = 0
    for name, problem in results.items():
        if problem:
            print(f"{name}: {problem}")
            problems += 1
        else:
            print(f"{name}: ok")
    return 1 if problems else 0


def _cmd_remove(args: argparse.Namespace, home: Home) -> int:
    env = _resolve_target(home, args.target)
    if env.remove():
        print(f"removed {env.directory}")
    else:
        print(f"{env.directory}: not present")
    return 0


def _parse_run_args(rest: list[str]) -> tuple[str | None, list[str]]:
    """Split `[target] -- <cmd...>` from `argparse.REMAINDER`."""
    if "--" in rest:
        sep = rest.index("--")
        before = rest[:sep]
        cmd = rest[sep + 1 :]
    else:
        before = []
        cmd = list(rest)
    if len(before) > 1:
        raise ValueError("expected at most one environment path or name before `--`")
    if not cmd:
        raise ValueError("missing command to run; pass `-- <command...>`")
    return (before[0] if before else None), cmd


def _cmd_run(args: argparse.Namespace, home: Home) -> int:
    try:
        target, cmd = _parse_run_args(args.rest)
    except ValueError as error:
        print(f"toolroom run: {error}", file=sys.stderr)
        return 2
    env_dir = _resolve_target(home, target)
    paths, extra_env = env_dir.emission()
    env = dict(os.environ)
    env.update(extra_env)
    if paths:
        current = env.get("PATH", "")
        prefix = os.pathsep.join(paths)
        env["PATH"] = f"{prefix}{os.pathsep}{current}" if current else prefix
    resolved = shutil.which(cmd[0], path=env.get("PATH"))
    argv = [resolved, *cmd[1:]] if resolved is not None else cmd
    proc = subprocess.run(argv, env=env, check=False)
    return proc.returncode


def _cmd_audit(args: argparse.Namespace, home: Home) -> int:
    directory = Path(args.dir).resolve()
    config = Path(args.config) if args.config else None
    table = dict(read_table(directory, path=config))
    if args.index:
        table["index"] = args.index
    if args.records:
        table["records"] = args.records
    lock_path = Path(args.lock) if args.lock else directory / LOCK_FILE
    lock = Lock.load(lock_path)
    catalogue = Catalogue.from_table(directory, table, home=home, offline=args.offline)
    lagging = 0
    yanked_count = 0
    for name in sorted(lock.tools):
        entry = lock.tools[name]
        if name not in catalogue.tools:
            print(f"{name}\t{entry.version}\t-\tunlisted\tunverified")
            lagging += 1
            continue
        listed = catalogue.listed(name)
        live = [
            v
            for v in sorted(listed.versions, key=version_key)
            if not listed.yanked.get(v)
        ]
        latest = live[-1] if live else "-"
        prov = listed.provenance.get(entry.version, {})
        method = str(
            prov.get("method") or listed.verify.get("method") or "pin-on-first-sight"
        )
        if listed.yanked.get(entry.version):
            status = f"yanked ({listed.yanked[entry.version]})"
            yanked_count += 1
        elif latest != "-" and version_key(latest) > version_key(entry.version):
            status = "behind"
            lagging += 1
        else:
            status = "current"
        print(f"{name}\t{entry.version}\t{latest}\t{status}\t{method}")
    if args.strict and (lagging or yanked_count):
        return 1
    return 0


def _cmd_drop(args: argparse.Namespace, home: Home) -> int:
    removed = home.drop(all=bool(args.all), dry_run=bool(args.dry_run))
    if removed:
        verb = "would drop" if args.dry_run else "dropped"
        print(f"{verb} {', '.join(removed)} under {home.root}")
    else:
        print(f"nothing to drop under {home.root}")
    return 0


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="toolroom",
        description="Manage pinned tool environments backed by a shared tool store.",
    )
    parser.add_argument(
        "--home",
        default="",
        help="Override the machine-wide toolroom home directory (or TOOLROOM_HOME).",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"toolroom {__version__}",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_lock = sub.add_parser("lock", help="Resolve toolroom.lock from configuration.")
    p_lock.add_argument("dir", nargs="?", default=".", help="Project directory.")
    p_lock.add_argument("--config", default=None, help="Explicit config TOML path.")
    p_lock.add_argument("--index", default="", help="Override [toolroom] index.")
    p_lock.add_argument("--records", default="", help="Override [toolroom] records.")
    p_lock.add_argument(
        "--platform",
        action="append",
        default=[],
        help="Target platform or host key (repeatable or comma-separated).",
    )
    p_lock.add_argument(
        "--exclude-newer",
        default="",
        help=(
            "Ignore releases published newer than this cooldown or timestamp"
            " (e.g. '30d', '4w', '72h', or '2026-11-01')."
        ),
    )
    p_lock.add_argument(
        "--relock",
        action="store_true",
        help="Ignore existing lock pins and resolve newest eligible versions.",
    )
    p_lock.add_argument(
        "--offline",
        action="store_true",
        help="Read only cached store objects without touching the network.",
    )
    p_lock.add_argument(
        "--no-graphs",
        action="store_true",
        help="Skip resolving delegated pypi/npm dependency graphs.",
    )
    p_lock.set_defaults(handler=_cmd_lock)

    p_create = sub.add_parser(
        "create",
        help="Materialise an environment from toolroom.lock (defaults to .toolroom).",
    )
    p_create.add_argument(
        "path",
        nargs="?",
        default=None,
        help="Directory for the environment (default: .toolroom).",
    )
    p_create.add_argument(
        "--name",
        default=None,
        help="Create a named environment under <home>/envs/<name>.",
    )
    p_create.add_argument("--lock", default=None, help="Path to toolroom.lock.")
    p_create.add_argument("--config", default=None, help="Explicit config TOML path.")
    p_create.add_argument(
        "--offline",
        action="store_true",
        help="Install only from cached store objects and local sources.",
    )
    p_create.set_defaults(handler=_cmd_create)

    p_env = sub.add_parser(
        "env", help="Emit shell statements activating an environment."
    )
    p_env.add_argument(
        "target",
        nargs="?",
        default=None,
        help="Environment path or name (default: .toolroom).",
    )
    p_env.add_argument(
        "--shell",
        choices=("posix", "windows"),
        default=None,
        help="Target shell syntax (default: current platform).",
    )
    p_env.set_defaults(handler=_cmd_env)

    p_list = sub.add_parser(
        "list", help="List named environments under the machine home."
    )
    p_list.set_defaults(handler=_cmd_list)

    p_check = sub.add_parser(
        "check", help="Verify an environment's receipts against its lock and disk."
    )
    p_check.add_argument(
        "target",
        nargs="?",
        default=None,
        help="Environment path or name (default: .toolroom).",
    )
    p_check.add_argument("--lock", default=None, help="Path to toolroom.lock.")
    p_check.set_defaults(handler=_cmd_check)

    p_audit = sub.add_parser(
        "audit",
        help="Report lag, yank status, and verification method per locked tool.",
    )
    p_audit.add_argument("dir", nargs="?", default=".", help="Project directory.")
    p_audit.add_argument("--lock", default=None, help="Path to toolroom.lock.")
    p_audit.add_argument("--config", default=None, help="Explicit config TOML path.")
    p_audit.add_argument("--index", default="", help="Override [toolroom] index.")
    p_audit.add_argument("--records", default="", help="Override [toolroom] records.")
    p_audit.add_argument(
        "--offline",
        action="store_true",
        help="Read only cached store objects without touching the network.",
    )
    p_audit.add_argument(
        "--strict",
        action="store_true",
        help="Exit non-zero when any locked tool is behind, yanked, or unlisted.",
    )
    p_audit.set_defaults(handler=_cmd_audit)

    p_remove = sub.add_parser(
        "remove",
        help=(
            "Delete an environment's links, receipts, and metadata"
            " (keeps cached tools)."
        ),
    )
    p_remove.add_argument(
        "target",
        nargs="?",
        default=None,
        help="Environment path or name (default: .toolroom).",
    )
    p_remove.set_defaults(handler=_cmd_remove)

    p_drop = sub.add_parser(
        "drop",
        help="Unseal and remove cached store, tool views, indexes, and locks.",
    )
    p_drop.add_argument(
        "--all",
        action="store_true",
        help="Also drop delegated graphs, uv, npm, and dotnet caches.",
    )
    p_drop.add_argument(
        "--dry-run",
        action="store_true",
        help="Report what would be dropped without modifying disk.",
    )
    p_drop.set_defaults(handler=_cmd_drop)

    p_run = sub.add_parser(
        "run",
        help="Run a command with an environment activated: run [target] -- <cmd...>",
    )
    p_run.add_argument("rest", nargs=argparse.REMAINDER, help="[path|name] -- <cmd...>")
    p_run.set_defaults(handler=_cmd_run)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Entry point for the standalone `toolroom` command."""
    parser = _build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    home = default_home(args.home)
    try:
        return cast("int", args.handler(args, home))
    except (
        TableError,
        CatalogueError,
        LockError,
        RecordError,
        SpecError,
        StoreError,
        EnvError,
        ValueError,
        OSError,
    ) as error:
        print(f"toolroom: {error}", file=sys.stderr)
        return 1
