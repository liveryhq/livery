"""Pinning tests for Phase A3 / B5: every proof property pinned on the proved record.

Every property pinned at A3 holds on the unified record-by-unit
(`livery.workshop._proved`) after Phase B5 deletes the legacy gate
record, verified record, stamp, and merge-base planner.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from livery import git
from livery.workshop import _ci_context, _proved, _steps
from livery.workshop._ci_context import state_store
from livery.workshop._influence import InputEntry, Inputs
from livery.workshop._packages import discover_packages
from livery.workshop._phases import PhaseContext
from livery.workshop._shard import ONE
from workshop_seeds import Seeds, _seed_home, pushed, seed_copier  # noqa: F401

RUN = _ci_context.RunContext("gitea", "2001", "push", "refs/heads/main")
UBUNTU = "check-ubuntu-latest-3.14"
WINDOWS = "check-windows-latest-3.14"
PLAT_U = _proved.Platform(os="Linux", image="ubuntu:2026", python="3.14.0")
PLAT_W = _proved.Platform(os="Windows", image="win:2026", python="3.14.0")


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, capture_output=True, text=True, check=True
    ).stdout


@pytest.fixture
def work(seeds: Seeds) -> Path:
    """A clone of a bare origin with two minimal packages on main, pushed."""
    repo = seeds("pushed", pushed) / "work"
    (repo / "workshop.toml").write_text('[workspace]\nextensions = ["python"]\n')
    (repo / "pyproject.toml").write_text('[project]\nname = "demo"\n')
    for name in ("a", "b"):
        pkg = repo / "packages" / name
        (pkg / "src" / name).mkdir(parents=True, exist_ok=True)
        (pkg / "workshop.toml").write_text(
            f'extensions = ["python"]\nname = "demo-{name}"\n'
            '[categories]\nsource = ["src/**"]\n'
        )
        (pkg / "pyproject.toml").write_text(f'[project]\nname = "demo-{name}"\n')
        (pkg / "src" / name / "mod.py").write_text(f"{name} = 0\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "seed packages")
    _git(repo, "push", "-q", "origin", "main")
    return repo


@pytest.fixture(autouse=True)
def _in_ci(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("GITHUB_EVENT_PATH", "GITHUB_SHA", "GITHUB_REF", "GITHUB_JOB"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("GITEA_ACTIONS", "true")
    monkeypatch.setenv("GITHUB_RUN_ID", RUN.run_id)


def _step_record() -> _steps.StepRecord:
    return _steps.StepRecord(
        step="fake",
        phase="lint",
        run=lambda _ctx: None,
        scope=_steps.PACKAGE,
        inputs=Inputs(reads=(InputEntry(category="source", suffixes=(".py",)),)),
    )


def _ctx(work: Path) -> PhaseContext:
    return PhaseContext(
        root=work, packages=discover_packages(work), trigger="pull-request", shard=ONE
    )


def _candidates(work: Path) -> list[tuple[_steps.StepRecord, str]]:
    rec = _step_record()
    return [(rec, p.path) for p in discover_packages(work)]


def _commit(work: Path, relative: str, content: str, message: str) -> str:
    target = work / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    _git(work, "add", relative)
    _git(work, "commit", "-q", "-m", message)
    return git.head_sha(work)


def _record_green(
    work: Path,
    *,
    targets: tuple[str, ...] = ("packages/a", "packages/b"),
    platform: _proved.Platform = PLAT_U,
    local: bool = True,
    base: str = _proved.MAIN,
    leg: str = UBUNTU,
    branch: str = "main",
) -> None:
    ctx = _ctx(work)
    rec = _step_record()
    fp_cache = _proved.FingerprintContext.for_root(work, ctx.packages)
    sha = git.head_sha(work)
    obs = [
        _proved.Observation(
            step=rec.name,
            target=t,
            verdict=_proved.GREEN,
            fingerprint=_proved.step_fingerprint(rec, ctx, t, cache=fp_cache),
            platform=platform,
            run=RUN.run_id,
            sha=sha,
            branch=branch,
        )
        for t in targets
    ]
    if local:
        assert _proved.write_observations(work, obs, local=True) == ""
    else:
        assert _proved.write_observations(work, obs, base=base, leg=leg) == ""


def _decide(
    work: Path,
    *,
    run: _ci_context.RunContext | None = None,
    platform: _proved.Platform = PLAT_U,
    exact_image: bool = False,
) -> _proved.UnitDecision:
    ctx = _ctx(work)
    primary, branch_rows, why = _proved.lookup_proved_rows_for_decision(
        work, run=run, platform=platform
    )
    assert why == ""
    return _proved.decide_units(
        ctx,
        candidate_units=_candidates(work),
        primary_rows=primary,
        branch_rows=branch_rows,
        platform=platform,
        exact_image=exact_image,
    )


def test_pin_exact_proved_tree_runs_nothing(work: Path) -> None:
    # P1: once every unit is recorded proved green, decide_units runs nothing.
    _record_green(work, local=True)
    decision = _decide(work)
    assert decision.running == ()
    assert len(decision.proved) == 2


def test_pin_chained_narrowed_proof_promotes_tree_and_narrows_next_delta(
    work: Path,
) -> None:
    # P2: editing packages/a runs only packages/a; proving it leaves the whole
    # tree proved, and a subsequent edit to packages/b runs only packages/b.
    _record_green(work, local=True)
    _commit(work, "packages/a/src/a/mod.py", "a = 1\n", "feat: a")
    d1 = _decide(work)
    assert [t for _r, t, _why in d1.running] == ["packages/a"]

    _record_green(work, targets=("packages/a",), local=True)
    assert _decide(work).running == ()

    _commit(work, "packages/b/src/b/mod.py", "b = 1\n", "feat: b")
    d2 = _decide(work)
    assert [t for _r, t, _why in d2.running] == ["packages/b"]


def test_pin_reverted_tree_hits_prior_proof(work: Path) -> None:
    # P3: reverting back to an earlier proved tree hits the prior proof directly.
    _record_green(work, local=True)
    _commit(work, "packages/a/src/a/mod.py", "a = 1\n", "feat: a")
    assert len(_decide(work).running) == 1
    _commit(work, "packages/a/src/a/mod.py", "a = 0\n", "revert: a")
    assert _decide(work).running == ()


def test_pin_local_chain_roots_on_ci_proved_without_local_full(work: Path) -> None:
    # P4: with no local rows, a desk roots on CI's proved/main/<leg> rows.
    _record_green(work, local=False, base=_proved.MAIN, leg=UBUNTU)
    assert _decide(work, run=None, platform=PLAT_U, exact_image=False).running == ()
    _commit(work, "packages/a/src/a/mod.py", "a = 2\n", "feat: a")
    d1 = _decide(work, run=None, platform=PLAT_U, exact_image=False)
    assert [t for _r, t, _why in d1.running] == ["packages/a"]


def test_pin_unproved_tree_runs_all_units(work: Path) -> None:
    # P5: with no proved rows, every unit runs.
    decision = _decide(work)
    assert {t for _r, t, _why in decision.running} == {"packages/a", "packages/b"}


def test_pin_proof_is_keyed_by_content_not_commit_sha(work: Path) -> None:
    # P6: amending a commit message without changing files keeps the proof.
    _record_green(work, local=True)
    sha0 = git.head_sha(work)
    _git(work, "commit", "--amend", "-q", "-m", "reworded commit message")
    assert git.head_sha(work) != sha0
    assert _decide(work).running == ()


def test_pin_proved_row_is_per_platform_leg(work: Path) -> None:
    # P7: a proved row for Ubuntu does not prove Windows.
    _record_green(work, local=False, platform=PLAT_U, base=_proved.MAIN, leg=UBUNTU)
    u_run = _ci_context.RunContext(
        "gitea", "2002", "push", "refs/heads/main", leg=UBUNTU
    )
    w_run = _ci_context.RunContext(
        "gitea", "2002", "push", "refs/heads/main", leg=WINDOWS
    )
    assert _decide(work, run=u_run, platform=PLAT_U, exact_image=True).running == ()
    assert len(_decide(work, run=w_run, platform=PLAT_W, exact_image=True).running) == 2


def test_pin_main_push_copies_lingering_branch_rows_and_skips(work: Path) -> None:
    # P8: a main push finds a feature branch's proved rows and copies them to main.
    _record_green(
        work,
        local=False,
        platform=PLAT_U,
        base="feat-pins",
        leg=UBUNTU,
        branch="feat/pins",
    )
    main_run = _ci_context.RunContext(
        "gitea", "2003", "push", "refs/heads/main", leg=UBUNTU
    )
    decision = _decide(work, run=main_run, platform=PLAT_U, exact_image=True)
    assert decision.running == ()
    assert len(decision.copied) == 2
    assert decision.matched_branches == ("feat-pins",)
    assert (
        _proved.copy_branch_rows_to_main(
            work,
            observations=decision.copied,
            leg=UBUNTU,
            matched_branches=decision.matched_branches,
            platform=PLAT_U,
            store=state_store(work),
        )
        == ""
    )
    rows, why = _proved.read_unit_rows(work, base=_proved.MAIN, leg=UBUNTU)
    assert why == "" and len(rows) == 2
