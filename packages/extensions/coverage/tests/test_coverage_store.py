"""The coverage record: the refusals and misses first, then the reads and writes."""

from __future__ import annotations

import json
import subprocess
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from extensions_coverage_meter import read_parts, stored_unit
from extensions_coverage_seeds import (  # noqa: F401
    Seeds,
    _seed_home,
    pushed,
    read_files,
    seed_copier,
)
from livery import git
from livery.extensions.coverage import _format as fmt
from livery.extensions.coverage import _record as coverage_record
from livery.workshop import _ci_context
from livery.workshop._ci_context import state_store
from livery.workshop._packages import Edge, Package

LEG = "check-linux-3.14"
RUN = _ci_context.RunContext("gitea", "1013", "push", "refs/heads/main", leg=LEG)
PULL = _ci_context.RunContext(
    "gitea", "1014", "pull_request", "refs/pull/3/merge", leg=LEG, head_ref="feat/x"
)


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, capture_output=True, text=True, check=True
    ).stdout


def _package(root: Path, name: str, depends: tuple[str, ...] = ()) -> Package:
    directory = root / "packages" / name
    (directory / "src" / name).mkdir(parents=True, exist_ok=True)
    (directory / "tests").mkdir(exist_ok=True)
    (directory / "src" / name / "mod.py").write_text("a = 1\n")
    (directory / "tests" / "test_mod.py").write_text("def test_it():\n    pass\n")
    (directory / "workshop.toml").write_text(
        f'extensions = ["python"]\nname = "livery-{name}"\n'
    )
    return Package(
        directory=directory,
        path=f"packages/{name}",
        name=f"livery-{name}",
        depends=tuple(
            Edge(path=f"packages/{dep}", kind="build", floor="0") for dep in depends
        ),
        extensions=("python",),
    )


def _workspace(repo: Path) -> None:
    """A two-package workspace, `top` over `base`, with a lock beside them."""
    (repo / "pyproject.toml").write_text("[project]\nname = 'w'\n")
    (repo / "uv.lock").write_text("version = 1\n")
    _package(repo, "base")
    _package(repo, "top", ("base",))


def _build(base: Path) -> None:
    pushed(base, fill=_workspace)


@pytest.fixture
def work(seeds: Seeds) -> Path:
    """A clone of a bare origin holding the workspace, pushed to main."""
    return seeds("workspace", _build) / "work"


