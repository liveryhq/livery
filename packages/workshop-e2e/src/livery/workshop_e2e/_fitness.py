"""Compare the Rust strongroom with the pure Python one, by whole events.

`fm ci.fitness` times what our tools ask of a strongroom, such as
placing the Rust compiler in a new folder, once with each of the two.
It reports time and peak memory and gives no verdict: a person decides
from the numbers whether our tools can use the Rust one. The command
fails only when an event breaks or gives a wrong answer.

Every measurement runs in a process of its own
([livery.workshop_e2e._fitness_events][]), and the two sides take
turns, so that a slow moment of the machine reaches both. The first
turn is not counted: it fills the file cache.

This is development tooling of this repository, not part of the
workshop a project uses.
"""

from __future__ import annotations

import functools
import json
import os
import platform
import re
import shutil
import statistics
import subprocess
import sys
import tempfile
import threading
import zipfile
from collections.abc import Generator, Sequence
from contextlib import ExitStack, contextmanager
from dataclasses import asdict, dataclass
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Annotated, Any

from livery import git
from livery.footman import cwd, doc, fail
from livery.workshop_e2e import _fitness_events as events

#: What the report calls each event.
TITLES: dict[str, str] = {
    "save": "Save the Rust compiler in a new store",
    "place": "Place it in a new folder",
    "check": "Check the folder that has it",
    "index": "Read the tool index over HTTP",
    "record": "Save 5,000 proof records, 50 at a time",
    "look-up": "Look up 5,000 proof records",
    "clean": "Delete half of them and clean up",
}

DEFAULT_RUNS = 10

#: The environment variable with which `fm bench` names the file it reads results from.
RESULTS_VARIABLE = "WORKSHOP_BENCH_RESULTS"

#: The Python package of the Rust strongroom.
RUST_PACKAGE = "packages/python/strongroom"


@dataclass(frozen=True)
class Sample:
    """One measurement.

    Attributes:
        ms: The time in milliseconds.
        memory: How many bytes the event added to the peak memory.
        disk: The size of the store the event wrote, in bytes, or 0.
        requests: How many HTTP requests the event made.
        answer: What the event gave, as a digest or a word.
    """

    ms: float
    memory: int
    disk: int
    requests: int
    answer: str


@dataclass(frozen=True)
class Row:
    """The measurements of one event on one side."""

    event: str
    side: str
    samples: tuple[Sample, ...]

    @property
    def ms(self) -> float:
        """The median time in milliseconds."""
        return statistics.median(sample.ms for sample in self.samples)

    @property
    def memory(self) -> float:
        """The median of the added memory in bytes."""
        return statistics.median(sample.memory for sample in self.samples)


class _Handler(SimpleHTTPRequestHandler):
    """Serve files and byte ranges, and count the requests.

    `http.server` ignores a request for a range, and the servers that
    publish an index do not.
    """

    protocol_version = "HTTP/1.1"
    # Without this, small answers wait for a timer of the network stack.
    disable_nagle_algorithm = True

    def log_message(self, format: str, *args: Any) -> None:
        """Print nothing for each request."""

    def do_GET(self) -> None:
        """Answer with a file, or with the range of it that was asked for."""
        server = self.server
        assert isinstance(server, _Server)
        with server.lock:
            server.requests += 1
        path = Path(self.translate_path(self.path))
        if not path.is_file():
            self.send_error(404)
            return
        body = path.read_bytes()
        wanted = re.fullmatch(r"bytes=(\d+)-(\d*)", self.headers.get("Range", ""))
        if wanted is None:
            self.send_response(200)
        else:
            first = int(wanted[1])
            last = min(int(wanted[2] or len(body) - 1), len(body) - 1)
            self.send_response(206)
            self.send_header("Content-Range", f"bytes {first}-{last}/{len(body)}")
            body = body[first : last + 1]
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class _Server(ThreadingHTTPServer):
    """A server that knows how many requests it had."""

    daemon_threads = True

    def __init__(self, folder: Path) -> None:
        self.lock = threading.Lock()
        self.requests = 0
        super().__init__(
            ("127.0.0.1", 0), functools.partial(_Handler, directory=str(folder))
        )


@contextmanager
def serve(folder: Path) -> Generator[_Server]:
    """Serve *folder* on this machine while the block runs."""
    server = _Server(folder)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        thread.join()
        server.server_close()


