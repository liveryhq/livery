"""The verb ``fm bench``, loaded through the extension's entry point."""

from __future__ import annotations

import os
import platform
from contextlib import nullcontext
from pathlib import Path
from typing import Annotated, Any

from livery import git
from livery.extensions.benchmarks._measure import HOME, Side, checkout, measure
from livery.extensions.benchmarks._programs import PROGRAMS
from livery.extensions.benchmarks._report import as_data, as_json, comparison, single
from livery.extensions.benchmarks._tools import TOOLS
from livery.footman import cwd, doc, fail, task
from livery.workshop_sdk import ask, discover_packages, find_workspace_root


@task
def bench(
    package: Annotated[str, doc("the package's path, such as packages/acme")],
    *,
    base: Annotated[str, doc("also measure this commit, and say what changed")] = "",
    part: Annotated[str, doc("run only this part, such as one benchmark file")] = "",
    only: Annotated[str, doc("run only the benchmarks with this in their name")] = "",
    quick: Annotated[bool, doc("give a rough answer in less time")] = False,
    rounds: Annotated[
        int, doc("how often each commit is measured; 3 with --base, else 1")
    ] = 0,
    json_to: Annotated[str, doc("also write the results to this file")] = "",
) -> None:
    """Measure a package's benchmarks, and with --base compare them with a commit's.

    It reports and judges nothing: it fails only when a benchmark fails or its
    results cannot be read. The working tree is measured as it is, with the changes
    that are not committed.

    With ``--base`` both are built and measured here, in turns. A result counts as
    changed when the rounds of the two do not overlap and the difference is larger
    than the spread of either. Each side runs its own copy of the benchmarks, so a
    change to a benchmark itself also shows. Let the machine do nothing else
    meanwhile.
    """
    found = find_workspace_root(str(cwd().resolve()))
    if found is None:
        fail("no workspace: no workshop.toml above the working directory")
    root = Path(found)
    wanted = package.strip("/")
    if wanted not in {known.path for known in discover_packages(root)}:
        fail(f"no package at {wanted}")
    commit = git.sha_of(root, base) if base else ""
    if base and not commit:
        fail(f"{base} names no commit here")
    tools = {**ask(root, TOOLS), "program": PROGRAMS}
    builds = root / HOME / "build"
    here = Side("working tree", root, builds / "here")
    with checkout(root, commit) if commit else nullcontext() as tree:
        sides = [here]
        if tree is not None:
            sides.insert(0, Side(commit[:10], tree, builds / "base"))
        results = measure(
            tools,
            sides,
            wanted,
            rounds=rounds if rounds > 0 else 3 if commit else 1,
            part=part,
            only=only,
            quick=quick,
        )
    print("\n".join(comparison(*results) if commit else single(results[0])))
    if json_to:
        report: dict[str, Any] = {
            "package": wanted,
            "commit": git.head_sha(root),
            "changed-files": not git.is_clean(root),
            "system": platform.system(),
            "processor": platform.machine(),
            "cpus": os.cpu_count(),
            "results": as_data(results[-1]),
        }
        if commit:
            report["base"] = {"commit": commit, "results": as_data(results[0])}
        target = cwd() / json_to
        target.write_text(as_json(report), encoding="utf-8")
        print(f"  results written to {target}")
