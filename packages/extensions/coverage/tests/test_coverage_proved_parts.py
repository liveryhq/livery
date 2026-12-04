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
from livery.workshop._packages import Edge
from livery.workshop._phases import PhaseContext
from livery.workshop._scope import VERIFIED, write_marker

UBUNTU = "check-ubuntu-latest-3.14"
MACOS = "check-macos-latest-3.14"
WINDOWS = "check-windows-latest-3.14"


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
    (directory / "workshop.toml").write_text(
        f'extensions = ["python"]\nname = "livery-{name}"\n'
    )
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
