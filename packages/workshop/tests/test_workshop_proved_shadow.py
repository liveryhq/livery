"""Shadow comparison for the proved record (Phase B3): refusals first."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from livery import git
from livery.footman import Failed
from livery.git.testing import seeded
from livery.workshop import _proved, _store_tasks
from livery.workshop._ci_context import RunContext
from livery.workshop._footprint import file_digest
from livery.workshop._packages import discover_packages
from livery.workshop._phases import PhaseContext
from livery.workshop._steps import PACKAGE, StepRecord

_ENV = {
    "GIT_AUTHOR_NAME": "Test",
    "GIT_AUTHOR_EMAIL": "test@example.com",
    "GIT_COMMITTER_NAME": "Test",
    "GIT_COMMITTER_EMAIL": "test@example.com",
}


def _git(cwd: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", *args],
        cwd=cwd,
        env=_ENV,
        capture_output=True,
        text=True,
        check=True,
    )
    return result.stdout.strip()


def _build_bare_and_clone(base: Path) -> None:
    bare = base / "origin.git"
    bare.mkdir()
    _git(bare, "init", "--bare", "-q", "-b", "main")
    clone = base / "clone"
    _git(base, "clone", "-q", str(bare), str(clone))
    (clone / "workshop.toml").write_text("[workspace]\n")
    _git(clone, "add", "workshop.toml")
    _git(clone, "commit", "-q", "-m", "seed")
    _git(clone, "push", "-q", "-u", "origin", "main")


def _bare_and_clone(tmp_path: Path) -> tuple[Path, Path]:
    seeded(_build_bare_and_clone, tmp_path)
    bare = tmp_path / "origin.git"
    clone = tmp_path / "clone"
    return bare, clone


def _ci_store(root: Path) -> git.StateStore:
    return git.StateStore(
        root,
        in_ci=True,
        identity=("tester", "tester@example.invalid"),
        snapshot_variable="WORKSHOP_SNAPSHOT",
    )


def _desk_store(root: Path) -> git.StateStore:
    return git.StateStore(
        root,
        in_ci=False,
        identity=("tester", "tester@example.invalid"),
        snapshot_variable="WORKSHOP_SNAPSHOT",
    )


def _platform(
    os_name: str = "ubuntu-latest",
    image: str = "ubuntu24:20261201.1",
    py: str = "3.14.6",
) -> _proved.Platform:
    return _proved.Platform(os=os_name, image=image, python=py)


def _obs(
    step: str,
    target: str,
    verdict: str,
    *,
    fingerprint: str = "a" * 64,
    platform: _proved.Platform | None = None,
    run: str = "5001",
    branch: str = "main",
    when: str = "2026-12-03T12:00:00.000000+00:00",
) -> _proved.Observation:
    return _proved.Observation(
        step=step,
        target=target,
        verdict=verdict,
        fingerprint=fingerprint,
        platform=platform or _platform(),
        run=run,
        sha="1" * 40,
        branch=branch,
        attempt="1",
        trigger="gate",
        when=when,
    )


# --- Refusals and fallbacks first --------------------------------------------


def test_store_show_differences_refuses_wrong_series_and_conflicting_flags(
    tmp_path: Path,
) -> None:
    """--differences belongs to proved alone and refuses key/row/run combinations."""
    _, clone = _bare_and_clone(tmp_path)

    with pytest.raises(Failed, match="--differences applies only to the proved family"):
        _store_tasks.show_flow(clone, "metrics", differences=True)

    with pytest.raises(Failed, match="cannot combine --differences"):
        _store_tasks.show_flow(clone, "proved", differences=True, key="main,ubuntu")
    with pytest.raises(Failed, match="cannot combine --differences"):
        _store_tasks.show_flow(clone, "proved", differences=True, row="some-row")
    with pytest.raises(Failed, match="cannot combine --differences"):
        _store_tasks.show_flow(clone, "proved", differences=True, run="5001")


def test_flaky_non_green_and_mismatched_platform_units_are_never_proved() -> None:
    """Fallbacks: absent, platform mismatch, changed fp, flaky, or non-green refuse."""
    ci_plat = _platform("ubuntu-latest", "ubuntu24:20261201.1", "3.14.6")
    fp = "f" * 64

    # 1. Missing row.
    assert _proved.is_proved_unit(None, fp, ci_plat, exact_image=True) == (
        False,
        "no row",
    )
    assert _proved.is_proved_from_rows((), fp, ci_plat, exact_image=True) == (
        False,
        "no row",
    )

    def _row(
        *,
        verdict: str = "green",
        counts: dict[str, int] | None = None,
        plat: _proved.Platform = ci_plat,
        entry_fp: str = fp,
        when: str = "2026-12-03T12:00:00+00:00",
    ) -> _proved.UnitRow:
        actual_counts = counts or {
            v: (1 if v == verdict else 0) for v in _proved.VERDICTS
        }
        return _proved.UnitRow(
            unit="lint.ruff@packages/one",
            step="lint.ruff",
            target="packages/one",
            platform=plat,
            entries=(
                _proved.ReadSetEntry(
                    fingerprint=entry_fp,
                    verdict=verdict,
                    counts=actual_counts,
                    when=when,
                ),
            ),
        )

    # 2. Platform mismatches.
    other_image = _platform("ubuntu-latest", "ubuntu24:20261202.1", "3.14.6")
    assert _proved.is_proved_unit(
        _row(plat=other_image), fp, ci_plat, exact_image=True
    ) == (False, "platform differs")
    # Desk matches OS family + Python major.minor across image versions.
    desk_linux = _platform("linux", "6.8.0", "3.14.1")
    assert _proved.is_proved_unit(
        _row(plat=other_image), fp, desk_linux, exact_image=False
    ) == (True, "proved")
    # Different Python minor or different OS family never matches on desk either.
    desk_py313 = _platform("linux", "6.8.0", "3.13.9")
    assert _proved.is_proved_unit(
        _row(plat=other_image), fp, desk_py313, exact_image=False
    ) == (False, "platform differs")
    desk_macos = _platform("darwin", "24.0.0", "3.14.6")
    assert _proved.is_proved_unit(
        _row(plat=other_image), fp, desk_macos, exact_image=False
    ) == (False, "platform differs")
    # Windows OS family normalization.
    assert _platform("windows-latest", "win22", "3.14.6").os_family == "windows"
    assert _platform("win32", "10", "3.14.6").os_family == "windows"
    assert _platform("freebsd", "14", "3.14").os_family == "freebsd"
    assert _platform("linux", "6", "3").python_minor == "3"

    # 3. Fingerprint mismatch.
    assert _proved.is_proved_unit(
        _row(entry_fp="0" * 64), fp, ci_plat, exact_image=True
    ) == (
        False,
        "fingerprint changed",
    )

    # 4. Flaky unit (both green and red on one row).
    flaky_row = _row(
        verdict="green",
        counts={"green": 1, "red": 1, "skipped": 0, "unfinished": 0},
    )
    assert _proved.is_proved_unit(flaky_row, fp, ci_plat, exact_image=True) == (
        False,
        "flaky",
    )

    # 5. Cross-ref flaky: green on main + red on branch for the same fingerprint!
    green_main = _row(verdict="green", when="2026-12-03T11:00:00+00:00")
    red_branch = _row(verdict="red", when="2026-12-03T12:00:00+00:00")
    assert _proved.is_proved_from_rows(
        (green_main, red_branch), fp, ci_plat, exact_image=True
    ) == (False, "flaky")

    # 6. Non-green verdicts never prove a unit.
    for verdict in ("skipped", "red", "unfinished"):
        assert _proved.is_proved_unit(
            _row(verdict=verdict), fp, ci_plat, exact_image=True
        ) == (False, f"verdict is {verdict}")
        assert _proved.is_proved_from_rows(
            (_row(verdict=verdict),), fp, ci_plat, exact_image=True
        ) == (False, f"verdict is {verdict}")

    # 7. Clean non-flaky green proves the unit.
    assert _proved.is_proved_unit(
        _row(verdict="green"), fp, ci_plat, exact_image=True
    ) == (
        True,
        "proved",
    )
    assert _proved.is_proved_from_rows(
        (_row(verdict="green"),), fp, ci_plat, exact_image=True
    ) == (True, "proved")


# --- Shadow evaluation, storage, and store.show proved --differences ---------


def test_shadow_evaluation_recording_and_store_show_differences(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Shadow diffs record on proved/differences and surface via store.show."""
    _, clone = _bare_and_clone(tmp_path)
    pkg = clone / "packages" / "one"
    (pkg / "src" / "one").mkdir(parents=True)
    (pkg / "src" / "one" / "mod.py").write_text("x = 1\n")
    (pkg / "workshop.toml").write_text('name = "acme-one"\n')
    _git(clone, "add", ".")
    _git(clone, "commit", "-q", "-m", "add pkg")

    store = _ci_store(clone)
    monkeypatch.setattr("livery.workshop._ci_context.state_store", lambda root: store)

    # Before any shadow run is recorded: clear empty message.
    empty_lines = _store_tasks.show_flow(clone, "proved", differences=True)
    assert empty_lines == ["  proved: no shadow runs recorded yet"]
    assert (
        json.loads(
            _store_tasks.show_flow(clone, "proved", differences=True, as_json=True)[0]
        )
        == []
    )

    packages = discover_packages(clone)
    ctx = PhaseContext(root=clone, packages=packages)
    s_lint = StepRecord("fake", "lint", lambda c: None, scope=PACKAGE)
    s_test = StepRecord("fake", "test", lambda c: None, scope=PACKAGE)
    candidates = [(s_lint, "packages/one"), (s_test, "packages/one")]

    plat = _platform()
    fp_lint = _proved.step_fingerprint(s_lint, ctx, "packages/one")
    fp_test = _proved.step_fingerprint(s_test, ctx, "packages/one")

    # Write green row for lint.fake only; test.fake has no row.
    assert (
        _proved.write_observations(
            clone,
            [
                _obs(
                    "lint.fake",
                    "packages/one",
                    "green",
                    fingerprint=fp_lint,
                    platform=plat,
                )
            ],
            base="main",
            leg="check-ubuntu-latest-3-14",
            store=store,
        )
        == ""
    )

    # Case 1: today agrees with proved (lint skipped, test runs).
    run1 = RunContext(
        "github",
        "7001",
        "pull_request",
        "refs/pull/9/merge",
        head_sha="a" * 40,
        head_ref="feat/clean",
        leg="check-ubuntu-latest-3.14",
        attempt="1",
    )
    rows_by_unit, why = _proved.lookup_proved_rows(
        clone, run=run1, platform=plat, store=store
    )
    assert why == ""
    report_agree = _proved.evaluate_shadow(
        ctx,
        today_running=frozenset({"test.fake@packages/one"}),
        candidate_units=candidates,
        rows_by_unit=rows_by_unit,
        platform=plat,
        exact_image=True,
    )
    assert report_agree.differences == ()
    assert report_agree.would_skip == 1
    assert report_agree.today_skip == 1
    assert (
        "agrees with today (2 unit(s), 1 would skip)" in report_agree.format_lines()[0]
    )
    assert (
        _proved.write_shadow_report(
            clone,
            report_agree,
            run=run1,
            leg="check-ubuntu-latest-3-14",
            trigger="gate",
            platform=plat,
            store=store,
        )
        == ""
    )
    agree_lines = _store_tasks.show_flow(clone, "proved", differences=True)
    assert agree_lines == ["  proved: 0 differences across 1 run(s)"]

    # Case 2: today runs both while proved would skip lint.fake.
    report_diff = _proved.evaluate_shadow(
        ctx,
        today_running=frozenset({"lint.fake@packages/one", "test.fake@packages/one"}),
        candidate_units=candidates,
        rows_by_unit=rows_by_unit,
        platform=plat,
        exact_image=True,
    )
    assert len(report_diff.differences) == 1
    diff = report_diff.differences[0]
    assert diff == _proved.ShadowDiff(
        unit="lint.fake@packages/one",
        today="run",
        proved="skip",
        reason="proved",
    )
    assert _proved.ShadowDiff.from_dict(diff.to_dict()) == diff
    formatted = report_diff.format_lines()
    assert "1 difference(s) across 2 unit(s)" in formatted[0]
    assert "lint.fake@packages/one: today=run, proved=skip (proved)" in formatted[1]

    run2 = RunContext(
        "github",
        "7002",
        "pull_request",
        "refs/pull/10/merge",
        head_sha="b" * 40,
        head_ref="feat/diff",
        leg="check-ubuntu-latest-3.14",
        attempt="1",
    )
    assert (
        _proved.write_shadow_report(
            clone,
            report_diff,
            run=run2,
            leg="check-ubuntu-latest-3-14",
            trigger="gate",
            platform=plat,
            store=store,
        )
        == ""
    )

    shown = _store_tasks.show_flow(clone, "proved", differences=True)
    assert any(
        "1 run(s) with differences (of 2 shadow run(s))" in line for line in shown
    )
    assert any(
        "lint.fake@packages/one: today=run, proved=skip (proved)" in line
        for line in shown
    )

    shown_json = json.loads(
        _store_tasks.show_flow(
            clone, "proved", differences=True, limit=1, as_json=True
        )[0]
    )
    assert len(shown_json) == 1
    assert shown_json[0]["run"] == "7002"
    assert shown_json[0]["differences"][0]["unit"] == "lint.fake@packages/one"

    # Also check truncation formatting when differences exceed max_items.
    many = _proved.ShadowReport(
        checked=3,
        would_skip=3,
        today_skip=0,
        differences=(
            _proved.ShadowDiff("a@.", "run", "skip", "proved"),
            _proved.ShadowDiff("b@.", "run", "skip", "proved"),
            _proved.ShadowDiff("c@.", "run", "skip", "proved"),
        ),
    )
    trunc = many.format_lines(max_items=2)
    assert trunc[-1] == "    ... and 1 more"

    # Also verify fp_test differs when file content changes.
    (pkg / "src" / "one" / "mod.py").write_text("x = 2\n")
    assert _proved.step_fingerprint(s_test, ctx, "packages/one") != fp_test


