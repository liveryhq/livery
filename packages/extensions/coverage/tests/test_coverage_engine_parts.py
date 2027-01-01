"""The coverage the engine's results carry, and a host that cannot answer for it."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest

from extensions_coverage_meter import part, stored_unit
from livery import git
from livery.extensions.coverage import _leg, _parts, _record, _union
from livery.workshop import LegScope, Package, RunContext
from livery.workshop_sdk import bind_host
from livery.workshop_sdk.testing import MemoryHost

LEG = "test-ubuntu-latest-3.14"
RUN = RunContext(
    forge="github",
    run_id="7",
    event="pull_request",
    ref="refs/pull/7/merge",
    head_sha="a" * 40,
    leg=LEG,
)


def _suite(root: Path, name: str, *, per_file: bool = False) -> Package:
    directory = root / "packages" / name
    (directory / "tests").mkdir(parents=True)
    (directory / "src").mkdir()
    (directory / "src" / f"{name}.py").write_text("A = 1\nB = 2\n")
    return Package(
        directory,
        f"packages/{name}",
        name,
        (),
        extensions=("python",),
        test_selection="on" if per_file else "off",
    )


def _answers(monkeypatch: pytest.MonkeyPatch, answers: Mapping[str, Any]) -> None:
    """Answer every host question from *answers*, and the rest with None."""

    def ask(_root: Path, op: str, payload: object = None) -> Any:
        del payload
        return answers.get(op)

    monkeypatch.setattr(_leg, "_host_parts_op", ask)
    monkeypatch.setattr(_record, "_host_parts_op", ask)
    monkeypatch.setattr(_union, "_host_parts_op", ask)


# --- a host that answers nothing ---------------------------------------------


def test_without_an_answer_every_suite_counts_and_the_plan_is_unavailable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    suite = _suite(tmp_path, "one")
    (tmp_path / "workshop.toml").write_text('[workspace]\nname = "acme"\n')
    _answers(monkeypatch, {})
    monkeypatch.setattr(_leg, "own_tests", lambda _root: ())
    monkeypatch.setattr(_record, "closure_id", lambda *_a: "sources")
    assert _leg.leg_units_of(tmp_path, (suite,), leg=LEG) == (suite,)
    assert _leg._spooled_engine_units(tmp_path) == ({}, {})
    assert _union._read_plan_shards(tmp_path, "7") == ({}, "unavailable")
    assert _union._read_plan_degraded(tmp_path, "7") == ((), "unavailable")
    assert _union._runner_info(tmp_path) == ((), {})
    assert _record.run_legs(tmp_path, RUN) == ([], "")
    keys = _record.unit_keys(tmp_path, (suite,), (suite,))
    assert keys == {suite.path: "sources"}


def test_a_unit_without_a_contract_is_keyed_by_its_sources(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    suite = _suite(tmp_path, "one")
    monkeypatch.setattr(_record, "closure_id", lambda *_a: "sources")
    keys = _record.unit_keys(tmp_path, (suite,), (suite,))
    assert keys == {suite.path: "sources"}


def test_a_leg_that_left_no_coverage_file_says_why(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    entries = ["text", {"slug": "a", "why": "torn"}, {"slug": "b", "data": None}]
    _answers(monkeypatch, {f"run-legs:{_record.EXTENSION}": entries})
    legs, _why = _record.run_legs(tmp_path, RUN)
    assert [(leg.key, leg.why) for leg in legs] == [
        ("a", "torn"),
        ("b", f".workshop/run-legs/b carries no {_record.RUN_FILE}"),
    ]


def test_a_question_goes_to_the_host_already_bound(tmp_path: Path) -> None:
    host = MemoryHost(answers={("workshop.parts:runner-info", "."): {"x": 1}})
    with bind_host(host):
        assert _record._host_parts_op(tmp_path, "runner-info") == {"x": 1}


# --- which units a suite splits into -----------------------------------------


def test_a_suite_without_a_contract_splits_into_the_files_it_has(
    tmp_path: Path,
) -> None:
    suite = _suite(tmp_path, "one", per_file=True)
    (suite.directory / "tests" / "test_a.py").write_text("")
    (suite.directory / "tests" / "helper.py").write_text("")
    bare = Package(tmp_path / "packages/bare", "packages/bare", "bare", ())
    assert _leg._scan_suite_test_items(bare) == ()
    (only,) = _leg.expand_units(tmp_path, (suite,))
    assert (only.path, only.step) == ("packages/one/tests/test_a.py", "test.pytest")


def test_a_contract_the_host_cannot_split_reads_the_files_itself(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    suite = _suite(tmp_path, "one", per_file=True)
    (suite.directory / "tests" / "test_a.py").write_text("")
    (tmp_path / "workshop.toml").write_text('[workspace]\nname = "acme"\n')
    _answers(monkeypatch, {})
    (only,) = _leg.expand_units(tmp_path, (suite,))
    assert only.path == "packages/one/tests/test_a.py"


def test_the_workspaces_own_tests_count_without_a_contract(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "tests").mkdir()
    own = Package(tmp_path / "tests", "tests", "tests", (), extensions=("python",))
    monkeypatch.setattr("livery.workshop.workspace_suite", lambda _root: own)
    assert _leg.own_tests(tmp_path) == (own,)


def test_a_part_of_another_schema_is_not_readable(tmp_path: Path) -> None:
    (tmp_path / "a.py").write_text("A = 1\n")
    held = stored_unit("a", [part(tmp_path, "a", {"a.py": [1]})])
    payload = {"schema": _record.SCHEMA, "parts": list(held.parts)}
    assert _record.readable_part(payload)
    assert not _record.readable_part({**payload, "schema": _record.SCHEMA + 1})


def test_a_file_two_steps_find_is_one_unit_and_an_empty_suite_stays_whole(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    suite = _suite(tmp_path, "one", per_file=True)
    quiet = _suite(tmp_path, "quiet", per_file=True)
    (tmp_path / "workshop.toml").write_text('[workspace]\nname = "acme"\n')
    item = "packages/one/tests/test_a.py"
    found = {
        "test.first": {suite.path: [item, suite.path]},
        "test.second": {suite.path: [item]},
        "test.torn": "text",
    }
    _answers(monkeypatch, {"discover-units:test": found})
    units = _leg.expand_units(tmp_path, (suite, quiet))
    assert [(unit.path, unit.item, unit.step) for unit in units] == [
        (item, True, "test.first"),
        (quiet.path, False, ""),
    ]


# --- a leg whose results carried their coverage ------------------------------


def _spool(
    root: Path, entries: Mapping[str, str], files: Mapping[str, str]
) -> dict[str, Any]:
    """What the host holds of a leg: each unit's part, and the facts they name."""
    units: dict[str, Any] = {"torn": "text"}
    facts: dict[str, Any] = {}
    for unit, closure in entries.items():
        held = stored_unit(unit, [part(root, unit, {files[unit]: [1]})])
        units[unit] = {"parts": list(held.parts), "closure": closure}
        facts.update(held.facts)
    return {"units": units, "facts": facts}


