"""Content-addressed source digests for mounted pages carrying API directives.

Answered to the docs extension's ``docs.page-digests`` query so
incremental site builds invalidate only the pages whose rendered output
could change:

1. Raw bytes of the target module(s) plus any same-package modules whose
   symbols they transitively re-export (preserving ``show_source = True``
   source blocks and line numbers for ``::: pkg`` pages).
2. Canonical AST public-API-surface hash across transitive workspace
   ``package.depends`` (including declared ``[phases.docs.mkdocstrings]
   paths``), capturing everything Griffe renders for cross-package
   references and subclasses while ignoring private symbols and
   function/method statement bodies.
"""

from __future__ import annotations

import ast
import hashlib
import re
from collections.abc import Callable, Iterator, Sequence
from pathlib import Path
from typing import cast

from livery.extensions.mkdocstrings._pages import declared_paths
from livery.workshop import (
    PART_SOURCE,
    Package,
    build_repository_graph,
    digest_piece,
    node_id,
    workspace_piece_digesters,
)

_DIRECTIVE = re.compile(r"(?m)^\s*:::\s+(\S+)")

_ModuleEntry = tuple[Path, bool]
_ModuleIndex = dict[str, tuple[_ModuleEntry, ...]]


def _extra_paths(package: Package) -> tuple[Path, ...]:
    """Existing directories declared under ``[phases.docs.mkdocstrings] paths``."""
    paths = [package.directory / rel for rel in declared_paths(package)]
    return tuple(path for path in paths if path.is_dir())


def _package_roots(package: Package) -> tuple[Path, ...]:
    """Search roots for *package*: ``src/`` (if present) plus declared extra paths."""
    src = package.directory / "src"
    roots: list[Path] = [src] if src.is_dir() else []
    roots.extend(_extra_paths(package))
    return tuple(roots)


def _iter_python_files(directories: Sequence[Path]) -> list[tuple[Path, Path]]:
    """Every ``.py`` and ``.pyi`` file under *directories*, in deterministic order."""
    found: list[tuple[Path, Path]] = []
    for base in sorted(set(directories), key=lambda p: p.as_posix()):
        for path in sorted(
            (p for p in base.rglob("*") if p.is_file()),
            key=lambda p: p.as_posix(),
        ):
            if "__pycache__" in path.parts or path.suffix not in (".py", ".pyi"):
                continue
            found.append((base, path))
    return found


def _module_index(directories: Sequence[Path]) -> _ModuleIndex:
    """Map dotted module names under *directories* to ``(path, is_package)`` tuples."""
    grouped: dict[str, list[_ModuleEntry]] = {}
    for base, path in _iter_python_files(directories):
        parts = path.relative_to(base).with_suffix("").parts
        is_pkg = parts[-1] == "__init__"
        dotted = ".".join(parts[:-1]) if is_pkg else ".".join(parts)
        if dotted:
            grouped.setdefault(dotted, []).append((path, is_pkg))
    return {
        name: tuple(sorted(entries, key=lambda item: item[0].as_posix()))
        for name, entries in grouped.items()
    }


def _resolve_target_module(target: str, index: _ModuleIndex) -> str | None:
    """Longest dotted prefix of *target* present in *index*, or ``None``."""
    parts = target.split(".")
    for end in range(len(parts), 0, -1):
        candidate = ".".join(parts[:end])
        if candidate in index:
            return candidate
    return None


def _iter_compound_stmts(stmts: Sequence[ast.stmt]) -> Iterator[ast.stmt]:
    """Yield statements in *stmts*, descending into ``if``/``try``/``with`` blocks."""
    for stmt in stmts:
        if isinstance(stmt, ast.If):
            yield from _iter_compound_stmts(stmt.body)
            yield from _iter_compound_stmts(stmt.orelse)
        elif isinstance(stmt, (ast.Try, ast.TryStar)):
            yield from _iter_compound_stmts(stmt.body)
            for handler in stmt.handlers:
                yield from _iter_compound_stmts(handler.body)
            yield from _iter_compound_stmts(stmt.orelse)
            yield from _iter_compound_stmts(stmt.finalbody)
        elif isinstance(stmt, ast.With):
            yield from _iter_compound_stmts(stmt.body)
        else:
            yield stmt


