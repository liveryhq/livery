"""Pure-stdlib package-root and path-discovery leaf helpers.

Kept in a leaf module with no other workshop imports so callers that
only need package roots, directory discovery, or node-to-package
mapping never pull in the workshop's wider module graph.
"""

from __future__ import annotations

import os
import tomllib
from collections.abc import Callable, Sequence
from pathlib import Path

#: The default directory workspace packages live under, relative to the root.
PACKAGES_DIR = "packages"

#: The variable the job runner sets for every entry it spawns, naming
#: the check leg (``check-ubuntu-latest-3.14``).
LEG_VARIABLE = "WORKSHOP_LEG"

#: The environment variable naming the CI trigger a process runs at:
#: ``pull-request``, ``merge``, ``scheduled`` or ``release``.
TRIGGER_VARIABLE = "WORKSHOP_TRIGGER"

#: The directories a package's tests or sources live under: the path before
#: the first of them names the package at any folder depth.
PACKAGE_TREES = frozenset({"tests", "src", "docs", "crates", "benches", "examples"})

#: The source/test/docs trees recognized by `package_of` consecutive-tree logic.
_NODE_TREES = frozenset({"tests", "src", "docs"})

#: Directory names skipped during package tree descent.
SKIP_DIRS = frozenset({"__pycache__", "node_modules", "build", "dist"})

#: Active package roots consulted by single-argument `package_of` calls.
_ACTIVE_PACKAGE_ROOTS: tuple[str, ...] = (PACKAGES_DIR,)

#: Stat-keyed cache for `raw_package_roots`: `(abspath, dev, ino, mtime_ns, size)`.
_RAW_PACKAGE_ROOTS_CACHE: dict[tuple[str, int, int, int, int], tuple[str, ...]] = {}


def set_active_package_roots(roots: Sequence[str] | None) -> tuple[str, ...]:
    """Set the active package roots used by 1-arg `package_of` calls.

    Returns the previous active roots tuple.
    """
    global _ACTIVE_PACKAGE_ROOTS
    previous = _ACTIVE_PACKAGE_ROOTS
    cleaned = tuple(r.strip("/") for r in (roots or ()) if r and r.strip("/"))
    _ACTIVE_PACKAGE_ROOTS = cleaned or (PACKAGES_DIR,)
    return previous


def _parse_raw_package_roots(contract: Path) -> tuple[str, ...]:
    try:
        data = tomllib.loads(contract.read_text("utf-8"))
    except (OSError, tomllib.TOMLDecodeError, UnicodeDecodeError):
        return (PACKAGES_DIR,)
    workspace = data.get("workspace")
    if not isinstance(workspace, dict):
        return (PACKAGES_DIR,)
    raw = workspace.get("package-roots")
    if not isinstance(raw, list) or not raw:
        return (PACKAGES_DIR,)
    cleaned: list[str] = []
    seen: set[str] = set()
    for entry in raw:
        if not isinstance(entry, str):
            return (PACKAGES_DIR,)
        norm = entry.strip().replace("\\", "/")
        if (
            not norm
            or norm.startswith("/")
            or norm.endswith("/")
            or (len(norm) >= 2 and norm[1] == ":" and norm[0].isalpha())
        ):
            return (PACKAGES_DIR,)
        parts = norm.split("/")
        if (
            not parts
            or "//" in norm
            or any(part in ("", ".", "..") or part.startswith(".") for part in parts)
        ):
            return (PACKAGES_DIR,)
        if norm in seen:
            return (PACKAGES_DIR,)
        seen.add(norm)
        cleaned.append(norm)
    return tuple(cleaned)


def raw_package_roots(root: Path) -> tuple[str, ...]:
    """Read ``[workspace] package-roots`` from *root*'s contract without raising.

    Falls back to ``("packages",)`` when ``workshop.toml`` is absent,
    malformed, or leaves ``package-roots`` unset or invalid, so early
    discovery never crashes before contract validation runs.
    """
    abs_contract = os.path.abspath(os.path.join(str(root), "workshop.toml"))
    try:
        st = os.stat(abs_contract)
    except OSError:
        return (PACKAGES_DIR,)
    stamp = (abs_contract, st.st_dev, st.st_ino, st.st_mtime_ns, st.st_size)
    cached = _RAW_PACKAGE_ROOTS_CACHE.get(stamp)
    if cached is not None:
        return cached
    roots = _parse_raw_package_roots(Path(abs_contract))
    _RAW_PACKAGE_ROOTS_CACHE[stamp] = roots
    return roots


def _is_skipped_dir(name: str) -> bool:
    """Whether directory *name* is skipped during package discovery."""
    return name.startswith(".") or name in SKIP_DIRS


def _is_package_root(
    directory: Path, is_package: Callable[[Path], bool] | None = None
) -> bool:
    """Whether *directory* holds a contract or is claimed by *is_package*."""
    if os.path.isfile(os.path.join(str(directory), "workshop.toml")):
        return True
    return is_package is not None and is_package(directory)


