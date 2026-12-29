"""Tests for inheritable SPDX licenses, Rust MSRV, and toolchain fingerprinting."""

from __future__ import annotations

import tomllib
from pathlib import Path

from livery.workshop import PhaseContext, discover_packages
from livery.workshop._identity import identity, package_facts
from livery.workshop._influence import InputEntry, Inputs
from livery.workshop._license import (
    effective_license,
    effective_toolchain_version,
    license_and_metadata_problems,
    license_files_for,
    render_apache_license,
    render_mit_license,
    sync_licenses_and_metadata,
)
from livery.workshop._packages import verify_graph
from livery.workshop._proved import FingerprintContext, step_fingerprint
from livery.workshop._steps import StepRecord
from workshop_installed import skip_unless_installed


def _write_workspace(
    root: Path,
    root_toml: str,
    *,
    root_pyproject: bool = True,
) -> None:
    root.mkdir(parents=True, exist_ok=True)
    (root / "workshop.toml").write_text(root_toml, encoding="utf-8")
    if root_pyproject:
        (root / "pyproject.toml").write_text(
            '[project]\nname = "acme"\nversion = "0.0.1"\n'
            'readme = "README.md"\nlicense = "MIT"\n'
            'license-files = ["LICENSE"]\n',
            encoding="utf-8",
        )


def _write_py_pkg(root: Path, rel: str, name: str, extra_toml: str = "") -> Path:
    d = root / rel
    d.mkdir(parents=True, exist_ok=True)
    (d / "workshop.toml").write_text(extra_toml, encoding="utf-8")
    (d / "pyproject.toml").write_text(
        f'[project]\nname = "{name}"\nversion = "0.1.0"\n'
        'readme = "README.md"\nlicense = "MIT"\n'
        'license-files = ["LICENSE"]\n',
        encoding="utf-8",
    )
    (d / "LICENSE").write_text("old mit", encoding="utf-8")
    return d


def _write_rs_pkg(root: Path, rel: str, name: str, extra_toml: str = "") -> Path:
    d = root / rel
    d.mkdir(parents=True, exist_ok=True)
    (d / "workshop.toml").write_text(extra_toml, encoding="utf-8")
    (d / "Cargo.toml").write_text(
        f'[package]\nname = "{name}"\nversion = "0.1.0"\n'
        'edition = "2024"\nreadme = "README.md"\nlicense = "MIT"\n',
        encoding="utf-8",
    )
    (d / "LICENSE").write_text("old mit", encoding="utf-8")
    return d


