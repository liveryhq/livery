"""Release wheel runners, job-built members, and contract readers for scikit-build-core.

A package that holds ``scikit-build-core`` declares the runner labels that build
its platform wheels under ``[scikit-build-core] wheel-platforms`` in its
``workshop.toml``, with optional ``wheel-builder`` (``"cibuildwheel"`` or
``"host"``) and ``allow-pure-fallback`` (``bool``) knobs. Unlike ``nanobind``,
no Conan recipe, Conan cache, or ``nanobind`` dependency is required.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from livery.footman import fail
from livery.workshop_sdk import (
    ExecRequest,
    TOMLDecodeError,
    answer,
    exec_tool,
    parse_toml_text,
)

#: The extension name as listed in ``workshop.toml``.
EXTENSION = "scikit-build-core"

#: Package contract keys under ``[scikit-build-core]``.
KIND_KEY = "kind"
WHEEL_PLATFORMS_KEY = "wheel-platforms"
WHEEL_BUILDER_KEY = "wheel-builder"
ALLOW_PURE_FALLBACK_KEY = "allow-pure-fallback"

#: Supported package kinds under ``[scikit-build-core] kind``.
PackageKind = Literal["module", "library"]
PACKAGE_KINDS: tuple[PackageKind, ...] = ("module", "library")

#: Supported wheel builder strategies.
WheelBuilder = Literal["cibuildwheel", "host"]
WHEEL_BUILDERS: tuple[WheelBuilder, ...] = ("cibuildwheel", "host")

#: Release job name declared under ``[ci.jobs.release]``.
JOB = "scikit-build-wheels"


@dataclass(frozen=True)
class _EdgeView:
    path: str
    kind: str = "runtime"
    floor: str = ""


@dataclass(frozen=True)
class _PkgView:
    directory: Path
    path: str
    name: str
    depends: tuple[_EdgeView, ...] = ()
    extensions: tuple[str, ...] = ()
    publish: bool = True
    description: str = ""
    _root: Path = Path(".")

    @property
    def root(self) -> Path:
        return self._root


def pkg_from_info(root: Path, info: Mapping[str, Any]) -> _PkgView:
    """Reconstruct a package view from a serialized `PackageInfo` mapping."""
    rel = str(info["path"])
    meta_raw = info.get("metadata")
    meta = meta_raw if isinstance(meta_raw, Mapping) else {}
    raw_deps = info.get("depends") if "depends" in info else meta.get("depends")
    deps = tuple(
        _EdgeView(
            path=str(d.get("path", "")),
            kind=str(d.get("kind", "runtime")),
            floor=str(d.get("floor", "")),
        )
        for d in (raw_deps if isinstance(raw_deps, list) else ())
        if isinstance(d, Mapping)
    )
    raw_exts = info.get("extensions")
    exts = tuple(str(e) for e in (raw_exts if isinstance(raw_exts, list) else ()))
    raw_dir = meta.get("directory")
    pkg_dir = Path(raw_dir) if isinstance(raw_dir, str) and raw_dir else (root / rel)
    return _PkgView(
        directory=pkg_dir,
        path=rel,
        name=str(info.get("name", "")),
        depends=deps,
        extensions=exts,
        publish=bool(info.get("publish", meta.get("publish", True))),
        description=str(info.get("description", meta.get("description", ""))),
        _root=root,
    )


def discover_pkgs(root: Path) -> tuple[_PkgView, ...]:
    """Return discovered workspace packages as [_PkgView][] instances."""
    raw: list[Mapping[str, Any]] = answer("workshop.packages")
    return tuple(pkg_from_info(root, item) for item in raw)


def _read_pkg_bytes(root: Path, directory: Path, filename: str) -> bytes | None:
    del root
    disk = directory / filename
    return disk.read_bytes() if disk.is_file() else None


def _is_scikit_build_project(root: Path, directory: Path) -> bool:
    """Whether *directory* is a ``scikit-build-core`` module or library package."""
    raw = _read_pkg_bytes(root, directory, "pyproject.toml")
    if raw is None:
        return False
    raw_contract = _read_pkg_bytes(root, directory, "workshop.toml")
    if raw_contract is not None:
        try:
            contract = parse_toml_text(raw_contract.decode("utf-8", errors="replace"))
        except TOMLDecodeError:
            contract = {}
        sbc = contract.get(EXTENSION)
        if isinstance(sbc, Mapping) and sbc.get(KIND_KEY) == "library":
            return True
    try:
        data = parse_toml_text(raw.decode("utf-8", errors="replace"))
    except TOMLDecodeError:
        return False
    build_sys = data.get("build-system")
    if not isinstance(build_sys, Mapping):
        return False
    reqs = build_sys.get("requires")
    names: set[str] = set()
    if isinstance(reqs, list):
        for req in reqs:
            if not isinstance(req, str):
                continue
            head = re.split(r"[<>=!~;\[@\s]", req.strip(), maxsplit=1)[0]
            if head:
                names.add(re.sub(r"[-_.]+", "-", head).lower())
    if "nanobind" in names:
        return False
    if EXTENSION in names:
        return True
    backend = build_sys.get("build-backend")
    return isinstance(backend, str) and backend.startswith("scikit_build_core")


def package_detect(root: Path) -> Callable[[Path], bool]:
    """Answer ``package.detect`` for ``scikit-build-core`` ``pyproject.toml`` files."""
    return lambda directory: _is_scikit_build_project(root, directory)


def package_identity(package: Any) -> Any:
    """Delegate ``package.identity`` to ``livery.extensions.python``."""
    import livery.extensions.python as python

    return python.pyproject_identity(package)


def holds_scikit_build_core(package: Any) -> bool:
    """Whether *package*'s extension set holds ``scikit-build-core``."""
    return EXTENSION in getattr(package, "extensions", ())


