"""The affected engine: which packages a change can influence.

The workspace graph is the ``[[depends]]`` edges the contracts
declare. A changed file maps to the package whose directory holds it,
and the affected set is that package plus everything that depends on
it, transitively (the dependents' closure): a change can break its
consumers, never its dependencies. A change outside every package,
the root configuration, the templates, the workspace tests, affects
everything, because the root files configure every gate. A change
can reach further than its package's dependents: a listed extension
says how far through the ``reaches`` query, as python does for a
module pytest loads as a plugin into every suite it runs.

``fm graph.affected`` prints the verdict; the quality family's
the reflex and the CI legs scope work to it.
"""

from __future__ import annotations

import contextlib
import functools
import hashlib
import json
import re
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, TypeAlias, cast

from livery import git
from livery.workshop._footprint import PathTable, normalize_relpath
from livery.workshop._packages import (
    SKIP_DIRS,
    Package,
    discover_packages,
    discover_packages_cache,
    match_posix_glob,
    raw_package_roots,
)
from livery.workshop._toml import TOMLDecodeError, parse_toml_text

if TYPE_CHECKING:
    from collections.abc import Mapping

#: Canonical package part names in the repository dependency graph.
PART_SOURCE = "source"
PART_INTERFACE = "interface"
PART_TESTS = "tests"
PART_TEST_HARNESS = "test-harness"
PART_BENCHES = "benches"
PART_DOCS = "docs"
PART_EXAMPLES = "examples"
PART_CONFIG = "config"
PART_NAMES: tuple[str, ...] = (
    PART_SOURCE,
    PART_INTERFACE,
    PART_TESTS,
    PART_TEST_HARNESS,
    PART_BENCHES,
    PART_DOCS,
    PART_EXAMPLES,
    PART_CONFIG,
)

#: Purposes supported by `RepositoryGraph.reach` and `RepositoryGraph.readers`.
ReachPurpose: TypeAlias = Literal["static", "build", "test", "release", "deploy"]


def node_id(owner: str, part: str) -> str:
    """Return the canonical graph node identifier ``<owner>:<part>``."""
    clean_owner = normalize_relpath(owner).rstrip("/") or "."
    return f"{clean_owner}:{part}"


@dataclass(frozen=True)
class PartRule:
    """File-ownership rule assigning paths inside an owner to a named *part*.

    Glob *patterns* are evaluated ahead of *directories* in descending
    *precedence* order (so colocated test patterns win over source directories).
    """

    part: str
    directories: tuple[str, ...] = ()
    patterns: tuple[str, ...] = ()
    precedence: int = 0


#: Default language-neutral part rules inside any package or root owner.
DEFAULT_PART_RULES: tuple[PartRule, ...] = (
    PartRule(
        part=PART_DOCS,
        directories=("docs",),
        patterns=("README*", "CHANGELOG*", "LICENSE*"),
        precedence=10,
    ),
    PartRule(part=PART_SOURCE, directories=("src",), precedence=0),
    PartRule(part=PART_TESTS, directories=("tests",), precedence=0),
    PartRule(part=PART_BENCHES, directories=("benches",), precedence=0),
    PartRule(part=PART_EXAMPLES, directories=("examples",), precedence=0),
)


@dataclass(frozen=True)
class ManifestEdge:
    """One sibling edge extracted from a native manifest by a language extension."""

    target: str
    kind: str
    floor: str = ""
    source_subtarget: str = ""


@dataclass(frozen=True)
class SubTarget:
    """One extension-projected build or test sub-target inside a package."""

    name: str
    directory: str = ""
    part_rules: tuple[PartRule, ...] = ()
    edges: tuple[ManifestEdge, ...] = ()


@dataclass(frozen=True)
class GraphEdge:
    """One directed typed edge between two graph node IDs."""

    source: str
    target: str
    kind: str


@dataclass(frozen=True)
class Partition:
    """Result of intersecting a change bundle with a `RepositoryGraph`."""

    by_node: Mapping[str, tuple[str, ...]]
    changes_by_node: Mapping[str, tuple[tuple[str, str], ...]]
    outside: tuple[str, ...]


@dataclass(frozen=True)
class _OwnerSpec:
    owner_id: str
    owner_dir: str
    rules: tuple[PartRule, ...]
    has_interface: bool = False


class RepositoryGraph:
    """Language-neutral repository dependency graph over package parts and sub-targets.

    Supports ``O(depth)`` path location with precedence-ordered pattern
    ownership, bundle partitioning, typed cycle detection, and purpose-aware
    `reach` / `readers` traversal.
    """

    def __init__(
        self,
        *,
        owners: Sequence[_OwnerSpec],
        edges: Sequence[GraphEdge],
        outside_patterns: Sequence[str] = (),
        path_table: PathTable | None = None,
        root: Path | None = None,
        packages: Sequence[Package] = (),
        subtarget_patterns: Mapping[str, Sequence[tuple[str, str, str]]] | None = None,
        subtarget_dirs: Mapping[str, Sequence[tuple[str, str, str]]] | None = None,
    ) -> None:
        self.root: Path | None = root
        self.packages: tuple[Package, ...] = tuple(packages)
        self.path_table: PathTable = PathTable() if path_table is None else path_table
        self._owners_by_dir: dict[str, _OwnerSpec] = {
            spec.owner_dir: spec for spec in owners
        }
        self._has_interface: set[str] = {
            spec.owner_id for spec in owners if spec.has_interface
        }
        self._subtarget_patterns: dict[str, tuple[tuple[str, str, str], ...]] = {
            k: tuple(v) for k, v in (subtarget_patterns or {}).items()
        }
        self._subtarget_dirs: dict[str, tuple[tuple[str, str, str], ...]] = {
            k: tuple(v) for k, v in (subtarget_dirs or {}).items()
        }
        self.edges: tuple[GraphEdge, ...] = tuple(edges)
        self.outside_patterns: tuple[str, ...] = tuple(outside_patterns)

        # Precompute canonical pattern/dir tables per owner for fast locate().
        self._owner_patterns: dict[str, tuple[tuple[str, str], ...]] = {}
        self._owner_dirs: dict[str, tuple[tuple[str, str], ...]] = {}
        node_set: set[str] = set()
        for spec in owners:
            for part in PART_NAMES:
                if part == PART_INTERFACE and not spec.has_interface:
                    continue
                node_set.add(node_id(spec.owner_id, part))
            sorted_rules = sorted(spec.rules, key=lambda r: (-r.precedence, r.part))
            pats: list[tuple[str, str]] = []
            dirs: list[tuple[str, str]] = []
            for rule in sorted_rules:
                for pat in rule.patterns:
                    pats.append((pat, rule.part))
                for d in rule.directories:
                    clean_d = normalize_relpath(d).strip("/")
                    if clean_d:
                        dirs.append((clean_d, rule.part))
            # Longest directory prefix wins when matching by directory.
            dirs.sort(key=lambda item: (-len(item[0]), item[0]))
            self._owner_patterns[spec.owner_id] = tuple(pats)
            self._owner_dirs[spec.owner_id] = tuple(dirs)
        for edge in self.edges:
            node_set.add(edge.source)
            node_set.add(edge.target)
        self.nodes: frozenset[str] = frozenset(node_set)

        self._adj: dict[str, list[GraphEdge]] = {}
        self._radj: dict[str, list[GraphEdge]] = {}
        for edge in self.edges:
            self._adj.setdefault(edge.source, []).append(edge)
            self._radj.setdefault(edge.target, []).append(edge)

    def _is_outside(self, norm_path: str) -> bool:
        return any(match_posix_glob(norm_path, pat) for pat in self.outside_patterns)

    def locate(self, path: str) -> str | None:
        """Return the owning graph node ID for *path*, or ``None`` if outside."""
        norm = normalize_relpath(path).strip("/")
        if not norm or self._is_outside(norm):
            return None
        # Walk ancestor directories from deepest prefix up to root ("").
        prefix = norm
        owner: _OwnerSpec | None = None
        while True:
            slash = prefix.rfind("/")
            if slash == -1:
                owner = self._owners_by_dir.get("")
                break
            prefix = prefix[:slash]
            found = self._owners_by_dir.get(prefix)
            if found is not None:
                owner = found
                break
        if owner is None:
            return None
        rel = norm if not owner.owner_dir else norm[len(owner.owner_dir) + 1 :]
        for pat, sub_owner_id, part in self._subtarget_patterns.get(owner.owner_id, ()):
            if match_posix_glob(rel, pat):
                return node_id(sub_owner_id, part)
        for dir_prefix, sub_owner_id, part in self._subtarget_dirs.get(
            owner.owner_id, ()
        ):
            if rel == dir_prefix or rel.startswith(dir_prefix + "/"):
                return node_id(sub_owner_id, part)
        for pat, part in self._owner_patterns[owner.owner_id]:
            if match_posix_glob(rel, pat):
                return node_id(owner.owner_id, part)
        for dir_prefix, part in self._owner_dirs[owner.owner_id]:
            if rel == dir_prefix or rel.startswith(dir_prefix + "/"):
                return node_id(owner.owner_id, part)
        return node_id(owner.owner_id, PART_CONFIG)

    def partition(self, bundle: Mapping[str, str] | Iterable[str]) -> Partition:
        """Split a change bundle into owning graph nodes and declared outside paths."""
        items = (
            sorted(bundle.items())
            if isinstance(bundle, Mapping)
            else [(path, "changed") for path in sorted(bundle)]
        )
        grouped: dict[str, list[str]] = {}
        grouped_changes: dict[str, list[tuple[str, str]]] = {}
        outside: list[str] = []
        for raw_path, change_kind in items:
            norm = normalize_relpath(raw_path).strip("/")
            if norm:
                self.path_table.intern(norm)
            owner = self.locate(norm)
            if owner is None:
                outside.append(norm)
                continue
            grouped.setdefault(owner, []).append(norm)
            grouped_changes.setdefault(owner, []).append((norm, str(change_kind)))
        return Partition(
            by_node={k: tuple(v) for k, v in sorted(grouped.items())},
            changes_by_node={k: tuple(v) for k, v in sorted(grouped_changes.items())},
            outside=tuple(outside),
        )

    def cycles(self) -> tuple[tuple[str, ...], ...]:
        """Return canonical minimal cycles across all graph edges (empty if acyclic)."""
        index = 0
        indices: dict[str, int] = {}
        lowlink: dict[str, int] = {}
        stack: list[str] = []
        on_stack: set[str] = set()
        sccs: list[list[str]] = []

        def _strongconnect(node: str) -> None:
            nonlocal index
            indices[node] = index
            lowlink[node] = index
            index += 1
            stack.append(node)
            on_stack.add(node)
            for edge in self._adj.get(node, ()):
                nxt = edge.target
                if nxt not in indices:
                    _strongconnect(nxt)
                    lowlink[node] = min(lowlink[node], lowlink[nxt])
                elif nxt in on_stack:
                    lowlink[node] = min(lowlink[node], indices[nxt])
            if lowlink[node] == indices[node]:
                comp: list[str] = []
                while True:
                    popped = stack.pop()
                    on_stack.remove(popped)
                    comp.append(popped)
                    if popped == node:
                        break
                if len(comp) > 1 or any(
                    e.target == comp[0] for e in self._adj.get(comp[0], ())
                ):
                    sccs.append(sorted(comp))

        for node in sorted(self.nodes):
            if node not in indices:
                _strongconnect(node)
        return tuple(tuple(comp) for comp in sorted(sccs))

    def _edge_allowed_for_purpose(
        self, edge: GraphEdge, *, purpose: ReachPurpose, from_seed: bool
    ) -> bool:
        kind = edge.kind
        if purpose == "release":
            return kind in ("runtime", "build")
        if purpose == "static":
            if kind in ("runtime", "build", "inner", "enclosing"):
                return True
            return from_seed and (kind == "test" or kind.startswith("extra:"))
        if purpose in ("build", "deploy"):
            return kind in ("runtime", "build", "tool", "inner", "enclosing")
        # purpose == "test": direct test/extra/harness edges from seed only;
        # transitive runtime/build/tool/inner/enclosing from reached sources.
        if kind in ("runtime", "build", "tool", "inner", "enclosing"):
            return True
        if kind == "harness":
            return from_seed
        return from_seed and (kind == "test" or kind.startswith("extra:"))

    def _static_step_target(self, edge: GraphEdge) -> str:
        """Redirect cross-package static edges onto ``:interface`` when present."""
        if edge.kind in ("runtime", "build", "test") or edge.kind.startswith("extra:"):
            owner, sep, part = edge.target.rpartition(":")
            if sep and part == PART_SOURCE and owner in self._has_interface:
                return node_id(owner, PART_INTERFACE)
        return edge.target

    def reach(
        self,
        start: str | Iterable[str],
        *,
        purpose: ReachPurpose = "build",
    ) -> frozenset[str]:
        """Return every node reachable from *start* for *purpose*."""
        seeds = (start,) if isinstance(start, str) else tuple(start)
        visited: set[str] = set()
        frontier: list[tuple[str, bool]] = []
        for seed in seeds:
            if seed not in visited:
                visited.add(seed)
                frontier.append((seed, True))
        while frontier:
            current, is_seed = frontier.pop()
            for edge in self._adj.get(current, ()):
                if not self._edge_allowed_for_purpose(
                    edge, purpose=purpose, from_seed=is_seed
                ):
                    continue
                target = (
                    self._static_step_target(edge)
                    if purpose == "static"
                    else edge.target
                )
                # Static traversal redirects dependencies onto :interface and
                # continues only along :interface's outgoing runtime/build edges.
                follow_seed = (
                    False
                    if (purpose == "static" and target != edge.target)
                    else (is_seed and edge.kind == "inner")
                )
                if purpose == "test" and is_seed and edge.kind == "harness":
                    follow_seed = False
                if target not in visited:
                    visited.add(target)
                    frontier.append((target, follow_seed))
        return frozenset(visited)

    def readers(
        self,
        changed_nodes: Iterable[str],
        *,
        purpose: ReachPurpose = "test",
    ) -> frozenset[str]:
        """Return every graph node whose *purpose* reach intersects *changed_nodes*."""
        targets = frozenset(changed_nodes)
        if not targets:
            return frozenset()
        return frozenset(
            node for node in self.nodes if self.reach(node, purpose=purpose) & targets
        )


