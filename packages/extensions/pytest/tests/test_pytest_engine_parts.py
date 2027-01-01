"""What ``test.pytest`` hands the engine: a result per file, its coverage within."""

from __future__ import annotations

import dataclasses
import json
import os
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from extensions_pytest_host import (
    _bind_pytest_sdk_host as _bind_pytest_sdk_host,
)
from livery.extensions.pytest import _runner, _steps
from livery.extensions.pytest._coverage import METER
from livery.footman import Failed
from livery.workshop_sdk import Edge, Package, StepInput, UnitResult, bind_host
from livery.workshop_sdk.testing import MemoryHost


def _step(*scoped: object, units: tuple[str, ...] = ()) -> StepInput:
    return StepInput(
        target=".",
        units=units,
        config={"scoped_packages": list(scoped)},
    )


def _package(root: Path, path: str, *depends: str) -> Package:
    return Package(
        root / path,
        path,
        Path(path).name,
        tuple(Edge(path=one, kind="runtime", floor="0") for one in depends),
        extensions=("python",),
    )


# --- what the step reads from the engine -------------------------------------


def test_a_scoped_entry_without_a_usable_path_names_no_suite(tmp_path: Path) -> None:
    (tmp_path / "packages/a/tests").mkdir(parents=True)
    (tmp_path / "packages/a/tests/test_a.py").write_text("def test_a(): pass\n")
    (tmp_path / "packages/bare").mkdir()
    entries = ("text", {"path": ""}, {"path": "."}, {"path": "packages/bare"})
    step = _step(*entries, {"path": "packages/a"})
    with bind_host(
        MemoryHost(answers={("workshop.workspace-dir", "."): str(tmp_path)})
    ):
        assert _steps.discover_pytest_units(step) == ("packages/a/tests/test_a.py",)
    suites = _steps._resolve_suites(tmp_path, step)
    assert [suite.path for suite in suites] == ["packages/bare", "packages/a"]


def test_an_unreadable_workspace_still_resolves_the_suites_it_was_handed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(_root: Path) -> Any:
        raise ValueError("bad contract")

    (tmp_path / "workshop.toml").write_text("")
    monkeypatch.setattr(_steps, "discover_packages", broken)
    monkeypatch.setattr(_steps, "workspace_suite", broken)
    handed = {
        "path": "packages/a",
        "name": "acme-a",
        "metadata": {"depends": [{"path": "packages/b"}, "text", {}]},
    }
    (suite,) = _steps._resolve_suites(tmp_path, _step(handed))
    assert (suite.name, suite.directory) == ("acme-a", tmp_path / "packages/a")
    assert [edge.path for edge in suite.depends] == ["packages/b"]


# --- how the step answers ----------------------------------------------------


def _judge(
    root: Path,
    monkeypatch: pytest.MonkeyPatch,
    runner: Any,
    *,
    units: tuple[str, ...] = (),
) -> Any:
    monkeypatch.setattr(_steps, "ask", lambda _root, _query: runner)
    monkeypatch.setattr(_steps, "contributions_for", lambda *_a: ())
    step = _step({"path": "packages/a"}, units=units)
    with bind_host(MemoryHost(answers={("workshop.workspace-dir", "."): str(root)})):
        return _steps.judge_test(step)


def _collect(*results: UnitResult) -> None:
    bucket = _runner._ENGINE_RESULT_COLLECTOR.get()
    assert bucket is not None
    bucket.extend(results)


def test_a_runner_that_fails_before_any_test_did_keeps_its_own_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def crash(*_a: object, **_k: object) -> None:
        raise Failed("pytest could not start")

    with pytest.raises(Failed, match="could not start"):
        _judge(tmp_path, monkeypatch, crash)


def test_the_runners_failure_rides_the_first_red_file_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def red(*_a: object, **_k: object) -> None:
        _collect(
            UnitResult(unit="ok", status="ok"),
            UnitResult(unit="one", status="failed", reads={"kept": 1}),
            UnitResult(unit="two", status="failed"),
        )
        raise Failed("2 files failed")

    ok, one, two = _judge(tmp_path, monkeypatch, red)
    assert dict(one.reads) == {"kept": 1, "fail_message": "2 files failed"}
    assert "fail_message" not in ok.reads
    assert "fail_message" not in two.reads


