"""The rendered extension's CMake preset, configured by the real tools."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

import livery.tools as tools
from extensions_nanobind_builds import (
    build_rig_fixture,  # noqa: F401
    render_chain,
)
from extensions_nanobind_host import _bind_nanobind_sdk_host as _bind_nanobind_sdk_host
from extensions_nanobind_steps import python_steps_fixture  # noqa: F401
from livery.extensions.nanobind import _container


def test_the_rendered_extension_configures_from_its_preset(
    build_rig: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The extension opens in an editor and configures, conan included.

    The preset names the generator, the build directory, the build
    type, the compile commands, the dependency provider and the venv
    the interpreter comes from, so `cmake --preset release` resolves
    the third-party requirement and configures with no argument of
    its own.
    """
    import subprocess

    monkeypatch.setenv("CONAN_HOME", str(tmp_path / "conan-home"))
    package = render_chain(tmp_path)
    assert (package.directory / "CMakePresets.json").is_file()
    # A rendered workspace with an extension member carries nanobind in
    # its dev group, which is what the preset's interpreter answers
    # with; the fixture builds that venv for itself.
    venv = tmp_path / "venv"
    tools.uv("venv", str(venv))
    tools.uv.opts(env={**os.environ, "VIRTUAL_ENV": str(venv)})(
        "pip", "install", "nanobind>=2.7"
    )
    env = {
        **os.environ,
        **_container.conan_environment(tmp_path),
        "VIRTUAL_ENV": str(venv),
    }
    done = subprocess.run(
        ["cmake", "--preset", "release"],
        cwd=package.directory,
        capture_output=True,
        text=True,
        check=False,
        env=env,
    )
    assert done.returncode == 0, done.stdout[-4000:] + done.stderr[-2000:]
    assert (package.directory / "build" / "release" / "compile_commands.json").is_file()