def build_repository_graph(
    root: Path,
    packages: Sequence[Package] | None = None,
    *,
    part_rules: Mapping[str, Sequence[PartRule]] | None = None,
    subtargets: Mapping[str, Sequence[SubTarget]] | None = None,
    manifest_edges: Mapping[str, Sequence[ManifestEdge]] | None = None,
    interface_owners: Collection[str] = (),
    harness_map: Mapping[str, Sequence[str]] | None = None,
    outside_patterns: Sequence[str] | None = None,
    path_table: PathTable | None = None,
) -> RepositoryGraph:
    """Build a `RepositoryGraph` from packages, part rules, sub-targets, and edges."""
    from livery.workshop._queries import (
        GRAPH_MANIFEST_EDGES,
        GRAPH_PART_RULES,
        GRAPH_SUBTARGETS,
        answer,
    )

    if packages is None:
        from livery.workshop._packages import discover_packages

        packages = discover_packages(root)
    custom_rules = part_rules or {}
    subtarget_map = subtargets or {}
    ext_edges = manifest_edges
    harnesses = harness_map
    iface_set = set(interface_owners)
    by_path = {pkg.path: pkg for pkg in packages}
    by_name = {pkg.name: pkg.path for pkg in packages}

    owners: list[_OwnerSpec] = [
        _OwnerSpec(
            owner_id=".",
            owner_dir="",
            rules=tuple(custom_rules.get(".", DEFAULT_PART_RULES)),
            has_interface=("." in iface_set),
        )
    ]
    graph_edges: list[GraphEdge] = []
    subtarget_pat_entries: dict[str, list[tuple[int, str, str, str]]] = {}
    subtarget_dir_entries: dict[str, list[tuple[int, str, str, str]]] = {}

    def _safe_query(pkg: Package, query: Any) -> tuple[Any, ...]:
        if not pkg.extensions:
            return ()
        try:
            return tuple(answer(pkg, query))
        except Exception:
            return ()

    def _add_owner_internal_edges(
        owner_key: str, *, harness_owners: Sequence[str] = ()
    ) -> None:
        has_iface = owner_key in iface_set
        for part in (PART_TESTS, PART_BENCHES, PART_DOCS, PART_EXAMPLES):
            graph_edges.append(
                GraphEdge(
                    node_id(owner_key, part), node_id(owner_key, PART_SOURCE), "inner"
                )
            )
            graph_edges.append(
                GraphEdge(
                    node_id(owner_key, part), node_id(owner_key, PART_CONFIG), "inner"
                )
            )
        if has_iface:
            graph_edges.append(
                GraphEdge(
                    node_id(owner_key, PART_SOURCE),
                    node_id(owner_key, PART_INTERFACE),
                    "inner",
                )
            )
        graph_edges.append(
            GraphEdge(
                node_id(owner_key, PART_SOURCE),
                node_id(owner_key, PART_CONFIG),
                "inner",
            )
        )
        graph_edges.append(
            GraphEdge(
                node_id(owner_key, PART_SOURCE),
                node_id(".", PART_CONFIG),
                "enclosing",
            )
        )
        graph_edges.append(
            GraphEdge(
                node_id(owner_key, PART_TESTS),
                node_id(".", PART_CONFIG),
                "enclosing",
            )
        )
        for harness_owner in harness_owners:
            graph_edges.append(
                GraphEdge(
                    node_id(owner_key, PART_TESTS),
                    node_id(harness_owner, PART_TEST_HARNESS),
                    "harness",
                )
            )

    def _resolve_target_owner(raw_target: str) -> str:
        clean = normalize_relpath(raw_target).rstrip("/")
        if clean in by_path:
            return clean
        return by_name.get(raw_target, clean)

    def _add_edge(source_owner: str, target_owner: str, kind: str) -> None:
        if kind == "test" or kind.startswith("extra:"):
            src_node = node_id(source_owner, PART_TESTS)
        else:
            src_node = node_id(source_owner, PART_SOURCE)
        dst_node = node_id(target_owner, PART_SOURCE)
        graph_edges.append(GraphEdge(src_node, dst_node, kind))
        if source_owner in iface_set and kind in ("runtime", "build"):
            graph_edges.append(
                GraphEdge(node_id(source_owner, PART_INTERFACE), dst_node, kind)
            )

    from livery.workshop._packages import raw_packages_cache

    package_owner_ids: list[str] = []
    auto_harness_owners: list[str] = []
    with raw_packages_cache():
        for pkg in packages:
            if pkg.path in custom_rules:
                rules = tuple(custom_rules[pkg.path])
            else:
                extra_rules = _safe_query(pkg, GRAPH_PART_RULES)
                rules = (*DEFAULT_PART_RULES, *extra_rules)
            if any(rule.part == PART_INTERFACE for rule in rules):
                iface_set.add(pkg.path)
            owners.append(
                _OwnerSpec(
                    owner_id=pkg.path,
                    owner_dir=normalize_relpath(pkg.path).strip("/"),
                    rules=rules,
                    has_interface=(pkg.path in iface_set),
                )
            )
            package_owner_ids.append(pkg.path)
            if any(rule.part == PART_TEST_HARNESS for rule in rules):
                auto_harness_owners.append(pkg.path)
            _add_owner_internal_edges(
                pkg.path,
                harness_owners=harnesses.get(pkg.path, ())
                if harnesses is not None
                else (),
            )
            for edge in pkg.depends:
                _add_edge(pkg.path, _resolve_target_owner(edge.path), edge.kind)
            pkg_manifest_edges = (
                tuple(ext_edges.get(pkg.path, ()))
                if ext_edges is not None
                else _safe_query(pkg, GRAPH_MANIFEST_EDGES)
            )
            for m_edge in pkg_manifest_edges:
                src_owner = (
                    f"{pkg.path}/{normalize_relpath(m_edge.source_subtarget).strip('/')}"
                    if m_edge.source_subtarget
                    else pkg.path
                )
                _add_edge(src_owner, _resolve_target_owner(m_edge.target), m_edge.kind)
            combined_subs: list[SubTarget] = []
            seen_sub_names: set[str] = set()
            for sub in (
                *_safe_query(pkg, GRAPH_SUBTARGETS),
                *subtarget_map.get(pkg.path, ()),
            ):
                if sub.name not in seen_sub_names:
                    seen_sub_names.add(sub.name)
                    combined_subs.append(sub)
            for sub in combined_subs:
                sub_dir = normalize_relpath(sub.directory).strip("/")
                sub_owner_id = f"{pkg.path}/{sub.name}"
                sub_rules = tuple(sub.part_rules or rules)
                if any(rule.part == PART_INTERFACE for rule in sub_rules):
                    iface_set.add(sub_owner_id)
                if sub_dir:
                    sub_owner_dir = f"{pkg.path}/{sub_dir}"
                    owners.append(
                        _OwnerSpec(
                            owner_id=sub_owner_id,
                            owner_dir=sub_owner_dir,
                            rules=sub_rules,
                            has_interface=(sub_owner_id in iface_set),
                        )
                    )
                else:
                    for rule in sub.part_rules:
                        for pat in rule.patterns:
                            subtarget_pat_entries.setdefault(pkg.path, []).append(
                                (-rule.precedence, pat, sub_owner_id, rule.part)
                            )
                        for d in rule.directories:
                            clean_d = normalize_relpath(d).strip("/")
                            if clean_d:
                                subtarget_dir_entries.setdefault(pkg.path, []).append(
                                    (-len(clean_d), clean_d, sub_owner_id, rule.part)
                                )
                _add_owner_internal_edges(
                    sub_owner_id,
                    harness_owners=harnesses.get(sub_owner_id, ())
                    if harnesses is not None
                    else (),
                )
                graph_edges.append(
                    GraphEdge(
                        node_id(pkg.path, PART_TESTS),
                        node_id(sub_owner_id, PART_SOURCE),
                        "inner",
                    )
                )
                if sub_owner_id in iface_set:
                    graph_edges.append(
                        GraphEdge(
                            node_id(pkg.path, PART_TESTS),
                            node_id(sub_owner_id, PART_INTERFACE),
                            "inner",
                        )
                    )
                for s_edge in sub.edges:
                    _add_edge(
                        sub_owner_id, _resolve_target_owner(s_edge.target), s_edge.kind
                    )

    if harnesses is None and auto_harness_owners:
        for owner_key in package_owner_ids:
            for harness_owner in auto_harness_owners:
                graph_edges.append(
                    GraphEdge(
                        node_id(owner_key, PART_TESTS),
                        node_id(harness_owner, PART_TEST_HARNESS),
                        "harness",
                    )
                )

    compiled_sub_pats: dict[str, tuple[tuple[str, str, str], ...]] = {
        owner_key: tuple(
            (pat, sub_id, part)
            for _neg_prec, pat, sub_id, part in sorted(
                entries, key=lambda item: (item[0], item[2], item[3], item[1])
            )
        )
        for owner_key, entries in subtarget_pat_entries.items()
    }
    compiled_sub_dirs: dict[str, tuple[tuple[str, str, str], ...]] = {
        owner_key: tuple(
            (d, sub_id, part)
            for _neg_len, d, sub_id, part in sorted(
                entries, key=lambda item: (item[0], item[1], item[2], item[3])
            )
        )
        for owner_key, entries in subtarget_dir_entries.items()
    }

    effective_outside = (
        tuple(outside_patterns)
        if outside_patterns is not None
        else (*NO_PACKAGE, f"{NOTES}**")
    )
    return RepositoryGraph(
        owners=owners,
        edges=tuple(dict.fromkeys(graph_edges)),
        outside_patterns=effective_outside,
        path_table=path_table,
        root=root,
        packages=packages,
        subtarget_patterns=compiled_sub_pats,
        subtarget_dirs=compiled_sub_dirs,
    )


