"""Plan 3 Phase P5 regression tests: coverage honesty, stale-only files, and marks."""

from __future__ import annotations

import subprocess
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from extensions_coverage_host import (
    _bind_coverage_sdk_host as _bind_coverage_sdk_host,
)
from extensions_coverage_workspace import skip_unless_installed
from livery import git
from livery.extensions.coverage import _floors as coverage_floors
from livery.extensions.coverage import _format as fmt
from livery.extensions.coverage import _leg as coverage_leg
from livery.extensions.coverage import _marks as coverage_marks
from livery.extensions.coverage import _pages as coverage_pages
from livery.extensions.coverage import _parts as coverage_parts
from livery.extensions.coverage import _record as coverage_record
from livery.extensions.coverage import _union as coverage_union
from livery.footman import Failed
from livery.git.testing import seeded
from livery.workshop import SKIP_RUNNERS_VAR, _proved, answer, discover_packages
from livery.workshop._ci_context import state_store
from livery.workshop._contract import forget_contracts
from livery.workshop_sdk import Package, RunContext

_PY_MEASURER = fmt.Measurer(
    "coverage.py",
    version="7.16.2",
    runtime="CPython 3.14",
    counts=fmt.PRESENCE,
    branches=fmt.TARGETS,
    judges=(fmt.LINES, fmt.BRANCHES),
)


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
    ).stdout


def _build_repo(base: Path) -> None:
    origin = base / "origin.git"
    work = base / "work"
    _git(base, "init", "--bare", str(origin))
    _git(base, "init", "-b", "main", str(work))
    _git(work, "remote", "add", "origin", str(origin))
    (work / "README.md").write_text("demo\n", encoding="utf-8")
    _git(work, "add", ".")
    _git(work, "commit", "-m", "init")
    _git(work, "push", "-u", "origin", "main")


def _init_repo_with_origin(tmp_path: Path) -> tuple[Path, git.StateStore]:
    work = seeded(_build_repo, tmp_path) / "work"
    return work, state_store(work)


def _write_root_contract(
    root: Path,
    *,
    extensions: str = '["coverage"]',
    ci_block: str = "",
    coverage_block: str = "",
) -> None:
    text = (
        f'[workspace]\nname = "demo"\nextensions = {extensions}\n\n'
        '[forge]\nkind = "github"\nowner = "acme"\n'
    )
    if ci_block:
        text += f"\n[ci]\n{ci_block}"
    if coverage_block:
        text += f"\n[coverage]\n{coverage_block}"
    (root / "workshop.toml").write_text(text, encoding="utf-8")
    forget_contracts()


def _make_python_pkg(
    root: Path,
    name: str,
    *,
    with_tests: bool = True,
    extra_toml: str = "",
) -> Package:
    directory = root / "packages" / name
    (directory / "src" / name).mkdir(parents=True, exist_ok=True)
    if with_tests:
        (directory / "tests").mkdir(exist_ok=True)
    if extra_toml:
        (directory / "workshop.toml").write_text(extra_toml, encoding="utf-8")
    (directory / "pyproject.toml").write_text(
        f'[project]\nname = "demo-{name}"\nversion = "0.1.0"\n',
        encoding="utf-8",
    )
    forget_contracts()
    return Package(
        directory=directory,
        path=f"packages/{name}",
        name=f"demo-{name}",
        depends=(),
        extensions=("python",),
    )


def _entry_for(path: Path, statements: list[int], hits: list[int]) -> fmt.Entry:
    return fmt.Entry(
        digest=fmt.digest(path.read_bytes()),
        statements=frozenset(statements),
        counts=dict.fromkeys(hits, 1),
    )


def _write_union_for(
    root: Path,
    files: dict[str, fmt.Entry],
    units: list[str],
    *,
    measurer: fmt.Measurer = _PY_MEASURER,
    stale_only: tuple[str, ...] = (),
) -> None:
    combined = fmt.Combined(
        files={name: fmt.Merged(measurer, entry, ()) for name, entry in files.items()},
        contexts=(),
        left_out=(),
        carried=0,
        stale_only=stale_only,
    )
    coverage_parts.write_union(root, combined, units)


# --- 1. Unimported modules, 0% tests, 0 statements, and .coveragerc omit -----


