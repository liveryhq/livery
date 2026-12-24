"""The test layout rule and dynamic helper ``sys.path`` setup for pytest sessions.

Test modules are named by their path (pytest's importlib mode, which
the project template sets), so two packages may both have a
``tests/test_lifecycle.py``. That leaves the tests directories off
``sys.path``; this plugin puts discovered packages' ``tests`` directories
onto ``sys.path`` at configure time so helper modules resolve without
enumerating every package in ``pytest.toml``. In a default single-root
``packages/`` workspace each helper module in ``packages/<dir>/tests/``
starts with ``<dir>_`` (dashes and slashes as underscores); when
multiple or custom ``[workspace] package-roots`` are configured, each
helper module carries its full root-prefixed package path
(``<root>_<subpath>_``) so packages with the same leaf name under
different roots never collide. A session whose layout breaks that is
refused before any test runs, naming each module and the name it wants.
"""

from __future__ import annotations

import os
import sys
import tomllib
from collections.abc import Iterable, Sequence
from pathlib import Path

import pytest

#: Default directory workspace packages live under, relative to the root.
_PACKAGES_DIR = "packages"

#: Files every tests directory may hold under any name.
UNNAMED = ("conftest.py", "__init__.py")


def _raw_package_roots(root: Path) -> tuple[str, ...]:
    """Read ``[workspace] package-roots`` from *root* without importing the workshop."""
    contract = root / "workshop.toml"
    if not contract.is_file():
        return (_PACKAGES_DIR,)
    try:
        data = tomllib.loads(contract.read_text("utf-8"))
    except (OSError, tomllib.TOMLDecodeError, UnicodeDecodeError):
        return (_PACKAGES_DIR,)
    workspace = data.get("workspace")
    if not isinstance(workspace, dict):
        return (_PACKAGES_DIR,)
    raw = workspace.get("package-roots")
    if not isinstance(raw, list) or not raw:
        return (_PACKAGES_DIR,)
    cleaned: list[str] = []
    seen: set[str] = set()
    for entry in raw:
        if not isinstance(entry, str):
            return (_PACKAGES_DIR,)
        norm = entry.strip().replace("\\", "/")
        if (
            not norm
            or norm.startswith("/")
            or norm.endswith("/")
            or (len(norm) >= 2 and norm[1] == ":" and norm[0].isalpha())
        ):
            return (_PACKAGES_DIR,)
        parts = norm.split("/")
        if (
            "//" in norm
            or any(part in ("", ".", "..") or part.startswith(".") for part in parts)
            or norm in seen
        ):
            return (_PACKAGES_DIR,)
        seen.add(norm)
        cleaned.append(norm)
    return tuple(cleaned)


def _helper_prefix(root: Path, package: Path, *, roots: tuple[str, ...]) -> str:
    """Required helper filename prefix for *package* under *root*."""
    rel = package.relative_to(root).as_posix()
    if roots == (_PACKAGES_DIR,) and rel.startswith(f"{_PACKAGES_DIR}/"):
        name = rel.removeprefix(f"{_PACKAGES_DIR}/")
    else:
        name = rel
    return name.replace("-", "_").replace("/", "_") + "_"


#: Stash key sharing resolved package roots and CLI-scoped targets from
#: ``pytest_configure`` to ``pytest_sessionstart`` without re-reading
#: ``workshop.toml`` on every subprocess startup.
_LAYOUT_STATE_KEY: pytest.StashKey[tuple[tuple[str, ...], tuple[Path, ...] | None]] = (
    pytest.StashKey()
)


def _offenders_in(
    root: Path,
    packages: Iterable[Path],
    *,
    roots: tuple[str, ...] | None = None,
) -> list[tuple[Path, str]]:
    """Helper modules under *packages*' ``tests/`` without their package's prefix."""
    pkg_roots = _raw_package_roots(root) if roots is None else roots
    found: list[tuple[Path, str]] = []
    seen_helpers: dict[str, Path] = {}
    for package in packages:
        tests = package / "tests"
        if not (package / "workshop.toml").is_file() or not tests.is_dir():
            continue
        prefix = _helper_prefix(root, package, roots=pkg_roots)
        for module in sorted(tests.glob("*.py")):
            if (
                module.name.startswith("test_")
                or module.name.endswith("_test.py")
                or module.name in UNNAMED
            ):
                continue
            if not module.name.startswith(prefix):
                found.append((module, prefix + module.name))
                continue
            prior = seen_helpers.get(module.name)
            if prior is not None and prior != module:
                other = prior.relative_to(root).as_posix()
                found.append((module, f"{prefix}{module.name} (collides with {other})"))
            else:
                seen_helpers[module.name] = module
    return found


