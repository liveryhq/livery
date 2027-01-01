"""Local guaranteed-CI-failure diff coverage check for 100%-floor packages.

A local machine cannot judge a whole package's coverage floor directly because
cross-platform branches only execute on their target OS legs in CI, and proved
test selection skips unchanged test files. However, for a package with a 100%
floor, every non-platform-guarded statement and branch added or modified in the
current diff must be covered (within the package's ``epsilon`` budget) — and
proved test selection always runs every test whose read-set touches a changed
file.

When uncovered non-platform items on changed lines alone exceed the entire
package's ``epsilon`` budget during a full closure run, the CI union is
mathematically bounded below ``floor - epsilon`` even if every other line in
the package achieved 100.0% across every OS leg, so the local run fails early
with an actionable ``fm coverage.report`` hint. Smaller non-zero gaps (or gaps
seen during a narrowed single-package/single-test run) print a non-blocking
hint naming the exact uncovered changed lines and branches.
"""

from __future__ import annotations

import ast
import os
import platform
import re
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING

import livery.footman as footman
from livery import git
from livery.extensions.coverage._format import BRANCHES, Merged, numbers, ranges
from livery.extensions.coverage._leg import own_tests
from livery.extensions.coverage._parts import native
from livery.workshop_sdk import (
    WORKSPACE_TESTS,
    discover_packages,
    file_category,
)

if TYPE_CHECKING:
    from livery.extensions.coverage._floors import FloorPolicy
    from livery.workshop_sdk import (
        Package,
    )

_HUNK_RE = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@")
_NO_COVER_RE = re.compile(r"#\s*pragma:\s*no\s*cover\b", re.IGNORECASE)

_BRANCH_NODES = (ast.If, ast.For, ast.AsyncFor, ast.While)
_NON_STMT_EXPR = (ast.Constant,)


def _host_values() -> dict[str, str]:
    """Current host platform identifiers used to evaluate AST platform guards."""
    return {
        "sys.platform": sys.platform,
        "os.name": os.name,
        "platform.system": platform.system(),
    }


def _platform_expr_value(node: ast.AST, host: Mapping[str, str]) -> str | None:
    """Resolve ``sys.platform``, ``os.name``, or ``platform.system()`` on *host*."""
    if (
        isinstance(node, ast.Attribute)
        and isinstance(node.value, ast.Name)
        and f"{node.value.id}.{node.attr}" in ("sys.platform", "os.name")
    ):
        return host[f"{node.value.id}.{node.attr}"]
    if (
        isinstance(node, ast.Call)
        and not node.args
        and not node.keywords
        and isinstance(node.func, ast.Attribute)
        and isinstance(node.func.value, ast.Name)
        and f"{node.func.value.id}.{node.func.attr}" == "platform.system"
    ):
        return host["platform.system"]
    return None


def _eval_platform_bool(
    node: ast.AST,
    host: Mapping[str, str],
    env_bools: Mapping[str, bool],
) -> bool | None:
    """Evaluate a platform predicate against *host*, or ``None`` if non-platform."""
    if isinstance(node, ast.Name) and node.id in env_bools:
        return env_bools[node.id]
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
        inner = _eval_platform_bool(node.operand, host, env_bools)
        return None if inner is None else (not inner)
    if isinstance(node, ast.BoolOp):
        vals = [_eval_platform_bool(v, host, env_bools) for v in node.values]
        if isinstance(node.op, ast.And):
            if any(v is False for v in vals):
                return False
            return True if all(v is True for v in vals) else None
        if any(v is True for v in vals):
            return True
        return False if all(v is False for v in vals) else None
    if (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "startswith"
        and len(node.args) == 1
    ):
        plat = _platform_expr_value(node.func.value, host)
        arg = node.args[0]
        if (
            plat is not None
            and isinstance(arg, ast.Constant)
            and isinstance(arg.value, str)
        ):
            return plat.startswith(arg.value)
    if (
        isinstance(node, ast.Compare)
        and len(node.ops) == 1
        and len(node.comparators) == 1
    ):
        left_plat = _platform_expr_value(node.left, host)
        comp = node.comparators[0]
        op = node.ops[0]
        if (
            left_plat is not None
            and isinstance(comp, ast.Constant)
            and isinstance(comp.value, str)
        ):
            if isinstance(op, ast.Eq):
                return left_plat == comp.value
            if isinstance(op, ast.NotEq):
                return left_plat != comp.value
        if left_plat is not None and isinstance(comp, ast.Tuple | ast.List | ast.Set):
            strs = [
                elt.value
                for elt in comp.elts
                if isinstance(elt, ast.Constant) and isinstance(elt.value, str)
            ]
            if len(strs) == len(comp.elts):
                if isinstance(op, ast.In):
                    return left_plat in strs
                if isinstance(op, ast.NotIn):
                    return left_plat not in strs
    return None


