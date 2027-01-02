"""Editable freshness checking, auto-rebuild, ``cache-keys``, and ``extra-reads``."""

from __future__ import annotations

import contextlib
import contextvars
import hashlib
import importlib.metadata
import json
import os
import re
import sys
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any, cast

import livery.extensions.rust as rust
from livery.extensions.maturin import _ci
from livery.extensions.maturin._cargo_deps import (
    closure_input_files,
    render_uv_cache_keys,
)
from livery.extensions.maturin._ci import holds_maturin
from livery.footman import fail
from livery.workshop_sdk import (
    ExecRequest,
    PackageInfo,
    StepInput,
    UnitResult,
    answer,
    exec_tool,
    is_host_bound,
)

#: Step name registered in ``extension.toml``.
STEP = "build.maturin-editable"

#: Relative directory under the workspace root storing editable build stamps.
STAMP_DIR = ".workshop/maturin"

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
        "build",
        "dist",
        "target",
    }
)


def _slug(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9_-]", "-", name)


def _rel_target_for(root: Path) -> str:
    ws_dir = Path(str(answer("workshop.workspace-dir")))
    return root.resolve().relative_to(ws_dir.resolve()).as_posix() or "."


def venv_python(venv_dir: Path) -> Path:
    """Resolve the Python executable inside *venv_dir*."""
    if os.name == "nt":
        return venv_dir / "Scripts" / "python.exe"
    return venv_dir / "bin" / "python"


def step_option(step_name: str, package: Any, opt_name: str) -> Any:
    """Read *opt_name* on *step_name* for *package* via the bound SDK host."""
    pkg_dir = _ci.pkg_dir_for(package)
    rel = _rel_target_for(pkg_dir)
    return answer(f"workshop.step-option:{step_name}:{opt_name}", rel)


def _coverage_active(root: Path) -> bool:
    """Whether ``maturin`` contributes LLVM coverage instrumentation in *root*."""
    if not (root / "workshop.toml").is_file():
        return False
    contribs = answer("workshop.contributions-for:coverage", _rel_target_for(root))
    return isinstance(contribs, list) and "maturin" in contribs


def sync_cache_keys(step_input: StepInput) -> UnitResult:
    """Render ``[tool.uv] cache-keys`` across every ``maturin`` member during sync."""
    ws_root = Path(str(answer("workshop.workspace-dir")))
    for package in _ci.discover_packages_shim(ws_root):
        if holds_maturin(package):
            render_uv_cache_keys(ws_root, package)
    return UnitResult(unit=step_input.target, status="ok")


def dependency_closure(root: Path, package: Any) -> tuple[Any, ...]:
    """*package* followed by all transitive workspace dependencies in path order."""
    pkg = _ci.as_package_shim(package, root)
    all_pkgs = _ci.discover_packages_shim(root)
    by_path = {member.path: member for member in all_pkgs}
    by_path.setdefault(pkg.path, pkg)
    needed: set[str] = {pkg.path}
    frontier: list[tuple[str, bool]] = [(pkg.path, True)]
    while frontier:
        path, is_seed = frontier.pop()
        cur = by_path.get(path)
        for edge in getattr(cur, "depends", ()) if cur is not None else ():
            kind = edge.kind
            is_test = kind == "test" or kind.startswith("extra:")
            if is_test and not is_seed:
                continue
            dep_path = edge.path
            if dep_path and dep_path not in needed:
                needed.add(dep_path)
                frontier.append((dep_path, False))
    others = sorted(
        (by_path[p] for p in needed if p != pkg.path and p in by_path),
        key=lambda member: member.path,
    )
    return (pkg, *others)


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def native_fingerprint(root: Path, package: Any) -> dict[str, str]:
    """Map root-relative POSIX path to SHA-256 digest for *package*'s Rust inputs."""
    root_resolved = root.resolve()
    return {
        path.resolve().relative_to(root_resolved).as_posix(): _sha256_file(path)
        for path in closure_input_files(root, package)
    }


def _stamp_path(root: Path, package: Any) -> Path:
    return root / STAMP_DIR / f"{_slug(str(package.path))}.json"


def _binaries_fingerprint(
    package: Any, extensions: tuple[Path, ...] | None = None
) -> dict[str, str]:
    bins = compiled_extensions(package) if extensions is None else extensions
    return {path.resolve().as_posix(): _sha256_file(path) for path in bins}