def _gathered(
    root: Path,
    monkeypatch: pytest.MonkeyPatch,
    packages: tuple[Package, ...],
    units: tuple[_leg.CoverageUnit, ...],
    *,
    run: RunContext | None,
) -> dict[str, tuple[str, int]]:
    """Gather a leg over *units*; each unit it left, by its key and file count."""
    left: dict[str, tuple[str, int]] = {}

    def leave(
        _root: Path, _marker: LegScope, measured: Mapping[str, Any], **_k: Any
    ) -> None:
        left.update({k: (v.closure, len(v.files)) for k, v in measured.items()})

    monkeypatch.setattr("livery.workshop.ci_run", lambda: run)
    monkeypatch.setattr(git, "head_sha", lambda _root: "a" * 40)
    monkeypatch.setattr(_leg, "leg_units_of", lambda *_a, **_k: packages)
    monkeypatch.setattr(_leg, "expand_units", lambda *_a, **_k: units)
    monkeypatch.setattr(_leg, "on_this_shard_units", lambda _root, found: found)
    monkeypatch.setattr(_leg, "_leave_leg", leave)
    monkeypatch.setattr(_record, "closure_id", lambda _r, _p, unit: f"own {unit.name}")
    monkeypatch.setattr(
        _record, "unit_keys", lambda _r, _p, asked: {u.path: "row" for u in asked}
    )
    _leg.gather_leg(root, packages, marker=LegScope("full", leg=LEG))
    return left