def test_ci_lookup_combines_branch_and_main_and_desk_reads_offline_mirror(
    tmp_path: Path,
) -> None:
    """CI checks branch+main refs; desk reads local + mirrored proved/main/* offline."""
    _, clone = _bare_and_clone(tmp_path)
    store = _ci_store(clone)
    ci_plat = _platform("ubuntu-latest", "ubuntu24:20261201.1", "3.14.6")

    # Main proves unit A; feature branch proves unit B.
    assert (
        _proved.write_observations(
            clone,
            [
                _obs(
                    "lint.a",
                    "packages/one",
                    "green",
                    fingerprint="a" * 64,
                    platform=ci_plat,
                )
            ],
            base="main",
            leg="check-ubuntu-latest-3-14",
            store=store,
        )
        == ""
    )
    assert (
        _proved.write_observations(
            clone,
            [
                _obs(
                    "lint.b",
                    "packages/one",
                    "green",
                    fingerprint="b" * 64,
                    platform=ci_plat,
                )
            ],
            base="feat-x",
            leg="check-ubuntu-latest-3-14",
            store=store,
        )
        == ""
    )

    pr_run = RunContext(
        "github",
        "8001",
        "pull_request",
        "refs/pull/5/merge",
        head_ref="feat/x",
        leg="check-ubuntu-latest-3.14",
    )
    ci_rows, why = _proved.lookup_proved_rows(
        clone, run=pr_run, platform=ci_plat, store=store
    )
    assert why == ""
    assert "lint.a@packages/one" in ci_rows
    assert "lint.b@packages/one" in ci_rows

    # Desk: mirror proved/main/* via fetch_store, write local proved-local row
    # for unit C, then read offline inside fetched_snapshot (no feature branch).
    desk_store = _desk_store(clone)
    desk_plat = _platform("linux", "6.8.0", "3.14.1")
    assert (
        _proved.write_observations(
            clone,
            [
                _obs(
                    "lint.c",
                    "packages/one",
                    "green",
                    fingerprint="c" * 64,
                    platform=desk_plat,
                )
            ],
            local=True,
            store=desk_store,
        )
        == ""
    )
    fetched = git.fetch_store(
        desk_store, series=("verified",), prefixes=(_proved.MAIN_PREFIX,)
    )
    assert fetched.why == ""
    with git.fetched_snapshot(desk_store):
        desk_rows, desk_why = _proved.lookup_proved_rows(
            clone, run=None, platform=desk_plat, store=desk_store
        )
    assert desk_why == ""
    assert "lint.a@packages/one" in desk_rows
    assert "lint.c@packages/one" in desk_rows
    assert "lint.b@packages/one" not in desk_rows
    assert _proved.is_proved_from_rows(
        desk_rows["lint.a@packages/one"], "a" * 64, desk_plat, exact_image=False
    ) == (True, "proved")


