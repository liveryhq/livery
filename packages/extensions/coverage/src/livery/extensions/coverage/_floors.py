"""Each package's coverage policy, its measured figure, the preview and the floors.

A package states its policy in its ``[coverage]`` table, a table this
extension declares: a floor, the mark on the store, or no verdict at
all (`coverage_policy`). The figure is one computation, `figures`, over
merged parts in the line format: each source file's measurer judges
what it names, its lines alone or its lines and branches. The gate job
judges it over the union of every leg (`enforce_coverage`), and a
machine's run of the tests prints it over its own run, beside each
floor, as a preview that judges nothing (`report_coverage`); both read
their data through `measured_coverage`. The coverage pages state each
package's floor in the words `floor_status` gives.
"""

from __future__ import annotations

import configparser
import fnmatch
import os
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from functools import partial
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any

import livery.footman as footman
from livery.extensions.coverage import _marks
from livery.extensions.coverage._format import (
    COUNTS,
    LINES,
    NO_BRANCHES,
    PRESENCE,
    Entry,
    Measurer,
    Merged,
    OtherVersion,
    Part,
    PartError,
    decode,
    digest,
    merge,
    numbers,
    ranges,
)
from livery.extensions.coverage._leg import suites_of
from livery.extensions.coverage._marks import AUTO_RATCHET, DEFAULT_EPSILON
from livery.extensions.coverage._parts import (
    MEASURERS,
    is_cpp_package,
    is_measurable_package,
    is_python_package,
    is_rust_package,
    native,
    part_files,
    read_part,
    read_union,
    reduced,
)
from livery.footman import fail
from livery.workshop import (
    WORKSPACE_TESTS,
    effective_package_contract,
    read_contract,
    read_package_contract,
    rewrite_package_scalar,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    from livery.workshop import Package

#: The floor a package with tests is judged at when its contract names none.
DEFAULT_FLOOR = 100.0

#: What a coverage line says of a package its contract leaves unjudged.
UNJUDGED = "not judged: its [coverage] table sets required = false"


@dataclass(frozen=True)
class FloorPolicy:
    """How a package's coverage is judged: a floor, the ratchet, or not at all.

    Attributes:
        floor: The percentage, or ``None`` under auto-ratchet and when
            nothing judges the package.
        ratchet: Whether the mark on the store is the floor.
        epsilon: The tolerance in percentage points, in both modes.
        required: Whether anything judges the package; ``False`` gives
            no verdict and records no mark.
        default: Whether the floor is the default, the contract naming none.
    """

    floor: float | None
    ratchet: bool
    epsilon: float
    required: bool = True
    default: bool = False


def _package_root(package: Package) -> Path | None:
    """Return the workspace root inferred from *package*'s path and directory."""
    parts = [p for p in PurePosixPath(package.path).parts if p not in ("", ".")]
    if not parts or len(parts) > len(package.directory.parents):
        return None
    root = package.directory.parents[len(parts) - 1]
    return None if root == package.directory else root


def _has_coverable_sources(package: Package) -> bool:
    """Whether *package* holds at least one non-omitted coverable source file."""
    if not is_measurable_package(package):
        return False
    root = _package_root(package)
    if root is None:
        return False
    py_files, cpp_files = _package_source_files(root, package)
    if not py_files and not cpp_files:
        return False
    entries = _unreached_entries(root, (package,), {})
    return any(
        numbers(reading.entry, reading.measurer).coverable > 0
        for reading in entries.values()
    )


def root_contract_of(root: Path | None) -> Mapping[str, Any]:
    """The root contract at *root*; empty when there is none.

    Reading it checks every package's contract for a change, so a pass
    over many packages reads it once and hands it to `coverage_policy`.
    """
    if root is None or not (root / "workshop.toml").is_file():
        return {}
    return read_contract(root)


def _subtree_sets_key(
    root_contract: Mapping[str, Any], package: Package, key: str
) -> bool:
    """Whether any enclosing ``[subtrees."<prefix>".coverage]`` sets *key*."""
    raw_subtrees = root_contract.get("subtrees")
    if not isinstance(raw_subtrees, dict):
        return False
    for raw_prefix, raw_table in raw_subtrees.items():
        if not isinstance(raw_prefix, str) or not isinstance(raw_table, dict):
            continue
        norm = raw_prefix.strip().replace("\\", "/").strip("/")
        if not norm:
            continue
        if package.path == norm or package.path.startswith(f"{norm}/"):
            cov = raw_table.get("coverage")
            if isinstance(cov, dict) and key in cov:
                return True
    return False


def coverage_policy(
    package: Package, *, root_contract: Mapping[str, Any] | None = None
) -> FloorPolicy | None:
    """The package's ``[coverage]`` policy, or ``None`` when it has none.

    The floor is a percentage, or the mode ``"auto-ratchet"``; anything
    else refuses by name. A measurable (Python, C++, or Rust) package that has
    tests or coverable source files and names no floor inherits enclosing
    ``[subtrees."<prefix>".coverage]`` then root ``[coverage] floor``
    (default 100); a non-measurable package or one with neither tests nor
    coverable source files has no policy. ``required = false`` leaves the
    package unjudged on purpose, and a floor beside it refuses. ``epsilon``
    is a number of percentage points, inheriting enclosing subtree then root
    ``[coverage] epsilon`` (0.5 when absent); a negative one refuses.

    *root_contract* is the workspace's root contract as `root_contract_of`
    reads it, and is read here when absent.
    """
    ws_root = _package_root(package)
    if root_contract is None:
        root_contract = root_contract_of(ws_root)
    own = read_package_contract(package)
    own_table = own.get("coverage") or {}
    effective = effective_package_contract(
        ws_root, package, root_contract=root_contract, package_contract=own
    )
    table = effective.get("coverage") or {}
    raw_own_floor = own_table.get("floor") if isinstance(own_table, dict) else None
    raw_own_epsilon = own_table.get("epsilon") if isinstance(own_table, dict) else None
    raw = table.get("floor") if isinstance(table, dict) else None
    raw_epsilon = table.get("epsilon") if isinstance(table, dict) else None
    # The contract's judge holds the epsilon to a number and required
    # to a boolean.
    epsilon = float(raw_epsilon if raw_epsilon is not None else DEFAULT_EPSILON)
    if epsilon < 0:
        where = package.path if raw_own_epsilon is not None else "workshop.toml"
        fail(f"{where}: [coverage] epsilon must not be negative")
    if isinstance(table, dict) and not table.get("required", True):
        if raw is not None:
            fail(
                f"{package.path}: [coverage] floor is {raw!r} beside required ="
                " false; a package nothing judges keeps no floor, so remove one"
                " of the two"
            )
        return FloorPolicy(None, False, epsilon, required=False)
    subtree_floor = raw_own_floor is None and _subtree_sets_key(
        root_contract, package, "floor"
    )
    is_default = raw_own_floor is None and not subtree_floor
    if raw_own_floor is None:
        if not is_measurable_package(package):
            return None
        if not suites_of((package,)) and not _has_coverable_sources(package):
            return None
        if raw is None:
            return FloorPolicy(DEFAULT_FLOOR, False, epsilon, default=True)
        if raw == AUTO_RATCHET:
            return FloorPolicy(None, True, epsilon, default=is_default)
        if isinstance(raw, str):
            fail(
                "workshop.toml: [coverage] floor is a percentage or"
                f' "{AUTO_RATCHET}"; found {raw!r}'
            )
        return FloorPolicy(float(raw), False, epsilon, default=is_default)
    if raw == AUTO_RATCHET:
        return FloorPolicy(None, True, epsilon)
    if isinstance(raw, str):
        fail(
            f"{package.path}: [coverage] floor is a percentage or"
            f' "{AUTO_RATCHET}"; found {raw!r}'
        )
    assert raw is not None
    return FloorPolicy(float(raw), False, epsilon)


def coverage_floor(package: Package) -> float | None:
    """The floor the package's coverage is judged at, or None.

    ``None`` under auto-ratchet too, whose floor is the mark on the
    store, and when nothing judges the package; ``coverage_policy``
    tells them apart.
    """
    policy = coverage_policy(package)
    return None if policy is None else policy.floor


def _floor_words(policy: FloorPolicy) -> str:
    """The floor as a coverage line names it, saying when it is the default."""
    assert policy.floor is not None
    return f"floor {policy.floor:.1f}%" + (" by default" if policy.default else "")


def floor_status(
    package: Package, marks: Mapping[str, _marks.Mark] | None = None
) -> str:
    """The line a package's coverage pages state about its floor.

    The floor its contract names, or the default one; under auto-ratchet
    the mark it ratchets to, from *marks*, the marks read from the state
    store, and the mode alone when they were not read (None); or that
    nothing judges it: on purpose, ``required = false``, or for want of
    tests.
    """
    policy = coverage_policy(package)
    if policy is None:
        return "Not judged: the package has no tests and names no floor."
    if not policy.required:
        return f"{UNJUDGED[0].upper()}{UNJUDGED[1:]}."
    epsilon = f"with an epsilon of {policy.epsilon}%"
    if not policy.ratchet:
        assert policy.floor is not None
        default = " by default" if policy.default else ""
        return (
            f"Floor: {policy.floor:.1f}%{default}, {epsilon}; the gate job judges"
            " the union of every leg against it."
        )
    if marks is None:
        return f"Floor: the mark on the state store, {epsilon}."
    mark = marks.get(package.path)
    if mark is None:
        return "Floor: the mark on the state store, which the next CI run records."
    return (
        f"Floor: the mark on the state store, {mark.value:.1f}% ({mark.kind} by"
        f" {mark.by}), {epsilon}."
    )


#: The category of a package's files its figure counts.
SOURCE = "source"

_SKIP_DIRS = frozenset(
    {
        "__pycache__",
        ".venv",
        ".git",
        "build",
        "dist",
        "node_modules",
        ".pytest_cache",
        "htmlcov",
    }
)
_CPP_SUFFIXES = frozenset({".c", ".cc", ".cpp", ".cxx"})
_RUST_SUFFIXES = frozenset({".rs"})
_CPP_BLOCK_COMMENT_RE = re.compile(r"/\*.*?\*/", re.DOTALL)
_CPP_LINE_COMMENT_RE = re.compile(r"//[^\n]*")
_FALLBACK_PY_MEASURER = Measurer(
    "coverage.py", counts=PRESENCE, branches=NO_BRANCHES, judges=(LINES,)
)
_FALLBACK_CPP_MEASURER = Measurer(
    "native", counts=COUNTS, branches=NO_BRANCHES, judges=(LINES,)
)


@dataclass(frozen=True)
class PackageFigure:
    """One measured package's percentage and statement/branch totals."""

    percent: float
    covered: int
    coverable: int


def _holds_maturin(package: Package) -> bool:
    """Whether *package*'s extension set holds ``maturin``."""
    if "maturin" in package.extensions:
        return True
    from livery.workshop import extension_set

    return "maturin" in extension_set(package)


def _is_measured_source(package: Package, rel_pkg: str) -> bool:
    """Whether *rel_pkg* inside *package* is runtime source judged by coverage."""
    from livery.workshop import category_of

    if category_of(package, rel_pkg).name != SOURCE:
        return False
    return not (
        (rel_pkg == "build.rs" or rel_pkg.endswith("/build.rs"))
        and is_rust_package(package)
    )


def _package_source_files(root: Path, package: Package) -> tuple[list[str], list[str]]:
    """On-disk ``source`` Python and native files in *package*, sorted by POSIX path."""
    del root
    want_py = is_python_package(package)
    want_cpp = is_cpp_package(package)
    want_rust = is_rust_package(package) and (not want_py or _holds_maturin(package))
    if not (want_py or want_cpp or want_rust) or not package.directory.is_dir():
        return [], []
    py_files: list[str] = []
    cpp_files: list[str] = []
    for dirpath, dirnames, filenames in os.walk(package.directory):
        dirnames[:] = sorted(name for name in dirnames if name not in _SKIP_DIRS)
        base = Path(dirpath)
        for filename in sorted(filenames):
            path = base / filename
            suffix = path.suffix.lower()
            is_py = want_py and suffix == ".py"
            is_native = (want_cpp and suffix in _CPP_SUFFIXES) or (
                want_rust and suffix in _RUST_SUFFIXES
            )
            if not (is_py or is_native):
                continue
            rel_pkg = path.relative_to(package.directory).as_posix()
            if not _is_measured_source(package, rel_pkg):
                continue
            rel = f"{package.path}/{rel_pkg}"
            if is_py:
                py_files.append(rel)
            else:
                cpp_files.append(rel)
    return sorted(py_files), sorted(cpp_files)


def _parse_coveragerc_omits(root: Path) -> tuple[str, ...]:
    """Read ``[run] omit`` patterns from ``.coveragerc`` at *root*, if present."""
    config_path = root / ".coveragerc"
    if not config_path.is_file():
        return ()
    parser = configparser.ConfigParser(interpolation=None)
    parser.read(config_path, encoding="utf-8")
    raw = parser.get("run", "omit", fallback="")
    patterns: list[str] = []
    for line in raw.splitlines():
        for piece in line.split(","):
            cleaned = piece.strip()
            if cleaned:
                patterns.append(cleaned)
    return tuple(patterns)


def _matches_omit(root: Path, rel: str, patterns: Sequence[str]) -> bool:
    """Whether *rel* (or its path under *root*) matches any ``[run] omit`` pattern."""
    full = (root / rel).as_posix()
    for pat in patterns:
        norm = pat.replace("\\", "/")
        if fnmatch.fnmatch(rel, norm) or fnmatch.fnmatch(full, norm):
            return True
    return False


def _cpp_statement_lines(source: str) -> frozenset[int]:
    """Approximate executable lines of an unreached C/C++ source file."""
    cleaned = _CPP_BLOCK_COMMENT_RE.sub(
        lambda match: "\n" * match.group(0).count("\n"), source
    )
    cleaned = _CPP_LINE_COMMENT_RE.sub("", cleaned)
    lines: set[int] = set()
    for lineno, text in enumerate(cleaned.splitlines(), start=1):
        stripped = text.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if any(ch.isalnum() for ch in stripped):
            lines.add(lineno)
    return frozenset(lines)


def _unreached_entries(
    root: Path,
    packages: Iterable[Package],
    existing_files: Mapping[str, Merged],
) -> dict[str, Merged]:
    """Build zero-hit readings for on-disk ``source`` files not in *existing_files*."""
    from livery.extensions.coverage._local_diff import _ast_unimported_counts
    from livery.workshop import answer

    missing_py: list[str] = []
    missing_cpp: list[str] = []
    for package in packages:
        if package.path == WORKSPACE_TESTS or not is_measurable_package(package):
            continue
        py_files, cpp_files = _package_source_files(root, package)
        missing_py.extend(rel for rel in py_files if rel not in existing_files)
        missing_cpp.extend(rel for rel in cpp_files if rel not in existing_files)
    unreached: dict[str, Merged] = {}
    if missing_py:
        handled_py = False
        reductions = (
            answer(root, MEASURERS) if (root / "workshop.toml").is_file() else {}
        )
        for name, reduction in sorted(reductions.items()):
            analyze_unreached = getattr(reduction, "unreached", None)
            if not callable(analyze_unreached):
                continue
            source = f"the {name} measurer's unreached source files"
            raw_part = analyze_unreached(root, missing_py)
            if raw_part is not None:
                part = decode(raw_part, source=source)
                for rel, entry in part.files.items():
                    unreached[rel] = Merged(part.measurer, entry, ())
            handled_py = True
            break
        if not handled_py:
            omits = _parse_coveragerc_omits(root)
            for rel in missing_py:
                if omits and _matches_omit(root, rel, omits):
                    continue
                content = (root / rel).read_bytes()
                stmt_lines, _ = _ast_unimported_counts(
                    content.decode("utf-8", errors="replace")
                )
                entry = Entry(digest=digest(content), statements=stmt_lines)
                unreached[rel] = Merged(_FALLBACK_PY_MEASURER, entry, ())
    for rel in missing_cpp:
        content = (root / rel).read_bytes()
        stmts = _cpp_statement_lines(content.decode("utf-8", errors="replace"))
        entry = Entry(digest=digest(content), statements=stmts)
        unreached[rel] = Merged(_FALLBACK_CPP_MEASURER, entry, ())
    return unreached


def package_figures(
    root: Path,
    files: Mapping[str, Merged],
    units: Iterable[str],
    packages: tuple[Package, ...],
) -> dict[str, PackageFigure]:
    """Each measured package's figure and totals over all non-omitted source files."""
    held = set(units)
    natives = {package.path for package in packages if native(package)}
    others = any(unit not in natives for unit in held)
    eligible = [
        package
        for package in packages
        if is_measurable_package(package)
        and not ((package.path not in held) if package.path in natives else not others)
    ]
    unreached = _unreached_entries(root, eligible, files)
    combined_files: Mapping[str, Merged] = (
        {**unreached, **files} if unreached else files
    )
    found: dict[str, PackageFigure] = {}
    for package in eligible:
        prefix = f"{package.path}/"
        covered = coverable = 0
        for name, reading in combined_files.items():
            if not name.startswith(prefix) or not (root / name).is_file():
                continue
            if not _is_measured_source(package, name[len(prefix) :]):
                continue
            counted = numbers(reading.entry, reading.measurer)
            covered += counted.covered
            coverable += counted.coverable
        percent = 100.0 * covered / coverable if coverable else 100.0
        found[package.path] = PackageFigure(percent, covered, coverable)
    return found


def figures(
    root: Path,
    files: Mapping[str, Merged],
    units: Iterable[str],
    packages: tuple[Package, ...],
) -> dict[str, float]:
    """Each measured package's figure over its source files in *files* and on disk.

    A file counts in the package that holds it when its category there
    is ``source`` and the checkout holds it, so a test's own lines and a
    build script never dilute the figure, and a module a test built
    under its temporary directory counts nowhere. Non-omitted on-disk
    ``source`` files in Python and C++ packages that no test reached
    count at zero hits against the package total. Each file counts what
    its measurer judges (`numbers`): coverage.py's statements and
    branches, a native measurer's lines alone, the figure being what is
    covered over what can be. Non-Python/non-C++ packages are omitted.

    *units* are the units whose parts *files* merged. A native
    package is measured only when its own suite's parts are among them,
    since its suite's measurer leaves them; any other package is
    measured when any unit that is not a native suite's is. A package
    not measured has no figure.
    """
    return {
        path: fig.percent
        for path, fig in package_figures(root, files, units, packages).items()
    }


def _measured_files(
    root: Path, packages: tuple[Package, ...], *, none_ok: bool = False
) -> tuple[Mapping[str, Merged], tuple[str, ...]]:
    """Load the merged coverage files and units at *root* (union or last local run)."""
    try:
        unioned = read_union(root)
    except PartError as error:
        fail(f"coverage: {error}")
    if unioned is not None:
        return unioned.files, unioned.units
    files, units = _left_files(root)
    if not units and not none_ok and not all(native(item) for item in packages):
        fail(
            "coverage: nothing measured here: no union was written at"
            f" {root}, and no measured run on this machine left data; run the"
            " tests measured first"
        )
    return files, units


def measured_coverage(
    root: Path, packages: tuple[Package, ...], *, none_ok: bool = False
) -> dict[str, float]:
    """Each measured package's figure (`figures`) over the measured data at *root*.

    In the gate job the data is the union every leg's parts and the
    records' made, which its judge wrote at *root*. Anywhere else it is
    what the last run on this machine left: the parts a native suite's
    measurer left, and the parts the listed reductions make of the rest
    of the data. Both preview and union include every non-omitted
    on-disk ``source`` file (counting unreached files at 0/N) so they
    agree on every file. A run that left no data for a package that is
    not native is empty under *none_ok*, and refuses otherwise.
    """
    files, units = _measured_files(root, packages, none_ok=none_ok)
    return figures(root, files, units, packages)


_DEFAULT_MEASURED_COVERAGE = measured_coverage


@dataclass(frozen=True)
class FileReport:
    """Per-file missing statements and partial branches across any measurer."""

    path: str
    measurer: str
    statements: int
    missed_statements: int
    branches: int
    partial_branches: int
    percent: float
    missing_lines: str
    missing_branches: tuple[str, ...]


def _missing_branches(entry: Entry, missing_lines: frozenset[int]) -> tuple[str, ...]:
    """Format uncovered branches on executed lines for any measurer format."""
    found: list[str] = []
    for branch in entry.branches:
        if branch.taken > 0 or branch.source in missing_lines:
            continue
        if branch.target is None:
            found.append(f"{branch.source}#{branch.index}")
        elif branch.target < 0:
            found.append(f"{branch.source}->exit")
        else:
            found.append(f"{branch.source}->{branch.target}")
    for line, total, ran in entry.branch_counts:
        if ran < total and line not in missing_lines:
            found.append(f"{line} ({ran}/{total})")
    return tuple(found)


def _normalize_filter(raw: str) -> str:
    cleaned = raw.strip().replace("\\", "/")
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    return cleaned.strip("/")


def _matches_filter(path: str, prefix: str) -> bool:
    return path == prefix or path.startswith(f"{prefix}/")


def format_report(
    root: Path,
    packages: tuple[Package, ...],
    *,
    paths: Sequence[str] = (),
    all_files: bool = False,
) -> list[str]:
    """Build per-package and per-file missing-coverage lines across all measurers.

    Works identically across Python (``coverage.py``), C++ (``gcov`` /
    ``llvm-cov``), and any other language whose measurer writes coverage
    parts or registers a reduction. Refuses when *paths* names a path that
    matches no measured package or source file, or when no measured data
    exists at *root*.
    """
    files, units = _measured_files(root, packages, none_ok=False)
    filters = tuple(item for item in (_normalize_filter(raw) for raw in paths) if item)
    held = set(units)
    natives = {package.path for package in packages if native(package)}
    others = any(unit not in natives for unit in held)
    eligible = [
        package
        for package in packages
        if package.path != WORKSPACE_TESTS
        and is_measurable_package(package)
        and not ((package.path not in held) if package.path in natives else not others)
    ]
    unreached = _unreached_entries(root, eligible, files)
    combined_files: Mapping[str, Merged] = (
        {**unreached, **files} if unreached else files
    )

    lines: list[str] = []
    matched_filters: set[str] = set()
    for package in eligible:
        prefix = f"{package.path}/"
        pkg_filter_hit = False
        if filters:
            for flt in filters:
                if _matches_filter(package.path, flt) or flt.startswith(prefix):
                    pkg_filter_hit = True
            if not pkg_filter_hit:
                continue

        reports: list[FileReport] = []
        covered = coverable = 0
        for name, reading in sorted(combined_files.items()):
            if not name.startswith(prefix) or not (root / name).is_file():
                continue
            if not _is_measured_source(package, name[len(prefix) :]):
                continue
            if filters:
                hits = [
                    flt
                    for flt in filters
                    if _matches_filter(name, flt) or _matches_filter(package.path, flt)
                ]
                if not hits:
                    continue
                matched_filters.update(hits)
            counted = numbers(reading.entry, reading.measurer)
            covered += counted.covered
            coverable += counted.coverable
            missing = reading.entry.statements - reading.entry.executed
            missing_br = _missing_branches(reading.entry, missing)
            pct = (
                100.0 * counted.covered / counted.coverable
                if counted.coverable
                else 100.0
            )
            reports.append(
                FileReport(
                    path=name,
                    measurer=reading.measurer.name,
                    statements=counted.statements,
                    missed_statements=len(missing),
                    branches=counted.branches,
                    partial_branches=counted.partial,
                    percent=pct,
                    missing_lines=ranges(missing),
                    missing_branches=missing_br,
                )
            )
        if filters and not reports:
            pkg_hits = [flt for flt in filters if _matches_filter(package.path, flt)]
            if not pkg_hits:
                continue
            matched_filters.update(pkg_hits)
        pkg_pct = 100.0 * covered / coverable if coverable else 100.0
        zero_note = ", 0 statements" if coverable == 0 else ""
        gaps = [
            item for item in reports if item.missed_statements or item.partial_branches
        ]
        if not gaps and not all_files:
            lines.append(
                f"  {package.path}: {pkg_pct:.1f}% ({covered}/{coverable}{zero_note})"
                " - no missing lines or branches"
            )
            continue
        lines.append(
            f"  {package.path}: {pkg_pct:.1f}% ({covered}/{coverable}{zero_note})"
        )
        shown = reports if all_files else gaps
        for item in shown:
            parts: list[str] = []
            if item.missing_lines:
                parts.append(f"lines {item.missing_lines}")
            if item.missing_branches:
                parts.append(f"branches {', '.join(item.missing_branches)}")
            detail = "; ".join(parts) if parts else "covered"
            lines.append(
                f"    {item.path}  {item.percent:5.1f}%  [{item.measurer}]  {detail}"
            )

    if filters:
        unmatched = [flt for flt in filters if flt not in matched_filters]
        if unmatched:
            fail(
                "coverage: no measured package or source file matches "
                + ", ".join(repr(item) for item in unmatched)
            )
    if not lines:
        fail("coverage: nothing measured here; run the tests measured first")
    return lines


def _left_files(root: Path) -> tuple[Mapping[str, Merged], tuple[str, ...]]:
    """The files the last run on this machine measured, merged; and their units.

    A part of another format version is named and left out; a part off
    the format refuses, naming its source and the key.
    """
    from livery.workshop import answer

    parts: list[Part] = []
    for path in part_files(root):
        try:
            parts.append(read_part(path, root))
        except OtherVersion as error:
            print(f"  coverage: {error}; the figure reads without it")
        except PartError as error:
            fail(f"coverage: {error}")
    for name, reduction in sorted(answer(root, MEASURERS).items()):
        source = f"the {name} measurer's data on this machine"
        for item in reduced(partial(reduction.left, root), source):
            try:
                part = decode(item, source=source)
            except OtherVersion as error:
                print(f"  coverage: {error}; the figure reads without it")
                continue
            except PartError as error:
                fail(f"coverage: {error}")
            parts.append(part)
    names = sorted({name for part in parts for name in part.files})
    current = {
        name: digest((root / name).read_bytes())
        for name in names
        if (root / name).is_file()
    }
    return (
        merge(parts, current, contexts=False).files,
        tuple(part.unit for part in parts),
    )


def report_coverage(
    root: Path, packages: tuple[Package, ...], *, partial: bool = False
) -> None:
    """Print each package's local coverage and fail guaranteed 100%-floor CI misses.

    One machine's run misses the platform branches and the task
    shells only the measured CI union reaches, so the local number is
    a low-biased preview: it informs, and the aggregating CI job's
    union is what the floors gate. On a full closure run, however, a
    100%-floor package whose changed non-platform lines alone exceed its
    ``epsilon`` budget cannot clear the CI union even if every other line
    reached 100%, so it fails immediately with a ``coverage.report`` hint.
    """
    from livery.extensions.coverage._local_diff import check_local_100_floors

    files: Mapping[str, Merged] = {}
    zero_stmts: set[str] = set()
    if measured_coverage is _DEFAULT_MEASURED_COVERAGE:
        files, units = _measured_files(root, packages, none_ok=True)
        figs = package_figures(root, files, units, packages)
        measured = {path: fig.percent for path, fig in figs.items()}
        zero_stmts = {path for path, fig in figs.items() if fig.coverable == 0}
    else:
        measured = measured_coverage(root, packages, none_ok=True)
    if not measured:
        print(
            "  coverage: nothing measured by this run (its tests reached no"
            " source); the CI union judges the floors"
        )
    policies: dict[str, FloorPolicy | None] = {}
    root_contract = root_contract_of(root)
    for package in packages:
        if package.path == WORKSPACE_TESTS:
            continue  # a unit of the union, never a package with a floor
        policy = coverage_policy(package, root_contract=root_contract)
        policies[package.path] = policy
        if policy is None:
            continue
        if package.path not in measured:
            if native(package):
                print(
                    f"  coverage {package.path}: not measured here (its tests did"
                    " not run, or ran without their measurer)"
                )
            continue
        percent = measured[package.path]
        zero_tag = " (0 statements)" if package.path in zero_stmts else ""
        if not policy.required:
            judged = UNJUDGED
        elif policy.ratchet:
            judged = "the mark on the store judges the CI union"
        else:
            judged = f"{_floor_words(policy)} judges the CI union"
        print(f"  coverage {package.path}: {percent:.1f}%{zero_tag} here ({judged})")
    if not measured:
        return
    if measured_coverage is not _DEFAULT_MEASURED_COVERAGE:
        files, _units = _measured_files(root, packages, none_ok=True)
    hints, problems = check_local_100_floors(
        root, packages, policies, files, partial=partial
    )
    for hint in hints:
        print(hint)
    if problems:
        fail(
            "coverage on changed lines cannot clear the CI union floors:\n  "
            + "\n  ".join(problems)
            + "\n  raise the code, or lower a floor deliberately"
        )


def previewer(root: Path) -> Callable[[Path, tuple[Package, ...]], None]:
    """Answer ``python.test.preview`` with the function that prints the preview.

    The python extension asks with the workspace root, which the answer
    does not depend on, after a machine's run of the suites, and calls
    the answer with the root and the packages the run tested.
    """
    del root
    return report_coverage


def enforce_coverage(root: Path, packages: tuple[Package, ...]) -> dict[str, float]:
    """Fail any package measurably below its floor; the measured percentages.

    A floor, the package's own or the default, passes at the floor
    minus the package's epsilon. Under auto-ratchet the floor is the
    mark on the store minus epsilon: a run with no mark records one and
    passes, a run that clears the mark by more than epsilon raises it
    (only a main push CI run writes, in one batched put; a local or PR
    run does not), and a store that cannot be read falls open with its
    reason and writes nothing. A package whose contract sets
    ``required = false`` gets no verdict and no mark, and its line says
    so. Any judged package with stale-only carried files fails by name.
    Every verdict prints with its numbers, so the numbers on screen are
    the numbers enforced.
    """
    from livery.workshop import ci_run, is_main_push

    stale_only: tuple[str, ...] = ()
    zero_stmts: set[str] = set()
    if measured_coverage is _DEFAULT_MEASURED_COVERAGE:
        files, units = _measured_files(root, packages)
        unioned = read_union(root)
        stale_only = unioned.stale_only if unioned is not None else ()
        figs = package_figures(root, files, units, packages)
        measured = {path: fig.percent for path, fig in figs.items()}
        zero_stmts = {path for path, fig in figs.items() if fig.coverable == 0}
    else:
        measured = measured_coverage(root, packages)
    root_contract = root_contract_of(root)
    policies = {
        package.path: coverage_policy(package, root_contract=root_contract)
        for package in packages
    }
    stale_by_pkg: dict[str, list[str]] = {}
    if stale_only:
        for package in packages:
            prefix = f"{package.path}/"
            hits = [
                name
                for name in stale_only
                if name.startswith(prefix)
                and (root / name).is_file()
                and _is_measured_source(package, name[len(prefix) :])
            ]
            if hits:
                stale_by_pkg[package.path] = hits
    ratcheted = [
        p for p in packages if (policies[p.path] or FloorPolicy(None, False, 0)).ratchet
    ]
    current: dict[str, _marks.Mark] | None = {}
    marks_why = ""
    if ratcheted:
        current, marks_why = _marks.marks(root)
    run = ci_run()
    problems: list[str] = []
    pending_marks: list[_marks.MarkUpdate] = []
    for package in packages:
        policy = policies[package.path]
        if policy is None:
            continue
        zero_tag = " (0 statements)" if package.path in zero_stmts else ""
        if not policy.required:
            reached = measured.get(package.path)
            figure = "not measured" if reached is None else f"{reached:.1f}%{zero_tag}"
            print(f"  coverage {package.path}: {figure} ({UNJUDGED})")
            continue
        if package.path not in measured and native(package):
            print(f"  coverage {package.path}: not measured")
            problems.append(
                f"{package.path}: not measured; its tests ran without their"
                " measurer, or never ran, and an unmeasured suite never passes"
            )
            continue
        pkg_stale = stale_by_pkg.get(package.path)
        if pkg_stale:
            problems.append(
                f"{package.path}: stale carried coverage for {', '.join(pkg_stale)}"
                " (no reading matches the checkout content)"
            )
        percent = measured.get(package.path, 0.0)
        if not policy.ratchet:
            assert policy.floor is not None
            print(
                f"  coverage {package.path}: {percent:.1f}%{zero_tag}"
                f" ({_floor_words(policy)}, epsilon {policy.epsilon}%)"
            )
            if percent < policy.floor - policy.epsilon:
                which = "default" if policy.default else "committed"
                hint = (
                    "; [coverage] floor in its workshop.toml names another"
                    if policy.default
                    else ""
                )
                problems.append(
                    f"{package.path}: {percent:.1f}% is below the {which} floor of"
                    f" {policy.floor:.1f}% by more than the {policy.epsilon}%"
                    f" epsilon{hint}"
                )
            continue
        if current is None:
            print(
                f"  coverage {package.path}: {percent:.1f}%{zero_tag} (auto-ratchet:"
                f" {marks_why}; the gate falls open and records nothing)"
            )
            continue
        (verdict,) = _marks.judge(
            {package.path: percent}, current, {package.path: policy.epsilon}
        )
        print(_marks.render(verdict))
        if not verdict.ok:
            assert verdict.mark is not None
            problems.append(
                f"{package.path}: {percent:.1f}% is below its mark of"
                f" {verdict.mark.value:.1f}% by more than the {policy.epsilon}%"
                f" epsilon; raise the code, or lower the mark deliberately with"
                f" `{footman.prog()} coverage.accept {package.path} <value>"
                " --reason=...`"
            )
            continue
        if verdict.raises:
            if run is None:
                print("    (a CI run records the mark; this run does not)")
                continue
            if run.is_fork_pr:
                print("  fork PR: read-only mode, skipping state-store writes")
                continue
            if not is_main_push(run):
                print("    (marks are recorded on main alone; this run does not write)")
                continue
            pending_marks.append(
                _marks.MarkUpdate(
                    package=package.path,
                    value=percent,
                    kind="first" if verdict.mark is None else "ratchet",
                    by=f"run {run.run_id}",
                )
            )
    if problems:
        fail(
            "coverage fell below the floors:\n  "
            + "\n  ".join(problems)
            + "\n  raise the code, or lower a floor deliberately"
        )
    if pending_marks:
        why = _marks.write_marks(root, pending_marks)
        print(f"    {'recorded' if not why else 'not recorded: ' + why}")
    return measured


def ratchet_floors(
    root: Path,
    packages: tuple[Package, ...],
    *,
    paths: Sequence[str] = (),
) -> list[str]:
    """Raise package ``[coverage] floor`` overrides to measured coverage.

    Creates ``<package>/workshop.toml`` on demand when writing an override
    above a lower inherited root floor, and removes the override (unlinking
    ``<package>/workshop.toml`` when it was the file's last key) when measured
    coverage reaches the inherited root floor. Never lowers a floor.
    """
    import math

    if paths:
        normalized = [p.strip().replace("\\", "/").strip("/") for p in paths]
        selected: list[Package] = []
        for raw in normalized:
            matches = [
                pkg
                for pkg in packages
                if pkg.path == raw or pkg.path.startswith(f"{raw}/")
            ]
            if not matches:
                fail(
                    f"no package matches {raw!r}; the packages are "
                    + ", ".join(pkg.path for pkg in packages)
                )
            for pkg in matches:
                if pkg not in selected:
                    selected.append(pkg)
        targets = tuple(selected)
    else:
        targets = packages

    measured = measured_coverage(root, packages, none_ok=True)
    lines: list[str] = []
    root_contract = root_contract_of(root)
    for package in targets:
        policy = coverage_policy(package, root_contract=root_contract)
        if (
            policy is None
            or not policy.required
            or policy.ratchet
            or package.path not in measured
        ):
            continue
        pre_cov = (
            effective_package_contract(
                root, package, include_package=False, root_contract=root_contract
            ).get("coverage")
            or {}
        )
        raw_inherited = pre_cov.get("floor") if isinstance(pre_cov, dict) else None
        if raw_inherited == AUTO_RATCHET:
            inherited_floor: float | None = None
        elif isinstance(raw_inherited, int | float) and not isinstance(
            raw_inherited, bool
        ):
            inherited_floor = float(raw_inherited)
        else:
            inherited_floor = DEFAULT_FLOOR
        pkg_cov = read_package_contract(package).get("coverage") or {}
        has_override = isinstance(pkg_cov, dict) and "floor" in pkg_cov
        candidate = math.floor(round(measured[package.path], 6) * 10.0) / 10.0
        current = policy.floor
        contract_path = package.directory / "workshop.toml"
        if (
            inherited_floor is not None
            and candidate == inherited_floor
            and has_override
        ):
            rewrite_package_scalar(contract_path, "coverage", "floor", None)
            lines.append(
                f"  coverage {package.path}: [coverage] floor cleared"
                f" (now inherits {inherited_floor:.1f}%)"
            )
            continue
        if current is not None and candidate <= current:
            continue
        spelled = (
            str(int(candidate)) if float(candidate).is_integer() else f"{candidate:.1f}"
        )
        rewrite_package_scalar(contract_path, "coverage", "floor", spelled)
        prev = f"{current:.1f}%" if current is not None else "unset"
        lines.append(
            f"  coverage {package.path}: [coverage] floor {prev} -> {candidate:.1f}%"
        )
    return lines