def test_a_leg_stores_the_coverage_its_results_carried(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    one = _suite(tmp_path, "one", per_file=True)
    whole = _suite(tmp_path, "whole")
    names = ("ran", "spooled", "unkeyed", "blank")
    paths = {name: f"packages/one/tests/test_{name}.py" for name in names}
    source = dict.fromkeys(paths.values(), "packages/one/src/one.py")
    source[whole.path] = "packages/whole/src/whole.py"
    spooled = _spool(
        tmp_path,
        {
            paths["ran"]: "older",
            paths["spooled"]: "its own",
            paths["unkeyed"]: "unkeyed",
            paths["blank"]: "",
            whole.path: "",
        },
        source,
    )
    _answers(
        monkeypatch,
        {
            "spooled-leg:coverage": spooled,
            "ran-items": {"ran": {paths["ran"]: "proved"}, "skipped": "text"},
        },
    )
    units = (
        *(_leg.CoverageUnit(path, one, item=True) for path in paths.values()),
        _leg.CoverageUnit(whole.path, whole),
    )
    left = _gathered(tmp_path, monkeypatch, (one, whole), units, run=RUN)
    # The key the item ran under wins, then the one its result carried; a
    # result without a key falls back to its package's sources.
    assert left == {
        paths["ran"]: ("proved", 1),
        paths["spooled"]: ("its own", 1),
        paths["unkeyed"]: ("own one", 1),
        paths["blank"]: ("own one", 1),
        whole.path: ("row", 1),
    }


def test_at_a_desk_the_carried_coverage_is_reported_and_not_stored(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    whole = _suite(tmp_path, "whole")
    files = {whole.path: "packages/whole/src/whole.py"}
    _answers(
        monkeypatch,
        {
            "spooled-leg:coverage": _spool(tmp_path, {whole.path: ""}, files),
            "ran-items": {"ran": None, "skipped": None},
        },
    )
    units = (_leg.CoverageUnit(whole.path, whole),)
    assert _gathered(tmp_path, monkeypatch, (whole,), units, run=None) == {}
    printed = capsys.readouterr().out
    assert f"{whole.path} measured (1 files" in printed
    assert "outside CI nothing is stored" in printed


def test_a_host_that_names_no_items_leaves_the_measurers_parts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from livery.footman import Failed

    whole = _suite(tmp_path, "whole")
    _answers(monkeypatch, {})
    units = (_leg.CoverageUnit(whole.path, whole),)
    with pytest.raises(Failed, match="nothing was measured"):
        _gathered(tmp_path, monkeypatch, (whole,), units, run=RUN)


def test_no_unit_asks_no_reduction(tmp_path: Path) -> None:
    assert _leg._reduced_parts(tmp_path, (), ()) == []


def test_no_unit_or_no_contract_asks_no_measurer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def asked(*_args: object) -> dict[str, object]:
        raise AssertionError("no measurer is asked")

    monkeypatch.setattr(_parts, "answer", asked)
    one = {"unit": "tests/test_a.py", "tests": "tests/test_a.py::"}
    assert _parts.other_parts(tmp_path, [one], but="arcs") == [[]]
    (tmp_path / "workshop.toml").write_text("")
    assert _parts.other_parts(tmp_path, [], but="arcs") == []
