"""Saving results, and the CI run that measures and saves them."""

from __future__ import annotations

import json
import tomllib
from pathlib import Path
from typing import Any

import pytest

import livery.extensions.benchmarks as benchmarks
from livery.extensions.benchmarks import _history, _tasks
from livery.footman import Failed
from livery.workshop_sdk import SdkError

REPORT: dict[str, Any] = {
    "package": "packages/acme",
    "part": "",
    "commit": "a" * 40,
    "file-system": "ext4",
    "results": [{"name": "add", "value": 1.5}],
    "base": {"commit": "b" * 40, "results": []},
}


@pytest.fixture
def report(tmp_path: Path) -> Path:
    at = tmp_path / "results.json"
    at.write_text(json.dumps(REPORT))
    return at


def test_a_file_without_results_is_refused(tmp_path: Path) -> None:
    at = tmp_path / "results.json"
    with pytest.raises(Failed, match="no results that can be read"):
        _history.save(at, "")
    for text, why in (
        ("{", "can be read"),
        ("[1]", "can be read"),
        ('{"commit": "a"}', "no package, file-system, results"),
    ):
        at.write_text(text)
        with pytest.raises(Failed, match=why):
            _history.save(at, "")


def test_a_refused_write_says_why(
    report: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(*_given: object, **_named: object) -> None:
        raise SdkError("only CI writes it", code="exec_failed")

    monkeypatch.setattr(_history, "write_series", refuse)
    with pytest.raises(Failed, match="were not saved: only CI writes it"):
        _history.save(report, "")


def test_what_was_measured_is_saved_without_what_it_was_compared_with(
    report: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    saved: dict[str, Any] = {}

    def write(series: str, rows: dict[str, Any], *, message: str) -> None:
        assert series == "benchmarks/results"
        assert message == "benchmarks of packages/acme at aaaaaaaaaaaa"
        saved.update(rows)

    monkeypatch.setattr(_history, "write_series", write)
    monkeypatch.setattr(_tasks, "cwd", lambda: report.parent)
    _tasks.bench_record("results.json", runner="ubuntu-latest")
    name = "aaaaaaaaaaaa-packages-acme-ubuntu-latest-ext4"
    assert f"saved as {name}" in capsys.readouterr().out
    assert list(saved) == [name]
    assert saved[name]["runner"] == "ubuntu-latest"
    assert saved[name]["results"] == REPORT["results"]
    assert "base" not in saved[name]


def test_one_part_has_a_row_of_its_own() -> None:
    row = {**REPORT, "runner": "windows-latest", "part": "crate/reader"}
    assert _history.row_name(row).endswith("-windows-latest-ext4-crate-reader")


def test_the_job_that_runs_the_benchmarks_has_no_write_access() -> None:
    declared = tomllib.loads(
        (Path(benchmarks.__file__).parent / "extension.toml").read_text()
    )
    jobs = declared["ci"]["jobs"]["benchmarks"]
    assert not {"access", "token", "pushes", "environment"} & set(jobs["measure"])
    assert jobs["record"]["access"] == "write"
    assert [entry.split()[0] for entry in jobs["record"]["entries"]] == ["bench.record"]
