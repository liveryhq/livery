"""Reduce coverage.py's measurements to the line format the coverage extension reads.

While coverage is listed, the coverage extension asks its
``coverage.measurers`` query which extension reduces each measurer's
data, and this extension answers for ``arcs``, coverage.py's arcs, in
its ``[for.coverage]`` table (`measurers`). `Arcs` turns the data a
check leg's metered run left into one part per suite the leg ran, each
suite's arcs within its closure as its own tests and the code outside
every test reached them; and on a machine, the data its last run left
into one part of the whole run. A part is in the line format, version
3: per file, coverage.py's own analysis of it under the workspace's
``.coveragerc``. It holds the statements and the ones that ran, the
excluded lines, the statements written over several lines, each
branch of a line with more than one exit with the sentence that says
why it would not run, the functions and classes, and the tests that
reached each line wherever the data names a test: on a check leg a
suite's own tests and the code outside every test, on a machine every
context its run recorded. coverage.py reads no columns, so a part
holds no ranges. A branch the
source waives with ``# pragma: no branch`` counts as taken, as
coverage.py counts it, and is tagged ``waived``.

coverage.py's parser reads each file once, however many suites name
it, and says each branch's sentence once. Before a part is handed
over, each file's numbers are checked against coverage.py's own
analysis of the same data, and a file whose numbers differ refuses the
reduction, naming the file.
"""

from __future__ import annotations

import hashlib
import platform
import re
import sys
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

if TYPE_CHECKING:
    from coverage import Coverage, CoverageData
    from coverage.python import PythonFileReporter
    from coverage.results import Analysis

#: The measurer a stored row names for coverage.py's arcs.
MEASURER = "arcs"

#: The line format version the parts are written in.
FORMAT = 3

#: The data a run leaves at the workspace root, and the configuration
#: coverage.py reads there. A metered leg leaves one data file per
#: process, each named after the data file with a suffix.
DATA_FILE = ".coverage"
CONFIG_FILE = ".coveragerc"

#: Workspace-relative directory holding per-item coverage.py parallel data
#: files so each test item reduces its own arcs (including import-time and
#: child-process arcs) in isolation from every other test item.
ITEM_COVERAGE_ROOT = ".workshop/coverage/items"

#: Marker file written inside each per-item coverage directory recording its
#: repo-relative test file path so reductions attribute lines uniformly at
#: test-file granularity when dynamic context switching is disabled.
ITEM_MARKER = "item.txt"

#: The variable that arms the meter in every python the tests start.
METER = "COVERAGE_PROCESS_START"

#: The tag of a branch the source waives, which counts as taken.
WAIVED = "waived"

#: The unit of the data a run left: the whole of it.
LEFT_UNIT = "."


def _unit_name(unit: Mapping[str, Any], index: int) -> str:
    """Return *unit*'s non-empty path or refuse naming *index*."""
    name = unit.get("unit")
    if not isinstance(name, str) or not name:
        raise ValueError(f"unit {index} names no path; each names its suite's")
    return name


def _item_slug(item: str) -> str:
    """Stable filesystem-safe slug for a test item or prefix."""
    return re.sub(r"[^A-Za-z0-9_-]", "-", item)


def item_coverage_dir(root: Path, item: str) -> Path:
    """The isolated directory holding coverage.py parallel data files for *item*."""
    return root / ITEM_COVERAGE_ROOT / _item_slug(item)


def _load_coverage_data(paths: Sequence[Path]) -> CoverageData:
    """Combine parallel coverage.py data *paths* into one `CoverageData`."""
    from coverage import CoverageData

    if len(paths) == 1:
        single = CoverageData(basename=str(paths[0]))
        single.read()
        return single
    combined = CoverageData(no_disk=True)
    for path in paths:
        piece = CoverageData(basename=str(path))
        try:
            piece.read()
            combined.update(piece)
        finally:
            piece.close(force=True)
    return combined


def _file_reached(
    files: Mapping[str, Iterable[tuple[int, int]]], context: str
) -> dict[str, dict[int, set[str]]]:
    """Attribute every executed line in *files*' arcs to *context*."""
    return {
        name: {lineno: {context} for a, b in arcs for lineno in (a, b) if lineno > 0}
        for name, arcs in files.items()
    }


