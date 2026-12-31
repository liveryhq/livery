"""Build a ``maturin`` package's platform wheels and sdist."""

from __future__ import annotations

import os
import shlex
import shutil
import sys
import sysconfig
import zipfile
from collections.abc import Mapping, Sequence
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, cast

import livery.extensions.python as python
import livery.extensions.rust as rust
import livery.tools as tools
from livery.extensions.maturin import _container
from livery.extensions.maturin._cargo_deps import cargo_paths_aside
from livery.extensions.maturin._ci import WheelBuilder, declared_wheel_builder
from livery.footman import fail
from livery.workshop import TOMLDecodeError, read_toml_section

if TYPE_CHECKING:
    from livery.workshop import Package, PhaseContext

#: cibuildwheel range resolved by ``uv tool run``.
CIBUILDWHEEL = "cibuildwheel>=3.0,<4"

#: Minimum PyO3 GIL limited-API version.
PYO3_ABI3_MIN: tuple[int, int] = (3, 8)

#: Minimum PyO3 free-threaded stable-ABI version (``3.14t`` stays per-interpreter).
PYO3_ABI3T_MIN: tuple[int, int] = (3, 15)

_MACOS_FRAMEWORK_VERSIONS = Path("/Library/Frameworks/Python.framework/Versions")


def _effective_wheel_builder(
    declared: WheelBuilder,
    passes: Sequence[python.WheelPass],
    *,
    platform: str = sys.platform,
    env: Mapping[str, str] | None = None,
    framework_versions: Path = _MACOS_FRAMEWORK_VERSIONS,
) -> WheelBuilder:
    """Fall back to ``"host"`` on non-CI macOS desks lacking ``Python.framework``."""
    if declared == "host":
        return "host"
    active_env = os.environ if env is None else env
    if platform != "darwin" or active_env.get("CI", "").strip():
        return "cibuildwheel"
    required = {
        ver.rstrip("t")
        for wp in passes
        for ver in ((wp.build_python,) if wp.kind in ("abi3", "abi3t") else wp.pythons)
    }
    if all((framework_versions / ver).is_dir() for ver in required):
        return "cibuildwheel"
    return "host"


def build(ctx: PhaseContext) -> None:
    """Build *ctx.member*'s platform wheels and sdist at the release epoch."""
    epoch = cast("int", ctx.read("epoch"))
    ctx.provide("python-distributions", build_dist(ctx.member, ctx.root, epoch=epoch))


def isolated_test(ctx: PhaseContext) -> None:
    """Test the built wheel in a fresh venv at the engine's resolution; what it got."""
    resolution = cast("str", ctx.read("resolution"))
    dirs = tuple(Path(path) for path in cast("list[Path]", ctx.read("release-dirs")))
    resolved = python.run_isolated_test(
        ctx.member, ctx.root, release_dirs=dirs, resolution=resolution
    )
    ctx.provide("resolved", dict(resolved))


def abi3_cargo_feature(py_api: str) -> str:
    """Convert a PEP 427 ``cpXY``/``cpXYt`` API tag into a PyO3 ``abi3-*`` feature."""
    stripped = py_api.strip().rstrip("t")
    if not stripped.startswith("cp") or not stripped[2:].isdigit():
        fail(f"invalid stable-ABI tag for PyO3: {py_api!r}")
    return f"pyo3/abi3-py{stripped[2:]}"


def _declared_maturin_features(package: Package) -> list[str]:
    pyproject = package.directory / "pyproject.toml"
    if not pyproject.is_file():
        return []
    try:
        raw = read_toml_section(pyproject, "tool.maturin.features", default=[])
    except (OSError, TOMLDecodeError, UnicodeDecodeError):
        return []
    if not isinstance(raw, list):
        return []
    return [str(feat) for feat in raw if str(feat).strip() and "abi3" not in str(feat)]


def _maturin_pass_env(
    package: Package, wheel_pass: python.WheelPass, env: Mapping[str, str]
) -> dict[str, str]:
    """Configure ``MATURIN_PEP517_ARGS`` for one ``abi3`` or per-interpreter pass."""
    pass_env = dict(env)
    user_features = _declared_maturin_features(package)
    if wheel_pass.kind in ("abi3", "abi3t"):
        features = [*user_features, abi3_cargo_feature(wheel_pass.py_api)]
        args = ["--features", ",".join(features)]
        existing = pass_env.get("MATURIN_PEP517_ARGS", "").strip()
        extra = shlex.join(args)
        pass_env["MATURIN_PEP517_ARGS"] = (
            f"{existing} {extra}".strip() if existing else extra
        )
    elif user_features:
        args = ["--features", ",".join(user_features)]
        pass_env["MATURIN_PEP517_ARGS"] = shlex.join(args)
    else:
        pass_env.pop("MATURIN_PEP517_ARGS", None)
    return pass_env


def _namespace_prefixes(package: Package) -> tuple[str, ...]:
    """PEP 420 namespace directories lacking ``__init__.py`` on disk."""
    pyproject = package.directory / "pyproject.toml"
    src = package.directory / "src"
    prefixes: list[str] = ["livery"]
    if pyproject.is_file():
        try:
            raw_mod = read_toml_section(
                pyproject, "tool.maturin.module-name", default=""
            )
        except (OSError, TOMLDecodeError, UnicodeDecodeError):
            raw_mod = ""
        mod_name = str(raw_mod or "").strip()
        parts = mod_name.split(".")
        for depth in range(1, len(parts)):
            prefix = "/".join(parts[:depth])
            if not (src / prefix / "__init__.py").is_file() and prefix not in prefixes:
                prefixes.append(prefix)
    return tuple(prefixes)


