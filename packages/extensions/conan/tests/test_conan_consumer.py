"""Tests for shared Conan consumer install, target/CRT validation, and PkgConfigDeps."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

import livery.footman as footman
from extensions_conan_workspace import Said, skip_unless_installed
from livery.extensions.conan import _consumer, _package
from livery.footman import Failed
from livery.workshop._packages import Package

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

    # Corrupt .toolenv/receipts causes _ninja_available to fall back cleanly to PATH.
    bad_receipts = root / ".toolenv" / "receipts"
    bad_receipts.mkdir(parents=True)
    (bad_receipts / "ninja.json").write_text("{corrupt", encoding="utf-8")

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

    # Without conanws.yml, --build=editable is omitted and ninja auto-adds when found.
    (root / "conanws.yml").unlink()
    monkeypatch.setattr(
        "livery.workshop.tool_receipts",
        lambda _r: {
            "ninja": object(),
            "conan": type(
                "R", (), {"paths": [str(conan_bin)], "env": {}, "version": "2.35.0"}
            )(),
        },
    )
    settings_2 = _consumer.install_consumer(
        pkg_dir,
        root,
        generators=("CMakeDeps",),
        output_dir=None,
        env={"CONAN_HOME": str(conan_home), "PATH": str(conan_bin)},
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

    receipts_dir = root / ".toolenv" / "receipts"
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
