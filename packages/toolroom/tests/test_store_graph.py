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
    assert _graph._run_resolver([sys.executable, "-c", "pass"], tmp_path) == 0
    assert _graph._run_resolver(["/nonexistent-binary-toolroom-xyz"], tmp_path) == -1
    assert _graph._probe_version([sys.executable, "--version"]) != ""
    assert _graph._probe_version(["/nonexistent-binary-toolroom-xyz"]) == ""

    # resolve_graph dispatches both pypi and npm.
    monkeypatch.setattr(_graph, "run_resolver", lambda argv, cwd: 1)
    assert resolve_graph("ruff", "1.0.0", kind="pypi")[0] is None
    assert resolve_graph("cspell", "2.0.0", kind="npm")[0] is None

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
