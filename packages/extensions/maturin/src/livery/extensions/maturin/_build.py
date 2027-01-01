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
from typing import Any

import livery.extensions.python as python
import livery.extensions.rust as rust
from livery.extensions.maturin import _ci, _container
from livery.extensions.maturin._cargo_deps import cargo_paths_aside
from livery.extensions.maturin._ci import WheelBuilder, declared_wheel_builder
from livery.footman import fail
from livery.workshop_sdk import (
    ExecRequest,
    StepInput,
    TOMLDecodeError,
    UnitResult,
    answer,
    exec_tool,
    parse_toml_text,
)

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


def build(step_input: StepInput) -> UnitResult:
    """Build *step_input*'s platform wheels and sdist at the release epoch."""
    ws_root = Path(str(answer("workshop.workspace-dir")))
    p_inputs = step_input.config.get("phase_inputs")
    epoch = (
        int(p_inputs.get("epoch") or 0)
        if isinstance(p_inputs, Mapping) and p_inputs.get("epoch") is not None
        else 0
    )
    pkg_shim = _ci.step_package_shim(step_input, ws_root)
    dist = build_dist(pkg_shim, ws_root, epoch=epoch)
    rel_dist = dist.resolve().relative_to(ws_root.resolve()).as_posix()
    return UnitResult(
        unit=step_input.target,
        status="ok",
        reads={"provides": {"python-distributions": rel_dist}},
    )


def isolated_test(step_input: StepInput) -> UnitResult:
    """Test the built wheel in a fresh venv at the engine's resolution; what it got."""
    ws_root = Path(str(answer("workshop.workspace-dir")))
    pkg_shim = _ci.step_package_shim(step_input, ws_root)
    p_inputs = step_input.config.get("phase_inputs")
    p_map = p_inputs if isinstance(p_inputs, Mapping) else {}
    resolution = str(p_map["resolution"])
    raw_dirs = p_map.get("release-dirs") or ()
    dirs = tuple(
        (ws_root / str(p) if not Path(str(p)).is_absolute() else Path(str(p)))
        for p in (raw_dirs if isinstance(raw_dirs, (list, tuple)) else ())
    )
    resolved = python.run_isolated_test(
        pkg_shim, ws_root, release_dirs=dirs, resolution=resolution
    )
    return UnitResult(
        unit=step_input.target,
        status="ok",
        reads={"provides": {"resolved": dict(resolved)}},
    )


def abi3_cargo_feature(py_api: str) -> str:
    """Convert a PEP 427 ``cpXY``/``cpXYt`` API tag into a PyO3 ``abi3-*`` feature."""
    stripped = py_api.strip().rstrip("t")
    if not stripped.startswith("cp") or not stripped[2:].isdigit():
        fail(f"invalid stable-ABI tag for PyO3: {py_api!r}")
    return f"pyo3/abi3-py{stripped[2:]}"


def _declared_maturin_features(package: Any) -> list[str]:
    pyproject = _ci.pkg_dir_for(package) / "pyproject.toml"
    if not pyproject.is_file():
        return []
    try:
        data = parse_toml_text(pyproject.read_text("utf-8"))
    except TOMLDecodeError:
        return []
    raw = (data.get("tool") or {}).get("maturin", {}).get("features", [])
    if not isinstance(raw, list):
        return []
    return [str(feat) for feat in raw if str(feat).strip() and "abi3" not in str(feat)]


def _maturin_pass_env(
    package: Any, wheel_pass: python.WheelPass, env: Mapping[str, str]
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


def _namespace_prefixes(package: Any) -> tuple[str, ...]:
    """PEP 420 namespace directories lacking ``__init__.py`` on disk."""
    pkg_dir = _ci.pkg_dir_for(package)
    pyproject = pkg_dir / "pyproject.toml"
    src = pkg_dir / "src"
    prefixes: list[str] = ["livery"]
    if pyproject.is_file():
        try:
            data = parse_toml_text(pyproject.read_text("utf-8"))
        except TOMLDecodeError:
            data = {}
        mod_name = str(
            (data.get("tool") or {}).get("maturin", {}).get("module-name", "")
        ).strip()
        parts = mod_name.split(".")
        for depth in range(1, len(parts)):
            prefix = "/".join(parts[:depth])
            if not (src / prefix / "__init__.py").is_file() and prefix not in prefixes:
                prefixes.append(prefix)
    return tuple(prefixes)


def assert_wheels_valid(package: Any, dist: Path) -> None:
    """Refuse ``none-any`` wheels and wheels containing a namespace ``__init__.py``."""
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
    package: Any,
    root: Path,
    dist: Path,
    *,
    epoch: int = 0,
    one_host_wheel: bool = False,
    builder: WheelBuilder | None = None,
    pinned_floors: Mapping[str, str] | None = None,
    wave_crates: Mapping[str, Path] | None = None,
) -> dict[str, str]:
    """Build *package*'s platform wheels into *dist* and audit any ``abi3`` wheels."""
    pkg = _ci.as_package_shim(package, root)
    passes = python.plan_wheel_passes(
        pkg,
        root,
        abi3_min=PYO3_ABI3_MIN,
        abi3t_min=PYO3_ABI3T_MIN,
        one_host_wheel=one_host_wheel,
    )
    chosen_builder = (
        _effective_wheel_builder(declared_wheel_builder(pkg), passes)
        if builder is None
        else builder
    )
    with cargo_paths_aside(
        pkg,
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
            pkg,
            passes,
            dist,
            env=env,
            builder=chosen_builder,
            cibuildwheel=CIBUILDWHEEL,
            cibw_skip=cibw_skip,
            one_host_wheel=one_host_wheel,
            pass_env_fn=partial(_maturin_pass_env, pkg),
        )
    assert_wheels_valid(pkg, dist)
    python.audit_stable_wheels(pkg, root, dist)
    return last_env


def _run_uv_sdist(
    package_dir: Path, dist: Path, env: dict[str, str]
) -> tuple[int, str, str]:
    ws_dir = Path(str(answer("workshop.workspace-dir")))
    rel_cwd = package_dir.resolve().relative_to(ws_dir.resolve()).as_posix() or "."
    res = exec_tool(
        ExecRequest(
            argv=("uv", "build", "--sdist", "--out-dir", str(dist)),
            cwd=rel_cwd,
            env=env,
        )
    )
    return res.exit_code, res.stdout_text, res.stderr_text


def build_dist(
    package: Any,
    root: Path,
    *,
    epoch: int = 0,
    pinned_floors: Mapping[str, str] | None = None,
    wave_crates: Mapping[str, Path] | None = None,
) -> Path:
    """Build *package*'s platform wheels and `.tar.gz` sdist into a clean ``dist/``."""
    pkg = _ci.as_package_shim(package, root)
    dist: Path = pkg.directory / "dist"
    shutil.rmtree(dist, ignore_errors=True)
    env = build_wheels(
        pkg,
        root,
        dist,
        epoch=epoch,
        pinned_floors=pinned_floors,
        wave_crates=wave_crates,
    )
    with cargo_paths_aside(
        pkg,
        root,
        pinned_floors=pinned_floors,
        wave_crates=wave_crates,
    ) as overlay:
        sdist_env = {**env, **overlay.env}
        with python.module_docs(pkg):
            code, stdout, stderr = _run_uv_sdist(pkg.directory, dist, sdist_env)
    if code != 0:
        fail(
            f"uv build --sdist ({pkg.name}) exited {code}:\n"
            f"{stdout[-4000:]}{stderr[-2000:]}"
        )
    return dist
