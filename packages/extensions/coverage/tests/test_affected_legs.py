"""The coverage leg on an affected leg: which suites it measures beside the gate's.

A check leg that narrowed or skipped its gate measures, after it, the
suites neither its branch's record nor main's holds at the suite's
current closure.
"""

from __future__ import annotations

import contextlib
from collections.abc import Iterable
from datetime import UTC, datetime
from pathlib import Path

import pytest

from extensions_coverage_steps import python_steps_fixture  # noqa: F401
from livery import git
from livery.extensions.coverage import _leg as coverage_leg
from livery.extensions.coverage import _record as coverage_record
from livery.workshop import (
    LegScope,
    _quality,
    _scope,
    _steps,
    leg_scope,
)
from livery.workshop import (
    _proved as workshop_proved,
)
from livery.workshop._ci_context import RunContext
from livery.workshop._packages import Package


def _root(tmp_path: Path, ci: str, listed: str = "[]") -> Path:
    tmp_path.mkdir(exist_ok=True)
    (tmp_path / "workshop.toml").write_text(
        f'[workspace]\nextensions = {listed}\n\n[forge]\nkind = "gitea"\n\n[ci]\n{ci}'
    )
    return tmp_path


def _run(event: str, base: str, leg: str = "check-a") -> RunContext:
    return RunContext("gitea", "7", event, "refs/pull/3/merge", "a" * 40, base, leg=leg)


def _member(root: Path, name: str, *, suite: bool = True) -> Package:
    directory = root / "packages" / name
    directory.mkdir(parents=True)
    (directory / "workshop.toml").write_text(f'name = "livery-{name}"\n')
    if suite:
        (directory / "tests").mkdir()
    return Package(
        directory=directory,
        path=f"packages/{name}",
        name=f"livery-{name}",
        depends=(),
        extensions=("python",),
    )


def _mock_proved_decision(
    monkeypatch: pytest.MonkeyPatch,
    root: Path,
    packages: tuple[Package, ...],
    running_targets: tuple[str, ...],
    *,
    proved_units: frozenset[str] = frozenset({"test.fake@packages/y"}),
) -> None:
    """Mock `_quality._proved_decision` with *running_targets* as running test units."""
    rec = _steps.StepRecord(
        step="fake",
        phase="test",
        run=lambda _ctx: None,
        scope=_steps.PACKAGE,
    )
    decision = workshop_proved.UnitDecision(
        proved=proved_units,
        running=tuple((rec, tgt, "changed") for tgt in running_targets),
    )
    plat = workshop_proved.Platform(os="Linux", image="img", python="3.14.0")
    monkeypatch.setattr(
        "livery.workshop._quality._candidate_units",
        lambda ctx: [(rec, p.path) for p in packages],
    )
    monkeypatch.setattr(
        "livery.workshop._quality._proved_decision",
        lambda *a, **kw: (_quality._context(), decision, plat),
    )


# --- the coverage store decides which skipped suites run anyway ---------------


def _measured(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, ...]]:
    """Stand in for the run-a-phase seam: each run's units, by path."""
    ran: list[tuple[str, ...]] = []

    def _run_phase(phase: str, packages: tuple[Package, ...]) -> None:
        assert phase == "test"
        ran.append(tuple(package.path for package in packages))

    monkeypatch.setattr("livery.workshop.run_phase_over", _run_phase)
    return ran


def test_a_leg_skips_a_suite_on_a_current_row_and_never_on_a_kept_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # A matching kept row at the unit's current closure satisfies _missing_states
    # via Record.at so concurrent promotions do not force a second pytest pass,
    # whereas a kept row at a different closure still misses and runs the suite.
    root = _root(tmp_path, "affected-legs = true\n")
    x, y = _member(root, "x"), _member(root, "y")
    monkeypatch.setattr(coverage_record, "closure_id", lambda git, ps, p: "k" * 64)
    matching_unit = coverage_record.Unit("packages/y", "k" * 64, "5", "a" * 40, ())
    matching_kept = coverage_record.Kept(
        coverage_record.kept_name(
            "packages/y", "k" * 64, datetime(2026, 10, 1, 2, 5, tzinfo=UTC)
        ),
        matching_unit,
    )
    monkeypatch.setattr(
        coverage_record,
        "recorded",
        lambda root, *, leg, base="main": coverage_record.Record(
            {}, kept=(matching_kept,)
        ),
    )
    assert coverage_leg.with_unstored_suites(
        root, _run("pull_request", "main"), (x, y), (x,)
    ) == (x,)

    stale_unit = coverage_record.Unit("packages/y", "m" * 64, "5", "a" * 40, ())
    stale_kept = coverage_record.Kept(
        coverage_record.kept_name(
            "packages/y", "m" * 64, datetime(2026, 10, 1, 2, 5, tzinfo=UTC)
        ),
        stale_unit,
    )
    monkeypatch.setattr(
        coverage_record,
        "recorded",
        lambda root, *, leg, base="main": coverage_record.Record(
            {}, kept=(stale_kept,)
        ),
    )
    widened = coverage_leg.with_unstored_suites(
        root, _run("pull_request", "main"), (x, y), (x,)
    )
    assert widened == (x, y)
    assert (
        "coverage store: packages/y runs, nothing to reuse (on this leg main's"
        " record holds no measurement of it)" in capsys.readouterr().out
    )


