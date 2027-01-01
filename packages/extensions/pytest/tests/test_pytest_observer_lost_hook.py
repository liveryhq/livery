"""Items whose Python children leave no record: killed, forked, or started bare.

These tests start such children themselves, so their own file leaves no
complete read-set either. They are kept apart from the observer's other
tests for that reason.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from extensions_pytest_host import (
    _bind_pytest_sdk_host as _bind_pytest_sdk_host,
)
from extensions_pytest_observer import (
    _bare_and_clone,
    _ci_store,
)
from livery.extensions.pytest import _observer, _runner
from livery.workshop._proved import item_read_set_matches


def test_a_child_that_lost_the_hook_marks_its_item_unrecorded(tmp_path: Path) -> None:
    """A Python child that strips LIVERY_OBSERVER or disables site marks unrecorded."""
    root = tmp_path / "repo"
    (root / "tests").mkdir(parents=True)
    # Case A: child launched with stripped env (no LIVERY_OBSERVER).
    test_env = root / "tests" / "test_lost_env.py"
    test_env.write_text(
        "import os, subprocess, sys\n"
        "def test_stripped_env() -> None:\n"
        '    clean = {"PATH": os.environ.get("PATH", "")}\n'
        '    if "SYSTEMROOT" in os.environ:\n'
        '        clean["SYSTEMROOT"] = os.environ["SYSTEMROOT"]\n'
        '    subprocess.run([sys.executable, "-c", "pass"], env=clean, check=True)\n',
        encoding="utf-8",
    )
    # Case B: child launched with -S (disables site.py / .pth even with env intact).
    test_nosite = root / "tests" / "test_lost_site.py"
    test_nosite.write_text(
        "import subprocess, sys\n"
        "def test_no_site() -> None:\n"
        '    subprocess.run([sys.executable, "-S", "-c", "pass"], check=True)\n',
        encoding="utf-8",
    )

    outcomes = _runner.run_items(
        root,
        ["tests/test_lost_env.py", "tests/test_lost_site.py"],
        pytest_args=("-o", "addopts="),
        max_workers=1,
    )
    assert len(outcomes) == 2
    for outcome in outcomes:
        assert outcome.verdict == "green", outcome.stdout + outcome.stderr
        assert outcome.collected and outcome.read_set is not None
        assert outcome.read_set.unrecorded is True
        matched, reason = item_read_set_matches(outcome.read_set, root)
        assert matched is False
        assert "unrecorded" in reason


def test_run_items_skips_unrecorded_item_on_second_run_when_closure_unchanged(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """An unrecorded item records a fallback digest and skips on consecutive runs."""
    from livery import git

    for marker in (
        "CI",
        "GITHUB_ACTIONS",
        "GITEA_ACTIONS",
        "GITLAB_CI",
        "WORKSHOP_SNAPSHOT",
    ):
        monkeypatch.delenv(marker, raising=False)
    _, clone = _bare_and_clone(tmp_path)
    (clone / "workshop.toml").write_text(
        '[workspace]\nname = "demo"\nextensions = []\n', encoding="utf-8"
    )
    pkg = clone / "packages" / "alpha"
    (pkg / "src").mkdir(parents=True)
    (pkg / "tests").mkdir(parents=True)
    (pkg / "workshop.toml").write_text(
        'name = "demo-alpha"\n\n[tests]\nselection = "on"\n',
        encoding="utf-8",
    )
    (pkg / "src" / "alpha.py").write_text("ALPHA = 1\n", encoding="utf-8")
    (pkg / "tests" / "test_isolated_child.py").write_text(
        "import os, subprocess, sys\n\n"
        "def test_isolated_flag() -> None:\n"
        "    clean = {'PATH': os.environ.get('PATH', '')}\n"
        "    res = subprocess.run(\n"
        "        [sys.executable, '-S', '-c', 'pass'], env=clean, check=True\n"
        "    )\n"
        "    assert res.returncode == 0\n",
        encoding="utf-8",
    )
    other = clone / "packages" / "beta"
    (other / "src").mkdir(parents=True)
    (other / "workshop.toml").write_text('name = "demo-beta"\n', encoding="utf-8")
    (other / "src" / "beta.py").write_text("BETA = 1\n", encoding="utf-8")
    git.run(clone, "add", ".")
    git.run(clone, "commit", "-m", "chore: seed alpha and beta")
    git.run(clone, "push", "origin", "main")

    store = git.StateStore(
        clone,
        in_ci=False,
        identity=_ci_store(clone).identity,
        snapshot_variable="WORKSHOP_SNAPSHOT",
    )
    monkeypatch.setattr("livery.workshop._ci_context.state_store", lambda root: store)
    item = "packages/alpha/tests/test_isolated_child.py"

    # First run: executes, marks unrecorded=True, and records fallback_fingerprint.
    outcomes1 = _runner.run_items(
        clone,
        [item],
        pytest_args=("-o", "addopts="),
        max_workers=1,
        record=True,
        select=True,
        local=True,
        store=store,
    )
    assert len(outcomes1) == 1
    assert outcomes1[0].verdict == "green"
    assert outcomes1[0].read_set is not None
    assert outcomes1[0].read_set.unrecorded is True
    assert outcomes1[0].read_set.fallback_fingerprint

    # Second run (even after editing unrelated packages/beta): skips with 0 re-runs!
    (other / "src" / "beta.py").write_text("BETA = 2\n", encoding="utf-8")
    capsys.readouterr()
    outcomes2 = _runner.run_items(
        clone,
        [item],
        pytest_args=("-o", "addopts="),
        max_workers=1,
        record=True,
        select=True,
        local=True,
        store=store,
    )
    assert outcomes2 == ()
    assert "skipping 1 proved item(s)" in capsys.readouterr().out

    # Editing packages/alpha itself invalidates the closure fallback and re-runs!
    (pkg / "src" / "alpha.py").write_text("ALPHA = 2\n", encoding="utf-8")
    outcomes3 = _runner.run_items(
        clone,
        [item],
        pytest_args=("-o", "addopts="),
        max_workers=1,
        record=True,
        select=True,
        local=True,
        store=store,
    )
    assert len(outcomes3) == 1 and outcomes3[0].verdict == "green"


def test_terminated_child_and_forked_child_mark_unrecorded(tmp_path: Path) -> None:
    """Terminated Python children and os.fork() children both set unrecorded=True."""
    root = tmp_path / "repo"
    (root / "tests").mkdir(parents=True)

    # 1. Terminated child: writes alive-*.flag at startup, killed before atexit flush.
    term_test = root / "tests" / "test_terminated_child.py"
    term_test.write_text(
        "import subprocess, sys, time\n"
        "def test_killed_server() -> None:\n"
        "    proc = subprocess.Popen(\n"
        '        [sys.executable, "-c", "import time; print(\'ready\', flush=True);'
        ' time.sleep(60)"],\n'
        "        stdout=subprocess.PIPE,\n"
        "        text=True,\n"
        "    )\n"
        "    assert proc.stdout is not None\n"
        '    assert proc.stdout.readline().strip() == "ready"\n'
        "    proc.kill()\n"
        "    proc.wait(timeout=10)\n",
        encoding="utf-8",
    )

    items = ["tests/test_terminated_child.py"]
    if hasattr(os, "fork"):
        fork_test = root / "tests" / "test_forked_child.py"
        fork_test.write_text(
            "import os\n"
            "def test_fork_os_exit() -> None:\n"
            "    pid = os.fork()\n"
            "    if pid == 0:\n"
            "        os._exit(0)\n"
            "    os.waitpid(pid, 0)\n",
            encoding="utf-8",
        )
        items.append("tests/test_forked_child.py")

    outcomes = _runner.run_items(
        root,
        items,
        pytest_args=("-o", "addopts="),
        max_workers=1,
    )
    assert len(outcomes) == len(items)
    for outcome in outcomes:
        assert outcome.verdict == "green", outcome.stdout + outcome.stderr
        assert outcome.read_set is not None
        assert outcome.read_set.unrecorded is True

    # Direct unit test of fork audit event + alive-without-proc on all platforms.
    out_fork = tmp_path / "out_fork"
    out_fork.mkdir()
    obs = _observer._ProcessObserver(root, out_fork)
    obs.write_alive()
    obs.audit("os.fork", ())
    assert obs.forked is True
    assert list(out_fork.glob("forked-*.flag"))
    obs.flush()
    raw_fork = _observer.collect_raw_reads(
        out_fork, root, "tests/test_terminated_child.py"
    )
    assert raw_fork.unrecorded is True

    out_alive_only = tmp_path / "out_alive_only"
    out_alive_only.mkdir()
    (out_alive_only / "alive-10-1.flag").write_text("1", encoding="utf-8")
    (out_alive_only / "alive-20-10.flag").write_text("1", encoding="utf-8")
    (out_alive_only / "proc-10-1.json").write_text(
        json.dumps(
            {
                "pid": 10,
                "ppid": 1,
                "files": [],
                "dirs": [],
                "native-tools": [],
                "lost-child-hook": False,
                "spawned-python-children": 1,
            }
        ),
        encoding="utf-8",
    )
    raw_alive = _observer.collect_raw_reads(
        out_alive_only, root, "tests/test_terminated_child.py"
    )
    assert raw_alive.unrecorded is True
