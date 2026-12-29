"""Lodge bootstrap passwords and runner tokens reach a profile trace as ``***``."""

from __future__ import annotations

import json
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

import livery.footman as footman
from livery.footman.testing import Runner
from livery.lodge import Lodge
from livery.lodge import _host as lodge_host

_ACTS: list[Callable[[], object]] = []

_MINTS = (
    "import sys\n"
    "if 'generate-access-token' in sys.argv:\n"
    "    print('Access token was successfully created: minted-api-token')\n"
    "elif 'generate-runner-token' in sys.argv:\n"
    "    print('minted-runner-token')\n"
)


def _traced(directory: Path, act: Callable[[], object]) -> tuple[str, list[str]]:
    tasks = directory / "tasks.py"
    tasks.write_text(
        "import sys\n"
        "from livery.footman import task\n"
        "from livery.footman._compose import plugin\n\n"
        'plugin("footman.profile")\n\n\n'
        "@task\n"
        "def act():\n"
        f"    sys.modules[{__name__!r}]._ACTS[-1]()\n",
        encoding="utf-8",
    )
    trace = directory / "fm-profile.json"
    _ACTS.append(act)
    try:
        result = Runner().invoke(
            [f"--profile={trace}", "act"], tasks=tasks, cwd=directory
        )
    finally:
        _ACTS.pop()
    assert result.ok, result.stdout + result.stderr
    text = trace.read_text(encoding="utf-8")
    events: list[dict[str, object]] = json.loads(text)["traceEvents"]
    return text, [str(event.get("name", "")) for event in events]


def test_the_lodge_seeds_password_and_runner_token_reach_a_trace_as_stars(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = Lodge("dev", tmp_path / "dev")
    target.gitea_dir.mkdir(parents=True)
    gitea, runner = tmp_path / "gitea", tmp_path / "gitea-runner"
    mints = tmp_path / "mints.py"
    mints.write_text(_MINTS, encoding="utf-8")
    real_run = footman.run

    def stand_in(cmd: Any, *args: Any, **kwargs: Any) -> footman.Result:
        if isinstance(cmd, list) and cmd and cmd[0] in (str(gitea), str(runner)):
            cmd = [sys.executable, str(mints), *cmd[1:]]
        return real_run(cmd, *args, **kwargs)

    monkeypatch.setattr(footman, "run", stand_in)
    monkeypatch.setattr(lodge_host, "SPAWN", lambda argv, **kwargs: 4001)
    monkeypatch.setattr(lodge_host, "cache_dir", lambda: tmp_path / "cache")
    monkeypatch.setattr(lodge_host, "this_host", lambda: "macos-arm64")
    url = "http://localhost:43210"

    def up() -> None:
        token = lodge_host._bootstrap_admin_token(target, gitea, url)
        assert token == "minted-api-token"
        lodge_host.start_host_gitea_runner(
            target, runner, 1, url, "minted-runner-token"
        )

    text, names = _traced(tmp_path, up)
    assert target.token == "minted-api-token"
    assert target.admin_password
    assert target.admin_password != "livery-lodge-password"
    assert target.admin_password not in text
    assert "minted-runner-token" not in text
    assert any(" --password *** " in name for name in names)
    assert any(f" register --instance {url} --token *** " in name for name in names)
