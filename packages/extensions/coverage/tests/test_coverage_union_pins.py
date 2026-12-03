"""Pinning tests for Phase A3 of proved-changes: coverage record and union properties.

Every property here must keep passing when Part B moves coverage parts
beside the unified record-by-unit.
"""

from __future__ import annotations

import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from extensions_coverage_meter import part, stored_unit
from extensions_coverage_seeds import (  # noqa: F401
    Seeds,
    _seed_home,
    pushed,
    seed_copier,
)
from livery.extensions.coverage import _leg as coverage_leg
from livery.extensions.coverage import _record as coverage_record
from livery.workshop import _ci_context
from livery.workshop._packages import Edge, Package

UBUNTU = "check-ubuntu-latest-3.14"
WINDOWS = "check-windows-latest-3.14"
RUN_U = _ci_context.RunContext("gitea", "3001", "push", "refs/heads/main", leg=UBUNTU)
RUN_W = _ci_context.RunContext("gitea", "3002", "push", "refs/heads/main", leg=WINDOWS)


@pytest.fixture(autouse=True)
def _in_ci(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (
        "GITHUB_EVENT_PATH",
        "GITHUB_SHA",
        "GITHUB_REF",
        "GITHUB_JOB",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("GITEA_ACTIONS", "true")
    monkeypatch.setenv("GITHUB_RUN_ID", RUN_U.run_id)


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
    (repo / "pyproject.toml").write_text("[project]\nname = 'w'\n")
    (repo / "uv.lock").write_text("version = 1\n")
    _package(repo, "base")
    _package(repo, "top", ("base",))


def _build(base: Path) -> None:
    pushed(base, fill=_workspace)


@pytest.fixture
def work(seeds: Seeds) -> Path:
    return seeds("workspace", _build) / "work"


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


def test_pin_unchanged_unit_reuses_recorded_measurement_at_matching_closure(
    work: Path,
) -> None:
    # P15: a unit whose closure matches main's record is supplied without rerunning.
    base, top = _packages(work)
    base_key = coverage_record.closure_id(work, (base, top), base)
    top_key = coverage_record.closure_id(work, (base, top), top)
    unit_base = stored_unit(
        "packages/base",
        [part(work, "packages/base", {"packages/base/src/base/mod.py": [1]})],
        closure=base_key,
        run="3001",
    )
    assert (
        coverage_record.put_record(
            work, RUN_U, leg=UBUNTU, fresh={"packages/base": unit_base}
        )
        == ""
    )
    # base matches its recorded closure; top has no measurement and must run.
    missing = coverage_leg.unrecorded(
        work, RUN_U, (base, top), (base, top), bases=("main",)
    )
    assert missing == (top,)
    assert base_key != top_key


def test_pin_records_stay_isolated_per_platform_leg(work: Path) -> None:
    # P16: each platform leg keeps its own record; ubuntu's row never supplies windows.
    base, top = _packages(work)
    base_key = coverage_record.closure_id(work, (base, top), base)
    unit_u = stored_unit(
        "packages/base",
        [part(work, "packages/base", {"packages/base/src/base/mod.py": [1]})],
        closure=base_key,
        run="3001",
    )
    assert (
        coverage_record.put_record(
            work, RUN_U, leg=UBUNTU, fresh={"packages/base": unit_u}
        )
        == ""
    )
    assert (
        coverage_leg.unrecorded(work, RUN_U, (base, top), (base,), bases=("main",))
        == ()
    )
    assert coverage_leg.unrecorded(
        work, RUN_W, (base, top), (base,), bases=("main",)
    ) == (base,)


def test_pin_kept_row_serves_in_flight_closure_during_grace_window(
    work: Path,
) -> None:
    # P17: replacing a unit at closure c1 with c2 keeps c1 readable via Record.at
    # for the 24-hour grace period, and drops it once the window expires.
    t0 = datetime(2026, 12, 1, 10, 0, 0, tzinfo=UTC)
    t1 = t0 + timedelta(hours=1)
    t2 = t1 + timedelta(days=1, minutes=5)
    c1, c2 = "a" * 64, "b" * 64
    p1 = part(work, "packages/base", {"packages/base/src/base/mod.py": [1]})
    u1 = stored_unit("packages/base", [p1], closure=c1, run="1")
    u2 = stored_unit("packages/base", [p1], closure=c2, run="2")
    assert (
        coverage_record.put_record(
            work, RUN_U, leg=UBUNTU, fresh={"packages/base": u1}, now=t0
        )
        == ""
    )
    held = coverage_record.recorded(work, leg=UBUNTU)
    assert (
        coverage_record.put_record(
            work, RUN_U, leg=UBUNTU, fresh={"packages/base": u2}, held=held, now=t1
        )
        == ""
    )
    after = coverage_record.recorded(work, leg=UBUNTU)
    assert after.units["packages/base"].closure == c2
    assert after.at("packages/base", c1) == u1

    # Past the grace period, the next write drops the kept row.
    assert (
        coverage_record.put_record(
            work, RUN_U, leg=UBUNTU, fresh={}, held=after, now=t2
        )
        == ""
    )
    expired = coverage_record.recorded(work, leg=UBUNTU)
    assert expired.at("packages/base", c1) is None


def test_pin_moved_closure_forces_remeasurement(work: Path) -> None:
    # P18: editing a package changes its closure identity so the old record is a miss.
    base, top = _packages(work)
    old_key = coverage_record.closure_id(work, (base, top), base)
    unit_old = stored_unit(
        "packages/base",
        [part(work, "packages/base", {"packages/base/src/base/mod.py": [1]})],
        closure=old_key,
        run="3001",
    )
    assert (
        coverage_record.put_record(
            work, RUN_U, leg=UBUNTU, fresh={"packages/base": unit_old}
        )
        == ""
    )
    (work / "packages/base/src/base/mod.py").write_text("a = 2\n")
    _git(work, "add", "packages/base/src/base/mod.py")
    _git(work, "commit", "-q", "-m", "feat: move base")
    new_key = coverage_record.closure_id(work, (base, top), base)
    assert new_key != old_key
    assert coverage_leg.unrecorded(
        work, RUN_U, (base, top), (base,), bases=("main",)
    ) == (base,)