@pytest.fixture(autouse=True)
def _in_ci(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (
        "GITHUB_EVENT_PATH",
        "GITHUB_SHA",
        "GITHUB_REF",
        "GITHUB_JOB",
        "GITHUB_HEAD_REF",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("GITEA_ACTIONS", "true")
    monkeypatch.setenv("GITHUB_RUN_ID", RUN.run_id)
    monkeypatch.setenv("WORKSHOP_LEG", LEG)


def _packages(work: Path) -> tuple[Package, Package]:
    return _package(work, "base"), _package(work, "top", ("base",))


def _part(path: str, lines: dict[str, str] | None = None) -> dict[str, Any]:
    """A unit's part in the line format: each file's statements, all of them run."""
    return {
        "format": 3,
        "unit": path,
        "measurer": {
            "name": "coverage.py",
            "version": "7.16.2",
            "runtime": "CPython 3.14",
            "counts": "presence",
            "branches": "targets",
            "regions": [],
            "judges": ["lines", "branches"],
            "columns": False,
        },
        "contexts": [],
        "files": {
            name: {"digest": "", "statements": held, "hits": held}
            for name, held in (lines or {}).items()
        },
    }


def _unit(
    path: str,
    *,
    closure: str = "a" * 64,
    run: str = "1013",
    lines: dict[str, str] | None = None,
) -> coverage_record.Unit:
    return stored_unit(
        path, (_part(path, lines),), closure=closure, run=run, sha="b" * 40
    )


def _tested(
    path: str,
    contexts: list[str],
    reached: dict[int, set[int]],
    *,
    closure: str = "a" * 64,
    run: str = "1013",
) -> coverage_record.Unit:
    """A unit whose one file's four lines ran, each reached by the contexts named.

    *reached* gives each line's contexts as indexes into *contexts*, as
    the leg's reduction numbered them.
    """
    sets: list[str] = []
    lines: list[list[int]] = []
    for line, held in sorted(reached.items()):
        packed = fmt.pack_set(held)
        if packed not in sets:
            sets.append(packed)
        lines.append([line, sets.index(packed)])
    part = _part(path, {f"{path}/src/m.py": "1-4"})
    part["contexts"] = contexts
    part["files"][f"{path}/src/m.py"]["reached"] = {"sets": sets, "lines": lines}
    return stored_unit(path, (part,), closure=closure, run=run, sha="b" * 40)


def _tests_of(unit: coverage_record.Unit) -> dict[int, set[str]]:
    """The tests that reached each line of *unit*'s one file, by name."""
    (part,) = read_parts(unit)
    (entry,) = part.files.values()
    return {
        line: {part.contexts[index] for index in held}
        for line, held in entry.reached.items()
    }


def _set_of(unit: coverage_record.Unit, line: int) -> str:
    """The set *unit*'s row keeps for *line* of its one file, as stored."""
    (entry,) = unit.parts[0]["files"].values()
    by_line = dict(map(tuple, entry["reached"]["lines"]))
    return str(entry["reached"]["sets"][by_line[line]])


# --- the refusals and misses first --------------------------------------------


def test_a_read_that_cannot_answer_fails_the_test_with_its_reason(
    work: Path, tmp_path: Path
) -> None:
    # A failed read and an absent ref both carry no files; the helper
    # the store assertions read through tells them apart.
    _git(work, "remote", "set-url", "origin", str(tmp_path / "gone.git"))
    with pytest.raises(pytest.fail.Exception, match=r"the read of .+ failed: \S"):
        read_files(state_store(work), coverage_record.record_ref(LEG))


def test_a_fresh_row_whose_context_index_names_no_context_refuses_the_write(
    work: Path,
) -> None:
    # Line 2's set names context 5, and the part numbers two.
    broken = _tested("packages/base", ["", "t1"], {1: {0}, 2: {1}})
    entry = broken.parts[0]["files"]["packages/base/src/m.py"]
    entry["reached"]["sets"][1] = fmt.pack_set({5})
    why = coverage_record.put_record(
        work, RUN, leg=LEG, fresh={"packages/base": broken}
    )
    assert why == (
        "refusing: packages/base's fresh row, part 0:"
        ' files["packages/base/src/m.py"].reached.sets[1]: names context 5, and'
        " the part names 2"
    )
    assert coverage_record.recorded(work, leg=LEG) == coverage_record.Record({})


def test_a_leg_without_a_label_neither_puts_nor_reads(work: Path) -> None:
    why = coverage_record.leave_run(
        work, RUN, leg="", scope="full", packages=(), units={}
    )
    assert why == "refusing: the leg has no label, so its parts have no key"
    held = coverage_record.recorded(work, leg="")
    assert held.failed and held.reason == "this leg has no label"
    why = coverage_record.put_record(work, RUN, leg="", fresh={})
    assert why == "refusing: the leg has no label, so the record has no key"


def test_a_legs_timing_row_rides_the_one_write_of_its_per_run_ref(
    work: Path, tmp_path: Path
) -> None:
    from extensions_coverage_workspace import counting_spawns
    from livery.workshop import RUN_LEGS, read_leg_json
    from livery.workshop._metrics import ROW_FILE, put_leg

    why = coverage_record.leave_run(
        work, RUN, leg=LEG, scope="full", packages=(), units={}
    )
    assert why == ""
    trace = tmp_path / "fm-profile-check.json"
    task = {"ph": "X", "cat": "task", "name": "check", "pid": 1, "tid": 1}
    trace.write_text(json.dumps({"traceEvents": [{**task, "ts": 0, "dur": 12000}]}))
    with counting_spawns() as spawned:
        _lines, why = put_leg(work, RUN, job="check (a, b)", label=LEG, trace=trace)
    assert why == ""
    assert spawned["git push"] == 0
    leg_dir = work / RUN_LEGS / git.slug(LEG)
    row, why = read_leg_json(leg_dir, ROW_FILE)
    assert why == "" and row is not None and row["total_ms"] == 12.0
    lines, why = read_leg_json(leg_dir, coverage_record.RUN_FILE)
    assert why == "" and lines is not None and lines["scope"] == "full"


def test_the_drop_takes_the_legs_measured_lines_with_its_half(
    work: Path, tmp_path: Path
) -> None:
    # The leg writes both row.json and coverage.json into its local leg
    # artifact directory; collect reads them without deleting them, and
    # drop_leg_dir removes the bundle.
    from livery.forge.testing import FakeForge
    from livery.workshop import RUN_LEGS
    from livery.workshop._metrics import (
        ROW_FILE,
        collect,
        drop_leg_dir,
        put_leg,
    )

    fake = FakeForge()
    fake.create_repo("owner", "repo")
    repo = fake.repository("owner", "repo")
    fake.push("owner", "repo", "main", sha="b" * 40)
    why = coverage_record.leave_run(
        work, RUN, leg=LEG, scope="verified", packages=(), units={}
    )
    assert why == ""
    trace = tmp_path / "fm-profile-check.json"
    task = {"ph": "X", "cat": "task", "name": "check", "pid": 1, "tid": 1}
    trace.write_text(json.dumps({"traceEvents": [{**task, "ts": 0, "dur": 12000}]}))
    _lines, why = put_leg(work, RUN, job="check (a, b)", label=LEG, trace=trace)
    assert why == ""
    leg_dir = work / RUN_LEGS / git.slug(LEG)
    assert {p.name for p in leg_dir.glob("*.json")} == {
        ROW_FILE,
        coverage_record.RUN_FILE,
    }
    collect(work, repo, RUN, sha="b" * 40)
    assert {p.name for p in leg_dir.glob("*.json")} == {
        ROW_FILE,
        coverage_record.RUN_FILE,
    }
    drop_leg_dir(work, git.slug(LEG))
    assert not leg_dir.exists()
    assert coverage_record.run_legs(work, RUN) == ([], "")


def test_the_fold_of_the_legs_file_refuses_two_platforms_scopes_packages_or_closures(
    work: Path,
) -> None:
    # Refusals first, each naming what differs.
    base, top = _packages(work)
    del base, top
    with pytest.raises(ValueError, match="no shard left its coverage file"):
        coverage_record.fold_leg([])
    shard = {
        "leg": f"{LEG}-1of2",
        "scope": "full",
        "packages": [],
        "run": "1013",
        "forge": "gitea",
        "units": {"packages/base": coverage_record.unit_fields(_unit("packages/base"))},
        "facts": {},
    }
    with pytest.raises(ValueError, match="belong to 2 platforms"):
        coverage_record.fold_leg([shard, {**shard, "leg": "check-macos-3.14-2of2"}])
    with pytest.raises(ValueError, match=r"different scopes \(affected, full\)"):
        coverage_record.fold_leg([shard, {**shard, "scope": "affected"}])
    with pytest.raises(ValueError, match=r"different packages \(none; packages/top\)"):
        coverage_record.fold_leg([shard, {**shard, "packages": ["packages/top"]}])
    moved = coverage_record.unit_fields(_unit("packages/base", closure="b" * 64))
    with pytest.raises(
        ValueError,
        match=rf"packages/base is measured at closure {'a' * 12} by one shard and"
        rf" {'b' * 12} by another",
    ):
        coverage_record.fold_leg([shard, {**shard, "units": {"packages/base": moved}}])


def test_the_fold_concatenates_the_shards_parts_per_unit_under_the_platform_leg(
    work: Path,
) -> None:
    first = _unit("packages/base", lines={"packages/base/src/base/mod.py": "1"})
    second = _unit("packages/base", lines={"packages/base/src/base/mod.py": "2"})
    top = _unit("packages/top", lines={"packages/top/src/top/mod.py": "1"})
    one = {
        "leg": f"{LEG}-1of2",
        "scope": "affected",
        "packages": ["packages/top", "packages/base"],
        "run": "1013",
        "forge": "gitea",
        "units": {"packages/base": coverage_record.unit_fields(first)},
        "facts": coverage_record.units_facts([first]),
    }
    two = {
        **one,
        "leg": f"{LEG}-2of2",
        "packages": ["packages/base", "packages/top"],
        "units": {
            "packages/base": coverage_record.unit_fields(second),
            "packages/top": coverage_record.unit_fields(top),
        },
        "facts": coverage_record.units_facts([second, top]),
    }
    folded = coverage_record.fold_leg([one, two])
    # The platform leg, the one scope and packages, every unit any shard
    # measured, its parts in shard order; a unit one shard measured is
    # measured.
    assert folded["leg"] == LEG and folded["scope"] == "affected"
    assert folded["packages"] == ["packages/base", "packages/top"]
    assert folded["run"] == "1013" and folded["forge"] == "gitea"
    assert sorted(folded["units"]) == ["packages/base", "packages/top"]
    assert folded["units"]["packages/base"]["parts"] == [*first.parts, *second.parts]
    assert folded["units"]["packages/base"]["closure"] == "a" * 64
    assert folded["units"]["packages/top"]["parts"] == list(top.parts)
    assert set(folded["facts"]) == set(
        coverage_record.units_facts([first, second, top])
    )
    # Read back as the union reads a leg's file: one leg, two units.
    unit, why = coverage_record._parse_unit(
        folded["units"]["packages/base"], facts=folded["facts"]
    )
    assert why == "" and unit is not None and len(unit.parts) == 2
    # The answer to the fold query names the leg's file.
    assert coverage_record.folders(work) == {
        coverage_record.RUN_FILE: coverage_record.fold_leg
    }


def test_the_fold_query_is_answered_while_coverage_is_listed(tmp_path: Path) -> None:
    from livery.workshop import Query, answer

    (tmp_path / "workshop.toml").write_text('[workspace]\nextensions = ["coverage"]\n')
    query: Query[dict[str, object]] = Query("ci.fold")
    folders = answer(tmp_path, query)
    assert folders == {coverage_record.RUN_FILE: coverage_record.fold_leg}


def test_the_puts_refuse_outside_ci(
    work: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from livery.workshop._metrics import put_leg

    monkeypatch.delenv("GITHUB_ACTIONS")
    why = coverage_record.leave_run(
        work, RUN, leg=LEG, scope="full", packages=(), units={}
    )
    assert why == ""
    _lines, why = put_leg(work, RUN, job="check", label=LEG, trace=work / "none.json")
    assert "only a CI run writes" in why
    assert "only a CI run writes" in coverage_record.put_record(
        work, RUN, leg=LEG, fresh={}
    )


def test_only_mains_run_writes_mains_record_and_only_a_branchs_own_run_its_own(
    work: Path,
) -> None:
    fresh = {"packages/base": _unit("packages/base")}
    why = coverage_record.put_record(work, PULL, leg=LEG, fresh=fresh)
    assert why == "refusing: a pull_request run reads main's record and never writes it"
    local = _ci_context.RunContext("gitea", "", "", "", leg=LEG)
    assert "a local run reads main's record" in coverage_record.put_record(
        work, local, leg=LEG, fresh=fresh
    )
    assert coverage_record.recorded(work, leg=LEG) == coverage_record.Record({})
    # A branch's record: its own pull request run writes it, no other run.
    why = coverage_record.put_record(work, PULL, leg=LEG, fresh=fresh, base="feat/y")
    assert why == (
        "refusing: feat/y's record is written by that branch's own pull request"
        " run, not a pull_request run of feat/x"
    )
    why = coverage_record.put_record(work, RUN, leg=LEG, fresh=fresh, base="feat/x")
    assert why.endswith("not a push run of no branch")
    assert coverage_record.put_record(work, PULL, leg=LEG, fresh=fresh, base="") == (
        "refusing: no branch to write a record for"
    )
    assert (
        coverage_record.put_record(work, PULL, leg=LEG, fresh=fresh, base="feat/x")
        == ""
    )
    assert coverage_record.recorded(work, leg=LEG, base="feat/x").units == fresh
    assert coverage_record.recorded(work, leg=LEG) == coverage_record.Record({})
    empty = coverage_record.recorded(work, leg=LEG, base="")
    assert empty.failed and empty.reason == "no branch to read a record for"
    assert coverage_record.record_ref(LEG, "feat/x") == (
        git.NAMESPACE + "proved-parts/coverage/feat-x/" + git.slug(LEG)
    )
    # A synthetic merge-queue branch's push run writes its own record,
    # never another branch's or a non-queue branch's.
    batch_branch = "livery-queue/batch-abc123"
    batch_push = _ci_context.RunContext(
        "github", "42", "push", f"refs/heads/{batch_branch}", leg=LEG
    )
    assert (
        coverage_record.put_record(
            work, batch_push, leg=LEG, fresh=fresh, base=batch_branch
        )
        == ""
    )
    assert coverage_record.recorded(work, leg=LEG, base=batch_branch).units == fresh
    other_why = coverage_record.put_record(
        work, batch_push, leg=LEG, fresh=fresh, base="livery-queue/batch-other"
    )
    assert other_why.startswith(
        "refusing: livery-queue/batch-other's record is written by"
    )
    non_queue_push = _ci_context.RunContext(
        "github", "43", "push", "refs/heads/feat/x", leg=LEG
    )
    non_queue_why = coverage_record.put_record(
        work, non_queue_push, leg=LEG, fresh=fresh, base="feat/x"
    )
    assert non_queue_why.startswith("refusing: feat/x's record is written by")


def test_an_absent_record_is_no_units_and_an_unreachable_store_names_its_reason(
    work: Path, tmp_path: Path
) -> None:
    assert coverage_record.recorded(work, leg=LEG) == coverage_record.Record({})
    assert coverage_record.run_legs(work, RUN) == ([], "")
    _git(work, "remote", "set-url", "origin", str(tmp_path / "gone.git"))
    held = coverage_record.recorded(work, leg=LEG)
    assert held.failed and "could not be read" in held.reason and held.units == {}
    # run_legs reads collected local leg artifacts, so an unreachable
    # remote does not fail it.
    assert coverage_record.run_legs(work, RUN) == ([], "")


def test_a_shards_label_reads_its_platforms_record(work: Path) -> None:
    from dataclasses import replace

    from livery.extensions.coverage._leg import unrecorded

    base, top = _packages(work)
    key = coverage_record.closure_id(work, (base, top), base)
    fresh = {"packages/base": _unit("packages/base", closure=key)}
    from livery.workshop import checkout_time

    prior = checkout_time(work) - timedelta(seconds=10)
    assert coverage_record.put_record(work, RUN, leg=LEG, fresh=fresh, now=prior) == ""
    # The record is the platform leg's, the key the gate job's fold
    # writes under; a shard reads it by its own label.
    held = coverage_record.recorded(work, leg=f"{LEG}-2of2")
    assert not held.failed and held.units == fresh
    assert held == coverage_record.recorded(work, leg=LEG)
    shard = replace(RUN, leg=f"{LEG}-2of2")
    assert unrecorded(work, shard, (base, top), (base,), bases=("main",)) == ()


def test_a_row_of_the_old_schema_is_a_miss_and_the_unit_is_measured_afresh(
    work: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from livery.extensions.coverage._leg import unrecorded

    base, top = _packages(work)
    key = coverage_record.closure_id(work, (base, top), base)
    # Rows of arcs, written before the record held parts: the current
    # row of base at its current closure, and a row kept a day.
    arcs = {"schema": 2, "unit": "packages/base", "closure": key, "run": "5"}
    rows = {
        "packages-base.json": json.dumps(
            {**arcs, "files": {"packages/base/src/base/mod.py": [[-1, 1], [1, -1]]}}
        ),
        f"packages-base.{key}.json": json.dumps({**arcs, "files": {}}),
    }
    ref = coverage_record.record_ref(LEG)
    assert git.put(state_store(work), ref, rows, message="arcs") == ""
    held = coverage_record.recorded(work, leg=LEG)
    assert held.units == {} and not held.failed
    assert [str(item) for item in held.skipped] == [
        f"packages-base.json: schema 2, this reader speaks {coverage_record.SCHEMA};"
        " skipped"
    ]
    # The kept row of the old shape names no moment, so the next write
    # lets it go, and the union never carries it.
    assert held.expired(datetime.now(UTC)) == [f"packages-base.{key}.json"]
    assert held.at("packages/base", key) is None
    # The leg asks the record and finds no measurement: the suite runs.
    assert unrecorded(work, RUN, (base, top), (base,), bases=("main",)) == (base,)
    assert (
        "coverage store: packages/base runs, nothing to reuse (on this leg main's"
        " record holds no measurement of it)" in capsys.readouterr().out
    )
    # The first write of the new schema replaces the row by name and
    # lets the kept one go.
    fresh = {"packages/base": _unit("packages/base", closure=key)}
    assert (
        coverage_record.put_record(
            work, RUN, leg=LEG, fresh=fresh, remove=held.stale(["packages/base"])
        )
        == ""
    )
    again = coverage_record.recorded(work, leg=LEG)
    assert again.units == fresh and again.skipped == () and again.kept == ()


def test_a_row_written_before_rows_named_the_tests_is_a_miss(work: Path) -> None:
    # A row of parts, its suite's tests not named: written by schema 3.
    row = {
        "schema": 3,
        "unit": "packages/base",
        "closure": "a" * 64,
        "run": "5",
        "sha": "b" * 40,
        "parts": [_part("packages/base")],
    }
    ref = coverage_record.record_ref(LEG)
    assert (
        git.put(
            state_store(work), ref, {"packages-base.json": json.dumps(row)}, message="3"
        )
        == ""
    )
    held = coverage_record.recorded(work, leg=LEG)
    assert held.units == {} and not held.failed
    assert [str(item) for item in held.skipped] == [
        f"packages-base.json: schema 3, this reader speaks {coverage_record.SCHEMA};"
        " skipped"
    ]


def test_a_row_that_is_not_a_unit_is_skipped_named_and_stale(work: Path) -> None:
    ref = coverage_record.record_ref(LEG)
    rows = {
        "odd.json": json.dumps({"schema": 99}),
        "bare.json": json.dumps(
            {"schema": coverage_record.SCHEMA, "unit": "packages/x"}
        ),
        "junk.json": "not json",
        # A row of lines, written before the record held arcs: another
        # schema, so the unit is a miss and is measured afresh.
        "packages-base.json": json.dumps(
            {"schema": 1, "unit": "packages/base", "files": {"a.py": [1, 2]}}
        ),
        # A row whose part is of a format this workshop does not read.
        "packages-top.json": json.dumps(
            {
                "schema": coverage_record.SCHEMA,
                "unit": "packages/top",
                "parts": [{**_part("packages/top"), "format": 2}],
            }
        ),
    }
    assert git.put(state_store(work), ref, rows, message="foreign") == ""
    held = coverage_record.recorded(work, leg=LEG)
    assert held.units == {} and not held.failed
    assert sorted(str(item) for item in held.skipped) == [
        "bare.json: carries no unit; skipped",
        "junk.json: does not parse; skipped",
        f"odd.json: schema 99, this reader speaks {coverage_record.SCHEMA}; skipped",
        f"packages-base.json: schema 1, this reader speaks {coverage_record.SCHEMA};"
        " skipped",
        "packages-top.json: holds a part of format 2, and this workshop reads"
        " format 3; skipped",
    ]
    assert sorted(held.stale(())) == [
        "bare.json",
        "junk.json",
        "odd.json",
        "packages-base.json",
        "packages-top.json",
    ]


def test_a_per_run_ref_without_the_file_or_with_a_foreign_one_is_named(
    work: Path,
) -> None:
    from livery.workshop import RUN_LEGS
    from livery.workshop._metrics import ROW_FILE, write_leg_bundle

    slug = git.slug(LEG)
    leg_dir = write_leg_bundle(work, LEG, {ROW_FILE: {"job": "check"}})
    legs, why = coverage_record.run_legs(work, RUN)
    assert why == "" and len(legs) == 1
    assert legs[0].key == slug and legs[0].units == {}
    assert legs[0].why == f"{RUN_LEGS}/{slug} carries no {coverage_record.RUN_FILE}"
    (leg_dir / coverage_record.RUN_FILE).write_text(
        json.dumps({"schema": 99}), encoding="utf-8"
    )
    legs, _why = coverage_record.run_legs(work, RUN)
    assert (
        legs[0].why.startswith(f"{RUN_LEGS}/{slug}/{coverage_record.RUN_FILE}")
        and "schema 99" in legs[0].why
    )


def test_the_closure_id_refuses_a_directory_head_lacks(work: Path) -> None:
    base, _top = _packages(work)
    ghost = Package(
        directory=work / "packages" / "ghost",
        path="packages/ghost",
        name="livery-ghost",
        depends=(),
        extensions=("python",),
    )
    with pytest.raises(git.GitError):
        coverage_record.closure_id(work, (base, ghost), ghost)


def test_the_closure_id_answers_without_a_root_pin(work: Path) -> None:
    # A tree that holds no lock is not an error: the pin contributes
    # nothing and the rest of the identity still stands.
    base, top = _packages(work)
    pinned = coverage_record.closure_id(work, (base, top), base)
    _git(work, "rm", "-q", "uv.lock")
    _git(work, "commit", "-qm", "the lock goes")
    unpinned = coverage_record.closure_id(work, (base, top), base)
    assert unpinned and unpinned != pinned


def test_the_closure_id_reads_the_tree_in_one_process(
    work: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The cost is the process, not the read: a call per path spent 28 git
    # processes on this workspace's own seven packages, and several times
    # that in wall clock on Windows. One in-process read of the tree
    # answers the closure and the pins together, and nothing here may go
    # back to a process per path.
    from extensions_coverage_workspace import counting_spawns

    del monkeypatch
    base, top = _packages(work)
    with counting_spawns() as spawned:
        coverage_record.closure_id(work, (base, top), top)
    assert spawned["git"] == 0, spawned


# --- the identity -------------------------------------------------------------


def test_the_closure_id_follows_the_closure_and_the_root_pins(work: Path) -> None:
    base, top = _packages(work)
    packages = (base, top)
    before = {
        "base": coverage_record.closure_id(work, packages, base),
        "top": coverage_record.closure_id(work, packages, top),
    }
    assert coverage_record.closure(packages, top) == (base, top)
    assert coverage_record.closure(packages, base) == (base,)
    # A change inside the dependency moves the dependant's identity too.
    (work / "packages" / "base" / "src" / "base" / "mod.py").write_text("a = 2\n")
    _git(work, "commit", "-qam", "base changes")
    after = {
        "base": coverage_record.closure_id(work, packages, base),
        "top": coverage_record.closure_id(work, packages, top),
    }
    assert after["base"] != before["base"] and after["top"] != before["top"]
    # A change inside the dependant leaves the dependency's identity alone.
    (work / "packages" / "top" / "src" / "top" / "mod.py").write_text("a = 3\n")
    _git(work, "commit", "-qam", "top changes")
    again = {
        "base": coverage_record.closure_id(work, packages, base),
        "top": coverage_record.closure_id(work, packages, top),
    }
    assert again["base"] == after["base"] and again["top"] != after["top"]
    # A pin change is a dependency change for every suite.
    (work / "uv.lock").write_text("version = 2\n")
    _git(work, "commit", "-qam", "lock moves")
    pinned = coverage_record.closure_id(work, packages, base)
    assert pinned != again["base"]
    # Files outside the closure are not the suite's to store.
    assert coverage_record.in_closure(packages, top, "packages/base/src/base/mod.py")
    assert not coverage_record.in_closure(packages, base, "packages/top/src/top/mod.py")
    assert coverage_record.in_closure(packages, top, "packages\\top\\src\\top\\mod.py")


# --- the reads and the writes -------------------------------------------------


def test_a_legs_lines_ride_its_per_run_ref_and_go_with_it(work: Path) -> None:
    from livery.workshop import _metrics

    unit = _unit("packages/base", lines={"packages/base/src/base/mod.py": "1-3"})
    why = coverage_record.leave_run(
        work,
        RUN,
        leg=LEG,
        scope="affected",
        packages=("packages/base",),
        units={"packages/base": unit},
    )
    assert why == ""
    # The leg's write puts the file; no trace, so no row beside it.
    _lines, why = _metrics.put_leg(
        work, RUN, job="check (a)", label=LEG, trace=work / "none.json"
    )
    assert why == ""
    leg_dir = work / _metrics.RUN_LEGS / git.slug(LEG)
    assert {p.name for p in leg_dir.glob("*.json")} == {coverage_record.RUN_FILE}
    legs, why = coverage_record.run_legs(work, RUN)
    assert why == "" and len(legs) == 1
    leg = legs[0]
    assert (leg.key, leg.label, leg.scope, leg.packages, leg.why) == (
        git.slug(LEG),
        LEG,
        "affected",
        ("packages/base",),
        "",
    )
    assert leg.units == {"packages/base": unit}
    assert unit.files == ("packages/base/src/base/mod.py",)
    _metrics.drop_leg_dir(work, git.slug(LEG))
    assert coverage_record.run_legs(work, RUN) == ([], "")


def test_the_record_is_replaced_in_place_fresh_over_carried_stale_removed(
    work: Path,
) -> None:
    series = coverage_record.record_series(LEG, coverage_record.MAIN)
    assert series.ref == coverage_record.record_ref(LEG)
    assert series.ref == git.NAMESPACE + "proved-parts/coverage/main/" + git.slug(LEG)
    base = _unit("packages/base", run="1", lines={"packages/base/src/b.py": "1"})
    top = _unit("packages/top", closure="c" * 64, run="1")
    ghost = _unit("packages/ghost", run="1")
    fresh = {"packages/base": base, "packages/top": top, "packages/ghost": ghost}
    assert coverage_record.put_record(work, RUN, leg=LEG, fresh=fresh) == ""
    held = coverage_record.recorded(work, leg=LEG)
    assert held.units == fresh and held.skipped == ()
    first = {row.name: row.when for row in series.rows(state_store(work)).rows}
    # The next merge: base fresh again, top carried untouched, ghost gone.
    again = _unit("packages/base", closure="d" * 64, run="2")
    later = _ci_context.RunContext("gitea", "2", "push", "refs/heads/main", leg=LEG)
    stale = held.stale(["packages/base", "packages/top"])
    assert stale == [coverage_record.row_name("packages/ghost")]
    why = coverage_record.put_record(
        work, later, leg=LEG, fresh={"packages/base": again}, remove=stale
    )
    assert why == ""
    held = coverage_record.recorded(work, leg=LEG)
    assert held.units == {"packages/base": again, "packages/top": top}
    rows = {row.name: row.when for row in series.rows(state_store(work)).rows}
    assert rows[coverage_record.row_name("packages/top")] == first["packages-top.json"]
    assert rows["packages-base.json"] > first["packages-base.json"]
    # Another leg's record is another ref.
    assert coverage_record.recorded(work, leg="check-macos-3.13") == (
        coverage_record.Record({})
    )


def test_the_record_prefixes_are_the_head_branch_s_and_main_s_and_no_other() -> None:
    # A run reads two records, its head branch's and main's, so a check
    # leg and the gate job bring those two and no other branch's.
    assert coverage_record.record_prefixes("feat/x") == (
        git.NAMESPACE + "proved-parts/coverage/feat-x/",
        git.NAMESPACE + "proved-parts/coverage/main/",
    )
    for branch in ("", "main"):
        assert coverage_record.record_prefixes(branch) == (
            git.NAMESPACE + "proved-parts/coverage/main/",
        )
    # Each prefix is what every ref of that base's record starts with.
    for base, prefix in zip(
        coverage_record.record_bases("feat/x"),
        coverage_record.record_prefixes("feat/x"),
        strict=True,
    ):
        assert coverage_record.record_ref(LEG, base) == prefix + git.slug(LEG)


def test_a_record_outside_the_prefixes_is_read_through_its_key_group(
    work: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from livery.git import _store

    # Main's run of a squashed tree brings main's record alone, and reads
    # the record of the branch the verified row names all the same: its
    # first read brings that record in one more fetch.
    main = {"packages/base": _unit("packages/base", run="1")}
    branch = {"packages/top": _unit("packages/top", run="2")}
    assert coverage_record.put_record(work, RUN, leg=LEG, fresh=main) == ""
    assert (
        coverage_record.put_record(work, PULL, leg=LEG, fresh=branch, base="feat/x")
        == ""
    )
    origin = _git(work, "remote", "get-url", "origin").strip()
    other = tmp_path / "other"
    _git(tmp_path, "clone", "-q", origin, str(other))
    brought: list[list[str]] = []
    bring = _store._bring

    def _counted(
        store: git.StateStore, snapshot: _store._Snapshot, wanted: dict[str, str]
    ) -> dict[str, str]:
        brought.append(sorted(wanted))
        return bring(store, snapshot, wanted)

    monkeypatch.setattr(_store, "_bring", _counted)
    prefixes = coverage_record.record_prefixes("")
    with git.remote_snapshot(state_store(other), fetch=("verified", *prefixes)):
        assert coverage_record.recorded(other, leg=LEG).units == main
        assert coverage_record.recorded(other, leg=LEG, base="feat/x").units == branch
    assert brought == [
        [coverage_record.record_ref(LEG)],
        [coverage_record.record_ref(LEG, "feat/x")],
    ]


# --- a row a write moves on from stays a day, refusals first -----------------


def test_a_record_that_cannot_be_read_refuses_the_write_naming_why(work: Path) -> None:
    down = coverage_record.Record({}, failed=True, reason="remote down")
    why = coverage_record.put_record(work, RUN, leg=LEG, fresh={}, held=down)
    assert why == (
        f"refusing: main's record on {LEG} could not be read (remote down), so"
        " the rows it keeps are unknown"
    )


def test_a_kept_row_past_the_day_or_without_a_stamp_expires() -> None:
    now = datetime(2026, 10, 1, 12, tzinfo=UTC)
    closure = "c" * 64
    young = coverage_record.kept_name(
        "packages/base", closure, now - timedelta(hours=23)
    )
    old = coverage_record.kept_name("packages/base", closure, now - timedelta(hours=25))
    assert young == f"20260930T130000Z.{closure}.packages-base.json"
    # It ends in its unit's own row name: git pairs files to store one
    # as the difference from another by the end of their names.
    assert young.endswith(coverage_record.row_name("packages/base"))
    record = coverage_record.Record(
        {},
        kept=(
            coverage_record.Kept(young),
            coverage_record.Kept(old),
            coverage_record.Kept(f"packages-base.{closure}.json"),
            coverage_record.Kept(f"packages-base.{closure}.yesterday.json"),
        ),
    )
    assert record.expired(now) == [
        old,
        f"packages-base.{closure}.json",
        f"packages-base.{closure}.yesterday.json",
    ]
    assert record.kept[0].closure == closure
    assert record.kept[0].slug == "packages-base"
    assert record.kept[0].when == now - timedelta(hours=23)


def test_a_row_moved_on_or_dropped_stays_a_day_at_its_closure(work: Path) -> None:
    old, new = "c" * 64, "d" * 64
    base = _unit("packages/base", closure=old, run="1")
    top = _unit("packages/top", closure=old, run="1")
    ghost = _unit("packages/ghost", run="1")
    first = {"packages/base": base, "packages/top": top, "packages/ghost": ghost}
    assert coverage_record.put_record(work, RUN, leg=LEG, fresh=first) == ""
    held = coverage_record.recorded(work, leg=LEG)
    assert held.units == first and held.kept == ()
    # Another merge's run: base moves on, top is measured again at its
    # own closure, and ghost's unit is gone.
    later = _ci_context.RunContext("gitea", "2", "push", "refs/heads/main", leg=LEG)
    moved = _unit("packages/base", closure=new, run="2")
    again = _unit("packages/top", closure=old, run="2")
    stale = held.stale(["packages/base", "packages/top"])
    why = coverage_record.put_record(
        work,
        later,
        leg=LEG,
        fresh={"packages/base": moved, "packages/top": again},
        remove=stale,
        held=held,
    )
    assert why == ""
    held = coverage_record.recorded(work, leg=LEG)
    assert held.units == {"packages/base": moved, "packages/top": again}
    # A read names the kept rows and reads none of them.
    assert all(kept.unit is None for kept in held.kept)
    assert sorted((kept.slug, kept.closure) for kept in held.kept) == [
        ("packages-base", old),
        ("packages-ghost", "a" * 64),
    ]
    # The union asks at the closure its leg skipped on, and the kept row
    # is read then.
    assert held.at("packages/base", old) == base
    assert held.at("packages/base", new) == moved
    assert held.at("packages/ghost", "a" * 64) == ghost
    assert held.at("packages/base", "e" * 64) is None
    # A day on, the next write lets the kept rows go.
    tomorrow = datetime.now(UTC) + timedelta(days=1, minutes=1)
    why = coverage_record.put_record(
        work, later, leg=LEG, fresh={}, held=held, now=tomorrow
    )
    assert why == ""
    held = coverage_record.recorded(work, leg=LEG)
    assert held.kept == ()
    assert held.units == {"packages/base": moved, "packages/top": again}


def _facts_files(work: Path) -> list[str]:
    """The fixed facts files main's record on the leg holds, by name."""
    found = git.read(state_store(work), coverage_record.record_ref(LEG))
    return [name for name in found.names if name.startswith(coverage_record.FACTS)]


def test_a_row_naming_fixed_facts_the_record_lacks_is_skipped_naming_its_content(
    work: Path,
) -> None:
    content = "c" * 40
    base = stored_unit(
        "packages/base",
        [
            {
                **_part("packages/base"),
                "files": {
                    "packages/base/src/b.py": {
                        "digest": content,
                        "statements": "1-2",
                        "hits": "1",
                    }
                },
            }
        ],
    )
    assert (
        coverage_record.put_record(work, RUN, leg=LEG, fresh={"packages/base": base})
        == ""
    )
    (facts,) = _facts_files(work)
    name = facts.removeprefix(coverage_record.FACTS).removesuffix(".json")
    ref = coverage_record.record_ref(LEG)
    assert git.put(state_store(work), ref, {}, message="lose", remove=[facts]) == ""
    held = coverage_record.recorded(work, leg=LEG)
    # The row cannot be read without its facts: a miss, its unit measured
    # afresh, and the row named for the next write to drop.
    assert held.units == {} and not held.failed
    assert [str(item) for item in held.skipped] == [
        f"packages-base.json: names the fixed facts {name} of content"
        f" {content[:12]}, and the record holds no {facts}; skipped"
    ]
    assert held.stale(()) == ["packages-base.json"]


def test_the_record_keeps_one_file_s_fixed_facts_once_and_drops_what_no_row_names(
    work: Path,
) -> None:
    shared = {"packages/base/src/b.py": "1-2"}
    base = _unit("packages/base", closure="c" * 64, run="1", lines=shared)
    top = _unit("packages/top", run="1", lines=shared)
    first = {"packages/base": base, "packages/top": top}
    assert coverage_record.put_record(work, RUN, leg=LEG, fresh=first) == ""
    # Two rows name the facts of one content: the record holds them once.
    (kept_facts,) = _facts_files(work)
    held = coverage_record.recorded(work, leg=LEG)
    assert held.units == first and held.held_facts == (kept_facts,)
    # base moves on to other content: its old row stays a day as a kept
    # row, and so do the facts it names.
    later = _ci_context.RunContext("gitea", "2", "push", "refs/heads/main", leg=LEG)
    moved = _unit(
        "packages/base",
        closure="d" * 64,
        run="2",
        lines={"packages/base/src/b.py": "1-3"},
    )
    why = coverage_record.put_record(
        work, later, leg=LEG, fresh={"packages/base": moved}, held=held
    )
    assert why == ""
    assert len(_facts_files(work)) == 2 and kept_facts in _facts_files(work)
    # top's unit goes: its row is kept a day too, still naming the facts.
    held = coverage_record.recorded(work, leg=LEG)
    why = coverage_record.put_record(
        work,
        later,
        leg=LEG,
        fresh={},
        remove=[coverage_record.row_name("packages/top")],
        held=held,
    )
    assert why == ""
    assert kept_facts in _facts_files(work)
    held = coverage_record.recorded(work, leg=LEG)
    assert held.at("packages/top", "a" * 64) == top
    # A day on, the kept rows go, and the facts no row names go with them.
    tomorrow = datetime.now(UTC) + timedelta(days=1, minutes=1)
    why = coverage_record.put_record(
        work, later, leg=LEG, fresh={}, held=held, now=tomorrow
    )
    assert why == ""
    held = coverage_record.recorded(work, leg=LEG)
    assert held.units == {"packages/base": moved} and held.kept == ()
    assert _facts_files(work) == list(held.held_facts) != [kept_facts]
    # The janitor counts the rows alone.
    from livery.workshop import PROVED_PARTS

    lines = git.sweep(state_store(work), (PROVED_PARTS,), remote=True)
    assert f"  {coverage_record.record_ref(LEG)}: 1 row(s), within its bounds" in lines


def test_a_record_whose_fixed_facts_cannot_be_read_fails_with_the_reason(
    work: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    base = _unit("packages/base", lines={"packages/base/src/b.py": "1-2"})
    assert (
        coverage_record.put_record(work, RUN, leg=LEG, fresh={"packages/base": base})
        == ""
    )
    (facts,) = _facts_files(work)
    rows = git.Series.rows

    # The rows read; the read of the facts they name finds the remote gone.
    def _facts_unread(
        self: git.Series,
        store: git.StateStore,
        *,
        only: Callable[[str], bool] | None = None,
    ) -> git.Rows:
        if only is not None and only(facts):
            return git.Rows((), failed=True, reason="the remote hung up")
        return rows(self, store, only=only)

    monkeypatch.setattr(git.Series, "rows", _facts_unread)
    held = coverage_record.recorded(work, leg=LEG)
    assert held.failed and held.reason == "the remote hung up" and held.units == {}


def test_a_fixed_facts_file_that_does_not_parse_skips_the_rows_naming_it(
    work: Path,
) -> None:
    base = _unit("packages/base", lines={"packages/base/src/b.py": "1-2"})
    assert (
        coverage_record.put_record(work, RUN, leg=LEG, fresh={"packages/base": base})
        == ""
    )
    (facts,) = _facts_files(work)
    ref = coverage_record.record_ref(LEG)
    assert git.put(state_store(work), ref, {facts: "not json"}, message="garble") == ""
    held = coverage_record.recorded(work, leg=LEG)
    # Its row is a miss, measured afresh, and named for the next write.
    assert held.units == {} and not held.failed
    (skipped,) = held.skipped
    assert skipped.name == "packages-base.json"
    assert f"the record holds no {facts}" in skipped.why


def test_a_fresh_row_naming_fixed_facts_no_unit_holds_refuses_the_write(
    work: Path,
) -> None:
    base = _unit("packages/base", lines={"packages/base/src/b.py": "1-2"})
    (name,) = base.named
    why = coverage_record.put_record(
        work, RUN, leg=LEG, fresh={"packages/base": replace(base, facts={})}
    )
    assert why == (
        f"refusing: the rows name the fixed facts {name} of content that was not"
        " read, which no unit holds"
    )
    assert coverage_record.recorded(work, leg=LEG) == coverage_record.Record({})


def test_a_kept_row_that_is_no_unit_answers_nothing_and_a_write_keeps_it(
    work: Path, tmp_path: Path
) -> None:
    base = _unit("packages/base", closure="c" * 64)
    assert (
        coverage_record.put_record(work, RUN, leg=LEG, fresh={"packages/base": base})
        == ""
    )
    closure = "d" * 64
    name = coverage_record.kept_name("packages/base", closure, datetime.now(UTC))
    odd = json.dumps({"schema": coverage_record.SCHEMA, "unit": "packages/base"})
    ref = coverage_record.record_ref(LEG)
    assert git.put(state_store(work), ref, {name: odd}, message="odd") == ""
    held = coverage_record.recorded(work, leg=LEG)
    assert [kept.name for kept in held.kept] == [name]
    assert held.at("packages/base", closure) is None
    # A write reads the kept rows that stay for the facts they name: a
    # store that cannot answer refuses it.
    origin = _git(work, "remote", "get-url", "origin").strip()
    _git(work, "remote", "set-url", "origin", str(tmp_path / "gone.git"))
    why = coverage_record.put_record(work, RUN, leg=LEG, fresh={}, held=held)
    assert why.startswith(f"refusing: main's kept rows on {LEG} could not be read (")
    assert why.endswith("), so the fixed facts they name are unknown")
    # Read, the row that is no unit names no facts, and it stays its day.
    _git(work, "remote", "set-url", "origin", origin)
    assert coverage_record.put_record(work, RUN, leg=LEG, fresh={}, held=held) == ""
    again = coverage_record.recorded(work, leg=LEG)
    assert again.units == {"packages/base": base}
    assert [kept.name for kept in again.kept] == [name]


def test_a_kept_row_that_cannot_be_read_gives_way_to_an_older_one() -> None:
    closure = "c" * 64
    now = datetime(2026, 10, 1, 12, tzinfo=UTC)
    older = _unit("packages/base", closure=closure, run="1")
    newest = coverage_record.kept_name("packages/base", closure, now)
    earlier = coverage_record.kept_name(
        "packages/base", closure, now - timedelta(hours=2)
    )
    record = coverage_record.Record(
        {},
        kept=(coverage_record.Kept(newest), coverage_record.Kept(earlier, older)),
        read_kept=lambda name: None,
    )
    assert record.at("packages/base", closure) == older
    # A kept row named for the closure that holds another closure's
    # measurement answers nothing.
    astray = coverage_record.Record(
        {},
        kept=(coverage_record.Kept(newest, _unit("packages/base", closure="d" * 64)),),
    )
    assert astray.at("packages/base", closure) is None


def test_a_unit_whose_part_holds_no_file_table_names_no_file() -> None:
    unit = coverage_record.Unit(
        "packages/base", "a" * 64, "1013", "b" * 40, ({"format": 3, "files": []},)
    )
    assert unit.files == ()


def test_a_closure_holds_a_package_two_dependants_share_once(tmp_path: Path) -> None:
    base = _package(tmp_path, "base")
    left = _package(tmp_path, "left", ("base",))
    right = _package(tmp_path, "right", ("base",))
    top = _package(tmp_path, "top", ("left", "right"))
    packages = (base, left, right, top)
    assert coverage_record.closure(packages, top) == (base, left, right, top)
    assert coverage_record.closure(packages, left) == (base, left)


def test_a_legs_file_without_a_units_table_or_with_a_row_that_is_no_unit_holds_none(
    work: Path,
) -> None:
    from livery.workshop._metrics import write_leg_bundle

    for units in (["packages/base"], {"packages/base": {"unit": "packages/base"}}):
        row = {"leg": LEG, "scope": "full", "units": units}
        write_leg_bundle(work, LEG, {coverage_record.RUN_FILE: row})
        legs, why = coverage_record.run_legs(work, RUN)
        assert why == ""
        assert [(leg.label, leg.scope, leg.units, leg.why) for leg in legs] == [
            (LEG, "full", {}, "")
        ]


def test_a_part_naming_no_list_of_tests_adds_none_to_the_run_contexts() -> None:
    # A part whose measurer names no name is filed under the empty one.
    unit = coverage_record.Unit(
        "packages/base",
        "a" * 64,
        "1013",
        "b" * 40,
        (
            {"measurer": {"name": "coverage.py"}, "contexts": "t1"},
            {"measurer": "coverage.py", "contexts": ["t2", 3]},
            {"measurer": {"name": 7}, "contexts": ["t3"]},
        ),
    )
    assert coverage_record.run_contexts([{"packages/base": unit}]) == {
        "packages/base": {"": {"t2", "t3"}}
    }


def test_a_row_whose_contexts_are_no_numbering_numbers_nothing(work: Path) -> None:
    # Main's row of top names its tests as no list, and once more twice.
    like = coverage_record.Unit(
        "packages/top",
        "a" * 64,
        "1013",
        "b" * 40,
        (
            {"measurer": {"name": "coverage.py"}, "contexts": "t9"},
            {"measurer": {"name": "coverage.py"}, "contexts": ["t9", "t9"]},
        ),
    )
    fresh = _tested("packages/top", ["t9", "", "t3"], {1: {1}, 2: {0}, 3: {2}})
    why = coverage_record.put_record(
        work,
        RUN,
        leg=LEG,
        fresh={"packages/top": fresh},
        numbered_like={"packages/top": like},
    )
    assert why == ""
    # Its own contexts, sorted, number the row.
    row = coverage_record.recorded(work, leg=LEG).units["packages/top"]
    assert row.parts[0]["contexts"] == ["", "t3", "t9"]
    assert _tests_of(row) == {1: {""}, 2: {"t9"}, 3: {"t3"}}


def test_each_write_numbers_the_tests_as_the_row_it_replaces(work: Path) -> None:
    # The first run: the code outside every test reached line 1, and the
    # tests t2 and t5 the rest.
    first = _tested(
        "packages/base", ["", "t2", "t5"], {1: {0}, 2: {1}, 3: {1, 2}, 4: {2}}
    )
    assert (
        coverage_record.put_record(work, RUN, leg=LEG, fresh={"packages/base": first})
        == ""
    )
    held = coverage_record.recorded(work, leg=LEG)
    assert held.units["packages/base"].parts[0]["contexts"] == ["", "t2", "t5"]
    # A run later t1 is a new test that sorts before t2, and t5's test is
    # gone; the leg numbers the contexts its run recorded, sorted.
    later = _ci_context.RunContext("gitea", "2", "push", "refs/heads/main", leg=LEG)
    second = _tested(
        "packages/base",
        ["", "t1", "t2"],
        {1: {0}, 2: {2}, 3: {1, 2}, 4: {1}},
        closure="c" * 64,
        run="2",
    )
    why = coverage_record.put_record(
        work, later, leg=LEG, fresh={"packages/base": second}, held=held
    )
    assert why == ""
    held = coverage_record.recorded(work, leg=LEG)
    row = held.units["packages/base"]
    # t2 keeps index 1, t5 keeps 2 and no line names it, and t1 takes 3.
    assert row.parts[0]["contexts"] == ["", "t2", "t5", "t1"]
    assert _tests_of(row) == {1: {""}, 2: {"t2"}, 3: {"t1", "t2"}, 4: {"t1"}}
    # The lines t2 alone reached keep their set's bytes, so the two rows
    # differ only where the tests that reached a line did.
    assert _set_of(row, 2) == _set_of(first, 2)
    # The row moved on from stays a day with its own numbering.
    assert held.at("packages/base", "a" * 64) == first
    assert _tests_of(first) == {1: {""}, 2: {"t2"}, 3: {"t2", "t5"}, 4: {"t5"}}


def test_one_run_numbers_a_unit_s_tests_alike_on_every_leg(work: Path) -> None:
    other = "check-macos-3.14"
    # Each leg ran a test the other did not: t3 on this leg alone, t1 on
    # the other.
    linux = {
        "packages/base": _tested(
            "packages/base", ["", "t2", "t3"], {1: {0}, 2: {1}, 3: {2}}
        )
    }
    macos = {
        "packages/base": _tested(
            "packages/base", ["", "t1", "t2"], {1: {0}, 2: {2}, 3: {1}}
        )
    }
    named = coverage_record.run_contexts([linux, macos])
    assert named == {"packages/base": {"coverage.py": {"", "t1", "t2", "t3"}}}
    for leg, rows in ((LEG, linux), (other, macos)):
        why = coverage_record.put_record(
            work, RUN, leg=leg, fresh=rows, run_contexts=named
        )
        assert why == ""
    first = {
        leg: coverage_record.recorded(work, leg=leg).units["packages/base"]
        for leg in (LEG, other)
    }
    # One numbering on both legs, each leg's lines naming its own tests.
    for unit in first.values():
        assert unit.parts[0]["contexts"] == ["", "t1", "t2", "t3"]
    assert _tests_of(first[LEG]) == {1: {""}, 2: {"t2"}, 3: {"t3"}}
    assert _tests_of(first[other]) == {1: {""}, 2: {"t2"}, 3: {"t1"}}
    # The line both legs' t2 reached alone is the same bytes on both.
    assert _set_of(first[LEG], 2) == _set_of(first[other], 2)
    # A run later each leg has a new test of its own: both append both.
    later = _ci_context.RunContext("gitea", "2", "push", "refs/heads/main", leg=LEG)
    linux = {
        "packages/base": _tested(
            "packages/base",
            ["", "t0", "t2"],
            {1: {0}, 2: {2}, 3: {1}},
            closure="c" * 64,
            run="2",
        )
    }
    macos = {
        "packages/base": _tested(
            "packages/base",
            ["", "t2", "t9"],
            {1: {0}, 2: {1}, 3: {2}},
            closure="c" * 64,
            run="2",
        )
    }
    named = coverage_record.run_contexts([linux, macos])
    for leg, rows in ((LEG, linux), (other, macos)):
        held = coverage_record.recorded(work, leg=leg)
        why = coverage_record.put_record(
            work, later, leg=leg, fresh=rows, held=held, run_contexts=named
        )
        assert why == ""
    for leg in (LEG, other):
        row = coverage_record.recorded(work, leg=leg).units["packages/base"]
        assert row.parts[0]["contexts"] == ["", "t1", "t2", "t3", "t0", "t9"]


def test_a_branch_s_first_write_numbers_the_tests_as_main_s_row(work: Path) -> None:
    main = _tested("packages/base", ["", "t2", "t5"], {1: {0}, 2: {1}, 3: {2}})
    assert (
        coverage_record.put_record(work, RUN, leg=LEG, fresh={"packages/base": main})
        == ""
    )
    mains = coverage_record.recorded(work, leg=LEG).units
    # The branch's record holds no row of base yet: it numbers as main's.
    fresh = {
        "packages/base": _tested(
            "packages/base", ["", "t1", "t2"], {1: {0}, 2: {2}, 3: {1}}, run="1014"
        ),
        # No row of top anywhere: its own contexts, sorted, number it.
        "packages/top": _tested(
            "packages/top", ["t9", "", "t3"], {1: {1}, 2: {0}, 3: {2}}, run="1014"
        ),
    }
    why = coverage_record.put_record(
        work, PULL, leg=LEG, fresh=fresh, base="feat/x", numbered_like=mains
    )
    assert why == ""
    branch = coverage_record.recorded(work, leg=LEG, base="feat/x").units
    assert branch["packages/base"].parts[0]["contexts"] == ["", "t2", "t5", "t1"]
    assert _tests_of(branch["packages/base"]) == {1: {""}, 2: {"t2"}, 3: {"t1"}}
    assert branch["packages/top"].parts[0]["contexts"] == ["", "t3", "t9"]
    assert _tests_of(branch["packages/top"]) == {1: {""}, 2: {"t9"}, 3: {"t3"}}


def _contract(work: Path, runners: str) -> None:
    (work / "workshop.toml").write_text(
        '[workspace]\nextensions = ["coverage"]\n\n'
        f'[ci]\nrunners = [{runners}]\npython-versions = ["3.14"]\n'
    )
    for name in ("base", "top"):
        (work / "packages" / name / "pyproject.toml").write_text(
            f'[project]\nname = "livery-{name}"\nversion = "0"\n'
        )


def test_the_current_keys_are_main_and_every_branch_with_every_check_leg_or_none(
    work: Path, tmp_path: Path
) -> None:
    from livery.workshop import _proved

    # No contract at the root: the keys cannot be told, and the janitor
    # drops nothing.
    assert _proved.current_parts_keys(work) is None
    _contract(work, '"ubuntu-latest", "macos-latest"')
    assert _proved.current_parts_keys(work) == {
        ("coverage", "main", "check-ubuntu-latest-3-14"),
        ("coverage", "main", "check-macos-latest-3-14"),
        ("python", "main", "check-ubuntu-latest-3-14"),
        ("python", "main", "check-macos-latest-3-14"),
    }
    # A branch on origin is a base while it lives, spelled ref-safe.
    _git(work, "push", "-q", "origin", "main:refs/heads/feat/x")
    assert _proved.current_parts_keys(work) == {
        ("coverage", "main", "check-ubuntu-latest-3-14"),
        ("coverage", "main", "check-macos-latest-3-14"),
        ("coverage", "feat-x", "check-ubuntu-latest-3-14"),
        ("coverage", "feat-x", "check-macos-latest-3-14"),
        ("python", "main", "check-ubuntu-latest-3-14"),
        ("python", "main", "check-macos-latest-3-14"),
        ("python", "feat-x", "check-ubuntu-latest-3-14"),
        ("python", "feat-x", "check-macos-latest-3-14"),
    }
    # A remote that cannot be listed tells no keys, and nothing is dropped.
    _git(work, "remote", "set-url", "origin", str(tmp_path / "gone.git"))
    assert _proved.current_parts_keys(work) is None


def test_the_janitor_drops_a_closure_keyed_ref_and_keeps_the_record_and_the_marks(
    work: Path,
) -> None:
    from livery.workshop import PROVED_PARTS

    # A ref of a key shape the proved-parts family no longer produces is an
    # orphan under the current keys; the marks series beside it is untouched.
    old = git.NAMESPACE + "proved-parts/coverage/check-linux-3-14/livery-base"
    marks = git.NAMESPACE + "coverage/marks"
    assert git.put(state_store(work), old, {"x": "{}"}, message="old") == ""
    assert git.put(state_store(work), marks, {"m": "{}"}, message="marks") == ""
    _contract(work, '"linux"')
    fresh = {"packages/base": _unit("packages/base")}
    assert coverage_record.put_record(work, RUN, leg=LEG, fresh=fresh) == ""
    # A branch's record lives while the branch does, and goes with it.
    _git(work, "push", "-q", "origin", "main:refs/heads/feat/x")
    assert (
        coverage_record.put_record(work, PULL, leg=LEG, fresh=fresh, base="feat/x")
        == ""
    )
    branch_ref = coverage_record.record_ref(LEG, "feat/x")
    # An orphan lingers a day first: main's run for a merged squash reads
    # the merged branch's record after the merge deleted the branch.
    lines = git.sweep(state_store(work), (PROVED_PARTS,), remote=True)
    assert any(
        line.startswith(
            f"  {old}: no current extension and base and leg produces it; kept "
        )
        for line in lines
    )
    assert read_files(state_store(work), old) == {"x": "{}"}
    later = datetime.now(UTC) + timedelta(days=2)
    lines = git.sweep(state_store(work), (PROVED_PARTS,), remote=True, now=later)
    assert (
        f"  {old}: no current extension and base and leg produces it; dropped" in lines
    )
    assert f"  {coverage_record.record_ref(LEG)}: 1 row(s), within its bounds" in lines
    assert f"  {branch_ref}: 1 row(s), within its bounds" in lines
    assert read_files(state_store(work), old) is None
    assert read_files(state_store(work), marks) == {"m": "{}"}
    assert coverage_record.recorded(work, leg=LEG).units == fresh
    _git(work, "push", "-q", "origin", ":refs/heads/feat/x")
    lines = git.sweep(state_store(work), (PROVED_PARTS,), remote=True)
    assert any(
        line.startswith(
            f"  {branch_ref}: no current extension and base and leg produces it; kept "
        )
        for line in lines
    )
    assert read_files(state_store(work), branch_ref) is not None
    lines = git.sweep(state_store(work), (PROVED_PARTS,), remote=True, now=later)
    assert (
        f"  {branch_ref}: no current extension and base and leg produces it; dropped"
        in lines
    )
    assert read_files(state_store(work), branch_ref) is None
    assert coverage_record.recorded(work, leg=LEG).units == fresh


def test_the_stored_rows_are_every_recorded_unit_and_the_misses_are_named(
    work: Path, tmp_path: Path
) -> None:
    from livery.extensions.coverage._pages import stored_rows

    fresh = {
        "packages/base": _unit("packages/base", lines={"packages/base/src/x.py": "1"}),
        "packages/top": _unit("packages/top", lines={"packages/top/src/x.py": "1-2"}),
    }
    assert coverage_record.put_record(work, RUN, leg=LEG, fresh=fresh) == ""
    held, misses = stored_rows(work, [LEG, "check-other"])
    assert held == {LEG: fresh}
    assert misses == ["main/check-other: nothing recorded"]
    _git(work, "remote", "set-url", "origin", str(tmp_path / "gone.git"))
    held, misses = stored_rows(work, [LEG])
    assert held == {}
    assert len(misses) == 1
    assert misses[0].startswith(f"main/{LEG}: the record could not be read (")
    assert misses[0].endswith("); the pages draw without it")


# --- the workspace's own tests, a unit keyed by the whole tree -----------------


def test_the_workspace_tests_are_a_unit_keyed_by_the_tree(work: Path) -> None:
    from livery.workshop._packages import Package

    base, top = _packages(work)
    from livery.workshop._packages import workspace_suite

    assert workspace_suite(work / "nowhere") is None
    (work / "tests").mkdir()
    unit = workspace_suite(work)
    assert unit is not None and unit.path == "tests" and unit.name == "workspace-tests"
    (work / "tests" / "test_all.py").write_text("def test_it():\n    pass\n")
    _git(work, "add", "tests")
    _git(work, "commit", "-qm", "workspace tests")
    before = coverage_record.closure_id(work, (base, top), unit)
    # Prose leaves the key alone; a package or a pin moves it.
    (work / "notes").mkdir()
    (work / "notes" / "plan.md").write_text("# plan\n")
    _git(work, "add", "notes")
    _git(work, "commit", "-qm", "a note")
    assert coverage_record.closure_id(work, (base, top), unit) == before
    (work / "packages" / "top" / "src" / "top" / "mod.py").write_text("a = 9\n")
    _git(work, "commit", "-qam", "top changes")
    after = coverage_record.closure_id(work, (base, top), unit)
    assert after != before
    (work / "uv.lock").write_text("version = 3\n")
    _git(work, "commit", "-qam", "lock moves")
    assert coverage_record.closure_id(work, (base, top), unit) != after
    # Any file is the unit's to store: its tests reach every package.
    assert coverage_record.in_closure(
        (base, top), unit, "packages/base/src/base/mod.py"
    )
    assert coverage_record.in_closure((base, top), unit, "tests/test_x.py")
    assert isinstance(unit, Package)
    assert coverage_record.row_name(unit.path) == "tests.json"


def test_recorded_before_bound_replays_snapshot_across_concurrent_writes(
    work: Path,
) -> None:
    # A sharded leg reads main's record under one bound, checkout_time(root),
    # so shards starting before and after another merge's write agree on every
    # unit: untouched, replaced once or twice, re-measured at the same closure,
    # added after the bound, or dropped after the bound.
    t0 = datetime(2026, 12, 1, 21, 20, 0, tzinfo=UTC)
    bound = datetime(2026, 12, 1, 21, 30, 0, tzinfo=UTC)
    t1 = datetime(2026, 12, 1, 21, 41, 0, tzinfo=UTC)
    t2 = datetime(2026, 12, 1, 21, 45, 0, tzinfo=UTC)
    c0, c1, c2 = "a" * 64, "b" * 64, "c" * 64

    untouched = _unit("packages/untouched", closure=c0, run="1")
    moved = _unit("packages/moved", closure=c0, run="1")
    same = _unit("packages/same", closure=c0, run="1")
    dropped = _unit("packages/dropped", closure=c0, run="1")
    first = {
        "packages/untouched": untouched,
        "packages/moved": moved,
        "packages/same": same,
        "packages/dropped": dropped,
    }
    assert coverage_record.put_record(work, RUN, leg=LEG, fresh=first, now=t0) == ""

    # Post-bound write 1: moved changes closure c0 -> c1, same is re-measured at c0,
    # dropped is removed, added appears for the first time.
    run2 = _ci_context.RunContext("gitea", "2", "push", "refs/heads/main", leg=LEG)
    held = coverage_record.recorded(work, leg=LEG)
    moved_c1 = _unit("packages/moved", closure=c1, run="2")
    same_again = _unit("packages/same", closure=c0, run="2")
    added = _unit("packages/added", closure=c1, run="2")
    assert (
        coverage_record.put_record(
            work,
            run2,
            leg=LEG,
            fresh={
                "packages/moved": moved_c1,
                "packages/same": same_again,
                "packages/added": added,
            },
            remove=held.stale(
                ["packages/untouched", "packages/moved", "packages/same"]
            ),
            held=held,
            now=t1,
        )
        == ""
    )

    # Post-bound write 2: moved changes closure again c1 -> c2, added moves c1 -> c2.
    run3 = _ci_context.RunContext("gitea", "3", "push", "refs/heads/main", leg=LEG)
    held = coverage_record.recorded(work, leg=LEG)
    moved_c2 = _unit("packages/moved", closure=c2, run="3")
    added_c2 = _unit("packages/added", closure=c2, run="3")
    assert (
        coverage_record.put_record(
            work,
            run3,
            leg=LEG,
            fresh={"packages/moved": moved_c2, "packages/added": added_c2},
            held=held,
            now=t2,
        )
        == ""
    )

    # Unbounded read sees the latest state (t2).
    latest = coverage_record.recorded(work, leg=LEG)
    assert set(latest.units) == {
        "packages/untouched",
        "packages/moved",
        "packages/same",
        "packages/added",
    }
    assert latest.units["packages/moved"].closure == c2

    # Bounded read at *bound* reproduces the exact pre-bound snapshot (t0):
    # moved reverts to c0, dropped is restored, same stays live via its preserved
    # since stamp, and added (born after bound, then replaced) stays absent.
    snap = coverage_record.recorded(work, leg=LEG, before=bound)
    assert set(snap.units) == {
        "packages/untouched",
        "packages/moved",
        "packages/same",
        "packages/dropped",
    }
    assert snap.units["packages/moved"].closure == c0
    assert snap.units["packages/same"].closure == c0
    assert snap.units["packages/dropped"].closure == c0
    assert "packages/added" not in snap.units

    # A naive bound, an earlier kept row (skipped), and a corrupt post-bound
    # kept row (skipped) all behave safely alongside valid rows.
    ref = coverage_record.record_ref(LEG)
    earlier = coverage_record.kept_name("packages/moved", "0" * 64, t0)
    corrupt = coverage_record.kept_name(
        "packages/moved", "9" * 64, bound + timedelta(seconds=1)
    )
    naive_row = coverage_record.row_name("packages/naive")
    bad_row = coverage_record.row_name("packages/badstamp")
    naive_unit = coverage_record.Unit("packages/naive", c0, "1", "0" * 40)
    bad_unit = coverage_record.Unit("packages/badstamp", c0, "1", "0" * 40)
    assert (
        git.put(
            state_store(work),
            ref,
            {
                earlier: json.dumps(coverage_record.unit_fields(moved)),
                corrupt: "not-json",
                naive_row: json.dumps(
                    {
                        "schema": coverage_record.SCHEMA,
                        **coverage_record.unit_fields(naive_unit),
                        "since": "2026-04-01T10:00:00",
                    }
                ),
                bad_row: json.dumps(
                    {
                        "schema": coverage_record.SCHEMA,
                        **coverage_record.unit_fields(bad_unit),
                        "since": "not-a-timestamp",
                    }
                ),
            },
            message="edge cases",
        )
        == ""
    )
    naive_snap = coverage_record.recorded(
        work, leg=LEG, before=bound.replace(tzinfo=None)
    )
    assert naive_snap.units["packages/moved"].closure == c0
    assert "packages/naive" in naive_snap.units
    assert "packages/badstamp" not in naive_snap.units


def test_unrecorded_bounds_sharded_leg_reads_by_checkout_time(
    work: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from livery.extensions.coverage import _leg
    from livery.workshop import checkout_time

    base, top = _packages(work)
    seen: list[datetime | None] = []
    real_recorded = coverage_record.recorded

    def spy_recorded(
        root: Path,
        *,
        leg: str,
        base: str = coverage_record.MAIN,
        before: datetime | None = None,
    ) -> coverage_record.Record:
        seen.append(before)
        return real_recorded(root, leg=leg, base=base, before=before)

    monkeypatch.setattr(coverage_record, "recorded", spy_recorded)

    unsharded = _ci_context.RunContext(
        "github", "10", "pull_request", "refs/pull/1/merge", leg=LEG
    )
    _leg.unrecorded(work, unsharded, (base, top), (base,), bases=("main",))
    assert seen == [None]

    seen.clear()
    sharded = _ci_context.RunContext(
        "github",
        "10",
        "pull_request",
        "refs/pull/1/merge",
        leg=f"{LEG}-1of3",
    )
    _leg.unrecorded(work, sharded, (base, top), (base,), bases=("main",))
    assert seen == [checkout_time(work)]

    # Outside a git repository, checkout_time fails and the read falls open.
    seen.clear()
    _leg.unrecorded(work.parent, sharded, (base, top), (base,), bases=("main",))
    assert seen == [None]


def test_warm_kept_batch_preloads_kept_rows_and_handles_store_failures(
    work: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    c0 = "0" * 64
    c1 = "1" * 64
    t0 = datetime(2026, 12, 16, 10, 0, tzinfo=UTC)
    t1 = t0 + timedelta(minutes=20)
    first = {
        "packages/a": _unit("packages/a", closure=c0, run="1"),
        "packages/b": _unit("packages/b", closure=c0, run="1"),
    }
    assert coverage_record.put_record(work, RUN, leg=LEG, fresh=first, now=t0) == ""
    moved = {
        "packages/a": _unit("packages/a", closure=c1, run="2"),
        "packages/b": _unit("packages/b", closure=c1, run="2"),
    }
    assert coverage_record.put_record(work, RUN, leg=LEG, fresh=moved, now=t1) == ""

    # No-op when preload_kept is None or kept is empty.
    coverage_record.Record({}).warm_kept([("packages/a", c0)])
    held = coverage_record.recorded(work, leg=LEG)
    # Matching current closure needs no kept preload.
    held.warm_kept([("packages/a", c1)])

    # Transient remote or facts failure during warm_kept does not poison cache.
    origin = _git(work, "remote", "get-url", "origin").strip()
    _git(work, "remote", "set-url", "origin", str(tmp_path / "missing-origin.git"))
    held.warm_kept([("packages/a", c0), ("packages/b", c0)])
    _git(work, "remote", "set-url", "origin", origin)
    with monkeypatch.context() as mp:
        mp.setattr(coverage_record, "_read_facts", lambda *_a, **_k: "transient")
        held.warm_kept([("packages/a", c0)])
        assert held.at("packages/a", c0) is None

    # Batch preload fetches both kept units in a single series.rows call, and a
    # repeat warm_kept call hits kept_cache with zero extra store reads.
    rows_calls = 0
    real_rows = git.Series.rows

    def counting_rows(self: git.Series, *args: Any, **kwargs: Any) -> git.Rows:
        nonlocal rows_calls
        rows_calls += 1
        return real_rows(self, *args, **kwargs)

    monkeypatch.setattr(git.Series, "rows", counting_rows)
    held.warm_kept([("packages/a", c0), ("packages/b", c0)])
    assert rows_calls <= 2  # 1 rows read + at most 1 facts read
    before_calls = rows_calls
    held.warm_kept([("packages/a", c0), ("packages/b", c0)])
    assert held.at("packages/a", c0) is not None
    assert held.at("packages/b", c0) is not None
    assert rows_calls == before_calls
