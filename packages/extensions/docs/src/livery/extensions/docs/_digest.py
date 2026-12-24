"""Deterministic non-coverage input digest for cached documentation site builds.

Computes a SHA-256 hex digest over every workspace and package input that
affects rendered ``site/`` HTML while deliberately excluding runtime coverage
measurements (such as ``htmlcov/``) and implementation-only source edits
(function/method statement bodies and tests). On a coverage-only merge the
digest stays identical so CI can restore the cached ``site/`` tree and overlay
fresh coverage HTML without invoking Zensical.
"""

from __future__ import annotations

import ast
import hashlib
import importlib.metadata
import json
import tomllib
from collections.abc import Iterator, Mapping, Sequence
from pathlib import Path
from typing import Any

from livery.extensions.docs._config import (
    ALL_MEMBERS,
    CONFIG,
    MEMBERS,
    Scope,
    package_digesters,
    page_digesters,
)
from livery.extensions.docs._contract import docs_table, project_name
from livery.extensions.docs._navblocks import GENERATED_DIR
from livery.extensions.docs._overrides import EXTENSION_ASSETS, extension_assets
from livery.workshop import (
    Package,
    answer,
    discover_packages,
    effective_package_contract,
    read_contract,
    read_package_contract,
)

#: Schema version tag folded into every computed docs input digest.
_DIGEST_SCHEMA = "docs-input-digest:v1"


def _zensical_version(root: Path) -> str:
    """Pinned zensical version from ``uv.lock``, else installed metadata."""
    lock = root / "uv.lock"
    if lock.is_file():
        try:
            parsed = tomllib.loads(lock.read_text(encoding="utf-8"))
        except (OSError, tomllib.TOMLDecodeError):
            parsed = {}
        packages = parsed.get("package")
        if isinstance(packages, list):
            for entry in packages:
                if (
                    isinstance(entry, Mapping)
                    and entry.get("name") == "zensical"
                    and isinstance((version := entry.get("version")), str)
                ):
                    return version
    try:
        return importlib.metadata.version("zensical")
    except importlib.metadata.PackageNotFoundError:
        return ""


def _iter_compound(stmts: Sequence[ast.stmt]) -> Iterator[ast.stmt]:
    """Yield statements in *stmts*, descending into conditional/try/with blocks."""
    for stmt in stmts:
        if isinstance(stmt, ast.If):
            yield from _iter_compound(stmt.body)
            yield from _iter_compound(stmt.orelse)
        elif isinstance(stmt, (ast.Try, ast.TryStar)):
            yield from _iter_compound(stmt.body)
            for handler in stmt.handlers:
                yield from _iter_compound(handler.body)
            yield from _iter_compound(stmt.orelse)
            yield from _iter_compound(stmt.finalbody)
        elif isinstance(stmt, ast.With):
            yield from _iter_compound(stmt.body)
        else:
            yield stmt


def _literal_strings(expr: ast.expr | None) -> list[str] | None:
    if not isinstance(expr, (ast.List, ast.Tuple)):
        return None
    items: list[str] = []
    for elt in expr.elts:
        if not (isinstance(elt, ast.Constant) and isinstance(elt.value, str)):
            return None
        items.append(elt.value)
    return items


def _static_all(tree: ast.Module) -> frozenset[str] | None:
    names: list[str] = []
    found = False
    for stmt in _iter_compound(tree.body):
        if (
            isinstance(stmt, ast.Assign)
            and any(isinstance(t, ast.Name) and t.id == "__all__" for t in stmt.targets)
        ) or (
            isinstance(stmt, ast.AnnAssign)
            and isinstance(stmt.target, ast.Name)
            and stmt.target.id == "__all__"
            and stmt.value is not None
        ):
            parsed = _literal_strings(stmt.value)
            if parsed is None:
                return None
            names, found = parsed, True
    return frozenset(names) if found else None


def _leading_doc(stmts: Sequence[ast.stmt]) -> str | None:
    if (
        stmts
        and isinstance(stmts[0], ast.Expr)
        and isinstance(stmts[0].value, ast.Constant)
        and isinstance(stmts[0].value.value, str)
    ):
        return stmts[0].value.value
    return None


