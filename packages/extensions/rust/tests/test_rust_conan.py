"""Phase 7 tests: Rust calling C and C++ through Conan (PkgConfigDeps + pkgconf)."""

from __future__ import annotations

import contextlib
import json
import os
import shutil
import stat
import subprocess
import sys
import time
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace

import pytest

import livery.extensions.conan as conan
import livery.extensions.cpp as cpp
import livery.extensions.rust as rust
import livery.footman as footman
from extensions_rust_host import (
    _bind_rust_sdk_host as _bind_rust_sdk_host,
)
from extensions_rust_host import (
    run_step,
)
from livery.extensions.conan import _package as conan_pkg
from livery.extensions.rust import _conan, _steps, _toolchain
from livery.footman import Failed
from livery.toolroom import Record, Store, StoreError, resolve
from livery.workshop import (
    PhaseContext,
    discover_packages,
)
from livery.workshop import _steps as registry
from livery.workshop._packages import graph_problems
from livery.workshop._shipped_files import deliver
from livery.workshop._templates import render_member
from livery.workshop_sdk import Package

REPO_ROOT = Path(__file__).resolve().parents[4]


@pytest.fixture(autouse=True)
def _bind_sdk_host(tmp_path: Path) -> Iterator[None]:
    """Bind ``WorkshopSdkHost`` around direct ``conan`` and ``cmake`` test calls."""
    from livery.workshop._sdk_host import bind_workshop_host

    with bind_workshop_host(tmp_path):
        yield


@pytest.fixture
def registered() -> Iterator[None]:
    """Mount ``rust`` and ``cmake`` declared steps and restore afterward."""
    from livery.workshop._extensions import declaration, register_declared

    state = registry.snapshot()
    for ext in ("rust", "cmake"):
        found = declaration(ext)
        assert found is not None
        register_declared(ext, found.additions)
    try:
        yield
    finally:
        registry.restore(state)


BUILD_RS_PKGCONF = """\
use std::env;
use std::process::Command;

fn main() {
    println!("cargo:rerun-if-changed=build.rs");
    println!("cargo:rerun-if-changed=conanfile.py");
    let pkg_config = env::var("PKG_CONFIG").expect("PKG_CONFIG must be set");
    let out = Command::new(&pkg_config)
        .args(["--libs", "demo-geometry"])
        .output()
        .expect("failed to invoke pkgconf");
    assert!(
        out.status.success(),
        "pkgconf failed: {}",
        String::from_utf8_lossy(&out.stderr)
    );
    let flags = String::from_utf8(out.stdout).expect("utf-8 pkgconf output");
    let mut expect_dir = false;
    let mut expect_lib = false;
    for tok in flags.split_whitespace() {
        if expect_dir {
            println!("cargo:rustc-link-search=native={tok}");
            expect_dir = false;
        } else if expect_lib {
            println!("cargo:rustc-link-lib={tok}");
            expect_lib = false;
        } else if tok == "-L" {
            expect_dir = true;
        } else if tok == "-l" {
            expect_lib = true;
        } else if let Some(path) = tok.strip_prefix("-L") {
            println!("cargo:rustc-link-search=native={path}");
        } else if let Some(lib) = tok.strip_prefix("-l") {
            println!("cargo:rustc-link-lib={lib}");
        }
    }
}
"""


def _write_receipt(
    root: Path,
    tool: str,
    version: str,
    *,
    host: str,
    kind: str,
    mode: str,
    tool_dir: Path | str,
    paths: list[str],
    digest: str = "sha256:" + "0" * 64,
    entry_points: list[str] | None = None,
) -> None:
    from livery.toolroom import Env, ToolReceipt

    env = Env.for_project(root)
    current = env.receipts()
    current[tool] = ToolReceipt(
        tool=tool,
        version=version,
        host=host,
        kind=kind,
        mode=mode,
        digest=digest,
        tool_dir=str(tool_dir),
        paths=tuple(paths),
        env={},
        entry_points=tuple(entry_points or [tool]),
        source="store",
        answered="",
        stamp=None,
    )
    env.write_receipts(current, host=host)


def _try_provision_tool(
    root: Path,
    name: str,
    version: str,
    *,
    store: Store,
) -> bool:
    record = Record.load(
        REPO_ROOT / "packages" / "toolroom-registry" / "records" / f"{name}.jsonl"
    )
    deployment = (
        resolve(record, version, store.host) if record.kind == "download" else None
    )
    try:
        ensured = store.supply(name, record.kind, version, deployment)
    except (StoreError, OSError):
        return False
    _write_receipt(
        root,
        name,
        version,
        host=store.host,
        kind=record.kind,
        mode="path",
        tool_dir=ensured.tool_dir,
        paths=[str(p) for p in ensured.paths],
        digest=str(deployment.digest()) if deployment is not None else "",
        entry_points=list(deployment.entry_points)
        if deployment is not None
        else [name],
    )
    return True


def _setup_consumer_workspace(tmp_path: Path) -> tuple[Path, Package]:
    root = tmp_path / "ws"
    root.mkdir()
    (root / "workshop.toml").write_text(
        '[workspace]\nname = "acme"\nnamespace = "acme"\n'
        'extensions = ["cmake", "conan", "rust"]\n',
        encoding="utf-8",
    )
    # Conan C++ library package (names a reference)
    geom_dir = root / "packages" / "geometry"
    geom_dir.mkdir(parents=True)
    (geom_dir / "workshop.toml").write_text(
        "",
        encoding="utf-8",
    )
    (geom_dir / "conanfile.py").write_text(
        'name = "acme-geometry"\nversion = "0.1.0"\n', encoding="utf-8"
    )
    # Rust + Conan consumer crate (no name/version in conanfile.py)
    crate_dir = root / "packages" / "bridge-rs"
    (crate_dir / "src").mkdir(parents=True)
    (crate_dir / "workshop.toml").write_text(
        '[[depends]]\npath = "packages/geometry"\nkind = "build"\nfloor = "0.1.0"\n',
        encoding="utf-8",
    )
    (crate_dir / "Cargo.toml").write_text(
        '[package]\nname = "bridge-rs"\nversion = "0.1.0"\nedition = "2024"\n',
        encoding="utf-8",
    )
    (crate_dir / "src" / "lib.rs").write_text("pub fn ok() {}\n", encoding="utf-8")
    (crate_dir / "conanfile.py").write_text(
        'requires = ("acme-geometry/[^0.1.0]",)\n', encoding="utf-8"
    )
    # Empty Rust+Conan package (no conanfile.py) and Rust+Conan package with reference
    plain_dir = root / "packages" / "plain-rs"
    plain_dir.mkdir(parents=True)
    (plain_dir / "workshop.toml").write_text("", encoding="utf-8")
    no_recipe_dir = root / "packages" / "no-recipe-rs"
    no_recipe_dir.mkdir(parents=True)
    (no_recipe_dir / "workshop.toml").write_text("", encoding="utf-8")
    c_lib_dir = root / "packages" / "c-lib-rs"
    c_lib_dir.mkdir(parents=True)
    (c_lib_dir / "workshop.toml").write_text("", encoding="utf-8")
    (c_lib_dir / "conanfile.py").write_text(
        'name = "c-lib-rs"\nversion = "0.1.0"\n'
        'requires = ("acme-geometry/[^0.1.0]",)\n',
        encoding="utf-8",
    )
    empty_req_dir = root / "packages" / "empty-req-rs"
    empty_req_dir.mkdir(parents=True)
    (empty_req_dir / "workshop.toml").write_text("", encoding="utf-8")
    (empty_req_dir / "conanfile.py").write_text("requires = ()\n", encoding="utf-8")

    (pkg,) = [p for p in discover_packages(root) if p.name == "bridge-rs"]
    return root, pkg