def _contract_table(package: Any) -> dict[str, Any]:
    """The ``[scikit-build-core]`` table of *package*'s own contract, or empty."""
    contract = answer("workshop.contract", package.path)
    table = contract.get(EXTENSION) if isinstance(contract, Mapping) else None
    return dict(table) if isinstance(table, Mapping) else {}


def _effective_table(package: Any) -> dict[str, Any]:
    """The effective ``[scikit-build-core]`` table after subtree inheritance."""
    try:
        _ = package.root
    except ValueError:
        return _contract_table(package)
    contract = answer("workshop.effective-contract", package.path)
    table = contract.get(EXTENSION) if isinstance(contract, Mapping) else None
    return dict(table) if isinstance(table, Mapping) else {}


def declared_kind(package: Any) -> PackageKind:
    """Whether *package* is a compiled ``"module"`` (default) or ``"library"``."""
    raw = _contract_table(package).get(KIND_KEY, "module")
    return "library" if raw == "library" else "module"


def is_native_module(package: Any) -> bool:
    """Whether *package* compiles a native extension module (``kind == "module"``)."""
    return holds_scikit_build_core(package) and declared_kind(package) == "module"


def declared_wheel_platforms(package: Any) -> list[str]:
    """Runner labels declared under ``[scikit-build-core] wheel-platforms``."""
    where = f"{package.path}: [{EXTENSION}] {WHEEL_PLATFORMS_KEY}"
    if not is_native_module(package):
        own_declared: Any = _contract_table(package).get(WHEEL_PLATFORMS_KEY)
        if own_declared is not None:
            fail(
                f"{where} is declared on a package that builds no {EXTENSION}"
                " module, and no wheels job builds its wheel; remove the key"
            )
        return []
    table = _effective_table(package)
    declared: Any = table.get(WHEEL_PLATFORMS_KEY)
    if declared is None:
        fail(
            f"{where} is missing: a package that holds {EXTENSION} names the"
            ' runner labels that build its wheels, like ["ubuntu-latest",'
            ' "macos-latest", "windows-latest"]'
        )
    if not declared:
        fail(
            f'{where} must be a non-empty list of runner labels, like ["ubuntu-latest"]'
        )
    labels: list[str] = []
    for label in declared:
        if not str(label).strip():
            fail(f"{where} entry {label!r} is not a runner label")
        labels.append(str(label))
    return labels


def declared_wheel_builder(package: Any) -> WheelBuilder:
    """The wheel builder declared for *package* (default ``"cibuildwheel"``)."""
    raw = _effective_table(package).get(WHEEL_BUILDER_KEY, "cibuildwheel")
    return "host" if raw == "host" else "cibuildwheel"


def declared_allow_pure_fallback(package: Any) -> bool:
    """Whether *package* accepts a ``none-any`` pure fallback wheel."""
    table = _effective_table(package)
    return bool(table.get(ALLOW_PURE_FALLBACK_KEY, False))


def job_built_members(root: Path) -> dict[str, str]:
    """Every compiled ``scikit-build-core`` module in *root*, mapped to its job."""
    packages = discover_pkgs(root)
    return {package.path: JOB for package in packages if is_native_module(package)}


def wheel_runners(root: Path) -> list[str]:
    """Deduplicated runner labels across all ``scikit-build-core`` packages."""
    labels: list[str] = []
    for package in discover_pkgs(root):
        for label in declared_wheel_platforms(package):
            if label not in labels:
                labels.append(label)
    return labels


def has_wheel_runners(root: Path) -> bool:
    """Whether *root* has any ``scikit-build-core`` wheel runner labels."""
    return bool(wheel_runners(root))


def host_build(root: Path) -> None:
    """Build this runner's ``scikit-build-core`` release artifacts at HEAD."""
    head_res = exec_tool(ExecRequest(("git", "rev-parse", "HEAD")))
    if head_res.exit_code != 0:
        fail(f"git rev-parse HEAD exited {head_res.exit_code}: {head_res.stderr_text}")
    resolved_ref = head_res.stdout_text.strip()
    epoch_res = exec_tool(
        ExecRequest(("git", "log", "-1", "--format=%ct", resolved_ref))
    )
    epoch = int(epoch_res.stdout_text.strip() or "0") if epoch_res.exit_code == 0 else 0
    raw_plan: list[Mapping[str, Any]] = answer(f"workshop.release-plan:{resolved_ref}")
    raw_built = answer("job-built-members")
    built = raw_built if isinstance(raw_built, Mapping) else {}
    native: list[_PkgView] = []
    for entry in raw_plan:
        pkg = pkg_from_info(root, entry["package"])
        if built.get(pkg.path) == JOB and is_native_module(pkg):
            native.append(pkg)
    if not native:
        print("  no scikit-build-core members in this release; nothing to build")
        return
    for package in native:
        dist_raw = answer(f"workshop.build-release:{epoch}", package.path)
        dist = Path(str(dist_raw)) if dist_raw else package.directory / "dist"
        wheels = ", ".join(sorted(w.name for w in dist.glob("*.whl")))
        print(f"  {package.name}: {wheels}")
