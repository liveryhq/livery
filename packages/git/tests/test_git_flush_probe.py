"""A throwaway measurement: what each git setting costs here. Never merged."""

from __future__ import annotations

import os
import statistics
import subprocess
import sys
import time
from collections.abc import Callable
from functools import partial
from pathlib import Path

BASE = (
    "[user]\n\tname = tester\n\temail = tester@example.invalid\n"
    "[core]\n\tautocrlf = input\n[maintenance]\n\tauto = false\n"
)
VARIANTS = {
    "default": "",
    "fsync-none": "[core]\n\tfsync = none\n",
    "one-thread": "[pack]\n\tthreads = 1\n",
    "keep-pack": "[transfer]\n\tunpackLimit = 1\n",
    "both": "[core]\n\tfsync = none\n[pack]\n\tthreads = 1\n",
}
ROUNDS = 3
STEPS = 8


def _measure(base: Path, config: Path, found: dict[str, list[float]]) -> None:
    env = {**os.environ, "GIT_CONFIG_GLOBAL": str(config), "GIT_CONFIG_NOSYSTEM": "1"}

    def git(cwd: Path, *args: str) -> None:
        subprocess.run(
            ["git", *args], cwd=cwd, env=env, check=True, capture_output=True
        )

    def timed(name: str, act: Callable[[], None]) -> None:
        start = time.perf_counter()
        act()
        found.setdefault(name, []).append((time.perf_counter() - start) * 1000)

    git(base, "init", "-q", "--bare", "-b", "main", "o.git")
    git(base, "clone", "-q", "o.git", "w")
    git(base, "clone", "-q", "o.git", "r")
    work, reader = base / "w", base / "r"
    for step in range(STEPS):
        (work / f"f{step}").write_text(str(step), encoding="utf-8")
        for name, cwd, args in (
            ("add", work, ("add", "-A")),
            ("commit", work, ("commit", "-q", "-m", "x")),
            ("push", work, ("push", "-q", "origin", "HEAD:main")),
            ("fetch", reader, ("fetch", "-q", "origin", "main")),
            ("ls-remote", reader, ("ls-remote", "origin")),
            ("update-ref", work, ("update-ref", f"refs/x/{step}", "HEAD")),
        ):
            timed(name, partial(git, cwd, *args))


def test_what_each_setting_costs(tmp_path: Path) -> None:
    """Print each command's median for each setting, taken in turns."""
    found: dict[str, dict[str, list[float]]] = {name: {} for name in VARIANTS}
    for round_ in range(ROUNDS):
        for name, extra in VARIANTS.items():
            base = tmp_path / f"{round_}-{name}"
            base.mkdir()
            config = base / "gitconfig"
            config.write_text(BASE + extra, encoding="utf-8")
            _measure(base, config, found[name])
    flush: list[float] = []
    plain: list[float] = []
    for index in range(40):
        for kept, sync in ((flush, True), (plain, False)):
            start = time.perf_counter()
            with open(tmp_path / f"s{index}{sync}", "wb") as out:
                out.write(b"x" * 200)
                if sync:
                    out.flush()
                    os.fsync(out.fileno())
            kept.append((time.perf_counter() - start) * 1000)
    lines = [
        f"{name}: "
        + ", ".join(f"{act} {statistics.median(ms):.1f}" for act, ms in acts.items())
        for name, acts in found.items()
    ]
    lines.append(
        f"file write: flushed {statistics.median(flush):.2f},"
        f" plain {statistics.median(plain):.2f}"
    )
    print("\n".join(lines))
    if sys.platform == "darwin":
        return
    raise AssertionError("PROBE ms\n" + "\n".join(lines))