# --- Refusals & unit tests first ----------------------------------------------


def test_resolve_pkgconf_receipt_modes_and_undeployed_refusal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``resolve_pkgconf`` checks receipt paths, tool_dir, link, PATH, or refuses."""
    root = tmp_path / "ws"
    root.mkdir()
    monkeypatch.setattr(_conan, "_on_windows", lambda: False)
    monkeypatch.setattr("shutil.which", lambda _name: None)

    # Missing completely refuses via undeployed("pkgconf").
    with pytest.raises(Failed, match="pkgconf is not on PATH"):
        _conan.resolve_pkgconf(root)

    # Corrupt state.cbor falls back to PATH / undeployed.
    from livery.toolroom import Env

    env = Env.for_project(root)
    env.state_path.parent.mkdir(parents=True, exist_ok=True)
    env.state_path.write_bytes(b"\xff\xff\xff")
    with pytest.raises(Failed, match="pkgconf is not on PATH"):
        _conan.resolve_pkgconf(root)

    # Clear corrupt state before writing valid receipts.
    env.clear_receipts()

    # Mode "link" resolves .toolroom/bin/pkgconf.
    link_bin = root / ".toolroom" / "bin" / "pkgconf"
    link_bin.parent.mkdir(parents=True)
    link_bin.write_text("", encoding="utf-8")
    _write_receipt(
        root,
        "pkgconf",
        "3.0.7.post0",
        host="linux-x64",
        kind="pypi",
        mode="link",
        tool_dir="",
        paths=[],
    )
    assert Path(_conan.resolve_pkgconf(root)) == link_bin.resolve()

    # Receipt tool_dir / bin resolves when paths is empty.
    tool_dir = tmp_path / "tool-pkgconf"
    (tool_dir / "bin").mkdir(parents=True)
    tool_bin = tool_dir / "bin" / "pkgconf"
    tool_bin.write_text("", encoding="utf-8")
    _write_receipt(
        root,
        "pkgconf",
        "3.0.7.post0",
        host="linux-x64",
        kind="pypi",
        mode="path",
        tool_dir=tool_dir,
        paths=[],
    )
    assert Path(_conan.resolve_pkgconf(root)) == tool_bin.resolve()

    # Receipt paths resolves Windows pkgconf.exe.
    monkeypatch.setattr(sys, "platform", "win32")
    win_dir = tmp_path / "win-pkgconf"
    win_dir.mkdir()
    win_exe = win_dir / "pkgconf.exe"
    win_exe.write_text("", encoding="utf-8")
    _write_receipt(
        root,
        "pkgconf",
        "3.0.7.post0",
        host="windows-x64",
        kind="pypi",
        mode="path",
        tool_dir=win_dir,
        paths=[str(win_dir)],
    )
    assert Path(_conan.resolve_pkgconf(root)) == win_exe.resolve()

    # Receipt with non-empty paths lacking pkgconf refuses (no PATH fallback).
    empty_dir = tmp_path / "empty-pkgconf"
    empty_dir.mkdir()
    _write_receipt(
        root,
        "pkgconf",
        "3.0.7.post0",
        host="windows-x64",
        kind="pypi",
        mode="path",
        tool_dir=empty_dir,
        paths=[str(empty_dir)],
    )
    monkeypatch.setattr("shutil.which", lambda _name: str(win_exe))
    with pytest.raises(Failed, match="pkgconf is not on PATH"):
        _conan.resolve_pkgconf(root)

    # Missing receipt also refuses (no PATH fallback).
    env.clear_receipts()
    with pytest.raises(Failed, match="pkgconf is not on PATH"):
        _conan.resolve_pkgconf(root)


def test_target_triple_rustflags_and_pc_stdlib_augmentation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cover target discovery, ``.cargo/config.toml`` rustflags, and ``.pc`` edits."""
    root = tmp_path / "ws"
    root.mkdir()
    monkeypatch.setattr(_toolchain, "_cpp_toolchain_env", lambda: {"PATH": ""})

    # Explicit CARGO_BUILD_TARGET wins immediately.
    assert (
        _conan._target_triple(root, {"CARGO_BUILD_TARGET": "x86_64-pc-windows-msvc"})
        == "x86_64-pc-windows-msvc"
    )

    # Receipt host triple is second priority.
    receipt_path = root / rust.RECEIPT_REL
    receipt_path.parent.mkdir(parents=True)
    receipt_path.write_text(
        json.dumps(
            {
                "version": "1.100.1",
                "host": "aarch64-apple-darwin",
                "rustc": "/bin/rustc",
                "cargo": "/bin/cargo",
                "linker": "cc",
            }
        ),
        encoding="utf-8",
    )
    assert _conan._target_triple(root, {}) == "aarch64-apple-darwin"

    # Fallback to rustc -vV when no receipt exists.
    receipt_path.unlink()
    monkeypatch.setattr(
        _toolchain, "resolve_rust_tool", lambda _r, _b: Path("/bin/rustc")
    )
    monkeypatch.setattr(
        footman,
        "run",
        lambda *_a, **_k: SimpleNamespace(code=1, stdout="", stderr="rustc failed"),
    )
    with pytest.raises(Failed, match="rustc -vV exited with code 1"):
        _conan._target_triple(root, {})

    monkeypatch.setattr(
        footman,
        "run",
        lambda *_a, **_k: SimpleNamespace(
            code=0,
            stdout="rustc 1.100.1\nrelease: 1.100.1\nhost: x86_64-unknown-linux-gnu\n",
            stderr="",
        ),
    )
    assert _conan._target_triple(root, {}) == "x86_64-unknown-linux-gnu"

    # _effective_rustflags merges .cargo/config.toml (build + target) and env vars.
    assert _conan._flags_value(123) == ""
    (root / ".cargo").mkdir()
    (root / ".cargo" / "config.toml").write_text("[corrupt", encoding="utf-8")
    assert _conan._effective_rustflags(root, {}, "") == ""
    (root / ".cargo" / "config.toml").write_text(
        'build = "bad"\n[target]\n', encoding="utf-8"
    )
    assert _conan._effective_rustflags(root, {}, "x86_64-pc-windows-msvc") == ""
    (root / ".cargo" / "config.toml").write_text(
        '[build]\nrustflags = ["-C", "opt-level=2"]\n'
        '[target."x86_64-pc-windows-msvc"]\n'
        'rustflags = "-C target-feature=+crt-static"\n',
        encoding="utf-8",
    )
    merged = _conan._effective_rustflags(
        root,
        {
            "RUSTFLAGS": "-C debuginfo=1",
            "CARGO_TARGET_X86_64_PC_WINDOWS_MSVC_RUSTFLAGS": "-C strip=none",
        },
        "x86_64-pc-windows-msvc",
    )
    assert "-C opt-level=2" in merged
    assert "+crt-static" in merged
    assert "-C debuginfo=1" in merged
    assert "-C strip=none" in merged

    # _augment_pc_stdlib appends -lc++ / -lstdc++ idempotently only to Libs: with -l.
    out_dir = tmp_path / "pc"
    out_dir.mkdir()
    pc = out_dir / "acme-geometry.pc"
    pc.write_text(
        "Name: acme-geometry\nLibs: -L/lib -lgeometry\nCflags: -I/inc\n",
        encoding="utf-8",
    )
    header_pc = out_dir / "acme-header.pc"
    header_pc.write_text("Name: acme-header\nCflags: -I/inc\n", encoding="utf-8")

    _conan._augment_pc_stdlib(out_dir, "")
    assert "-lc++" not in pc.read_text("utf-8")
    _conan._augment_pc_stdlib(out_dir, "c++")
    assert "Libs: -L/lib -lgeometry -lc++\n" in pc.read_text("utf-8")
    assert header_pc.read_text("utf-8").split("\n", 1)[1] == "Cflags: -I/inc\n"
    # Idempotent re-run does not duplicate -lc++.
    _conan._augment_pc_stdlib(out_dir, "c++")
    assert pc.read_text("utf-8").count("-lc++") == 1


