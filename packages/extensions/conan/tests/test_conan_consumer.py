"""Tests for shared Conan consumer install, target/CRT validation, and PkgConfigDeps."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, cast

import pytest

import livery.footman as footman
from extensions_conan_workspace import Said, skip_unless_installed
from livery.extensions.conan import _consumer, _package
from livery.footman import Failed
from livery.workshop._packages import Package

if TYPE_CHECKING:
    from livery.workshop import PhaseContext

_FAILURES = (BaseException,)


def test_rust_crt_mode_and_derive_conan_settings() -> None:
    """Derive Conan profile settings and CRT mode from Rust target triples and flags."""
    assert _consumer.rust_crt_mode("") == "dynamic"
    assert _consumer.rust_crt_mode("-C target-feature=+crt-static") == "static"
    assert _consumer.rust_crt_mode("-Ctarget-feature=+sse2,+crt-static") == "static"
    assert (
        _consumer.rust_crt_mode(
            "-C target-feature=+crt-static -C target-feature=-crt-static"
        )
        == "dynamic"
    )

    assert _consumer.derive_conan_settings("") == {"build_type": "Release"}
    assert _consumer.derive_conan_settings("aarch64-apple-darwin") == {
        "os": "Macos",
        "arch": "armv8",
        "build_type": "Release",
    }
    assert _consumer.derive_conan_settings(
        "x86_64-unknown-linux-gnu", build_type="Debug"
    ) == {
        "os": "Linux",
        "arch": "x86_64",
        "build_type": "Debug",
    }
    assert _consumer.derive_conan_settings(
        "x86_64-pc-windows-msvc", rustflags="-C target-feature=+crt-static"
    ) == {
        "os": "Windows",
        "arch": "x86_64",
        "build_type": "Release",
        "compiler": "msvc",
        "compiler.runtime": "static",
    }
    assert _consumer.derive_conan_settings("aarch64-pc-windows-msvc") == {
        "os": "Windows",
        "arch": "armv8",
        "build_type": "Release",
        "compiler": "msvc",
        "compiler.runtime": "dynamic",
    }
    assert _consumer.derive_conan_settings("x86_64-pc-windows-gnu", build_type="") == {
        "os": "Windows",
        "arch": "x86_64",
        "compiler": "gcc",
    }
    assert _consumer.derive_conan_settings("wasm32-wasip2") == {
        "arch": "wasm32",
        "build_type": "Release",
    }


def test_validate_rust_profile_refuses_os_arch_and_crt_mismatches_by_name() -> None:
    """Profile os/arch/compiler/CRT mismatches against Rust target refuse by name."""
    # os mismatch
    with pytest.raises(Failed) as caught_os:
        _consumer.validate_rust_profile(
            {"os": "Linux", "arch": "x86_64"}, "x86_64-apple-darwin"
        )
    assert "os=Linux" in str(caught_os.value)
    assert "x86_64-apple-darwin" in str(caught_os.value)
    assert "os=Macos" in str(caught_os.value)

    # arch mismatch
    with pytest.raises(Failed) as caught_arch:
        _consumer.validate_rust_profile(
            {"os": "Macos", "arch": "x86_64"}, "aarch64-apple-darwin"
        )
    assert "arch=x86_64" in str(caught_arch.value)
    assert "aarch64-apple-darwin" in str(caught_arch.value)
    assert "arch=armv8" in str(caught_arch.value)

    # windows-gnu vs compiler=msvc
    with pytest.raises(Failed) as caught_gnu:
        _consumer.validate_rust_profile(
            {"os": "Windows", "arch": "x86_64", "compiler": "msvc"},
            "x86_64-pc-windows-gnu",
        )
    assert "compiler=msvc" in str(caught_gnu.value)
    assert "x86_64-pc-windows-gnu" in str(caught_gnu.value)

    # windows-gnu with compiler=gcc passes
    _consumer.validate_rust_profile(
        {"os": "Windows", "arch": "x86_64", "compiler": "gcc"},
        "x86_64-pc-windows-gnu",
    )

    # windows-msvc vs compiler=gcc
    with pytest.raises(Failed) as caught_msvc:
        _consumer.validate_rust_profile(
            {"os": "Windows", "arch": "x86_64", "compiler": "gcc"},
            "x86_64-pc-windows-msvc",
        )
    assert "compiler=gcc" in str(caught_msvc.value)
    assert "x86_64-pc-windows-msvc" in str(caught_msvc.value)

    # compiler.runtime=static vs dynamic Rust CRT
    with pytest.raises(Failed) as caught_static:
        _consumer.validate_rust_profile(
            {
                "os": "Windows",
                "arch": "x86_64",
                "compiler": "msvc",
                "compiler.runtime": "static",
            },
            "x86_64-pc-windows-msvc",
            rustflags="",
        )
    assert "compiler.runtime=static" in str(caught_static.value)
    assert "x86_64-pc-windows-msvc" in str(caught_static.value)
    assert "dynamic" in str(caught_static.value)

    # compiler.runtime=dynamic vs +crt-static Rust CRT
    with pytest.raises(Failed) as caught_dyn:
        _consumer.validate_rust_profile(
            {
                "os": "Windows",
                "arch": "x86_64",
                "compiler": "msvc",
                "compiler.runtime": "dynamic",
            },
            "x86_64-pc-windows-msvc",
            rustflags="-C target-feature=+crt-static",
        )
    assert "compiler.runtime=dynamic" in str(caught_dyn.value)
    assert "x86_64-pc-windows-msvc" in str(caught_dyn.value)
    assert "+crt-static" in str(caught_dyn.value)

    # Matching Windows CRT passes
    _consumer.validate_rust_profile(
        {
            "os": "Windows",
            "arch": "x86_64",
            "compiler": "msvc",
            "compiler.runtime": "static",
        },
        "x86_64-pc-windows-msvc",
        rustflags="-C target-feature=+crt-static",
    )


def test_verify_pkgconfig_outputs_refuses_missing_pc_by_name(tmp_path: Path) -> None:
    """Missing ``.pc`` file after ``conan install`` refuses naming the requirement."""
    out = tmp_path / "pkgconf-out"
    out.mkdir()
    missing_recipe = tmp_path / "none.py"
    _consumer.verify_pkgconfig_outputs(missing_recipe, out)

    recipe = tmp_path / "conanfile.py"
    recipe.write_text('requires = ("acme-geometry/[^0.1.0]",)\n', encoding="utf-8")
    with pytest.raises(Failed, match="acme-geometry") as caught:
        _consumer.verify_pkgconfig_outputs(recipe, out)
    assert "acme-geometry.pc" in str(caught.value)

    (out / "acme-geometry.pc").write_text("Name: acme-geometry\n", encoding="utf-8")
    _consumer.verify_pkgconfig_outputs(recipe, out)


def test_conan_tools_without_provider_and_install_consumer_flow(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``install_consumer`` honours workspace, ninja, profile, and ``.pc`` checks."""
    empty = tmp_path / "empty"
    empty.mkdir()
    monkeypatch.setenv("PATH", str(empty))
    monkeypatch.delenv("CMAKE_CONAN_PROVIDER", raising=False)
    _, _, gap = _consumer.conan_tools(tmp_path, require_provider=False, caller="rust")
    assert "conan is not here: a rust build takes it from the store" in gap

    conan_bin = tmp_path / "conan-bin"
    conan_bin.mkdir()
    (conan_bin / "conan").write_text("#!/bin/sh\n", encoding="utf-8")
    (conan_bin / "conan").chmod(0o755)
    monkeypatch.setenv("PATH", str(conan_bin))

    root = tmp_path / "ws"
    pkg_dir = root / "packages" / "crate-rs"
    pkg_dir.mkdir(parents=True)
    (root / "conanws.yml").write_text("packages: []\n", encoding="utf-8")
    (pkg_dir / "conanfile.py").write_text(
        'requires = ("acme-geometry/[^0.1.0]",)\n', encoding="utf-8"
    )
    conan_home = tmp_path / "conan-home"
    out_dir = tmp_path / "out"

    # Corrupt .toolroom/receipts makes _ninja_available return False (no PATH fallback).
    bad_receipts = root / ".toolroom" / "receipts"
    bad_receipts.mkdir(parents=True)
    (bad_receipts / "ninja.json").write_text("{corrupt", encoding="utf-8")
    assert _consumer._ninja_available(root, {"PATH": str(conan_bin)}) is False

    monkeypatch.setattr(
        _package, "ensure_profile", lambda cwd, env=None: ["  detected"]
    )
    monkeypatch.setattr(
        _package,
        "_host_settings",
        lambda cwd, env=None: {"os": "Linux", "arch": "x86_64", "compiler": "gcc"},
    )
    seen_args: list[tuple[str, ...]] = []

    def fake_conan(cwd: Path, *args: str, env: dict[str, str] | None = None) -> Said:
        del cwd
        assert env is not None
        assert env["CONAN_HOME"] == str(conan_home)
        seen_args.append(args)
        if args[0] == "install":
            (out_dir / "acme-geometry.pc").write_text("Name: acme-geometry\n")
        return Said()

    monkeypatch.setattr(_package, "_conan", fake_conan)
    monkeypatch.setattr(
        "shutil.which",
        lambda name, path=None: (
            str(conan_bin / name) if name in ("conan", "ninja") else None
        ),
    )

    settings = _consumer.install_consumer(
        pkg_dir,
        root,
        output_dir=out_dir,
        env={"CONAN_HOME": str(conan_home), "PATH": ""},
        extra_args=("-c", "tools.cmake.cmaketoolchain:generator=Ninja"),
        target_triple="x86_64-unknown-linux-gnu",
    )
    assert settings["os"] == "Linux"
    assert seen_args[0] == (
        "install",
        str(pkg_dir),
        "-g",
        "PkgConfigDeps",
        "--output-folder",
        str(out_dir),
        "--build=missing",
        "--build=editable",
        "-c",
        "tools.cmake.cmaketoolchain:generator=Ninja",
    )

    # Without conanws.yml, --build=editable is omitted and ninja auto-adds if receipted.
    from livery.workshop import ToolReceipt

    (root / "conanws.yml").unlink()
    ninja_bin = conan_bin / ("ninja.exe" if sys.platform == "win32" else "ninja")
    ninja_bin.write_text("", encoding="utf-8")
    monkeypatch.setattr(
        "livery.workshop._tools.tool_receipts",
        lambda _r: {
            "ninja": ToolReceipt(
                tool="ninja",
                version="1.13.2",
                host="linux-x64",
                kind="download",
                mode="path",
                paths=(str(conan_bin),),
            ),
            "conan": ToolReceipt(
                tool="conan",
                version="2.35.0",
                host="linux-x64",
                kind="pypi",
                mode="path",
                paths=(str(conan_bin),),
            ),
        },
    )
    settings_2 = _consumer.install_consumer(
        pkg_dir,
        root,
        generators=("CMakeDeps",),
        output_dir=None,
        env={"CONAN_HOME": str(conan_home), "PATH": ""},
    )
    assert settings_2["os"] == "Linux"
    assert "--build=editable" not in seen_args[-1]
    assert "tools.cmake.cmaketoolchain:generator=Ninja" in " ".join(seen_args[-1])

    # Non-zero conan install exit refuses with output.
    monkeypatch.setattr(
        _package, "_conan", lambda *_a, **_k: Said(1, stdout="oops\n", stderr="bad")
    )
    with pytest.raises(Failed, match=r"conan install \(crate-rs\) exited 1"):
        _consumer.install_consumer(
            pkg_dir, root, env={"CONAN_HOME": str(conan_home), "PATH": str(conan_bin)}
        )


