"""The test layout rule the suite enforces at session start.

Test modules are named by their path (pytest's importlib mode, which
the project template sets), so two packages may both have a
``tests/test_lifecycle.py``. That leaves the tests directories off
``sys.path``; the template puts every package's ``tests`` directory on
``pythonpath`` instead, one shared path, so a helper module in
``packages/<dir>/tests/`` starts with ``<dir>_`` (dashes as
underscores) and two packages never ship the same helper name. A
session whose layout breaks that is refused before any test runs,
naming each module and the name it wants.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from pathlib import Path

import pytest

#: Files every tests directory may hold under any name.
UNNAMED = ("conftest.py", "__init__.py")


def _offenders_in(root: Path, packages: Iterable[Path]) -> list[tuple[Path, str]]:
    """Helper modules under *packages*' ``tests/`` without their package's prefix."""
    found: list[tuple[Path, str]] = []
    for package in packages:
        tests = package / "tests"
        if not (package / "workshop.toml").is_file() or not tests.is_dir():
            continue
        member = package.relative_to(root / "packages").as_posix()
        prefix = member.replace("-", "_").replace("/", "_") + "_"
        for module in sorted(tests.glob("*.py")):
            if module.name.startswith("test_") or module.name in UNNAMED:
                continue
            if not module.name.startswith(prefix):
                found.append((module, prefix + module.name))
    return found


def offenders(root: Path) -> list[tuple[Path, str]]:
    """Helper modules under a package's ``tests/`` without their package's prefix.

    Each entry is the module and the name it wants. A directory under
    ``packages`` counts when it carries a ``workshop.toml``; test files
    and the files every directory may hold are never offenders. The
    prefix is the package's path under ``packages/``, so a package in
    a group directory carries the group's name too
    (``extensions_widgets_``).
    """
    from livery.workshop._pytest_common import package_directories

    return _offenders_in(root, package_directories(root))


def _scoped_packages(root: Path, args: Sequence[str]) -> tuple[Path, ...] | None:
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
    packages_root = resolved_root / "packages"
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
        if candidate in (resolved_root, packages_root):
            return None
        try:
            rel = candidate.relative_to(packages_root)
        except ValueError:
            continue
        if not rel.parts:
            return None
        # Walk up to find the nearest enclosing package directory (holding
        # workshop.toml) without scanning sibling packages.
        probe = candidate if candidate.is_dir() else candidate.parent
        found_pkg: Path | None = None
        while probe != packages_root and probe != probe.parent:
            if (probe / "workshop.toml").is_file():
                found_pkg = probe
                break
            probe = probe.parent
        if found_pkg is None:
            # A group directory like ``packages/extensions`` or unrecognised
            # target under packages/: fall back to scanning the whole tree.
            return None
        if found_pkg not in targets:
            targets.append(found_pkg)
    return tuple(targets)


def pytest_sessionstart(session: pytest.Session) -> None:
    """Refuse the session when a helper module lacks its package's prefix."""
    root = Path(session.config.rootpath).resolve()
    scoped = _scoped_packages(root, session.config.args)
    bad = offenders(root) if scoped is None else _offenders_in(root, scoped)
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
