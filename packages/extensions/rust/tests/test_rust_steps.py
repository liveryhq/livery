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
from extensions_rust_host import (
    _bind_rust_sdk_host as _bind_rust_sdk_host,
)
from extensions_rust_host import (
    run_step,
)
from livery.extensions.rust import _steps
from livery.footman import Failed
from livery.workshop import (
    PhaseContext,
)
from livery.workshop import _steps as registry
from livery.workshop._steps import StepRecord, steps_by_name
from livery.workshop.testing import CLAUSES, Clause, Subject, materialise_test_env
from livery.workshop_sdk import (
    Package,
    tool_receipts,
)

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
    """Provision pinned ``rust`` from the workspace `.toolroom` without network I/O."""
    root.mkdir(parents=True, exist_ok=True)
    try:
        materialise_test_env(root, REPO_ROOT, ("rust",), offline=True)
    except Failed:
        return False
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
        run_step(ctx_pkg, _steps.build_cargo)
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
        run_step(ctx_ws, _steps.lint_rustdoc)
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
    run_step(PhaseContext(root=tmp_path, packages=(pkg,)), _steps.lint_rustdoc)
    assert recorded_flags[-1] == "--cfg docsrs -D warnings"

    monkeypatch.setattr(
        _steps,
        "rust_env",
        lambda root, **_kw: {"RUSTDOCFLAGS": "-D warnings --cfg docsrs"},
    )
    run_step(PhaseContext(root=tmp_path, packages=(pkg,)), _steps.lint_rustdoc)
    assert recorded_flags[-1] == "-D warnings --cfg docsrs"


def test_build_cargo_and_lint_rustdoc_skip_when_no_scoped_rust_packages(
    tmp_path: Path, registered: None
) -> None:
    (tmp_path / "workshop.toml").write_text(WS_CONTRACT, encoding="utf-8")
    ctx = PhaseContext(root=tmp_path, packages=())
    run_step(ctx, _steps.build_cargo)
    run_step(ctx, _steps.lint_rustdoc)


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
    run_step(PhaseContext(root=tmp_path, packages=(pkg,)), _steps.build_cargo)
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
    run_step(PhaseContext(root=tmp_path, packages=(pkg,)), _steps.build_cargo)
    assert seen_rustflags[-1] == "-C instrument-coverage"

    monkeypatch.setattr(
        _steps,
        "rust_env",
        lambda root, **_kw: {"RUSTFLAGS": "-D warnings -C instrument-coverage"},
    )
    run_step(PhaseContext(root=tmp_path, packages=(pkg,)), _steps.build_cargo)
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

    # Existing RUSTFLAGS are preserved without duplicating -C instrument-coverage.
    env_custom: dict[str, str] = {"RUSTFLAGS": "-D warnings"}
    rust.apply_coverage_env(tmp_path, env_custom)
    assert env_custom == {
        "CARGO_BUILD_TARGET": "aarch64-apple-darwin",
        "RUSTFLAGS": "-D warnings -C instrument-coverage",
    }
    env_dup: dict[str, str] = {"RUSTFLAGS": "-C instrument-coverage -D warnings"}
    rust.apply_coverage_env(tmp_path, env_dup)
    assert env_dup["RUSTFLAGS"] == "-C instrument-coverage -D warnings"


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
    from livery.workshop._tools import ToolReceipt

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
    run_step(
        PhaseContext(root=tmp_path, packages=(pkg,), package=pkg), _steps.build_cargo
    )

    # Broken intra-doc link fails lint.rustdoc
    with pytest.raises(Failed, match="cargo doc exited"):
        run_step(PhaseContext(root=tmp_path, packages=(pkg,)), _steps.lint_rustdoc)

    # Missing public rustdoc with #![warn(missing_docs)] fails lint.rustdoc
    (core_dir / "src" / "lib.rs").write_text(
        "#![warn(missing_docs)]\npub fn add(a: i32, b: i32) -> i32 { a + b }\n",
        encoding="utf-8",
    )
    with pytest.raises(Failed, match="cargo doc exited"):
        run_step(PhaseContext(root=tmp_path, packages=(pkg,)), _steps.lint_rustdoc)

    # Documented crate passes lint.rustdoc
    (core_dir / "src" / "lib.rs").write_text(
        "#![warn(missing_docs)]\n//! Core helpers.\n\n"
        "/// Add two integers.\npub fn add(a: i32, b: i32) -> i32 { a + b }\n",
        encoding="utf-8",
    )
    run_step(PhaseContext(root=tmp_path, packages=(pkg,)), _steps.lint_rustdoc)
    assert tool_receipts(tmp_path)["rust"]["version"] == "1.100.1"


