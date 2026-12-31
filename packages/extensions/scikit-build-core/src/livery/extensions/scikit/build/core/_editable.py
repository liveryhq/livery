"""Editable freshness checking, auto-rebuild, and pytest native read-sets.

Tracks C/C++/CUDA/CMake inputs across a ``scikit-build-core`` package and all
of its declared workspace sibling dependencies (for example a
``python-cmake-library`` package). Before ``test.pytest`` runs,
`ensure_fresh` verifies the installed editable binary matches the current
native source fingerprint and rebuilds automatically (or fails loudly when
``auto-rebuild = false``). `extra_test_reads_provider` feeds those same
root-relative native source paths into ``pytest``'s per-item read-sets so
editing a C++ or CMake file invalidates proved tests for the module and its
Python dependents without widening unrelated packages.
"""

from __future__ import annotations

import hashlib
import importlib.metadata
import json
import re
import sys
from collections import deque
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from livery.extensions.scikit.build.core._ci import (
    declared_allow_pure_fallback,
    discover_pkgs,
    is_native_module,
    pkg_from_info,
)
from livery.footman import fail
from livery.workshop_sdk import (
    ExecRequest,
    StepInput,
    UnitResult,
    answer,
    exec_tool,
)

#: Step name registered in ``extension.toml``.
STEP = "build.scikit-build-core-editable"

#: Relative directory under the workspace root storing editable build stamps.
STAMP_DIR = ".workshop/scikit-build-core"

#: File suffixes considered native or CMake build inputs.
NATIVE_SUFFIXES = frozenset(
    {
        ".c",
        ".cc",
        ".cmake",
        ".cpp",
        ".cu",
        ".cuh",
        ".cxx",
        ".h",
        ".hh",
        ".hpp",
        ".hxx",
        ".in",
    }
)

#: Exact filenames considered native or CMake build inputs.
NATIVE_FILENAMES = frozenset({"CMakeLists.txt", "CMakePresets.json", "pyproject.toml"})

#: Compiled Python extension suffixes.
COMPILED_SUFFIXES = frozenset({".so", ".pyd"})

#: Directory names skipped while walking a package's source tree.
_IGNORED_DIRS = frozenset(
    {
        ".git",
        ".mypy_cache",
        ".pytest_cache",
        ".ruff_cache",
        ".venv",
        ".workshop",
        "__pycache__",
        "_skbuild",
        "build",
        "dist",
    }
)


def _slug(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9_-]", "-", name)


def dependency_closure(root: Path, package: Any) -> tuple[Any, ...]:
    """*package* followed by all transitive workspace dependencies in path order."""
    by_path: dict[str, Any] = {pkg.path: pkg for pkg in discover_pkgs(root)}
    by_path[package.path] = package
    visited: set[str] = {package.path}
    queue: deque[Any] = deque([package])
    others: list[Any] = []
    while queue:
        cur = queue.popleft()
        for edge in getattr(cur, "depends", ()):
            if getattr(edge, "kind", "runtime") == "test":
                continue
            target = by_path.get(edge.path)
            if target is not None and target.path not in visited:
                visited.add(target.path)
                others.append(target)
                queue.append(target)
    others.sort(key=lambda member: member.path)
    return (package, *others)


def _is_native_input(path: Path) -> bool:
    """Whether *path* is a C/C++/CUDA/CMake input file."""
    return path.name in NATIVE_FILENAMES or path.suffix.lower() in NATIVE_SUFFIXES


def package_native_files(package: Any) -> tuple[Path, ...]:
    """Sorted native and CMake input files inside *package*'s directory."""
    if not package.directory.is_dir():
        return ()
    found: list[Path] = []
    for candidate in sorted(
        package.directory.rglob("*"), key=lambda item: item.as_posix()
    ):
        if not candidate.is_file():
            continue
        rel_parts = candidate.relative_to(package.directory).parts
        if any(part in _IGNORED_DIRS for part in rel_parts[:-1]):
            continue
        if _is_native_input(candidate):
            found.append(candidate)
    return tuple(found)


def native_input_files(root: Path, package: Any) -> tuple[Path, ...]:
    """Sorted native inputs across *package* and its transitive workspace deps."""
    seen: dict[str, Path] = {}
    for member in dependency_closure(root, package):
        for path in package_native_files(member):
            rel = path.relative_to(root).as_posix()
            seen.setdefault(rel, path)
    return tuple(seen[key] for key in sorted(seen))


