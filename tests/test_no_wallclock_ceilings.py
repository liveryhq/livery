"""Static AST guard banning wall-clock performance ceilings in pytest suites.

Performance and scalability assertions in unit and integration tests must
assert deterministic work counts (process spawns, git/file blob reads,
TOML/lock parses, HTTP/forge requests), never wall-clock latency ceilings
such as ``assert elapsed < 2.5`` or ``assert time.perf_counter() - t0 < 1.0``.
Wall-clock regression budgets belong in ``fm ci.scale`` and ``fm ci.timings``.
"""

from __future__ import annotations

import ast
import re
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

#: Clock function names on the ``time`` module treated as wall-clock timers.
_CLOCK_ATTRS: frozenset[str] = frozenset(
    {
        "perf_counter",
        "perf_counter_ns",
        "monotonic",
        "monotonic_ns",
        "time",
        "time_ns",
    }
)

#: Directories skipped while discovering test files across the repository.
_SKIP_DIRS: frozenset[str] = frozenset(
    {
        ".git",
        ".venv",
        "__pycache__",
        "node_modules",
        ".astro",
        "dist",
        "build",
    }
)

#: Explicit minimal allowlist of ``(repo_relative_posix_path, test_func_name)``
#: entries that genuinely test timeout, sleep-interruption, or cancellation
#: semantics rather than performance ceilings.
ALLOWLIST: dict[tuple[str, str], str] = {
    (
        "packages/footman/tests/test_complete.py",
        "test_a_task_less_directory_answers_at_once",
    ): "verifies tab completion skips the 3s _COLD_TIMEOUT wait when no tasks exist",
    (
        "packages/footman/tests/test_failfast.py",
        "test_fail_fast_reaps_only_the_fail_fast_in_flight_tree_in_a_mixed_run",
    ): "verifies fail-fast kills a 30s sleep subprocess well before its 30s duration",
    (
        "packages/footman/tests/test_failfast.py",
        "test_fail_fast_kills_an_in_flight_sibling_subprocess",
    ): "verifies fail-fast kills a 30s sibling sleep subprocess well before 30s",
    (
        "packages/footman/tests/test_timeout.py",
        "test_a_subprocess_is_killed_at_the_task_deadline",
    ): "verifies a 0.4s task timeout kills a 5s sleep subprocess before 5s",
}


@dataclass(frozen=True)
class WallClockCeiling:
    """One wall-clock upper-bound assertion detected by the AST scanner."""

    rel_path: str
    func_name: str
    lineno: int
    source: str


def _is_clock_call(
    node: ast.AST,
    *,
    time_modules: frozenset[str],
    clock_names: frozenset[str],
) -> bool:
    """Return True when *node* calls a wall-clock timer with no arguments."""
    if not isinstance(node, ast.Call) or node.args or node.keywords:
        return False
    if isinstance(node.func, ast.Attribute):
        return (
            isinstance(node.func.value, ast.Name)
            and node.func.value.id in time_modules
            and node.func.attr in _CLOCK_ATTRS
        )
    if isinstance(node.func, ast.Name):
        return node.func.id in clock_names
    return False


def _is_numeric_literal(node: ast.AST) -> bool:
    """Return True when *node* is a numeric constant or pure numeric expression."""
    if isinstance(node, ast.Constant):
        return isinstance(node.value, (int, float)) and not isinstance(node.value, bool)
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.UAdd, ast.USub)):
        return _is_numeric_literal(node.operand)
    if isinstance(node, ast.BinOp) and isinstance(
        node.op, (ast.Add, ast.Sub, ast.Mult, ast.Div, ast.FloorDiv, ast.Pow)
    ):
        return _is_numeric_literal(node.left) and _is_numeric_literal(node.right)
    return False


def _is_numeric_bound(
    node: ast.AST,
    *,
    numeric_vars: frozenset[str],
) -> bool:
    """Return True when *node* is a numeric upper-bound constant or constant name."""
    if _is_numeric_literal(node):
        return True
    if isinstance(node, ast.Name):
        return node.id in numeric_vars or node.id.isupper()
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.UAdd, ast.USub)):
        return _is_numeric_bound(node.operand, numeric_vars=numeric_vars)
    if isinstance(node, ast.BinOp) and isinstance(
        node.op, (ast.Add, ast.Sub, ast.Mult, ast.Div, ast.FloorDiv, ast.Pow)
    ):
        return _is_numeric_bound(
            node.left, numeric_vars=numeric_vars
        ) and _is_numeric_bound(node.right, numeric_vars=numeric_vars)
    return False


