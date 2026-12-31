"""Build a workspace of many members and time the workshop's verbs over it.

The budgets of a sync and a gate are set from a measured baseline,
and judged against the CI store. `fm ci.scale` builds the workspace
that baseline is measured on, times `fm sync`, `fm drift.check`
and `fm check` there, and prints the timings. Inside CI it also
records them as one ``scale`` job on the run's file of the
``metrics`` series ([livery.workshop._metrics][]), so `fm ci.timings`
shows them beside the gate's own rows.

The workspace is a copy of this checkout's committed tree at HEAD,
made a repository of its own with no remote, plus the generated
members. The workshop under test is the copy's own member, so the
timings measure the code being edited, and nothing is fetched from
an index or a forge. The copy keeps this repository's own members
and their source, so every checker reads them, but not their test
suites: those test facts about this repository, which the generated
members change.

Each verb is timed in three states:

- ``cold``: no environment in the copy and no gate record, the gate
  run whole. The machine's uv cache and tool store stay warm.
- ``warm``: again at once, nothing changed.
- ``one changed``: after an edit to the source of one python member
  no other member depends on.

The generated python members form a binary tree of runtime
dependencies: member ``i`` depends on member ``(i - 1) // 2``,
declared as a ``[[depends]]`` edge and as a requirement in its
``pyproject.toml``, so the graph the gate walks has depth as well as
width.

This is development tooling of this repository, not part of the
workshop a project uses.
"""

from __future__ import annotations

import os
import re
import shutil
import sys
import tarfile
import tempfile
import time
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any

import livery.footman as footman
from livery import git
from livery.footman import doc, fail

#: The members a fixture holds by default, per template.
DEFAULT_COUNTS: dict[str, int] = {
    "python-library": 240,
    "cpp-package": 40,
    "nanobind-module": 20,
}

#: The short tag a generated member's name carries, per template.
_TAGS = {
    "python-library": "p",
    "cpp-package": "c",
    "nanobind-module": "n",
}

#: The verbs timed, in the order each state runs them.
VERBS: tuple[tuple[str, ...], ...] = (
    ("sync",),
    ("drift.check",),
    ("check",),
)

#: The states each verb is timed in, in order.
STATES = ("cold", "warm", "one changed")

#: The state-store refs audited for file count and total blob bytes.
STORE_REFS: tuple[str, ...] = (
    "refs/workshop-local/proved-local",
    "refs/workshop/metrics",
)


@dataclass(frozen=True)
class Timing:
    """One timed run of a verb in the fixture.

    Attributes:
        name: The metric's name, the verb then the state.
        ms: The wall time, in milliseconds.
        code: The verb's exit code.
    """

    name: str
    ms: float
    code: int


def member_names(counts: dict[str, int]) -> list[tuple[str, str]]:
    """The generated members, as ``(directory name, template)`` pairs.

    Names sort by template tag, then by a zero-padded index, so the
    python members' tree order is their name order.
    """
    out: list[tuple[str, str]] = []
    for template, count in counts.items():
        tag = _TAGS.get(template)
        if tag is None:
            fail(
                f"no scale tag for template {template!r}: use one of {', '.join(_TAGS)}"
            )
        out.extend((f"scale-{tag}{index:03d}", template) for index in range(count))
    return out


def parent_of(index: int) -> int | None:
    """The python member *index* depends on, or ``None`` for the root."""
    return None if index == 0 else (index - 1) // 2


def _git(root: Path, *args: str) -> str:
    """Run git under *root*; stdout, or fail with git's own words."""
    try:
        return git.run(root, *args)
    except git.GitError as error:
        fail(str(error))


def copy_tree(source: Path, destination: Path) -> None:
    """Copy *source*'s committed tree at HEAD into *destination* as a new repository.

    The copy has one commit and no remote. Its commits are unsigned:
    they are scratch, and a signer that waits for a person would
    stop an unattended run.
    """
    destination.mkdir(parents=True, exist_ok=False)
    archive = destination.parent / f"{destination.name}.tar"
    _git(source, "archive", "--format=tar", f"--output={archive}", "HEAD")
    with tarfile.open(archive) as bundle:
        bundle.extractall(destination, filter="data")
    archive.unlink()
    _git(destination, "init", "--quiet", "--initial-branch=main")
    for key, value in (
        ("user.name", "scale fixture"),
        ("user.email", "scale@fixture.invalid"),
        ("commit.gpgsign", "false"),
        ("tag.gpgsign", "false"),
    ):
        _git(destination, "config", key, value)
    _commit(destination, "chore: the tree at HEAD")