def _read_item_marker(directory: Path) -> str:
    """Repo-relative test file recorded by the item runner in *directory*, or empty."""
    marker = directory / ITEM_MARKER
    if not marker.is_file():
        return ""
    return marker.read_text(encoding="utf-8").strip()


def _merge_left_source(
    root: Path,
    paths: Sequence[Path],
    *,
    fallback_context: str,
    arcs_by_file: dict[str, set[tuple[int, int]]],
    lines_by_file: dict[str, set[int]],
    reached: dict[str, dict[int, set[str]]],
) -> tuple[bool, bool]:
    """Merge *paths* into arc/line/reached maps; return ``(has_arcs, named)``."""
    raw = _load_coverage_data(paths)
    try:
        file_named = bool(set(raw.measured_contexts()) - {""})
        has_arcs = raw.has_arcs()
        attr_ctx = "" if file_named else fallback_context
        for measured in raw.measured_files():
            relative = _relative(measured, root)
            if relative is None:
                continue
            if has_arcs:
                arcs = raw.arcs(measured) or []
                arcs_by_file.setdefault(relative, set()).update(arcs)
                if attr_ctx:
                    lines = reached.setdefault(relative, {})
                    for a, b in arcs:
                        if a > 0:
                            lines.setdefault(a, set()).add(attr_ctx)
                        if b > 0:
                            lines.setdefault(b, set()).add(attr_ctx)
            else:
                lines_by_file.setdefault(relative, set()).update(
                    raw.lines(measured) or []
                )
            if file_named:
                lines = reached.setdefault(relative, {})
                for line, ctxs in raw.contexts_by_lineno(measured).items():
                    lines.setdefault(line, set()).update(ctxs)
        return has_arcs, file_named or bool(attr_ctx)
    finally:
        raw.close(force=True)


def measurers(root: Path) -> dict[str, Arcs]:
    """Answer ``coverage.measurers``: this extension reduces coverage.py's arcs."""
    del root
    return {MEASURER: Arcs()}


