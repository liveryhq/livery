"""What a native measurer read of each source file, and the part it becomes.

A measured test run of the gate build is read by its compiler family's
measurer, and each reader here turns that measurer's output into a
`Reading` per source file: gcov's JSON (`from_gcov_json`), llvm-cov's
JSON export (`from_llvm_json`), and the Cobertura report Microsoft's
engine writes (`from_cobertura`). `write_part` writes a package's
readings as its part in the coverage extension's line format, under
`PARTS`, where coverage gathers it.

Each reader keeps the most its measurer gives. gcov gives each line's
count, each line's branches by index with the path an exception takes
tagged, and its functions under their demangled names. llvm-cov gives
each line's count as its own line view counts it, each condition's
true and false branches, its functions, whose names `demangle` turns
readable (supporting C++ via ``llvm-cxxfilt`` as well as Rust legacy
and v0 symbols), each code region as a range, with a macro counted where
it is called, and the code the preprocessor removed as excluded lines. A
Cobertura report gives each line's count, how many of a line's
branches ran, and its methods. The floors judge the lines alone; the
rest reaches the pages.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path, PureWindowsPath
from typing import TYPE_CHECKING, Any
from xml.etree import ElementTree

from livery.extensions.coverage._format import pack_set
from livery.footman import fail

if TYPE_CHECKING:
    from livery.workshop import Package


#: Where a measured test run leaves each package's part, under a
#: directory named after its measurer, in the line format the coverage
#: extension reads: inside the workspace's ``.workshop`` directory,
#: which the base keeps out of git.
PARTS = ".workshop/coverage/parts"

#: The line format's version the parts are written in.
FORMAT = 3

#: The tag of a branch an exception takes.
THROW = "throw"

#: What each compiler family's measurer reads, as a part names it: its
#: name, how it counts and names branches, the regions it names,
#: whether it reads columns, and what its figure judges.
MEASURERS: dict[str, dict[str, Any]] = {
    "gcov": {
        "name": "gcov",
        "branches": "indexes",
        "columns": False,
    },
    "llvm": {
        "name": "llvm-cov",
        "branches": "indexes",
        "columns": True,
    },
    "msvc": {
        "name": "dotnet-coverage",
        "branches": "none",
        "columns": False,
    },
}

#: The kinds of region llvm-cov's JSON export numbers: code, a macro's
#: call, and code the preprocessor removed.
CODE_REGION = 0
EXPANSION_REGION = 1
SKIPPED_REGION = 2


@dataclass
class Reading:
    """What a native measurer read of one source file.

    Attributes:
        lines: How many times each line ran, every line the measurer
            instruments, run or not.
        excluded: The lines the preprocessor removed from the build.
        branches: Each branch's runs and tag by its line and its index
            among the line's branches; the tag is ``throw`` for the
            path an exception takes, else empty.
        branch_counts: For a measurer that counts a line's branches
            without naming them: the line's branches, and how many ran.
        functions: Each function's last line and calls, by its name and
            first line; the calls are None for a measurer that counts
            none.
        ranges: How many times each stretch of code ran, by its start
            line and column and its end line and the column after its
            last; columns count bytes from 1.
        reached: Context names that executed each line (count > 0).
    """

    lines: dict[int, int] = field(default_factory=dict)
    excluded: set[int] = field(default_factory=set)
    branches: dict[tuple[int, int], tuple[int, str]] = field(default_factory=dict)
    branch_counts: dict[int, tuple[int, int]] = field(default_factory=dict)
    functions: dict[tuple[str, int], tuple[int, int | None]] = field(
        default_factory=dict
    )
    ranges: dict[tuple[int, int, int, int], int] = field(default_factory=dict)
    reached: dict[int, set[str]] = field(default_factory=dict)

    def add(self, other: Reading) -> None:
        """Add *other*, another counter file's reading of the same source, to this one.

        Counts add up; a count of a line's branches keeps the most of
        each.
        """
        for line, runs in other.lines.items():
            self.lines[line] = self.lines.get(line, 0) + runs
        self.excluded |= other.excluded
        for (line, index), (taken, tag) in other.branches.items():
            self.add_branch(line, index, taken, tag)
        for line, (total, ran) in other.branch_counts.items():
            was_total, was_ran = self.branch_counts.get(line, (0, 0))
            self.branch_counts[line] = (max(was_total, total), max(was_ran, ran))
        for (name, start), (end, calls) in other.functions.items():
            self.add_function(name, start, end, calls)
        for extent, count in other.ranges.items():
            self.ranges[extent] = self.ranges.get(extent, 0) + count
        for line, contexts in other.reached.items():
            self.reached.setdefault(line, set()).update(contexts)

    def add_branch(self, line: int, index: int, taken: int, tag: str) -> None:
        """Count *taken* runs of branch *index* of *line*, tagged *tag*."""
        was, was_tag = self.branches.get((line, index), (0, ""))
        self.branches[(line, index)] = (was + taken, was_tag or tag)

    def add_function(self, name: str, start: int, end: int, calls: int | None) -> None:
        """Count *calls* of the function *name* from line *start* to line *end*.

        Calls a measurer counts add up; a function no reading counted
        the calls of keeps None.
        """
        was_end, was_calls = self.functions.get((name, start), (end, None))
        total = (
            None
            if was_calls is None and calls is None
            else (was_calls or 0) + (calls or 0)
        )
        self.functions[(name, start)] = (max(was_end, end), total)

    def add_context(self, context: str) -> None:
        """Record *context* on every executed line (count > 0) in this reading."""
        for line, runs in self.lines.items():
            if line >= 1 and runs > 0:
                self.reached.setdefault(line, set()).add(context)


# --- gcov ---------------------------------------------------------------------------


def from_gcov_json(text: str) -> dict[str, Reading]:
    """What gcov's JSON output names, per file as gcov names it; a non-document refuses.

    gcov prints one document per counter file, one per line, or one
    whole. A line gcov names twice, and a file two documents name, has
    its counts added. Each line's branches are numbered in gcov's
    order, the ones gcov marks as an exception's tagged ``throw``,
    when gcov ran with ``--branch-probabilities``; a function is named
    as gcov demangles it.
    """
    readings: dict[str, Reading] = {}
    for document in _json_documents(text):
        files = document.get("files") if isinstance(document, dict) else None
        if not isinstance(files, list):
            fail("gcov printed no files table; its JSON format has one")
        for entry in files:
            if not isinstance(entry, dict):
                continue
            name = str(entry.get("file", ""))
            rows = entry.get("lines")
            if not name or not isinstance(rows, list):
                continue
            readings.setdefault(name, Reading()).add(_gcov_file(entry, rows))
    return readings


def _gcov_file(entry: dict[str, Any], rows: list[Any]) -> Reading:
    """One file of a gcov document, read."""
    found = Reading()
    for row in rows:
        if not isinstance(row, dict) or "line_number" not in row:
            continue
        line = int(row["line_number"])
        found.lines[line] = found.lines.get(line, 0) + int(row.get("count", 0))
        for index, branch in enumerate(row.get("branches") or []):
            if isinstance(branch, dict):
                tag = THROW if branch.get("throw") else ""
                found.add_branch(line, index, int(branch.get("count", 0)), tag)
    for function in entry.get("functions") or []:
        if not isinstance(function, dict):
            continue
        name = str(function.get("demangled_name") or function.get("name") or "")
        start = int(function.get("start_line", 0))
        end = int(function.get("end_line", start))
        if name and start >= 1:
            found.add_function(
                name, start, max(start, end), int(function.get("execution_count", 0))
            )
    return found


def _json_documents(text: str) -> list[Any]:
    """Every JSON document in *text*, one per line or one whole; non-JSON refuses."""
    stripped = text.strip()
    if not stripped:
        return []
    try:
        return [json.loads(stripped)]
    except ValueError:
        pass
    documents: list[Any] = []
    for line in stripped.splitlines():
        if not line.strip():
            continue
        try:
            documents.append(json.loads(line))
        except ValueError:
            fail(f"gcov printed a line that is not JSON: {line[:120]}")
    return documents


# --- llvm-cov -----------------------------------------------------------------------


def _strip_llvm_file_prefix(raw: str) -> str:
    """Strip an ``llvm-cov`` ``<file>:`` linkage prefix while keeping ``::`` intact."""
    index = len(raw) - 1
    while index >= 0:
        if raw[index] == ":":
            if index > 0 and raw[index - 1] == ":":
                index -= 2
                continue
            return raw[index + 1 :]
        index -= 1
    return raw


def _is_pyo3_pymethod_stub(function: dict[str, Any]) -> bool:
    """Whether *function* is an uninstantiated PyO3 ``#[pymethods]`` generic stub."""
    if (
        "__pymethod_" not in str(function.get("name", ""))
        or int(function.get("count", 0)) != 0
    ):
        return False
    regions = [
        r
        for r in (function.get("regions") or [])
        if isinstance(r, list) and len(r) >= 8
    ]
    return bool(regions) and all(
        int(r[0]) == int(r[2]) and int(r[3]) == int(r[1]) + 1 for r in regions
    )