def assert_wheels_valid(package: Package, dist: Path) -> None:
    """Refuse ``none-any`` wheels and any wheel containing a namespace ``__init__.py``.

    Raises:
        Failed: When *dist* has no ``.whl``, has a ``none-any`` wheel, or ships
            ``livery/__init__.py`` (or another PEP 420 namespace ``__init__.py``).
    """
    wheels = sorted(dist.glob("*.whl"), key=lambda p: p.as_posix())
    if not wheels:
        fail(f"{package.name}: the build produced no wheel in {dist}")
    pure = [wheel.name for wheel in wheels if "none-any" in wheel.name]
    if pure:
        fail(
            f"{package.name} holds maturin and built a pure wheel:"
            f" {', '.join(pure)}. The Rust extension module did not compile"
            " into the wheel; the platform tag is the proof it did."
        )
    forbidden = [f"{prefix}/__init__.py" for prefix in _namespace_prefixes(package)]
    for wheel in wheels:
        with zipfile.ZipFile(wheel, "r") as zf:
            names = set(zf.namelist())
        hits = [entry for entry in forbidden if entry in names]
        if hits:
            fail(
                f"{package.name}: built wheel {wheel.name} contains"
                f" {', '.join(hits)}; PEP 420 namespace directories must never"
                " ship an __init__.py"
            )


def host_is_musl() -> bool:
    """Whether this interpreter's C library is musl."""
    triple = str(sysconfig.get_config_var("HOST_GNU_TYPE") or "")
    return "musl" in triple or _musl_loader_present()


def _musl_loader_present() -> bool:
    return any(Path("/lib").glob("ld-musl-*.so.1"))


def build_wheels(
    package: Package,
    root: Path,
    dist: Path,
    *,
    epoch: int = 0,
    one_host_wheel: bool = False,
    builder: WheelBuilder | None = None,
    pinned_floors: Mapping[str, str] | None = None,
    wave_crates: Mapping[str, Path] | None = None,
) -> dict[str, str]:
    """Build *package*'s platform wheels into *dist* and audit any ``abi3`` wheels.

    Raises:
        Failed: When wheel planning/building, ``abi3audit``, or wheel validation
            fails.
    """
    passes = python.plan_wheel_passes(
        package,
        root,
        abi3_min=PYO3_ABI3_MIN,
        abi3t_min=PYO3_ABI3T_MIN,
        one_host_wheel=one_host_wheel,
    )
    chosen_builder = (
        _effective_wheel_builder(declared_wheel_builder(package), passes)
        if builder is None
        else builder
    )
    with cargo_paths_aside(
        package,
        root,
        pinned_floors=pinned_floors,
        wave_crates=wave_crates,
        standalone=chosen_builder != "host",
    ) as overlay:
        env = dict(os.environ)
        for k, v in rust.rust_toolchain_env(root).items():
            if k == "PATH":
                env["PATH"] = v
            else:
                env.setdefault(k, v)
        if chosen_builder != "host":
            env.update(
                _container.rust_environment(
                    root,
                    extra_mounts=overlay.mounts,
                    cargo_home_override=(
                        Path(overlay.env["CARGO_HOME"])
                        if "CARGO_HOME" in overlay.env
                        else None
                    ),
                )
            )
        # Never leak an editable venv PYO3_PYTHON into multi-interpreter wheel passes,
        # nor deprecated CARGO_REGISTRY_INDEX after cargo_paths_aside reads it.
        env.pop("PYO3_PYTHON", None)
        env.pop("CARGO_REGISTRY_INDEX", None)
        env.pop("CARGO_REGISTRY_TOKEN", None)
        env.update(overlay.env)
        if epoch:
            env["SOURCE_DATE_EPOCH"] = str(epoch)

        if not env.get("CIBW_SKIP", "").strip():
            env.pop("CIBW_SKIP", None)
        if _container.musl_target_configured(root):
            cibw_skip = ""
        elif host_is_musl():
            cibw_skip = "*-manylinux_*"
        else:
            cibw_skip = "*-musllinux_*"

        last_env = python.run_wheel_passes(
            package,
            passes,
            dist,
            env=env,
            builder=chosen_builder,
            cibuildwheel=CIBUILDWHEEL,
            cibw_skip=cibw_skip,
            one_host_wheel=one_host_wheel,
            pass_env_fn=partial(_maturin_pass_env, package),
        )
    assert_wheels_valid(package, dist)
    python.audit_stable_wheels(package, root, dist)
    return last_env


def build_dist(
    package: Package,
    root: Path,
    *,
    epoch: int = 0,
    pinned_floors: Mapping[str, str] | None = None,
    wave_crates: Mapping[str, Path] | None = None,
) -> Path:
    """Build *package*'s platform wheels and `.tar.gz` sdist into a clean ``dist/``."""
    dist = package.directory / "dist"
    shutil.rmtree(dist, ignore_errors=True)
    env = build_wheels(
        package,
        root,
        dist,
        epoch=epoch,
        pinned_floors=pinned_floors,
        wave_crates=wave_crates,
    )
    with cargo_paths_aside(
        package,
        root,
        pinned_floors=pinned_floors,
        wave_crates=wave_crates,
    ) as overlay:
        sdist_env = {**env, **overlay.env}
        with python.module_docs(package):
            sdist = tools.uv.opts(
                cwd=package.directory, env=sdist_env, nofail=True, recorded=False
            )("build", "--sdist", "--out-dir", str(dist))
    if sdist.code != 0:
        fail(
            f"uv build --sdist ({package.name}) exited {sdist.code}:\n"
            f"{sdist.stdout[-4000:]}{sdist.stderr[-2000:]}"
        )
    return dist