def _string_sequence(expr: ast.expr | None) -> list[str] | None:
    """Extract literal string elements from a list/tuple AST expression, or ``None``."""
    if not isinstance(expr, (ast.List, ast.Tuple)):
        return None
    items: list[str] = []
    for elt in expr.elts:
        if not (isinstance(elt, ast.Constant) and isinstance(elt.value, str)):
            return None
        items.append(elt.value)
    return items


def _static_all(tree: ast.Module) -> frozenset[str] | None:
    """Static ``__all__`` names, or ``None`` when dynamic or absent."""
    names: list[str] = []
    found = False
    for stmt in _iter_compound_stmts(tree.body):
        if (
            isinstance(stmt, ast.Assign)
            and any(isinstance(t, ast.Name) and t.id == "__all__" for t in stmt.targets)
        ) or (
            isinstance(stmt, ast.AnnAssign)
            and isinstance(stmt.target, ast.Name)
            and stmt.target.id == "__all__"
            and stmt.value is not None
        ):
            parsed = _string_sequence(stmt.value)
            if parsed is None:
                return None
            names = parsed
            found = True
        elif (
            isinstance(stmt, ast.AugAssign)
            and isinstance(stmt.target, ast.Name)
            and stmt.target.id == "__all__"
        ):
            parsed = _string_sequence(stmt.value)
            if parsed is None:
                return None
            names.extend(parsed)
            found = True
        elif (
            isinstance(stmt, ast.Expr)
            and isinstance(stmt.value, ast.Call)
            and isinstance(stmt.value.func, ast.Attribute)
            and isinstance(stmt.value.func.value, ast.Name)
            and stmt.value.func.value.id == "__all__"
        ):
            attr = stmt.value.func.attr
            if attr == "extend" and len(stmt.value.args) == 1:
                parsed = _string_sequence(stmt.value.args[0])
                if parsed is None:
                    return None
                names.extend(parsed)
                found = True
            elif (
                attr == "append"
                and len(stmt.value.args) == 1
                and isinstance(stmt.value.args[0], ast.Constant)
                and isinstance(stmt.value.args[0].value, str)
            ):
                names.append(stmt.value.args[0].value)
                found = True
            else:
                return None
    return frozenset(names) if found else None


def _reexported_modules(
    source_bytes: bytes,
    mod_name: str,
    is_pkg: bool,
    index: _ModuleIndex,
) -> list[str]:
    """Same-index modules whose symbols *mod_name* re-exports publicly."""
    try:
        tree = ast.parse(source_bytes)
    except (SyntaxError, ValueError):
        return []
    explicit_all = _static_all(tree)

    def _exposed(bound: str) -> bool:
        if explicit_all is not None:
            return bound in explicit_all
        return not bound.startswith("_")

    pkg_parts = mod_name.split(".") if is_pkg else mod_name.split(".")[:-1]
    found: list[str] = []
    for stmt in _iter_compound_stmts(tree.body):
        if isinstance(stmt, ast.Import):
            for alias in stmt.names:
                bound = alias.asname or alias.name.split(".")[0]
                if _exposed(bound) and alias.name in index:
                    found.append(alias.name)
        elif isinstance(stmt, ast.ImportFrom):
            if stmt.level > 0:
                up = stmt.level - 1
                if up > len(pkg_parts):
                    continue
                base_parts = list(pkg_parts[: len(pkg_parts) - up])
                if stmt.module:
                    base_parts.extend(stmt.module.split("."))
                base_mod = ".".join(base_parts)
            else:
                base_mod = stmt.module or ""
            for alias in stmt.names:
                if alias.name == "*":
                    if base_mod in index:
                        found.append(base_mod)
                    continue
                bound = alias.asname or alias.name
                if not _exposed(bound):
                    continue
                sub = f"{base_mod}.{alias.name}" if base_mod else alias.name
                if sub in index:
                    found.append(sub)
                elif base_mod in index:
                    found.append(base_mod)
    return found