def _is_clock_delta(
    node: ast.AST,
    *,
    stamp_vars: frozenset[str],
    delta_vars: frozenset[str],
    time_modules: frozenset[str],
    clock_names: frozenset[str],
) -> bool:
    """Return True when *node* represents an elapsed wall-clock delta."""
    if isinstance(node, ast.Name):
        return node.id in delta_vars
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Sub):
        left_is_stamp = (
            isinstance(node.left, ast.Name) and node.left.id in stamp_vars
        ) or _is_clock_call(
            node.left, time_modules=time_modules, clock_names=clock_names
        )
        right_is_stamp = (
            isinstance(node.right, ast.Name) and node.right.id in stamp_vars
        ) or _is_clock_call(
            node.right, time_modules=time_modules, clock_names=clock_names
        )
        return left_is_stamp and right_is_stamp
    if isinstance(node, ast.BinOp) and isinstance(
        node.op, (ast.Mult, ast.Div, ast.FloorDiv)
    ):
        left_delta = _is_clock_delta(
            node.left,
            stamp_vars=stamp_vars,
            delta_vars=delta_vars,
            time_modules=time_modules,
            clock_names=clock_names,
        )
        right_delta = _is_clock_delta(
            node.right,
            stamp_vars=stamp_vars,
            delta_vars=delta_vars,
            time_modules=time_modules,
            clock_names=clock_names,
        )
        return (left_delta and _is_numeric_literal(node.right)) or (
            right_delta and _is_numeric_literal(node.left)
        )
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.UAdd, ast.USub)):
        return _is_clock_delta(
            node.operand,
            stamp_vars=stamp_vars,
            delta_vars=delta_vars,
            time_modules=time_modules,
            clock_names=clock_names,
        )
    if (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id in {"abs", "round", "float", "int"}
        and node.args
    ):
        return _is_clock_delta(
            node.args[0],
            stamp_vars=stamp_vars,
            delta_vars=delta_vars,
            time_modules=time_modules,
            clock_names=clock_names,
        )
    return False


def _compare_has_ceiling(
    node: ast.Compare,
    *,
    stamp_vars: frozenset[str],
    delta_vars: frozenset[str],
    numeric_vars: frozenset[str],
    time_modules: frozenset[str],
    clock_names: frozenset[str],
) -> bool:
    """Return True when any chained comparison asserts ``delta < bound`` or ``<=``."""
    operands = [node.left, *node.comparators]
    for lhs, op, rhs in zip(operands, node.ops, node.comparators, strict=False):
        if (
            isinstance(op, (ast.Lt, ast.LtE))
            and _is_clock_delta(
                lhs,
                stamp_vars=stamp_vars,
                delta_vars=delta_vars,
                time_modules=time_modules,
                clock_names=clock_names,
            )
            and _is_numeric_bound(rhs, numeric_vars=numeric_vars)
        ):
            return True
        if (
            isinstance(op, (ast.Gt, ast.GtE))
            and _is_numeric_bound(lhs, numeric_vars=numeric_vars)
            and _is_clock_delta(
                rhs,
                stamp_vars=stamp_vars,
                delta_vars=delta_vars,
                time_modules=time_modules,
                clock_names=clock_names,
            )
        ):
            return True
    return False


def _expr_has_ceiling(
    node: ast.AST,
    *,
    stamp_vars: frozenset[str],
    delta_vars: frozenset[str],
    numeric_vars: frozenset[str],
    time_modules: frozenset[str],
    clock_names: frozenset[str],
) -> bool:
    """Check a boolean assertion expression (including ``and``/``or``) for ceilings."""
    if isinstance(node, ast.Compare):
        return _compare_has_ceiling(
            node,
            stamp_vars=stamp_vars,
            delta_vars=delta_vars,
            numeric_vars=numeric_vars,
            time_modules=time_modules,
            clock_names=clock_names,
        )
    if isinstance(node, ast.BoolOp):
        return any(
            _expr_has_ceiling(
                value,
                stamp_vars=stamp_vars,
                delta_vars=delta_vars,
                numeric_vars=numeric_vars,
                time_modules=time_modules,
                clock_names=clock_names,
            )
            for value in node.values
        )
    return False


def _assigned_name(target: ast.AST) -> str | None:
    """Return the simple variable name assigned by *target*, else None."""
    return target.id if isinstance(target, ast.Name) else None


