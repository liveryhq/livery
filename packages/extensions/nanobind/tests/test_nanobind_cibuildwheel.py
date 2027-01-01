"""cibuildwheel's own build of an extension, in a container on Linux."""

from __future__ import annotations

import faulthandler
import shutil
import sys
from pathlib import Path

import pytest

from extensions_nanobind_builds import (
    build_rig_fixture,  # noqa: F401
    extension_beside_its_library,
)
from extensions_nanobind_host import _bind_nanobind_sdk_host as _bind_nanobind_sdk_host
from extensions_nanobind_steps import python_steps_fixture  # noqa: F401
from livery.extensions.nanobind import _build


def _can_sudo() -> bool:
    import subprocess

    try:
        return (
            subprocess.run(
                ["sudo", "-n", "true"], capture_output=True, check=False
            ).returncode
            == 0
        )
    except OSError:
        return False


def _cibuildwheel_gap() -> str:
    """Why cibuildwheel cannot run here; empty when it can."""
    if sys.platform == "linux" and shutil.which("docker") is None:
        return "docker unavailable (cibuildwheel needs it for manylinux)"
    if sys.platform == "darwin":
        version = f"{sys.version_info.major}.{sys.version_info.minor}"
        framework = (
            Path("/Library/Frameworks/Python.framework/Versions")
            / version
            / "bin"
            / f"python{version}"
        )
        if not framework.is_file() and not _can_sudo():
            return (
                f"cibuildwheel on macOS needs {framework}"
                " or passwordless sudo to install it"
            )
    return ""


def test_cibuildwheel_tags_the_wheel_for_the_platform(
    build_rig: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cibuildwheel builds the extension against the library beside it.

    The library resolves from its source at HEAD through the workspace's
    ``conanws.yml``, inside the build container on Linux.
    """
    if gap := _cibuildwheel_gap():
        pytest.skip(gap)
    # A Linux build starts a container and installs Conan in it, and CI runs a
    # changed test file five times at once, so a healthy test outlasts pytest's
    # own watchdog. The package's `[tests] item-timeout` still ends a hung file.
    faulthandler.cancel_dump_traceback_later()
    package = extension_beside_its_library(tmp_path, monkeypatch)
    dist = _build.build_dist(package, tmp_path)
    wheels = sorted(dist.glob("*.whl"))
    assert wheels, "cibuildwheel produced no wheel"
    assert all("none-any" not in wheel.name for wheel in wheels)
    assert list(dist.glob("*.tar.gz")), "the sdist is missing"