def test_conan_profile_crt_mismatch_and_missing_pc_refuse_by_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``rust_env`` refuses Conan os/arch/CRT mismatches and missing ``.pc`` files."""
    assert _conan.conan_consumer_packages(tmp_path / "empty") == ()

    root, _pkg = _setup_consumer_workspace(tmp_path)
    assert [p.name for p in _conan.conan_consumer_packages(root)] == ["bridge-rs"]

    # Mock cpp toolchain, rust receipt, pkgconf receipt, and conan subprocesses.
    monkeypatch.setattr(
        _toolchain, "_cpp_toolchain_env", lambda: {**os.environ, "PATH": ""}
    )
    pkgconf_dir = tmp_path / "pkgconf-bin"
    pkgconf_dir.mkdir()
    pkgconf_name = "pkgconf.exe" if os.name == "nt" else "pkgconf"
    (pkgconf_dir / pkgconf_name).write_text("", encoding="utf-8")
    _write_receipt(
        root,
        "pkgconf",
        "3.0.7.post0",
        host="windows-x64",
        kind="pypi",
        mode="path",
        tool_dir=pkgconf_dir,
        paths=[str(pkgconf_dir)],
    )
    conan_bin = tmp_path / "conan-bin"
    conan_bin.mkdir()
    _write_receipt(
        root,
        "conan",
        "2.35.0",
        host="windows-x64",
        kind="download",
        mode="path",
        tool_dir=conan_bin,
        paths=[str(conan_bin)],
    )
    monkeypatch.setenv("CONAN_HOME", str(tmp_path / "conan-home"))
    monkeypatch.setenv("CARGO_BUILD_TARGET", "x86_64-pc-windows-msvc")
    monkeypatch.setattr(conan_pkg, "ensure_profile", lambda cwd, env=None: [])

    # 1. Windows CRT mismatch: Conan compiler.runtime=static vs dynamic Rust CRT.
    monkeypatch.setattr(
        conan_pkg,
        "_host_settings",
        lambda cwd, env=None: {
            "os": "Windows",
            "arch": "x86_64",
            "compiler": "msvc",
            "compiler.runtime": "static",
        },
    )
    with pytest.raises(Failed) as caught_crt:
        rust.rust_env(root)
    assert "compiler.runtime=static" in str(caught_crt.value)
    assert "x86_64-pc-windows-msvc" in str(caught_crt.value)
    assert "dynamic" in str(caught_crt.value)

    # 2. Windows CRT mismatch: Conan compiler.runtime=dynamic vs +crt-static Rust CRT.
    monkeypatch.setenv("RUSTFLAGS", "-C target-feature=+crt-static")
    monkeypatch.setattr(
        conan_pkg,
        "_host_settings",
        lambda cwd, env=None: {
            "os": "Windows",
            "arch": "x86_64",
            "compiler": "msvc",
            "compiler.runtime": "dynamic",
        },
    )
    with pytest.raises(Failed) as caught_crt_static:
        rust.rust_env(root)
    assert "compiler.runtime=dynamic" in str(caught_crt_static.value)
    assert "+crt-static" in str(caught_crt_static.value)

    # 3. Missing .pc file after conan install refuses naming the requirement.
    monkeypatch.delenv("RUSTFLAGS", raising=False)
    monkeypatch.setattr(
        conan_pkg,
        "_host_settings",
        lambda cwd, env=None: {
            "os": "Windows",
            "arch": "x86_64",
            "compiler": "msvc",
            "compiler.runtime": "dynamic",
        },
    )
    monkeypatch.setattr(
        conan_pkg,
        "_conan",
        lambda *_a, **_k: SimpleNamespace(code=0, stdout="", stderr=""),
    )
    with pytest.raises(Failed, match="acme-geometry"):
        rust.rust_env(root)

    # 4. Successful install sets PKG_CONFIG, PKG_CONFIG_PATH, WORKSHOP_CXX_STDLIB.
    monkeypatch.setenv("CARGO_BUILD_TARGET", "aarch64-apple-darwin")
    monkeypatch.setenv("PKG_CONFIG_PATH", "/existing/pc")
    monkeypatch.setattr(
        conan_pkg,
        "_host_settings",
        lambda cwd, env=None: {
            "os": "Macos",
            "arch": "armv8",
            "compiler": "apple-clang",
            "compiler.libcxx": "libc++",
        },
    )

    def emit_pc(
        cwd: Path, *args: str, env: dict[str, str] | None = None
    ) -> SimpleNamespace:
        del cwd, env
        out = Path(args[args.index("--output-folder") + 1])
        (out / "acme-geometry.pc").write_text(
            "Name: acme-geometry\nLibs: -L/lib -lgeometry\n", encoding="utf-8"
        )
        return SimpleNamespace(code=0, stdout="", stderr="")

    monkeypatch.setattr(conan_pkg, "_conan", emit_pc)
    built_env = rust.rust_env(root)
    expected_out = (
        root / ".workshop" / ".cache" / "conan" / "pkgconf" / "packages" / "bridge-rs"
    )
    assert Path(built_env["PKG_CONFIG"]) == (pkgconf_dir / pkgconf_name).resolve()
    assert built_env["PKG_CONFIG_PATH"].split(os.pathsep) == [
        str(expected_out),
        "/existing/pc",
    ]
    assert built_env["WORKSHOP_CXX_STDLIB"] == "c++"
    assert "-lc++" in (expected_out / "acme-geometry.pc").read_text("utf-8")

    # 5. Windows MSVC leaves .pc unmodified and sets WORKSHOP_CXX_STDLIB="".
    monkeypatch.setenv("CARGO_BUILD_TARGET", "x86_64-pc-windows-msvc")
    monkeypatch.setattr(
        conan_pkg,
        "_host_settings",
        lambda cwd, env=None: {
            "os": "Windows",
            "arch": "x86_64",
            "compiler": "msvc",
            "compiler.runtime": "dynamic",
        },
    )
    win_env = rust.rust_env(root)
    assert win_env["WORKSHOP_CXX_STDLIB"] == ""
    assert "-lc++" not in (expected_out / "acme-geometry.pc").read_text("utf-8")

    # 6. Cache hit skips conan install; removing .pc invalidates and reinstalls.
    conan_calls = 0

    def counting_emit_pc(
        cwd: Path, *args: str, env: dict[str, str] | None = None
    ) -> SimpleNamespace:
        nonlocal conan_calls
        conan_calls += 1
        return emit_pc(cwd, *args, env=env)

    monkeypatch.setattr(conan_pkg, "_conan", counting_emit_pc)
    _ = rust.rust_env(root)
    assert conan_calls == 0
    (expected_out / "acme-geometry.pc").unlink()
    _ = rust.rust_env(root)
    assert conan_calls == 1
    assert (expected_out / "acme-geometry.pc").is_file()


# --- Live end-to-end Rust <-> C++ through Conan (Acceptance Item 2) -----------


def test_live_rust_library_calls_cpp_package_stdlib_function_via_conan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, registered: None
) -> None:
    """Live proof: ``rust-library`` links and calls ``cpp-package`` via Conan."""
    from livery.workshop.testing import materialise_test_env

    root = tmp_path / "demo"
    root.mkdir()
    (root / "workshop.toml").write_text(
        '[forge]\nkind = "github"\nowner = "acme"\n\n'
        '[workspace]\nname = "demo"\nnamespace = "demo"\n'
        'authors = [{ name = "Acme", email = "dev@acme.invalid" }]\n'
        'extensions = ["cmake", "conan", "rust"]\n',
        encoding="utf-8",
    )
    try:
        materialise_test_env(
            root,
            REPO_ROOT,
            ("cmake", "ninja", "conan", "rust", "pkgconf"),
            offline=True,
        )
    except Failed as exc:
        pytest.skip(f"toolroom store unavailable offline: {exc}")

    monkeypatch.setenv("CARGO_HOME", str(tmp_path / "cargo-home"))
    monkeypatch.setenv("CONAN_HOME", str(tmp_path / "conan-home"))

    # Scaffold cpp-package and rust-library in the workspace.
    render_member(root, "geometry", "cpp-package")
    render_member(root, "bridge-rs", "rust-library")

    # Add a C++ function using std::string + extern "C" to exercise stdlib linkage.
    geom_dir = root / "packages" / "geometry"
    (geom_dir / "src" / "geometry.hpp").write_text(
        "#pragma once\n"
        "#include <cstddef>\n\n"
        "namespace geometry {\n"
        "const char* version();\n"
        "std::size_t label_length(const char* prefix);\n"
        "} // namespace geometry\n\n"
        'extern "C" {\n'
        "const char* geometry_version();\n"
        "std::size_t geometry_label_length(const char* prefix);\n"
        "}\n",
        encoding="utf-8",
    )
    (geom_dir / "src" / "geometry.cpp").write_text(
        '#include "geometry.hpp"\n'
        "#include <string>\n\n"
        "namespace geometry {\n"
        'const char* version() { return "0.1.0"; }\n'
        "std::size_t label_length(const char* prefix) {\n"
        '    std::string text = std::string(prefix ? prefix : "") + ":" + version();\n'
        "    return text.size();\n"
        "}\n"
        "} // namespace geometry\n\n"
        'extern "C" {\n'
        "const char* geometry_version() { return geometry::version(); }\n"
        "std::size_t geometry_label_length(const char* prefix) {\n"
        "    return geometry::label_length(prefix);\n"
        "}\n"
        "}\n",
        encoding="utf-8",
    )
    (geom_dir / "tests" / "test_geometry.cpp").write_text(
        '#include "geometry.hpp"\n'
        "#include <cassert>\n"
        "#include <cstring>\n\n"
        "int main() {\n"
        '    assert(std::strcmp(geometry_version(), "0.1.0") == 0);\n'
        '    assert(geometry_label_length("rust") == 10);\n'
        "    return 0;\n"
        "}\n",
        encoding="utf-8",
    )

    # Wire packages/bridge-rs through _lifecycle.declare_requirement so Conan creates
    # a valid consumer conanfile.py and discovery derives ("conan", "rust").
    from livery.workshop import _lifecycle

    bridge_dir = root / "packages" / "bridge-rs"
    pkgs = {p.path: p for p in discover_packages(root)}
    assert _lifecycle.declare_requirement(
        pkgs["packages/bridge-rs"], pkgs["packages/geometry"], "0.1.0"
    ) == ["conanfile.py"]
    assert "class ConsumerConan(ConanFile):" in (bridge_dir / "conanfile.py").read_text(
        encoding="utf-8"
    )
    pkgs = {p.path: p for p in discover_packages(root)}
    bridge_pkg = pkgs["packages/bridge-rs"]
    assert bridge_pkg.extensions == ("conan", "rust")
    assert graph_problems(root, discover_packages(root)) == []

    (bridge_dir / "build.rs").write_text(BUILD_RS_PKGCONF, encoding="utf-8")
    (bridge_dir / "src" / "lib.rs").write_text(
        "use std::ffi::{CStr, CString, c_char};\n\n"
        'unsafe extern "C" {\n'
        "    fn geometry_version() -> *const c_char;\n"
        "    fn geometry_label_length(prefix: *const c_char) -> usize;\n"
        "}\n\n"
        "/// Return the C++ library version via Conan FFI.\n"
        "pub fn cpp_version() -> String {\n"
        "    let ptr = unsafe { geometry_version() };\n"
        "    unsafe { CStr::from_ptr(ptr) }.to_string_lossy().into_owned()\n"
        "}\n\n"
        "/// Return the formatted label length computed with `std::string`.\n"
        "pub fn cpp_label_length(prefix: &str) -> usize {\n"
        '    let c_prefix = CString::new(prefix).expect("interior nul");\n'
        "    unsafe { geometry_label_length(c_prefix.as_ptr()) }\n"
        "}\n\n"
        "#[cfg(test)]\n"
        "mod tests {\n"
        "    use super::*;\n\n"
        "    #[test]\n"
        "    fn calls_cpp_library_through_conan() {\n"
        '        assert_eq!(cpp_version(), "0.1.0");\n'
        '        assert_eq!(cpp_label_length("rust"), 10);\n'
        "    }\n"
        "}\n",
        encoding="utf-8",
    )

    # Render root Cargo.toml, .cargo/config.toml, and conanws.yml.
    deliver(root)
    assert "packages/geometry" in (root / conan.WORKSPACE_FILE).read_text("utf-8")
    assert "packages/bridge-rs" not in (root / conan.WORKSPACE_FILE).read_text("utf-8")

    # Sync Rust toolchain receipt and Cargo.lock, then build and test via rust_env!
    rust.ensure_toolchain_receipt(root)
    rust.write_cargo_lock(root, offline=True)

    run_step(
        PhaseContext(root=root, packages=(bridge_pkg,), package=bridge_pkg),
        _steps.build_cargo,
    )
    run_step(PhaseContext(root=root, packages=(bridge_pkg,)), _steps.lint_rustdoc)

    built_env = rust.rust_env(root)
    pc_dir = (
        root / ".workshop" / ".cache" / "conan" / "pkgconf" / "packages" / "bridge-rs"
    )
    assert (pc_dir / "demo-geometry.pc").is_file()
    assert Path(built_env["PKG_CONFIG"]).exists()
    assert str(pc_dir) in built_env["PKG_CONFIG_PATH"].split(os.pathsep)
    assert built_env["WORKSHOP_CXX_STDLIB"] == cpp.cxx_stdlib()

    cargo = rust.resolve_rust_tool(root, "cargo")
    test_res = subprocess.run(
        [str(cargo), "test", "--locked", "-p", "demo-bridge-rs"],
        cwd=root,
        env=built_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert test_res.returncode == 0, test_res.stdout + test_res.stderr
    assert "calls_cpp_library_through_conan ... ok" in test_res.stdout


# --- Phase 8: rust-c-library preset, Conan packaging, & dual-staticlib refusal ---


def _setup_offline_cbindgen_vendor(cargo_home: Path, tmp_path: Path) -> None:
    """Provide an offline vendored ``cbindgen`` crate in *cargo_home* for tests."""
    vendor_dir = tmp_path / "cargo-vendor" / "cbindgen-0.28.0"
    (vendor_dir / "src").mkdir(parents=True)
    (vendor_dir / "Cargo.toml").write_text(
        '[package]\nname = "cbindgen"\nversion = "0.28.0"\nedition = "2021"\n',
        encoding="utf-8",
    )
    (vendor_dir / "src" / "lib.rs").write_text(
        "use std::fs;\n"
        "use std::path::{Path, PathBuf};\n\n"
        "pub struct Config { pub include_guard: String }\n"
        "impl Config {\n"
        "    pub fn from_file(path: impl AsRef<Path>) -> Result<Self, String> {\n"
        "        let text = fs::read_to_string(path).map_err(|e| e.to_string())?;\n"
        "        let guard = text.lines()\n"
        '            .find(|l| l.trim_start().starts_with("include_guard"))\n'
        "            .and_then(|l| l.split('=').nth(1))\n"
        "            .map(|v| v.trim().trim_matches('\"').to_string())\n"
        '            .unwrap_or_else(|| "CBINDGEN_H".to_string());\n'
        "        Ok(Self { include_guard: guard })\n"
        "    }\n"
        "}\n\n"
        "pub struct Bindings { header: String }\n"
        "impl Bindings {\n"
        "    pub fn write_to_file(&self, path: impl AsRef<Path>) -> bool {\n"
        "        fs::write(path, &self.header).is_ok()\n"
        "    }\n"
        "}\n\n"
        "pub struct Builder { crate_dir: Option<PathBuf>, config: Option<Config> }\n"
        "impl Builder {\n"
        "    pub fn new() -> Self { Self { crate_dir: None, config: None } }\n"
        "    pub fn with_crate(mut self, dir: impl AsRef<Path>) -> Self {\n"
        "        self.crate_dir = Some(dir.as_ref().to_path_buf()); self\n"
        "    }\n"
        "    pub fn with_config(mut self, cfg: Config) -> Self {\n"
        "        self.config = Some(cfg); self\n"
        "    }\n"
        "    pub fn generate(self) -> Result<Bindings, String> {\n"
        '        let dir = self.crate_dir.ok_or("missing crate")?;\n'
        '        let src = fs::read_to_string(dir.join("src").join("lib.rs"))\n'
        "            .map_err(|e| e.to_string())?;\n"
        "        let guard = self.config\n"
        "            .map(|c| c.include_guard)\n"
        '            .unwrap_or_else(|| "H".into());\n'
        "        let mut decls = String::new();\n"
        "        for line in src.lines() {\n"
        "            let t = line.trim();\n"
        '            let is_c_fn = t.starts_with("pub unsafe extern \\"C\\" fn ")\n'
        '                || t.starts_with("pub extern \\"C\\" fn ");\n'
        "            if is_c_fn {\n"
        '                let after_fn = t.split("fn ").nth(1).unwrap_or("");\n'
        "                let name = after_fn.split('(').next()\n"
        '                    .unwrap_or("").trim();\n'
        "                if !name.is_empty() {\n"
        "                    decls.push_str(&format!(\n"
        '                        "int32_t {name}(int32_t a, int32_t b, "\n'
        "                    ));\n"
        '                    decls.push_str("int32_t *out);\\n");\n'
        "                }\n"
        "            }\n"
        "        }\n"
        "        let header = format!(\n"
        '            "#ifndef {guard}\\n#define {guard}\\n#include <stdint.h>\\n'
        '#ifdef __cplusplus\\nextern \\"C\\" {{\\n#endif\\n'
        '{decls}#ifdef __cplusplus\\n}}\\n#endif\\n#endif\\n"\n'
        "        );\n"
        "        Ok(Bindings { header })\n"
        "    }\n"
        "}\n",
        encoding="utf-8",
    )
    (vendor_dir / ".cargo-checksum.json").write_text('{"files":{}}', encoding="utf-8")
    cargo_home.mkdir(parents=True, exist_ok=True)
    (cargo_home / "config.toml").write_text(
        '[source.crates-io]\nreplace-with = "test-vendor"\n\n'
        "[source.test-vendor]\n"
        f'directory = "{(tmp_path / "cargo-vendor").as_posix()}"\n',
        encoding="utf-8",
    )


def test_rust_c_library_scaffolds_and_stamps_harmoniously(
    tmp_path: Path,
) -> None:
    """``rust-c-library`` scaffolds and harmonizes ``rust`` + ``conan`` stamp."""
    from livery.workshop import _lifecycle
    from livery.workshop._queries import (
        CURRENT_VERSION,
        DISTRIBUTIONS,
        VERSION_FILES,
        answer,
    )

    root = tmp_path / "ws"
    root.mkdir()
    (root / "workshop.toml").write_text(
        '[forge]\nkind = "github"\nowner = "acme"\n\n'
        '[workspace]\nname = "demo"\nnamespace = "demo"\n'
        'authors = [{ name = "Acme", email = "dev@acme.invalid" }]\n'
        'extensions = ["cmake", "conan", "rust"]\n',
        encoding="utf-8",
    )

    render_member(root, "core-rs", "rust-library")
    render_member(root, "ffi-rs", "rust-c-library")
    render_member(root, "bridge-rs", "rust-library")

    ffi_dir = root / "packages" / "ffi-rs"
    assert (ffi_dir / "Cargo.toml").is_file()
    assert (ffi_dir / "cbindgen.toml").is_file()
    assert (ffi_dir / "build.rs").is_file()
    assert (ffi_dir / "src" / "lib.rs").is_file()
    assert (ffi_dir / "src" / "tests.rs").is_file()
    assert (ffi_dir / "conanfile.py").is_file()
    assert (ffi_dir / ".gitignore").read_text("utf-8") == "build/\ninclude/\n"

    cargo_text = (ffi_dir / "Cargo.toml").read_text("utf-8")
    assert 'edition = "2024"' in cargo_text
    assert "publish = false" in cargo_text
    assert "[lib]" in cargo_text
    assert "crate-type" not in cargo_text
    assert "cbindgen" in cargo_text

    cbindgen_text = (ffi_dir / "cbindgen.toml").read_text("utf-8")
    assert 'language = "C"' in cbindgen_text
    assert "cpp_compat = true" in cbindgen_text
    assert 'include_guard = "DEMO_FFI_RS_H"' in cbindgen_text

    lib_text = (ffi_dir / "src" / "lib.rs").read_text("utf-8")
    assert "#[unsafe(no_mangle)]" in lib_text
    assert "catch_unwind" in lib_text
    assert "demo_ffi_rs_checked_add" in lib_text
    assert "mod tests;" in lib_text

    recipe_text = (ffi_dir / "conanfile.py").read_text("utf-8")
    assert 'name = "demo-ffi-rs"' in recipe_text
    assert 'default_options: ClassVar = {"shared": False}' in recipe_text
    assert (
        "CMakeToolchain" not in recipe_text
    )  # Not overwritten by conan's CMake template!
    over = [line for line in recipe_text.splitlines() if len(line) > 88]
    assert over == [], over

    # Wire ffi-rs -> core-rs and bridge-rs (rust+conan consumer) -> ffi-rs.
    (ffi_dir / "workshop.toml").write_text(
        '\n[[depends]]\npath = "packages/core-rs"\nkind = "runtime"\nfloor = "0.1.0"\n',
        encoding="utf-8",
    )
    bridge_dir = root / "packages" / "bridge-rs"
    (bridge_dir / "workshop.toml").write_text(
        '\n[[depends]]\npath = "packages/ffi-rs"\nkind = "build"\nfloor = "0.1.0"\n',
        encoding="utf-8",
    )
    # Cover [for.conan] requirement-writers bridge for both Rust and non-Rust siblings.
    render_member(root, "geom-cpp", "cpp-package")
    render_member(root, "pure-consumer-rs", "rust-library")
    pkgs = {p.path: p for p in discover_packages(root)}
    ffi_pkg = pkgs["packages/ffi-rs"]
    core_pkg = pkgs["packages/core-rs"]
    bridge_pkg = pkgs["packages/bridge-rs"]

    assert _lifecycle.declare_requirement(ffi_pkg, core_pkg, "0.1.0") == ["Cargo.toml"]
    assert _lifecycle.declare_requirement(
        pkgs["packages/pure-consumer-rs"], pkgs["packages/geom-cpp"], "0.1.0"
    ) == ["conanfile.py"]
    assert "class ConsumerConan(ConanFile):" in (
        root / "packages" / "pure-consumer-rs" / "conanfile.py"
    ).read_text("utf-8")

    conan_pkg.declare_requirement(bridge_pkg, ffi_pkg, "0.1.0")
    assert "class ConsumerConan(ConanFile):" in (bridge_dir / "conanfile.py").read_text(
        "utf-8"
    )
    pkgs = {p.path: p for p in discover_packages(root)}
    ffi_pkg = pkgs["packages/ffi-rs"]
    core_pkg = pkgs["packages/core-rs"]
    bridge_pkg = pkgs["packages/bridge-rs"]
    assert bridge_pkg.extensions == ("conan", "rust")

    # current-version, version-files, distributions, and stamp stay in harmony.
    assert answer(ffi_pkg, CURRENT_VERSION) == "0.1.0"
    assert set(answer(ffi_pkg, VERSION_FILES)) == {
        ffi_dir / "Cargo.toml",
        ffi_dir / "conanfile.py",
    }
    assert answer(ffi_pkg, DISTRIBUTIONS) == (("conan", "demo-ffi-rs"),)
    assert set(answer(bridge_pkg, VERSION_FILES)) == {
        bridge_dir / "Cargo.toml",
        bridge_dir / "conanfile.py",
    }

    changed_ffi = _lifecycle.stamp(
        ffi_pkg, root, "0.2.0", floors={"packages/core-rs": "0.3.0"}
    )
    assert set(changed_ffi) == {"conanfile.py", "Cargo.toml", "workshop.toml"}
    assert answer(ffi_pkg, CURRENT_VERSION) == "0.2.0"
    assert 'version = "0.3.0"' in (ffi_dir / "Cargo.toml").read_text("utf-8")

    # Consumer recipe with rust + conan stamps cleanly without version failure.
    changed_bridge = _lifecycle.stamp(
        bridge_pkg, root, "0.2.0", floors={"packages/ffi-rs": "0.2.0"}
    )
    assert set(changed_bridge) == {"conanfile.py", "Cargo.toml", "workshop.toml"}
    assert "demo-ffi-rs/[^0.2.0]" in (bridge_dir / "conanfile.py").read_text("utf-8")
    assert answer(bridge_pkg, CURRENT_VERSION) == "0.2.0"

    # Idempotent stamp changes nothing.
    from livery.extensions.rust import _manifest

    assert _manifest.stamp(ffi_pkg, "0.2.0", {"packages/core-rs": "0.3.0"}) == []

    # Cover crates/* without top-level Cargo.toml in crate_names_of.
    multi_dir = root / "packages" / "multi-rs"
    (multi_dir / "crates" / "sub-a").mkdir(parents=True)
    (multi_dir / "crates" / "sub-a" / "Cargo.toml").write_text(
        '[package]\nname = "demo-sub-a"\nversion = "0.1.0"\n', encoding="utf-8"
    )
    multi_pkg = Package(
        multi_dir, "packages/multi-rs", "multi-rs", (), extensions=("rust",)
    )
    assert _manifest.crate_names_of(multi_pkg) == ("demo-sub-a",)


def test_rust_c_library_recipe_native_static_libs_and_package_info(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Exercise ``_parse_native_static_libs`` and ``package_info`` without ``rustc``."""
    import runpy
    import sys
    import types

    for mod_name, attrs in (
        ("conan", {"ConanFile": object}),
        ("conan.errors", {"ConanException": RuntimeError}),
        ("conan.tools", {}),
        ("conan.tools.files", {"copy": lambda *_a, **_k: None}),
    ):
        mod = types.ModuleType(mod_name)
        for k, v in attrs.items():
            setattr(mod, k, v)
        monkeypatch.setitem(sys.modules, mod_name, mod)

    root = tmp_path / "ws"
    root.mkdir()
    (root / "workshop.toml").write_text(
        '[workspace]\nname = "demo"\nnamespace = "demo"\n'
        'extensions = ["conan", "rust"]\n',
        encoding="utf-8",
    )
    render_member(root, "ffi-rs", "rust-c-library")
    recipe_path = root / "packages" / "ffi-rs" / "conanfile.py"
    ns = runpy.run_path(str(recipe_path))
    parse_fn = ns["_parse_native_static_libs"]

    # Linux flags
    assert parse_fn(
        "note: native-static-libs: -lgcc_s -lutil -lrt -lpthread -lm -ldl -lc\n"
    ) == {
        "system_libs": ["gcc_s", "util", "rt", "pthread", "m", "dl", "c"],
        "frameworks": [],
    }
    # macOS frameworks + separate -l arg + ignored -Wl arg
    mac_line = (
        "note: native-static-libs: -framework Security -framework CoreFoundation"
        " -lSystem -l c -Wl,-dead_strip\n"
    )
    assert parse_fn(mac_line) == {
        "system_libs": ["System", "c"],
        "frameworks": ["Security", "CoreFoundation"],
    }
    # Windows MSVC .lib tokens
    assert parse_fn(
        "note: native-static-libs: kernel32.lib advapi32.lib bcrypt.lib\n"
    ) == {
        "system_libs": ["kernel32", "advapi32", "bcrypt"],
        "frameworks": [],
    }

    # Verify persisted native-static-libs.json works with ZERO rustc on PATH.
    conan_cls = next(v for k, v in ns.items() if k.endswith("Conan"))
    fake_pkg = conan_cls()
    fake_pkg.folders = SimpleNamespace(build="build/release")
    fake_pkg.package_folder = str(tmp_path / "pkg")
    fake_pkg.options = SimpleNamespace(shared=False)
    fake_pkg.settings = SimpleNamespace(os="Macos", compiler="apple-clang")
    fake_pkg.cpp_info = SimpleNamespace(
        includedirs=[], libs=[], system_libs=[], frameworks=[]
    )
    (tmp_path / "pkg" / "lib").mkdir(parents=True)
    (tmp_path / "pkg" / "lib" / "native-static-libs.json").write_text(
        json.dumps({"system_libs": ["System", "c"], "frameworks": ["Security"]}),
        encoding="utf-8",
    )
    monkeypatch.setattr("shutil.which", lambda _n: None)
    fake_pkg.package_info()
    assert fake_pkg.cpp_info.libs == ["demo_ffi_rs"]
    assert fake_pkg.cpp_info.includedirs == ["include"]
    assert fake_pkg.cpp_info.system_libs == ["System", "c"]
    assert fake_pkg.cpp_info.frameworks == ["Security"]

    # Windows MSVC shared sets cpp_info.libs = ["demo_ffi_rs.dll"].
    fake_pkg.options.shared = True
    fake_pkg.settings.os = "Windows"
    fake_pkg.settings.compiler = "msvc"
    fake_pkg.cpp_info.system_libs = []
    fake_pkg.cpp_info.frameworks = []
    fake_pkg.package_info()
    assert fake_pkg.cpp_info.libs == ["demo_ffi_rs.dll"]
    assert fake_pkg.cpp_info.system_libs == []


