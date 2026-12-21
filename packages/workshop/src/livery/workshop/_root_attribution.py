"""Which packages a change to a file outside every package is about.

The affected engine ([livery.workshop._graph.affected_from_paths][])
reads a changed root file as affecting everything, since the root
files configure every gate. Adding or removing a package changes root
files too: the composed `pyproject.toml` names the member, CODEOWNERS
its directory, `uv.lock` its entry. This module attributes such a
change to the packages it is about, so the package's own gate runs and
the others' do not.

A root file's change is explained by the package set when removing
every entry that names an added or removed package, from both
versions, leaves the same text. `uv.lock`'s change is attributed per
member: each workspace member whose resolved closure differs is
affected, and the root project's own change must lie inside the
closures of affected members. Anything else is unexplained, and the
caller runs everything, as before.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import re
import tomllib
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

from livery import git
from livery.workshop._packages import (
    PACKAGES_DIR,
    SKIP_DIRS,
    Package,
    raw_package_roots,
)

#: The lock every python member resolves through.
LOCK = "uv.lock"


def _normalize_relpath(raw: str) -> str:
    """Normalise a relative path without stripping leading dots from dotfiles."""
    norm = raw.replace("\\", "/")
    while norm.startswith(("./", "/")):
        norm = norm[2:] if norm.startswith("./") else norm[1:]
    return "" if norm == "." else norm


@dataclass(frozen=True)
class Delta:
    """The packages that exist on one side of a change and not the other.

    Attributes:
        added: The packages the change adds, as discovery sees them now.
        removed: The removed packages' paths and distribution names,
            as their contracts said before the change.
        extra_tokens: Additional extension names and module prefixes
            declared by added or removed packages.
    """

    added: tuple[Package, ...]
    removed: tuple[tuple[str, str], ...]
    extra_tokens: tuple[str, ...] = ()

    @property
    def tokens(self) -> tuple[str, ...]:
        """Every path, distribution, and extension token naming a delta package."""
        names = [
            token for package in self.added for token in (package.path, package.name)
        ]
        names += [token for path, name in self.removed for token in (path, name)]
        names += list(self.extra_tokens)
        return tuple(dict.fromkeys(token for token in names if token))

    def holds(self, path: str) -> bool:
        """Whether *path* lies under a removed package's directory."""
        return any(path.startswith(f"{removed}/") for removed, _ in self.removed)


def _extension_decl_tokens(ext_name: str, text: str) -> tuple[str, ...]:
    """Extract workshop extension name and plugin module from ``extension.toml``."""
    out: list[str] = []
    clean_name = ext_name.strip()
    if clean_name:
        out.append(clean_name)
    if text:
        try:
            data = tomllib.loads(text)
        except tomllib.TOMLDecodeError:
            data = {}
        ext_tbl = data.get("extension")
        if isinstance(ext_tbl, Mapping):
            plugin = str(ext_tbl.get("plugin") or "").strip()
            if plugin:
                out.append(plugin)
    return tuple(out)


def _roots_at(root: Path, before: str) -> tuple[str, ...]:
    """Union of current package roots and those configured at *before*."""
    roots: list[str] = list(raw_package_roots(root))
    text = git.file_at(root, before, "workshop.toml")
    if text:
        try:
            data = tomllib.loads(text)
        except tomllib.TOMLDecodeError:
            data = {}
        workspace = data.get("workspace")
        if isinstance(workspace, dict) and isinstance(
            workspace.get("package-roots"), list
        ):
            for entry in workspace["package-roots"]:
                if isinstance(entry, str):
                    norm = entry.strip().replace("\\", "/").strip("/")
                    if norm and norm not in roots:
                        roots.append(norm)
    return tuple(roots) or (PACKAGES_DIR,)


