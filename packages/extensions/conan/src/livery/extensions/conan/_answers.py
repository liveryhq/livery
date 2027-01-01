"""The conan extension's answers about a package, from its recipe."""

from __future__ import annotations

import ast
import hashlib
import json
import re
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from livery.extensions.conan import _package
from livery.workshop_sdk import PackageInfo, answer, read_file


def current_version(package: PackageInfo) -> str:
    """The version the recipe's ``version`` attribute declares.

    A consumer's recipe, one that names no reference, declares no
    version: it answers empty, which leaves the version to the set's
    other answers.
    """
    if not _package.names_a_reference(package):
        return ""
    return _package.current_version(package)


def version_files(package: PackageInfo) -> tuple[Path, ...] | tuple[str, ...]:
    """The recipe, ``conanfile.py``, the one file the version lives in.

    Empty for a consumer's recipe, one that names no reference, except
    when ``rust`` is also in the extension set (where floors in
    ``conanfile.py`` are stamped alongside ``Cargo.toml``).
    """
    pkg_dir = _package._pkg_dir(package)
    recipe = pkg_dir / _package.RECIPE_FILE
    if not _package.names_a_reference(package):
        if "rust" in _package._pkg_extensions(package) and recipe.is_file():
            return (recipe,)
        return ()
    return tuple(_package.stamp_version(package).homes())


def requirements(package: PackageInfo) -> Mapping[str, str]:
    """The conan references the recipe requires, each name to its version range."""
    return _package.declared_requirements(package)


def manifest_edges(package: PackageInfo) -> tuple[dict[str, str], ...]:
    """Sibling edges extracted from *package*'s ``conanfile.py``."""
    return _package.manifest_edges(package)


def requirement_writers(
    package: Any,
) -> tuple[Callable[[Any, Any, str], list[str] | None], ...]:
    """The recipe's writer of a requirement on a sibling that is a conan package."""
    del package
    return (_package.declare_requirement,)


#: The ecosystem a conan package is released to, as the ``distributions``
#: query names it.
ECOSYSTEM = "conan"


def distributions(package: PackageInfo) -> tuple[tuple[str, str], ...]:
    """The conan package the recipe releases, as its ecosystem and its name.

    A recipe that declares both ``name`` and ``version`` names a
    reference and releases the package; a consumer's recipe,
    requirements alone, releases nothing, so it answers empty.
    """
    if not _package.names_a_reference(package):
        return ()
    return ((ECOSYSTEM, package.name),)


def registry(package: PackageInfo) -> _package.ConanRegistry | None:
    """The conan target the recipe's package goes to, as a probe of its versions.

    The target is the one the registry ladder resolves for conan in the
    package's workspace: a conan remote, a folder, or the forge's
    releases. A consumer's recipe releases nothing, so it answers None.
    """
    if not _package.names_a_reference(package):
        return None
    ws_root = _package._pkg_root(package)
    targets: list[Mapping[str, Any]] = answer(f"workshop.registries:{ECOSYSTEM}")
    return _package.ConanRegistry(
        _package.ConanTarget.from_table(targets[0]),
        root=ws_root,
    )


def package_type_option(directory: Path) -> str | None:
    """Read the ``package-type`` birth option back from ``conanfile.py``."""
    recipe = directory / "conanfile.py"
    if not recipe.is_file():
        return None
    match = re.search(
        r"""^\s*package_type\s*=\s*["']([^"']+)["']""",
        recipe.read_text("utf-8"),
        flags=re.MULTILINE,
    )
    return match.group(1) if match else None


