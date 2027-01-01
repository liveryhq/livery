"""Build a ``maturin`` package's platform wheels and sdist."""

from __future__ import annotations

import os
import platform
import shlex
import shutil
import sys
import sysconfig
import zipfile
from collections.abc import Mapping
from dataclasses import dataclass, replace
from functools import partial
from pathlib import Path
from typing import Any, NoReturn, cast

import livery.extensions.python as python
import livery.extensions.rust as rust
from livery.extensions.maturin import _ci
from livery.extensions.maturin._cargo_deps import cargo_paths_aside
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

#: Minimum PyO3 GIL limited-API version.
PYO3_ABI3_MIN: tuple[int, int] = (3, 8)

#: Minimum PyO3 free-threaded stable-ABI version (``3.14t`` stays per-interpreter).
PYO3_ABI3T_MIN: tuple[int, int] = (3, 15)

#: The oldest macOS a wheel runs on, by machine: rustc's own minimum, which C
#: code compiled by a build script follows only when it is exported.
MACOS_DEPLOYMENT_TARGETS: dict[str, str] = {"arm64": "11.0", "x86_64": "10.12"}


@dataclass(frozen=True)
class LinuxTarget:
    """One Linux C library a wheel is linked for.

    Attributes:
        compatibility: The platform tag's prefix, like ``manylinux_2_28``.
        triple: The Rust target to cross-compile to; empty for the host's own.
    """

    compatibility: str
    triple: str = ""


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
    package: Any,
    target: LinuxTarget | None,
    wheel_pass: python.WheelPass,
    env: Mapping[str, str],
) -> dict[str, str]:
    """Configure ``MATURIN_PEP517_ARGS`` for one pass, linked for *target* on Linux."""
    pass_env = dict(env)
    args: list[str] = []
    if target is not None:
        args += ["--zig", "--compatibility", target.compatibility]
        if target.triple:
            # The build's interpreter runs on the host's C library, so maturin
            # is told the version to build for and uses its own description.
            args += ["--target", target.triple, "-i", wheel_pass.build_python]
    features = _declared_maturin_features(package)
    if wheel_pass.kind in ("abi3", "abi3t"):
        features.append(abi3_cargo_feature(wheel_pass.py_api))
        args = [*shlex.split(pass_env.get("MATURIN_PEP517_ARGS", "")), *args]
    if features:
        args += ["--features", ",".join(features)]
    if args:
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


def _workspace_relpath(root: Path) -> str:
    ws_dir = Path(str(answer("workshop.workspace-dir"))).resolve()
    resolved = root.resolve()
    if not resolved.is_relative_to(ws_dir):
        return "."
    return resolved.relative_to(ws_dir).as_posix() or "."


def _configured_rust_targets(root: Path) -> tuple[str, ...]:
    """The targets ``[toolchain.rust] targets`` in *root* adds to the host's own."""
    if not (root / "workshop.toml").is_file():
        return ()
    found: Any = answer("workshop.contract", _workspace_relpath(root))
    for key in ("toolchain", "rust", "targets"):
        found = found.get(key) if isinstance(found, Mapping) else None
    return tuple(str(target) for target in found) if isinstance(found, list) else ()


def linux_targets(root: Path, *, host_only: bool = False) -> tuple[LinuxTarget, ...]:
    """The C libraries a Linux runner links *root*'s wheels for, its own first.

    A glibc runner also builds musl wheels when ``[toolchain.rust] targets``
    names the musl target of its own machine, unless *host_only*.
    """
    if host_is_musl():
        return (LinuxTarget(python.DEFAULT_MUSLLINUX),)
    targets = [LinuxTarget(python.DEFAULT_MANYLINUX)]
    musl = f"{platform.machine()}-unknown-linux-musl"
    if not host_only and musl in _configured_rust_targets(root):
        targets.append(LinuxTarget(python.DEFAULT_MUSLLINUX, triple=musl))
    return tuple(targets)


def _zig(root: Path) -> str:
    """The locked ``zig`` executable, refusing when it is not installed."""
    rel = _workspace_relpath(root)
    found = answer("workshop.tool-path:zig:zig", rel)
    if isinstance(found, str) and found:
        return str(Path(found).resolve())
    return cast("NoReturn", answer("workshop.undeployed:zig"))


def _platform_env(root: Path) -> dict[str, str]:
    """What makes a wheel run on older systems than the one that builds it."""
    if sys.platform.startswith("linux"):
        return {"CARGO_ZIGBUILD_ZIG_PATH": _zig(root)}
    if sys.platform == "darwin":
        oldest = MACOS_DEPLOYMENT_TARGETS[platform.machine()]
        return {"MACOSX_DEPLOYMENT_TARGET": oldest}
    return {}


def build_wheels(
    package: Any,
    root: Path,
    dist: Path,
    *,
    epoch: int = 0,
    one_host_wheel: bool = False,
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
    targets: tuple[LinuxTarget | None, ...] = (
        linux_targets(root, host_only=one_host_wheel)
        if sys.platform.startswith("linux")
        else (None,)
    )
    with cargo_paths_aside(
        pkg,
        root,
        pinned_floors=pinned_floors,
        wave_crates=wave_crates,
    ) as overlay:
        env = dict(os.environ)
        for k, v in rust.rust_toolchain_env(root).items():
            if k == "PATH":
                env["PATH"] = v
            else:
                env.setdefault(k, v)
        for k, v in _platform_env(root).items():
            env.setdefault(k, v)
        env.pop("PYO3_PYTHON", None)
        env.pop("CARGO_REGISTRY_INDEX", None)
        env.pop("CARGO_REGISTRY_TOKEN", None)
        env.update(overlay.env)
        if epoch:
            env["SOURCE_DATE_EPOCH"] = str(epoch)

        last_env = env
        for target in targets:
            # A cross build names one interpreter version, so each has its pass.
            target_passes = (
                tuple(
                    replace(wheel_pass, pythons=(version,), build_python=version)
                    for wheel_pass in passes
                    for version in (
                        wheel_pass.pythons
                        if wheel_pass.kind == "per-interpreter"
                        else (wheel_pass.build_python,)
                    )
                )
                if target is not None and target.triple
                else passes
            )
            last_env = python.run_wheel_passes(
                pkg,
                target_passes,
                dist,
                env=env,
                builder="host",
                one_host_wheel=one_host_wheel,
                pass_env_fn=partial(_maturin_pass_env, pkg, target),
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