def test_later_skipped_observation_preserves_existing_green_or_red_proof(
    tmp_path: Path,
) -> None:
    """A later skipped run never downgrades an existing green or red proof."""
    _, clone = _bare_and_clone(tmp_path)
    store = _ci_store(clone)
    plat = _platform()
    fp_green = "1" * 64
    fp_red = "2" * 64
    fp_skip = "3" * 64

    # First run: green on drift.check, red on lint.ruff, skipped on lint.doclinks.
    assert (
        _proved.write_observations(
            clone,
            [
                _obs(
                    "drift.check",
                    ".",
                    "green",
                    fingerprint=fp_green,
                    platform=plat,
                    run="9001",
                    when="2026-12-03T16:00:00.000000+00:00",
                ),
                _obs(
                    "lint.ruff",
                    "packages/one",
                    "red",
                    fingerprint=fp_red,
                    platform=plat,
                    run="9001",
                    when="2026-12-03T16:00:00.000000+00:00",
                ),
                _obs(
                    "lint.doclinks",
                    ".",
                    "skipped",
                    fingerprint=fp_skip,
                    platform=plat,
                    run="9001",
                    when="2026-12-03T16:00:00.000000+00:00",
                ),
            ],
            base="main",
            leg="check-ubuntu-latest-3-14",
            store=store,
        )
        == ""
    )

    # Second run: all three skipped on the exact same fingerprints.
    assert (
        _proved.write_observations(
            clone,
            [
                _obs(
                    "drift.check",
                    ".",
                    "skipped",
                    fingerprint=fp_green,
                    platform=plat,
                    run="9002",
                    when="2026-12-03T17:00:00.000000+00:00",
                ),
                _obs(
                    "lint.ruff",
                    "packages/one",
                    "skipped",
                    fingerprint=fp_red,
                    platform=plat,
                    run="9002",
                    when="2026-12-03T17:00:00.000000+00:00",
                ),
                _obs(
                    "lint.doclinks",
                    ".",
                    "skipped",
                    fingerprint=fp_skip,
                    platform=plat,
                    run="9002",
                    when="2026-12-03T17:00:00.000000+00:00",
                ),
            ],
            base="main",
            leg="check-ubuntu-latest-3-14",
            store=store,
        )
        == ""
    )

    rows, why = _proved.read_unit_rows(
        clone, base="main", leg="check-ubuntu-latest-3-14", store=store
    )
    assert why == ""
    by_unit = {row.unit: row for row in rows}

    # Green proof survives subsequent skipped observation.
    drift = by_unit["drift.check@."]
    assert drift.entries[0].verdict == "green"
    assert drift.entries[0].counts == {
        "green": 1,
        "red": 0,
        "skipped": 1,
        "unfinished": 0,
    }
    assert _proved.is_proved_unit(drift, fp_green, plat, exact_image=True) == (
        True,
        "proved",
    )

    # Red verdict stays red, never hidden by skipped.
    ruff = by_unit["lint.ruff@packages/one"]
    assert ruff.entries[0].verdict == "red"
    assert _proved.is_proved_unit(ruff, fp_red, plat, exact_image=True) == (
        False,
        "verdict is red",
    )

    # Skipped-only unit stays unproved.
    docs = by_unit["lint.doclinks@."]
    assert _proved.is_proved_unit(docs, fp_skip, plat, exact_image=True) == (
        False,
        "verdict is skipped",
    )


def test_rotating_runner_images_coexist_on_one_unit_row(tmp_path: Path) -> None:
    """Two runner images active during a rollout both stay proved on one row."""
    _, clone = _bare_and_clone(tmp_path)
    store = _ci_store(clone)
    img_old = _platform("Windows", "win25-vs2026:20261123.321.1", "3.14.10")
    img_new = _platform("Windows", "win25-vs2026:20261129.326.1", "3.14.10")
    img_other = _platform("Windows", "win25-vs2026:20261205.1.1", "3.14.10")
    fp = "a" * 64

    assert (
        _proved.write_observations(
            clone,
            [
                _obs(
                    "drift.check",
                    ".",
                    "green",
                    fingerprint=fp,
                    platform=img_old,
                    run="9101",
                    when="2026-12-03T17:00:00.000000+00:00",
                )
            ],
            base="main",
            leg="check-windows-latest-3-14",
            store=store,
        )
        == ""
    )
    assert (
        _proved.write_observations(
            clone,
            [
                _obs(
                    "drift.check",
                    ".",
                    "green",
                    fingerprint=fp,
                    platform=img_new,
                    run="9102",
                    when="2026-12-03T18:00:00.000000+00:00",
                )
            ],
            base="main",
            leg="check-windows-latest-3-14",
            store=store,
        )
        == ""
    )

    rows, why = _proved.read_unit_rows(
        clone, base="main", leg="check-windows-latest-3-14", store=store
    )
    assert why == "" and len(rows) == 1
    row = rows[0]
    assert len(row.entries) == 2
    assert _proved.is_proved_unit(row, fp, img_old, exact_image=True) == (
        True,
        "proved",
    )
    assert _proved.is_proved_unit(row, fp, img_new, exact_image=True) == (
        True,
        "proved",
    )
    assert _proved.is_proved_unit(row, fp, img_other, exact_image=True) == (
        False,
        "platform differs",
    )


