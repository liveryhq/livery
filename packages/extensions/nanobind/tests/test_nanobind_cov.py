"""Additional cross-platform coverage tests for livery-extensions-nanobind."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

import livery.footman as footman
from extensions_nanobind_host import _bind_nanobind_sdk_host as _bind_nanobind_sdk_host
from extensions_nanobind_workspace import skip_unless_installed
from livery.extensions import python
from livery.extensions.nanobind import _ci, _container, _stubtest
from livery.toolroom import Home
from livery.workshop import _tools
from livery.workshop._packages import Package


def test_conan_environment_linux_container_with_and_without_workspace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Linux container mounts store, conan home, and optional workspace."""
    root = tmp_path / "ws"
    root.mkdir()
    (root / "workshop.toml").write_text(
        '[workspace]\nname = "demo"\nextensions = ["nanobind"]\n',
        encoding="utf-8",
    )
    home = Home(tmp_path / "toolroom")
    provider = tmp_path / "provider" / "conan_provider.cmake"
    provider.parent.mkdir(parents=True)
    provider.write_text("# provider\n", encoding="utf-8")
    conan_home = tmp_path / "conan-home"

    monkeypatch.setattr(_tools, "store_home", lambda: home)
    monkeypatch.setattr(
        _container,
        "conan_tools",
        lambda _root: (str(provider), str(tmp_path / "bin"), ""),
    )
    monkeypatch.setattr(_container, "conan_version", lambda _root, _conan: "2.32.0")
    fake_home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setattr(Path, "home", lambda: fake_home)
    monkeypatch.setenv("CONAN_HOME", str(conan_home))
    monkeypatch.delenv("UV_CACHE_DIR", raising=False)
    monkeypatch.delenv("XDG_CACHE_HOME", raising=False)
    monkeypatch.setattr(sys, "platform", "linux")

    # Without conanws.yml: Linux env sets mounts and before-all install only.
    env_no_ws = _container.conan_environment(root)
    assert env_no_ws["CMAKE_CONAN_PROVIDER"] == str(provider)
    assert env_no_ws["CONAN_HOME"] == str(conan_home)
    default_uv = fake_home / ".cache" / "uv"
    assert env_no_ws["UV_CACHE_DIR"] == str(default_uv)
    assert default_uv.is_dir()
    assert not (home.root / "pip").exists()
    assert env_no_ws["CIBW_ENVIRONMENT_PASS_LINUX"] == (
        "CMAKE_CONAN_PROVIDER CONAN_HOME CONAN_INSTALL_ARGS"
        " SKBUILD_WHEEL_PY_API CMAKE_ARGS UV_CACHE_DIR"
    )
    assert env_no_ws["CIBW_BEFORE_ALL_LINUX"] == _container.container_conan_install(
        "2.32.0"
    )
    assert env_no_ws["CIBW_CONTAINER_ENGINE"].startswith("docker; create_args: ")
    assert f"-v {root}:{root}" in env_no_ws["CIBW_CONTAINER_ENGINE"]
    assert f"-v {home.root}:{home.root}" in env_no_ws["CIBW_CONTAINER_ENGINE"]
    assert f"-v {default_uv}:{default_uv}" in env_no_ws["CIBW_CONTAINER_ENGINE"]
    assert f"-v {conan_home}:{conan_home}" in env_no_ws["CIBW_CONTAINER_ENGINE"]
    assert _container.CONTAINER_WORKSPACE not in env_no_ws["CIBW_CONTAINER_ENGINE"]

    # With conanws.yml: Linux env mounts the generated workspace file read-only.
    (root / "conanws.yml").write_text("workspace_generator: true\n", encoding="utf-8")
    env_with_ws = _container.conan_environment(root)
    expected_ws = root / ".workshop" / ".cache" / "conan" / "conanws.yml"
    assert expected_ws.is_file()
    assert (
        f"-v {expected_ws}:{_container.CONTAINER_WORKSPACE}:ro"
        in env_with_ws["CIBW_CONTAINER_ENGINE"]
    )


