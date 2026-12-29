"""Multi-target CLI stub orchestration, receipt tracking, and config patching.

Manages target-keyed stub receipts in `.toolroom/stubs.json` (`schema = 1`),
shared CLI observation resolution across targets, stale-file cleanup on target
relocation or removal, and stdlib-only surgical patching of `[toolroom.stubs]`
in `toolroom.toml` or `workshop.toml`.
"""

from __future__ import annotations

import hashlib
import json
import re
import shutil
import tomllib
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from livery.toolroom._catalogue import (
    Catalogue,
    CatalogueError,
    index_source,
    records_source,
    source_mark,
)
from livery.toolroom._env import Env
from livery.toolroom._home import Home
from livery.toolroom._lock import LOCK_FILE, Lock
from livery.toolroom._record import (
    DOWNLOAD_KINDS,
    Observation,
    RecordError,
    host_key,
    version_key,
)
from livery.toolroom._stubs_python import (
    PYTHON_STUBS_PACKAGE,
    NameCollision,
    render_python_handles,
    render_python_observation,
)
from livery.toolroom._table import (
    KNOWN_STUB_TARGETS,
    TABLE,
    TableError,
    normalize_stub_relpath,
    parse_stub_targets,
    read_table,
    validate_table,
)

STUBS_SCHEMA = 1
"""Schema version of the target-keyed `.toolroom/stubs.json` receipt."""

DEFAULT_STUB_BANNER = (
    "Rendered by toolroom: the handles this workspace locks. Do not edit by hand."
)
"""Default comment header written to generated index files such as `handles.pyi`."""

_LEGACY_STUBS_RECEIPT = ".workshop/state/stubs.json"


@dataclass(frozen=True)
class StubTarget:
    """Metadata describing one supported stub renderer target."""

    name: str
    default_dir: str


STUB_TARGETS: Mapping[str, StubTarget] = {
    "python": StubTarget("python", "typings"),
}
"""Supported stub targets keyed by name, matching `KNOWN_STUB_TARGETS`."""


@dataclass(frozen=True)
class Stubbed:
    """Summary of reconciling one stub target on disk.

    Attributes:
        target: Target name (for example `"python"`).
        out_dir: Project-relative output directory, or `""` when disabled.
        written: Tools whose stub file was written or updated on disk.
        kept: Tools whose stub file already matched and was left untouched.
        skipped: Tools that could not be rendered, mapped to why.
        removed: Project-relative POSIX file paths deleted during cleanup.
    """

    target: str
    out_dir: str
    written: tuple[str, ...] = ()
    kept: tuple[str, ...] = ()
    skipped: dict[str, str] = field(default_factory=dict)
    removed: tuple[str, ...] = ()


def _lock_digest_bytes(raw: bytes) -> str:
    return "sha256:" + hashlib.sha256(raw).hexdigest()


def _lock_digest(path: Path) -> str:
    return _lock_digest_bytes(path.read_bytes())


def _safe_project_path(root: Path, rel: str) -> Path | None:
    if not rel or rel.startswith("/") or rel.startswith("\\"):
        return None
    if len(rel) >= 2 and rel[0].isalpha() and rel[1] == ":":
        return None
    parts = rel.replace("\\", "/").split("/")
    if ".." in parts:
        return None
    root_resolved = root.resolve()
    candidate = (root_resolved / "/".join(p for p in parts if p)).resolve()
    if candidate == root_resolved or not candidate.is_relative_to(root_resolved):
        return None
    return candidate


def _prune_empty_dirs(start: Path, *, stop_at: Path) -> None:
    current = start
    while current.is_relative_to(stop_at):
        if current.is_dir():
            try:
                next(current.iterdir())
            except StopIteration:
                current.rmdir()
            else:
                return
        if current == stop_at:
            return
        current = current.parent


def _unlink_legacy_receipt(root: Path) -> None:
    legacy = root / _LEGACY_STUBS_RECEIPT
    if legacy.is_file():
        legacy.unlink()


def _read_receipt_doc(root: Path) -> dict[str, Any]:
    path = Env.for_project(root).stubs_meta_path
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"schema": STUBS_SCHEMA, "targets": {}}
    if (
        not isinstance(data, dict)
        or data.get("schema") != STUBS_SCHEMA
        or not isinstance(data.get("targets"), dict)
    ):
        return {"schema": STUBS_SCHEMA, "targets": {}}
    return {"schema": STUBS_SCHEMA, "targets": dict(data["targets"])}