def test_unimported_500_line_module_lowers_coverage_and_appears_in_report(
    tmp_path: Path,
) -> None:
    """An unimported 500-line module lowers coverage via coverage.py and reports it."""
    _write_root_contract(tmp_path)
    (tmp_path / ".coveragerc").write_text(
        "[run]\nbranch = true\nomit =\n    packages/app/src/app/omitted.py\n",
        encoding="utf-8",
    )
    app = _make_python_pkg(tmp_path, "app")
    reached = app.directory / "src" / "app" / "reached.py"
    reached.write_text("a = 1\nb = 2\n", encoding="utf-8")
    unimported = app.directory / "src" / "app" / "big_dead.py"
    unimported.write_text(
        "".join(f"x_{i} = {i}\n" for i in range(500)),
        encoding="utf-8",
    )
    omitted = app.directory / "src" / "app" / "omitted.py"
    omitted.write_text("ignored_1 = 1\nignored_2 = 2\n", encoding="utf-8")
    # __pycache__ and non-.py files are ignored cleanly.
    cache_dir = app.directory / "src" / "app" / "__pycache__"
    cache_dir.mkdir()
    (cache_dir / "junk.py").write_text("bad = 1\n", encoding="utf-8")
    (app.directory / "src" / "app" / "data.txt").write_text("hi\n", encoding="utf-8")

    _write_union_for(
        tmp_path,
        {"packages/app/src/app/reached.py": _entry_for(reached, [1, 2], [1, 2])},
        ["packages/app"],
    )
    # Package whose only unreached file is omitted exercises raw_part=None.
    only_omit = _make_python_pkg(tmp_path, "only_omit")
    (only_omit.directory / "src" / "only_omit" / "skip.py").write_text(
        "s = 1\n", encoding="utf-8"
    )
    (tmp_path / ".coveragerc").write_text(
        "[run]\nbranch = true\nomit =\n"
        "    packages/app/src/app/omitted.py\n"
        "    packages/only_omit/src/only_omit/skip.py\n",
        encoding="utf-8",
    )
    ws_tests = Package(
        directory=tmp_path / "tests",
        path="tests",
        name="tests",
        depends=(),
        extensions=("python",),
    )
    measured = coverage_floors.measured_coverage(tmp_path, (app, only_omit, ws_tests))
    assert measured["packages/app"] == pytest.approx(100.0 * 2 / 502)
    assert measured["packages/only_omit"] == 100.0
    assert coverage_floors.measured_coverage(tmp_path, (only_omit,)) == {
        "packages/only_omit": 100.0
    }

    report = "\n".join(coverage_floors.format_report(tmp_path, (app,)))
    assert "packages/app/src/app/big_dead.py" in report
    assert "0.0%" in report
    assert "lines 1-500" in report
    assert "omitted.py" not in report
    assert "junk.py" not in report

    # Without workshop.toml (fallback AST path), .coveragerc [run] omit still applies.
    (tmp_path / "workshop.toml").unlink()
    forget_contracts()
    fallback_measured = coverage_floors.measured_coverage(tmp_path, (app,))
    assert fallback_measured["packages/app"] == pytest.approx(100.0 * 2 / 502)

    # Also verify the registered arcs reduction's unreached() directly for empty,
    # missing, omitted, and branch=False cases when pytest is installed.
    from livery.workshop._extensions import ships_declaration

    if ships_declaration("pytest"):
        _write_root_contract(tmp_path, extensions='["coverage", "pytest"]')
        arcs: Any = answer(tmp_path, coverage_parts.MEASURERS)["arcs"]
        assert arcs.unreached(tmp_path, []) is None
        assert arcs.unreached(tmp_path, ["packages/app/src/app/missing.py"]) is None
        assert arcs.unreached(tmp_path, ["packages/app/src/app/omitted.py"]) is None
        (tmp_path / ".coveragerc").write_text(
            "[run]\nbranch = false\n", encoding="utf-8"
        )
        part_no_branch = arcs.unreached(tmp_path, ["packages/app/src/app/reached.py"])
        assert part_no_branch is not None
        assert "packages/app/src/app/reached.py" in part_no_branch["files"]