def test_a_runner_that_passes_hands_on_what_it_collected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    green = UnitResult(unit="packages/a/tests/test_a.py", status="ok")

    def passes(*_a: object, **_k: object) -> None:
        _collect(green)

    assert _judge(tmp_path, monkeypatch, passes) == (green,)
    # Files of no suite in the run reach no runner at all.
    alone = _judge(tmp_path, monkeypatch, passes, units=("elsewhere/test_b.py",))
    assert alone.status == "skipped"


def test_a_runner_that_collects_nothing_answers_for_what_it_was_handed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked: list[dict[str, tuple[str, ...]]] = []

    def quiet(*_a: object, selection: dict[str, tuple[str, ...]], **_k: object) -> None:
        asked.append(selection)

    def units(answered: tuple[UnitResult, ...]) -> list[tuple[str, str]]:
        return [(one.unit, one.status) for one in answered]

    item = "packages/a/tests/test_a.py"
    handed = (item, "elsewhere/test_b.py")
    found = _judge(tmp_path, monkeypatch, quiet, units=handed)
    assert units(found) == [(name, "ok") for name in handed]
    # A file under no suite of the run is handed to no runner.
    assert asked == [{"packages/a": (item,)}]
    assert units(_judge(tmp_path, monkeypatch, quiet)) == [("packages/a", "ok")]


# --- the results themselves --------------------------------------------------


def _outcome(item: str, *, collected: bool = True) -> _runner.ItemOutcome:
    return _runner.ItemOutcome(
        item=item,
        code=0,
        collected=collected,
        verdict="green" if collected else "skipped",
        stdout="",
        stderr="",
        read_set=None,
        duration=0.1,
    )


def test_a_file_that_left_no_data_has_no_coverage_part(tmp_path: Path) -> None:
    reduce = _runner._reduce_item_coverage_parts
    empty = _outcome("tests/test_none.py", collected=False)
    assert reduce(tmp_path, (empty,), ()) == {}
    assert reduce(tmp_path, (_outcome("tests/test_a.py"),), ()) == {}


def test_a_file_is_measured_within_what_its_package_reaches(tmp_path: Path) -> None:
    top = _package(
        tmp_path, "packages/top", "packages/base", "packages/left", "packages/right"
    )
    left = _package(tmp_path, "packages/left", "packages/base")
    right = _package(tmp_path, "packages/right", "packages/base", "packages/gone")
    base = _package(tmp_path, "packages/base")
    other = _package(tmp_path, "packages/other")
    every = (top, left, right, base, other)
    within = _runner._closure_prefixes_for
    assert within(every, None) is None
    assert within(every, base) == ["packages/base/"]
    assert within(every, top) == [
        "packages/base/",
        "packages/left/",
        "packages/right/",
        "packages/top/",
    ]


