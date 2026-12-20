"""The platform-scoping lint rule: refuse OS-specificity in neutral packages.

This rule is strictly a zero-false-positive contradiction check, not a proof
of platform neutrality. It runs only on packages whose effective
``[ci] platform-neutral`` status is ``True`` (never on packages that declare
OS-pinned ``[ci] runners``), and rejects only constructs that unambiguously
prove host-OS dependence:

1. Explicit OS branches: ``sys.platform``, ``os.name``, ``platform.system``
   (including ``from sys import platform`` / ``from os import name`` /
   ``from platform import system`` import aliases).
2. Imports of OS-only standard library modules (``fcntl``, ``msvcrt``,
   ``winreg``, ``_winapi``, ``pwd``, ``grp``, ``termios``, ``pty``,
   ``resource``, ``syslog``, ``winsound``).
3. Concrete ``pathlib.PosixPath`` or ``pathlib.WindowsPath`` imports or
   references (explicitly allowing ``PurePosixPath``, ``PureWindowsPath``,
   ``posixpath``, and ``ntpath``).
4. PEP 508 ``sys_platform``, ``os_name``, or ``platform_system`` markers in
   ``pyproject.toml`` (``[project.dependencies]`` and
   ``[project.optional-dependencies]``).
5. Unrouted OS-gated ``@pytest.mark.skipif(...)`` conditions in ``tests/``
   referencing ``sys.platform``, ``os.name``, or ``platform.system``, unless
   the test file matches at least one ``[[ci.test-routes]]`` pattern on the
   package.
"""

from __future__ import annotations

import ast
import re
import tomllib
from pathlib import Path
from typing import TYPE_CHECKING

from livery.footman import fail
from livery.workshop import (
    WORKSPACE_TESTS,
    extension_set,
    installed_declaration,
    match_route_path,
    selected_files,
)

if TYPE_CHECKING:
    from livery.workshop import Package, PhaseContext

#: Standard library modules that only exist on a single host OS family.
OS_ONLY_STDLIB_MODULES: frozenset[str] = frozenset(
    {
        "fcntl",
        "msvcrt",
        "winreg",
        "_winapi",
        "pwd",
        "grp",
        "termios",
        "pty",
        "resource",
        "syslog",
        "winsound",
    }
)

_CONCRETE_PATHLIB: frozenset[str] = frozenset({"PosixPath", "WindowsPath"})

_DIRECT_OS_IMPORTS: dict[tuple[str, str], str] = {
    ("sys", "platform"): "sys.platform",
    ("os", "name"): "os.name",
    ("platform", "system"): "platform.system",
}

_PEP508_OS_MARKER_RE = re.compile(r"\b(sys_platform|os_name|platform_system)\b")


def is_platform_neutral_package(package: Package) -> bool:
    """Whether *package* is effectively ``platform-neutral = true`` (not OS-pinned)."""
    if package.path == WORKSPACE_TESTS or package.runners:
        return False
    if package.platform_neutral is not None:
        return package.platform_neutral
    exts = extension_set(package)
    if not exts:
        return False
    return all(
        (decl := installed_declaration(name)) is not None and decl.platform_neutral
        for name in exts
    )


def _is_routed_test(package: Package, relative: str) -> bool:
    """Whether *relative* (root-relative POSIX path) matches ``[[ci.test-routes]]``."""
    if not package.test_routes:
        return False
    prefix = f"{package.path}/"
    if not relative.startswith(prefix):
        return False
    pkg_rel = relative[len(prefix) :]
    return any(
        match_route_path(pattern, pkg_rel)
        for route in package.test_routes
        for pattern in route.paths
    )


def _is_pytest_skipif(
    call: ast.Call, pytest_aliases: set[str], mark_aliases: set[str]
) -> bool:
    """Whether *call* is ``pytest.mark.skipif(...)`` or ``mark.skipif(...)``."""
    func = call.func
    if not (isinstance(func, ast.Attribute) and func.attr == "skipif"):
        return False
    owner = func.value
    if isinstance(owner, ast.Name):
        return owner.id in mark_aliases
    return (
        isinstance(owner, ast.Attribute)
        and owner.attr == "mark"
        and isinstance(owner.value, ast.Name)
        and owner.value.id in pytest_aliases
    )


