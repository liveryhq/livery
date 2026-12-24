"""The layout plugin: helpers carry their package's name; test names may repeat.

The plugin rides the ``pytest11`` entry point, so the inner sessions
carry it without a conftest.
"""

from __future__ import annotations

import sys
from importlib.metadata import entry_points
from pathlib import Path
from types import SimpleNamespace

import pytest

from livery.extensions.pytest import _layout
from livery.extensions.pytest._layout import offenders

pytest_plugins = ("pytester",)


def _workspace(root: Path, *packages: str) -> None:
    for name in packages:
        package = root / "packages" / name
        (package / "tests").mkdir(parents=True)
        (package / "workshop.toml").write_text(
            f'extensions = ["python"]\nname = "{name}"\n'
        )


def test_the_plugin_rides_the_entry_point() -> None:
    names = {point.name: point.value for point in entry_points(group="pytest11")}
    assert names.get("livery-extensions-pytest-layout") == (
        "livery.extensions.pytest._layout"
    )


def test_a_helper_without_its_packages_name_is_refused_before_any_test(
    pytester: pytest.Pytester,
) -> None:
    _workspace(pytester.path, "x", "tool-room")
    (pytester.path / "packages" / "x" / "tests" / "helper.py").write_text("HELP = 1\n")
    (pytester.path / "packages" / "x" / "tests" / "test_a.py").write_text(
        "def test_a(): pass\n"
    )
    (pytester.path / "packages" / "tool-room" / "tests" / "rig.py").write_text(
        "R = 1\n"
    )
    # The files every tests directory may hold under any name.
    (pytester.path / "packages" / "x" / "tests" / "conftest.py").write_text("")
    (pytester.path / "packages" / "x" / "tests" / "__init__.py").write_text("")
    found = offenders(pytester.path)
    assert [(path.name, wanted) for path, wanted in found] == [
        ("rig.py", "tool_room_rig.py"),
        ("helper.py", "x_helper.py"),
    ]
    result = pytester.runpytest(
        "-p", "no:cacheprovider", "-p", "no:livery-extensions-pytest-contexts"
    )
    assert result.ret == pytest.ExitCode.USAGE_ERROR
    result.stderr.fnmatch_lines(["*helper.py: rename to x_helper.py*"])
    result.stderr.fnmatch_lines(["*rig.py: rename to tool_room_rig.py*"])


def test_helpers_with_their_packages_name_and_suffix_test_files_pass(
    pytester: pytest.Pytester,
) -> None:
    _workspace(pytester.path, "x")
    (pytester.path / "packages" / "x" / "tests" / "x_helper.py").write_text(
        "HELP = 1\n"
    )
    (pytester.path / "packages" / "x" / "tests" / "test_a.py").write_text(
        "def test_a(): pass\n"
    )
    (pytester.path / "packages" / "x" / "tests" / "b_test.py").write_text(
        "def test_b(): pass\n"
    )
    assert offenders(pytester.path) == []
    result = pytester.runpytest(
        "-p", "no:cacheprovider", "-p", "no:livery-extensions-pytest-contexts"
    )
    result.assert_outcomes(passed=2)


def test_two_packages_may_share_a_test_files_name_in_importlib_mode(
    pytester: pytest.Pytester,
) -> None:
    _workspace(pytester.path, "x", "y")
    for name in ("x", "y"):
        (pytester.path / "packages" / name / "tests" / "test_lifecycle.py").write_text(
            f"def test_{name}(): pass\n"
        )
    # The default import mode names a test module by its basename, so
    # the second file is a mismatch: the reason the template sets the
    # importlib mode.
    result = pytester.runpytest(
        "-p",
        "no:cacheprovider",
        "-p",
        "no:livery-extensions-pytest-contexts",
        "--import-mode=prepend",
    )
    assert result.ret != 0
    result.stdout.fnmatch_lines(["*import file mismatch*"])
    result = pytester.runpytest(
        "-p",
        "no:cacheprovider",
        "-p",
        "no:livery-extensions-pytest-contexts",
        "--import-mode=importlib",
    )
    result.assert_outcomes(passed=2)