class Arcs:
    """coverage.py's arcs, reduced to parts in the line format."""

    def leg(
        self, root: Path, units: Sequence[Mapping[str, Any]]
    ) -> list[dict[str, Any]]:
        """One part per unit, in the units' order, from the data a check leg left.

        Each unit is ``{"unit": <its path>, "tests": <the prefix its
        own tests' contexts start with>, "within": [<the path prefixes
        of its closure>]}``; a unit without ``within`` takes every
        file. The leg's data files combine in memory, and a unit's part
        holds the arcs of the files within its closure that its own
        tests reached, each test's context its node id, and that the
        code outside every test reached, import time's: those belong to
        every suite whose closure holds their file. A file the data
        names with no arc is in no unit's part. Where the leg recorded
        any test's context, each part names the contexts that reached
        each of its lines, the empty one for the code outside every
        test, numbered in sorted order; the record renumbers them when
        it stores the part.

        Raises:
            ValueError: when the leg left no data, naming the variable
                that arms the meter; when a unit names no path; or when a
                file's numbers differ from coverage.py's, naming it.
        """
        flat = sorted(root.glob(f"{DATA_FILE}.*"))
        items_root = root / ITEM_COVERAGE_ROOT
        item_dirs: dict[str, list[Path]] = {}
        if items_root.is_dir():
            for path in sorted(items_root.glob(f"*/{DATA_FILE}.*")):
                item_dirs.setdefault(path.parent.name, []).append(path)
        if not flat and not item_dirs:
            raise ValueError(
                f"the leg left no coverage.py data ({DATA_FILE}.*) at {root}:"
                f" inside CI the test runner arms {METER} in pytest's environment,"
                " so the tests and every process they start are metered; a leg"
                " that ran its suites and left no data ran no metered pytest"
            )
        reducer = _Reducer(root)
        parts: list[dict[str, Any]] = []
        flat_shared: CoverageData | None = None
        flat_named = False
        try:
            for index, unit in enumerate(units):
                raw_name = _unit_name(unit, index)
                per_item = item_dirs.get(_item_slug(raw_name), [])
                if per_item:
                    source = _load_coverage_data(per_item)
                    try:
                        named = bool(set(source.measured_contexts()) - {""})
                        name, files, reached = _unit_arcs(
                            source, root, unit, index, contexts=named
                        )
                    finally:
                        source.close(force=True)
                    if not named and files:
                        reached = _file_reached(files, name)
                        named = True
                else:
                    prefix_slug = _item_slug(str(unit.get("tests", f"{raw_name}/")))
                    matching_items = [
                        path
                        for slug, paths in item_dirs.items()
                        if slug.startswith(prefix_slug)
                        for path in paths
                    ]
                    if matching_items:
                        source = _load_coverage_data((*flat, *matching_items))
                        try:
                            named = bool(set(source.measured_contexts()) - {""})
                            name, files, reached = _unit_arcs(
                                source, root, unit, index, contexts=named
                            )
                        finally:
                            source.close(force=True)
                    elif flat:
                        if flat_shared is None:
                            flat_shared = _load_coverage_data(flat)
                            flat_named = bool(
                                set(flat_shared.measured_contexts()) - {""}
                            )
                        named = flat_named
                        name, files, reached = _unit_arcs(
                            flat_shared, root, unit, index, contexts=named
                        )
                    else:
                        named = False
                        name, files, reached = raw_name, {}, {}
                parts.append(
                    reducer.part_from_arcs(
                        name,
                        files,
                        reached if named else None,
                    )
                )
        finally:
            if flat_shared is not None:
                flat_shared.close(force=True)
        return parts

    def left(self, root: Path) -> list[dict[str, Any]]:
        """The part of the data coverage.py left at *root*; none when it left none.

        A file the data names outside *root* is no file of the
        workspace and is left out; one inside it that the checkout no
        longer has is in the part with an empty digest and nothing
        else, since its source cannot be read.

        Raises:
            ValueError: when a file's numbers differ from coverage.py's,
                naming it.
        """
        from coverage import CoverageData

        flat_file = root / DATA_FILE
        item_groups: list[tuple[str, list[Path]]] = []
        items_root = root / ITEM_COVERAGE_ROOT
        if items_root.is_dir():
            by_dir: dict[Path, list[Path]] = {}
            for path in sorted(items_root.glob(f"*/{DATA_FILE}.*")):
                by_dir.setdefault(path.parent, []).append(path)
            for cov_dir, paths in by_dir.items():
                item_groups.append((_read_item_marker(cov_dir), paths))
        has_flat = flat_file.is_file()
        if not has_flat and not item_groups:
            return []
        arcs_by_file: dict[str, set[tuple[int, int]]] = {}
        lines_by_file: dict[str, set[int]] = {}
        reached: dict[str, dict[int, set[str]]] = {}
        has_arcs = False
        named = False
        if has_flat:
            flat_arcs, flat_named = _merge_left_source(
                root,
                (flat_file,),
                fallback_context="",
                arcs_by_file=arcs_by_file,
                lines_by_file=lines_by_file,
                reached=reached,
            )
            has_arcs = has_arcs or flat_arcs
            named = named or flat_named
        for item_ctx, paths in item_groups:
            item_arcs, item_named = _merge_left_source(
                root,
                paths,
                fallback_context=item_ctx,
                arcs_by_file=arcs_by_file,
                lines_by_file=lines_by_file,
                reached=reached,
            )
            has_arcs = has_arcs or item_arcs
            named = named or item_named
        data = CoverageData(no_disk=True)
        try:
            if has_arcs:
                data.add_arcs(arcs_by_file)
                names = {each: each for each in arcs_by_file}
            else:
                data.add_lines(lines_by_file)
                names = {each: each for each in lines_by_file}
            return [
                _Reducer(root).part(LEFT_UNIT, data, names, reached if named else None)
            ]
        finally:
            data.close(force=True)

    def unreached(self, root: Path, files: Sequence[str]) -> dict[str, Any] | None:
        """Analyze unreached Python *files* with coverage.py, honoring ``[run] omit``.

        Returns one line-format part dict holding zero-hit statement and branch
        entries for every existing, non-omitted file in *files*, or ``None`` when
        no file remains after filtering.
        """
        if not files:
            return None
        from coverage import CoverageData
        from coverage.files import GlobMatcher, prep_patterns

        reducer = _Reducer(root)
        omit_patterns = list(reducer.coverage.config.run_omit or ())
        omit_matcher = (
            GlobMatcher(prep_patterns(omit_patterns)) if omit_patterns else None
        )
        kept: dict[str, str] = {}
        for name in sorted(dict.fromkeys(files)):
            full = root / name
            if not full.is_file():
                continue
            if omit_matcher is not None and (
                omit_matcher.match(str(full)) or omit_matcher.match(name)
            ):
                continue
            kept[name] = name
        if not kept:
            return None
        data = CoverageData(no_disk=True)
        try:
            if reducer.coverage.config.branch:
                data.add_arcs({name: [] for name in kept})
            else:
                data.add_lines({name: [] for name in kept})
            return reducer.part(LEFT_UNIT, data, kept)
        finally:
            data.close(force=True)


