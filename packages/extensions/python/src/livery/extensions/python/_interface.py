"""Python AST public-API-surface digester for ``.py`` and ``.pyi`` interface pieces.

Captures ``__all__``, public definitions, decorators, type parameters,
signatures, annotations, defaults, class bases, public class/instance
attributes (``self.<public>`` in ``__init__``), PEP 695 ``type`` aliases, and
public re-exports (including ``if TYPE_CHECKING:`` blocks used by lazy
``__getattr__`` package roots), while ignoring private symbols and
function/method statement bodies.
"""

from __future__ import annotations

import ast
import hashlib
import re
from collections.abc import Callable, Iterator, Sequence
from pathlib import Path
from typing import cast

_ALIASED_CACHE: dict[tuple[str, tuple[tuple[str, int, int], ...]], frozenset[str]] = {}


def iter_compound_stmts(stmts: Sequence[ast.stmt]) -> Iterator[ast.stmt]:
    """Yield statements in *stmts*, descending into ``if``/``try``/``with`` blocks."""
    for stmt in stmts:
        if isinstance(stmt, ast.If):
            yield from iter_compound_stmts(stmt.body)
            yield from iter_compound_stmts(stmt.orelse)
        elif isinstance(stmt, (ast.Try, ast.TryStar)):
            yield from iter_compound_stmts(stmt.body)
            for handler in stmt.handlers:
                yield from iter_compound_stmts(handler.body)
            yield from iter_compound_stmts(stmt.orelse)
            yield from iter_compound_stmts(stmt.finalbody)
        elif isinstance(stmt, ast.With):
            yield from iter_compound_stmts(stmt.body)
        else:
            yield stmt


def _string_sequence(expr: ast.expr | None) -> list[str] | None:
    if not isinstance(expr, (ast.List, ast.Tuple)):
        return None
    items: list[str] = []
    for elt in expr.elts:
        if not (isinstance(elt, ast.Constant) and isinstance(elt.value, str)):
            return None
        items.append(elt.value)
    return items


def static_all(tree: ast.Module) -> frozenset[str] | None:
    """Static ``__all__`` names, or ``None`` when dynamic or absent."""
    names: list[str] = []
    found = False
    for stmt in iter_compound_stmts(tree.body):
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


def _leading_docstring(body: Sequence[ast.stmt]) -> str:
    if (
        body
        and isinstance(body[0], ast.Expr)
        and isinstance(body[0].value, ast.Constant)
        and isinstance(body[0].value.value, str)
    ):
        return body[0].value.value
    return ""


def _trailing_docstring(stmts: Sequence[ast.stmt], index: int) -> str:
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
    return ast.dump(node, include_attributes=False) if node is not None else ""


def _assigned_names(target: ast.expr) -> list[str]:
    if isinstance(target, ast.Name):
        return [target.id]
    if isinstance(target, (ast.Tuple, ast.List)):
        names: list[str] = []
        for elt in target.elts:
            names.extend(_assigned_names(elt))
        return names
    return []


def _function_surface(
    node: ast.FunctionDef | ast.AsyncFunctionDef, *, include_docstrings: bool
) -> str:
    kind = "ASYNC_DEF" if isinstance(node, ast.AsyncFunctionDef) else "DEF"
    decs = ",".join(_dump(d) for d in node.decorator_list)
    raw_tparams = cast("Sequence[ast.AST]", getattr(node, "type_params", ()))
    tparams = ",".join(_dump(tp) for tp in raw_tparams)
    args = _dump(node.args)
    ret = _dump(node.returns)
    base = f"{kind}:{node.name}:DEC=[{decs}]:TP=[{tparams}]:ARGS={args}:RET={ret}"
    if include_docstrings:
        return f"{base}:DOC={_leading_docstring(node.body)!r}"
    return base


