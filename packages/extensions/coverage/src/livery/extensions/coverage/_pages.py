"""Draw the site's coverage pages from the measured data, in the line format.

This extension adds a step to each of the docs extension's two phases
in its ``[for.docs]`` table, so the pages are drawn only while docs is
listed, for each package whose ``[docs] coverage`` names a report at
`TREE`. `pages_run`, the docs phase's step, draws them before the site
builds, from the data the last gate run left on this machine: the
parts a native suite's measurer left in the workspace, and the parts
each listed extension's reduction makes of its measurer's data, the
pytest extension's of coverage.py's (`_parts`). `redraw_run`, the
deploy phase's step, draws them again just before the site publishes,
from main's coverage record on every check leg, read from their stored
form with the fixed facts the record holds, as the legs made them.

The pages are drawn from parts in the line format (`_format`) by
`_render`. Each package's index states its floor
(`_floors.floor_status`).
"""

from __future__ import annotations

import shutil
from collections.abc import Mapping, MutableMapping, Sequence
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any

import livery.footman as footman
from livery import git
from livery.extensions.coverage._format import (
    Merged,
    OtherVersion,
    Part,
    PartError,
    check_ranges,
    decode,
    digest,
    from_stored,
    merge,
)
from livery.extensions.coverage._render import Drawn, Report, render
from livery.footman import fail
from livery.workshop import answer

if TYPE_CHECKING:
    from livery.extensions.coverage._marks import Mark
    from livery.extensions.coverage._record import Unit
    from livery.workshop import Package, PhaseContext

#: The tree each package's pages are drawn into, beside its contract.
TREE = "htmlcov"


def pages_run(ctx: PhaseContext) -> None:
    """Draw the coverage pages from this machine's data: the docs phase's step.

    Before the site builds, from the data the last gate run left; where
    no gate ran first, as in a CI job of its own, nothing is drawn and
    each page states the absence.
    """
    draw(ctx.root, merged=False)


def redraw_run(ctx: PhaseContext) -> None:
    """Draw the coverage pages from main's coverage record: the deploy phase's step.

    ``docs.publish`` runs it on the built site just before it publishes
    the site, in the merge trigger's gate job after the union wrote the
    record, and then puts each declared report's tree into the site. A
    failure here fails the publish; the verdict was given before it.
    """
    draw(ctx.root, merged=True)


def draw(root: Path, *, merged: bool) -> list[str]:
    """Draw the pages of every package that declares a `TREE` report; the members.

    From main's coverage record with *merged*, else from the data the
    last gate run left on this machine (`render_coverage_pages`). A
    workspace where no package declares one draws nothing.
    """
    packages = declaring(root)
    if not packages:
        return []
    drawn = render_coverage_pages(root, packages, merged=merged)
    if drawn:
        print(f"  coverage: pages drawn for {', '.join(drawn)}")
    return drawn


def declaring(root: Path) -> tuple[Package, ...]:
    """The packages whose ``[docs] coverage`` names a report at `TREE`, in order.

    Read from each package's contract, the table the docs extension
    owns and frames each declared report from.
    """
    from livery.workshop import discover_packages, read_package_contract

    found: list[Package] = []
    for package in discover_packages(root):
        table = read_package_contract(package).get("docs") or {}
        reports = table.get("coverage") if isinstance(table, dict) else None
        if isinstance(reports, list) and any(
            isinstance(entry, dict) and entry.get("path") == TREE for entry in reports
        ):
            found.append(package)
    return tuple(found)