def _collect_reexported_files(
    targets: Sequence[str],
    own_index: _ModuleIndex,
    dep_indices: Sequence[_ModuleIndex],
    read_bytes: Callable[[Path], bytes],
) -> list[Path] | None:
    """Resolve *targets* and transitively follow same-package re-exports."""
    collected: list[Path] = []
    for target in targets:
        active_index: _ModuleIndex | None = None
        start_mod = _resolve_target_module(target, own_index)
        if start_mod is not None:
            active_index = own_index
        else:
            for dep_index in dep_indices:
                start_mod = _resolve_target_module(target, dep_index)
                if start_mod is not None:
                    active_index = dep_index
                    break
        if start_mod is None or active_index is None:
            return None
        visited: set[str] = {start_mod}
        stack: list[str] = [start_mod]
        while stack:
            current = stack.pop()
            for path, is_pkg in active_index[current]:
                collected.append(path)
                for nxt in _reexported_modules(
                    read_bytes(path), current, is_pkg, active_index
                ):
                    if nxt not in visited:
                        visited.add(nxt)
                        stack.append(nxt)
    return sorted(set(collected), key=lambda p: p.as_posix())


def _leading_docstring(body: Sequence[ast.stmt]) -> str:
    """Return raw leading docstring literal of *body*, or empty string."""
    if (
        body
        and isinstance(body[0], ast.Expr)
        and isinstance(body[0].value, ast.Constant)
        and isinstance(body[0].value.value, str)
    ):
        return body[0].value.value
    return ""


def _trailing_docstring(stmts: Sequence[ast.stmt], index: int) -> str:
    """Return trailing attribute docstring literal immediately after *stmts[index]*."""
    if index + 1 < len(stmts):
        nxt = stmts[index + 1]
        if (
            isinstance(nxt, ast.Expr)
            and isinstance(nxt.value, ast.Constant)
            and isinstance(nxt.value.value, str)
        ):
            return nxt.value.value
    return ""


def _dump(node: ast.AST | None) -> str:
    """Location-independent AST dump for *node*."""
    return ast.dump(node, include_attributes=False) if node is not None else ""


def _assigned_names(target: ast.expr) -> list[str]:
    """Simple variable names bound by *target* (supports tuple/list unpacking)."""
    if isinstance(target, ast.Name):
        return [target.id]
    if isinstance(target, (ast.Tuple, ast.List)):
        names: list[str] = []
        for elt in target.elts:
            names.extend(_assigned_names(elt))
        return names
    return []


def _function_surface(node: ast.FunctionDef | ast.AsyncFunctionDef) -> str:
    """Canonical public signature + docstring representation for a function/method."""
    kind = "ASYNC_DEF" if isinstance(node, ast.AsyncFunctionDef) else "DEF"
    decs = ",".join(_dump(d) for d in node.decorator_list)
    raw_tparams = cast("Sequence[ast.AST]", getattr(node, "type_params", ()))
    tparams = ",".join(_dump(tp) for tp in raw_tparams)
    args = _dump(node.args)
    ret = _dump(node.returns)
    doc = _leading_docstring(node.body)
    return (
        f"{kind}:{node.name}:DEC=[{decs}]:TP=[{tparams}]:"
        f"ARGS={args}:RET={ret}:DOC={doc!r}"
    )


def _collect_init_self_attrs(stmts: Sequence[ast.stmt], out: list[str]) -> None:
    """Collect public ``self.<attr>`` assignments/annotations/docs in ``__init__``."""
    for idx, stmt in enumerate(stmts):
        if isinstance(stmt, ast.If):
            _collect_init_self_attrs(stmt.body, out)
            _collect_init_self_attrs(stmt.orelse, out)
        elif isinstance(stmt, (ast.Try, ast.TryStar)):
            _collect_init_self_attrs(stmt.body, out)
            for handler in stmt.handlers:
                _collect_init_self_attrs(handler.body, out)
            _collect_init_self_attrs(stmt.orelse, out)
            _collect_init_self_attrs(stmt.finalbody, out)
        elif isinstance(stmt, ast.With):
            _collect_init_self_attrs(stmt.body, out)
        elif (
            isinstance(stmt, ast.AnnAssign)
            and isinstance(stmt.target, ast.Attribute)
            and isinstance(stmt.target.value, ast.Name)
            and stmt.target.value.id == "self"
            and not stmt.target.attr.startswith("_")
        ):
            doc = _trailing_docstring(stmts, idx)
            out.append(
                f"SELF_ANN:{stmt.target.attr}:{_dump(stmt.annotation)}:"
                f"{_dump(stmt.value)}:{doc!r}"
            )
        elif isinstance(stmt, ast.Assign):
            attrs = [
                target.attr
                for target in stmt.targets
                if isinstance(target, ast.Attribute)
                and isinstance(target.value, ast.Name)
                and target.value.id == "self"
                and not target.attr.startswith("_")
            ]
            if attrs:
                doc = _trailing_docstring(stmts, idx)
                out.append(f"SELF_ASSIGN:{','.join(attrs)}:{_dump(stmt.value)}:{doc!r}")


