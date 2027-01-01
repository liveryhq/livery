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

import json
import os
import sys
import tomllib
from collections.abc import Iterable, Sequence
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    from livery.workshop import ManifestEdge, Package

#: Default directory workspace packages live under, relative to the root.
_PACKAGES_DIR = "packages"

#: Files every tests directory may hold under any name.
UNNAMED = ("conftest.py", "__init__.py")


def _observer_precomputed(
    root: Path,
) -> tuple[tuple[str, ...] | None, tuple[Path, ...] | None]:
    """Read precomputed ``package_roots`` / ``test_sys_paths`` from observer config."""
    from livery.extensions.pytest import _observer

    cfg_path = os.environ.get(_observer.OBSERVER_VARIABLE, "").strip()
    if not cfg_path:
        return None, None
    with _observer.paused():
        try:
            payload = json.loads(Path(cfg_path).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None, None
    if not isinstance(payload, dict):
        return None, None
    obs_root = payload.get("root")
    if isinstance(obs_root, str) and obs_root:
        try:
            if Path(obs_root).resolve() != root.resolve():
                return None, None
        except OSError:
            return None, None
    raw_roots = payload.get("package_roots")
    roots = (
        tuple(str(entry) for entry in raw_roots)
        if isinstance(raw_roots, list) and raw_roots
        else None
    )
    raw_paths = payload.get("test_sys_paths")
    sys_paths = (
        tuple(Path(str(entry)) for entry in raw_paths)
        if isinstance(raw_paths, list)
        else None
    )
    return roots, sys_paths


def _read_toml_section_stdlib(path: Path, dotted_key: str) -> object:
    """Read *dotted_key* from *path* via stdlib ``tomllib`` + ``sys.audit``.

    Kept pure-stdlib so this ``pytest11`` startup plugin never imports
    ``livery.workshop`` into unrelated package test sessions while still
    participating in the ``livery.piece.*`` audit protocol.
    """
    if not path.is_file():
        return None
    resolved = os.path.realpath(path)
    sys.audit("livery.piece.begin", resolved)
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError, UnicodeDecodeError):
        return None
    finally:
        sys.audit("livery.piece.end", resolved)
    sys.audit("livery.piece.read", resolved, dotted_key)
    cur: object = data
    for part in dotted_key.split("."):
        if not isinstance(cur, dict) or part not in cur:
            return None
        cur = cur[part]
    return cur


def _raw_package_roots(root: Path) -> tuple[str, ...]:
    """Read ``[workspace] package-roots`` from *root* without importing the workshop."""
    pre_roots, _pre_paths = _observer_precomputed(root)
    if pre_roots is not None:
        return pre_roots
    raw = _read_toml_section_stdlib(root / "workshop.toml", "workspace.package-roots")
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
        if not package.is_dir() or not tests.is_dir():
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


_LAYOUT_MARKERS: tuple[str, ...] = (
    "workshop.toml",
    "pyproject.toml",
    "conanfile.py",
    "package.json",
    "CMakeLists.txt",
)


def _is_layout_package_dir(directory: Path) -> bool:
    """Pure-stdlib check for whether *directory* is a package root."""
    for name in _LAYOUT_MARKERS:
        if (directory / name).is_file():
            return True
    cargo = directory / "Cargo.toml"
    if cargo.is_file():
        return isinstance(_read_toml_section_stdlib(cargo, "package"), dict)
    return False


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
        # Walk top-down from the package root to find the outermost package
        # directory (contract or native manifest) without importing workshop
        # or scanning sibling packages.
        start = candidate if candidate.is_dir() else candidate.parent
        rel_parts = start.relative_to(pkg_root_dir).parts
        found_pkg: Path | None = None
        probe = pkg_root_dir
        for part in rel_parts:
            probe = probe / part
            if _is_layout_package_dir(probe):
                found_pkg = probe
                break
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


def _read_toml_quiet(path: Path) -> dict[str, object]:
    """Read *path* as TOML via the workshop gateway, returning ``{}`` on error."""
    from livery.workshop import TOMLDecodeError, open_toml

    if not path.is_file():
        return {}
    try:
        return open_toml(path).to_dict()
    except (OSError, TOMLDecodeError, UnicodeDecodeError):
        return {}


def _manifest_has_dependencies(package_dir: Path) -> bool:
    """Whether *package_dir* declares any workshop or pyproject dependencies."""
    depends = _read_toml_section_stdlib(package_dir / "workshop.toml", "depends")
    if isinstance(depends, list) and depends:
        return True
    py_path = package_dir / "pyproject.toml"
    for section in (
        "build-system.requires",
        "project.dependencies",
        "project.optional-dependencies.test",
    ):
        found = _read_toml_section_stdlib(py_path, section)
        if found:
            return True
    return False