def render_coverage_pages(
    root: Path, packages: tuple[Package, ...], *, merged: bool = False
) -> list[str]:
    """Draw each of *packages*' coverage pages from the measured data.

    Each package's tree goes to its ``htmlcov`` directory, drawn from
    the parts of its files: main's record on every check leg with
    *merged*, and the data the last gate run left on this machine
    without it. A package no measurement reaches gets no tree, and its
    coverage page states the absence.

    A freshly measured file (``merged=False``) the checkout no longer
    has is red inside CI, where the measurement is the record of the
    tree being built; when drawing from main's stored record
    (``merged=True``), a file the checkout no longer has is named and
    omitted from the published pages so an unpromoted or skipped leg
    never breaks ``docs.publish``; on a machine, whose data outlives a
    moved file until the next gate run, the package's index names it and
    the rest is drawn. A file whose
    content differs from the content measured keeps its numbers, and
    its page says it was measured at other content; a file measured at
    the checkout's content with a range outside its text refuses,
    naming the file and the range. Each package's index states its
    floor: the floor its contract names, the mark it ratchets to, read
    beside main's record, or that nothing judges it. Returns the
    members drawn.
    """
    from livery.extensions.coverage._floors import floor_status
    from livery.workshop import ci_run

    prefixes = tuple(f"{package.path}/" for package in packages)
    measured = _measured(root, prefixes, merged=merged)
    for miss in measured.misses:
        print(f"  coverage: {miss}")
    names = {name for part in measured.parts for name in part.files}
    digests = {
        name: digest((root / name).read_bytes())
        for name in sorted(names)
        if (root / name).is_file()
    }
    combined = merge(measured.parts, digests)
    for line in combined.left_out:
        print(f"  coverage: {line}")
    gone = sorted(name for name in combined.files if name not in digests)
    if gone and ci_run() is not None and not merged:
        fail(
            f"coverage: the measured data names {', '.join(gone)}, which the"
            " checkout does not have; inside CI the data is the record of the"
            " tree being built, so a file it names and the tree lacks is red"
        )
    for name in gone:
        if merged:
            print(
                f"  coverage: main's record names {name}, which the checkout no"
                " longer has; omitted from the published pages"
            )
        else:
            print(
                f"  coverage: the local data names {name}, which the checkout no"
                " longer has; its package's index states the absence until"
                f" `{footman.prog()} check` measures again"
            )
    head = _head(root)
    marks = _marks_read(root, packages) if merged else None
    rendered: list[str] = []
    for package in packages:
        prefix = f"{package.path}/"
        drawn = tuple(
            _drawn(root, name, merged, digests[name])
            for name, merged in sorted(combined.files.items())
            if name.startswith(prefix) and name in digests
        )
        if not drawn:
            shutil.rmtree(package.directory / TREE, ignore_errors=True)
            print(
                f"  coverage: {package.member}: no measured data; its page states"
                " the absence"
            )
            continue
        notes = (*measured.notes, *((f"Drawn at commit {head[:12]}.",) if head else ()))
        render(
            package.directory / TREE,
            Report(
                title=package.path,
                files=drawn,
                contexts=combined.contexts,
                notes=notes,
                absent=()
                if merged
                else tuple(name for name in gone if name.startswith(prefix)),
                floor=floor_status(package, marks),
            ),
        )
        rendered.append(package.member)
    return rendered


@dataclass
class _Measured:
    """The parts the pages draw, the measurements left out, and where they came from."""

    parts: list[Part] = field(default_factory=list)
    misses: list[str] = field(default_factory=list)
    notes: tuple[str, ...] = ()


def _measured(root: Path, prefixes: tuple[str, ...], *, merged: bool) -> _Measured:
    """The parts of the files under *prefixes*: main's record, or this machine's.

    Main's record with *merged*; without it, the data the last gate run
    left on this machine.
    """
    found = _from_record(*_stored(root), prefixes=prefixes) if merged else _local(root)
    found.parts = [_within(part, prefixes) for part in found.parts]
    return found


def _within(part: Part, prefixes: tuple[str, ...]) -> Part:
    """*part* with the files under *prefixes* alone."""
    return Part(
        part.unit,
        part.measurer,
        {
            name: entry
            for name, entry in part.files.items()
            if name.startswith(prefixes)
        },
        part.contexts,
    )


def _marks_read(root: Path, packages: tuple[Package, ...]) -> Mapping[str, Mark] | None:
    """The marks on the state store, for a package under auto-ratchet; else None.

    Read beside main's record, where the pages draw it: anywhere else
    the pages name the mode without its value, as a machine's preview
    does. A store that cannot be read is None too.
    """
    from livery.extensions.coverage._floors import coverage_policy, root_contract_of
    from livery.extensions.coverage._marks import marks

    root_contract = root_contract_of(root)
    ratcheted = any(
        policy is not None and policy.ratchet
        for policy in (
            coverage_policy(package, root_contract=root_contract)
            for package in packages
        )
    )
    if not ratcheted:
        return None
    return marks(root)[0]


