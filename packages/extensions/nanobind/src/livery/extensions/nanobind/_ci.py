"""The wheels job's runners, the members it builds, and what each of its legs builds."""

from __future__ import annotations

import re
import shutil
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, cast

from livery.footman import fail
from livery.workshop_sdk import (
    ExecRequest,
    PackageInfo,
    TOMLDecodeError,
    answer,
    exec_tool,
    find_workspace_root,
    normalize_relpath,
    parse_toml_text,
    read_file,
)

#: The extension whose packages build platform wheels.
EXTENSION = "nanobind"

#: The package contract key naming the runner labels that build its wheels.
WHEEL_PLATFORMS_KEY = "wheel-platforms"

#: The package contract key selecting cibuildwheel vs host wheel building.
WHEEL_BUILDER_KEY = "wheel-builder"

#: Supported wheel builder strategies.
WheelBuilder = Literal["cibuildwheel", "host"]
WHEEL_BUILDERS: tuple[WheelBuilder, ...] = ("cibuildwheel", "host")

#: The release trigger's job that builds the members before the wave.
JOB = "wheels"

#: The ecosystem of a conan package, as the ``distributions`` query names it.
CONAN = "conan"


@dataclass(frozen=True)
class EdgeShim:
    """Minimal dependency edge shim matching ``Package.depends`` attributes."""

    path: str
    kind: str = "runtime"
    floor: str = ""


@dataclass(frozen=True)
class PackageShim:
    """Minimal package shim compatible with ``python`` and ``conan`` extensions."""

    directory: Path
    path: str
    name: str
    depends: tuple[EdgeShim, ...] = ()
    extensions: tuple[str, ...] = ()
    publish: bool = True
    description: str = ""
    categories: tuple[str, ...] = ()
    step_options: tuple[Any, ...] = ()
    test_routes: tuple[Any, ...] = ()
    test_selection: str = "shadow"
    test_reads: tuple[str, ...] = ()
    platform_neutral: bool | None = None
    runners: tuple[str, ...] = ()
    contract_depends: tuple[EdgeShim, ...] = ()

    @property
    def root(self) -> Path:
        found = find_workspace_root(str(self.directory))
        assert found is not None
        return Path(found)


def pkg_dir_for(package: Any) -> Path:
    raw = getattr(package, "directory", None)
    if isinstance(raw, Path):
        return raw
    meta = cast("Mapping[str, Any]", package.metadata)
    return Path(str(meta["directory"]))


def step_package_shim(step_input: Any, ws_root: Path) -> Any:
    scoped = cast("list[Mapping[str, Any]]", step_input.config["scoped_packages"])
    return as_package_shim(PackageInfo.from_data(scoped[0]), ws_root)


def as_package_shim(package: Any, root: Path | None = None) -> Any:
    if hasattr(package, "directory"):
        return package
    ws_root = root or Path(str(answer("workshop.workspace-dir")))
    rel = str(getattr(package, "path", "."))
    meta_raw = getattr(package, "metadata", None)
    meta = meta_raw if isinstance(meta_raw, Mapping) else {}
    raw_deps = meta.get("depends", ())
    edges = tuple(
        EdgeShim(
            path=str(d.get("path") or ""),
            kind=str(d.get("kind") or "runtime"),
            floor=str(d.get("floor") or ""),
        )
        for d in (raw_deps if isinstance(raw_deps, (list, tuple)) else ())
        if isinstance(d, Mapping)
    )
    meta_dir = meta.get("directory")
    pkg_dir = (
        Path(meta_dir)
        if isinstance(meta_dir, str) and meta_dir
        else (ws_root if rel in ("", ".") else ws_root / rel)
    )
    pub_val = getattr(package, "publish", meta.get("publish", True))
    return PackageShim(
        directory=pkg_dir,
        path=rel,
        name=str(getattr(package, "name", "")),
        depends=edges,
        extensions=tuple(str(e) for e in getattr(package, "extensions", ())),
        publish=bool(pub_val),
        description=str(meta.get("description", "")),
    )


def _rel_target_for(path: Path) -> str:
    ws_dir = Path(str(answer("workshop.workspace-dir")))
    return path.resolve().relative_to(ws_dir.resolve()).as_posix() or "."


def _read_pkg_bytes(root: Path, directory: Path, filename: str) -> bytes | None:
    del root
    candidate = directory / filename
    if candidate.is_file():
        return candidate.read_bytes()
    return read_file(_rel_target_for(candidate))


