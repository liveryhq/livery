"""Coverage union integration with CI degraded mode (``LIVERY_SKIP_RUNNERS``)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from livery.extensions.coverage import _union as coverage_union
from livery.workshop import SKIP_RUNNERS_VAR, RunContext


def _contract(root: Path) -> None:
    (root / "workshop.toml").write_text(
        '[workspace]\nname = "demo"\nextensions = ["coverage"]\n\n'
        '[forge]\nkind = "github"\nowner = "acme"\n\n'
        "[ci]\n"
        'runners = ["ubuntu-latest", "macos-latest", "windows-latest"]\n'
        'pull-request-runners = ["ubuntu-latest", "macos-latest", "windows-latest"]\n'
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
        "check-ubuntu-latest-3.14",
        "check-macos-latest-3.14",
        "check-windows-latest-3.14",
    ]
    assert due == [
        "check-ubuntu-latest-3.14",
        "check-windows-latest-3.14",
    ]

    # Non-PR events (push, schedule, workflow_dispatch) expect every leg.
    for event in ("push", "schedule", "workflow_dispatch"):
        other_run = RunContext(
            forge="github",
            run_id="",
            event=event,
            ref="refs/heads/main",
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
    monkeypatch.setattr("livery.workshop.head_tree_id", lambda _r: "t" * 40)
    monkeypatch.setattr(
        "livery.workshop.read_degraded_runners",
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
    assert "check-macos-latest-3.14" in every
    assert "check-macos-latest-3.14" not in due
    assert due == ["check-ubuntu-latest-3.14", "check-windows-latest-3.14"]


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
    assert "check-macos-latest-3.14" in every
    assert due == [
        "check-ubuntu-latest-3.14",
        "check-windows-latest-3.14",
    ]