def _class_surface(node: ast.ClassDef) -> str:
    """Canonical public API surface for a class (including ``__init__``)."""
    decs = ",".join(_dump(d) for d in node.decorator_list)
    raw_tparams = cast("Sequence[ast.AST]", getattr(node, "type_params", ()))
    tparams = ",".join(_dump(tp) for tp in raw_tparams)
    bases = ",".join(_dump(b) for b in node.bases)
    kws = ",".join(_dump(k) for k in node.keywords)
    doc = _leading_docstring(node.body)
    members: list[str] = []
    _collect_scope_surface(
        node.body,
        members,
        is_public=lambda name: not name.startswith("_"),
        is_class=True,
    )
    body_repr = "\n".join(members)
    return (
        f"CLASS:{node.name}:DEC=[{decs}]:TP=[{tparams}]:"
        f"BASES=[{bases}]:KW=[{kws}]:DOC={doc!r}\n{body_repr}\nENDCLASS:{node.name}"
    )


def _collect_scope_surface(
    stmts: Sequence[ast.stmt],
    out: list[str],
    *,
    is_public: Callable[[str], bool],
    is_class: bool,
) -> None:
    """Collect public definitions, attributes, and re-exports in source order."""
    for idx, stmt in enumerate(stmts):
        if isinstance(stmt, ast.If):
            _collect_scope_surface(
                stmt.body, out, is_public=is_public, is_class=is_class
            )
            _collect_scope_surface(
                stmt.orelse, out, is_public=is_public, is_class=is_class
            )
        elif isinstance(stmt, (ast.Try, ast.TryStar)):
            _collect_scope_surface(
                stmt.body, out, is_public=is_public, is_class=is_class
            )
            for handler in stmt.handlers:
                _collect_scope_surface(
                    handler.body, out, is_public=is_public, is_class=is_class
                )
            _collect_scope_surface(
                stmt.orelse, out, is_public=is_public, is_class=is_class
            )
            _collect_scope_surface(
                stmt.finalbody, out, is_public=is_public, is_class=is_class
            )
        elif isinstance(stmt, ast.With):
            _collect_scope_surface(
                stmt.body, out, is_public=is_public, is_class=is_class
            )
        elif isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if is_class and stmt.name == "__init__":
                out.append(_function_surface(stmt))
                _collect_init_self_attrs(stmt.body, out)
            elif is_public(stmt.name):
                out.append(_function_surface(stmt))
        elif isinstance(stmt, ast.ClassDef):
            if is_public(stmt.name):
                out.append(_class_surface(stmt))
        elif type(stmt).__name__ == "TypeAlias":
            alias_name = cast("ast.Name", getattr(stmt, "name"))  # noqa: B009
            if is_public(alias_name.id):
                doc = _trailing_docstring(stmts, idx)
                out.append(f"TYPEALIAS:{_dump(stmt)}:{doc!r}")
        elif not is_class and isinstance(stmt, ast.Import):
            for alias in stmt.names:
                bound = alias.asname or alias.name.split(".")[0]
                if is_public(bound):
                    out.append(f"IMP:{alias.name}:{alias.asname or ''}")
        elif not is_class and isinstance(stmt, ast.ImportFrom):
            for alias in stmt.names:
                bound = alias.asname or alias.name
                if alias.name == "*" or is_public(bound):
                    out.append(
                        f"FROM:{stmt.level}:{stmt.module or ''}:{alias.name}:"
                        f"{alias.asname or ''}"
                    )
        elif isinstance(stmt, ast.AnnAssign):
            if isinstance(stmt.target, ast.Name):
                if not is_class and stmt.target.id == "__all__":
                    out.append(f"ALL:{_dump(stmt)}")
                elif is_public(stmt.target.id):
                    doc = _trailing_docstring(stmts, idx)
                    out.append(
                        f"ANN:{stmt.target.id}:{_dump(stmt.annotation)}:"
                        f"{_dump(stmt.value)}:{doc!r}"
                    )
        elif isinstance(stmt, ast.Assign):
            names = [n for target in stmt.targets for n in _assigned_names(target)]
            if not is_class and "__all__" in names:
                out.append(f"ALL:{_dump(stmt)}")
            else:
                pub = [n for n in names if is_public(n)]
                if pub:
                    doc = _trailing_docstring(stmts, idx)
                    out.append(f"ASSIGN:{','.join(pub)}:{_dump(stmt.value)}:{doc!r}")
        elif (
            not is_class
            and isinstance(stmt, ast.AugAssign)
            and isinstance(stmt.target, ast.Name)
            and stmt.target.id == "__all__"
        ) or (
            not is_class
            and isinstance(stmt, ast.Expr)
            and isinstance(stmt.value, ast.Call)
            and isinstance(stmt.value.func, ast.Attribute)
            and isinstance(stmt.value.func.value, ast.Name)
            and stmt.value.func.value.id == "__all__"
        ):
            out.append(f"ALL:{_dump(stmt)}")