def _trailing_doc(stmts: Sequence[ast.stmt], index: int) -> str | None:
    nxt = index + 1
    if (
        nxt < len(stmts)
        and isinstance((nxt_stmt := stmts[nxt]), ast.Expr)
        and isinstance(nxt_stmt.value, ast.Constant)
        and isinstance(nxt_stmt.value.value, str)
    ):
        return nxt_stmt.value.value
    return None


def _assigned_names(target: ast.expr) -> list[str]:
    if isinstance(target, ast.Name):
        return [target.id]
    if isinstance(target, (ast.Tuple, ast.List)):
        return [n for elt in target.elts for n in _assigned_names(elt)]
    return []


def _init_self_attrs(stmts: Sequence[ast.stmt]) -> list[str]:
    """Public ``self.<attr>`` attribute names and annotations set in ``__init__``."""
    found: list[str] = []
    for stmt in _iter_compound(stmts):
        if (
            isinstance(stmt, ast.AnnAssign)
            and isinstance(stmt.target, ast.Attribute)
            and isinstance(stmt.target.value, ast.Name)
            and stmt.target.value.id == "self"
            and not stmt.target.attr.startswith("_")
        ):
            found.append(f"SELFANN:{stmt.target.attr}:{ast.dump(stmt.annotation)}")
        elif isinstance(stmt, ast.Assign):
            for target in stmt.targets:
                if (
                    isinstance(target, ast.Attribute)
                    and isinstance(target.value, ast.Name)
                    and target.value.id == "self"
                    and not target.attr.startswith("_")
                ):
                    found.append(f"SELFSET:{target.attr}")
    return found


def _collect_scope(
    stmts: Sequence[ast.stmt],
    out: list[str],
    *,
    include_private: bool,
    explicit_all: frozenset[str] | None,
    is_class: bool,
) -> None:
    def _visible(name: str) -> bool:
        if include_private:
            return True
        if not is_class and explicit_all is not None and name in explicit_all:
            return True
        return not name.startswith("_")

    flat = list(_iter_compound(stmts))
    for idx, stmt in enumerate(flat):
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            is_init = is_class and stmt.name == "__init__"
            if not is_init and not _visible(stmt.name):
                continue
            tag = "AFN" if isinstance(stmt, ast.AsyncFunctionDef) else "FN"
            decs = ",".join(ast.dump(d) for d in stmt.decorator_list)
            ret = ast.dump(stmt.returns) if stmt.returns is not None else ""
            out.append(
                f"{tag}:{stmt.name}:{decs}:{ast.dump(stmt.args)}:{ret}:"
                f"{_leading_doc(stmt.body)!r}"
            )
            if is_init:
                out.extend(_init_self_attrs(stmt.body))
        elif isinstance(stmt, ast.ClassDef):
            if not _visible(stmt.name):
                continue
            decs = ",".join(ast.dump(d) for d in stmt.decorator_list)
            bases = ",".join(ast.dump(b) for b in stmt.bases)
            kws = ",".join(ast.dump(k) for k in stmt.keywords)
            out.append(
                f"CLS:{stmt.name}:{decs}:{bases}:{kws}:{_leading_doc(stmt.body)!r}"
            )
            _collect_scope(
                stmt.body,
                out,
                include_private=include_private,
                explicit_all=None,
                is_class=True,
            )
            out.append(f"ENDCLS:{stmt.name}")
        elif not is_class and isinstance(stmt, ast.Import):
            for alias in stmt.names:
                bound = alias.asname or alias.name.split(".")[0]
                if _visible(bound):
                    out.append(f"IMP:{alias.name}:{alias.asname or ''}")
        elif not is_class and isinstance(stmt, ast.ImportFrom):
            for alias in stmt.names:
                bound = alias.asname or alias.name
                if alias.name == "*" or _visible(bound):
                    out.append(
                        f"FROM:{stmt.level}:{stmt.module or ''}:"
                        f"{alias.name}:{alias.asname or ''}"
                    )
        elif isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name):
            if not is_class and stmt.target.id == "__all__":
                out.append(f"ALL:{ast.dump(stmt)}")
            elif _visible(stmt.target.id):
                val = ast.dump(stmt.value) if stmt.value is not None else ""
                out.append(
                    f"ANN:{stmt.target.id}:{ast.dump(stmt.annotation)}:{val}:"
                    f"{_trailing_doc(flat, idx)!r}"
                )
        elif isinstance(stmt, ast.Assign):
            names = [n for target in stmt.targets for n in _assigned_names(target)]
            if not is_class and "__all__" in names:
                out.append(f"ALL:{ast.dump(stmt)}")
            else:
                shown = [n for n in names if _visible(n)]
                if shown:
                    out.append(
                        f"ASSIGN:{','.join(shown)}:{ast.dump(stmt.value)}:"
                        f"{_trailing_doc(flat, idx)!r}"
                    )