def _try_provision_rust_with_wasm(root: Path, monkeypatch: pytest.MonkeyPatch) -> bool:
    """Provision ``rust`` and ``rust_std_wasm32_unknown_unknown`` offline."""
    root.mkdir(parents=True, exist_ok=True)
    try:
        materialise_test_env(
            root,
            REPO_ROOT,
            ("rust", "rust_std_wasm32_unknown_unknown"),
            offline=True,
        )
    except Failed:
        return False
    monkeypatch.setenv("CARGO_HOME", str(root / ".cargo-home"))
    return True


def test_cross_target_contract_parsing_and_missing_stdlib_refusals(
    tmp_path: Path, registered: None
) -> None:
    """Verify `[rust] targets` parsing variants and missing target stdlib refusal."""
    from livery.workshop._contract import unjudged

    root = tmp_path / "ws"
    root.mkdir()
    (root / "workshop.toml").write_text(
        WS_CONTRACT + '\n[toolchain.rust]\ntargets = ["wasm32-unknown-unknown"]\n',
        encoding="utf-8",
    )

    # 1. Package without [rust] targets inherits [toolchain.rust] targets.
    pkg_inherit_dir = root / "packages" / "inherit-rs"
    _make_crate(pkg_inherit_dir, crate_name="inherit-rs", lib_rs="pub fn f() {}\n")
    pkg_inherit = Package(
        pkg_inherit_dir, "packages/inherit-rs", "inherit-rs", (), extensions=("rust",)
    )
    assert _steps._package_cross_targets(root, pkg_inherit) == (
        _steps._CrossTargetSpec(target="wasm32-unknown-unknown"),
    )

    # 2. Package with string and table targets overrides workspace targets.
    pkg_custom_dir = root / "packages" / "custom-rs"
    _make_crate(pkg_custom_dir, crate_name="custom-rs", lib_rs="pub fn g() {}\n")
    (pkg_custom_dir / "workshop.toml").write_text(
        "[rust]\n"
        "targets = [\n"
        '    "wasm32-unknown-unknown",\n'
        '    "",\n'
        '    { target = "wasm32-unknown-unknown", no-default-features = true,'
        ' features = ["blake3", ""] },\n'
        "]\n",
        encoding="utf-8",
    )
    pkg_custom = Package(
        pkg_custom_dir, "packages/custom-rs", "custom-rs", (), extensions=("rust",)
    )
    assert _steps._package_cross_targets(root, pkg_custom) == (
        _steps._CrossTargetSpec(target="wasm32-unknown-unknown"),
        _steps._CrossTargetSpec(
            target="wasm32-unknown-unknown",
            no_default_features=True,
            features=("blake3",),
        ),
    )

    # 3. Table entry missing non-empty 'target' triple refuses clearly.
    pkg_bad_dir = root / "packages" / "bad-rs"
    _make_crate(pkg_bad_dir, crate_name="bad-rs", lib_rs="pub fn h() {}\n")
    (pkg_bad_dir / "workshop.toml").write_text(
        '[[rust.targets]]\ntarget = "  "\n',
        encoding="utf-8",
    )
    pkg_bad = Package(
        pkg_bad_dir, "packages/bad-rs", "bad-rs", (), extensions=("rust",)
    )
    with pytest.raises(
        Failed,
        match=r"packages/bad-rs/workshop\.toml: \[\[rust\.targets\]\] entry requires",
    ):
        _steps._package_cross_targets(root, pkg_bad)
    (pkg_bad_dir / "workshop.toml").unlink()

    # 4. Unjudged non-str/dict entry in targets list is ignored cleanly.
    pkg_raw_dir = root / "packages" / "raw-rs"
    _make_crate(pkg_raw_dir, crate_name="raw-rs", lib_rs="pub fn r() {}\n")
    pkg_raw = Package(
        pkg_raw_dir, "packages/raw-rs", "raw-rs", (), extensions=("rust",)
    )
    with unjudged():
        (pkg_raw_dir / "workshop.toml").write_text(
            '[rust]\ntargets = [123, "wasm32-unknown-unknown"]\n',
            encoding="utf-8",
        )
        assert _steps._package_cross_targets(root, pkg_raw) == (
            _steps._CrossTargetSpec(target="wasm32-unknown-unknown"),
        )
    (pkg_raw_dir / "workshop.toml").unlink()

    # 5. Explicit --target in extra_args skips automatic cross-target checks,
    #    and missing lib/rustlib/<triple> on a real sysroot layout refuses teaching
    #    rust_std_<triple>.
    fake_sysroot = tmp_path / "sysroot"
    (fake_sysroot / "bin").mkdir(parents=True)
    (fake_sysroot / "lib" / "rustlib" / "host-only").mkdir(parents=True)
    fake_cargo = fake_sysroot / "bin" / "cargo"
    fake_cargo.write_text("", encoding="utf-8")

    _steps._check_cross_targets(
        root,
        fake_cargo,
        (),
        (pkg_inherit,),
        extra_args=("--target=wasm32-unknown-unknown",),
    )
    with pytest.raises(
        Failed,
        match=r"add 'rust_std_wasm32_unknown_unknown' to \[toolroom\] requires",
    ):
        _steps._check_cross_targets(
            root, fake_cargo, (), (pkg_inherit, pkg_custom), extra_args=()
        )