def test_declare_requirement_creates_consumer_conanfile_for_rust_conan_package(
    tmp_path: Path,
) -> None:
    """``declare_requirement`` creates a consumer ``conanfile.py`` when missing."""
    skip_unless_installed("rust", "cmake")
    lib_dir = tmp_path / "packages" / "geometry"
    lib_dir.mkdir(parents=True)
    (lib_dir / "conanfile.py").write_text(
        'name = "acme-geometry"\nversion = "0.1.0"\n', encoding="utf-8"
    )
    lib_pkg = Package(
        directory=lib_dir,
        path="packages/geometry",
        name="acme-geometry",
        depends=(),
        extensions=("cmake", "conan"),
    )

    rust_dir = tmp_path / "packages" / "core-rs"
    rust_dir.mkdir(parents=True)
    rust_pkg = Package(
        directory=rust_dir,
        path="packages/core-rs",
        name="core-rs",
        depends=(),
        extensions=("rust", "conan"),
    )
    assert _package.declare_requirement(rust_pkg, lib_pkg, "0.1.0") == ["conanfile.py"]
    recipe_text = (rust_dir / "conanfile.py").read_text("utf-8")
    assert 'generators = "PkgConfigDeps"' in recipe_text
    assert 'requires = ("acme-geometry/[^0.1.0]",)' in recipe_text
    assert not _package.names_a_reference(rust_pkg)
    assert _package.conan_requirements(rust_dir / "conanfile.py") == {
        "acme-geometry": "[^0.1.0]"
    }
    # Idempotent on re-run.
    assert _package.declare_requirement(rust_pkg, lib_pkg, "0.1.0") == []


