"""Tests for ``build.cargo``, ``lint.rustdoc``, and ``rust`` toolchain helpers."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from collections.abc import Iterator, Mapping
from pathlib import Path
from types import SimpleNamespace

import pytest

import livery.extensions.rust as rust
import livery.footman as footman
from livery.extensions.rust import _steps
from livery.footman import Failed
from livery.toolroom import Home, Record, Store, StoreError, resolve
from livery.workshop import Package, PhaseContext, tool_receipts
from livery.workshop import _steps as registry
from livery.workshop._steps import StepRecord, steps_by_name
from livery.workshop.testing import CLAUSES, Clause, Subject

REPO_ROOT = Path(__file__).resolve().parents[4]

WS_CONTRACT = """\
[workspace]
name = "acme"
description = "Acme Rust workspace."
namespace = "acme"
authors = [{ name = "Acme", email = "dev@acme.test" }]
copyright-year = "2026"
extensions = ["rust"]
"""


@pytest.fixture
def registered() -> Iterator[tuple[StepRecord, ...]]:
    """Mount ``rust`` declared steps and restore the step registry afterward."""
    from livery.workshop._extensions import declaration, register_declared

    state = registry.snapshot()
    found = declaration("rust")
    assert found is not None
    register_declared("rust", found.additions)
    try:
        yield tuple(
            record for record in steps_by_name().values() if record.extension == "rust"
        )
    finally:
        registry.restore(state)


def _make_crate(
    pkg_dir: Path,
    *,
    crate_name: str,
    lib_rs: str | None = None,
    main_rs: str | None = None,
    extra_toml: str = "",
) -> None:
    (pkg_dir / "src").mkdir(parents=True, exist_ok=True)
    (pkg_dir / "Cargo.toml").write_text(
        f'[package]\nname = "{crate_name}"\n'
        f'version = "0.1.0"\nedition = "2024"\n{extra_toml}',
        encoding="utf-8",
    )
    if lib_rs is not None:
        (pkg_dir / "src" / "lib.rs").write_text(lib_rs, encoding="utf-8")
    if main_rs is not None:
        (pkg_dir / "src" / "main.rs").write_text(main_rs, encoding="utf-8")


def _try_provision_rust(root: Path, monkeypatch: pytest.MonkeyPatch) -> bool:
    """Provision pinned ``rust`` from the local toolroom store if available."""
    from livery.workshop import store_home

    home: Home = store_home()
    store = Store(home, offline=False)
    record = Record.load(
        REPO_ROOT / "packages" / "toolroom-registry" / "records" / "rust.jsonl"
    )
    deployment = resolve(record, "1.100.1", store.host)
    assert deployment is not None
    try:
        ensured = store.supply("rust", record.kind, "1.100.1", deployment)
    except (StoreError, OSError):
        return False
    receipt_dir = root / ".toolroom" / "receipts"
    receipt_dir.mkdir(parents=True, exist_ok=True)
    receipt = {
        "schema": 1,
        "tool": "rust",
        "version": "1.100.1",
        "host": store.host,
        "kind": "download",
        "mode": "path",
        "deployment": str(deployment.digest()),
        "tool_dir": str(ensured.tool_dir),
        "paths": [str(p) for p in ensured.paths],
        "env": ensured.env,
        "entry_points": list(deployment.entry_points),
        "source": "store",
        "answered": "",
        "stamp": {},
    }
    (receipt_dir / "rust.json").write_text(json.dumps(receipt), encoding="utf-8")
    monkeypatch.setenv("CARGO_HOME", str(root / ".cargo-home"))
    return True


# --- Refusals and unit behavior first -------------------------------------------------


@pytest.mark.parametrize("clause", CLAUSES, ids=lambda clause: clause.name)
def test_rust_conforms(clause: Clause, registered: tuple[StepRecord, ...]) -> None:
    assert {"build.cargo", "lint.rustdoc", "sync.rust"} <= {
        record.name for record in registered
    }
    subject = Subject(
        "livery.extensions.rust",
        sets=(("rust",),),
        steps=registered,
    )
    assert clause.judge(subject) == []


def test_build_cargo_and_lint_rustdoc_refuse_on_non_zero_exit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, registered: None
) -> None:
    pkg_dir = tmp_path / "packages" / "core-rs"
    _make_crate(pkg_dir, crate_name="core-rs", lib_rs="pub fn ok() {}\n")
    (tmp_path / "workshop.toml").write_text(WS_CONTRACT, encoding="utf-8")
    pkg = Package(pkg_dir, "packages/core-rs", "core-rs", (), extensions=("rust",))

    fake_cargo = tmp_path / "bin" / "cargo"
    monkeypatch.setattr(_steps, "resolve_rust_tool", lambda root, binary: fake_cargo)
    monkeypatch.setattr(
        _steps, "rust_env", lambda root, **_kw: {"PATH": str(fake_cargo.parent)}
    )
    seen: list[tuple[list[str], dict[str, str]]] = []

    def fake_run(argv: list[str], **kwargs: object) -> SimpleNamespace:
        raw_env = kwargs.get("env")
        env = (
            {str(k): str(v) for k, v in raw_env.items()}
            if isinstance(raw_env, Mapping)
            else {}
        )
        seen.append((list(argv), env))
        return SimpleNamespace(code=1, stdout="err\n", stderr="detail\n")

    monkeypatch.setattr(footman, "run", fake_run)

    ctx_pkg = PhaseContext(
        root=tmp_path, packages=(pkg,), package=pkg, arguments=("--verbose",)
    )
    with pytest.raises(Failed, match="cargo build exited 1"):
        _steps.build_cargo(ctx_pkg)
    assert seen[0][0] == [
        str(fake_cargo),
        "build",
        "--locked",
        "--all-targets",
        "-p",
        "core-rs",
        "--verbose",
    ]

    ctx_ws = PhaseContext(root=tmp_path, packages=(pkg,))
    with pytest.raises(Failed, match="cargo doc exited 1"):
        _steps.lint_rustdoc(ctx_ws)
    assert seen[1][0] == [
        str(fake_cargo),
        "doc",
        "--no-deps",
        "--locked",
        "-p",
        "core-rs",
    ]
    assert seen[1][1]["RUSTDOCFLAGS"] == "-D warnings"


def test_lint_rustdoc_preserves_existing_rustdocflags(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, registered: None
) -> None:
    pkg_dir = tmp_path / "packages" / "core-rs"
    _make_crate(pkg_dir, crate_name="core-rs", lib_rs="pub fn ok() {}\n")
    (tmp_path / "workshop.toml").write_text(WS_CONTRACT, encoding="utf-8")
    pkg = Package(pkg_dir, "packages/core-rs", "core-rs", (), extensions=("rust",))

    fake_cargo = tmp_path / "bin" / "cargo"
    monkeypatch.setattr(_steps, "resolve_rust_tool", lambda root, binary: fake_cargo)

    recorded_flags: list[str] = []

    def fake_run(argv: list[str], **kwargs: object) -> SimpleNamespace:
        del argv
        raw_env = kwargs.get("env")
        env = (
            {str(k): str(v) for k, v in raw_env.items()}
            if isinstance(raw_env, Mapping)
            else {}
        )
        recorded_flags.append(env["RUSTDOCFLAGS"])
        return SimpleNamespace(code=0, stdout="", stderr="")

    monkeypatch.setattr(footman, "run", fake_run)

    monkeypatch.setattr(
        _steps, "rust_env", lambda root, **_kw: {"RUSTDOCFLAGS": "--cfg docsrs"}
    )
    _steps.lint_rustdoc(PhaseContext(root=tmp_path, packages=(pkg,)))
    assert recorded_flags[-1] == "--cfg docsrs -D warnings"

    monkeypatch.setattr(
        _steps,
        "rust_env",
        lambda root, **_kw: {"RUSTDOCFLAGS": "-D warnings --cfg docsrs"},
    )
    _steps.lint_rustdoc(PhaseContext(root=tmp_path, packages=(pkg,)))
    assert recorded_flags[-1] == "-D warnings --cfg docsrs"


def test_build_cargo_and_lint_rustdoc_skip_when_no_scoped_rust_packages(
    tmp_path: Path, registered: None
) -> None:
    (tmp_path / "workshop.toml").write_text(WS_CONTRACT, encoding="utf-8")
    ctx = PhaseContext(root=tmp_path, packages=())
    _steps.build_cargo(ctx)
    _steps.lint_rustdoc(ctx)


def test_build_cargo_accepts_workspace_context_without_package(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, registered: None
) -> None:
    pkg_dir = tmp_path / "packages" / "core-rs"
    _make_crate(pkg_dir, crate_name="core-rs", lib_rs="pub fn ok() {}\n")
    (tmp_path / "workshop.toml").write_text(WS_CONTRACT, encoding="utf-8")
    pkg = Package(pkg_dir, "packages/core-rs", "core-rs", (), extensions=("rust",))

    fake_cargo = tmp_path / "bin" / "cargo"
    monkeypatch.setattr(_steps, "resolve_rust_tool", lambda root, binary: fake_cargo)
    monkeypatch.setattr(_steps, "rust_env", lambda root, **_kw: {})
    calls: list[list[str]] = []

    def ok_run(argv: list[str], **kwargs: object) -> SimpleNamespace:
        del kwargs
        calls.append(list(argv))
        return SimpleNamespace(code=0, stdout="", stderr="")

    monkeypatch.setattr(footman, "run", ok_run)
    _steps.build_cargo(PhaseContext(root=tmp_path, packages=(pkg,)))
    assert calls == [
        [str(fake_cargo), "build", "--locked", "--all-targets", "-p", "core-rs"]
    ]

    # When coverage+nextest is active, build_cargo adds -C instrument-coverage cleanly.
    assert not _steps._coverage_active(tmp_path / "missing-ws")
    seen_rustflags: list[str] = []

    def capture_flags(argv: list[str], **kwargs: object) -> SimpleNamespace:
        del argv
        raw_env = kwargs.get("env")
        env = (
            {str(k): str(v) for k, v in raw_env.items()}
            if isinstance(raw_env, Mapping)
            else {}
        )
        seen_rustflags.append(env.get("RUSTFLAGS", ""))
        return SimpleNamespace(code=0, stdout="", stderr="")

    monkeypatch.setattr(footman, "run", capture_flags)
    monkeypatch.setattr(
        _steps,
        "contributions_for",
        lambda name, root: ("nextest",) if name == "coverage" else (),
    )
    _steps.build_cargo(PhaseContext(root=tmp_path, packages=(pkg,)))
    assert seen_rustflags[-1] == "-C instrument-coverage"

    monkeypatch.setattr(
        _steps,
        "rust_env",
        lambda root, **_kw: {"RUSTFLAGS": "-D warnings -C instrument-coverage"},
    )
    _steps.build_cargo(PhaseContext(root=tmp_path, packages=(pkg,)))
    assert seen_rustflags[-1] == "-D warnings -C instrument-coverage"


def test_ci_incremental_disabled_and_apply_coverage_env_targets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from livery.extensions.rust import _toolchain

    (tmp_path / "workshop.toml").write_text(WS_CONTRACT, encoding="utf-8")
    monkeypatch.setattr(_toolchain, "_cpp_toolchain_env", lambda: {"PATH": ""})
    monkeypatch.setattr(_toolchain, "_receipt_bin_dir", lambda root: None)

    monkeypatch.setattr(_toolchain, "ci_run", lambda: None)
    assert "CARGO_INCREMENTAL" not in _toolchain.rust_toolchain_env(tmp_path)

    monkeypatch.setattr(_toolchain, "ci_run", lambda: object())
    assert _toolchain.rust_toolchain_env(tmp_path)["CARGO_INCREMENTAL"] == "0"

    # Without a toolchain receipt, only -C instrument-coverage is added.
    env_no_tc: dict[str, str] = {}
    rust.apply_coverage_env(tmp_path, env_no_tc)
    assert env_no_tc == {"RUSTFLAGS": "-C instrument-coverage"}

    # With a macOS receipt, CARGO_BUILD_TARGET scopes coverage away from proc-macros.
    receipt_path = tmp_path / rust.RECEIPT_REL
    receipt_path.parent.mkdir(parents=True, exist_ok=True)
    receipt_path.write_text(
        json.dumps(
            {
                "cargo": "/bin/cargo",
                "host": "aarch64-apple-darwin",
                "linker": "cc",
                "rustc": "/bin/rustc",
                "version": "1.100.1",
            }
        ),
        encoding="utf-8",
    )
    env_mac: dict[str, str] = {}
    rust.apply_coverage_env(tmp_path, env_mac)
    assert env_mac == {
        "CARGO_BUILD_TARGET": "aarch64-apple-darwin",
        "RUSTFLAGS": "-C instrument-coverage",
    }

    # Explicit --target or --target=... preserves caller choice.
    env_explicit: dict[str, str] = {}
    rust.apply_coverage_env(
        tmp_path, env_explicit, arguments=("--target=wasm32-wasip2",)
    )
    assert "CARGO_BUILD_TARGET" not in env_explicit

    # Linux GNU receipt adds -C linker-features=+lld unless already configured.
    receipt_path.write_text(
        json.dumps(
            {
                "cargo": "/bin/cargo",
                "host": "x86_64-unknown-linux-gnu",
                "linker": "cc",
                "rustc": "/bin/rustc",
                "version": "1.100.1",
            }
        ),
        encoding="utf-8",
    )
    env_linux: dict[str, str] = {}
    rust.apply_coverage_env(tmp_path, env_linux)
    assert env_linux == {
        "CARGO_BUILD_TARGET": "x86_64-unknown-linux-gnu",
        "RUSTFLAGS": "-C instrument-coverage -C linker-features=+lld",
    }
    env_linux_custom: dict[str, str] = {
        "RUSTFLAGS": "-C instrument-coverage -C linker-features=-lld"
    }
    rust.apply_coverage_env(tmp_path, env_linux_custom)
    assert (
        env_linux_custom["RUSTFLAGS"]
        == "-C instrument-coverage -C linker-features=-lld"
    )


def test_has_lib_target_and_crate_names_of_variants(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "workshop.toml").write_text(WS_CONTRACT, encoding="utf-8")

    empty_dir = tmp_path / "packages" / "empty"
    empty_dir.mkdir(parents=True)
    empty_pkg = Package(empty_dir, "packages/empty", "empty", (), extensions=("rust",))
    assert not rust.has_lib_target(empty_pkg)

    empty_toml_dir = tmp_path / "packages" / "empty-toml"
    (empty_toml_dir / "src").mkdir(parents=True)
    (empty_toml_dir / "Cargo.toml").write_text("", encoding="utf-8")
    empty_toml_pkg = Package(
        empty_toml_dir, "packages/empty-toml", "empty-toml", (), extensions=("rust",)
    )
    assert not rust.has_lib_target(empty_toml_pkg)

    bin_dir = tmp_path / "packages" / "bin-only"
    _make_crate(bin_dir, crate_name="bin-only", main_rs="fn main() {}\n")
    bin_pkg = Package(
        bin_dir, "packages/bin-only", "bin-only", (), extensions=("rust",)
    )
    assert not rust.has_lib_target(bin_pkg)

    lib_dir = tmp_path / "packages" / "lib-auto"
    _make_crate(lib_dir, crate_name="lib-auto", lib_rs="pub fn f() {}\n")
    lib_pkg = Package(
        lib_dir, "packages/lib-auto", "lib-auto", (), extensions=("rust",)
    )
    assert rust.has_lib_target(lib_pkg)

    explicit_dir = tmp_path / "packages" / "lib-explicit"
    _make_crate(
        explicit_dir,
        crate_name="lib-explicit",
        extra_toml='\n[lib]\npath = "src/custom.rs"\n',
    )
    (explicit_dir / "src" / "custom.rs").write_text("pub fn f() {}\n", encoding="utf-8")
    explicit_pkg = Package(
        explicit_dir, "packages/lib-explicit", "lib-explicit", (), extensions=("rust",)
    )
    assert rust.has_lib_target(explicit_pkg)

    disabled_dir = tmp_path / "packages" / "lib-disabled"
    _make_crate(
        disabled_dir,
        crate_name="lib-disabled",
        lib_rs="pub fn f() {}\n",
        main_rs="fn main() {}\n",
        extra_toml="autolib = false\n",
    )
    disabled_pkg = Package(
        disabled_dir, "packages/lib-disabled", "lib-disabled", (), extensions=("rust",)
    )
    assert not rust.has_lib_target(disabled_pkg)

    # Multi-crate package under crates/*
    multi_dir = tmp_path / "packages" / "multi"
    _make_crate(multi_dir, crate_name="multi-top", main_rs="fn main() {}\n")
    _make_crate(
        multi_dir / "crates" / "sub-a",
        crate_name="sub-a-crate",
        lib_rs="pub fn a() {}\n",
    )
    (multi_dir / "crates" / "sub-b").mkdir(parents=True)
    (multi_dir / "crates" / "sub-b" / "Cargo.toml").write_text(
        "[package]\n", encoding="utf-8"
    )
    (multi_dir / "crates" / "ignored-file").write_text("x", encoding="utf-8")
    # Also test invalid top-level Cargo.toml fallback inside crates/ branch
    multi_pkg = Package(multi_dir, "packages/multi", "multi", (), extensions=("rust",))
    assert rust.has_lib_target(multi_pkg)
    assert rust.crate_names_of(multi_pkg) == ("multi-top", "sub-a-crate", "sub-b")

    (multi_dir / "Cargo.toml").write_text("[package]\n", encoding="utf-8")
    assert rust.crate_names_of(multi_pkg) == ("multi", "sub-a-crate", "sub-b")

    # Multi-crate package with crates/* only (no top-level Cargo.toml)
    (multi_dir / "Cargo.toml").unlink()
    assert rust.crate_names_of(multi_pkg) == ("sub-a-crate", "sub-b")

    # Sparse checkout fallback in has_lib_target
    sparse_dir = tmp_path / "packages" / "sparse-lib"
    sparse_dir.mkdir(parents=True)
    sparse_pkg = Package(
        sparse_dir, "packages/sparse-lib", "sparse-lib", (), extensions=("rust",)
    )
    from livery.extensions.rust import _manifest

    monkeypatch.setattr(_manifest, "is_sparse_checkout", lambda root: True)
    monkeypatch.setattr(
        _manifest,
        "sparse_head_blobs",
        lambda root, **kw: {
            "packages/sparse-lib/Cargo.toml": b'[package]\nname = "sparse-lib"\n[lib]\n'
        },
    )
    assert rust.has_lib_target(sparse_pkg)


def test_resolve_rust_tool_uses_receipt_which_and_undeployed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from livery.workshop import ToolReceipt

    bin_dir = tmp_path / "rust-bin"
    bin_dir.mkdir()
    cargo = bin_dir / "cargo"
    cargo.write_text("", encoding="utf-8")
    monkeypatch.setattr(
        "livery.workshop._tools.tool_receipts",
        lambda root: {
            "rust": ToolReceipt(
                tool="rust",
                version="1.100.1",
                host="linux-x64",
                kind="download",
                mode="path",
                paths=(str(bin_dir),),
            )
        },
    )
    monkeypatch.setattr(sys, "platform", "linux")
    assert rust.resolve_rust_tool(tmp_path, "cargo") == cargo.resolve()

    # Windows .exe branch
    cargo_exe = bin_dir / "cargo.exe"
    cargo_exe.write_text("", encoding="utf-8")
    monkeypatch.setattr(sys, "platform", "win32")
    assert rust.resolve_rust_tool(tmp_path, "cargo") == cargo_exe.resolve()

    # Missing receipt refuses strictly (never falls back to PATH).
    monkeypatch.setattr("livery.workshop._tools.tool_receipts", lambda root: {})
    monkeypatch.setattr(shutil, "which", lambda name: str(cargo))
    with pytest.raises(Failed, match="rust is not on PATH"):
        rust.resolve_rust_tool(tmp_path, "cargo")


def test_live_build_cargo_and_lint_rustdoc_catches_broken_link_and_missing_docs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, registered: None
) -> None:
    if not _try_provision_rust(tmp_path, monkeypatch):
        pytest.skip("rust 1.100.1 is not cached in the offline toolroom store")

    (tmp_path / "workshop.toml").write_text(WS_CONTRACT, encoding="utf-8")
    core_dir = tmp_path / "packages" / "core-rs"
    _make_crate(
        core_dir,
        crate_name="core-rs",
        lib_rs="/// See [MissingType].\npub fn add(a: i32, b: i32) -> i32 { a + b }\n",
    )
    (tmp_path / "Cargo.toml").write_text(
        '[workspace]\nresolver = "2"\nmembers = ["packages/core-rs"]\n',
        encoding="utf-8",
    )
    subprocess.run(
        [str(rust.resolve_rust_tool(tmp_path, "cargo")), "generate-lockfile"],
        cwd=tmp_path,
        env=rust.rust_env(tmp_path),
        check=True,
    )

    pkg = Package(core_dir, "packages/core-rs", "core-rs", (), extensions=("rust",))
    _steps.build_cargo(PhaseContext(root=tmp_path, packages=(pkg,), package=pkg))

    # Broken intra-doc link fails lint.rustdoc
    with pytest.raises(Failed, match="cargo doc exited"):
        _steps.lint_rustdoc(PhaseContext(root=tmp_path, packages=(pkg,)))

    # Missing public rustdoc with #![warn(missing_docs)] fails lint.rustdoc
    (core_dir / "src" / "lib.rs").write_text(
        "#![warn(missing_docs)]\npub fn add(a: i32, b: i32) -> i32 { a + b }\n",
        encoding="utf-8",
    )
    with pytest.raises(Failed, match="cargo doc exited"):
        _steps.lint_rustdoc(PhaseContext(root=tmp_path, packages=(pkg,)))

    # Documented crate passes lint.rustdoc
    (core_dir / "src" / "lib.rs").write_text(
        "#![warn(missing_docs)]\n//! Core helpers.\n\n"
        "/// Add two integers.\npub fn add(a: i32, b: i32) -> i32 { a + b }\n",
        encoding="utf-8",
    )
    _steps.lint_rustdoc(PhaseContext(root=tmp_path, packages=(pkg,)))
    assert tool_receipts(tmp_path)["rust"].version == "1.100.1"
