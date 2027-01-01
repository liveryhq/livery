"""Flaky units and store.show proved --flaky (Phase C5): refusals first."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from livery import git
from livery.footman import Failed
from livery.git.testing import seeded
from livery.workshop import _proved, _store_tasks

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
    clone = base / "work"
    _git(base, "clone", "-q", str(bare), str(clone))
    (clone / "workshop.toml").write_text("[workspace]\n")
    _git(clone, "add", "workshop.toml")
    _git(clone, "commit", "-q", "-m", "seed")
    _git(clone, "push", "-q", "-u", "origin", "main")


def _bare_and_clone(tmp_path: Path) -> tuple[Path, Path]:
    seeded(_build_bare_and_clone, tmp_path)
    bare = tmp_path / "origin.git"
    clone = tmp_path / "work"
    return bare, clone


def _ci_store(root: Path) -> git.StateStore:
    return git.StateStore(
        root,
        in_ci=True,
        identity=("tester", "tester@example.invalid"),
        snapshot_variable="WORKSHOP_SNAPSHOT",
    )


def _plat() -> _proved.Platform:
    return _proved.Platform(
        os="ubuntu-latest", image="ubuntu24:20261204.1", python="3.14.6"
    )


# --- Refusals and contract invariants first ----------------------------------


def test_a_unit_with_both_verdicts_is_not_proved_by_one_green(tmp_path: Path) -> None:
    """A unit with green and red on one fingerprint is flaky, never proved."""
    _, clone = _bare_and_clone(tmp_path)
    store = _ci_store(clone)
    plat = _plat()
    fp = "c" * 64
    leg = "check-ubuntu-latest-3-14"

    # Write a red observation, then a green observation under the same fingerprint.
    assert (
        _proved.write_observations(
            clone,
            [
                _proved.Observation(
                    step="test.fake",
                    target="packages/one",
                    verdict=_proved.RED,
                    fingerprint=fp,
                    platform=plat,
                    run="7101",
                    sha="1" * 40,
                    branch="main",
                ),
                _proved.Observation(
                    step="test.fake",
                    target="packages/one",
                    verdict=_proved.GREEN,
                    fingerprint=fp,
                    platform=plat,
                    run="7101",
                    sha="1" * 40,
                    branch="main",
                ),
            ],
            base="main",
            leg=leg,
            store=store,
        )
        == ""
    )

    rows, why = _proved.read_unit_rows(clone, base="main", leg=leg, store=store)
    assert why == "" and len(rows) == 1
    entry = rows[0].entries[0]
    assert entry.flaky is True
    assert entry.counts["green"] == 1
    assert entry.counts["red"] == 1
    assert _proved.is_proved_unit(rows[0], fp, plat, exact_image=True) == (
        False,
        "flaky",
    )

    # A second green run under the same fingerprint still does NOT prove the unit.
    assert (
        _proved.write_observations(
            clone,
            [
                _proved.Observation(
                    step="test.fake",
                    target="packages/one",
                    verdict=_proved.GREEN,
                    fingerprint=fp,
                    platform=plat,
                    run="7102",
                    sha="1" * 40,
                    branch="main",
                ),
            ],
            base="main",
            leg=leg,
            store=store,
        )
        == ""
    )
    rows_after, _ = _proved.read_unit_rows(clone, base="main", leg=leg, store=store)
    assert rows_after[0].entries[0].flaky is True
    assert rows_after[0].entries[0].counts["green"] == 2
    assert rows_after[0].entries[0].counts["red"] == 1
    assert _proved.is_proved_unit(rows_after[0], fp, plat, exact_image=True) == (
        False,
        "flaky",
    )


def test_store_show_flaky_refuses_wrong_series_and_conflicting_flags(
    tmp_path: Path,
) -> None:
    """--flaky applies only to proved and refuses conflicting flag combinations."""
    _, clone = _bare_and_clone(tmp_path)

    with pytest.raises(Failed, match="--flaky applies only to the proved family"):
        _store_tasks.show_flow(clone, "metrics", flaky=True)

    with pytest.raises(Failed, match="cannot combine --flaky"):
        _store_tasks.show_flow(clone, "proved", flaky=True, key="main,ubuntu")
    with pytest.raises(Failed, match="cannot combine --flaky"):
        _store_tasks.show_flow(clone, "proved", flaky=True, row="x")
    with pytest.raises(Failed, match="cannot combine --flaky"):
        _store_tasks.show_flow(clone, "proved", flaky=True, run="7101")
    with pytest.raises(Failed, match="cannot combine --flaky"):
        _store_tasks.show_flow(clone, "proved", flaky=True, item="tests/test_a.py")
    with pytest.raises(Failed, match="cannot combine --differences"):
        _store_tasks.show_flow(clone, "proved", differences=True, flaky=True)


# --- store.show proved --flaky output ----------------------------------------


def test_store_show_proved_flaky_lists_flagged_units_and_json(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """store.show proved --flaky reports clean empty state, then flagged entries."""
    _, clone = _bare_and_clone(tmp_path)
    store = _ci_store(clone)
    monkeypatch.setattr("livery.workshop._ci_context.state_store", lambda root: store)

    assert _store_tasks.show_flow(clone, "proved", flaky=True) == [
        "  proved: no flaky units recorded"
    ]
    assert (
        json.loads(_store_tasks.show_flow(clone, "proved", flaky=True, as_json=True)[0])
        == []
    )

    plat = _plat()
    fp = "d" * 64
    assert (
        _proved.write_observations(
            clone,
            [
                _proved.Observation(
                    step="test.fake",
                    target="packages/one/tests/test_flaky.py",
                    verdict=_proved.GREEN,
                    fingerprint=fp,
                    platform=plat,
                    run="7201",
                    branch="feat/flaky",
                ),
                _proved.Observation(
                    step="test.fake",
                    target="packages/one/tests/test_flaky.py",
                    verdict=_proved.RED,
                    fingerprint=fp,
                    platform=plat,
                    run="7201",
                    branch="feat/flaky",
                ),
            ],
            base="feat-flaky",
            leg="check-ubuntu-latest-3-14",
            store=store,
        )
        == ""
    )

    lines = _store_tasks.show_flow(clone, "proved", flaky=True)
    text = "\n".join(lines)
    assert "proved (flaky): 1 record(s)" in text
    assert "test.fake@packages/one/tests/test_flaky.py" in text
    assert "[flaky]" in text
    assert "green=1 red=1" in text

    payload = json.loads(
        _store_tasks.show_flow(clone, "proved", flaky=True, as_json=True)[0]
    )
    assert len(payload) == 1
    assert payload[0]["unit"] == "test.fake@packages/one/tests/test_flaky.py"
    assert payload[0]["counts"]["green"] == 1
    assert payload[0]["counts"]["red"] == 1