def _record_function_extents(
    function: dict[str, Any], target: dict[str, set[tuple[int, int, int, int]]]
) -> None:
    """Collect 4-tuple region extents of *function* keyed by filename."""
    fnames = [str(name) for name in function.get("filenames") or []]
    for r in function.get("regions") or []:
        if isinstance(r, list) and len(r) >= 8 and int(r[5]) < len(fnames):
            target.setdefault(fnames[int(r[5])], set()).add(
                (int(r[0]), int(r[1]), int(r[2]), int(r[3]))
            )


def _filter_stub_segments(
    segments: Iterable[Any], dead: set[tuple[int, int, int, int]]
) -> list[Any]:
    """Drop zero-count start/end segments belonging solely to *dead* stub extents."""
    dead_starts = {(e[0], e[1]) for e in dead}
    dead_ends = {(e[2], e[3]) for e in dead}
    return [
        s
        for s in segments
        if not (
            isinstance(s, list)
            and len(s) >= 6
            and (
                (
                    (int(s[0]), int(s[1])) in dead_starts
                    and int(s[2]) == 0
                    and bool(s[3])
                    and bool(s[4])
                )
                or (
                    (int(s[0]), int(s[1])) in dead_ends
                    and not bool(s[3])
                    and not bool(s[4])
                )
            )
        )
    ]