def _write_receipt_doc(root: Path, doc: dict[str, Any]) -> None:
    path = Env.for_project(root).stubs_meta_path
    text = json.dumps(doc, indent=2) + "\n"
    if not path.is_file() or path.read_text(encoding="utf-8") != text:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    _unlink_legacy_receipt(root)


def _write_if_changed(path: Path, text: str) -> bool:
    if path.is_file() and path.read_text(encoding="utf-8") == text:
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return True


def _clean_python_legacy_dirs(out_dir: Path) -> None:
    shutil.rmtree(out_dir.joinpath("livery", "toolroom"), ignore_errors=True)
    shutil.rmtree(out_dir.joinpath(*PYTHON_STUBS_PACKAGE, "tools"), ignore_errors=True)


def _remove_managed_files(
    root: Path, old_out: str, written: Sequence[object], *, target: str
) -> tuple[str, ...]:
    removed: list[str] = []
    stop_at = _safe_project_path(root, old_out)
    for item in written:
        if not isinstance(item, str):
            continue
        safe = _safe_project_path(root, item)
        if safe is None or not safe.is_file():
            continue
        safe.unlink()
        removed.append("/".join(p for p in item.replace("\\", "/").split("/") if p))
        if stop_at is not None:
            _prune_empty_dirs(safe.parent, stop_at=stop_at)
    if target == "python" and stop_at is not None and stop_at.is_dir():
        _clean_python_legacy_dirs(stop_at)
        _prune_empty_dirs(stop_at.joinpath("livery"), stop_at=stop_at)
        _prune_empty_dirs(stop_at, stop_at=stop_at)
    return tuple(removed)


def remove_target_stubs(root: Path, target: str) -> tuple[str, ...]:
    """Delete managed stub files for *target* and remove its receipt entry.

    Sibling entries under `.toolroom/stubs.json`'s `"targets"` map are
    preserved untouched. If no targets remain, `.toolroom/stubs.json` is
    removed. Returns the project-relative POSIX paths of deleted files.
    """
    doc = _read_receipt_doc(root)
    entry = doc["targets"].pop(target, None)
    removed: tuple[str, ...] = ()
    if isinstance(entry, dict):
        raw_out = entry.get("out")
        old_out = raw_out if isinstance(raw_out, str) else ""
        raw_written = entry.get("written")
        old_written: list[object] = raw_written if isinstance(raw_written, list) else []
        removed = _remove_managed_files(root, old_out, old_written, target=target)
    if doc["targets"]:
        _write_receipt_doc(root, doc)
    else:
        meta = Env.for_project(root).stubs_meta_path
        if meta.is_file():
            meta.unlink()
        _unlink_legacy_receipt(root)
    return removed


def _python_stubs_dir(root: Path, out_rel: str) -> Path:
    return (root / out_rel).joinpath(*PYTHON_STUBS_PACKAGE, "stubs")


def _python_handles_path(root: Path, out_rel: str) -> Path:
    return (root / out_rel).joinpath(*PYTHON_STUBS_PACKAGE, "handles.pyi")


def _target_standing(
    doc: dict[str, Any],
    root: Path,
    target: str,
    out_rel: str,
    mark: str,
    lock_digest: str,
    locked_names: list[str],
) -> Stubbed | None:
    if not locked_names:
        return None
    entry = doc["targets"].get(target)
    if not isinstance(entry, dict):
        return None
    if entry.get("out") != out_rel:
        return None
    if entry.get("source") != mark or entry.get("lock") != lock_digest:
        return None
    if entry.get("locked") != locked_names or entry.get("tools") != locked_names:
        return None
    written = entry.get("written")
    if not isinstance(written, list) or not all(isinstance(p, str) for p in written):
        return None
    for rel in written:
        safe = _safe_project_path(root, rel)
        if safe is None or not safe.is_file():
            return None
    if target == "python":
        stubs_dir = _python_stubs_dir(root, out_rel)
        present = {p.stem for p in stubs_dir.glob("*.pyi")} - {"__init__"}
        if present != set(locked_names):
            return None
    return Stubbed(target, out_rel, (), tuple(locked_names), {}, ())


def _source_mark_for(root: Path, table: Mapping[str, object]) -> str:
    source = index_source(table, root)
    local = records_source(table, root)
    mark = source_mark(source)
    if local is not None:
        mark = f"{mark}+{source_mark(str(local))}"
    return mark


