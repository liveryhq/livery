"""Coverage union integration with CI degraded mode (``LIVERY_SKIP_RUNNERS``)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from extensions_coverage_host import (
    _bind_coverage_sdk_host as _bind_coverage_sdk_host,
)
from livery.extensions.coverage import _union as coverage_union
from livery.workshop import SKIP_RUNNERS_VAR
from livery.workshop_sdk import RunContext


def _contract(root: Path) -> None:
    (root / "workshop.toml").write_text(
        '[workspace]\nname = "demo"\nextensions = ["coverage"]\n\n'
        '[forge]\nkind = "github"\nowner = "acme"\n\n'
        "[ci]\n"
        'runners = ["ubuntu-latest", "macos-latest", "windows-latest"]\n'
        'python-versions = ["3.14"]\n',
        encoding="utf-8",
    )


def test_expected_legs_excludes_degraded_runner_from_due_on_pr_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _contract(tmp_path)
    future = (datetime.now(UTC) + timedelta(hours=4)).strftime("%Y-%m-%dT%H:%M:%SZ")
    monkeypatch.setenv(SKIP_RUNNERS_VAR, f"macos-latest@{future}")

    pr_run = RunContext(
        forge="github",
        run_id="",
        event="pull_request",
        ref="refs/pull/5/merge",
        head_sha="a" * 40,
        base_ref="main",
        head_ref="feat/x",
    )
    every, due = coverage_union.expected_legs(tmp_path, pr_run)
    assert every == [
        "test-ubuntu-latest-3.14",
        "test-macos-latest-3.14",
        "test-windows-latest-3.14",
    ]
    assert due == [
        "test-ubuntu-latest-3.14",
        "test-windows-latest-3.14",
    ]

    # Main push also honours degraded mode (Ruling 5A).
    main_push = RunContext(
        forge="github",
        run_id="",
        event="push",
        ref="refs/heads/main",
        head_sha="b" * 40,
        base_ref="",
    )
    main_every, main_due = coverage_union.expected_legs(tmp_path, main_push)
    assert main_every == every
    assert main_due == due

    # Non-degradable events (tag push, schedule, workflow_dispatch) expect every leg.
    for event, ref in (
        ("push", "refs/tags/v1.0.0"),
        ("schedule", "refs/heads/main"),
        ("workflow_dispatch", "refs/heads/main"),
    ):
        other_run = RunContext(
            forge="github",
            run_id="",
            event=event,
            ref=ref,
            head_sha="b" * 40,
            base_ref="",
        )
        other_every, other_due = coverage_union.expected_legs(tmp_path, other_run)
        assert other_every == every
        assert other_due == every


def test_expected_legs_honors_planned_degraded_runners_after_ttl_expiry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _contract(tmp_path)
    monkeypatch.delenv(SKIP_RUNNERS_VAR, raising=False)
    monkeypatch.setattr("livery.workshop._proved.head_tree_id", lambda _r: "t" * 40)
    monkeypatch.setattr(
        "livery.workshop._shard.read_degraded_runners",
        lambda _r, run_id, expected_tree="": (
            (("macos-latest",), "")
            if run_id == "55" and expected_tree == "t" * 40
            else ((), "")
        ),
    )

    pr_run = RunContext(
        forge="github",
        run_id="55",
        event="pull_request",
        ref="refs/pull/5/merge",
        head_sha="a" * 40,
        base_ref="main",
        head_ref="feat/x",
    )
    every, due = coverage_union.expected_legs(tmp_path, pr_run)
    assert "test-macos-latest-3.14" in every
    assert "test-macos-latest-3.14" not in due
    assert due == ["test-ubuntu-latest-3.14", "test-windows-latest-3.14"]


def test_expected_legs_excludes_degraded_runner_on_queue_batch_push(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _contract(tmp_path)
    future = (datetime.now(UTC) + timedelta(hours=4)).strftime("%Y-%m-%dT%H:%M:%SZ")
    monkeypatch.setenv(SKIP_RUNNERS_VAR, f"macos-latest@{future}")

    batch_run = RunContext(
        forge="github",
        run_id="",
        event="push",
        ref="refs/heads/livery-queue/batch-1234567890ab",
        head_sha="a" * 40,
        base_ref="main",
        head_ref="",
    )
    every, due = coverage_union.expected_legs(tmp_path, batch_run)
    assert "test-macos-latest-3.14" in every
    assert due == [
        "test-ubuntu-latest-3.14",
        "test-windows-latest-3.14",
    ]


def test_combine_union_preserves_main_coverage_ref_for_degraded_absent_leg(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from livery.extensions.coverage import _record as coverage_record
    from livery.extensions.coverage._leg import CoverageUnit
    from livery.workshop import _packages

    _contract(tmp_path)
    pkg_dir = tmp_path / "packages" / "base"
    (pkg_dir / "src" / "base").mkdir(parents=True)
    (pkg_dir / "tests").mkdir(parents=True)
    (pkg_dir / "workshop.toml").write_text('name = "base"\n', encoding="utf-8")
    (pkg_dir / "pyproject.toml").write_text(
        '[project]\nname = "base"\nversion = "0.1.0"\n', encoding="utf-8"
    )
    (pkg_dir / "src" / "base" / "mod.py").write_text("x = 1\n", encoding="utf-8")
    (pkg_dir / "tests" / "test_mod.py").write_text("def test_x(): pass\n", "utf-8")
    pkg = _packages.Package(
        name="base",
        path="packages/base",
        directory=pkg_dir,
        extensions=("python",),
        depends=(),
        test_selection="off",
    )

    future = (datetime.now(UTC) + timedelta(hours=4)).strftime("%Y-%m-%dT%H:%M:%SZ")
    monkeypatch.setenv(SKIP_RUNNERS_VAR, f"macos-latest@{future}")
    main_run = RunContext(
        forge="github",
        run_id="777",
        event="push",
        ref="refs/heads/main",
        head_sha="a" * 40,
        base_ref="",
    )
    monkeypatch.setattr("livery.workshop._ci_context.run_context", lambda: main_run)
    monkeypatch.setattr(
        coverage_record,
        "unit_keys",
        lambda _r, _ps, us: {u.path: "k" * 64 for u in us},
    )
    unit = coverage_record.Unit("packages/base", "k" * 64, "777", "a" * 40, ())
    prior = coverage_record.Unit("packages/base", "p" * 64, "700", "b" * 40, ())
    monkeypatch.setattr(
        coverage_record,
        "run_legs",
        lambda _r, _run: (
            [
                coverage_record.Leg(
                    "test-ubuntu-latest-3.14",
                    "test-ubuntu-latest-3.14",
                    "full",
                    (),
                    {"packages/base": unit},
                ),
                coverage_record.Leg(
                    "test-windows-latest-3.14",
                    "test-windows-latest-3.14",
                    "full",
                    (),
                    {"packages/base": unit},
                ),
            ],
            "",
        ),
    )
    monkeypatch.setattr(
        coverage_record,
        "recorded",
        lambda _r, *, leg, base="main", **_kw: coverage_record.Record(
            {"packages/base": prior if "macos" in leg else unit}
        ),
    )
    monkeypatch.setattr(
        coverage_union,
        "expand_units",
        lambda _r, ps, **_kw: tuple(CoverageUnit(p.path, p) for p in ps),
    )
    monkeypatch.setattr(coverage_union, "units_of", lambda _r, ps: ps)
    monkeypatch.setattr(coverage_union, "leg_units_of", lambda _r, ps, **_kw: ps)
    monkeypatch.setattr(coverage_union, "suites_that_ran", lambda _s, _r, ps: ps)
    monkeypatch.setattr(coverage_union, "_moved_on", lambda _r, _run, _t: ("", ""))
    monkeypatch.setattr(coverage_union, "_write_merged", lambda *_a, **_kw: None)
    written_legs: list[str] = []

    def _put_record(_r: Path, _run: object, *, leg: str, **_kw: object) -> str:
        written_legs.append(leg)
        return ""

    monkeypatch.setattr(coverage_record, "put_record", _put_record)

    coverage_union.combine_union(tmp_path, (pkg,))
    out = capsys.readouterr().out
    assert "leg test-macos-latest-3.14 did not run on main" in out
    assert "test-macos-latest-3.14" not in written_legs
    assert set(written_legs) == {"test-ubuntu-latest-3.14", "test-windows-latest-3.14"}