def _norm_dist_name(raw: str) -> str:
    """Normalise a distribution name (PEP 503)."""
    return raw.strip().lower().replace("_", "-").replace(".", "-")


def _extract_req_name(raw: object) -> str:
    """Extract the normalised distribution name from a PEP 508 requirement."""
    if not isinstance(raw, str):
        return ""
    text = raw.strip()
    if not text:
        return ""
    for sep in ("[", ";", " ", "\t", "=", "<", ">", "!", "~", "@"):
        if sep in text:
            text = text.split(sep, 1)[0]
    return _norm_dist_name(text)


def _synthetic_packages_and_edges(
    root: Path, targets: Sequence[Path]
) -> tuple[tuple[Package, ...], dict[str, tuple[ManifestEdge, ...]]]:
    """Build tolerant `Package` records and `ManifestEdge`s for unjudged repos."""
    from livery.workshop import Edge, ManifestEdge, Package

    resolved_root = root.resolve()
    pkg_dirs: dict[Path, str] = {}
    for pkg_dir in _raw_discovered_package_dirs(resolved_root):
        resolved = pkg_dir.resolve()
        try:
            rel = resolved.relative_to(resolved_root).as_posix()
        except ValueError:
            continue
        pkg_dirs[resolved] = rel
    for target in targets:
        try:
            rel = target.relative_to(resolved_root).as_posix()
        except ValueError:
            continue
        if target not in pkg_dirs:
            pkg_dirs[target] = rel

    by_norm: dict[str, str] = {}
    names: dict[Path, str] = {}
    wt_data: dict[Path, dict[str, object]] = {}
    py_data: dict[Path, dict[str, object]] = {}
    for pkg_dir, rel in pkg_dirs.items():
        wt = _read_toml_quiet(pkg_dir / "workshop.toml")
        py = _read_toml_quiet(pkg_dir / "pyproject.toml")
        wt_data[pkg_dir] = wt
        py_data[pkg_dir] = py
        raw_name = wt.get("name")
        pkg_name = raw_name if isinstance(raw_name, str) and raw_name else ""
        if not pkg_name:
            project = py.get("project")
            if isinstance(project, dict):
                raw_py_name = project.get("name")
                if isinstance(raw_py_name, str) and raw_py_name:
                    pkg_name = raw_py_name
        names[pkg_dir] = pkg_name or rel.rsplit("/", 1)[-1]
        if pkg_name:
            by_norm[_norm_dist_name(pkg_name)] = rel

    rel_set = set(pkg_dirs.values())
    packages: list[Package] = []
    manifest_edges: dict[str, tuple[ManifestEdge, ...]] = {}
    for pkg_dir, rel in sorted(pkg_dirs.items(), key=lambda kv: kv[1]):
        wt = wt_data[pkg_dir]
        raw_depends = wt.get("depends")
        edges: list[Edge] = []
        if isinstance(raw_depends, list):
            for entry in raw_depends:
                if not isinstance(entry, dict):
                    continue
                dep_rel = entry.get("path")
                if not isinstance(dep_rel, str) or not dep_rel:
                    continue
                norm_rel = dep_rel.strip().replace("\\", "/").strip("/")
                if norm_rel in rel_set and norm_rel != rel:
                    kind = entry.get("kind")
                    edge_kind = kind if isinstance(kind, str) and kind else "runtime"
                    edges.append(Edge(path=norm_rel, kind=edge_kind, floor=""))
        packages.append(
            Package(
                directory=pkg_dir,
                path=rel,
                name=names[pkg_dir],
                depends=tuple(edges),
                contract_depends=tuple(edges),
            )
        )
        m_edges: list[ManifestEdge] = []
        py = py_data[pkg_dir]
        build_sys = py.get("build-system")
        if isinstance(build_sys, dict):
            for req in build_sys.get("requires") or ():
                target_rel = by_norm.get(_extract_req_name(req))
                if target_rel and target_rel != rel:
                    m_edges.append(ManifestEdge(target=target_rel, kind="build"))
        project = py.get("project")
        if isinstance(project, dict):
            for req in project.get("dependencies") or ():
                target_rel = by_norm.get(_extract_req_name(req))
                if target_rel and target_rel != rel:
                    m_edges.append(ManifestEdge(target=target_rel, kind="runtime"))
            extras = project.get("optional-dependencies")
            if isinstance(extras, dict):
                for req in extras.get("test") or ():
                    target_rel = by_norm.get(_extract_req_name(req))
                    if target_rel and target_rel != rel:
                        m_edges.append(ManifestEdge(target=target_rel, kind="test"))
        if m_edges:
            manifest_edges[rel] = tuple(m_edges)
    return tuple(packages), manifest_edges


