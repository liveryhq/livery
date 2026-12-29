# Seeded from the python-library template at
# birth; this file is the workspace's own. Edit it directly:
# nothing rewrites it.
"""The package imports, carries its version, and pins its surface."""

from __future__ import annotations

import os
from pathlib import Path

import livery.extensions.rust as package
from livery.extensions.rust import _manifest, _toolchain
from livery.workshop import Package


def test_imports_and_carries_a_version() -> None:
    from importlib.metadata import version

    assert package.__version__ == version("livery-extensions-rust")


def test_the_public_surface_is_pinned() -> None:
    assert set(package.__all__) == {
        "CargoCrate",
        "CargoNarrowPlan",
        "CargoTarget",
        "DEFAULT_STATE_REL",
        "FORBIDDEN_TOOLCHAIN_FILES",
        "RECEIPT_REL",
        "RestoreResult",
        "ToolchainReceipt",
        "__version__",
        "apply_allow_features_guard",
        "apply_coverage_env",
        "cargo_lock_affected",
        "cargo_unstable_cli_args",
        "cargo_workspace_locks",
        "check_no_rustup_files",
        "collect_target_dep_footprints",
        "crate_name_of",
        "crate_names_of",
        "declare_requirement",
        "declare_test_requirement",
        "declared_unstable_cargo_flags",
        "depinfo_to_footprint",
        "digest_rust_source_piece",
        "discover_cargo_crates",
        "discover_cargo_members",
        "discover_cfg_test_mod_files",
        "ensure_toolchain_receipt",
        "has_lib_target",
        "narrow_cargo_targets",
        "parse_depinfo",
        "primary_cargo_dir",
        "raise_floors",
        "read_toolchain_receipt",
        "render_cargo_config",
        "render_workspace_cargo_toml",
        "resolve_rust_tool",
        "restore_cargo_inputs",
        "rust_env",
        "rust_toolchain_env",
        "snapshot_cargo_inputs",
        "split_rust_pieces",
        "stale_cargo_lock",
        "stamp",
        "update_cargo_lock",
        "verify_split_object_equivalence",
        "write_cargo_lock",
    }


def test_pyo3_python_env_current_version_yield_and_raise_floors(
    tmp_path: Path,
) -> None:
    """``rust_env`` sets ``PYO3_PYTHON``, python yields, ``raise_floors`` updates."""
    from unittest.mock import patch

    py_exe = tmp_path / ".venv" / "bin" / "python"
    py_exe.parent.mkdir(parents=True)
    with (
        patch.object(_toolchain, "rust_toolchain_env", return_value={}),
        patch("livery.workshop.venv_python", return_value=py_exe),
    ):
        assert "PYO3_PYTHON" not in _toolchain.rust_env(tmp_path)
    py_exe.write_text("", encoding="utf-8")
    with (
        patch.object(_toolchain, "rust_toolchain_env", return_value={}),
        patch("livery.workshop.venv_python", return_value=py_exe),
    ):
        env = _toolchain.rust_env(tmp_path)
    assert env["PYO3_PYTHON"] == str(py_exe)
    assert env["LLVM_PROFILE_FILE"] == os.devnull
    with (
        patch.object(
            _toolchain,
            "rust_toolchain_env",
            return_value={"LLVM_PROFILE_FILE": "/custom/prof"},
        ),
        patch("livery.workshop.venv_python", return_value=py_exe),
    ):
        assert _toolchain.rust_env(tmp_path)["LLVM_PROFILE_FILE"] == "/custom/prof"

    (tmp_path / "workshop.toml").write_text(
        '[workspace]\nextensions = ["maturin", "rust"]\n', encoding="utf-8"
    )
    pkg_dir = tmp_path / "packages" / "ext"
    (pkg_dir / "src").mkdir(parents=True)
    (pkg_dir / "pyproject.toml").write_text(
        '[project]\nname = "ext"\nversion = "0.1.0"\n'
        '[build-system]\nrequires = ["maturin"]\nbuild-backend = "maturin"\n',
        encoding="utf-8",
    )
    (pkg_dir / "Cargo.toml").write_text(
        '[package]\nname = "ext_rs"\nversion = "0.1.0"\n'
        '[dependencies]\nacme_core = { path = "../core", version = "0.1.0" }\n',
        encoding="utf-8",
    )
    core_dir = tmp_path / "packages" / "core"
    (core_dir / "src").mkdir(parents=True)
    (core_dir / "Cargo.toml").write_text(
        '[package]\nname = "acme_core"\nversion = "0.2.0"\n', encoding="utf-8"
    )
    ext = Package(
        directory=pkg_dir,
        path="packages/ext",
        name="ext",
        depends=(),
        extensions=("maturin", "python", "rust"),
    )
    assert _manifest.current_version(ext) == ""
    assert _manifest.raise_floors(ext, {}) == []
    ghost = Package(
        directory=tmp_path / "packages" / "ghost",
        path="packages/ghost",
        name="ghost",
        depends=(),
        extensions=("python",),
    )
    assert _manifest.raise_floors(ghost, {"packages/core": "0.2.0"}) == []
    ghost_rs = Package(
        directory=tmp_path / "other-ws" / "packages" / "ghost_rs",
        path="packages/ghost_rs",
        name="ghost-rs",
        depends=(),
        extensions=("rust",),
    )
    ghost_rs.directory.mkdir(parents=True)
    with patch.object(_manifest, "primary_cargo_dir", return_value=ghost_rs.directory):
        assert _manifest.raise_floors(ghost_rs, {"packages/core": "0.2.0"}) == []

    # Same version / unknown dep / self skipped cleanly without modifying Cargo.toml.
    assert (
        _manifest.raise_floors(
            ext,
            {"packages/ext": "0.9.0", "packages/missing": "0.1.0"},
        )
        == []
    )
    changed = _manifest.raise_floors(ext, {"packages/core": "0.2.0"})
    assert changed == ["Cargo.toml"]
    assert 'version = "0.2.0"' in (pkg_dir / "Cargo.toml").read_text("utf-8")


def test_has_lib_target_respects_doctest_and_crate_type(tmp_path: Path) -> None:
    """``cdylib``/``staticlib``-only and ``doctest = false`` libs skip doctests."""
    cases = (
        ('[package]\nname = "a"\nversion = "0.1.0"\n[lib]\ndoctest = false\n', False),
        (
            '[package]\nname = "b"\nversion = "0.1.0"\n'
            '[lib]\ncrate-type = ["cdylib"]\n',
            False,
        ),
        (
            '[package]\nname = "c"\nversion = "0.1.0"\n'
            '[lib]\ncrate-type = ["staticlib"]\n',
            False,
        ),
        (
            '[package]\nname = "d"\nversion = "0.1.0"\n'
            '[lib]\ncrate-type = ["cdylib", "rlib"]\n',
            True,
        ),
        ('[package]\nname = "e"\nversion = "0.1.0"\n[lib]\n', True),
    )
    for idx, (toml_text, expected) in enumerate(cases):
        pkg_dir = tmp_path / "packages" / f"p{idx}"
        pkg_dir.mkdir(parents=True)
        (pkg_dir / "Cargo.toml").write_text(toml_text, encoding="utf-8")
        pkg = Package(
            directory=pkg_dir,
            path=f"packages/p{idx}",
            name=f"p{idx}",
            depends=(),
            extensions=("rust",),
        )
        assert _manifest.has_lib_target(pkg) is expected