def _no_command(listing: Catalogue, name: str, version: str) -> bool:
    """Whether *name* at *version* ships no executable (for example data providers)."""
    listed = listing.listed(name)
    if listed.kind not in DOWNLOAD_KINDS:
        return False
    hosts = listed.hosts.get(version, {})
    if not hosts:
        return False
    try:
        deployment = listing.deployment(name, version, next(iter(hosts)))
    except (CatalogueError, RecordError):
        return False
    return not deployment.entry_points


def _observation_for(
    listing: Catalogue, name: str, version: str, *, allow_nearest: bool = False
) -> Observation:
    """Return the CLI observation for *name* at *version*, falling back for env."""
    try:
        return listing.observation(name, version)
    except CatalogueError as first_error:
        if not allow_nearest or first_error.__cause__ is not None:
            raise
        listed = listing.listed(name)
        ordered = sorted(listed.versions, key=version_key)
        target = version_key(version)
        candidates = [
            *reversed([v for v in ordered if version_key(v) <= target]),
            *(v for v in ordered if version_key(v) > target),
        ]
        for candidate in candidates:
            try:
                return listing.observation(name, candidate)
            except CatalogueError:
                continue
        raise first_error from None


def _resolve_observations(
    listing: Catalogue, lock: Lock
) -> tuple[dict[str, Observation], dict[str, str]]:
    observations: dict[str, Observation] = {}
    skipped: dict[str, str] = {}
    for name in sorted(lock.tools):
        entry = lock.tools[name]
        if _no_command(listing, name, entry.version):
            continue
        try:
            obs = _observation_for(
                listing, name, entry.version, allow_nearest=entry.env
            )
        except CatalogueError as error:
            if error.__cause__ is not None:
                raise
            skipped[name] = str(error)
            continue
        observations[name] = obs
    return observations, skipped


def _render_python_files(
    out_rel: str,
    observations: Mapping[str, Observation],
    *,
    banner: str,
) -> tuple[dict[str, str], dict[str, str], list[str]]:
    """Return `(files_by_relpath, skipped, declared_tool_names)` for Python."""
    rendered_tools: dict[str, str] = {}
    skipped: dict[str, str] = {}
    declared: list[str] = []
    for name, obs in observations.items():
        try:
            text = render_python_observation(name, obs)
        except NameCollision as error:
            skipped[name] = str(error)
            continue
        rel = f"{out_rel}/{'/'.join(PYTHON_STUBS_PACKAGE)}/stubs/{name}.pyi"
        rendered_tools[rel] = text
        declared.append(name)
    pkg_rel = f"{out_rel}/{'/'.join(PYTHON_STUBS_PACKAGE)}"
    files: dict[str, str] = {
        f"{pkg_rel}/handles.pyi": render_python_handles(declared, banner=banner),
        f"{pkg_rel}/stubs/__init__.pyi": "",
        **rendered_tools,
    }
    return files, skipped, declared


def _write_python_target(
    root: Path,
    out_rel: str,
    observations: Mapping[str, Observation],
    base_skipped: Mapping[str, str],
    *,
    banner: str,
) -> tuple[Stubbed, list[str]]:
    out_dir = root / out_rel
    stubs_dir = _python_stubs_dir(root, out_rel)
    _clean_python_legacy_dirs(out_dir)
    stubs_dir.mkdir(parents=True, exist_ok=True)
    files, target_skipped, declared = _render_python_files(
        out_rel, observations, banner=banner
    )
    skipped = {**base_skipped, **target_skipped}
    written: list[str] = []
    kept: list[str] = []
    pkg_rel = f"{out_rel}/{'/'.join(PYTHON_STUBS_PACKAGE)}"
    for name in declared:
        rel = f"{pkg_rel}/stubs/{name}.pyi"
        if _write_if_changed(root / rel, files[rel]):
            written.append(name)
        else:
            kept.append(name)
    removed: list[str] = []
    declared_set = set(declared)
    for stale in sorted(stubs_dir.glob("*.pyi")):
        if stale.stem != "__init__" and stale.stem not in declared_set:
            stale.unlink()
            removed.append(f"{pkg_rel}/stubs/{stale.stem}.pyi")
    _write_if_changed(root / f"{pkg_rel}/stubs/__init__.pyi", "")
    _write_if_changed(
        _python_handles_path(root, out_rel), files[f"{pkg_rel}/handles.pyi"]
    )
    managed = sorted(files)
    return (
        Stubbed(
            "python",
            out_rel,
            tuple(written),
            tuple(kept),
            skipped,
            tuple(removed),
        ),
        managed,
    )