def _collect_init_self_attrs(
    stmts: Sequence[ast.stmt], out: list[str], *, include_docstrings: bool
) -> None:
    for idx, stmt in enumerate(stmts):
        if isinstance(stmt, ast.If):
            _collect_init_self_attrs(
                stmt.body, out, include_docstrings=include_docstrings
            )
            _collect_init_self_attrs(
                stmt.orelse, out, include_docstrings=include_docstrings
            )
        elif isinstance(stmt, (ast.Try, ast.TryStar)):
            _collect_init_self_attrs(
                stmt.body, out, include_docstrings=include_docstrings
            )
            for handler in stmt.handlers:
                _collect_init_self_attrs(
                    handler.body, out, include_docstrings=include_docstrings
                )
            _collect_init_self_attrs(
                stmt.orelse, out, include_docstrings=include_docstrings
            )
            _collect_init_self_attrs(
                stmt.finalbody, out, include_docstrings=include_docstrings
            )
        elif isinstance(stmt, ast.With):
            _collect_init_self_attrs(
                stmt.body, out, include_docstrings=include_docstrings
            )
        elif (
            isinstance(stmt, ast.AnnAssign)
            and isinstance(stmt.target, ast.Attribute)
            and isinstance(stmt.target.value, ast.Name)
            and stmt.target.value.id == "self"
            and not stmt.target.attr.startswith("_")
        ):
            doc = f":{_trailing_docstring(stmts, idx)!r}" if include_docstrings else ""
            out.append(
                f"SELF_ANN:{stmt.target.attr}:{_dump(stmt.annotation)}:"
                f"{_dump(stmt.value)}{doc}"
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
                doc = (
                    f":{_trailing_docstring(stmts, idx)!r}"
                    if include_docstrings
                    else ""
                )
                out.append(f"SELF_ASSIGN:{','.join(attrs)}:{_dump(stmt.value)}{doc}")


def _class_surface(node: ast.ClassDef, *, include_docstrings: bool) -> str:
    decs = ",".join(_dump(d) for d in node.decorator_list)
    raw_tparams = cast("Sequence[ast.AST]", getattr(node, "type_params", ()))
    tparams = ",".join(_dump(tp) for tp in raw_tparams)
    bases = ",".join(_dump(b) for b in node.bases)
    kws = ",".join(_dump(k) for k in node.keywords)
    members: list[str] = []
    _collect_scope_surface(
        node.body,
        members,
        is_public=lambda name: not name.startswith("_"),
        is_class=True,
        include_docstrings=include_docstrings,
    )
    body_repr = "\n".join(members)
    doc = f":DOC={_leading_docstring(node.body)!r}" if include_docstrings else ""
    return (
        f"CLASS:{node.name}:DEC=[{decs}]:TP=[{tparams}]:"
        f"BASES=[{bases}]:KW=[{kws}]{doc}\n{body_repr}\nENDCLASS:{node.name}"
    )


def _collect_scope_surface(
    stmts: Sequence[ast.stmt],
    out: list[str],
    *,
    is_public: Callable[[str], bool],
    is_class: bool,
    include_docstrings: bool,
) -> None:
    for idx, stmt in enumerate(stmts):
        if isinstance(stmt, ast.If):
            _collect_scope_surface(
                stmt.body,
                out,
                is_public=is_public,
                is_class=is_class,
                include_docstrings=include_docstrings,
            )
            _collect_scope_surface(
                stmt.orelse,
                out,
                is_public=is_public,
                is_class=is_class,
                include_docstrings=include_docstrings,
            )
        elif isinstance(stmt, (ast.Try, ast.TryStar)):
            _collect_scope_surface(
                stmt.body,
                out,
                is_public=is_public,
                is_class=is_class,
                include_docstrings=include_docstrings,
            )
            for handler in stmt.handlers:
                _collect_scope_surface(
                    handler.body,
                    out,
                    is_public=is_public,
                    is_class=is_class,
                    include_docstrings=include_docstrings,
                )
            _collect_scope_surface(
                stmt.orelse,
                out,
                is_public=is_public,
                is_class=is_class,
                include_docstrings=include_docstrings,
            )
            _collect_scope_surface(
                stmt.finalbody,
                out,
                is_public=is_public,
                is_class=is_class,
                include_docstrings=include_docstrings,
            )
        elif isinstance(stmt, ast.With):
            _collect_scope_surface(
                stmt.body,
                out,
                is_public=is_public,
                is_class=is_class,
                include_docstrings=include_docstrings,
            )
        elif isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if is_class and stmt.name == "__init__":
                out.append(
                    _function_surface(stmt, include_docstrings=include_docstrings)
                )
                _collect_init_self_attrs(
                    stmt.body, out, include_docstrings=include_docstrings
                )
            elif is_public(stmt.name):
                out.append(
                    _function_surface(stmt, include_docstrings=include_docstrings)
                )
        elif isinstance(stmt, ast.ClassDef):
            if is_public(stmt.name):
                out.append(_class_surface(stmt, include_docstrings=include_docstrings))
        elif type(stmt).__name__ == "TypeAlias":
            alias_name = cast("ast.Name", getattr(stmt, "name"))  # noqa: B009
            if is_public(alias_name.id):
                doc = (
                    f":{_trailing_docstring(stmts, idx)!r}"
                    if include_docstrings
                    else ""
                )
                out.append(f"TYPEALIAS:{_dump(stmt)}{doc}")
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
                    doc = (
                        f":{_trailing_docstring(stmts, idx)!r}"
                        if include_docstrings
                        else ""
                    )
                    out.append(
                        f"ANN:{stmt.target.id}:{_dump(stmt.annotation)}:"
                        f"{_dump(stmt.value)}{doc}"
                    )
        elif isinstance(stmt, ast.Assign):
            names = [n for target in stmt.targets for n in _assigned_names(target)]
            if not is_class and "__all__" in names:
                out.append(f"ALL:{_dump(stmt)}")
            else:
                pub = [n for n in names if is_public(n)]
                if pub:
                    doc = (
                        f":{_trailing_docstring(stmts, idx)!r}"
                        if include_docstrings
                        else ""
                    )
                    out.append(f"ASSIGN:{','.join(pub)}:{_dump(stmt.value)}{doc}")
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
    source_bytes: bytes,
    *,
    extra_public: frozenset[str] = frozenset(),
    include_docstrings: bool = False,
) -> bytes:
    """Canonical AST public-API surface bytes for a Python source or stub file.

    Falls back to raw bytes only when *source_bytes* fails ``ast.parse``.
    """
    try:
        tree = ast.parse(source_bytes)
    except (SyntaxError, ValueError):
        return b"RAW\0" + source_bytes
    explicit_all = static_all(tree)

    def _is_public(name: str) -> bool:
        if name in extra_public:
            return True
        if explicit_all is not None and name in explicit_all:
            return True
        return not name.startswith("_")

    out: list[str] = []
    if include_docstrings:
        out.append(f"MODDOC:{_leading_docstring(tree.body)!r}")
    _collect_scope_surface(
        tree.body,
        out,
        is_public=_is_public,
        is_class=False,
        include_docstrings=include_docstrings,
    )
    return ("AST\0" + "\n".join(out)).encode("utf-8")