def test_conan_environment_non_linux_omits_container_vars(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Non-Linux platforms omit the Linux container engine and install variables."""
    root = tmp_path / "ws"
    root.mkdir()
    home = Home(tmp_path / "toolroom")
    provider = tmp_path / "provider" / "conan_provider.cmake"
    conan_home = tmp_path / "conan-home"

    monkeypatch.setattr(_tools, "store_home", lambda: home)
    monkeypatch.setattr(
        _container,
        "conan_tools",
        lambda _root: (str(provider), str(tmp_path / "bin"), ""),
    )
    monkeypatch.setenv("CONAN_HOME", str(conan_home))
    monkeypatch.setattr(sys, "platform", "darwin")

    env = _container.conan_environment(root)
    assert env == {
        "CMAKE_CONAN_PROVIDER": str(provider),
        "CONAN_HOME": str(conan_home),
    }
    assert conan_home.is_dir()


def test_declared_wheel_builder_and_stubtest_step(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Cover ``declared_wheel_builder`` and all branches of ``_stubtest.stubtest``."""
    ghost = Package(
        directory=tmp_path / "ghost",
        path="packages/ghost",
        name="ghost",
        depends=(),
        extensions=("nanobind",),
    )
    assert _ci.declared_wheel_builder(ghost) == "cibuildwheel"

    (tmp_path / "workshop.toml").write_text('[workspace]\nextensions = ["nanobind"]\n')
    ext_dir = tmp_path / "packages" / "ext"
    (ext_dir / "src" / "acme" / "ext").mkdir(parents=True)
    (ext_dir / "workshop.toml").write_text(
        '[nanobind]\nwheel-platforms = ["macos-latest"]\nwheel-builder = "host"\n',
        encoding="utf-8",
    )
    pkg = Package(
        directory=ext_dir,
        path="packages/ext",
        name="acme-ext",
        depends=(),
        extensions=("nanobind",),
    )
    assert _ci.declared_wheel_builder(pkg) == "host"

    from livery.workshop_sdk import PackageInfo, StepInput

    step_in = StepInput(
        target="packages/ext",
        config={
            "scoped_packages": [
                PackageInfo(
                    path="packages/ext",
                    name="acme-ext",
                    version="0.1.0",
                    extensions=("nanobind",),
                ).to_data()
            ]
        },
    )

    # 1. Skips when WORKSHOP_SKIP_NATIVE_SYNC=1.
    monkeypatch.setenv("WORKSHOP_SKIP_NATIVE_SYNC", "1")
    _stubtest.stubtest(step_in)
    assert "skipped (WORKSHOP_SKIP_NATIVE_SYNC=1)" in capsys.readouterr().out
    monkeypatch.delenv("WORKSHOP_SKIP_NATIVE_SYNC")

    # 2. No .pyi stubs -> silent no-op.
    _stubtest.stubtest(step_in)
    assert capsys.readouterr().out == ""

    # 3. With _native.pyi, unavailable module/mypy skips gracefully.
    (ext_dir / "src" / "acme" / "ext" / "_native.pyi").write_text(
        "def native_hello() -> str: ...\n", encoding="utf-8"
    )
    probe_code = [1]
    verified: list[str] = []
    monkeypatch.setattr(
        footman,
        "run",
        lambda argv, **_kw: SimpleNamespace(
            code=probe_code[0], stdout=json.dumps(argv), stderr=""
        ),
    )
    monkeypatch.setattr(
        python,
        "verify_native_stubs",
        lambda member, *_a, **_kw: verified.append(member.name),
    )
    _stubtest.stubtest(step_in)
    assert "native module or mypy unavailable" in capsys.readouterr().out
    assert verified == []

    # 4. When probe succeeds, delegates to python.verify_native_stubs.
    probe_code[0] = 0
    _stubtest.stubtest(step_in)
    assert verified == ["acme-ext"]


def test_build_wheels_refuses_dual_rust_staticlib_closure_before_compile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``nanobind`` refuses dual Rust ``staticlib`` closure before wheel build."""
    skip_unless_installed("rust")
    from livery.extensions.nanobind import _build

    root = tmp_path / "ws"
    root.mkdir()
    (root / "workshop.toml").write_text(
        '[workspace]\nname = "acme"\nextensions = ["nanobind", "rust"]\n',
        encoding="utf-8",
    )
    for folder, name in (("ffi-a", "acme-ffi-a"), ("ffi-b", "acme-ffi-b")):
        d = root / "packages" / folder
        d.mkdir(parents=True)
        (d / "Cargo.toml").write_text(
            f'[package]\nname = "{name}"\nversion = "0.1.0"\npublish = false\n',
            encoding="utf-8",
        )
        (d / "conanfile.py").write_text(
            f'name = "{name}"\nversion = "0.1.0"\n'
            'options = {"shared": [True, False]}\n'
            'default_options = {"shared": False}\n',
            encoding="utf-8",
        )
    nb_dir = root / "packages" / "ext"
    nb_dir.mkdir(parents=True)
    (nb_dir / "pyproject.toml").write_text(
        '[project]\nname = "acme-ext"\nversion = "0.1.0"\n'
        '[build-system]\nrequires = ["nanobind"]\n',
        encoding="utf-8",
    )
    (nb_dir / "conanfile.py").write_text(
        'requires = ("acme-ffi-a/[^0.1.0]", "acme-ffi-b/[^0.1.0]")\n',
        encoding="utf-8",
    )
    pkg = Package(nb_dir, "packages/ext", "acme-ext", (), extensions=("nanobind",))

    called: list[str] = []

    def _fake_run_wheel_passes(*_a: object, **_k: object) -> dict[str, object]:
        called.append("ran")
        return {}

    monkeypatch.setattr(python, "plan_wheel_passes", lambda *_a, **_k: ())
    monkeypatch.setattr(python, "run_wheel_passes", _fake_run_wheel_passes)
    monkeypatch.setattr(_container, "conan_environment", lambda _r: {})
    monkeypatch.setattr(_build, "assert_platform_tagged", lambda *_a, **_k: None)
    monkeypatch.setattr(python, "audit_stable_wheels", lambda *_a, **_k: None)

    with pytest.raises(footman.Failed) as caught:
        _build.build_wheels(pkg, root, tmp_path / "dist")
    msg = str(caught.value)
    assert "acme-ffi-a" in msg and "acme-ffi-b" in msg
    assert "shared=True" in msg and "facade crate" in msg
    assert called == []

    # Setting one shared=True via conan_install_args allows build_wheels to proceed.
    _build.build_wheels(
        pkg,
        root,
        tmp_path / "dist",
        conan_install_args="-o acme-ffi-a/*:shared=True",
    )
    assert called == ["ran"]
