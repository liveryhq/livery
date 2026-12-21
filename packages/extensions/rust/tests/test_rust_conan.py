"""Phase 7 tests: Rust calling C and C++ through Conan (PkgConfigDeps + pkgconf)."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace

import pytest

import livery.extensions.conan as conan
import livery.extensions.cpp as cpp
import livery.extensions.rust as rust
import livery.footman as footman
from livery.extensions.conan import _package as conan_pkg
from livery.extensions.rust import _conan, _steps, _toolchain
from livery.footman import Failed
from livery.toolroom.env import Home, Record, Store, StoreError, resolve
from livery.workshop import Package, PhaseContext, discover_packages, render_member
from livery.workshop import _steps as registry
from livery.workshop._packages import graph_problems
from livery.workshop._shipped_files import deliver

REPO_ROOT = Path(__file__).resolve().parents[4]


@pytest.fixture
def registered() -> Iterator[None]:
    """Mount ``rust`` declared steps and restore the step registry afterward."""
    from livery.workshop._extensions import declaration, register_declared

    state = registry.snapshot()
    found = declaration("rust")
    assert found is not None
    register_declared("rust", found.additions)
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
    deployment: str = "sha256:" + "0" * 64,
    entry_points: list[str] | None = None,
) -> None:
    receipt_dir = root / ".toolenv" / "receipts"
    receipt_dir.mkdir(parents=True, exist_ok=True)
    receipt = {
        "schema": 1,
        "tool": tool,
        "version": version,
        "host": host,
        "kind": kind,
        "mode": mode,
        "deployment": deployment,
        "tool_dir": str(tool_dir),
        "paths": paths,
        "env": {},
        "entry_points": entry_points or [tool],
        "source": "store",
        "answered": "",
        "stamp": {},
    }
    (receipt_dir / f"{tool}.json").write_text(json.dumps(receipt), encoding="utf-8")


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
        deployment=str(deployment.digest()) if deployment is not None else "pypi",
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
        'name = "acme-geometry"\nextensions = ["cmake", "conan"]\n',
        encoding="utf-8",
    )
    (geom_dir / "conanfile.py").write_text(
        'name = "acme-geometry"\nversion = "0.1.0"\n', encoding="utf-8"
    )
    # Rust + Conan consumer crate (no name/version in conanfile.py)
    crate_dir = root / "packages" / "bridge-rs"
    (crate_dir / "src").mkdir(parents=True)
    (crate_dir / "workshop.toml").write_text(
        'name = "bridge-rs"\nextensions = ["rust", "conan"]\n'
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
    (plain_dir / "workshop.toml").write_text(
        'name = "plain-rs"\nextensions = ["rust"]\n', encoding="utf-8"
    )
    no_recipe_dir = root / "packages" / "no-recipe-rs"
    no_recipe_dir.mkdir(parents=True)
    (no_recipe_dir / "workshop.toml").write_text(
        'name = "no-recipe-rs"\nextensions = ["rust", "conan"]\n', encoding="utf-8"
    )
    c_lib_dir = root / "packages" / "c-lib-rs"
    c_lib_dir.mkdir(parents=True)
    (c_lib_dir / "workshop.toml").write_text(
        'name = "c-lib-rs"\nextensions = ["rust", "conan"]\n', encoding="utf-8"
    )
    (c_lib_dir / "conanfile.py").write_text(
        'name = "c-lib-rs"\nversion = "0.1.0"\n'
        'requires = ("acme-geometry/[^0.1.0]",)\n',
        encoding="utf-8",
    )
    empty_req_dir = root / "packages" / "empty-req-rs"
    empty_req_dir.mkdir(parents=True)
    (empty_req_dir / "workshop.toml").write_text(
        'name = "empty-req-rs"\nextensions = ["rust", "conan"]\n', encoding="utf-8"
    )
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

    # Corrupt receipt JSON falls back to PATH / undeployed.
    receipts = root / ".toolenv" / "receipts"
    receipts.mkdir(parents=True)
    (receipts / "pkgconf.json").write_text("{corrupt", encoding="utf-8")
    with pytest.raises(Failed, match="pkgconf is not on PATH"):
        _conan.resolve_pkgconf(root)

    # Mode "link" resolves .toolenv/bin/pkgconf.
    link_bin = root / ".toolenv" / "bin" / "pkgconf"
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
    monkeypatch.setattr(_conan, "_on_windows", lambda: True)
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

    # Receipt with non-empty paths lacking pkgconf falls through to shutil.which.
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
    assert Path(_conan.resolve_pkgconf(root)) == win_exe.resolve()

    # Missing receipt also falls back to shutil.which.
    (receipts / "pkgconf.json").unlink()
    assert Path(_conan.resolve_pkgconf(root)) == win_exe.resolve()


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


# --- Live end-to-end Rust <-> C++ through Conan (Acceptance Item 2) -----------


def test_live_rust_library_calls_cpp_package_stdlib_function_via_conan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, registered: None
) -> None:
    """Live proof: ``rust-library`` links and calls ``cpp-package`` via Conan."""
    missing = [t for t in ("cmake", "ninja", "conan") if shutil.which(t) is None]
    if missing:
        pytest.skip(f"native tools missing on PATH: {', '.join(missing)}")

    from livery.workshop import store_home

    home: Home = store_home()
    store = Store(home, offline=False)

    root = tmp_path / "demo"
    root.mkdir()
    (root / "workshop.toml").write_text(
        '[forge]\nkind = "github"\nowner = "acme"\n\n'
        '[workspace]\nname = "demo"\nnamespace = "demo"\n'
        'authors = [{ name = "Acme", email = "dev@acme.invalid" }]\n'
        'extensions = ["cmake", "conan", "rust"]\n',
        encoding="utf-8",
    )

    if not _try_provision_tool(root, "rust", "1.100.1", store=store):
        pytest.skip("rust 1.100.1 is not cached in the toolroom store")
    if not _try_provision_tool(root, "pkgconf", "3.0.7.post0", store=store):
        pytest.skip(
            "pkgconf 3.0.7.post0 could not be provisioned in the toolroom store"
        )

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

    # Wire packages/bridge-rs with ["conan", "rust"] and [[depends]] on geometry.
    bridge_dir = root / "packages" / "bridge-rs"
    (bridge_dir / "workshop.toml").write_text(
        'extensions = ["conan", "rust"]\n'
        'name = "demo-bridge-rs"\n\n'
        "[[depends]]\n"
        'path = "packages/geometry"\n'
        'kind = "build"\n'
        'floor = "0.1.0"\n',
        encoding="utf-8",
    )
    pkgs = {p.path: p for p in discover_packages(root)}
    geom_pkg = pkgs["packages/geometry"]
    bridge_pkg = pkgs["packages/bridge-rs"]

    # Create consumer conanfile.py through Conan's RequirementWriter!
    assert conan_pkg.declare_requirement(bridge_pkg, geom_pkg, "0.1.0") == [
        "conanfile.py"
    ]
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

    _steps.build_cargo(
        PhaseContext(root=root, packages=(bridge_pkg,), package=bridge_pkg)
    )
    _steps.lint_rustdoc(PhaseContext(root=root, packages=(bridge_pkg,)))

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
