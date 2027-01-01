"""Build a nanobind package's platform wheels and its sdist.

The build phase's step for a package whose set holds nanobind:
cibuildwheel (default) or ``uv build --wheel`` (``wheel-builder = "host"``)
builds each wheel across planned ABI passes (``[wheels] abi``: ``mixed``
default, ``stable``, or ``per-interpreter``), ``abi3audit`` verifies every
stable-ABI wheel, and ``uv build --sdist`` writes the sdist. The release
train runs the step on the build phase's isolated side.
"""

from __future__ import annotations

import os
import shlex
import shutil
import sysconfig
from pathlib import Path
from typing import Any

import livery.extensions.conan as conan
from livery.extensions import python
from livery.extensions.nanobind import _ci, _container
from livery.extensions.nanobind._ci import WheelBuilder, declared_wheel_builder
from livery.footman import fail
from livery.workshop_sdk import (
    ExecRequest,
    StepInput,
    UnitResult,
    answer,
    exec_tool,
    parse_toml_text,
)

#: What ``uv tool run`` resolves for the build.
CIBUILDWHEEL = "cibuildwheel>=3.0,<4"

#: What a package passes to conan install when its own pyproject names nothing.
DEFAULT_INSTALL_ARGS = "--build=missing"


def build(step_input: StepInput) -> UnitResult:
    """Build the package's platform wheels and its sdist, at the engine's epoch."""
    ws_root = Path(str(answer("workshop.workspace-dir")))
    p_inputs = step_input.config.get("phase_inputs")
    epoch = (
        int(p_inputs.get("epoch") or 0)
        if isinstance(p_inputs, dict) and p_inputs.get("epoch") is not None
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


def build_dist(package: Any, root: Path, *, epoch: int = 0) -> Path:
    """Build the platform wheels and the sdist; the ``dist/``."""
    pkg = _ci.as_package_shim(package, root)
    dist: Path = pkg.directory / "dist"
    shutil.rmtree(dist, ignore_errors=True)
    env = build_wheels(pkg, root, dist, epoch=epoch)
    code, stdout, stderr = _run_uv_sdist(pkg.directory, dist, env)
    if code != 0:
        fail(
            f"uv build --sdist ({pkg.name}) exited {code}:\n"
            f"{stdout[-4000:]}{stderr[-2000:]}"
        )
    return dist


def conan_install_args(package: Any) -> str:
    """What the package's ``pyproject.toml`` passes to conan install."""
    pkg_dir = _ci.pkg_dir_for(package)
    pyproject = pkg_dir / "pyproject.toml"
    if not pyproject.is_file():
        return DEFAULT_INSTALL_ARGS
    data = parse_toml_text(pyproject.read_text("utf-8"))
    tool = data.get("tool", {})
    define = tool.get("scikit-build", {}).get("cmake", {}).get("define", {})
    declared = define.get("CONAN_INSTALL_ARGS", "")
    if isinstance(declared, dict):
        return str(declared.get("default", "")) or DEFAULT_INSTALL_ARGS
    return str(declared) or DEFAULT_INSTALL_ARGS


def assert_platform_tagged(package: Any, dist: Path) -> None:
    """Refuse any pure-tagged wheel in *dist*; the identity guard."""
    wheels = sorted(dist.glob("*.whl"))
    if not wheels:
        fail(f"{package.name}: the build produced no wheel in {dist}")
    pure = [wheel.name for wheel in wheels if "none-any" in wheel.name]
    if pure:
        fail(
            f"{package.name} holds nanobind and built a pure wheel:"
            f" {', '.join(pure)}. The extension module did not compile into"
            " the wheel; the platform tag is the proof it did."
        )


def host_is_musl() -> bool:
    """Whether this interpreter's C library is musl."""
    triple = str(sysconfig.get_config_var("HOST_GNU_TYPE") or "")
    return "musl" in triple or _musl_loader_present()


def _musl_loader_present() -> bool:
    """Whether the platform ships musl's dynamic loader under ``/lib``."""
    return any(Path("/lib").glob("ld-musl-*.so.1"))


def build_wheels(
    package: Any,
    root: Path,
    dist: Path,
    *,
    epoch: int = 0,
    conan_install_args: str = "",
    one_host_wheel: bool = False,
    builder: WheelBuilder | None = None,
) -> dict[str, str]:
    """Build this package's wheels into *dist*; the environment used."""
    pkg = _ci.as_package_shim(package, root)
    chosen_builder = declared_wheel_builder(pkg) if builder is None else builder
    effective_args = conan_install_args or os.environ.get("CONAN_INSTALL_ARGS", "")
    conan.check_rust_staticlib_closure(
        pkg.directory, root, extra_args=shlex.split(effective_args)
    )
    passes = python.plan_wheel_passes(
        pkg, root, abi3_min=(3, 12), one_host_wheel=one_host_wheel
    )
    env = dict(os.environ)
    if epoch:
        env["SOURCE_DATE_EPOCH"] = str(epoch)
    if conan_install_args:
        env["CONAN_INSTALL_ARGS"] = conan_install_args
    for key, value in _container.conan_environment(root).items():
        env.setdefault(key, value)
    this_libc = "*-manylinux_*" if host_is_musl() else "*-musllinux_*"
    last_env = python.run_wheel_passes(
        pkg,
        passes,
        dist,
        env=env,
        builder=chosen_builder,
        cibuildwheel=CIBUILDWHEEL,
        cibw_skip=this_libc,
        one_host_wheel=one_host_wheel,
    )
    assert_platform_tagged(pkg, dist)
    python.audit_stable_wheels(pkg, root, dist)
    return last_env