def from_llvm_json(text: str) -> dict[str, Reading]:
    """What ``llvm-cov export -format=text`` prints, per file as llvm-cov names it.

    A line's count is the one llvm-cov's own line view gives, the view
    its lcov export prints, read from the file's segments
    (`line_counts`). Each branch region is a condition: its true
    branch numbered twice its place among its line's conditions, its
    false branch one more. A function's code regions in its own file
    give its first and last line, and its calls are its count; its
    name is llvm-cov's, a mangled one until `demangle` reads it. A
    function's code regions become ranges, and a macro's call counts
    as a range where it is called, never inside the macro; regions of
    one stretch, as each instance of a template or Rust generic gives,
    add their counts. Its skipped regions, the code the preprocessor
    removed, mark their lines excluded; uninstrumented regions such as
    Rust ``#[coverage(off)]`` functions stay unmapped. Uninstantiated
    PyO3 ``#[pymethods]`` generic stub spans (1-character attribute
    markers with count 0) are omitted when no live function shares them.

    Raises:
        Failed: when *text* is not llvm-cov's JSON export, naming why.
    """
    try:
        document = json.loads(text)
    except ValueError as error:
        fail(f"llvm-cov printed no JSON export ({error})")
    exports = document.get("data") if isinstance(document, dict) else None
    if not isinstance(exports, list):
        fail("llvm-cov printed no data table; its JSON export has one")
    readings: dict[str, Reading] = {}
    kinds: dict[tuple[str, tuple[int, int, int, int]], int] = {}
    for export in exports:
        if not isinstance(export, dict):
            continue
        kept_functions: list[dict[str, Any]] = []
        stub_extents: dict[str, set[tuple[int, int, int, int]]] = {}
        live_extents: dict[str, set[tuple[int, int, int, int]]] = {}
        for function in export.get("functions") or []:
            if not isinstance(function, dict):
                continue
            if _is_pyo3_pymethod_stub(function):
                _record_function_extents(function, stub_extents)
            else:
                kept_functions.append(function)
                _record_function_extents(function, live_extents)
        for entry in export.get("files") or []:
            if not isinstance(entry, dict) or not entry.get("filename"):
                continue
            fname = str(entry["filename"])
            found = readings.setdefault(fname, Reading())
            segments: Iterable[Any] = entry.get("segments") or []
            dead = stub_extents.get(fname, set()) - live_extents.get(fname, set())
            if dead:
                segments = _filter_stub_segments(segments, dead)
            for line, runs in line_counts(segments).items():
                found.lines[line] = found.lines.get(line, 0) + runs
            for line, index, taken in _conditions(entry.get("branches") or []):
                found.add_branch(line, index, taken, "")
        for function in kept_functions:
            _llvm_function(function, readings, kinds)
    return readings


def line_counts(segments: Iterable[Any]) -> dict[int, int]:
    """Each line's count from a file's segments, as llvm-cov's line view counts it.

    A segment is ``[line, column, count, has count, starts a region,
    is a gap]``. A line is counted when a region with a count starts
    on it, or the last segment before it carries a count, unless the
    line starts a region the preprocessor skipped; its count is the
    most of the carried count and the counts of the regions starting
    on it, gaps aside. The lines run from the first to the last line a
    segment names.
    """
    ordered = sorted(
        (item for item in segments if isinstance(item, list) and len(item) >= 6),
        key=lambda item: (int(item[0]), int(item[1])),
    )
    counts: dict[int, int] = {}
    wrapped: list[Any] | None = None
    current: list[list[Any]] = []
    line = 1
    index = 0
    while index < len(ordered):
        if current:
            wrapped = current[-1]
        current = []
        while index < len(ordered) and ordered[index][0] == line:
            current.append(ordered[index])
            index += 1
        mapped, runs = _line_stats(current, wrapped)
        if mapped:
            counts[line] = runs
        line += 1
    return counts


def _line_stats(here: list[list[Any]], wrapped: list[Any] | None) -> tuple[bool, int]:
    """Whether a line is counted, and its count, from its segments and the last one."""
    starts = [item for item in here if item[3] and item[4] and not item[5]]
    skipped = bool(here) and not here[0][3] and bool(here[0][4])
    mapped = not skipped and (bool(wrapped is not None and wrapped[3]) or bool(starts))
    mapped = mapped or any(item[3] and item[4] for item in here)
    if not mapped:
        return False, 0
    runs = int(wrapped[2]) if wrapped is not None else 0
    for item in starts:
        runs = max(runs, int(item[2]))
    return True, runs


