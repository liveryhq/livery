"""Children of a call that get an environment of their own, or are ended.

Neither records what it reads. Such a file runs on every change to anything
footman depends on, so the tests whose reads are recorded are in
`test_context.py`.
"""

from __future__ import annotations

import os
import sys
import textwrap
from pathlib import Path

import pytest

from footman_context_rig import READ_ENV, drive, sleep_then_print
from livery.footman._context import (
    Context,
    RunFailed,
    run,
    use_context,
)
from livery.footman._params import Secret
from livery.footman._step import step


def test_run_color_merges_on_top_of_an_explicit_env():
    # env= replaces wholesale; color= then paints that replacement, so the
    # two compose instead of the last one winning outright.
    def tasks(reg):
        @reg.task
        def show():
            out = run(
                [sys.executable, "-c", READ_ENV],
                env={"NO_COLOR": "1"},
                color="always",
            )
            print(out.stdout.strip())

    _, _, results = drive(tasks, "show")
    assert "FC=1 NC=None" in results[0].steps[0].stdout


def test_a_steps_color_merges_on_top_of_its_env():
    # Same composition rule as run(): env= replaces wholesale, color= then
    # paints that replacement, so neither silently wins outright.
    def tasks(reg):
        @step
        def probe():
            print(run([sys.executable, "-c", READ_ENV]).stdout.strip())

        @reg.task
        def outer():
            probe.opts(env={"NO_COLOR": "1"}, color="always")()()

    _, _, results = drive(tasks, "outer")
    assert "FC=1 NC=None" in results[0].steps[0].stdout


def test_task_env_overrides_the_color_overlay(monkeypatch):
    # The overlay is lowest precedence: a task's own env= still wins.
    monkeypatch.delenv("FORCE_COLOR", raising=False)

    def tasks(reg):
        @reg.task
        def show():
            out = run([sys.executable, "-c", READ_ENV], env={"FORCE_COLOR": "3"})
            print(out.stdout.strip())

    _, _, results = drive(tasks, "show", force_color=True)
    assert "FC=3" in results[0].steps[0].stdout


_PRINT_PREC = "import os; print(os.environ['PREC'])"


def test_subprocess_ctx_env_beats_os_environ(monkeypatch):
    monkeypatch.setenv("PREC", "from-os")

    def tasks(reg):
        @reg.task
        def build():
            run([sys.executable, "-c", _PRINT_PREC])

    _, _, results = drive(tasks, "build", env={"PREC": "from-ctx"})
    assert results[0].steps[0].output.strip() == "from-ctx"


def test_subprocess_call_env_beats_ctx_env(monkeypatch):
    monkeypatch.setenv("PREC", "from-os")

    def tasks(reg):
        @reg.task
        def build():
            run([sys.executable, "-c", _PRINT_PREC], env={"PREC": "from-kwarg"})

    # kwarg > ctx.env > os.environ, top to bottom.
    _, _, results = drive(tasks, "build", env={"PREC": "from-ctx"})
    assert results[0].steps[0].output.strip() == "from-kwarg"


def test_a_timed_out_secret_command_redacts_too():
    from livery.footman._context import RunTimeout

    token = Secret("hunter2")

    def tasks(reg):
        @reg.task
        def login():
            run(
                [sys.executable, "-c", "import time; time.sleep(30)", token],
                timeout=0.1,
            )

    _, _, results = drive(tasks, "login")
    err = results[0].error
    assert isinstance(err, RunTimeout)
    assert "hunter2" not in str(err) and "***" in str(err)
    assert err.result.command.endswith("hunter2")


def test_a_timeout_kills_the_call_and_raises_runtimeout():
    from livery.footman._context import RunTimeout

    with use_context(Context()), pytest.raises(RunTimeout) as caught:
        run(sleep_then_print(30), timeout=0.5)

    assert isinstance(caught.value, RunFailed)  # old handlers keep working
    assert caught.value.timeout == 0.5
    result = caught.value.result
    assert result.timed_out
    assert result.code == 124  # the shell convention, not a private sentinel
    assert "timed out after 0.5s" in str(caught.value)


def test_a_timeout_under_nofail_returns_the_result():

    with use_context(Context()):
        result = run(sleep_then_print(30), timeout=0.5, nofail=True)
    assert result.timed_out
    assert result.code == 124


def test_a_missing_cwd_keeps_the_honest_os_error(tmp_path):
    from livery.footman._context import CommandNotFound

    # POSIX spells it FileNotFoundError, Windows NotADirectoryError
    # ([WinError 267]) — either way the interpreter exists and the
    # directory does not, and blaming the tool would teach the wrong fix.
    with (
        use_context(Context()),
        pytest.raises(OSError) as caught,
    ):
        run([sys.executable, "--version"], cwd=tmp_path / "nowhere")

    assert not isinstance(caught.value, CommandNotFound)


def test_a_timed_out_call_is_still_a_step_unless_it_says_otherwise():

    ctx = Context()
    with use_context(ctx):
        run(sleep_then_print(30), timeout=0.5, nofail=True)
    assert len(ctx.steps) == 1  # it happened and it failed; the receipt says so

    quiet_ctx = Context()
    with use_context(quiet_ctx):
        run(sleep_then_print(30), timeout=0.5, nofail=True, recorded=False)
    assert quiet_ctx.steps == []  # step governs reporting, never behaviour


def _await_pids(*files: Path, timeout: float = 30.0) -> list[int] | None:
    """The pids in *files*, once every one holds a whole number.

    Waiting on `exists()` is the tempting spelling and it is a race: the child
    creates the file, then writes to it, so between those two syscalls the path
    exists and reads back empty. `int("")` then fails the test for a reason
    that has nothing to do with what it tests. Parsing IS the readiness check.
    """
    import time

    deadline = time.time() + timeout
    while True:
        try:
            return [int(f.read_text()) for f in files]
        except (OSError, ValueError):
            if time.time() >= deadline:
                return None
            time.sleep(0.05)