def package_delta(root: Path, before: str, packages: Iterable[Package]) -> Delta:
    """The packages added and removed between *before* and the working tree.

    One listing of *before*'s tree answers which contracts existed
    then; a package's contract sits at ``<package.path>/workshop.toml``
    at any folder depth under any configured package root, stopping at
    the first ``workshop.toml`` along each branch.
    """
    search_roots = _roots_at(root, before)
    listed = git.run(root, "ls-tree", "-r", "--name-only", before, "--", *search_roots)
    candidates = sorted(
        (
            line.removesuffix("/workshop.toml")
            for line in listed.splitlines()
            if line.endswith("/workshop.toml")
            and not any(
                part.startswith(".") or part in SKIP_DIRS
                for part in line.removesuffix("/workshop.toml").split("/")
            )
        ),
        key=lambda path: (path.count("/"), path),
    )
    contracts: set[str] = set()
    for pkg_path in candidates:
        probe = pkg_path
        nested = False
        while "/" in probe:
            probe = probe.rsplit("/", 1)[0]
            if probe in contracts:
                nested = True
                break
        if not nested:
            contracts.add(pkg_path)
    now = list(packages)
    present = {package.path for package in now}
    added = tuple(package for package in now if package.path not in contracts)
    extra: list[str] = []
    for package in added:
        for decl in sorted(
            package.directory.rglob("extension.toml"),
            key=lambda p: p.as_posix(),
        ):
            with contextlib.suppress(OSError):
                extra.extend(
                    _extension_decl_tokens(
                        decl.parent.name, decl.read_text(encoding="utf-8")
                    )
                )
    listed_lines = listed.splitlines()
    removed: list[tuple[str, str]] = []
    for path in sorted(contracts - present):
        try:
            contract = tomllib.loads(git.file_at(root, before, f"{path}/workshop.toml"))
        except tomllib.TOMLDecodeError:
            contract = {}
        removed.append((path, str(contract.get("name") or "")))
        for line in listed_lines:
            if line.startswith(f"{path}/") and line.endswith("/extension.toml"):
                parent_name = line.removesuffix("/extension.toml").rsplit("/", 1)[-1]
                extra.extend(
                    _extension_decl_tokens(parent_name, git.file_at(root, before, line))
                )
    return Delta(added, tuple(removed), tuple(extra))


def _boundary(token: str) -> str:
    """*token* as a pattern that does not match inside a longer name."""
    return rf"(?<![\w.-]){re.escape(token)}(?![\w.-])"


def _without(text: str, tokens: tuple[str, ...]) -> str:
    """*text* with every entry naming one of *tokens* removed, whitespace dropped.

    A quoted entry naming a token goes on its own, so a list on one
    line keeps its other entries; a line that still names a token
    after that (a table key, a CODEOWNERS or ignore line) goes whole.
    Whitespace is dropped and commas collapsed, so the list a removal
    leaves reads the same as one that never held the entry.
    """
    for token in tokens:
        text = re.sub(rf'"/?{re.escape(token)}(?:[/\[][^"]*)?"', "", text)
    patterns = [re.compile(_boundary(token)) for token in tokens]
    kept = [
        line
        for line in text.splitlines()
        if not any(pattern.search(line) for pattern in patterns)
    ]
    flat = re.sub(r"\s+", "", "\n".join(kept))
    flat = re.sub(r",+", ",", flat)
    return re.sub(r"\[,", "[", re.sub(r",\]", "]", flat))


def explained(before: str, now: str, delta: Delta) -> bool:
    """Whether a root file's change names only *delta*'s packages."""
    tokens = delta.tokens
    if not tokens:
        return False
    return _without(before, tokens) == _without(now, tokens)


def _lock(text: str) -> dict[str, Any] | None:
    """The parsed lock, or None when there is none or it does not parse."""
    if not text:
        return None
    try:
        return tomllib.loads(text)
    except tomllib.TOMLDecodeError:
        return None


Node = tuple[str, str, str]


def _norm_name(name: str) -> str:
    """Normalize a Python distribution name to PEP 503 lowercase-hyphen form."""
    return re.sub(r"[-_.]+", "-", name).lower()