def unit_test_reach(graph: RepositoryGraph, package: Package | None) -> frozenset[str]:
    """Graph nodes readable by *package*'s unit tests (or all nodes for root suite).

    For the workspace root suite (``package is None`` or ``package.path == "tests"``),
    returns ``graph.nodes`` (callers still forbid ``.vscode/**`` and checkout writes).
    For a member package, includes the package's own parts and sub-targets, the root
    ``.:config`` node, and the ``source``/``interface``/``config``/``tests``/
    ``test-harness`` parts (plus self-contained sub-targets) of reached dependencies.
    """
    from livery.workshop._packages import WORKSPACE_TESTS

    if package is None or package.path == WORKSPACE_TESTS:
        return graph.nodes
    member_paths = {pkg.path for pkg in graph.packages}
    raw_reach = graph.reach(node_id(package.path, PART_TESTS), purpose="test")
    allowed: set[str] = set(raw_reach)
    allowed.add(node_id(".", PART_CONFIG))
    allowed_parts = (
        PART_SOURCE,
        PART_INTERFACE,
        PART_CONFIG,
        PART_TESTS,
        PART_TEST_HARNESS,
    )

    def _pkg_owner(owner: str) -> str:
        cur = owner
        if cur in member_paths:
            return cur
        while "/" in cur:
            cur = cur.rsplit("/", 1)[0]
            if cur in member_paths:
                return cur
        return ""

    reached_pkgs: set[str] = {package.path}
    for nid in raw_reach:
        owner, sep, part = nid.rpartition(":")
        if not sep or owner == "." or part not in allowed_parts:
            continue
        resolved = _pkg_owner(owner)
        if resolved:
            reached_pkgs.add(resolved)

    sub_edges: dict[str, set[str]] = {}
    for edge in graph.edges:
        if edge.kind in ("inner", "enclosing", "harness"):
            continue
        src_owner = edge.source.rpartition(":")[0]
        dst_owner = edge.target.rpartition(":")[0]
        if dst_owner == "." or dst_owner == src_owner:
            continue
        dst_pkg = _pkg_owner(dst_owner)
        if dst_pkg:
            sub_edges.setdefault(src_owner, set()).add(dst_pkg)

    own_prefix = f"{package.path}/"
    dep_prefixes = tuple(f"{p}/" for p in reached_pkgs if p != package.path)
    for nid in graph.nodes:
        owner, sep, part = nid.rpartition(":")
        if not sep or owner == ".":
            continue
        if owner == package.path or owner.startswith(own_prefix):
            allowed.add(nid)
            continue
        if owner in reached_pkgs and part in allowed_parts:
            allowed.add(nid)
            continue
        if (
            dep_prefixes
            and part in allowed_parts
            and owner.startswith(dep_prefixes)
            and sub_edges.get(owner, set()) <= reached_pkgs
        ):
            allowed.add(nid)
    return frozenset(allowed)


# --- Root attribution (lock closures, package deltas, and destination owners) ---

#: The lock every runtime-language member resolves through.
LOCK = "uv.lock"


@dataclass(frozen=True)
class Delta:
    """The packages that exist on one side of a change and not the other.

    Attributes:
        added: The packages the change adds, as discovery sees them now.
        removed: The removed packages' paths and distribution names,
            as their contracts said before the change.
        extra_tokens: Additional extension names and module prefixes
            declared by added or removed packages.
    """

    added: tuple[Package, ...]
    removed: tuple[tuple[str, str], ...]
    extra_tokens: tuple[str, ...] = ()

    @property
    def tokens(self) -> tuple[str, ...]:
        """Every path, distribution, and extension token naming a delta package."""
        names = [
            token for package in self.added for token in (package.path, package.name)
        ]
        names += [token for path, name in self.removed for token in (path, name)]
        names += list(self.extra_tokens)
        return tuple(dict.fromkeys(token for token in names if token))

    def holds(self, path: str) -> bool:
        """Whether *path* lies under a removed package's directory."""
        return any(path.startswith(f"{removed}/") for removed, _ in self.removed)


def _extension_decl_tokens(ext_name: str, text: str) -> tuple[str, ...]:
    """Extract workshop extension name and plugin module from ``extension.toml``."""
    out: list[str] = []
    clean_name = ext_name.strip()
    if clean_name:
        out.append(clean_name)
    if text:
        try:
            data = parse_toml_text(text)
        except TOMLDecodeError:
            data = {}
        ext_tbl = data.get("extension")
        if isinstance(ext_tbl, Mapping):
            plugin = str(ext_tbl.get("plugin") or "").strip()
            if plugin:
                out.append(plugin)
    return tuple(out)


def _roots_at(root: Path, before: str) -> tuple[str, ...]:
    """Union of current package roots and those configured at *before*."""
    from livery.workshop._packages import PACKAGES_DIR

    roots: list[str] = list(raw_package_roots(root))
    text = git.file_at(root, before, "workshop.toml")
    if text:
        try:
            data = parse_toml_text(text)
        except TOMLDecodeError:
            data = {}
        workspace = data.get("workspace")
        if isinstance(workspace, dict) and isinstance(
            workspace.get("package-roots"), list
        ):
            for entry in workspace["package-roots"]:
                if isinstance(entry, str):
                    norm = entry.strip().replace("\\", "/").strip("/")
                    if norm and norm not in roots:
                        roots.append(norm)
    return tuple(roots) or (PACKAGES_DIR,)


def _manifest_name_at(
    root: Path, ref: str, pkg_path: str, manifests: Sequence[str]
) -> str:
    """Read a package name from its manifest at *ref* (TOML or JSON)."""
    for filename in manifests:
        text = git.file_at(root, ref, f"{pkg_path}/{filename}")
        if not text:
            continue
        if filename.endswith(".toml"):
            try:
                data = parse_toml_text(text)
            except TOMLDecodeError:
                continue
            for section in ("project", "package"):
                table = data.get(section)
                if isinstance(table, Mapping) and isinstance(table.get("name"), str):
                    name = table["name"].strip()
                    if name:
                        return str(name)
        elif filename.endswith(".json"):
            try:
                data = json.loads(text)
            except json.JSONDecodeError:
                continue
            if isinstance(data, Mapping) and isinstance(data.get("name"), str):
                name = data["name"].strip()
                if name:
                    return str(name)
    return ""


def _is_virtual_cargo_toml(text: str) -> bool:
    """Whether TOML manifest *text* declares ``[workspace]`` without ``[package]``."""
    try:
        data = parse_toml_text(text)
    except TOMLDecodeError:
        return False
    return isinstance(data.get("workspace"), Mapping) and not isinstance(
        data.get("package"), Mapping
    )