def test_is_item_proved_refuses_flaky_unrecorded_non_green_and_missing_reads(
    tmp_path: Path,
) -> None:
    """Refusal-first rules for item-level proof: flaky, unrecorded, red, missing."""
    (tmp_path / "src.py").write_text("x = 1\n", encoding="utf-8")
    rs_ok = _proved.ItemReadSet(
        files={"src.py": file_digest(tmp_path, "src.py")},
        absent=(),
        dirs={},
        dists={},
        native_tools=(),
        unrecorded=False,
    )
    rs_unrec = _proved.ItemReadSet(
        files={"src.py": file_digest(tmp_path, "src.py")},
        absent=(),
        dirs={},
        dists={},
        native_tools=(),
        unrecorded=True,
    )
    plat = _proved.Platform("ubuntu-latest", "ubuntu24:1", "3.14.6")
    other_plat = _proved.Platform("ubuntu-latest", "ubuntu24:2", "3.14.6")

    # 1. No rows -> refused.
    assert _proved.is_item_proved((), tmp_path, plat, exact_image=True) == (
        False,
        "no row",
    )

    def _make_row(
        verdict: str,
        fp: str,
        *,
        read_set: str = "",
        p: _proved.Platform = plat,
        when: str = "2026-12-03T10:00:00+00:00",
    ) -> _proved.UnitRow:
        return _proved.UnitRow(
            unit="test.pytest@tests/test_x.py",
            step="test.pytest",
            target="tests/test_x.py",
            platform=p,
            entries=(
                _proved.ReadSetEntry(
                    fingerprint=fp,
                    verdict=verdict,
                    counts={verdict: 1},
                    run="1",
                    sha="a" * 40,
                    branch="main",
                    attempt="1",
                    trigger="gate",
                    when=when,
                    platform=p,
                    read_set=read_set,
                ),
            ),
        )

    # 2. Platform differs -> refused.
    row_other = _make_row(
        "green", rs_ok.fingerprint(), read_set=rs_ok.fingerprint(), p=other_plat
    )
    assert _proved.is_item_proved(
        [(row_other, {rs_ok.fingerprint(): rs_ok})], tmp_path, plat, exact_image=True
    ) == (False, "platform differs")

    # 3. Non-green only -> refused.
    row_red = _make_row("red", rs_ok.fingerprint(), read_set=rs_ok.fingerprint())
    assert _proved.is_item_proved(
        [(row_red, {rs_ok.fingerprint(): rs_ok})], tmp_path, plat, exact_image=True
    ) == (False, "verdict is red")

    # 4. Flaky across refs (green on ref A + red on ref B for same fp) -> refused.
    row_green = _make_row("green", rs_ok.fingerprint(), read_set=rs_ok.fingerprint())
    assert _proved.is_item_proved(
        [
            (row_green, {rs_ok.fingerprint(): rs_ok}),
            (row_red, {rs_ok.fingerprint(): rs_ok}),
        ],
        tmp_path,
        plat,
        exact_image=True,
    ) == (False, "flaky")

    # 5. Missing read-set blob -> refused.
    assert _proved.is_item_proved(
        [(row_green, {})], tmp_path, plat, exact_image=True
    ) == (False, "no read-set")

    # 6. Unrecorded read-set -> refused.
    row_unrec = _make_row(
        "green", rs_unrec.fingerprint(), read_set=rs_unrec.fingerprint()
    )
    assert _proved.is_item_proved(
        [(row_unrec, {rs_unrec.fingerprint(): rs_unrec})],
        tmp_path,
        plat,
        exact_image=True,
    ) == (False, "unrecorded (child lost observer hook)")

    # 7. Matching green row proves; editing src.py invalidates naming src.py.
    assert _proved.is_item_proved(
        [(row_green, {rs_ok.fingerprint(): rs_ok})], tmp_path, plat, exact_image=True
    ) == (True, "proved")
    (tmp_path / "src.py").write_text("x = 2\n", encoding="utf-8")
    assert _proved.is_item_proved(
        [(row_green, {rs_ok.fingerprint(): rs_ok})], tmp_path, plat, exact_image=True
    ) == (False, "src.py")