def _node(entry: Mapping[str, Any]) -> Node:
    """Locked entry identity: name, version, and canonical source JSON."""
    source = json.dumps(entry.get("source") or {}, sort_keys=True)
    return (str(entry.get("name", "")), str(entry.get("version", "")), source)


def _edges(entry: Mapping[str, Any]) -> list[str]:
    """Direct dependency distribution names across runtime, optional, and dev groups."""
    named = list(cast("list[dict[str, Any]]", entry.get("dependencies") or []))
    for section in ("optional-dependencies", "dev-dependencies"):
        groups = cast("dict[str, list[dict[str, Any]]]", entry.get(section) or {})
        for group in groups.values():
            named.extend(group)
    return [str(item.get("name", "")) for item in named]


def _traverse_closure(
    starts: Iterable[Mapping[str, Any]],
    by_name: Mapping[str, list[dict[str, Any]]],
) -> frozenset[Node]:
    """Transitive closure of locked entries reachable from *starts*."""
    seen: dict[Node, Mapping[str, Any]] = {}
    stack: list[Mapping[str, Any]] = []
    for entry in starts:
        key = _node(entry)
        if key not in seen:
            seen[key] = entry
            stack.append(entry)
    while stack:
        for name in _edges(stack.pop()):
            for entry in by_name.get(_norm_name(name), []):
                key = _node(entry)
                if key not in seen:
                    seen[key] = entry
                    stack.append(entry)
    return frozenset(seen)


def _closures(
    lock: dict[str, Any],
) -> tuple[dict[str, frozenset[Node]], frozenset[Node]]:
    """Each workspace member's resolved closure, by package path, and the root's.

    A node is a locked entry: name, version and source. A member is an
    entry whose source is ``editable`` (its path); the root is the
    ``virtual`` entry. Every dependency section counts: runtime, every
    extra, every development group.
    """
    entries = cast("list[dict[str, Any]]", lock.get("package") or [])
    by_name: dict[str, list[dict[str, Any]]] = {}
    for entry in entries:
        by_name.setdefault(_norm_name(str(entry.get("name", ""))), []).append(entry)

    members: dict[str, frozenset[Node]] = {}
    root: frozenset[Node] = frozenset()
    for entry in entries:
        source = cast("dict[str, Any]", entry.get("source") or {})
        if "editable" in source:
            path = _normalize_relpath(str(source["editable"]))
            members[path] = _traverse_closure((entry,), by_name)
        elif "virtual" in source:
            root = _traverse_closure((entry,), by_name)
    return members, root


@dataclass(frozen=True)
class LockClosures:
    """Parsed ``uv.lock`` resolution settings and per-member/per-distribution closures.

    Attributes:
        settings: Top-level lock keys outside ``package`` and ``manifest``.
        members: Resolved node closure per editable workspace member path.
        root: Resolved node closure of the virtual workspace root.
    """

    settings: Mapping[str, Any]
    members: Mapping[str, frozenset[Node]]
    root: frozenset[Node]
    _by_name: Mapping[str, list[dict[str, Any]]]

    def dist_closure(self, dist_name: str) -> frozenset[Node] | None:
        """Resolved lock closure starting at distribution *dist_name*, or ``None``."""
        if not dist_name:
            return None
        starts = self._by_name.get(_norm_name(dist_name))
        if not starts:
            return None
        return _traverse_closure(starts, self._by_name)


def parse_lock_closures(text: str) -> LockClosures | None:
    """Parse ``uv.lock`` text into resolution settings and per-member closures.

    Returns ``None`` when *text* is empty or fails to parse as TOML.
    """
    lock = _lock(text)
    if lock is None:
        return None
    settings = {
        key: lock[key] for key in sorted(lock) if key not in ("package", "manifest")
    }
    entries = cast("list[dict[str, Any]]", lock.get("package") or [])
    by_name: dict[str, list[dict[str, Any]]] = {}
    for entry in entries:
        by_name.setdefault(_norm_name(str(entry.get("name", ""))), []).append(entry)
    members, root = _closures(lock)
    return LockClosures(
        settings=settings,
        members=members,
        root=root,
        _by_name=by_name,
    )