def _scan_statements(
    stmts: list[ast.stmt],
    *,
    rel_path: str,
    func_name: str,
    time_modules: set[str],
    clock_names: set[str],
    stamp_vars: set[str],
    delta_vars: set[str],
    numeric_vars: set[str],
    findings: list[WallClockCeiling],
) -> None:
    """Walk *stmts* in order, tracking clock timestamps, deltas, and assertions."""
    for stmt in stmts:
        if isinstance(stmt, ast.Import):
            for alias in stmt.names:
                if alias.name == "time":
                    time_modules.add(alias.asname or "time")
        elif isinstance(stmt, ast.ImportFrom):
            if stmt.module == "time":
                for alias in stmt.names:
                    if alias.name in _CLOCK_ATTRS:
                        clock_names.add(alias.asname or alias.name)
        elif isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            nested_name = (
                stmt.name if func_name == "<module>" else f"{func_name}.{stmt.name}"
            )
            _scan_statements(
                stmt.body,
                rel_path=rel_path,
                func_name=nested_name,
                time_modules=set(time_modules),
                clock_names=set(clock_names),
                stamp_vars=set(stamp_vars),
                delta_vars=set(delta_vars),
                numeric_vars=set(numeric_vars),
                findings=findings,
            )
        elif isinstance(stmt, ast.ClassDef):
            _scan_statements(
                stmt.body,
                rel_path=rel_path,
                func_name=stmt.name
                if func_name == "<module>"
                else f"{func_name}.{stmt.name}",
                time_modules=set(time_modules),
                clock_names=set(clock_names),
                stamp_vars=set(stamp_vars),
                delta_vars=set(delta_vars),
                numeric_vars=set(numeric_vars),
                findings=findings,
            )
        elif isinstance(stmt, ast.Assign):
            _record_assignment(
                stmt.targets,
                stmt.value,
                time_modules=time_modules,
                clock_names=clock_names,
                stamp_vars=stamp_vars,
                delta_vars=delta_vars,
                numeric_vars=numeric_vars,
            )
        elif isinstance(stmt, ast.AnnAssign) and stmt.value is not None:
            _record_assignment(
                [stmt.target],
                stmt.value,
                time_modules=time_modules,
                clock_names=clock_names,
                stamp_vars=stamp_vars,
                delta_vars=delta_vars,
                numeric_vars=numeric_vars,
            )
        elif isinstance(stmt, ast.Assert):
            if _expr_has_ceiling(
                stmt.test,
                stamp_vars=frozenset(stamp_vars),
                delta_vars=frozenset(delta_vars),
                numeric_vars=frozenset(numeric_vars),
                time_modules=frozenset(time_modules),
                clock_names=frozenset(clock_names),
            ):
                findings.append(
                    WallClockCeiling(
                        rel_path=rel_path,
                        func_name=func_name,
                        lineno=stmt.lineno,
                        source=ast.unparse(stmt),
                    )
                )
        else:
            for child_body in _child_blocks(stmt):
                _scan_statements(
                    child_body,
                    rel_path=rel_path,
                    func_name=func_name,
                    time_modules=time_modules,
                    clock_names=clock_names,
                    stamp_vars=stamp_vars,
                    delta_vars=delta_vars,
                    numeric_vars=numeric_vars,
                    findings=findings,
                )


def _child_blocks(stmt: ast.stmt) -> list[list[ast.stmt]]:
    """Return nested statement lists inside control-flow statements."""
    blocks: list[list[ast.stmt]] = []
    for attr in ("body", "orelse", "finalbody"):
        child = getattr(stmt, attr, None)
        if isinstance(child, list):
            blocks.append(child)
    if isinstance(stmt, ast.Try):
        for handler in stmt.handlers:
            blocks.append(handler.body)
    return blocks


def _record_assignment(
    targets: list[ast.expr],
    value: ast.expr,
    *,
    time_modules: set[str],
    clock_names: set[str],
    stamp_vars: set[str],
    delta_vars: set[str],
    numeric_vars: set[str],
) -> None:
    """Classify *value* and update tracked stamp, delta, and numeric variable sets."""
    frozen_mods = frozenset(time_modules)
    frozen_clocks = frozenset(clock_names)
    frozen_stamps = frozenset(stamp_vars)
    frozen_deltas = frozenset(delta_vars)
    is_stamp = _is_clock_call(
        value, time_modules=frozen_mods, clock_names=frozen_clocks
    )
    is_delta = _is_clock_delta(
        value,
        stamp_vars=frozen_stamps,
        delta_vars=frozen_deltas,
        time_modules=frozen_mods,
        clock_names=frozen_clocks,
    )
    is_num = _is_numeric_literal(value)
    for target in targets:
        name = _assigned_name(target)
        if name is None:
            continue
        stamp_vars.discard(name)
        delta_vars.discard(name)
        numeric_vars.discard(name)
        if is_stamp:
            stamp_vars.add(name)
        elif is_delta:
            delta_vars.add(name)
        elif is_num:
            numeric_vars.add(name)


#: An import of ``time`` or from it, which every clock the scan knows needs.
_IMPORTS_TIME = re.compile(r"^\s*(?:import\b.*\btime\b|from\s+time\b)", re.MULTILINE)