def _load_lock_state(
    root: Path, *, lock_path: Path | None, lock: Lock | None
) -> tuple[Lock | None, str]:
    eff_lock = lock_path if lock_path is not None else root / LOCK_FILE
    if lock is None:
        if not eff_lock.is_file():
            return None, ""
        loaded = Lock.load(eff_lock)
        return loaded, _lock_digest(eff_lock)
    if eff_lock.is_file():
        return lock, _lock_digest(eff_lock)
    return lock, _lock_digest_bytes(lock.to_toml().encode("utf-8"))


def _write_targets(
    root: Path,
    active: Mapping[str, str],
    *,
    cfg: Mapping[str, object],
    home: Home,
    offline: bool,
    lock_path: Path | None,
    lock: Lock | None,
    catalogue: Catalogue | None,
    banner: str,
) -> tuple[Stubbed, ...]:
    loaded_lock, lock_digest = _load_lock_state(root, lock_path=lock_path, lock=lock)
    locked_names = sorted(loaded_lock.tools) if loaded_lock is not None else []
    mark = _source_mark_for(root, cfg) if locked_names else None
    doc = _read_receipt_doc(root)

    results: dict[str, Stubbed] = {}
    pending: dict[str, str] = {}
    for target, out_rel in sorted(active.items()):
        if mark is not None and locked_names:
            standing = _target_standing(
                doc, root, target, out_rel, mark, lock_digest, locked_names
            )
            if standing is not None:
                results[target] = standing
                continue
        pending[target] = out_rel

    if pending:
        observations: dict[str, Observation] = {}
        base_skipped: dict[str, str] = {}
        if loaded_lock is not None and locked_names:
            listing = (
                catalogue
                if catalogue is not None
                else Catalogue.from_table(root, cfg, home=home, offline=offline)
            )
            observations, base_skipped = _resolve_observations(listing, loaded_lock)

        receipt_changed = False
        for target, out_rel in sorted(pending.items()):
            relocated_removed: tuple[str, ...] = ()
            prev = doc["targets"].get(target)
            if isinstance(prev, dict):
                prev_raw_out = prev.get("out")
                prev_out = prev_raw_out if isinstance(prev_raw_out, str) else ""
                if prev_out and prev_out != out_rel:
                    prev_raw_written = prev.get("written")
                    prev_written: list[object] = (
                        prev_raw_written if isinstance(prev_raw_written, list) else []
                    )
                    relocated_removed = _remove_managed_files(
                        root, prev_out, prev_written, target=target
                    )
            stubbed, managed = _write_python_target(
                root, out_rel, observations, base_skipped, banner=banner
            )
            if relocated_removed:
                stubbed = Stubbed(
                    stubbed.target,
                    stubbed.out_dir,
                    stubbed.written,
                    stubbed.kept,
                    stubbed.skipped,
                    (*relocated_removed, *stubbed.removed),
                )
            results[target] = stubbed
            if mark is not None and lock_digest:
                doc["targets"][target] = {
                    "out": out_rel,
                    "source": mark,
                    "lock": lock_digest,
                    "locked": locked_names,
                    "tools": [
                        name
                        for name in locked_names
                        if name not in stubbed.skipped
                        and (name in stubbed.written or name in stubbed.kept)
                    ],
                    "written": managed,
                }
                receipt_changed = True
        if receipt_changed:
            _write_receipt_doc(root, doc)

    return tuple(results[target] for target in sorted(active))


def write_stubs(
    root: Path,
    *,
    home: Home,
    offline: bool = False,
    config: Path | None = None,
    lock_path: Path | None = None,
    table: Mapping[str, object] | None = None,
    lock: Lock | None = None,
    catalogue: Catalogue | None = None,
    banner: str = DEFAULT_STUB_BANNER,
) -> tuple[Stubbed, ...]:
    """Reconcile all active stub targets declared in `[toolroom.stubs]`.

    Never falls back implicitly to `("python",)` when `[toolroom.stubs]` has
    no active targets. Targets explicitly set to `""` have their managed
    files removed.
    """
    cfg = read_table(root, path=config) if table is None else table
    configured = parse_stub_targets(cfg)
    for target, out_rel in sorted(configured.items()):
        if not out_rel:
            remove_target_stubs(root, target)
    active = {target: out_rel for target, out_rel in configured.items() if out_rel}
    if not active:
        return ()
    return _write_targets(
        root,
        active,
        cfg=cfg,
        home=home,
        offline=offline,
        lock_path=lock_path,
        lock=lock,
        catalogue=catalogue,
        banner=banner,
    )