def offenders(root: Path) -> list[tuple[Path, str]]:
    """Helper modules under a package's ``tests/`` without their package's prefix.

    Each entry is the module and the name it wants. A directory under a
    configured package root counts when it carries a ``workshop.toml``;
    test files (``test_*.py`` and ``*_test.py``) and the files every
    directory may hold are never offenders. In a default ``packages/``
    workspace the prefix is the package's path under ``packages/``
    (``extensions_widgets_``); with multiple or custom package roots
    the prefix includes the root too (``apps_auth_``, ``libs_auth_``).
    """
    from livery.workshop import package_directories

    return _offenders_in(root, package_directories(root))


def _package_root_dirs(
    root: Path, *, roots: tuple[str, ...] | None = None
) -> tuple[Path, ...]:
    """Resolved package root directories configured for *root*."""
    resolved_root = root.resolve()
    pkg_roots = _raw_package_roots(root) if roots is None else roots
    return tuple((resolved_root / pkg_root).resolve() for pkg_root in pkg_roots)


def _enclosing_root(candidate: Path, root_dirs: Sequence[Path]) -> Path | None:
    """Longest configured package root directory containing *candidate*, or ``None``."""
    best: Path | None = None
    best_len = -1
    for pkg_root_dir in root_dirs:
        try:
            candidate.relative_to(pkg_root_dir)
        except ValueError:
            continue
        depth = len(pkg_root_dir.parts)
        if depth > best_len:
            best = pkg_root_dir
            best_len = depth
    return best


def _scoped_packages(
    root: Path, args: Sequence[str], *, roots: tuple[str, ...] | None = None
) -> tuple[Path, ...] | None:
    """Package directories targeted by pytest CLI *args*, or ``None`` for all.

    When pytest is pointed at specific test file(s) or package(s) (such as a
    single test item in CI), checking only those targeted packages avoids
    walking every unrelated package's ``tests/`` directory into the item's
    read-set. Unscoped or whole-workspace runs return ``None`` and check every
    package.
    """
    raw_paths = [arg for arg in args if arg and not arg.startswith("-")]
    if not raw_paths:
        return None
    resolved_root = root.resolve()
    root_dirs = _package_root_dirs(root, roots=roots)
    targets: list[Path] = []
    for raw in raw_paths:
        file_part = raw.split("::", 1)[0]
        if not file_part:
            return None
        candidate = Path(file_part)
        if not candidate.is_absolute():
            candidate = (resolved_root / candidate).resolve()
        else:
            candidate = candidate.resolve()
        if candidate == resolved_root or candidate in root_dirs:
            return None
        pkg_root_dir = _enclosing_root(candidate, root_dirs)
        if pkg_root_dir is None:
            continue
        # Walk up to find the nearest enclosing package directory (holding
        # workshop.toml) without scanning sibling packages.
        probe = candidate if candidate.is_dir() else candidate.parent
        found_pkg: Path | None = None
        while probe != pkg_root_dir and probe != probe.parent:
            if (probe / "workshop.toml").is_file():
                found_pkg = probe
                break
            probe = probe.parent
        if found_pkg is None:
            # A group/subtree directory like ``packages/extensions`` or
            # ``apps/billing``: fall back to scanning the whole tree.
            return None
        if found_pkg not in targets:
            targets.append(found_pkg)
    return tuple(targets)


def _targets_outside_packages(
    root: Path, args: Sequence[str], *, roots: tuple[str, ...] | None = None
) -> bool:
    """Whether any positional CLI target resolves outside all package roots."""
    resolved_root = root.resolve()
    root_dirs = _package_root_dirs(root, roots=roots)
    for arg in args:
        if not arg or arg.startswith("-"):
            continue
        file_part = arg.split("::", 1)[0]
        if not file_part:
            return True
        candidate = Path(file_part)
        candidate = (
            candidate.resolve()
            if candidate.is_absolute()
            else (resolved_root / candidate).resolve()
        )
        if _enclosing_root(candidate, root_dirs) is None:
            return True
    return False