def _rmtree_force(path: Path) -> None:
    """Remove *path* recursively, clearing Windows read-only bits and retrying."""
    for attempt in range(5):
        for entry in [path, *path.rglob("*")]:
            with contextlib.suppress(OSError):
                entry.chmod(entry.stat().st_mode | stat.S_IWRITE)
        try:
            shutil.rmtree(path)
            return
        except PermissionError:
            if attempt == 4:
                raise
            time.sleep(0.2)


def _run_cmake_gate_and_test(
    root: Path, packages: tuple[Package, ...], target: Package
) -> None:
    """Run ``cmake`` gate configure, compile, and ``ctest`` steps via registry."""
    from livery.workshop._steps import steps_by_name

    steps = steps_by_name()
    for step_name in ("build.configure", "build.compile", "test.ctest"):
        steps[step_name].run(
            PhaseContext(
                root=root,
                packages=packages,
                package=target,
                step=step_name,
            )
        )


def test_live_cpp_package_calls_rust_c_library_static_shared_and_registry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, registered: None
) -> None:
    """Live proof: ``cpp-package`` calls ``rust-c-library`` static, shared, pkg."""
    from livery.workshop.testing import materialise_test_env

    root = tmp_path / "demo"
    root.mkdir()
    (root / "workshop.toml").write_text(
        '[forge]\nkind = "github"\nowner = "acme"\n\n'
        '[workspace]\nname = "demo"\nnamespace = "demo"\n'
        'authors = [{ name = "Acme", email = "dev@acme.invalid" }]\n'
        'extensions = ["cmake", "conan", "rust"]\n',
        encoding="utf-8",
    )
    try:
        materialise_test_env(
            root, REPO_ROOT, ("cmake", "ninja", "conan", "rust"), offline=True
        )
    except Failed as exc:
        pytest.skip(f"toolroom store unavailable offline: {exc}")

    cargo_home = tmp_path / "cargo-home"
    conan_home = root / ".workshop" / "conan"
    _setup_offline_cbindgen_vendor(cargo_home, tmp_path)
    monkeypatch.setenv("CARGO_HOME", str(cargo_home))
    monkeypatch.setenv("CONAN_HOME", str(conan_home))

    render_member(root, "ffi-rs", "rust-c-library")
    render_member(root, "extra-rs", "rust-library")
    render_member(root, "app-cpp", "cpp-package")

    app_dir = root / "packages" / "app-cpp"
    (app_dir / "workshop.toml").write_text(
        "",
        encoding="utf-8",
    )
    (app_dir / "src" / "app_cpp.cpp").write_text(
        '#include "demo_ffi_rs.h"\n\n'
        "int app_add(int a, int b, int* out) {\n"
        "    return demo_ffi_rs_checked_add(a, b, out);\n"
        "}\n",
        encoding="utf-8",
    )
    (app_dir / "CMakeLists.txt").write_text(
        "cmake_minimum_required(VERSION 3.24)\n"
        "project(app_cpp CXX)\n"
        "set(CMAKE_CXX_STANDARD 17)\n"
        "set(CMAKE_CXX_STANDARD_REQUIRED ON)\n"
        "find_package(demo-ffi-rs REQUIRED)\n"
        "add_library(app_cpp src/app_cpp.cpp)\n"
        "target_include_directories(app_cpp PUBLIC src)\n"
        "target_link_libraries(app_cpp PUBLIC demo-ffi-rs::demo-ffi-rs)\n"
        "enable_testing()\n"
        "add_executable(test_app_cpp tests/test_app_cpp.cpp)\n"
        "target_link_libraries(test_app_cpp PRIVATE app_cpp)\n"
        "add_test(NAME test_app_cpp COMMAND test_app_cpp)\n",
        encoding="utf-8",
    )
    (app_dir / "tests" / "test_app_cpp.cpp").write_text(
        '#include "demo_ffi_rs.h"\n'
        "#include <cassert>\n"
        "#include <cstdint>\n\n"
        "int main() {\n"
        "    int32_t out = 0;\n"
        "    assert(demo_ffi_rs_checked_add(20, 22, &out) == 0);\n"
        "    assert(out == 42);\n"
        "    assert(demo_ffi_rs_checked_add(2147483647, 1, &out) == -2);\n"
        "    assert(demo_ffi_rs_checked_add(1, 2, nullptr) == -1);\n"
        "    return 0;\n"
        "}\n",
        encoding="utf-8",
    )

    pkgs = {p.path: p for p in discover_packages(root)}
    ffi_pkg = pkgs["packages/ffi-rs"]
    app_pkg = pkgs["packages/app-cpp"]
    assert conan_pkg.declare_requirement(app_pkg, ffi_pkg, "0.1.0") == ["conanfile.py"]
    assert graph_problems(root, discover_packages(root)) == []

    deliver(root)
    assert "packages/ffi-rs" in (root / conan.WORKSPACE_FILE).read_text("utf-8")
    rust.ensure_toolchain_receipt(root)
    rust.write_cargo_lock(root)

    # 1. Static (shared=False, default) via conanws.yml editable build + ctest.
    _run_cmake_gate_and_test(root, (ffi_pkg, app_pkg), app_pkg)
    assert (ffi_pkg.directory / "include" / "demo_ffi_rs.h").is_file()
    assert (
        ffi_pkg.directory / "build" / "release" / "lib" / "native-static-libs.json"
    ).is_file()

    # 2. Dynamic (shared=True) via consumer option + ctest.
    (app_dir / "conanfile.py").write_text(
        (app_dir / "conanfile.py")
        .read_text("utf-8")
        .replace(
            'default_options: ClassVar = {"shared": False, "fPIC": True}',
            "default_options: ClassVar = {\n"
            '        "shared": False,\n'
            '        "fPIC": True,\n'
            '        "demo-ffi-rs/*:shared": True,\n'
            "    }",
        ),
        encoding="utf-8",
    )
    _rmtree_force(app_dir / "build" / "gate")
    _run_cmake_gate_and_test(root, (ffi_pkg, app_pkg), app_pkg)

    # 3. Packaged release parity: conan create + registry + consume without rustc.
    with conan_pkg.workspace_aside(root):
        conan_pkg.build(ffi_pkg, root)
        registry_dir = tmp_path / "local-conan-registry"
        assert conan_pkg.publish(
            ffi_pkg, str(registry_dir), version="0.1.0", local=True
        )
    saved_tgz = registry_dir / "demo-ffi-rs-0.1.0.tgz"
    assert saved_tgz.is_file()

    # Restore saved archive in fresh CONAN_HOME inside a C++-only dummy workspace
    # with zero rust receipt in its .toolroom.
    from livery.workshop.testing import materialise_test_env
    from livery.workshop_sdk import (
        deployed_tool,
        try_deployed_tool,
    )

    ext_root = tmp_path / "ext-ws"
    ext_root.mkdir()
    (ext_root / "workshop.toml").write_text(
        '[workspace]\nname = "ext-ws"\nnamespace = "ext"\n'
        'authors = [{ name = "Acme", email = "dev@acme.invalid" }]\n'
        'extensions = ["cmake", "conan"]\n',
        encoding="utf-8",
    )
    materialise_test_env(ext_root, REPO_ROOT, ("cmake", "ninja", "conan"), offline=True)
    assert try_deployed_tool(ext_root, "rust") is None
    ext_cmake = deployed_tool(ext_root, "cmake")
    ext_ninja = deployed_tool(ext_root, "ninja")

    consumer_home = tmp_path / "consumer-conan-home"
    monkeypatch.setenv("CONAN_HOME", str(consumer_home))
    conan_pkg.restore_cache(saved_tgz, cwd=ext_root)

    ext_consumer = ext_root / "packages" / "external-cpp"
    (ext_consumer / "src").mkdir(parents=True)
    (ext_consumer / "tests").mkdir(parents=True)
    (ext_consumer / "conanfile.py").write_text(
        "from conan import ConanFile\n\n\n"
        "class ExtConsumer(ConanFile):\n"
        '    settings = "os", "compiler", "build_type", "arch"\n'
        '    generators = "CMakeDeps", "CMakeToolchain"\n'
        '    requires = ("demo-ffi-rs/0.1.0",)\n',
        encoding="utf-8",
    )
    (ext_consumer / "CMakeLists.txt").write_text(
        "cmake_minimum_required(VERSION 3.24)\n"
        "project(ext_cpp CXX)\n"
        "find_package(demo-ffi-rs REQUIRED)\n"
        "add_executable(ext_test main.cpp)\n"
        "target_link_libraries(ext_test PRIVATE demo-ffi-rs::demo-ffi-rs)\n",
        encoding="utf-8",
    )
    (ext_consumer / "main.cpp").write_text(
        '#include "demo_ffi_rs.h"\n'
        "#include <cassert>\n"
        "#include <cstdint>\n\n"
        "int main() {\n"
        "    int32_t out = 0;\n"
        "    assert(demo_ffi_rs_checked_add(10, 32, &out) == 0 && out == 42);\n"
        "    return 0;\n"
        "}\n",
        encoding="utf-8",
    )
    ext_env = {**cpp.toolchain_env(), "CONAN_HOME": str(consumer_home)}
    try:
        conan.install_consumer(
            ext_consumer,
            ext_root,
            generators=("CMakeDeps", "CMakeToolchain"),
            output_dir=ext_consumer / "build",
            build_modes=(),
            env=ext_env,
        )
    except Failed as exc:
        listed = conan_pkg._conan(ext_root, "list", "demo-ffi-rs/0.1.0:*", env=ext_env)
        src_prof = (conan_home / "profiles" / "default").read_text(
            "utf-8", errors="replace"
        )
        dst_prof = (consumer_home / "profiles" / "default").read_text(
            "utf-8", errors="replace"
        )
        raise AssertionError(
            f"{exc}\n--- list ---\n{listed.stdout}{listed.stderr}"
            f"\n--- src profile ---\n{src_prof}\n--- dst profile ---\n{dst_prof}"
        ) from exc
    toolchain_file = ext_consumer / "build" / "conan_toolchain.cmake"
    conf = subprocess.run(
        [
            str(ext_cmake),
            "-S",
            ".",
            "-B",
            "build",
            "-G",
            "Ninja",
            f"-DCMAKE_MAKE_PROGRAM={ext_ninja}",
            f"-DCMAKE_TOOLCHAIN_FILE={toolchain_file}",
            "-DCMAKE_BUILD_TYPE=Release",
        ],
        cwd=ext_consumer,
        env=ext_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert conf.returncode == 0, conf.stdout + conf.stderr
    bld = subprocess.run(
        [str(ext_cmake), "--build", "build"],
        cwd=ext_consumer,
        env=ext_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert bld.returncode == 0, bld.stdout + bld.stderr
    ext_exe = (
        ext_consumer / "build" / ("ext_test.exe" if os.name == "nt" else "ext_test")
    )
    ran = subprocess.run(
        [str(ext_exe)],
        cwd=ext_consumer,
        env=ext_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert ran.returncode == 0, ran.stdout + ran.stderr


def test_conan_consumer_packages_respects_closure_and_leg_scope(
    tmp_path: Path,
) -> None:
    """Narrowed CI legs skip Conan consumer prep outside the active closure."""
    from unittest.mock import patch

    root = tmp_path / "ws"
    root.mkdir()
    (root / "workshop.toml").write_text(
        '[workspace]\nname = "demo"\nextensions = ["conan", "rust", "maturin"]\n',
        encoding="utf-8",
    )
    # 1. Consumer crate (rust + conan, no reference, has Conan requires).
    consumer_dir = root / "packages" / "core-rs"
    (consumer_dir / "src").mkdir(parents=True)
    (consumer_dir / "src" / "lib.rs").write_text("pub fn v() {}\n", encoding="utf-8")
    (consumer_dir / "Cargo.toml").write_text(
        '[package]\nname = "core-rs"\nversion = "0.1.0"\n', encoding="utf-8"
    )
    (consumer_dir / "conanfile.py").write_text(
        "from conan import ConanFile\n\n"
        "class CoreConsumer(ConanFile):\n"
        '    requires = ("demo-lib/0.1.0",)\n',
        encoding="utf-8",
    )
    # 2. Dependent Rust crate (depends on core-rs via Cargo.toml path edge).
    cli_dir = root / "packages" / "cli-rs"
    (cli_dir / "src").mkdir(parents=True)
    (cli_dir / "src" / "main.rs").write_text("fn main() {}\n", encoding="utf-8")
    (cli_dir / "Cargo.toml").write_text(
        '[package]\nname = "cli-rs"\nversion = "0.1.0"\n'
        '[dependencies]\ncore-rs = { path = "../core-rs", version = "0.1.0" }\n',
        encoding="utf-8",
    )
    # 3. Unrelated maturin crate (no Conan edge).
    py_dir = root / "packages" / "py-rs"
    (py_dir / "src").mkdir(parents=True)
    (py_dir / "src" / "lib.rs").write_text("", encoding="utf-8")
    (py_dir / "Cargo.toml").write_text(
        '[package]\nname = "py-rs"\nversion = "0.1.0"\n'
        '[lib]\ncrate-type = ["cdylib"]\n',
        encoding="utf-8",
    )
    (py_dir / "pyproject.toml").write_text(
        '[project]\nname = "py-rs"\nversion = "0.1.0"\n'
        '[build-system]\nrequires = ["maturin"]\nbuild-backend = "maturin"\n',
        encoding="utf-8",
    )
    pkgs = {pkg.path: pkg for pkg in discover_packages(root)}
    core_pkg = pkgs["packages/core-rs"]
    cli_pkg = pkgs["packages/cli-rs"]
    py_pkg = pkgs["packages/py-rs"]

    assert _conan.conan_consumer_packages(root, packages=()) == ()
    assert _conan.conan_consumer_packages(root, packages=(py_pkg,)) == ()
    assert _conan.conan_consumer_packages(root, packages=(cli_pkg,)) == (core_pkg,)
    assert _conan.conan_consumer_packages(root) == (core_pkg,)

    with patch.object(_toolchain, "rust_toolchain_env", return_value={}):
        env = _toolchain.rust_env(root, packages=(py_pkg,))
    assert "PKG_CONFIG" not in env

    marker = root / "fm-gate.json"
    marker.write_text(json.dumps({"scope": "nothing", "packages": []}), "utf-8")
    assert _conan.conan_consumer_packages(root) == (core_pkg,)

    marker.write_text(json.dumps({"scope": "verified", "packages": []}), "utf-8")
    assert _conan.conan_consumer_packages(root) == (core_pkg,)

    marker.write_text(
        json.dumps({"scope": "affected", "packages": ["packages/py-rs"]}), "utf-8"
    )
    assert _conan.conan_consumer_packages(root) == ()
    assert _conan.conan_consumer_packages(root, packages=(cli_pkg,)) == (core_pkg,)

    marker.write_text(json.dumps({"scope": "affected", "packages": []}), "utf-8")
    assert _conan.conan_consumer_packages(root) == ()

    marker.write_text(
        json.dumps({"scope": "affected", "packages": ["packages/cli-rs"]}), "utf-8"
    )
    assert _conan.conan_consumer_packages(root) == (core_pkg,)