def _os_attr_name(
    node: ast.Attribute,
    sys_aliases: set[str],
    os_aliases: set[str],
    platform_aliases: set[str],
) -> str | None:
    """Return canonical OS attribute name if *node* is an OS check, else ``None``."""
    if not isinstance(node.value, ast.Name):
        return None
    owner = node.value.id
    if owner in sys_aliases and node.attr == "platform":
        return "sys.platform"
    if owner in os_aliases and node.attr == "name":
        return "os.name"
    if owner in platform_aliases and node.attr == "system":
        return "platform.system"
    return None


def _os_refs_in_expr(
    expr: ast.expr,
    sys_aliases: set[str],
    os_aliases: set[str],
    platform_aliases: set[str],
    direct_os_names: dict[str, str],
) -> list[str]:
    """Canonical OS branch references inside *expr* (including string conditions)."""
    if isinstance(expr, ast.Constant) and isinstance(expr.value, str):
        try:
            parsed = ast.parse(expr.value, mode="eval").body
        except SyntaxError:
            return []
        return _os_refs_in_expr(parsed, {"sys"}, {"os"}, {"platform"}, {})
    refs: dict[str, None] = {}
    for node in ast.walk(expr):
        if isinstance(node, ast.Attribute):
            matched = _os_attr_name(node, sys_aliases, os_aliases, platform_aliases)
            if matched is not None:
                refs.setdefault(matched)
        elif isinstance(node, ast.Name) and node.id in direct_os_names:
            refs.setdefault(direct_os_names[node.id])
    return list(refs)


def python_file_problems(
    tree: ast.Module, *, relative: str, is_test: bool
) -> list[str]:
    """Unambiguous OS-specific constructs in *tree* at *relative*."""
    sys_aliases: set[str] = set()
    os_aliases: set[str] = set()
    platform_aliases: set[str] = set()
    pathlib_aliases: set[str] = set()
    pytest_aliases: set[str] = set()
    mark_aliases: set[str] = set()
    direct_os_names: dict[str, str] = {}
    found: list[tuple[int, str]] = []

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                top = alias.name.split(".")[0]
                if top in OS_ONLY_STDLIB_MODULES:
                    found.append(
                        (
                            node.lineno,
                            f"{relative}:{node.lineno}: imports OS-only stdlib module"
                            f" {top!r}; remove [ci] platform-neutral = true or"
                            " declare [ci] runners",
                        )
                    )
                if alias.name == "sys":
                    sys_aliases.add(alias.asname or "sys")
                elif alias.name == "os":
                    os_aliases.add(alias.asname or "os")
                elif alias.name == "platform":
                    platform_aliases.add(alias.asname or "platform")
                elif alias.name == "pathlib":
                    pathlib_aliases.add(alias.asname or "pathlib")
                elif alias.name == "pytest":
                    pytest_aliases.add(alias.asname or "pytest")
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            top = node.module.split(".")[0]
            if top in OS_ONLY_STDLIB_MODULES:
                found.append(
                    (
                        node.lineno,
                        f"{relative}:{node.lineno}: imports OS-only stdlib module"
                        f" {top!r}; remove [ci] platform-neutral = true or"
                        " declare [ci] runners",
                    )
                )
            elif node.module == "pathlib":
                for alias in node.names:
                    if alias.name in _CONCRETE_PATHLIB:
                        found.append(
                            (
                                node.lineno,
                                f"{relative}:{node.lineno}: imports concrete"
                                f" pathlib.{alias.name}; use Path or"
                                f" Pure{alias.name} instead",
                            )
                        )
            elif node.module == "pytest":
                for alias in node.names:
                    if alias.name == "mark":
                        mark_aliases.add(alias.asname or "mark")
            else:
                for alias in node.names:
                    canonical = _DIRECT_OS_IMPORTS.get((node.module, alias.name))
                    if canonical is not None:
                        direct_os_names[alias.asname or alias.name] = canonical
                        found.append(
                            (
                                node.lineno,
                                f"{relative}:{node.lineno}: imports {canonical};"
                                " platform-neutral packages must not branch on"
                                " host OS",
                            )
                        )

    skipif_nodes: set[int] = set()
    if is_test and (pytest_aliases or mark_aliases):
        for node in ast.walk(tree):
            if not (
                isinstance(node, ast.Call)
                and _is_pytest_skipif(node, pytest_aliases, mark_aliases)
            ):
                continue
            cond: ast.expr | None = node.args[0] if node.args else None
            if cond is None:
                cond = next(
                    (kw.value for kw in node.keywords if kw.arg == "condition"),
                    None,
                )
            if cond is None:
                continue
            refs = _os_refs_in_expr(
                cond, sys_aliases, os_aliases, platform_aliases, direct_os_names
            )
            if refs:
                skipif_nodes.update(id(child) for child in ast.walk(cond))
                found.append(
                    (
                        node.lineno,
                        f"{relative}:{node.lineno}: unrouted OS-gated"
                        f" pytest.mark.skipif referencing {', '.join(refs)};"
                        " route this test via [[ci.test-routes]] or drop"
                        " [ci] platform-neutral = true",
                    )
                )

    for node in ast.walk(tree):
        if not isinstance(node, ast.Attribute) or id(node) in skipif_nodes:
            continue
        os_ref = _os_attr_name(node, sys_aliases, os_aliases, platform_aliases)
        if os_ref is not None:
            found.append(
                (
                    node.lineno,
                    f"{relative}:{node.lineno}: references {os_ref};"
                    " platform-neutral packages must not branch on host OS",
                )
            )
        elif (
            isinstance(node.value, ast.Name)
            and node.value.id in pathlib_aliases
            and node.attr in _CONCRETE_PATHLIB
        ):
            found.append(
                (
                    node.lineno,
                    f"{relative}:{node.lineno}: references concrete"
                    f" pathlib.{node.attr}; use Path or Pure{node.attr} instead",
                )
            )

    found.sort()
    return [message for _line, message in found]