def _read_stamp(
    path: Path,
) -> tuple[str, bool, dict[str, str], dict[str, str] | None] | None:
    if not path.is_file():
        return None
    try:
        raw = json.loads(path.read_text("utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(raw, dict):
        return None
    py = raw.get("python")
    cov = bool(raw.get("instrument_coverage", False))
    inputs = raw.get("inputs")
    raw_bins = raw.get("binaries")
    if not isinstance(py, str) or not isinstance(inputs, dict):
        return None
    if raw_bins is not None and not isinstance(raw_bins, dict):
        return None
    binaries = (
        {str(k): str(v) for k, v in raw_bins.items()}
        if isinstance(raw_bins, dict)
        else None
    )
    return py, cov, {str(k): str(v) for k, v in inputs.items()}, binaries


def write_stamp(
    root: Path,
    package: Any,
    inputs: dict[str, str],
    *,
    instrument_coverage: bool = False,
) -> Path:
    """Persist *package*'s editable Cargo input and compiled-binary fingerprint."""
    path = _stamp_path(root, package)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "binaries": dict(sorted(_binaries_fingerprint(package).items())),
        "instrument_coverage": instrument_coverage,
        "python": sys.executable,
        "inputs": dict(sorted(inputs.items())),
    }
    path.write_text(
        json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    return path


def compiled_extensions(package: Any) -> tuple[Path, ...]:
    """Existing compiled ``.so`` / ``.pyd`` binaries of *package*'s source.

    For a package the others use from its release, the environment holds
    that release, so only the binaries in the package's directory count.
    """
    pkg_dir = _ci.pkg_dir_for(package)
    found: dict[str, Path] = {}
    dist: importlib.metadata.Distribution | None = None
    if not package.use_release:
        with contextlib.suppress(importlib.metadata.PackageNotFoundError):
            dist = importlib.metadata.distribution(str(package.name))
    if dist is not None:
        for entry in dist.files or ():
            if entry.suffix.lower() in COMPILED_SUFFIXES:
                located = Path(str(dist.locate_file(entry)))
                if located.is_file():
                    found[located.as_posix()] = located
    if pkg_dir.is_dir():
        for candidate in sorted(pkg_dir.rglob("*"), key=lambda item: item.as_posix()):
            if not candidate.is_file():
                continue
            rel_parts = candidate.relative_to(pkg_dir).parts
            if any(part in _IGNORED_DIRS for part in rel_parts[:-1]):
                continue
            if candidate.suffix.lower() in COMPILED_SUFFIXES:
                found[candidate.as_posix()] = candidate
    return tuple(found[key] for key in sorted(found))


def stale_reasons(
    root: Path,
    package: Any,
    *,
    instrument_coverage: bool | None = None,
) -> tuple[tuple[str, ...], dict[str, str]]:
    """Return ``(reasons, current_fingerprint)`` explaining why *package* is stale."""
    want_cov = (
        _coverage_active(root) if instrument_coverage is None else instrument_coverage
    )
    inputs = native_fingerprint(root, package)
    extensions = compiled_extensions(package)
    stamp_file = _stamp_path(root, package)
    recorded = _read_stamp(stamp_file)
    if recorded is None:
        if not extensions:
            return ("no compiled extension binary found",), inputs
        if want_cov:
            return ("coverage instrumentation requested",), inputs
        newest_input = max(
            ((root / rel).stat().st_mtime for rel in inputs),
            default=0.0,
        )
        oldest_binary = min(path.stat().st_mtime for path in extensions)
        if oldest_binary >= newest_input:
            write_stamp(root, package, inputs, instrument_coverage=False)
            return (), inputs
        newer = sorted(
            rel for rel in inputs if (root / rel).stat().st_mtime > oldest_binary
        )
        return tuple(f"{rel} is newer than compiled binary" for rel in newer), inputs

    recorded_python, recorded_cov, recorded_inputs, recorded_bins = recorded
    reasons: list[str] = []
    if recorded_python != sys.executable:
        reasons.append("active Python interpreter changed")
    if recorded_cov != want_cov:
        reasons.append(
            "coverage instrumentation enabled"
            if want_cov
            else "coverage instrumentation disabled"
        )
    if not extensions:
        reasons.append("no compiled extension binary found")
    else:
        current_bins = _binaries_fingerprint(package, extensions)
        if (recorded_bins is None and want_cov) or (
            recorded_bins is not None and current_bins != recorded_bins
        ):
            reasons.append("compiled extension binary changed")
    for rel, digest in inputs.items():
        if recorded_inputs.get(rel) != digest:
            reasons.append(f"{rel} changed")
    for rel in sorted(set(recorded_inputs) - set(inputs)):
        reasons.append(f"{rel} removed")
    return tuple(reasons), inputs


def rebuild_editable(
    root: Path, package: Any, *, instrument_coverage: bool = False
) -> None:
    """Reinstall *package* in editable mode against the workspace's ``.venv``.

    A package the others use from its release is built in its own source
    directory and not installed, so the environment keeps the release.
    """
    pkg = _ci.as_package_shim(package, root)
    env = dict(rust.rust_env(root, packages=(pkg,)))
    venv_dir = root / ".venv"
    if venv_dir.is_dir():
        py_exe = venv_python(venv_dir)
        if py_exe.exists():
            env["PYO3_PYTHON"] = str(py_exe)
    else:
        env.setdefault("PYO3_PYTHON", sys.executable)
    if instrument_coverage:
        existing = env.get("RUSTFLAGS", "").strip()
        if "-C instrument-coverage" not in existing:
            env["RUSTFLAGS"] = f"{existing} -C instrument-coverage".strip()
        env.setdefault("LLVM_PROFILE_FILE", os.devnull)
    render_uv_cache_keys(root, pkg)
    argv: tuple[str, ...]
    if pkg.use_release:
        # maturin refuses to start outside an environment, also when it
        # installs nothing into it.
        env.setdefault("VIRTUAL_ENV", str(venv_dir))
        argv = (sys.executable, "-m", "maturin", "develop", "--skip-install")
        rel_cwd = pkg.path
    else:
        args = ["sync", "--project", str(root)]
        if (root / "uv.lock").is_file():
            args.append("--locked")
        args.extend(["--inexact", "--reinstall-package", pkg.name])
        argv = ("uv", *args)
        rel_cwd = _rel_target_for(root)
    res = exec_tool(ExecRequest(argv=argv, cwd=rel_cwd, env=env))
    code, stdout, stderr = res.exit_code, res.stdout_text, res.stderr_text
    if code != 0:
        fail(
            f"rebuilding editable {pkg.name} exited {code}:\n"
            f"{stdout[-20000:]}{stderr[-4000:]}"
        )


def ensure_fresh(step_input: StepInput) -> UnitResult:
    """Verify *step_input*'s editable binary is fresh, rebuilding if configured."""
    ws_root = Path(str(answer("workshop.workspace-dir")))
    scoped = cast("list[Mapping[str, Any]]", step_input.config["scoped_packages"])
    package = _ci.as_package_shim(PackageInfo.from_data(scoped[0]), ws_root)
    if not holds_maturin(package):
        return UnitResult(unit=step_input.target, status="ok")
    if os.environ.get("WORKSHOP_SKIP_NATIVE_SYNC") == "1":
        return UnitResult(unit=step_input.target, status="ok")
    want_cov = _coverage_active(ws_root)
    reasons, _inputs = stale_reasons(ws_root, package, instrument_coverage=want_cov)
    if not reasons:
        return UnitResult(unit=step_input.target, status="ok")
    summary = ", ".join(reasons[:3]) + (
        f" (+{len(reasons) - 3} more)" if len(reasons) > 3 else ""
    )
    auto_rebuild = bool(step_option(STEP, package, "auto-rebuild"))
    if not auto_rebuild:
        fail(
            f"{package.name}: editable maturin extension is stale ({summary});"
            " rebuild it before running tests or enable auto-rebuild"
        )
    print(f"  maturin: rebuilding {package.name} ({summary})")
    rebuild_editable(ws_root, package, instrument_coverage=want_cov)
    write_stamp(
        ws_root,
        package,
        native_fingerprint(ws_root, package),
        instrument_coverage=want_cov,
    )
    return UnitResult(unit=step_input.target, status="ok")


def extra_test_reads(root: Path, package: Any) -> tuple[str, ...]:
    """Root-relative Cargo/Rust paths for *package*'s per-item pytest read-sets."""
    closure = dependency_closure(root, package)
    native_members = [member for member in closure if holds_maturin(member)]
    if not native_members:
        return ()
    root_resolved = root.resolve()
    seen: set[str] = set()
    for member in native_members:
        for path in closure_input_files(root, member):
            seen.add(f"//{path.resolve().relative_to(root_resolved).as_posix()}")
    return tuple(sorted(seen))


def extra_test_reads_provider(
    root: Path | str = ".",
) -> tuple[Callable[[Path, Any], tuple[str, ...]], ...]:
    """Answer ``python.test.extra-reads`` with `extra_test_reads`."""
    del root
    saved_ctx = contextvars.copy_context()

    def _bound_extra_reads(r: Path, pkg: Any) -> tuple[str, ...]:
        if is_host_bound():
            return extra_test_reads(r, pkg)
        return saved_ctx.run(extra_test_reads, r, pkg)

    return (_bound_extra_reads,)


def built_test_files(root: Path, package: Any) -> dict[str, tuple[str, ...]]:
    """The compiled modules in *package*'s closure, each with the tool that builds it.

    `extra_test_reads` names the sources of every one of them.
    """
    root_resolved = root.resolve()
    return {
        built.relative_to(root_resolved).as_posix(): ("rust",)
        for member in dependency_closure(root, package)
        if holds_maturin(member)
        for path in compiled_extensions(member)
        if (built := path.resolve()).is_relative_to(root_resolved)
    }


def built_test_files_provider(
    root: Path | str = ".",
) -> tuple[Callable[[Path, Any], dict[str, tuple[str, ...]]], ...]:
    """Answer ``python.test.built-files`` with `built_test_files`."""
    del root
    saved_ctx = contextvars.copy_context()

    def _bound_built_files(r: Path, pkg: Any) -> dict[str, tuple[str, ...]]:
        if is_host_bound():
            return built_test_files(r, pkg)
        return saved_ctx.copy().run(built_test_files, r, pkg)

    return (_bound_built_files,)


__all__ = [
    "COMPILED_SUFFIXES",
    "STAMP_DIR",
    "STEP",
    "PackageInfo",
    "built_test_files",
    "built_test_files_provider",
    "compiled_extensions",
    "dependency_closure",
    "ensure_fresh",
    "extra_test_reads",
    "extra_test_reads_provider",
    "native_fingerprint",
    "rebuild_editable",
    "stale_reasons",
    "step_option",
    "sync_cache_keys",
    "venv_python",
    "write_stamp",
]