def _unit_arcs(
    data: CoverageData,
    root: Path,
    unit: Mapping[str, Any],
    index: int,
    *,
    contexts: bool = False,
) -> tuple[str, dict[str, set[tuple[int, int]]], dict[str, dict[int, set[str]]]]:
    """*unit*'s path and the arcs of its closure's files in the leg's *data*.

    The arcs its own tests reached and the arcs the code outside every
    test reached, and with *contexts* the contexts of either kind that
    reached each line of each file; a file is named from *root* with
    forward slashes, whichever platform's leg measured it.

    Raises:
        ValueError: when *unit* names no path, naming its place.
    """
    name = _unit_name(unit, index)
    tests = str(unit.get("tests", f"{name}/"))
    within = unit.get("within")
    prefixes = (
        tuple(str(prefix) for prefix in cast("Iterable[object]", within))
        if within is not None
        else None
    )
    found: dict[str, set[tuple[int, int]]] = {}
    reached: dict[str, dict[int, set[str]]] = {}
    try:
        prefix_pattern = (
            rf"^{re.escape(tests[:-2])}(?:::|$)"
            if tests.endswith("::")
            else rf"^{re.escape(tests)}"
        )
        data.set_query_contexts([prefix_pattern, r"^$"])
        for measured in data.measured_files():
            relative = _relative(measured, root)
            if relative is None or (
                prefixes is not None and not relative.startswith(prefixes)
            ):
                continue
            arcs = data.arcs(measured) or []
            if not arcs:
                continue
            found.setdefault(relative, set()).update(arcs)
            if contexts:
                lines = reached.setdefault(relative, {})
                for line, names in data.contexts_by_lineno(measured).items():
                    lines.setdefault(line, set()).update(names)
    finally:
        data.set_query_contexts(None)
    return name, found, reached


def _relative(filename: str, root: Path) -> str | None:
    """*filename* from the workspace root, with forward slashes; None outside it."""
    name = filename.replace("\\", "/")
    if not Path(name).is_absolute():
        return name
    try:
        return Path(name).relative_to(root).as_posix()
    except ValueError:
        return None


@dataclass(frozen=True)
class _Static:
    """What a file's source says, read once: its digest, reporter, spans and regions.

    Statements, exclusions, single-exit arc targets, branch metadata,
    and each branch's sentence are computed once per file and reused
    across every unit that touches it.
    """

    digest: str
    reporter: PythonFileReporter
    spans: list[list[int]]
    regions: list[list[Any]]
    statements: frozenset[int] = frozenset()
    statements_ranges: str = ""
    excluded: frozenset[int] = frozenset()
    excluded_ranges: str = ""
    kept_lines: frozenset[int] = frozenset()
    multiline: Mapping[int, int] = field(default_factory=dict)
    single_dests: Mapping[int, int] = field(default_factory=dict)
    branches_template: tuple[
        tuple[tuple[int, int], bool, list[Any], list[Any]], ...
    ] = ()
    sentences: dict[tuple[int, int], str] = field(default_factory=dict)

    def sentence(self, source: int, target: int) -> str:
        """Why the branch from *source* to *target* would not run, in a sentence."""
        found = self.sentences.get((source, target))
        if found is None:
            found = self.reporter.missing_arc_description(source, target)
            self.sentences[(source, target)] = found
        return found