def _is_other_os_fn_name(name: str, host: Mapping[str, str]) -> bool:
    """Whether function *name* carries an explicit suffix/tag for another OS."""
    lowered = name.lower()
    tokens = set(re.split(r"[^a-z0-9]+", lowered))
    if tokens & {"windows", "win32", "nt"} and host["os.name"] != "nt":
        return True
    if tokens & {"posix"} and host["os.name"] != "posix":
        return True
    if tokens & {"darwin", "macos"} and host["sys.platform"] != "darwin":
        return True
    return bool(tokens & {"linux"} and not host["sys.platform"].startswith("linux"))


def _span_lines(nodes: Sequence[ast.AST]) -> set[int]:
    """All line numbers spanned by *nodes*."""
    out: set[int] = set()
    for node in nodes:
        start = int(getattr(node, "lineno", 0))
        end = int(getattr(node, "end_lineno", None) or start)
        out.update(range(start, end + 1))
    return out


def other_platform_info(
    source: str, *, host: Mapping[str, str] | None = None
) -> tuple[frozenset[int], frozenset[int]]:
    """Return ``(exempt_lines, platform_if_headers)`` for *source* on *host*.

    ``exempt_lines`` holds lines inside ``TYPE_CHECKING`` blocks, ``# pragma: no
    cover`` blocks, functions tagged for another OS, and ``if``/``else`` arms
    whose platform predicate evaluates to ``False`` on *host*.
    ``platform_if_headers`` holds the ``if`` header lines of platform predicates
    so their untaken branch arc is never counted against *host*.
    """
    active_host = _host_values() if host is None else host
    lines = source.splitlines()
    no_cover_seed = {
        idx for idx, text in enumerate(lines, start=1) if _NO_COVER_RE.search(text)
    }
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return frozenset(no_cover_seed), frozenset()

    env_bools: dict[str, bool] = {}
    for stmt in tree.body:
        target_name: str | None = None
        value_node: ast.AST | None = None
        if (
            isinstance(stmt, ast.Assign)
            and len(stmt.targets) == 1
            and isinstance(stmt.targets[0], ast.Name)
        ):
            target_name = stmt.targets[0].id
            value_node = stmt.value
        elif isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name):
            target_name = stmt.target.id
            value_node = stmt.value
        if target_name is not None and value_node is not None:
            verdict = _eval_platform_bool(value_node, active_host, env_bools)
            if verdict is not None:
                env_bools[target_name] = verdict

    exempt = set(no_cover_seed)
    headers: set[int] = set()
    for node in ast.walk(tree):
        start = getattr(node, "lineno", None)
        if isinstance(start, int) and start in no_cover_seed:
            exempt.update(_span_lines([node]))
        if isinstance(
            node, ast.FunctionDef | ast.AsyncFunctionDef
        ) and _is_other_os_fn_name(node.name, active_host):
            exempt.update(_span_lines([node]))
        elif isinstance(node, ast.If):
            if (
                isinstance(node.test, ast.Name) and node.test.id == "TYPE_CHECKING"
            ) or (
                isinstance(node.test, ast.Attribute)
                and node.test.attr == "TYPE_CHECKING"
            ):
                exempt.update(_span_lines([node]))
                continue
            verdict = _eval_platform_bool(node.test, active_host, env_bools)
            if verdict is not None:
                headers.update(_span_lines([node.test]))
                headers.add(node.lineno)
                if verdict is False:
                    exempt.update(_span_lines(node.body))
                else:
                    exempt.update(_span_lines(node.orelse))
    return frozenset(exempt), frozenset(headers)