def _sha256_file(path: Path) -> str:
    """Hex SHA-256 digest of *path*'s bytes."""
    return hashlib.sha256(path.read_bytes()).hexdigest()


def native_fingerprint(root: Path, package: Any) -> dict[str, str]:
    """Map root-relative POSIX path to SHA-256 digest for *package*'s native inputs."""
    return {
        path.relative_to(root).as_posix(): _sha256_file(path)
        for path in native_input_files(root, package)
    }


def _stamp_path(root: Path, package: Any) -> Path:
    """Location of *package*'s editable build stamp under *root*."""
    return root / STAMP_DIR / f"{_slug(package.path)}.json"


def _read_stamp(path: Path) -> tuple[str, dict[str, str]] | None:
    """Return ``(python_executable, inputs)`` from *path*, or None if invalid."""
    if not path.is_file():
        return None
    try:
        raw = json.loads(path.read_text("utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(raw, dict):
        return None
    py = raw.get("python")
    inputs = raw.get("inputs")
    if not isinstance(py, str) or not isinstance(inputs, dict):
        return None
    return py, {str(k): str(v) for k, v in inputs.items()}


def write_stamp(root: Path, package: Any, inputs: dict[str, str]) -> Path:
    """Persist *package*'s editable native input fingerprint."""
    path = _stamp_path(root, package)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {"python": sys.executable, "inputs": dict(sorted(inputs.items()))}
    path.write_text(
        json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    return path


def compiled_extensions(package: Any) -> tuple[Path, ...]:
    """Existing compiled ``.so`` / ``.pyd`` binaries installed for *package*."""
    found: dict[str, Path] = {}
    try:
        dist = importlib.metadata.distribution(package.name)
    except importlib.metadata.PackageNotFoundError:
        dist = None
    if dist is not None:
        for entry in dist.files or ():
            if entry.suffix.lower() in COMPILED_SUFFIXES:
                located = Path(str(dist.locate_file(entry)))
                if located.is_file():
                    found[located.as_posix()] = located
    if package.directory.is_dir():
        for candidate in package.directory.rglob("*"):
            if not candidate.is_file():
                continue
            rel_parts = candidate.relative_to(package.directory).parts
            if any(part in _IGNORED_DIRS for part in rel_parts[:-1]):
                continue
            if candidate.suffix.lower() in COMPILED_SUFFIXES:
                found[candidate.as_posix()] = candidate
    return tuple(found[key] for key in sorted(found))


def stale_reasons(
    root: Path,
    package: Any,
    *,
    allow_pure_fallback: bool | None = None,
) -> tuple[tuple[str, ...], dict[str, str]]:
    """Return ``(reasons, current_fingerprint)`` explaining why *package* is stale.

    Empty ``reasons`` means the editable binary is current and needs no rebuild.
    When no stamp exists yet, compiled extensions newer than every native input
    record a baseline stamp cleanly without forcing a redundant rebuild right
    after ``setup.sh``.
    """
    allow_pure = (
        declared_allow_pure_fallback(package)
        if allow_pure_fallback is None
        else allow_pure_fallback
    )
    inputs = native_fingerprint(root, package)
    extensions = compiled_extensions(package)
    stamp_file = _stamp_path(root, package)
    recorded = _read_stamp(stamp_file)
    if recorded is None:
        if not extensions:
            if allow_pure:
                return (), inputs
            return ("no compiled extension binary found",), inputs
        newest_input = max(
            ((root / rel).stat().st_mtime for rel in inputs),
            default=0.0,
        )
        oldest_binary = min(path.stat().st_mtime for path in extensions)
        if oldest_binary >= newest_input:
            write_stamp(root, package, inputs)
            return (), inputs
        newer = sorted(
            rel for rel in inputs if (root / rel).stat().st_mtime > oldest_binary
        )
        return tuple(f"{rel} is newer than compiled binary" for rel in newer), inputs

    recorded_python, recorded_inputs = recorded
    reasons: list[str] = []
    if recorded_python != sys.executable:
        reasons.append("active Python interpreter changed")
    if not extensions and not allow_pure:
        reasons.append("no compiled extension binary found")
    for rel, digest in inputs.items():
        if recorded_inputs.get(rel) != digest:
            reasons.append(f"{rel} changed")
    for rel in sorted(set(recorded_inputs) - set(inputs)):
        reasons.append(f"{rel} removed")
    return tuple(reasons), inputs


def _auto_rebuild_enabled(package: Any) -> bool:
    val = answer(f"workshop.step-option:{STEP}:auto-rebuild", package.path)
    return True if val is None else bool(val)


def rebuild_editable(root: Path, package: Any) -> None:
    """Reinstall *package* in editable mode against the workspace's environment.

    Raises:
        Failed: When ``uv sync --reinstall-package`` exits non-zero.
    """
    args = ["uv", "sync", "--project", str(root)]
    if (root / "uv.lock").is_file():
        args.append("--locked")
    args.extend(["--inexact", "--reinstall-package", package.name])
    result = exec_tool(ExecRequest(tuple(args)))
    if result.exit_code != 0:
        fail(
            f"rebuilding editable {package.name} exited {result.exit_code}:\n"
            f"{result.stdout_text[-20000:]}{result.stderr_text[-4000:]}"
        )


def ensure_fresh(step: StepInput) -> UnitResult:
    """Verify the member's editable binary is fresh, rebuilding if configured."""
    root = Path(str(answer("workshop.workspace-dir")))
    scoped = step.config.get("scoped_packages")
    if not isinstance(scoped, list) or not scoped or not isinstance(scoped[0], Mapping):
        return UnitResult(unit=step.target, status="skipped")
    package = pkg_from_info(root, scoped[0])
    if not is_native_module(package):
        return UnitResult(unit=step.target, status="ok")
    reasons, _inputs = stale_reasons(root, package)
    if not reasons:
        return UnitResult(unit=step.target, status="ok")
    summary = ", ".join(reasons[:3]) + (
        f" (+{len(reasons) - 3} more)" if len(reasons) > 3 else ""
    )
    if not _auto_rebuild_enabled(package):
        fail(
            f"{package.name}: editable native extension is stale ({summary});"
            " rebuild it before running tests or enable auto-rebuild"
        )
    print(f"  scikit-build-core: rebuilding {package.name} ({summary})")
    rebuild_editable(root, package)
    write_stamp(root, package, native_fingerprint(root, package))
    return UnitResult(unit=step.target, status="ok")


def extra_test_reads(root: Path, package: Any) -> tuple[str, ...]:
    """Root-relative native source paths for *package*'s per-item pytest read-sets."""
    from livery.workshop_sdk import is_host_bound

    def _run() -> tuple[str, ...]:
        closure = dependency_closure(root, package)
        native_members = [member for member in closure if is_native_module(member)]
        if not native_members:
            return ()
        seen: set[str] = set()
        for member in native_members:
            for path in native_input_files(root, member):
                seen.add(f"//{path.relative_to(root).as_posix()}")
        return tuple(sorted(seen))

    if is_host_bound():
        return _run()
    return _EXTRA_READS_CTX.run(_run) if _EXTRA_READS_CTX is not None else ()


_EXTRA_READS_CTX: Any = None


def extra_test_reads_provider(
    root: Path,
) -> tuple[Callable[[Path, Any], tuple[str, ...]], ...]:
    """Answer ``python.test.extra-reads`` with `extra_test_reads`."""
    import contextvars

    global _EXTRA_READS_CTX
    del root
    _EXTRA_READS_CTX = contextvars.copy_context()
    return (extra_test_reads,)


def compile_commands(package: Any) -> Path | None:
    """Locate the editable ``compile_commands.json`` for *package*, or None.

    Yields to ``cmake`` when the package also lists ``cmake`` (for example
    ``python-cmake-library``), and returns ``None`` for non-compiled library
    packages or before an editable build has generated a compilation database.
    """
    if "cmake" in package.extensions or not is_native_module(package):
        return None
    candidates: list[Path] = []
    for root_name in ("build", "_skbuild"):
        build_root = package.directory / root_name
        if build_root.is_dir():
            candidates.extend(
                path
                for path in build_root.rglob("compile_commands.json")
                if path.is_file()
            )
    if not candidates:
        return None
    return max(candidates, key=lambda path: (path.stat().st_mtime_ns, path.as_posix()))