class _Reducer:
    """Reduce coverage.py data to parts, reading each file's source once."""

    def __init__(self, root: Path) -> None:
        from coverage import Coverage, __version__, process_startup

        # Creating a read-only Coverage instance for static analysis triggers
        # coverage.py's _prevent_sub_process_measurement(), which clears
        # _auto_save on an enclosing process_startup meter unless restored.
        outer: Any = getattr(process_startup, "coverage", None)
        saved_auto = getattr(outer, "_auto_save", None)
        config = root / CONFIG_FILE
        self.root = root
        self.coverage: Coverage = Coverage(
            data_file=None, config_file=str(config) if config.is_file() else False
        )
        if outer is not None and saved_auto is not None:
            outer._auto_save = saved_auto
        self.version = __version__
        self.known: dict[str, _Static | None] = {}
        runtime = f"{sys.version_info.major}.{sys.version_info.minor}"
        self.measurer: dict[str, Any] = {
            "name": "coverage.py",
            "version": __version__,
            "runtime": f"{platform.python_implementation()} {runtime}",
            "counts": "presence",
            "branches": "targets",
            "regions": ["function", "class"],
            "judges": ["lines", "branches"],
            "columns": False,
        }

    def static(self, name: str) -> _Static | None:
        """The static facts of the file at *name*; None when the checkout has none.

        Raises:
            ValueError: when coverage.py cannot parse the file, naming it.
        """
        if name in self.known:
            return self.known[name]
        from coverage.exceptions import NotPython
        from coverage.python import PythonFileReporter

        path = self.root / name
        if not path.is_file():
            self.known[name] = None
            return None
        reporter = PythonFileReporter(str(path), self.coverage)
        try:
            multiline = reporter.multiline_map()
            regions = [
                [region.kind, region.name, region.start, _ranges(region.lines)]
                for region in reporter.code_regions()
            ]
            statements = frozenset(reporter.lines())
            excluded = frozenset(reporter.excluded_lines())
            kept_lines = statements | excluded
            arc_possibilities = reporter.arcs()
            exit_counts = reporter.exit_counts()
            no_branch = frozenset(reporter.no_branch_lines())
        except NotPython as error:
            raise ValueError(f"{name}: coverage.py cannot read it ({error})") from None
        last: dict[int, int] = {}
        for line, first in multiline.items():
            last[first] = max(last.get(first, first), line)
        dests: dict[int, set[int]] = {}
        for fromno, tono in arc_possibilities:
            dests.setdefault(fromno, set()).add(tono)
        single_dests = {
            fromno: next(iter(tonos))
            for fromno, tonos in dests.items()
            if len(tonos) == 1
        }
        branching = {line for line, exits in exit_counts.items() if exits > 1}
        possible = sorted(
            arc
            for arc in arc_possibilities
            if arc[0] in branching and arc[1] not in excluded
        )
        place: dict[int, int] = {}
        sentences: dict[tuple[int, int], str] = {}
        template: list[tuple[tuple[int, int], bool, list[Any], list[Any]]] = []
        for source, target in possible:
            idx = place.get(source, 0)
            place[source] = idx + 1
            waived = source in no_branch
            if waived:
                why = WAIVED
            else:
                why = reporter.missing_arc_description(source, target)
                sentences[(source, target)] = why
            taken_row: list[Any] = [source, target, idx, 1, why]
            untaken_row: list[Any] = [source, target, idx, 0, why]
            template.append(((source, target), waived, taken_row, untaken_row))
        found = _Static(
            digest=_digest(path.read_bytes()),
            reporter=reporter,
            spans=[[first, end] for first, end in sorted(last.items()) if end > first],
            regions=regions,
            statements=statements,
            statements_ranges=_ranges(statements) if statements else "",
            excluded=excluded,
            excluded_ranges=_ranges(excluded) if excluded else "",
            kept_lines=kept_lines,
            multiline=multiline,
            single_dests=single_dests,
            branches_template=tuple(template),
            sentences=sentences,
        )
        self.known[name] = found
        return found

    def _prepare_contexts(
        self,
        statics: Mapping[str, _Static | None],
        reached: Mapping[str, Mapping[int, Iterable[str]]] | None,
    ) -> tuple[dict[str, dict[int, Iterable[str]]], list[str], dict[str, int]]:
        by_file = {
            name: _drawn((reached or {}).get(name, {}), static)
            for name, static in statics.items()
            if static is not None
        }
        recorded = sorted(
            {
                context
                for lines in by_file.values()
                for held in lines.values()
                for context in held
            }
        )
        index_of = {context: index for index, context in enumerate(recorded)}
        return by_file, recorded, index_of

    def part_from_arcs(
        self,
        unit: str,
        files: Mapping[str, set[tuple[int, int]]],
        reached: Mapping[str, Mapping[int, Iterable[str]]] | None = None,
    ) -> dict[str, Any]:
        """The part of *unit* from executed *files* arcs, reusing static analysis."""
        statics = {name: self.static(name) for name in sorted(files)}
        by_file, recorded, index_of = self._prepare_contexts(statics, reached)
        out: dict[str, Any] = {}
        for name, static in statics.items():
            if static is None:
                out[name] = {"digest": ""}
                continue
            out[name] = self.entry_from_arcs(
                files[name], static, by_file[name], index_of
            )
        return {
            "format": FORMAT,
            "unit": unit,
            "measurer": self.measurer,
            "contexts": recorded,
            "files": out,
        }

    def part(
        self,
        unit: str,
        data: CoverageData,
        names: Mapping[str, str],
        reached: Mapping[str, Mapping[int, Iterable[str]]] | None = None,
    ) -> dict[str, Any]:
        """The part of *unit* from *data*, each file by its name and its key in *data*.

        *reached* maps a file's name to the contexts that reached each
        of its lines; the part numbers the contexts its files' lines
        name, sorted, and keeps them for the statements and the
        excluded lines alone, the lines a page draws them for. Without
        it the part names no context.
        """
        from coverage.results import analysis_from_file_reporter

        statics = {name: self.static(name) for name in sorted(names)}
        by_file, recorded, index_of = self._prepare_contexts(statics, reached)
        files: dict[str, Any] = {}
        for name, static in statics.items():
            if static is None:
                files[name] = {"digest": ""}
                continue
            analysis = analysis_from_file_reporter(
                data, 0, static.reporter, names[name]
            )
            files[name] = self.entry(name, analysis, static, by_file[name], index_of)
        return {
            "format": FORMAT,
            "unit": unit,
            "measurer": self.measurer,
            "contexts": recorded,
            "files": files,
        }

    def entry_from_arcs(
        self,
        raw_arcs: Iterable[tuple[int, int]],
        static: _Static,
        reached: Mapping[int, Iterable[str]],
        index_of: Mapping[str, int],
    ) -> dict[str, Any]:
        """One file's entry from *raw_arcs* and precomputed *static* facts."""
        ml_get = static.multiline.get
        hits = {
            ml_get(lineno, lineno)
            for a, b in raw_arcs
            for lineno in (a, b)
            if lineno > 0
        } & static.statements
        arcs = static.reporter.translate_arcs(raw_arcs)
        if any(a == b for a, b in arcs):
            single_dests = static.single_dests
            new_arcs = {
                (a, b) if a != b else (a, single_dests[a])
                for a, b in arcs
                if a != b or a in single_dests
            }
            arcs_executed = static.reporter.translate_arcs(new_arcs)
        else:
            arcs_executed = arcs
        branches = [
            taken_row if (waived or arc in arcs_executed) else untaken_row
            for arc, waived, taken_row, untaken_row in static.branches_template
        ]
        return _assemble_entry(static, hits, branches, reached, index_of)

    def entry(
        self,
        name: str,
        analysis: Analysis,
        static: _Static,
        reached: Mapping[int, Iterable[str]],
        index_of: Mapping[str, int],
    ) -> dict[str, Any]:
        """One file's entry from coverage.py's analysis of it, checked against it."""
        statements = analysis.statements
        excluded = analysis.excluded
        branching = {line for line, exits in analysis.exit_counts.items() if exits > 1}
        branches: list[list[Any]] = []
        place: dict[int, int] = {}
        possible = sorted(
            arc
            for arc in analysis.arc_possibilities_set
            if arc[0] in branching and arc[1] not in excluded
        )
        for source, target in possible:
            index = place.get(source, 0)
            place[source] = index + 1
            waived = source in analysis.no_branch
            taken = waived or (source, target) in analysis.arcs_executed_set
            why = WAIVED if waived else static.sentence(source, target)
            branches.append([source, target, index, int(taken), why])
        hits = analysis.executed & statements
        self.check(name, analysis, hits, branches)
        return _assemble_entry(static, hits, branches, reached, index_of)

    def check(
        self, name: str, analysis: Analysis, hits: set[int], branches: list[list[Any]]
    ) -> None:
        """Refuse an entry whose numbers differ from coverage.py's, naming the file.

        Raises:
            ValueError: when they differ.
        """
        missing = analysis.statements - hits
        mine = (
            len(analysis.statements),
            len(hits),
            len(branches),
            sum(1 for branch in branches if branch[3]),
            sum(1 for branch in branches if not branch[3] and branch[0] not in missing),
        )
        numbers = analysis.numbers
        theirs = (
            numbers.n_statements,
            numbers.n_executed,
            numbers.n_branches,
            numbers.n_executed_branches,
            numbers.n_partial_branches,
        )
        if mine != theirs:
            raise ValueError(
                f"{name}: the part reads {_counted(mine)}, and coverage.py"
                f" {self.version} reads {_counted(theirs)}; a part whose figure"
                " is not coverage.py's is never handed over"
            )


