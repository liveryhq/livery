"""Build a ``scikit-build-core`` package's platform wheels and sdist.

Supports two wheel-building modes declared under ``[scikit-build-core]``:

- ``wheel-builder = "cibuildwheel"`` (default): builds and repairs portable
  platform wheels via ``uv tool run cibuildwheel``.
- ``wheel-builder = "host"``: builds directly against the host runner via
  ``uv build --wheel`` (for self-hosted CUDA or native host runners).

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
from pathlib import Path
from typing import TYPE_CHECKING, cast

import livery.toolroom.tools as tools
from livery.extensions import python
from livery.extensions.scikit.build.core._ci import (
    WheelBuilder,
    declared_allow_pure_fallback,
    declared_kind,
    declared_wheel_builder,
)
from livery.footman import fail

if TYPE_CHECKING:
    from livery.workshop import Package, PhaseContext

#: cibuildwheel range resolved by ``uv tool run``.
CIBUILDWHEEL = "cibuildwheel>=3.0,<4"


def build(ctx: PhaseContext) -> None:
    """Build *ctx.member*'s platform wheels and sdist at the release epoch."""
    epoch = cast("int", ctx.read("epoch"))
    ctx.provide("python-distributions", build_dist(ctx.member, ctx.root, epoch=epoch))


def assert_wheels_valid(
    package: Package, dist: Path, *, allow_pure_fallback: bool = False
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
    package: Package,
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
        Failed: When the configured wheel builder exits non-zero or produces
            invalid wheels.
    """
    del root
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
    if chosen_builder == "host":
        with python.module_docs(package):
            result = tools.uv.opts(
                cwd=package.directory, env=env, nofail=True, recorded=False
            )("build", "--wheel", "--python", sys.executable, "--out-dir", str(dist))
        if result.code != 0:
            fail(
                f"uv build --wheel ({package.name}) exited {result.code}:\n"
                f"{result.stdout[-20000:]}{result.stderr[-4000:]}"
            )
    else:
        this_interpreter = f"cp{sys.version_info.major}{sys.version_info.minor}-*"
        this_libc = "*-manylinux_*" if host_is_musl() else "*-musllinux_*"
        if one_host_wheel:
            env["CIBW_BUILD"] = this_interpreter
            env["CIBW_SKIP"] = this_libc
            env["CIBW_ARCHS"] = "native"
        else:
            env.setdefault("CIBW_BUILD", this_interpreter)
            env.setdefault("CIBW_SKIP", this_libc)
            env.setdefault("CIBW_ARCHS", "native")
        with python.module_docs(package):
            result = tools.uv.opts(
                cwd=package.directory, env=env, nofail=True, recorded=False
            )(
                "tool",
                "run",
                "--from",
                CIBUILDWHEEL,
                "cibuildwheel",
                "--output-dir",
                str(dist),
            )
        if result.code != 0:
            fail(
                f"cibuildwheel ({package.name}) exited {result.code}:\n"
                f"{result.stdout[-20000:]}{result.stderr[-4000:]}"
            )
    assert_wheels_valid(package, dist, allow_pure_fallback=allow_pure)
    return env


def build_dist(package: Package, root: Path, *, epoch: int = 0) -> Path:
    """Build *package*'s wheel(s) and sdist into a clean ``dist/``.

    A ``kind = "library"`` support package builds its pure wheel on the host
    with ``uv build --wheel`` alongside its sdist; a compiled ``kind = "module"``
    uses its configured ``wheel-builder`` and ``allow-pure-fallback`` policy.
    """
    dist = package.directory / "dist"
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
    sdist = tools.uv.opts(cwd=package.directory, env=env, nofail=True, recorded=False)(
        "build", "--sdist", "--out-dir", str(dist)
    )
    if sdist.code != 0:
        fail(
            f"uv build --sdist ({package.name}) exited {sdist.code}:\n"
            f"{sdist.stdout[-4000:]}{sdist.stderr[-2000:]}"
        )
    return dist