def test_the_engine_gets_a_result_per_file_with_its_own_coverage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from livery.extensions.coverage import _format

    source = "packages/demo/src/demo_mod.py"
    tests = tmp_path / "packages/demo/tests"
    tests.mkdir(parents=True)
    (tmp_path / source).parent.mkdir()
    (tmp_path / source).write_text(
        "def one():\n    return 1\n\n\ndef two():\n    return 2\n"
    )
    (tmp_path / "packages/demo/pyproject.toml").write_text(
        '[project]\nname = "demo"\nversion = "0"\n'
    )
    (tmp_path / "packages/demo/workshop.toml").write_text('name = "demo"\n')
    (tmp_path / "workshop.toml").write_text(
        '[workspace]\nname = "acme"\nextensions = []\n'
    )
    head = (
        "import sys\n"
        f"sys.path.insert(0, {str((tmp_path / source).parent)!r})\n"
        "import demo_mod\n\n\n"
    )
    (tests / "test_ok.py").write_text(
        head + "def test_one():\n    assert demo_mod.one() == 1\n"
    )
    (tests / "test_red.py").write_text(
        head + "def test_two():\n    assert demo_mod.two() == 1\n"
    )
    (tests / "test_none.py").write_text("X = 1\n")
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests/test_root.py").write_text(
        head + "def test_both():\n    assert demo_mod.one() < demo_mod.two()\n"
    )
    config = tmp_path / ".coveragerc"
    config.write_text("[run]\nbranch = true\nrelative_files = true\nparallel = true\n")
    environment = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(("COVERAGE_", "COV_CORE_"))
    }
    environment[METER] = str(config)
    monkeypatch.setattr(_runner, "ci_run", lambda: None)

    with _runner.collect_engine_unit_results() as results:
        failures = _runner.ci_item_runner(
            dirs=("packages/demo/tests", "tests"),
            root=tmp_path,
            env=environment,
            serial=True,
        )

    found = {result.unit.rsplit("/", 1)[-1]: result for result in results}
    assert {name: result.status for name, result in found.items()} == {
        "test_none.py": "skipped",
        "test_ok.py": "ok",
        "test_red.py": "failed",
        "test_root.py": "ok",
    }
    assert failures == [found["test_red.py"].message]
    assert "footprint" in found["test_ok.py"].reads
    assert dict(found["test_none.py"].parts) == {}

    def lines(name: str) -> set[int]:
        raw = found[name].parts["coverage"]
        assert isinstance(raw, bytes)
        held = json.loads(raw)
        part = _format.from_stored(held["parts"][0], held["facts"], source=name)
        assert part.unit == found[name].unit
        return set(part.files[source].executed)

    # Each file's part holds the lines that file ran, never its neighbour's.
    assert lines("test_ok.py") == {1, 2, 5}
    assert lines("test_red.py") == {1, 5, 6}
    assert lines("test_root.py") == {1, 2, 5, 6}

    # A file whose data is gone has no part, and takes nobody else's.
    asked = (_outcome(found["test_ok.py"].unit), _outcome("tests/test_gone.py"))
    parts = _runner._reduce_item_coverage_parts(tmp_path, asked, ())
    assert set(parts) == {found["test_ok.py"].unit}


def test_data_that_already_names_its_file_is_read_by_that_name(
    tmp_path: Path,
) -> None:
    from coverage import CoverageData

    from livery.extensions.coverage import _format
    from livery.extensions.pytest._coverage import DATA_FILE, item_coverage_dir

    item, source = "tests/test_a.py", tmp_path / "mod.py"
    source.write_text("A = 1\nB = 2\nC = 3\n")
    held = item_coverage_dir(tmp_path, item)
    held.mkdir(parents=True)
    data = CoverageData(basename=str(held / f"{DATA_FILE}.one"))
    for context, arcs in ((item, [(-1, 1), (1, 2)]), ("tests/test_b.py", [(2, 3)])):
        data.set_context(context)
        data.add_arcs({str(source): arcs})
    data.close()
    parts = _runner._reduce_item_coverage_parts(tmp_path, (_outcome(item),), ())
    read = json.loads(parts[item])
    part = _format.from_stored(read["parts"][0], read["facts"], source=item)
    # Line 3 ran under the other file's name alone.
    assert set(part.files["mod.py"].executed) == {1, 2}


