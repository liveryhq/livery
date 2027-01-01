"""Phase D4 tests for SSH transport routing through footman.run and dry-run fence."""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

from livery.extensions.ssh._contract import SshError, SshSiteTarget
from livery.extensions.ssh._transport import (
    _active_footman_run,
    _run_subprocess,
    deploy_ssh_site,
)
from livery.footman import Context, Group, use_context
from livery.footman.testing import Runner


def _make_fake_ssh_script(tmp_path: Path) -> str:
    script = tmp_path / "fake_ssh.py"
    script.write_text(
        "import sys\n"
        "data = sys.stdin.buffer.read()\n"
        "sys.stdout.write(f'received {len(data)} bytes\\n')\n",
        encoding="utf-8",
    )
    if os.name == "nt":
        wrapper = tmp_path / "fake_ssh.cmd"
        wrapper.write_text(
            f'@echo off\r\n"{sys.executable}" "{script}" %*\r\n',
            encoding="utf-8",
        )
        return str(wrapper)
    wrapper = tmp_path / "fake_ssh.sh"
    wrapper.write_text(
        f'#!/bin/sh\nexec "{sys.executable}" "{script}" "$@"\n',
        encoding="utf-8",
    )
    wrapper.chmod(0o755)
    return str(wrapper)


def test_ssh_deploy_routes_through_footman_run_without_raw_subprocess_warnings(
    tmp_path: Path,
) -> None:
    site = tmp_path / "site"
    site.mkdir()
    (site / "index.html").write_text("<h1>Hello</h1>", encoding="utf-8")
    fake_ssh = _make_fake_ssh_script(tmp_path)

    target = SshSiteTarget(
        name="docs",
        path="site",
        host="docs.example.test",
        user="deploy",
        port=22,
        remote_root="/srv/docs",
        remote_path="/srv/docs/app",
        key_env="SSH_DEPLOY_KEY",
        known_hosts="docs.example.test ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAITest",
        atomic=False,
        metadata=False,
    )

    reg = Group("root")

    @reg.task
    def deploy_live() -> None:
        res = deploy_ssh_site(site, target, environ={}, ssh_bin=fake_ssh)
        assert res.files_count == 1
        assert res.dry_run is False

    result = Runner().invoke("deploy-live", tasks=reg)
    assert result.ok, result.stderr
    assert "subprocess.Popen" not in result.stderr
    assert "unmanaged" not in result.stderr
    # Confirm footman recorded the managed ssh step rather than bypassing footman.
    assert any(
        "fake_ssh" in step.command for row in result.results for step in row.steps
    )


def test_ssh_run_subprocess_footman_dry_run_error_and_fallback_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Dry-run context refuses live SSH subprocess execution via footman.run.
    with use_context(Context(dry_run=True)):
        assert _active_footman_run() is not None
        with pytest.raises(SshError, match="refused under --dry-run"):
            _run_subprocess(
                ["ssh", "user@host", "true"],
                input_bytes=b"",
                secret_values=(),
                label="ssh",
            )

    # Missing binary inside an active Footman task raises SshError with redaction.
    missing_bin = str(tmp_path / "secret-tok-missing-ssh")
    with use_context(Context(in_task=True)):
        with pytest.raises(SshError, match="failed to execute ssh") as exc_info:
            _run_subprocess(
                [missing_bin],
                input_bytes=None,
                secret_values=("secret-tok",),
                label="ssh",
            )
        assert "secret-tok" not in str(exc_info.value)

    # Outside a task and outside dry-run, falls back to pure-stdlib subprocess.
    with use_context(Context(in_task=False, dry_run=False)):
        assert _active_footman_run() is None

    # When livery.footman is absent from sys.modules (Tier-1 isolated), returns None.
    monkeypatch.delitem(sys.modules, "livery.footman", raising=False)
    assert _active_footman_run() is None


def test_ssh_read_config_invalid_toml_and_workspace_root(tmp_path: Path) -> None:
    from livery.extensions.ssh._contract import read_ssh_config
    from livery.extensions.ssh._tasks import workspace_root
    from livery.footman import Failed

    assert workspace_root(tmp_path) is None
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "workshop.toml").write_text("broken = [toml\n", encoding="utf-8")
    assert workspace_root(ws) == ws
    with pytest.raises(Failed):
        read_ssh_config(ws)
