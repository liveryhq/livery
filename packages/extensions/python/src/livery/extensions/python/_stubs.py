"""Python `.pyi` stub generation under `typings/` for locked toolroom tools.

Owned by the python extension so Python repositories automatically
refresh `typings/livery/tools_stubs/stubs/` and `handles.pyi` on `fm sync`,
`fm toolroom.lock`, `fm toolroom.add`, and `fm toolroom.restub`, while
non-Python repositories (C++, Astro, Rust) generate no Python stubs.
"""

from __future__ import annotations

import hashlib
import json
import platform
import shutil
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from livery.footman import Failed, fail, prog
from livery.toolroom import (
    DOWNLOAD_KINDS,
    LOCK_FILE,
    Catalogue,
    CatalogueError,
    Lock,
    LockError,
    Observation,
    RecordError,
    TableError,
    host_key,
    index_source,
    python_class_name,
    read_table,
    records_source,
    render_python_observation,
    source_mark,
    version_key,
)
from livery.workshop import store_home

TYPINGS = "typings"
"""The directory under the repository root holding the workspace's tool stubs."""

TYPINGS_PACKAGE = ("livery", "tools_stubs")
"""Namespace under `TYPINGS` holding `stubs/` and `handles.pyi`."""

STUBS_RECEIPT = ".workshop/state/stubs.json"
"""The receipt naming the lock and catalogue fingerprint of the last stub write."""


@dataclass(frozen=True)
class Stubbed:
    """What writing the workspace's tool stubs did.

    Attributes:
        written: Tools whose stub was written or updated on disk.
        kept: Tools whose stub on disk already matched and was untouched.
        skipped: Tools that could not be rendered, each to why.
        removed: Stale stub files removed because their tool left the lock.
    """

    written: tuple[str, ...]
    kept: tuple[str, ...]
    skipped: dict[str, str]
    removed: tuple[str, ...]


def typings_dir(root: Path) -> Path:
    """The workspace's typing stubs directory."""
    return root / TYPINGS


def stubs_dir(root: Path) -> Path:
    """Where each tool's generated stub lives under `typings/`."""
    return typings_dir(root).joinpath(*TYPINGS_PACKAGE, "stubs")


def handles_path(root: Path) -> Path:
    """The `handles.pyi` module beside the stubs, declaring the typed handles."""
    return typings_dir(root).joinpath(*TYPINGS_PACKAGE) / "handles.pyi"


def stubs_present(root: Path) -> int:
    """How many tool stubs sit under `typings/` right now."""
    directory = stubs_dir(root)
    if not directory.is_dir():
        return 0
    return sum(1 for path in directory.glob("*.pyi") if path.stem != "__init__")


def _stubs_receipt_path(root: Path) -> Path:
    return root / STUBS_RECEIPT


def _lock_digest(root: Path) -> str:
    return "sha256:" + hashlib.sha256((root / LOCK_FILE).read_bytes()).hexdigest()