def _check_pep508_item(item: object, *, package_path: str, section: str) -> str | None:
    """Return a violation if PEP 508 requirement *item* carries an OS marker."""
    if not isinstance(item, str):
        return None
    _req, sep, marker = item.partition(";")
    if not sep:
        return None
    match = _PEP508_OS_MARKER_RE.search(marker)
    if match is None:
        return None
    return (
        f"{package_path}/pyproject.toml: {section} declares OS-specific PEP 508"
        f" marker {match.group(1)!r} in {item!r}; remove [ci] platform-neutral = true"
        " or declare [ci] runners"
    )


def manifest_problems(package: Package) -> list[str]:
    """PEP 508 OS marker contradictions in *package*'s ``pyproject.toml``."""
    pyproject = package.directory / "pyproject.toml"
    if not pyproject.is_file():
        return []
    try:
        data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError):
        return []
    project = data.get("project")
    if not isinstance(project, dict):
        return []
    found: list[str] = []
    raw_deps = project.get("dependencies")
    if isinstance(raw_deps, list):
        for item in raw_deps:
            msg = _check_pep508_item(
                item, package_path=package.path, section="[project.dependencies]"
            )
            if msg is not None:
                found.append(msg)
    raw_opt = project.get("optional-dependencies")
    if isinstance(raw_opt, dict):
        for extra in sorted(raw_opt, key=str):
            items = raw_opt[extra]
            if not isinstance(items, list):
                continue
            section = f"[project.optional-dependencies.{extra}]"
            for item in items:
                msg = _check_pep508_item(
                    item, package_path=package.path, section=section
                )
                if msg is not None:
                    found.append(msg)
    return found


def problems(
    root: Path,
    packages: tuple[Package, ...],
    files: frozenset[str] | None = None,
) -> list[str]:
    """Every platform-scoping contradiction across neutral *packages* under *root*."""
    from livery.extensions.python._parse import parsed_modules

    neutral = tuple(pkg for pkg in packages if is_platform_neutral_package(pkg))
    if not neutral:
        return []
    found: list[str] = []
    for module in parsed_modules(root, neutral, files):
        if module.package is None:
            continue
        if module.area == "tests":
            if _is_routed_test(module.package, module.relative):
                continue
            found.extend(
                python_file_problems(
                    module.tree, relative=module.relative, is_test=True
                )
            )
        else:
            found.extend(
                python_file_problems(
                    module.tree, relative=module.relative, is_test=False
                )
            )
    for package in neutral:
        manifest_rel = f"{package.path}/pyproject.toml"
        if files is None or manifest_rel in files:
            found.extend(manifest_problems(package))
    return found


def platform_scoping(ctx: PhaseContext) -> None:
    """Refuse unambiguous OS-specific constructs in platform-neutral packages."""
    found = problems(ctx.root, ctx.packages, selected_files(ctx))
    if found:
        fail("the sources break the platform-scoping rule:\n  " + "\n  ".join(found))
