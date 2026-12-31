"""Phase B6 acceptance tests: coverage parts stored on proved-parts under row keys."""

from __future__ import annotations

import subprocess
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from extensions_coverage_meter import part, stored_unit
from extensions_coverage_seeds import (  # noqa: F401
    Seeds,
    _seed_home,
    pushed,
    seed_copier,
)
from livery import git
from livery.extensions.coverage import _floors as coverage_floors
from livery.extensions.coverage import _leg as coverage_leg
from livery.extensions.coverage import _record as coverage_record
from livery.extensions.coverage import _union as coverage_union
from livery.workshop import (
    LegScope,
    Package,
    _ci_context,
    _proved,
    _steps,
    proved_unit_keys,
)
from livery.workshop._footprint import file_digest
from livery.workshop._packages import Edge
from livery.workshop._phases import PhaseContext
from livery.workshop._scope import VERIFIED, write_marker

UBUNTU = "test-ubuntu-latest-3.14"
MACOS = "test-macos-latest-3.14"
WINDOWS = "test-windows-latest-3.14"


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, capture_output=True, text=True, check=True
    ).stdout


def _package(root: Path, name: str, depends: tuple[str, ...] = ()) -> Package:
    directory = root / "packages" / name
    (directory / "src" / name).mkdir(parents=True, exist_ok=True)
    (directory / "tests").mkdir(exist_ok=True)
    (directory / "src" / name / "mod.py").write_text(
        "def f(flag: int) -> int:\n"
        "    if flag == 1:\n"
        "        return 1\n"
        "    if flag == 2:\n"
        "        return 2\n"
        "    return 3\n"
    )
    (directory / "tests" / "test_mod.py").write_text("def test_it():\n    pass\n")
    (directory / "pyproject.toml").write_text(
        f'[project]\nname = "livery-{name}"\nversion = "0"\n'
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
    (repo / "pyproject.toml").write_text(
        '[project]\nname = "w"\nrequires-python = ">=3.14"\n'
    )
    (repo / "uv.lock").write_text("version = 1\n")
    (repo / "workshop.toml").write_text(
        '[workspace]\nextensions = ["python", "coverage"]\n\n'
        '[ci]\nrunners = ["ubuntu-latest", "macos-latest", "windows-latest"]\n'
        'python-versions = ["3.14"]\n'
    )
    _package(repo, "base")
    _package(repo, "top", ("base",))


def _build(base: Path) -> None:
    pushed(base, fill=_workspace)


@pytest.fixture
def work(seeds: Seeds) -> Path:
    return seeds("b6-workspace", _build) / "work"


@pytest.fixture
def fake_test_step() -> Iterator[_steps.StepRecord]:
    from livery.workshop._influence import InputEntry, Inputs

    rec = _steps.StepRecord(
        step="fake",
        phase="test",
        run=lambda _ctx: None,
        scope=_steps.PACKAGE,
        extensions=("python",),
        inputs=Inputs(
            reads=(
                InputEntry(category="source"),
                InputEntry(category="test"),
                InputEntry(category="configuration"),
            )
        ),
    )
    state = _steps.snapshot()
    _steps.restore({})
    _steps.register_step(rec)
    try:
        yield rec
    finally:
        _steps.restore(state)


def _packages(root: Path) -> tuple[Package, Package]:
    base = Package(
        directory=root / "packages" / "base",
        path="packages/base",
        name="livery-base",
        depends=(),
        extensions=("python",),
    )
    top = Package(
        directory=root / "packages" / "top",
        path="packages/top",
        name="livery-top",
        depends=(Edge(path="packages/base", kind="build", floor="0"),),
        extensions=("python",),
    )
    return base, top


def _record_proved_green(
    root: Path,
    step: _steps.StepRecord,
    packages: tuple[Package, ...],
    *,
    leg: str,
    plat: _proved.Platform,
    run_id: str,
) -> dict[str, str]:
    """Write green proved rows for every package on *leg* and return their keys."""
    ctx = PhaseContext(root=root, packages=packages)
    cache = _proved.FingerprintContext.for_root(root, packages)
    sha = git.head_sha(root)
    obs: list[_proved.Observation] = []
    keys: dict[str, str] = {}
    for pkg in packages:
        fp = _proved.step_fingerprint(step, ctx, pkg.path, cache=cache)
        keys[pkg.path] = fp
        obs.append(
            _proved.Observation(
                step=step.name,
                target=pkg.path,
                verdict=_proved.GREEN,
                fingerprint=fp,
                platform=plat,
                run=run_id,
                sha=sha,
                branch="main",
            )
        )
    assert _proved.write_observations(root, obs, base="main", leg=git.slug(leg)) == ""
    return keys


def test_a_row_with_no_part_is_proved_and_the_union_measures_its_unit(
    work: Path,
    monkeypatch: pytest.MonkeyPatch,
    fake_test_step: _steps.StepRecord,
) -> None:
    """A proved row lacking a coverage part stays proved; coverage measures its unit."""
    base, top = _packages(work)
    packages = (base, top)
    plat = _proved.Platform(os="ubuntu-latest", image="ubuntu24:1", python="3.14.0")
    run = _ci_context.RunContext("gitea", "4001", "push", "refs/heads/main", leg=UBUNTU)
    for name in ("GITHUB_EVENT_PATH", "GITHUB_SHA", "GITHUB_REF", "GITHUB_JOB"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("GITEA_ACTIONS", "true")
    monkeypatch.setenv("GITHUB_RUN_ID", run.run_id)
    monkeypatch.setenv("WORKSHOP_LEG", UBUNTU)

    # Both base and top have green proved rows on proved/main/ubuntu,
    # keyed by their step fingerprints; only base has a coverage part on
    # proved-parts/coverage/main/ubuntu (top's row has NO part).
    proved_keys = _record_proved_green(
        work, fake_test_step, packages, leg=UBUNTU, plat=plat, run_id="4000"
    )
    assert proved_unit_keys(work, packages, ["packages/base", "packages/top"]) == (
        proved_keys
    )
    base_part = stored_unit(
        "packages/base",
        [
            part(
                work,
                "packages/base",
                {"packages/base/src/base/mod.py": [1, 2, 3, 4, 5, 6]},
            )
        ],
        closure=proved_keys["packages/base"],
        run="4000",
    )
    assert (
        coverage_record.put_record(
            work, run, leg=UBUNTU, fresh={"packages/base": base_part}
        )
        == ""
    )

    # 1. The proved decision marks BOTH units proved (the row with no part is proved).
    ctx = PhaseContext(root=work, packages=packages)
    primary, branch_rows, why = _proved.lookup_proved_rows_for_decision(
        work, run=run, platform=plat
    )
    assert why == ""
    decision = _proved.decide_units(
        ctx,
        candidate_units=[(fake_test_step, base.path), (fake_test_step, top.path)],
        primary_rows=primary,
        branch_rows=branch_rows,
        platform=plat,
        exact_image=True,
    )
    assert decision.running == ()
    assert decision.proved == frozenset(
        {f"{fake_test_step.name}@packages/base", f"{fake_test_step.name}@packages/top"}
    )

    # 2. Coverage top_up finds base's part under its proved row key and
    #    measures ONLY top (the unit whose proved row has no part).
    monkeypatch.setattr(_ci_context, "run_context", lambda environ=None: run)
    ran: list[tuple[str, ...]] = []
    monkeypatch.setattr(
        "livery.workshop.run_phase_over",
        lambda phase, units: ran.append(tuple(u.path for u in units)),
    )
    write_marker(work, VERIFIED, leg=UBUNTU)
    measured_marker = coverage_leg.top_up(
        work, packages, LegScope(VERIFIED, (), UBUNTU)
    )
    assert ran == [("packages/top",)]
    assert measured_marker == LegScope(coverage_leg.MEASURED, ("packages/top",), UBUNTU)

    # 3. After top is measured, the union combines top's fresh part with base's
    #    stored part from proved-parts/coverage/main and judges both packages.
    top_part = stored_unit(
        "packages/top",
        [
            part(
                work,
                "packages/top",
                {"packages/top/src/top/mod.py": [1, 2, 3, 4, 5, 6]},
            )
        ],
        closure=proved_keys["packages/top"],
        run=run.run_id,
    )
    gate_run = _ci_context.RunContext(
        "gitea", "4001", "push", "refs/heads/main", leg="gate"
    )
    monkeypatch.setattr(_ci_context, "run_context", lambda environ=None: gate_run)
    monkeypatch.setattr(
        coverage_union,
        "expected_legs",
        lambda root, r: ([UBUNTU], [UBUNTU]),
    )
    monkeypatch.setattr(
        coverage_record,
        "run_legs",
        lambda root, r: (
            [
                coverage_record.Leg(
                    git.slug(UBUNTU),
                    UBUNTU,
                    coverage_leg.MEASURED,
                    ("packages/top",),
                    {"packages/top": top_part},
                )
            ],
            "",
        ),
    )
    monkeypatch.setattr(coverage_union, "_moved_on", lambda root, r, b: ("", ""))
    assert coverage_union.combine_union(work, packages) == packages
    assert coverage_floors.measured_coverage(work, packages) == {
        "packages/base": 100.0,
        "packages/top": 100.0,
    }
    # Both units' parts now live under proved-parts/coverage/main/<leg>.
    stored = coverage_record.recorded(work, leg=UBUNTU)
    assert set(stored.units) == {"packages/base", "packages/top"}
    assert stored.units["packages/top"].closure == proved_keys["packages/top"]


def test_every_unit_proved_runs_nothing_and_unions_three_platforms_identically(
    work: Path,
    monkeypatch: pytest.MonkeyPatch,
    fake_test_step: _steps.StepRecord,
) -> None:
    """All proved with parts on three platforms: nothing runs and figures match."""
    base, top = _packages(work)
    packages = (base, top)
    legs_and_lines: list[tuple[str, _proved.Platform, list[int]]] = [
        (
            UBUNTU,
            _proved.Platform(os="ubuntu-latest", image="u:1", python="3.14.0"),
            [1, 2, 3],
        ),
        (
            MACOS,
            _proved.Platform(os="macos-latest", image="m:1", python="3.14.0"),
            [1, 4, 5],
        ),
        (
            WINDOWS,
            _proved.Platform(os="windows-latest", image="w:1", python="3.14.0"),
            [1, 6],
        ),
    ]
    for name in ("GITHUB_EVENT_PATH", "GITHUB_SHA", "GITHUB_REF", "GITHUB_JOB"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("GITEA_ACTIONS", "true")

    # Seed a full run across all three platforms: each platform executes a
    # distinct subset of lines; only their 3-platform union reaches 100%.
    full_legs: list[coverage_record.Leg] = []
    for leg_label, plat, lines in legs_and_lines:
        keys = _record_proved_green(
            work, fake_test_step, packages, leg=leg_label, plat=plat, run_id="5000"
        )
        leg_units = {
            pkg.path: stored_unit(
                pkg.path,
                [
                    part(
                        work,
                        pkg.path,
                        {f"{pkg.path}/src/{pkg.path.split('/')[-1]}/mod.py": lines},
                    )
                ],
                closure=keys[pkg.path],
                run="5000",
            )
            for pkg in packages
        }
        full_legs.append(
            coverage_record.Leg(git.slug(leg_label), leg_label, "full", (), leg_units)
        )

    gate_full = _ci_context.RunContext(
        "gitea", "5000", "push", "refs/heads/main", leg="gate"
    )
    monkeypatch.setattr(_ci_context, "run_context", lambda environ=None: gate_full)
    monkeypatch.setattr(coverage_record, "run_legs", lambda root, r: (full_legs, ""))
    monkeypatch.setattr(coverage_union, "_moved_on", lambda root, r, b: ("", ""))
    assert coverage_union.combine_union(work, packages) == packages
    full_figures = coverage_floors.measured_coverage(work, packages)
    assert full_figures == {"packages/base": 100.0, "packages/top": 100.0}

    # Second run on the same tree: every unit is proved on all three platforms,
    # top_up runs NOTHING on any leg, and the 3-platform union reports the
    # exact same figure for every package.
    ran: list[Any] = []
    monkeypatch.setattr(
        "livery.workshop.run_phase_over",
        lambda phase, units: ran.append((phase, units)),
    )
    skipped_legs: list[coverage_record.Leg] = []
    for leg_label, _plat, _lines in legs_and_lines:
        leg_run = _ci_context.RunContext(
            "gitea", "5001", "push", "refs/heads/main", leg=leg_label
        )
        monkeypatch.setattr(
            _ci_context, "run_context", lambda environ=None, _r=leg_run: _r
        )
        marker = LegScope(VERIFIED, (), leg_label)
        assert coverage_leg.top_up(work, packages, marker) == marker
        skipped_legs.append(
            coverage_record.Leg(git.slug(leg_label), leg_label, VERIFIED, (), {})
        )
    assert ran == []

    gate_skip = _ci_context.RunContext(
        "gitea", "5001", "push", "refs/heads/main", leg="gate"
    )
    monkeypatch.setattr(_ci_context, "run_context", lambda environ=None: gate_skip)
    monkeypatch.setattr(coverage_record, "run_legs", lambda root, r: (skipped_legs, ""))
    assert coverage_union.combine_union(work, packages) == packages
    proved_figures = coverage_floors.measured_coverage(work, packages)
    assert proved_figures == full_figures


def test_prose_edit_keeps_proved_row_key_and_avoids_remeasurement(
    work: Path,
    monkeypatch: pytest.MonkeyPatch,
    fake_test_step: _steps.StepRecord,
) -> None:
    """Prose edits leave a unit's proved row key unchanged so coverage reuses it."""
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("GITEA_ACTIONS", "true")
    base, top = _packages(work)
    packages = (base, top)
    run = _ci_context.RunContext("gitea", "6001", "push", "refs/heads/main", leg=UBUNTU)
    before_keys = proved_unit_keys(work, packages, ["packages/base"])
    unit_base = stored_unit(
        "packages/base",
        [part(work, "packages/base", {"packages/base/src/base/mod.py": [1]})],
        closure=before_keys["packages/base"],
        run="6000",
    )
    assert (
        coverage_record.put_record(
            work, run, leg=UBUNTU, fresh={"packages/base": unit_base}
        )
        == ""
    )
    # Add prose inside packages/base/docs/: closure_id moves, proved row key does not.
    (work / "packages" / "base" / "docs").mkdir(exist_ok=True)
    (work / "packages" / "base" / "docs" / "guide.md").write_text("# Guide\n")
    _git(work, "add", "packages/base/docs/guide.md")
    _git(work, "commit", "-q", "-m", "docs: add guide")
    assert (
        coverage_record.closure_id(work, packages, base) != before_keys["packages/base"]
    )
    assert proved_unit_keys(work, packages, ["packages/base"]) == before_keys
    assert coverage_leg.unrecorded(work, run, packages, (base,), bases=("main",)) == ()


def _selection_on_base(work: Path) -> tuple[Package, str, str]:
    """Configure packages/base with test_selection='on' and two test files."""
    item_one = "packages/base/tests/test_one.py"
    item_two = "packages/base/tests/test_two.py"
    (work / item_one).write_text("def test_one():\n    pass\n", encoding="utf-8")
    (work / item_two).write_text("def test_two():\n    pass\n", encoding="utf-8")
    (work / "packages" / "base" / "tests" / "test_mod.py").unlink(missing_ok=True)
    base = Package(
        directory=work / "packages" / "base",
        path="packages/base",
        name="livery-base",
        depends=(),
        extensions=("python",),
        test_selection="on",
    )
    return base, item_one, item_two


def test_per_item_coverage_parity_across_narrowed_selection_run(
    work: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Narrowed selection=on run carries proved item parts and matches full coverage."""
    from livery.extensions.coverage import _parts as coverage_parts
    from livery.workshop import (
        TEST_ITEMS,
        WORKSPACE_TESTS,
        Shard,
        answer,
        leave_shard,
        read_ran_items,
        record_ran_items,
    )
    from livery.workshop._proved import clear_ran_items
    from livery.workshop._scope import FULL

    base, item_one, item_two = _selection_on_base(work)
    packages = (base,)
    fp_one = "1" * 64
    fp_two = "2" * 64
    run = _ci_context.RunContext("gitea", "7001", "push", "refs/heads/main", leg=UBUNTU)
    for name in ("GITHUB_EVENT_PATH", "GITHUB_SHA", "GITHUB_REF", "GITHUB_JOB"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("GITEA_ACTIONS", "true")
    monkeypatch.setenv("GITHUB_RUN_ID", run.run_id)
    monkeypatch.setenv("WORKSHOP_LEG", UBUNTU)

    orig_answer = answer

    class _FakeMeasurer:
        def __init__(self, calls: list[list[dict[str, Any]]]) -> None:
            self._calls = calls

        def leg(self, root: Path, units: list[dict[str, Any]]) -> list[dict[str, Any]]:
            self._calls.append(list(units))
            out: list[dict[str, Any]] = []
            for req in units:
                u = req["unit"]
                lines = [1, 2, 3] if u == item_one else [1, 2, 4, 5, 6]
                out.append(part(root, u, {"packages/base/src/base/mod.py": lines}))
            return out

    calls: list[list[dict[str, Any]]] = []

    def _fake_answer(target: Any, query: Any) -> Any:
        if query == TEST_ITEMS:
            return {"test.pytest": lambda _p: (item_one, item_two)}
        if query == coverage_parts.MEASURERS:
            return {"arcs": _FakeMeasurer(calls)}
        return orig_answer(target, query)

    monkeypatch.setattr("livery.workshop.answer", _fake_answer)
    monkeypatch.setattr(_ci_context, "run_context", lambda environ=None: run)

    # Verify expand_units deduplication, empty fallback, request_for, and sharding.
    assert coverage_leg.request_for(
        packages,
        coverage_leg.CoverageUnit(
            path="tests/test_root.py",
            owner=Package(
                directory=work / "tests",
                path=WORKSPACE_TESTS,
                name="tests",
                depends=(),
            ),
            item=True,
        ),
    ) == {"unit": "tests/test_root.py", "tests": "tests/test_root.py::"}
    from datetime import UTC, datetime

    shard_path = leave_shard(
        work,
        shard=Shard(1, 2),
        digest="d",
        items=(item_one,),
        rows=(),
        before=datetime(2026, 1, 1, tzinfo=UTC),
        suites=("packages/base",),
    )
    sharded = coverage_leg.on_this_shard_units(
        work, coverage_leg.expand_units(work, (base,))
    )
    assert [u.path for u in sharded] == [item_one]
    shard_path.unlink()

    # 1. Full run executes both items and seeds per-item coverage parts on main.
    clear_ran_items(work)
    record_ran_items(work, ran={item_one: fp_one, item_two: fp_two})
    captured_leaves: list[dict[str, Any]] = []
    orig_leave = coverage_record.leave_run

    def _spy_leave(root: Path, r: Any, **kw: Any) -> str:
        captured_leaves.append(dict(kw))
        return orig_leave(root, r, **kw)

    monkeypatch.setattr(coverage_record, "leave_run", _spy_leave)
    coverage_leg.gather_leg(work, packages, marker=LegScope(FULL, (), UBUNTU))
    assert len(calls) == 1
    assert [u["unit"] for u in calls[0]] == [item_one, item_two]
    full_leaf = captured_leaves[-1]
    assert set(full_leaf["units"]) == {item_one, item_two}
    assert full_leaf["item_keys"] == {item_one: fp_one, item_two: fp_two}

    gate_run = _ci_context.RunContext(
        "gitea", "7001", "push", "refs/heads/main", leg="gate"
    )
    monkeypatch.setattr(_ci_context, "run_context", lambda environ=None: gate_run)
    monkeypatch.setattr(
        coverage_union, "expected_legs", lambda root, r: ([UBUNTU], [UBUNTU])
    )
    monkeypatch.setattr(coverage_union, "_moved_on", lambda root, r, b: ("", ""))
    monkeypatch.setattr(
        coverage_record,
        "run_legs",
        lambda root, r: (
            [
                coverage_record.Leg(
                    git.slug(UBUNTU),
                    UBUNTU,
                    FULL,
                    (),
                    full_leaf["units"],
                    item_keys=full_leaf["item_keys"],
                )
            ],
            "",
        ),
    )
    assert coverage_union.combine_union(work, packages) == packages
    full_cov = coverage_floors.measured_coverage(work, packages)
    assert full_cov == {"packages/base": 100.0}
    stored_main = coverage_record.recorded(work, leg=UBUNTU)
    assert set(stored_main.units) == {item_one, item_two}

    # 2. Narrowed run: item_one was proved and live-skipped; only item_two ran!
    run2 = _ci_context.RunContext(
        "gitea", "7002", "push", "refs/heads/main", leg=UBUNTU
    )
    monkeypatch.setattr(_ci_context, "run_context", lambda environ=None: run2)
    clear_ran_items(work)
    record_ran_items(
        work, ran={item_two: fp_two}, skipped={item_one: fp_one}, narrowed=True
    )
    top_up_calls: list[Any] = []
    monkeypatch.setattr(
        "livery.workshop.run_phase_over",
        lambda *a, **kw: top_up_calls.append((a, kw)),
    )
    full_marker = LegScope(FULL, (), UBUNTU)
    assert coverage_leg.top_up(work, packages, full_marker) == full_marker
    assert top_up_calls == []

    calls.clear()
    coverage_leg.gather_leg(work, packages, marker=full_marker)
    assert [u["unit"] for u in calls[0]] == [item_two]
    narrowed_leaf = captured_leaves[-1]
    assert set(narrowed_leaf["units"]) == {item_two}
    assert narrowed_leaf["item_keys"] == {item_one: fp_one, item_two: fp_two}

    monkeypatch.setattr(_ci_context, "run_context", lambda environ=None: gate_run)
    monkeypatch.setattr(
        coverage_record,
        "run_legs",
        lambda root, r: (
            [
                coverage_record.Leg(
                    git.slug(UBUNTU),
                    UBUNTU,
                    FULL,
                    (),
                    narrowed_leaf["units"],
                    item_keys=narrowed_leaf["item_keys"],
                )
            ],
            "",
        ),
    )
    assert coverage_union.combine_union(work, packages) == packages
    assert coverage_floors.measured_coverage(work, packages) == full_cov

    # 3. Every item skipped: gather_leg leaves empty units + item_keys cleanly.
    monkeypatch.setattr(_ci_context, "run_context", lambda environ=None: run2)
    clear_ran_items(work)
    record_ran_items(work, skipped={item_one: fp_one, item_two: fp_two}, narrowed=True)
    coverage_leg.gather_leg(work, packages, marker=full_marker)
    all_skipped_leaf = captured_leaves[-1]
    assert all_skipped_leaf["units"] == {}
    assert all_skipped_leaf["item_keys"] == {item_one: fp_one, item_two: fp_two}

    # 3b. Empty ran-items keys fall back to owner closure (cached per owner package).
    clear_ran_items(work)
    record_ran_items(work, ran={item_one: "", item_two: ""})
    owner_key = coverage_record.closure_id(work, packages, base)
    coverage_leg.gather_leg(work, packages, marker=full_marker)
    empty_key_leaf = captured_leaves[-1]
    assert empty_key_leaf["item_keys"] == {item_one: owner_key, item_two: owner_key}

    # 4. Verified scope top_up carries items strictly by unified proved_item_keys:
    #    when both items are proved, carries both without measuring; when only
    #    item_one is proved, carries item_one and measures item_two.
    clear_ran_items(work)
    monkeypatch.setattr(
        "livery.workshop.proved_item_keys",
        lambda root, items, **kw: ({item_one: fp_one, item_two: fp_two}, ""),
    )
    monkeypatch.setattr("livery.workshop.tested", lambda units: tuple(units))
    verified_marker = LegScope(VERIFIED, (), UBUNTU)
    assert coverage_leg.top_up(work, packages, verified_marker) == verified_marker
    assert read_ran_items(work).skipped == {item_one: fp_one, item_two: fp_two}
    assert top_up_calls == []

    monkeypatch.setattr(
        "livery.workshop.proved_item_keys",
        lambda root, items, **kw: ({item_one: fp_one}, ""),
    )
    clear_ran_items(work)
    measured = coverage_leg.top_up(work, packages, verified_marker)
    assert measured == LegScope(coverage_leg.MEASURED, ("packages/base",), UBUNTU)
    assert read_ran_items(work).skipped == {item_one: fp_one}
    assert top_up_calls == [
        (("test", (base,)), {"tests": {"packages/base": (item_two,)}})
    ]


def test_per_item_missing_part_tops_up_only_that_item_and_handles_edge_cases(
    work: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Missing item coverage part tops up only that item; fold and ABSENT work."""
    from livery.footman import Failed
    from livery.workshop import TEST_ITEMS, ItemSelection, answer, record_ran_items
    from livery.workshop._proved import clear_ran_items
    from livery.workshop._scope import AFFECTED, FULL

    base, item_one, item_two = _selection_on_base(work)
    packages = (base,)
    fp_one = "1" * 64
    fp_two = "2" * 64
    run = _ci_context.RunContext("gitea", "7101", "push", "refs/heads/main", leg=UBUNTU)
    for name in ("GITHUB_EVENT_PATH", "GITHUB_SHA", "GITHUB_REF", "GITHUB_JOB"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("GITEA_ACTIONS", "true")
    monkeypatch.setenv("GITHUB_RUN_ID", run.run_id)
    monkeypatch.setenv("WORKSHOP_LEG", UBUNTU)

    # Seed ONLY item_one on proved-parts/coverage/main/ubuntu (item_two has NO part).
    unit_one = stored_unit(
        item_one,
        [part(work, item_one, {"packages/base/src/base/mod.py": [1, 2, 3]})],
        closure=fp_one,
        run="7100",
    )
    assert (
        coverage_record.put_record(work, run, leg=UBUNTU, fresh={item_one: unit_one})
        == ""
    )

    orig_answer = answer

    def _answer_two_listers(target: Any, query: Any) -> Any:
        if query == TEST_ITEMS:
            return {
                "a.pytest": lambda _p: (item_one, item_two),
                "b.pytest": lambda _p: (item_one,),
            }
        return orig_answer(target, query)

    monkeypatch.setattr("livery.workshop.answer", _answer_two_listers)
    # Deduplication across listers + fallback when lister returns empty.
    expanded = coverage_leg.expand_units(work, (base,))
    assert [u.path for u in expanded] == [item_one, item_two]

    monkeypatch.setattr(_ci_context, "run_context", lambda environ=None: run)
    calls: list[tuple[Any, Any]] = []
    monkeypatch.setattr(
        "livery.workshop.run_phase_over",
        lambda *a, **kw: calls.append((a, kw)),
    )

    # 1. Full scope with both items live-skipped: only item_two lacks a coverage part.
    clear_ran_items(work)
    record_ran_items(work, skipped={item_one: fp_one, item_two: fp_two}, narrowed=True)
    assert coverage_leg.top_up(work, packages, LegScope(FULL, (), UBUNTU)) == LegScope(
        FULL, (), UBUNTU
    )
    assert calls == [(("test", (base,)), {"tests": {"packages/base": (item_two,)}})]

    # 2. Full scope where skipped items don't match any selection=on unit: no-op.
    calls.clear()
    clear_ran_items(work)
    record_ran_items(work, skipped={"packages/other/tests/test_z.py": "9" * 64})
    assert coverage_leg.top_up(work, packages, LegScope(FULL, (), UBUNTU)) == LegScope(
        FULL, (), UBUNTU
    )
    assert calls == []

    # 2b. Full scope where ONLY item_two (no part) was skipped -> carried_keys is empty.
    calls.clear()
    clear_ran_items(work)
    record_ran_items(work, skipped={item_two: fp_two}, narrowed=True)
    assert coverage_leg.top_up(work, packages, LegScope(FULL, (), UBUNTU)) == LegScope(
        FULL, (), UBUNTU
    )
    assert calls == [(("test", (base,)), {"tests": {"packages/base": (item_two,)}})]

    # 3. Affected scope with unlabelled leg: tops up both items of unaffected base.
    calls.clear()
    unlabelled = _ci_context.RunContext(
        "gitea", "7102", "push", "refs/heads/main", leg=""
    )
    monkeypatch.setattr(_ci_context, "run_context", lambda environ=None: unlabelled)
    clear_ran_items(work)
    widened = coverage_leg.top_up(work, packages, LegScope(AFFECTED, (), ""))
    assert widened == LegScope(AFFECTED, ("packages/base",), "")
    assert calls == [
        (("test", (base,)), {"tests": {"packages/base": (item_one, item_two)}})
    ]

    # 3b. Whole-package suite recorded in ran_state.skipped is checked by top_up
    # and excluded from gather_leg (carried cleanly by combine_union).
    whole_pkg = Package(
        name="whole",
        path="packages/whole",
        directory=work / "packages/whole",
        extensions=("python",),
        depends=(),
        test_selection="off",
    )
    (whole_pkg.directory / "tests").mkdir(parents=True, exist_ok=True)
    calls.clear()
    clear_ran_items(work)
    record_ran_items(work, skipped={whole_pkg.path: "a" * 64})
    monkeypatch.setattr(_ci_context, "run_context", lambda environ=None: unlabelled)
    coverage_leg.top_up(work, (whole_pkg,), LegScope(AFFECTED, (whole_pkg.path,), ""))
    assert calls == [(("test", (whole_pkg,)), {})]

    # 4. fold_leg merges item-keys across shards and rejects conflicting keys.
    s1 = {
        "leg": f"{UBUNTU}-1of2",
        "scope": FULL,
        "packages": [],
        "run": "7101",
        "forge": "gitea",
        "units": {},
        "facts": {},
        "item-keys": {item_one: fp_one},
    }
    s2 = {**s1, "leg": f"{UBUNTU}-2of2", "item-keys": {item_two: fp_two}}
    folded = coverage_record.fold_leg([s1, s2])
    assert folded["item-keys"] == {item_one: fp_one, item_two: fp_two}
    # Also exercise fold_leg defensive handling of non-dict units/facts/parts.
    assert (
        coverage_record.fold_leg(
            [
                {**s1, "units": "none", "facts": "none"},
                {**s2, "units": {"bad": "not-a-dict", "empty": {"closure": "c"}}},
            ]
        )["units"]["empty"]["parts"]
        == []
    )
    with pytest.raises(ValueError, match="has item key"):
        coverage_record.fold_leg([s1, {**s2, "item-keys": {item_one: "f" * 64}}])

    # 5. combine_union fails on missing item key for a present leg.
    gate_run = _ci_context.RunContext(
        "gitea", "7101", "push", "refs/heads/main", leg="gate"
    )
    monkeypatch.setattr(_ci_context, "run_context", lambda environ=None: gate_run)
    monkeypatch.setattr(
        coverage_union, "expected_legs", lambda root, r: ([UBUNTU], [UBUNTU])
    )
    monkeypatch.setattr(coverage_union, "_moved_on", lambda root, r, b: ("", ""))
    monkeypatch.setattr(
        coverage_record,
        "run_legs",
        lambda root, r: (
            [coverage_record.Leg(git.slug(UBUNTU), UBUNTU, VERIFIED, (), {})],
            "",
        ),
    )
    with pytest.raises((SystemExit, Failed), match="no proved item key"):
        coverage_union.combine_union(work, packages)

    # 6. ABSENT leg skips items with no per-item record cleanly (no fallback
    #    to package-level rows); measured legs alone judge the package.
    unit_two = stored_unit(
        item_two,
        [part(work, item_two, {"packages/base/src/base/mod.py": [1, 2, 4, 5, 6]})],
        closure=fp_two,
        run="7101",
    )
    pr_gate = _ci_context.RunContext(
        "gitea",
        "7103",
        "pull_request",
        "refs/pull/9/merge",
        head_ref="feat/item-cov",
        leg="gate",
    )
    monkeypatch.setattr(_ci_context, "run_context", lambda environ=None: pr_gate)
    monkeypatch.setattr(
        coverage_union,
        "expected_legs",
        lambda root, r: ([UBUNTU, MACOS, WINDOWS], [UBUNTU]),
    )
    monkeypatch.setattr(
        coverage_record,
        "run_legs",
        lambda root, r: (
            [
                coverage_record.Leg(
                    git.slug(UBUNTU),
                    UBUNTU,
                    FULL,
                    (),
                    {item_one: unit_one, item_two: unit_two},
                    item_keys={item_one: fp_one, item_two: fp_two},
                )
            ],
            "",
        ),
    )
    assert coverage_union.combine_union(work, packages) == packages
    assert coverage_floors.measured_coverage(work, packages) == {"packages/base": 100.0}

    # Empty lister fallback keeps package unit whole.
    monkeypatch.setattr(
        "livery.workshop.answer",
        lambda target, query: (
            {"test.pytest": lambda _p: ()}
            if query == TEST_ITEMS
            else orig_answer(target, query)
        ),
    )
    assert [u.path for u in coverage_leg.expand_units(work, (base,))] == [
        "packages/base"
    ]
    # Keep ItemSelection imported use checked cleanly.
    assert ItemSelection(selected=(), skipped=(), reasons={}).fingerprints == {}


def test_top_up_on_main_push_carries_items_from_proving_branch_on_affected_scope(
    work: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """On main push with affected scope, top_up checks marker.branch's record too."""
    from livery.workshop import TEST_ITEMS, answer, read_ran_items
    from livery.workshop._proved import clear_ran_items
    from livery.workshop._scope import AFFECTED

    base, item_one, item_two = _selection_on_base(work)
    packages = (base,)
    fp_one = "3" * 64
    fp_two = "4" * 64
    branch = "feat/proving-pr"
    pr_run = _ci_context.RunContext(
        "gitea",
        "7200",
        "pull_request",
        "refs/pull/12/merge",
        head_ref=branch,
        leg=UBUNTU,
    )
    for name in ("GITHUB_EVENT_PATH", "GITHUB_SHA", "GITHUB_REF", "GITHUB_JOB"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("GITEA_ACTIONS", "true")
    monkeypatch.setenv("GITHUB_RUN_ID", pr_run.run_id)
    monkeypatch.setenv("WORKSHOP_LEG", UBUNTU)

    # Seed both item coverage parts ONLY on the PR branch's record, NOT on main.
    unit_one = stored_unit(
        item_one,
        [part(work, item_one, {"packages/base/src/base/mod.py": [1, 2, 3]})],
        closure=fp_one,
        run="7200",
    )
    unit_two = stored_unit(
        item_two,
        [part(work, item_two, {"packages/base/src/base/mod.py": [1, 2, 4, 5, 6]})],
        closure=fp_two,
        run="7200",
    )
    assert (
        coverage_record.put_record(
            work,
            pr_run,
            leg=UBUNTU,
            base=branch,
            fresh={item_one: unit_one, item_two: unit_two},
        )
        == ""
    )

    orig_answer = answer
    monkeypatch.setattr(
        "livery.workshop.answer",
        lambda target, query: (
            {"test.pytest": lambda _p: (item_one, item_two)}
            if query == TEST_ITEMS
            else orig_answer(target, query)
        ),
    )

    # Simulate main push: run.head_ref is "", marker.scope is "affected", and
    # marker.branch names the PR branch whose proved rows satisfied packages/base.
    main_run = _ci_context.RunContext(
        "gitea", "7201", "push", "refs/heads/main", leg=UBUNTU
    )
    monkeypatch.setattr(_ci_context, "run_context", lambda environ=None: main_run)

    seen_bases: list[tuple[str, ...]] = []

    def _fake_proved_keys(
        root: Path,
        items: Any,
        *,
        step: str,
        run: Any = None,
        bases: Any = None,
        **kw: Any,
    ) -> tuple[dict[str, str], str]:
        seen_bases.append(tuple(bases or ()))
        return {item_one: fp_one, item_two: fp_two}, ""

    monkeypatch.setattr("livery.workshop.proved_item_keys", _fake_proved_keys)

    seen_fetches: list[tuple[str, ...]] = []
    real_snapshot = git.remote_snapshot

    def _spy_snapshot(store: Any, *, fetch: Any = (), **kw: Any) -> Any:
        seen_fetches.append(tuple(fetch))
        return real_snapshot(store, fetch=fetch, **kw)

    monkeypatch.setattr("livery.git.remote_snapshot", _spy_snapshot)

    calls: list[tuple[Any, Any]] = []
    monkeypatch.setattr(
        "livery.workshop.run_phase_over",
        lambda *a, **kw: calls.append((a, kw)),
    )

    clear_ran_items(work)
    marker = LegScope(AFFECTED, (), UBUNTU, branch=branch)
    result = coverage_leg.top_up(work, packages, marker)
    assert result == marker
    assert calls == []
    assert seen_bases == [(branch, "main")]
    assert any(
        any(f"proved-parts/coverage/{git.slug(branch)}/" in p for p in fetch)
        for fetch in seen_fetches
    )
    assert read_ran_items(work).skipped == {item_one: fp_one, item_two: fp_two}


def test_unrecorded_item_reuses_coverage_deterministically_without_top_up(
    work: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Unrecorded item keys on fallback_fingerprint alone and avoids top-up loops."""
    from datetime import UTC, datetime, timedelta

    from livery.workshop import (
        TEST_ITEMS,
        ItemReadSet,
        answer,
        read_ran_items,
        unrecorded_fallback_fingerprint,
    )
    from livery.workshop._proved import clear_ran_items

    base, item_one, item_two = _selection_on_base(work)
    packages = (base,)
    plat = _proved.Platform("ubuntu-latest", "u24:1", "3.14.0")
    leg_slug = git.slug(UBUNTU)
    for name in ("GITHUB_EVENT_PATH", "GITHUB_SHA", "GITHUB_REF", "GITHUB_JOB"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("GITEA_ACTIONS", "true")
    monkeypatch.setenv("WORKSHOP_LEG", UBUNTU)
    monkeypatch.setattr(_proved, "current_platform", lambda leg="": plat)

    # Two runs of an unrecorded item with differing partial files/dirs/absent
    # under the same fallback closure produce the exact same fingerprint K.
    fb = unrecorded_fallback_fingerprint(
        work, item_one, mode="closure", packages=packages
    )
    assert fb
    rs_run1 = ItemReadSet(
        files={"packages/base/src/base/mod.py": "1" * 64, "tmp_a.py": "a" * 64},
        absent=("missing_a",),
        dirs={"packages/base": "d1"},
        dists={"pytest": "8.0.0"},
        native_tools=("git",),
        unrecorded=True,
        fallback_fingerprint=fb,
    )
    rs_run2 = ItemReadSet(
        files={"packages/base/tests/test_one.py": "2" * 64},
        absent=("missing_b", "missing_c"),
        dirs={"packages/base/tests": "d2"},
        dists={},
        native_tools=(),
        unrecorded=True,
        fallback_fingerprint=fb,
    )
    key_one = rs_run1.fingerprint()
    assert rs_run2.fingerprint() == key_one

    # item_two is a legacy unrecorded item without fallback_fingerprint -> no reuse.
    rs_legacy_unrec = ItemReadSet(files={}, unrecorded=True, fallback_fingerprint="")
    key_two = rs_legacy_unrec.fingerprint()

    when_before = (datetime.now(UTC) - timedelta(minutes=10)).isoformat(
        timespec="microseconds"
    )
    main_run = _ci_context.RunContext(
        "gitea", "7300", "push", "refs/heads/main", leg=UBUNTU
    )
    monkeypatch.setenv("GITHUB_RUN_ID", main_run.run_id)
    monkeypatch.setattr(_ci_context, "run_context", lambda environ=None: main_run)
    assert (
        _proved.write_observations(
            work,
            [
                _proved.Observation(
                    step="test.pytest",
                    target=item_one,
                    verdict=_proved.GREEN,
                    fingerprint=key_one,
                    platform=plat,
                    run="7300",
                    sha=git.head_sha(work),
                    branch="main",
                    when=when_before,
                    read_set=rs_run1,
                ),
                _proved.Observation(
                    step="test.pytest",
                    target=item_two,
                    verdict=_proved.GREEN,
                    fingerprint=key_two,
                    platform=plat,
                    run="7300",
                    sha=git.head_sha(work),
                    branch="main",
                    when=when_before,
                    read_set=rs_legacy_unrec,
                ),
            ],
            base="main",
            leg=leg_slug,
        )
        == ""
    )

    unit_one = stored_unit(
        item_one,
        [part(work, item_one, {"packages/base/src/base/mod.py": [1, 2, 3]})],
        closure=key_one,
        run="7300",
    )
    unit_two = stored_unit(
        item_two,
        [part(work, item_two, {"packages/base/src/base/mod.py": [1, 2, 4, 5, 6]})],
        closure=key_two,
        run="7300",
    )
    assert (
        coverage_record.put_record(
            work,
            main_run,
            leg=UBUNTU,
            fresh={item_one: unit_one, item_two: unit_two},
        )
        == ""
    )

    orig_answer = answer
    monkeypatch.setattr(
        "livery.workshop.answer",
        lambda target, query: (
            {"test.pytest": lambda _p: (item_one, item_two)}
            if query == TEST_ITEMS
            else orig_answer(target, query)
        ),
    )
    monkeypatch.setattr("livery.workshop.tested", lambda units: tuple(units))

    pr_run = _ci_context.RunContext(
        "gitea",
        "7301",
        "pull_request",
        "refs/pull/15/merge",
        head_ref="feat/unrec-reuse",
        leg=UBUNTU,
    )
    monkeypatch.setattr(_ci_context, "run_context", lambda environ=None: pr_run)
    calls: list[tuple[Any, Any]] = []
    monkeypatch.setattr(
        "livery.workshop.run_phase_over",
        lambda *a, **kw: calls.append((a, kw)),
    )

    # 1. top_up reuses item_one directly via unified key K without re-running it,
    #    while refusing item_two (no fallback_fingerprint -> unproved).
    clear_ran_items(work)
    marker = LegScope(VERIFIED, (), UBUNTU)
    measured = coverage_leg.top_up(work, packages, marker)
    assert measured == LegScope(coverage_leg.MEASURED, ("packages/base",), UBUNTU)
    assert calls == [(("test", (base,)), {"tests": {"packages/base": (item_two,)}})]
    assert read_ran_items(work).skipped == {item_one: key_one}

    # 2. planned_top_up_items agrees: 0 extra for item_one, reports item_two.
    assert coverage_leg.planned_top_up_items(
        work,
        leg=UBUNTU,
        suites=packages,
        selected=frozenset(),
        skipped_fingerprints={},
        scope="nothing",
        scope_packages=(),
        run=pr_run,
        extra_bases=(),
    ) == (item_two,)

    # 3. Once item_one's fallback package closure changes, item_one is no longer proved.
    (work / "packages" / "base" / "src" / "base" / "mod.py").write_text(
        "def f(flag: int) -> int:\n    return flag + 99\n", encoding="utf-8"
    )
    calls.clear()
    clear_ran_items(work)
    coverage_leg.top_up(work, packages, marker)
    assert calls == [
        (("test", (base,)), {"tests": {"packages/base": (item_one, item_two)}})
    ]


def test_combine_union_skips_when_plan_verified_head_tree(
    work: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When ci.legs verified HEAD's tree and skipped check, combine_union skips."""
    from livery.footman import Failed
    from livery.workshop import _proved, _shard

    packages = _packages(work)
    tree_id = _proved.head_tree_id(work)
    assert tree_id
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("GITEA_ACTIONS", "true")
    assert _shard.write_plan_meta(
        work,
        "9001",
        {},
        verified_tree=tree_id,
        verified_branch="feat-verified",
        verified_run="9000",
    ).is_file()
    gate_run = _ci_context.RunContext(
        "gitea", "9001", "push", "refs/heads/main", leg="gate"
    )
    monkeypatch.setattr(_ci_context, "run_context", lambda environ=None: gate_run)
    monkeypatch.setattr(coverage_record, "run_legs", lambda root, r: ([], ""))
    assert coverage_union.combine_union(work, packages) == ()

    # A stale verified_tree does not early-out and still refuses missing legs.
    assert _shard.write_plan_meta(
        work,
        "9002",
        {},
        verified_tree="0" * 40,
        verified_branch="feat-stale",
        verified_run="9000",
    ).is_file()
    stale_run = _ci_context.RunContext(
        "gitea", "9002", "push", "refs/heads/main", leg="gate"
    )
    monkeypatch.setattr(_ci_context, "run_context", lambda environ=None: stale_run)
    with pytest.raises(Failed, match="no check leg left its parts"):
        coverage_union.combine_union(work, packages)


def test_combine_union_skips_under_main_check_never(
    work: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """On push to main with main-check=never, combine_union skips without legs."""
    packages = _packages(work)
    orig_toml = (work / "workshop.toml").read_text("utf-8")
    updated_toml = orig_toml.replace(
        'extensions = ["python"]', 'extensions = ["python", "queue"]'
    )
    if '"queue"' not in updated_toml:
        updated_toml = updated_toml.replace("extensions = [", 'extensions = ["queue", ')
    (work / "workshop.toml").write_text(
        updated_toml + 'main-check = "never"\n',
        encoding="utf-8",
    )
    gate_run = _ci_context.RunContext(
        "gitea", "9003", "push", "refs/heads/main", leg="gate"
    )
    monkeypatch.setattr(_ci_context, "run_context", lambda environ=None: gate_run)
    monkeypatch.setattr(coverage_record, "run_legs", lambda root, r: ([], ""))
    assert coverage_union.combine_union(work, packages) == ()


def test_top_up_disables_item_selection_during_measurement_and_restores_env(
    work: Path,
    monkeypatch: pytest.MonkeyPatch,
    fake_test_step: _steps.StepRecord,
) -> None:
    """top_up disables item selection via run_phase_over without mutating os.environ."""
    import os

    from livery.workshop import item_selection_disabled
    from livery.workshop._proved import NO_SELECT_VARIABLE

    packages = _packages(work)
    run = _ci_context.RunContext("gitea", "9101", "push", "refs/heads/main", leg=UBUNTU)
    monkeypatch.setattr(_ci_context, "run_context", lambda environ=None: run)

    seen: list[tuple[bool, str | None]] = []

    def fake_walk(ctx: Any, **kwargs: Any) -> None:
        seen.append((item_selection_disabled(), os.environ.get(NO_SELECT_VARIABLE)))

    monkeypatch.setattr("livery.workshop._quality.walk", fake_walk)
    monkeypatch.setattr("livery.workshop._quality.workspace_root", lambda: work)
    monkeypatch.setattr("livery.workshop._quality._context", lambda **kwargs: object())

    monkeypatch.delenv(NO_SELECT_VARIABLE, raising=False)
    assert item_selection_disabled() is False
    coverage_leg.top_up(work, packages, LegScope(VERIFIED, (), UBUNTU))
    assert seen == [(True, None)]
    assert item_selection_disabled() is False
    assert NO_SELECT_VARIABLE not in os.environ


def test_unified_key_ignores_stale_legacy_owner_closure_and_drops_it_on_write(
    work: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Sharded and unsharded legs reuse legacy owner_closure rows strictly by K."""
    import json
    from datetime import UTC, datetime, timedelta

    from livery.extensions.coverage import _parts as coverage_parts
    from livery.extensions.coverage._record import (
        record_series,
        row_name,
        unit_fields,
    )
    from livery.workshop import (
        TEST_ITEMS,
        ItemReadSet,
        answer,
        read_ran_items,
        record_ran_items,
        state_store,
    )
    from livery.workshop._proved import clear_ran_items
    from livery.workshop._scope import AFFECTED, FULL

    base, item_one, item_two = _selection_on_base(work)
    _base_pkg, top = _packages(work)
    packages = (base, top)
    mod_digest = file_digest(work, "packages/base/src/base/mod.py")
    rs_one = ItemReadSet(files={"packages/base/src/base/mod.py": mod_digest})
    rs_two = ItemReadSet(
        files={
            "packages/base/src/base/mod.py": mod_digest,
            item_two: file_digest(work, item_two),
        }
    )
    fp_one = rs_one.fingerprint()
    fp_two = rs_two.fingerprint()
    plat = _proved.Platform("ubuntu-latest", "u24:1", "3.14.0")
    leg_slug = git.slug(UBUNTU)

    for name in ("GITHUB_EVENT_PATH", "GITHUB_SHA", "GITHUB_REF", "GITHUB_JOB"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("GITEA_ACTIONS", "true")
    monkeypatch.setenv("WORKSHOP_LEG", UBUNTU)
    monkeypatch.setattr(_proved, "current_platform", lambda leg="": plat)

    orig_answer = answer

    class _FakeMeasurer:
        def leg(self, root: Path, units: list[dict[str, Any]]) -> list[dict[str, Any]]:
            out: list[dict[str, Any]] = []
            for req in units:
                u = req["unit"]
                if u == item_one:
                    out.append(
                        part(root, u, {"packages/base/src/base/mod.py": [1, 2, 3]})
                    )
                elif u == item_two:
                    out.append(
                        part(
                            root, u, {"packages/base/src/base/mod.py": [1, 2, 4, 5, 6]}
                        )
                    )
                else:
                    out.append(
                        part(
                            root, u, {"packages/top/src/top/mod.py": [1, 2, 3, 4, 5, 6]}
                        )
                    )
            return out

    def _fake_answer(target: Any, query: Any) -> Any:
        if query == TEST_ITEMS:
            return {"test.pytest": lambda _p: (item_one, item_two)}
        if query == coverage_parts.MEASURERS:
            return {"arcs": _FakeMeasurer()}
        return orig_answer(target, query)

    monkeypatch.setattr("livery.workshop.answer", _fake_answer)

    # 1. Seed proved/main/<leg> vouching for both base items before checkout_time.
    when_before = (datetime.now(UTC) - timedelta(minutes=10)).isoformat(
        timespec="microseconds"
    )
    assert (
        _proved.write_observations(
            work,
            [
                _proved.Observation(
                    step="test.pytest",
                    target=item_one,
                    verdict=_proved.GREEN,
                    fingerprint=fp_one,
                    platform=plat,
                    run="8001",
                    sha=git.head_sha(work),
                    branch="main",
                    when=when_before,
                    read_set=rs_one,
                ),
                _proved.Observation(
                    step="test.pytest",
                    target=item_two,
                    verdict=_proved.GREEN,
                    fingerprint=fp_two,
                    platform=plat,
                    run="8001",
                    sha=git.head_sha(work),
                    branch="main",
                    when=when_before,
                    read_set=rs_two,
                ),
            ],
            base="main",
            leg=leg_slug,
        )
        == ""
    )

    # 2. Seed coverage/main/<leg> via full gather_leg + combine_union, then
    #    inject a stale legacy "owner_closure" field directly into the stored
    #    JSON rows on main to simulate pre-rollout coverage/main records.
    main_run = _ci_context.RunContext(
        "gitea", "8001", "push", "refs/heads/main", leg=UBUNTU
    )
    monkeypatch.setenv("GITHUB_RUN_ID", main_run.run_id)
    monkeypatch.setattr(_ci_context, "run_context", lambda environ=None: main_run)
    clear_ran_items(work)
    record_ran_items(work, ran={item_one: fp_one, item_two: fp_two})

    captured_leaves: list[dict[str, Any]] = []
    orig_leave = coverage_record.leave_run

    def _spy_leave(root: Path, r: Any, **kw: Any) -> str:
        captured_leaves.append(dict(kw))
        return orig_leave(root, r, **kw)

    monkeypatch.setattr(coverage_record, "leave_run", _spy_leave)
    coverage_leg.gather_leg(work, packages, marker=LegScope(FULL, (), UBUNTU))
    full_leaf = captured_leaves[-1]
    assert full_leaf["units"][item_one].closure == fp_one
    assert "owner_closure" not in unit_fields(full_leaf["units"][item_one])

    # fold_leg strips any legacy owner_closure carried by an older shard file.
    legacy_s1 = {
        "leg": f"{UBUNTU}-1of2",
        "scope": FULL,
        "packages": [],
        "run": "8001",
        "forge": "gitea",
        "units": {
            item_one: {
                **unit_fields(full_leaf["units"][item_one]),
                "owner_closure": "stale-owner-closure",
            }
        },
        "facts": {},
        "item-keys": {item_one: fp_one},
    }
    legacy_s2 = {
        "leg": f"{UBUNTU}-2of2",
        "scope": FULL,
        "packages": [],
        "run": "8001",
        "forge": "gitea",
        "units": {
            item_two: {
                **unit_fields(full_leaf["units"][item_two]),
                "owner_closure": "stale-owner-closure",
            }
        },
        "facts": {},
        "item-keys": {item_two: fp_two},
    }
    folded = coverage_record.fold_leg([legacy_s1, legacy_s2])
    assert "owner_closure" not in folded["units"][item_one]
    assert "owner_closure" not in folded["units"][item_two]

    gate_main = _ci_context.RunContext(
        "gitea", "8001", "push", "refs/heads/main", leg="gate"
    )
    monkeypatch.setattr(_ci_context, "run_context", lambda environ=None: gate_main)
    monkeypatch.setattr(
        coverage_union, "expected_legs", lambda root, r: ([UBUNTU], [UBUNTU])
    )
    monkeypatch.setattr(coverage_union, "_moved_on", lambda root, r, b: ("", ""))
    monkeypatch.setattr(
        coverage_record,
        "run_legs",
        lambda root, r: (
            [
                coverage_record.Leg(
                    git.slug(UBUNTU),
                    UBUNTU,
                    FULL,
                    (),
                    full_leaf["units"],
                    item_keys=full_leaf["item_keys"],
                )
            ],
            "",
        ),
    )
    assert coverage_union.combine_union(work, packages) == packages

    # Inject stale legacy "owner_closure" into main's coverage ref JSON rows
    # and remove rollups/ to simulate a pre-rollup legacy coverage/main record.
    main_series = record_series(UBUNTU, "main")
    store = state_store(work)
    raw_main = git.read(store, main_series.ref)
    assert raw_main.files is not None
    patched_files: dict[str, str] = {}
    for item_path in (item_one, item_two):
        fname = row_name(item_path)
        payload = json.loads(raw_main.files[fname])
        payload["owner_closure"] = "stale-legacy-owner-closure-0000"
        payload["since"] = when_before
        patched_files[fname] = json.dumps(payload, sort_keys=True)
    legacy_rollups = [
        name for name in raw_main.files if name.startswith(coverage_record.ROLLUPS)
    ]
    assert (
        git.put(
            store,
            main_series.ref,
            patched_files,
            message="inject legacy rows",
            remove=legacy_rollups,
        )
        == ""
    )

    # 3. Sharded leg: planned_top_up_items AND sharded top_up both plan 0 extra
    #    items even though legacy owner_closure differs from current package closure.
    future_checkout = datetime.now(UTC) + timedelta(minutes=5)
    monkeypatch.setattr("livery.workshop.checkout_time", lambda _r: future_checkout)
    branch = "feat/sharded-reuse"
    pr_plan_run = _ci_context.RunContext(
        "gitea",
        "8002",
        "pull_request",
        "refs/pull/42/merge",
        head_ref=branch,
        leg="",
    )
    assert (
        coverage_leg.planned_top_up_items(
            work,
            leg=UBUNTU,
            suites=packages,
            selected=frozenset(),
            skipped_fingerprints={},
            scope=AFFECTED,
            scope_packages=("packages/top",),
            run=pr_plan_run,
            extra_bases=(),
        )
        == ()
    )
    assert (
        coverage_leg.planned_top_up_items(
            work,
            leg=f"{UBUNTU}-1of3",
            suites=packages,
            selected=frozenset(),
            skipped_fingerprints={},
            scope=AFFECTED,
            scope_packages=("packages/top",),
            run=pr_plan_run,
            extra_bases=(),
        )
        == ()
    )

    sharded_run = _ci_context.RunContext(
        "gitea",
        "8002",
        "pull_request",
        "refs/pull/42/merge",
        head_ref=branch,
        leg=f"{UBUNTU}-1of3",
    )
    monkeypatch.setenv("GITHUB_RUN_ID", sharded_run.run_id)
    monkeypatch.setattr(_ci_context, "run_context", lambda environ=None: sharded_run)
    top_up_calls: list[Any] = []
    monkeypatch.setattr(
        "livery.workshop.run_phase_over",
        lambda *a, **kw: top_up_calls.append((a, kw)),
    )
    clear_ran_items(work)
    affected_marker = LegScope(AFFECTED, ("packages/top",), f"{UBUNTU}-1of3")
    assert coverage_leg.top_up(work, packages, affected_marker) == affected_marker
    assert top_up_calls == []
    assert read_ran_items(work).skipped == {item_one: fp_one, item_two: fp_two}

    # 4. gather_leg + combine_union reuse main's rows and NEVER carry stale
    #    owner_closure onto the branch record.
    unsharded_pr_run = _ci_context.RunContext(
        "gitea",
        "8002",
        "pull_request",
        "refs/pull/42/merge",
        head_ref=branch,
        leg=UBUNTU,
    )
    monkeypatch.setattr(
        _ci_context, "run_context", lambda environ=None: unsharded_pr_run
    )
    coverage_leg.gather_leg(
        work, packages, marker=LegScope(AFFECTED, ("packages/top",), UBUNTU)
    )
    pr_leaf = captured_leaves[-1]
    assert set(pr_leaf["units"]) == {"packages/top"}
    assert pr_leaf["item_keys"] == {item_one: fp_one, item_two: fp_two}

    pr_gate = _ci_context.RunContext(
        "gitea",
        "8002",
        "pull_request",
        "refs/pull/42/merge",
        head_ref=branch,
        leg="gate",
    )
    monkeypatch.setattr(_ci_context, "run_context", lambda environ=None: pr_gate)
    monkeypatch.setattr(
        coverage_record,
        "run_legs",
        lambda root, r: (
            [
                coverage_record.Leg(
                    git.slug(UBUNTU),
                    UBUNTU,
                    AFFECTED,
                    ("packages/top",),
                    pr_leaf["units"],
                    item_keys=pr_leaf["item_keys"],
                )
            ],
            "",
        ),
    )
    assert coverage_union.combine_union(work, packages) == packages
    assert coverage_floors.measured_coverage(work, packages) == {
        "packages/base": 100.0,
        "packages/top": 100.0,
    }
    branch_series = record_series(UBUNTU, branch)
    raw_branch = git.read(store, branch_series.ref)
    assert raw_branch.files is not None
    for item_path in (item_one, item_two):
        branch_row = json.loads(raw_branch.files[row_name(item_path)])
        assert "owner_closure" not in branch_row
        assert branch_row["closure"] == (fp_one if item_path == item_one else fp_two)

    # 5. Editing item_two invalidates ONLY item_two; no owner_closure fallback skips it.
    (work / item_two).write_text("def test_two() -> None:\n    assert 2 == 2\n")
    monkeypatch.setattr(_ci_context, "run_context", lambda environ=None: sharded_run)
    clear_ran_items(work)
    coverage_leg.top_up(work, packages, affected_marker)
    assert top_up_calls == [
        (("test", (base,)), {"tests": {"packages/base": (item_two,)}})
    ]
    assert read_ran_items(work).skipped == {item_one: fp_one}


def test_top_up_record_item_observations_spools_into_proved_sharded(
    work: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Item observations recorded during top_up spool into proved-sharded.json."""
    import json

    from livery.workshop import _metrics
    from livery.workshop._ci_context import TRIGGER_VARIABLE

    run = _ci_context.RunContext(
        "gitea",
        "8200",
        "pull_request",
        "refs/pull/44/merge",
        head_ref="feat/spool-check",
        leg=UBUNTU,
    )
    monkeypatch.setattr(_ci_context, "run_context", lambda environ=None: run)
    monkeypatch.setenv(TRIGGER_VARIABLE, "pull-request")

    # Seed an earlier unit observation from fm check in the leg spool.
    _proved.spool_proved_observations(
        work,
        [
            _proved.Observation(
                step="lint.ruff",
                target="packages/base",
                verdict=_proved.GREEN,
                fingerprint="1" * 64,
                platform=_proved.Platform("ubuntu-latest", "u:1", "3.14.0"),
                run=run.run_id,
                branch="feat/spool-check",
                trigger="pull-request",
            )
        ],
        base=_proved.leg_base(run),
        leg=_proved.leg_key(run),
    )

    # Now record item observations as pytest does inside coverage.leg top_up().
    rs = _proved.ItemReadSet(files={"packages/base/src/base/mod.py": "a" * 64})
    why = _proved.record_item_observations(
        work,
        "test.pytest",
        [("packages/base/tests/test_one.py", _proved.GREEN, rs)],
    )
    assert why == ""
    spool_file = work / _metrics.LEG_SPOOL / _proved.PROVED_SHARDED_FILE
    assert spool_file.is_file()
    data = json.loads(spool_file.read_text("utf-8"))
    targets = {obs["target"] for obs in data["observations"]}
    assert targets == {"packages/base", "packages/base/tests/test_one.py"}


def test_sharded_top_up_ignores_mid_run_proved_drift_and_folds_cleanly(
    work: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Sharded top_up bounds proved and coverage reads at checkout_time cleanly."""
    from datetime import UTC, datetime, timedelta

    from livery.workshop import (
        TEST_ITEMS,
        ItemReadSet,
        answer,
    )
    from livery.workshop._proved import clear_ran_items, read_ran_items
    from livery.workshop._scope import AFFECTED, NOTHING

    base, item_one, item_two = _selection_on_base(work)
    packages = (base,)
    plat = _proved.Platform("ubuntu-latest", "u24:1", "3.14.0")
    leg_slug = git.slug(UBUNTU)
    monkeypatch.setattr(_proved, "current_platform", lambda leg="": plat)

    mod_digest = file_digest(work, "packages/base/src/base/mod.py")
    rs_one = ItemReadSet(files={"packages/base/src/base/mod.py": mod_digest})
    rs_two_new = ItemReadSet(
        files={
            "packages/base/src/base/mod.py": mod_digest,
            item_two: file_digest(work, item_two),
        }
    )
    rs_one_new = ItemReadSet(
        files={
            "packages/base/src/base/mod.py": mod_digest,
            item_one: file_digest(work, item_one),
        }
    )
    fp_one = rs_one.fingerprint()
    fp_one_new = rs_one_new.fingerprint()
    fp_two_new = rs_two_new.fingerprint()

    now = datetime.now(UTC)
    before_bound = now - timedelta(minutes=10)
    checkout_bound = now - timedelta(minutes=5)
    after_bound = now - timedelta(minutes=1)
    monkeypatch.setattr("livery.workshop.checkout_time", lambda _r: checkout_bound)

    # Seed proved/main/<leg> AND coverage/main/<leg> BEFORE checkout_bound:
    # item_one is proved at fp_one; item_two is absent.
    seed_run = _ci_context.RunContext(
        "gitea", "8300", "push", "refs/heads/main", leg=UBUNTU
    )
    monkeypatch.setattr(_ci_context, "run_context", lambda environ=None: seed_run)
    assert (
        _proved.write_observations(
            work,
            [
                _proved.Observation(
                    step="test.pytest",
                    target=item_one,
                    verdict=_proved.GREEN,
                    fingerprint=fp_one,
                    platform=plat,
                    run="8300",
                    sha="a" * 40,
                    branch="main",
                    when=before_bound.isoformat(timespec="microseconds"),
                    read_set=rs_one,
                )
            ],
            base="main",
            leg=leg_slug,
        )
        == ""
    )
    unit_one = stored_unit(
        item_one,
        [part(work, item_one, {"packages/base/src/base/mod.py": [1, 2]})],
        closure=fp_one,
        run="8300",
        sha="a" * 40,
    )
    assert (
        coverage_record.put_record(
            work,
            seed_run,
            leg=UBUNTU,
            fresh={item_one: unit_one},
            now=before_bound,
        )
        == ""
    )

    orig_answer = answer
    monkeypatch.setattr(
        "livery.workshop.answer",
        lambda target, query: (
            {"test.pytest": lambda _p: (item_one, item_two)}
            if query == TEST_ITEMS
            else orig_answer(target, query)
        ),
    )
    monkeypatch.setattr("livery.workshop.tested", lambda units: tuple(units))

    def _run_shard(
        shard_leg: str, marker: LegScope
    ) -> tuple[LegScope, list[Any], dict[str, str]]:
        shard_run = _ci_context.RunContext(
            "gitea",
            "8301",
            "pull_request",
            "refs/pull/55/merge",
            head_ref="feat/shard-drift",
            leg=shard_leg,
        )
        monkeypatch.setattr(_ci_context, "run_context", lambda environ=None: shard_run)
        monkeypatch.setattr("livery.workshop.ci_run", lambda: shard_run)
        calls: list[Any] = []
        monkeypatch.setattr(
            "livery.workshop.run_phase_over",
            lambda *a, **kw: calls.append((a, kw)),
        )
        clear_ran_items(work)
        measured = coverage_leg.top_up(work, packages, marker)
        return measured, calls, dict(read_ran_items(work).skipped)

    # 1. Shard 1of2 runs BEFORE a concurrent merge advances proved/main & coverage/main.
    affected_1, calls_1, keys_1 = _run_shard(
        f"{UBUNTU}-1of2", LegScope(AFFECTED, (".",), f"{UBUNTU}-1of2")
    )

    # Simulate a mid-run merge landing on main AFTER checkout_bound: writes new
    # fp_one_new and fp_two_new to proved/main and replaces coverage/main rows.
    merge_run = _ci_context.RunContext(
        "gitea", "8305", "push", "refs/heads/main", leg=UBUNTU
    )
    monkeypatch.setattr(_ci_context, "run_context", lambda environ=None: merge_run)
    assert (
        _proved.write_observations(
            work,
            [
                _proved.Observation(
                    step="test.pytest",
                    target=item_one,
                    verdict=_proved.GREEN,
                    fingerprint=fp_one_new,
                    platform=plat,
                    run="8305",
                    sha="b" * 40,
                    branch="main",
                    when=after_bound.isoformat(timespec="microseconds"),
                    read_set=rs_one_new,
                ),
                _proved.Observation(
                    step="test.pytest",
                    target=item_two,
                    verdict=_proved.GREEN,
                    fingerprint=fp_two_new,
                    platform=plat,
                    run="8305",
                    sha="b" * 40,
                    branch="main",
                    when=after_bound.isoformat(timespec="microseconds"),
                    read_set=rs_two_new,
                ),
            ],
            base="main",
            leg=leg_slug,
        )
        == ""
    )
    assert (
        coverage_record.put_record(
            work,
            merge_run,
            leg=UBUNTU,
            fresh={
                item_one: stored_unit(
                    item_one,
                    [part(work, item_one, {"packages/base/src/base/mod.py": [1, 2]})],
                    closure=fp_one_new,
                    run="8305",
                    sha="b" * 40,
                ),
                item_two: stored_unit(
                    item_two,
                    [part(work, item_two, {"packages/base/src/base/mod.py": [1, 3]})],
                    closure=fp_two_new,
                    run="8305",
                    sha="b" * 40,
                ),
            },
            now=after_bound,
        )
        == ""
    )

    # Shard 2of2 runs AFTER the mid-run merge; checkout_bound hides post-bound
    # entries in both proved/main and coverage/main so both shards agree identically.
    affected_2, calls_2, keys_2 = _run_shard(
        f"{UBUNTU}-2of2", LegScope(AFFECTED, (".",), f"{UBUNTU}-2of2")
    )
    expected_call = [(("test", (base,)), {"tests": {"packages/base": (item_two,)}})]
    assert calls_1 == calls_2 == expected_call
    assert keys_1 == keys_2 == {item_one: fp_one}
    assert affected_1.scope == affected_2.scope == AFFECTED
    assert affected_1.packages == affected_2.packages == ("packages/base", ".")

    # Fold both shards' payloads cleanly with matching scope, packages, item-keys.
    folded = coverage_record.fold_leg(
        [
            {
                "leg": f"{UBUNTU}-1of2",
                "scope": affected_1.scope,
                "packages": list(affected_1.packages),
                "run": "8301",
                "forge": "gitea",
                "units": {},
                "facts": {},
                "item-keys": keys_1,
            },
            {
                "leg": f"{UBUNTU}-2of2",
                "scope": affected_2.scope,
                "packages": list(affected_2.packages),
                "run": "8301",
                "forge": "gitea",
                "units": {},
                "facts": {},
                "item-keys": keys_2,
            },
        ]
    )
    assert folded["packages"] == [".", "packages/base"]
    assert folded["item-keys"] == {item_one: fp_one}

    # 2. NOTHING scope: both shards agree identically and transition to MEASURED.
    nothing_1, ncalls_1, nkeys_1 = _run_shard(
        f"{UBUNTU}-1of2", LegScope(NOTHING, (), f"{UBUNTU}-1of2")
    )
    nothing_2, ncalls_2, nkeys_2 = _run_shard(
        f"{UBUNTU}-2of2", LegScope(NOTHING, (), f"{UBUNTU}-2of2")
    )
    assert ncalls_1 == ncalls_2 == expected_call
    assert nkeys_1 == nkeys_2 == {item_one: fp_one}
    assert nothing_1.scope == nothing_2.scope == coverage_leg.MEASURED
    assert nothing_1.packages == nothing_2.packages == ("packages/base",)


def test_affected_hybrid_unit_skipped_selection_carries_without_coverage_py(
    work: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Empty skipped key on a hybrid ``selection='on'`` suite resolves proved key."""
    import json

    from extensions_coverage_meter import GCOV
    from livery.extensions.coverage import _parts as coverage_parts
    from livery.workshop import TEST_ITEMS, answer, record_ran_items
    from livery.workshop._proved import clear_ran_items
    from livery.workshop._scope import AFFECTED

    core_rs = Package(
        directory=work / "packages" / "core-rs",
        path="packages/core-rs",
        name="example-core-rs",
        depends=(),
        extensions=("rust",),
        test_selection="off",
    )
    (core_rs.directory / "src").mkdir(parents=True, exist_ok=True)
    (core_rs.directory / "Cargo.toml").write_text(
        '[package]\nname = "example-core-rs"\nversion = "0.1.0"\n', encoding="utf-8"
    )
    (core_rs.directory / "src" / "lib.rs").write_text(
        "pub fn ok() -> i32 { 1 }\n", encoding="utf-8"
    )

    py_rs = Package(
        directory=work / "packages" / "py-rs",
        path="packages/py-rs",
        name="example-py-rs",
        depends=(),
        extensions=("python", "rust", "maturin"),
        test_selection="on",
    )
    py_item = "packages/py-rs/tests/test_py_rs.py"
    (py_rs.directory / "src" / "py_rs").mkdir(parents=True, exist_ok=True)
    (py_rs.directory / "tests").mkdir(parents=True, exist_ok=True)
    (py_rs.directory / "src" / "py_rs" / "__init__.py").write_text(
        "X = 1\n", encoding="utf-8"
    )
    (work / py_item).write_text("def test_ok():\n    pass\n", encoding="utf-8")
    (work / "tests").mkdir(parents=True, exist_ok=True)
    (work / "tests" / "test_root.py").write_text(
        "def test_root():\n    pass\n", encoding="utf-8"
    )
    _git(work, "add", ".")
    _git(work, "commit", "-m", "add core-rs, py-rs, and root tests")
    packages = (core_rs, py_rs)
    ws_unit = Package(
        directory=work / "tests",
        path="tests",
        name="workspace-tests",
        depends=(),
        extensions=("python",),
        test_selection="off",
    )
    monkeypatch.setattr(coverage_leg, "own_tests", lambda _root: (ws_unit,))
    fp_py = "e" * 64
    ws_key = coverage_record.closure_id(work, packages, ws_unit)

    run = _ci_context.RunContext("gitea", "9001", "push", "refs/heads/main", leg=UBUNTU)
    for name in ("GITHUB_EVENT_PATH", "GITHUB_SHA", "GITHUB_REF", "GITHUB_JOB"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("GITEA_ACTIONS", "true")
    monkeypatch.setenv("GITHUB_RUN_ID", run.run_id)
    monkeypatch.setenv("WORKSHOP_LEG", UBUNTU)
    monkeypatch.setattr(_ci_context, "run_context", lambda environ=None: run)

    # Seed main's coverage record with py_item at fp_py and whole-unit tests suite.
    core_part = part(
        work,
        "packages/core-rs",
        {"packages/core-rs/src/lib.rs": [1]},
        measurer=GCOV,
    )
    py_part = part(
        work,
        py_item,
        {"packages/py-rs/src/py_rs/__init__.py": [1]},
    )
    ws_part = part(
        work,
        "tests",
        {"packages/py-rs/src/py_rs/__init__.py": [1]},
    )
    assert (
        coverage_record.put_record(
            work,
            run,
            leg=UBUNTU,
            fresh={
                "packages/core-rs": stored_unit(
                    "packages/core-rs", [core_part], closure="c" * 64
                ),
                py_item: stored_unit(py_item, [py_part], closure=fp_py),
                "tests": stored_unit("tests", [ws_part], closure=ws_key),
            },
        )
        == ""
    )

    orig_answer = answer

    class _RefusingArcs:
        def leg(self, root: Path, units: list[dict[str, Any]]) -> list[dict[str, Any]]:
            raise AssertionError("coverage.py arcs reduction must not run")

    def _fake_answer(target: Any, query: Any) -> Any:
        if query == TEST_ITEMS:
            return {"test.pytest": lambda p: (py_item,) if p.path == py_rs.path else ()}
        if query == coverage_parts.MEASURERS:
            return {"arcs": _RefusingArcs()}
        return orig_answer(target, query)

    monkeypatch.setattr("livery.workshop.answer", _fake_answer)
    monkeypatch.setattr(
        "livery.workshop.proved_item_keys",
        lambda *_a, **_kw: ({py_item: fp_py}, ""),
    )

    # Write native part left by test.nextest for core-rs; leave zero .coverage.* files.
    native_dir = work / coverage_parts.PARTS / "llvm-cov"
    native_dir.mkdir(parents=True, exist_ok=True)
    (native_dir / "packages-core-rs.json").write_text(
        json.dumps(core_part), encoding="utf-8"
    )

    top_up_calls: list[Any] = []
    monkeypatch.setattr(
        "livery.workshop.run_phase_over",
        lambda *a, **kw: top_up_calls.append((a, kw)),
    )

    # Case A: main record holds py_item at proved_item_keys key and tests at ws_key;
    # gather_leg preserves whole-unit "" skip marker for coverage.union.
    clear_ran_items(work)
    record_ran_items(work, skipped={py_item: "", "tests": ""})
    captured_leaves: list[dict[str, Any]] = []
    orig_leave = coverage_record.leave_run

    def _spy_leave(root: Path, r: Any, **kw: Any) -> str:
        captured_leaves.append(dict(kw))
        return orig_leave(root, r, **kw)

    monkeypatch.setattr(coverage_record, "leave_run", _spy_leave)
    affected = LegScope(AFFECTED, (core_rs.path, py_rs.path), UBUNTU)
    updated = coverage_leg.top_up(work, packages, affected)
    assert updated == affected
    assert top_up_calls == []
    coverage_leg.gather_leg(work, packages, marker=updated)
    leaf = captured_leaves[-1]
    assert set(leaf["units"]) == {"packages/core-rs"}
    assert leaf["item_keys"] == {py_item: fp_py, "tests": ""}

    gate_run = _ci_context.RunContext(
        "gitea", "9001", "push", "refs/heads/main", leg="gate"
    )
    monkeypatch.setattr(_ci_context, "run_context", lambda environ=None: gate_run)
    monkeypatch.setattr(
        coverage_union, "expected_legs", lambda root, r: ([UBUNTU], [UBUNTU])
    )
    monkeypatch.setattr(coverage_union, "_moved_on", lambda root, r, b: ("", ""))
    monkeypatch.setattr(
        coverage_record,
        "run_legs",
        lambda root, r: (
            [
                coverage_record.Leg(
                    git.slug(UBUNTU),
                    UBUNTU,
                    AFFECTED,
                    (core_rs.path, py_rs.path),
                    leaf["units"],
                    item_keys=leaf["item_keys"],
                )
            ],
            "",
        ),
    )
    assert coverage_union.combine_union(work, packages) == packages

    # Case B: main record lacks py_item at the new key -> top_up runs py_item alone.
    # On a sibling shard that did not run py_item, gather_leg omits unresolved
    # per-item "" markers while keeping whole-unit "" markers, so ci.fold sees
    # no item-key conflict between shards.
    from datetime import UTC, datetime

    from livery.workshop import Shard, _metrics, leave_shard

    monkeypatch.setattr(_ci_context, "run_context", lambda environ=None: run)
    monkeypatch.setattr(
        "livery.workshop.proved_item_keys",
        lambda *_a, **_kw: ({py_item: "f" * 64}, ""),
    )
    clear_ran_items(work)
    record_ran_items(work, skipped={py_item: "", "tests": ""})
    coverage_leg.top_up(work, packages, affected)
    assert top_up_calls == [(("test", (py_rs,)), {"tests": {py_rs.path: (py_item,)}})]

    leave_shard(
        work,
        shard=Shard(1, 2),
        digest="0" * 64,
        items=(),
        rows=(),
        before=datetime.now(UTC),
        suites=(py_rs.path,),
    )
    coverage_leg.gather_leg(work, packages, marker=affected)
    sibling_leaf = captured_leaves[-1]
    assert sibling_leaf["item_keys"] == {"tests": ""}
    shard_one = json.loads(
        (work / _metrics.LEG_SPOOL / coverage_record.RUN_FILE).read_text(
            encoding="utf-8"
        )
    )
    shard_two = {
        **shard_one,
        "units": {py_item: stored_unit(py_item, [py_part], closure="f" * 64)},
        "item-keys": {py_item: "f" * 64, "tests": ""},
    }
    folded = coverage_record.fold_leg([shard_one, shard_two])
    assert folded["item-keys"] == {py_item: "f" * 64, "tests": ""}


def test_missing_states_hits_kept_ring_and_promotion_stamps_since(
    work: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """_missing_states hits record.kept via record.at, and promotion stamps since."""
    from datetime import UTC, datetime, timedelta

    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("GITEA_ACTIONS", "true")

    t_branch = datetime(2026, 12, 30, 10, 0, 0, tzinfo=UTC)
    t_checkout = datetime(2026, 12, 30, 10, 5, 0, tzinfo=UTC)
    t_promote = datetime(2026, 12, 30, 10, 7, 0, tzinfo=UTC)
    t_old_main = datetime(2026, 12, 30, 9, 0, 0, tzinfo=UTC)

    unit_path = "packages/base"
    old_key = "a" * 64
    new_key = "b" * 64

    # 1. Seed main at t_old_main with closure old_key.
    main_run = _ci_context.RunContext(
        "github", "100", "push", "refs/heads/main", "1" * 40, leg=UBUNTU
    )
    old_unit = coverage_record.Unit(
        path=unit_path,
        closure=old_key,
        run="100",
        sha="1" * 40,
        parts=(),
        facts={},
        since=t_old_main.isoformat(),
    )
    assert (
        coverage_record.put_record(
            work,
            main_run,
            leg=UBUNTU,
            base="main",
            fresh={unit_path: old_unit},
            now=t_old_main,
        )
        == ""
    )

    # 2. Seed PR branch at t_branch (< t_checkout) with closure new_key.
    pr_run = _ci_context.RunContext(
        "github",
        "101",
        "pull_request",
        "refs/pull/7/merge",
        "2" * 40,
        "main",
        leg=UBUNTU,
        head_ref="feat/pr",
    )
    pr_unit = coverage_record.Unit(
        path=unit_path,
        closure=new_key,
        run="101",
        sha="2" * 40,
        parts=(),
        facts={},
        since=t_branch.isoformat(),
    )
    assert (
        coverage_record.put_record(
            work,
            pr_run,
            leg=UBUNTU,
            base="feat/pr",
            fresh={unit_path: pr_unit},
            now=t_branch,
        )
        == ""
    )

    # 3. Promote feat-pr onto main at t_promote (> t_checkout).
    store = _ci_context.state_store(work)
    main_ref = coverage_record.record_series(UBUNTU, "main").ref
    pr_ref = coverage_record.record_series(UBUNTU, "feat/pr").ref
    stamp = t_promote.strftime("%Y%m%dT%H%M%SZ")
    err = git.merge_refs(
        store,
        [
            git.RefMerge(
                source=pr_ref,
                target=main_ref,
                message="promote feat-pr",
                merge=lambda ex, inc, rd: _proved._merge_parts_entries_for_promotion(
                    ex, inc, rd, stamp=stamp, now=t_promote, stamp_since=True
                ),
            )
        ],
    )
    assert err == ""

    # Unbounded read sees new_key in current units AND hits old_key in kept ring!
    latest_rec = coverage_record.recorded(work, leg=UBUNTU, base="main")
    assert latest_rec.units[unit_path].closure == new_key
    assert (
        coverage_leg._missing_states(
            {"main": latest_rec}, ("main",), unit_path, old_key
        )
        is None
    )

    # Checkout-bounded read at t_checkout ignores the mid-run promotion (even though
    # pr_unit was originally measured at t_branch < t_checkout) and restores old_key!
    bounded_rec = coverage_record.recorded(
        work, leg=UBUNTU, base="main", before=t_checkout
    )
    assert bounded_rec.units[unit_path].closure == old_key
    assert (
        coverage_record.recorded(
            work,
            leg=UBUNTU,
            base="main",
            before=t_promote + timedelta(seconds=1),
        )
        .units[unit_path]
        .closure
        == new_key
    )