def _proving_branch(root: Path, store: git.StateStore) -> str:
    """Return the proved-record branch for ``HEAD``'s git tree, or ``""``."""
    from livery.git import remote_snapshot
    from livery.workshop import head_tree_id, read_proved_tree

    tree_id = head_tree_id(root)
    if not tree_id:
        return ""
    with remote_snapshot(store, fetch=("proved/trees",)):
        proved, why = read_proved_tree(root, tree_id, store=store)
    if why or proved is None or not proved.branch:
        return ""
    return proved.branch


def _stored(root: Path) -> tuple[dict[str, dict[str, Unit]], list[str]]:
    """The record on every active check leg: the units by leg, and the misses.

    Read for the deploy phase's step (and single-pass ``docs.build
    --with-coverage-record``). When ``HEAD``'s git tree already carries a green
    ``proved/trees`` entry naming a proving branch (for example a PR branch or
    ``livery-queue/batch-*``), reads ``record_bases(branch)``
    (``(<proving_branch>, "main")``) so post-merge site builds never race
    against ``queue`` promoting ``proved-parts/coverage/main/*``. Falls back to
    ``"main"`` when no ``proved/trees`` entry exists. Legs matching active
    degraded runners (``LIVERY_SKIP_RUNNERS``) are skipped with a named miss,
    so a frozen degraded leg does not pollute the published site. The docs
    phase's step pulls nothing: a pull request's docs job builds without the
    legs' data by design, and a machine's build draws the local data a gate run
    left, or states the absence.
    """
    from livery.extensions.coverage._record import (
        MAIN,
        record_bases,
        record_prefixes,
        record_series,
    )
    from livery.git import remote_snapshot
    from livery.workshop import (
        active_degraded_runners,
        allowed_runners,
        check_legs,
        read_contract,
        runner_of_leg,
        state_store,
    )

    labels = check_legs(root)
    degraded = {entry.runner for entry in active_degraded_runners(root)}
    known = allowed_runners(read_contract(root).get("ci") or {})
    active_labels: list[str] = []
    skipped_misses: list[str] = []
    for label in labels:
        if degraded and runner_of_leg(label, known) in degraded:
            skipped_misses.append(
                f"{MAIN}/{label}: skipped (degraded mode / LIVERY_SKIP_RUNNERS);"
                " the pages draw without it"
            )
            continue
        active_labels.append(label)
    store = state_store(root)
    proving = _proving_branch(root, store)
    bases = record_bases(proving)
    fetch = (
        tuple(
            record_series(label, base).name for base in bases for label in active_labels
        )
        if degraded
        else record_prefixes(proving)
    )
    with remote_snapshot(store, fetch=fetch):
        found, misses = (
            stored_rows(root, active_labels)
            if bases == (MAIN,)
            else stored_rows(root, active_labels, bases=bases)
        )
    return found, [*skipped_misses, *misses]


def stored_rows(
    root: Path,
    labels: Sequence[str],
    *,
    bases: Sequence[str] | None = None,
) -> tuple[dict[str, dict[str, Unit]], list[str]]:
    """Every unit of the coverage record on each leg in *labels*, and the misses.

    Searches *bases* in priority order (defaulting to ``("main",)``), taking the
    first base that holds recorded units for each leg. A leg whose record cannot
    be read, or holds nothing across all bases, is a named miss, never a
    refusal: the pages draw what there is.
    """
    from livery.extensions.coverage._record import MAIN, recorded

    search_bases = tuple(bases) if bases else (MAIN,)
    found: dict[str, dict[str, Unit]] = {}
    misses: list[str] = []
    for label in labels:
        label_misses: list[str] = []
        matched = False
        for base in search_bases:
            held = recorded(root, leg=label, base=base)
            if held.failed:
                label_misses.append(
                    f"{base}/{label}: the record could not be read ({held.reason});"
                    " the pages draw without it"
                )
                continue
            if held.units:
                found[label] = dict(held.units)
                matched = True
                break
        if not matched:
            if label_misses:
                misses.extend(label_misses)
            else:
                misses.append(f"{search_bases[-1]}/{label}: nothing recorded")
    return found, misses