def test_zero_hits_scores_zero_and_zero_statements_prints_explicit_note(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Tests hitting 0 statements score 0.0%; 0 coverable prints (0 statements)."""
    _write_root_contract(tmp_path)
    dead = _make_python_pkg(tmp_path, "dead")
    (dead.directory / "src" / "dead" / "mod.py").write_text(
        "a = 1\nb = 2\nc = 3\n", encoding="utf-8"
    )
    empty = _make_python_pkg(tmp_path, "empty")
    empty_opt = _make_python_pkg(
        tmp_path, "empty_opt", extra_toml="[coverage]\nrequired = false\n"
    )
    _write_union_for(tmp_path, {}, ["packages/dead", "packages/empty"])

    measured = coverage_floors.measured_coverage(tmp_path, (dead, empty, empty_opt))
    assert measured["packages/dead"] == 0.0
    assert measured["packages/empty"] == 100.0
    assert measured["packages/empty_opt"] == 100.0

    coverage_floors.report_coverage(tmp_path, (dead, empty, empty_opt))
    preview_out = capsys.readouterr().out
    assert "coverage packages/dead: 0.0% here" in preview_out
    assert "coverage packages/empty: 100.0% (0 statements) here" in preview_out
    assert "coverage packages/empty_opt: 100.0% (0 statements) here" in preview_out

    coverage_floors.enforce_coverage(tmp_path, (empty, empty_opt))
    enforce_out = capsys.readouterr().out
    assert "coverage packages/empty: 100.0% (0 statements) (floor 100.0%" in enforce_out
    assert "coverage packages/empty_opt: 100.0% (0 statements)" in enforce_out

    report = "\n".join(
        coverage_floors.format_report(tmp_path, (empty,), all_files=True)
    )
    assert "packages/empty: 100.0% (0/0, 0 statements)" in report

    with pytest.raises(
        Failed, match=r"packages/dead: 0\.0% is below the default floor"
    ):
        coverage_floors.enforce_coverage(tmp_path, (dead,))


# --- 2. Testless Python & C++ packages vs Astro sites ------------------------


def test_testless_python_and_cpp_packages_inherit_floor_and_astro_is_omitted(
    tmp_path: Path,
) -> None:
    """Testless Python/C++ packages fail unless required = false; Astro is omitted."""
    skip_unless_installed("cmake", "astro")
    _write_root_contract(tmp_path)
    tested = _make_python_pkg(tmp_path, "tested")
    tested_mod = tested.directory / "src" / "tested" / "mod.py"
    tested_mod.write_text("x = 1\n", encoding="utf-8")

    testless_py = _make_python_pkg(tmp_path, "untested_py", with_tests=False)
    (testless_py.directory / "src" / "untested_py" / "lib.py").write_text(
        "val = 42\n", encoding="utf-8"
    )
    opt_out_py = _make_python_pkg(
        tmp_path,
        "opt_out_py",
        with_tests=False,
        extra_toml="[coverage]\nrequired = false\n",
    )
    (opt_out_py.directory / "src" / "opt_out_py" / "lib.py").write_text(
        "val = 1\n", encoding="utf-8"
    )

    # Testless C++ package (detected both directly and via workshop.toml composition).
    cpp_dir = tmp_path / "packages" / "untested_cpp"
    (cpp_dir / "src").mkdir(parents=True)
    (cpp_dir / "src" / "calc.cpp").write_text(
        "#include <stdio.h>\n"
        "/* multi\nline comment */\n"
        "// line comment\n"
        "int add(int a, int b) {\n"
        "  return a + b;\n"
        "}\n",
        encoding="utf-8",
    )
    (cpp_dir / "workshop.toml").write_text('name = "demo-cpp"\n', encoding="utf-8")
    testless_cpp = Package(
        directory=cpp_dir,
        path="packages/untested_cpp",
        name="demo-cpp",
        depends=(),
        extensions=("cmake", "cpp"),
    )

    # Astro site (non-Python, non-C++): omitted cleanly from policy, figures, report.
    astro_dir = tmp_path / "packages" / "site"
    (astro_dir / "src").mkdir(parents=True)
    (astro_dir / "src" / "index.astro").write_text("<h1>hi</h1>\n", encoding="utf-8")
    (astro_dir / "tests").mkdir(parents=True)
    (astro_dir / "tests" / "site.test.mjs").write_text("", encoding="utf-8")
    (astro_dir / "workshop.toml").write_text('name = "demo-site"\n', encoding="utf-8")
    astro = Package(
        directory=astro_dir,
        path="packages/site",
        name="demo-site",
        depends=(),
        extensions=("astro",),
    )
    forget_contracts()

    assert coverage_parts.is_measurable_package(testless_py) is True
    assert coverage_parts.is_measurable_package(testless_cpp) is True
    assert coverage_parts.is_measurable_package(astro) is False
    assert coverage_leg.suites_of((astro,)) == ()
    # Exercise composed-extension fallback in is_cpp_package and root-less guard.
    assert (
        coverage_parts.is_cpp_package(
            Package(
                directory=cpp_dir,
                path="packages/untested_cpp",
                name="demo-cpp",
                depends=(),
                extensions=("conan",),
            )
        )
        is True
    )
    assert (
        coverage_parts.is_cpp_package(
            Package(
                directory=cpp_dir,
                path="packages/untested_cpp",
                name="demo-cpp",
                depends=(),
                extensions=("nanobind",),
            )
        )
        is False
    )
    assert (
        coverage_parts.is_cpp_package(
            Package(
                directory=tmp_path / "nowhere",
                path="packages/nowhere",
                name="none",
                depends=(),
                extensions=(),
            )
        )
        is False
    )
    assert (
        coverage_parts.is_cpp_package(
            Package(
                directory=tmp_path / "nowhere",
                path="packages/nowhere_cpp",
                name="only-cpp",
                depends=(),
                extensions=("cpp",),
            )
        )
        is True
    )
    nb_dir = tmp_path / "packages" / "nb_pkg"
    (nb_dir / "src" / "nb_pkg").mkdir(parents=True)
    (nb_dir / "src" / "nb_pkg" / "__init__.py").write_text("X = 1\n", encoding="utf-8")
    (nb_dir / "src" / "nb_pkg" / "_native.cpp").write_text(
        "int add(int a, int b) { return a + b; }\n",
        encoding="utf-8",
    )
    (nb_dir / "workshop.toml").write_text(
        'name = "demo-nb"\n[nanobind]\nwheel-platforms = ["ubuntu-latest"]\n',
        encoding="utf-8",
    )
    forget_contracts()
    nb_pkg = Package(
        directory=nb_dir,
        path="packages/nb_pkg",
        name="demo-nb",
        depends=(),
        extensions=("nanobind",),
    )
    assert coverage_parts.is_python_package(nb_pkg) is True
    assert coverage_parts.is_cpp_package(nb_pkg) is False
    assert coverage_floors._package_source_files(tmp_path, nb_pkg) == (
        ["packages/nb_pkg/src/nb_pkg/__init__.py"],
        [],
    )
    assert coverage_floors._has_coverable_sources(astro) is False
    assert (
        coverage_floors._has_coverable_sources(
            Package(
                directory=tmp_path,
                path=".",
                name="root",
                depends=(),
                extensions=("python",),
            )
        )
        is False
    )
    assert coverage_floors._package_source_files(tmp_path, astro) == ([], [])

    assert coverage_floors.coverage_policy(astro) is None
    assert coverage_floors.coverage_policy(testless_py) == coverage_floors.FloorPolicy(
        100.0, False, 0.5, default=True
    )
    assert coverage_floors.coverage_policy(testless_cpp) == coverage_floors.FloorPolicy(
        100.0, False, 0.5, default=True
    )
    assert coverage_floors.coverage_policy(opt_out_py) == coverage_floors.FloorPolicy(
        None, False, 0.5, required=False
    )

    _write_union_for(
        tmp_path,
        {"packages/tested/src/tested/mod.py": _entry_for(tested_mod, [1], [1])},
        ["packages/tested"],
    )
    measured = coverage_floors.measured_coverage(
        tmp_path, (tested, testless_py, opt_out_py, testless_cpp, astro)
    )
    assert "packages/site" not in measured
    assert measured["packages/tested"] == 100.0
    assert measured["packages/untested_py"] == 0.0

    with pytest.raises(Failed) as caught:
        coverage_floors.enforce_coverage(
            tmp_path, (tested, testless_py, opt_out_py, testless_cpp, astro)
        )
    msg = str(caught.value)
    assert "packages/untested_py: 0.0% is below the default floor" in msg
    assert "packages/untested_cpp: not measured" in msg
    assert "packages/opt_out_py" not in msg
    assert "packages/site" not in msg

    # Passing with only tested + opt_out_py + astro succeeds cleanly.
    coverage_floors.enforce_coverage(tmp_path, (tested, opt_out_py, astro))


# --- 3. Stale-only carried files: normal PR fails vs ci.degrade warns --------


def test_stale_only_file_fails_on_normal_pr_and_warns_under_ci_degrade(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Stale-only carried files fail by name normally, and warn under ci.degrade."""
    work, _store = _init_repo_with_origin(tmp_path)
    _write_root_contract(
        work,
        ci_block=(
            'runners = ["ubuntu-latest", "windows-latest"]\n'
            'python-versions = ["3.14"]\n'
        ),
    )
    from livery.workshop._shard import write_plan_meta

    write_plan_meta(work, "2", {"test-ubuntu-latest-3.14": 1})
    app = _make_python_pkg(work, "app", extra_toml="[coverage]\nfloor = 50\n")
    common = app.directory / "src" / "app" / "common.py"
    win_only = app.directory / "src" / "app" / "win_only.py"
    common.write_text("a = 1\nb = 2\nc = 3\nd = 4\n", encoding="utf-8")
    win_only.write_text("w = 1\n", encoding="utf-8")
    _git(work, "add", ".")
    _git(work, "commit", "-m", "add app")

    # Main's windows leg measured win_only.py at the old content.
    old_win_part, old_win_facts = fmt.stored(
        fmt.Part(
            "packages/app",
            _PY_MEASURER,
            {"packages/app/src/app/win_only.py": _entry_for(win_only, [1], [1])},
        )
    )
    old_win_unit = coverage_record.Unit(
        "packages/app",
        "k" * 64,
        "1",
        "a" * 40,
        (old_win_part,),
        facts=old_win_facts,
    )

    # Now edit win_only.py on the PR branch; ubuntu leg does NOT reach win_only.py!
    win_only.write_text("w = 1\nw2 = 2\n", encoding="utf-8")
    fresh_ubuntu_part, fresh_ubuntu_facts = fmt.stored(
        fmt.Part(
            "packages/app",
            _PY_MEASURER,
            {
                "packages/app/src/app/common.py": _entry_for(
                    common, [1, 2, 3, 4], [1, 2, 3, 4]
                )
            },
        )
    )
    fresh_ubuntu_unit = coverage_record.Unit(
        "packages/app",
        "n" * 64,
        "2",
        "b" * 40,
        (fresh_ubuntu_part,),
        facts=fresh_ubuntu_facts,
    )

    pr_run = RunContext(
        forge="github",
        run_id="2",
        event="pull_request",
        ref="refs/pull/9/merge",
        head_sha="b" * 40,
        base_ref="main",
        head_ref="feat/win",
        leg="gate",
    )
    monkeypatch.setattr("livery.workshop._ci_context.ci_run", lambda: pr_run)
    monkeypatch.setattr(
        coverage_record,
        "run_legs",
        lambda _root, _run: (
            [
                coverage_record.Leg(
                    "test-ubuntu-latest-3.14",
                    "test-ubuntu-latest-3.14",
                    "full",
                    (),
                    {"packages/app": fresh_ubuntu_unit},
                )
            ],
            "",
        ),
    )
    monkeypatch.setattr(
        coverage_record,
        "recorded",
        lambda _root, *, leg, base="main": (
            coverage_record.Record({"packages/app": old_win_unit})
            if leg == "test-windows-latest-3.14" and base == "main"
            else coverage_record.Record({})
        ),
    )
    monkeypatch.setattr(coverage_record, "put_record", lambda *_a, **_kw: "")
    monkeypatch.setattr(
        coverage_union, "_moved_on", lambda _root, _run, _target: ("", "")
    )
    monkeypatch.delenv(SKIP_RUNNERS_VAR, raising=False)

    # 1. Normal narrowed PR: stale-only file is dropped, recorded in stale_only,
    #    counted at 0/N, and fails enforce_coverage by file name even with floor=50!
    assert coverage_union.combine_union(work, (app,)) == (app,)
    union_out = capsys.readouterr().out
    assert "dropped stale carried reading" in union_out
    assert "packages/app/src/app/win_only.py" in union_out
    unioned = coverage_parts.read_union(work)
    assert unioned is not None
    assert unioned.stale_only == ("packages/app/src/app/win_only.py",)
    assert "packages/app/src/app/win_only.py" not in unioned.files
    assert coverage_floors.measured_coverage(work, (app,))[
        "packages/app"
    ] == pytest.approx(100.0 * 4 / 6)
    other = _make_python_pkg(work, "other", extra_toml="[coverage]\nrequired = false\n")
    with pytest.raises(Failed) as caught:
        coverage_floors.enforce_coverage(work, (app, other))
    err = str(caught.value)
    assert "stale carried coverage for packages/app/src/app/win_only.py" in err

    # 2. Active ci.degrade (LIVERY_SKIP_RUNNERS skips windows-latest):
    #    carried reading stays carried with explicit WARNING: and enforce passes!
    future = (datetime.now(UTC) + timedelta(hours=4)).strftime("%Y-%m-%dT%H:%M:%SZ")
    monkeypatch.setenv(SKIP_RUNNERS_VAR, f"windows-latest@{future}")
    assert coverage_union.combine_union(work, (app,)) == (app,)
    degraded_out = capsys.readouterr().out
    assert (
        "WARNING: packages/app/src/app/win_only.py: kept stale carried reading"
        in degraded_out
    )
    assert "ci.degrade / LIVERY_SKIP_RUNNERS" in degraded_out
    unioned_deg = coverage_parts.read_union(work)
    assert unioned_deg is not None
    assert unioned_deg.stale_only == ()
    assert "packages/app/src/app/win_only.py" in unioned_deg.files
    coverage_floors.enforce_coverage(work, (app,))


def test_degraded_runner_matching_is_exact_not_prefix(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Degrading 'ubuntu' does not match 'ubuntu-latest' via prefix collision."""
    _write_root_contract(
        tmp_path,
        ci_block=(
            'runners = ["ubuntu", "ubuntu-latest"]\npython-versions = ["3.14"]\n'
        ),
    )
    future = (datetime.now(UTC) + timedelta(hours=4)).strftime("%Y-%m-%dT%H:%M:%SZ")
    monkeypatch.setenv(SKIP_RUNNERS_VAR, f"ubuntu@{future}")
    pr_run = RunContext(
        forge="github",
        run_id="",
        event="pull_request",
        ref="refs/pull/1/merge",
        head_sha="a" * 40,
        base_ref="main",
        head_ref="feat/exact",
    )
    every, due = coverage_union.expected_legs(tmp_path, pr_run)
    assert every == ["test-ubuntu-3.14", "test-ubuntu-latest-3.14"]
    assert due == ["test-ubuntu-latest-3.14"]


# --- 4. Ratchet marks: main-only, 450 packages in 1 put, epsilon=0 exactness -


def test_ratchet_marks_main_only_450_packages_single_put_and_epsilon_zero(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """PR/batch runs never write marks; 450 packages write in 1 put; epsilon=0 exact."""
    work, store = _init_repo_with_origin(tmp_path)
    _write_root_contract(work, extensions='["coverage", "python"]')
    monkeypatch.setattr(
        "livery.extensions.coverage._marks.state_store", lambda _r: store
    )

    # Empty write_marks is a no-op.
    assert coverage_marks.write_marks(work, ()) == ""

    # 1. epsilon=0 with 2/3 statements (66.66666666666667%) passes across runs.
    two_thirds = 100.0 * 2 / 3
    pkg_exact = _make_python_pkg(
        work,
        "exact",
        extra_toml='[coverage]\nfloor = "auto-ratchet"\nepsilon = 0\n',
    )
    monkeypatch.setattr(
        coverage_floors,
        "measured_coverage",
        lambda _r, _p: {"packages/exact": two_thirds},
    )
    main_run = RunContext(
        forge="github",
        run_id="50",
        event="push",
        ref="refs/heads/main",
        head_sha="a" * 40,
        leg="gate",
    )
    monkeypatch.setattr("livery.workshop._ci_context.ci_run", lambda: main_run)
    coverage_floors.enforce_coverage(work, (pkg_exact,))
    loaded, why = coverage_marks.marks(work)
    assert why == "" and loaded is not None
    assert loaded["packages/exact"].value == two_thirds
    # Second run with identical 2/3 percentage passes with epsilon=0 (no drift).
    coverage_floors.enforce_coverage(work, (pkg_exact,))

    # 2. PR, fork PR, and queue batch push runs NEVER mutate shared marks.
    fork_run = RunContext(
        forge="github",
        run_id="50f",
        event="pull_request",
        ref="refs/pull/99/merge",
        head_sha="f" * 40,
        head_ref="feat/fork",
        is_fork_pr=True,
        leg="gate",
    )
    monkeypatch.setattr("livery.workshop._ci_context.ci_run", lambda: fork_run)
    monkeypatch.setattr(
        coverage_floors,
        "measured_coverage",
        lambda _r, _p: {"packages/exact": 99.0},
    )
    coverage_floors.enforce_coverage(work, (pkg_exact,))
    batch_run = RunContext(
        forge="github",
        run_id="51",
        event="push",
        ref="refs/heads/livery-queue/batch-abcdef012345",
        head_sha="b" * 40,
        leg="gate",
    )
    monkeypatch.setattr("livery.workshop._ci_context.ci_run", lambda: batch_run)
    monkeypatch.setattr(
        coverage_floors,
        "measured_coverage",
        lambda _r, _p: {"packages/exact": 99.0},
    )
    coverage_floors.enforce_coverage(work, (pkg_exact,))
    after_batch, _ = coverage_marks.marks(work)
    assert after_batch is not None
    assert after_batch["packages/exact"].value == two_thirds

    # 3. 450 packages under auto-ratchet retain every mark with 0 evictions in 1 put!
    pkgs_450 = tuple(
        _make_python_pkg(
            work,
            f"p{i:03d}",
            extra_toml='[coverage]\nfloor = "auto-ratchet"\n',
        )
        for i in range(450)
    )
    measured_450 = {pkg.path: 80.0 + (i % 20) * 0.5 for i, pkg in enumerate(pkgs_450)}
    monkeypatch.setattr(
        coverage_floors, "measured_coverage", lambda _r, _p: measured_450
    )
    monkeypatch.setattr("livery.workshop._ci_context.ci_run", lambda: main_run)

    put_calls = 0
    real_put = git.Series.put

    def _counting_put(self: git.Series, *args: Any, **kwargs: Any) -> str:
        nonlocal put_calls
        put_calls += 1
        return real_put(self, *args, **kwargs)

    monkeypatch.setattr(git.Series, "put", _counting_put)

    # Each read of the root contract looks at every package's contract, so a
    # read for each package would grow with the square of their number.
    root_reads: list[Path | None] = []
    real_read = coverage_floors.root_contract_of

    def _counting_read(root: Path | None) -> Mapping[str, Any]:
        root_reads.append(root)
        return real_read(root)

    monkeypatch.setattr(coverage_floors, "root_contract_of", _counting_read)
    coverage_floors.enforce_coverage(work, pkgs_450)
    assert put_calls == 1
    assert root_reads == [work]

    all_marks, why = coverage_marks.marks(work)
    assert why == "" and all_marks is not None
    assert len(all_marks) == 451  # exact + all 450 packages, zero eviction!
    for pkg in pkgs_450:
        assert all_marks[pkg.path].value == measured_450[pkg.path]


# --- 5. Queue batch push record persistence and deleted-unit pruning ---------


def test_put_record_accepts_queue_batch_push_and_refuses_writing_main(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """livery-queue/batch-* push writes its own record, never main's."""
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    work, store = _init_repo_with_origin(tmp_path)
    _write_root_contract(work, extensions='["coverage", "python"]')
    monkeypatch.setattr("livery.workshop._ci_context.state_store", lambda _r: store)
    monkeypatch.setattr("livery.workshop._ci_context.state_store", lambda _r: store)
    monkeypatch.setattr(
        "livery.extensions.coverage._record.state_store", lambda _r: store
    )

    batch_branch = "livery-queue/batch-1234567890ab"
    batch_run = RunContext(
        forge="github",
        run_id="77",
        event="push",
        ref=f"refs/heads/{batch_branch}",
        head_sha="c" * 40,
        leg="gate",
    )
    part = fmt.encode(fmt.Part("packages/app", _PY_MEASURER, {}))
    unit = coverage_record.Unit("packages/app", "k" * 64, "77", "c" * 40, (part,))

    # Refuses writing main's record from a queue batch push.
    refused = coverage_record.put_record(
        work,
        batch_run,
        leg="test-ubuntu-latest-3.14",
        fresh={"packages/app": unit},
        base=coverage_record.MAIN,
    )
    assert refused.startswith("refusing:")

    # Accepts writing its own queue batch record!
    ok = coverage_record.put_record(
        work,
        batch_run,
        leg="test-ubuntu-latest-3.14",
        fresh={"packages/app": unit},
        base=batch_branch,
    )
    assert ok == ""
    rec = coverage_record.recorded(
        work, leg="test-ubuntu-latest-3.14", base=batch_branch
    )
    assert not rec.failed
    assert set(rec.units) == {"packages/app"}


def test_promotion_prunes_deleted_test_unit_and_render_pages_succeeds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Deleting a test + source file prunes its main coverage row and renders pages."""
    skip_unless_installed("pytest", "docs")
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    work, store = _init_repo_with_origin(tmp_path)
    _write_root_contract(work, extensions='["coverage", "python"]')
    monkeypatch.setattr("livery.workshop._ci_context.state_store", lambda _r: store)
    monkeypatch.setattr(
        "livery.extensions.coverage._record.state_store", lambda _r: store
    )

    _write_root_contract(
        work,
        extensions='["coverage", "pytest", "docs", "python"]',
        ci_block='runners = ["ubuntu-latest"]\npython-versions = ["3.14"]\n',
    )
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    app = _make_python_pkg(
        work,
        "app",
        extra_toml=(
            '\n[tests]\nselection = "on"\n\n[[docs.coverage]]\npath = "htmlcov"\n'
        ),
    )
    (app.directory / "pyproject.toml").write_text(
        '[project]\nname = "demo-app"\nversion = "0.1.0"\n', encoding="utf-8"
    )
    keep_src = app.directory / "src" / "app" / "keep.py"
    old_src = app.directory / "src" / "app" / "old.py"
    keep_test = app.directory / "tests" / "test_keep.py"
    old_test = app.directory / "tests" / "test_old.py"
    keep_src.write_text("x = 1\n", encoding="utf-8")
    old_src.write_text("y = 2\n", encoding="utf-8")
    keep_test.write_text("def test_keep():\n    assert True\n", encoding="utf-8")
    old_test.write_text("def test_old():\n    assert True\n", encoding="utf-8")
    _git(work, "add", ".")
    _git(work, "commit", "-m", "initial app")

    leg = "test-ubuntu-latest-3.14"
    main_run = RunContext(
        forge="github",
        run_id="10",
        event="push",
        ref="refs/heads/main",
        head_sha=git.head_sha(work),
        leg="gate",
    )
    keep_part, keep_facts = fmt.stored(
        fmt.Part(
            "packages/app/tests/test_keep.py",
            _PY_MEASURER,
            {"packages/app/src/app/keep.py": _entry_for(keep_src, [1], [1])},
        )
    )
    old_part, old_facts = fmt.stored(
        fmt.Part(
            "packages/app/tests/test_old.py",
            _PY_MEASURER,
            {"packages/app/src/app/old.py": _entry_for(old_src, [1], [1])},
        )
    )
    assert (
        coverage_record.put_record(
            work,
            main_run,
            leg=leg,
            fresh={
                "packages/app/tests/test_keep.py": coverage_record.Unit(
                    "packages/app/tests/test_keep.py",
                    "a" * 64,
                    "10",
                    main_run.head_sha,
                    (keep_part,),
                    facts=keep_facts,
                ),
                "packages/app/tests/test_old.py": coverage_record.Unit(
                    "packages/app/tests/test_old.py",
                    "b" * 64,
                    "10",
                    main_run.head_sha,
                    (old_part,),
                    facts=old_facts,
                ),
            },
            base=coverage_record.MAIN,
        )
        == ""
    )

    # Delete old.py and test_old.py on a feature branch and write its branch record.
    old_src.unlink()
    old_test.unlink()
    _git(work, "add", "-A")
    _git(work, "commit", "-m", "delete old module and test")
    branch = "feat/delete-old"
    pr_run = RunContext(
        forge="github",
        run_id="11",
        event="pull_request",
        ref="refs/pull/11/merge",
        head_sha=git.head_sha(work),
        base_ref="main",
        head_ref=branch,
        leg="gate",
    )
    assert (
        coverage_record.put_record(
            work,
            pr_run,
            leg=leg,
            fresh={
                "packages/app/tests/test_keep.py": coverage_record.Unit(
                    "packages/app/tests/test_keep.py",
                    "a" * 64,
                    "11",
                    pr_run.head_sha,
                    (keep_part,),
                    facts=keep_facts,
                ),
            },
            base=branch,
        )
        == ""
    )

    # Promote the feature branch's proved tree onto main.
    proved_tree = _proved.ProvedTree(
        tree=_proved.head_tree_id(work),
        branch=branch,
        run="11",
        sha=pr_run.head_sha,
        legs=(leg,),
    )
    ok, why = _proved.promote_proved_tree_to_main(
        work, proved_tree, expected_legs=(leg,), store=store
    )
    assert ok is True, why

    # Deleted test_old.py unit is pruned from main's current coverage units!
    after_main = coverage_record.recorded(work, leg=leg, base=coverage_record.MAIN)
    assert not after_main.failed
    assert set(after_main.units) == {"packages/app/tests/test_keep.py"}

    # Rendering published coverage pages (merged=True) succeeds cleanly!
    pkgs = discover_packages(work)
    rendered = coverage_pages.render_coverage_pages(work, pkgs, merged=True)
    assert rendered == ["app"]
    assert (work / "packages" / "app" / "htmlcov" / "index.html").is_file()
