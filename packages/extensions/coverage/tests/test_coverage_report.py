"""Tests for language-agnostic ``fm coverage.report`` across measurer formats."""

from __future__ import annotations

from pathlib import Path

import pytest

from extensions_coverage_host import (
    _bind_coverage_sdk_host as _bind_coverage_sdk_host,
)
from livery.extensions.coverage import _floors, _format, _parts, _tasks
from livery.footman import Failed
from livery.workshop import discover_packages


def _make_multi_lang_workspace(tmp_path: Path) -> Path:
    root = tmp_path / "ws"
    (root / "workshop.toml").parent.mkdir(parents=True)
    (root / "workshop.toml").write_text(
        '[workspace]\nname = "demo"\nextensions = ["coverage", "python", "cpp"]\n',
        encoding="utf-8",
    )
    # Python package: one file with gaps (missed lines + target & exit branches),
    # one fully covered file, one non-source test file.
    py_pkg = root / "packages" / "alpha"
    (py_pkg / "src" / "alpha").mkdir(parents=True)
    (py_pkg / "tests").mkdir(parents=True)
    (py_pkg / "pyproject.toml").write_text(
        '[project]\nname = "demo-alpha"\n', encoding="utf-8"
    )
    (py_pkg / "src" / "alpha" / "mod.py").write_text(
        "def f(x):\n    if x:\n        return 1\n    return 2\n",
        encoding="utf-8",
    )
    (py_pkg / "src" / "alpha" / "clean.py").write_text("X = 1\n", encoding="utf-8")
    (py_pkg / "src" / "alpha" / "empty.py").write_text("# empty\n", encoding="utf-8")
    (py_pkg / "tests" / "test_mod.py").write_text("assert True\n", encoding="utf-8")

    # C++ native package: gcov indexed branches + Cobertura branch_counts.
    cpp_pkg = root / "packages" / "native"
    (cpp_pkg / "src").mkdir(parents=True)
    (cpp_pkg / "tests").mkdir(parents=True)
    (cpp_pkg / "CMakeLists.txt").write_text("project(cpp)\n", encoding="utf-8")
    (cpp_pkg / "src" / "calc.cpp").write_text(
        "int calc(int x) { return x > 0 ? 1 : -1; }\n", encoding="utf-8"
    )
    (cpp_pkg / "src" / "count.cpp").write_text(
        "int count(int x) { return x; }\n", encoding="utf-8"
    )

    # Empty measured python package with no reached source files.
    empty_pkg = root / "packages" / "quiet"
    (empty_pkg / "src" / "quiet").mkdir(parents=True)
    (empty_pkg / "tests").mkdir(parents=True)
    (empty_pkg / "pyproject.toml").write_text(
        '[project]\nname = "demo-quiet"\n', encoding="utf-8"
    )

    # Unmeasured native package (skipped in report).
    unmeasured_cpp = root / "packages" / "unmeasured"
    (unmeasured_cpp / "src").mkdir(parents=True)
    (unmeasured_cpp / "workshop.toml").write_text(
        'name = "unmeasured"\n', encoding="utf-8"
    )
    (root / "tests").mkdir()
    return root