def scan_source(source: str, *, rel_path: str = "<memory>") -> list[WallClockCeiling]:
    """Scan Python *source* for wall-clock upper-bound assertions.

    A source that never imports ``time`` is not parsed: no name in it is
    a clock.
    """
    if not _IMPORTS_TIME.search(source):
        return []
    tree = ast.parse(source, filename=rel_path)
    findings: list[WallClockCeiling] = []
    _scan_statements(
        tree.body,
        rel_path=rel_path,
        func_name="<module>",
        time_modules=set(),
        clock_names=set(),
        stamp_vars=set(),
        delta_vars=set(),
        numeric_vars=set(),
        findings=findings,
    )
    return findings


def _discover_test_files(root: Path) -> list[Path]:
    """Return every ``tests/**/test_*.py`` and ``packages/**/tests/**/test_*.py``."""
    found: list[Path] = []
    roots = [root / "tests", root / "packages"]
    for base in roots:
        if not base.is_dir():
            continue
        stack = [base]
        while stack:
            current = stack.pop()
            for entry in sorted(current.iterdir()):
                if entry.is_dir():
                    if entry.name in _SKIP_DIRS:
                        continue
                    stack.append(entry)
                elif (
                    entry.is_file()
                    and entry.name.startswith("test_")
                    and entry.suffix == ".py"
                    and "tests" in entry.relative_to(root).parts[:-1]
                ):
                    found.append(entry)
    return sorted(found)


def test_detector_flags_wallclock_ceilings_and_allows_work_counts() -> None:
    """AST detector flags wall-clock upper-bound ceilings and allows work counts."""
    bad_inline = (
        "import time\n"
        "def test_perf():\n"
        "    t0 = time.perf_counter()\n"
        "    work()\n"
        "    assert time.perf_counter() - t0 < 2.5\n"
    )
    hits = scan_source(bad_inline, rel_path="tests/test_sample.py")
    assert len(hits) == 1
    assert hits[0].func_name == "test_perf"
    assert hits[0].lineno == 5

    bad_var = (
        "from time import monotonic\n"
        "def test_elapsed_var():\n"
        "    start = monotonic()\n"
        "    work()\n"
        "    elapsed = monotonic() - start\n"
        "    assert elapsed <= 1.0\n"
    )
    hits_var = scan_source(bad_var, rel_path="tests/test_sample.py")
    assert len(hits_var) == 1
    assert hits_var[0].func_name == "test_elapsed_var"

    bad_reversed_and_scaled = (
        "import time as _t\n"
        "def test_ms():\n"
        "    t0 = _t.time()\n"
        "    work()\n"
        "    t1 = _t.time()\n"
        "    ms = (t1 - t0) * 1000\n"
        "    assert ok and 500 > ms\n"
    )
    hits_ms = scan_source(bad_reversed_and_scaled, rel_path="tests/test_sample.py")
    assert len(hits_ms) == 1
    assert hits_ms[0].func_name == "test_ms"

    good = (
        "import os\n"
        "import time\n"
        "def test_work_counts():\n"
        "    spawns = {'git': 2}\n"
        "    assert spawns['git'] <= 2\n"
        "    started = time.monotonic()\n"
        "    assert time.monotonic() - started >= 0.2\n"
        "    assert time.time() - os.stat('x').st_mtime < 60\n"
    )
    assert scan_source(good, rel_path="tests/test_sample.py") == []


def test_no_unallowlisted_wallclock_ceilings_in_monorepo() -> None:
    """Every pytest suite must avoid unallowlisted wall-clock latency ceilings."""
    test_files = _discover_test_files(ROOT)
    assert test_files, "expected test files under tests/ and packages/**/tests/"

    unallowlisted: list[WallClockCeiling] = []
    seen_allowlisted: set[tuple[str, str]] = set()
    for path in test_files:
        rel_path = path.relative_to(ROOT).as_posix()
        findings = scan_source(path.read_text(encoding="utf-8"), rel_path=rel_path)
        for finding in findings:
            key = (finding.rel_path, finding.func_name)
            if key in ALLOWLIST:
                seen_allowlisted.add(key)
            else:
                unallowlisted.append(finding)

    assert unallowlisted == [], (
        "Found wall-clock latency ceiling assertion(s) in pytest suites.\n"
        "Assert deterministic work counts (process spawns, blob reads, TOML/lock\n"
        "parses, HTTP/forge requests) in pytest, and move wall-clock budgets to\n"
        "`fm ci.scale` / `fm ci.timings`:\n"
        + "\n".join(
            f"  - {item.rel_path}:{item.lineno} ({item.func_name}): {item.source}"
            for item in unallowlisted
        )
    )

    stale = sorted(set(ALLOWLIST) - seen_allowlisted)
    assert stale == [], (
        "Stale ALLOWLIST entries no longer contain a wall-clock assertion;"
        f" remove them: {stale}"
    )
