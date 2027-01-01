"""pytest's two steps: each python package's suite, and its documentation examples.

The extension's ``extension.toml`` declares both and names the bodies
here. ``test.pytest`` declares ``scope = "unit"`` with
[discover_pytest_units][]: the workshop engine selects unproved or
missing-part test items, filters routed files, packs shards by platform
durations, records ``SHARD_FILE`` completeness proofs, and persists
per-item ``Footprint`` read-sets and compact CBOR ``UnitResult.parts``.
``examples.pytest`` runs each member's documentation examples.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from livery.extensions.pytest._guard import FLAG
from livery.extensions.pytest._runner import collect_engine_unit_results
from livery.footman import Failed
from livery.workshop import (
    WORKSPACE_TESTS,
    Edge,
    Package,
    PhaseContext,
    Query,
    answer,
    contributions_for,
    discover_packages,
    scoped_packages,
    step_option,
    workspace_suite,
)
from livery.workshop_sdk import (
    StepInput,
    UnitResult,
)
from livery.workshop_sdk import (
    answer as sdk_answer,
)

#: The name a workspace lists this extension by.
NAME = "pytest"

#: The extension this one measures the suites for, while its
#: ``[for.coverage]`` table applies.
MEASURED_FOR = "coverage"

#: The steps' names, as the workshop addresses them.
TEST = "test.pytest"
EXAMPLES = "examples.pytest"

#: The opt-in examples collector plugin, loaded via ``-p`` by ``examples.pytest``.
EXAMPLES_PLUGIN = "livery.extensions.pytest._examples"

#: How the suites of several packages run in one call: answered by ``python``.
SUITE_RUNNER: Query[Callable[..., None] | None] = Query("python.test.runner")

#: How one package's documentation examples run: answered by ``python``.
EXAMPLES_RUNNER: Query[
    Callable[[Package, Path, tuple[str, ...], tuple[str, ...]], None] | None
] = Query("python.examples.runner")


def _collected_dir(base: Path, prefix: str) -> tuple[str, ...]:
    """Every test file pytest collects from *base* under *prefix*, sorted."""
    if not base.is_dir():
        return ()
    return tuple(
        sorted(
            f"{prefix}/{path.relative_to(base).as_posix()}"
            for path in base.rglob("*.py")
            if path.is_file()
            and (path.name.startswith("test_") or path.name.endswith("_test.py"))
        )
    )


def discover_pytest_units(step: StepInput) -> tuple[str, ...]:
    """Enumerate repository-relative pytest test files across scoped suites."""
    root = Path(str(sdk_answer("workshop.workspace-dir")))
    raw_scoped = step.config.get("scoped_packages")
    found: list[str] = []
    for item in raw_scoped if isinstance(raw_scoped, list) else ():
        if not isinstance(item, Mapping):
            continue
        rel = str(item.get("path") or "").strip()
        if not rel or rel == ".":
            continue
        is_ws = rel == WORKSPACE_TESTS
        base = (root / WORKSPACE_TESTS) if is_ws else (root / rel / "tests")
        prefix = WORKSPACE_TESTS if is_ws else f"{rel}/tests"
        found.extend(_collected_dir(base, prefix))
    return tuple(dict.fromkeys(found))


def _pkg_from_data(root: Path, item: Mapping[str, Any]) -> Package:
    rel = str(item.get("path") or "").strip()
    meta = item.get("metadata")
    meta_map = meta if isinstance(meta, Mapping) else {}
    pkg_dir = (
        Path(str(meta_map["directory"])) if meta_map.get("directory") else (root / rel)
    )
    raw_exts = meta_map.get("raw_extensions") or item.get("extensions") or ("python",)
    exts = tuple(str(e) for e in raw_exts) if isinstance(raw_exts, Sequence) else ()
    raw_deps = meta_map.get("depends")
    deps = (
        tuple(
            Edge(
                path=str(d["path"]),
                kind=str(d.get("kind") or "runtime"),
                floor=str(d.get("floor") or ""),
            )
            for d in raw_deps
            if isinstance(d, Mapping) and d.get("path")
        )
        if isinstance(raw_deps, list)
        else ()
    )
    return Package(
        directory=pkg_dir,
        path=rel,
        name=str(item.get("name") or Path(rel).name),
        depends=deps,
        extensions=exts,
        description=str(meta_map.get("description") or ""),
        publish=bool(meta_map.get("publish", True)),
    )


def _resolve_suites(root: Path, step: StepInput) -> tuple[Package, ...]:
    known: dict[str, Package] = {}
    if (root / "workshop.toml").is_file():
        try:
            for pkg in discover_packages(root):
                known[pkg.path] = pkg
        except (ValueError, OSError):
            pass
        try:
            ws = workspace_suite(root)
            if ws is not None:
                known[ws.path] = ws
        except (ValueError, OSError):
            pass
    suites: list[Package] = []
    raw_scoped = step.config.get("scoped_packages")
    for item in raw_scoped if isinstance(raw_scoped, list) else ():
        if not isinstance(item, Mapping):
            continue
        rel = str(item.get("path") or "").strip()
        if not rel or rel == ".":
            continue
        suites.append(known.get(rel) or _pkg_from_data(root, item))
    return tuple(suites)


def _owner_suite_path(unit: str, suites: Sequence[Package]) -> str | None:
    best: Package | None = None
    for suite in suites:
        if unit.startswith(f"{suite.path}/") and (
            best is None or len(suite.path) > len(best.path)
        ):
            best = suite
    return best.path if best is not None else None


def judge_test(step: StepInput) -> tuple[UnitResult, ...] | UnitResult:
    """Run engine-selected pytest units via ``python.test.runner``."""
    root = Path(str(sdk_answer("workshop.workspace-dir")))
    suites = _resolve_suites(root, step)
    if not suites:
        print(f"  {TEST}: no python package and no workspace tests to run")
        return UnitResult(unit=step.target, status="skipped")
    run = answer(root, SUITE_RUNNER)
    if run is None:
        print(
            f"  {TEST}: runs nothing; nothing answers {SUITE_RUNNER.name}, which"
            " the python extension answers while the root's set or a package's"
            " holds python"
        )
        return UnitResult(unit=step.target, status="skipped")

    members = tuple(p for p in suites if p.path != WORKSPACE_TESTS)
    serial = tuple(p for p in members if not step_option(TEST, p, "parallel"))
    parallel = tuple(p for p in suites if p not in serial)
    measured = NAME in contributions_for(MEASURED_FOR, root)

    raw_args = step.config.get("arguments")
    arguments = (
        tuple(str(a) for a in raw_args) if isinstance(raw_args, (list, tuple)) else ()
    )
    trigger = str(step.config.get("trigger") or "")

    suite_paths = {s.path for s in suites}
    sub_units = tuple(u for u in step.units if u and u != "." and u not in suite_paths)
    chosen: dict[str, tuple[str, ...]] | None = None
    if sub_units:
        grouped: dict[str, list[str]] = {s.path: [] for s in suites}
        for unit in sub_units:
            owner = _owner_suite_path(unit, suites)
            if owner is not None:
                grouped[owner].append(unit)
        chosen = {path: tuple(items) for path, items in grouped.items()}

    ran_any = False
    caught_failure = ""
    with collect_engine_unit_results() as collected:
        try:
            for group, extra in ((parallel, ()), (serial, ("-n", "0"))):
                if chosen is not None:
                    packages = tuple(p for p in group if chosen.get(p.path))
                    selection: Mapping[str, tuple[str, ...]] = {
                        p.path: chosen[p.path] for p in packages
                    }
                else:
                    packages = group
                    selection = {}
                if packages:
                    ran_any = True
                    run(
                        FLAG,
                        *arguments,
                        *extra,
                        packages=packages,
                        root=root,
                        selection=selection,
                        trigger=trigger,
                        measured=measured,
                    )
        except Failed as error:
            if any(res.status == "failed" for res in collected):
                caught_failure = str(error)
            else:
                raise

    if not ran_any:
        return UnitResult(unit=step.target, status="skipped")
    if collected:
        if caught_failure:
            updated: list[UnitResult] = []
            attached = False
            for res in collected:
                if res.status == "failed" and not attached:
                    attached = True
                    updated.append(
                        UnitResult(
                            unit=res.unit,
                            status=res.status,
                            duration_ms=res.duration_ms,
                            message=res.message,
                            reads={**res.reads, "fail_message": caught_failure},
                            parts=res.parts,
                        )
                    )
                else:
                    updated.append(res)
            return tuple(updated)
        return tuple(collected)
    if sub_units:
        return tuple(
            UnitResult(unit=u, status="ok", reads={"already_recorded": True})
            for u in sub_units
        )
    pkg_targets = tuple(s.path for s in suites if s.path != WORKSPACE_TESTS)
    if pkg_targets:
        return tuple(
            UnitResult(unit=p, status="ok", reads={"already_recorded": True})
            for p in pkg_targets
        )
    return UnitResult(unit=step.target, status="ok", reads={"already_recorded": True})


def _claimed_example_files(ctx: PhaseContext, package: Package) -> tuple[str, ...]:
    """Return absolute claimed example files for *package* when *ctx.files* is set."""
    if not ctx.files:
        return ()
    entries = (ctx.catalogue or {}).get(package.path, ())
    return tuple(
        str(package.directory / rel)
        for rel, cat in entries
        if cat == "example" and Path(rel).suffix in (".py", ".pyi")
    )


def judge_examples(ctx: PhaseContext) -> None:
    """Run the documentation examples of each package the run reaches."""
    packages = tuple(
        package
        for package in scoped_packages(ctx, EXAMPLES)
        if not (
            ctx.scoped
            and package.path in ctx.tests
            and package.path not in ctx.examples
        )
    )
    if not packages:
        return
    run = answer(ctx.root, EXAMPLES_RUNNER)
    for package in packages:
        if run is None:
            print(
                f"  examples: {package.path} skips (nothing answers"
                f" {EXAMPLES_RUNNER.name})"
            )
            continue
        named = _claimed_example_files(ctx, package)
        run(package, ctx.root, named, ("-p", EXAMPLES_PLUGIN, FLAG, *ctx.arguments))