def _assemble_entry(
    static: _Static,
    hits: Collection[int],
    branches: list[list[Any]],
    reached: Mapping[int, Iterable[str]],
    index_of: Mapping[str, int],
) -> dict[str, Any]:
    """Assemble one line-format file entry from *static* and dynamic hits/branches."""
    found: dict[str, Any] = {"digest": static.digest}
    if static.statements_ranges:
        found["statements"] = static.statements_ranges
    if hits:
        found["hits"] = _ranges(hits)
    if static.excluded_ranges:
        found["excluded"] = static.excluded_ranges
    if static.spans:
        found["spans"] = static.spans
    if branches:
        found["branches"] = branches
    if static.regions:
        found["regions"] = static.regions
    if reached:
        found["reached"] = _reached(reached, index_of)
    return found


def _drawn(
    reached: Mapping[int, Iterable[str]], static: _Static
) -> dict[int, Iterable[str]]:
    """*reached* for the lines a page lists contexts for: statements and exclusions.

    coverage.py's pages list them there alone, and so do the coverage
    extension's; an arc's entry into a line that is neither, a
    module's docstring say, names no line a page draws.
    """
    kept = static.kept_lines
    return {line: held for line, held in reached.items() if line in kept}


def _counted(counts: tuple[int, int, int, int, int]) -> str:
    """Numbers as a refusal names them, with the figure they make."""
    statements, ran, branches, taken, partial = counts
    whole = statements + branches
    figure = 100.0 * (ran + taken) / whole if whole else 100.0
    return (
        f"{ran} of {statements} statements and {taken} of {branches} branches"
        f" run, {partial} partial ({figure:.2f}%)"
    )


