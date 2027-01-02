"""Run a crate's benchmark programs with cargo and read what Criterion saved.

Criterion calls its result files private. Their form is fixed by the version in the
crate's ``Cargo.lock``, and a file that has another form stops the run.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import TYPE_CHECKING, Any

import livery.extensions.rust as rust
from livery.extensions.benchmarks import (
    RESULTS_VARIABLE,
    Request,
    Result,
    Tool,
    read_results,
)
from livery.workshop_sdk import ExecRequest, ExecResult, answer, discover_packages
from livery.workshop_sdk import exec as sdk_exec

if TYPE_CHECKING:
    from livery.workshop_sdk import Package

#: The host takes a variable with this value out of the environment.
_REMOVED = "\x00"


def _workspace() -> Path:
    """The workspace that runs the benchmarks, whichever checkout in it is measured."""
    return Path(str(answer("workshop.workspace-dir")))


def _package(tree: Path, path: str) -> Package | None:
    for package in discover_packages(tree):
        if package.path == path:
            return package if "rust" in package.extensions else None
    return None


def _cargo(
    tree: Path, *arguments: str, env: dict[str, str] | None = None
) -> ExecResult:
    root = _workspace()
    environment = rust.rust_env(root)
    # Flags for a coverage run would make the measured program slower.
    environment |= {"RUSTFLAGS": _REMOVED, "CARGO_ENCODED_RUSTFLAGS": _REMOVED}
    return sdk_exec(
        ExecRequest(
            (str(rust.resolve_rust_tool(root, "cargo")), *arguments),
            cwd=tree.relative_to(root).as_posix(),
            env=environment | (env or {}),
        )
    )


def _benches(tree: Path, path: str) -> dict[str, tuple[str, tuple[str, ...]]]:
    """Each benchmark program of a package: its crate and the features it needs."""
    package = _package(tree, path)
    if package is None:
        return {}
    crates = rust.crate_names_of(package)
    done = _cargo(tree, "metadata", "--format-version=1", "--no-deps", "--locked")
    if done.exit_code != 0:
        raise ValueError(f"cargo metadata exited {done.exit_code}:\n{done.stderr_text}")
    found: dict[str, tuple[str, tuple[str, ...]]] = {}
    for crate in json.loads(done.stdout_text)["packages"]:
        if crate["name"] not in crates:
            continue
        for target in crate["targets"]:
            if "bench" in target["kind"]:
                name = target["name"]
                part = name if len(crates) == 1 else f"{crate['name']}/{name}"
                needs = tuple(target.get("required-features", ()))
                found[part] = (crate["name"], needs)
    return found


def _parts(tree: Path, path: str) -> tuple[str, ...]:
    return tuple(_benches(tree, path))


def _result(saved: Path) -> Result:
    """The result in *saved*, the folder of one benchmark's newest measurement."""
    files: dict[str, Any] = {
        name: json.loads((saved / f"{name}.json").read_text(encoding="utf-8"))
        for name in ("benchmark", "estimates", "sample")
    }
    median = files["estimates"]["median"]
    return Result(
        name=str(files["benchmark"]["full_id"]),
        metric="time",
        unit="ns",
        value=float(median["point_estimate"]),
        low=float(median["confidence_interval"]["lower_bound"]),
        high=float(median["confidence_interval"]["upper_bound"]),
        samples=len(files["sample"]["times"]),
    )


def read_saved(home: Path) -> tuple[Result, ...]:
    """Read every result that Criterion saved in *home*.

    Raises:
        ValueError: When a file is missing or has another form.
    """
    found: list[Result] = []
    for benchmark in sorted(
        home.rglob("new/benchmark.json"), key=lambda path: path.as_posix()
    ):
        try:
            found.append(_result(benchmark.parent))
        except (OSError, ValueError, KeyError, TypeError) as error:
            raise ValueError(
                f"Criterion's result in {benchmark.parent} cannot be read ({error!r})."
                " Its files can have another form in this version of Criterion"
            ) from error
    return tuple(found)


def _run(request: Request) -> tuple[Result, ...]:
    crate, needs = _benches(request.tree, request.package)[request.part]
    saved = request.scratch / "criterion"
    written = request.scratch / "results.jsonl"
    done = _cargo(
        request.tree,
        "bench",
        "--locked",
        f"--package={crate}",
        f"--bench={request.part.rsplit('/', 1)[-1]}",
        *([f"--features={','.join(needs)}"] if needs else []),
        "--",
        *([request.only] if request.only else []),
        *(["--quick"] if request.quick else []),
        env={
            **request.env,
            "CARGO_TARGET_DIR": str(request.build),
            "CRITERION_HOME": str(saved),
            RESULTS_VARIABLE: str(written),
        },
    )
    if done.exit_code != 0:
        raise ValueError(
            f"cargo bench exited {done.exit_code}:\n"
            f"{done.stdout_text}{done.stderr_text}".rstrip()
        )
    return (
        *read_saved(saved),
        *(result for result in read_results(written) if request.only in result.name),
    )


def tools(root: Path) -> dict[str, Tool]:
    """Answer ``benchmarks.tools``: Criterion's benchmarks, run with cargo."""
    del root
    return {"criterion": Tool(parts=_parts, run=_run)}
