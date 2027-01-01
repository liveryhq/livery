"""A rig under a temporary data directory, and a machine whose processes are fakes.

A lodge of `livery.lodge` keeps its state under footman's data
directory and starts its processes through the seams `_host` and `_proc`
expose: how a process starts, whether one lives, how one stops, the
forge's health and admin API, and where the binaries come from. The
`rig` fixture points the data and config directories at the test's own;
the `machine` fixture replaces every seam, so a lodge comes up, goes
down, and is removed with no process started.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Any

import pytest

from livery.forge.testing import FakeForge


def _modes_bind() -> bool:
    """Whether a directory's mode stops this process removing what it holds.

    Linux and macOS honour it for every user but root; Windows decides by
    other rules.
    """
    if sys.platform == "win32":
        return False
    return os.geteuid() != 0


#: The mark of a test that makes a directory this user may not change: it
#: runs where a directory's mode binds the process, and skips elsewhere.
modes_bind = pytest.mark.skipif(
    not _modes_bind(), reason="a directory's mode binds only a POSIX user, not root"
)


@pytest.fixture(name="rig")
def rig_fixture(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A rig under a temporary data directory, with the config directory beside it."""
    data = tmp_path / "data"
    config = tmp_path / "config"
    data.mkdir()
    config.mkdir()
    monkeypatch.setattr("livery.footman._context.data_dir", lambda: data)
    monkeypatch.setattr("livery.footman._context.config_dir", lambda: config)
    monkeypatch.setattr("livery.lodge._paths.data_dir", lambda: data)
    monkeypatch.setenv("WORKSHOP_CONFIG_CACHE_DIR", str(tmp_path / "wc-cache"))
    return data / "lodge"


class Machine:
    """The seams: processes started, alive and stopped, the health and the forge."""

    def __init__(self) -> None:
        self.spawned: list[tuple[list[str], Path]] = []
        self.pids: set[int] = set()
        self.stopped: list[int] = []
        self.next_pid = 4000
        self.forge = FakeForge()

    def spawn(
        self,
        argv: list[str],
        *,
        cwd: Path,
        log: Path,
        extra_env: dict[str, str] | None = None,
    ) -> int:
        """Record *argv* as started in *cwd*, write its log, and give it a new pid."""
        self.spawned.append((list(argv), cwd))
        self.next_pid += 1
        self.pids.add(self.next_pid)
        log.parent.mkdir(parents=True, exist_ok=True)
        log.write_text("started\n")
        return self.next_pid

    def alive(self, pid: int) -> bool:
        """Whether *pid* was started and not stopped."""
        return pid in self.pids

    def stop(self, pid: int, **kwargs: object) -> bool:
        """Record *pid* as stopped; it always goes."""
        self.stopped.append(pid)
        self.pids.discard(pid)
        return True


@pytest.fixture(name="machine")
def machine_fixture(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Machine:
    """Every seam of the lodge replaced: Gitea takes port 43210 and seeds token-abc."""
    from livery.lodge import _host as host_mod
    from livery.lodge import _lifecycle as lifecycle_mod
    from livery.lodge import _preview as preview_mod
    from livery.lodge import _proc as proc_mod

    fake = Machine()
    monkeypatch.setattr(host_mod, "SPAWN", fake.spawn)
    monkeypatch.setattr(host_mod, "ALIVE", fake.alive)
    monkeypatch.setattr(host_mod, "STOP", fake.stop)
    monkeypatch.setattr(host_mod, "HEALTHY", lambda url: True)
    monkeypatch.setattr(host_mod, "TOKEN_WORKS", lambda url, token: bool(token))
    monkeypatch.setattr(host_mod, "port_in_use", lambda port: False)
    monkeypatch.setattr(host_mod, "FORGE_FACTORY", lambda url, token: fake.forge)
    monkeypatch.setattr(host_mod, "this_host", lambda: "macos-arm64")
    monkeypatch.setattr(lifecycle_mod, "ALIVE", fake.alive)
    monkeypatch.setattr(preview_mod, "SPAWN", fake.spawn)
    monkeypatch.setattr(preview_mod, "ALIVE", fake.alive)
    monkeypatch.setattr(preview_mod, "STOP", fake.stop)
    monkeypatch.setattr(preview_mod, "HEALTHY", lambda url: True)
    monkeypatch.setattr(preview_mod, "port_in_use", lambda port, **_kw: False)
    monkeypatch.setattr(preview_mod, "free_port", lambda: 43211)
    monkeypatch.setattr(proc_mod, "ALIVE", fake.alive)
    monkeypatch.setattr(proc_mod, "STOP", fake.stop)
    binaries = tmp_path / "bin"
    binaries.mkdir()
    for name in ("gitea", "gitea-runner"):
        (binaries / name).write_text("#!/bin/sh\n")
    monkeypatch.setattr(
        host_mod,
        "SYNC_TOOLS",
        lambda _target, *, tools, **kw: {str(name): "1.0.0" for name in tools},
    )
    monkeypatch.setattr(
        host_mod,
        "BINARY",
        lambda _target, name, **kw: binaries / name.replace("_", "-"),
    )

    def cli(argv: Any, **kwargs: object) -> object:
        class _Result:
            code = 0
            stderr = ""

            def __init__(self, out: str) -> None:
                self.stdout = out

        parts = [str(part) for part in argv] if isinstance(argv, (list, tuple)) else []
        if "generate-access-token" in parts:
            return _Result("Access token was successfully created: token-abc\n")
        return _Result("")

    import livery.footman as footman

    monkeypatch.setattr(footman, "run", cli)
    monkeypatch.setattr(host_mod, "free_port", lambda: 43210)
    return fake