def lock_affected(before: str, now: str, delta: Delta) -> set[str] | None:
    """The package paths whose resolution the lock's change moves; None for everything.

    Everything when either side does not parse, when anything beside
    the member list and the entries changed (the resolution's
    settings), or when the root project's closure changed outside the
    closures of the affected members: a tool only the root resolves
    configures every gate.
    """
    old, new = _lock(before), _lock(now)
    if old is None or new is None:
        return None
    settings = {key for key in (*old, *new) if key not in ("package", "manifest")}
    if any(old.get(key) != new.get(key) for key in settings):
        return None
    tokens = delta.tokens
    old_manifest = json.dumps(old.get("manifest") or {}, sort_keys=True)
    new_manifest = json.dumps(new.get("manifest") or {}, sort_keys=True)
    if old_manifest != new_manifest and (
        not tokens or _without(old_manifest, tokens) != _without(new_manifest, tokens)
    ):
        return None
    old_members, old_root = _closures(old)
    new_members, new_root = _closures(new)
    affected = {
        path
        for path in new_members
        if new_members[path] != old_members.get(path, frozenset())
    }
    covered: set[Node] = set()
    for path in affected | {path for path, _ in delta.removed}:
        covered |= new_members.get(path, frozenset())
        covered |= old_members.get(path, frozenset())
    moved = (old_root ^ new_root) - covered
    if moved:
        return None
    return affected