def ast_api_surface(source_bytes: bytes, *, include_private: bool = False) -> bytes:
    """Canonical AST API-surface bytes for a source file, ignoring bodies.

    Falls back to raw bytes when *source_bytes* cannot be parsed as a syntax tree.
    """
    try:
        tree = ast.parse(source_bytes)
    except (SyntaxError, ValueError):
        return b"RAW\0" + source_bytes
    out: list[str] = [f"MODDOC:{_leading_doc(tree.body)!r}"]
    _collect_scope(
        tree.body,
        out,
        include_private=include_private,
        explicit_all=_static_all(tree),
        is_class=False,
    )
    return ("AST\0" + "\n".join(out)).encode("utf-8")


def _hash_json(hasher: Any, label: str, payload: object) -> None:
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    hasher.update(label.encode("utf-8") + b"\0" + encoded.encode("utf-8") + b"\n")


def _hash_file(hasher: Any, label: str, path: Path) -> None:
    hasher.update(label.encode("utf-8") + b"\0" + path.read_bytes() + b"\n")


def _hash_dir(
    hasher: Any,
    base: Path,
    *,
    prefix: str,
    skip_top: frozenset[str] = frozenset(),
) -> list[Path]:
    """Hash every file under *base* excluding top-level folders in *skip_top*."""
    if not base.is_dir():
        return []
    md_files: list[Path] = []
    for path in sorted(
        (p for p in base.rglob("*") if p.is_file()),
        key=lambda p: p.as_posix(),
    ):
        rel_parts = path.relative_to(base).parts
        if "__pycache__" in rel_parts or (skip_top and rel_parts[0] in skip_top):
            continue
        rel = path.relative_to(base).as_posix()
        _hash_file(hasher, f"{prefix}/{rel}", path)
        if path.suffix == ".md":
            md_files.append(path)
    return md_files


def _hash_package_api_sources(
    hasher: Any,
    package: Package,
    *,
    include_private: bool,
) -> None:
    src = package.directory / "src"
    if not src.is_dir():
        return
    for path in sorted(
        (p for p in src.rglob("*") if p.is_file()),
        key=lambda p: p.as_posix(),
    ):
        if "__pycache__" in path.parts or path.suffix not in (".py", ".pyi"):
            continue
        rel = path.relative_to(src).as_posix()
        surface = ast_api_surface(path.read_bytes(), include_private=include_private)
        hasher.update(f"api:{package.path}/{rel}".encode() + b"\0" + surface + b"\n")