def test_shadow_select_items_desk_offline_and_empty_measures(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Desk shadow reads local + mirrored main rows; empty measures formats cleanly."""
    _, clone = _bare_and_clone(tmp_path)
    store = _desk_store(clone)
    monkeypatch.setattr("livery.workshop._ci_context.state_store", lambda root: store)

    assert _store_tasks.show_flow(clone, "measures") == [
        "  measures: no rows recorded yet"
    ]
    empty_sel, empty_why = _proved.shadow_select_items(
        clone, (), step="test.pytest", run=None, store=store
    )
    assert empty_why == "" and empty_sel.selected == () and empty_sel.skipped == ()

    (clone / "a.py").write_text("A = 1\n", encoding="utf-8")
    rs = _proved.ItemReadSet(
        files={"a.py": file_digest(clone, "a.py")},
        absent=(),
        dirs={},
        dists={},
        native_tools=(),
        unrecorded=False,
    )
    plat = _proved.current_platform()
    assert (
        _proved.write_observations(
            clone,
            [
                _proved.Observation(
                    step="test.pytest",
                    target="tests/test_a.py",
                    verdict="green",
                    fingerprint=rs.fingerprint(),
                    platform=plat,
                    read_set=rs,
                )
            ],
            local=True,
            store=store,
        )
        == ""
    )
    monkeypatch.setattr("livery.workshop._ci_context.run_context", lambda: None)
    sel, why = _proved.shadow_select_items(
        clone,
        ["tests/test_a.py", "tests/test_missing.py"],
        step="test.pytest",
        store=store,
    )
    assert why == ""
    assert sel.skipped == ("tests/test_a.py",)
    assert sel.selected == ("tests/test_missing.py",)
    assert sel.reasons["tests/test_a.py"] == "proved"
    assert sel.reasons["tests/test_missing.py"] == "no row"


def test_sharded_ci_leg_ignores_per_vm_image_version_while_unsharded_stays_strict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Sharded legs agree across runner ImageVersions; unsharded stays exact."""
    from livery.workshop import _quality
    from livery.workshop._shard import ONE, Shard

    _, clone = _bare_and_clone(tmp_path)
    store = _ci_store(clone)
    (clone / "a.py").write_text("A = 1\n", encoding="utf-8")
    rs = _proved.ItemReadSet(
        files={"a.py": file_digest(clone, "a.py")},
        absent=(),
        dirs={},
        dists={},
        native_tools=(),
        unrecorded=False,
    )
    image_new = _platform("macos-latest", "macos26:20261130.0538.1", "3.14.10")
    image_old = _platform("macos-latest", "macos26:20261123.0526.1", "3.14.10")
    assert (
        _proved.write_observations(
            clone,
            [
                _proved.Observation(
                    step="test.pytest",
                    target="tests/test_a.py",
                    verdict="green",
                    fingerprint=rs.fingerprint(),
                    platform=image_new,
                    read_set=rs,
                )
            ],
            base="main",
            leg="check-macos-latest-3-14",
            store=store,
        )
        == ""
    )

    sharded_run = RunContext(
        "github",
        "5001",
        "pull_request",
        "refs/pull/9/merge",
        head_ref="feat/mixed-image",
        leg="check-macos-latest-3.14-1of3",
    )
    unsharded_run = RunContext(
        "github",
        "5001",
        "pull_request",
        "refs/pull/9/merge",
        head_ref="feat/mixed-image",
        leg="check-macos-latest-3.14",
    )

    # Sharded leg matches across adjacent ImageVersions so all shards agree.
    sharded_sel, why_s = _proved.shadow_select_items(
        clone,
        ["tests/test_a.py"],
        step="test.pytest",
        run=sharded_run,
        platform=image_old,
        store=store,
    )
    assert why_s == ""
    assert sharded_sel.skipped == ("tests/test_a.py",)
    assert sharded_sel.selected == ()

    # Unsharded CI leg continues to require exact runner image parity.
    unsharded_sel, why_u = _proved.shadow_select_items(
        clone,
        ["tests/test_a.py"],
        step="test.pytest",
        run=unsharded_run,
        platform=image_old,
        store=store,
    )
    assert why_u == ""
    assert unsharded_sel.skipped == ()
    assert unsharded_sel.selected == ("tests/test_a.py",)

    # _proved_decision mirrors the same rule for unit-level decisions.
    seen_exact: list[bool] = []
    monkeypatch.setattr(_quality, "_context", lambda **kw: object())
    step = SimpleNamespace(name="test.pytest", variants=("os", "python"))
    monkeypatch.setattr(_quality, "_candidate_units", lambda ctx: [(step, "p")])
    monkeypatch.setattr(_proved, "current_platform", lambda leg="", **_: image_old)
    monkeypatch.setattr(
        _proved,
        "lookup_proved_rows_for_decision",
        lambda root, **kw: ({"u": ()}, {}, ""),
    )

    def _fake_decide(ctx, **kw):
        seen_exact.append(bool(kw["exact_image"]))
        return _proved.UnitDecision(proved=frozenset(), running=())

    monkeypatch.setattr(_proved, "decide_units", _fake_decide)
    assert (
        _quality._proved_decision(
            clone, run=sharded_run, trigger="gate", shard=Shard(1, 3)
        )
        is not None
    )
    assert (
        _quality._proved_decision(clone, run=unsharded_run, trigger="gate", shard=ONE)
        is not None
    )
    assert seen_exact == [False, True]


def test_copy_branch_rows_to_main_updates_published_snapshot_for_next_child(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Copying branch item rows onto main refreshes the published snapshot file."""
    from livery import git
    from livery.git import _store as git_store

    _, clone = _bare_and_clone(tmp_path)
    store = git.StateStore(
        clone,
        in_ci=True,
        identity=_ci_store(clone).identity,
        snapshot_variable="WORKSHOP_SNAPSHOT",
    )
    (clone / "a.py").write_text("A = 1\n", encoding="utf-8")
    rs_old = _proved.ItemReadSet(
        files={"a.py": "0" * 64},
        absent=(),
        dirs={},
        dists={},
        native_tools=(),
        unrecorded=False,
    )
    rs_new = _proved.ItemReadSet(
        files={"a.py": file_digest(clone, "a.py")},
        absent=(),
        dirs={},
        dists={},
        native_tools=(),
        unrecorded=False,
    )
    plat = _platform("ubuntu-latest", "ubuntu26:20261129.15.1", "3.14.10")
    leg = "check-ubuntu-latest-3-14"
    # Pre-merge main holds stale read-set; PR branch holds fresh read-set.
    assert (
        _proved.write_observations(
            clone,
            [
                _proved.Observation(
                    step="test.pytest",
                    target="tests/test_a.py",
                    verdict="green",
                    fingerprint=rs_old.fingerprint(),
                    platform=plat,
                    read_set=rs_old,
                )
            ],
            base="main",
            leg=leg,
            store=store,
        )
        == ""
    )
    assert (
        _proved.write_observations(
            clone,
            [
                _proved.Observation(
                    step="test.pytest",
                    target="tests/test_a.py",
                    verdict="green",
                    fingerprint=rs_new.fingerprint(),
                    platform=plat,
                    branch="feat/fresh-pr",
                    read_set=rs_new,
                )
            ],
            base="feat-fresh-pr",
            leg=leg,
            store=store,
        )
        == ""
    )

    monkeypatch.delenv("WORKSHOP_SNAPSHOT", raising=False)
    with git.remote_snapshot(store, publish=True) as published:
        assert published is not None
        monkeypatch.setenv("WORKSHOP_SNAPSHOT", published)
        # Child 1 (fm check): copies PR branch item rows onto proved/main/<leg>.
        git_store._SNAPSHOTS.clear()
        why_copy = _proved.copy_branch_rows_to_main(
            clone,
            observations=(),
            leg=leg,
            matched_branches=("feat-fresh-pr",),
            platform=plat,
            exact_image=False,
            store=store,
        )
        assert why_copy == ""
        # Child 2 (fm coverage.leg): reads proved/main/<leg> via the published snapshot.
        git_store._SNAPSHOTS.clear()
        main_run = RunContext(
            "github",
            "6001",
            "push",
            "refs/heads/main",
            leg="check-ubuntu-latest-3.14-1of2",
        )
        sel, why_sel = _proved.shadow_select_items(
            clone,
            ["tests/test_a.py"],
            step="test.pytest",
            run=main_run,
            platform=plat,
            store=store,
            bases=("main",),
        )
        assert why_sel == ""
        assert sel.skipped == ("tests/test_a.py",)
        assert sel.selected == ()
        monkeypatch.delenv("WORKSHOP_SNAPSHOT")


def test_rerun_shard_aligns_scope_with_passing_sibling_on_attempt_two(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """On attempt > 1, a rerun shard inherits its passing sibling's test scope."""
    from dataclasses import dataclass
    from typing import Any

    from livery.workshop import _metrics, _quality, _scope
    from livery.workshop._shard import Shard

    _, clone = _bare_and_clone(tmp_path)
    store = _ci_store(clone)
    monkeypatch.setattr("livery.workshop._ci_context.state_store", lambda root: store)

    run_id = "9001"
    sib_leg = "check-macos-latest-3.14-1of2"
    own_leg = "check-macos-latest-3.14-2of2"
    # Passing sibling 1of2 from attempt 1 ran affected packages/a.
    _metrics.write_leg_bundle(
        clone,
        sib_leg,
        {
            _metrics.ROW_FILE: {
                "job": "check (macos-latest, 3.14, 1of2)",
                "scope": {
                    "scope": _scope.AFFECTED,
                    "packages": ["packages/a"],
                    "leg": sib_leg,
                    "branch": "feat/proving",
                },
                "shard": {"shard": "1of2"},
            }
        },
    )

    attempt1 = RunContext(
        "github",
        run_id,
        "pull_request",
        "refs/pull/42/merge",
        head_ref="feat/proving",
        leg=own_leg,
        attempt="1",
    )
    attempt2 = RunContext(
        "github",
        run_id,
        "pull_request",
        "refs/pull/42/merge",
        head_ref="feat/proving",
        leg=own_leg,
        attempt="2",
    )
    # Attempt 1 never inherits; attempt 2 reads the passing sibling's scope.
    assert _quality._sibling_scope(clone, attempt1) is None
    sibling = _quality._sibling_scope(clone, attempt2)
    assert sibling is not None
    assert sibling.scope == _scope.AFFECTED
    assert sibling.packages == ("packages/a",)
    assert sibling.branch == "feat/proving"

    # Verify _align_with_sibling across affected, full, nothing, and verified.
    @dataclass(frozen=True)
    class _Rec:
        name: str
        phase: str

    lint_rec = _Rec("lint.ruff", "lint")
    test_rec = _Rec("test.pytest", "test")
    candidates = [
        (lint_rec, "packages/a"),
        (test_rec, "packages/a"),
        (test_rec, "packages/b"),
    ]
    monkeypatch.setattr(_quality, "_candidate_units", lambda ctx: candidates)
    ctx_stub: Any = object()

    # Affected sibling overrides a fresh decision that skipped a and ran b.
    uid_lint = _proved.unit_id("lint.ruff", "packages/a")
    uid_a = _proved.unit_id("test.pytest", "packages/a")
    uid_b = _proved.unit_id("test.pytest", "packages/b")
    skip_aff, skip_gate_aff, sc_aff, pkgs_aff, br_aff = _quality._align_with_sibling(
        ctx_stub,
        frozenset({uid_a}),
        [(test_rec, "packages/b", "changed")],  # type: ignore[list-item]
        sibling,
        proving_branch="",
    )
    assert skip_gate_aff is False
    assert sc_aff == _scope.AFFECTED
    assert pkgs_aff == ("packages/a",)
    assert br_aff == "feat/proving"
    assert uid_a not in skip_aff and uid_b in skip_aff

    # Full sibling forces both test suites to run even if one became proved.
    skip_full, skip_gate_full, sc_full, pkgs_full, _ = _quality._align_with_sibling(
        ctx_stub,
        frozenset({uid_a, uid_b}),
        [],
        _scope.LegScope(_scope.FULL, (), own_leg),
        proving_branch="",
    )
    assert skip_gate_full is False and sc_full == _scope.FULL and pkgs_full == ()
    assert uid_a not in skip_full and uid_b not in skip_full

    # Verified sibling skips gate when no non-test unit needs to run,
    # and runs unproved static checks while keeping all test suites skipped.
    skip_v1, gate_v1, sc_v1, _, _ = _quality._align_with_sibling(
        ctx_stub,
        frozenset({uid_lint}),
        [],
        _scope.LegScope(_scope.VERIFIED, (), own_leg),
        proving_branch="",
    )
    assert gate_v1 is True and sc_v1 == _scope.VERIFIED
    assert uid_a in skip_v1 and uid_b in skip_v1

    skip_v2, gate_v2, sc_v2, _, _ = _quality._align_with_sibling(
        ctx_stub,
        frozenset(),
        [(lint_rec, "packages/a", "changed")],  # type: ignore[list-item]
        _scope.LegScope(_scope.VERIFIED, (), own_leg),
        proving_branch="",
    )
    assert gate_v2 is False and sc_v2 == _scope.VERIFIED
    assert uid_lint not in skip_v2 and uid_a in skip_v2 and uid_b in skip_v2

    # When no sibling ref exists on the platform (all shards failed), returns None.
    other_platform = RunContext(
        "github",
        run_id,
        "pull_request",
        "refs/pull/42/merge",
        head_ref="feat/proving",
        leg="check-windows-latest-3.14-1of2",
        attempt="2",
    )
    assert _quality._sibling_scope(clone, other_platform) is None
    assert Shard(2, 2).count == 2


def test_reads_files_resolves_workspace_tests_and_candidate_units_skips_inapplicable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Workspace tests resolve from ROOT_UNIT and inapplicable units stay out."""
    from dataclasses import replace

    from livery.workshop import _phases, _quality, _steps
    from livery.workshop._influence import InputEntry, Inputs
    from livery.workshop._packages import Package

    _, clone = _bare_and_clone(tmp_path)
    (clone / "packages" / "alpha" / "src").mkdir(parents=True)
    (clone / "packages" / "alpha" / "src" / "a.py").write_text(
        "X = 1\n", encoding="utf-8"
    )
    (clone / "tests").mkdir(exist_ok=True)
    (clone / "tests" / "test_root.py").write_text(
        "def test_ok() -> None:\n    assert True\n", encoding="utf-8"
    )
    _git(clone, "add", ".")
    _git(clone, "commit", "-q", "-m", "add alpha and workspace tests")

    alpha = Package(
        directory=clone / "packages" / "alpha",
        path="packages/alpha",
        name="alpha",
        depends=(),
        extensions=("python",),
    )
    ctx = _phases.PhaseContext(root=clone, packages=(alpha,), trigger="pull-request")
    cat = {
        "packages/alpha": (("src/a.py", "source"),),
        ".": (("tests/test_root.py", "test"),),
    }
    ctx_cat = replace(ctx, catalogue=cat)

    test_rec = _steps.StepRecord(
        step="fake",
        phase="test",
        run=lambda c: None,
        scope=_steps.WORKSPACE,
        extensions=("python",),
        inputs=Inputs(reads=(InputEntry(category="test"),)),
    )
    example_rec = _steps.StepRecord(
        step="fake",
        phase="examples",
        run=lambda c: None,
        scope=_steps.WORKSPACE,
        extensions=("python",),
        inputs=Inputs(reads=(InputEntry(category="example"),)),
    )

    # Workspace tests resolve from ROOT_UNIT ("."), never skipped as missing.
    assert _steps.reads_files(test_rec, ctx_cat, ("tests",)) is True
    assert _steps.reads_files(example_rec, ctx_cat, ("tests",)) is False
    assert _steps.reads_files(example_rec, ctx_cat, ("packages/alpha",)) is False

    # _candidate_units excludes units with no matching files or disabled options.
    records = {"test.fake": test_rec, "examples.fake": example_rec}
    monkeypatch.setattr(_steps, "judges", lambda c: ("test.fake", "examples.fake"))
    monkeypatch.setattr(_steps, "on_this_shard", lambda names, c: tuple(names))
    monkeypatch.setattr(_steps, "step_for", lambda name: records[name])
    monkeypatch.setattr(_steps, "judges_unit", lambda rec, pkg: True)
    monkeypatch.setattr(_steps, "option_value", lambda rec, pkg, key: True)
    monkeypatch.setattr(_phases, "superseded_steps", lambda pkg, phase: {})
    monkeypatch.setattr(
        "livery.workshop._packages.workspace_suite",
        lambda root: Package(
            directory=root / "tests",
            path="tests",
            name="workspace-tests",
            depends=(),
        ),
    )
    candidates = _quality._candidate_units(ctx_cat)
    assert [(rec.name, tgt) for rec, tgt in candidates] == [("test.fake", "tests")]


def test_narrowed_static_step_keeps_and_records_unproved_workspace_tests(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Narrowed static steps keep workspace tests in subset when tests is unproved."""
    from dataclasses import replace

    from livery.workshop import _phases, _steps
    from livery.workshop._influence import InputEntry, Inputs
    from livery.workshop._packages import Package

    _, clone = _bare_and_clone(tmp_path)
    for name in ("alpha", "beta"):
        (clone / "packages" / name / "src").mkdir(parents=True)
        (clone / "packages" / name / "src" / f"{name}.py").write_text(
            "X = 1\n", encoding="utf-8"
        )
    (clone / "tests").mkdir(exist_ok=True)
    (clone / "tests" / "test_root.py").write_text(
        "def test_ok() -> None:\n    assert True\n", encoding="utf-8"
    )
    _git(clone, "add", ".")
    _git(clone, "commit", "-q", "-m", "add alpha, beta, and tests")

    alpha = Package(
        directory=clone / "packages" / "alpha",
        path="packages/alpha",
        name="alpha",
        depends=(),
        extensions=("python",),
    )
    beta = Package(
        directory=clone / "packages" / "beta",
        path="packages/beta",
        name="beta",
        depends=(),
        extensions=("python",),
    )
    suite = Package(
        directory=clone / "tests",
        path="tests",
        name="workspace-tests",
        depends=(),
        extensions=("python",),
    )
    seen_subsets: list[tuple[str, ...]] = []

    def _run(c: _phases.PhaseContext) -> None:
        seen_subsets.append(tuple(p.path for p in (c.subset or ())))

    lint_rec = _steps.StepRecord(
        step="fake",
        phase="lint",
        run=_run,
        scope=_steps.WORKSPACE,
        extensions=("python",),
        inputs=Inputs(
            reads=(
                InputEntry(category="source"),
                InputEntry(category="test"),
            )
        ),
    )
    cat = {
        "packages/alpha": (("src/alpha.py", "source"),),
        "packages/beta": (("src/beta.py", "source"),),
        ".": (("tests/test_root.py", "test"),),
    }
    ctx = replace(
        _phases.PhaseContext(
            root=clone, packages=(alpha, beta), trigger="pull-request"
        ),
        catalogue=cat,
    )
    monkeypatch.setattr(_steps, "step_for", lambda name: lint_rec)
    monkeypatch.setattr(_steps, "judges_unit", lambda rec, pkg: True)
    monkeypatch.setattr(_steps, "option_value", lambda rec, pkg, key: True)
    monkeypatch.setattr("livery.workshop._packages.workspace_suite", lambda root: suite)

    # beta is proved; alpha and workspace tests both need to run and be recorded.
    outcomes: list[_phases.StepOutcome] = []
    _phases.walk_steps(
        ctx,
        (lint_rec,),
        outcomes=outcomes,
        skip_units=frozenset({"lint.fake@packages/beta"}),
    )
    assert seen_subsets == [("packages/alpha", "tests")]
    assert [(o.target, o.verdict) for o in outcomes] == [
        ("packages/alpha", "green"),
        ("tests", "green"),
    ]


# --- Phase 3: closure-scoped fallback for unrecorded proved pytest items ----


def _make_closure_workspace(tmp_path: Path) -> Path:
    """Create a 3-package workspace: app -> core, unrelated extra, and root tests."""
    root = tmp_path / "ws"
    root.mkdir()
    (root / "workshop.toml").write_text(
        '[workspace]\nname = "demo"\nextensions = []\n',
        encoding="utf-8",
    )
    (root / "pyproject.toml").write_text(
        '[project]\nname = "demo"\nversion = "0.0.0"\n',
        encoding="utf-8",
    )
    (root / "uv.lock").write_text("version = 1\n", encoding="utf-8")

    # packages/core (dependency of app)
    (root / "packages" / "core" / "src").mkdir(parents=True)
    (root / "packages" / "core" / "tests").mkdir(parents=True)
    (root / "packages" / "core" / "docs").mkdir(parents=True)
    (root / "packages" / "core" / "workshop.toml").write_text(
        'name = "demo-core"\n', encoding="utf-8"
    )
    (root / "packages" / "core" / "src" / "core.py").write_text(
        "CORE = 1\n", encoding="utf-8"
    )
    (root / "packages" / "core" / "tests" / "test_core.py").write_text(
        "def test_core() -> None:\n    assert True\n", encoding="utf-8"
    )
    (root / "packages" / "core" / "docs" / "index.md").write_text(
        "# Core\n", encoding="utf-8"
    )

    # packages/app (depends on packages/core)
    (root / "packages" / "app" / "src").mkdir(parents=True)
    (root / "packages" / "app" / "tests").mkdir(parents=True)
    (root / "packages" / "app" / "workshop.toml").write_text(
        'name = "demo-app"\n\n[[depends]]\npath = "packages/core"\nkind = "runtime"\n',
        encoding="utf-8",
    )
    (root / "packages" / "app" / "src" / "app.py").write_text(
        "APP = 1\n", encoding="utf-8"
    )
    (root / "packages" / "app" / "tests" / "test_app.py").write_text(
        "def test_app() -> None:\n    assert True\n", encoding="utf-8"
    )

    # packages/unrelated (outside app's dependency closure)
    (root / "packages" / "unrelated" / "src").mkdir(parents=True)
    (root / "packages" / "unrelated" / "workshop.toml").write_text(
        'name = "demo-unrelated"\n', encoding="utf-8"
    )
    (root / "packages" / "unrelated" / "src" / "other.py").write_text(
        "OTHER = 1\n", encoding="utf-8"
    )

    # root tests/
    (root / "tests").mkdir()
    (root / "tests" / "test_root.py").write_text(
        "def test_root() -> None:\n    assert True\n", encoding="utf-8"
    )
    return root


def test_unrecorded_fallback_never_and_legacy_records_always_rerun(
    tmp_path: Path,
) -> None:
    """Refusals first: mode='never' and legacy unrecorded rows always fail closed."""
    root = _make_closure_workspace(tmp_path)
    item = "packages/app/tests/test_app.py"
    dists = {"pytest": "8.0.0"}

    # Legacy unrecorded record (no fallback_fingerprint) always fails closed.
    legacy = _proved.ItemReadSet(files={}, unrecorded=True)
    assert "fallback-fingerprint" not in legacy.to_dict()
    assert _proved.item_read_set_matches(
        legacy, root, item=item, unrecorded_fallback="closure", installed_dists=dists
    ) == (False, "unrecorded (child lost observer hook)")

    # Explicit mode="never" computes empty fingerprint and refuses even with a
    # populated fallback_fingerprint.
    assert (
        _proved.unrecorded_fallback_fingerprint(
            root, item, mode="never", installed_dists=dists
        )
        == ""
    )
    fp = _proved.unrecorded_fallback_fingerprint(
        root, item, mode="closure", installed_dists=dists
    )
    assert fp
    with_fp = _proved.ItemReadSet(files={}, unrecorded=True, fallback_fingerprint=fp)
    assert _proved.ItemReadSet.from_dict(with_fp.to_dict()) == with_fp

    (root / "workshop.toml").write_text(
        '[workspace]\nname = "demo"\nextensions = []\n\n'
        '[tests]\nunrecorded-fallback = "never"\n',
        encoding="utf-8",
    )
    assert _proved.unrecorded_fallback_mode(root) == "never"
    assert _proved.item_read_set_matches(
        with_fp, root, item=item, installed_dists=dists
    ) == (False, "unrecorded (child lost observer hook)")


def test_unrecorded_item_skips_when_package_closure_is_unchanged(
    tmp_path: Path,
) -> None:
    """An unrecorded package item skips when edits stay outside its runtime closure."""
    root = _make_closure_workspace(tmp_path)
    item = "packages/app/tests/test_app.py"
    dists = {"pytest": "8.0.0"}
    assert _proved.unrecorded_fallback_mode(root) == "closure"

    fp = _proved.unrecorded_fallback_fingerprint(
        root, item, mode="closure", installed_dists=dists
    )
    rs = _proved.ItemReadSet(files={}, unrecorded=True, fallback_fingerprint=fp)

    # Identical workspace skips.
    assert _proved.item_read_set_matches(
        rs, root, item=item, unrecorded_fallback="closure", installed_dists=dists
    ) == (True, "")

    # Editing an unrelated package keeps app's closure fingerprint identical.
    (root / "packages" / "unrelated" / "src" / "other.py").write_text(
        "OTHER = 2\n", encoding="utf-8"
    )
    assert _proved.item_read_set_matches(
        rs, root, item=item, unrecorded_fallback="closure", installed_dists=dists
    ) == (True, "")

    # Editing tests/ or docs/ inside a dependency (packages/core) also skips!
    (root / "packages" / "core" / "tests" / "test_core.py").write_text(
        "def test_core() -> None:\n    assert 1 == 1\n", encoding="utf-8"
    )
    (root / "packages" / "core" / "docs" / "index.md").write_text(
        "# Core updated\n", encoding="utf-8"
    )
    assert _proved.item_read_set_matches(
        rs, root, item=item, unrecorded_fallback="closure", installed_dists=dists
    ) == (True, "")


def test_unrecorded_item_reruns_when_own_package_or_dependency_changes(
    tmp_path: Path,
) -> None:
    """Edits to own package, dependency src, root lock/config, or dists invalidate."""
    root = _make_closure_workspace(tmp_path)
    item = "packages/app/tests/test_app.py"
    dists = {"pytest": "8.0.0"}
    fp = _proved.unrecorded_fallback_fingerprint(
        root, item, mode="closure", installed_dists=dists
    )
    rs = _proved.ItemReadSet(files={}, unrecorded=True, fallback_fingerprint=fp)

    # 1. Dependency runtime source change invalidates.
    core_src = root / "packages" / "core" / "src" / "core.py"
    core_src.write_text("CORE = 2\n", encoding="utf-8")
    assert _proved.item_read_set_matches(
        rs, root, item=item, unrecorded_fallback="closure", installed_dists=dists
    ) == (False, "unrecorded (closure changed)")
    core_src.write_text("CORE = 1\n", encoding="utf-8")
    assert _proved.item_read_set_matches(
        rs, root, item=item, unrecorded_fallback="closure", installed_dists=dists
    ) == (True, "")

    # 2. Own package source change invalidates.
    app_src = root / "packages" / "app" / "src" / "app.py"
    app_src.write_text("APP = 2\n", encoding="utf-8")
    assert _proved.item_read_set_matches(
        rs, root, item=item, unrecorded_fallback="closure", installed_dists=dists
    ) == (False, "unrecorded (closure changed)")
    app_src.write_text("APP = 1\n", encoding="utf-8")

    # 3. Root uv.lock change invalidates.
    (root / "uv.lock").write_text("version = 2\n", encoding="utf-8")
    assert _proved.item_read_set_matches(
        rs, root, item=item, unrecorded_fallback="closure", installed_dists=dists
    ) == (False, "unrecorded (closure changed)")
    (root / "uv.lock").write_text("version = 1\n", encoding="utf-8")

    # 4. Installed distribution change invalidates.
    assert _proved.item_read_set_matches(
        rs,
        root,
        item=item,
        unrecorded_fallback="closure",
        installed_dists={"pytest": "9.0.0"},
    ) == (False, "unrecorded (closure changed)")


def test_unrecorded_item_in_root_tests_skips_only_on_identical_tree(
    tmp_path: Path,
) -> None:
    """Root tests/ items (and mode='tree') hash the full workspace tree."""
    root = _make_closure_workspace(tmp_path)
    item = "tests/test_root.py"
    dists = {"pytest": "8.0.0"}

    fp = _proved.unrecorded_fallback_fingerprint(
        root, item, mode="closure", installed_dists=dists
    )
    rs = _proved.ItemReadSet(files={}, unrecorded=True, fallback_fingerprint=fp)

    # Identical tree skips.
    assert _proved.item_read_set_matches(
        rs, root, item=item, unrecorded_fallback="closure", installed_dists=dists
    ) == (True, "")

    # Changing ANY file in the workspace invalidates root tests/!
    (root / "packages" / "unrelated" / "src" / "other.py").write_text(
        "OTHER = 99\n", encoding="utf-8"
    )
    assert _proved.item_read_set_matches(
        rs, root, item=item, unrecorded_fallback="closure", installed_dists=dists
    ) == (False, "unrecorded (closure changed)")


def test_proved_decision_scopes_context_to_given_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """_proved_decision passes *root* to _context when workshop.toml exists."""
    from livery.workshop import _quality
    from livery.workshop._shard import ONE

    seen_roots: list[Path | None] = []

    def _capture_context(**kwargs: object) -> object:
        seen_roots.append(kwargs.get("root"))  # type: ignore[arg-type]
        return object()

    monkeypatch.setattr(_quality, "_context", _capture_context)
    monkeypatch.setattr(_quality, "_candidate_units", lambda _ctx: [])

    with_contract = tmp_path / "with-contract"
    with_contract.mkdir()
    (with_contract / "workshop.toml").write_text(
        "[workspace]\nextensions = []\n", encoding="utf-8"
    )
    assert (
        _quality._proved_decision(with_contract, run=None, trigger="gate", shard=ONE)
        is None
    )

    without_contract = tmp_path / "without-contract"
    without_contract.mkdir()
    assert (
        _quality._proved_decision(without_contract, run=None, trigger="gate", shard=ONE)
        is None
    )

    assert seen_roots == [with_contract, None]


def test_an_unrecorded_items_fingerprint_is_the_same_in_every_job(
    tmp_path: Path,
) -> None:
    root = _make_closure_workspace(tmp_path)
    item = "packages/app/tests/test_app.py"

    def fingerprint(**installed: str) -> str:
        return _proved.unrecorded_fallback_fingerprint(
            root, item, mode="closure", installed_dists=installed
        )

    def lock(pytest_version: str, pluggy: str = "1.0", other: str = "2.0") -> None:
        def entry(name: str, version: str, source: str, *needs: str) -> str:
            listed = ", ".join(f'{{ name = "{need}" }}' for need in needs)
            return (
                f'[[package]]\nname = "{name}"\nversion = "{version}"\n'
                f"source = {source}\ndependencies = [{listed}]\n\n"
            )

        registry = '{ registry = "https://pypi.org/simple" }'
        (root / "uv.lock").write_text(
            "version = 1\n\n"
            + entry("demo", "0", '{ virtual = "." }', "demo-native", "pytest")
            + entry("demo-native", "1.0", '{ editable = "packages/native" }', "other")
            + entry("pytest", pytest_version, registry, "colorama", "pluggy")
            + entry("colorama", "0.4.6", registry)
            + entry("pluggy", pluggy, registry, "pytest")
            + entry("other", other, registry),
            encoding="utf-8",
        )

    # Without a lock, what is installed is all there is to compare.
    (root / "uv.lock").unlink(missing_ok=True)
    assert fingerprint(pytest="8.0.0") != fingerprint(pytest="8.1.0")
    (root / "uv.lock").write_text("= broken\n", encoding="utf-8")
    assert fingerprint(pytest="8.0.0") != fingerprint(pytest="8.1.0")

    # A platform's own distribution, a workspace member one job leaves out, and
    # the plan's list of the whole lock give one checkout one fingerprint.
    lock("8.0.0")
    linux = fingerprint(pytest="8.0.0")
    assert fingerprint(pytest="8.0.0", colorama="0.4.6") == linux
    assert fingerprint(pytest="8.0.0", demo_native="1.0") == linux
    assert fingerprint() == linux

    # An install the lock does not pin, and a lock that moves, each change it.
    assert fingerprint(pytest="8.1.0") != linux
    assert fingerprint(pytest="8.0.0", stray="1.0") != linux
    lock("8.1.0")
    assert fingerprint(pytest="8.1.0") != linux

    # So does what the root's own dependencies need, but not what another
    # package of the workspace needs.
    lock("8.0.0", pluggy="1.1")
    assert fingerprint() != linux
    lock("8.0.0", other="2.1")
    assert fingerprint() == linux
