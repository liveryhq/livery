"""A throwaway measurement of git's cost on the Windows runner; never merged."""

from __future__ import annotations

import os
import shutil
import statistics
import subprocess
import sys
import time
from collections.abc import Callable
from functools import partial
from pathlib import Path

import pytest

from livery import git


def _timed(run: Callable[[], object], times: int = 15) -> str:
    taken: list[float] = []
    for _ in range(times):
        start = time.perf_counter()
        run()
        taken.append((time.perf_counter() - start) * 1000)
    return (
        f"median {statistics.median(taken):7.1f} ms  min {min(taken):7.1f}"
        f"  max {max(taken):7.1f}"
    )


@pytest.mark.skipif(
    sys.platform != "win32" or "CI" not in os.environ, reason="the Windows runner only"
)
def test_what_git_costs_on_this_runner(tmp_path: Path) -> None:
    lines: list[str] = []
    found = shutil.which("git") or ""
    lines.append(f"which git: {found}")
    lines.append(
        f"PATH git dirs: {[p for p in os.environ['PATH'].split(';') if 'git' in p.lower()]}"  # noqa: E501
    )
    lines.append(f"MSYSTEM: {os.environ.get('MSYSTEM')} HOME: {os.environ.get('HOME')}")
    lines.append(f"cpus: {os.cpu_count()}")
    root = Path(found).parent.parent
    lines.append(f"{root}: {sorted(path.name for path in root.iterdir())}")
    programs = {"which": found}
    for pattern in ("*/git.exe", "*/bin/git.exe", "*/libexec/git-core/git.exe"):
        for path in sorted(root.glob(pattern)):
            programs[str(path.relative_to(root))] = str(path)
            lines.append(f"{path.relative_to(root)} {path.stat().st_size} bytes")
    origin = tmp_path / "origin.git"
    origin.mkdir()
    work = tmp_path / "work"
    subprocess.run(
        ["git", "init", "-q", "--bare", "-b", "main"], cwd=origin, check=True
    )
    subprocess.run(
        ["git", "clone", "-q", str(origin), str(work)], check=True, capture_output=True
    )
    for key, value in (
        ("user.name", "t"),
        ("user.email", "t@e.invalid"),
        ("commit.gpgsign", "false"),
    ):
        subprocess.run(["git", "config", key, value], cwd=work, check=True)
    (work / "a.txt").write_text("a\n")
    subprocess.run(["git", "add", "-A"], cwd=work, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "a"], cwd=work, check=True)
    subprocess.run(["git", "push", "-q", "-u", "origin", "main"], cwd=work, check=True)

    flags = 0
    if sys.platform == "win32":
        flags = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW

    def start(program: str, *args: str, env: dict[str, str] | None = None) -> None:
        subprocess.run(
            [program, *args],
            cwd=work,
            capture_output=True,
            creationflags=flags,
            env=env,
            check=True,
        )

    python = sys.executable
    base = getattr(sys, "_base_executable", python)
    lines.append(
        f"python -S -c pass       {_timed(lambda: start(python, '-S', '-c', 'pass'))}"
    )
    lines.append(
        f"base python -S -c pass  {_timed(lambda: start(base, '-S', '-c', 'pass'))}"
    )
    lines.append(
        f"cmd /c exit             {_timed(lambda: start('cmd.exe', '/c', 'exit 0'))}"
    )
    for name, program in programs.items():
        if not Path(program).is_file():
            lines.append(f"{name}: no {program}")
            continue
        for args, times in (
            (("version",), 15),
            (("rev-parse", "HEAD"), 15),
            (("ls-remote", "origin"), 8),
            (("fetch", "-q", "origin", "main"), 8),
        ):
            took = _timed(partial(start, program, *args), times)
            lines.append(f"{name:16} {args[0]:10} {took}")
    lines.append(
        f"git.call rev-parse {_timed(lambda: git.call(work, 'rev-parse', 'HEAD'))}"
    )
    lines.append(f"livery.git.head_sha       {_timed(lambda: git.head_sha(work))}")
    counter = iter(range(1000))

    def push(*options: str) -> Callable[[], None]:
        def once() -> None:
            start(
                "git",
                *options,
                "push",
                "-q",
                "origin",
                f"HEAD:refs/workshop/m{next(counter)}",
            )

        return once

    lines.append(f"push                        {_timed(push(), 8)}")
    lines.append(
        f"push --no-verify hooks nul  {_timed(push('-c', 'core.hooksPath=NUL'), 8)}"
    )
    for args in (
        ("push", "-q", "origin", "HEAD:refs/workshop/traced"),
        ("fetch", "-q", "origin", "main"),
        ("ls-remote", "origin"),
    ):
        trace = tmp_path / f"{args[0]}.perf"
        env = {
            **os.environ,
            "GIT_TRACE2_PERF": str(trace),
            "GIT_TRACE2_PERF_BRIEF": "1",
        }
        start("git", *args, env=env)
        lines.append(f"--- {args[0]}")
        lines += [
            line[:200]
            for line in trace.read_text("utf-8", errors="replace").splitlines()
            if any(
                f"| {kind} " in line
                for kind in ("start", "child_start", "child_exit", "atexit", "exit")
            )
        ]
    for name, program in programs.items():
        for extra in (
            {"MSYSTEM": "MINGW64"},
            {"GIT_CONFIG_NOSYSTEM": "1"},
        ):
            direct = partial(start, program, "version", env={**os.environ, **extra})
            lines.append(f"{name} version with {extra} {_timed(direct)}")
    lines.append(
        f"stat x1000 {_timed(lambda: [os.stat(work) for _ in range(1000)], 5)}"
    )

    def files() -> None:
        for index in range(100):
            path = work / f"f{index}"
            path.write_text("x")
            path.read_text()
            path.unlink()

    lines.append(f"write, read, delete x100 {_timed(files, 5)}")
    raise AssertionError("measured:\n" + "\n".join(lines))
