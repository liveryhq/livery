"""Coverage reduction tests and guarded live toolchain tests for ``maturin``."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import livery.extensions.coverage as coverage
import livery.footman as footman
from extensions_maturin_host import _bind_maturin_sdk_host as _bind_maturin_sdk_host
from livery.extensions.coverage import _floors as cov_floors
from livery.extensions.coverage import _format as cov_format
from livery.extensions.coverage import _pages as cov_pages
from livery.extensions.maturin import _coverage
from livery.footman import Failed
from livery.workshop import Package, discover_packages


def _make_pkg_with_rs(
    root: Path, *, name: str = "acme-ext", rel: str = "ext"
) -> Package:
    (root / "workshop.toml").write_text(
        '[workspace]\nname = "acme"\nextensions = ["coverage", "maturin", "pytest"]\n',
        encoding="utf-8",
    )
    pkg_dir = root / "packages" / rel
    (pkg_dir / "src" / "acme" / "ext").mkdir(parents=True)
    (pkg_dir / "tests").mkdir(parents=True)
    (pkg_dir / "workshop.toml").write_text(
        '[coverage]\nfloor = 50\n[maturin]\nwheel-platforms = ["ubuntu-latest"]\n',
        encoding="utf-8",
    )
    (pkg_dir / "pyproject.toml").write_text(
        '[build-system]\nrequires = ["maturin>=1.8,<2"]\nbuild-backend = "maturin"\n'
        f'[project]\nname = "{name}"\nversion = "0.1.0"\n'
        '[tool.maturin]\nmodule-name = "acme.ext._native"\n',
        encoding="utf-8",
    )
    (pkg_dir / "Cargo.toml").write_text(
        f'[package]\nname = "{name.replace("-", "_")}_native"\n'
        'version = "0.1.0"\nedition = "2024"\npublish = false\n'
        '[lib]\ncrate-type = ["cdylib"]\n',
        encoding="utf-8",
    )
    (pkg_dir / "src" / "lib.rs").write_text(
        "pub fn double(x: i32) -> i32 {\n    x * 2\n}\n"
        "pub fn unused(x: i32) -> i32 {\n    x + 1\n}\n",
        encoding="utf-8",
    )
    (pkg_dir / "src" / "acme" / "ext" / "__init__.py").write_text(
        "def py_double(x: int) -> int:\n    return x * 2\n", encoding="utf-8"
    )
    (pkg_dir / "src" / "acme" / "ext" / "_native.abi3.so").write_bytes(b"ELF")
    return discover_packages(root)[0]


def _llvm_export_payload(rs_file: Path) -> str:
    payload = {
        "data": [
            {
                "files": [
                    {
                        "filename": str(rs_file.resolve()),
                        "segments": [
                            [1, 1, 1, True, True, False],
                            [3, 2, 1, True, False, False],
                            [4, 1, 0, True, True, False],
                            [6, 2, 0, True, False, False],
                        ],
                    }
                ],
                "functions": [
                    {
                        "name": "_ZN4acme6double17h0000000000000000E",
                        "count": 1,
                        "filenames": [str(rs_file.resolve())],
                        "regions": [[1, 1, 3, 2, 1, 0, 0, 0]],
                    },
                    {
                        "name": "_ZN4acme6unused17h0000000000000000E",
                        "count": 0,
                        "filenames": [str(rs_file.resolve())],
                        "regions": [[4, 1, 6, 2, 0, 0, 0, 0]],
                    },
                ],
            }
        ]
    }
    return json.dumps(payload)


def test_test_env_arms_llvm_profile_file_only_when_measured(tmp_path: Path) -> None:
    """``test_env`` arms ``LLVM_PROFILE_FILE`` only when measured for maturin."""
    pkg = _make_pkg_with_rs(tmp_path)
    (provider,) = _coverage.test_env_provider(tmp_path)
    assert provider(tmp_path, (pkg,), False) == {}
    armed = _coverage.test_env(tmp_path, (pkg,), True)
    assert "LLVM_PROFILE_FILE" in armed
    assert (tmp_path / _coverage.PROFRAW_REL).is_dir()

    plain_root = tmp_path / "plain-ws"
    (plain_root / "packages" / "p" / "src").mkdir(parents=True)
    (plain_root / "workshop.toml").write_text(
        '[workspace]\nname = "p"\nextensions = ["python"]\n', encoding="utf-8"
    )
    (plain_root / "packages" / "p" / "workshop.toml").write_text(
        'name = "p"\n', encoding="utf-8"
    )
    (plain_root / "packages" / "p" / "pyproject.toml").write_text(
        '[project]\nname = "p"\nversion = "0.1.0"\n', encoding="utf-8"
    )
    plain = discover_packages(plain_root)[0]
    assert _coverage.test_env(plain_root, (plain,), True) == {}


def test_maturin_llvm_reduces_profraw_and_renders_combined_python_and_rust_page(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Python and Rust LLVM parts combine into figures and ONE HTML coverage page."""
    pkg = _make_pkg_with_rs(tmp_path)
    rs_file = pkg.directory / "src" / "lib.rs"
    py_file = pkg.directory / "src" / "acme" / "ext" / "__init__.py"

    bin_dir = tmp_path / "llvm-bin"
    bin_dir.mkdir()
    for name in ("llvm-profdata", "llvm-cov", "llvm-cxxfilt"):
        p = bin_dir / (f"{name}.exe" if sys.platform == "win32" else name)
        p.write_text("", encoding="utf-8")
    from livery.toolroom import Env, ToolReceipt

    Env.for_project(tmp_path).write_receipts(
        {
            "llvm_tools": ToolReceipt(
                tool="llvm_tools",
                version="1.0.0",
                host="macos-arm64",
                kind="download",
                mode="path",
                digest="sha256:" + "0" * 64,
                tool_dir=str(bin_dir),
                paths=(str(bin_dir),),
                env={},
                entry_points=(),
                source="store",
                answered="",
                stamp=None,
            )
        },
        host="macos-arm64",
    )

    llvm_json = _llvm_export_payload(rs_file)

    def _fake_run(argv: list[str], **_kw: Any) -> SimpleNamespace:
        tool_name = Path(argv[0]).stem
        if tool_name == "llvm-profdata":
            out = Path(argv[argv.index("-o") + 1])
            out.write_bytes(b"PROFDATA")
            return SimpleNamespace(code=0, stdout="", stderr="")
        if tool_name == "llvm-cov":
            return SimpleNamespace(code=0, stdout=llvm_json, stderr="")
        if tool_name == "llvm-cxxfilt":
            return SimpleNamespace(
                code=0, stdout="acme::double\nacme::unused\n", stderr=""
            )
        return SimpleNamespace(code=1, stdout="", stderr="")

    monkeypatch.setattr(footman, "run", _fake_run)

    flat = tmp_path / _coverage.PROFRAW_REL
    flat.mkdir(parents=True, exist_ok=True)
    (flat / "123-0.profraw").write_bytes(b"RAW")
    item_dir = (
        tmp_path / _coverage.ITEM_COVERAGE_ROOT / "packages-ext-tests-test_x-py--test_a"
    )
    item_dir.mkdir(parents=True)
    (item_dir / "item.txt").write_text(
        "packages/ext/tests/test_x.py::test_a", encoding="utf-8"
    )
    (item_dir / "rust-123-0.profraw").write_bytes(b"RAW2")

    measurer = _coverage.measurers(tmp_path)["maturin"]
    left_parts = measurer.left(tmp_path)
    leg_parts = measurer.leg(
        tmp_path,
        [
            {
                "unit": "packages/ext",
                "within": ["packages/ext"],
                "tests": "packages/ext/tests",
            },
            {"unit": "packages/other", "within": ["packages/other"]},
        ],
    )
    assert len(left_parts) == 1
    assert len(leg_parts) == 2
    assert "packages/ext/src/lib.rs" in leg_parts[0]["files"]
    assert leg_parts[1]["files"] == {}

    # Combine Python part + Rust LLVM part and check merged figures + ONE HTML page.
    py_reading = coverage.Reading()
    py_reading.lines[1] = 1
    py_reading.lines[2] = 1
    py_reading.add_context("packages/ext/tests/test_x.py::test_a")
    py_part = coverage.build_part(
        tmp_path,
        "packages/ext",
        {py_file.relative_to(tmp_path).as_posix(): py_reading},
        "coverage.py",
    )
    decoded = [
        cov_format.decode(raw, source=pkg.path) for raw in (*left_parts, py_part)
    ]
    digests = {
        rel: cov_format.digest((tmp_path / rel).read_bytes())
        for rel in (
            py_file.relative_to(tmp_path).as_posix(),
            rs_file.relative_to(tmp_path).as_posix(),
        )
    }
    merged = cov_format.merge(decoded, digests)
    figs = cov_floors.figures(
        tmp_path, merged.files, tuple(p.unit for p in decoded), (pkg,)
    )
    assert "packages/ext" in figs
    assert 0.0 < figs["packages/ext"] < 100.0

    # Write local parts so render_coverage_pages gathers Python + Rust onto 1 page.
    from livery.workshop._extensions import mount_extensions
    from livery.workshop._steps import restore, snapshot

    py_part_dir = tmp_path / ".workshop" / "coverage" / "parts" / "coverage.py"
    py_part_dir.mkdir(parents=True, exist_ok=True)
    (py_part_dir / "ext.json").write_text(json.dumps(py_part), encoding="utf-8")
    state = snapshot()
    try:
        mount_extensions(tmp_path)
        drawn = cov_pages.render_coverage_pages(tmp_path, (pkg,), merged=False)
    finally:
        restore(state)
    assert drawn == [pkg.member]
    pkg_html = (pkg.directory / "htmlcov" / "index.html").read_text("utf-8")
    assert "src/acme/ext/__init__.py" in pkg_html
    assert "src/lib.rs" in pkg_html

    monkeypatch.setattr(
        footman,
        "run",
        lambda _argv, **_kw: SimpleNamespace(code=3, stdout="", stderr="corrupt"),
    )
    with pytest.raises(Failed, match="llvm-profdata merge exited 3"):
        measurer.left(tmp_path)