def _commit(root: Path, subject: str) -> None:
    _git(root, "add", "--all")
    _git(root, "commit", "--quiet", "--no-verify", "-m", subject)


def strip_own_suites(root: Path) -> list[str]:
    """Remove the copy's own members' test modules and floors; the members.

    The fixture measures the verbs over the generated members. The
    suites of the members the copy started with test facts about the
    repository they come from, which the generated members change,
    and their time is not the fixture's. Each such member loses its
    ``test_*.py`` modules and keeps its helpers, since the rendered
    checker configuration names its ``tests`` directory; a directory
    left with no module gets one, named with the prefix the test
    layout rule wants of a helper: the package's path under
    ``packages/``, a group directory's name included. Its
    ``[coverage]`` floor gives way to ``required = false``, so nothing
    judges its coverage. The root ``tests`` directory is the project
    render's and stays as it is.
    """
    from livery.workshop import discover_packages

    stripped: list[str] = []
    for package in discover_packages(root):
        tests = package.directory / "tests"
        if tests.is_dir():
            for module in tests.rglob("test_*.py"):
                module.unlink()
            if not any(tests.rglob("*.py")):
                name = package.member.replace("-", "_").replace("/", "_")
                (tests / f"{name}_copy.py").write_text(
                    '"""The scale fixture\'s copy keeps no suite of this member."""\n',
                    encoding="utf-8",
                )
        contract = package.directory / "workshop.toml"
        if contract.is_file():
            text = contract.read_text("utf-8")
            # A [coverage] floor is a number; a [[depends]] floor is a quoted version.
            contract.write_text(
                re.sub(r"(?m)^floor = [\d.]+$", "required = false", text),
                encoding="utf-8",
            )
        stripped.append(package.path)
    _commit(root, "chore: the copy's own suites removed")
    return stripped


def _default_package_root(root: Path) -> str:
    """First configured ``[workspace] package-roots`` entry, or ``packages``."""
    from livery.workshop import load_contract_unjudged

    contract_file = root / "workshop.toml"
    if contract_file.is_file():
        workspace = load_contract_unjudged(contract_file).get("workspace")
        raw = workspace.get("package-roots") if isinstance(workspace, Mapping) else None
        if isinstance(raw, list) and raw:
            return str(raw[0]).strip("/")
    return "packages"


def generate(root: Path, counts: dict[str, int]) -> list[tuple[str, str]]:
    """Add the generated members to the workspace at *root*; the members.

    The root's list takes in what the members' templates need first,
    written as its canonical list, since a creation installs nothing
    and judges the list: this checkout's environment, which runs the
    creation, installs each of them. Each member is rendered and added
    to the roster, then the
    project is rendered once and the result committed. Locking and
    installing are left to the first `fm sync`.
    """
    from livery.workshop import discover_packages
    from livery.workshop.testing.harness import (
        apply_project,
        chain_needs,
        declare_edge,
        list_in_root,
        render_member,
        template_chain,
    )

    members = member_names(counts)
    python = [name for name, template in members if template == "python-library"]
    list_in_root(
        root,
        (
            needed
            for template in dict.fromkeys(template for _name, template in members)
            for needed in chain_needs(template_chain(template))
        ),
    )
    for name, template in members:
        render_member(root, name, template)
    pkg_root = _default_package_root(root)
    by_path = {package.path: package for package in discover_packages(root)}
    for index, name in enumerate(python):
        parent = parent_of(index)
        if parent is not None:
            declare_edge(
                by_path[f"{pkg_root}/{name}"],
                by_path[f"{pkg_root}/{python[parent]}"],
                kind="runtime",
                floor="0.0.0",
            )
    apply_project(root)
    _commit(root, f"chore: {len(members)} generated members")
    return members


def leaf(members: list[tuple[str, str]]) -> str:
    """The python member the edit touches: the last, which no member depends on."""
    python = [name for name, template in members if template == "python-library"]
    if not python:
        fail("the fixture has no python member to edit")
    return python[-1]