def docs_input_digest(root: Path) -> str:
    """Return a deterministic SHA-256 hex digest of all non-coverage docs inputs.

    Hashes workspace and package ``[docs]`` configuration, builder version,
    authored root and package docs, ``nav.toml``, ``README.md``, ``overrides/``,
    theme/config/guidance/asset answers, ``docs.page-digests`` answers, AST
    public-API surfaces for documented packages, and release receipt tags.
    Runtime coverage artifacts (``htmlcov/``), generated ``docs/_generated/``
    scratch, tests, and function/method statement bodies do not affect the
    digest.
    """
    from livery.extensions.docs._site import (
        SITE_TREES,
        _receipt_tags,
        _snippet_files,
        development_content,
        theme_values,
    )

    hasher = hashlib.sha256()
    hasher.update(_DIGEST_SCHEMA.encode("ascii") + b"\n")

    contract = read_contract(root)
    raw_phases = contract.get("phases")
    phases_docs = (
        raw_phases.get("docs")
        if isinstance(raw_phases, Mapping)
        and isinstance(raw_phases.get("docs"), Mapping)
        else {}
    )
    _hash_json(
        hasher,
        "root-meta",
        {
            "docs": docs_table(root),
            "phases_docs": phases_docs,
            "project_name": project_name(root),
            "workspace": contract.get("workspace")
            if isinstance(contract.get("workspace"), Mapping)
            else {},
            "zensical": _zensical_version(root),
        },
    )

    packages = discover_packages(root)
    members_policy = answer(root, MEMBERS)
    include_private = members_policy == ALL_MEMBERS
    _hash_json(
        hasher,
        "theme-and-members",
        {"members": members_policy, "theme": theme_values(root)},
    )
    scope = Scope(root, packages)
    for ext_name, writer in answer(root, CONFIG):
        _hash_json(hasher, f"config:{ext_name}", writer(scope))
    _hash_json(hasher, "development", development_content(root))
    for ext_name, assets_dir in extension_assets(root):
        _hash_dir(hasher, assets_dir, prefix=f"ext-asset:{ext_name}")

    readme = root / "README.md"
    if readme.is_file():
        _hash_file(hasher, "root:README.md", readme)
    _hash_dir(hasher, root / "overrides", prefix="root:overrides")
    root_skip = frozenset((*SITE_TREES, GENERATED_DIR, EXTENSION_ASSETS))
    root_mds = _hash_dir(hasher, root / "docs", prefix="root:docs", skip_top=root_skip)
    seen_snippets: set[Path] = set()
    for md_path in root_mds:
        for snippet in _snippet_files(root, md_path.read_text(encoding="utf-8")):
            if snippet not in seen_snippets:
                seen_snippets.add(snippet)
                _hash_file(
                    hasher,
                    f"snippet:{snippet.relative_to(root).as_posix()}",
                    snippet,
                )

    _hash_json(hasher, "receipt-tags", _receipt_tags(root))

    active_digesters = page_digesters(root, packages)
    active_pkg_digesters = package_digesters(root, packages)
    for package in packages:
        own_contract = read_package_contract(package)
        eff_contract = effective_package_contract(
            root, package, package_contract=own_contract
        )
        raw_pkg_docs = eff_contract.get("docs")
        pkg_docs = raw_pkg_docs if isinstance(raw_pkg_docs, Mapping) else {}
        raw_pkg_phases = eff_contract.get("phases")
        pkg_phases_docs = (
            raw_pkg_phases.get("docs")
            if isinstance(raw_pkg_phases, Mapping)
            and isinstance(raw_pkg_phases.get("docs"), Mapping)
            else {}
        )
        _hash_json(
            hasher,
            f"pkg-meta:{package.path}",
            {
                "docs": pkg_docs,
                "extensions": list(package.extensions),
                "member": package.member,
                "name": package.name,
                "path": package.path,
                "phases_docs": pkg_phases_docs,
            },
        )
        for meta_name in ("CHANGELOG.md", "cliff.toml"):
            meta_file = package.directory / meta_name
            if meta_file.is_file():
                _hash_file(hasher, f"pkg:{package.path}/{meta_name}", meta_file)
        pkg_mds = _hash_dir(
            hasher,
            package.directory / "docs",
            prefix=f"pkg-docs:{package.path}",
            skip_top=frozenset({GENERATED_DIR}),
        )
        for md_path in pkg_mds:
            text = md_path.read_text(encoding="utf-8")
            for snippet in _snippet_files(root, text):
                if snippet not in seen_snippets:
                    seen_snippets.add(snippet)
                    _hash_file(
                        hasher,
                        f"snippet:{snippet.relative_to(root).as_posix()}",
                        snippet,
                    )
            for idx, digester in enumerate(active_digesters):
                val = digester(package, text)
                if val:
                    rel = md_path.relative_to(package.directory / "docs").as_posix()
                    _hash_json(
                        hasher,
                        f"page-digest:{package.path}/{rel}:{idx}",
                        val,
                    )
        if pkg_docs.get("api") is not False or pkg_docs.get("generators"):
            _hash_package_api_sources(hasher, package, include_private=include_private)
            for idx, pkg_digester in enumerate(active_pkg_digesters):
                val = pkg_digester(package)
                if val:
                    _hash_json(hasher, f"pkg-digest:{package.path}:{idx}", val)

    return hasher.hexdigest()