def _build_system_requires(root: Path, directory: Path) -> frozenset[str]:
    """Normalized package names listed in ``[build-system] requires``."""
    raw = _read_pkg_bytes(root, directory, "pyproject.toml")
    if raw is None:
        return frozenset()
    try:
        data = parse_toml_text(raw.decode("utf-8", errors="replace"))
    except TOMLDecodeError:
        return frozenset()
    build_sys = data.get("build-system")
    reqs = build_sys.get("requires") if isinstance(build_sys, dict) else None
    if not isinstance(reqs, list):
        return frozenset()
    names: set[str] = set()
    for req in reqs:
        if not isinstance(req, str):
            continue
        head = re.split(r"[<>=!~;\[@\s]", req.strip(), maxsplit=1)[0]
        if head:
            names.add(re.sub(r"[-_.]+", "-", head).lower())
    return frozenset(names)


def package_detect(root: Path) -> Callable[[Path], bool]:
    """Answer ``package.detect`` for ``pyproject.toml`` requiring ``nanobind``."""
    return lambda directory: EXTENSION in _build_system_requires(root, directory)


def package_identity(package: Any) -> Any:
    """Delegate ``package.identity`` to ``livery.extensions.python``."""
    import livery.extensions.python as python

    return python.pyproject_identity(as_package_shim(package))


def _package_extensions(package: Any) -> tuple[str, ...]:
    return tuple(str(e) for e in getattr(package, "extensions", ()))


def holds_nanobind(package: Any) -> bool:
    """Whether *package*'s set holds nanobind."""
    return EXTENSION in _package_extensions(package)


def releases_a_conan_package(package: Any) -> bool:
    """Whether *package* releases a conan package."""
    rel = _rel_target_for(pkg_dir_for(package))
    released: list[Any] = answer("distributions", rel)
    return any(
        isinstance(pair, (list, tuple)) and len(pair) == 2 and pair[0] == CONAN
        for pair in released
    )


def _discover_packages(root: Path) -> tuple[PackageShim, ...]:
    raw_pkgs: list[Mapping[str, Any]] = answer(
        "workshop.packages", _rel_target_for(root)
    )
    return tuple(
        as_package_shim(PackageInfo.from_data(item), root) for item in raw_pkgs
    )


def job_built_members(root: Path | str = ".") -> dict[str, str]:
    """The members the wheels job builds before the wave, each path to the job."""
    ws_root = (
        Path(str(answer("workshop.workspace-dir"))) if isinstance(root, str) else root
    )
    packages = _discover_packages(ws_root)
    if not any(holds_nanobind(package) for package in packages):
        return {}
    return {
        package.path: JOB
        for package in packages
        if holds_nanobind(package) or releases_a_conan_package(package)
    }


def _read_own_package_contract(package: Any) -> Mapping[str, Any]:
    pkg_dir = pkg_dir_for(package)
    found_ws = find_workspace_root(str(pkg_dir))
    if found_ws is not None and _rel_target_for(Path(found_ws)) == ".":
        raw: Mapping[str, Any] = answer(
            "workshop.contract", normalize_relpath(str(package.path))
        )
        return raw
    c_file = pkg_dir / "workshop.toml"
    return parse_toml_text(c_file.read_text("utf-8")) if c_file.is_file() else {}


def _effective_package_contract(package: Any) -> Mapping[str, Any]:
    raw: Mapping[str, Any] = answer(
        "workshop.effective-contract", _rel_target_for(pkg_dir_for(package))
    )
    return raw


def declared_wheel_platforms(package: Any) -> list[str]:
    """The runner labels *package* declares under ``[nanobind] wheel-platforms``."""
    where = f"{package.path}: [{EXTENSION}] {WHEEL_PLATFORMS_KEY}"
    if not holds_nanobind(package):
        own_table = _read_own_package_contract(package).get(EXTENSION) or {}
        own_declared: Any = (
            own_table.get(WHEEL_PLATFORMS_KEY)
            if isinstance(own_table, Mapping)
            else None
        )
        if own_declared is not None:
            fail(
                f"{where} is declared on a package that holds no {EXTENSION},"
                " and no wheels job builds its wheel; remove the key"
            )
        return []
    contract = _effective_package_contract(package)
    table = contract.get(EXTENSION) or {}
    declared: Any = (
        table.get(WHEEL_PLATFORMS_KEY) if isinstance(table, Mapping) else None
    )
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
    for label in declared:
        if not str(label).strip():
            fail(f"{where} entry {label!r} is not a runner label")
    return [str(label) for label in declared]


def declared_wheel_builder(package: Any) -> WheelBuilder:
    """Wheel builder from ``[nanobind] wheel-builder`` (default ``"cibuildwheel"``)."""
    contract = _effective_package_contract(package)
    table = contract.get(EXTENSION) or {}
    raw = (
        table.get(WHEEL_BUILDER_KEY, "cibuildwheel")
        if isinstance(table, Mapping)
        else "cibuildwheel"
    )
    return "host" if raw == "host" else "cibuildwheel"