_SKIP_WALK_DIRS = frozenset(
    {"node_modules", "__pycache__", "target", "build", "dist", "src", "tests"}
)


def _norm_dist_name(name: str) -> str:
    import re

    return re.sub(r"[-_.]+", "-", name).lower()


def _workspace_package_dirs(
    resolved_root: Path, pkg_roots: Sequence[str]
) -> list[Path]:
    """Walk *pkg_roots* with ``os.scandir``, stopping at each ``workshop.toml``."""
    found: list[Path] = []

    def _walk(directory: Path) -> None:
        if (directory / "workshop.toml").is_file():
            found.append(directory.resolve())
            return
        try:
            with os.scandir(directory) as entries:
                children = sorted(
                    (
                        Path(entry.path)
                        for entry in entries
                        if entry.is_dir(follow_symlinks=False)
                        and not entry.name.startswith(".")
                        and entry.name not in _SKIP_WALK_DIRS
                    ),
                    key=lambda p: p.name,
                )
        except OSError:
            return
        for child in children:
            _walk(child)

    for rel_root in pkg_roots:
        base = resolved_root / rel_root
        if base.is_dir():
            _walk(base)
    return found


def _index_workspace_packages(
    resolved_root: Path, pkg_roots: Sequence[str]
) -> dict[str, Path]:
    """Map normalized package names to directories with observer recording paused."""
    from livery.extensions.pytest import _observer

    by_norm: dict[str, Path] = {}
    with _observer.paused():
        for pkg_dir in _workspace_package_dirs(resolved_root, pkg_roots):
            name = ""
            wt = pkg_dir / "workshop.toml"
            try:
                data = tomllib.loads(wt.read_text("utf-8"))
            except (OSError, tomllib.TOMLDecodeError, UnicodeDecodeError):
                data = {}
            raw_name = data.get("name")
            if isinstance(raw_name, str) and raw_name:
                name = raw_name
            else:
                py = pkg_dir / "pyproject.toml"
                if py.is_file():
                    try:
                        py_data = tomllib.loads(py.read_text("utf-8"))
                    except (OSError, tomllib.TOMLDecodeError, UnicodeDecodeError):
                        py_data = {}
                    proj = py_data.get("project")
                    if isinstance(proj, dict):
                        py_name = proj.get("name")
                        if isinstance(py_name, str) and py_name:
                            name = py_name
            if name:
                by_norm[_norm_dist_name(name)] = pkg_dir
    return by_norm


def _pyproject_req_names(package_dir: Path, *, include_test: bool) -> list[str]:
    """Extract normalized requirement names from *package_dir*'s ``pyproject.toml``."""
    pyproject = package_dir / "pyproject.toml"
    if not pyproject.is_file():
        return []
    try:
        data = tomllib.loads(pyproject.read_text("utf-8"))
    except (OSError, tomllib.TOMLDecodeError, UnicodeDecodeError):
        return []
    reqs: list[object] = []
    build_sys = data.get("build-system")
    if isinstance(build_sys, dict):
        reqs.extend(build_sys.get("requires") or [])
    project = data.get("project")
    if isinstance(project, dict):
        reqs.extend(project.get("dependencies") or [])
        if include_test:
            extras = project.get("optional-dependencies")
            if isinstance(extras, dict):
                reqs.extend(extras.get("test") or [])
    names: list[str] = []
    for req in reqs:
        if not isinstance(req, str):
            continue
        raw = req.split(";", 1)[0].strip()
        name = raw
        for cut in "[>=<!~; ":
            name = name.partition(cut)[0]
        if name:
            names.append(_norm_dist_name(name))
    return names