def test_live_build_cargo_verifies_wasm32_unknown_unknown_target(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, registered: None
) -> None:
    """Live `build.cargo` compiles host and `wasm32-unknown-unknown` targets."""
    if not _try_provision_rust_with_wasm(tmp_path, monkeypatch):
        pytest.skip(
            "rust or rust_std_wasm32_unknown_unknown 1.100.1 unavailable in store"
        )

    (tmp_path / "workshop.toml").write_text(WS_CONTRACT, encoding="utf-8")
    wasm_pkg_dir = tmp_path / "packages" / "wasm-rs"
    _make_crate(
        wasm_pkg_dir,
        crate_name="wasm-rs",
        lib_rs=(
            '#[cfg(all(target_arch = "wasm32", not(feature = "extra")))]\n'
            'compile_error!("expected extra feature on wasm32");\n\n'
            "pub fn sum(a: u32, b: u32) -> u32 { a + b }\n"
        ),
        extra_toml=(
            '\n[features]\ndefault = ["host-only"]\nhost-only = []\nextra = []\n'
        ),
    )
    (wasm_pkg_dir / "workshop.toml").write_text(
        "[[rust.targets]]\n"
        'target = "wasm32-unknown-unknown"\n'
        "no-default-features = true\n"
        'features = ["extra"]\n',
        encoding="utf-8",
    )
    sibling_dir = tmp_path / "packages" / "wasm-sib"
    _make_crate(
        sibling_dir,
        crate_name="wasm-sib",
        lib_rs="pub fn double(x: u32) -> u32 { x * 2 }\n",
    )
    (sibling_dir / "workshop.toml").write_text(
        '[rust]\ntargets = ["wasm32-unknown-unknown"]\n',
        encoding="utf-8",
    )
    (tmp_path / "Cargo.toml").write_text(
        '[workspace]\nresolver = "2"\n'
        'members = ["packages/wasm-rs", "packages/wasm-sib"]\n',
        encoding="utf-8",
    )
    subprocess.run(
        [str(rust.resolve_rust_tool(tmp_path, "cargo")), "generate-lockfile"],
        cwd=tmp_path,
        env=rust.rust_env(tmp_path),
        check=True,
    )

    pkg1 = Package(
        wasm_pkg_dir, "packages/wasm-rs", "wasm-rs", (), extensions=("rust",)
    )
    pkg2 = Package(
        sibling_dir, "packages/wasm-sib", "wasm-sib", (), extensions=("rust",)
    )
    run_step(PhaseContext(root=tmp_path, packages=(pkg1, pkg2)), _steps.build_cargo)

    # Breaking wasm32-only code fails `build.cargo` on the wasm32 target pass.
    (wasm_pkg_dir / "src" / "lib.rs").write_text(
        '#[cfg(target_arch = "wasm32")]\n'
        'compile_error!("broken on wasm32");\n'
        "pub fn sum(a: u32, b: u32) -> u32 { a + b }\n",
        encoding="utf-8",
    )
    with pytest.raises(
        Failed, match=r"cargo check --target wasm32-unknown-unknown exited"
    ):
        run_step(PhaseContext(root=tmp_path, packages=(pkg1,)), _steps.build_cargo)