def _enclosing_src_dir(root: Path, path: str) -> Path | None:
    """Return the enclosing ``src/`` directory for repository-relative *path*."""
    parts = path.split("/")
    if "src" not in parts:
        return None
    idx = parts.index("src")
    candidate = root.joinpath(*parts[: idx + 1])
    return candidate if candidate.is_dir() else None


#: What a source must hold to import a private name under another one: a
#: name that starts with an underscore, then ``as``. A comment or a line
#: continuation may stand between them. Most sources hold no such pair, and
#: a parse takes several times as long as this search.
_PRIVATE_AS = re.compile(
    rb"(?<![A-Za-z0-9_\x80-\xff])_[^\s\\#,()]*(?:\s|\\|#[^\r\n]*[\r\n])+as\b"
)


def aliased_private_exports_for_dir(src_dir: Path) -> frozenset[str]:
    """Private symbols re-exported under public aliases under *src_dir*."""
    stamps: list[tuple[str, int, int]] = []
    py_files: list[Path] = []
    for candidate in sorted(src_dir.rglob("*"), key=lambda p: p.as_posix()):
        if (
            "__pycache__" in candidate.parts
            or candidate.suffix not in (".py", ".pyi")
            or not candidate.is_file()
        ):
            continue
        try:
            st = candidate.stat()
        except OSError:
            continue
        py_files.append(candidate)
        stamps.append((candidate.as_posix(), st.st_size, st.st_mtime_ns))
    cache_key = (src_dir.as_posix(), tuple(stamps))
    cached = _ALIASED_CACHE.get(cache_key)
    if cached is not None:
        return cached
    aliased: set[str] = set()
    for py_file in py_files:
        try:
            source = py_file.read_bytes()
            if _PRIVATE_AS.search(source) is None:
                continue
            tree = ast.parse(source)
        except (OSError, SyntaxError, ValueError):
            continue
        for stmt in iter_compound_stmts(tree.body):
            if isinstance(stmt, ast.ImportFrom):
                for alias in stmt.names:
                    if (
                        alias.name.startswith("_")
                        and alias.asname is not None
                        and not alias.asname.startswith("_")
                    ):
                        aliased.add(alias.name)
    result = frozenset(aliased)
    if len(_ALIASED_CACHE) >= 64:
        _ALIASED_CACHE.clear()
    _ALIASED_CACHE[cache_key] = result
    return result


def digest_python_source_piece(
    root: Path, path: str, piece: str, content: bytes
) -> str:
    """Digest ``.py`` / ``.pyi`` ``interface`` and ``interface:docs`` pieces."""
    if piece not in ("interface", "interface:docs"):
        return hashlib.sha256(content).hexdigest()
    src_dir = _enclosing_src_dir(root, path)
    extra_public = (
        aliased_private_exports_for_dir(src_dir) if src_dir is not None else frozenset()
    )
    surface = ast_public_surface(
        content,
        extra_public=extra_public,
        include_docstrings=(piece == "interface:docs"),
    )
    return hashlib.sha256(surface).hexdigest()
