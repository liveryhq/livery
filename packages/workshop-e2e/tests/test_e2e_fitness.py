"""The strongroom comparison: refusals first, then each event on each side."""

from __future__ import annotations

import io
import json
import urllib.error
import urllib.request
import zipfile
from collections.abc import Sequence
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from livery.footman import Failed
from livery.workshop_e2e import _fitness
from livery.workshop_e2e import _fitness_events as events

_FAILURES = (SystemExit, Failed)
_SIDES = list(events.SIDES)


@pytest.fixture
def few(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make the events small."""
    monkeypatch.setattr(events, "RECORDS", 40)
    monkeypatch.setattr(events, "RECORDS_PER_SAVE", 20)
    monkeypatch.setattr(events, "DOCUMENTS", 3)


@pytest.fixture
def folder(tmp_path: Path) -> Path:
    """A folder with a program, a text and a file in a subfolder."""
    made = tmp_path / "tool"
    (made / "lib").mkdir(parents=True)
    (made / "run").write_bytes(b"#!/bin/sh\n")
    (made / "run").chmod(0o755)
    (made / "notes.txt").write_text("text")
    (made / "lib" / "large").write_bytes(bytes(range(256)) * 1000)
    return made


@pytest.fixture
def in_process(monkeypatch: pytest.MonkeyPatch, few: None) -> None:
    """Run each event in this process, where the small sizes apply."""

    def run(arguments: Sequence[str], built: Path | None = None) -> str:
        out = io.StringIO()
        with redirect_stdout(out):
            events.main(arguments)
        return out.getvalue()

    monkeypatch.setattr(_fitness, "_run_events", run)
    monkeypatch.setattr(_fitness, "build_rust", lambda _root, _into: None)


# --- refusals -----------------------------------------------------------------


class _WrongPython(events.PythonSide):
    def fetch(self, store: Path, url: str, digests: Sequence[str]) -> list[bytes]:
        return [b"wrong" for _ in super().fetch(store, url, digests)]


class _WrongRust(events.RustSide):
    def fetch(self, store: Path, url: str, digests: Sequence[str]) -> list[bytes]:
        return [b"wrong" for _ in super().fetch(store, url, digests)]


@pytest.mark.parametrize(
    ("side", "wrong"), [("python", _WrongPython), ("rust", _WrongRust)]
)
def test_a_side_that_returns_wrong_bytes_is_refused(
    side: str,
    wrong: type[events.Side],
    tmp_path: Path,
    folder: Path,
    monkeypatch: pytest.MonkeyPatch,
    in_process: None,
) -> None:
    monkeypatch.setattr(events, "SIDES", {**events.SIDES, side: wrong})
    work = tmp_path / "work"
    work.mkdir()
    with pytest.raises(_FAILURES, match=f"{side} index: wrong answer"):
        _fitness.compare(folder, ["index"], runs=1, work=work)


def test_a_rust_side_from_another_place_than_the_build_is_refused(
    tmp_path: Path, folder: Path, in_process: None
) -> None:
    work = tmp_path / "work"
    work.mkdir()
    with pytest.raises(_FAILURES, match=r"the Rust side came from .*, not from the"):
        _fitness.compare(
            folder, ["check"], runs=1, work=work, built=tmp_path / "elsewhere"
        )


def test_a_build_that_fails_says_why(tmp_path: Path) -> None:
    with pytest.raises(_FAILURES, match="building packages/python/strongroom exited"):
        _fitness.build_rust(tmp_path, tmp_path)


def test_the_build_is_unpacked_without_the_flags_of_a_test_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def build(arguments: list[str], **options: Any) -> SimpleNamespace:
        assert "RUSTFLAGS" not in options["env"]
        wheels = Path(arguments[arguments.index("--out-dir") + 1])
        wheels.mkdir()
        with zipfile.ZipFile(wheels / "one.whl", "w") as wheel:
            wheel.writestr("livery/strongroom_rust/__init__.py", "")
        return SimpleNamespace(returncode=0)

    monkeypatch.setenv("RUSTFLAGS", "-Cinstrument-coverage")
    monkeypatch.setattr("subprocess.run", build)
    built = _fitness.build_rust(tmp_path, tmp_path)
    assert (built / "livery" / "strongroom_rust" / "__init__.py").is_file()


def test_an_event_that_breaks_fails_with_its_error(tmp_path: Path) -> None:
    with pytest.raises(_FAILURES, match=r"(?s)prepare nobody exited 1:.*KeyError"):
        _fitness._run_events(["prepare", "nobody", str(tmp_path), str(tmp_path)])


def test_an_unknown_event_is_refused_by_the_command_and_by_the_process(
    tmp_path: Path, folder: Path, few: None
) -> None:
    with pytest.raises(_FAILURES, match="no event 'dance': use one of save, place,"):
        _fitness.ci_fitness(event="dance")
    side = events.PythonSide()
    events.prepare(side, tmp_path, folder)
    with pytest.raises(ValueError, match="no event 'dance'"):
        events.measure(
            side, "dance", base=tmp_path, scratch=tmp_path, folder=folder, url=""
        )


def test_no_runs_a_missing_folder_and_a_missing_compiler_are_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with pytest.raises(_FAILURES, match="--runs must be 1 or more"):
        _fitness.ci_fitness(runs=0)
    with pytest.raises(_FAILURES, match="nowhere is not a folder"):
        _fitness.ci_fitness(folder=str(tmp_path / "nowhere"))
    monkeypatch.setattr("shutil.which", lambda _name: None)
    with pytest.raises(_FAILURES, match="no rustc on PATH"):
        _fitness.compiler_folder()


def test_the_server_answers_404_and_ranges_and_counts_both(tmp_path: Path) -> None:
    (tmp_path / "file").write_bytes(b"0123456789")
    with _fitness.serve(tmp_path) as server:
        url = f"http://127.0.0.1:{server.server_port}"
        with pytest.raises(urllib.error.HTTPError, match="404"):
            urllib.request.urlopen(f"{url}/absent")
        for wanted, body in (("bytes=2-4", b"234"), ("bytes=7-", b"789")):
            request = urllib.request.Request(f"{url}/file", headers={"Range": wanted})
            with urllib.request.urlopen(request) as answer:
                assert (answer.status, answer.read()) == (206, body)
        with urllib.request.urlopen(f"{url}/file") as answer:
            assert (answer.status, answer.read()) == (200, b"0123456789")
        assert server.requests == 4


def test_a_changed_folder_has_another_digest(folder: Path) -> None:
    before = events.folder_digest(folder)
    (folder / events.VIEW_MARKER).write_text("the mark of a store is not a change")
    assert events.folder_digest(folder) == before
    (folder / "notes.txt").write_text("other")
    assert events.folder_digest(folder) != before


def test_output_that_the_console_cannot_show_is_read(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text("not toml \u010d \u2717", encoding="utf-8")
    package = tmp_path / _fitness.RUST_PACKAGE
    package.mkdir(parents=True)
    (package / "pyproject.toml").write_text("[\u010d", encoding="utf-8")
    with pytest.raises(_FAILURES, match="\u010d"):
        _fitness.build_rust(tmp_path, tmp_path)


def test_only_the_rust_side_is_measured_on_a_disk_with_long_file_numbers(
    tmp_path: Path,
    folder: Path,
    in_process: None,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert _fitness.sides_on(folder) == _SIDES
    numbered = SimpleNamespace(stat=lambda: SimpleNamespace(st_ino=2**64))
    alone: Any = _fitness.sides_on(numbered)  # type: ignore[arg-type]
    assert alone == ["rust"]
    monkeypatch.setattr(_fitness, "sides_on", lambda _folder: ["rust"])
    _fitness.ci_fitness(runs=1, event="index", folder=str(folder), at=str(tmp_path))
    out = capsys.readouterr().out
    assert "| Read the tool index over HTTP | - |" in out
    assert "Only the Rust side was measured" in out


# --- the events ---------------------------------------------------------------


def test_both_sides_give_the_right_answer_to_every_event(
    tmp_path: Path, folder: Path, in_process: None
) -> None:
    work = tmp_path / "work"
    work.mkdir()
    rows = _fitness.compare(folder, list(_fitness.TITLES), runs=1, work=work)
    assert {(row.event, row.side) for row in rows} == {
        (event, side) for event in _fitness.TITLES for side in _SIDES
    }
    assert all(row.ms > 0 and len(row.samples) == 1 for row in rows)
    by = {(row.event, row.side): row.samples[0] for row in rows}
    for side in _SIDES:
        assert by["index", side].requests > 0
        assert by["save", side].disk > 250_000
        assert by["clean", side].disk > 0


def test_the_command_prints_a_row_per_event_and_writes_every_measurement(
    tmp_path: Path,
    folder: Path,
    in_process: None,
    capsys: pytest.CaptureFixture[str],
) -> None:
    written = tmp_path / "out.json"
    _fitness.ci_fitness(
        runs=2,
        event="check",
        folder=str(folder),
        at=str(tmp_path),
        json_to=str(written),
    )
    assert "| Check the folder that has it |" in capsys.readouterr().out
    saved = json.loads(written.read_text())
    assert [(row["side"], len(row["samples"])) for row in saved["rows"]] == [
        ("rust", 2),
        ("python", 2),
    ]
    assert not list(tmp_path.glob("fm-fitness-*"))


def test_the_report_divides_rust_by_python() -> None:
    def row(side: str, ms: float, requests: int) -> _fitness.Row:
        sample = _fitness.Sample(ms, 2_000_000, 0, requests, "")
        return _fitness.Row("index", side, (sample,))

    text = _fitness.report([row("python", 200, 9), row("rust", 50, 3)])
    assert "| 200 ms (200 to 200) | 50 ms (50 to 50) | 0.25 | 2.0 MB | 2.0 MB |" in text
    assert "rust: 3 HTTP requests" in text


def test_the_results_are_handed_over_in_the_form_fm_bench_reads(tmp_path: Path) -> None:
    samples = tuple(_fitness.Sample(ms, 10, 0, 0, "") for ms in (3.0, 1.0, 2.0))
    to = tmp_path / "results.jsonl"
    to.write_text("{}\n")
    _fitness.hand_over([_fitness.Row("place", "rust", samples)], to)
    _, time, memory = map(json.loads, to.read_text().splitlines())
    assert time == {
        "name": "Place it in a new folder (rust)",
        "metric": "time",
        "unit": "ns",
        "value": 2e6,
        "low": 1e6,
        "high": 3e6,
        "samples": 3,
    }
    assert (memory["metric"], memory["unit"], memory["value"]) == (
        "memory",
        "bytes",
        10,
    )
