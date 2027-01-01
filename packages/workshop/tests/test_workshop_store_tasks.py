"""The store's reader: refusals first, then the rows a person reads."""

from __future__ import annotations

import json
import subprocess
from datetime import datetime
from pathlib import Path

import pytest

from livery import git
from livery.workshop import _ci_context, _metrics, _store_tasks
from livery.workshop._ci_context import state_store
from workshop_installed import skip_unless_installed
from workshop_seeds import Seeds, _seed_home, pushed, seed_copier  # noqa: F401


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, capture_output=True, text=True, check=True
    ).stdout


@pytest.fixture
def work(seeds: Seeds) -> Path:
    """A clone of a bare origin, one commit on main, pushed."""
    return seeds("pushed", pushed) / "work"


@pytest.fixture(autouse=True)
def _in_ci(monkeypatch: pytest.MonkeyPatch) -> None:
    # The stamps the tests read are CI's to write; the runner's own
    # payload and refs are scrubbed so the suite reads the same on a
    # runner as on a desk.
    for name in ("GITHUB_EVENT_PATH", "GITHUB_SHA", "GITHUB_REF", "GITHUB_JOB"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("GITEA_ACTIONS", "true")
    monkeypatch.setenv("GITHUB_RUN_ID", "7")


_FAILURES = (SystemExit, Exception)


def test_an_unknown_series_names_the_known_ones(work: Path) -> None:
    with pytest.raises(
        _FAILURES, match="no series named 'nope'; the series are metrics"
    ):
        _store_tasks.show_flow(work, "nope")


def test_a_family_without_its_key_lists_its_keys_and_refuses_a_wrong_shape(
    work: Path,
) -> None:
    assert _store_tasks.show_flow(work, "run") == [
        "  run is keyed; --key=<run>,<leg> picks one of:",
        "    (none yet)",
    ]
    half = {"row.json": json.dumps({"schema": _metrics.SCHEMA, "job": "check"})}
    assert (
        git.put(state_store(work), _metrics.run_ref(_RUN, "check-a"), half, message="h")
        == ""
    )
    assert _store_tasks.show_flow(work, "run")[1:] == ["    7,check-a"]
    with pytest.raises(_FAILURES, match="keyed by run, leg; --key names 1 part"):
        _store_tasks.show_flow(work, "run", key="7")
    with pytest.raises(_FAILURES, match="metrics is not keyed; drop --key"):
        _store_tasks.show_flow(work, "metrics", key="7,check-a")


_RUN = _ci_context.RunContext("gitea", "7", "push", "refs/heads/main")


def test_an_unreadable_series_fails_with_the_stores_reason(
    work: Path, tmp_path: Path
) -> None:
    _git(work, "remote", "set-url", "origin", str(tmp_path / "gone.git"))
    with pytest.raises(_FAILURES, match="the metrics series could not be read"):
        _store_tasks.show_flow(work, "metrics")
    listed = _store_tasks.ls_flow(work)
    assert any(
        line.startswith(
            "  metrics: remote, mirrored by sync, window 1000; the metrics series"
            " could not"
        )
        for line in listed
    )
    assert (
        "  run/<run>/<leg>: remote, fetched on read, no window; could not be listed"
        in listed
    )


def test_the_sync_mirrors_the_remote_row_series_and_no_family_or_local_series(
    work: Path,
) -> None:
    """What `fetch_store` is told to mirror: a desk's gate reads these alone."""
    from livery.workshop._series import declared, mirrored, mirrored_series

    names = mirrored_series(work)
    assert names == (
        "measures",
        "metrics",
        "periodic-stamps",
        "proved/differences",
        "proved/escapes",
        "proved/trees",
        "queue/batches",
    )
    for item in declared(work):
        if isinstance(item, git.Keyed) or item.local or item.namespace:
            assert not mirrored(item) and item.name not in names
        else:
            assert mirrored(item) and item.name in names
    # An extension's series joins while it is listed; its family never does.
    skip_unless_installed("coverage")
    (work / "workshop.toml").write_text('[workspace]\nextensions = ["coverage"]\n')
    assert mirrored_series(work) == (
        "coverage/marks",
        "measures",
        "metrics",
        "periodic-stamps",
        "proved/differences",
        "proved/escapes",
        "proved/trees",
        "queue/batches",
    )


def test_ls_names_every_series_with_its_scope_window_and_count(work: Path) -> None:
    assert (
        _metrics.SERIES.put(
            state_store(work),
            {"00000000000000000007.json": {"run": "7", "jobs": {}}},
            message="seed metrics",
        )
        == ""
    )
    # A workspace that lists no extension keeping a series lists the base's.
    listed = _store_tasks.ls_flow(work)
    assert not [line for line in listed if line.startswith("  coverage")]
    # An extension's answer to store.series joins them while it is listed:
    # coverage's, a distribution of its own, while it is installed.
    skip_unless_installed("coverage")
    (work / "workshop.toml").write_text('[workspace]\nextensions = ["coverage"]\n')
    listed = _store_tasks.ls_flow(work)
    assert "  metrics: remote, mirrored by sync, window 1000; 1 row(s)" in listed
    assert "  durations/<leg>: remote, fetched on read, window 30; 0 key(s)" in listed
    assert (
        "  proved-parts/<extension>/<base>/<leg>: remote, fetched on read,"
        " no window; 0 key(s)" in listed
    )
    assert "  coverage/marks: remote, mirrored by sync, no window; 0 row(s)" in listed
    assert "  diagnostics: local, window 20; 0 row(s)" in listed


def test_show_prints_rows_newest_first_compactly_or_as_json(work: Path) -> None:
    assert (
        _metrics.SERIES.put(
            state_store(work),
            {
                "00000000000000000007.json": {
                    "forge": "gitea",
                    "run": "7",
                    "sha": "b" * 40,
                }
            },
            message="seed metrics",
        )
        == ""
    )
    junk = {"junk": "{not json"}
    assert git.put(state_store(work), _metrics.SERIES.ref, junk, message="junk") == ""
    lines = _store_tasks.show_flow(work, "metrics")
    assert lines[0] == f"  {_metrics.SERIES.ref}: 1 row(s)"
    name, written = lines[1].split()
    assert name == "00000000000000000007.json"
    assert datetime.fromisoformat(written).tzinfo is not None
    assert lines[2] == f"    forge: gitea, run: 7, sha: {'b' * 40}"
    assert lines[3] == "  junk: does not parse; skipped"
    (text,) = _store_tasks.show_flow(work, "metrics", as_json=True)
    (row,) = json.loads(text)
    assert (
        row["name"] == "00000000000000000007.json"
        and row["schema"] == 1
        and row["run"] == "7"
    )
    half = {"row.json": json.dumps({"schema": _metrics.SCHEMA, "job": "check"})}
    assert (
        git.put(state_store(work), _metrics.run_ref(_RUN, "check-a"), half, message="h")
        == ""
    )
    shown = _store_tasks.show_flow(work, "run", key="7,check-a")
    assert shown[0] == f"  {_metrics.run_ref(_RUN, 'check-a')}: 1 row(s)"
    assert shown[2] == "    job: check"


def test_show_row_and_limit_refuse_bad_inputs_and_read_local_rows_in_full(
    work: Path, tmp_path: Path
) -> None:
    from livery.workshop import _diagnostics

    # Refusals first: negative limit, combining --row and --limit,
    # --row on a keyed family without --key, and missing row on an empty series.
    with pytest.raises(_FAILURES, match="limit must be non-negative"):
        _store_tasks.show_flow(work, "diagnostics", limit=-1)
    with pytest.raises(_FAILURES, match="cannot combine --row and --limit"):
        _store_tasks.show_flow(work, "diagnostics", row="abc", limit=1)
    with pytest.raises(_FAILURES, match="run is keyed; pass --key with --row"):
        _store_tasks.show_flow(work, "run", row="row.json")
    with pytest.raises(_FAILURES, match=r"no row matching 'missing'.*series is empty"):
        _store_tasks.show_flow(work, "diagnostics", row="missing")

    # Write two local diagnostic bundles and break origin: local series
    # still read cleanly without touching the remote.
    assert (
        _diagnostics.SERIES.put(
            state_store(work),
            {
                "20261201T210000Z-feat-a-ci-failed": {
                    "branch": "feat/a",
                    "verdict": {"state": "ci-failed", "exit_code": 13},
                }
            },
            message="diag 1",
        )
        == ""
    )
    assert (
        _diagnostics.SERIES.put(
            state_store(work),
            {
                "20261201T220000Z-feat-b-stalled": {
                    "branch": "feat/b",
                    "verdict": {"state": "stalled", "exit_code": 16},
                }
            },
            message="diag 2",
        )
        == ""
    )
    _git(work, "remote", "set-url", "origin", str(tmp_path / "gone.git"))

    # Ambiguous prefix and unknown row name both refuse with useful hints.
    with pytest.raises(_FAILURES, match=r"'20261201T' matches 2 rows"):
        _store_tasks.show_flow(work, "diagnostics", row="20261201T")
    with pytest.raises(_FAILURES, match=r"no row matching 'nope'.*newest:"):
        _store_tasks.show_flow(work, "diagnostics", row="nope")

    # --row by unique prefix or exact name prints the full JSON payload.
    (full_by_prefix,) = _store_tasks.show_flow(
        work, "diagnostics", row="20261201T220000Z"
    )
    (full_by_exact,) = _store_tasks.show_flow(
        work, "diagnostics", row="20261201T220000Z-feat-b-stalled"
    )
    assert full_by_prefix == full_by_exact
    parsed = json.loads(full_by_prefix)
    assert parsed["branch"] == "feat/b"
    assert parsed["verdict"] == {"exit_code": 16, "state": "stalled"}

    # --limit caps both compact and --json listings.
    capped = _store_tasks.show_flow(work, "diagnostics", limit=1)
    assert capped[0] == "  refs/workshop-local/diagnostics: showing 1 of 2 row(s)"
    assert "feat-b-stalled" in capped[1]
    assert not any("feat-a" in line for line in capped)
    (capped_json,) = _store_tasks.show_flow(work, "diagnostics", limit=1, as_json=True)
    assert [entry["branch"] for entry in json.loads(capped_json)] == ["feat/b"]
