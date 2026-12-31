"""Build a ``scikit-build-core`` package's platform wheels and sdist.

Supports two wheel-building modes declared under ``[scikit-build-core]``:

- ``wheel-builder = "cibuildwheel"`` (default): builds and repairs portable
  platform wheels via ``uv tool run cibuildwheel``.
- ``wheel-builder = "host"``: builds directly against the host runner via
  ``uv build --wheel`` (for self-hosted CUDA or native host runners).

For ``kind = "module"``, wheels are planned across ``[wheels] abi`` passes
(``mixed`` default, ``stable``, or ``per-interpreter``) and stable-ABI wheels
are audited with ``abi3audit``.

When ``allow-pure-fallback = false`` (default), any ``none-any`` wheel fails
loudly so a silent CMake skip cannot ship a broken wheel. When
``allow-pure-fallback = true`` (for optional-CUDA packages), a ``none-any``
wheel is accepted with a notice.
"""

from __future__ import annotations

import os
import shutil
import sys
import sysconfig
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from livery.extensions import python
from livery.extensions.scikit.build.core._ci import (
    WheelBuilder,
    declared_allow_pure_fallback,
    declared_kind,
    declared_wheel_builder,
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

#: cibuildwheel range resolved by ``uv tool run``.
CIBUILDWHEEL = "cibuildwheel>=3.0,<4"


def build(step: StepInput) -> UnitResult:
    """Build the package's platform wheels and sdist at the release epoch."""
    root = Path(str(answer("workshop.workspace-dir")))
    scoped = step.config.get("scoped_packages")
    if not isinstance(scoped, list) or not scoped or not isinstance(scoped[0], Mapping):
        return UnitResult(unit=step.target, status="skipped")
    pkg = pkg_from_info(root, scoped[0])
    reads = step.config.get("phase_inputs")
    epoch = (
        int(reads.get("epoch") or 0)
        if isinstance(reads, Mapping) and reads.get("epoch") is not None
        else 0
    )
    dist = build_dist(pkg, root, epoch=epoch)
    return UnitResult(
        unit=step.target,
        status="ok",
        reads={"provides": {"python-distributions": dist.relative_to(root).as_posix()}},
    )


def assert_wheels_valid(
    package: Any, dist: Path, *, allow_pure_fallback: bool = False
) -> None:
    """Verify *dist* holds at least one wheel and enforce the platform-tag guard.

    Raises:
        Failed: When no ``.whl`` file was produced, or when a ``none-any`` wheel
            was built while *allow_pure_fallback* is false.
    """
    wheels = sorted(dist.glob("*.whl"))
    if not wheels:
        fail(f"{package.name}: the build produced no wheel in {dist}")
    pure = [wheel.name for wheel in wheels if "none-any" in wheel.name]
    if not pure:
        return
    if allow_pure_fallback:
        print(
            f"  {package.name}: pure fallback wheel accepted"
            f" (allow-pure-fallback = true): {', '.join(pure)}"
        )
        return
    fail(
        f"{package.name} holds scikit-build-core and built a pure wheel:"
        f" {', '.join(pure)}. The extension module did not compile into"
        " the wheel; set allow-pure-fallback = true only if a pure fallback"
        " wheel is intentional."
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
    builder: WheelBuilder | None = None,
    allow_pure_fallback: bool | None = None,
    one_host_wheel: bool = False,
) -> dict[str, str]:
    """Build *package*'s wheels into *dist* and return the build environment.

    Raises:
        Failed: When the configured wheel builder or ``abi3audit`` exits
            non-zero or produces invalid wheels.
    """
    chosen_builder = declared_wheel_builder(package) if builder is None else builder
    allow_pure = (
        declared_allow_pure_fallback(package)
        if allow_pure_fallback is None
        else allow_pure_fallback
    )
    env = dict(os.environ)
    if epoch:
        env["SOURCE_DATE_EPOCH"] = str(epoch)
    dist.mkdir(parents=True, exist_ok=True)

    if declared_kind(package) == "library":
        with python.module_docs(package):
            result = exec_tool(
                ExecRequest(
                    (
                        "uv",
                        "build",
                        "--wheel",
                        "--python",
                        sys.executable,
                        "--out-dir",
                        str(dist),
                    ),
                    cwd=package.path,
                    env=env,
                )
            )
        if result.exit_code != 0:
            fail(
                f"uv build --wheel ({package.name}) exited {result.exit_code}:\n"
                f"{result.stdout_text[-20000:]}{result.stderr_text[-4000:]}"
            )
        assert_wheels_valid(package, dist, allow_pure_fallback=allow_pure)
        return env

    passes = python.plan_wheel_passes(
        package, root, abi3_min=(3, 8), one_host_wheel=one_host_wheel
    )
    this_libc = "*-manylinux_*" if host_is_musl() else "*-musllinux_*"
    last_env = python.run_wheel_passes(
        package,
        passes,
        dist,
        env=env,
        builder=chosen_builder,
        cibuildwheel=CIBUILDWHEEL,
        cibw_skip=this_libc,
        one_host_wheel=one_host_wheel,
    )
    assert_wheels_valid(package, dist, allow_pure_fallback=allow_pure)
    python.audit_stable_wheels(package, root, dist)
    return last_env


def build_dist(package: Any, root: Path, *, epoch: int = 0) -> Path:
    """Build *package*'s wheel(s) and sdist into a clean ``dist/``.

    A ``kind = "library"`` support package builds its pure wheel on the host
    with ``uv build --wheel`` alongside its sdist; a compiled ``kind = "module"``
    uses its configured ``wheel-builder`` and ``allow-pure-fallback`` policy.
    """
    dist: Path = package.directory / "dist"
    shutil.rmtree(dist, ignore_errors=True)
    if declared_kind(package) == "library":
        env = build_wheels(
            package,
            root,
            dist,
            epoch=epoch,
            builder="host",
            allow_pure_fallback=True,
        )
    else:
        env = build_wheels(package, root, dist, epoch=epoch)
    sdist = exec_tool(
        ExecRequest(
            ("uv", "build", "--sdist", "--out-dir", str(dist)),
            cwd=package.path,
            env=env,
        )
    )
    if sdist.exit_code != 0:
        fail(
            f"uv build --sdist ({package.name}) exited {sdist.exit_code}:\n"
            f"{sdist.stdout_text[-4000:]}{sdist.stderr_text[-2000:]}"
        )
    return dist