def write_target_stubs(
    root: Path,
    target: str,
    *,
    home: Home,
    default_dir: str = "",
    offline: bool = False,
    config: Path | None = None,
    lock_path: Path | None = None,
    banner: str = DEFAULT_STUB_BANNER,
) -> Stubbed:
    """Reconcile a single stub *target*, falling back to *default_dir*.

    If `[toolroom.stubs]` explicitly sets *target* to `""`, managed files for
    *target* are removed and an empty `Stubbed(target, "", ...)` is returned
    with any deleted paths in `removed`.
    """
    if target not in STUB_TARGETS:
        known = ", ".join(KNOWN_STUB_TARGETS)
        raise TableError(
            f"unknown stub target {target!r}; supported targets are {known}",
            code="unknown_stub_target",
        )
    cfg = read_table(root, path=config)
    configured = parse_stub_targets(cfg)
    if target in configured:
        out_rel = configured[target]
    else:
        fallback = default_dir or STUB_TARGETS[target].default_dir
        out_rel = normalize_stub_relpath(fallback, where=f"[{TABLE}.stubs].{target}")
    if not out_rel:
        removed = remove_target_stubs(root, target)
        return Stubbed(target, "", (), (), {}, removed)
    (result,) = _write_targets(
        root,
        {target: out_rel},
        cfg=cfg,
        home=home,
        offline=offline,
        lock_path=lock_path,
        lock=None,
        catalogue=None,
        banner=banner,
    )
    return result


def check_stubs(
    root: Path,
    *,
    home: Home,
    offline: bool = False,
    config: Path | None = None,
    lock_path: Path | None = None,
    banner: str = DEFAULT_STUB_BANNER,
) -> dict[str, str]:
    """Verify every active target in `[toolroom.stubs]` against lock and disk.

    Returns `{target: ""}` when healthy, or `{target: problem}` describing
    missing, drifted, or unexpected stub files.
    """
    cfg = read_table(root, path=config)
    configured = parse_stub_targets(cfg)
    active = {target: out_rel for target, out_rel in configured.items() if out_rel}
    if not active:
        return {}
    eff_lock = lock_path if lock_path is not None else root / LOCK_FILE
    if not eff_lock.is_file():
        return dict.fromkeys(sorted(active), f"{eff_lock}: not found")
    lock = Lock.load(eff_lock)
    locked_names = sorted(lock.tools)
    observations: dict[str, Observation] = {}
    if locked_names:
        listing = Catalogue.from_table(root, cfg, home=home, offline=offline)
        observations, _ = _resolve_observations(listing, lock)

    results: dict[str, str] = {}
    for target, out_rel in sorted(active.items()):
        files, _, declared = _render_python_files(out_rel, observations, banner=banner)
        problems: list[str] = []
        for rel, expected in sorted(files.items()):
            path = root / rel
            if not path.is_file():
                problems.append(f"missing {rel}")
            elif path.read_text(encoding="utf-8") != expected:
                problems.append(f"drifted {rel}")
        stubs_dir = _python_stubs_dir(root, out_rel)
        if stubs_dir.is_dir():
            declared_set = set(declared)
            for extra in sorted(stubs_dir.glob("*.pyi")):
                if extra.stem != "__init__" and extra.stem not in declared_set:
                    pkg_path = "/".join(PYTHON_STUBS_PACKAGE)
                    problems.append(
                        f"unexpected {out_rel}/{pkg_path}/stubs/{extra.stem}.pyi"
                    )
        results[target] = "; ".join(problems)

    return results