def _write_union_fixture(root: Path) -> None:
    py_measurer = _format.Measurer(
        name="coverage.py",
        version="7.16.2",
        runtime="CPython 3.14",
        counts=_format.PRESENCE,
        branches=_format.TARGETS,
        judges=(_format.LINES, _format.BRANCHES),
    )
    cpp_measurer = _format.Measurer(
        name="gcov",
        version="14.0",
        runtime="gcc",
        counts=_format.COUNTS,
        branches=_format.INDEXES,
        judges=(_format.LINES,),
    )
    cobertura_measurer = _format.Measurer(
        name="cobertura",
        version="1.0",
        runtime="dotnet",
        counts=_format.COUNTS,
        branches=_format.NO_BRANCHES,
        judges=(_format.LINES,),
    )

    def _d(rel: str) -> str:
        return _format.digest((root / rel).read_bytes())

    mod_entry = _format.Entry(
        digest=_d("packages/alpha/src/alpha/mod.py"),
        statements=frozenset({1, 2, 3, 4}),
        counts={1: 1, 2: 1, 4: 1},
        branches=(
            _format.Branch(source=2, target=3, index=0, taken=0),
            _format.Branch(source=2, target=4, index=1, taken=1),
            _format.Branch(source=2, target=-1, index=2, taken=0),
            # Unexecuted source line branch must not appear as partial branch.
            _format.Branch(source=3, target=4, index=0, taken=0),
        ),
    )
    clean_entry = _format.Entry(
        digest=_d("packages/alpha/src/alpha/clean.py"),
        statements=frozenset({1}),
        counts={1: 1},
    )
    empty_entry = _format.Entry(
        digest=_d("packages/alpha/src/alpha/empty.py"),
        statements=frozenset(),
        counts={},
    )
    test_entry = _format.Entry(
        digest=_d("packages/alpha/tests/test_mod.py"),
        statements=frozenset({1}),
        counts={},
    )
    deleted_entry = _format.Entry(
        digest="0" * 40,
        statements=frozenset({1}),
        counts={},
    )
    calc_entry = _format.Entry(
        digest=_d("packages/native/src/calc.cpp"),
        statements=frozenset({1, 2}),
        counts={1: 1},
        branches=(
            _format.Branch(source=1, target=None, index=0, taken=1),
            _format.Branch(source=1, target=None, index=1, taken=0),
        ),
    )
    count_entry = _format.Entry(
        digest=_d("packages/native/src/count.cpp"),
        statements=frozenset({1, 2}),
        counts={1: 1, 2: 1},
        branch_counts=((1, 2, 1), (2, 2, 2)),
    )

    combined = _format.Combined(
        files={
            "packages/alpha/src/alpha/mod.py": _format.Merged(
                py_measurer, mod_entry, ()
            ),
            "packages/alpha/src/alpha/clean.py": _format.Merged(
                py_measurer, clean_entry, ()
            ),
            "packages/alpha/src/alpha/empty.py": _format.Merged(
                py_measurer, empty_entry, ()
            ),
            "packages/alpha/tests/test_mod.py": _format.Merged(
                py_measurer, test_entry, ()
            ),
            "packages/alpha/src/alpha/deleted.py": _format.Merged(
                py_measurer, deleted_entry, ()
            ),
            "packages/native/src/calc.cpp": _format.Merged(
                cpp_measurer, calc_entry, ()
            ),
            "packages/native/src/count.cpp": _format.Merged(
                cobertura_measurer, count_entry, ()
            ),
        },
        contexts=(),
        left_out=(),
    )
    _parts.write_union(root, combined, units=("packages/alpha", "packages/native"))