def _ranges(lines: Iterable[int]) -> str:
    """*lines* as the line format's range string: ``1-12,15,17-40``."""
    ordered = sorted(set(lines))
    found: list[str] = []
    index = 0
    while index < len(ordered):
        start = end = ordered[index]
        while index + 1 < len(ordered) and ordered[index + 1] == end + 1:
            index += 1
            end = ordered[index]
        found.append(str(start) if start == end else f"{start}-{end}")
        index += 1
    return ",".join(found)


def _reached(
    by_line: Mapping[int, Iterable[str]], index_of: Mapping[str, int]
) -> dict[str, Any]:
    """The contexts that reached each line, as the line format keeps them."""
    sets: dict[frozenset[int], int] = {}
    lines: list[list[int]] = []
    get_idx = index_of.__getitem__
    for line in sorted(by_line):
        held = frozenset(map(get_idx, by_line[line]))
        lines.append([line, sets.setdefault(held, len(sets))])
    return {"sets": [_packed(held) for held in sets], "lines": lines}


def _packed(indexes: Iterable[int]) -> str:
    """A set of indexes as the line format writes it: ``0,0,297`` for 0, 1 and 299.

    It sorts the indexes and writes the first, then for each next one
    how many indexes it skips past the one before, each number in
    decimal, comma-separated: digits and commas alone, never a letter,
    so no set's text matches the shape of an access token a forge's
    push protection refuses. The empty set is the empty string.
    """
    previous = -1
    gaps: list[str] = []
    for value in sorted(indexes):
        gaps.append(str(value - previous - 1))
        previous = value
    return ",".join(gaps)


def _digest(content: bytes) -> str:
    """The git blob id of *content* as text, the line format's ``digest``.

    Each CRLF in *content* counts as LF, so the digest is the blob id
    git stores for a text file whatever line endings a checkout gives
    it: Git for Windows checks text out with CRLF, and a file reduced
    there has the digest of the same file reduced on Linux.
    """
    text = content.replace(b"\r\n", b"\n")
    header = f"blob {len(text)}\0".encode("ascii")
    return hashlib.sha1(header + text, usedforsecurity=False).hexdigest()