def _conditions(branches: Iterable[Any]) -> list[tuple[int, int, int]]:
    """Each condition's two branches: its line, the branch's index, and its runs.

    A branch region is ``[line, column, end line, end column, true
    count, false count, ...]``; regions of one stretch, as each
    instance of a template gives, add their counts. A line's conditions
    are numbered in the order of their columns.
    """
    counted: dict[tuple[int, int, int, int], tuple[int, int]] = {}
    for item in branches:
        if not isinstance(item, list) or len(item) < 6:
            continue
        extent = (int(item[0]), int(item[1]), int(item[2]), int(item[3]))
        was_true, was_false = counted.get(extent, (0, 0))
        counted[extent] = (was_true + int(item[4]), was_false + int(item[5]))
    found: list[tuple[int, int, int]] = []
    place: dict[int, int] = {}
    for extent, (true, false) in sorted(counted.items()):
        line = extent[0]
        index = place.get(line, 0)
        place[line] = index + 1
        found += [(line, 2 * index, true), (line, 2 * index + 1, false)]
    return found


def _llvm_function(
    function: dict[str, Any],
    readings: dict[str, Reading],
    kinds: dict[tuple[str, tuple[int, int, int, int]], int],
) -> None:
    """Read one function record's regions into the readings of the files they lie in.

    A region is ``[line, column, end line, end column, count, file id,
    expanded file id, kind]``; a file id indexes the record's
    ``filenames``, and a region inside a macro's body lies in a file id
    an expansion region expands to. *kinds* keeps which kind each range
    was counted from: a code region and a macro's call on one stretch
    count the code region's alone, as llvm-cov does.
    """
    filenames = [str(name) for name in function.get("filenames") or []]
    regions = [
        item
        for item in function.get("regions") or []
        if isinstance(item, list) and len(item) >= 8 and int(item[5]) < len(filenames)
    ]
    expanded = {int(item[6]) for item in regions if item[7] == EXPANSION_REGION}
    own = [item for item in regions if int(item[5]) not in expanded]
    for item in own:
        name = filenames[int(item[5])]
        reading = readings.setdefault(name, Reading())
        extent = (int(item[0]), int(item[1]), int(item[2]), int(item[3]))
        kind = int(item[7])
        if kind == SKIPPED_REGION:
            reading.excluded.update(range(extent[0], extent[2] + 1))
            continue
        if kind not in (CODE_REGION, EXPANSION_REGION):
            continue
        seen = kinds.get((name, extent))
        if seen is None or (seen == EXPANSION_REGION and kind == CODE_REGION):
            kinds[(name, extent)] = kind
            reading.ranges[extent] = int(item[4])
        elif seen == kind:
            reading.ranges[extent] += int(item[4])
    body = [item for item in own if int(item[5]) == 0 and item[7] == CODE_REGION]
    if not body or not filenames:
        return
    readings.setdefault(filenames[0], Reading()).add_function(
        _strip_llvm_file_prefix(str(function.get("name", ""))),
        min(int(item[0]) for item in body),
        max(int(item[2]) for item in body),
        int(function.get("count", 0)),
    )


# --- Rust symbol demangling ---------------------------------------------------------

_LEGACY_HASH_RE = re.compile(r"^(.+)::h[0-9a-f]{16}$")
_LEGACY_COMPONENT_HASH_RE = re.compile(r"^h[0-9a-f]{16}$")
_LEGACY_ESCAPES: dict[str, str] = {
    "$SP$": "@",
    "$BP$": "*",
    "$RF$": "&",
    "$LT$": "<",
    "$GT$": ">",
    "$LP$": "(",
    "$RP$": ")",
    "$C$": ",",
}
_LEGACY_ESCAPE_RE = re.compile(r"\$(?:SP|BP|RF|LT|GT|LP|RP|C|u[0-9a-fA-F]+)\$")
_V0_BASE_TYPES: dict[str, str] = {
    "a": "i8",
    "b": "bool",
    "c": "char",
    "d": "f64",
    "e": "str",
    "f": "f32",
    "h": "u8",
    "i": "isize",
    "j": "usize",
    "l": "i32",
    "m": "u32",
    "n": "i128",
    "o": "u128",
    "s": "i16",
    "t": "u16",
    "u": "()",
    "v": "...",
    "x": "i64",
    "y": "u64",
    "z": "!",
    "p": "_",
}
_B62_DIGITS = "0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ"
_B62_INDEX = {ch: idx for idx, ch in enumerate(_B62_DIGITS)}