def package_delta(root: Path, before: str, packages: Iterable[Package]) -> Delta:
    """The packages added and removed between *before* and the working tree."""
    from livery.workshop._packages import (
        _RUNTIME_MANIFEST,  # pyright: ignore[reportPrivateUsage]
        _candidate_pkg_path,  # pyright: ignore[reportPrivateUsage]
        _root_declared_manifests,  # pyright: ignore[reportPrivateUsage]
    )

    search_roots = _roots_at(root, before)
    listed = git.run(root, "ls-tree", "-r", "--name-only", before, "--", *search_roots)
    listed_lines = listed.splitlines()
    declared_manifests = _root_declared_manifests(root)
    marker_names = frozenset(("workshop.toml", _RUNTIME_MANIFEST, *declared_manifests))
    manifest_order = tuple(dict.fromkeys((_RUNTIME_MANIFEST, *declared_manifests)))
    candidate_set: set[str] = set()
    contract_paths: set[str] = set()
    for line in listed_lines:
        if not line or "/" not in line:
            continue
        name = line.rsplit("/", 1)[1]
        if name not in marker_names:
            continue
        if name == "workshop.toml":
            pkg_path = line.removesuffix("/workshop.toml")
            if any(
                part.startswith(".") or part in SKIP_DIRS
                for part in pkg_path.split("/")
            ):
                continue
            candidate_set.add(pkg_path)
            contract_paths.add(pkg_path)
            continue
        pkg_path = _candidate_pkg_path(line, search_roots)
        if not pkg_path:
            continue
        if any(
            part.startswith(".") or part in SKIP_DIRS for part in pkg_path.split("/")
        ):
            continue
        # Skip nested package trees inside another candidate; also skip virtual
        # workspace-only TOML manifests with no [package] section.
        if name.endswith(".toml") and name != _RUNTIME_MANIFEST:
            raw = git.file_at(root, before, line)
            if raw and _is_virtual_cargo_toml(raw):
                continue
        candidate_set.add(pkg_path)
    candidates = sorted(
        candidate_set,
        key=lambda path: (path.count("/"), path),
    )
    contracts: set[str] = set()
    for pkg_path in candidates:
        probe = pkg_path
        nested = False
        while "/" in probe:
            probe = probe.rsplit("/", 1)[0]
            if probe in contracts:
                nested = True
                break
        if not nested:
            contracts.add(pkg_path)
    now = list(packages)
    present = {package.path for package in now}
    added = tuple(package for package in now if package.path not in contracts)
    extra: list[str] = []
    for package in added:
        for decl in sorted(
            package.directory.rglob("extension.toml"),
            key=lambda p: p.as_posix(),
        ):
            with contextlib.suppress(OSError):
                extra.extend(
                    _extension_decl_tokens(
                        decl.parent.name, decl.read_text(encoding="utf-8")
                    )
                )
    removed: list[tuple[str, str]] = []
    for path in sorted(contracts - present):
        pkg_name = ""
        if path in contract_paths:
            try:
                contract = parse_toml_text(
                    git.file_at(root, before, f"{path}/workshop.toml")
                )
            except TOMLDecodeError:
                contract = {}
            pkg_name = str(contract.get("name") or "")
        if not pkg_name:
            pkg_name = _manifest_name_at(root, before, path, manifest_order)
        removed.append((path, pkg_name))
        for line in listed_lines:
            if line.startswith(f"{path}/") and line.endswith("/extension.toml"):
                parent_name = line.removesuffix("/extension.toml").rsplit("/", 1)[-1]
                extra.extend(
                    _extension_decl_tokens(parent_name, git.file_at(root, before, line))
                )
    return Delta(added, tuple(removed), tuple(extra))


def _boundary(token: str) -> str:
    """*token* as a pattern that does not match inside a longer name."""
    return rf"(?<![\w.-]){re.escape(token)}(?![\w.-])"


def _without(text: str, tokens: tuple[str, ...]) -> str:
    """*text* with every entry naming one of *tokens* removed, whitespace dropped."""
    for token in tokens:
        text = re.sub(rf'"/?{re.escape(token)}(?:[/\[][^"]*)?"', "", text)
    patterns = [re.compile(_boundary(token)) for token in tokens]
    kept = [
        line
        for line in text.splitlines()
        if not any(pattern.search(line) for pattern in patterns)
    ]
    flat = re.sub(r"\s+", "", "\n".join(kept))
    flat = re.sub(r",+", ",", flat)
    return re.sub(r"\[,", "[", re.sub(r",\]", "]", flat))


def explained(before: str, now: str, delta: Delta) -> bool:
    """Whether a root file's change names only *delta*'s packages."""
    tokens = delta.tokens
    if not tokens:
        return False
    return _without(before, tokens) == _without(now, tokens)


def _lock(text: str) -> dict[str, Any] | None:
    """The parsed lock, or None when there is none or it does not parse."""
    if not text:
        return None
    try:
        return parse_toml_text(text)
    except TOMLDecodeError:
        return None


Node = tuple[str, str, str]


def _norm_name(name: str) -> str:
    """Normalize a distribution name to lowercase-hyphen form."""
    return re.sub(r"[-_.]+", "-", name).lower()


def _node(entry: Mapping[str, Any]) -> Node:
    """Locked entry identity: name, version, and canonical source JSON."""
    source = json.dumps(entry.get("source") or {}, sort_keys=True)
    return (str(entry.get("name", "")), str(entry.get("version", "")), source)


def _edges(entry: Mapping[str, Any]) -> list[str]:
    """Direct dependency distribution names across runtime, optional, and dev groups."""
    named = list(cast("list[dict[str, Any]]", entry.get("dependencies") or []))
    for section in ("optional-dependencies", "dev-dependencies"):
        groups = cast("dict[str, list[dict[str, Any]]]", entry.get(section) or {})
        for entries in groups.values():
            named.extend(entries)
    return [str(item.get("name", "")) for item in named]


def _traverse_closure(
    starts: Iterable[Mapping[str, Any]],
    by_name: Mapping[str, list[dict[str, Any]]],
) -> frozenset[Node]:
    """Transitive closure of locked entries reachable from *starts*."""
    seen: dict[Node, Mapping[str, Any]] = {}
    stack: list[Mapping[str, Any]] = []
    for entry in starts:
        key = _node(entry)
        if key not in seen:
            seen[key] = entry
            stack.append(entry)
    while stack:
        for name in _edges(stack.pop()):
            for entry in by_name.get(_norm_name(name), []):
                key = _node(entry)
                if key not in seen:
                    seen[key] = entry
                    stack.append(entry)
    return frozenset(seen)


def _closures(
    lock: dict[str, Any],
) -> tuple[dict[str, frozenset[Node]], frozenset[Node]]:
    """Each workspace member's resolved closure, by package path, and the root's."""
    entries = cast("list[dict[str, Any]]", lock.get("package") or [])
    by_name: dict[str, list[dict[str, Any]]] = {}
    for entry in entries:
        by_name.setdefault(_norm_name(str(entry.get("name", ""))), []).append(entry)

    members: dict[str, frozenset[Node]] = {}
    root: frozenset[Node] = frozenset()
    for entry in entries:
        source = cast("dict[str, Any]", entry.get("source") or {})
        if "editable" in source:
            path = normalize_relpath(str(source["editable"]))
            members[path] = _traverse_closure((entry,), by_name)
        elif "virtual" in source:
            root = _traverse_closure((entry,), by_name)
    return members, root


@dataclass(frozen=True)
class LockClosures:
    """Parsed ``uv.lock`` resolution settings and per-member/dist closures."""

    settings: Mapping[str, Any]
    members: Mapping[str, frozenset[Node]]
    root: frozenset[Node]
    _by_name: Mapping[str, list[dict[str, Any]]]

    def dist_closure(self, dist_name: str) -> frozenset[Node] | None:
        """Resolved lock closure starting at distribution *dist_name*, or ``None``."""
        if not dist_name:
            return None
        starts = self._by_name.get(_norm_name(dist_name))
        if not starts:
            return None
        return _traverse_closure(starts, self._by_name)


def parse_lock_closures(text: str) -> LockClosures | None:
    """Parse ``uv.lock`` text into resolution settings and per-member closures."""
    lock = _lock(text)
    if lock is None:
        return None
    settings = {
        key: lock[key] for key in sorted(lock) if key not in ("package", "manifest")
    }
    entries = cast("list[dict[str, Any]]", lock.get("package") or [])
    by_name: dict[str, list[dict[str, Any]]] = {}
    for entry in entries:
        by_name.setdefault(_norm_name(str(entry.get("name", ""))), []).append(entry)
    members, root = _closures(lock)
    return LockClosures(
        settings=settings,
        members=members,
        root=root,
        _by_name=by_name,
    )


def lock_affected(before: str, now: str, delta: Delta) -> set[str] | None:
    """Package paths whose resolution the lock's change moves; None for everything."""
    old, new = _lock(before), _lock(now)
    if old is None or new is None:
        return None
    settings = {key for key in (*old, *new) if key not in ("package", "manifest")}
    if any(old.get(key) != new.get(key) for key in settings):
        return None
    tokens = delta.tokens
    old_manifest = json.dumps(old.get("manifest") or {}, sort_keys=True)
    new_manifest = json.dumps(new.get("manifest") or {}, sort_keys=True)
    if old_manifest != new_manifest and (
        not tokens or _without(old_manifest, tokens) != _without(new_manifest, tokens)
    ):
        return None
    old_members, old_root = _closures(old)
    new_members, new_root = _closures(new)
    affected = {
        path
        for path in new_members
        if new_members[path] != old_members.get(path, frozenset())
    }
    covered: set[Node] = set()
    for path in affected | {path for path, _ in delta.removed}:
        covered |= new_members.get(path, frozenset())
        covered |= old_members.get(path, frozenset())
    moved = (old_root ^ new_root) - covered
    if moved:
        return None
    return affected


