"""`fm sync --locked` changes nothing a commit holds, and the push checks the locks."""

from __future__ import annotations

import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from livery.footman import Failed
from livery.git.testing import seeded
from livery.workshop._fragment_engine import Output, apply_untracked, tracked_local
from livery.workshop._sync import stale_locks

_FAILURES = (SystemExit, Failed)


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=cwd, capture_output=True, check=True)


def _build_repository(base: Path) -> None:
    root = base / "ws"
    root.mkdir()
    _git(root, "init", "-q", "--initial-branch=main")
    (root / "local").mkdir()
    (root / "local" / "tracked.txt").write_text("committed\n")
    (root / "committed.txt").write_text("committed\n")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "seed")


def _repository(tmp_path: Path) -> Path:
    seeded(_build_repository, tmp_path)
    root = tmp_path / "ws"
    return root


OUTPUTS = (
    Output("local/tracked.txt", b"rendered\n", (), local=True),
    Output("local/mine.txt", b"rendered\n", (), local=True),
    Output("committed.txt", b"rendered\n", ()),
)


def test_a_locked_write_leaves_every_tracked_file_as_it_is(tmp_path: Path) -> None:
    root = _repository(tmp_path)
    apply_untracked(root, OUTPUTS)
    assert (root / "local" / "tracked.txt").read_text() == "committed\n"
    assert (root / "committed.txt").read_text() == "committed\n"
    assert (root / "local" / "mine.txt").read_text() == "rendered\n"


def test_a_local_output_git_tracks_is_named(tmp_path: Path) -> None:
    root = _repository(tmp_path)
    assert tracked_local(root, OUTPUTS) == ["local/tracked.txt"]
    assert tracked_local(root, OUTPUTS[2:]) == []


def test_a_workspace_without_locks_has_none_to_judge(tmp_path: Path) -> None:
    assert stale_locks(tmp_path) == []


def test_a_lock_that_is_not_current_is_named(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "uv.lock").write_text("version = 1\n")
    (tmp_path / "toolroom.lock").write_text("{}\n")
    refused = SimpleNamespace(
        code=1,
        stdout="",
        stderr=(
            "error: The lockfile at `uv.lock` needs to be updated, but"
            " `--check` was provided.\n"
        ),
    )
    monkeypatch.setattr(
        "livery.tools.uv",
        SimpleNamespace(opts=lambda **kwargs: lambda *args: refused),
    )
    monkeypatch.setattr(
        "livery.workshop._tools.lock_is_current",
        lambda root, offline=False: (False, "pytest's entry would move"),
    )
    assert stale_locks(tmp_path) == [
        "uv.lock is not current: the declarations moved past it",
        "toolroom.lock is not current (pytest's entry would move)",
    ]


def test_a_lock_uv_cannot_compare_is_not_called_stale(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "uv.lock").write_text("version = 1\n")
    offline = SimpleNamespace(
        code=2, stdout="", stderr="error: Failed to fetch: `https://pypi.org/simple`\n"
    )
    monkeypatch.setattr(
        "livery.tools.uv",
        SimpleNamespace(opts=lambda **kwargs: lambda *args: offline),
    )
    assert stale_locks(tmp_path) == [
        "uv.lock could not be checked (error: Failed to fetch: `https://pypi.org/simple`)"
    ]