def _is_rust_mangled(name: str) -> bool:
    """Whether *name* uses Rust legacy (``_ZN...E``) or v0 (``_R...``) mangling."""
    stripped = name[1:] if name.startswith("__") else name
    if stripped.startswith("_R"):
        return True
    return stripped.startswith("_ZN") and (
        "$" in stripped or bool(re.search(r"17h[0-9a-f]{16}E$", stripped))
    )


def _strip_rust_hash(demangled: str) -> str:
    """Strip a trailing Rust crate disambiguator hash (``::h<16-hex>``)."""
    matched = _LEGACY_HASH_RE.match(demangled)
    return matched.group(1) if matched is not None else demangled


def _unescape_legacy(component: str) -> str:
    """Decode Rust legacy ``$...$`` escapes and ``..`` path separators."""
    if component.startswith("_$"):
        component = component[1:]

    def _replace(match: re.Match[str]) -> str:
        token = match.group(0)
        if token.startswith("$u"):
            return chr(int(token[2:-1], 16))
        return _LEGACY_ESCAPES[token]

    return _LEGACY_ESCAPE_RE.sub(_replace, component).replace("..", "::")


def _demangle_rust_legacy(name: str) -> str | None:
    """Demangle a Rust legacy ``_ZN...E`` symbol, stripping trailing ``::h<hex>``."""
    body = name[1:] if name.startswith("__ZN") else name
    if not body.startswith("_ZN"):
        return None
    pos = 3
    parts: list[str] = []
    while pos < len(body) and body[pos] != "E":
        digits_start = pos
        while pos < len(body) and body[pos].isdigit():
            pos += 1
        if pos == digits_start:
            return None
        length = int(body[digits_start:pos])
        if pos + length > len(body):
            return None
        parts.append(body[pos : pos + length])
        pos += length
    if pos != len(body) - 1 or body[pos] != "E" or not parts:
        return None
    if len(parts) > 1 and _LEGACY_COMPONENT_HASH_RE.match(parts[-1]):
        parts.pop()
    return "::".join(_unescape_legacy(part) for part in parts)