def test_a_leg_without_a_label_or_an_identity_runs_every_suite(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root = _root(tmp_path, "affected-legs = true\n")
    x, y = _member(root, "x"), _member(root, "y")
    z = _member(root, "z", suite=False)
    monkeypatch.setattr(coverage_record, "closure_id", lambda git, ps, p: "k" * 64)
    widened = coverage_leg.with_unstored_suites(
        root, _run("pull_request", "main", ""), (x, y, z), (x,)
    )
    assert widened == (x, y)  # z has no suite to run
    assert (
        "packages/y runs, nothing to reuse (this leg has no label)"
        in capsys.readouterr().out
    )
    monkeypatch.setattr(
        coverage_record,
        "recorded",
        lambda root, *, leg, base="main": coverage_record.Record({}),
    )

    def _no_identity(root: object, ps: object, p: object) -> str:
        raise git.GitError("HEAD:packages/y is not in HEAD")

    monkeypatch.setattr(coverage_record, "closure_id", _no_identity)
    widened = coverage_leg.with_unstored_suites(
        root, _run("pull_request", "main"), (x, y, z), (x,)
    )
    assert widened == (x, y)
    assert "its closure has no identity" in capsys.readouterr().out


def test_a_suite_the_store_holds_stays_skipped_and_a_miss_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root = _root(tmp_path, "affected-legs = true\n")
    x, y, z = _member(root, "x"), _member(root, "y"), _member(root, "z")
    monkeypatch.setattr("livery.workshop._quality.workspace_root", lambda: root)
    monkeypatch.setattr("livery.workshop._quality._packages", lambda: (x, y, z))
    monkeypatch.setattr(
        "livery.workshop._ci_context.run_context",
        lambda environ=None: _run("pull_request", "main"),
    )
    _mock_proved_decision(monkeypatch, root, (x, y, z), ("packages/x",))
    monkeypatch.setattr(coverage_record, "closure_id", lambda git, ps, p: "k" * 64)
    # The record holds y at the current closure and z at another: one
    # read decides both, and only z runs.
    held = {
        "packages/y": coverage_record.Unit("packages/y", "k" * 64, "5", "a" * 40, ()),
        "packages/z": coverage_record.Unit("packages/z", "j" * 64, "4", "a" * 40, ()),
    }
    reads: list[tuple[str, str]] = []

    def _recorded(
        root: Path, *, leg: str, base: str = "main"
    ) -> coverage_record.Record:
        reads.append((leg, base))
        return coverage_record.Record(held)

    monkeypatch.setattr(coverage_record, "recorded", _recorded)
    walked_skip: list[frozenset[str]] = []
    monkeypatch.setattr(
        "livery.workshop._quality.walk",
        lambda ctx, *, skip_units=frozenset(), **_rest: walked_skip.append(
            frozenset(skip_units)
        ),
    )
    # The gate judges what the proved decision says to run and reads no coverage record.
    _quality.check()
    out = capsys.readouterr().out
    assert walked_skip == [frozenset({"test.fake@packages/y"})]
    assert reads == []
    assert "running 1 unit(s)" in out
    marker = leg_scope(root)
    assert marker == LegScope("affected", ("packages/x",), "check-a")
    # The coverage leg then measures the suite no record can supply.
    ran = _measured(monkeypatch)
    measured = coverage_leg.top_up(root, (x, y, z), marker)
    out = capsys.readouterr().out
    assert ran == [("packages/z",)]
    assert reads == [("check-a", "main")]  # no branch on this run: main's alone
    assert (
        "coverage store: packages/z runs, nothing to reuse (on this leg main's"
        " record holds it at closure jjjjjjjjjjjj, not kkkkkkkkkkkk)" in out
    )
    assert "packages/y runs" not in out
    assert "measuring: packages/z run for their lines alone\n" in out
    assert measured == LegScope("affected", ("packages/x", "packages/z"), "check-a")
    # An unreadable record runs every skipped suite and names the reason.
    monkeypatch.setattr(
        coverage_record,
        "recorded",
        lambda root, *, leg, base="main": coverage_record.Record(
            {}, failed=True, reason="down"
        ),
    )
    widened = coverage_leg.with_unstored_suites(
        root, _run("pull_request", "main"), (x, y, z), (x,)
    )
    out = capsys.readouterr().out
    assert widened == (x, y, z)
    assert (
        "coverage store: packages/y runs, nothing to reuse (on this leg main's"
        " record could not be read (down))" in out
    )
    assert "packages/z runs, nothing to reuse (on this leg main's record" in out
    # A pull request's leg asks its own branch's record before main's, and
    # a unit either holds at its closure is skipped.
    reads.clear()
    own = _run("pull_request", "main")
    own = RunContext(
        own.forge,
        own.run_id,
        own.event,
        own.ref,
        own.head_sha,
        own.base_ref,
        leg=own.leg,
        head_ref="feat/x",
    )
    by_base = {
        "feat/x": coverage_record.Record(
            {
                "packages/y": coverage_record.Unit(
                    "packages/y", "k" * 64, "9", "a" * 40, ()
                )
            }
        ),
        "main": coverage_record.Record(
            {
                "packages/z": coverage_record.Unit(
                    "packages/z", "k" * 64, "5", "a" * 40, ()
                )
            }
        ),
    }

    def _by_base(root: Path, *, leg: str, base: str = "main") -> coverage_record.Record:
        reads.append((leg, base))
        return by_base[base]

    monkeypatch.setattr(coverage_record, "recorded", _by_base)
    assert coverage_leg.with_unstored_suites(root, own, (x, y, z), (x,)) == (x,)
    assert reads == [("check-a", "feat/x"), ("check-a", "main")]
    assert "runs, nothing to reuse" not in capsys.readouterr().out


# --- the workspace's own tests, a unit of the engine ---------------------------


def test_a_workspace_tests_change_narrows_to_that_unit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    python_steps: object,
) -> None:
    from livery.workshop._packages import workspace_suite

    # The root lists python, so a test step naming python runs its own
    # tests, which hold the root's set.
    root = _root(tmp_path, "affected-legs = true\n", '["python"]')
    x, y = _member(root, "x"), _member(root, "y")
    (root / "tests").mkdir()
    unit = workspace_suite(root)
    assert unit is not None
    monkeypatch.setattr("livery.workshop._quality.workspace_root", lambda: root)
    monkeypatch.setattr("livery.workshop._quality._packages", lambda: (x, y))
    monkeypatch.setattr(
        "livery.workshop._ci_context.run_context",
        lambda environ=None: _run("pull_request", "main"),
    )
    _mock_proved_decision(monkeypatch, root, (x, y, unit), ("tests",))
    monkeypatch.setattr(
        "livery.workshop._proved.proved_unit_keys",
        lambda root, ps, ts, **_kw: dict.fromkeys(ts, ""),
    )
    monkeypatch.setattr(coverage_record, "closure_id", lambda git, ps, p: "k" * 64)
    held = {
        path: coverage_record.Unit(path, "k" * 64, "5", "a" * 40, ())
        for path in ("packages/x", "packages/y")
    }
    monkeypatch.setattr(
        coverage_record,
        "recorded",
        lambda root, *, leg, base="main": coverage_record.Record(held),
    )
    walked: list[frozenset[str]] = []
    monkeypatch.setattr(
        "livery.workshop._quality.walk",
        lambda ctx, *, skip_units=frozenset(), **_rest: walked.append(
            frozenset(skip_units)
        ),
    )
    _quality.check()
    assert len(walked) == 1
    assert leg_scope(root) == LegScope("affected", ("tests",), "check-a")
    # A suite the records cannot supply runs in the coverage leg, beside
    # the unit, which stays in the scope its file names.
    del held["packages/y"]
    walked.clear()
    _quality.check()
    assert len(walked) == 1
    ran = _measured(monkeypatch)
    measured = coverage_leg.top_up(root, (x, y), leg_scope(root))
    assert ran == [("packages/y",)]
    assert measured.packages == ("packages/y", "tests")
    assert (
        "coverage store: packages/y runs, nothing to reuse" in capsys.readouterr().out
    )