def ast_public_surface(
    source_bytes: bytes, *, extra_public: frozenset[str] = frozenset()
) -> bytes:
    """Canonical AST public-API surface bytes for a Python source file.

    Falls back to raw bytes only when *source_bytes* fails ``ast.parse``.
    """
    try:
        tree = ast.parse(source_bytes)
    except (SyntaxError, ValueError):
        return b"RAW\0" + source_bytes
    explicit_all = _static_all(tree)

    def _is_public(name: str) -> bool:
        if name in extra_public:
            return True
        if explicit_all is not None and name in explicit_all:
            return True
        return not name.startswith("_")

    out: list[str] = [f"MODDOC:{_leading_docstring(tree.body)!r}"]
    _collect_scope_surface(tree.body, out, is_public=_is_public, is_class=False)
    return ("AST\0" + "\n".join(out)).encode("utf-8")


def _aliased_private_exports(files: Sequence[tuple[Path, Path]]) -> frozenset[str]:
    """Private names re-exported under public aliases within one dependency package."""
    aliased: set[str] = set()
    for _base, path in files:
        try:
            tree = ast.parse(path.read_bytes())
        except (SyntaxError, ValueError):
            continue
        for stmt in _iter_compound_stmts(tree.body):
            if isinstance(stmt, ast.ImportFrom):
                for alias in stmt.names:
                    if (
                        alias.name.startswith("_")
                        and alias.asname is not None
                        and not alias.asname.startswith("_")
                    ):
                        aliased.add(alias.name)
    return frozenset(aliased)


def _package_surface_digest(
    package: Package,
    *,
    root: Path | None = None,
    digesters: object = None,
    read_bytes: Callable[[Path], bytes] | None = None,
) -> str:
    """Deterministic SHA-256 of the AST public-API surface of *package*."""
    from collections.abc import Mapping

    files = _iter_python_files(_package_roots(package))
    extra_public = _aliased_private_exports(files)
    use_piece = (
        not extra_public
        and root is not None
        and isinstance(digesters, Mapping)
        and ".py" in digesters
    )
    digest = hashlib.sha256()
    for base, path in files:
        content = read_bytes(path) if read_bytes is not None else path.read_bytes()
        rel = path.relative_to(base).as_posix()
        digest.update(rel.encode("utf-8") + b"\0")
        if use_piece and root is not None and isinstance(digesters, Mapping):
            repo_rel = (
                path.relative_to(root).as_posix() if path.is_relative_to(root) else rel
            )
            digest.update(
                digest_piece(
                    root,
                    repo_rel,
                    "interface:docs",
                    content=content,
                    digesters=digesters,
                ).encode("ascii")
            )
        else:
            digest.update(ast_public_surface(content, extra_public=extra_public))
        digest.update(b"\n")
    return digest.hexdigest()