def edit_member(root: Path, name: str) -> Path:
    """Append one covered, formatted statement to *name*'s module; the file edited."""
    pkg_path = (
        name
        if "/" in name and (root / name).is_dir()
        else f"{_default_package_root(root)}/{name}"
    )
    found = sorted(
        (root / pkg_path / "src").rglob("__init__.py"),
        key=lambda p: p.as_posix(),
    )
    if not found:
        fail(f"{pkg_path}: no package module to edit")
    module = found[-1]
    with module.open("a", encoding="utf-8") as handle:
        # Two blank lines are formatted after any top-level statement.
        handle.write("\n\nSCALE_EDIT = 1\n")
    return module


def _environment(root: Path) -> dict[str, str]:
    """The children's environment: this one, minus the venv it names.

    The variables the extensions of the fixture's set declare join it,
    each one naming ``{place}`` placed in the fixture's directory,
    beside the workspace: a tool's home there is the fixture's own, so
    what its native members build never reaches the machine's. The
    fixture forms its children's environment, so an ``always`` one
    beats the value this one carries, and each child keeps it.

    Raises:
        Failed: when two of the extensions declare one variable.
    """
    from livery.workshop import workspace_variables
    from livery.workshop.testing.harness import placed

    env = {k: v for k, v in os.environ.items() if k != "VIRTUAL_ENV"}
    env.update(placed(workspace_variables(root), str(root.parent), env, forming=True))
    return env


def run_verb(root: Path, verb: tuple[str, ...], *, name: str) -> Timing:
    """Run ``fm <verb>`` in *root* and time it; the timing, printed as it ends.

    The child is this interpreter's footman, which enters the
    workspace's own environment. Its output is printed when it
    exits non-zero, and the timing records the exit code either way.
    """
    start = time.perf_counter()
    result = footman.run(
        [sys.executable, "-m", "livery.footman", "--yes", *verb],
        cwd=root,
        env=_environment(root),
        nofail=True,
        timeout=7200.0,
    )
    ms = round((time.perf_counter() - start) * 1000.0, 1)
    print(f"  {name}: {ms / 1000:.1f}s, exit {result.code}")
    if result.code != 0:
        print(f"{result.stdout}{result.stderr}")
    return Timing(name=name, ms=ms, code=result.code)


def measure(root: Path, members: list[tuple[str, str]]) -> list[Timing]:
    """Time every verb in every state in the fixture at *root*; the timings."""
    timings: list[Timing] = []
    shutil.rmtree(root / ".venv", ignore_errors=True)
    for state in STATES:
        if state == "one changed":
            edited = edit_member(root, leaf(members))
            print(f"  edited {edited.relative_to(root).as_posix()}")
        for verb in VERBS:
            spelled = " ".join(verb)
            args = (*verb, "--full") if verb == ("check",) and state == "cold" else verb
            timings.append(run_verb(root, args, name=f"{spelled} {state}"))
    return timings


def audit_store(root: Path) -> dict[str, dict[str, int]]:
    """File count and total blob bytes on the audited state-store refs at *root*.

    Returns ``{"files": 0, "bytes": 0}`` for any ref that is absent, when
    *root* is not a repository, or when the repository holds no commits yet.
    """
    summary: dict[str, dict[str, int]] = {
        ref: {"files": 0, "bytes": 0} for ref in STORE_REFS
    }
    if not root.is_dir() or not ((root / ".git").exists() or (root / "HEAD").is_file()):
        return summary
    for ref in STORE_REFS:
        listed = git.call(root, "ls-tree", "-r", "-l", ref)
        if listed.code != 0:
            continue
        files = 0
        total_bytes = 0
        for line in listed.stdout.splitlines():
            meta, sep, _path = line.partition("\t")
            if not sep:
                continue
            parts = meta.split()
            if len(parts) >= 4 and parts[1] == "blob" and parts[3].isdigit():
                files += 1
                total_bytes += int(parts[3])
        summary[ref] = {"files": files, "bytes": total_bytes}
    return summary