def test_license_and_msrv_cascade_and_sync(tmp_path: Path) -> None:
    skip_unless_installed("python", "rust")
    ws = tmp_path / "ws"
    _write_workspace(
        ws,
        '[workspace]\nname = "acme"\ncopyright-year = "2026"\n'
        'authors = [{ name = "Acme Corp", email = "dev@acme.test" }]\n'
        'license = "MIT OR Apache-2.0"\n'
        'extensions = ["python", "rust"]\n'
        '\n[toolchain.rust]\nrust-version = "1.100"\n'
        '\n[subtrees."packages/apache"]\nlicense = "Apache-2.0"\n'
        '\n[subtrees."packages/prop"]\nlicense = "LicenseRef-Proprietary"\n',
    )
    py_dual = _write_py_pkg(ws, "packages/lib", "acme-lib")
    py_apache = _write_py_pkg(ws, "packages/apache/sub", "acme-apache")
    py_prop = _write_py_pkg(ws, "packages/prop/priv", "acme-priv")
    rs_dual = _write_rs_pkg(ws, "packages/rust/core", "acme-core")
    rs_override = _write_rs_pkg(
        ws,
        "packages/rust/old",
        "acme-old",
        'license = "MIT"\n[rust]\nrust-version = "1.95"\n',
    )

    pkgs = discover_packages(ws)
    assert license_files_for("MIT OR Apache-2.0") == ("LICENSE-MIT", "LICENSE-APACHE")
    assert license_files_for("Apache-2.0") == ("LICENSE",)
    assert license_files_for("MIT") == ("LICENSE",)

    # Before sync, drift problems are reported for root, py, and rust members.
    before = license_and_metadata_problems(ws, pkgs)
    assert any("LICENSE-MIT" in p for p in before)
    assert any(
        "packages/rust/core/Cargo.toml" in p and "rust-version" in p for p in before
    )
    assert any("packages/rust/old/Cargo.toml" in p and "1.95" in p for p in before)

    # First sync migrates everything cleanly; second sync is a complete no-op.
    written = sync_licenses_and_metadata(ws, pkgs)
    assert written
    assert sync_licenses_and_metadata(ws, pkgs) == []
    assert license_and_metadata_problems(ws, pkgs) == []
    verify_graph(ws)

    # Root switched to dual license and recorded LICENSE in $once.
    assert not (ws / "LICENSE").exists()
    assert (ws / "LICENSE-MIT").read_text("utf-8") == render_mit_license(
        "2026", "Acme Corp"
    )
    apache_text = (ws / "LICENSE-APACHE").read_text("utf-8")
    assert apache_text == render_apache_license("2026", "Acme Corp")
    assert "Copyright 2026 Acme Corp" in apache_text
    assert "Apache License" in apache_text
    assert "LICENSE" in (ws / ".workshop-rendered").read_text("utf-8")

    # Python package inherited dual license.
    py_data = tomllib.loads((py_dual / "pyproject.toml").read_text("utf-8"))
    assert py_data["project"]["license"] == "MIT OR Apache-2.0"
    assert py_data["project"]["license-files"] == ["LICENSE-MIT", "LICENSE-APACHE"]
    assert not (py_dual / "LICENSE").exists()

    # Subtree Apache-2.0 override wrote single LICENSE.
    ap_data = tomllib.loads((py_apache / "pyproject.toml").read_text("utf-8"))
    assert ap_data["project"]["license"] == "Apache-2.0"
    assert ap_data["project"]["license-files"] == ["LICENSE"]
    assert "Apache License" in (py_apache / "LICENSE").read_text("utf-8")

    # Custom/proprietary license leaves LICENSE text file alone while updating manifest.
    prop_data = tomllib.loads((py_prop / "pyproject.toml").read_text("utf-8"))
    assert prop_data["project"]["license"] == "LicenseRef-Proprietary"
    assert (py_prop / "LICENSE").read_text("utf-8") == "old mit"

    # Rust crates inherited license and MSRV, respecting per-package overrides.
    core_cargo = tomllib.loads((rs_dual / "Cargo.toml").read_text("utf-8"))
    assert core_cargo["package"]["license"] == "MIT OR Apache-2.0"
    assert core_cargo["package"]["rust-version"] == "1.100"
    old_cargo = tomllib.loads((rs_override / "Cargo.toml").read_text("utf-8"))
    assert old_cargo["package"]["license"] == "MIT"
    assert old_cargo["package"]["rust-version"] == "1.95"
    assert (rs_override / "LICENSE").is_file()
    assert not (rs_override / "LICENSE-MIT").exists()

    # Identity / package_facts expose effective values for starter templates.
    proj = identity(ws)
    assert proj["license"] == "MIT OR Apache-2.0"
    assert proj["license_files"] == ["LICENSE-MIT", "LICENSE-APACHE"]
    facts_core = package_facts(ws, rs_dual, project=proj)
    assert facts_core["license"] == "MIT OR Apache-2.0"
    assert facts_core["rust_version"] == "1.100"
    facts_old = package_facts(ws, rs_override, project=proj)
    assert facts_old["license"] == "MIT"
    assert facts_old["rust_version"] == "1.95"

    # Switching root back to MIT removes dual files cleanly.
    (ws / "workshop.toml").write_text(
        '[workspace]\nname = "acme"\ncopyright-year = "2026"\n'
        'authors = [{ name = "Acme Corp", email = "dev@acme.test" }]\n'
        'license = "MIT"\n'
        'extensions = ["python", "rust"]\n'
        '\n[toolchain.rust]\nrust-version = "1.101"\n',
        encoding="utf-8",
    )
    pkgs = discover_packages(ws)
    sync_licenses_and_metadata(ws, pkgs)
    assert license_and_metadata_problems(ws, pkgs) == []
    assert (ws / "LICENSE").is_file()
    assert not (ws / "LICENSE-MIT").exists()
    assert not (ws / "LICENSE-APACHE").exists()
    core_cargo = tomllib.loads((rs_dual / "Cargo.toml").read_text("utf-8"))
    assert core_cargo["package"]["rust-version"] == "1.101"
    assert core_cargo["package"]["license"] == "MIT"