def _dependency_closure(root: Path, targets: Sequence[Path]) -> tuple[Path, ...]:
    """*targets* plus transitive dependency package directories under *root*."""
    resolved_root = root.resolve()
    pkg_roots = _raw_package_roots(resolved_root)
    by_norm: dict[str, Path] | None = None
    seen: set[Path] = set()
    queue: list[tuple[Path, bool]] = [(target.resolve(), True) for target in targets]
    while queue:
        current, is_seed = queue.pop()
        if current in seen:
            continue
        seen.add(current)
        contract_file = current / "workshop.toml"
        if contract_file.is_file():
            try:
                data = tomllib.loads(contract_file.read_text("utf-8"))
            except (OSError, tomllib.TOMLDecodeError):
                data = {}
            depends = data.get("depends")
            if isinstance(depends, list):
                for edge in depends:
                    if not isinstance(edge, dict):
                        continue
                    dep_rel = edge.get("path")
                    if not isinstance(dep_rel, str) or not dep_rel:
                        continue
                    dep_dir = (resolved_root / dep_rel).resolve()
                    if dep_dir.is_dir() and dep_dir not in seen:
                        queue.append((dep_dir, False))
        req_names = _pyproject_req_names(current, include_test=is_seed)
        if req_names:
            if by_norm is None:
                by_norm = _index_workspace_packages(resolved_root, pkg_roots)
            for norm in req_names:
                matched_dir = by_norm.get(norm)
                if (
                    matched_dir is not None
                    and matched_dir != current
                    and matched_dir.is_dir()
                    and matched_dir not in seen
                ):
                    queue.append((matched_dir, False))
    return tuple(sorted(seen, key=lambda path: path.as_posix()))


def _test_sys_paths(
    root: Path,
    args: Sequence[str],
    *,
    roots: tuple[str, ...] | None = None,
    scoped: tuple[Path, ...] | None = None,
    scoped_known: bool = False,
) -> tuple[Path, ...]:
    """The existing package ``tests/`` directories to insert on ``sys.path``."""
    resolved_scoped = (
        scoped if scoped_known else _scoped_packages(root, args, roots=roots)
    )
    if (
        resolved_scoped is None
        or not resolved_scoped
        or _targets_outside_packages(root, args, roots=roots)
    ):
        from livery.workshop import package_directories

        packages: tuple[Path, ...] = package_directories(root)
    else:
        packages = _dependency_closure(root, resolved_scoped)
    return tuple(
        package / "tests"
        for package in packages
        if (package / "workshop.toml").is_file() and (package / "tests").is_dir()
    )


@pytest.hookimpl(tryfirst=True)
def pytest_configure(config: pytest.Config) -> None:
    """Insert discovered packages' ``tests/`` directories onto ``sys.path``."""
    root = Path(config.rootpath).resolve()
    roots = _raw_package_roots(root)
    scoped = _scoped_packages(root, config.args, roots=roots)
    stash = getattr(config, "stash", None)
    if stash is not None:
        stash[_LAYOUT_STATE_KEY] = (roots, scoped)
    added: list[str] = []
    for tests_dir in reversed(
        _test_sys_paths(
            root, config.args, roots=roots, scoped=scoped, scoped_known=True
        )
    ):
        entry = str(tests_dir)
        if entry not in sys.path:
            sys.path.insert(0, entry)
            added.append(entry)
    if added:

        def _cleanup() -> None:
            for entry in added:
                if entry in sys.path:
                    sys.path.remove(entry)

        config.add_cleanup(_cleanup)


def pytest_sessionstart(session: pytest.Session) -> None:
    """Refuse the session when a helper module lacks its package's prefix."""
    root = Path(session.config.rootpath).resolve()
    stash = getattr(session.config, "stash", None)
    cached = stash.get(_LAYOUT_STATE_KEY, None) if stash is not None else None
    if cached is not None:
        roots, scoped = cached
    else:
        roots = _raw_package_roots(root)
        scoped = _scoped_packages(root, session.config.args, roots=roots)
    bad = (
        offenders(root) if scoped is None else _offenders_in(root, scoped, roots=roots)
    )
    if not bad:
        return
    listed = "\n".join(
        f"  {path.relative_to(root)}: rename to {wanted}" for path, wanted in bad
    )
    raise pytest.UsageError(
        "a helper module in a package's tests directory carries the package's"
        " name, so every tests directory can share one pythonpath without a"
        f" clash:\n{listed}"
    )