def test_a_file_keeps_what_every_other_measurer_read_of_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from coverage import CoverageData

    from livery.extensions.coverage import Reading, _format, _parts, build_part
    from livery.extensions.pytest._coverage import (
        DATA_FILE,
        MEASURER,
        item_coverage_dir,
    )

    (tmp_path / "workshop.toml").write_text('[workspace]\nname = "acme"\n')
    (tmp_path / "mod.py").write_text("A = 1\n")
    (tmp_path / "lib.rs").write_text("fn one() {}\n")
    reaches, plain = "tests/test_native.py", "tests/test_plain.py"
    for item in (reaches, plain):
        held = item_coverage_dir(tmp_path, item)
        held.mkdir(parents=True)
        data = CoverageData(basename=str(held / f"{DATA_FILE}.one"))
        data.set_context(item)
        data.add_arcs({str(tmp_path / "mod.py"): [(-1, 1)]})
        data.close()

    class Compiled:
        def leg(self, root: Path, units: Any) -> list[dict[str, Any]]:
            # Both files ran; the compiled module was reached by one of them.
            return [
                build_part(
                    root,
                    unit["unit"],
                    {"lib.rs": Reading({1: 3})} if unit["unit"] == reaches else {},
                    "llvm",
                )
                for unit in units
            ]

    class Own:
        def leg(self, _root: Path, _units: Any) -> list[dict[str, Any]]:
            raise AssertionError("the step reduces its own measurer's data itself")

    monkeypatch.setattr(
        _parts, "ask", lambda *_a: {MEASURER: Own(), "compiled": Compiled()}
    )
    stored = _runner._reduce_item_coverage_parts(
        tmp_path, (_outcome(reaches), _outcome(plain)), ()
    )

    def files(item: str) -> list[set[str]]:
        held = json.loads(stored[item])
        return [
            set(_format.from_stored(part, held["facts"], source=item).files)
            for part in held["parts"]
        ]

    assert files(reaches) == [{"mod.py"}, {"lib.rs"}]
    assert files(plain) == [{"mod.py"}]


def test_a_read_set_with_unrecorded_reads_keeps_a_fallback_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from livery.extensions.pytest import _observer

    asked: list[str] = []

    def answer(_root: Path, op: str, _payload: object = None) -> str:
        asked.append(op)
        return "whole closure"

    monkeypatch.setattr(_runner, "_host_unit_op", answer)
    (tmp_path / "test_a.py").write_text("def test_it(): pass\n")
    raw = _observer.RawReads(
        files={}, absent=(), dirs={}, dists={}, native_tools=(), unrecorded=True
    )
    _runner._merge_extra_reads(raw, tmp_path, "test_a.py")
    cache: dict[str, str] = {}
    for _ in range(2):
        _runner._merge_extra_reads(raw, tmp_path, "test_a.py", fallback_cache=cache)
    # Without a cache each call asks; with one, the second reads it.
    assert asked == ["fallback-fp"] * 2
    assert set(cache.values()) == {"whole closure"}


def test_a_repeated_file_tells_the_engine_each_verdict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    item = "tests/test_flaky.py"
    (tmp_path / "tests").mkdir()
    (tmp_path / item).write_text("def test_it(): pass\n")
    (tmp_path / "workshop.toml").write_text('[workspace]\nname = "acme"\n')
    repeated = dataclasses.replace(
        _outcome(item), repeats=2, repeat_verdicts=("green", "red")
    )
    monkeypatch.setattr(_runner, "ci_run", lambda: None)
    monkeypatch.setattr(_runner, "run_items", lambda *_a, **_k: (repeated,))
    with _runner.collect_engine_unit_results() as results:
        _runner.ci_item_runner(dirs=("tests",), root=tmp_path, env={}, serial=True)
    assert [one.reads["repeat_verdicts"] for one in results] == [["green", "red"]]
    assert "footprint" not in results[0].reads


def test_a_host_without_recorded_times_still_runs_the_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests/test_a.py").write_text("def test_it(): pass\n")
    asked: list[object] = []

    def run_items(*_a: object, durations: object, **_k: object) -> tuple[()]:
        asked.append(durations)
        return ()

    def answer(_root: Path, op: str, _payload: object = None) -> object:
        return {"durations": None} if op == "durations" else False

    leg = SimpleNamespace(leg="test-ubuntu-latest-3.14")
    monkeypatch.setattr(_runner, "ci_run", lambda: leg)
    monkeypatch.setattr(_runner, "_host_unit_op", answer)
    monkeypatch.setattr(_runner, "_changed_test_items", lambda *_a: ())
    monkeypatch.setattr(_runner, "run_items", run_items)
    with _runner.collect_engine_unit_results() as results:
        _runner.ci_item_runner(dirs=("tests",), root=tmp_path, env={}, serial=True)
    assert asked == [{}]
    assert results == []


def test_the_runner_asks_the_host_already_bound() -> None:
    query = "workshop.unit-ops:selection-disabled"
    with bind_host(MemoryHost(answers={(query, "."): True})):
        assert _runner._host_unit_op(Path("elsewhere"), "selection-disabled") is True
