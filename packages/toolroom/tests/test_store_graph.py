"""Delegated tool dependency graph resolution (`pypi` PEP 751 and `npm`)."""

from __future__ import annotations

from pathlib import Path

import pytest

from livery.strongroom import digest_of
from livery.toolroom import (
    Catalogue,
    Graph,
    Lock,
    Locked,
    Record,
    RecordDelta,
    Surface,
    _graph,
    resolve_graph,
    resolve_npm_graph,
    resolve_pypi_graph,
    runtime_of,
    with_graphs,
)


def _records(directory: Path, *records: Record) -> Catalogue:
    for record in records:
        record.save(directory)
    return Catalogue.of_records(directory)


def test_resolve_pypi_graph_uses_deterministic_pylock_flags(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[list[str]] = []

    def fake_run(argv: list[str], cwd: Path) -> int:
        seen.append(argv)
        out = next(a.split("=", 1)[1] for a in argv if a.startswith("--output-file="))
        Path(out).write_bytes(b'lock-version = "1.0"\r\n')
        return 0

    monkeypatch.setattr(_graph, "run_resolver", fake_run)
    graph, why = resolve_pypi_graph(
        "pytest", "9.1.1", python_version="3.12", uv_version="0.13.0"
    )
    assert why == ""
    assert graph is not None
    assert graph.format == "pylock"
    assert graph.by == "uv 0.13.0"
    assert graph.content == 'lock-version = "1.0"\n'
    assert graph.digest == digest_of(b'lock-version = "1.0"\n')
    argv = seen[0]
    assert argv[:6] == [
        "uv",
        "pip",
        "compile",
        "--no-config",
        "--format",
        "pylock.toml",
    ]
    assert "--no-python-downloads" in argv
    assert "--universal" in argv
    assert "--no-header" in argv
    assert "--no-annotate" in argv
    assert "--python-version=3.12" in argv


def test_resolve_pypi_graph_reports_failure_and_missing_uv(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(_graph, "run_resolver", lambda argv, cwd: 2)
    graph, why = resolve_pypi_graph("pytest", "9.1.1")
    assert graph is None and "exit 2" in why

    monkeypatch.setattr(_graph, "run_resolver", lambda argv, cwd: -1)
    graph, why = resolve_pypi_graph("pytest", "9.1.1", uv="missing-uv")
    assert graph is None and "not available" in why


def test_resolve_npm_graph_and_refusals(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    graph, why = resolve_npm_graph("cspell", "2.0.0", runtime="bun")
    assert graph is None and "bun" in why

    graph, why = resolve_npm_graph("cspell", "2.0.0", node=None)
    assert graph is None and "not materialised" in why

    node_bin = tmp_path / "bin" / "node"
    node_bin.parent.mkdir(parents=True)
    node_bin.write_text("", encoding="utf-8")
    cli = tmp_path / "lib" / "node_modules" / "npm" / "bin" / "npm-cli.js"
    cli.parent.mkdir(parents=True)
    cli.write_text("", encoding="utf-8")

    def fake_run(argv: list[str], cwd: Path) -> int:
        (cwd / "package-lock.json").write_text('{"lockfileVersion": 3}\n')
        return 0

    monkeypatch.setattr(_graph, "run_resolver", fake_run)
    graph, why = resolve_npm_graph(
        "cspell", "2.0.0", node=node_bin, node_version="24.0.0"
    )
    assert why == "" and graph is not None
    assert graph.format == "npm-lock"
    assert graph.by == "node 24.0.0"
    assert graph.content == '{"lockfileVersion": 3}\n'

    monkeypatch.setattr(_graph, "run_resolver", lambda argv, cwd: 1)
    graph, why = resolve_npm_graph("cspell", "2.0.0", node=node_bin)
    assert graph is None and "exit 1" in why


def test_resolve_graph_unsupported_kind_and_with_graphs_keeps_or_relocks(
    tmp_path: Path,
) -> None:
    graph, why = resolve_graph("dotnet_coverage", "1.0.0", kind="dotnet")
    assert graph is None and "unsupported" in why

    surface = Surface(platforms=("Linux",), extractor=1, help="", verbs={})
    cat = _records(
        tmp_path,
        Record(
            "cspell",
            kind="npm",
            deltas=(RecordDelta(1, "2.0.0", "2026-01-01", {}, surface=surface),),
        ),
        Record(
            "eslint",
            kind="npm",
            deltas=(RecordDelta(1, "9.0.0", "2026-01-01", {}, surface=surface),),
        ),
        Record(
            "dotnet_coverage",
            kind="dotnet",
            deltas=(RecordDelta(1, "1.0.0", "2026-01-01", {}, surface=surface),),
        ),
    )
    assert runtime_of(cat.listed("cspell")) == "node"
    assert runtime_of(cat.listed("dotnet_coverage")) == "dotnet"

    lock = Lock(
        ("linux-x64",),
        {
            "cspell": Locked("2.0.0"),
            "eslint": Locked("9.0.0"),
            "dotnet_coverage": Locked("1.0.0"),
        },
    )
    calls: list[str] = []
    seq = [0]

    def resolver(
        package: str, version: str, **kwargs: object
    ) -> tuple[Graph | None, str]:
        calls.append(package)
        seq[0] += 1
        content = f"{package}@{version}#{seq[0]}\n"
        return Graph("npm-lock", digest_of(content.encode()), content, by="node 24"), ""

    first, notes = with_graphs(lock, cat, resolver=resolver)
    assert calls == ["cspell", "eslint"]
    assert first.tools["cspell"].graph is not None
    assert first.tools["dotnet_coverage"].graph is None
    assert len(notes) == 2

    # Second run keeps existing graphs when versions stand.
    calls.clear()
    second, _ = with_graphs(lock, cat, kept=first, resolver=resolver)
    assert calls == []
    assert second == first

    # Relocking one tool re-resolves only that tool.
    third, _ = with_graphs(lock, cat, kept=first, relock=("cspell",), resolver=resolver)
    assert calls == ["cspell"]
    assert third.tools["cspell"].graph != first.tools["cspell"].graph
    assert third.tools["eslint"].graph == first.tools["eslint"].graph


def test_graph_helpers_and_edge_branches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import sys

    surface = Surface(platforms=("Linux",), extractor=1, help="", verbs={})
    cat = _records(
        tmp_path,
        Record(
            "ruff",
            kind="pypi",
            deltas=(RecordDelta(1, "1.0.0", "2026-01-01", {}, surface=surface),),
        ),
        Record(
            "cspell",
            kind="npm",
            deltas=(RecordDelta(1, "2.0.0", "2026-01-01", {}, surface=surface),),
        ),
    )
    assert runtime_of(cat.listed("ruff")) == "python"

    # _run_resolver and _probe_version real subprocess + missing binary.
    assert _graph._run_resolver([sys.executable, "-c", "pass"], tmp_path) == (0, "")
    missing_rc, missing_err = _graph._run_resolver(
        ["/nonexistent-binary-toolroom-xyz"], tmp_path
    )
    assert missing_rc == -1 and missing_err != ""
    assert _graph._probe_version([sys.executable, "--version"]) != ""
    assert _graph._probe_version(["/nonexistent-binary-toolroom-xyz"]) == ""

    # _format_stderr_tail handles empty, multi-line, and over-200-char lines.
    assert _graph._format_stderr_tail("") == ""
    assert _graph._format_stderr_tail("   \n\t\n") == ""
    assert _graph._format_stderr_tail("first\n  final detail  \n\n") == ": final detail"
    long_line = "x" * 220
    tail = _graph._format_stderr_tail(long_line)
    assert tail == f": {'x' * 197}..."

    # resolve_graph dispatches both pypi and npm and includes stderr tails.
    node_bin = tmp_path / "bin" / "node"
    node_bin.parent.mkdir(parents=True)
    node_bin.write_text("", encoding="utf-8")
    cli_js = tmp_path / "lib" / "node_modules" / "npm" / "bin" / "npm-cli.js"
    cli_js.parent.mkdir(parents=True)
    cli_js.write_text("", encoding="utf-8")
    monkeypatch.setattr(_graph, "run_resolver", lambda argv, cwd: (1, "boom\n"))
    py_none, py_note = resolve_graph("ruff", "1.0.0", kind="pypi")
    assert py_none is None and "exit 1): boom" in py_note
    npm_none, npm_note = resolve_npm_graph("cspell", "2.0.0", node=node_bin)
    assert npm_none is None and "exit 1): boom" in npm_note
    assert resolve_graph("cspell", "2.0.0", kind="npm")[0] is None
    monkeypatch.setattr(_graph, "run_resolver", lambda argv, cwd: (-1, "missing uv"))
    uv_none, uv_note = resolve_graph("ruff", "1.0.0", kind="pypi")
    assert uv_none is None and "is not available: missing uv" in uv_note
    # Legacy int-only test seam still works cleanly.
    monkeypatch.setattr(_graph, "run_resolver", lambda argv, cwd: 1)
    assert resolve_graph("ruff", "1.0.0", kind="pypi")[1].endswith("(exit 1)")

    # with_graphs handles unknown catalogue tool, corrupted kept graph, and failure.
    bad_kept = Lock(
        ("linux-x64",),
        {
            "ruff": Locked(
                "1.0.0",
                graph=Graph("pylock", digest_of(b"other"), "mismatched"),
            ),
            "ghost": Locked("1.0.0"),
        },
    )
    out, notes = with_graphs(
        bad_kept,
        cat,
        kept=bad_kept,
        resolver=lambda *a, **k: (None, "offline"),
    )
    assert out.tools["ruff"].graph is None
    assert out.tools["ghost"] == bad_kept.tools["ghost"]
    assert any("offline" in n for n in notes)


def test_probe_version_passes_explicit_cwd_and_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`_probe_version` passes explicit `cwd` and `env` so footman's popen-inject guard allows it."""
    import subprocess

    seen: dict[str, object] = {}

    def fake_run(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        seen.update(kwargs)
        return subprocess.CompletedProcess(argv, 0, stdout="uv 0.13.12\n", stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)
    assert _graph._probe_version(["uv", "--version"]) == "0.13.12"
    assert isinstance(seen.get("cwd"), Path)
    assert isinstance(seen.get("env"), dict)
    assert seen.get("stdin") is subprocess.DEVNULL
    assert seen.get("timeout") == 5.0


def test_graph_resolution_propagates_exclude_newer_to_uv_and_npm(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`exclude_newer` passes `--exclude-newer` to uv and `--before` to npm."""
    uv_calls: list[list[str]] = []

    def fake_uv(argv: list[str], cwd: Path) -> int:
        _ = cwd
        uv_calls.append(argv)
        out = next(a.split("=", 1)[1] for a in argv if a.startswith("--output-file="))
        Path(out).write_text('lock-version = "1.0"\n', encoding="utf-8")
        return 0

    monkeypatch.setattr(_graph, "run_resolver", fake_uv)
    graph, why = resolve_pypi_graph(
        "pytest",
        "9.1.1",
        uv_version="0.13.0",
        exclude_newer="2026-11-01",
    )
    assert why == "" and graph is not None
    assert "--exclude-newer=2026-11-01T00:00:00Z" in uv_calls[0]

    # datetime (naive and UTC-aware) and blank strings normalise cleanly too.
    from datetime import UTC, datetime

    resolve_pypi_graph(
        "pytest", "9.1.1", uv_version="0.13.0", exclude_newer=datetime(2026, 11, 1)
    )
    assert "--exclude-newer=2026-11-01T00:00:00Z" in uv_calls[1]
    resolve_pypi_graph(
        "pytest",
        "9.1.1",
        uv_version="0.13.0",
        exclude_newer=datetime(2026, 11, 1, tzinfo=UTC),
    )
    assert "--exclude-newer=2026-11-01T00:00:00Z" in uv_calls[2]
    resolve_pypi_graph("pytest", "9.1.1", uv_version="0.13.0", exclude_newer="   ")
    assert not any(a.startswith("--exclude-newer=") for a in uv_calls[3])

    node_bin = tmp_path / "bin" / "node"
    node_bin.parent.mkdir(parents=True)
    node_bin.write_text("", encoding="utf-8")
    cli = tmp_path / "lib" / "node_modules" / "npm" / "bin" / "npm-cli.js"
    cli.parent.mkdir(parents=True)
    cli.write_text("", encoding="utf-8")
    npm_calls: list[list[str]] = []

    def fake_npm(argv: list[str], cwd: Path) -> int:
        npm_calls.append(argv)
        (cwd / "package-lock.json").write_text('{"lockfileVersion": 3}\n')
        return 0

    monkeypatch.setattr(_graph, "run_resolver", fake_npm)
    npm_graph, npm_why = resolve_npm_graph(
        "cspell",
        "2.0.0",
        node=node_bin,
        node_version="24.0.0",
        exclude_newer="2026-11-01",
    )
    assert npm_why == "" and npm_graph is not None
    assert "--before=2026-11-01T00:00:00Z" in npm_calls[0]

    # with_graphs forwards exclude_newer to the resolver callback.
    surface = Surface(platforms=("Linux",), extractor=1, help="", verbs={})
    cat = _records(
        tmp_path / "recs",
        Record(
            "ruff",
            kind="pypi",
            deltas=(RecordDelta(1, "1.0.0", "2026-01-01", {}, surface=surface),),
        ),
    )
    seen_cutoffs: list[object] = []

    def capture(
        package: str, version: str, **kwargs: object
    ) -> tuple[Graph | None, str]:
        _ = (package, version)
        seen_cutoffs.append(kwargs.get("exclude_newer"))
        return Graph("pylock", digest_of(b"x"), "x", by="uv"), ""

    with_graphs(
        Lock(("linux-x64",), {"ruff": Locked("1.0.0")}),
        cat,
        exclude_newer="2026-11-01",
        resolver=capture,
    )
    assert seen_cutoffs == ["2026-11-01"]


def test_resolve_bun_graph_exclude_newer_ignore_scripts_and_stderr(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Bun lockfile resolution passes `--ignore-scripts`, `--minimum-release-age`, and stderr."""
    from datetime import UTC, datetime, timedelta

    bun_bin = tmp_path / "bun"
    bun_bin.write_text("", encoding="utf-8")

    # Missing bun launcher explains why resolution was skipped.
    none_g, none_why = resolve_npm_graph("cspell", "2.0.0", runtime="bun", bun=None)
    assert none_g is None and "not materialised" in none_why

    calls: list[list[str]] = []

    def fake_bun(argv: list[str], cwd: Path, env: dict[str, str]) -> tuple[int, str]:
        _ = env
        calls.append(argv)
        (cwd / "bun.lock").write_text('{"lockfileVersion": 1}\n', encoding="utf-8")
        return 0, ""

    monkeypatch.setattr(_graph, "run_resolver", fake_bun)

    # Past aware datetime, naive datetime, and string cutoff pass --minimum-release-age.
    past_aware = datetime.now(UTC) - timedelta(days=5)
    g1, why1 = resolve_npm_graph(
        "cspell",
        "2.0.0",
        runtime="bun",
        bun=bun_bin,
        bun_version="1.2.0",
        exclude_newer=past_aware,
    )
    assert g1 is not None and why1 == "" and g1.format == "bun-lock"
    assert "--ignore-scripts" in calls[0]
    assert any(a.startswith("--minimum-release-age=") for a in calls[0])

    past_naive = (datetime.now(UTC) - timedelta(days=3)).replace(tzinfo=None)
    resolve_npm_graph(
        "cspell",
        "2.0.0",
        runtime="bun",
        bun=bun_bin,
        bun_version="1.2.0",
        exclude_newer=past_naive,
    )
    assert any(a.startswith("--minimum-release-age=") for a in calls[1])

    resolve_npm_graph(
        "cspell",
        "2.0.0",
        runtime="bun",
        bun=bun_bin,
        bun_version="1.2.0",
        exclude_newer="2020-01-01",
    )
    assert any(a.startswith("--minimum-release-age=") for a in calls[2])

    # Blank string and future datetime omit --minimum-release-age.
    resolve_npm_graph(
        "cspell",
        "2.0.0",
        runtime="bun",
        bun=bun_bin,
        bun_version="1.2.0",
        exclude_newer="   ",
    )
    assert not any(a.startswith("--minimum-release-age=") for a in calls[3])

    resolve_npm_graph(
        "cspell",
        "2.0.0",
        runtime="bun",
        bun=bun_bin,
        bun_version="1.2.0",
        exclude_newer=datetime.now(UTC) + timedelta(days=30),
    )
    assert not any(a.startswith("--minimum-release-age=") for a in calls[4])

    # Non-zero exit includes stderr tail.
    monkeypatch.setattr(
        _graph, "run_resolver", lambda *_a: (3, "bun trace\nlock failed")
    )
    fail_g, fail_why = resolve_npm_graph(
        "cspell", "2.0.0", runtime="bun", bun=bun_bin, bun_version="1.2.0"
    )
    assert fail_g is None and "exit 3): lock failed" in fail_why
