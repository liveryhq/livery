"""nextest gate step, JUnit timing parser, and ``.config/nextest.toml`` renderer."""

from __future__ import annotations

import json
import os
import shutil
import sys
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import TYPE_CHECKING, Any

import livery.extensions.rust as rust
import livery.footman as footman
from livery.footman import fail
from livery.workshop import (
    Package,
    PhaseContext,
    ci_run,
    leave_leg_file,
    mark_unit_skipped,
    scoped_packages,
    tool_receipts,
    undeployed,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence

#: Preserved repository-owned config region in ``.config/nextest.toml``.
CONFIG_REGION = (
    "# -- workshop: region config, yours to edit; the render keeps it --\n"
    "# -- workshop: end config --\n"
)

#: Relative path of the nextest JUnit XML report emitted by the default profile.
JUNIT_REL = Path("target") / "nextest" / "default" / "junit.xml"

#: Relative path of the parsed per-testcase timings output.
TIMINGS_REL = Path(".workshop") / "nextest" / "timings.json"

#: Leg spool filename folded across sharded CI legs via ``ci.fold``.
LEG_TIMINGS_FILE = "nextest-timings.json"


def render_nextest_toml(root: Path) -> str:
    """Render ``.config/nextest.toml`` preserving its repository-owned config region."""
    from livery.workshop import generated_header

    del root
    header = generated_header("#")
    return f'{header}[profile.default.junit]\npath = "junit.xml"\n\n{CONFIG_REGION}'


def _resolve_cargo_nextest(root: Path) -> Path:
    exe_names = (
        ("cargo-nextest.exe", "cargo-nextest")
        if sys.platform == "win32"
        else ("cargo-nextest",)
    )
    try:
        receipt = tool_receipts(root).get("cargo_nextest")
    except ValueError:
        receipt = None
    if receipt is not None:
        search_dirs = [
            *(Path(entry) for entry in receipt.paths),
            Path(receipt.tool_dir),
            Path(receipt.tool_dir) / "bin",
        ]
        for directory in search_dirs:
            for name in exe_names:
                candidate = directory / name
                if candidate.is_file():
                    return candidate.resolve()
    found = shutil.which("cargo-nextest")
    if found is None:
        undeployed("cargo_nextest")
    return Path(found).resolve()


def _parse_junit_timings(junit_path: Path) -> dict[str, Any]:
    """Parse JUnit XML testcases into sorted per-testcase durations in seconds."""
    tests: dict[str, float] = {}
    try:
        tree = ET.parse(junit_path)
    except (ET.ParseError, OSError):
        return {"total_seconds": 0.0, "tests": {}}
    root_el = tree.getroot()
    for case in root_el.iter("testcase"):
        name = case.attrib.get("name", "").strip()
        if not name:
            continue
        cls = case.attrib.get("classname", "").strip()
        key = f"{cls}::{name}" if cls else name
        raw_time = case.attrib.get("time", "0")
        try:
            seconds = max(0.0, float(raw_time))
        except ValueError:
            seconds = 0.0
        tests[key] = round(tests.get(key, 0.0) + seconds, 6)
    total = round(sum(tests.values()), 6)
    return {"total_seconds": total, "tests": dict(sorted(tests.items()))}


def fold_timings(shards: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Fold ``nextest-timings.json`` leg files across a platform's shards."""
    merged: dict[str, float] = {}
    for entry in shards:
        raw_tests = entry.get("tests")
        if isinstance(raw_tests, dict):
            for key, seconds in raw_tests.items():
                if isinstance(seconds, int | float) and not isinstance(seconds, bool):
                    merged[str(key)] = round(
                        merged.get(str(key), 0.0) + float(seconds), 6
                    )
    return {
        "total_seconds": round(sum(merged.values()), 6),
        "tests": dict(sorted(merged.items())),
    }


def fold_outputs(
    root: Path,
) -> dict[str, Callable[[Sequence[Mapping[str, Any]]], Mapping[str, Any]]]:
    """Answer ``ci.fold`` for ``nextest-timings.json``."""
    del root
    return {LEG_TIMINGS_FILE: fold_timings}


def _crates_for(packages: Sequence[Package]) -> tuple[str, ...]:
    """Resolve deduplicated Cargo crate names owned by *packages*."""
    found: list[str] = []
    for package in packages:
        found.extend(rust.crate_names_of(package))
    return tuple(dict.fromkeys(found))


def _lib_crates_for(packages: Sequence[Package]) -> tuple[str, ...]:
    """Resolve Cargo crate names among *packages* that expose a library target."""
    found: list[str] = []
    for package in packages:
        crates_dir = package.directory / "crates"
        if crates_dir.is_dir() and not (package.directory / "Cargo.toml").is_file():
            for child in sorted(crates_dir.iterdir(), key=lambda p: p.as_posix()):
                if child.is_dir() and (child / "Cargo.toml").is_file():
                    sub_pkg = Package(
                        directory=child,
                        path=f"{package.path}/crates/{child.name}",
                        name=child.name,
                        depends=(),
                        extensions=("rust",),
                    )
                    if rust.has_lib_target(sub_pkg):
                        found.append(rust.crate_name_of(sub_pkg))
        elif rust.has_lib_target(package):
            found.extend(rust.crate_names_of(package))
    return tuple(dict.fromkeys(found))


def run_nextest(ctx: PhaseContext) -> None:
    """Run ``cargo nextest run --locked`` and library doctests over scoped packages."""
    scoped = scoped_packages(ctx, "test.nextest")
    if not scoped:
        mark_unit_skipped()
        return
    crates = _crates_for(scoped)
    cargo = rust.resolve_rust_tool(ctx.root, "cargo")
    nextest_bin = _resolve_cargo_nextest(ctx.root)
    env = rust.rust_env(ctx.root)
    nextest_dir = str(nextest_bin.parent)
    current_path = env.get("PATH", "")
    path_parts = [part for part in current_path.split(os.pathsep) if part]
    if nextest_dir not in path_parts:
        env["PATH"] = os.pathsep.join([nextest_dir, *path_parts])

    pkg_flags = [arg for crate in crates for arg in ("-p", crate)]
    partition = (
        ("--partition", f"hash:{ctx.shard.index}/{ctx.shard.count}")
        if ctx.shard.count > 1
        else ()
    )
    cmd = [
        str(cargo),
        "nextest",
        "run",
        "--locked",
        "--no-tests=pass",
        *pkg_flags,
        *partition,
        *ctx.arguments,
    ]
    res = footman.run(
        cmd,
        cwd=ctx.root,
        env=env,
        nofail=True,
        recorded=False,
    )
    if res.code != 0:
        detail = f"{res.stdout or ''}{res.stderr or ''}".strip()
        fail(f"cargo nextest run exited {res.code}:\n{detail}")

    junit_path = ctx.root / JUNIT_REL
    timings_payload: dict[str, Any] = {"total_seconds": 0.0, "tests": {}}
    if junit_path.is_file():
        timings_payload = _parse_junit_timings(junit_path)
        timings_dest = ctx.root / TIMINGS_REL
        timings_dest.parent.mkdir(parents=True, exist_ok=True)
        timings_dest.write_text(
            json.dumps(timings_payload, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
    if ci_run() is not None:
        leave_leg_file(ctx.root, LEG_TIMINGS_FILE, timings_payload)

    if ctx.shard.index == 1:
        lib_crates = _lib_crates_for(scoped)
        if lib_crates:
            doc_flags = [arg for crate in lib_crates for arg in ("-p", crate)]
            doc_cmd = [str(cargo), "test", "--doc", "--locked", *doc_flags]
            doc_res = footman.run(
                doc_cmd,
                cwd=ctx.root,
                env=env,
                nofail=True,
                recorded=False,
            )
            if doc_res.code != 0:
                doc_detail = f"{doc_res.stdout or ''}{doc_res.stderr or ''}".strip()
                fail(f"cargo test --doc exited {doc_res.code}:\n{doc_detail}")
