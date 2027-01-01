"""Fork-PR read-only coverage union and floor enforcement tests."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from extensions_coverage_host import (
    _bind_coverage_sdk_host as _bind_coverage_sdk_host,
)
from extensions_coverage_meter import part, stored_unit
from extensions_coverage_seeds import (  # noqa: F401
    Seeds,
    _seed_home,
    pushed,
    seed_copier,
)
from extensions_coverage_workspace import counting_spawns
from livery import git
from livery.extensions.coverage import _floors as coverage_floors
from livery.extensions.coverage import _marks as coverage_marks
from livery.extensions.coverage import _record as coverage_record
from livery.extensions.coverage import _union as coverage_union
from livery.footman import Failed
from livery.workshop import _ci_context, _metrics
from livery.workshop_sdk import Edge, Package

LEG = "test-ubuntu-latest-3.14"


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, capture_output=True, text=True, check=True
    ).stdout


def _package(root: Path, name: str, depends: tuple[str, ...] = ()) -> Package:
    directory = root / "packages" / name
    (directory / "src" / name).mkdir(parents=True, exist_ok=True)
    (directory / "tests").mkdir(exist_ok=True)
    (directory / "src" / name / "mod.py").write_text("a = 1\nb = 2\n")
    (directory / "tests" / "test_mod.py").write_text("def test_it():\n    pass\n")
    (directory / "workshop.toml").write_text("[coverage]\nfloor = 80.0\n")
    (directory / "pyproject.toml").write_text(
        f'[project]\nname = "livery-{name}"\nversion = "0.1.0"\n'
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
    (repo / "workshop.toml").write_text(
        '[workspace]\nextensions = ["coverage", "python"]\n\n'
        '[forge]\nkind = "github"\nowner = "owner"\n\n'
        '[ci]\nrunners = ["ubuntu-latest"]\npython-versions = ["3.14"]\n'
    )
    _package(repo, "base")
    _package(repo, "top", ("base",))


def _build(base: Path) -> None:
    pushed(base, fill=_workspace)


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


def test_fork_pr_unions_main_record_with_leg_artifact_and_judges_floors_read_only(
    seeds: Seeds,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    work = seeds("cov-fork", _build) / "work"
    base, top = _packages(work)
    packages = (base, top)
    head = _git(work, "rev-parse", "HEAD").strip()

    # 1. Seed main's coverage record (base at 100%, top at 100%) and an initial mark.
    main_run = _ci_context.RunContext(
        "github", "4001", "push", "refs/heads/main", head_sha=head, leg=LEG
    )
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("GITHUB_RUN_ID", main_run.run_id)
    monkeypatch.setenv("WORKSHOP_LEG", LEG)
    monkeypatch.setattr(_ci_context, "run_context", lambda environ=None: main_run)

    base_key = coverage_record.closure_id(work, packages, base)
    top_key = coverage_record.closure_id(work, packages, top)
    base_unit = stored_unit(
        "packages/base",
        (part(work, "packages/base", {"packages/base/src/base/mod.py": [1, 2]}),),
        closure=base_key,
        run="4001",
        sha=head,
    )
    top_unit = stored_unit(
        "packages/top",
        (part(work, "packages/top", {"packages/top/src/top/mod.py": [1, 2]}),),
        closure=top_key,
        run="4001",
        sha=head,
    )
    assert (
        coverage_record.put_record(
            work,
            main_run,
            leg=LEG,
            fresh={"packages/base": base_unit, "packages/top": top_unit},
        )
        == ""
    )
    assert (
        coverage_marks.write_mark(
            work, package="packages/base", value=90.0, kind="first", by="run 4001"
        )
        == ""
    )
    assert (
        coverage_marks.write_mark(
            work, package="packages/top", value=90.0, kind="first", by="run 4001"
        )
        == ""
    )

    # 2. Fork PR touches packages/top (100%); packages/base carried from main.
    fork_run = _ci_context.RunContext(
        "github",
        "4002",
        "pull_request",
        "refs/pull/55/merge",
        head_sha=head,
        base_ref="main",
        leg=LEG,
        head_ref="feat/fork-change",
        is_fork_pr=True,
    )
    monkeypatch.setenv("GITHUB_RUN_ID", fork_run.run_id)
    monkeypatch.setattr(_ci_context, "run_context", lambda environ=None: fork_run)

    # Direct put_record on a fork PR refuses cleanly.
    assert "fork pull request is read-only" in coverage_record.put_record(
        work,
        fork_run,
        leg=LEG,
        fresh={"packages/top": top_unit},
        base="feat/fork-change",
    )

    assert (
        coverage_record.leave_run(
            work,
            fork_run,
            leg=LEG,
            scope="affected",
            packages=("packages/top",),
            units={"packages/top": top_unit},
        )
        == ""
    )
    _lines, why = _metrics.put_leg(
        work,
        fork_run,
        job="check (ubuntu-latest, 3.14)",
        label=LEG,
        trace=work / "none.json",
    )
    assert why == ""

    with counting_spawns() as spawned:
        judged = coverage_union.combine_union(work, packages)
        measured = coverage_floors.enforce_coverage(work, judged)
    out = capsys.readouterr().out
    assert spawned["git push"] == 0
    assert judged == packages
    assert measured["packages/base"] == 100.0
    assert measured["packages/top"] == 100.0
    assert "fork PR: read-only mode, skipping state-store writes" in out
    # No branch record created for the fork's head_ref.
    assert coverage_record.recorded(work, leg=LEG, base="feat/fork-change").units == {}

    # 3. A coverage floor regression on the fork PR still fails red accurately.
    low_top = stored_unit(
        "packages/top",
        (part(work, "packages/top", {"packages/top/src/top/mod.py": [1]}),),
        closure=top_key,
        run="4002",
        sha=head,
    )
    assert (
        coverage_record.leave_run(
            work,
            fork_run,
            leg=LEG,
            scope="affected",
            packages=("packages/top",),
            units={"packages/top": low_top},
        )
        == ""
    )
    _metrics.drop_leg_dir(work, git.slug(LEG))
    _lines, why = _metrics.put_leg(
        work,
        fork_run,
        job="check (ubuntu-latest, 3.14)",
        label=LEG,
        trace=work / "none.json",
    )
    assert why == ""

    with counting_spawns() as spawned_red:
        judged_red = coverage_union.combine_union(work, packages)
        with pytest.raises(Failed, match=r"packages/top: 50\.0% is below"):
            coverage_floors.enforce_coverage(work, judged_red)
    assert spawned_red["git push"] == 0