class _V0Parser:
    """Minimal RFC 2603 Rust v0 symbol demangler."""

    def __init__(self, body: str) -> None:
        self.body = body
        self.pos = 0
        self.depth = 0

    def _peek(self) -> str:
        return self.body[self.pos] if self.pos < len(self.body) else ""

    def _take(self) -> str:
        if self.pos >= len(self.body):
            raise ValueError("unexpected end")
        ch = self.body[self.pos]
        self.pos += 1
        return ch

    def _base62(self) -> int:
        if self._peek() == "_":
            self.pos += 1
            return 0
        val = 0
        while True:
            ch = self._take()
            if ch == "_":
                return val + 1
            digit = _B62_INDEX.get(ch)
            if digit is None:
                raise ValueError(f"invalid base62 char {ch!r}")
            val = val * 62 + digit

    def _ident(self) -> str:
        if self._peek() == "s":
            self.pos += 1
            self._base62()
        punycode = False
        if self._peek() == "u":
            punycode = True
            self.pos += 1
        start = self.pos
        while self._peek().isdigit():
            self.pos += 1
        if self.pos == start:
            raise ValueError("expected identifier length")
        length = int(self.body[start : self.pos])
        if self._peek() == "_":
            self.pos += 1
        if self.pos + length > len(self.body):
            raise ValueError("identifier past end")
        raw = self.body[self.pos : self.pos + length]
        self.pos += length
        if punycode:
            head, sep, tail = raw.rpartition("_")
            pny = f"{head}-{tail}" if sep else raw
            return pny.encode("ascii").decode("punycode")
        return raw

    def _backref(self, parse_fn: Callable[[], str]) -> str:
        ref = self._base62()
        if ref >= len(self.body):
            raise ValueError("backref out of bounds")
        saved = self.pos
        self.pos = ref
        try:
            return parse_fn()
        finally:
            self.pos = saved

    def path(self, *, in_type: bool = False) -> str:
        self.depth += 1
        if self.depth > 64:
            raise ValueError("recursion limit")
        try:
            tag = self._take()
            if tag == "C":
                return self._ident()
            if tag == "M":
                if self._peek() == "s":
                    self.pos += 1
                    self._base62()
                self.path()
                return f"<{self.ty()}>"
            if tag == "X":
                if self._peek() == "s":
                    self.pos += 1
                    self._base62()
                self.path()
                ty = self.ty()
                trait = self.path(in_type=True)
                return f"<{ty} as {trait}>"
            if tag == "Y":
                ty = self.ty()
                trait = self.path(in_type=True)
                return f"<{ty} as {trait}>"
            if tag == "N":
                ns = self._take()
                parent = self.path(in_type=in_type)
                ident = self._ident()
                if ns == "C":
                    return f"{parent}::{{closure}}"
                if ns == "S":
                    return f"{parent}::{{shim}}"
                return f"{parent}::{ident}" if ident else parent
            if tag == "I":
                base = self.path(in_type=in_type)
                args: list[str] = []
                while self._peek() != "E":
                    args.append(self.generic_arg())
                self.pos += 1
                sep = "" if in_type else "::"
                return f"{base}{sep}<{', '.join(args)}>"
            if tag == "B":
                return self._backref(lambda: self.path(in_type=in_type))
            raise ValueError(f"unknown path tag {tag!r}")
        finally:
            self.depth -= 1

    def generic_arg(self) -> str:
        if self._peek() == "L":
            self.pos += 1
            self._base62()
            return "'_"
        if self._peek() == "K":
            self.pos += 1
            return self.const()
        return self.ty()

    def const(self) -> str:
        if self._peek() == "B":
            self.pos += 1
            return self._backref(self.const)
        ty = self.ty()
        if self._peek() == "p":
            self.pos += 1
            return "_"
        neg = False
        if self._peek() == "n":
            neg = True
            self.pos += 1
        start = self.pos
        while self._peek() != "_":
            self._take()
        hex_val = self.body[start : self.pos]
        self.pos += 1
        num = int(hex_val or "0", 16)
        if neg:
            num = -num
        if ty in ("bool", "b") and num in (0, 1):
            return "true" if num else "false"
        return str(num)

    def ty(self) -> str:
        ch = self._peek()
        if ch in _V0_BASE_TYPES:
            self.pos += 1
            return _V0_BASE_TYPES[ch]
        if ch in ("C", "M", "X", "Y", "N", "I"):
            return self.path(in_type=True)
        tag = self._take()
        if tag == "B":
            return self._backref(self.ty)
        if tag == "A":
            elem = self.ty()
            size = self.const()
            return f"[{elem}; {size}]"
        if tag == "S":
            return f"[{self.ty()}]"
        if tag == "T":
            elems: list[str] = []
            while self._peek() != "E":
                elems.append(self.ty())
            self.pos += 1
            if len(elems) == 1:
                return f"({elems[0]},)"
            return f"({', '.join(elems)})"
        if tag in ("R", "Q"):
            if self._peek() == "L":
                self.pos += 1
                self._base62()
            mut = "mut " if tag == "Q" else ""
            return f"&{mut}{self.ty()}"
        if tag in ("P", "O"):
            qual = "mut" if tag == "O" else "const"
            return f"*{qual} {self.ty()}"
        if tag == "G":
            self._base62()
            return self.ty()
        if tag == "F":
            if self._peek() == "G":
                self.pos += 1
                self._base62()
            prefix = ""
            if self._peek() == "U":
                self.pos += 1
                prefix += "unsafe "
            if self._peek() == "K":
                self.pos += 1
                abi = "C" if self._peek() == "C" else self._ident()
                if self._peek() == "C" and abi == "C":
                    self.pos += 1
                prefix += f'extern "{abi}" '
            params: list[str] = []
            while self._peek() != "E":
                params.append(self.ty())
            self.pos += 1
            ret = self.ty()
            ret_str = "" if ret == "()" else f" -> {ret}"
            return f"{prefix}fn({', '.join(params)}){ret_str}"
        if tag == "D":
            bounds: list[str] = []
            while self._peek() != "E":
                if self._peek() == "G":
                    self.pos += 1
                    self._base62()
                bounds.append(self.path(in_type=True))
                while self._peek() == "p":
                    self.pos += 1
                    self._ident()
                    self.ty()
            self.pos += 1
            if self._peek() == "L":
                self.pos += 1
                self._base62()
            return f"dyn {' + '.join(bounds)}" if bounds else "dyn"
        raise ValueError(f"unknown type tag {tag!r}")


def _demangle_rust_v0(name: str) -> str | None:
    """Demangle a Rust v0 ``_R...`` symbol per RFC 2603."""
    body = name[1:] if name.startswith("__R") else name
    if not body.startswith("_R"):
        return None
    rest = body[2:].split(".", 1)[0]
    if not rest:
        return None
    try:
        return _V0Parser(rest).path()
    except ValueError:
        return None


def demangle_rust_symbol(name: str) -> str:
    """Demangle a Rust legacy or v0 symbol, or return *name*."""
    if not _is_rust_mangled(name):
        return name
    demangled = _demangle_rust_v0(name)
    if demangled is not None:
        return demangled
    legacy = _demangle_rust_legacy(name)
    return legacy if legacy is not None else name


def _postprocess_demangled(original: str, answered: str) -> str:
    """Fall back to pure-Python Rust demangling and strip ``::h<hex>`` hashes."""
    candidate = demangle_rust_symbol(answered) if answered == original else answered
    if _is_rust_mangled(original):
        return _strip_rust_hash(candidate)
    return candidate


