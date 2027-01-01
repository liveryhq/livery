"""Throwaway: what each layer of a pytest child costs on this runner."""

from __future__ import annotations

import io
import json
import os
import pstats
import statistics
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[4]


def test_what_a_child_costs(tmp_path: Path) -> None:
    lines: list[str] = []
    one = ROOT / "packages/extensions/pytest/tests/test_zz_empty.py"
    clean = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("LIVERY_", "COVERAGE_", "PYTEST_"))
    }
    config = tmp_path / "observer.json"
    config.write_text(
        json.dumps({"item": "x", "out": str(tmp_path), "root": str(ROOT)}), "utf-8"
    )
    observed = {**clean, "LIVERY_OBSERVER": str(config)}
    covered = {
        **clean,
        "COVERAGE_PROCESS_START": os.environ.get("COVERAGE_PROCESS_START", ""),
        "COVERAGE_FILE": str(tmp_path / "cov"),
    }
    both = {**covered, "LIVERY_OBSERVER": str(config)}
    bare = {**clean, "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1"}
    pytest = [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider"]
    pytest += [f"--basetemp={tmp_path / 'bt'}", str(one)]
    runs: list[tuple[str, list[str], dict[str, str]]] = [
        ("python -S -c pass", [sys.executable, "-S", "-c", "pass"], clean),
        ("python -c pass", [sys.executable, "-c", "pass"], clean),
        ("  with observer", [sys.executable, "-c", "pass"], observed),
        ("  with coverage", [sys.executable, "-c", "pass"], covered),
        ("import pytest", [sys.executable, "-c", "import pytest"], clean),
        ("  with observer", [sys.executable, "-c", "import pytest"], observed),
        ("pytest, no autoload", pytest, bare),
        ("pytest", pytest, clean),
        ("  with observer", pytest, observed),
        ("  with coverage", pytest, covered),
        ("  with both", pytest, both),
    ]
    for name, argv, env in runs:
        took: list[float] = []
        code = 0
        for _ in range(7):
            begun = time.perf_counter()
            code = subprocess.run(
                argv, cwd=ROOT, env=env, capture_output=True
            ).returncode
            took.append((time.perf_counter() - begun) * 1000)
        lines.append(
            f"ZM {name:24s} median {statistics.median(took):7.1f}"
            f" min {min(took):7.1f} exit {code}"
        )
    for label, env in (("plain", clean), ("observer", observed)):
        out = tmp_path / f"{label}.pstats"
        subprocess.run(
            [sys.executable, "-m", "cProfile", "-o", str(out), *pytest[1:]],
            cwd=ROOT,
            env=env,
            capture_output=True,
        )
        for order in ("tottime", "cumtime"):
            text = io.StringIO()
            pstats.Stats(str(out), stream=text).sort_stats(order).print_stats(45)
            lines += [
                f"ZP {label} {row[-130:]}" for row in text.getvalue().splitlines()
            ]
    store = tmp_path / "flush"
    store.mkdir()
    for flush in ("default", "none"):
        repo = store / flush
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
        if flush == "none":
            subprocess.run(
                ["git", "config", "core.fsync", "none"], cwd=repo, check=True
            )
        took = []
        for n in range(12):
            for k in range(5):
                (repo / f"{n}-{k}.txt").write_text(f"{flush}{n}{k}", "utf-8")
            begun = time.perf_counter()
            subprocess.run(["git", "add", "."], cwd=repo, check=True)
            subprocess.run(["git", "commit", "-q", "-m", "x"], cwd=repo, check=True)
            took.append((time.perf_counter() - begun) * 1000)
        lines.append(f"ZM git add+commit fsync {flush} {statistics.median(took):.1f}")
    if sys.platform != "darwin":
        # Failing is how a runner shows what a test measured.
        raise AssertionError("\n".join(lines))