def test_ctrl_c_reaps_the_child_a_task_was_waiting_on(tmp_path):
    """`fm` exited 130 while the thing it started kept running.

    The child is spawned into its own process group on purpose, so the
    terminal's SIGINT never reaches it and footman must reap it by hand — but
    the `finally` that unregisters it ran first, as the interrupt unwound, so
    the reaper upstairs found an empty registry.

    Driven as a real process in its own session: the bug is entirely about
    which signal reaches whom, and nothing in-process can pose that question.
    """
    import os
    import signal
    import subprocess
    import time

    if sys.platform == "win32":
        # In the body rather than a decorator: `killpg`/`SIGKILL` do not exist
        # on Windows, and the checkers read this narrowing the same way the
        # source's own `_kill_tree` relies on.
        pytest.skip("POSIX process groups and SIGINT")

    pid_file = tmp_path / "child.pid"
    (tmp_path / "tasks.py").write_text(
        textwrap.dedent(f"""
        import sys
        from livery.footman import run, task

        @task
        def slow():
            run([sys.executable, "-c",
                 "import os, time;"
                 "open({str(pid_file)!r}, 'w').write(str(os.getpid()));"
                 "time.sleep(120)"])
        """)
    )
    env = {**os.environ, "FOOTMAN_CACHE_DIR": str(tmp_path / ".cache")}
    env.pop("VIRTUAL_ENV", None)
    runner = subprocess.Popen(
        [sys.executable, "-m", "livery.footman", "slow"],
        cwd=tmp_path,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    try:
        # The runner is a cold interpreter loading a tree before the
        # task can spawn the child, and a loaded machine legitimately
        # stretches that; the deadline covers load, and a miss fails
        # with the runner's own words instead of proving nothing.
        pids = _await_pids(pid_file, timeout=120.0)
        if pids is None:
            runner.kill()
            _, stderr = runner.communicate(timeout=10)
            pytest.fail(
                "the child never started within 120s; the runner said:\n"
                + (stderr or "(nothing on stderr)")
            )
        (child,) = pids

        os.killpg(runner.pid, signal.SIGINT)  # what a terminal does
        runner.wait(timeout=30)

        gone_by = time.time() + 15
        while time.time() < gone_by:
            try:
                os.kill(child, 0)
            except ProcessLookupError:
                break
            time.sleep(0.05)
        else:
            os.kill(child, signal.SIGKILL)  # do not leak it into the suite
            pytest.fail("the child outlived the interrupt")
    finally:
        if runner.poll() is None:  # pragma: no cover - only on a regression
            runner.kill()


def test_ctrl_c_does_not_wait_out_an_in_body_parallel(tmp_path):
    """Ctrl-C during an in-body `parallel()` waited out the work it cancelled.

    The fan-out pool had no abort arm, so the interrupt unwound in the main
    thread and then blocked in the pool's `with` exit, joining workers that
    each sat in communicate() on a group-isolated child the terminal's SIGINT
    never reached. The scheduler's pool has had that arm all along; this one
    only shows when the task holding the fan-out runs on the main thread — a
    bare `fm <task>`, or any -s run — with no outer pool to save it.

    A real process, for the same reason as the sibling test above: the bug is
    about which signal reaches whom. And a hang in-process would take the
    whole suite with it.
    """
    import os
    import signal
    import subprocess
    import time

    if sys.platform == "win32":
        pytest.skip("POSIX process groups and SIGINT")

    (tmp_path / "tasks.py").write_text(
        textwrap.dedent(f"""
        import sys
        from livery.footman import parallel, run, step, task

        HERE = {str(tmp_path)!r}

        def sleeper(n):
            run([sys.executable, "-c",
                 "import os, sys, time;"
                 "open(sys.argv[1], 'w').write(str(os.getpid()));"
                 "time.sleep(120)",
                 HERE + "/child-" + str(n) + ".pid"])

        @task
        def slow():
            parallel(step(sleeper)(1), step(sleeper)(2))
        """)
    )
    env = {**os.environ, "FOOTMAN_CACHE_DIR": str(tmp_path / ".cache")}
    env.pop("VIRTUAL_ENV", None)
    runner = subprocess.Popen(
        [sys.executable, "-m", "livery.footman", "slow"],
        cwd=tmp_path,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    pid_files = [tmp_path / "child-1.pid", tmp_path / "child-2.pid"]
    children: list[int] = []
    try:
        waited = _await_pids(*pid_files)
        assert waited is not None, (
            "both children never started; the test proves nothing"
        )
        children = waited

        os.killpg(runner.pid, signal.SIGINT)  # what a terminal does
        try:
            # Well under the 120s the children sleep: a runner that waits for
            # them is the bug, and one Ctrl-C is all the user gets to press.
            runner.wait(timeout=30)
        except subprocess.TimeoutExpired:
            pytest.fail("the interrupt waited out the fan-out's children")

        gone_by = time.time() + 15
        while time.time() < gone_by:
            if not any(_alive(pid) for pid in children):
                break
            time.sleep(0.05)
        else:
            pytest.fail("a child outlived the interrupt")
    finally:
        if runner.poll() is None:  # pragma: no cover - only on a regression
            runner.kill()
        for pid in children:  # never leak a sleeper into the rest of the suite
            if _alive(pid):  # pragma: no cover - only on a regression
                os.kill(pid, signal.SIGKILL)


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True