def check_target_stubs(
    root: Path, target: str, *, default_dir: str = ""
) -> tuple[int, str, str]:
    """Fast presence check for one target (used by `fm env.check`).

    Returns `(count, out_rel, problem)`. Returns `(0, "", "")` when disabled
    via `""`, when config or lock cannot be read, when `index = ""`, or when
    `toolroom.lock` does not exist.
    """
    if target not in STUB_TARGETS:
        return 0, "", ""
    try:
        table = read_table(root)
        configured = parse_stub_targets(table)
    except TableError:
        return 0, "", ""
    if "index" in table:
        declared = table["index"]
        if not isinstance(declared, str) or not declared:
            return 0, "", ""
    if target in configured:
        out_rel = configured[target]
    else:
        fallback = default_dir or STUB_TARGETS[target].default_dir
        try:
            out_rel = normalize_stub_relpath(
                fallback, where=f"[{TABLE}.stubs].{target}"
            )
        except TableError:
            return 0, "", ""
    if not out_rel:
        return 0, "", ""
    lock_file = root / LOCK_FILE
    if not lock_file.is_file():
        return 0, "", ""
    try:
        Lock.load(lock_file)
    except ValueError:
        return 0, "", ""
    stubs_dir = _python_stubs_dir(root, out_rel)
    count = (
        sum(1 for p in stubs_dir.glob("*.pyi") if p.stem != "__init__")
        if stubs_dir.is_dir()
        else 0
    )
    if count:
        return count, out_rel, ""
    return (
        0,
        out_rel,
        f"MISSING; run `toolroom stubs --restub` to write them into {out_rel}/",
    )


def target_stubs_current(root: Path, target: str, *, default_dir: str = "") -> str:
    """Fast sync check for one target; returns `""` when current or disabled."""
    if target not in STUB_TARGETS:
        return ""
    try:
        table = read_table(root)
        configured = parse_stub_targets(table)
    except TableError:
        return ""
    if target in configured:
        out_rel = configured[target]
    else:
        fallback = default_dir or STUB_TARGETS[target].default_dir
        try:
            out_rel = normalize_stub_relpath(
                fallback, where=f"[{TABLE}.stubs].{target}"
            )
        except TableError:
            return ""
    if not out_rel:
        return ""
    lock_file = root / LOCK_FILE
    if not lock_file.is_file():
        return ""
    try:
        lock = Lock.load(lock_file)
    except (OSError, ValueError):
        return ""
    host = host_key()
    if lock.on_host(host) and not (root / out_rel).is_dir():
        return f"no stubs in {out_rel}/"
    return ""


def stubs_current(
    root: Path, *, config: Path | None = None, lock_path: Path | None = None
) -> str:
    """Fast sync check across configured `[toolroom.stubs]` targets."""
    try:
        table = read_table(root, path=config)
        configured = parse_stub_targets(table)
    except TableError:
        return ""
    active = {target: out_rel for target, out_rel in configured.items() if out_rel}
    if not active:
        return ""
    eff_lock = lock_path if lock_path is not None else root / LOCK_FILE
    if not eff_lock.is_file():
        return ""
    try:
        lock = Lock.load(eff_lock)
    except (OSError, ValueError):
        return ""
    host = host_key()
    if not lock.on_host(host):
        return ""
    for _, out_rel in sorted(active.items()):
        if not (root / out_rel).is_dir():
            return f"no stubs in {out_rel}/"
    return ""


_SECTION_RE = re.compile(r"^\s*\[([^\]]+)\]\s*(?:#.*)?$")
_KEY_LINE_RE = re.compile(
    r'^([ \t]*)([A-Za-z0-9_-]+|"[^"]+"|\'[^\']+\')([ \t]*=[ \t]*)(.*)$'
)
_INLINE_TABLE_RE = re.compile(r"^\{(.*)\}([ \t]*(?:#.*)?)$")


def _toml_quote(value: str) -> str:
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def _split_inline_comment(rhs: str) -> tuple[str, str]:
    in_double = False
    in_single = False
    escaped = False
    for idx, ch in enumerate(rhs):
        if escaped:
            escaped = False
            continue
        if in_double:
            if ch == "\\":
                escaped = True
            elif ch == '"':
                in_double = False
            continue
        if in_single:
            if ch == "'":
                in_single = False
            continue
        if ch == '"':
            in_double = True
        elif ch == "'":
            in_single = True
        elif ch == "#":
            return rhs[:idx].rstrip(), " " + rhs[idx:]
    return rhs.rstrip(), ""


def _split_inline_items(body: str) -> list[str]:
    items: list[str] = []
    start = 0
    in_double = False
    in_single = False
    escaped = False
    for idx, ch in enumerate(body):
        if escaped:
            escaped = False
            continue
        if in_double:
            if ch == "\\":
                escaped = True
            elif ch == '"':
                in_double = False
            continue
        if in_single:
            if ch == "'":
                in_single = False
            continue
        if ch == '"':
            in_double = True
        elif ch == "'":
            in_single = True
        elif ch == ",":
            piece = body[start:idx].strip()
            if piece:
                items.append(piece)
            start = idx + 1
    tail = body[start:].strip()
    if tail:
        items.append(tail)
    return items


