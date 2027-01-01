"""Release wheel runners, ``job-built-members``, and contracts for ``maturin``."""

from __future__ import annotations

import re
import shutil
import tempfile
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, cast

import livery.extensions.rust as rust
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

#: Extension name as listed in ``workshop.toml``.
EXTENSION = "maturin"

#: Package contract keys under ``[maturin]``.
WHEEL_PLATFORMS_KEY = "wheel-platforms"
WHEEL_BUILDER_KEY = "wheel-builder"

#: Supported wheel builder strategies.
WheelBuilder = Literal["cibuildwheel", "host"]
WHEEL_BUILDERS: tuple[WheelBuilder, ...] = ("cibuildwheel", "host")

#: Release job name declared under ``[ci.jobs.release]``.
JOB = "maturin-wheels"

_KNOWN_EXTENSION_REQUIRES: dict[str, tuple[str, ...]] = {
    "maturin": ("python", "rust"),
    "nanobind": ("python", "cpp", "cmake", "conan"),
    "scikit-build-core": ("python", "cmake", "cpp"),
}


def _expand_extensions(raw: Sequence[str]) -> tuple[str, ...]:
    seen: list[str] = []
    queue = list(raw)
    while queue:
        cur = queue.pop(0)
        if cur and cur not in seen:
            seen.append(cur)
            queue.extend(_KNOWN_EXTENSION_REQUIRES.get(cur, ()))
    return tuple(seen)


@dataclass(frozen=True)
class EdgeShim:
    """Minimal dependency edge shim matching ``Package.depends`` attributes."""

    path: str
    kind: str = "runtime"
    floor: str = ""


@dataclass(frozen=True)
class PackageShim:
    """Minimal package shim compatible with ``python`` and ``rust`` extensions."""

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
        extensions=_expand_extensions(
            tuple(str(e) for e in getattr(package, "extensions", ()))
        ),
        publish=bool(pub_val),
        description=str(meta.get("description", "")),
    )


def _rel_target_for(path: Path) -> str:
    ws_dir = Path(str(answer("workshop.workspace-dir")))
    return path.resolve().relative_to(ws_dir.resolve()).as_posix() or "."


def discover_packages_shim(root: Path) -> tuple[Any, ...]:
    raw_pkgs: list[Mapping[str, Any]] = answer(
        "workshop.packages", _rel_target_for(root)
    )
    return tuple(
        as_package_shim(PackageInfo.from_data(item), root) for item in raw_pkgs
    )


def _read_pkg_bytes(root: Path, directory: Path, filename: str) -> bytes | None:
    del root
    candidate = directory / filename
    if candidate.is_file():
        return candidate.read_bytes()
    return read_file(_rel_target_for(candidate))


def _is_maturin_project(root: Path, directory: Path) -> bool:
    """Whether ``pyproject.toml`` declares ``maturin`` in ``[build-system]``."""
    raw = _read_pkg_bytes(root, directory, "pyproject.toml")
    if raw is None:
        return False
    try:
        data = parse_toml_text(raw.decode("utf-8", errors="replace"))
    except TOMLDecodeError:
        return False
    build_sys = data.get("build-system")
    if not isinstance(build_sys, dict):
        return False
    reqs = build_sys.get("requires")
    if isinstance(reqs, list):
        for req in reqs:
            if not isinstance(req, str):
                continue
            head = re.split(r"[<>=!~;\[@\s]", req.strip(), maxsplit=1)[0]
            if head and re.sub(r"[-_.]+", "-", head).lower() == EXTENSION:
                return True
    backend = build_sys.get("build-backend")
    return isinstance(backend, str) and (
        backend == EXTENSION or backend.startswith(f"{EXTENSION}.")
    )


def package_detect(root: Path) -> Callable[[Path], bool]:
    """Answer ``package.detect`` for ``maturin`` ``pyproject.toml`` files."""
    return lambda directory: _is_maturin_project(root, directory)