def test_grouped_and_multi_root_helper_prefixes_and_collisions(tmp_path: Path) -> None:
    # Grouped package under default packages/ carries the group in its prefix.
    grouped = tmp_path / "grouped"
    tests = grouped / "packages" / "extensions" / "ruff" / "tests"
    tests.mkdir(parents=True)
    (grouped / "packages" / "extensions" / "ruff" / "workshop.toml").write_text(
        'extensions = ["python"]\nname = "livery-extensions-ruff"\n'
    )
    (tests / "ruff_seeds.py").write_text("")
    (tests / "extensions_ruff_ok.py").write_text("")
    assert offenders(grouped) == [
        (tests / "ruff_seeds.py", "extensions_ruff_ruff_seeds.py")
    ]

    # Multi-root workspace carries the root prefix in helper names.
    multi = tmp_path / "multi"
    multi.mkdir()
    (multi / "workshop.toml").write_text(
        '[workspace]\npackage-roots = ["apps", "libs"]\n'
    )
    for rel in ("apps/auth", "libs/auth"):
        pkg = multi / rel
        (pkg / "tests").mkdir(parents=True)
        (pkg / "workshop.toml").write_text(f'extensions = ["python"]\nname = "{rel}"\n')
        (pkg / "tests" / "auth_helper.py").write_text("VALUE = 1\n")
    assert offenders(multi) == [
        (multi / "apps/auth/tests/auth_helper.py", "apps_auth_auth_helper.py"),
        (multi / "libs/auth/tests/auth_helper.py", "libs_auth_auth_helper.py"),
    ]
    (multi / "apps/auth/tests/auth_helper.py").rename(
        multi / "apps/auth/tests/apps_auth_helper.py"
    )
    (multi / "libs/auth/tests/auth_helper.py").rename(
        multi / "libs/auth/tests/libs_auth_helper.py"
    )
    assert offenders(multi) == []

    # Packages without workshop.toml or without tests/ are skipped, and two
    # packages whose normalised prefixes collide are reported.
    collide = tmp_path / "collide"
    for rel in ("a-b", "a_b", "notests", "nocontract"):
        pkg = collide / "packages" / rel
        pkg.mkdir(parents=True)
        if rel != "nocontract":
            (pkg / "workshop.toml").write_text(
                f'extensions = ["python"]\nname = "{rel}"\n'
            )
        if rel != "notests":
            (pkg / "tests").mkdir()
    (collide / "packages" / "a-b" / "tests" / "a_b_shared.py").write_text("")
    (collide / "packages" / "a_b" / "tests" / "a_b_shared.py").write_text("")
    bad = offenders(collide)
    assert len(bad) == 1
    assert bad[0][0] == collide / "packages" / "a_b" / "tests" / "a_b_shared.py"
    assert "collides with packages/a-b/tests/a_b_shared.py" in bad[0][1]
    # Duplicate package entry in _offenders_in does not collide with itself.
    pkg_ab = collide / "packages" / "a-b"
    assert _layout._offenders_in(collide, [pkg_ab, pkg_ab]) == []