def _strip_key_quotes(raw_key: str) -> str:
    if len(raw_key) >= 2 and raw_key[0] == raw_key[-1] and raw_key[0] in ('"', "'"):
        return raw_key[1:-1]
    return raw_key


def _collapse_excess_blanks(lines: list[str]) -> list[str]:
    out: list[str] = []
    blanks = 0
    for line in lines:
        if line.strip() == "":
            blanks += 1
            if blanks <= 1:
                out.append(line)
        else:
            blanks = 0
            out.append(line)
    return out


def _patch_inline_stubs(
    line: str,
    add_norm: Mapping[str, str],
    remove_set: set[str],
) -> str | None:
    """Return patched `stubs = { ... }` line, or `None` if emptied."""
    key_match = _KEY_LINE_RE.match(line)
    assert key_match is not None
    indent, key, eq, rhs = key_match.groups()
    inline_match = _INLINE_TABLE_RE.match(rhs.strip())
    if inline_match is None:
        raise TableError(
            f"[toolroom].stubs inline definition {rhs.strip()!r} must be a"
            " single-line TOML table",
            code="invalid_toml",
        )
    body, comment = inline_match.groups()
    entries: list[tuple[str, str]] = []
    for item in _split_inline_items(body):
        item_match = _KEY_LINE_RE.match(item)
        if item_match is None:
            raise TableError(
                f"[toolroom].stubs inline entry cannot be parsed: {item!r}",
                code="invalid_toml",
            )
        _, item_key, _, item_rhs = item_match.groups()
        unquoted = _strip_key_quotes(item_key)
        if unquoted in remove_set:
            continue
        if unquoted in add_norm:
            entries.append((item_key, _toml_quote(add_norm[unquoted])))
        else:
            entries.append((item_key, item_rhs.strip()))
    seen = {_strip_key_quotes(k) for k, _ in entries}
    for target, val in add_norm.items():
        if target not in seen:
            entries.append((target, _toml_quote(val)))
    if not entries:
        return None
    inner = ", ".join(f"{k} = {v}" for k, v in entries)
    trailing = f" {comment.strip()}" if comment.strip() else ""
    return f"{indent}{key}{eq}{{ {inner} }}{trailing}"


def _find_section_range(lines: list[str], section_name: str) -> tuple[int, int] | None:
    start: int | None = None
    for idx, line in enumerate(lines):
        match = _SECTION_RE.match(line)
        if match is None:
            continue
        header = match.group(1).strip()
        if start is not None:
            return start, idx
        if header == section_name:
            start = idx
    if start is not None:
        return start, len(lines)
    return None


def _validate_patched_toml(text: str) -> None:
    try:
        parsed = tomllib.loads(text)
    except tomllib.TOMLDecodeError as error:
        raise TableError(
            f"patched TOML is invalid: {error}",
            code="invalid_toml",
        ) from error
    table: object = parsed.get(TABLE, {})
    if not isinstance(table, dict):
        raise TableError(
            f"[{TABLE}] is {type(table).__name__} ({table!r}); expected a table",
            code="invalid_type",
        )
    validate_table(table, where=f"[{TABLE}]")