def package_identity(package: Any) -> Any:
    """Delegate ``package.identity`` to ``livery.extensions.python``."""
    import livery.extensions.python as python

    return python.pyproject_identity(as_package_shim(package))


def package_extensions_of(package: Any) -> tuple[str, ...]:
    return _expand_extensions(tuple(str(e) for e in getattr(package, "extensions", ())))


def holds_maturin(package: Any) -> bool:
    """Whether *package*'s extension set holds ``maturin``."""
    return EXTENSION in package_extensions_of(package)


def _contract_table(package: Any) -> dict[str, Any]:
    pkg_dir = pkg_dir_for(package)
    found_ws = find_workspace_root(str(pkg_dir))
    if found_ws is not None and _rel_target_for(Path(found_ws)) == ".":
        raw = answer("workshop.contract", normalize_relpath(str(package.path)))
        table = raw.get(EXTENSION) if isinstance(raw, Mapping) else None
        return dict(table) if isinstance(table, Mapping) else {}
    c_file = pkg_dir / "workshop.toml"
    if not c_file.is_file():
        return {}
    data = parse_toml_text(c_file.read_text("utf-8"))
    table = data.get(EXTENSION)
    return dict(table) if isinstance(table, Mapping) else {}


def _effective_table(package: Any) -> dict[str, Any]:
    raw = answer("workshop.effective-contract", _rel_target_for(pkg_dir_for(package)))
    table = raw.get(EXTENSION) if isinstance(raw, Mapping) else None
    return dict(table) if isinstance(table, Mapping) else {}