# --- a proved tree measures what main's record cannot supply ------------------


def _proved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[Path, tuple[Package, ...], list[tuple[str, ...]]]:
    """A root whose tree a check leg proved, two members in it; the runs measured.

    The root lists python, and its own tests hold the root's set.
    """
    root = _root(tmp_path, "affected-legs = true\n", '["python"]')
    x, y = _member(root, "x"), _member(root, "y")
    (root / "tests").mkdir()
    monkeypatch.setattr("livery.workshop._quality.workspace_root", lambda: root)
    monkeypatch.setattr("livery.workshop._quality._packages", lambda: (x, y))
    monkeypatch.setattr(
        "livery.workshop._ci_context.run_context",
        lambda environ=None: _run("push", "", "check-a"),
    )
    _mock_proved_decision(monkeypatch, root, (x, y), ())
    monkeypatch.setattr(
        _scope, "verified_branch", lambda root: _scope.VerifiedBranch("feat/x")
    )
    monkeypatch.setattr(
        "livery.workshop._proved.proved_unit_keys",
        lambda root, ps, ts, **_kw: dict.fromkeys(ts, ""),
    )
    monkeypatch.setattr(coverage_record, "closure_id", lambda git, ps, p: "k" * 64)
    return root, (x, y), _measured(monkeypatch)