def _tree_raw_digest(directories: Sequence[Path]) -> str:
    """Deterministic raw-bytes SHA-256 of every ``.py``/``.pyi`` under *directories*."""
    digest = hashlib.sha256()
    for base, path in _iter_python_files(directories):
        digest.update(path.relative_to(base).as_posix().encode("utf-8") + b"\0")
        digest.update(path.read_bytes())
        digest.update(b"\n")
    return digest.hexdigest()


def build_digester(
    root: Path, packages: Sequence[Package]
) -> Callable[[Package, str], str]:
    """Build a per-page source digester for *packages* under *root*."""
    file_bytes_cache: dict[Path, bytes] = {}
    index_cache: dict[str, _ModuleIndex] = {}
    surface_cache: dict[str, str] = {}
    deps_cache: dict[str, tuple[Package, ...]] = {}
    deps_digest_cache: dict[str, str] = {}
    fallback_raw_cache: dict[str, str] = {}

    def _read_bytes(path: Path) -> bytes:
        cached = file_bytes_cache.get(path)
        if cached is None:
            cached = path.read_bytes()
            file_bytes_cache[path] = cached
        return cached

    def _index_for(package: Package) -> _ModuleIndex:
        cached = index_cache.get(package.path)
        if cached is None:
            cached = _module_index(_package_roots(package))
            index_cache[package.path] = cached
        return cached

    def _surface_for(package: Package) -> str:
        cached = surface_cache.get(package.path)
        if cached is None:
            cached = _package_surface_digest(
                package, root=root, digesters=digesters, read_bytes=_read_bytes
            )
            surface_cache[package.path] = cached
        return cached

    digesters = workspace_piece_digesters(root)
    graph = build_repository_graph(
        root, tuple(packages), manifest_edges={}, harness_map={}
    )
    by_path = {pkg.path: pkg for pkg in packages}

    def _deps_for(package: Package) -> tuple[Package, ...]:
        cached = deps_cache.get(package.path)
        if cached is None:
            reached = graph.reach(node_id(package.path, PART_SOURCE), purpose="build")
            dep_owners = {
                owner
                for nid in reached
                for owner, _sep, part in (nid.rpartition(":"),)
                if part == PART_SOURCE and owner != package.path and owner in by_path
            }
            cached = tuple(pkg for pkg in packages if pkg.path in dep_owners)
            deps_cache[package.path] = cached
        return cached

    def _deps_surface_digest(package: Package) -> str:
        cached = deps_digest_cache.get(package.path)
        if cached is None:
            digest = hashlib.sha256()
            for dep in _deps_for(package):
                digest.update(dep.path.encode("utf-8") + b"\0")
                digest.update(_surface_for(dep).encode("ascii") + b"\n")
            cached = digest.hexdigest()
            deps_digest_cache[package.path] = cached
        return cached

    def _fallback_raw_digest(package: Package) -> str:
        cached = fallback_raw_cache.get(package.path)
        if cached is None:
            cached = _tree_raw_digest(_package_roots(package))
            fallback_raw_cache[package.path] = cached
        return cached

    def _page_digest(package: Package, text: str) -> str:
        targets = _DIRECTIVE.findall(text)
        if not targets:
            return ""
        own_index = _index_for(package)
        dep_indices = tuple(_index_for(dep) for dep in _deps_for(package))
        raw_files = _collect_reexported_files(
            targets, own_index, dep_indices, _read_bytes
        )
        digest = hashlib.sha256()
        digest.update(b"DEPS:" + _deps_surface_digest(package).encode("ascii") + b"\n")
        if raw_files is None:
            digest.update(
                b"FALLBACK:" + _fallback_raw_digest(package).encode("ascii") + b"\n"
            )
        else:
            for path in raw_files:
                label = (
                    path.relative_to(root).as_posix()
                    if path.is_relative_to(root)
                    else path.as_posix()
                )
                digest.update(label.encode("utf-8") + b"\0")
                digest.update(_read_bytes(path))
                digest.update(b"\n")
        return digest.hexdigest()

    return _page_digest


def digester(
    root: Path,
) -> Callable[[Path, Sequence[Package]], Callable[[Package, str], str]]:
    """Answer ``docs.page-digests`` with the per-page source digester factory."""
    del root
    return build_digester