def uv_external_lock_hash(text: str) -> str:
    """Return a 16-hex SHA-256 digest of third-party distributions in ``uv.lock``.

    Excludes editable workspace members and the virtual workspace root so adding,
    removing, or version-bumping internal workspace packages neither invalidates
    ``Cache uv`` nor triggers a 3-OS ``warm-cache.yml`` run when external wheels
    did not move. Returns ``""`` when *text* is empty, unparseable, or holds no
    external distributions.
    """
    lock = _lock(text)
    if lock is None:
        return ""
    settings = {
        key: lock[key] for key in sorted(lock) if key not in ("package", "manifest")
    }
    entries = cast("list[dict[str, Any]]", lock.get("package") or [])
    external: list[dict[str, Any]] = []
    for entry in entries:
        source = entry.get("source")
        src_map = source if isinstance(source, Mapping) else {}
        if "editable" in src_map or "virtual" in src_map:
            continue
        external.append(
            {
                "name": _norm_name(str(entry.get("name", ""))),
                "version": str(entry.get("version", "")),
                "source": dict(src_map),
                "sdist": entry.get("sdist"),
                "wheels": entry.get("wheels"),
            }
        )
    if not external:
        return ""
    external.sort(
        key=lambda item: (
            item["name"],
            item["version"],
            json.dumps(item["source"], sort_keys=True),
        )
    )
    payload = json.dumps(
        {"settings": settings, "packages": external},
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()[:16]


def owner_package_for_build_task(
    root: Path,
    build_task: str,
    packages: tuple[Package, ...],
) -> str:
    """Resolve a dotted destination ``build-task`` to its owning package path."""
    task = build_task.strip()
    if not task:
        return ""
    ext_prefix = task.partition(".")[0].strip()
    if not ext_prefix:
        return ""

    from livery.workshop._extensions import extension_provider
    from livery.workshop._steps import BASE_EXTENSION, steps_by_name

    rec = steps_by_name().get(task)
    if rec is not None and rec.extension != BASE_EXTENSION:
        found = extension_provider(rec.extension, packages)
        if found:
            return found

    found_direct = extension_provider(ext_prefix, packages)
    if found_direct:
        return found_direct

    for pkg in packages:
        for decl in sorted(
            pkg.directory.rglob("extension.toml"),
            key=lambda p: p.as_posix(),
        ):
            if decl.parent.name == ext_prefix:
                return pkg.path
    return ""


def _owner_package_for_path(path_str: str, packages: tuple[Package, ...]) -> str:
    norm = _normalize_relpath(path_str).strip("/")
    if not norm:
        return ""
    best = ""
    for pkg in packages:
        if (norm == pkg.path or norm.startswith(pkg.path + "/")) and len(
            pkg.path
        ) > len(best):
            best = pkg.path
    return best


def _index_destinations(raw: object) -> dict[tuple[str, str], Mapping[str, Any]] | None:
    if raw is None:
        return {}
    if not isinstance(raw, Mapping):
        return None
    out: dict[tuple[str, str], Mapping[str, Any]] = {}
    for kind, entries in raw.items():
        if not isinstance(entries, list):
            return None
        for idx, item in enumerate(entries):
            if not isinstance(item, Mapping):
                return None
            name = str(item.get("name") or f"#{idx}").strip()
            out[(str(kind), name)] = item
    return out


def workshop_toml_affected(
    root: Path,
    before: str,
    now: str,
    delta: Delta,
    packages: tuple[Package, ...],
) -> set[str] | None:
    """Attribute a ``workshop.toml`` diff to owning packages for destinations/delta.

    Returns ``None`` (widen to full workspace) when any global setting outside
    *delta*-explained extension entries and attributable ``[[destinations.*]]``
    targets changed.
    """
    if explained(before, now, delta):
        return set()
    if not before or not now:
        return None
    try:
        old_data = tomllib.loads(before)
        new_data = tomllib.loads(now)
    except tomllib.TOMLDecodeError:
        return None
    if old_data == new_data:
        return None

    tokens = set(delta.tokens)
    delta_matched = False
    all_keys = set(old_data) | set(new_data)
    for key in all_keys:
        if key == "destinations":
            continue
        if key == "workspace":
            old_ws = old_data.get("workspace")
            new_ws = new_data.get("workspace")
            if not isinstance(old_ws, Mapping) or not isinstance(new_ws, Mapping):
                if old_ws != new_ws:
                    return None
                continue
            old_clean = dict(old_ws)
            new_clean = dict(new_ws)
            if old_clean == new_clean:
                continue
            old_raw_exts = old_clean.pop("extensions", None)
            new_raw_exts = new_clean.pop("extensions", None)
            if (old_raw_exts is not None and not isinstance(old_raw_exts, list)) or (
                new_raw_exts is not None and not isinstance(new_raw_exts, list)
            ):
                return None
            if (old_raw_exts is None) != (new_raw_exts is None) and not tokens:
                return None
            old_exts = [x for x in (old_raw_exts or []) if x not in tokens]
            new_exts = [x for x in (new_raw_exts or []) if x not in tokens]
            if len(old_exts) != len(old_raw_exts or []) or len(new_exts) != len(
                new_raw_exts or []
            ):
                delta_matched = True
            if old_exts != new_exts or old_clean != new_clean:
                return None
            continue
        if old_data.get(key) != new_data.get(key):
            if key in tokens:
                delta_matched = True
                continue
            return None

    old_dests = _index_destinations(old_data.get("destinations"))
    new_dests = _index_destinations(new_data.get("destinations"))
    if old_dests is None or new_dests is None:
        return None

    affected: set[str] = set()
    for dkey in set(old_dests) | set(new_dests):
        old_entry = old_dests.get(dkey)
        new_entry = new_dests.get(dkey)
        if old_entry == new_entry:
            continue
        entry_owners: set[str] = set()
        for candidate in (new_entry, old_entry):
            if candidate is None:
                continue
            bt = str(candidate.get("build-task") or "").strip()
            if bt:
                bt_owner = owner_package_for_build_task(root, bt, packages)
                if bt_owner:
                    entry_owners.add(bt_owner)
            p_raw = str(candidate.get("path") or "").strip()
            if p_raw:
                p_owner = _owner_package_for_path(p_raw, packages)
                if p_owner:
                    entry_owners.add(p_owner)
        if not entry_owners:
            return None
        affected |= entry_owners
    if not affected and not delta_matched:
        return None
    return affected