def test_a_proved_tree_with_no_test_step_listed_measures_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A suite no listed step runs has no record to miss.
    root, packages, ran = _proved(tmp_path, monkeypatch)
    monkeypatch.setattr(
        coverage_record,
        "recorded",
        lambda root, *, leg, base="main": coverage_record.Record({}),
    )
    _quality.check()
    marker = leg_scope(root)
    assert marker.scope == "verified"
    assert coverage_leg.top_up(root, packages, marker) == marker
    assert ran == []


def test_a_proved_tree_measures_the_units_the_record_cannot_supply(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    python_steps: object,
) -> None:
    root, packages, ran = _proved(tmp_path, monkeypatch)
    # Every unit recorded at its closure: the leg runs nothing.
    every = {
        path: coverage_record.Unit(path, "k" * 64, "5", "a" * 40, ())
        for path in ("packages/x", "packages/y", "tests")
    }
    reads: list[tuple[str, str]] = []

    def _every(root: Path, *, leg: str, base: str = "main") -> coverage_record.Record:
        reads.append((leg, base))
        return coverage_record.Record(every)

    monkeypatch.setattr(coverage_record, "recorded", _every)
    _quality.check()
    marker = leg_scope(root)
    assert marker.scope == "verified"
    assert coverage_leg.top_up(root, packages, marker) == marker
    assert ran == []
    # The branch the verified row names is asked first, then main.
    assert reads == [("check-a", "feat/x"), ("check-a", "main")]
    # y and the workspace tests moved: the leg runs their tests alone,
    # measured, and its file names the measured scope.
    moved = dict(every)
    moved["packages/y"] = coverage_record.Unit(
        "packages/y", "j" * 64, "4", "a" * 40, ()
    )
    del moved["tests"]
    monkeypatch.setattr(
        coverage_record,
        "recorded",
        lambda root, *, leg, base="main": coverage_record.Record(moved),
    )
    _quality.check()
    assert leg_scope(root).scope == "verified"
    measured = coverage_leg.top_up(root, packages, leg_scope(root))
    out = capsys.readouterr().out
    assert ran == [("packages/y", "tests")]
    assert "measuring: packages/y, tests run for their lines alone" in out
    assert measured == LegScope("measured", ("packages/y", "tests"), "check-a")


def test_a_proved_tree_whose_verified_row_is_unread_asks_mains_record_alone(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    python_steps: object,
) -> None:
    root, packages, ran = _proved(tmp_path, monkeypatch)
    every = {
        path: coverage_record.Unit(path, "k" * 64, "5", "a" * 40, ())
        for path in ("packages/x", "packages/y", "tests")
    }
    reads: list[tuple[str, str]] = []

    def _every(root: Path, *, leg: str, base: str = "main") -> coverage_record.Record:
        reads.append((leg, base))
        return coverage_record.Record(every)

    monkeypatch.setattr(coverage_record, "recorded", _every)
    _quality.check()
    marker = leg_scope(root)
    assert marker.scope == "verified"
    # The row naming the branch whose run proved the tree cannot be read
    # once the gate has run: the leg reads main's record, and says why.
    monkeypatch.setattr(
        _scope,
        "verified_branch",
        lambda root: _scope.VerifiedBranch("", "the store is unreachable"),
    )
    assert coverage_leg.top_up(root, packages, marker) == marker
    assert reads == [("check-a", "main")]
    assert ran == []
    assert (
        "  coverage store: the verified row is unread (the store is unreachable);"
        " main's record alone\n"
    ) in capsys.readouterr().out