def test_omitted_license_and_msrv_stay_unforced(tmp_path: Path) -> None:
    skip_unless_installed("python")
    ws = tmp_path / "ws"
    _write_workspace(ws, '[workspace]\nname = "acme"\nextensions = ["python"]\n')
    _write_py_pkg(ws, "packages/lib", "acme-lib")
    pkgs = discover_packages(ws)
    assert effective_license(ws) == "MIT"
    assert effective_toolchain_version(ws, "rust") == ""
    assert sync_licenses_and_metadata(ws, pkgs) == []
    assert license_and_metadata_problems(ws, pkgs) == []


def test_toolchain_rust_version_invalidates_rust_and_clippy_fingerprints_only(
    tmp_path: Path,
) -> None:
    skip_unless_installed("clippy", "python", "rust")
    ws = tmp_path / "ws"
    _write_workspace(
        ws,
        '[workspace]\nname = "acme"\nextensions = ["clippy", "python"]\n'
        '\n[toolchain.rust]\nrust-version = "1.100"\n',
    )
    _write_py_pkg(ws, "packages/pylib", "acme-pylib")
    _write_rs_pkg(ws, "packages/rslib", "acme-rslib")
    pkgs = discover_packages(ws)
    py_pkg = next(p for p in pkgs if p.path == "packages/pylib")
    rs_pkg = next(p for p in pkgs if p.path == "packages/rslib")

    clippy_step = StepRecord(
        step="clippy",
        phase="lint",
        run=lambda _ctx: None,
        extension="clippy",
        scope="package",
        extensions=("rust",),
        inputs=Inputs(reads=(InputEntry(category="source", suffixes=(".rs",)),)),
    )
    py_step = StepRecord(
        step="ruff",
        phase="lint",
        run=lambda _ctx: None,
        extension="python",
        scope="package",
        extensions=("python",),
        inputs=Inputs(reads=(InputEntry(category="source", suffixes=(".py",)),)),
    )

    def _fps() -> tuple[str, str, str, str]:
        ctx = PhaseContext(root=ws, packages=pkgs)
        cache = FingerprintContext.for_root(ws, pkgs)
        # Isolate the explicit [toolchain.<ext>] feed from raw workshop.toml hashing.
        cache._root_configs = ()
        return (
            step_fingerprint(clippy_step, ctx, rs_pkg.path, cache=cache),
            step_fingerprint(py_step, ctx, py_pkg.path, cache=cache),
            cache.toolchain_digest("rust"),
            cache.toolchain_digest("python"),
        )

    clippy_before, py_before, rust_tc_before, py_tc_before = _fps()
    assert rust_tc_before
    assert py_tc_before == ""

    # Bump root [toolchain.rust] rust-version -> clippy changes, python unchanged.
    (ws / "workshop.toml").write_text(
        '[workspace]\nname = "acme"\nextensions = ["clippy", "python"]\n'
        '\n[toolchain.rust]\nrust-version = "1.101"\n',
        encoding="utf-8",
    )
    clippy_after, py_after, rust_tc_after, py_tc_after = _fps()
    assert rust_tc_after != rust_tc_before
    assert py_tc_after == ""
    assert clippy_after != clippy_before
    assert py_after == py_before

    # Per-package [rust] rust-version override also changes clippy fingerprint.
    (rs_pkg.directory / "workshop.toml").write_text(
        '[rust]\nrust-version = "1.99"\n', encoding="utf-8"
    )
    clippy_pkg_override, py_pkg_override, _, _ = _fps()
    assert clippy_pkg_override != clippy_after
    assert py_pkg_override == py_before
