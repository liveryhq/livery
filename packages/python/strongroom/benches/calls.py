"""Measure what it costs to call the Rust strongroom from Python.

The crate's own benchmarks measure the work itself. This measures the calls around it:
many small ones, one that returns many bytes, and one that returns many objects.
"""

from __future__ import annotations

import json
import os
import random
import tempfile
import time
from collections.abc import Callable
from pathlib import Path

import livery.strongroom_rust as strongroom

REPEATS = 30


def measure(name: str, calls: int, work: Callable[[], object]) -> None:
    """Time *work*, which makes *calls* calls, and hand over the time for one call."""
    work()
    times: list[float] = []
    for _ in range(REPEATS):
        started = time.perf_counter_ns()
        work()
        times.append((time.perf_counter_ns() - started) / calls)
    times.sort()
    row = {
        "name": name,
        "metric": "time",
        "unit": "ns",
        "value": times[REPEATS // 2],
        "low": times[REPEATS // 4],
        "high": times[3 * REPEATS // 4],
        "samples": REPEATS,
    }
    with Path(os.environ["WORKSHOP_BENCH_RESULTS"]).open("a", encoding="utf-8") as out:
        out.write(json.dumps(row) + "\n")


def main() -> None:
    """Make a store and measure the calls on it."""
    with tempfile.TemporaryDirectory() as scratch:
        store = strongroom.Store.create(Path(scratch) / "store")
        noise = random.Random(1)
        with store.batch() as batch:
            small = [batch.put(noise.randbytes(100)) for _ in range(1000)]
            large = batch.put(noise.randbytes(16 * 1024 * 1024))
            root = batch.build_map(
                "generic", [(b"key-%05d" % n, n) for n in range(10_000)]
            )
        numbers = store.map(root)
        keys = [b"key-%05d" % n for n in range(0, 10_000, 10)]
        measure("read an object of 100 bytes", 1000, lambda: [*map(store.get, small)])
        measure("read an object of 16 MiB", 1, lambda: store.get(large))
        measure("read a key of a map", 1000, lambda: [*map(numbers.get, keys)])
        measure("list a map of 10,000 keys", 1, lambda: list(numbers.range()))


if __name__ == "__main__":
    main()