def build_rust(root: Path, into: Path) -> Path:
    """Build the Rust strongroom of the workspace *root* and unpack it in *into*.

    The module in the environment of the workspace is no good for this:
    a test run replaces it with one that counts executed lines, which is
    slower.

    Returns:
        The folder to put on the import path.
    """
    environment = {
        name: value
        for name, value in os.environ.items()
        if name not in {"RUSTFLAGS", "CARGO_ENCODED_RUSTFLAGS", "LLVM_PROFILE_FILE"}
    }
    wheels = into / "wheels"
    done = subprocess.run(
        ["uv", "build", "--wheel", "--out-dir", str(wheels), str(root / RUST_PACKAGE)],
        cwd=root,
        env=environment,
        capture_output=True,
        # Not the encoding of the console, which on Windows lacks what uv prints.
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if done.returncode != 0:
        fail(f"building {RUST_PACKAGE} exited {done.returncode}:\n{done.stderr}")
    built = into / "site"
    for wheel in wheels.glob("*.whl"):
        with zipfile.ZipFile(wheel) as archive:
            archive.extractall(built)
    return built


def _run_events(arguments: Sequence[str], built: Path | None = None) -> str:
    """Run the event module with *arguments* and return what it printed.

    *built* is a folder whose modules come before those of the environment.
    """
    environment = dict(os.environ)
    if built is not None:
        environment["PYTHONPATH"] = str(built)
    done = subprocess.run(
        [sys.executable, "-m", events.__name__, *arguments],
        cwd=cwd(),
        env=environment,
        capture_output=True,
        # Not the encoding of the console, which on Windows lacks what uv prints.
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if done.returncode != 0:
        fail(f"{' '.join(arguments[:2])} exited {done.returncode}:\n{done.stderr}")
    return done.stdout


def measure_once(
    side: str,
    event: str,
    *,
    base: Path,
    folder: Path,
    server: _Server,
    work: Path,
    built: Path | None,
) -> Sample:
    """Measure *event* once in a new process, and remove what it wrote."""
    scratch = Path(tempfile.mkdtemp(prefix=f"{side}-{event}-", dir=work))
    already = server.requests
    try:
        raw = json.loads(
            _run_events(
                [
                    "measure",
                    side,
                    str(base),
                    str(folder),
                    event,
                    str(scratch),
                    f"http://127.0.0.1:{server.server_port}",
                ],
                built,
            )
        )
    finally:
        remove(scratch)
    return Sample(**raw, requests=server.requests - already)


def remove(folder: Path) -> None:
    """Delete *folder* with the read-only folders and files that a store places."""
    for path in [folder, *folder.rglob("*")]:
        if path.is_dir() and not path.is_symlink():
            path.chmod(0o700)
        elif os.name == "nt" and not path.is_symlink():
            path.chmod(0o600)
    shutil.rmtree(folder)


def sides_on(folder: Path) -> list[str]:
    """The sides that can save *folder*, which depends on its disk.

    The Python side writes the number of each file as 64 bits, and ReFS has
    longer ones.
    """
    if folder.stat().st_ino >= 2**64:
        return [side for side in events.SIDES if side != "python"]
    return list(events.SIDES)


def compare(
    folder: Path,
    names: Sequence[str],
    *,
    runs: int,
    work: Path,
    built: Path | None = None,
) -> list[Row]:
    """Measure the events *names* on both sides in turns.

    Args:
        folder: The folder that the save event saves.
        names: The events, as `TITLES` names them.
        runs: How often each event is counted, per side.
        work: An empty folder on the disk to measure.
        built: The folder with the Rust side, as `build_rust` returns it. The one
            in the environment when `None`.
    """
    source = work / "source"
    shutil.copytree(
        folder,
        source,
        symlinks=True,
        ignore=lambda at, _names: (
            {events.VIEW_MARKER} if Path(at) == folder else set[str]()
        ),
    )
    answers = events.expected(source)
    sides = sides_on(source)
    for side in sides:
        (work / side).mkdir()
        _run_events(["prepare", side, str(work / side), str(source)], built)
    used = json.loads((work / "rust" / "prepared.json").read_text())["module"]
    if built is not None and not Path(used).is_relative_to(built):
        fail(f"the Rust side came from {used}, not from the build in {built}")
    samples: dict[tuple[str, str], list[Sample]] = {}
    with ExitStack() as stack:
        servers = {
            side: stack.enter_context(serve(work / side / "index")) for side in sides
        }
        for event in names:
            for turn in range(runs + 1):
                # The side that goes first changes every turn.
                order = sides[:: -1 if turn % 2 else 1]
                for side in order:
                    sample = measure_once(
                        side,
                        event,
                        base=work / side,
                        folder=source,
                        server=servers[side],
                        work=work,
                        built=built,
                    )
                    if sample.answer != answers[event]:
                        fail(
                            f"{side} {event}: wrong answer {sample.answer},"
                            f" not {answers[event]}"
                        )
                    if turn:
                        samples.setdefault((event, side), []).append(sample)
    return [Row(event, side, tuple(got)) for (event, side), got in samples.items()]


def report(rows: Sequence[Row]) -> str:
    """The comparison as a table: each event with both sides, and how they differ.

    The columns of a side that was not measured have a dash.
    """
    by = {(row.event, row.side): row for row in rows}
    lines = [
        "| Event | Python | Rust | Rust / Python | Memory, Python | Memory, Rust |",
        "|---|---|---|---|---|---|",
    ]
    for event in dict.fromkeys(row.event for row in rows):
        python, rust = by.get((event, "python")), by[event, "rust"]
        lines.append(
            f"| {TITLES[event]} | {_time(python) if python else '-'} | {_time(rust)}"
            f" | {f'{rust.ms / python.ms:.2f}' if python else '-'}"
            f" | {_megabytes(python.memory) if python else '-'}"
            f" | {_megabytes(rust.memory)} |"
        )
    lines.append("")
    for row in rows:
        disk, requests = row.samples[-1].disk, row.samples[-1].requests
        notes = [f"store {_megabytes(disk)}"] if disk else []
        notes += [f"{requests} HTTP requests"] if requests else []
        if notes:
            lines.append(f"- {TITLES[row.event]}, {row.side}: {', '.join(notes)}")
    return "\n".join(lines)


def hand_over(rows: Sequence[Row], to: Path) -> None:
    """Append *rows* to the file that `fm bench` reads results from."""
    with to.open("a", encoding="utf-8") as file:
        for row in rows:
            for metric, unit, values in (
                ("time", "ns", [sample.ms * 1e6 for sample in row.samples]),
                ("memory", "bytes", [sample.memory for sample in row.samples]),
            ):
                result = {
                    "name": f"{TITLES[row.event]} ({row.side})",
                    "metric": metric,
                    "unit": unit,
                    "value": statistics.median(values),
                    "low": min(values),
                    "high": max(values),
                    "samples": len(values),
                }
                file.write(json.dumps(result) + "\n")


def _time(row: Row) -> str:
    low = min(sample.ms for sample in row.samples)
    high = max(sample.ms for sample in row.samples)
    return f"{row.ms:.0f} ms ({low:.0f} to {high:.0f})"


def _megabytes(size: float) -> str:
    return f"{size / 1_000_000:.1f} MB"


def compiler_folder() -> Path:
    """The folder of the Rust toolchain on `PATH`."""
    rustc = shutil.which("rustc")
    if rustc is None:
        fail("no rustc on PATH: name a folder with --folder, or run this through fm")
    return Path(rustc).resolve().parent.parent


def machine() -> dict[str, str]:
    """What the numbers depend on, besides the code."""
    return {
        "system": f"{platform.system()} {platform.release()}",
        "processor": platform.machine(),
        "cpus": str(os.cpu_count()),
        "python": platform.python_version(),
    }


def ci_fitness(
    runs: Annotated[int, doc("how often each event is counted, per side")] = (
        DEFAULT_RUNS
    ),
    event: Annotated[str, doc("measure this event alone")] = "",
    folder: Annotated[
        str, doc("the folder to save and place; the Rust toolchain when empty")
    ] = "",
    at: Annotated[
        str, doc("measure on the disk of this folder; the temporary one when empty")
    ] = "",
    json_to: Annotated[str, doc("also write every measurement to this file")] = "",
) -> None:
    """Compare the Rust strongroom with the pure Python one, by whole events.

    Reports the time and the memory of each event and gives no verdict.
    Fails when an event breaks or gives a wrong answer.
    """
    from livery.workshop import workspace_root

    if runs < 1:
        fail("--runs must be 1 or more")
    if event and event not in TITLES:
        fail(f"no event {event!r}: use one of {', '.join(TITLES)}")
    source = Path(folder).resolve() if folder else compiler_folder()
    if not source.is_dir():
        fail(f"{source} is not a folder")
    root = workspace_root()
    if root is None:
        fail("no workspace: no workshop.toml above the working directory")
    sha = git.run(root, "rev-parse", "HEAD").strip()
    work = Path(tempfile.mkdtemp(prefix="fm-fitness-", dir=at or None)).resolve()
    try:
        rows = compare(
            source,
            [event] if event else list(TITLES),
            runs=runs,
            work=work,
            built=build_rust(root, work),
        )
    finally:
        remove(work)
    facts = {**machine(), "commit": sha, "runs": str(runs)}
    print(", ".join(f"{name} {value}" for name, value in facts.items() if value))
    print()
    print(report(rows))
    if not any(row.side == "python" for row in rows):
        print(
            "\nOnly the Rust side was measured: the Python one cannot save a folder on"
            " this disk, whose file numbers are longer than 64 bits."
        )
    if results := os.environ.get(RESULTS_VARIABLE):
        hand_over(rows, Path(results))
    if json_to:
        Path(json_to).write_text(
            json.dumps({"machine": facts, "rows": [asdict(row) for row in rows]}),
            encoding="utf-8",
        )