def test_a_leg_outside_ci_or_after_a_full_gate_measures_nothing_more(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _root(tmp_path, "affected-legs = true\n", '["python"]')
    x = _member(root, "x")
    ran = _measured(monkeypatch)

    def _never(root: Path, *, leg: str, base: str = "main") -> coverage_record.Record:
        raise AssertionError("no record is asked")

    monkeypatch.setattr(coverage_record, "recorded", _never)
    # A machine's run has no record to read, whatever its gate narrowed.
    narrowed = LegScope("affected", ("packages/x",), "check-a")
    monkeypatch.setattr(
        "livery.workshop._ci_context.run_context", lambda environ=None: None
    )
    assert coverage_leg.top_up(root, (x,), narrowed) == narrowed
    # A full gate on a check leg already ran every suite.
    monkeypatch.setattr(
        "livery.workshop._ci_context.run_context",
        lambda environ=None: _run("push", ""),
    )
    full = LegScope("full", leg="check-a")
    assert coverage_leg.top_up(root, (x,), full) == full
    assert ran == []


# --- what a leg brings from the store ------------------------------------------


def _snapshots(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, ...]]:
    """Stand in for the store's snapshot: the prefixes each block brings."""
    brought: list[tuple[str, ...]] = []

    def _snapshot(
        store: git.StateStore, *, fetch: Iterable[str] = (), publish: bool = False
    ) -> contextlib.AbstractContextManager[None]:
        brought.append(tuple(fetch))
        return contextlib.nullcontext()

    monkeypatch.setattr("livery.git.remote_snapshot", _snapshot)
    return brought


def test_a_proved_leg_brings_the_proving_branch_s_record_and_main_s(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, python_steps: object
) -> None:
    # Main's run names no head branch, so the leg brings the proving
    # branch's record beside main's in one fetch and reads both.
    root, packages, ran = _proved(tmp_path, monkeypatch)
    every = {
        path: coverage_record.Unit(path, "k" * 64, "5", "a" * 40, ())
        for path in ("packages/x", "packages/y", "tests")
    }
    reads: list[tuple[str, str]] = []

    def _every(root: Path, *, leg: str, base: str = "main") -> coverage_record.Record:
        reads.append((leg, base))
        return coverage_record.Record(every)

    monkeypatch.setattr(coverage_record, "recorded", _every)
    _quality.check()
    marker = leg_scope(root)
    assert marker.scope == "verified"
    # The gate's own read of the verified row is over; the leg's block
    # is the one captured.
    brought = _snapshots(monkeypatch)
    assert coverage_leg.top_up(root, packages, marker) == marker
    assert ran == []
    assert brought == [
        (
            git.NAMESPACE + "proved-parts/coverage/feat-x/check-a",
            git.NAMESPACE + "proved-parts/coverage/main/check-a",
        )
    ]
    assert reads == [("check-a", "feat/x"), ("check-a", "main")]


def test_a_pull_request_leg_brings_its_branch_s_record_and_main_s_and_no_other(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _root(tmp_path, "affected-legs = true\n")
    x, y = _member(root, "x"), _member(root, "y")
    own = _run("pull_request", "main")
    run = RunContext(
        own.forge,
        own.run_id,
        own.event,
        own.ref,
        own.head_sha,
        own.base_ref,
        leg=own.leg,
        head_ref="feat/x",
    )
    monkeypatch.setattr(
        "livery.workshop._ci_context.run_context", lambda environ=None: run
    )
    monkeypatch.setattr(coverage_record, "closure_id", lambda git, ps, p: "k" * 64)
    held = {
        "packages/y": coverage_record.Unit("packages/y", "k" * 64, "5", "a" * 40, ())
    }
    monkeypatch.setattr(
        coverage_record,
        "recorded",
        lambda root, *, leg, base="main": coverage_record.Record(held),
    )
    brought = _snapshots(monkeypatch)
    marker = LegScope("affected", ("packages/x",), "check-a", "b" * 40)
    assert coverage_leg.top_up(root, (x, y), marker) == marker
    assert brought == [
        (
            git.NAMESPACE + "proved-parts/coverage/feat-x/check-a",
            git.NAMESPACE + "proved-parts/coverage/main/check-a",
        )
    ]
