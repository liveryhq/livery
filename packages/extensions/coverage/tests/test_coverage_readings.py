"""Direct coverage for native reading reduction, Rust demangling, and exports."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

import livery.extensions.coverage as cov_pkg
from livery.extensions.coverage import (
    FORMAT,
    MEASURERS,
    PARTS,
    THROW,
    Reading,
    demangle,
    demangle_rust_symbol,
    from_cobertura,
    from_gcov_json,
    from_llvm_json,
    relativise,
    remove_parts,
    within,
    write_part,
)
from livery.extensions.coverage._parts import read_part
from livery.footman import Failed
from livery.workshop import Package


def test_public_lazy_exports_and_missing_attribute() -> None:
    assert PARTS == ".workshop/coverage/parts"
    assert FORMAT == 3
    assert THROW == "throw"
    assert "llvm" in MEASURERS
    assert callable(from_llvm_json)
    assert callable(write_part)
    with pytest.raises(AttributeError, match="has no attribute 'no_such_helper'"):
        _ = cov_pkg.no_such_helper


def test_reading_add_and_context_merge() -> None:
    first = Reading(
        lines={1: 2, 2: 0},
        excluded={10},
        branches={(1, 0): (1, ""), (1, 1): (0, "throw")},
        branch_counts={2: (2, 1)},
        functions={("f", 1): (2, 1)},
        ranges={(1, 1, 1, 5): 2},
    )
    first.add_context("unit")
    second = Reading(
        lines={0: 1, 1: 3, 2: 1},
        excluded={11},
        branches={(1, 0): (2, ""), (1, 1): (1, "")},
        branch_counts={2: (4, 2)},
        functions={("f", 1): (3, 2)},
        ranges={(1, 1, 1, 5): 1, (2, 1, 2, 4): 1},
    )
    second.add_context("alpha")
    first.add(second)

    assert first.lines == {0: 1, 1: 5, 2: 1}
    assert first.excluded == {10, 11}
    assert first.branches == {(1, 0): (3, ""), (1, 1): (1, "throw")}
    assert first.branch_counts == {2: (4, 2)}
    assert first.functions == {("f", 1): (3, 3)}
    assert first.ranges == {(1, 1, 1, 5): 3, (2, 1, 2, 4): 1}
    assert first.reached == {1: {"unit", "alpha"}, 2: {"alpha"}}


def test_gcov_and_cobertura_readers_and_refusals(tmp_path: Path) -> None:
    with pytest.raises(Failed, match="not JSON"):
        from_gcov_json("bad")
    with pytest.raises(Failed, match="no files table"):
        from_gcov_json("{}")
    with pytest.raises(Failed, match="not XML"):
        from_cobertura("<bad")

    assert from_gcov_json("   \n") == {}

    gcov_doc = json.dumps(
        {
            "files": [
                "skip",
                {"file": "", "lines": []},
                {"file": "no-lines.cpp", "lines": "bad"},
                {
                    "file": "a.cpp",
                    "lines": [
                        "skip",
                        {"count": 1},
                        {
                            "line_number": 3,
                            "count": 2,
                            "branches": ["skip", {"count": 1, "throw": True}],
                        },
                    ],
                    "functions": [
                        "skip",
                        {"name": "", "start_line": 1},
                        {"name": "zero", "start_line": 0},
                        {
                            "name": "_Z1fv",
                            "demangled_name": "f()",
                            "start_line": 2,
                            "end_line": 1,
                            "execution_count": 2,
                        },
                    ],
                },
            ]
        }
    )
    gcov_read = from_gcov_json(gcov_doc + "\n\n" + gcov_doc)
    assert gcov_read["a.cpp"].lines == {3: 4}
    assert gcov_read["a.cpp"].branches == {(3, 1): (2, "throw")}
    assert gcov_read["a.cpp"].functions == {("f()", 2): (2, 4)}

    cobertura_doc = (
        '<?xml version="1.0"?><coverage><sources><source>D:\\repo</source></sources>'
        '<packages><package name="p"><classes>'
        '<class name="empty"><lines/></class>'
        '<class name="abs.cpp" filename="D:\\repo\\src\\abs.cpp">'
        '<lines><line number="1" hits="0"/></lines></class>'
        '<class name="x.cpp" filename="src\\x.cpp"><methods>'
        '<method><lines><line number="2" hits="1"/></lines></method>'
        '<method name="m" signature="(int)">'
        '<lines><line number="2" hits="1"/><line number="bad" hits="1"/></lines>'
        "</method></methods>"
        '<lines><line number="2" hits="1" branch="true"'
        ' condition-coverage="50% (1/2)"/>'
        '<line number="bad" hits="1"/><line number="4" hits="0"/></lines>'
        "</class></classes></package></packages></coverage>"
    )
    cob_read = from_cobertura(cobertura_doc)["D:\\repo\\src\\x.cpp"]
    assert cob_read.lines == {2: 1, 4: 0}
    assert cob_read.branch_counts == {2: (2, 1)}
    assert cob_read.functions == {("m(int)", 2): (2, None)}

    root = tmp_path / "ws"
    (root / "packages" / "p" / "src").mkdir(parents=True)
    (root / "packages" / "p" / "src" / "x.cpp").write_text(
        "int f() {}\n", encoding="utf-8"
    )
    cob_read.reached = {0: {"unit"}, 2: set()}
    cob_read.excluded = {4, 5}
    part_path = write_part(
        root, "packages/p", {"packages/p/src/x.cpp": cob_read}, "msvc"
    )
    loaded = read_part(part_path, root)
    assert loaded.files["packages/p/src/x.cpp"].excluded == {5}
    assert loaded.files["packages/p/src/x.cpp"].branch_counts == ((2, 2, 1),)
    remove_parts(root, "packages/p")
    assert not part_path.exists()


def test_llvm_json_edge_cases_generics_and_coverage_off(tmp_path: Path) -> None:
    with pytest.raises(Failed, match="llvm-cov printed no JSON export"):
        from_llvm_json("not json")
    with pytest.raises(Failed, match="no data table"):
        from_llvm_json("{}")

    payload = {
        "data": [
            "not-dict",
            {
                "files": [
                    "not-dict",
                    {"segments": []},
                    {
                        "filename": "packages/c/src/lib.rs",
                        "segments": [
                            [1, 1, 2, True, True, False],
                            [2, 1, 0, False, True, False],
                        ],
                        "branches": ["bad", [1, 2, 1, 5, 1, 2], [1, 2, 1, 5, 3, 1]],
                    },
                ],
                "functions": [
                    "not-dict",
                    {
                        "name": "file.rs:core_rs::add::h0123456789abcdef",
                        "count": 2,
                        "filenames": ["packages/c/src/lib.rs", "macros.rs"],
                        "regions": [
                            [1, 1, 1, 10, 2, 0, 0, 0],
                            [1, 1, 1, 10, 4, 0, 1, 1],
                            [1, 1, 1, 5, 2, 1, 0, 0],
                            [9, 1, 10, 2, 0, 0, 0, 2],  # SKIPPED_REGION
                            [12, 1, 12, 2, 0, 0, 0, 99],  # unknown kind ignored
                        ],
                    },
                    {
                        "name": "no_body",
                        "count": 1,
                        "filenames": ["packages/c/src/lib.rs", "other.rs"],
                        "regions": [[3, 1, 3, 5, 1, 1, 0, 0]],
                    },
                ],
            },
            {
                "files": [
                    {
                        "filename": "packages/c/src/lib.rs",
                        "segments": [[1, 1, 3, True, True, False]],
                        "branches": [],
                    }
                ],
                "functions": [
                    {
                        "name": "_RNvCs1_4core5scale",
                        "count": 3,
                        "filenames": ["packages/c/src/lib.rs"],
                        "regions": [[1, 1, 1, 10, 3, 0, 0, 0]],
                    }
                ],
            },
        ]
    }
    readings = from_llvm_json(json.dumps(payload))
    lib = readings["packages/c/src/lib.rs"]
    assert lib.lines == {1: 5}
    assert lib.branches == {(1, 0): (4, ""), (1, 1): (3, "")}
    assert lib.ranges[(1, 1, 1, 10)] == 5
    assert lib.excluded == {9, 10}
    assert ("core_rs::add::h0123456789abcdef", 1) in lib.functions
    assert ("_RNvCs1_4core5scale", 1) in lib.functions

    # Empty functions reading short-circuits demangle()
    demangle({"empty": Reading(lines={1: 1})})
    # Wrong-length demangler answer leaves functions untouched
    demangle(readings, lambda names: [])
    assert ("_RNvCs1_4core5scale", 1) in lib.functions

    demangle(readings, lambda names: names)
    assert ("core::scale", 1) in lib.functions
    # demangle() with demangled=None falls back to pure-Python Rust demangler
    none_cov = {
        "a.rs": Reading(lines={1: 1}, functions={("_RNvCs1_4core3add", 1): (2, 1)})
    }
    demangle(none_cov)
    assert ("core::add", 1) in none_cov["a.rs"].functions
    # Non-mangled C++ symbol passes through llvm-cxxfilt callback unchanged
    cpp = {"a.cpp": Reading(lines={1: 1}, functions={("_Z3foov", 1): (2, 1)})}
    demangle(cpp, lambda names: ["foo()"])
    assert ("foo()", 1) in cpp["a.cpp"].functions

    # Relativise drops external paths and merges Windows + POSIX names
    pkg = Package(
        tmp_path / "packages" / "c", "packages/c", "c", (), extensions=("rust",)
    )
    rel = relativise(
        {
            str((tmp_path / "packages" / "c" / "src" / "lib.rs").resolve()): Reading(
                lines={1: 1}
            ),
            "packages\\c\\src\\lib.rs": Reading(lines={1: 2}),
            str(tmp_path.parent / "elsewhere.rs"): Reading(lines={1: 1}),
        },
        tmp_path,
    )
    assert list(rel) == ["packages/c/src/lib.rs"]
    scoped = within(rel, pkg)
    assert list(scoped) == ["packages/c/src/lib.rs"]
    assert scoped["packages/c/src/lib.rs"].lines == {1: 3}

    # Test write_part with reached + ranges + branches + no skipped
    lib.add_context("tests/alpha")
    empty_r = Reading()
    unreached_r = Reading(
        lines={1: 0},
        excluded={1},
        functions={("ignored", 0): (1, 1)},
        reached={1: set(), 2: {"tests/alpha"}},
    )
    part_file = write_part(
        tmp_path,
        "packages/c",
        {
            "packages/c/src/lib.rs": lib,
            "packages/c/src/empty.rs": empty_r,
            "packages/c/src/unreached.rs": unreached_r,
        },
        "llvm",
    )
    loaded = read_part(part_file, tmp_path)
    assert loaded.contexts == ("tests/alpha",)
    assert loaded.files["packages/c/src/lib.rs"].reached == {1: frozenset({0})}
    assert loaded.files["packages/c/src/empty.rs"].statements == frozenset()
    assert loaded.files["packages/c/src/unreached.rs"].reached == {}


@pytest.mark.parametrize(
    ("mangled", "expected"),
    [
        ("plain_c_symbol", "plain_c_symbol"),
        ("_Z3foov", "_Z3foov"),
        ("_ZN4core3add17h0123456789abcdefE", "core::add"),
        ("__ZN4core10_$LT$a$GT$17h0123456789abcdefE", "core::<a>"),
        ("_ZN4core10$u20$fn$C$17h0123456789abcdefE", "core:: fn,"),
        ("_ZN4core4a..b17h0123456789abcdefE", "core::a::b"),
        ("_ZN4core10_$LT$a$GT$E", "core::<a>"),
        # Malformed legacy falls back untouched
        ("_ZNE$", "_ZNE$"),
        ("_ZNbad$", "_ZNbad$"),
        ("_ZN99a$", "_ZN99a$"),
        ("_ZN1aX$", "_ZN1aX$"),
        ("_ZN1a", "_ZN1a"),
        # Rust v0 paths, types, impls, closures, shims, punycode, backrefs, dyn
        ("_R", "_R"),
        ("_Rinvalid!", "_Rinvalid!"),
        ("_R0", "_R0"),
        ("_RNvCs1_4core3add", "core::add"),
        ("_RNvCs1_4core4_1abc", "core::1abc"),
        ("__RNvCs1_4core3add", "core::add"),
        ("_RNvCs1_4coreu7caf_dma", "core::café"),
        ("_RNCNvCs1_4core3add0", "core::add::{closure}"),
        ("_RNSNvCs1_4core3add0", "core::add::{shim}"),
        ("_RNvCs1_4core0", "core"),
        ("_RMCs1_4coreNtB0_3Foo", "<core::Foo>"),
        ("_RMs_Cs1_4corel", "<i32>"),
        ("_RXCs1_4coreNtB0_3FooNtB0_3Bar", "<core::Foo as core::Bar>"),
        ("_RXs_Cs1_4corelNtB2_3Bar", "<i32 as core::Bar>"),
        ("_RYlNtCs1_4core3Bar", "<i32 as core::Bar>"),
        (
            "_RINvCs1_4core3addL_Kl5_Kb1_Kb0_KppE",
            "core::add::<'_, 5, true, false, _>",
        ),
        ("_RINvCs1_4core3addKlna_E", "core::add::<-10>"),
        ("_RINvCs1_4core3addB0_E", "core::add::<core::add>"),
        (
            "_RINvCs1_4core3addAll3_SlTlbETlERL_lQlPmOnE",
            "core::add::<[i32; 3], [i32], (i32, bool), (i32,), "
            "&i32, &mut i32, *const u32, *mut i128>",
        ),
        (
            "_RINvCs1_4core3addG_lFG_UK4testllEuFKCEuFllEuE",
            'core::add::<i32, unsafe extern "test" fn(i32, i32), '
            'extern "C" fn(), fn(i32, i32)>',
        ),
        (
            "_RINvCs1_4core3addDG_NtCs1_4core3Foop4ItemlEL_DNtCs1_4core3BarEE",
            "core::add::<dyn core::Foo, dyn core::Bar>",
        ),
        ("_RINvCs1_4core3addDEL_E", "core::add::<dyn>"),
        # v0 error branches (invalid base62, backref, unknown ty, bad ident)
        ("_RINvCs1_4core3addB9999_E", "_RINvCs1_4core3addB9999_E"),
        ("_RNvCs!_4core", "_RNvCs!_4core"),
        ("_RNvCs1_999abc", "_RNvCs1_999abc"),
        ("_RNvCs1_abc", "_RNvCs1_abc"),
        ("_RINvCs1_4core3add?E", "_RINvCs1_4core3add?E"),
        ("_RINvCs1_4coreKB_E", "_RINvCs1_4coreKB_E"),
    ],
)
def test_rust_symbol_demangler_legacy_and_v0(mangled: str, expected: str) -> None:
    assert demangle_rust_symbol(mangled) == expected


def test_v0_parser_deep_recursion_and_const_bool_branches() -> None:
    from livery.extensions.coverage import _readings

    deep = "_R" + ("Nv" * 70) + "Cs1_4core3add"
    assert _readings.demangle_rust_symbol(deep) == deep
    # Unknown path tag + base62 multi-digit + backrefs
    assert _readings.demangle_rust_symbol("_R?") == "_R?"
    assert (
        _readings.demangle_rust_symbol("_RINvCs1_4coreA_1_E") == "_RINvCs1_4coreA_1_E"
    )
    assert _readings._V0Parser("C1a")._peek() == "C"
    with pytest.raises(ValueError, match="unexpected end"):
        _readings._V0Parser("")._take()
    # Test const() backref and bool ty="b"
    parser = _readings._V0Parser("b1_KB_")
    assert parser.const() == "true"
    parser._take()
    assert parser.const() == "true"  # B_ points back to index 0 ('b1_')


def test_from_llvm_json_strips_pyo3_pymethod_stub_spans() -> None:
    import json

    from livery.extensions.coverage import from_llvm_json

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
                    }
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
    reading = from_llvm_json(json.dumps(payload))["src/raw.rs"]
    # Line 10 stub is completely removed from lines, ranges, and functions.
    assert 10 not in reading.lines
    assert (10, 12, 10, 13) not in reading.ranges
    assert all("decode__" not in name for name, _line in reading.functions)
    # Line 12 extent shared with a live function stays intact.
    assert reading.lines[12] == 0
    assert (12, 12, 12, 13) in reading.ranges
    # Live function on lines 20-21 stays intact.
    assert reading.lines[20] == 3
    assert any("PyRaw6decode" in name for name, _line in reading.functions)