def test_pytest_session_loads_no_workshop_footman_or_git_modules(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Every pytest session in this environment loads the pytest11 plugins
    # (footman, git, pytest extension) and workshop's test guard. On a scoped
    # single-item run of an unrelated package, none of them may import
    # livery.footman, livery.workshop, or livery.git (or their __init__.py).
    _workspace(pytester.path, "other")
    (pytester.path / "packages" / "other" / "tests" / "test_clean.py").write_text(
        "import sys\n"
        "def test_unrelated_session_loads_no_footman_workshop_or_git():\n"
        "    forbidden = ('livery.footman', 'livery.workshop', 'livery.git')\n"
        "    loaded = sorted(\n"
        "        name for name in sys.modules\n"
        "        if any(name == p or name.startswith(p + '.') for p in forbidden)\n"
        "    )\n"
        "    assert loaded == [], f'unexpected modules loaded: {loaded}'\n"
    )
    monkeypatch.setenv("LIVERY_PYTEST", "1")
    result = pytester.runpytest_subprocess(
        "-p", "no:cacheprovider", "-q", "packages/other/tests/test_clean.py"
    )
    result.assert_outcomes(passed=1)


def test_unrelated_item_read_set_excludes_footman_workshop_and_git_init(
    tmp_path: Path,
) -> None:
    """Observed ItemReadSet of a pure package test excludes footman/workshop/git."""
    from livery.extensions.pytest import _runner

    repo_root = tmp_path / "ws"
    _workspace(repo_root, "pure")
    (repo_root / "workshop.toml").write_text(
        '[workspace]\nname = "ws"\nextensions = []\n',
        encoding="utf-8",
    )
    item = "packages/pure/tests/test_pure.py"
    (repo_root / item).write_text("def test_pure() -> None:\n    assert 1 + 1 == 2\n")
    outcomes = _runner.run_items(
        repo_root,
        [item],
        max_workers=1,
        record=False,
    )
    assert len(outcomes) == 1
    outcome = outcomes[0]
    assert outcome.verdict == "green", outcome.stdout + outcome.stderr
    assert outcome.read_set is not None
    leaked = sorted(
        path
        for path in outcome.read_set.files
        if path.startswith(
            (
                "packages/footman/src/livery/footman/",
                "packages/workshop/src/livery/workshop/",
            )
        )
    )
    assert leaked == [], f"unexpected footman/workshop files in ItemReadSet: {leaked}"


def test_nested_run_items_on_active_observed_root_preserves_outer_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Nested run_items on an active observed workspace never clobbers outer state."""
    import json

    from livery.extensions.pytest import _coverage, _observer, _runner
    from livery.workshop import read_ran_items, record_ran_items

    repo = tmp_path / "repo"
    _workspace(repo, "demo")
    item = "packages/demo/tests/test_demo.py"
    (repo / item).write_text("def test_demo() -> None:\n    assert True\n")

    # Seed outer skipped item state as check / coverage.leg top_up leaves it.
    record_ran_items(repo, skipped={item: "a" * 64}, narrowed=True)

    obs_cfg = tmp_path / "outer-observer.json"
    obs_cfg.write_text(
        json.dumps(
            {"item": "outer.py", "out": str(tmp_path / "obs"), "root": str(repo)}
        )
    )
    profile_dir = tmp_path / "outer-profile"
    profile_dir.mkdir()
    monkeypatch.setenv(_observer.OBSERVER_VARIABLE, str(obs_cfg))
    monkeypatch.setenv(_coverage.METER, str(repo / ".coveragerc"))
    monkeypatch.setenv(_runner.PROFILE_DIR_VARIABLE, str(profile_dir))

    with pytest.raises(
        RuntimeError, match="refused on active outer observed workspace"
    ):
        _runner.run_items(repo, [item], max_workers=1, record=True)

    outcomes = _runner.run_items(repo, [item], max_workers=1, record=False)
    assert [o.verdict for o in outcomes] == ["green"]
    # Outer skipped key stays intact; no per-item coverage dir or profile written.
    after = read_ran_items(repo)
    assert after.skipped == {item: "a" * 64}
    assert after.ran == {}
    assert not _coverage.item_coverage_dir(repo, item).exists()
    assert list(profile_dir.iterdir()) == []

    # Invalid / non-mapping / missing-root observer configs fail open as non-matching.
    obs_cfg.write_text("not-json")
    assert _runner._is_active_observed_root(str(repo.resolve())) is False
    obs_cfg.write_text("[]")
    assert _runner._is_active_observed_root(str(repo.resolve())) is False
    obs_cfg.write_text("{}")
    assert _runner._is_active_observed_root(str(repo.resolve())) is False


def test_scoped_pytest_invocation_ignores_unrelated_package_helpers(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Running a single package's test file only checks that package's layout."""
    _workspace(pytester.path, "alpha", "beta")
    (pytester.path / "packages" / "alpha" / "tests" / "test_ok.py").write_text(
        "def test_ok(): pass\n"
    )
    # Offending helper in an unrelated package must not pull beta into alpha's run.
    (pytester.path / "packages" / "beta" / "tests" / "helper.py").write_text("X = 1\n")
    (pytester.path / "packages" / "beta" / "tests" / "test_beta.py").write_text(
        "def test_beta(): pass\n"
    )
    monkeypatch.setenv("LIVERY_PYTEST", "1")
    scoped = pytester.runpytest(
        "-p",
        "no:cacheprovider",
        "-p",
        "no:livery-extensions-pytest-contexts",
        "packages/alpha/tests/test_ok.py",
    )
    scoped.assert_outcomes(passed=1)
    # Targeting beta directly still catches beta's offending helper.
    beta = pytester.runpytest(
        "-p",
        "no:cacheprovider",
        "-p",
        "no:livery-extensions-pytest-contexts",
        "packages/beta/tests/test_beta.py",
    )
    assert beta.ret == pytest.ExitCode.USAGE_ERROR
    beta.stderr.fnmatch_lines(["*helper.py: rename to beta_helper.py*"])


def test_dynamic_sys_path_resolves_package_and_dependency_helpers(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Packages' tests/ dirs join sys.path dynamically without pytest.toml."""
    _workspace(pytester.path, "base", "consumer", "unrelated")
    (pytester.path / "packages" / "base" / "tests" / "base_helper.py").write_text(
        "VALUE = 42\n"
    )
    (pytester.path / "packages" / "consumer" / "workshop.toml").write_text(
        'extensions = ["python"]\nname = "consumer"\n\n'
        '[[depends]]\npath = "packages/base"\nkind = "runtime"\nfloor = "0.1.0"\n'
    )
    (
        pytester.path / "packages" / "consumer" / "tests" / "consumer_helper.py"
    ).write_text("LOCAL = 7\n")
    (pytester.path / "packages" / "consumer" / "tests" / "test_uses.py").write_text(
        "import base_helper\n"
        "import consumer_helper\n\n"
        "def test_imports():\n"
        "    assert base_helper.VALUE == 42\n"
        "    assert consumer_helper.LOCAL == 7\n"
    )
    # Offending helper in an unrelated package must not block a scoped consumer run.
    (pytester.path / "packages" / "unrelated" / "tests" / "helper.py").write_text(
        "BAD = 1\n"
    )
    monkeypatch.setenv("LIVERY_PYTEST", "1")
    scoped = pytester.runpytest_subprocess(
        "-p",
        "no:cacheprovider",
        "--import-mode=importlib",
        "packages/consumer/tests/test_uses.py",
    )
    scoped.assert_outcomes(passed=1)
    # Root tests/ can also import package helpers when targeted directly.
    (pytester.path / "tests").mkdir()
    (pytester.path / "tests" / "test_root.py").write_text(
        "import base_helper\n\ndef test_root():\n    assert base_helper.VALUE == 42\n"
    )
    (pytester.path / "packages" / "unrelated" / "tests" / "helper.py").unlink()
    root_run = pytester.runpytest_subprocess(
        "-p", "no:cacheprovider", "--import-mode=importlib", "tests/test_root.py"
    )
    root_run.assert_outcomes(passed=1)


def test_raw_package_roots_falls_back_on_malformed_or_invalid_contracts(
    tmp_path: Path,
) -> None:
    assert _layout._raw_package_roots(tmp_path) == ("packages",)
    cases = [
        "not = [valid toml",
        'workspace = "not-a-table"\n',
        "[workspace]\npackage-roots = []\n",
        "[workspace]\npackage-roots = [123]\n",
        '[workspace]\npackage-roots = ["/abs"]\n',
        '[workspace]\npackage-roots = ["C:/drive"]\n',
        '[workspace]\npackage-roots = ["a//b"]\n',
        '[workspace]\npackage-roots = ["../escape"]\n',
        '[workspace]\npackage-roots = ["apps", "apps"]\n',
    ]
    for content in cases:
        (tmp_path / "workshop.toml").write_text(content, encoding="utf-8")
        assert _layout._raw_package_roots(tmp_path) == ("packages",), content
    (tmp_path / "workshop.toml").write_text(
        '[workspace]\npackage-roots = ["apps", "libs/sub"]\n', encoding="utf-8"
    )
    assert _layout._raw_package_roots(tmp_path) == ("apps", "libs/sub")


def test_layout_scoping_and_dependency_closure_edge_cases(tmp_path: Path) -> None:
    _workspace(tmp_path, "a", "b")
    pkg_a = (tmp_path / "packages" / "a").resolve()
    pkg_b = (tmp_path / "packages" / "b").resolve()
    # Nested roots prefer the deepest matching root regardless of order.
    assert _layout._enclosing_root(
        tmp_path / "a" / "b" / "c",
        (tmp_path / "a", tmp_path / "a" / "b", tmp_path / "other"),
    ) == (tmp_path / "a" / "b")
    assert _layout._enclosing_root(
        tmp_path / "a" / "b" / "c",
        (tmp_path / "a" / "b", tmp_path / "a", tmp_path / "other"),
    ) == (tmp_path / "a" / "b")
    assert _layout._enclosing_root(tmp_path / "z", (tmp_path / "a",)) is None

    # Scoping edge cases: empty args, bare ::node, root dir, package root dir,
    # absolute file path, group dir, duplicate target, and outside target.
    assert _layout._scoped_packages(tmp_path, ["-q"]) is None
    assert _layout._scoped_packages(tmp_path, ["::test_only"]) is None
    assert _layout._scoped_packages(tmp_path, ["."]) is None
    assert _layout._scoped_packages(tmp_path, ["packages"]) is None
    assert _layout._scoped_packages(tmp_path, ["packages/nonexistent_group"]) is None
    abs_test = str((pkg_a / "tests" / "test_one.py").resolve())
    assert _layout._scoped_packages(tmp_path, [abs_test, abs_test]) == (pkg_a,)
    assert _layout._scoped_packages(tmp_path, ["tests/test_root.py"]) == ()

    # _targets_outside_packages edge cases.
    assert _layout._targets_outside_packages(tmp_path, ["-q", "::test"]) is True
    assert (
        _layout._targets_outside_packages(tmp_path, [str(tmp_path / "tests")]) is True
    )
    assert _layout._targets_outside_packages(tmp_path, [abs_test]) is False

    # test_reach_packages edge cases: duplicate target, missing contract,
    # malformed TOML, non-list depends, non-dict edge, invalid path, valid edge,
    # and missing dep directory.
    (pkg_a / "workshop.toml").write_text(
        'extensions = ["python"]\nname = "a"\n'
        'depends = ["not-a-dict", {path = 123}, {path = "packages/missing"}, '
        '{path = "packages/b"}]\n',
        encoding="utf-8",
    )
    (pkg_b / "workshop.toml").write_text("invalid = [toml", encoding="utf-8")
    no_contract = (tmp_path / "packages" / "empty").resolve()
    no_contract.mkdir()
    bad_depends = (tmp_path / "packages" / "bad_dep").resolve()
    bad_depends.mkdir()
    (bad_depends / "workshop.toml").write_text('depends = "nope"\n', encoding="utf-8")
    closure = _layout.test_reach_packages(
        tmp_path, [pkg_a, pkg_a, no_contract, bad_depends]
    )
    assert closure == tuple(
        sorted([pkg_a, pkg_b, no_contract, bad_depends], key=lambda p: p.as_posix())
    )

    # _test_sys_paths and pytest_configure cleanup (including when an entry is
    # already on sys.path or removed before cleanup runs).
    paths = _layout._test_sys_paths(tmp_path, [abs_test])
    assert paths == (pkg_a / "tests", pkg_b / "tests")
    cleanups: list[object] = []
    cfg = SimpleNamespace(
        rootpath=tmp_path,
        args=[abs_test],
        add_cleanup=cleanups.append,
    )
    existing = str(pkg_a / "tests")
    sys.path.insert(0, existing)
    try:
        _layout.pytest_configure(cfg)  # type: ignore[arg-type]
        assert str(pkg_b / "tests") in sys.path
        assert len(cleanups) == 1
        # Remove entry before cleanup to cover the `if entry in sys.path:` false branch.
        sys.path.remove(str(pkg_b / "tests"))
        cleanups[0]()  # type: ignore[operator]
        # Second configure adds and cleans up normally.
        cleanups.clear()
        _layout.pytest_configure(cfg)  # type: ignore[arg-type]
        assert str(pkg_b / "tests") in sys.path
        cleanups[0]()  # type: ignore[operator]
        assert str(pkg_b / "tests") not in sys.path
    finally:
        if existing in sys.path:
            sys.path.remove(existing)
    # When nothing new is added, no cleanup is registered.
    cleanups.clear()
    empty_cfg = SimpleNamespace(
        rootpath=tmp_path / "nonexistent",
        args=[],
        add_cleanup=cleanups.append,
    )
    _layout.pytest_configure(empty_cfg)  # type: ignore[arg-type]
    assert cleanups == []
    # Direct sessionstart without a stashed configure result falls back to reading.
    _layout.pytest_sessionstart(SimpleNamespace(config=empty_cfg))  # type: ignore[arg-type]


def test_layout_test_reach_pyproject_and_non_transitive_test_edges(
    tmp_path: Path,
) -> None:
    """test_reach_packages follows pyproject deps and stops after 1 test hop."""
    _workspace(tmp_path, "a", "b", "c", "d", "builddep")
    pkg_a = (tmp_path / "packages" / "a").resolve()
    pkg_b = (tmp_path / "packages" / "b").resolve()
    pkg_c = (tmp_path / "packages" / "c").resolve()
    pkg_d = (tmp_path / "packages" / "d").resolve()
    pkg_build = (tmp_path / "packages" / "builddep").resolve()

    # A --test--> B --test--> C and B --runtime--> D, plus A --build--> builddep.
    (pkg_a / "pyproject.toml").write_text(
        '[build-system]\nrequires = ["builddep>=0.1"]\n'
        '[project]\nname = "a"\n'
        '[project.optional-dependencies]\ntest = ["b>=0.1", " "]\n',
        encoding="utf-8",
    )
    (pkg_b / "pyproject.toml").write_text(
        '[project]\nname = "b"\ndependencies = [123, "d>=0.1"]\n'
        '[project.optional-dependencies]\ntest = ["c>=0.1"]\n',
        encoding="utf-8",
    )
    (pkg_c / "pyproject.toml").write_text('[project]\nname = "c"\n', encoding="utf-8")
    (pkg_d / "pyproject.toml").write_text('[project]\nname = "d"\n', encoding="utf-8")
    (pkg_build / "pyproject.toml").write_text(
        '[project]\nname = "builddep"\n', encoding="utf-8"
    )
    # Malformed sibling must not break tolerant graph fallback.
    bad_py = (tmp_path / "packages" / "bad_py").resolve()
    bad_py.mkdir()
    (bad_py / "workshop.toml").write_text("bad = [toml", encoding="utf-8")
    (bad_py / "pyproject.toml").write_text("bad = [toml", encoding="utf-8")

    reached = _layout.test_reach_packages(tmp_path, [pkg_a])
    assert pkg_a in reached
    assert pkg_b in reached
    assert pkg_d in reached
    assert pkg_build in reached
    # 2-hop test edge (A --test--> B --test--> C) is NOT transitive.
    assert pkg_c not in reached

    # Direct outside-root target is preserved without crashing.
    outside = (tmp_path.parent / f"{tmp_path.name}_outside").resolve()
    outside.mkdir()
    (outside / "workshop.toml").write_text(
        '[[depends]]\npath = "packages/d"\nkind = "runtime"\n', encoding="utf-8"
    )
    outside_reached = _layout.test_reach_packages(tmp_path, [outside])
    assert outside in outside_reached

    # Malformed pyproject / non-dict project table in leaf packages return cleanly.
    assert _layout._extract_req_name(123) == ""
    assert _layout._extract_req_name("   ") == ""
    assert _layout._extract_req_name("My_Pkg.Name[extra]>=1.0") == "my-pkg-name"
    assert _layout._manifest_has_dependencies(bad_py) is False
    nondict = tmp_path / "packages" / "nondict"
    nondict.mkdir()
    (nondict / "pyproject.toml").write_text('project = "nope"\n', encoding="utf-8")
    assert _layout._manifest_has_dependencies(nondict) is False
    assert _layout._manifest_has_dependencies(pkg_a) is True
    assert _layout._manifest_has_dependencies(pkg_c) is False
    with_dep = tmp_path / "packages" / "with_dep"
    with_dep.mkdir()
    (with_dep / "pyproject.toml").write_text(
        '[project]\nname = "with-dep"\ndependencies = ["d>=0.1"]\n', encoding="utf-8"
    )
    assert _layout._manifest_has_dependencies(with_dep) is True
    with_build = tmp_path / "packages" / "with_build"
    with_build.mkdir()
    (with_build / "pyproject.toml").write_text(
        '[build-system]\nrequires = ["builddep>=0.1"]\n', encoding="utf-8"
    )
    assert _layout._manifest_has_dependencies(with_build) is True


def test_layout_observer_precomputed_and_fallback_edge_cases(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cover _observer_precomputed, _raw_discovered_package_dirs, and fallbacks."""
    import json

    from livery.extensions.pytest import _observer

    # 1. Observer config missing, corrupt, non-dict, mismatched, or without root.
    monkeypatch.delenv(_observer.OBSERVER_VARIABLE, raising=False)
    assert _layout._observer_precomputed(tmp_path) == (None, None)

    cfg = tmp_path / "obs.json"
    monkeypatch.setenv(_observer.OBSERVER_VARIABLE, str(cfg))
    cfg.write_text("{bad", encoding="utf-8")
    assert _layout._observer_precomputed(tmp_path) == (None, None)
    cfg.write_text("[]", encoding="utf-8")
    assert _layout._observer_precomputed(tmp_path) == (None, None)
    cfg.write_text(
        json.dumps({"root": str(tmp_path / "other"), "package_roots": ["apps"]}),
        encoding="utf-8",
    )
    assert _layout._observer_precomputed(tmp_path) == (None, None)
    real_resolve = Path.resolve

    def _oserror_resolve(self: Path, strict: bool = False) -> Path:
        if self.name == "bad_obs_root":
            raise OSError("unresolvable")
        return real_resolve(self, strict=strict)

    monkeypatch.setattr(Path, "resolve", _oserror_resolve)
    cfg.write_text(
        json.dumps({"root": str(tmp_path / "bad_obs_root")}), encoding="utf-8"
    )
    assert _layout._observer_precomputed(tmp_path) == (None, None)
    monkeypatch.setattr(Path, "resolve", real_resolve)
    cfg.write_text(
        json.dumps({"package_roots": ["apps"], "test_sys_paths": [str(tmp_path)]}),
        encoding="utf-8",
    )
    assert _layout._observer_precomputed(tmp_path) == (("apps",), (tmp_path,))
    monkeypatch.delenv(_observer.OBSERVER_VARIABLE, raising=False)

    # 2. _manifest_has_dependencies with optional-dependencies.test.
    with_test_extra = tmp_path / "packages" / "with_test"
    with_test_extra.mkdir(parents=True)
    (with_test_extra / "pyproject.toml").write_text(
        '[project]\nname = "wt"\n[project.optional-dependencies]\ntest = ["x"]\n',
        encoding="utf-8",
    )
    assert _layout._manifest_has_dependencies(with_test_extra) is True

    # 3. _raw_discovered_package_dirs falls back to () on ValueError/OSError.
    from livery import workshop

    def _boom(_root: Path) -> tuple[Path, ...]:
        raise ValueError("bad root")

    monkeypatch.setattr(workshop, "package_directories", _boom)
    assert _layout._raw_discovered_package_dirs(tmp_path) == ()

    # 4. _synthetic_packages_and_edges skips outside-root dirs, unnamed build reqs,
    #    and duplicates.
    _workspace(tmp_path, "syn_a", "syn_b")
    syn_a = (tmp_path / "packages" / "syn_a").resolve()
    syn_b = (tmp_path / "packages" / "syn_b").resolve()
    outside = (tmp_path.parent / f"{tmp_path.name}_ext_out").resolve()
    outside.mkdir(exist_ok=True)
    (syn_a / "workshop.toml").write_text('extensions = ["python"]\n', encoding="utf-8")
    (syn_a / "pyproject.toml").write_text(
        '[build-system]\nrequires = ["unknown>=1.0"]\n[project]\nname = "syn-a"\n',
        encoding="utf-8",
    )
    (syn_b / "workshop.toml").write_text('extensions = ["python"]\n', encoding="utf-8")
    (syn_b / "pyproject.toml").write_text('[project]\nname = ""\n', encoding="utf-8")
    monkeypatch.setattr(
        _layout, "_raw_discovered_package_dirs", lambda _r: (outside, syn_a, syn_b)
    )
    syn_pkgs, syn_edges = _layout._synthetic_packages_and_edges(
        tmp_path, [syn_a, syn_a, outside, with_test_extra.resolve()]
    )
    assert {p.path for p in syn_pkgs} == {
        "packages/syn_a",
        "packages/syn_b",
        "packages/with_test",
    }
    assert "packages/syn_a" not in syn_edges

    # 5. test_reach_packages re-raises unexpected errors and handles subtarget owners.
    def _unexpected(*_a: object, **_kw: object) -> object:
        raise RuntimeError("boom")

    monkeypatch.setattr(workshop, "discover_packages", lambda _r: ())
    monkeypatch.setattr(workshop, "build_repository_graph", _unexpected)
    with pytest.raises(RuntimeError, match="boom"):
        _layout.test_reach_packages(tmp_path, [with_test_extra])

    class _FakeGraph:
        packages = (
            workshop.Package(
                directory=syn_a, path="packages/syn_a", name="syn-a", depends=()
            ),
        )

        def reach(self, _seeds: object, *, purpose: str = "test") -> frozenset[str]:
            del purpose
            return frozenset(
                {
                    "packages/syn_a/plugin:footman.tasks:source",
                    "nonexistent/ghost/sub:source",
                }
            )

    monkeypatch.setattr(workshop, "discover_packages", lambda _r: _FakeGraph.packages)
    monkeypatch.setattr(
        workshop, "build_repository_graph", lambda *_a, **_kw: _FakeGraph()
    )
    (syn_a / "workshop.toml").write_text(
        'name = "syn-a"\n[[depends]]\npath = "packages/syn_b"\nkind = "runtime"\n',
        encoding="utf-8",
    )
    reached = _layout.test_reach_packages(tmp_path, [syn_a])
    assert syn_a in reached