def declared_wheel_platforms(package: Any) -> list[str]:
    """Runner labels declared under ``[maturin] wheel-platforms``."""
    where = f"{package.path}: [{EXTENSION}] {WHEEL_PLATFORMS_KEY}"
    if not holds_maturin(package):
        own_declared: Any = _contract_table(package).get(WHEEL_PLATFORMS_KEY)
        if own_declared is not None:
            fail(
                f"{where} is declared on a package that holds no {EXTENSION},"
                " and no wheels job builds its wheel; remove the key"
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
    """Wheel builder from ``[maturin] wheel-builder`` (default ``"cibuildwheel"``)."""
    raw = _effective_table(package).get(WHEEL_BUILDER_KEY, "cibuildwheel")
    return "host" if raw == "host" else "cibuildwheel"


def job_built_members(root: Path | str = ".") -> dict[str, str]:
    """Every ``maturin`` member in *root*, mapped to its wheels job name."""
    ws_root = (
        Path(str(answer("workshop.workspace-dir"))) if isinstance(root, str) else root
    )
    packages = discover_packages_shim(ws_root)
    return {package.path: JOB for package in packages if holds_maturin(package)}


def wheel_runners(root: Path) -> list[str]:
    """Deduplicated runner labels across all ``maturin`` packages."""
    labels: list[str] = []
    for package in discover_packages_shim(root):
        for label in declared_wheel_platforms(package):
            if label not in labels:
                labels.append(label)
    return labels


def has_wheel_runners(root: Path) -> bool:
    """Whether *root* has any ``maturin`` wheel runner labels."""
    return bool(wheel_runners(root))


def _package_wave_crate(root: Path, package: Any, staging: Path) -> Path | None:
    """Locate or package a co-released ``publish = true`` sibling ``.crate``."""
    pkg = as_package_shim(package, root)
    crate = rust.crate_name_of(pkg)
    dist_dir: Path = pkg.directory / "dist"
    if dist_dir.is_dir():
        existing = sorted(dist_dir.glob(f"{crate}-*.crate"), key=lambda p: p.as_posix())
        if existing:
            return existing[-1]
    cargo = rust.resolve_rust_tool(root, "cargo")
    target_dir = staging / "pkg-target"
    argv = (
        str(cargo),
        "package",
        "--no-verify",
        "--exclude-lockfile",
        "--allow-dirty",
        "-p",
        crate,
        "--target-dir",
        str(target_dir),
    )
    env = dict(rust.rust_env(root, packages=(pkg,)))
    rel_ws = _rel_target_for(root)
    res = exec_tool(ExecRequest(argv=argv, cwd=rel_ws, env=env))
    code = res.exit_code
    detail = f"{res.stdout_text}{res.stderr_text}".strip()
    if code != 0:
        fail(f"cargo package -p {crate} exited {code}:\n{detail}")
    built = sorted(
        (target_dir / "package").glob(f"{crate}-*.crate"),
        key=lambda p: p.as_posix(),
    )
    return built[-1] if built else None


def floor_legs(
    package: Any,
    root: Path,
    released: dict[str, str],
    *,
    epoch: int = 0,
) -> None:
    """Prove every declared floor on a ``publish = true`` Rust sibling crate."""
    import livery.extensions.python as python
    from livery.extensions.maturin import _build
    from livery.extensions.maturin._cargo_deps import is_cargo_publishable

    pkg = as_package_shim(package, root)
    by_path = {member.path: member for member in discover_packages_shim(root)}
    for edge in pkg.depends:
        if edge.kind == "tool" or not edge.floor:
            continue
        dep = by_path.get(edge.path)
        if (
            dep is None
            or "rust" not in package_extensions_of(dep)
            or holds_maturin(dep)
        ):
            continue
        if not is_cargo_publishable(dep):
            continue
        crate_name = rust.crate_name_of(dep)
        if released.get(dep.path) == edge.floor:
            print(
                f"  {pkg.name}: floor on {crate_name} {edge.floor}"
                " is the co-released version; already proved by the main build"
            )
            continue
        with tempfile.TemporaryDirectory(prefix="livery-maturin-floor-") as tmp_dir:
            floor_dist = Path(tmp_dir) / "dist"
            print(
                f"  {pkg.name}: proving floor {crate_name} = {edge.floor}"
                " with one host wheel"
            )
            _build.build_wheels(
                pkg,
                root,
                floor_dist,
                epoch=epoch,
                one_host_wheel=True,
                pinned_floors={crate_name: edge.floor},
            )
            python.run_isolated_test(
                pkg, root, resolution="latest", wheels_dir=floor_dist
            )
            shutil.rmtree(floor_dist, ignore_errors=True)


def host_build(root: Path) -> None:
    """Build this runner's ``maturin`` release wheels and sdist at HEAD."""
    from livery.extensions.maturin import _build
    from livery.extensions.maturin._cargo_deps import is_cargo_publishable

    rel_ws = _rel_target_for(root) or "."
    head_info = answer("workshop.git-head-epoch", rel_ws)
    resolved_ref = str(head_info["sha"]) if isinstance(head_info, Mapping) else "HEAD"
    epoch = int(head_info["epoch"]) if isinstance(head_info, Mapping) else 0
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
    native = [
        package
        for package, _version in members
        if built.get(package.path) == JOB and holds_maturin(package)
    ]
    if not native:
        print("  no maturin members in this release; nothing to build")
        return

    with tempfile.TemporaryDirectory(prefix="livery-maturin-wave-") as wave_dir:
        staging = Path(wave_dir)
        wave_crates: dict[str, Path] = {}
        for pkg, _ver in members:
            if (
                "rust" in package_extensions_of(pkg)
                and not holds_maturin(pkg)
                and is_cargo_publishable(pkg)
            ):
                crate_archive = _package_wave_crate(root, pkg, staging)
                if crate_archive is not None:
                    wave_crates[rust.crate_name_of(cast("Any", pkg))] = crate_archive

        for package in native:
            dist = _build.build_dist(
                package, root, epoch=epoch, wave_crates=wave_crates
            )
            wheels = ", ".join(sorted(w.name for w in dist.glob("*.whl")))
            print(f"  {package.name}: {wheels}")
        for package in native:
            floor_legs(package, root, released, epoch=epoch)