def _raw_discovered_package_dirs(root: Path) -> tuple[Path, ...]:
    """Package directories under configured roots without requiring valid manifests."""
    from livery.workshop import package_directories

    try:
        return package_directories(root)
    except (ValueError, OSError):
        return ()


def test_reach_packages(root: Path, targets: Sequence[Path]) -> tuple[Path, ...]:
    """*targets* plus transitive ``test`` + ``runtime`` reach via workshop's graph."""
    from livery.extensions.pytest import _observer

    resolved_root = root.resolve()
    resolved_targets = [target.resolve() for target in targets]
    if not any(_manifest_has_dependencies(target) for target in resolved_targets):
        return tuple(sorted(set(resolved_targets), key=lambda path: path.as_posix()))

    from livery.workshop import (
        PART_CONFIG,
        PART_SOURCE,
        PART_TESTS,
        build_repository_graph,
        discover_packages,
        node_id,
    )

    with _observer.paused():
        try:
            packages = discover_packages(resolved_root)
            graph = build_repository_graph(resolved_root, packages, harness_map={})
        except Exception as exc:
            if (
                not isinstance(exc, (ValueError, OSError))
                and type(exc).__name__ != "Failed"
            ):
                raise
            syn_pkgs, syn_edges = _synthetic_packages_and_edges(
                resolved_root, resolved_targets
            )
            graph = build_repository_graph(
                resolved_root,
                syn_pkgs,
                manifest_edges=syn_edges,
                harness_map={},
            )
    known_pkgs = {pkg.path for pkg in graph.packages}
    target_rels: dict[str, Path] = {}
    seeds: list[str] = []
    for resolved_target in resolved_targets:
        try:
            rel = resolved_target.relative_to(resolved_root).as_posix()
        except ValueError:
            continue
        target_rels[rel] = resolved_target
        seeds.append(node_id(rel, PART_TESTS))
    reached = graph.reach(seeds, purpose="test") if seeds else frozenset()
    found: set[Path] = set(resolved_targets)
    allowed_parts = (PART_TESTS, PART_SOURCE, PART_CONFIG)
    for nid in reached:
        owner, sep, part = nid.rpartition(":")
        if not sep or owner == "." or part not in allowed_parts:
            continue
        pkg_owner = owner
        if pkg_owner not in known_pkgs:
            while "/" in pkg_owner:
                pkg_owner = pkg_owner.rsplit("/", 1)[0]
                if pkg_owner in known_pkgs:
                    break
        candidate = (resolved_root / pkg_owner).resolve()
        if candidate.is_dir():
            found.add(candidate)
    return tuple(sorted(found, key=lambda path: path.as_posix()))


def _test_sys_paths(
    root: Path,
    args: Sequence[str],
    *,
    roots: tuple[str, ...] | None = None,
    scoped: tuple[Path, ...] | None = None,
    scoped_known: bool = False,
) -> tuple[Path, ...]:
    """The existing package ``tests/`` directories to insert on ``sys.path``."""
    _pre_roots, pre_paths = _observer_precomputed(root)
    if pre_paths is not None:
        return pre_paths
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
        packages = test_reach_packages(root, resolved_scoped)
    return tuple(
        package / "tests" for package in packages if (package / "tests").is_dir()
    )


@pytest.hookimpl(tryfirst=True)
def pytest_configure(config: pytest.Config) -> None:
    """Insert discovered packages' ``tests/`` directories onto ``sys.path``."""
    _zz("configure")
    if hasattr(sys, "zz_marks") and hasattr(config, "pluginmanager"):
        config.pluginmanager.register(_ZZ())
    from livery.extensions.pytest import _observer

    root = Path(config.rootpath).resolve()
    roots = _raw_package_roots(root)
    with _observer.paused():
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


def _zz(name: str) -> None:
    import time

    marks = getattr(sys, "zz_marks", None)
    if marks is not None:
        marks.append((name, time.time()))


_zz("plugins")


class _ZZ:
    @pytest.hookimpl(tryfirst=True)
    def pytest_sessionstart(self) -> None:
        _zz("sessionstart")

    @pytest.hookimpl(tryfirst=True)
    def pytest_collection(self) -> None:
        _zz("collection")

    def pytest_collection_finish(self) -> None:
        _zz("collected")

    @pytest.hookimpl(tryfirst=True)
    def pytest_sessionfinish(self) -> None:
        _zz("sessionfinish")

    @pytest.hookimpl(trylast=True)
    def pytest_unconfigure(self) -> None:
        _zz("unconfigure")
