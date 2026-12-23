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
import tomllib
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
    is_platform_neutral,
    match_posix_glob,
    raw_package_roots,
)

if TYPE_CHECKING:
    from livery.git import StateStore
    from livery.workshop._influence import Inputs
    from livery.workshop._steps import StepRecord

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
    ) -> None:
        self.path_table: PathTable = PathTable() if path_table is None else path_table
        self._owners_by_dir: dict[str, _OwnerSpec] = {
            spec.owner_dir: spec for spec in owners
        }
        self._has_interface: set[str] = {
            spec.owner_id for spec in owners if spec.has_interface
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
                # Static traversal stops at a dependency's :interface node.
                follow_seed = (
                    False
                    if (purpose == "static" and target != edge.target)
                    else (is_seed and edge.kind == "inner")
                )
                if purpose == "test" and is_seed and edge.kind == "harness":
                    follow_seed = False
                if target not in visited:
                    visited.add(target)
                    if not (purpose == "static" and target != edge.target):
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
    packages: Sequence[Package],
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
    del root
    custom_rules = part_rules or {}
    subtarget_map = subtargets or {}
    ext_edges = manifest_edges or {}
    harnesses = harness_map or {}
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

    def _add_owner_internal_edges(owner_key: str) -> None:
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
        for harness_owner in harnesses.get(owner_key, ()):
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

    for pkg in packages:
        rules = tuple(custom_rules.get(pkg.path, DEFAULT_PART_RULES))
        owners.append(
            _OwnerSpec(
                owner_id=pkg.path,
                owner_dir=normalize_relpath(pkg.path).strip("/"),
                rules=rules,
                has_interface=(pkg.path in iface_set),
            )
        )
        _add_owner_internal_edges(pkg.path)
        for edge in pkg.depends:
            _add_edge(pkg.path, _resolve_target_owner(edge.path), edge.kind)
        for m_edge in ext_edges.get(pkg.path, ()):
            src_owner = (
                f"{pkg.path}/{normalize_relpath(m_edge.source_subtarget).strip('/')}"
                if m_edge.source_subtarget
                else pkg.path
            )
            _add_edge(src_owner, _resolve_target_owner(m_edge.target), m_edge.kind)
        for sub in subtarget_map.get(pkg.path, ()):
            sub_dir = normalize_relpath(sub.directory).strip("/")
            sub_owner_id = f"{pkg.path}/{sub.name}"
            sub_owner_dir = f"{pkg.path}/{sub_dir}" if sub_dir else pkg.path
            owners.append(
                _OwnerSpec(
                    owner_id=sub_owner_id,
                    owner_dir=sub_owner_dir,
                    rules=tuple(sub.part_rules or rules),
                    has_interface=(sub_owner_id in iface_set),
                )
            )
            _add_owner_internal_edges(sub_owner_id)
            for s_edge in sub.edges:
                _add_edge(
                    sub_owner_id, _resolve_target_owner(s_edge.target), s_edge.kind
                )

    effective_outside = (
        tuple(outside_patterns)
        if outside_patterns is not None
        else (*NO_PACKAGE, f"{NOTES}**")
    )
    return RepositoryGraph(
        owners=owners,
        edges=graph_edges,
        outside_patterns=effective_outside,
        path_table=path_table,
    )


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
            data = tomllib.loads(text)
        except tomllib.TOMLDecodeError:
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
            data = tomllib.loads(text)
        except tomllib.TOMLDecodeError:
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


def package_delta(root: Path, before: str, packages: Iterable[Package]) -> Delta:
    """The packages added and removed between *before* and the working tree."""
    search_roots = _roots_at(root, before)
    listed = git.run(root, "ls-tree", "-r", "--name-only", before, "--", *search_roots)
    candidates = sorted(
        (
            line.removesuffix("/workshop.toml")
            for line in listed.splitlines()
            if line.endswith("/workshop.toml")
            and not any(
                part.startswith(".") or part in SKIP_DIRS
                for part in line.removesuffix("/workshop.toml").split("/")
            )
        ),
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
    listed_lines = listed.splitlines()
    removed: list[tuple[str, str]] = []
    for path in sorted(contracts - present):
        try:
            contract = tomllib.loads(git.file_at(root, before, f"{path}/workshop.toml"))
        except tomllib.TOMLDecodeError:
            contract = {}
        removed.append((path, str(contract.get("name") or "")))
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
        return tomllib.loads(text)
    except tomllib.TOMLDecodeError:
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


def uv_external_lock_hash(text: str) -> str:
    """Return a 16-hex SHA-256 digest of third-party distributions in ``uv.lock``."""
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
        old_data = tomllib.loads(before)
        new_data = tomllib.loads(now)
    except tomllib.TOMLDecodeError:
        return None
    if old_data == new_data:
        return None

    tokens = set(delta.tokens)
    delta_matched = False
    all_keys = set(old_data) | set(new_data)
    for key in all_keys:
        if key == "destinations":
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

    affected: set[str] = set()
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

    Follows the reversed ``[[depends]]`` edges to a fixed point, and
    answers in discovery order so output stays deterministic.
    """
    dependents: dict[str, set[str]] = {package.path: set() for package in packages}
    for package in packages:
        for edge in package.depends:
            dependents.setdefault(edge.path, set()).add(package.path)
    affected = set(seeds)
    frontier = list(seeds)
    while frontier:
        for consumer in dependents.get(frontier.pop(), ()):
            if consumer not in affected:
                affected.add(consumer)
                frontier.append(consumer)
    return tuple(package for package in packages if package.path in affected)


def dependencies_closure(
    packages: tuple[Package, ...], seeds: set[str]
) -> tuple[Package, ...]:
    """*seeds* (package paths) plus everything they depend on, transitively.

    Follows the ``[[depends]]`` edges to a fixed point, and answers in
    discovery order; [livery.workshop.order_topologically][]
    puts each dependency before its dependents.
    """
    by_path = {package.path: package for package in packages}
    needed = set(seeds)
    frontier = list(seeds)
    while frontier:
        package = by_path.get(frontier.pop())
        for edge in package.depends if package is not None else ():
            if edge.path not in needed:
                needed.add(edge.path)
                frontier.append(edge.path)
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


#: Pull-request CI narrowing tier produced by `classify_pr_changes`.
PRTier: TypeAlias = Literal["no-check", "platform-neutral", "full"]


@dataclass(frozen=True)
class PRNarrowing:
    """How a pull request's changed files narrow CI jobs and runners.

    Attributes:
        tier: One of ``no-check``, ``platform-neutral``, or ``full``.
        skip_check: Whether the ``check`` matrix can be skipped entirely.
        skip_docs: Whether the ``docs`` build job can be skipped entirely.
        single_runner: Whether the ``check`` matrix narrows to the first runner alone.
        reason: Concise human-readable explanation of the tier decision.
    """

    tier: PRTier
    skip_check: bool
    skip_docs: bool
    single_runner: bool
    reason: str = ""
    skip_test: bool = False


def _active_gated_steps(root: Path) -> tuple[StepRecord, ...]:
    """Every active gated step for *root*, from mounted steps and declarations."""
    from livery.workshop._extensions import (
        enabled_steps,
        extension_names,
        installed_declaration,
        ships_declaration,
    )
    from livery.workshop._phases import declared_phases
    from livery.workshop._steps import (
        BASE_EXTENSION,
        option_addresses,
        root_step_options,
        steps_by_name,
    )

    has_contract = (root / "workshop.toml").is_file()
    listed = extension_names(root) if has_contract else ()
    scope = frozenset(listed)
    phases = declared_phases(scope if listed else None)
    enabled_in_root = enabled_steps(root) if has_contract else frozenset()
    root_tables = dict(root_step_options(root)) if has_contract else {}

    def _root_disabled(record: StepRecord) -> bool:
        disabled = False
        for address in option_addresses(record):
            for key, value in root_tables.get(address, ()):
                if key == "enabled" and isinstance(value, bool):
                    disabled = not value
        return disabled

    by_name: dict[str, StepRecord] = {}
    for record in steps_by_name().values():
        spec = phases.get(record.phase)
        if spec is None or not spec.gated or record.isolated is True:
            continue
        if (
            record.extension != BASE_EXTENSION
            and record.extension not in scope
            and ships_declaration(record.extension)
        ):
            continue
        if _root_disabled(record):
            continue
        by_name[record.name] = record

    for ext in listed:
        decl = installed_declaration(ext, within=scope)
        if decl is None:
            continue
        records: list[StepRecord] = [
            rec for held in decl.phases.values() for rec in held
        ]
        for target, additions in decl.targets.items():
            if target in scope:
                records.extend(additions.steps)
        for record in records:
            if record.name in by_name or record.isolated is True:
                continue
            spec = phases.get(record.phase)
            if spec is None or not spec.gated:
                continue
            if not record.enabled and record.name not in enabled_in_root:
                continue
            if _root_disabled(record):
                continue
            by_name[record.name] = record
    return tuple(by_name.values())


def _docs_job_spec(root: Path) -> tuple[bool, Inputs | None, str]:
    """Return ``(exists, inputs, contributor_extension)`` for ``pull-request/docs``."""
    from livery.workshop._extensions import extension_names, installed_declaration
    from livery.workshop._triggers import contributed_jobs

    has_contract = (root / "workshop.toml").is_file()
    listed = extension_names(root) if has_contract else ()
    scope = frozenset(listed)
    for item in contributed_jobs("pull-request"):
        if item.job.name == "docs" and (not has_contract or item.extension in scope):
            return True, item.job.inputs, item.extension
    for ext in listed:
        decl = installed_declaration(ext, within=scope)
        if decl is None:
            continue
        for item in decl.additions.jobs:
            if item.trigger == "pull-request" and item.job.name == "docs":
                return True, item.job.inputs, ext
        for target, additions in decl.targets.items():
            if target not in scope:
                continue
            for item in additions.jobs:
                if item.trigger == "pull-request" and item.job.name == "docs":
                    return True, item.job.inputs, ext
    return False, None, ""


def _provider_closure_touched(
    packages: tuple[Package, ...],
    provider_path: str,
    changed: tuple[str, ...],
) -> bool:
    """Whether any changed path lies under *provider_path* or its workspace deps."""
    if not provider_path:
        return False
    closure_pkgs = dependencies_closure(packages, {provider_path})
    prefixes = tuple(f"{pkg.path}/src/" for pkg in closure_pkgs)
    return any(path.startswith(prefixes) for path in changed)


def _docs_should_skip(
    root: Path,
    packages: tuple[Package, ...],
    changed: tuple[str, ...],
    *,
    resolve_before: Callable[[], str],
) -> bool:
    """Whether ``docs`` can be skipped from ``[ci.jobs.pull-request.docs.inputs]``."""
    from livery.workshop._extensions import (
        extension_names,
        extension_provider,
        installed_declaration,
    )
    from livery.workshop._influence import Changes, select

    exists, docs_inputs, contributor = _docs_job_spec(root)
    if not exists:
        return False
    if docs_inputs is None or docs_inputs.always:
        return False
    provider = extension_provider(contributor, packages) if contributor else ""
    before_val = resolve_before() if docs_inputs.widen is not None else ""
    changes = Changes(root, changed, before_val)
    try:
        if select(docs_inputs, changes, provider=provider, packages=packages).runs:
            return False
    except Exception:
        return False
    if _provider_closure_touched(packages, provider, changed):
        return False
    # Extensions contributing steps to the docs phase or docs.config query also
    # drive the site build when their own sources move.
    listed = extension_names(root) if (root / "workshop.toml").is_file() else ()
    scope = frozenset(listed)
    for ext in listed:
        decl = installed_declaration(ext, within=scope)
        if decl is None:
            continue
        contributes_docs = (
            "docs" in decl.phases
            or any(q.startswith("docs.") for q in decl.queries)
            or any(
                any(rec.phase == "docs" for rec in t_add.steps)
                or any(q.startswith("docs.") for q in decl.target_queries.get(t, ()))
                for t, t_add in decl.targets.items()
                if t in scope
            )
        )
        if contributes_docs:
            ext_provider = extension_provider(ext, packages)
            if _provider_closure_touched(packages, ext_provider, changed):
                return False
    return True


def _package_contributes_to_site(pkg: Package) -> bool:
    """Whether changes inside *pkg* can alter the published documentation site."""
    from livery.workshop._composition import extension_set
    from livery.workshop._extensions import installed_declaration
    from livery.workshop._packages import WORKSPACE_TESTS, runtime_manifest_version
    from livery.workshop._phases import phase_steps

    if pkg.path == WORKSPACE_TESTS:
        return True
    if runtime_manifest_version(pkg):
        return True
    exts = extension_set(pkg)
    return any(
        phase_steps(phase_name, exts, installed_declaration)
        for phase_name in ("test", "docs", "deploy")
    )


def merge_docs_should_skip(
    root: Path,
    packages: tuple[Package, ...],
    paths: Iterable[str],
    *,
    before: str | Callable[[], str] = "",
) -> bool:
    """Whether the ``docs`` build and site publish can skip on a ``main`` push.

    Stricter than pull-request ``docs`` narrowing: skips only when neither
    the site's declared inputs, site theme overrides, package contracts or
    changelogs, root configuration, nor any package contributing API/task
    docs, generators, or coverage reports moved. Fails open (returns
    ``False``) on empty paths or unexplained roots.
    """
    changed = tuple(paths)
    if not changed:
        return False
    if isinstance(before, str):
        before_str = before

        def resolve_before() -> str:
            return before_str
    else:
        resolve_before = functools.cache(before)
    if not _docs_should_skip(root, packages, changed, resolve_before=resolve_before):
        return False
    if any(
        path.startswith("overrides/")
        or path.endswith(("/workshop.toml", "/CHANGELOG.md"))
        for path in changed
    ):
        return False
    scope = affected_from_paths(root, packages, changed, before=resolve_before)
    if scope is None or scope.examples:
        return False
    return not any(_package_contributes_to_site(pkg) for pkg in scope.packages)


def _item_owner_package(
    root: Path, packages: tuple[Package, ...], item: str
) -> Package | None:
    """Owning package (or workspace test suite) for recorded test *item*."""
    from livery.workshop._packages import WORKSPACE_TESTS, workspace_suite

    best: Package | None = None
    for pkg in packages:
        if item.startswith(pkg.path + "/") and (
            best is None or len(pkg.path) > len(best.path)
        ):
            best = pkg
    if best is not None:
        return best
    if item.startswith(WORKSPACE_TESTS + "/"):
        return workspace_suite(root)
    return None


def classify_pr_changes(
    root: Path,
    packages: tuple[Package, ...],
    paths: Iterable[str],
    *,
    before: str | Callable[[], str] = "",
    store: StateStore | None = None,
    fetch_reads: bool = False,
) -> PRNarrowing:
    """Derive PR CI narrowing directly from registered step inputs and item read-sets.

    1. ``skip_docs`` follows ``[ci.jobs.pull-request.docs.inputs]`` directly
       (skipping ``docs`` iff nothing the docs job or its providers read moved).
    2. Affected gated units come from `affected_from_paths`, every active
       workspace gated step's declared inputs, and base recorded test item
       read-sets (`livery.workshop._proved.affected_recorded_items`).
    3. ``no-check``: 0 affected gated units and 0 affected recorded items ->
       ``skip_check = True``.
    4. ``platform-neutral``: at least 1 affected unit/item and every affected
       unit is ``platform-independent = true`` (step) or ``platform-neutral =
       true`` (package) -> runs ``check`` on the first runner alone.
    5. ``full``: any unexplained root change, store read error, or
       non-platform-neutral unit/item -> runs the full configured matrix.
    """
    from livery.workshop import _proved
    from livery.workshop._extensions import extension_provider
    from livery.workshop._influence import Changes, select
    from livery.workshop._steps import BASE_EXTENSION, WORKSPACE
    from livery.workshop._triggers import all_check_legs

    changed = tuple(paths)
    if not changed:
        return PRNarrowing(
            "full",
            skip_check=False,
            skip_docs=False,
            single_runner=False,
            reason="no changed paths",
        )
    if isinstance(before, str):
        before_str = before

        def resolve_before() -> str:
            return before_str
    else:
        resolve_before = functools.cache(before)
    skip_docs = _docs_should_skip(
        root, packages, changed, resolve_before=resolve_before
    )

    scope = affected_from_paths(root, packages, changed, before=resolve_before)
    if scope is None:
        return PRNarrowing(
            "full",
            skip_check=False,
            skip_docs=skip_docs,
            single_runner=False,
            reason="root or unexplained change",
        )

    affected_units: list[tuple[str, bool, bool]] = []
    for package in scope.packages:
        affected_units.append((package.path, is_platform_neutral(package), True))
    for ex_path in scope.examples:
        ex_pkg = next((p for p in packages if p.path == ex_path), None)
        affected_units.append(
            (
                f"examples@{ex_path}",
                ex_pkg is not None and is_platform_neutral(ex_pkg),
                True,
            )
        )
    for raw_path in changed:
        norm_path = raw_path.strip().replace("\\", "/").lstrip("/")
        if norm_path in (
            "setup.sh",
            ".gitlab-ci.yml",
            ".github/workflows/ci.yml",
            ".gitea/workflows/ci.yml",
        ):
            affected_units.append((norm_path, False, True))
        elif norm_path == "workshop.toml" or norm_path.startswith(
            (".github/workflows/", ".gitea/workflows/")
        ):
            affected_units.append((norm_path, True, True))

    gated_steps = _active_gated_steps(root)
    steps_by_name = {record.name: record for record in gated_steps}
    plain_changes = Changes(root, changed, "")
    widen_changes: Changes | None = None

    for record in gated_steps:
        if record.scope != WORKSPACE or record.extensions:
            continue
        if record.inputs is None or record.inputs.always:
            affected_units.append(
                (
                    record.name,
                    record.platform_independent,
                    not record.platform_independent,
                )
            )
            continue
        provider = (
            extension_provider(record.extension, packages)
            if record.extension != BASE_EXTENSION
            else ""
        )
        if _provider_closure_touched(packages, provider, changed):
            affected_units.append(
                (
                    record.name,
                    record.platform_independent,
                    not record.platform_independent,
                )
            )
            continue
        if record.inputs.widen is not None:
            if widen_changes is None:
                widen_changes = Changes(root, changed, resolve_before())
            step_changes = widen_changes
        else:
            step_changes = plain_changes
        try:
            sel = select(
                record.inputs, step_changes, provider=provider, packages=packages
            )
        except Exception:
            return PRNarrowing(
                "full",
                skip_check=False,
                skip_docs=skip_docs,
                single_runner=False,
                reason=f"{record.name} input selection failed",
            )
        if sel.runs:
            affected_units.append(
                (
                    record.name,
                    record.platform_independent,
                    not record.platform_independent,
                )
            )

    # Whenever narrowing would skip checks or narrow to a single runner, also
    # verify no base recorded test item read any changed file (for example a
    # test reading docs/ethos.md). Fail open to full on any store read error.
    if not affected_units or all(neutral for _, neutral, _ in affected_units):
        has_contract = (root / "workshop.toml").is_file()
        legs = tuple(all_check_legs(root)) if has_contract else ()
        can_query_store = (
            store is not None
            or fetch_reads
            or (
                (root / ".git").exists()
                and git.call(root, "remote", "get-url", "origin").code == 0
            )
        )
        if can_query_store:
            try:
                before_ref = resolve_before()
            except git.GitError:
                before_ref = ""
            item_hits, item_why = _proved.affected_recorded_items(
                root,
                changed,
                before=before_ref,
                store=store,
                legs=legs,
                fetch_on_miss=fetch_reads,
            )
            if item_why:
                return PRNarrowing(
                    "full",
                    skip_check=False,
                    skip_docs=skip_docs,
                    single_runner=False,
                    reason=f"recorded item read-sets unavailable ({item_why})",
                )
            for step_name, items in item_hits.items():
                step_record = steps_by_name.get(step_name)
                step_neutral = (
                    step_record.platform_independent
                    if step_record is not None
                    else False
                )
                for item in items:
                    owner = _item_owner_package(root, packages, item)
                    neutral = step_neutral or (
                        owner is not None and is_platform_neutral(owner)
                    )
                    affected_units.append(
                        (f"{step_name}@{item}", neutral, not step_neutral)
                    )

    if not affected_units:
        return PRNarrowing(
            "no-check",
            skip_check=True,
            skip_docs=skip_docs,
            single_runner=False,
            reason=f"0 affected gated units ({len(changed)} path(s) changed)",
            skip_test=True,
        )
    skip_test = not any(needs_test for _, _, needs_test in affected_units)
    if all(neutral for _, neutral, _ in affected_units):
        labels = ", ".join(dict.fromkeys(label for label, _, _ in affected_units))
        return PRNarrowing(
            "platform-neutral",
            skip_check=False,
            skip_docs=skip_docs,
            single_runner=True,
            reason=f"platform-neutral unit(s) only: {labels}",
            skip_test=skip_test,
        )
    return PRNarrowing(
        "full",
        skip_check=False,
        skip_docs=skip_docs,
        single_runner=False,
        skip_test=skip_test,
    )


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


@dataclass(frozen=True)
class Scope:
    """What a change reaches: the packages, and the tests that stand for some.

    Attributes:
        packages: The packages to gate, in discovery order, the
            workspace's own tests unit last when its files changed.
        tests: Per package, the test files that stand for its suite;
            the walk names none until a better narrowing exists, so
            every package runs its suite whole.
        examples: The package paths whose changed files are examples
            and nothing else: their examples run and no suite. A
            package reached through its source runs both.
    """

    packages: tuple[Package, ...]
    tests: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    examples: tuple[str, ...] = ()


def docs_page(packages: tuple[Package, ...], path: str) -> Package | None:
    """The package whose authored docs page *path* is, or None for any other path."""
    if not path.endswith(".md") or "/_generated/" in path:
        return None
    for package in packages:
        if path.startswith(package.path + "/docs/"):
            return package
    return None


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
    """
    from livery.workshop._categories import EXAMPLE, TEST, category_of
    from livery.workshop._packages import WORKSPACE_TESTS, workspace_suite

    paths = tuple(paths)
    if not isinstance(before, str):
        before = functools.cache(before)
    seeds: set[str] = set()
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
                break
        else:
            if (
                is_prose(path)
                or (is_site(path) and not path.endswith(".py"))
                or reaches_no_package(path)
            ):
                continue
            outside.append(path)
    if outside:
        attributed = _attribute(root, packages, outside, before=before)
        if attributed is None:
            return None
        seeds |= attributed
    if inside:
        widened = _reached(root, packages, paths, before=before)
        if widened is None:
            return None
        seeds |= widened
    reached = {package.path for package in dependents_closure(packages, seeds)}
    alone = tuple(
        sorted(path for path in examples if path not in reached and path not in suites)
    )
    members = tuple(
        package
        for package in packages
        if package.path in reached or package.path in suites or package.path in alone
    )
    if not tests_changed:
        return Scope(members, {}, alone)
    unit = workspace_suite(root)
    if unit is None:
        print(f"  {WORKSPACE_TESTS}/: changed and gone; everything runs")
        return None
    return Scope((*members, unit), {}, alone)


def _attribute(
    root: Path,
    packages: tuple[Package, ...],
    paths: list[str],
    *,
    before: str | Callable[[], str],
) -> set[str] | None:
    """The packages the changes to *paths*, all outside every package, are about.

    None means everything, and the first path that forces it is
    named: without *before* there is nothing to compare with, and a
    change the package set does not explain configures every gate.
    """
    from livery.workshop._queries import WORKSPACE_LOCKS, WorkspaceLock, answer

    point = before if isinstance(before, str) else before()
    if root is None or not point:
        print(f"  {paths[0]}: outside the packages; everything runs")
        return None
    ext_locks: dict[str, WorkspaceLock] = {}
    if (root / "workshop.toml").is_file():
        try:
            ext_locks = {h.lock_file: h for h in answer(root, WORKSPACE_LOCKS)}
        except Exception:
            ext_locks = {}
    delta = package_delta(root, point, packages)
    seeds = {package.path for package in delta.added}
    for path in paths:
        if delta.holds(path):
            continue  # a removed package's own files: nothing depends on it now
        try:
            old = git.file_at(root, point, path)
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
    return seeds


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
                if edge.path in chosen and edge.path not in placed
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
