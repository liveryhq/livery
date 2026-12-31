"""Release wheel runners, ``job-built-members``, and contracts for ``maturin``."""

from __future__ import annotations

import shutil
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

import livery.extensions.rust as rust
import livery.footman as footman
from livery.footman import fail
from livery.workshop import (
    Package,
    answer,
    discover_packages,
    effective_package_contract,
    extension_set,
    read_package_contract,
)

if TYPE_CHECKING:
    from livery.workshop import ManifestIdentity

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


def _is_maturin_project(root: Path, directory: Path) -> bool:
    """Whether ``pyproject.toml`` declares ``maturin`` in ``[build-system]``."""
    import re

    from livery.workshop import (
        TOMLDecodeError,
        package_file_bytes,
        parse_toml_text,
        read_toml_section,
    )

    manifest = directory / "pyproject.toml"
    if manifest.is_file():
        try:
            build_sys = read_toml_section(manifest, "build-system")
        except (OSError, TOMLDecodeError, UnicodeDecodeError):
            return False
    else:
        raw = package_file_bytes(root, directory, "pyproject.toml")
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


def package_identity(package: Package) -> ManifestIdentity | None:
    """Delegate ``package.identity`` to ``livery.extensions.python``."""
    import livery.extensions.python as python

    return python.pyproject_identity(package)


def holds_maturin(package: Package) -> bool:
    """Whether *package*'s extension set holds ``maturin``."""
    return EXTENSION in extension_set(package)


def _contract_table(package: Package) -> dict[str, Any]:
    contract = read_package_contract(package)
    table = contract.get(EXTENSION)
    return dict(table) if isinstance(table, dict) else {}


def _effective_table(package: Package) -> dict[str, Any]:
    try:
        ws_root: Path | None = package.root
    except ValueError:
        ws_root = None
    contract = effective_package_contract(ws_root, package)
    table = contract.get(EXTENSION)
    return dict(table) if isinstance(table, dict) else {}


def declared_wheel_platforms(package: Package) -> list[str]:
    """Runner labels declared under ``[maturin] wheel-platforms``.

    Raises:
        Failed: When a ``maturin`` module omits ``wheel-platforms``, declares an
            empty list or blank label, or when a non-``maturin`` package
            declares ``wheel-platforms``.
    """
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


def declared_wheel_builder(package: Package) -> WheelBuilder:
    """Wheel builder from ``[maturin] wheel-builder`` (default ``"cibuildwheel"``)."""
    raw = _effective_table(package).get(WHEEL_BUILDER_KEY, "cibuildwheel")
    return "host" if raw == "host" else "cibuildwheel"


def job_built_members(root: Path) -> dict[str, str]:
    """Every ``maturin`` member in *root*, mapped to its wheels job name."""
    packages = discover_packages(root)
    return {package.path: JOB for package in packages if holds_maturin(package)}


def wheel_runners(root: Path) -> list[str]:
    """Deduplicated runner labels across all ``maturin`` packages."""
    labels: list[str] = []
    for package in discover_packages(root):
        for label in declared_wheel_platforms(package):
            if label not in labels:
                labels.append(label)
    return labels


def has_wheel_runners(root: Path) -> bool:
    """Whether *root* has any ``maturin`` wheel runner labels."""
    return bool(wheel_runners(root))


def _package_wave_crate(root: Path, package: Package, staging: Path) -> Path | None:
    """Locate or package a co-released ``publish = true`` sibling ``.crate``."""
    crate = rust.crate_name_of(package)
    dist_dir = package.directory / "dist"
    if dist_dir.is_dir():
        existing = sorted(dist_dir.glob(f"{crate}-*.crate"), key=lambda p: p.as_posix())
        if existing:
            return existing[-1]
    cargo = rust.resolve_rust_tool(root, "cargo")
    target_dir = staging / "pkg-target"
    res = footman.run(
        [
            str(cargo),
            "package",
            "--no-verify",
            "--exclude-lockfile",
            "--allow-dirty",
            "-p",
            crate,
            "--target-dir",
            str(target_dir),
        ],
        cwd=root,
        env=rust.rust_env(root, packages=(package,)),
        nofail=True,
        recorded=False,
    )
    if res.code != 0:
        detail = f"{res.stdout or ''}{res.stderr or ''}".strip()
        fail(f"cargo package -p {crate} exited {res.code}:\n{detail}")
    built = sorted(
        (target_dir / "package").glob(f"{crate}-*.crate"),
        key=lambda p: p.as_posix(),
    )
    return built[-1] if built else None


def floor_legs(
    package: Package,
    root: Path,
    released: dict[str, str],
    *,
    epoch: int = 0,
) -> None:
    """Prove every declared floor on a ``publish = true`` Rust sibling crate.

    Builds one wheel for the running interpreter (``one_host_wheel=True``)
    pinned to the sibling's declared floor against ``[[registries.cargo]]``,
    then verifies the wheel with ``python.run_isolated_test``.
    """
    import livery.extensions.python as python
    from livery.extensions.maturin import _build
    from livery.extensions.maturin._cargo_deps import is_cargo_publishable

    by_path = {member.path: member for member in discover_packages(root)}
    for edge in package.depends:
        if edge.kind == "tool" or not edge.floor:
            continue
        dep = by_path.get(edge.path)
        if dep is None or "rust" not in extension_set(dep) or holds_maturin(dep):
            continue
        if not is_cargo_publishable(dep):
            continue
        crate_name = rust.crate_name_of(dep)
        if released.get(dep.path) == edge.floor:
            print(
                f"  {package.name}: floor on {crate_name} {edge.floor}"
                " is the co-released version; already proved by the main build"
            )
            continue
        with tempfile.TemporaryDirectory(prefix="livery-maturin-floor-") as tmp_dir:
            floor_dist = Path(tmp_dir) / "dist"
            print(
                f"  {package.name}: proving floor {crate_name} = {edge.floor}"
                " with one host wheel"
            )
            _build.build_wheels(
                package,
                root,
                floor_dist,
                epoch=epoch,
                one_host_wheel=True,
                pinned_floors={crate_name: edge.floor},
            )
            python.run_isolated_test(
                package, root, resolution="latest", wheels_dir=floor_dist
            )
            shutil.rmtree(floor_dist, ignore_errors=True)


def host_build(root: Path) -> None:
    """Build this runner's ``maturin`` release wheels and sdist at HEAD."""
    from livery import git
    from livery.extensions.maturin import _build
    from livery.extensions.maturin._cargo_deps import is_cargo_publishable
    from livery.workshop import JOB_BUILT_MEMBERS, discover_release

    resolved_ref = git.head_sha(root)
    epoch = int(git.run(root, "log", "-1", "--format=%ct", resolved_ref).strip() or "0")
    members = discover_release(root, resolved_ref)
    released = {package.path: version for package, version in members}
    built = answer(root, JOB_BUILT_MEMBERS)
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
                "rust" in extension_set(pkg)
                and not holds_maturin(pkg)
                and is_cargo_publishable(pkg)
            ):
                crate_archive = _package_wave_crate(root, pkg, staging)
                if crate_archive is not None:
                    wave_crates[rust.crate_name_of(pkg)] = crate_archive

        for package in native:
            dist = _build.build_dist(
                package, root, epoch=epoch, wave_crates=wave_crates
            )
            wheels = ", ".join(sorted(w.name for w in dist.glob("*.whl")))
            print(f"  {package.name}: {wheels}")
        for package in native:
            floor_legs(package, root, released, epoch=epoch)