def digest_conan_lock_piece(root: Path, path: str, piece: str, content: bytes) -> str:
    """Digest one package's resolved closure inside ``conan.lock``."""
    del root, path
    try:
        data = json.loads(content.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return hashlib.sha256(content).hexdigest()
    if not isinstance(data, Mapping):
        return hashlib.sha256(content).hexdigest()

    def _canonical(payload: Any) -> str:
        return hashlib.sha256(
            json.dumps(
                payload, sort_keys=True, separators=(",", ":"), default=str
            ).encode("utf-8")
        ).hexdigest()

    graph_lock = data.get("graph_lock")
    if isinstance(graph_lock, Mapping) and isinstance(graph_lock.get("nodes"), Mapping):
        nodes = graph_lock["nodes"]
        prefix = f"{piece}/"
        seeds = [
            str(nid)
            for nid, node in nodes.items()
            if isinstance(node, Mapping)
            and (
                str(node.get("ref", "")).startswith(prefix)
                or str(node.get("ref", "")) == piece
                or str(node.get("path", "")) == piece
            )
        ]
        if not seeds:
            return hashlib.sha256(f"ABSENT:conan.lock:{piece}".encode()).hexdigest()
        visited: set[str] = set()
        stack = list(seeds)
        closure: dict[str, Any] = {}
        while stack:
            nid = stack.pop()
            if nid in visited or nid not in nodes:
                continue
            visited.add(nid)
            node = nodes[nid]
            if not isinstance(node, Mapping):
                continue
            entry = dict(node)
            if entry.get("path") and isinstance(entry.get("ref"), str):
                ref_name, sep, rest = entry["ref"].partition("/")
                if sep and "#" in rest:
                    entry["ref"] = f"{ref_name}/#{rest.partition('#')[2]}"
                elif sep:
                    entry["ref"] = ref_name
            closure[nid] = entry
            for edge_key in ("requires", "build_requires"):
                for dep_id in node.get(edge_key) or ():
                    stack.append(str(dep_id))
        return _canonical({"nodes": closure})

    prefix = f"{piece}/"
    matched_lists: dict[str, list[Any]] = {}
    for list_key in ("requires", "build_requires", "python_requires"):
        raw = data.get(list_key)
        if isinstance(raw, list):
            hits = [
                item
                for item in raw
                if isinstance(item, str) and (item == piece or item.startswith(prefix))
            ]
            if hits:
                matched_lists[list_key] = sorted(hits)
    if matched_lists:
        return _canonical(matched_lists)
    if piece in data:
        return _canonical({"piece": piece, "value": data[piece]})
    return hashlib.sha256(f"ABSENT:conan.lock:{piece}".encode()).hexdigest()


def _strip_conan_ref_version(raw: str) -> str:
    """Reduce ``pkg/1.2.3@user/channel`` or ``pkg/[>=1]`` to its bare name."""
    head = raw.strip()
    if "/" in head:
        return head.split("/", 1)[0].strip()
    return head


def digest_conanfile_piece(root: Path, path: str, piece: str, content: bytes) -> str:
    """Digest ``conanfile.py``, stripping version stamps for ``"interface"``."""
    del root, path
    if piece != "interface":
        return hashlib.sha256(content).hexdigest()
    try:
        tree = ast.parse(content.decode("utf-8"))
    except (UnicodeDecodeError, SyntaxError):
        return hashlib.sha256(content).hexdigest()

    def _normalize_req_node(node: ast.expr) -> ast.expr:
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return ast.Constant(value=_strip_conan_ref_version(node.value))
        if isinstance(node, (ast.List, ast.Tuple)):
            node.elts = [_normalize_req_node(elt) for elt in node.elts]
        return node

    class _StripVersions(ast.NodeTransformer):
        def visit_Assign(self, node: ast.Assign) -> ast.AST:
            self.generic_visit(node)
            names = {
                target.id for target in node.targets if isinstance(target, ast.Name)
            }
            if (
                "version" in names
                and isinstance(node.value, ast.Constant)
                and isinstance(node.value.value, str)
            ):
                node.value = ast.Constant(value="")
            if "requires" in names:
                node.value = _normalize_req_node(node.value)
            return node

        def visit_Call(self, node: ast.Call) -> ast.AST:
            self.generic_visit(node)
            if (
                isinstance(node.func, ast.Attribute)
                and node.func.attr in ("requires", "tool_requires", "test_requires")
                and node.args
            ):
                node.args[0] = _normalize_req_node(node.args[0])
            return node

    cleaned = _StripVersions().visit(tree)
    dumped = ast.dump(cleaned, include_attributes=False)
    return hashlib.sha256(dumped.encode("utf-8")).hexdigest()


def package_detect(root: Path) -> Callable[[Path], bool]:
    """Answer ``package.detect`` for directories carrying ``conanfile.py``."""

    def _pred(directory: Path) -> bool:
        if (directory / _package.RECIPE_FILE).is_file():
            return True
        rel = directory.resolve().relative_to(root.resolve()).as_posix()
        return read_file(f"{rel}/{_package.RECIPE_FILE}") is not None

    return _pred


def package_identity(package: PackageInfo) -> dict[str, Any] | None:
    """Answer ``package.identity`` for publishing Conan recipes only."""
    return _package.recipe_identity(package)


def piece_digesters(
    root: Path,
) -> Mapping[str, Callable[[Path, str, str, bytes], str]]:
    """Answer ``graph.piece-digesters`` for ``conan.lock`` and ``conanfile.py``."""
    del root
    return {
        "conan.lock": digest_conan_lock_piece,
        "conanfile.py": digest_conanfile_piece,
    }