def _from_record(
    held: dict[str, dict[str, Unit]],
    misses: list[str],
    *,
    prefixes: tuple[str, ...],
) -> _Measured:
    """The parts of main's record, as the legs made them.

    Each part is narrowed to the files under *prefixes* first, the files
    the pages draw, so no other file is read, and read from its stored
    form with the fixed facts its unit holds. A part off the format, or
    naming facts the record does not hold, stops the pages, naming the
    row and the key.
    """
    found = _Measured(misses=list(misses))
    runs: set[str] = set()
    facts_cache: dict[Any, Any] = {}
    for label, units in held.items():
        for unit in units.values():
            runs.add(unit.run)
            for index, raw in enumerate(unit.parts):
                files = raw.get("files")
                if not isinstance(files, dict):
                    files = {}
                narrowed = {
                    name: entry
                    for name, entry in files.items()
                    if str(name).startswith(prefixes)
                }
                if not narrowed:
                    continue
                source = f"main's record on {label}, {unit.path}, part {index}"
                found.parts.extend(
                    _decoded(
                        [{**raw, "files": narrowed}],
                        [source],
                        found.misses,
                        facts=unit.facts,
                        facts_cache=facts_cache,
                    )
                )
    legs = ", ".join(held) or "no leg"
    found.notes = (
        f"Measured on {legs}, from main's coverage record:"
        f" {sum(len(units) for units in held.values())} unit(s) from"
        f" {len(runs)} run(s).",
    )
    return found


def _local(root: Path) -> _Measured:
    """The parts of the data the last gate run left at *root*.

    The parts each listed extension's reduction makes of its measurer's
    data, then the parts a native suite's measurer left in the
    workspace.
    """
    from livery.extensions.coverage._parts import (
        MEASURERS,
        part_files,
        read_part,
        reduced,
    )

    found = _Measured(
        notes=("Measured on this machine, from the data its last gate run left.",)
    )
    for name, reduction in sorted(answer(root, MEASURERS).items()):
        source = f"the {name} measurer's data on this machine"
        raw = reduced(partial(reduction.left, root), source)
        found.parts.extend(_decoded(raw, [source] * len(raw), found.misses))
    for path in part_files(root):
        try:
            found.parts.append(read_part(path, root))
        except OtherVersion as error:
            found.misses.append(f"{error}; the pages draw without it")
        except PartError as error:
            fail(f"coverage: {error}")
    return found


def _decoded(
    raw: Sequence[object],
    sources: Sequence[str],
    misses: list[str],
    *,
    facts: Mapping[str, Any] | None = None,
    facts_cache: MutableMapping[Any, Any] | None = None,
) -> list[Part]:
    """*raw*'s parts, read; one of another version is named in *misses* and skipped.

    With *facts*, each part is in its stored form and its files' fixed
    facts are read from them. A part off the format refuses the pages,
    naming its source and the key at fault.
    """
    parts: list[Part] = []
    for item, source in zip(raw, sources, strict=True):
        try:
            parts.append(
                decode(item, source=source)
                if facts is None
                else from_stored(item, facts, source=source, facts_cache=facts_cache)
            )
        except OtherVersion as error:
            misses.append(f"{error}; the pages draw without it")
        except PartError as error:
            fail(f"coverage: {error}")
    return parts


def _drawn(root: Path, name: str, merged: Merged, checkout: str) -> Drawn:
    """*name* to draw: with its text when the checkout holds the content measured.

    The text is the file's bytes as UTF-8, its line endings whatever
    the checkout gave it; the renderer reads a CRLF as LF. A range
    outside the text refuses the pages, naming the file and the range.
    """
    if merged.entry.digest != checkout:
        return Drawn(name, merged, None, checkout)
    text = (root / name).read_bytes().decode("utf-8", errors="replace")
    try:
        check_ranges(
            merged.entry,
            text,
            source=f"{name}, as {merged.measurer.label} measured it",
        )
    except PartError as error:
        fail(f"coverage: {error}")
    return Drawn(name, merged, text, checkout)


def _head(root: Path) -> str:
    """The commit the checkout stands on; empty without one."""
    return git.head_sha(root) if git.has_commits(root) else ""
