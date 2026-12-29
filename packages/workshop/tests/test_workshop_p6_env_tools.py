"""Regression tests for Phase P6: env-mode tools, uv.lock sync, and standalone mypy."""

from __future__ import annotations

import io
import sys
import zipfile
from pathlib import Path

import pytest

from livery.strongroom import Store as ObjectStore
from livery.strongroom import digest_of
from livery.toolroom import (
    Artifact,
    Layout,
    Lock,
    Record,
    RecordDelta,
    Surface,
    _engine,
)
from livery.workshop import (
    _ci_generate,
    _env_tasks,
    _sync,
    _tool_tasks,
    _tools,
    _words,
    store_home,
    tool_receipts,
)
from workshop_hosts import (  # noqa: F401
    HERE,
    HOSTS,
    lock_for_this_host,
    no_graph_resolution,
)
from workshop_installed import skip_unless_installed


def _zip(members: dict[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, data in members.items():
            archive.writestr(name, data)
    return buffer.getvalue()


def _exe(name: str) -> str:
    return f"{name}.exe" if sys.platform == "win32" else name


def _read(*versions: str) -> tuple[RecordDelta, ...]:
    first = Surface(
        ("Linux",),
        1,
        "A tool.",
        {
            "": {
                "help": "",
                "wraps": False,
                "positional": "any",
                "lead": "",
                "options": {},
            }
        },
    )
    return tuple(
        RecordDelta(n, v, "", surface=first if n == 1 else Surface(("Linux",), 1))
        for n, v in enumerate(versions, start=1)
    )


def _setup_env_workspace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[Path, Path]:
    """Create a workspace with pytest, coverage, docs, and mypy extensions."""
    skip_unless_installed("pytest", "coverage", "docs", "mypy", "python")
    root = tmp_path / "ws"
    (root / "packages" / "pkg").mkdir(parents=True)
    (root / "packages" / "pkg" / "workshop.toml").write_text(
        'name = "acme-pkg"\n', encoding="utf-8"
    )
    (root / "packages" / "pkg" / "pyproject.toml").write_text(
        '[project]\nname = "acme-pkg"\n', encoding="utf-8"
    )
    (root / "workshop.toml").write_text(
        "[workspace]\n"
        'name = "acme"\n'
        'namespace = "acme"\n'
        'authors = [{ name = "Acme", email = "dev@acme.test" }]\n'
        'copyright-year = "2026"\n'
        'extensions = ["pytest", "coverage", "docs", "mypy", "python"]\n\n'
        "[toolroom]\n"
        'index = "records"\n'
        'sources = ["mirror"]\n'
        'requires = ["pytest", "coverage", "zensical", "mypy"]\n',
        encoding="utf-8",
    )
    records = root / "records"
    py_payload = _zip({"bin/python3": b"#!/bin/sh\necho python\n"})
    py_digest = digest_of(py_payload)
    uv_payload = _zip({"uv": b"#!/bin/sh\necho uv\n"})
    uv_digest = digest_of(uv_payload)
    Record(
        "python",
        kind="download",
        hosts=HOSTS,
        layout=Layout(entry_points=("bin/python3",), paths=("bin",)),
        deltas=(
            RecordDelta(
                1,
                "3.14.0",
                "",
                {
                    host: Artifact(f"https://x/python/{host}.zip", py_digest.encoded)
                    for host in HOSTS
                },
            ),
        ),
    ).save(records)
    Record(
        "uv",
        kind="download",
        hosts=HOSTS,
        layout=Layout(entry_points=("uv",), paths=(".",)),
        deltas=(
            RecordDelta(
                1,
                "0.11.0",
                "",
                {
                    host: Artifact(f"https://x/uv/{host}.zip", uv_digest.encoded)
                    for host in HOSTS
                },
            ),
        ),
    ).save(records)
    mirror = ObjectStore.create(root / "mirror")
    mirror.put(py_payload)
    mirror.put(uv_payload)
    Record("pytest", kind="pypi", deltas=_read("9.1.1", "9.2.0")).save(records)
    Record("coverage", kind="pypi", deltas=_read("7.16.2", "7.18.0")).save(records)
    Record("zensical", kind="pypi", deltas=_read("0.0.59", "0.1.5")).save(records)
    Record("mypy", kind="pypi", deltas=_read("2.4.0", "2.4.1")).save(records)
    (root / "uv.lock").write_text(
        "version = 1\n\n"
        '[[package]]\nname = "pytest"\nversion = "9.1.1"\n\n'
        '[[package]]\nname = "coverage"\nversion = "7.16.2"\n\n'
        '[[package]]\nname = "zensical"\nversion = "0.0.59"\n',
        encoding="utf-8",
    )
    venv_bin = root / ".venv" / ("Scripts" if sys.platform == "win32" else "bin")
    venv_bin.mkdir(parents=True)
    for name in ("pytest", "coverage", "zensical"):
        (venv_bin / _exe(name)).write_text("#!/bin/sh\n", encoding="utf-8")

    monkeypatch.setattr("livery.workshop._tools.base_requirements", tuple)
    monkeypatch.setattr(
        "livery.workshop._extensions.workspace_root", lambda start=None: root
    )
    monkeypatch.setattr("livery.footman._context.data_dir", lambda: tmp_path / "data")
    return root, venv_bin


def test_dev_and_docs_group_tools_resolve_in_env_mode_with_zero_uv_installs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Acceptance (a): dev/docs tools use env mode, zero toolroom/uv/, no [graph]."""
    root, venv_bin = _setup_env_workspace(tmp_path, monkeypatch)

    installed_via_uv: list[list[str]] = []

    def fake_installer(argv: list[str], env: dict[str, str]) -> int:
        installed_via_uv.append(argv)
        bin_dir = Path(env["UV_TOOL_BIN_DIR"])
        bin_dir.mkdir(parents=True, exist_ok=True)
        (bin_dir / _exe("mypy")).write_text("launcher", encoding="utf-8")
        return 0

    versions = {"pytest": "9.1.1", "coverage": "7.16.2", "zensical": "0.0.59"}

    def fake_read_version(argv: list[str]) -> str:
        stem = Path(argv[0]).stem
        return f"{stem} {versions[stem]}"

    monkeypatch.setattr(_engine, "run_installer", fake_installer)
    monkeypatch.setattr(_engine, "read_version", fake_read_version)

    lock = _tools.write_lock(root)
    lock_text = (root / "toolroom.lock").read_text(encoding="utf-8")

    # pytest, coverage, zensical are env-mode at uv.lock versions with no [graph].
    for name, expected_ver in versions.items():
        assert lock.tools[name].env is True
        assert lock.tools[name].version == expected_ver
        assert lock.tools[name].graph is None
        assert f"[tools.{name}.graph]" not in lock_text

    # mypy defaults to standalone (in-venv = false), so it stays store-managed.
    assert lock.tools["mypy"].env is False
    assert lock.tools["mypy"].version == "2.4.1"

    done = _tools.materialise(root)
    assert all(m.receipt is not None for m in done)

    # Zero directories created under toolroom/uv/ for env-mode tools; only mypy uses uv.
    uv_tools_dir = store_home().uv / "tools"
    if uv_tools_dir.is_dir():
        uv_entries = [p.name for p in uv_tools_dir.iterdir()]
        assert all(name.startswith("mypy@") for name in uv_entries)
    assert len(installed_via_uv) == 1
    assert "mypy==2.4.1" in installed_via_uv[0]

    receipts = tool_receipts(root)
    for name, expected_ver in versions.items():
        rec = receipts[name]
        assert rec.source == "env"
        assert rec.kind == "pypi"
        assert rec.mode == "none"
        assert rec.version == expected_ver
        assert rec.tool_dir == str(venv_bin)
        assert _env_tasks.served_by(rec) == f"env {expected_ver}"
    assert receipts["mypy"].source == "store"
    assert receipts["mypy"].version == "2.4.1"
    assert _tools.drift(root) == {
        "coverage": "",
        "mypy": "",
        "pytest": "",
        "zensical": "",
    }


def test_updating_uv_lock_refreshes_env_tool_receipt_and_stub_on_sync(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Acceptance (b): bumping uv.lock updates env receipt and stub on sync."""
    root, venv_bin = _setup_env_workspace(tmp_path, monkeypatch)

    def fake_installer(argv: list[str], env: dict[str, str]) -> int:
        bin_dir = Path(env["UV_TOOL_BIN_DIR"])
        bin_dir.mkdir(parents=True, exist_ok=True)
        (bin_dir / _exe("mypy")).write_text("launcher", encoding="utf-8")
        return 0

    env_versions = {"pytest": "9.1.1", "coverage": "7.16.2", "zensical": "0.0.59"}

    def fake_read_version(argv: list[str]) -> str:
        stem = Path(argv[0]).stem
        return f"{stem} {env_versions[stem]}"

    monkeypatch.setattr(_engine, "run_installer", fake_installer)
    monkeypatch.setattr(_engine, "read_version", fake_read_version)

    # Initial sync writes toolroom.lock, receipts, and stubs at 9.1.1.
    _tool_tasks.sync_tools(root)
    assert tool_receipts(root)["pytest"].version == "9.1.1"
    stub_path = root / "typings" / "livery" / "tools_stubs" / "stubs" / "pytest.pyi"
    assert "Read from pytest 9.1.1" in stub_path.read_text(encoding="utf-8")

    # Simulate uv.lock updating pytest 9.1.1 -> 9.2.0 (no manual toolroom.lock edit).
    (root / "uv.lock").write_text(
        (root / "uv.lock").read_text(encoding="utf-8").replace("9.1.1", "9.2.0"),
        encoding="utf-8",
    )

    # Simulate fm sync running uv_sync (which upgrades .venv/bin/pytest to 9.2.0).
    def fake_uv_sync(at: Path, flags: tuple[str, ...]) -> tuple[str, ...]:
        _ = (at, flags)
        env_versions["pytest"] = "9.2.0"
        (venv_bin / _exe("pytest")).write_text("#!/bin/sh\n# 9.2.0\n", encoding="utf-8")
        return ()

    monkeypatch.setattr(_sync, "require_mounted", lambda *a, **kw: None)
    monkeypatch.setattr(_sync, "sweep_residue", lambda at: [])
    monkeypatch.setattr(_sync, "sync_workspace", lambda at, **kw: [])
    monkeypatch.setattr(_sync, "prepare_installs", lambda *a, **kw: lambda: None)
    monkeypatch.setattr(
        _sync, "uv_sync", lambda at, flags: lambda: fake_uv_sync(at, flags)
    )
    monkeypatch.setattr(_sync, "deliver_files", lambda *a, **kw: lambda: None)
    monkeypatch.setattr(
        "livery.workshop._forge_config.refresh_forge_config", lambda *a, **kw: None
    )
    monkeypatch.setattr(_sync, "write_generated", lambda *a, **kw: lambda: None)

    _sync.sync_checkout(root, offline=True)

    # toolroom.lock, receipt, and stub all moved to 9.2.0 automatically.
    reloaded = Lock.load(root / "toolroom.lock")
    assert reloaded.tools["pytest"].version == "9.2.0"
    assert reloaded.tools["pytest"].env is True
    assert reloaded.tools["pytest"].graph is None
    assert tool_receipts(root)["pytest"].version == "9.2.0"
    assert "Read from pytest 9.2.0" in stub_path.read_text(encoding="utf-8")


def test_python_placeholder_and_ci_subset_skip_env_mode_tools(
    tmp_path: Path,
) -> None:
    """``{python}`` expands to ``.venv`` interpreter and CI skips ``env`` tools."""
    from livery.toolroom import Locked
    from livery.workshop._steps import StepRecord

    words = _words.Words(("mypy", "--python-executable={python}", "{paths}"))
    assert words.unanswered() == ()
    rec = StepRecord(
        step="mypy",
        phase="typecheck",
        run=lambda ctx: None,
        tools=("mypy",),
        words=words,
        extension="mypy",
    )
    answers = _words._answers(rec, words, tmp_path, tmp_path, None)
    assert answers is not None
    expected_py = (
        ".venv/Scripts/python.exe" if sys.platform == "win32" else ".venv/bin/python"
    )
    assert answers["python"] == expected_py
    lines = _words.explained(rec)
    assert any("{python}: the workspace venv interpreter" in line for line in lines)

    # _finalize_subset returns "none" when all requested tools are env=True,
    # and keeps only non-env tools when mixed.
    lock = Lock(
        HOSTS,
        {
            "zensical": Locked("0.0.59", env=True),
            "node": Locked("24.21.0", env=False),
        },
    )
    assert _ci_generate._finalize_subset(("zensical",), lock) == ("none", (), "")
    mode, subset, digest = _ci_generate._finalize_subset(("zensical", "node"), lock)
    assert mode == "subset"
    assert subset == ("node",)
    assert len(digest) == 16


def test_fm_lock_runs_uv_lock_before_tools_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``fm lock`` runs ``uv lock`` before ``tools_lock`` for env tool sync."""
    order: list[str] = []
    monkeypatch.setattr(_sync, "workspace_root", lambda start=None: tmp_path)
    monkeypatch.setattr("livery.git.is_sparse_checkout", lambda at: False)
    monkeypatch.setattr(
        "livery.workshop._uv.run_uv",
        lambda *args, **kwargs: order.append(f"uv:{args[0]}"),
    )
    monkeypatch.setattr(
        "livery.workshop._tool_tasks.tools_lock",
        lambda **kwargs: order.append("tools_lock"),
    )
    _sync.lock()
    assert order == ["uv:lock", "tools_lock"]


def test_env_tools_report_and_source_drift_detection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """``_report`` tags ``(env)`` and ``drift`` catches store/env source mismatches."""
    root, venv_bin = _setup_env_workspace(tmp_path, monkeypatch)
    monkeypatch.setattr(
        _engine, "read_version", lambda argv: f"{Path(argv[0]).stem} 9.1.1"
    )
    lock = _tools.write_lock(root)
    _tool_tasks._report(lock)
    out = capsys.readouterr().out
    assert "pytest 9.1.1  (env)" in out
    assert "mypy 2.4.1\n" in out

    # Write a store receipt for env-mode pytest and an env receipt for store mypy.
    from livery.toolroom import Env, ToolReceipt

    Env.for_project(root).write_receipts(
        {
            "pytest": ToolReceipt(
                "pytest",
                "9.1.1",
                HERE,
                "pypi",
                "path",
                tool_dir=str(venv_bin),
                source="store",
            ),
            "mypy": ToolReceipt(
                "mypy",
                "2.4.1",
                HERE,
                "env",
                "none",
                tool_dir=str(venv_bin),
                source="env",
            ),
        },
        host=HERE,
    )
    said = _tools.drift(root)
    assert said["pytest"].startswith("DRIFT: receipt is from store, lock requires env")
    assert said["mypy"].startswith("DRIFT: receipt is from env, lock requires store")