def wheel_runners(root: Path) -> list[str]:
    """The wheels job's legs: every label the packages declare, once, in order."""
    labels: list[str] = []
    for package in _discover_packages(root):
        for label in declared_wheel_platforms(package):
            if label not in labels:
                labels.append(label)
    return labels


def _git_head_and_epoch(root: Path) -> tuple[str, int]:
    rel = _rel_target_for(root)
    sha_res = exec_tool(ExecRequest(argv=("git", "rev-parse", "HEAD"), cwd=rel))
    resolved_ref = sha_res.stdout_text.strip()
    ts_res = exec_tool(
        ExecRequest(
            argv=("git", "log", "-1", "--format=%ct", resolved_ref),
            cwd=rel,
        )
    )
    epoch = int(ts_res.stdout_text.strip() or "0") if ts_res.exit_code == 0 else 0
    return resolved_ref, epoch


def host_build(root: Path) -> None:
    """Build this host's native artifacts for the release at *root*'s HEAD."""
    from livery.extensions import conan

    resolved_ref, epoch = _git_head_and_epoch(root)
    rel_ws = _rel_target_for(root) or "."
    raw_plan = answer(f"workshop.release-plan:{resolved_ref}", rel_ws)
    plan_entries = raw_plan if isinstance(raw_plan, list) else []
    members: list[tuple[PackageShim, str]] = [
        (
            as_package_shim(PackageInfo.from_data(entry["package"]), root),
            str(entry["version"]),
        )
        for entry in plan_entries
        if isinstance(entry, Mapping) and isinstance(entry.get("package"), Mapping)
    ]
    released = {package.path: version for package, version in members}
    raw_built = answer("job-built-members", rel_ws)
    built = raw_built if isinstance(raw_built, Mapping) else {}

    conan_members: list[tuple[PackageShim, str]] = []
    native: list[PackageShim] = []
    for package, version in members:
        if package.path not in built:
            continue
        if releases_a_conan_package(package):
            conan_members.append((package, version))
        else:
            native.append(package)
    if not native and not conan_members:
        print("  no native members in this release; nothing to build")
        return
    with conan.workspace_aside(root):
        for package, version in conan_members:
            pkg_rel = _rel_target_for(package.directory) or package.path
            answer(f"workshop.build-release:{epoch}", pkg_rel)
            dist = package.directory / "dist"
            archive = conan.save_cache(package, version, dist)
            print(f"  {package.name}: {archive.name}")
        for package in native:
            pkg_rel = _rel_target_for(package.directory) or package.path
            dist_raw = str(answer(f"workshop.build-release:{epoch}", pkg_rel))
            dist = Path(dist_raw) if dist_raw else (package.directory / "dist")
            wheels = ", ".join(sorted(w.name for w in dist.glob("*.whl")))
            print(f"  {package.name}: {wheels}")
        for package in native:
            floor_legs(package, root, released, epoch=epoch)


def floor_legs(
    package: Any, root: Path, released: dict[str, str], *, epoch: int = 0
) -> None:
    """Prove every floor *package* declares on a conan package, one leg each."""
    import livery.extensions.conan as conan
    import livery.extensions.python as python
    from livery.extensions.nanobind import _build

    pkg = as_package_shim(package, root)
    by_path = {member.path: member for member in _discover_packages(root)}
    for edge in pkg.depends:
        dependency = by_path.get(edge.path)
        if dependency is None or not edge.floor:
            continue
        if not releases_a_conan_package(dependency):
            continue
        floor = edge.floor
        if released.get(edge.path) == floor:
            print(
                f"  {pkg.name}: the floor on {dependency.name} is"
                f" {floor}, the version this wave releases; the build"
                " above already linked it"
            )
            continue
        conan.restore_from_releases(root, dependency.name, floor, cwd=pkg.directory)
        dist = pkg.directory / "build" / "floor"
        shutil.rmtree(dist, ignore_errors=True)
        profile = pkg.directory / "build" / "floor-profile.txt"
        profile.parent.mkdir(parents=True, exist_ok=True)
        profile.write_text(
            f"[replace_requires]\n{dependency.name}/*: {dependency.name}/{floor}\n",
            encoding="utf-8",
        )
        pinned = f"{_build.conan_install_args(pkg)};-pr:h;{profile.as_posix()}"
        _build.build_wheels(
            pkg,
            root,
            dist,
            epoch=epoch,
            conan_install_args=pinned,
            one_host_wheel=True,
        )
        python.run_isolated_test(pkg, root, wheels_dir=dist)
        print(f"  {pkg.name}: floor leg green against {dependency.name} {floor}")