def test_cmake_conan_environment_and_container_helpers_cover_both_modes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cover ``cmake_conan_environment``, ``conan_version``, and container helpers."""
    from livery.toolroom.env import Home
    from livery.workshop import _tools

    root = tmp_path / "ws"
    root.mkdir()
    empty = tmp_path / "empty"
    empty.mkdir()
    monkeypatch.setenv("PATH", str(empty))
    monkeypatch.delenv("CMAKE_CONAN_PROVIDER", raising=False)

    # Missing tools refuses naming cmake-conan provider and conan.
    with pytest.raises(Failed, match="cmake-conan provider and conan"):
        _consumer.cmake_conan_environment(root)

    # conan_version: FileNotFoundError -> error/no match -> --version -> receipt.
    bin_dir = tmp_path / "conan-bin"
    bin_dir.mkdir()
    (bin_dir / "conan").write_text("", encoding="utf-8")
    if sys.platform == "win32":
        (bin_dir / "conan.exe").write_text("", encoding="utf-8")
    monkeypatch.setattr(
        footman,
        "run",
        lambda *_a, **_k: (_ for _ in ()).throw(FileNotFoundError("missing")),
    )
    with pytest.raises(Failed, match="no conan at"):
        _consumer.conan_version(root, str(bin_dir))

    monkeypatch.setattr(
        footman,
        "run",
        lambda *_a, **_k: SimpleNamespace(code=1, stdout="", stderr="bad"),
    )
    with pytest.raises(Failed, match="names no version"):
        _consumer.conan_version(root, str(bin_dir))

    monkeypatch.setattr(
        footman,
        "run",
        lambda *_a, **_k: SimpleNamespace(
            code=0, stdout="Conan version 2.35.0\n", stderr=""
        ),
    )
    assert _consumer.conan_version(root, str(bin_dir)) == "2.35.0"

    receipts_dir = root / ".toolroom" / "receipts"
    receipts_dir.mkdir(parents=True)
    provider = tmp_path / "provider" / "conan_provider.cmake"
    provider.parent.mkdir(parents=True)
    provider.write_text("# provider\n", encoding="utf-8")
    (receipts_dir / "cmake_conan.json").write_text(
        json.dumps(
            {
                "schema": 1,
                "tool": "cmake_conan",
                "version": "0.19.0",
                "host": "linux-x64",
                "kind": "download",
                "mode": "none",
                "deployment": "sha256:" + "0" * 64,
                "tool_dir": str(provider.parent),
                "paths": [],
                "env": {"CMAKE_CONAN_PROVIDER": str(provider)},
                "entry_points": [],
            }
        ),
        encoding="utf-8",
    )
    (receipts_dir / "conan.json").write_text(
        json.dumps(
            {
                "schema": 1,
                "tool": "conan",
                "version": "2.35.0",
                "host": "linux-x64",
                "kind": "download",
                "mode": "path",
                "deployment": "sha256:" + "0" * 64,
                "tool_dir": str(bin_dir.parent),
                "paths": [str(bin_dir)],
                "env": {},
                "entry_points": ["conan"],
            }
        ),
        encoding="utf-8",
    )
    assert _consumer.conan_version(root, str(bin_dir)) == "2.35.0"

    # container_mounts deduplicates nested paths (parent replacing child etc.).
    pa, pc = Path("/a"), Path("/c")
    assert (
        _consumer.container_mounts((pa, Path("/a/b"), Path("/c/d"), pc))
        == f"-v {pa}:{pa} -v {pc}:{pc}"
    )

    home = Home(tmp_path / "toolroom")
    monkeypatch.setattr(_tools, "store_home", lambda: home)
    conan_home = tmp_path / "conan-home"
    monkeypatch.setenv("CONAN_HOME", str(conan_home))

    # Non-Linux omits container variables.
    monkeypatch.setattr(sys, "platform", "darwin")
    env_mac = _consumer.cmake_conan_environment(root)
    assert env_mac == {
        "CMAKE_CONAN_PROVIDER": str(provider),
        "CONAN_HOME": str(conan_home),
    }

    # Linux with and without conanws.yml.
    monkeypatch.setattr(sys, "platform", "linux")
    assert _consumer.container_workspace(root) is None
    env_no_ws = _consumer.cmake_conan_environment(root)
    assert "conan==2.35.0" in env_no_ws["CIBW_BEFORE_ALL_LINUX"]
    assert _consumer.CONTAINER_WORKSPACE not in env_no_ws["CIBW_CONTAINER_ENGINE"]

    (root / _package.WORKSPACE_FILE).write_text("packages: []\n", encoding="utf-8")
    env_ws = _consumer.cmake_conan_environment(root)
    assert _consumer.CONTAINER_WORKSPACE in env_ws["CIBW_CONTAINER_ENGINE"]

    # install_consumer when conan is missing from PATH/receipts still invokes _conan
    # (which handles undeployed) and skips empty ensure_profile lines.
    (receipts_dir / "conan.json").unlink()
    monkeypatch.setattr("shutil.which", lambda *_a, **_k: None)
    monkeypatch.setattr(_package, "ensure_profile", lambda cwd, env=None: [])
    monkeypatch.setattr(_package, "_host_settings", lambda cwd, env=None: {})
    monkeypatch.setattr(_package, "_conan", lambda *_a, **_k: Said())
    assert (
        _consumer.install_consumer(
            root, root, generators=(), env={"CONAN_HOME": str(conan_home)}
        )
        == {}
    )


def _write_rust_c_pkg(
    root: Path,
    folder: str,
    name: str,
    *,
    default_shared: bool = False,
    package_type: str = "library",
    extra_recipe: str = "",
) -> Path:
    pkg_dir = root / "packages" / folder
    pkg_dir.mkdir(parents=True, exist_ok=True)
    (pkg_dir / "Cargo.toml").write_text(
        f'[package]\nname = "{name}"\nversion = "0.1.0"\npublish = false\n',
        encoding="utf-8",
    )
    (pkg_dir / "conanfile.py").write_text(
        "from conan import ConanFile\n\n\n"
        "class Pkg(ConanFile):\n"
        f'    name = "{name}"\n'
        '    version = "0.1.0"\n'
        f'    package_type = "{package_type}"\n'
        '    options = {"shared": [True, False]}\n'
        f'    default_options = {{"shared": {default_shared}}}\n'
        f"{extra_recipe}",
        encoding="utf-8",
    )
    return pkg_dir


def test_dual_rust_staticlib_closure_refuses_before_compilation_and_allows_shared(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two Rust ``staticlib`` Conan packages in one closure refuse before compile."""
    skip_unless_installed("cmake", "nanobind")
    root = tmp_path / "ws"
    root.mkdir()
    (root / "workshop.toml").write_text(
        '[workspace]\nname = "acme"\nextensions = ["cmake", "conan", "rust"]\n',
        encoding="utf-8",
    )
    _write_rust_c_pkg(root, "ffi-a", "acme-ffi-a")
    _write_rust_c_pkg(root, "ffi-b", "acme-ffi-b")

    # Intermediate C++ package pulls in ffi-a; consumer app pulls in mid + ffi-b.
    mid_dir = root / "packages" / "mid"
    mid_dir.mkdir(parents=True)
    (mid_dir / "workshop.toml").write_text(
        '[[depends]]\npath = "packages/ffi-a"\nkind = "build"\nfloor = "0.1.0"\n',
        encoding="utf-8",
    )
    (mid_dir / "conanfile.py").write_text(
        'name = "acme-mid"\nversion = "0.1.0"\nrequires = ("acme-ffi-a/[^0.1.0]",)\n',
        encoding="utf-8",
    )
    app_dir = root / "packages" / "app"
    app_dir.mkdir(parents=True)
    (app_dir / "workshop.toml").write_text(
        'name = "acme-app"\n'
        '[[depends]]\npath = "packages/mid"\nkind = "build"\nfloor = "0.1.0"\n'
        '[[depends]]\npath = "packages/ffi-b"\nkind = "build"\nfloor = "0.1.0"\n',
        encoding="utf-8",
    )
    (app_dir / "conanfile.py").write_text(
        'requires = ("acme-mid/[^0.1.0]", "acme-ffi-b/[^0.1.0]")\n',
        encoding="utf-8",
    )

    conan_calls: list[tuple[str, ...]] = []

    def _fake_conan(cwd: Path, *args: str, env: object = None) -> Said:
        del cwd, env
        conan_calls.append(args)
        return Said()

    import livery.extensions.cpp as cpp

    monkeypatch.setattr(_package, "_conan", _fake_conan)
    monkeypatch.setattr(_package, "ensure_profile", lambda cwd, env=None: [])
    monkeypatch.setattr(_package, "_host_settings", lambda cwd, env=None: {})
    monkeypatch.setattr(cpp, "toolchain_env", lambda: {"PATH": "/usr/bin", "CC": "cc"})

    # 1. Refuses BEFORE any conan subprocess runs, naming both packages & remedies.
    with pytest.raises(Failed) as caught:
        _consumer.install_consumer(app_dir, root)
    msg = str(caught.value)
    assert "acme-ffi-a" in msg and "acme-ffi-b" in msg
    assert "rust-lang/rust#73632" in msg
    assert "shared=True" in msg
    assert "facade crate" in msg
    assert conan_calls == []

    # Also fires from conan._package.build before conan create runs.
    app_pkg = Package(
        app_dir, "packages/app", "acme-app", (), extensions=("cmake", "conan")
    )
    with pytest.raises(Failed, match="acme-ffi-a"):
        _package.build(app_pkg, root)
    assert conan_calls == []

    # 2. CLI override setting one package shared=True passes!
    _consumer.install_consumer(
        app_dir, root, extra_args=("-o", "acme-ffi-a/*:shared=True")
    )
    assert len(conan_calls) == 1

    # 3. Consumer default_options or self.options[...].shared = True passes!
    (app_dir / "conanfile.py").write_text(
        "from conan import ConanFile\n\n\n"
        "class App(ConanFile):\n"
        '    requires = ("acme-mid/[^0.1.0]", "acme-ffi-b/[^0.1.0]", "zlib/1.3.1")\n'
        "    default_options = {\n"
        '        "fPIC": True,\n'
        '        "acme-ffi-b/*:shared": True,\n'
        '        "unused": "x",\n'
        "    }\n",
        encoding="utf-8",
    )
    _consumer.install_consumer(app_dir, root)

    # CLI override forcing *:shared=False refuses even when consumer default is True!
    with pytest.raises(Failed, match="acme-ffi-a"):
        _consumer.install_consumer(
            app_dir, root, extra_args=("--options=*:shared=False",)
        )

    # 4. package_type = "shared-library" or recipe/self shared=True option passes.
    (app_dir / "conanfile.py").write_text(
        "from conan import ConanFile\n\n\n"
        "class App(ConanFile):\n"
        '    requires = ("acme-mid/[^0.1.0]", "acme-ffi-b/[^0.1.0]")\n'
        "    def configure(self):\n"
        '        self.options["acme-ffi-a"].shared = True\n',
        encoding="utf-8",
    )
    _consumer.install_consumer(app_dir, root)

    (app_dir / "conanfile.py").write_text(
        'requires = ("acme-mid/[^0.1.0]", "acme-ffi-b/[^0.1.0]")\n',
        encoding="utf-8",
    )
    _write_rust_c_pkg(root, "ffi-a", "acme-ffi-a", package_type="shared-library")
    _consumer.install_consumer(app_dir, root)

    _write_rust_c_pkg(root, "ffi-a", "acme-ffi-a", default_shared=True)
    _consumer.install_consumer(app_dir, root)

    # Also cover own_opts qualified match (own_opts["acme-ffi-a/*"] = True).
    _write_rust_c_pkg(
        root,
        "ffi-a",
        "acme-ffi-a",
        extra_recipe='    default_options = {"acme-ffi-a/*:shared": True}\n',
    )
    (root / "packages" / "ffi-a" / "conanfile.py").write_text(
        "from conan import ConanFile\n\n\n"
        "class Pkg(ConanFile):\n"
        '    name = "acme-ffi-a"\n'
        '    version = "0.1.0"\n'
        '    package_type = "library"\n'
        '    options = {"shared": [True, False]}\n'
        '    default_options = {"acme-ffi-a/*:shared": True}\n',
        encoding="utf-8",
    )
    _consumer.install_consumer(app_dir, root)

    # Cover BFS edges: external dir (target is None), test depends, non-conan sib.
    plain_util = root / "packages" / "plain-util"
    plain_util.mkdir()
    (plain_util / "workshop.toml").write_text('name = "plain-util"\n', encoding="utf-8")
    (mid_dir / "workshop.toml").write_text(
        '[[depends]]\npath = "packages/ffi-a"\nkind = "build"\nfloor = "0.1.0"\n'
        '[[depends]]\npath = "packages/plain-util"\nkind = "runtime"\nfloor = "0.1.0"\n'
        '[[depends]]\npath = "packages/ffi-b"\nkind = "test"\nfloor = "0.1.0"\n',
        encoding="utf-8",
    )
    _write_rust_c_pkg(root, "ffi-a", "acme-ffi-a", default_shared=False)
    ext_dir = tmp_path / "external-consumer"
    ext_dir.mkdir()
    (ext_dir / "conanfile.py").write_text(
        'requires = ("acme-mid/[^0.1.0]", "acme-ffi-b/[^0.1.0]", "zlib/1.3.1")\n',
        encoding="utf-8",
    )
    with pytest.raises(Failed, match="acme-ffi-a"):
        _consumer.check_rust_staticlib_closure(ext_dir, root)

    # 5. Cover edge helpers: bool parsing, malformed recipes, and rust_build_env.
    assert _consumer._parse_bool_option("1") is True
    assert _consumer._parse_bool_option("maybe") is None
    _consumer._record_shared_option({}, "badexpr")
    _consumer._record_shared_option({}, "pkg:shared=maybe")
    _consumer._record_shared_option({}, "pkg:fPIC=True")
    assert _consumer._cli_shared_overrides(
        ["-o", "a:shared=true", "-s", "build_type=Release", "-o"]
    ) == {"a": True}
    assert _consumer._match_shared_override({"a/0.1.0": True}, "a") is True
    corrupt = tmp_path / "corrupt.py"
    corrupt.write_text("def broken(:\n", encoding="utf-8")
    assert _consumer._recipe_shared_options(corrupt) == ("", {})
    _consumer.check_rust_staticlib_closure(app_dir, tmp_path / "no-ws")

    # rust_build_env merges pinned rust receipt PATH once and handles missing receipt.
    receipts_dir = root / ".toolroom" / "receipts"
    receipts_dir.mkdir(parents=True, exist_ok=True)
    no_receipt_env = _consumer.rust_build_env(root, {"PATH": "/usr/bin"})
    assert no_receipt_env["PATH"] == "/usr/bin"
    assert no_receipt_env["CC"] == "cc"
    default_base_env = _consumer.rust_build_env(root)
    assert default_base_env["PATH"] == "/usr/bin"
    assert default_base_env["CC"] == "cc"

    rust_bin = tmp_path / "rust-bin"
    rust_bin.mkdir()
    (receipts_dir / "rust.json").write_text(
        json.dumps(
            {
                "schema": 1,
                "tool": "rust",
                "version": "1.100.1",
                "host": "linux-x64",
                "kind": "download",
                "mode": "path",
                "deployment": "sha256:" + "0" * 64,
                "tool_dir": str(rust_bin.parent),
                "paths": [str(rust_bin)],
                "env": {},
                "entry_points": ["rustc", "cargo"],
            }
        ),
        encoding="utf-8",
    )
    resolved_rust_bin = str(rust_bin.resolve())
    added = _consumer.rust_build_env(root, {"PATH": "/usr/bin"})
    assert added["PATH"].split(os.pathsep) == [resolved_rust_bin, "/usr/bin"]
    deduped = _consumer.rust_build_env(
        root, {"PATH": f"{resolved_rust_bin}{os.pathsep}/usr/bin"}
    )
    assert deduped["PATH"] == f"{resolved_rust_bin}{os.pathsep}/usr/bin"

    # cmake_conan_environment carries rust env when workspace has rust.
    provider = tmp_path / "provider" / "conan_provider.cmake"
    provider.parent.mkdir(parents=True, exist_ok=True)
    provider.write_text("# provider\n", encoding="utf-8")
    (receipts_dir / "cmake_conan.json").write_text(
        json.dumps(
            {
                "schema": 1,
                "tool": "cmake_conan",
                "version": "0.19.0",
                "host": "linux-x64",
                "kind": "download",
                "mode": "none",
                "deployment": "sha256:" + "0" * 64,
                "tool_dir": str(provider.parent),
                "paths": [],
                "env": {"CMAKE_CONAN_PROVIDER": str(provider)},
                "entry_points": [],
            }
        ),
        encoding="utf-8",
    )
    (tmp_path / "conan").write_text("", encoding="utf-8")
    if sys.platform == "win32":
        (tmp_path / "conan.exe").write_text("", encoding="utf-8")
    (receipts_dir / "conan.json").write_text(
        json.dumps(
            {
                "schema": 1,
                "tool": "conan",
                "version": "2.35.0",
                "host": "linux-x64",
                "kind": "download",
                "mode": "path",
                "deployment": "sha256:" + "0" * 64,
                "tool_dir": str(tmp_path),
                "paths": [str(tmp_path)],
                "env": {},
                "entry_points": ["conan"],
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(sys, "platform", "darwin")
    c_env = _consumer.cmake_conan_environment(root)
    assert resolved_rust_bin in c_env["PATH"]
    assert c_env["CC"] == "cc"

    # Also test _package.build with rust workspace present and non-empty profile.
    _write_rust_c_pkg(root, "ffi-a", "acme-ffi-a", default_shared=True)
    monkeypatch.setattr(
        _package, "ensure_profile", lambda cwd, env=None: ["created default profile"]
    )
    _package.build(app_pkg, root)

    # Test conan._answers.version_files & conan._steps.stamp for rust+conan consumer.
    from livery.extensions.conan import _answers, _steps

    consumer_rs = root / "packages" / "consumer-rs"
    (consumer_rs / "src").mkdir(parents=True)
    (consumer_rs / "Cargo.toml").write_text(
        '[package]\nname = "consumer-rs"\nversion = "0.1.0"\nedition = "2024"\n',
        encoding="utf-8",
    )
    (consumer_rs / "conanfile.py").write_text(
        'requires = ("acme-ffi-b/[^0.1.0]",)\n', encoding="utf-8"
    )
    consumer_pkg = Package(
        consumer_rs,
        "packages/consumer-rs",
        "consumer-rs",
        (),
        extensions=("rust", "conan"),
    )
    assert _answers.version_files(consumer_pkg) == (consumer_rs / "conanfile.py",)
    provided: dict[str, object] = {}
    inputs: dict[str, object] = {
        "version": "0.2.0",
        "floors": {"packages/ffi-b": "0.2.0"},
    }
    _steps.stamp(
        cast(
            "PhaseContext",
            SimpleNamespace(
                member=consumer_pkg,
                read=inputs.__getitem__,
                provide=provided.__setitem__,
            ),
        )
    )
    assert set(cast("list[str]", provided["changed"])) == {"conanfile.py"}


def test_cmake_conan_environment_linux_sets_and_mounts_uv_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Linux container env resolves/mounts UV_CACHE_DIR and receipted uv."""
    from livery.toolroom.env import Home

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
    fake_home = tmp_path / "home"
    monkeypatch.setattr("livery.workshop.store_home", lambda: home)
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setattr(Path, "home", lambda: fake_home)
    monkeypatch.setenv("CONAN_HOME", str(conan_home))
    monkeypatch.setattr(sys, "platform", "linux")

    # 1. Default UV_CACHE_DIR falls back to $HOME/.cache/uv when env vars are unset.
    monkeypatch.delenv("UV_CACHE_DIR", raising=False)
    monkeypatch.delenv("XDG_CACHE_HOME", raising=False)
    env_default = _consumer.cmake_conan_environment(
        root,
        tools_fn=lambda _r: (str(provider), str(tmp_path / "bin"), ""),
        version_fn=lambda _r, _c: "2.35.0",
    )
    default_uv = fake_home / ".cache" / "uv"
    assert default_uv.is_dir()
    assert not default_uv.is_relative_to(home.root)
    assert env_default["UV_CACHE_DIR"] == str(default_uv)
    passed = env_default["CIBW_ENVIRONMENT_PASS_LINUX"].split()
    assert "UV_CACHE_DIR" in passed
    assert "PIP_CACHE_DIR" not in passed
    assert f"-v {home.root}:{home.root}" in env_default["CIBW_CONTAINER_ENGINE"]
    assert f"-v {default_uv}:{default_uv}" in env_default["CIBW_CONTAINER_ENGINE"]

    # 2. XDG_CACHE_HOME/uv is used when UV_CACHE_DIR is unset.
    xdg_cache = tmp_path / "xdg-cache"
    monkeypatch.setenv("XDG_CACHE_HOME", str(xdg_cache))
    env_xdg = _consumer.cmake_conan_environment(
        root,
        tools_fn=lambda _r: (str(provider), str(tmp_path / "bin"), ""),
        version_fn=lambda _r, _c: "2.35.0",
    )
    assert env_xdg["UV_CACHE_DIR"] == str(xdg_cache / "uv")
    assert (xdg_cache / "uv").is_dir()
    assert (
        f"-v {xdg_cache / 'uv'}:{xdg_cache / 'uv'}"
        in (env_xdg["CIBW_CONTAINER_ENGINE"])
    )

    # 3. Explicit external UV_CACHE_DIR is created and mounted into Docker, and
    # a receipted uv outside toolroom home has its parent mounted and passed.
    ext_uv = tmp_path / "external-uv-cache"
    monkeypatch.setenv("UV_CACHE_DIR", str(ext_uv))
    uv_bin_dir = tmp_path / "receipted-uv-bin"
    uv_bin_dir.mkdir()
    uv_exe = uv_bin_dir / ("uv.exe" if sys.platform == "win32" else "uv")
    uv_exe.write_text("#!/bin/sh\n", encoding="utf-8")
    uv_exe.chmod(0o755)
    receipts_dir = root / ".toolroom" / "receipts"
    receipts_dir.mkdir(parents=True)
    (receipts_dir / "uv.json").write_text(
        json.dumps(
            {
                "schema": 1,
                "tool": "uv",
                "version": "0.11.25",
                "host": "linux-x64",
                "kind": "download",
                "mode": "path",
                "deployment": "sha256:" + "0" * 64,
                "tool_dir": str(uv_bin_dir),
                "paths": [str(uv_bin_dir)],
                "env": {},
                "entry_points": [uv_exe.name],
            }
        ),
        encoding="utf-8",
    )
    env_ext = _consumer.cmake_conan_environment(
        root,
        tools_fn=lambda _r: (str(provider), str(tmp_path / "bin"), ""),
        version_fn=lambda _r, _c: "2.35.0",
    )
    assert ext_uv.is_dir()
    assert env_ext["UV_CACHE_DIR"] == str(ext_uv)
    assert f"-v {ext_uv}:{ext_uv}" in env_ext["CIBW_CONTAINER_ENGINE"]
    assert f"-v {uv_bin_dir}:{uv_bin_dir}" in env_ext["CIBW_CONTAINER_ENGINE"]
    assert str(uv_exe) in env_ext["CIBW_BEFORE_ALL_LINUX"]


@pytest.mark.skipif(
    sys.platform == "win32", reason="container_conan_install runs in a Linux container"
)
def test_container_conan_install_bootstraps_via_uv_or_pip_and_chowns_uv_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Linux install prefers uv, falls back to pip --no-cache-dir, and chowns."""
    import subprocess

    conan_venv = tmp_path / "conan-venv"
    monkeypatch.setattr(_consumer, "CONTAINER_CONAN", str(conan_venv))
    line = _consumer.container_conan_install("2.35.0", uv=str(tmp_path / "bin" / "uv"))
    assert "UV_CACHE_DIR" in line
    assert "PIP_CACHE_DIR" not in line
    fragment = line[: line.index(" && ln -sf")]

    stand_ins = tmp_path / "bin"
    stand_ins.mkdir()
    said = tmp_path / "said"
    for name, body in (
        ("stat", "echo 1001:118"),
        ("chown", f'echo "chown $*" >> "{said}"'),
        ("uv", f'echo "uv $*" >> "{said}"'),
        ("python", f'echo "python $*" >> "{said}"'),
    ):
        script = stand_ins / name
        script.write_text(f"#!/bin/sh\n{body}\n", encoding="utf-8")
        script.chmod(0o755)
    pip_bin = conan_venv / "bin" / "pip"
    pip_bin.parent.mkdir(parents=True)
    pip_bin.write_text(f'#!/bin/sh\necho "pip $*" >> "{said}"\n', encoding="utf-8")
    pip_bin.chmod(0o755)
    path = os.pathsep.join((str(stand_ins), "/usr/bin", "/bin"))

    # 1. With uv present and UV_CACHE_DIR set: uses uv venv + uv pip --link-mode=copy
    # and chowns UV_CACHE_DIR.
    uv_cache = tmp_path / "uv-cache"
    uv_cache.mkdir()
    subprocess.run(
        ["sh", "-c", fragment],
        env={"PATH": path, "UV_CACHE_DIR": str(uv_cache)},
        check=True,
    )
    assert said.read_text(encoding="utf-8").splitlines() == [
        "uv --version",
        f"uv venv --python python {conan_venv}",
        f"uv pip install --python {conan_venv}/bin/python"
        " --link-mode=copy --quiet conan==2.35.0 ninja",
        f"chown -R 1001:118 {uv_cache}",
    ]

    # 2. Without executable uv and UV_CACHE_DIR unset: falls back to python -m venv
    # + pip --no-cache-dir and skips chown.
    said.unlink()
    uv_script = stand_ins / "uv"
    uv_script.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
    uv_script.chmod(0o755)
    subprocess.run(["sh", "-c", fragment], env={"PATH": path}, check=True)
    assert said.read_text(encoding="utf-8").splitlines() == [
        f"python -m venv {conan_venv}",
        "pip install --no-cache-dir --quiet conan==2.35.0 ninja",
    ]


def test_install_consumer_serializes_concurrent_calls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Concurrent ``install_consumer`` calls never overlap inside Conan."""
    import threading
    import time

    ws = tmp_path / "ws"
    pkg_dir = ws / "packages" / "app"
    pkg_dir.mkdir(parents=True)
    (pkg_dir / "conanfile.py").write_text(
        "from conan import ConanFile\nclass App(ConanFile):\n"
        '    settings = "os", "compiler", "build_type", "arch"\n',
        encoding="utf-8",
    )
    conan_home = tmp_path / "conan-home"
    monkeypatch.setenv("CONAN_HOME", str(conan_home))
    monkeypatch.setattr(_package, "ensure_profile", lambda *_a, **_k: [])
    monkeypatch.setattr(_package, "_host_settings", lambda *_a, **_k: {})
    monkeypatch.setattr(
        _consumer, "check_rust_staticlib_closure", lambda *_a, **_k: None
    )
    monkeypatch.setattr(_consumer, "_ninja_available", lambda *_a, **_k: False)
    monkeypatch.setattr(_consumer, "conan_tools", lambda *_a, **_k: ("", "", ""))

    state_lock = threading.Lock()
    active = 0
    max_active = 0
    calls = 0

    def _fake_conan(*_a: object, **_k: object) -> SimpleNamespace:
        nonlocal active, max_active, calls
        with state_lock:
            active += 1
            calls += 1
            max_active = max(max_active, active)
        time.sleep(0.05)
        with state_lock:
            active -= 1
        return SimpleNamespace(code=0, stdout="", stderr="")

    monkeypatch.setattr(_package, "_conan", _fake_conan)

    errors: list[BaseException] = []

    def _worker() -> None:
        try:
            _consumer.install_consumer(
                pkg_dir,
                ws,
                generators=(),
                env={"CONAN_HOME": str(conan_home)},
            )
        except BaseException as exc:
            errors.append(exc)

    threads = [threading.Thread(target=_worker) for _ in range(3)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert errors == []
    assert calls == 3
    assert max_active == 1