def _has_descendant_contract(
    directory: Path, *, is_package: Callable[[Path], bool] | None = None
) -> bool:
    """Whether any non-skipped descendant of *directory* is a package root."""
    stack = [str(directory)]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as entries:
                children = [
                    (entry.name, entry.path)
                    for entry in entries
                    if entry.is_dir() and not _is_skipped_dir(entry.name)
                ]
        except OSError:
            continue
        for name, child in children:
            if _is_package_root(Path(child), is_package):
                return True
            if name not in PACKAGE_TREES:
                stack.append(child)
    return False


def is_group(
    directory: Path, *, is_package: Callable[[Path], bool] | None = None
) -> bool:
    """Whether *directory* under a package root groups packages rather than being one.

    A group is not itself a package root and has at least one descendant
    directory that is one. Groups may nest to any depth.
    """
    if _is_package_root(directory, is_package):
        return False
    return _has_descendant_contract(directory, is_package=is_package)


def package_directories(
    root: Path,
    *,
    roots: Sequence[str] | None = None,
    is_package: Callable[[Path], bool] | None = None,
) -> tuple[Path, ...]:
    """List every directory under the configured roots that should hold a package.

    Walks each configured package root to arbitrary folder depth,
    stopping descent the moment a directory holds ``workshop.toml`` or is
    claimed by *is_package*. A directory that is not itself a package
    root and has a descendant that is one is a group directory and is
    descended into; one with no descendant package root is yielded as-is
    so unclaimed directories are surfaced by
    [livery.workshop.discover_packages][].

    Args:
        root: The workspace root.
        roots: Optional explicit root-relative package root directories;
            reads ``[workspace] package-roots`` from *root* when omitted.
        is_package: Optional predicate deciding whether a directory
            without ``workshop.toml`` is claimed as a package root.

    Returns:
        The directories, sorted by path; empty when none of the
        configured package roots exist under *root*.
    """
    pkg_roots = tuple(roots) if roots is not None else raw_package_roots(root)
    bases = [root / pkg_root for pkg_root in pkg_roots if (root / pkg_root).is_dir()]
    if not bases:
        return ()
    if is_package is None and (root / "workshop.toml").is_file():
        from livery.workshop._packages import (
            _make_is_package,  # pyright: ignore[reportPrivateUsage]
            _root_package_detectors,  # pyright: ignore[reportPrivateUsage]
        )

        is_package = _make_is_package(_root_package_detectors(root))
    found: list[Path] = []

    def _walk(directory: Path) -> None:
        try:
            with os.scandir(directory) as entries:
                children = sorted(
                    (
                        Path(entry.path)
                        for entry in entries
                        if entry.is_dir() and not _is_skipped_dir(entry.name)
                    ),
                    key=lambda path: path.name,
                )
        except OSError:
            return
        for child in children:
            if _is_package_root(child, is_package):
                found.append(child)
                continue
            if _has_descendant_contract(child, is_package=is_package):
                _walk(child)
            else:
                found.append(child)

    for base in bases:
        _walk(base)
    return tuple(sorted(found, key=lambda path: path.as_posix()))


def package_of(nodeid: str, roots: Sequence[str] | None = None) -> str:
    """Name the workspace package a test belongs to, from its pytest node id.

    The package is the path before the first directory a package keeps
    its tests or sources in, ``tests``, ``src`` or ``docs``:
    ``packages/forge/tests/test_x.py::test_y`` belongs to
    ``packages/forge``, and
    ``apps/billing/invoices/api/tests/test_x.py::test_y`` belongs to
    ``apps/billing/invoices/api``. A package may sit at any folder depth
    under a configured package root, and its own name may be one of
    those three: in ``packages/extensions/docs/tests/test_x.py::test_y``
    the ``tests`` beneath ``docs`` says ``docs`` is the package, so the
    answer is ``packages/extensions/docs``. Nothing is read from the disk.

    Args:
        nodeid: A test's node id, relative to the workspace root.
        roots: Optional package roots to match against; defaults to the
            active roots (``("packages",)`` unless set).

    Returns:
        The package's path relative to the workspace root, or ``""`` for
        a node outside all package roots, such as a workspace test under
        ``tests/``.
    """
    active = tuple(roots) if roots is not None else _ACTIVE_PACKAGE_ROOTS
    parts = nodeid.split("::", 1)[0].replace("\\", "/").split("/")
    matched_len = 0
    for pkg_root in active:
        rparts = tuple(part for part in pkg_root.strip("/").split("/") if part)
        if (
            rparts
            and len(rparts) > matched_len
            and tuple(parts[: len(rparts)]) == rparts
        ):
            matched_len = len(rparts)
    if not matched_len or len(parts) < matched_len + 2:
        return ""
    for index in range(matched_len + 1, len(parts) - 1):
        if parts[index] not in _NODE_TREES:
            continue
        if index + 1 < len(parts) - 1 and parts[index + 1] in _NODE_TREES:
            continue
        return "/".join(parts[:index])
    return "/".join(parts[: matched_len + 1])