def _stubs_standing(root: Path, mark: str, locked: list[str]) -> Stubbed | None:
    """The last write's answer when the lock, catalogue mark, and files stand."""
    try:
        held = json.loads(_stubs_receipt_path(root).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(held, dict) or held.get("schema") != 1:
        return None
    if held.get("source") != mark or held.get("lock") != _lock_digest(root):
        return None
    if held.get("locked") != locked:
        return None
    written = held.get("written")
    if not isinstance(written, list) or not all(isinstance(n, str) for n in written):
        return None
    if written != locked:
        return None
    present = {p.stem for p in stubs_dir(root).glob("*.pyi")} - {"__init__"}
    if present != set(written) or not handles_path(root).is_file():
        return None
    return Stubbed((), tuple(written), {}, ())


def _write_stubs_receipt(
    root: Path, mark: str, locked: list[str], written: list[str]
) -> None:
    path = _stubs_receipt_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    document = {
        "schema": 1,
        "source": mark,
        "lock": _lock_digest(root),
        "locked": locked,
        "written": written,
    }
    path.write_text(json.dumps(document, indent=2) + "\n", encoding="utf-8")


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


def _write_if_changed(path: Path, text: str) -> None:
    if path.is_file() and path.read_text(encoding="utf-8") == text:
        return
    path.write_text(text, encoding="utf-8")


def handles_index(names: list[str]) -> str:
    """The `handles.pyi` module declaring the typed handles of *names*."""
    lines = [
        f"# Rendered by `{prog()} toolroom.restub`: the handles this workspace",
        "# locks. Do not edit by hand.",
        "from livery.tools import Result",
    ]
    lines += [
        f"from livery.tools_stubs.stubs.{name} import"
        f" {python_class_name(name)} as {python_class_name(name)}"
        for name in names
    ]
    lines.append("")
    lines += [f"{name}: {python_class_name(name)}[Result]" for name in names]
    return "\n".join(lines) + "\n"


def _read_workspace_table(root: Path) -> dict[str, object]:
    try:
        return read_table(root)
    except TableError as error:
        fail(str(error))


def _load_lock(root: Path) -> Lock | None:
    path = root / LOCK_FILE
    if not path.is_file():
        return None
    try:
        return Lock.load(path)
    except LockError as error:
        fail(str(error))


def _has_index(table: dict[str, object]) -> bool:
    if "index" not in table:
        return True
    declared = table["index"]
    return isinstance(declared, str) and bool(declared)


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


def write_stubs(root: Path, *, offline: bool = False) -> Stubbed:
    """Write the `.pyi` stubs of the locked tools into `typings/`."""
    table = _read_workspace_table(root)
    try:
        source = index_source(table, root)
    except CatalogueError as error:
        fail(str(error))
    local = records_source(table, root)
    lock = _load_lock(root)
    locked = dict(lock.tools) if lock is not None else {}
    shutil.rmtree(typings_dir(root).joinpath("livery", "toolroom"), ignore_errors=True)
    shutil.rmtree(
        typings_dir(root).joinpath(*TYPINGS_PACKAGE, "tools"), ignore_errors=True
    )
    directory = stubs_dir(root)
    directory.mkdir(parents=True, exist_ok=True)
    seen: str | None = None
    if locked:
        try:
            seen = source_mark(source)
            if local is not None:
                seen = f"{seen}+{source_mark(str(local))}"
        except CatalogueError as error:
            fail(str(error))
        standing = _stubs_standing(root, seen, sorted(locked))
        if standing is not None:
            return standing
    listing: Catalogue | None = None
    if locked:
        try:
            listing = Catalogue.from_table(
                root, table, home=store_home(), offline=offline
            )
        except CatalogueError as error:
            fail(str(error))
    written: list[str] = []
    kept: list[str] = []
    skipped: dict[str, str] = {}
    declared: list[str] = []
    for name in sorted(locked):
        entry = locked[name]
        version = entry.version
        assert listing is not None
        if _no_command(listing, name, version):
            continue
        try:
            obs = _observation_for(listing, name, version, allow_nearest=entry.env)
        except CatalogueError as error:
            if error.__cause__ is not None:
                fail(str(error))
            skipped[name] = str(error)
            continue
        text = render_python_observation(name, obs)
        path = directory / f"{name}.pyi"
        if path.is_file() and path.read_text(encoding="utf-8") == text:
            kept.append(name)
        else:
            path.write_text(text, encoding="utf-8")
            written.append(name)
        declared.append(name)
    removed: list[str] = []
    for stale in sorted(directory.glob("*.pyi")):
        if stale.stem != "__init__" and stale.stem not in declared:
            stale.unlink()
            removed.append(stale.stem)
    _write_if_changed(directory / "__init__.pyi", "")
    _write_if_changed(handles_path(root), handles_index(declared))
    if seen is not None:
        _write_stubs_receipt(root, seen, sorted(locked), declared)
    return Stubbed(tuple(written), tuple(kept), skipped, tuple(removed))


def stub_lines(root: Path, *, offline: bool = False, strict: bool = True) -> list[str]:
    """Write the stubs and return status lines for `sync` and lock verbs."""
    if strict:
        made = write_stubs(root, offline=offline)
    else:
        try:
            made = write_stubs(root, offline=offline)
        except Failed as refusal:
            return [f"  stubs: not written: {refusal}"]
    held = len(made.written) + len(made.kept)
    line = f"  stubs: {held} in {TYPINGS}/"
    if made.written:
        line += f", wrote {len(made.written)}"
    if made.removed:
        line += f", removed {', '.join(made.removed)}"
    lines = [line]
    lines += [f"  stubs: {name}: {why}" for name, why in made.skipped.items()]
    return lines


def check_stubs(root: Path) -> tuple[list[str], list[str]]:
    """Verify `typings/` stubs for `fm env.check`; returns ``(ok_lines, problems)``."""
    try:
        table = read_table(root)
    except TableError:
        return [], []
    if not _has_index(table):
        return [], []
    lock_file = root / LOCK_FILE
    if not lock_file.is_file():
        return [], []
    try:
        Lock.load(lock_file)
    except LockError:
        return [], []
    held = stubs_present(root)
    if held:
        return [f"  stubs: {held} in {TYPINGS}/"], []
    return [], [
        f"stubs: MISSING; run `{prog()} toolroom.restub` to write them into {TYPINGS}/"
    ]


def stubs_current(root: Path) -> str:
    """Return why `typings/` is missing for this host's lock, or empty if current."""
    lock_file = root / LOCK_FILE
    if not lock_file.is_file():
        return ""
    try:
        lock = Lock.load(lock_file)
    except (LockError, OSError):
        return ""
    host = host_key(platform.system(), platform.machine())
    if lock.on_host(host) and not typings_dir(root).is_dir():
        return f"no stubs in {TYPINGS}/"
    return ""


def post_sync_hooks(
    root: Path,
) -> tuple[Callable[..., list[str]], ...]:
    """Workspace query answer for `toolroom.post-sync`."""
    _ = root
    return (stub_lines,)


def check_hooks(
    root: Path,
) -> tuple[Callable[[Path], tuple[list[str], list[str]]], ...]:
    """Workspace query answer for `toolroom.check`."""
    _ = root
    return (check_stubs,)


def current_hooks(
    root: Path,
) -> tuple[Callable[[Path], str], ...]:
    """Workspace query answer for `toolroom.current`."""
    _ = root
    return (stubs_current,)