def row(
    timings: list[Timing],
    members: list[tuple[str, str]],
    *,
    job: str = "scale",
    store: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """The ``scale`` job's row: timings, exits, members, and optional store audit."""
    counts: dict[str, int] = {}
    for _name, template in members:
        counts[template] = counts.get(template, 0) + 1
    out: dict[str, Any] = {
        "job": job,
        "total_ms": round(sum(timing.ms for timing in timings), 1),
        "tasks": {timing.name: timing.ms for timing in timings},
        "codes": {timing.name: timing.code for timing in timings},
        "members": dict(sorted(counts.items())),
    }
    if store is not None:
        out["store"] = {
            ref: dict(stats) if isinstance(stats, Mapping) else stats
            for ref, stats in sorted(store.items())
        }
    return out


def record(root: Path, job_row: dict[str, Any], *, sha: str) -> str:
    """Put *job_row* on the run's file of the metrics series; what happened.

    Outside CI nothing is written and the line says so.
    """
    from livery.git import remote_snapshot
    from livery.workshop import METRICS_SERIES as SERIES
    from livery.workshop import ci_run as run_context
    from livery.workshop import state_store
    from livery.workshop.testing.harness import run_file

    run = run_context()
    if run is None:
        return "  not a CI run: the timings are recorded by CI only"
    entry: dict[str, Any] = {
        "forge": run.forge,
        "run": run.run_id,
        "event": run.event,
        "sha": run.head_sha or sha,
        "checkout": sha,
        "ref": run.ref,
        "collected_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "jobs": {str(job_row["job"]): job_row},
    }
    with remote_snapshot(state_store(root), fetch=("metrics",)):
        why = SERIES.put(
            state_store(root),
            {run_file(run.run_id): entry},
            message=f"metrics: scale fixture of run {run.run_id} at {sha[:12]}",
        )
    return (
        f"  {SERIES.ref}: {why}"
        if why
        else f"  {SERIES.ref}: run {run.run_id} recorded"
    )


def _counts(python: int, cpp: int, nanobind: int) -> dict[str, int]:
    return {
        template: count
        for template, count in (
            ("python-library", python),
            ("cpp-package", cpp),
            ("nanobind-module", nanobind),
        )
        if count > 0
    }


def ci_scale(
    python: Annotated[int, doc("members born from python-library")] = DEFAULT_COUNTS[
        "python-library"
    ],
    cpp: Annotated[int, doc("members born from cpp-package")] = DEFAULT_COUNTS[
        "cpp-package"
    ],
    nanobind: Annotated[int, doc("members born from nanobind-module")] = DEFAULT_COUNTS[
        "nanobind-module"
    ],
    keep: Annotated[
        str, doc("build the fixture in this new directory and keep it")
    ] = "",
) -> None:
    """Time sync, drift.check and check over a generated workspace.

    Copies the committed tree at HEAD, adds the generated members,
    and times each verb cold, warm with nothing changed, and after
    one member's source changed. Prints every timing. Inside CI the
    timings are also put on the metrics series as the run's
    ``scale`` job, which `fm ci.timings` shows. The fixture is
    removed afterwards unless *keep* names where to build it.
    """
    from livery.workshop import workspace_root

    source = workspace_root()
    if source is None:
        fail("no workspace: no workshop.toml above the working directory")
    counts = _counts(python, cpp, nanobind)
    if keep:
        timings = run_fixture(source, Path(keep).resolve(), counts)
    else:
        with tempfile.TemporaryDirectory(
            prefix="fm-scale-", ignore_cleanup_errors=True
        ) as scratch:
            timings = run_fixture(source, Path(scratch) / "workspace", counts)
    failed = [timing.name for timing in timings if timing.code != 0]
    if failed:
        fail(f"the fixture's verbs exited non-zero: {', '.join(failed)}")


def run_fixture(source: Path, root: Path, counts: dict[str, int]) -> list[Timing]:
    """Build the fixture at *root* from *source*, time it, record it; the timings."""
    copy_tree(source, root)
    stripped = strip_own_suites(root)
    print(f"  {len(stripped)} member(s) of the copy without their suites")
    started = time.perf_counter()
    members = generate(root, counts)
    print(
        f"  generated {len(members)} member(s) in"
        f" {time.perf_counter() - started:.1f}s at {root}"
    )
    timings = measure(root, members)
    store = audit_store(root)
    for ref, stats in sorted(store.items()):
        mb = stats["bytes"] / (1024 * 1024)
        print(f"  {ref}: {stats['files']} file(s), {mb:.2f} MB")
    sha = _git(source, "rev-parse", "HEAD").strip()
    print(record(source, row(timings, members, store=store), sha=sha))
    return timings