def test_coverage_report_across_languages_filters_and_refusals(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """`fm coverage.report` formats gaps for Python, C++ gcov, and Cobertura parts."""
    root = _make_multi_lang_workspace(tmp_path)
    packages = discover_packages(root)
    ws_pkgs = (*packages, discover_packages(root)[0])  # checked with normal list below
    del ws_pkgs

    # 1. Refusal when nothing is measured yet.
    with pytest.raises(Failed, match="nothing measured here"):
        _floors.format_report(root, packages)

    # Native-only workspace with no measured parts also refuses cleanly.
    native_only = tuple(p for p in packages if p.path == "packages/unmeasured")
    with pytest.raises(Failed, match="nothing measured here"):
        _floors.format_report(root, native_only)

    # 2. Write multi-language union fixture and inspect full workspace report.
    _write_union_fixture(root)
    from livery.workshop._packages import workspace_suite

    ws_suite = workspace_suite(root)
    all_suites = (*packages, ws_suite) if ws_suite is not None else packages

    lines = _floors.format_report(root, all_suites)
    joined = "\n".join(lines)
    # Python target + exit branches and missed line 3 reported; clean.py hidden.
    assert "packages/alpha/src/alpha/mod.py" in joined
    assert "[coverage.py]" in joined
    assert "lines 3; branches 2->3, 2->exit" in joined
    assert "clean.py" not in joined
    assert "test_mod.py" not in joined
    # C++ gcov indexed branch (#1) and Cobertura branch count (1/2) both reported.
    assert "packages/native/src/calc.cpp" in joined
    assert "[gcov]" in joined
    assert "lines 2; branches 1#1" in joined
    assert "packages/native/src/count.cpp" in joined
    assert "[cobertura]" in joined
    assert "branches 1 (1/2)" in joined
    # Measured package with no gaps prints concise clean summary with 0 statements note.
    assert (
        "packages/quiet: 100.0% (0/0, 0 statements) - no missing lines or branches"
        in joined
    )
    # Unmeasured native package is omitted.
    assert "packages/unmeasured" not in joined

    # 3. --all-files includes 100% covered files.
    all_lines = "\n".join(_floors.format_report(root, all_suites, all_files=True))
    assert "packages/alpha/src/alpha/clean.py" in all_lines
    assert "covered" in all_lines

    # 4. Path filters: package path (with ./ prefix), single file path, clean package,
    #    and unmatched path refusal.
    pkg_lines = "\n".join(
        _floors.format_report(root, all_suites, paths=("./packages/alpha/",))
    )
    assert "packages/alpha/src/alpha/mod.py" in pkg_lines
    assert "packages/native" not in pkg_lines

    file_lines = "\n".join(
        _floors.format_report(
            root,
            all_suites,
            paths=("packages/alpha/src/alpha/clean.py",),
            all_files=True,
        )
    )
    assert "clean.py" in file_lines
    assert "mod.py" not in file_lines

    quiet_lines = "\n".join(
        _floors.format_report(
            root, all_suites, paths=("packages/quiet", "packages/alpha")
        )
    )
    assert "packages/quiet: 100.0%" in quiet_lines
    assert "packages/alpha:" in quiet_lines

    with pytest.raises(Failed, match="no measured package or source file matches"):
        _floors.format_report(
            root, all_suites, paths=("packages/alpha/src/alpha/nope.py",)
        )
    with pytest.raises(Failed, match="no measured package or source file matches"):
        _floors.format_report(root, all_suites, paths=("packages/does-not-exist",))

    # 5. Task verb `fm coverage.report` prints the formatted lines.
    monkeypatch.setattr(_tasks, "find_workspace_root", lambda _start: root)
    _tasks.coverage_report("packages/native")
    out = capsys.readouterr().out
    assert "packages/native/src/calc.cpp" in out
    assert "packages/native/src/count.cpp" in out


def test_rust_build_rs_excluded_from_coverage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cargo build scripts (``build.rs``) never dilute runtime Rust coverage."""
    from types import SimpleNamespace

    from livery.workshop_sdk import Package

    monkeypatch.setattr(
        "livery.workshop._categories.category_of",
        lambda _pkg, rel: SimpleNamespace(
            name="source" if str(rel).endswith(".rs") else "other"
        ),
    )

    root = tmp_path / "ws"
    (root / "workshop.toml").parent.mkdir(parents=True)
    (root / "workshop.toml").write_text(
        '[workspace]\nname = "demo"\nextensions = ["coverage"]\n',
        encoding="utf-8",
    )
    crate = root / "packages" / "crate"
    (crate / "src").mkdir(parents=True)
    (crate / "crates" / "sub" / "src").mkdir(parents=True)
    (crate / "workshop.toml").write_text(
        'name = "demo-crate"\n'
        "[categories]\n"
        'source = ["src/**", "build.rs", "crates/*/src/**", "crates/*/build.rs"]\n',
        "utf-8",
    )
    (crate / "Cargo.toml").write_text('[package]\nname = "demo-crate"\n', "utf-8")
    lib_rs = crate / "src" / "lib.rs"
    lib_rs.write_text("pub fn add(a: i32, b: i32) -> i32 { a + b }\n", "utf-8")
    (crate / "build.rs").write_text('fn main() { println!("hi"); }\n', "utf-8")
    (crate / "crates" / "sub" / "build.rs").write_text(
        'fn main() { println!("sub"); }\n', "utf-8"
    )
    (crate / "crates" / "sub" / "src" / "lib.rs").write_text(
        "pub fn one() -> i32 { 1 }\n", "utf-8"
    )
    measurer = _format.Measurer(
        name="llvm-cov",
        version="",
        runtime="",
        counts=_format.COUNTS,
        branches=_format.INDEXES,
        judges=(_format.LINES,),
    )
    files = {
        "packages/crate/src/lib.rs": _format.Merged(
            measurer,
            _format.Entry(
                digest=_format.digest(lib_rs.read_bytes()),
                statements=frozenset({1}),
                counts={1: 1},
            ),
            (),
        ),
        "packages/crate/crates/sub/src/lib.rs": _format.Merged(
            measurer,
            _format.Entry(
                digest=_format.digest(
                    (crate / "crates" / "sub" / "src" / "lib.rs").read_bytes()
                ),
                statements=frozenset({1}),
                counts={1: 1},
            ),
            (),
        ),
        "packages/crate/build.rs": _format.Merged(
            measurer,
            _format.Entry(
                digest=_format.digest((crate / "build.rs").read_bytes()),
                statements=frozenset({1}),
                counts={1: 0},
            ),
            (),
        ),
    }
    packages = (
        Package(
            directory=crate,
            path="packages/crate",
            name="demo-crate",
            depends=(),
            extensions=("rust",),
        ),
    )
    figs = _floors.package_figures(root, files, ("packages/crate",), packages)
    assert figs == {"packages/crate": _floors.PackageFigure(100.0, 2, 2)}
    assert not _floors._is_measured_source(packages[0], "build.rs")
    assert not _floors._is_measured_source(packages[0], "crates/sub/build.rs")
    assert _floors._is_measured_source(packages[0], "src/lib.rs")
    _parts.write_union(
        root,
        _format.Combined(
            files=files,
            contexts=(),
            left_out=(),
        ),
        units=("packages/crate",),
    )
    report = "\n".join(_floors.format_report(root, packages))
    assert "packages/crate: 100.0%" in report
    assert "build.rs" not in report
    assert _floors.enforce_coverage(root, packages) == {"packages/crate": 100.0}