def test_strip_pyo3_pymethod_stubs_covers_all_branches(tmp_path: Path) -> None:
    """``_strip_pyo3_pymethod_stubs`` drops dead 1-char stubs, keeping live code."""
    assert _coverage.llvm_filters(_make_pkg_with_rs(tmp_path)) == (
        _coverage._strip_pyo3_pymethod_stubs,
    )
    assert _coverage._strip_pyo3_pymethod_stubs('{"data":[]}') == '{"data":[]}'
    assert (
        _coverage._strip_pyo3_pymethod_stubs("not json __pymethod_")
        == "not json __pymethod_"
    )
    only_live = json.dumps(
        {
            "data": [
                {
                    "files": [],
                    "functions": [
                        {
                            "name": "_RNvPyRaw19___pymethod_live__",
                            "count": 1,
                            "filenames": ["src/raw.rs"],
                            "regions": [[10, 12, 10, 13, 1, 0, 0, 0]],
                        }
                    ],
                }
            ]
        }
    )
    assert _coverage._strip_pyo3_pymethod_stubs(only_live) == only_live

    payload = {
        "data": [
            {
                "files": [
                    {
                        "filename": "src/raw.rs",
                        "segments": [
                            [10, 12, 0, True, True, False],
                            [10, 13, 0, False, False, False],
                            [12, 12, 0, True, True, False],
                            [12, 13, 0, False, False, False],
                            [20, 5, 3, True, True, False],
                            [21, 6, 0, False, False, False],
                        ],
                        "branches": [],
                    },
                    {
                        "filename": "src/other.rs",
                        "segments": [[1, 1, 1, True, True, False]],
                        "branches": [],
                    },
                ],
                "functions": [
                    {
                        "name": "_RNvPyRaw19___pymethod_decode__",
                        "count": 0,
                        "filenames": ["src/raw.rs"],
                        "regions": [[10, 12, 10, 13, 0, 0, 0, 0]],
                    },
                    {
                        "name": "_RNvPyRaw19___pymethod_shared__",
                        "count": 0,
                        "filenames": ["src/raw.rs"],
                        "regions": [[12, 12, 12, 13, 0, 0, 0, 0]],
                    },
                    {
                        "name": "_RNvPyRaw19___pymethod_called__",
                        "count": 2,
                        "filenames": ["src/raw.rs"],
                        "regions": [[12, 12, 12, 13, 2, 0, 0, 0]],
                    },
                    {
                        "name": "_RNvPyRaw6decode",
                        "count": 3,
                        "filenames": ["src/raw.rs"],
                        "regions": [[20, 5, 21, 6, 3, 0, 0, 0], []],
                    },
                    {
                        "name": "_RNvPyRaw19___pymethod_multi__",
                        "count": 0,
                        "filenames": ["src/raw.rs"],
                        "regions": [[20, 5, 21, 6, 0, 0, 0, 0]],
                    },
                ],
            }
        ]
    }
    cleaned = _coverage._strip_pyo3_pymethod_stubs(json.dumps(payload))
    reading = coverage.from_llvm_json(cleaned)["src/raw.rs"]
    assert 10 not in reading.lines
    assert (10, 12, 10, 13) not in reading.ranges
    assert all("decode__" not in name for name, _line in reading.functions)
    assert reading.lines[12] == 0
    assert (12, 12, 12, 13) in reading.ranges
    assert reading.lines[20] == 3
    assert any("PyRaw6decode" in name for name, _line in reading.functions)