def patch_stub_targets_toml(
    text: str,
    *,
    add: Mapping[str, str] | None = None,
    remove: Iterable[str] = (),
) -> str:
    """Surgically update `[toolroom.stubs]` in *text* using only the stdlib.

    Preserves comments, formatting, and unrelated tables. Validates both the
    input and patched output via `tomllib.loads` and `validate_table`.

    Raises:
        TableError: on invalid TOML, unknown targets, invalid stub paths, or
            overlap between *add* and *remove*.
    """
    try:
        tomllib.loads(text)
    except tomllib.TOMLDecodeError as error:
        raise TableError(f"not TOML: {error}", code="invalid_toml") from error

    known = ", ".join(KNOWN_STUB_TARGETS)
    add_norm: dict[str, str] = {}
    for target, raw_path in (add or {}).items():
        if target not in KNOWN_STUB_TARGETS:
            raise TableError(
                f"[{TABLE}.stubs]: unknown stub target {target!r};"
                f" supported targets are {known}",
                code="unknown_stub_target",
            )
        add_norm[target] = normalize_stub_relpath(
            raw_path, where=f"[{TABLE}.stubs].{target}"
        )
    remove_list = list(dict.fromkeys(remove))
    for target in remove_list:
        if target not in KNOWN_STUB_TARGETS:
            raise TableError(
                f"[{TABLE}.stubs]: unknown stub target {target!r};"
                f" supported targets are {known}",
                code="unknown_stub_target",
            )
    overlap = sorted(set(add_norm) & set(remove_list))
    if overlap:
        raise TableError(
            f"[{TABLE}.stubs]: cannot both add and remove {', '.join(overlap)}",
            code="conflicting_stub_patch",
        )
    remove_set = set(remove_list)

    if not add_norm and not remove_set:
        _validate_patched_toml(text)
        return text

    lines = text.splitlines()
    stubs_span = _find_section_range(lines, f"{TABLE}.stubs")
    toolroom_span = _find_section_range(lines, TABLE)

    if stubs_span is not None:
        start, end = stubs_span
        body = lines[start + 1 : end]
        new_body: list[str] = []
        updated_keys: set[str] = set()
        remaining_kv = 0
        for line in body:
            key_match = _KEY_LINE_RE.match(line)
            if key_match is None:
                new_body.append(line)
                continue
            indent, raw_key, eq, rhs = key_match.groups()
            key = _strip_key_quotes(raw_key)
            if key in remove_set:
                continue
            if key in add_norm:
                _, comment = _split_inline_comment(rhs)
                new_body.append(
                    f"{indent}{raw_key}{eq}{_toml_quote(add_norm[key])}{comment}"
                )
                updated_keys.add(key)
                remaining_kv += 1
            else:
                new_body.append(line)
                remaining_kv += 1
        missing = [t for t in add_norm if t not in updated_keys]
        if missing:
            insert_at = len(new_body)
            while insert_at > 0 and new_body[insert_at - 1].strip() == "":
                insert_at -= 1
            additions = [f"{t} = {_toml_quote(add_norm[t])}" for t in missing]
            new_body = [*new_body[:insert_at], *additions, *new_body[insert_at:]]
            remaining_kv += len(additions)
        if remaining_kv == 0:
            # Drop the now-empty [toolroom.stubs] header cleanly.
            kept_comments = [ln for ln in new_body if ln.strip() != ""]
            result_lines = _collapse_excess_blanks(
                [*lines[:start], *kept_comments, *lines[end:]]
            )
        else:
            result_lines = [*lines[: start + 1], *new_body, *lines[end:]]
    elif toolroom_span is not None:
        start, end = toolroom_span
        inline_idx: int | None = None
        for idx in range(start + 1, end):
            key_match = _KEY_LINE_RE.match(lines[idx])
            if (
                key_match is not None
                and _strip_key_quotes(key_match.group(2)) == "stubs"
            ):
                inline_idx = idx
                break
        if inline_idx is not None:
            patched = _patch_inline_stubs(lines[inline_idx], add_norm, remove_set)
            if patched is None:
                result_lines = _collapse_excess_blanks(
                    [*lines[:inline_idx], *lines[inline_idx + 1 :]]
                )
            else:
                result_lines = [
                    *lines[:inline_idx],
                    patched,
                    *lines[inline_idx + 1 :],
                ]
        elif add_norm:
            insert_at = end
            while insert_at > start + 1 and lines[insert_at - 1].strip() == "":
                insert_at -= 1
            block = [
                "",
                f"[{TABLE}.stubs]",
                *(f"{t} = {_toml_quote(v)}" for t, v in add_norm.items()),
            ]
            trailing = lines[insert_at:]
            if trailing and trailing[0].strip() != "":
                block.append("")
            result_lines = [*lines[:insert_at], *block, *trailing]
        else:
            result_lines = lines
    elif add_norm:
        result_lines = list(lines)
        while result_lines and result_lines[-1].strip() == "":
            result_lines.pop()
        if result_lines:
            result_lines.append("")
        result_lines.append(f"[{TABLE}.stubs]")
        for target, value in add_norm.items():
            result_lines.append(f"{target} = {_toml_quote(value)}")
    else:
        result_lines = lines

    result = ("\n".join(result_lines).rstrip("\n") + "\n") if result_lines else ""
    _validate_patched_toml(result)
    return result