def _ast_unimported_counts(source: str) -> tuple[frozenset[int], int]:
    """Return ``(statement_lines, upper_bound_coverable)`` for an unimported module."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return frozenset(), 0

    docstring_nodes: set[int] = set()
    for holder in (
        tree,
        *[
            n
            for n in ast.walk(tree)
            if isinstance(n, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef)
        ],
    ):
        if (
            holder.body
            and isinstance(holder.body[0], ast.Expr)
            and isinstance(holder.body[0].value, _NON_STMT_EXPR)
            and isinstance(holder.body[0].value.value, str)
        ):
            docstring_nodes.add(id(holder.body[0]))

    stmt_lines: set[int] = set()
    branch_count = 0
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.stmt)
            and id(node) not in docstring_nodes
            and not isinstance(node, ast.Global | ast.Nonlocal)
        ):
            stmt_lines.add(node.lineno)
        if isinstance(node, _BRANCH_NODES):
            branch_count += 2
        elif isinstance(node, ast.Match):
            branch_count += max(2, len(node.cases))
        elif isinstance(node, ast.comprehension):
            branch_count += 2 * len(node.ifs)
    return frozenset(stmt_lines), len(stmt_lines) + branch_count


def _parse_unified_zero_diff(diff_text: str) -> dict[str, set[int]]:
    """Parse ``git diff --unified=0`` output into changed 1-based line sets per file."""
    changed: dict[str, set[int]] = {}
    current_file = ""
    for line in diff_text.splitlines():
        if line.startswith("+++ "):
            raw_target = line[4:].strip()
            current_file = (
                "" if raw_target == "/dev/null" else raw_target.removeprefix("b/")
            )
            continue
        if current_file and line.startswith("@@ "):
            match = _HUNK_RE.match(line)
            if match is not None:
                start = int(match.group(1))
                count = int(match.group(2)) if match.group(2) is not None else 1
                if count > 0:
                    changed.setdefault(current_file, set()).update(
                        range(start, start + count)
                    )
    return changed


def changed_lines_by_file(root: Path) -> dict[str, frozenset[int]]:
    """Changed working-tree lines per path against merge-base or ``HEAD``."""
    head = git.call(root, "rev-parse", "--abbrev-ref", "HEAD")
    if head.code != 0:
        return {}
    branch = head.stdout.strip()
    base = "HEAD"
    if branch != "main":
        for candidate in ("origin/main", "main"):
            mb = git.call(root, "merge-base", "HEAD", candidate)
            if mb.code == 0 and mb.stdout.strip():
                base = mb.stdout.strip()
                break
    diff = git.call(
        root, "diff", "--unified=0", "--no-color", "--no-ext-diff", base, "--"
    )
    parsed = _parse_unified_zero_diff(diff.stdout) if diff.code == 0 else {}
    untracked = git.call(root, "ls-files", "--others", "--exclude-standard")
    for rel in (line.strip() for line in untracked.stdout.splitlines()):
        if rel.endswith(".py") and (root / rel).is_file():
            line_count = len(
                (root / rel).read_text(encoding="utf-8", errors="replace").splitlines()
            )
            if line_count > 0:
                parsed.setdefault(rel, set()).update(range(1, line_count + 1))
    return {path: frozenset(lines) for path, lines in parsed.items() if lines}


def _has_full_dependent_closure(
    root: Path, package: Package, tested_paths: frozenset[str]
) -> bool:
    """Whether *tested_paths* covers *package* and every Python-tested dependent."""
    if not (root / "workshop.toml").is_file():
        return True
    all_pkgs = discover_packages(root)
    dependents = {package.path}
    grown = True
    while grown:
        grown = False
        for item in all_pkgs:
            if item.path not in dependents and any(
                edge.path in dependents for edge in item.depends
            ):
                dependents.add(item.path)
                grown = True
    for item in all_pkgs:
        if (
            item.path in dependents
            and not native(item)
            and (item.directory / "tests").is_dir()
            and item.path not in tested_paths
        ):
            return False
    has_root_tests = bool(own_tests(root)) or any(
        (root / WORKSPACE_TESTS).glob("test_*.py")
    )
    return not (has_root_tests and WORKSPACE_TESTS not in tested_paths)


def _format_branch_arc(source: int, target: int | None, index: int) -> str:
    if target is None:
        return f"{source}#{index}"
    if target < 0:
        return f"{source}->exit"
    return f"{source}->{target}"


def check_local_100_floors(
    root: Path,
    packages: tuple[Package, ...],
    policies: Mapping[str, FloorPolicy | None],
    files: Mapping[str, Merged],
    *,
    partial: bool = False,
) -> tuple[list[str], list[str]]:
    """Inspect changed lines of 100%-floor packages; return ``(hints, problems)``."""
    candidates = [
        pkg
        for pkg in packages
        if pkg.path != WORKSPACE_TESTS
        and not native(pkg)
        and (pol := policies.get(pkg.path)) is not None
        and pol.required
        and not pol.ratchet
        and pol.floor is not None
        and pol.floor >= 100.0
    ]
    if not candidates or not files:
        return [], []

    changed_map = changed_lines_by_file(root)
    if not changed_map:
        return [], []

    tested_paths = frozenset(pkg.path for pkg in packages)
    prog = footman.prog()
    hints: list[str] = []
    problems: list[str] = []

    for pkg in candidates:
        policy = policies[pkg.path]
        assert policy is not None and policy.floor is not None
        prefix = f"{pkg.path}/"
        pkg_changed = {
            path: lines
            for path, lines in changed_map.items()
            if path.startswith(prefix)
            and path.endswith(".py")
            and (root / path).is_file()
            and file_category(pkg, path[len(prefix) :]) == "source"
        }
        if not pkg_changed:
            continue

        pkg_coverable = 0
        seen_sources: set[str] = set()
        for path, reading in files.items():
            if (
                path.startswith(prefix)
                and (root / path).is_file()
                and file_category(pkg, path[len(prefix) :]) == "source"
            ):
                pkg_coverable += numbers(reading.entry, reading.measurer).coverable
                seen_sources.add(path)

        for disk_file in sorted(
            pkg.directory.rglob("*.py"), key=lambda p: p.as_posix()
        ):
            rel = disk_file.relative_to(root).as_posix()
            if (
                rel not in seen_sources
                and file_category(pkg, rel[len(prefix) :]) == "source"
            ):
                _, est_cov = _ast_unimported_counts(
                    disk_file.read_text(encoding="utf-8", errors="replace")
                )
                pkg_coverable += est_cov

        if pkg_coverable <= 0:
            continue

        missed_diff = 0
        file_details: list[str] = []
        for path in sorted(pkg_changed):
            source_text = (root / path).read_text(encoding="utf-8", errors="replace")
            exempt_lines, platform_headers = other_platform_info(source_text)
            active_lines = pkg_changed[path] - exempt_lines
            if not active_lines:
                continue

            found_reading = files.get(path)
            if found_reading is None:
                stmt_lines, _ = _ast_unimported_counts(source_text)
                missed_stmts = stmt_lines & active_lines
                if not missed_stmts:
                    continue
                missed_diff += len(missed_stmts)
                file_details.append(
                    f"{path}: lines {ranges(missed_stmts)} (unimported)"
                )
                continue

            entry = found_reading.entry
            all_missing = entry.statements - entry.executed
            missed_stmts = all_missing & active_lines
            judges_branches = BRANCHES in found_reading.measurer.judges
            untaken_branches = [
                br
                for br in entry.branches
                if judges_branches
                and br.taken == 0
                and br.source in active_lines
                and br.source not in platform_headers
                and (
                    br.target is None or br.target < 0 or br.target not in exempt_lines
                )
            ]
            count_here = len(missed_stmts) + len(untaken_branches)
            if count_here == 0:
                continue
            missed_diff += count_here
            partial_arcs = [
                _format_branch_arc(br.source, br.target, br.index)
                for br in untaken_branches
                if br.source not in missed_stmts
            ]
            pieces: list[str] = []
            if missed_stmts:
                pieces.append(f"lines {ranges(missed_stmts)}")
            if partial_arcs:
                pieces.append(f"branches {', '.join(partial_arcs)}")
            file_details.append(f"{path}: {'; '.join(pieces)}")

        if missed_diff == 0:
            continue

        upper_pct = 100.0 * (pkg_coverable - missed_diff) / pkg_coverable
        threshold = policy.floor - policy.epsilon
        full_closure = not partial and _has_full_dependent_closure(
            root, pkg, tested_paths
        )
        if upper_pct < threshold and full_closure:
            detail_lines = "\n      ".join(file_details)
            budget = int((policy.epsilon / 100.0) * pkg_coverable)
            which = "default" if policy.default else "committed"
            problems.append(
                f"{pkg.path}: {missed_diff} uncovered statement(s)/branch(es) on"
                f" changed non-platform lines exceed the {budget}-item"
                f" {policy.epsilon}% epsilon budget (CI union can reach at most"
                f" {upper_pct:.1f}%, below the {which} {policy.floor:.1f}% floor):\n"
                f"      {detail_lines}\n"
                f"    hint: inspect with `{prog} coverage.report {pkg.path}`"
            )
        else:
            detail_lines = "\n    ".join(file_details)
            hints.append(
                f"  coverage hint {pkg.path}: {missed_diff} uncovered item(s) on"
                f" changed lines (inspect with `{prog} coverage.report {pkg.path}`):\n"
                f"    {detail_lines}"
            )
    return hints, problems