def demangle(
    readings: Mapping[str, Reading],
    demangled: Callable[[list[str]], list[str]] | None = None,
) -> None:
    """Rename every function of *readings* to its demangled name, in place.

    *demangled*, when given, answers each of the names it is given with
    the name to show, in order, as ``llvm-cxxfilt`` does on its standard
    input; an answer of another length leaves every name as it is.
    Rust legacy (``_ZN...E``) and v0 (``_R...``) symbols are demangled
    using the pure-Python Rust demangler whenever *demangled* is
    omitted or leaves a symbol mangled, and trailing ``::h<16-hex>``
    crate disambiguator hashes are stripped.
    """
    names = sorted(
        {name for reading in readings.values() for name, _ in reading.functions}
    )
    if not names:
        return
    if demangled is None:
        answered = [demangle_rust_symbol(name) for name in names]
    else:
        raw_answered = demangled(names)
        if len(raw_answered) != len(names):
            return
        answered = [
            _postprocess_demangled(orig, ans)
            for orig, ans in zip(names, raw_answered, strict=True)
        ]
    shown = dict(zip(names, answered, strict=True))
    for reading in readings.values():
        functions = dict(reading.functions)
        reading.functions.clear()
        for (name, start), (end, calls) in functions.items():
            reading.add_function(shown[name] or name, start, end, calls)


# --- Cobertura ----------------------------------------------------------------------


def from_cobertura(text: str) -> dict[str, Reading]:
    """What a Cobertura report names, per file; a report that is not XML refuses.

    A class's ``filename`` is taken as it is when absolute, else under
    the report's first ``<source>``. A line a class names twice, under
    one of its methods and again under the class, counts once, at its
    most; two classes of one file add their counts. A line's
    ``condition-coverage`` of ``(k/n)`` is how many of its n branches
    ran, and each method is a function over the lines it names.
    """
    try:
        document = ElementTree.fromstring(text)
    except ElementTree.ParseError as error:
        fail(f"the coverage report is not XML ({error})")
    sources = [
        (node.text or "").strip() for node in document.iter("source") if node.text
    ]
    readings: dict[str, Reading] = {}
    for klass in document.iter("class"):
        name = klass.get("filename", "")
        if not name:
            continue
        if not _absolute(name) and sources:
            name = (
                sources[0].rstrip("\\/") + ("\\" if "\\" in sources[0] else "/") + name
            )
        readings.setdefault(name, Reading()).add(_cobertura_class(klass))
    return readings


#: How a Cobertura line names its branches that ran: ``50% (1/2)``.
CONDITIONS = re.compile(r"\((\d+)/(\d+)\)")


def _cobertura_class(klass: ElementTree.Element) -> Reading:
    """One class of a Cobertura report, read."""
    found = Reading()
    for row in klass.iter("line"):
        # A line without a number, or whose number is no number, names no
        # line to count, as the methods below read it.
        number = row.get("number", "")
        if not number.isdigit():
            continue
        line = int(number)
        found.lines[line] = max(found.lines.get(line, 0), int(row.get("hits", "0")))
        conditions = CONDITIONS.search(row.get("condition-coverage", ""))
        if conditions is not None and int(conditions.group(2)) > 0:
            ran, total = int(conditions.group(1)), int(conditions.group(2))
            was_total, was_ran = found.branch_counts.get(line, (0, 0))
            found.branch_counts[line] = (
                max(was_total, total),
                max(was_ran, min(ran, total)),
            )
    for method in klass.iter("method"):
        lines = [
            int(row.get("number", "0"))
            for row in method.iter("line")
            if row.get("number", "0").isdigit()
        ]
        name = method.get("name", "")
        signature = method.get("signature", "")
        if signature and "(" not in name:
            name += signature
        if name and lines and min(lines) >= 1:
            # A Cobertura report counts no calls.
            found.add_function(name, min(lines), max(lines), None)
    return found


def _absolute(name: str) -> bool:
    return Path(name).is_absolute() or re.match(r"^[A-Za-z]:[\\/]", name) is not None


# --- the part -----------------------------------------------------------------------


def relativise(readings: Mapping[str, Reading], root: Path) -> dict[str, Reading]:
    """*readings* keyed by workspace-relative posix paths; files outside *root* dropped.

    A measurer names files the way the compiler saw them, absolute and
    with the host's separators; the row and the floors want the path
    the repository knows. Two names of one file add up.
    """
    base = root.resolve()
    kept: dict[str, Reading] = {}
    for name, reading in readings.items():
        candidate = Path(PureWindowsPath(name).as_posix() if "\\" in name else name)
        if not candidate.is_absolute():
            candidate = base / candidate
        try:
            relative = candidate.resolve().relative_to(base).as_posix()
        except ValueError:
            continue
        kept.setdefault(relative, Reading()).add(reading)
    return kept


def within(readings: Mapping[str, Reading], package: Package) -> dict[str, Reading]:
    """The files of *readings* under *package*, keyed as they are."""
    prefix = f"{package.path}/"
    return {name: found for name, found in readings.items() if name.startswith(prefix)}