def test_a_locked_sync_with_a_stale_lock_refuses_before_it_does_anything(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from livery.workshop import _sync

    root = _repository(tmp_path)

    def refused(*args: object, **kwargs: object) -> list[str]:
        raise AssertionError("a refused sync must not reach this")

    monkeypatch.setattr(_sync, "workspace_root", lambda start=None: root)
    monkeypatch.setattr(
        _sync, "stale_locks", lambda at: ["uv.lock is not current (needs updating)"]
    )
    monkeypatch.setattr(_sync, "sweep_residue", refused)
    monkeypatch.setattr(_sync, "sync_workspace", refused)
    with pytest.raises(_FAILURES) as caught:
        _sync.sync(locked=True)
    message = str(caught.value)
    assert "uv.lock is not current" in message
    assert "sync` writes the locks; commit them" in message


@pytest.mark.parametrize("mode", ["locked", "frozen"])
def test_a_locked_or_frozen_sync_moves_no_branch_and_writes_no_tracked_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    # As uv's two modes leave its lock alone, ours leave whatever a
    # commit holds; they differ only in whether the locks are judged.
    from livery.workshop import _reconcile, _shipped_files, _sync, _templates, _uv

    root = _repository(tmp_path)
    (root / "workshop.toml").write_text("[workspace]\n")
    asked: dict[str, object] = {}

    def refused(*args: object, **kwargs: object) -> None:
        raise AssertionError("a locked sync must not reach this")

    def sync_tools(at: Path, **kwargs: object) -> None:
        asked["tools"] = kwargs

    def sync_workspace(at: Path, *, local_only: bool = False) -> list[str]:
        asked["workspace"] = local_only
        return []

    def deliver(at: Path, *, local_only: bool = False) -> list[str]:
        asked["deliver"] = local_only
        return []

    def run_uv(*args: str, root: Path) -> None:
        asked["uv"] = args

    monkeypatch.setattr(_sync, "workspace_root", lambda start=None: root)
    monkeypatch.setattr(_sync, "bring_current", refused)
    monkeypatch.setattr(_sync, "continue_on_moved_code", refused)
    monkeypatch.setattr(_sync, "fetch_store_lines", lambda at: [])
    monkeypatch.setattr(_sync, "sync_workspace", sync_workspace)
    monkeypatch.setattr("livery.workshop._tool_tasks.sync_tools", sync_tools)
    monkeypatch.setattr(_uv, "run_uv", run_uv)
    monkeypatch.setattr(_shipped_files, "deliver", deliver)
    monkeypatch.setattr(_templates, "apply_generated", refused)
    monkeypatch.setattr(_reconcile, "record_receipt", lambda at: None)
    if mode == "locked":
        _sync.sync(locked=True)
    else:
        # A stale lock is no refusal here: the locks are taken as they are.
        monkeypatch.setattr(_sync, "stale_locks", refused)
        _sync.sync(frozen=True)
    assert asked["workspace"] is True and asked["deliver"] is True
    # Either way the tools install the lock as it is: a locked sync
    # judged it current before anything ran, and judges it once.
    assert asked["tools"] == {"frozen": True, "offline": False}
    assert f"--{mode}" in _args(asked["uv"])


def _args(value: object) -> tuple[str, ...]:
    assert isinstance(value, tuple)
    return tuple(str(item) for item in value)


def test_stale_locks_skips_omitted_and_defers_undeployed_tool_locks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Tool-backed lock checks skip when omitted and defer until tools deploy."""
    from types import SimpleNamespace

    from livery.workshop import (
        _extensions,
        _queries,
        _reconcile,
        _shipped_files,
        _sync,
        _templates,
        _tools,
        _uv,
    )

    root = _repository(tmp_path)
    (root / "workshop.toml").write_text("[workspace]\n", encoding="utf-8")

    calls: list[str] = []
    deployed = False
    mode = "undeployed"

    def fake_stale(at: Path) -> list[str]:
        del at
        calls.append(mode)
        if mode == "undeployed":
            _tools.undeployed("rust")
        if mode == "boom":
            raise Failed("unrelated lock error")
        if mode == "stale":
            return ["Cargo.lock is not current"]
        return []

    handler = _queries.WorkspaceLock(
        lock_file="Cargo.lock",
        manifest_name="Cargo.toml",
        write=lambda *_a, **_kw: None,
        stale=fake_stale,
        affected=lambda *_a: None,
    )
    real_answers = _queries.answers
    monkeypatch.setattr(
        _queries,
        "answers",
        lambda r, q, **kw: (
            {"rust": (handler,)}
            if q == _queries.WORKSPACE_LOCKS
            else real_answers(r, q, **kw)
        ),
    )
    monkeypatch.setattr(
        _extensions,
        "installed_declaration",
        lambda name: SimpleNamespace(tools=("rust",)) if name == "rust" else None,
    )
    monkeypatch.setattr(
        _tools,
        "try_deployed_tool",
        lambda _r, _t: Path("/bin/cargo") if deployed else None,
    )

    # 1. Skipped cleanly when WORKSHOP_SKIP_TOOLS=1 or WORKSHOP_SYNC_TOOLS omits rust.
    monkeypatch.setenv("WORKSHOP_SKIP_TOOLS", "1")
    assert stale_locks(root) == []
    assert calls == []

    monkeypatch.delenv("WORKSHOP_SKIP_TOOLS", raising=False)
    monkeypatch.setenv("WORKSHOP_SYNC_TOOLS", "ruff,ty")
    assert stale_locks(root) == []
    assert calls == []

    # 2. Inside sync_checkout(..., locked=True), undeployed tool lock defers
    #    until after sync_locked_tools, then runs and fails when stale.
    def fake_sync_tools(_r: Path, **_kw: object) -> None:
        nonlocal deployed, mode
        deployed = True
        mode = "stale"

    monkeypatch.delenv("WORKSHOP_SYNC_TOOLS", raising=False)
    monkeypatch.setattr(_sync, "sync_workspace", lambda _r, local_only=False: [])
    monkeypatch.setattr("livery.workshop._tool_tasks.sync_tools", fake_sync_tools)
    monkeypatch.setattr(_uv, "run_uv", lambda *_a, root: None)
    monkeypatch.setattr(_shipped_files, "deliver", lambda _r, local_only=False: [])
    monkeypatch.setattr(_templates, "apply_generated", lambda _r: [])
    monkeypatch.setattr(_reconcile, "record_receipt", lambda _r: None)
    with pytest.raises(_FAILURES, match=r"Cargo\.lock is not current"):
        _sync.sync_checkout(root, locked=True)
    assert calls == ["undeployed", "stale"]

    # 3. Non-undeployed Failed errors during pre-check re-raise immediately.
    calls.clear()
    deployed = False
    mode = "boom"
    with (
        pytest.raises(_FAILURES, match="unrelated lock error"),
        _sync._defer_undeployed_tool_locks(),  # pyright: ignore[reportPrivateUsage]
    ):
        stale_locks(root)
    assert calls == ["boom"]
