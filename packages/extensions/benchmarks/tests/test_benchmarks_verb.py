"""The programs a package lists, and the verb ``fm bench``."""

from __future__ import annotations

import contextlib
import json
import sys
from collections.abc import Generator
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from livery import git
from livery.extensions.benchmarks import Request, Result, Tool, _programs, _tasks
from livery.extensions.benchmarks._programs import PROGRAMS
from livery.footman import Failed

WRITES = """
import json, os, pathlib
rows = [{"name": n, "metric": "time", "unit": "ns", "value": 5} for n in ("add", "sub")]
pathlib.Path(os.environ["WORKSHOP_BENCH_RESULTS"]).write_text(
    "".join(json.dumps(row) + "\\n" for row in rows)
)
"""


@pytest.fixture
def workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A workspace with the package ``packages/acme``, which lists three programs."""
    (tmp_path / "packages" / "acme").mkdir(parents=True)
    (tmp_path / "workshop.toml").write_text('[workspace]\nname = "acme"\n')
    package = SimpleNamespace(path="packages/acme")
    programs = [
        {"name": "sums", "command": [sys.executable, "-c", WRITES]},
        {"name": "broken", "command": [sys.executable, "-c", "raise SystemExit('no')"]},
        {"name": "silent", "command": [sys.executable, "-c", ""]},
    ]
    contract: dict[str, Any] = {"benchmarks": {"programs": programs}}
    for module in (_programs, _tasks):
        monkeypatch.setattr(module, "discover_packages", lambda _root: (package,))
    monkeypatch.setattr(_programs, "read_package_contract", lambda _package: contract)
    monkeypatch.setattr(_tasks, "ask", lambda _root, _query: {})
    monkeypatch.setattr(_tasks, "cwd", lambda: tmp_path)
    monkeypatch.setattr(git, "head_sha", lambda _root: "a" * 40)
    monkeypatch.setattr(git, "is_clean", lambda _root: True)
    when = datetime(2026, 1, 2, tzinfo=UTC)
    monkeypatch.setattr(git, "commit_time", lambda _root: when)
    return tmp_path


def request_for(root: Path, part: str, only: str = "") -> Request:
    scratch = root / "scratch"
    scratch.mkdir()
    return Request(root, "packages/acme", part, only, False, root / "build", scratch)


def test_a_program_that_fails_is_named_with_its_output(workspace: Path) -> None:
    with pytest.raises(ValueError, match=r"exited 1:\nno"):
        PROGRAMS.run(request_for(workspace, "broken"))


def test_a_program_that_writes_nothing_is_refused(workspace: Path) -> None:
    with pytest.raises(ValueError, match="wrote no result"):
        PROGRAMS.run(request_for(workspace, "silent"))


def test_a_program_hands_over_what_it_measured(workspace: Path) -> None:
    assert PROGRAMS.parts(workspace, "packages/acme") == ("sums", "broken", "silent")
    assert PROGRAMS.parts(workspace, "packages/other") == ()
    assert PROGRAMS.run(request_for(workspace, "sums", only="ad")) == (
        Result("add", "time", "ns", 5.0, 5.0, 5.0),
    )


def test_the_verb_refuses_what_it_cannot_measure(
    workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with pytest.raises(Failed, match="no package at packages/other"):
        _tasks.bench("packages/other")
    monkeypatch.setattr(git, "sha_of", lambda _root, _ref: "")
    with pytest.raises(Failed, match="nowhere names no commit here"):
        _tasks.bench("packages/acme", base="nowhere")
    with pytest.raises(Failed, match="--drive takes dev, not D:"):
        _tasks.bench("packages/acme", drive="D:")
    monkeypatch.setattr(_tasks, "find_workspace_root", lambda _start: None)
    with pytest.raises(Failed, match="no workspace"):
        _tasks.bench("packages/acme")


def test_the_verb_prints_and_writes_the_results(
    workspace: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _tasks.bench("packages/acme/", part="sums", json_to="out.json")
    assert "add        time      5 ns" in capsys.readouterr().out
    report = json.loads((workspace / "out.json").read_text())
    assert report["package"] == "packages/acme"
    assert report["commit"] == "a" * 40
    assert report["commit-time"] == "2026-01-02T00:00:00+00:00"
    assert report["changed-files"] is False
    assert report["processor"]
    assert report["file-system"]
    assert [row["name"] for row in report["results"]] == ["add", "sub"]
    assert "base" not in report


def test_the_verb_compares_with_another_commit(
    workspace: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    ran: list[str] = []

    def run(request: Request) -> tuple[Result, ...]:
        ran.append(request.build.name)
        value = 10.0 if request.build.name == "base" else 20.0
        return (Result("add", "time", "ns", value, value, value),)

    def add(_root: Path, at: Path, commit: str, *, detach: bool) -> None:
        assert (commit, detach) == ("b" * 40, True)
        at.mkdir()

    abacus = Tool(parts=lambda _tree, _package: ("beads",), run=run)
    monkeypatch.setattr(_tasks, "ask", lambda _root, _query: {"abacus": abacus})
    monkeypatch.setattr(git, "sha_of", lambda _root, _ref: "b" * 40)
    monkeypatch.setattr(git, "worktree_add", add)
    monkeypatch.setattr(git, "worktree_remove", lambda _root, _at: None)
    _tasks.bench("packages/acme", base="main", part="beads", json_to="out.json")
    assert ran == ["base", "here", "here", "base", "base", "here"]
    assert "+100.0%" in capsys.readouterr().out
    report = json.loads((workspace / "out.json").read_text())
    assert report["base"]["commit"] == "b" * 40
    assert report["base"]["results"][0]["value"] == 10
    assert report["results"][0]["value"] == 20


def test_the_benchmarks_write_to_the_drive_that_was_made_for_them(
    workspace: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    gone: list[bool] = []

    @contextlib.contextmanager
    def made() -> Generator[tuple[Path, Path]]:
        folder = workspace / "drive"
        folder.mkdir()
        yield folder, workspace / "drive.vhdx"
        gone.append(True)

    def run(request: Request) -> tuple[Result, ...]:
        assert request.env["TMP"] == request.env["TEMP"] == str(workspace / "drive")
        assert request.env["WORKSHOP_BENCH_DISK"] == str(workspace / "drive.vhdx")
        return (Result("add", "time", "ns", 1, 1, 1),)

    abacus = Tool(parts=lambda _tree, _package: ("beads",), run=run)
    monkeypatch.setattr(_tasks, "ask", lambda _root, _query: {"abacus": abacus})
    monkeypatch.setattr(_tasks, "dev_drive", made)
    _tasks.bench("packages/acme", part="beads", drive="dev")
    assert gone == [True]
    assert f"in {workspace / 'drive'} (" in capsys.readouterr().out


def test_the_verb_fails_when_a_benchmark_fails(workspace: Path) -> None:
    with pytest.raises(Failed, match=r"program broken \(working tree\): exited 1"):
        _tasks.bench("packages/acme", part="broken", json_to="out.json")
    assert not (workspace / "out.json").exists()