def build_part(
    root: Path,
    package_path: str,
    readings: Mapping[str, Reading],
    family: str,
    *,
    unit: str | None = None,
) -> dict[str, Any]:
    """Build a line-format v3 part dictionary for *readings* under *root*."""
    measurer = MEASURERS.get(family, {"name": family, "branches": "none"})
    contexts = sorted(
        {
            ctx
            for reading in readings.values()
            for line, ctxs in reading.reached.items()
            if line >= 1
            for ctx in ctxs
        }
    )
    context_index = {name: idx for idx, name in enumerate(contexts)}
    files = {
        name: _entry(
            root / name,
            reading,
            columns=bool(measurer.get("columns")),
            context_index=context_index,
        )
        for name, reading in sorted(readings.items())
    }
    return {
        "format": FORMAT,
        "unit": package_path if unit is None else unit,
        "measurer": {
            "name": measurer["name"],
            "version": "",
            "runtime": "",
            "counts": "counts",
            "branches": measurer["branches"],
            "regions": ["function"],
            "judges": ["lines"],
            "columns": bool(measurer.get("columns")),
        },
        "contexts": contexts,
        "files": files,
    }


def write_part(
    root: Path, package_path: str, readings: Mapping[str, Reading], family: str
) -> Path:
    """Write *readings* as *package_path*'s part under *root*; the part's path.

    The part names its measurer by the compiler *family* that read it,
    counts how many times each line ran, and judges lines alone. Per
    file: the instrumented lines as its statements and the ones that
    ran with their counts, the lines the preprocessor removed that are
    no statement as excluded, the branches by index, the counts of a
    line's branches, the functions, the ranges for a measurer that
    reads columns, the contexts that reached each line when recorded,
    and the git blob id of the file's text with each CRLF read as LF,
    so a Windows checkout and a Linux one give one digest. A line number
    below 1 is no line and is left out.
    """
    from livery import git

    part = build_part(root, package_path, readings, family)
    measurer_name = str(part["measurer"]["name"])
    path = root / PARTS / measurer_name / f"{git.slug(package_path)}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(part, sort_keys=True) + "\n", encoding="utf-8")
    return path


def _entry(
    source: Path,
    reading: Reading,
    *,
    columns: bool,
    context_index: Mapping[str, int] | None = None,
) -> dict[str, Any]:
    """One file's entry in the line format, from what its measurer read."""
    held = {line: runs for line, runs in reading.lines.items() if line >= 1}
    entry: dict[str, Any] = {
        "digest": _digest(source.read_bytes()) if source.is_file() else ""
    }
    if held:
        entry["statements"] = _ranges(held)
    ran = [[line, runs] for line, runs in sorted(held.items()) if runs > 0]
    if ran:
        entry["counts"] = ran
    excluded = {line for line in reading.excluded if line >= 1} - set(held)
    if excluded:
        entry["excluded"] = _ranges(excluded)
    branches = [
        [line, None, index, taken] + ([tag] if tag else [])
        for (line, index), (taken, tag) in sorted(reading.branches.items())
        if line >= 1
    ]
    if branches:
        entry["branches"] = branches
    counted = [
        [line, total, ran]
        for line, (total, ran) in sorted(reading.branch_counts.items())
        if line >= 1 and total >= 1
    ]
    if counted:
        entry["branch-counts"] = counted
    functions = [
        ["function", name, start, _ranges(range(start, end + 1))]
        + ([calls] if calls is not None else [])
        for (name, start), (end, calls) in sorted(
            reading.functions.items(), key=lambda item: (item[0][1], item[0][0])
        )
        if start >= 1
    ]
    if functions:
        entry["regions"] = functions
    if columns and reading.ranges:
        entry["ranges"] = [
            [*extent, count] for extent, count in sorted(reading.ranges.items())
        ]
    if context_index and reading.reached:
        sets: dict[frozenset[int], int] = {}
        reached_lines: list[list[int]] = []
        for line in sorted(reading.reached):
            if line not in held:
                continue
            ctxs = reading.reached[line]
            if not ctxs:
                continue
            indexes = frozenset(context_index[name] for name in ctxs)
            reached_lines.append([line, sets.setdefault(indexes, len(sets))])
        if reached_lines:
            entry["reached"] = {
                "sets": [pack_set(group) for group in sets],
                "lines": reached_lines,
            }
    return entry


def remove_parts(root: Path, package_path: str) -> None:
    """Delete *package_path*'s parts of an earlier run under *root*, any measurer's."""
    from livery import git

    for stale in (root / PARTS).glob(f"*/{git.slug(package_path)}.json"):
        stale.unlink()


def _ranges(lines: Iterable[int]) -> str:
    """*lines* as the line format's range string: ``1-12,15``."""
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


def _digest(content: bytes) -> str:
    """The git blob id of *content* as text, the line format's ``digest``.

    Each CRLF counts as LF: Git for Windows checks text out with CRLF,
    and a file measured there has the digest of the same file measured
    on Linux.
    """
    text = content.replace(b"\r\n", b"\n")
    header = f"blob {len(text)}\0".encode("ascii")
    return hashlib.sha1(header + text, usedforsecurity=False).hexdigest()