@functools.lru_cache(maxsize=2)
def uv_external_lock_hash(text: str) -> str:
    """Return a 16-hex SHA-256 digest of third-party distributions in ``uv.lock``.

    Kept for the last texts asked about: every cached job of a workflow
    asks for the same lock, and parsing it is most of the cost.
    """
    lock = _lock(text)
    if lock is None:
        return ""
    settings = {
        key: lock[key] for key in sorted(lock) if key not in ("package", "manifest")
    }
    entries = cast("list[dict[str, Any]]", lock.get("package") or [])
    external: list[dict[str, Any]] = []
    for entry in entries:
        source = entry.get("source")
        src_map = source if isinstance(source, Mapping) else {}
        if "editable" in src_map or "virtual" in src_map:
            continue
        external.append(
            {
                "name": _norm_name(str(entry.get("name", ""))),
                "version": str(entry.get("version", "")),
                "source": dict(src_map),
                "sdist": entry.get("sdist"),
                "wheels": entry.get("wheels"),
            }
        )
    if not external:
        return ""
    external.sort(
        key=lambda item: (
            item["name"],
            item["version"],
            json.dumps(item["source"], sort_keys=True),
        )
    )
    payload = json.dumps(
        {"settings": settings, "packages": external},
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()[:16]


def owner_package_for_build_task(
    root: Path,
    build_task: str,
    packages: tuple[Package, ...],
) -> str:
    """Resolve a dotted destination ``build-task`` to its owning package path."""
    task = build_task.strip()
    if not task:
        return ""
    ext_prefix = task.partition(".")[0].strip()
    if not ext_prefix:
        return ""

    from livery.workshop._extensions import extension_provider
    from livery.workshop._steps import BASE_EXTENSION, steps_by_name

    rec = steps_by_name().get(task)
    if rec is not None and rec.extension != BASE_EXTENSION:
        found = extension_provider(rec.extension, packages)
        if found:
            return found

    found_direct = extension_provider(ext_prefix, packages)
    if found_direct:
        return found_direct

    for pkg in packages:
        for decl in sorted(
            pkg.directory.rglob("extension.toml"),
            key=lambda p: p.as_posix(),
        ):
            if decl.parent.name == ext_prefix:
                return pkg.path
    return ""


def _owner_package_for_path(path_str: str, packages: tuple[Package, ...]) -> str:
    norm = normalize_relpath(path_str).strip("/")
    if not norm:
        return ""
    best = ""
    for pkg in packages:
        if (norm == pkg.path or norm.startswith(pkg.path + "/")) and len(
            pkg.path
        ) > len(best):
            best = pkg.path
    return best


def _index_destinations(raw: object) -> dict[tuple[str, str], Mapping[str, Any]] | None:
    if raw is None:
        return {}
    if not isinstance(raw, Mapping):
        return None
    out: dict[tuple[str, str], Mapping[str, Any]] = {}
    for kind, entries in raw.items():
        if not isinstance(entries, list):
            return None
        for idx, item in enumerate(entries):
            if not isinstance(item, Mapping):
                return None
            name = str(item.get("name") or f"#{idx}").strip()
            out[(str(kind), name)] = item
    return out


def workshop_toml_affected(
    root: Path,
    before: str,
    now: str,
    delta: Delta,
    packages: tuple[Package, ...],
) -> set[str] | None:
    """Attribute a ``workshop.toml`` diff to owning packages for destinations/delta."""
    if explained(before, now, delta):
        return set()
    if not before or not now:
        return None
    try:
        old_data = parse_toml_text(before)
        new_data = parse_toml_text(now)
    except TOMLDecodeError:
        return None
    if old_data == new_data:
        return None

    tokens = set(delta.tokens)
    delta_matched = False
    affected: set[str] = set()
    all_keys = set(old_data) | set(new_data)
    for key in all_keys:
        if key == "destinations":
            continue
        if key == "toolchain":
            old_tc_raw = old_data.get("toolchain")
            new_tc_raw = new_data.get("toolchain")
            if (old_tc_raw is not None and not isinstance(old_tc_raw, Mapping)) or (
                new_tc_raw is not None and not isinstance(new_tc_raw, Mapping)
            ):
                return None
            old_tc = old_tc_raw or {}
            new_tc = new_tc_raw or {}
            from livery.workshop._composition import extension_set

            for ext_key in set(old_tc) | set(new_tc):
                if old_tc.get(ext_key) == new_tc.get(ext_key):
                    continue
                owners = {pkg.path for pkg in packages if ext_key in extension_set(pkg)}
                if owners:
                    affected |= owners
                    delta_matched = True
                elif ext_key in tokens:
                    delta_matched = True
                else:
                    return None
            continue
        if key == "workspace":
            old_ws = old_data.get("workspace")
            new_ws = new_data.get("workspace")
            if not isinstance(old_ws, Mapping) or not isinstance(new_ws, Mapping):
                if old_ws != new_ws:
                    return None
                continue
            old_clean = dict(old_ws)
            new_clean = dict(new_ws)
            if old_clean == new_clean:
                continue
            old_raw_exts = old_clean.pop("extensions", None)
            new_raw_exts = new_clean.pop("extensions", None)
            if (old_raw_exts is not None and not isinstance(old_raw_exts, list)) or (
                new_raw_exts is not None and not isinstance(new_raw_exts, list)
            ):
                return None
            if (old_raw_exts is None) != (new_raw_exts is None) and not tokens:
                return None
            old_exts = [x for x in (old_raw_exts or []) if x not in tokens]
            new_exts = [x for x in (new_raw_exts or []) if x not in tokens]
            if len(old_exts) != len(old_raw_exts or []) or len(new_exts) != len(
                new_raw_exts or []
            ):
                delta_matched = True
            if old_exts != new_exts or old_clean != new_clean:
                return None
            continue
        if old_data.get(key) != new_data.get(key):
            if key in tokens:
                delta_matched = True
                continue
            return None

    old_dests = _index_destinations(old_data.get("destinations"))
    new_dests = _index_destinations(new_data.get("destinations"))
    if old_dests is None or new_dests is None:
        return None

    for dkey in set(old_dests) | set(new_dests):
        old_entry = old_dests.get(dkey)
        new_entry = new_dests.get(dkey)
        if old_entry == new_entry:
            continue
        entry_owners: set[str] = set()
        for candidate in (new_entry, old_entry):
            if candidate is None:
                continue
            bt = str(candidate.get("build-task") or "").strip()
            if bt:
                bt_owner = owner_package_for_build_task(root, bt, packages)
                if bt_owner:
                    entry_owners.add(bt_owner)
            p_raw = str(candidate.get("path") or "").strip()
            if p_raw:
                p_owner = _owner_package_for_path(p_raw, packages)
                if p_owner:
                    entry_owners.add(p_owner)
        if not entry_owners:
            return None
        affected |= entry_owners
    if not affected and not delta_matched:
        return None
    return affected


def dependents_closure(
    packages: tuple[Package, ...], seeds: set[str]
) -> tuple[Package, ...]:
    """*seeds* (package paths) plus everything depending on them.

    Propagates transitively across reversed ``runtime``, ``build``, and
    ``tool`` edges, then includes direct 1-hop ``test`` and ``extra:*``
    consumers without propagating transitively through test-only edges.
    Answers in discovery order so output stays deterministic.
    """
    source_dependents: dict[str, set[str]] = {
        package.path: set() for package in packages
    }
    test_dependents: dict[str, set[str]] = {package.path: set() for package in packages}
    for package in packages:
        for edge in package.depends:
            if edge.kind == "test" or edge.kind.startswith("extra:"):
                test_dependents.setdefault(edge.path, set()).add(package.path)
            else:
                source_dependents.setdefault(edge.path, set()).add(package.path)
    source_affected = set(seeds)
    frontier = list(seeds)
    while frontier:
        for consumer in source_dependents.get(frontier.pop(), ()):
            if consumer not in source_affected:
                source_affected.add(consumer)
                frontier.append(consumer)
    affected = set(source_affected)
    for path in source_affected:
        affected |= test_dependents.get(path, set())
    return tuple(package for package in packages if package.path in affected)


def dependencies_closure(
    packages: tuple[Package, ...], seeds: set[str]
) -> tuple[Package, ...]:
    """*seeds* (package paths) plus everything they depend on, transitively.

    Follows all edge kinds on the first hop from *seeds*, and only
    ``runtime``, ``build``, and ``tool`` edges transitively beyond. Answers
    in discovery order; [livery.workshop.order_topologically][] puts each
    dependency before its dependents.
    """
    by_path = {package.path: package for package in packages}
    needed = set(seeds)
    frontier: list[tuple[str, bool]] = [(seed, True) for seed in seeds]
    while frontier:
        path, is_seed = frontier.pop()
        package = by_path.get(path)
        for edge in package.depends if package is not None else ():
            is_test = edge.kind == "test" or edge.kind.startswith("extra:")
            if is_test and not is_seed:
                continue
            if edge.path not in needed:
                needed.add(edge.path)
                frontier.append((edge.path, False))
    return tuple(package for package in packages if package.path in needed)


#: The prose directory: nothing under it reaches a gate.
NOTES = "notes/"

#: The site's own files at the root: its configuration and its pages.
SITE_CONFIG = "zensical.toml"
SITE_DOCS = "docs/"

#: Files at the root that configure no package's steps: the licence,
#: the CI files and the code-owners file the forge reads, the editor's
#: and the agent's settings, git's own files, the entry script, the
#: release's member list, the site's theme and the render's receipt.
#: A workspace step that reads one still judges it.
NO_PACKAGE = (
    "LICENSE",
    ".github/**",
    ".gitea/**",
    ".gitlab/**",
    ".gitlab-ci.yml",
    "CODEOWNERS",
    "docs/CODEOWNERS",
    ".vscode/**",
    ".claude/**",
    ".agents/**",
    ".gitattributes",
    ".gitignore",
    "setup.sh",
    ".release-manifests/**",
    "overrides/**",
    ".taplo.toml",
    ".workshop/**",
    ".workshop-governance.toml",
    ".workshop-pins/**",
    ".workshop-rendered",
)


def reaches_no_package(path: str) -> bool:
    """Whether *path* is a root file no package's steps read.

    A change to one gates no package; the workspace steps that read it
    still judge it ([livery.workshop._steps.selected][]).
    """
    from livery.workshop._categories import matches

    return any(matches(pattern, path) for pattern in NO_PACKAGE)


def is_site(path: str) -> bool:
    """Whether *path* is the site's own: the root ``zensical.toml`` or ``docs/`` tree.

    Only the site build reads them, and it runs on every run, so
    they reach no format, lint, type, or test gate. A package's
    ``docs/`` directory is the package's, not the site's.
    """
    return path == SITE_CONFIG or path.startswith(SITE_DOCS)


def is_prose(path: str) -> bool:
    """Whether *path* is prose: under ``notes/``, or a markdown file anywhere.

    Prose reaches no format, lint, type, or test gate. The site build
    is where markdown is judged, and it runs on every run.
    """
    return path.startswith(NOTES) or path.endswith(".md")


def affected_packages(root: Path, *, base: str = "main") -> tuple[Package, ...] | None:
    """The packages this branch's changes can influence, and the workspace's own tests.

    None means everything: a touched file outside every package (the
    root configuration, templates) configures every gate, so no
    narrowing is honest, and the file is named. Prose (`is_prose`)
    and the site's own files (`is_site`) affect no package wherever
    they live, so a diff confined to them affects nothing. A change
    under the workspace's own ``tests/`` affects that unit alone,
    which the answer then carries as a package of its own
    ([livery.workshop.workspace_suite][]): its tests
    reach every package, and every leg that runs a suite runs them
    anyway, so no package's suite has to run for it. An empty tuple
    means the branch changes nothing a gate reads.
    """
    scope = affected_by(
        root,
        git.changed_paths(root, base),
        # Asked only for a change outside every package, or one inside a
        # package the listed extensions are asked about.
        before=lambda: git.merge_base(root, base),
    )
    return None if scope is None else scope.packages


def affected_by(
    root: Path, paths: Iterable[str], *, before: str | Callable[[], str]
) -> Scope | None:
    """What *paths*, changed since *before*, reach among the workspace's packages.

    `affected_from_paths` over the packages discovered under *root*.
    ``None`` means everything.
    """
    packages = discover_packages(root)
    return affected_from_paths(root, packages, paths, before=before)


def _test_file_name(name: str) -> bool:
    return name.startswith("test_") or name.endswith("_test.py")


def cold_narrow_package_tests(
    root: Path,
    package: Package,
    all_packages: Sequence[Package],
    tainted_packages: Collection[str],
) -> tuple[str, ...] | None:
    """Narrow *package*'s test files by AST ``references`` when no footprint exists.

    Returns sorted repository-relative test file paths whose imports (directly
    or through same-package ``src`` modules, helper modules, or ``conftest.py``
    files) reference any module root owned by *tainted_packages*. Returns
    ``None`` to fail open when module roots or source references are missing or
    incomplete (for example on a syntax error).
    """
    from livery.workshop._queries import MODULE_ROOTS, REFERENCES, answer

    tainted_set = set(tainted_packages)
    if not tainted_set:
        return ()
    tainted_roots: set[str] = set()
    for dep in all_packages:
        if dep.path in tainted_set:
            try:
                tainted_roots.update(answer(dep, MODULE_ROOTS))
            except Exception:
                return None
    if not tainted_roots:
        return None
    tests_dir = package.directory / "tests"
    if not tests_dir.is_dir():
        return ()
    test_py_files = sorted(
        (
            p
            for p in tests_dir.rglob("*.py")
            if p.is_file() and "__pycache__" not in p.parts
        ),
        key=lambda p: p.as_posix(),
    )
    if not test_py_files:
        return ()
    try:
        refs = answer(package, REFERENCES)
    except Exception:
        return None
    if not refs:
        return None
    refs_by_path = {rec.path: rec for rec in refs}

    def _hits_roots(names: Iterable[str], roots: set[str]) -> bool:
        for ref_name in names:
            for mod_root in roots:
                if ref_name == mod_root or ref_name.startswith(mod_root + "."):
                    return True
        return False

    # Fixpoint-propagate taint through the package's own src modules.
    src_records = [rec for rec in refs if rec.module]
    changed = True
    while changed:
        changed = False
        for rec in src_records:
            if rec.module in tainted_roots:
                continue
            if _hits_roots((r.name for r in rec.references), tainted_roots):
                tainted_roots.add(rec.module)
                changed = True

    test_files: list[str] = []
    helper_by_stem: dict[str, str] = {}
    conftests: list[tuple[str, str]] = []
    for path in test_py_files:
        rel = path.relative_to(root).as_posix()
        if rel not in refs_by_path:
            return None
        name = path.name
        if name == "conftest.py":
            parent_rel = path.parent.relative_to(root).as_posix()
            conftests.append((rel, parent_rel))
        elif _test_file_name(name):
            test_files.append(rel)
        elif name != "__init__.py":
            helper_by_stem[path.stem] = rel

    # Fixpoint-propagate taint across test helper modules.
    tainted_tokens = set(tainted_roots)
    changed = True
    while changed:
        changed = False
        for stem, h_rel in helper_by_stem.items():
            if stem in tainted_tokens:
                continue
            rec = refs_by_path[h_rel]
            if _hits_roots((r.name for r in rec.references), tainted_tokens):
                tainted_tokens.add(stem)
                changed = True

    # Any tainted conftest selects every test file under its directory.
    tainted_conftest_dirs: list[str] = []
    for c_rel, c_dir in conftests:
        rec = refs_by_path[c_rel]
        if _hits_roots((r.name for r in rec.references), tainted_tokens):
            tainted_conftest_dirs.append(c_dir)

    selected: list[str] = []
    for t_rel in test_files:
        if any(t_rel.startswith(c_dir + "/") for c_dir in tainted_conftest_dirs):
            selected.append(t_rel)
            continue
        rec = refs_by_path[t_rel]
        if _hits_roots((r.name for r in rec.references), tainted_tokens):
            selected.append(t_rel)
    return tuple(sorted(selected))


@dataclass(frozen=True)
class Scope:
    """What a change reaches: the packages, and the tests that stand for some.

    Attributes:
        packages: The packages to gate, in discovery order, the
            workspace's own tests unit last when its files changed.
        tests: Per package, the test files that stand for its suite;
            empty when a package runs its suite whole, or populated with
            AST-narrowed test files for cold test-only dependency edges.
        examples: The package paths whose changed files are examples
            and nothing else: their examples run and no suite. A
            package reached through its source runs both.
        interface_packages: Packages reached by steps declaring
            ``dependency-surface = "interface"`` when changed source files
            kept their public ``interface`` piece digest intact; ``None``
            when identical to ``packages``.
        test_dependents: Package paths included in ``packages`` solely
            through 1-hop ``test`` or ``extra:*`` dependency edges.
    """

    packages: tuple[Package, ...]
    tests: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    examples: tuple[str, ...] = ()
    interface_packages: tuple[Package, ...] | None = None
    test_dependents: frozenset[str] = frozenset()
    widen_extensions: frozenset[str] = frozenset()
    widen_tools: frozenset[str] = frozenset()


#: Global workspace bootstrap / manifest files never narrowed per extension.
_GLOBAL_ROOT_FILES: frozenset[str] = frozenset(
    {
        "workshop.toml",
        LOCK,
        "toolroom.lock",
        "setup.sh",
        ".gitignore",
        ".gitattributes",
        ".gitlab-ci.yml",
        ".github/workflows/ci.yml",
        ".gitea/workflows/ci.yml",
        "tasks.py",
        "conftest.py",
    }
)


def root_fragment_owners(
    root: Path | None, packages: Sequence[Package] = ()
) -> dict[str, frozenset[str]]:
    """Map extension-rendered root fragment paths to their owning extensions."""
    import contextlib

    from livery.workshop._composition import closure
    from livery.workshop._extensions import (
        SELF,
        _installed_meta,  # pyright: ignore[reportPrivateUsage]
        _requires_lookup,  # pyright: ignore[reportPrivateUsage]
        extension_content,
        installed_extensions,
        root_set,
    )
    from livery.workshop._queries import WORKSPACE_LOCKS, answer
    from livery.workshop._shipped_files import FOR_CONTENT, ROOT_CONTENT, TEMPLATE

    excluded = set(_GLOBAL_ROOT_FILES)
    if root is not None and (root / "workshop.toml").is_file():
        with contextlib.suppress(Exception):
            for lock_spec in answer(root, WORKSPACE_LOCKS):
                excluded.add(lock_spec.lock_file)
                excluded.add(lock_spec.manifest_name)

    owners: dict[str, set[str]] = {}
    seeds: set[str] = set(installed_extensions())
    if root is not None and (root / "workshop.toml").is_file():
        with contextlib.suppress(ValueError, OSError):
            seeds.update(root_set(root))
    for pkg in packages:
        seeds.update(pkg.extensions)
    exts = closure(sorted(seeds), _requires_lookup()) if seeds else ()
    for ext in exts:
        if ext == SELF:
            continue
        meta = _installed_meta(ext)
        once_targets: set[str] = set()
        if meta is not None:
            for out in meta.fragments:
                rel = out.target.strip().lstrip("/")
                if out.once and rel:
                    once_targets.add(rel)
                if (
                    rel
                    and not out.local
                    and not out.once
                    and not rel.endswith("/")
                    and not rel.startswith("package/")
                    and rel not in excluded
                ):
                    owners.setdefault(rel, set()).add(ext)
            for target_ext, t_outs in meta.target_fragments.items():
                for out in t_outs:
                    rel = out.target.strip().lstrip("/")
                    if out.once and rel:
                        once_targets.add(rel)
                    if (
                        rel
                        and not out.local
                        and not out.once
                        and not rel.endswith("/")
                        and not rel.startswith("package/")
                        and rel not in excluded
                    ):
                        owners.setdefault(rel, set()).update((ext, target_ext))
        content_dir = extension_content(ext)
        if content_dir is None:
            continue
        root_dir = content_dir / ROOT_CONTENT
        if root_dir.is_dir():
            for candidate in sorted(root_dir.rglob("*"), key=lambda p: p.as_posix()):
                if candidate.is_file():
                    rel = candidate.relative_to(root_dir).as_posix()
                    if rel.endswith(TEMPLATE):
                        rel = rel[: -len(TEMPLATE)]
                    if (
                        rel not in excluded
                        and rel not in once_targets
                        and not rel.startswith(
                            (".github/workflows/", ".gitea/workflows/")
                        )
                    ):
                        owners.setdefault(rel, set()).add(ext)
        for_dir = content_dir / FOR_CONTENT
        if for_dir.is_dir():
            for target_dir in sorted(for_dir.iterdir(), key=lambda p: p.as_posix()):
                target_root = target_dir / ROOT_CONTENT
                if not target_root.is_dir():
                    continue
                for candidate in sorted(
                    target_root.rglob("*"), key=lambda p: p.as_posix()
                ):
                    if candidate.is_file():
                        rel = candidate.relative_to(target_root).as_posix()
                        if rel.endswith(TEMPLATE):
                            rel = rel[: -len(TEMPLATE)]
                        if (
                            rel not in excluded
                            and rel not in once_targets
                            and not rel.startswith(
                                (".github/workflows/", ".gitea/workflows/")
                            )
                        ):
                            owners.setdefault(rel, set()).update((ext, target_dir.name))
    return {rel: frozenset(names) for rel, names in owners.items()}


def toolroom_lock_changed_tools(
    old_text: str | None, new_text: str
) -> frozenset[str] | None:
    """Return changed ``[tools.<name>]`` keys between *old_text* and *new_text*.

    When *old_text* is ``None`` (no diff base given), returns all locked tool
    names in *new_text* (or ``frozenset({"*"})`` if empty) so only tool-using
    steps widen without blowing up package scope to ``None``. Returns ``None``
    only when *new_text* (or *old_text* when provided) is malformed TOML.
    """
    try:
        new_data = parse_toml_text(new_text) if new_text.strip() else {}
    except TOMLDecodeError:
        return None
    if not isinstance(new_data, Mapping):
        return None
    raw_new_tools = new_data.get("tools")
    new_tools = raw_new_tools if isinstance(raw_new_tools, Mapping) else {}
    if old_text is None:
        names = frozenset(str(k) for k in new_tools)
        return names if names else frozenset({"*"})
    try:
        old_data = parse_toml_text(old_text) if old_text.strip() else {}
    except TOMLDecodeError:
        return None
    if not isinstance(old_data, Mapping):
        return None
    raw_old_tools = old_data.get("tools")
    old_tools = raw_old_tools if isinstance(raw_old_tools, Mapping) else {}
    old_top = {k: v for k, v in old_data.items() if k != "tools"}
    new_top = {k: v for k, v in new_data.items() if k != "tools"}
    all_names = {str(k) for k in old_tools} | {str(k) for k in new_tools}
    if old_top != new_top:
        return frozenset(all_names) if all_names else frozenset({"*"})
    changed = frozenset(
        name for name in all_names if old_tools.get(name) != new_tools.get(name)
    )
    return changed


def step_widened_by_scope(root: Path, record: Any, scope: Scope | None) -> bool:
    """Whether *record* is widened by per-step root attribution on *scope*."""
    if scope is None:
        return True
    if not scope.widen_extensions and not scope.widen_tools:
        return False
    from livery.toolroom import Requirement
    from livery.workshop._composition import closure
    from livery.workshop._extensions import (
        _installed_meta,  # pyright: ignore[reportPrivateUsage]
        _requires_lookup,  # pyright: ignore[reportPrivateUsage]
        extension_tools,
    )
    from livery.workshop._steps import BASE_EXTENSION

    ext = str(getattr(record, "extension", "") or "")
    if scope.widen_extensions and ext and ext != BASE_EXTENSION:
        ext_closure = frozenset(closure((ext,), _requires_lookup()))
        if ext_closure & scope.widen_extensions:
            return True
    if scope.widen_tools:
        raw_tools: list[str] = list(getattr(record, "tools", ()) or ())
        if ext and ext != BASE_EXTENSION:
            ws_tools: Mapping[str, tuple[str, ...]] = {}
            if (root / "workshop.toml").is_file():
                try:
                    ws_tools = extension_tools(root)
                except Exception:
                    ws_tools = {}
            ext_reqs = ws_tools.get(ext)
            if ext_reqs is None:
                meta = _installed_meta(ext)
                ext_reqs = meta.tools if meta is not None else ()
            raw_tools.extend(ext_reqs)
        if not raw_tools:
            return False
        if "*" in scope.widen_tools:
            return True
        parsed_names = {
            Requirement.parse(req, site=f"step {getattr(record, 'name', '')}").name
            for req in raw_tools
        }
        expanded_widen = set(scope.widen_tools)
        for name in tuple(expanded_widen):
            expanded_widen.add(name.replace("_", "-"))
            expanded_widen.add(name.replace("-", "_"))
        if parsed_names & expanded_widen:
            return True
    return False


def docs_page(packages: tuple[Package, ...], path: str) -> Package | None:
    """The package whose authored docs page *path* is, or None for any other path."""
    if not path.endswith(".md") or "/_generated/" in path:
        return None
    for package in packages:
        if path.startswith(package.path + "/docs/"):
            return package
    return None


@discover_packages_cache()
def affected_from_paths(
    root: Path,
    packages: tuple[Package, ...],
    paths: Iterable[str],
    *,
    before: str | Callable[[], str] = "",
) -> Scope | None:
    """What a change to *paths* reaches: the packages, and the tests that stand alone.

    The classification `affected_packages` applies to a branch's
    changes, for any set of paths: the reflex hands it the paths
    between a proved tree and the working tree. Each path is
    classified by its package's kind: a test file reaches its own
    package alone, since nothing imports a test, and that package
    runs its whole suite; source, test support, and configuration
    reach the package's dependents and run the suites. A change under
    the workspace's own tests runs that unit whole. A docs page
    reaches nothing: the site build reads it. An example file reaches
    its package's examples step
    and no suite, unless source of the package changed too. A file
    outside every package reaches everything, unless *before* (the
    commit or tree the paths were taken from) shows the change is
    about the packages added or removed, or, for ``uv.lock``, about
    the members whose resolution it moves: then it reaches those.
    A change inside a package reaches further when a listed extension
    says so: each answer to the ``reaches`` query is called with the
    change, and every member it names for a changed path runs with
    its dependents (`_reached`).
    *before* may be a function answering it, asked once, and only
    when a path outside every package or an answer to ``reaches``
    needs it.
    ``None`` means everything, an empty scope nothing a gate reads.

    The extensions asked about a package look its neighbours up, so one
    discovery answers them all.
    """
    from livery.workshop._categories import EXAMPLE, TEST, category_of
    from livery.workshop._packages import WORKSPACE_TESTS, workspace_suite

    paths = tuple(paths)
    if not isinstance(before, str):
        before = functools.cache(before)
    seeds: set[str] = set()
    changed_non_test_by_pkg: dict[str, list[str]] = {}
    # A package whose test files changed runs its whole suite; nothing
    # imports a test, so its dependents' suites do not run. The suite
    # is not narrowed to the changed files until a better narrowing
    # exists: the tests a change reaches are more than the ones it edits.
    suites: set[str] = set()
    examples: set[str] = set()
    tests_changed = False
    inside = False
    outside: list[str] = []
    for path in paths:
        if path.startswith(WORKSPACE_TESTS + "/"):
            tests_changed = True
            continue
        if docs_page(packages, path) is not None:
            continue
        for package in packages:
            if path.startswith(package.path + "/"):
                relative = path[len(package.path) + 1 :]
                category = category_of(package, relative).name
                if category in ("prose", "readme", "notes"):
                    break
                inside = True
                if category == EXAMPLE:
                    examples.add(package.path)
                elif category == TEST:
                    suites.add(package.path)
                else:
                    seeds.add(package.path)
                    changed_non_test_by_pkg.setdefault(package.path, []).append(path)
                break
        else:
            if (
                is_prose(path)
                or (is_site(path) and not path.endswith(".py"))
                or reaches_no_package(path)
            ):
                continue
            outside.append(path)
    attributed_seeds: set[str] = set()
    widened_seeds: set[str] = set()
    widen_extensions: set[str] = set()
    widen_tools: set[str] = set()
    if outside:
        attributed_res = _attribute(root, packages, outside, before=before)
        if attributed_res is None:
            return None
        attr_pkgs, attr_exts, attr_tools = attributed_res
        attributed_seeds = set(attr_pkgs)
        seeds |= attr_pkgs
        widen_extensions |= attr_exts
        widen_tools |= attr_tools
    if inside:
        widened = _reached(root, packages, paths, before=before)
        if widened is None:
            return None
        widened_seeds = set(widened)
        seeds |= widened

    # Separate runtime/build/tool dependents from 1-hop test/extra-only consumers.
    source_dependents: dict[str, set[str]] = {pkg.path: set() for pkg in packages}
    test_dependents: dict[str, set[str]] = {pkg.path: set() for pkg in packages}
    for pkg in packages:
        for edge in pkg.depends:
            if edge.kind == "test" or edge.kind.startswith("extra:"):
                test_dependents.setdefault(edge.path, set()).add(pkg.path)
            else:
                source_dependents.setdefault(edge.path, set()).add(pkg.path)
    source_reached = set(seeds)
    frontier = list(seeds)
    while frontier:
        for consumer in source_dependents.get(frontier.pop(), ()):
            if consumer not in source_reached:
                source_reached.add(consumer)
                frontier.append(consumer)
    test_only_reached: set[str] = set()
    for path in source_reached:
        test_only_reached |= test_dependents.get(path, set())
    reached = source_reached | test_only_reached

    # Cold-checkout AST references() narrowing for test-only/extra-only consumers.
    narrowed_tests: dict[str, tuple[str, ...]] = {}
    if test_only_reached and (root / "workshop.toml").is_file():
        by_path = {pkg.path: pkg for pkg in packages}
        for consumer_path in sorted(test_only_reached - source_reached - suites):
            consumer_pkg = by_path.get(consumer_path)
            if consumer_pkg is None:
                continue
            direct_tainted = {
                edge.path
                for edge in consumer_pkg.depends
                if (edge.kind == "test" or edge.kind.startswith("extra:"))
                and edge.path in source_reached
            }
            if direct_tainted:
                narrowed = cold_narrow_package_tests(
                    root, consumer_pkg, packages, direct_tainted
                )
                if narrowed is not None:
                    narrowed_tests[consumer_path] = narrowed

    # Compute interface_packages when at least one mounted step consumes
    # dependency interfaces, root is a git checkout, and every changed source
    # file in a seed package has a registered interface digester matching ``before``.
    interface_packages: tuple[Package, ...] | None = None
    if (
        changed_non_test_by_pkg
        and (root / "workshop.toml").is_file()
        and (root / ".git").exists()
    ):
        from livery.workshop._steps import steps_by_name

        has_interface_step = any(
            rec.dependency_surface == "interface" for rec in steps_by_name().values()
        )
    else:
        has_interface_step = False
    if has_interface_step:
        from livery.workshop._footprint import digest_piece, workspace_piece_digesters

        digesters = workspace_piece_digesters(root)
        if digesters:
            eligible_by_pkg: dict[str, list[str]] = {}
            ineligible_pkgs: set[str] = set()
            for pkg_path, changed_files in changed_non_test_by_pkg.items():
                if changed_files and all(
                    (base := rel_path.rsplit("/", 1)[-1]) in digesters
                    or (
                        ("." + base.rsplit(".", 1)[1]) in digesters
                        if "." in base
                        else False
                    )
                    for rel_path in changed_files
                ):
                    eligible_by_pkg[pkg_path] = changed_files
                else:
                    ineligible_pkgs.add(pkg_path)
            if eligible_by_pkg:
                iface_seeds = (
                    set(attributed_seeds) | set(widened_seeds) | ineligible_pkgs
                )
                unchanged_iface_pkgs: set[str] = set()
                point = before if isinstance(before, str) else before()
                for pkg_path, changed_files in eligible_by_pkg.items():
                    all_match = bool(point)
                    if all_match:
                        for rel_path in changed_files:
                            if not (root / rel_path).is_file():
                                all_match = False
                                break
                    if all_match:
                        try:
                            oids = git.object_ids(root, point, tuple(changed_files))
                            old_blobs = git.blobs_at(root, tuple(oids.values()))
                        except git.GitError:
                            all_match = False
                        else:
                            for rel_path in changed_files:
                                oid = oids.get(rel_path)
                                if oid is None:
                                    all_match = False
                                    break
                                old_bytes = old_blobs.get(oid, "").encode("utf-8")
                                try:
                                    new_bytes = (root / rel_path).read_bytes()
                                except OSError:
                                    all_match = False
                                    break
                                old_digest = digest_piece(
                                    root,
                                    rel_path,
                                    "interface",
                                    content=old_bytes,
                                    digesters=digesters,
                                )
                                new_digest = digest_piece(
                                    root,
                                    rel_path,
                                    "interface",
                                    content=new_bytes,
                                    digesters=digesters,
                                )
                                if old_digest != new_digest:
                                    all_match = False
                                    break
                    if all_match:
                        unchanged_iface_pkgs.add(pkg_path)
                    else:
                        iface_seeds.add(pkg_path)
                if unchanged_iface_pkgs:
                    iface_reached = (
                        {p.path for p in dependents_closure(packages, iface_seeds)}
                        | unchanged_iface_pkgs
                        | suites
                    )
                    if iface_reached < (reached | suites):
                        alone_iface = {
                            path
                            for path in examples
                            if path not in iface_reached and path not in suites
                        }
                        interface_packages = tuple(
                            pkg
                            for pkg in packages
                            if pkg.path in iface_reached or pkg.path in alone_iface
                        )

    one_hop_test_dependents = frozenset(test_only_reached - source_reached - suites)
    alone = tuple(
        sorted(path for path in examples if path not in reached and path not in suites)
    )
    members = tuple(
        package
        for package in packages
        if package.path in reached or package.path in suites or package.path in alone
    )
    if not tests_changed:
        return Scope(
            members,
            narrowed_tests,
            alone,
            interface_packages,
            one_hop_test_dependents,
            frozenset(widen_extensions),
            frozenset(widen_tools),
        )
    unit = workspace_suite(root)
    if unit is None:
        print(f"  {WORKSPACE_TESTS}/: changed and gone; everything runs")
        return None
    final_iface = (
        (*interface_packages, unit) if interface_packages is not None else None
    )
    return Scope(
        (*members, unit),
        narrowed_tests,
        alone,
        final_iface,
        one_hop_test_dependents,
        frozenset(widen_extensions),
        frozenset(widen_tools),
    )


def _attribute(
    root: Path,
    packages: tuple[Package, ...],
    paths: list[str],
    *,
    before: str | Callable[[], str],
) -> tuple[set[str], set[str], set[str]] | None:
    """Attribute root-outside *paths* to ``(packages, widen_extensions, widen_tools)``.

    None means everything, and the first path that forces it is
    named: without *before* there is nothing to compare with for
    unowned root files, and a change the package set or per-step
    config/tool attribution does not explain configures every gate.
    """
    from livery.workshop._queries import WORKSPACE_LOCKS, WorkspaceLock, answer

    if root is None:
        print(f"  {paths[0]}: outside the packages; everything runs")
        return None
    frag_owners = root_fragment_owners(root, packages)
    widen_exts: set[str] = set()
    widen_tools: set[str] = set()
    remaining: list[str] = []
    point_resolved = False
    point = ""

    def _get_point() -> str:
        nonlocal point, point_resolved
        if not point_resolved:
            point = before if isinstance(before, str) else before()
            point_resolved = True
        return point

    for raw_path in paths:
        norm = raw_path.strip().replace("\\", "/").lstrip("/")
        if norm == "toolroom.lock":
            target = root / norm
            try:
                new_text = (
                    target.read_bytes().decode("utf-8") if target.is_file() else ""
                )
            except UnicodeDecodeError:
                print(
                    f"  {raw_path}: non-UTF-8 file outside the packages;"
                    " everything runs"
                )
                return None
            pt = _get_point()
            old_text: str | None = None
            if pt:
                try:
                    old_text = git.file_at(root, pt, norm)
                except (git.GitError, UnicodeDecodeError):
                    old_text = None
            changed_tools = toolroom_lock_changed_tools(old_text, new_text)
            if changed_tools is None:
                print(f"  {raw_path}: malformed toolroom.lock; everything runs")
                return None
            widen_tools.update(changed_tools)
            continue
        owners = frag_owners.get(norm)
        if owners:
            widen_exts.update(owners)
            continue
        remaining.append(raw_path)

    if not remaining:
        return set(), widen_exts, widen_tools

    pt = _get_point()
    if not pt:
        print(f"  {remaining[0]}: outside the packages; everything runs")
        return None
    ext_locks: dict[str, WorkspaceLock] = {}
    if (root / "workshop.toml").is_file():
        try:
            ext_locks = {h.lock_file: h for h in answer(root, WORKSPACE_LOCKS)}
        except Exception:
            ext_locks = {}
    delta = package_delta(root, pt, packages)
    seeds = {package.path for package in delta.added}
    for path in remaining:
        if delta.holds(path):
            continue  # a removed package's own files: nothing depends on it now
        try:
            old = git.file_at(root, pt, path)
            target = root / path
            new = target.read_bytes().decode("utf-8") if target.is_file() else ""
        except UnicodeDecodeError:
            print(f"  {path}: non-UTF-8 file outside the packages; everything runs")
            return None
        if path == LOCK:
            moved = lock_affected(old, new, delta)
            if moved is None:
                print(
                    f"  {path}: a resolution beyond the members moved; everything runs"
                )
                return None
            seeds |= moved
            continue
        if path in ext_locks:
            moved = ext_locks[path].affected(root, old, new, delta)
            if moved is None:
                print(
                    f"  {path}: a resolution beyond the members moved; everything runs"
                )
                return None
            seeds |= moved
            continue
        if path == "workshop.toml" and not explained(old, new, delta):
            dest_moved = workshop_toml_affected(root, old, new, delta, packages)
            if dest_moved is not None:
                print(
                    f"  {path}: destination or listed extension change attributed"
                    f" to {', '.join(sorted(dest_moved)) or 'added/removed members'}"
                )
                seeds |= dest_moved
                continue
        if not explained(old, new, delta):
            print(f"  {path}: outside the packages; everything runs")
            return None
        print(f"  {path}: names only the packages added or removed")
    return seeds, widen_exts, widen_tools


def _reached(
    root: Path,
    packages: tuple[Package, ...],
    paths: tuple[str, ...],
    *,
    before: str | Callable[[], str],
) -> set[str] | None:
    """The members the listed extensions say the change to *paths* reaches.

    Each function the extensions answer the ``reaches`` query with
    ([livery.workshop._queries.REACHES][]) is called with the change,
    *before* resolved only when one answers. Each changed path an
    answer widens is printed with why, and with how many members it
    reaches. None means everything, and the line names the extension:
    an answer raised, or named a path outside the members.
    """
    from livery.workshop._influence import Changes
    from livery.workshop._queries import REACHES, answers

    try:
        answered = answers(root, REACHES)
    except Exception as error:
        print(f"  reaches: {error}; everything runs")
        return None
    if not answered:
        return set()
    point = before if isinstance(before, str) else before()
    changes = Changes(root, paths, point)
    members = {package.path for package in packages}
    seeds: set[str] = set()
    for name, functions in answered.items():
        try:
            widened = [
                (path, why, tuple(found))
                for function in functions
                for path, (why, found) in function(changes).items()
            ]
        except Exception as error:
            print(
                f"  {name} could not say what the change reaches ({error});"
                " everything runs"
            )
            return None
        for path, why, found in widened:
            unknown = sorted(set(found) - members)
            if unknown:
                print(
                    f"  {path}: {name} says it reaches {', '.join(unknown)},"
                    " outside the members; everything runs"
                )
                return None
            print(f"  {path}: {why}; it reaches {len(found)} package(s)")
            seeds.update(found)
    return seeds


def order_topologically(packages: tuple[Package, ...]) -> tuple[Package, ...]:
    """*packages* in release order: every dependency before its dependents.

    Kahn's walk over the ``[[depends]]`` edges restricted to the given
    set; ties keep the input order so the result is deterministic. A
    cycle cannot arise, the layering lint refuses one long before a
    release asks.
    """
    chosen = {p.path for p in packages}
    remaining = list(packages)
    ordered: list[Package] = []
    placed: set[str] = set()
    while remaining:
        for index, package in enumerate(remaining):
            needs = {
                edge.path
                for edge in package.depends
                if edge.kind in ("runtime", "build")
                and edge.path in chosen
                and edge.path not in placed
            }
            if not needs:
                ordered.append(package)
                placed.add(package.path)
                del remaining[index]
                break
        else:  # pragma: no cover - guarded by the layering lint
            ordered.extend(remaining)
            break
    return tuple(ordered)
