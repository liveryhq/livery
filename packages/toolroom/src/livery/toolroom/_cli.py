"""Standalone `toolroom` command-line interface (zero footman/workshop dependency).

Provides `lock`, `create`, `env`, `status`, `list`, `check`, `audit`, `stubs`,
`remove`, `drop`, `gc`, and `run` over [livery.toolroom.Env][],
[livery.toolroom.Catalogue][], and [livery.toolroom.Home][].
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import shutil
import subprocess
import sys
from collections.abc import Mapping, Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any, Literal, cast

from livery.strongroom import StoreError as StrongroomError
from livery.toolroom import (
    CONFIG_FILES,
    ENV_STATE,
    KNOWN_STUB_TARGETS,
    LOCK_FILE,
    STUB_TARGETS,
    Catalogue,
    CatalogueError,
    Env,
    EnvError,
    Home,
    Lock,
    LockError,
    Requirement,
    Store,
    Stubbed,
    TableError,
    ToolroomError,
    __version__,
    check_stubs,
    default_home,
    host_key,
    normalize_stub_relpath,
    parse_exclude_newer,
    parse_hosts,
    parse_stub_targets,
    patch_stub_targets_toml,
    read_table,
    remove_target_stubs,
    resolve_lock,
    sources_from_table,
    system_base_paths,
    version_key,
    with_graphs,
    with_runtimes,
    write_stubs,
)
from livery.toolroom._graph import _kept_graph
from livery.toolroom._record import DOWNLOAD_KINDS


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


def _probe_tool_exe(
    store: Store, catalogue: Catalogue, lock: Lock, name: str
) -> tuple[Path | None, str]:
    """Return `(executable_path, version)` for locked *name* if present in *store*."""
    locked = lock.tools.get(name)
    if locked is None or name not in catalogue.tools:
        return None, ""
    listed = catalogue.listed(name)
    if listed.kind in DOWNLOAD_KINDS:
        try:
            deployment = catalogue.deployment(name, locked.version, store.host)
        except CatalogueError:
            return None, ""
        ensured = store._probe_download(name, locked.version, deployment)
    else:
        ensured = store._probe_delegated(name, listed.kind, locked.version)
    if ensured is None or not ensured.deployment.entry_points:
        return None, ""
    return ensured.tool_dir / ensured.deployment.entry_points[0], locked.version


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
        raise LockError(
            f"{cfg_label}: [toolroom] requires lists no tools to lock",
            code="invalid_config",
        )

    hosts = parse_hosts(table, where=f"{cfg_label}: [toolroom] hosts")
    host_allowed = cast("list[str]", table.get("host-allowed", []))
    raw_glibc = str(table.get("glibc", "") or "").strip()
    raw_exclude_newer = str(table.get("exclude-newer", "") or "").strip()
    cutoff = (
        parse_exclude_newer(
            raw_exclude_newer, where=f"{cfg_label}: [toolroom] exclude-newer"
        )
        if raw_exclude_newer
        else None
    )
    catalogue = Catalogue.from_table(directory, table, home=home, offline=args.offline)
    all_reqs = with_runtimes(requirements, catalogue)

    lock_file = directory / LOCK_FILE
    keep: Lock | None = None
    if not args.relock and lock_file.is_file():
        with contextlib.suppress(LockError):
            keep = Lock.load(lock_file)

    resolved = resolve_lock(
        catalogue,
        all_reqs,
        hosts=hosts,
        keep=keep,
        host_allowed=host_allowed,
        exclude_newer=cutoff,
        glibc=raw_glibc,
    )

    relock_graphs = _split_csv_items(args.relock_graph)
    if args.no_graphs or args.offline:
        relocking = set(relock_graphs)
        updated = dict(resolved.tools)
        for name, locked in resolved.tools.items():
            if name in relocking:
                continue
            standing = _kept_graph(name, locked, keep)
            if standing is not None:
                updated[name] = replace(locked, graph=standing)
        resolved = Lock(resolved.hosts, updated, resolved.notes)
    else:
        store = Store(home, host=args.host or "")
        py_exe, _ = _probe_tool_exe(store, catalogue, resolved, "python")
        uv_exe, uv_ver = _probe_tool_exe(store, catalogue, resolved, "uv")
        node_exe, node_ver = _probe_tool_exe(store, catalogue, resolved, "node")
        bun_exe, bun_ver = _probe_tool_exe(store, catalogue, resolved, "bun")
        uv_cmd: str | Path = (
            uv_exe if uv_exe is not None else (shutil.which("uv") or "uv")
        )
        resolved, graph_notes = with_graphs(
            resolved,
            catalogue,
            kept=keep,
            relock=relock_graphs,
            uv=uv_cmd,
            uv_version=uv_ver,
            runtime_exe=py_exe,
            node=node_exe,
            node_version=node_ver,
            bun=bun_exe,
            bun_version=bun_ver,
            exclude_newer=cutoff,
        )
        for note in graph_notes:
            print(f"  {note}", file=sys.stderr)

    resolved.save(lock_file)
    print(f"{LOCK_FILE}: {len(resolved.tools)} tool(s) for {', '.join(resolved.hosts)}")
    for note in resolved.notes:
        print(f"  note: {note}")
    return 0


def _cmd_create(args: argparse.Namespace, home: Home) -> int:
    if args.path and args.name:
        raise EnvError(
            "pass either a path or --name, not both",
            code="conflicting_targets",
        )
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
        raise LockError(
            f"{lock_file}: not found; run `toolroom lock` first",
            code="invalid_lock",
        )
    lock = Lock.load(lock_file)

    catalogue = Catalogue.from_table(
        project_dir, table, home=home, offline=args.offline
    )
    sources = sources_from_table(table, project_dir)
    strict_sources = bool(table.get("strict-sources", False))
    modes = cast("dict[str, str]", table.get("modes", {}))
    where = str(resolved_config or project_dir)
    reqs = _table_requirements(table, where=where)
    floors = _table_floors(table, where=where)

    done = env.create(
        lock,
        catalogue,
        home=home,
        sources=sources,
        modes=modes,
        modes_where=f"{where}: [toolroom] modes",
        floors=floors,
        requirements=reqs,
        offline=args.offline,
        strict_sources=strict_sources,
        lock_path=lock_file,
        config_path=resolved_config,
        host=args.host,
    )
    installed = [m.receipt.tool for m in done if m.receipt is not None and m.installed]
    summary = f"installed {', '.join(installed)}" if installed else "up to date"
    print(f"{env.directory}: {len(done)} tool(s), {summary}")
    for item in done:
        if item.note:
            print(f"  {item.note}")
    if not args.name and env.directory == Env.for_project(project_dir).directory:
        configured = parse_stub_targets(table)
        if any(configured.values()):
            stubbed = write_stubs(
                project_dir,
                home=home,
                offline=args.offline,
                config=config,
                lock_path=lock_file,
                table=table,
                lock=lock,
                catalogue=catalogue,
            )
            for line in _format_stubbed_lines(stubbed):
                print(line)
    return 0


def _cmd_env(args: argparse.Namespace, home: Home) -> int:
    env = _resolve_target(home, args.target)
    if not env.state_path.is_file():
        raise EnvError(
            f"{env.directory}: environment not found (missing {ENV_STATE});"
            " run `toolroom create` first",
            code="env_not_found",
        )
    shell: Literal["posix", "windows"] = args.shell or (
        "windows" if sys.platform == "win32" else "posix"
    )
    output = env.emit(shell, isolated=bool(args.isolated))
    if output:
        sys.stdout.write(output)
    return 0


def _state_to_display(value: Any) -> Any:
    """Convert raw 32-byte CBOR digests inside `state.cbor` to hex strings."""
    if isinstance(value, bytes):
        return f"sha256:{value.hex()}"
    if isinstance(value, dict):
        return {str(k): _state_to_display(v) for k, v in sorted(value.items())}
    if isinstance(value, list):
        return [_state_to_display(item) for item in value]
    return value


def _cmd_status(args: argparse.Namespace, home: Home) -> int:
    env = _resolve_target(home, args.target)
    state = env.state()
    if args.json:
        print(json.dumps(_state_to_display(state), indent=2, sort_keys=True))
        return 0
    if not state:
        print(f"{env.directory}: no state.cbor")
        return 0
    print(f"env: {env.directory}")
    print(f"schema: {state.get('schema')}")
    if state.get("host"):
        print(f"host: {state['host']}")
    fp = state.get("fp")
    if isinstance(fp, bytes):
        print(f"fp: sha256:{fp.hex()}")
    lock_sha = state.get("lock_sha")
    if isinstance(lock_sha, bytes):
        print(f"lock_sha: sha256:{lock_sha.hex()}")
    if state.get("lock_path"):
        print(f"lock_path: {state['lock_path']}")
    if state.get("config_path"):
        print(f"config_path: {state['config_path']}")
    paths = state.get("paths", [])
    if paths:
        print(f"paths: {', '.join(str(p) for p in paths)}")
    links = state.get("links", [])
    if links:
        print(f"links: {', '.join(str(link) for link in links)}")
    stubs = state.get("stubs")
    if isinstance(stubs, dict) and isinstance(stubs.get("targets"), dict):
        targets = ", ".join(sorted(str(k) for k in stubs["targets"]))
        print(f"stubs: {targets}")
    receipts = env.receipts()
    if receipts:
        print(f"tools ({len(receipts)}):")
        for name, rec in sorted(receipts.items()):
            print(f"  {name}@{rec.version} ({rec.kind}, {rec.mode}, {rec.source})")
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
        except (EnvError, ValueError) as error:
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
        raise LockError(f"{lock_file}: not found", code="invalid_lock")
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
    if env.remove(home=home):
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
    if not env_dir.state_path.is_file():
        raise EnvError(
            f"{env_dir.directory}: environment not found (missing {ENV_STATE});"
            " run `toolroom create` first",
            code="env_not_found",
        )
    paths, extra_env = env_dir.emission()
    env = dict(os.environ)
    env.update(extra_env)
    if args.isolated:
        meta = env_dir.metadata()
        target_host = args.host or meta.get("host") or host_key()
        isolated_paths = [*paths, *system_base_paths(target_host, os.environ)]
        env["PATH"] = os.pathsep.join(isolated_paths)
    elif paths:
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


def _format_stubbed_lines(items: Sequence[Stubbed]) -> list[str]:
    lines: list[str] = []
    for item in items:
        held = len(item.written) + len(item.kept)
        line = f"stubs {item.target} ({item.out_dir}/): {held} stub(s)"
        if item.written:
            line += f", wrote {len(item.written)}"
        if item.removed:
            line += f", removed {len(item.removed)}"
        lines.append(line)
        for name, why in item.skipped.items():
            lines.append(f"  stubs {item.target}: {name}: {why}")
    return lines


def _split_csv_items(values: Sequence[str]) -> list[str]:
    items: list[str] = []
    for raw in values:
        items.extend(part.strip() for part in raw.split(",") if part.strip())
    return items


def _parse_add_targets(values: Sequence[str]) -> dict[str, str]:
    known = ", ".join(KNOWN_STUB_TARGETS)
    out: dict[str, str] = {}
    for item in _split_csv_items(values):
        if ":" in item:
            target, raw_rel = item.split(":", 1)
            target = target.strip()
        else:
            target, raw_rel = item.strip(), ""
        if target not in STUB_TARGETS:
            raise TableError(
                f"unknown stub target {target!r}; supported targets are {known}",
                code="unknown_stub_target",
            )
        if ":" in item:
            out[target] = normalize_stub_relpath(raw_rel, where=f"--add {target}")
        else:
            out[target] = STUB_TARGETS[target].default_dir
    return out


def _parse_remove_targets(values: Sequence[str]) -> list[str]:
    known = ", ".join(KNOWN_STUB_TARGETS)
    out: list[str] = []
    for item in _split_csv_items(values):
        target = item.strip()
        if target not in STUB_TARGETS:
            raise TableError(
                f"unknown stub target {target!r}; supported targets are {known}",
                code="unknown_stub_target",
            )
        if target not in out:
            out.append(target)
    return out


def _cmd_stubs(args: argparse.Namespace, home: Home) -> int:
    if args.check and (args.add or args.remove or args.restub):
        raise TableError(
            "--check cannot be combined with --add, --remove, or --restub",
            code="conflicting_stub_patch",
        )

    directory = Path(args.dir).resolve()
    config = Path(args.config) if args.config else None
    lock_file = Path(args.lock) if args.lock else None
    table = read_table(directory, path=config)

    if args.check:
        configured = parse_stub_targets(table)
        active = {target: out for target, out in configured.items() if out}
        if not active:
            print(
                "no stub targets configured in [toolroom.stubs];"
                " add one with `toolroom stubs --add=python`"
            )
            return 0
        results = check_stubs(
            directory,
            home=home,
            offline=args.offline,
            config=config,
            lock_path=lock_file,
        )
        problems = 0
        for target, problem in results.items():
            out_rel = active[target]
            if problem:
                print(f"{target} ({out_rel}/): {problem}")
                problems += 1
            else:
                print(f"{target} ({out_rel}/): ok")
        return 1 if problems else 0

    add_map = _parse_add_targets(args.add)
    remove_list = _parse_remove_targets(args.remove)
    removed_notes: list[str] = []

    if add_map or remove_list:
        target_cfg = config if config is not None else _config_path(directory, None)
        if target_cfg is None and add_map:
            target_cfg = directory / "toolroom.toml"
        if target_cfg is not None:
            original = (
                target_cfg.read_text(encoding="utf-8") if target_cfg.is_file() else ""
            )
            updated = patch_stub_targets_toml(original, add=add_map, remove=remove_list)
            if updated != original or not target_cfg.is_file():
                target_cfg.write_text(updated, encoding="utf-8")
        for target in remove_list:
            deleted = remove_target_stubs(directory, target)
            if deleted:
                removed_notes.append(f"stubs {target}: removed {len(deleted)} file(s)")
            else:
                removed_notes.append(f"stubs {target}: removed")
        table = read_table(directory, path=config)

    configured = parse_stub_targets(table)
    active = {target: out for target, out in configured.items() if out}
    if not active:
        if removed_notes:
            for note in removed_notes:
                print(note)
        else:
            print(
                "no stub targets configured in [toolroom.stubs];"
                " add one with `toolroom stubs --add=python`"
            )
        return 0

    done = write_stubs(
        directory,
        home=home,
        offline=args.offline,
        config=config,
        lock_path=lock_file,
        table=table,
    )
    for note in removed_notes:
        print(note)
    for line in _format_stubbed_lines(done):
        print(line)
    return 0


def _cmd_drop(args: argparse.Namespace, home: Home) -> int:
    removed = home.drop(all=bool(args.all), dry_run=bool(args.dry_run))
    if removed:
        verb = "would drop" if args.dry_run else "dropped"
        print(f"{verb} {', '.join(removed)} under {home.root}")
    else:
        print(f"nothing to drop under {home.root}")
    return 0


def _cmd_gc(args: argparse.Namespace, home: Home) -> int:
    max_age = args.max_age
    if max_age is not None and max_age < 0:
        raise ValueError("--max-age must be >= 0")
    report = home.gc(dry_run=bool(args.dry_run), max_age_days=max_age)
    verb = "would reclaim" if args.dry_run else "reclaimed"
    print(
        f"gc ({home.root}): leases pruned={report.pruned_leases}"
        f" kept={report.kept_leases}, views removed={report.removed_views},"
        f" delegated removed={report.removed_delegated},"
        f" objects swept={report.swept_objects},"
        f" packs compacted={report.compacted_packs},"
        f" {verb} {report.bytes_reclaimed} byte(s)"
    )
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
        "--host",
        default="",
        help="Override runtime host key (or TOOLROOM_HOST).",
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
        "--relock-graph",
        action="append",
        default=[],
        metavar="TOOL",
        help=(
            "Re-resolve embedded dependency graph for TOOL"
            " (repeatable or comma-separated)."
        ),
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
    p_env.add_argument(
        "--isolated",
        action="store_true",
        help="Replace ambient PATH with toolroom paths plus minimal system base paths.",
    )
    p_env.set_defaults(handler=_cmd_env)

    p_status = sub.add_parser(
        "status", help="Display an environment's state.cbor summary or JSON."
    )
    p_status.add_argument(
        "target",
        nargs="?",
        default=None,
        help="Environment path or name (default: .toolroom).",
    )
    p_status.add_argument(
        "--json",
        action="store_true",
        help="Emit deterministic JSON rendering bstr(32) digests as sha256:<hex>.",
    )
    p_status.set_defaults(handler=_cmd_status)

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

    p_stubs = sub.add_parser(
        "stubs",
        help="Configure, generate, or verify CLI stubs declared in [toolroom.stubs].",
    )
    p_stubs.add_argument("dir", nargs="?", default=".", help="Project directory.")
    p_stubs.add_argument(
        "--add",
        action="append",
        default=[],
        help="Add or update target[:relpath] in [toolroom.stubs] (repeatable or CSV).",
    )
    p_stubs.add_argument(
        "--remove",
        action="append",
        default=[],
        help=(
            "Remove target from [toolroom.stubs] and delete managed files"
            " (repeatable or CSV)."
        ),
    )
    p_stubs.add_argument(
        "--restub",
        action="store_true",
        help="Reconcile configured stub targets against toolroom.lock.",
    )
    p_stubs.add_argument(
        "--check",
        action="store_true",
        help="Verify configured stub targets against toolroom.lock and disk.",
    )
    p_stubs.add_argument("--config", default=None, help="Explicit config TOML path.")
    p_stubs.add_argument("--lock", default=None, help="Path to toolroom.lock.")
    p_stubs.add_argument(
        "--offline",
        action="store_true",
        help="Read only cached store objects without touching the network.",
    )
    p_stubs.set_defaults(handler=_cmd_stubs)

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

    p_gc = sub.add_parser(
        "gc",
        help=(
            "Prune stale root leases, unreferenced views/delegated dirs,"
            " and store objects."
        ),
    )
    p_gc.add_argument(
        "--dry-run",
        action="store_true",
        help="Report what would be pruned or reclaimed without modifying disk.",
    )
    p_gc.add_argument(
        "--max-age",
        type=int,
        default=None,
        metavar="DAYS",
        help="Prune environment leases older than DAYS days.",
    )
    p_gc.set_defaults(handler=_cmd_gc)

    p_run = sub.add_parser(
        "run",
        help="Run a command in an activated env: run [--isolated] [target] -- <cmd...>",
    )
    p_run.add_argument(
        "--isolated",
        action="store_true",
        help="Replace ambient PATH with toolroom paths plus minimal system base paths.",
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
        if args.host:
            host_key(host=args.host)
        return cast("int", args.handler(args, home))
    except (
        ToolroomError,
        StrongroomError,
        ValueError,
        OSError,
    ) as error:
        print(f"toolroom: {error}", file=sys.stderr)
        return 1
